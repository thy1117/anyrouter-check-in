#!/usr/bin/env python3
"""NianhuaAPI (https://api.nianhua.cloud) check-in, red-packet claim, and store auto-redeem."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from utils.config import AccountConfig, ProviderConfig
from utils.nianhua_captcha import NianhuaCaptchaError, solve_nianhua_captcha
from utils.proxy import get_proxy_server
from utils.xiaobai_token_state import mask_tokens

DEFAULT_TIMEZONE = 'Asia/Shanghai'
QUOTA_PER_USD = 500_000.0
MAX_STORE_ORDERS_PER_RUN = 5
MAX_ORDER_QUANTITY = 100
UPCOMING_RED_PACKET_WINDOW_SECONDS = 86_400
TURNSTILE_ATTEMPTS = 3
TURNSTILE_RETRY_DELAY_SECONDS = 8
RED_PACKET_CLAIM_TIMEOUT_SECONDS = 45
USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36'
CHECKIN_BUTTON_NAMES = re.compile(r'Check in now|立即签到|今日签到|马上签到', re.I)
RED_PACKET_BUTTON_NAMES = re.compile(
	r'Grab Now|Open seal|Open red packet|立即抢|马上抢|开红包|领取红包',
	re.I,
)


class NianhuaCloudError(ValueError):
	"""Explicit NianhuaCloud protocol or validation error."""


@dataclass(frozen=True)
class StoreProduct:
	"""Eligible points-to-wallet product in the NianhuaCloud store."""

	product_id: str
	sku: str
	name: str
	price_points: int
	reward_quota: int
	limited_time: bool
	remaining_limit: int | None  # None means unlimited

	@property
	def reward_usd(self) -> float:
		return self.reward_quota / QUOTA_PER_USD

	@property
	def points_per_usd(self) -> float:
		return self.price_points / self.reward_usd


@dataclass(frozen=True)
class RedeemedOrder:
	"""Summary of a completed store redemption order."""

	product_id: str
	name: str
	quantity: int
	points_spent: int
	reward_usd: float


def _tz() -> ZoneInfo:
	tz_name = os.getenv('CHECKIN_TIMEZONE', DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
	try:
		return ZoneInfo(tz_name)
	except ZoneInfoNotFoundError:
		return ZoneInfo(DEFAULT_TIMEZONE)


def _current_month(now: datetime | None = None) -> str:
	tz = _tz()
	current = (
		datetime.now(tz) if now is None else (now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz))
	)
	return current.strftime('%Y-%m')


def _format_local_time(timestamp: int) -> str:
	return datetime.fromtimestamp(timestamp, _tz()).strftime('%m-%d %H:%M')


def _parse_cookies(cookies_data: dict | str | None) -> dict[str, str]:
	if isinstance(cookies_data, dict):
		return {str(k): str(v) for k, v in cookies_data.items() if k and v is not None}
	if isinstance(cookies_data, str):
		parsed: dict[str, str] = {}
		for part in cookies_data.split(';'):
			if '=' not in part:
				continue
			key, value = part.split('=', 1)
			key = key.strip()
			if key:
				parsed[key] = value.strip()
		return parsed
	return {}


def _parse_nonneg_int(value: Any) -> int | None:
	if isinstance(value, bool) or value is None:
		return None
	if isinstance(value, int):
		return value if value >= 0 else None
	if isinstance(value, str) and re.fullmatch(r'\d+', value.strip()):
		return int(value.strip())
	return None


def _parse_positive_int(value: Any) -> int | None:
	parsed = _parse_nonneg_int(value)
	return parsed if parsed is not None and parsed > 0 else None


def _parse_quota_pair(profile: dict[str, Any]) -> tuple[float, float]:
	raw_quota = profile.get('quota')
	raw_used = profile.get('used_quota')
	if (
		isinstance(raw_quota, bool)
		or isinstance(raw_used, bool)
		or not isinstance(raw_quota, (int, float))
		or not isinstance(raw_used, (int, float))
		or not math.isfinite(raw_quota)
		or not math.isfinite(raw_used)
	):
		raise NianhuaCloudError('NianhuaCloud profile balance is missing or invalid')
	return round(raw_quota / QUOTA_PER_USD, 4), round(raw_used / QUOTA_PER_USD, 4)


def _max_points_per_usd() -> float | None:
	raw = os.getenv('NIANHUACLOUD_MAX_POINTS_PER_USD', '').strip()
	if not raw:
		return None
	try:
		value = float(raw)
	except ValueError:
		return None
	return value if math.isfinite(value) and value > 0 else None


def _parse_json_body(body: str, operation: str, status_code: int) -> dict[str, Any]:
	try:
		payload = json.loads(body)
	except ValueError as exc:
		raise NianhuaCloudError(f'NianhuaCloud {operation} returned invalid JSON (HTTP {status_code})') from exc
	if not isinstance(payload, dict):
		raise NianhuaCloudError(f'NianhuaCloud {operation} returned a non-object payload')
	return payload


def _parse_json(response: httpx.Response, operation: str) -> dict[str, Any]:
	try:
		payload = response.json()
	except ValueError as exc:
		raise NianhuaCloudError(
			f'NianhuaCloud {operation} returned invalid JSON (HTTP {response.status_code})'
		) from exc
	if not isinstance(payload, dict):
		raise NianhuaCloudError(f'NianhuaCloud {operation} returned a non-object payload')
	return payload


def _require_ok_data(response: httpx.Response, operation: str) -> dict[str, Any]:
	payload = _parse_json(response, operation)
	data = payload.get('data')
	if response.status_code != 200 or payload.get('success') is not True or not isinstance(data, dict):
		code = str(payload.get('code') or '').strip()
		message = str(payload.get('message') or '').strip()
		detail = code or message or f'HTTP {response.status_code}'
		raise NianhuaCloudError(f'NianhuaCloud {operation} failed ({detail})')
	return data


def _attach_error(info: dict[str, Any] | None, error: str | None) -> dict[str, Any] | None:
	if not error:
		return info
	result = dict(info) if info else {'success': False}
	result['check_in_error'] = error
	return result


def _is_verification_error(value: str) -> bool:
	lowered = value.lower()
	return any(marker in lowered for marker in ('turnstile', 'captcha', 'verification', 'verify', '验证'))


def _parse_eligible_wallet_products(
	products: Any,
	*,
	now_ts: int,
	max_points_per_usd: float | None = None,
) -> list[StoreProduct]:
	if not isinstance(products, list):
		return []
	eligible: list[StoreProduct] = []
	for item in products:
		if not isinstance(item, dict):
			continue
		if item.get('payment_asset') != 'points' or item.get('reward_type') != 'wallet':
			continue
		if item.get('sold_out') is True:
			continue
		status = str(item.get('status') or '').strip().lower()
		if status not in ('active', 'scheduled'):
			continue
		window_end = _parse_nonneg_int(item.get('window_end'))
		if window_end is not None and window_end > 0 and window_end <= now_ts:
			continue
		product_id = str(item.get('id') or '').strip()
		price = _parse_positive_int(item.get('price_amount'))
		reward_quota = _parse_positive_int(item.get('reward_amount'))
		if not product_id or price is None or reward_quota is None:
			continue

		limits: list[int] = []
		per_user_limit = _parse_nonneg_int(item.get('per_user_limit')) or 0
		if per_user_limit > 0:
			purchased = _parse_nonneg_int(item.get('purchased')) or 0
			rem = max(0, per_user_limit - purchased)
			if rem == 0:
				continue
			limits.append(rem)
		window_limit = _parse_nonneg_int(item.get('per_user_limit_per_window')) or 0
		if window_limit > 0:
			purchased_win = _parse_nonneg_int(item.get('purchased_in_window')) or 0
			rem_win = max(0, window_limit - purchased_win)
			if rem_win == 0:
				continue
			limits.append(rem_win)

		product = StoreProduct(
			product_id=product_id,
			sku=str(item.get('sku') or '').strip(),
			name=str(item.get('name') or f'#{product_id}').strip(),
			price_points=price,
			reward_quota=reward_quota,
			limited_time=bool(item.get('limited_time')),
			remaining_limit=min(limits) if limits else None,
		)
		if max_points_per_usd is not None and product.points_per_usd > max_points_per_usd:
			continue
		eligible.append(product)

	# Prefer lowest points per $1 quota, then limited-time flash deals, then lower price.
	eligible.sort(key=lambda p: (round(p.points_per_usd, 6), 0 if p.limited_time else 1, p.price_points, p.product_id))
	return eligible


def _user_headers(
	domain: str,
	api_user: str,
	*,
	api_user_key: str,
	referer_path: str = '/activities',
	is_post: bool = False,
	idempotency_key: str | None = None,
) -> dict[str, str]:
	headers = {
		'Accept': 'application/json',
		'User-Agent': USER_AGENT,
		'Referer': f'{domain}{referer_path}',
	}
	if api_user and api_user_key:
		headers[api_user_key] = api_user
	if is_post:
		headers.update(
			{
				'Content-Type': 'application/json',
				'Origin': domain,
				'Sec-Fetch-Site': 'same-origin',
				'Sec-Fetch-Mode': 'cors',
				'Sec-Fetch-Dest': 'empty',
			}
		)
	if idempotency_key:
		headers['Idempotency-Key'] = idempotency_key
	return headers


def _in_page_headers(headers: dict[str, str]) -> dict[str, str]:
	"""Drop browser-controlled headers before issuing fetch() from the official page."""
	blocked = {
		'user-agent',
		'origin',
		'referer',
		'cookie',
		'sec-fetch-site',
		'sec-fetch-mode',
		'sec-fetch-dest',
	}
	return {key: value for key, value in headers.items() if key.lower() not in blocked}


async def _fetch_point_balance(
	client: httpx.AsyncClient,
	domain: str,
	api_user: str,
	api_user_key: str,
	fallback: int,
) -> int:
	try:
		resp = await client.get(
			'/api/user/points/ledger',
			params={'limit': '1'},
			headers=_user_headers(domain, api_user, api_user_key=api_user_key),
		)
		data = _require_ok_data(resp, 'points ledger')
		parsed = _parse_nonneg_int(data.get('balance'))
		return parsed if parsed is not None else fallback
	except (httpx.HTTPError, NianhuaCloudError):
		return fallback


async def _auto_redeem_store_products(
	client: httpx.AsyncClient,
	*,
	account_name: str,
	domain: str,
	api_user: str,
	api_user_key: str,
	point_balance: int,
	eligible_products: list[StoreProduct],
) -> tuple[list[RedeemedOrder], int, str | None]:
	"""Redeem affordable points->wallet store products in best-value order."""
	redeemed: list[RedeemedOrder] = []
	remaining_points = point_balance
	orders_placed = 0
	redeem_error: str | None = None

	for product in eligible_products:
		if orders_placed >= MAX_STORE_ORDERS_PER_RUN:
			break
		if remaining_points < product.price_points:
			continue

		affordable_qty = remaining_points // product.price_points
		if product.remaining_limit is not None:
			affordable_qty = min(affordable_qty, product.remaining_limit)
		qty = min(affordable_qty, MAX_ORDER_QUANTITY)
		if qty <= 0:
			continue

		# Preview first to validate live price, balance, and inventory.
		preview_data: dict[str, Any] | None = None
		while qty >= 1:
			preview_resp = await client.get(
				f'/api/store/products/{product.product_id}/preview',
				params={'quantity': str(qty)},
				headers=_user_headers(domain, api_user, api_user_key=api_user_key, referer_path='/store'),
			)
			preview_payload = _parse_json(preview_resp, f'store preview #{product.product_id}')
			if (
				preview_resp.status_code == 200
				and preview_payload.get('success') is True
				and isinstance(preview_payload.get('data'), dict)
			):
				preview_data = preview_payload['data']
				break
			code = str(preview_payload.get('code') or '')
			if code in ('store_inventory_insufficient', 'store_purchase_limit') and qty > 1:
				qty = 1
				continue
			if code in ('store_sold_out', 'store_product_unavailable', 'points_balance_insufficient'):
				print(f'[INFO] {account_name}: Store product {product.name} skipped during preview ({code})')
				preview_data = None
				break
			redeem_error = f'商城预览失败（{product.name}: {code or preview_resp.status_code}）'
			return redeemed, remaining_points, redeem_error

		if preview_data is None:
			continue

		raw_live_product = preview_data.get('product')
		live_product: dict[str, Any] = raw_live_product if isinstance(raw_live_product, dict) else {}
		live_price = _parse_positive_int(live_product.get('price_amount')) or product.price_points
		total_price = _parse_positive_int(preview_data.get('total_price')) or (live_price * qty)
		live_balance = _parse_nonneg_int(preview_data.get('available_balance'))
		if live_balance is not None:
			remaining_points = live_balance
		if remaining_points < total_price:
			continue
		live_reward_quota = _parse_positive_int(preview_data.get('reward_total_amount')) or (product.reward_quota * qty)

		max_rate = _max_points_per_usd()
		live_unit_usd = (live_reward_quota / qty) / QUOTA_PER_USD
		if max_rate is not None and (live_price / live_unit_usd) > max_rate:
			print(f'[INFO] {account_name}: Live price for {product.name} exceeded max points/USD; skipping')
			continue

		order_headers = _user_headers(
			domain,
			api_user,
			api_user_key=api_user_key,
			referer_path='/store',
			is_post=True,
			idempotency_key=str(uuid.uuid4()),
		)
		order_body = {
			'product_id': product.product_id,
			'quantity': str(qty),
			'expected_unit_price': str(live_price),
		}
		order_resp = await client.post('/api/store/orders', headers=order_headers, json=order_body)
		order_payload = _parse_json(order_resp, f'store order #{product.product_id}')
		if order_resp.status_code in (200, 201) and order_payload.get('success') is True:
			raw_order_data = order_payload.get('data')
			order_data: dict[str, Any] = raw_order_data if isinstance(raw_order_data, dict) else {}
			raw_nested_order = order_data.get('order')
			order_obj: dict[str, Any] = raw_nested_order if isinstance(raw_nested_order, dict) else order_data
			fulfilled_quota = _parse_positive_int(order_obj.get('reward_total_amount')) or live_reward_quota
			spent_points = _parse_positive_int(order_obj.get('total_price')) or total_price
			reward_usd = round(fulfilled_quota / QUOTA_PER_USD, 4)
			redeemed.append(
				RedeemedOrder(
					product_id=product.product_id,
					name=product.name,
					quantity=qty,
					points_spent=spent_points,
					reward_usd=reward_usd,
				)
			)
			orders_placed += 1
			remaining_points = await _fetch_point_balance(
				client, domain, api_user, api_user_key, max(0, remaining_points - spent_points)
			)
			print(
				f'[SUCCESS] {account_name}: Redeemed {qty}x {product.name} '
				f'(-{spent_points} pts, +${reward_usd:.2f}), remaining {remaining_points} pts'
			)
			continue

		err_code = str(order_payload.get('code') or '')
		if err_code in ('store_sold_out', 'price_changed', 'store_product_unavailable'):
			print(f'[WARN] {account_name}: Store order for {product.name} rejected ({err_code}); not retrying')
			continue
		redeem_error = f'积分兑换失败（{product.name}: {err_code or order_resp.status_code}）'
		break

	return redeemed, remaining_points, redeem_error


async def _monitor_activities(
	client: httpx.AsyncClient,
	*,
	account_name: str,
	domain: str,
	api_user: str,
	api_user_key: str,
	session_valid: bool,
) -> tuple[list[str], list[str]]:
	"""Monitor active red packets and free lotteries.

	Returns ``(urgent_alerts, info_notes)``.
	"""
	urgent_alerts: list[str] = []
	info_notes: list[str] = []
	headers = _user_headers(domain, api_user, api_user_key=api_user_key)

	# 1. Red packets
	try:
		rp_resp = await client.get('/api/activities/red-packets/active', headers=headers)
		rp_data = _require_ok_data(rp_resp, 'red packets')
		server_time = _parse_nonneg_int(rp_data.get('server_time')) or int(time.time())
		raw_campaigns = rp_data.get('campaigns')
		campaigns: list[Any] = raw_campaigns if isinstance(raw_campaigns, list) else []
		for campaign in campaigns:
			if not isinstance(campaign, dict):
				continue
			raw_rounds = campaign.get('rounds')
			rounds: list[Any] = raw_rounds if isinstance(raw_rounds, list) else []
			for rd in rounds:
				if not isinstance(rd, dict):
					continue
				title = str(rd.get('title') or campaign.get('title') or '红包').strip()
				status = str(rd.get('status') or '').strip().lower()
				remaining = _parse_nonneg_int(rd.get('remaining_count')) or 0
				total = _parse_nonneg_int(rd.get('total_count')) or 0
				my_claim = rd.get('my_claim')
				if status == 'open' and remaining > 0 and my_claim is None:
					max_fen = _parse_nonneg_int(rd.get('max_amount_fen')) or 0
					max_text = f'，最高 ¥{max_fen / 100:.0f}' if max_fen > 0 else ''
					if session_valid:
						urgent_alerts.append(
							f'🧧 新年红包「{title}」开放中（剩 {remaining}/{total}{max_text}），请手动领取：{domain}/red-packet'
						)
					else:
						info_notes.append(
							f'🧧 红包「{title}」开放中（剩 {remaining}/{total}，Session 失效未核实领取状态）'
						)
				elif status == 'upcoming':
					open_at = _parse_nonneg_int(rd.get('open_at')) or 0
					if 0 < open_at - server_time <= UPCOMING_RED_PACKET_WINDOW_SECONDS:
						info_notes.append(f'🧧 红包「{title}」将于 {_format_local_time(open_at)} 开放')
	except (httpx.HTTPError, NianhuaCloudError) as exc:
		print(f'[WARN] {account_name}: Red-packet monitor unavailable: {exc}')

	# 2. Free active lottery campaigns (never spend points on paid lottery)
	try:
		lot_resp = await client.get(
			'/api/lottery/campaigns',
			params={'page': '1', 'page_size': '20'},
			headers=headers,
		)
		lot_data = _require_ok_data(lot_resp, 'lottery campaigns')
		raw_items = lot_data.get('items')
		items: list[Any] = raw_items if isinstance(raw_items, list) else []
		for item in items:
			if not isinstance(item, dict):
				continue
			if str(item.get('effective_status') or '').strip().lower() != 'active':
				continue
			raw_campaign = item.get('campaign')
			lottery_campaign: dict[str, Any] = raw_campaign if isinstance(raw_campaign, dict) else {}
			entry_asset = str(lottery_campaign.get('entry_asset') or '').strip().lower()
			entry_cost = _parse_nonneg_int(lottery_campaign.get('entry_cost'))
			if entry_asset != 'free' and entry_cost != 0:
				continue
			per_user_limit = _parse_nonneg_int(lottery_campaign.get('per_user_draw_limit')) or 0
			user_draws = _parse_nonneg_int(item.get('user_draw_count')) or 0
			if per_user_limit > 0 and user_draws >= per_user_limit:
				continue
			total_limit = _parse_nonneg_int(lottery_campaign.get('total_draw_limit')) or 0
			draw_count = _parse_nonneg_int(lottery_campaign.get('draw_count')) or 0
			if total_limit > 0 and draw_count >= total_limit:
				continue
			name = str(lottery_campaign.get('name') or '免费抽奖').strip()
			restriction = str(item.get('entry_restriction') or '').strip()
			suffix = '（需充值用户）' if restriction == 'paid_customer_required' else ''
			urgent_alerts.append(f'🎰 免费抽奖「{name}」开放中{suffix}：{domain}/lottery')
	except (httpx.HTTPError, NianhuaCloudError) as exc:
		print(f'[WARN] {account_name}: Lottery monitor unavailable: {exc}')

	return urgent_alerts, info_notes


def _cookie_domain(domain: str) -> str:
	host = urlparse(domain).hostname or 'api.nianhua.cloud'
	return host


async def _open_nianhua_browser(
	account_name: str,
	domain: str,
	session_cookie: str | None = None,
	*,
	use_proxy: bool = False,
):
	"""Launch the same CloakBrowser stack used by other Turnstile providers."""
	from utils.browser import launch_login_context, load_browser_login_settings, prepare_browser_page

	settings = load_browser_login_settings(account_name, 'nianhuacloud', persist_profile=True)
	context = await launch_login_context(settings, use_proxy=use_proxy)
	if session_cookie:
		await context.add_cookies(
			[
				{
					'name': 'session',
					'value': session_cookie,
					'domain': _cookie_domain(domain),
					'path': '/',
					'httpOnly': True,
					'secure': True,
					'sameSite': 'Lax',
				}
			]
		)
	page = await context.new_page()
	await prepare_browser_page(page)
	return context, page, settings


async def _goto_nianhua_page(page, url: str, timeout_ms: int) -> None:
	from playwright.async_api import TimeoutError as PlaywrightTimeoutError

	from utils.browser import wait_for_site_ready

	for attempt in range(2):
		try:
			await page.goto(url, wait_until='domcontentloaded', timeout=timeout_ms)
			break
		except PlaywrightTimeoutError:
			if attempt:
				raise
			print(f'[WARN] NianhuaCloud page navigation timed out; retrying once ({url})')
	await wait_for_site_ready(page, timeout_ms)


async def _humanize_pointer(page) -> None:
	"""Move the pointer so the official red-packet page can record dwell/pointer events."""
	try:
		await page.mouse.move(240, 220)
		await page.wait_for_timeout(280)
		await page.mouse.move(520, 360, steps=12)
		await page.wait_for_timeout(220)
		await page.mouse.move(760, 480, steps=10)
	except Exception:
		await page.wait_for_timeout(800)


async def _visible_turnstile_box(page) -> dict | None:
	from utils.browser import turnstile_widget_box

	return await turnstile_widget_box(page, set())


async def _complete_visible_turnstile(page, timeout_ms: int) -> bool:
	"""Wait for the official Turnstile widget, clicking only if a checkbox is required.

	A premature click while the widget is still auto-verifying can escalate into an
	image challenge. Managed challenges are therefore given time to finish first.
	"""
	from utils.browser import click_turnstile_checkbox

	deadline = time.monotonic() + timeout_ms / 1000
	appear_deadline = min(deadline, time.monotonic() + 8)
	box = None
	while time.monotonic() < appear_deadline:
		box = await _visible_turnstile_box(page)
		if box is not None:
			break
		await asyncio.sleep(0.4)
	if box is None:
		return False

	auto_deadline = min(deadline, time.monotonic() + 12)
	clicked = False
	while time.monotonic() < auto_deadline:
		box = await _visible_turnstile_box(page)
		if box is None:
			return True
		await asyncio.sleep(0.8)

	box = await _visible_turnstile_box(page)
	if box is None:
		return True
	if box.get('height', 0) > 120:
		# Image-grid challenges are outside the existing checkbox solver.
		return False
	await click_turnstile_checkbox(page, box)
	clicked = True
	while time.monotonic() < deadline:
		box = await _visible_turnstile_box(page)
		if box is None:
			return True
		if box.get('height', 0) > 120:
			return False
		await asyncio.sleep(0.8)
	return clicked


async def _mint_turnstile_token(
	page,
	*,
	account_name: str,
	site_key: str,
	action: str,
) -> tuple[str | None, str | None]:
	from utils.browser import reset_turnstile_in_page, solve_turnstile_in_page

	last_error = 'Turnstile token was not obtained'
	for attempt in range(1, TURNSTILE_ATTEMPTS + 1):
		if attempt > 1:
			await asyncio.sleep(TURNSTILE_RETRY_DELAY_SECONDS)
			try:
				await page.reload(wait_until='domcontentloaded')
			except Exception as exc:
				print(f'[WARN] {account_name}: Page reload before Turnstile retry failed: {str(exc)[:80]}')
		token, turnstile_error = await solve_turnstile_in_page(
			page,
			site_key,
			action=action,
			continue_after_error=True,
		)
		if token:
			print(f'[NETWORK] {account_name}: Turnstile token minted for {action}')
			await reset_turnstile_in_page(page)
			return token, None
		last_error = turnstile_error or last_error
		print(f'[WARN] {account_name}: {last_error} (attempt {attempt}/{TURNSTILE_ATTEMPTS})')
		await reset_turnstile_in_page(page)
	return None, last_error


async def _mint_checkin_turnstile_token(
	page,
	*,
	account_name: str,
	site_key: str,
) -> tuple[str | None, str | None]:
	return await _mint_turnstile_token(
		page,
		account_name=account_name,
		site_key=site_key,
		action='checkin',
	)


async def _submit_checkin_in_page(
	page,
	*,
	domain: str,
	api_user: str,
	api_user_key: str,
	policy_revision: str,
	turnstile_token: str | None,
) -> tuple[int, dict[str, Any]]:
	from utils.browser import request_in_page

	headers = _user_headers(
		domain,
		api_user,
		api_user_key=api_user_key,
		referer_path='/activities',
		is_post=True,
		idempotency_key=f'checkin-{uuid.uuid4()}',
	)
	if turnstile_token:
		headers['X-Turnstile-Token'] = turnstile_token
	status, body = await request_in_page(
		page,
		'/api/user/checkin',
		method='POST',
		headers=_in_page_headers(headers),
		json_body={'action': 'daily', 'target_date': '', 'policy_revision': policy_revision},
	)
	return status, _parse_json_body(body, 'check-in submit', status)


async def _submit_checkin_once(
	client: httpx.AsyncClient,
	*,
	domain: str,
	api_user: str,
	api_user_key: str,
	policy_revision: str,
	turnstile_token: str | None = None,
) -> tuple[int, dict[str, Any]]:
	headers = _user_headers(
		domain,
		api_user,
		api_user_key=api_user_key,
		referer_path='/activities',
		is_post=True,
		idempotency_key=f'checkin-{uuid.uuid4()}',
	)
	if turnstile_token:
		headers['X-Turnstile-Token'] = turnstile_token
	response = await client.post(
		'/api/user/checkin',
		headers=headers,
		json={'action': 'daily', 'target_date': '', 'policy_revision': policy_revision},
	)
	return response.status_code, _parse_json(response, 'check-in submit')


async def _confirm_checkin_status(
	client: httpx.AsyncClient,
	provider_config: ProviderConfig,
	month: str,
	headers: dict[str, str],
	*,
	attempts: int = 3,
) -> tuple[bool, int | None]:
	checked_in = False
	point_balance: int | None = None
	for attempt in range(max(1, attempts)):
		response = await client.get(
			provider_config.check_in_status_path or '/api/user/checkin',
			params={'month': month},
			headers=headers,
		)
		data = _require_ok_data(response, 'check-in confirm')
		raw_stats = data.get('stats')
		stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
		checked_in = stats.get('checked_in_today') is True
		parsed_points = _parse_nonneg_int(stats.get('point_balance'))
		if parsed_points is not None:
			point_balance = parsed_points
		if checked_in or attempt + 1 >= attempts:
			break
		await asyncio.sleep(1.0)
	return checked_in, point_balance


async def _fetch_captcha_config(client: httpx.AsyncClient) -> dict[str, Any]:
	try:
		response = await client.get('/api/captcha/config', headers={'Accept': 'application/json'})
		payload = _parse_json(response, 'captcha config')
		data = payload.get('data')
		if response.status_code == 200 and payload.get('success') is True and isinstance(data, dict):
			return data
	except (httpx.HTTPError, NianhuaCloudError):
		pass
	return {}


async def _post_login_with_token(
	client: httpx.AsyncClient,
	*,
	domain: str,
	username: str,
	password: str,
	turnstile_token: str | None,
) -> str:
	headers = {
		'Accept': 'application/json',
		'Content-Type': 'application/json',
		'Origin': domain,
		'Referer': f'{domain}/login',
	}
	if turnstile_token:
		headers['X-Turnstile-Token'] = turnstile_token
	response = await client.post(
		'/api/user/login',
		headers=headers,
		json={'username': username, 'password': password, 'remember_me': True},
	)
	payload = _parse_json(response, 'login')
	if response.status_code != 200 or payload.get('success') is not True:
		code = str(payload.get('code') or payload.get('message') or response.status_code).strip()
		raise NianhuaCloudError(f'NianhuaCloud login failed ({code})')
	session = (client.cookies.get('session') or '').strip()
	if not session:
		raise NianhuaCloudError('NianhuaCloud login did not return a session cookie')
	return session


async def _login_nianhuacloud_in_browser(
	account_name: str,
	domain: str,
	username: str,
	password: str,
	site_key: str,
	*,
	use_proxy: bool,
) -> str:
	from utils.browser import request_in_page

	context = None
	try:
		context, page, settings = await _open_nianhua_browser(
			account_name,
			domain,
			session_cookie=None,
			use_proxy=use_proxy,
		)
		try:
			await context.clear_cookies()
		except Exception:
			pass
		await _goto_nianhua_page(page, f'{domain}/login', settings.wait_timeout_ms)
		token, error = await _mint_turnstile_token(
			page,
			account_name=account_name,
			site_key=site_key,
			action='login',
		)
		if not token:
			raise NianhuaCloudError(error or 'Turnstile login token was not obtained')
		headers = _in_page_headers(
			{
				'Accept': 'application/json',
				'Content-Type': 'application/json',
				'X-Turnstile-Token': token,
			}
		)
		status, body = await request_in_page(
			page,
			'/api/user/login',
			method='POST',
			headers=headers,
			json_body={'username': username, 'password': password, 'remember_me': True},
		)
		payload = _parse_json_body(body, 'login', status)
		if status != 200 or payload.get('success') is not True:
			code = str(payload.get('code') or payload.get('message') or status).strip()
			raise NianhuaCloudError(f'NianhuaCloud browser login failed ({code})')
		cookies = await context.cookies(f'{domain}/')
		session = next(
			(str(item.get('value') or '') for item in cookies if item.get('name') == 'session'),
			'',
		).strip()
		if not session:
			raise NianhuaCloudError('NianhuaCloud browser login did not return a session cookie')
		print(f'[SUCCESS] {account_name}: Logged in automatically via Turnstile')
		return session
	finally:
		if context is not None:
			await context.close()


async def _login_nianhuacloud(
	client: httpx.AsyncClient,
	*,
	account_name: str,
	domain: str,
	username: str,
	password: str,
	turnstile_required: bool,
	site_key: str,
	use_proxy: bool,
) -> str:
	captcha_config = await _fetch_captcha_config(client)
	provider = str(captcha_config.get('provider') or '').strip().lower()
	enabled = captcha_config.get('enabled') is not False and provider != 'off'
	if not enabled:
		return await _post_login_with_token(
			client,
			domain=domain,
			username=username,
			password=password,
			turnstile_token=None,
		)

	captcha_error = ''
	login_token: str | None = None
	try:
		login_token, step = await solve_nianhua_captcha(client, 'login')
		print(f'[INFO] {account_name}: Nianhua login captcha passed ({step})')
	except NianhuaCaptchaError as exc:
		captcha_error = str(exc)
		print(f'[WARN] {account_name}: Nianhua login captcha unavailable: {captcha_error}')

	if login_token:
		try:
			return await _post_login_with_token(
				client,
				domain=domain,
				username=username,
				password=password,
				turnstile_token=login_token,
			)
		except NianhuaCloudError as exc:
			lowered = str(exc).lower()
			if not any(marker in lowered for marker in ('turnstile', 'captcha')) or not (
				turnstile_required and site_key and provider != 'nianhua'
			):
				raise
			captcha_error = str(exc)
			print(f'[WARN] {account_name}: Nianhua login token rejected; trying Turnstile')

	if turnstile_required and site_key and provider != 'nianhua':
		try:
			return await _login_nianhuacloud_in_browser(
				account_name,
				domain,
				username,
				password,
				site_key,
				use_proxy=use_proxy,
			)
		except Exception as exc:
			detail = f'Nianhua: {captcha_error}; Turnstile: {exc}' if captcha_error else f'Turnstile: {exc}'
			raise NianhuaCloudError(f'NianhuaCloud login verification failed ({detail})') from exc
	raise NianhuaCloudError(
		f'NianhuaCloud login verification failed ({captcha_error or "no captcha provider available"})'
	)


async def _read_checkin_status_in_page(
	page, month: str, domain: str, api_user: str, api_user_key: str
) -> dict[str, Any]:
	from utils.browser import request_in_page

	headers = _in_page_headers(_user_headers(domain, api_user, api_user_key=api_user_key))
	status, body = await request_in_page(page, f'/api/user/checkin?month={month}', headers=headers)
	payload = _parse_json_body(body, 'check-in status', status)
	data = payload.get('data')
	if status != 200 or payload.get('success') is not True or not isinstance(data, dict):
		raise NianhuaCloudError('NianhuaCloud check-in status confirm failed')
	return data


async def _click_named_button(page, pattern: re.Pattern[str], timeout_ms: int = 15_000) -> bool:
	locator = page.get_by_role('button', name=pattern)
	deadline = time.monotonic() + timeout_ms / 1000
	while time.monotonic() < deadline:
		try:
			if await locator.count() > 0:
				await locator.first.click(timeout=8_000)
				return True
		except Exception:
			pass
		text_locator = page.get_by_text(pattern)
		try:
			if await text_locator.count() > 0:
				await text_locator.first.click(timeout=8_000)
				return True
		except Exception:
			pass
		await asyncio.sleep(0.5)
	return False


async def _claim_round_on_page(page, title: str) -> None:
	await _humanize_pointer(page)
	await page.wait_for_timeout(1_600)
	clicked = await _click_named_button(page, RED_PACKET_BUTTON_NAMES)
	if not clicked and title:
		clicked = await _click_named_button(page, re.compile(re.escape(title)))
	if not clicked:
		# Fallback: the gold circular claim control used by the official page.
		gold = page.locator('button.rounded-full').first
		try:
			await gold.click(timeout=8_000)
			clicked = True
		except Exception:
			clicked = False
	if not clicked:
		raise NianhuaCloudError('NianhuaCloud red-packet claim button was not found')
	await _complete_visible_turnstile(page, 25_000)


async def _fetch_red_packet_rounds_in_page(page, domain: str, api_user: str, api_user_key: str) -> list[dict[str, Any]]:
	from utils.browser import request_in_page

	headers = _in_page_headers(_user_headers(domain, api_user, api_user_key=api_user_key, referer_path='/red-packet'))
	status, body = await request_in_page(page, '/api/activities/red-packets/active', headers=headers)
	payload = _parse_json_body(body, 'red packets', status)
	data = payload.get('data')
	if status != 200 or payload.get('success') is not True or not isinstance(data, dict):
		raise NianhuaCloudError('NianhuaCloud red packets confirm failed')
	rounds: list[dict[str, Any]] = []
	raw_campaigns = data.get('campaigns')
	campaigns = raw_campaigns if isinstance(raw_campaigns, list) else []
	for campaign in campaigns:
		if not isinstance(campaign, dict):
			continue
		raw_rounds = campaign.get('rounds')
		for rd in raw_rounds if isinstance(raw_rounds, list) else []:
			if isinstance(rd, dict):
				rounds.append(rd)
	return rounds


def _open_unclaimed_rounds(rounds: list[dict[str, Any]]) -> list[dict[str, Any]]:
	claimable: list[dict[str, Any]] = []
	for rd in rounds:
		status = str(rd.get('status') or '').strip().lower()
		remaining = _parse_nonneg_int(rd.get('remaining_count')) or 0
		if status == 'open' and remaining > 0 and rd.get('my_claim') is None:
			claimable.append(rd)
	return claimable


async def run_nianhua_browser_actions(
	*,
	account_name: str,
	domain: str,
	session_cookie: str,
	api_user: str,
	api_user_key: str,
	site_key: str,
	policy_revision: str,
	month: str,
	need_checkin: bool,
	need_red_packet: bool,
	use_proxy: bool = False,
) -> dict[str, Any]:
	"""Complete Turnstile-gated check-in and red-packet claim in CloakBrowser.

	This reuses the same browser Turnstile solver as the other accounts in this
	script. Check-in mints a token with action ``checkin`` and submits the official
	``X-Turnstile-Token`` header. Red packets are claimed through the official page
	so the site can attach its own environment proof and ``red_packet_claim`` token.
	"""
	result: dict[str, Any] = {
		'checked_in_today': False,
		'check_in_submitted': False,
		'check_in_submission_uncertain': False,
		'point_balance': None,
		'claimed_titles': [],
		'checkin_error': None,
		'red_packet_error': None,
	}
	context = None
	try:
		context, page, settings = await _open_nianhua_browser(
			account_name,
			domain,
			session_cookie,
			use_proxy=use_proxy,
		)
		if need_checkin:
			print(f'[PROCESSING] {account_name}: Starting browser for NianhuaCloud check-in...')
			await _goto_nianhua_page(page, f'{domain}/activities', settings.wait_timeout_ms)
			if site_key:
				token, token_error = await _mint_checkin_turnstile_token(
					page, account_name=account_name, site_key=site_key
				)
				if token:
					try:
						status, payload = await _submit_checkin_in_page(
							page,
							domain=domain,
							api_user=api_user,
							api_user_key=api_user_key,
							policy_revision=policy_revision,
							turnstile_token=token,
						)
					except Exception:
						result['check_in_submission_uncertain'] = True
						raise
					if status >= 500 or status == 408:
						result['check_in_submission_uncertain'] = True
					if status not in (200, 201) or payload.get('success') is not True:
						code = str(payload.get('code') or payload.get('message') or status)
						if code == 'checkin_duplicate_day':
							result['check_in_submitted'] = True
						else:
							result['checkin_error'] = f'签到提交失败（{code}）'
					else:
						result['check_in_submitted'] = True
					confirm = await _read_checkin_status_in_page(page, month, domain, api_user, api_user_key)
					raw_stats = confirm.get('stats')
					stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
					result['checked_in_today'] = stats.get('checked_in_today') is True
					parsed_points = _parse_nonneg_int(stats.get('point_balance'))
					if parsed_points is not None:
						result['point_balance'] = parsed_points
				else:
					result['checkin_error'] = token_error or 'Turnstile token was not obtained'
			else:
				result['checkin_error'] = 'Turnstile site key is empty'

			if result['checked_in_today']:
				result['checkin_error'] = None
				result['check_in_submitted'] = True
				print(
					f'[SUCCESS] {account_name}: Daily check-in submitted and confirmed '
					f'(points={result["point_balance"]})'
				)
			elif not result['checkin_error']:
				result['checkin_error'] = '今日签到未确认'

		if need_red_packet:
			print(f'[PROCESSING] {account_name}: Starting browser for NianhuaCloud red-packet claim...')
			await _goto_nianhua_page(page, f'{domain}/red-packet', settings.wait_timeout_ms)
			rounds = await _fetch_red_packet_rounds_in_page(page, domain, api_user, api_user_key)
			for rd in _open_unclaimed_rounds(rounds):
				title = str(rd.get('title') or '红包').strip()
				try:
					await _claim_round_on_page(page, title)
				except Exception as exc:
					result['red_packet_error'] = f'红包领取未完成（{title}: {str(exc)[:80]}）'
					print(f'[WARN] {account_name}: {result["red_packet_error"]}')
					continue
				deadline = time.monotonic() + RED_PACKET_CLAIM_TIMEOUT_SECONDS
				claimed = False
				while time.monotonic() < deadline:
					confirm_rounds = await _fetch_red_packet_rounds_in_page(page, domain, api_user, api_user_key)
					matched = next((item for item in confirm_rounds if str(item.get('id')) == str(rd.get('id'))), None)
					if matched is not None and matched.get('my_claim') is not None:
						claimed = True
						raw_claim = matched.get('my_claim')
						claim = raw_claim if isinstance(raw_claim, dict) else {}
						amount = str(claim.get('amount_yuan') or '').strip()
						suffix = f' ¥{amount}' if amount else ''
						result['claimed_titles'].append(f'{title}{suffix}')
						print(f'[SUCCESS] {account_name}: Red packet claimed 「{title}」{suffix}')
						break
					await asyncio.sleep(1.5)
				if not claimed and not result['red_packet_error']:
					result['red_packet_error'] = f'红包领取未确认（{title}）'
		return result
	except Exception as exc:
		error = f'NianhuaCloud browser verification failed: {type(exc).__name__}: {str(exc)[:80]}'
		print(f'[FAILED] {account_name}: {error}')
		if need_checkin and not result['checked_in_today'] and not result['checkin_error']:
			result['checkin_error'] = error
		if need_red_packet and not result['claimed_titles'] and not result['red_packet_error']:
			result['red_packet_error'] = error
		return result
	finally:
		if context is not None:
			await context.close()


async def run_nianhuacloud_check_in(
	account: AccountConfig,
	account_name: str,
	provider_config: ProviderConfig,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
	"""Run NianhuaCloud daily check-in, red-packet claim, monitor, and store auto-redeem.

	Prefer the official Nianhua fallback captcha API, then the Turnstile browser
	path. Check-in submits at most one POST with a unique idempotency key and is
	confirmed with a subsequent GET.
	"""
	domain = provider_config.domain.rstrip('/')
	api_user_key = provider_config.api_user_key or 'X-Nianhua-User'
	cookies = _parse_cookies(account.cookies)
	session_cookie = (cookies.get('session') or '').strip() or None
	access_token = (account.access_token or '').strip() or None
	api_user = str(account.api_user or '').strip()
	login_identifier = (account.get_login_identifier() or '').strip()
	login_password = account.password or ''

	mask_tokens(session_cookie, access_token, login_password if login_password else None)

	if api_user and not re.fullmatch(r'[1-9][0-9]*', api_user):
		return False, None, _attach_error(None, 'NianhuaCloud account ID is invalid')
	has_login = bool(login_identifier and login_password)
	if not session_cookie and not (access_token and api_user) and not has_login:
		return (
			False,
			None,
			_attach_error(
				None,
				'NianhuaCloud requires a session cookie, username/password, '
				'or access_token + api_user for read-only monitor',
			),
		)

	before: dict[str, Any] | None = None
	after: dict[str, Any] | None = None
	session_valid = False
	session_expired = False
	login_error: str | None = None
	checked_in_today = False
	point_balance = 0
	checkin_submitted = False
	checkin_submission_uncertain = False
	proxy_url = get_proxy_server(use_proxy=provider_config.use_proxy)
	client_kwargs: dict[str, Any] = {
		'base_url': domain,
		'headers': {'Accept': 'application/json', 'User-Agent': USER_AGENT},
		'trust_env': False,
		'follow_redirects': False,
		'timeout': 30.0,
	}
	if proxy_url:
		client_kwargs['proxy'] = proxy_url

	try:
		async with httpx.AsyncClient(**client_kwargs) as client:

			async def fetch_session_profile(cookie: str) -> tuple[dict[str, Any] | None, int]:
				client.cookies.clear()
				client.cookies.set('session', cookie)
				response = await client.get(
					provider_config.user_info_path,
					headers={
						'Accept': 'application/json',
						'User-Agent': USER_AGENT,
						'Referer': f'{domain}/activities',
					},
				)
				if response.status_code == 200:
					return _require_ok_data(response, 'profile'), 200
				return None, response.status_code

			def apply_profile(profile: dict[str, Any]) -> None:
				nonlocal api_user, before, session_valid, session_expired
				profile_id = profile.get('id')
				if type(profile_id) is not int or profile_id <= 0:
					raise NianhuaCloudError('NianhuaCloud profile returned an invalid user ID')
				if api_user and str(profile_id) != api_user:
					raise NianhuaCloudError('NianhuaCloud session user does not match configured api_user')
				api_user = str(profile_id)
				quota, used = _parse_quota_pair(profile)
				before = {'success': True, 'quota': quota, 'used_quota': used}
				session_valid = True
				session_expired = False
				print(f'[INFO] {account_name}: Session authenticated (uid={api_user}, balance=${quota:.2f})')

			# 1. Read public site status for Turnstile and login captcha choice.
			status_resp = await client.get('/api/status')
			site_status = _require_ok_data(status_resp, 'site status')
			turnstile_required = site_status.get('turnstile_check') is not False
			turnstile_site_key = str(site_status.get('turnstile_site_key') or '').strip()

			# 2. Authenticate session cookie via GET /api/user/self (MUST omit X-Nianhua-User).
			if session_cookie:
				profile, status_code = await fetch_session_profile(session_cookie)
				if profile is not None:
					apply_profile(profile)
				elif status_code in (401, 403):
					session_expired = True
					client.cookies.clear()
					print(f'[WARN] {account_name}: Session cookie expired (HTTP {status_code})')
				else:
					raise NianhuaCloudError(f'NianhuaCloud profile check failed (HTTP {status_code})')

			# 3. Auto-login with username/password when the configured session is unusable.
			if not session_valid and has_login:
				try:
					new_session = await _login_nianhuacloud(
						client,
						account_name=account_name,
						domain=domain,
						username=login_identifier,
						password=login_password,
						turnstile_required=turnstile_required,
						site_key=turnstile_site_key,
						use_proxy=provider_config.use_proxy,
					)
					profile, status_code = await fetch_session_profile(new_session)
					if profile is None:
						raise NianhuaCloudError(f'NianhuaCloud login session was rejected (HTTP {status_code})')
					session_cookie = new_session
					apply_profile(profile)
					print(
						f'[SUCCESS] {account_name}: Auto-login succeeded '
						f'(uid={api_user}, balance=${before["quota"]:.2f})'
					)
				except (httpx.HTTPError, NianhuaCloudError) as exc:
					login_error = str(exc)
					print(f'[WARN] {account_name}: Automatic login failed: {login_error}')
					client.cookies.clear()

			if not session_valid and access_token and api_user:
				client.headers['Authorization'] = f'Bearer {access_token}'
				print(f'[INFO] {account_name}: Falling back to read-only access_token for monitoring')
			elif not session_valid and not access_token:
				detail = login_error or 'Session Cookie 已过期，请在浏览器重新登录后更新'
				return False, None, _attach_error(None, detail)

			# 4. Read daily check-in status and points balance.
			month = _current_month()
			checkin_headers = _user_headers(domain, api_user, api_user_key=api_user_key)
			checkin_resp = await client.get(
				provider_config.check_in_status_path or '/api/user/checkin',
				params={'month': month},
				headers=checkin_headers,
			)
			checkin_data = _require_ok_data(checkin_resp, 'check-in status')
			raw_stats = checkin_data.get('stats')
			stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
			checked_in_today = stats.get('checked_in_today') is True
			point_balance = _parse_nonneg_int(stats.get('point_balance'))
			if point_balance is None:
				point_balance = await _fetch_point_balance(client, domain, api_user, api_user_key, 0)

			browser_result: dict[str, Any] | None = None
			need_browser_checkin = False
			checkin_error: str | None = None
			policy_revision = str(checkin_data.get('policy_revision') or '').strip()
			checkin_enabled = checkin_data.get('enabled') is True
			need_red_packet = False

			async def submit_checkin_once(turnstile_token: str | None = None) -> tuple[bool, str | None, bool]:
				nonlocal checkin_submitted, checkin_submission_uncertain
				try:
					status_code, payload = await _submit_checkin_once(
						client,
						domain=domain,
						api_user=api_user,
						api_user_key=api_user_key,
						policy_revision=policy_revision,
						turnstile_token=turnstile_token,
					)
				except httpx.HTTPError:
					checkin_submission_uncertain = True
					raise
				if status_code in (200, 201) and payload.get('success') is True:
					checkin_submitted = True
					return True, None, False
				code = str(payload.get('code') or payload.get('message') or status_code).strip()
				if code == 'checkin_duplicate_day':
					checkin_submitted = True
					return True, None, False
				if status_code >= 500 or status_code == 408:
					checkin_submission_uncertain = True
				return False, code, _is_verification_error(code)

			if session_valid:
				try:
					peek_resp = await client.get(
						'/api/activities/red-packets/active',
						headers=_user_headers(domain, api_user, api_user_key=api_user_key, referer_path='/red-packet'),
					)
					peek_data = _require_ok_data(peek_resp, 'red packets')
					peek_rounds: list[dict[str, Any]] = []
					raw_campaigns = peek_data.get('campaigns')
					for campaign in raw_campaigns if isinstance(raw_campaigns, list) else []:
						if not isinstance(campaign, dict):
							continue
						raw_rounds = campaign.get('rounds')
						for rd in raw_rounds if isinstance(raw_rounds, list) else []:
							if isinstance(rd, dict):
								peek_rounds.append(rd)
					need_red_packet = bool(_open_unclaimed_rounds(peek_rounds))
				except (httpx.HTTPError, NianhuaCloudError) as exc:
					print(f'[WARN] {account_name}: Red-packet peek unavailable: {exc}')

			if checked_in_today:
				print(f'[SUCCESS] {account_name}: Today check-in confirmed (points={point_balance})')
			elif not session_valid:
				print(f'[INFO] {account_name}: Not checked in today; read-only monitoring cannot submit check-in')
			elif not checkin_enabled or not policy_revision or policy_revision == '0':
				checkin_error = '今日签到未开放或规则不可用'
			elif not turnstile_required:
				submitted, code, _verification_failed = await submit_checkin_once()
				if not submitted:
					checkin_error = f'签到提交失败（{code}）'
				checked_in_today, updated_pts = await _confirm_checkin_status(
					client, provider_config, month, checkin_headers
				)
				if updated_pts is not None:
					point_balance = updated_pts
				if checked_in_today:
					checkin_submitted = True
					checkin_error = None
					print(f'[SUCCESS] {account_name}: Daily check-in submitted and confirmed (points={point_balance})')
			else:
				captcha_token: str | None = None
				try:
					captcha_token, captcha_step = await solve_nianhua_captcha(client, 'checkin')
					print(f'[INFO] {account_name}: Nianhua fallback captcha passed ({captcha_step})')
				except (NianhuaCaptchaError, httpx.HTTPError) as exc:
					print(f'[WARN] {account_name}: Nianhua fallback captcha unavailable: {exc}')
				if captcha_token:
					submitted, code, verification_failed = await submit_checkin_once(captcha_token)
					if not submitted:
						checkin_error = f'签到提交失败（{code}）'
						if verification_failed and turnstile_site_key:
							need_browser_checkin = True
							print(
								f'[WARN] {account_name}: Nianhua check-in token rejected ({code}); '
								'trying Turnstile browser'
							)
					checked_in_today, updated_pts = await _confirm_checkin_status(
						client, provider_config, month, checkin_headers
					)
					if updated_pts is not None:
						point_balance = updated_pts
					if checked_in_today:
						checkin_submitted = True
						checkin_error = None
						need_browser_checkin = False
						print(
							f'[SUCCESS] {account_name}: Daily check-in submitted and confirmed (points={point_balance})'
						)
				else:
					need_browser_checkin = True

			if session_cookie and session_valid and (need_browser_checkin or need_red_packet):
				browser_result = await run_nianhua_browser_actions(
					account_name=account_name,
					domain=domain,
					session_cookie=session_cookie,
					api_user=api_user,
					api_user_key=api_user_key,
					site_key=turnstile_site_key,
					policy_revision=policy_revision,
					month=month,
					need_checkin=need_browser_checkin,
					need_red_packet=need_red_packet,
					use_proxy=provider_config.use_proxy,
				)
				if need_browser_checkin:
					checkin_submitted = bool(browser_result.get('check_in_submitted')) or checkin_submitted
					checkin_submission_uncertain = (
						checkin_submission_uncertain or browser_result.get('check_in_submission_uncertain') is True
					)
					checked_in_today = browser_result.get('checked_in_today') is True
					updated_pts = _parse_nonneg_int(browser_result.get('point_balance'))
					if updated_pts is not None:
						point_balance = updated_pts
					if checked_in_today:
						checkin_error = None
					else:
						checkin_error = str(browser_result.get('checkin_error') or checkin_error or '').strip()
						print(f'[INFO] {account_name}: Browser check-in did not confirm ({checkin_error or "unknown"})')
				claimed_titles = browser_result.get('claimed_titles') or []
				if claimed_titles:
					print(f'[SUCCESS] {account_name}: Claimed red packet(s): {", ".join(claimed_titles)}')

			# 5. Option B: Check store products and auto-redeem points -> API wallet quota.
			store_resp = await client.get(
				'/api/store/products',
				params={'page': '1', 'page_size': '50'},
				headers=_user_headers(domain, api_user, api_user_key=api_user_key, referer_path='/store'),
			)
			store_data = _require_ok_data(store_resp, 'store products')
			now_ts = int(time.time())
			eligible_products = _parse_eligible_wallet_products(
				store_data.get('products'),
				now_ts=now_ts,
				max_points_per_usd=_max_points_per_usd(),
			)

			redeemed_orders: list[RedeemedOrder] = []
			redeem_error: str | None = None
			if session_valid and eligible_products:
				redeemed_orders, point_balance, redeem_error = await _auto_redeem_store_products(
					client,
					account_name=account_name,
					domain=domain,
					api_user=api_user,
					api_user_key=api_user_key,
					point_balance=point_balance,
					eligible_products=eligible_products,
				)
			elif not session_valid and eligible_products:
				affordable = [p for p in eligible_products if point_balance >= p.price_points]
				if affordable:
					best = affordable[0]
					redeem_error = (
						f'积分 {point_balance} 已够兑换「{best.name}」({best.price_points} 积分)，'
						'但需有效 Session Cookie 才能自动下单'
					)

			# 6. Option A: Monitor red packets and free active lotteries.
			urgent_alerts, info_notes = await _monitor_activities(
				client,
				account_name=account_name,
				domain=domain,
				api_user=api_user,
				api_user_key=api_user_key,
				session_valid=session_valid,
			)

			# 7. Build concise status summary notes and re-read final balance.
			note_parts: list[str] = []
			claimed_titles = (browser_result or {}).get('claimed_titles') or []
			if claimed_titles:
				note_parts.append('已领红包 ' + '、'.join(str(title) for title in claimed_titles))
			if redeemed_orders:
				redeem_text = '、'.join(
					f'{order.quantity}×{order.name}(-{order.points_spent}分)' for order in redeemed_orders
				)
				note_parts.append(f'已兑换 {redeem_text}')

			cheapest = min(eligible_products, key=lambda p: p.price_points) if eligible_products else None
			if cheapest is not None and point_balance < cheapest.price_points:
				gap = cheapest.price_points - point_balance
				note_parts.append(f'积分 {point_balance}（距 {cheapest.name} 差 {gap} 分）')
			else:
				note_parts.append(f'积分 {point_balance}')
			note_parts.extend(info_notes)
			extra_note = '｜'.join(note_parts)

			if session_valid:
				final_resp = await client.get(
					provider_config.user_info_path,
					headers={'Accept': 'application/json', 'User-Agent': USER_AGENT, 'Referer': f'{domain}/activities'},
				)
				final_profile = _require_ok_data(final_resp, 'final profile')
				if str(final_profile.get('id')) != api_user:
					raise NianhuaCloudError('NianhuaCloud final profile does not match authenticated user')
				final_quota, final_used = _parse_quota_pair(final_profile)
				after = {
					'success': True,
					'quota': final_quota,
					'used_quota': final_used,
					'checked_in_today': checked_in_today,
					'check_in_submitted': checkin_submitted,
					'check_in_submission_uncertain': checkin_submission_uncertain,
					'extra_note': extra_note,
					'nianhuacloud': {
						'points_balance': point_balance,
						'checked_in_today': checked_in_today,
						'redeemed_orders': [order.__dict__ for order in redeemed_orders],
						'urgent_alerts': urgent_alerts,
					},
				}

			issues: list[str] = []
			if session_expired:
				detail = f'：{login_error}' if login_error else '，请更新 Cookie'
				issues.append(f'Session Cookie 已过期{detail}')
			if not checked_in_today:
				final_checkin_error = str((browser_result or {}).get('checkin_error') or checkin_error or '').strip()
				if final_checkin_error:
					issues.append(f'今日未签到（{final_checkin_error}）')
				elif turnstile_required:
					issues.append(f'今日未签到（Turnstile 未完成：{domain}/activities）')
				elif not session_valid:
					issues.append(f'今日未签到（仅只读模式，需配置有效 Session Cookie：{domain}/activities）')
				else:
					issues.append('今日签到未确认')
			if redeem_error:
				issues.append(redeem_error)
			red_packet_error = str((browser_result or {}).get('red_packet_error') or '').strip()
			if red_packet_error:
				issues.append(red_packet_error)
			issues.extend(urgent_alerts)

			summary_log = {
				'checked_in_today': checked_in_today,
				'points_balance': point_balance,
				'redeemed_count': len(redeemed_orders),
				'urgent_alerts': urgent_alerts,
				'session_valid': session_valid,
			}
			print(f'[INFO] {account_name}: NianhuaCloud summary {json.dumps(summary_log, ensure_ascii=False)}')

			if issues:
				error_msg = '｜'.join([*issues, extra_note]) if extra_note else '｜'.join(issues)
				return False, before, _attach_error(after, error_msg)

			return True, before, after

	except (httpx.HTTPError, httpx.InvalidURL, NianhuaCloudError) as exc:
		error = str(exc) if isinstance(exc, NianhuaCloudError) else f'NianhuaCloud HTTP error: {type(exc).__name__}'
		print(f'[FAILED] {account_name}: {error}')
		failure_info = dict(after) if isinstance(after, dict) else {}
		if checkin_submitted:
			failure_info['check_in_submitted'] = True
		if checkin_submission_uncertain:
			failure_info['check_in_submission_uncertain'] = True
		if checked_in_today:
			failure_info['checked_in_today'] = True
		return False, before, _attach_error(failure_info or None, error)
