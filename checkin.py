#!/usr/bin/env python3
"""
AnyRouter.top 自动签到脚本
"""

import asyncio
import base64
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import datetime
from urllib.parse import parse_qsl, quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if hasattr(sys.stdout, 'reconfigure'):
	sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, 'reconfigure'):
	sys.stderr.reconfigure(line_buffering=True)

import httpx
from cloakbrowser import launch_async
from dotenv import load_dotenv
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from utils.browser import (
	BrowserLoginResult,
	has_session_cookie,
	is_logged_in,
	launch_login_context,
	load_browser_login_settings,
	login_with_email_form,
	navigate_login_page,
	prepare_browser_page,
	read_auth_session,
	request_in_page,
	reset_aliyun_captcha_in_page,
	reset_turnstile_in_page,
	save_login_screenshot,
	solve_aliyun_captcha_in_page,
	solve_turnstile_in_page,
	take_pending_screenshots,
	verify_browser_login,
	wait_for_cookies,
	wait_for_waf_ready,
)
from utils.config import AccountConfig, AppConfig, load_accounts_config
from utils.daily_success import DailyStateError, create_daily_success_state
from utils.debug import debug_print, is_debug_enabled
from utils.free_proxy import FreeProxyRotator, load_free_proxy_config
from utils.nianhuacloud import run_nianhuacloud_check_in
from utils.notification_layout import group_account_report
from utils.notify import notify
from utils.proxy import (
	ProxyNodeAllocator,
	ProxyNodeSwitchError,
	active_proxy_node,
	get_current_mihomo_node,
	get_mihomo_nodes,
	get_playwright_proxy,
	get_proxy_server,
	probe_proxy_ip,
	switch_mihomo_node,
)
from utils.xiaobai_token_state import TokenStateError, create_xiaobai_token_state, mask_tokens

load_dotenv()

BALANCE_HASH_FILE = 'balance_hash.txt'
CAPTCHA_MAX_ATTEMPTS = 4
CHECK_IN_ERROR_KEY = 'check_in_error'
DEFAULT_CHECK_IN_TIMEZONE = 'Asia/Shanghai'
GOROUTER_TURNSTILE_ATTEMPTS = 3
GOROUTER_TURNSTILE_RETRY_DELAY_SECONDS = 8
XIAOBAI_MAX_REQUEST_ATTEMPTS = 3
XIAOBAI_RETRY_STATUS_CODES = (502, 503, 504)
XIAOBAI_BROWSER_REQUEST_TIMEOUT_SECONDS = 30
XIAOBAI_VERIFICATION_TIMEOUT_SECONDS = 75
BEARER_LOGIN_MAX_ATTEMPTS = 3
SIDRUNE_PUBLIC_SETTINGS_PATH = '/api/v1/settings/public'
SIDRUNE_WELFARE_EXCHANGE_PATH = '/api/v1/welfare/exchange/balance'
SIDRUNE_EXCHANGE_CAPTCHA_FIELDS = (
	('tencent_captcha_enabled', 'tencent'),
	('aliyun_captcha_enabled', 'aliyun'),
	('turnstile_enabled', 'turnstile'),
)
CAPTCHA_RETRY_KEYWORDS = ('验证码', 'captcha', '过期', 'expired', 'invalid code')
# SheApi 走 Cloudflare，源站短暂 502/504 时每次换新验证码图片再试，与小白分支一致。
CAPTCHA_RETRY_STATUS_CODES = XIAOBAI_RETRY_STATUS_CODES
ALREADY_CHECKED_KEYWORDS = (
	'已经签到',
	'已签到',
	'重复签到',
	'already checked',
	'already signed',
	'already claimed',
)


def format_check_in_time(now: datetime | None = None) -> str:
	"""按配置时区格式化执行时间，默认使用北京时间。"""
	timezone_name = os.getenv('CHECKIN_TIMEZONE', DEFAULT_CHECK_IN_TIMEZONE).strip() or DEFAULT_CHECK_IN_TIMEZONE
	try:
		timezone = ZoneInfo(timezone_name)
	except ZoneInfoNotFoundError:
		print(f'[WARN] Unknown CHECKIN_TIMEZONE "{timezone_name}", falling back to {DEFAULT_CHECK_IN_TIMEZONE}')
		timezone = ZoneInfo(DEFAULT_CHECK_IN_TIMEZONE)

	if now is None:
		now = datetime.now(timezone)
	elif now.tzinfo is None:
		now = now.replace(tzinfo=timezone)
	else:
		now = now.astimezone(timezone)
	return now.strftime('%Y-%m-%d %H:%M:%S')


def should_notify_every_run() -> bool:
	"""是否无条件发送每次签到汇总，默认开启。"""
	value = os.getenv('NOTIFY_EVERY_RUN', 'true').strip().lower()
	return value not in {'0', 'false', 'no', 'off'}


def are_notifications_disabled() -> bool:
	"""是否禁用外部推送通知（仍保留标准输出与作业摘要）。"""
	value = os.getenv('CHECKIN_DISABLE_NOTIFICATIONS', 'false').strip().lower()
	return value in {'1', 'true', 'yes', 'on'}


def attach_check_in_error(user_info: dict | None, error: str | None) -> dict | None:
	"""把签到接口错误附到用户信息上，避免查询余额成功后覆盖真实失败原因。"""
	if not error:
		return user_info
	result = dict(user_info) if user_info else {'success': False}
	result[CHECK_IN_ERROR_KEY] = error
	return result


def resolve_check_in_error(user_info_before: dict | None, user_info_after: dict | None) -> str:
	"""优先返回签到接口错误，再回退到前后用户信息查询错误。"""
	for user_info in (user_info_after, user_info_before):
		if not user_info:
			continue
		error = user_info.get(CHECK_IN_ERROR_KEY) or user_info.get('error')
		if error:
			return str(error)
	return 'Unknown error'


def _balance_amount(value: object) -> float:
	"""解析实际金额；缺失、布尔值和非有限数不能成为到账证据。"""
	if isinstance(value, bool) or not isinstance(value, (int, float, str)):
		raise ValueError('Missing or invalid balance')
	try:
		amount = float(value)
	except (ValueError, OverflowError):
		raise ValueError('Missing or invalid balance') from None
	if not math.isfinite(amount):
		raise ValueError('Missing or invalid balance')
	return amount


def get_available_balance(user_info: dict | None) -> float | None:
	"""只接受实际读取到的有限余额，不把缺失或无效值当成零。"""
	if not user_info or user_info.get('success') is not True:
		return None
	try:
		return _balance_amount(user_info.get('quota'))
	except ValueError:
		return None


def load_balance_hash():
	"""加载余额hash"""
	try:
		if os.path.exists(BALANCE_HASH_FILE):
			with open(BALANCE_HASH_FILE, 'r', encoding='utf-8') as f:
				return f.read().strip()
	except Exception:  # nosec B110
		pass
	return None


def save_balance_hash(balance_hash):
	"""保存余额hash"""
	try:
		with open(BALANCE_HASH_FILE, 'w', encoding='utf-8') as f:
			f.write(balance_hash)
	except Exception as e:
		print(f'Warning: Failed to save balance hash: {e}')


def generate_balance_hash(balances):
	"""生成余额数据的hash"""
	simple_balances = (
		{k: {'quota': v.get('quota'), 'used': v.get('used')} for k, v in balances.items()} if balances else {}
	)
	balance_json = json.dumps(simple_balances, sort_keys=True, separators=(',', ':'))
	return hashlib.sha256(balance_json.encode('utf-8')).hexdigest()[:16]


def parse_cookies(cookies_data):
	"""解析 cookies 数据"""
	if isinstance(cookies_data, dict):
		return cookies_data

	if isinstance(cookies_data, str):
		cookies_data = cookies_data.strip()
		if cookies_data.lower().startswith('cookie:'):
			cookies_data = cookies_data.split(':', 1)[1].strip()
		cookies_dict = {}
		for cookie in cookies_data.split(';'):
			if '=' in cookie:
				key, value = cookie.strip().split('=', 1)
				cookies_dict[key] = value
		return cookies_dict
	return {}


async def get_waf_cookies_with_browser(
	account_name: str,
	login_url: str,
	required_cookies: list[str],
	*,
	use_proxy: bool = False,
):
	"""使用浏览器获取 WAF cookies"""
	print(f'[PROCESSING] {account_name}: Starting browser to get WAF cookies...')

	launch_kwargs: dict = {'headless': True}
	proxy = get_playwright_proxy(use_proxy=use_proxy)
	if proxy:
		launch_kwargs['proxy'] = proxy
	browser = await launch_async(**launch_kwargs)

	try:
		page = await browser.new_page()
		await prepare_browser_page(page)
		print(f'[PROCESSING] {account_name}: Access login page to get initial cookies...')

		await page.goto(login_url, wait_until='domcontentloaded')
		await wait_for_waf_ready(page)

		# Cloudflare 的 cf_clearance 在挑战通过后才下发，比 DOM 就绪晚 1-2 秒，
		# 直接读会拿到空集合，所以先轮询等待。
		await wait_for_cookies(page, required_cookies)

		cookies = await page.context.cookies()

		waf_cookies = {}
		for cookie in cookies:
			cookie_name = cookie.get('name')
			cookie_value = cookie.get('value')
			if cookie_name in required_cookies and cookie_value is not None:
				waf_cookies[cookie_name] = cookie_value

		print(f'[INFO] {account_name}: Got {len(waf_cookies)} WAF cookies')

		missing_cookies = [c for c in required_cookies if c not in waf_cookies]

		if missing_cookies:
			print(f'[FAILED] {account_name}: Missing WAF cookies: {missing_cookies}')
			await browser.close()
			return None

		print(f'[SUCCESS] {account_name}: Successfully got all WAF cookies')
		await browser.close()
		return waf_cookies

	except Exception as e:
		print(f'[FAILED] {account_name}: Error occurred while getting WAF cookies: {e}')
		await browser.close()
		return None


async def login_with_credentials(
	account_name: str,
	provider_config,
	provider_name: str,
	email: str,
	password: str,
	*,
	keep_open: bool = False,
) -> BrowserLoginResult | None:
	"""使用邮箱密码通过浏览器登录，返回 cookies 与拦截到的 api user id。

	keep_open=True 时登录成功后不关闭浏览器，把 context/page 一起放进返回值，
	供 request_in_page 直接在同一个已登录页面里发请求，省掉第二次开浏览器 +
	重新过 WAF 的开销（清酒就是在第二次 goto 上超时的）。
	"""
	print(f'[PROCESSING] {account_name}: Logging in with email/password...')

	login_url = f'{provider_config.domain}{provider_config.login_path}'
	settings = load_browser_login_settings(
		account_name,
		provider_name,
		persist_profile=provider_config.persist_profile,
	)
	timeout_ms = settings.wait_timeout_ms

	debug_print(
		f'[INFO] {account_name}: Browser profile={settings.profile_dir}, '
		f'persist={settings.persist_profile}, headless={settings.headless}, '
		f'humanize={settings.humanize}, timeout={timeout_ms}ms'
	)

	print(
		f'[INFO] {account_name}: Provider proxy={"enabled" if provider_config.use_proxy else "disabled"} '
		f'({provider_name})'
	)

	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
	except Exception as e:
		print(f'[FAILED] {account_name}: Browser launch failed: {e}')
		return None

	page = None
	try:
		page = await context.new_page()
		await prepare_browser_page(page)
		await navigate_login_page(
			page,
			login_url,
			timeout_ms,
			provider=provider_name,
			account_name=account_name,
		)

		if not await is_logged_in(page):
			if await has_session_cookie(page):
				print(f'[WARN] {account_name}: Stale session cookie on login page, forcing email login')
			await save_login_screenshot(page, provider_name, account_name, 'before-email-login')
			await login_with_email_form(
				page,
				email,
				password,
				timeout_ms,
				provider=provider_name,
				account_name=account_name,
			)
		else:
			print(f'[INFO] {account_name}: Browser profile already logged in')

		console_url = f'{provider_config.domain}/console'
		user_profile = await verify_browser_login(page, console_url, timeout_ms)
		if not user_profile:
			cookies = await context.cookies()
			cookie_names = [c.get('name') for c in cookies if c.get('name')]
			print(f'[FAILED] {account_name}: Login failed - /api/user/self not verified')
			debug_print(f'[INFO] {account_name}: Current URL: {page.url}')
			debug_print(f'[INFO] {account_name}: Got cookies: {cookie_names}')
			await save_login_screenshot(page, provider_name, account_name, 'not-authenticated')
			await context.close()
			return None

		cookies = await context.cookies()
		all_cookies = {
			cookie.get('name'): cookie.get('value') for cookie in cookies if cookie.get('name') and cookie.get('value')
		}
		api_user = str(user_profile['id']) if user_profile.get('id') is not None else None
		access_token, session_id = await read_auth_session(page)

		success_msg = f'[SUCCESS] {account_name}: Login successful, got {len(all_cookies)} cookies'
		if access_token:
			success_msg += ', got access_token'
		if is_debug_enabled() and api_user:
			success_msg += f', api_user={api_user}'
		print(success_msg)
		if keep_open:
			return BrowserLoginResult(
				cookies=all_cookies,
				api_user=api_user,
				access_token=access_token,
				session_id=session_id,
				context=context,
				page=page,
			)
		await context.close()
		return BrowserLoginResult(
			cookies=all_cookies,
			api_user=api_user,
			access_token=access_token,
			session_id=session_id,
		)

	except Exception as e:
		print(f'[FAILED] {account_name}: Error during login: {e}')
		if page is not None:
			await save_login_screenshot(page, provider_name, account_name, 'login-error')
		await context.close()
		return None


def refresh_access_token(
	client,
	headers: dict,
	provider_config,
	account_name: str,
	*,
	session_id: str | None = None,
	refresh_token: str | None = None,
) -> str | None:
	"""用 HttpOnly 的 refresh cookie 换一枚新的 access_token。

	新版 NewAPI 的 access_token 只有分钟级有效期，靠 ``new_api_refresh``
	cookie 轮换。截图或 localStorage 里复制出来的 token 很快就过期，所以
	401 之后先尝试轮换，再判定账号失效。

	前端轮换时会带上 ``X-Auth-Session``（会话 sid）；服务端用它校验轮换请求
	与当前会话是否匹配，所以拿得到 sid 就一并送出。
	"""
	if not provider_config.auth_refresh_path:
		return None

	refresh_url = f'{provider_config.domain}{provider_config.auth_refresh_path}'
	refresh_headers = {k: v for k, v in headers.items() if k != 'Authorization'}
	refresh_headers['X-Requested-With'] = 'XMLHttpRequest'
	if session_id:
		refresh_headers['X-Auth-Session'] = session_id

	try:
		if refresh_token:
			response = client.post(
				refresh_url, headers=refresh_headers, json={'refresh_token': refresh_token}, timeout=30
			)
		else:
			response = client.post(refresh_url, headers=refresh_headers, timeout=30)
	except Exception as e:
		debug_print(f'[WARN] {account_name}: Token refresh request failed: {e}')
		return None

	if response.status_code != 200:
		debug_print(f'[WARN] {account_name}: Token refresh returned HTTP {response.status_code}')
		return None

	try:
		payload = response.json()
	except json.JSONDecodeError:
		debug_print(f'[WARN] {account_name}: Token refresh returned non-JSON body')
		return None

	data = payload.get('data') if isinstance(payload, dict) else None
	if not isinstance(data, dict):
		return None

	token = data.get('access_token')
	if isinstance(token, str) and token:
		print(f'[INFO] {account_name}: Refreshed access_token via {provider_config.auth_refresh_path}')
		return token
	return None


NEWAPI_QUOTA_PER_UNIT = 500000


def newapi_quota_pair(info: dict) -> tuple[float, float]:
	"""把 NewAPI 的原始额度换算成展示单位，返回 (余额, 已用)。

	部分 NewAPI 分支（如 Gemai / 哈基米）把充值额度放 ``quota``、赠送额度放
	``gift_quota``，站点钱包展示的是两者之和（即 ``total_quota``）。只读
	``quota`` 会把 243 元的余额报成 0.14 元；更糟的是签到奖励若落在赠送额度
	里，前后差值恒为 0，通知会被误判成「签到无变化」。没有 ``gift_quota``
	的站点该字段缺省为 0，行为与原来一致。
	新版分支将额度放在 ``account`` 嵌套对象中（recharge_available, grant_available, total_usage）。
	"""
	if not isinstance(info, dict):
		raise ValueError('Missing or invalid balance')
	acct = info.get('account') if isinstance(info.get('account'), dict) else {}
	quota = _balance_amount(info['quota'] if 'quota' in info else acct.get('recharge_available'))
	gift_quota = _balance_amount(info['gift_quota'] if 'gift_quota' in info else acct.get('grant_available', 0))
	used_quota = _number(info.get('used_quota') or acct.get('total_usage'))
	return (
		_balance_amount(quota + gift_quota) / NEWAPI_QUOTA_PER_UNIT,
		round(used_quota / NEWAPI_QUOTA_PER_UNIT, 2),
	)


def get_user_info(client, headers, user_info_url: str, *, api_user_key: str | None = None):
	"""获取用户信息。

	AnyRouter 的 ``/api/user/self`` 偶尔会因为 ``new-api-user`` 过期或 WAF
	刚刷新而返回 401，但同一组 session 仍然可以正常签到。先按浏览器请求
	补上 XHR 标记；遇到 401 时再用 session-only 请求重试，避免把有效签到误报
	为账号失效。
	"""
	request_headers = {**headers, 'X-Requested-With': 'XMLHttpRequest'}
	header_variants = [request_headers]
	if api_user_key and api_user_key in request_headers:
		header_variants.append({k: v for k, v in request_headers.items() if k != api_user_key})

	last_status = None
	try:
		for attempt, variant in enumerate(header_variants):
			response = client.get(user_info_url, headers=variant, timeout=30)
			last_status = response.status_code

			if response.status_code == 200:
				data = response.json()
				if data.get('success') or data.get('code') == 0:
					user_data = data.get('data', {})
					if 'balance' in user_data and 'quota' not in user_data:
						quota = _balance_amount(user_data['balance'])
						used_quota = round(float(user_data.get('frozen_balance', 0.0)), 2)
					else:
						quota, used_quota = newapi_quota_pair(user_data)
					return {
						'success': True,
						'quota': quota,
						'used_quota': used_quota,
						'display': f':money: Current balance: ${round(quota, 2)}, Used: ${used_quota}',
					}

			# 401/403 时继续尝试 session-only 头；其它错误没有必要重复请求。
			if response.status_code not in (401, 403) or attempt == len(header_variants) - 1:
				break

		return {'success': False, 'error': f'Failed to get user info: HTTP {last_status}'}
	except Exception as e:
		return {'success': False, 'error': f'Failed to get user info: {str(e)[:50]}...'}


async def prepare_cookies(account_name: str, provider_config, user_cookies: dict) -> dict | None:
	"""准备请求所需的 cookies（可能包含 WAF cookies）"""
	waf_cookies = {}

	if provider_config.needs_waf_cookies():
		login_url = f'{provider_config.domain}{provider_config.login_path}'
		waf_cookies = await get_waf_cookies_with_browser(
			account_name,
			login_url,
			provider_config.waf_cookie_names,
			use_proxy=provider_config.use_proxy,
		)
		if not waf_cookies:
			print(f'[FAILED] {account_name}: Unable to get WAF cookies')
			return None
	else:
		print(f'[INFO] {account_name}: Bypass WAF not required, using user cookies directly')

	return {**waf_cookies, **user_cookies}


def parse_check_in_result(account_name: str, status_code: int, body: str) -> tuple[bool, str | None]:
	"""解析签到响应，同时保留失败原因供通知使用。"""
	print(f'[RESPONSE] {account_name}: Response status code {status_code}')

	if status_code != 200:
		error_msg = _response_message(body)
		if any(keyword in error_msg.lower() for keyword in ALREADY_CHECKED_KEYWORDS):
			print(f'[SUCCESS] {account_name}: Already checked in today')
			return True, None
		error = f'Check-in failed - HTTP {status_code}'
		print(f'[FAILED] {account_name}: {error}')
		return False, error

	try:
		result = json.loads(body)
	except json.JSONDecodeError:
		if 'success' in body.lower():
			print(f'[SUCCESS] {account_name}: Check-in successful!')
			return True, None
		error = 'Check-in failed - Invalid response format'
		print(f'[FAILED] {account_name}: {error}')
		return False, error

	if result.get('ret') == 1 or result.get('code') == 0 or result.get('success'):
		print(f'[SUCCESS] {account_name}: Check-in successful!')
		return True, None

	error_msg = str(result.get('msg', result.get('message', 'Unknown error')))
	if any(keyword in error_msg.lower() for keyword in ALREADY_CHECKED_KEYWORDS):
		print(f'[SUCCESS] {account_name}: Already checked in today')
		return True, None

	error = f'Check-in failed - {error_msg}'
	print(f'[FAILED] {account_name}: {error}')
	return False, error


def parse_check_in_response(account_name: str, status_code: int, body: str) -> bool:
	"""兼容旧调用方，只返回签到是否成功。"""
	success, _ = parse_check_in_result(account_name, status_code, body)
	return success


def is_checked_in_status(payload: object) -> bool:
	"""兼容不同 Bearer API 的今日签到状态字段。"""
	return isinstance(payload, dict) and bool(
		payload.get('checked_today') or payload.get('checked_in_today') or payload.get('checked_in') is True
	)


def _response_message(body: str) -> str:
	"""提取签到接口错误信息，兼容 JSON 和纯文本响应。"""
	try:
		payload = json.loads(body)
	except json.JSONDecodeError:
		return body.strip()

	if isinstance(payload, dict):
		return str(payload.get('message') or payload.get('msg') or payload.get('error') or body)
	return body


def _rotation_response_data(response, action: str) -> dict:
	if response.status_code != 200:
		raise ValueError(f'{action} failed - HTTP {response.status_code}; no retry')
	try:
		payload = response.json()
	except ValueError:
		raise ValueError(f'{action} returned invalid JSON; no retry') from None
	data = payload.get('data') if isinstance(payload, dict) and payload.get('code') == 0 else None
	if not isinstance(data, dict):
		raise ValueError(f'{action} returned invalid response data; no retry')
	return data


def execute_captcha_check_in_result(
	client, account_name: str, provider_config, headers: dict
) -> tuple[bool, str | None]:
	"""执行需要 base64Captcha 图片验证码的签到，并返回明确错误。"""
	try:
		from captcha_ocr.base64_captcha import solve_data_url
	except Exception as exc:
		error = f'CAPTCHA OCR is unavailable: {exc}'
		print(f'[FAILED] {account_name}: {error}')
		return False, error

	checkin_headers = headers.copy()
	checkin_headers.update({'Accept': 'application/json, text/plain, */*', 'X-Requested-With': 'XMLHttpRequest'})
	captcha_url = f'{provider_config.domain}{provider_config.captcha_path}'
	sign_in_url = f'{provider_config.domain}{provider_config.sign_in_path}'

	for attempt in range(1, CAPTCHA_MAX_ATTEMPTS + 1):
		try:
			captcha_response = client.get(captcha_url, headers=checkin_headers, timeout=30)
			if captcha_response.status_code != 200:
				error = f'CAPTCHA request failed - HTTP {captcha_response.status_code}'
				if captcha_response.status_code in CAPTCHA_RETRY_STATUS_CODES and attempt < CAPTCHA_MAX_ATTEMPTS:
					print(f'[WARN] {account_name}: {error}; retrying ({attempt}/{CAPTCHA_MAX_ATTEMPTS})')
					time.sleep(attempt)
					continue
				print(f'[FAILED] {account_name}: {error}')
				return False, error
			captcha_payload = captcha_response.json()
			captcha_data = captcha_payload.get('data', captcha_payload) if isinstance(captcha_payload, dict) else {}
			captcha_id = str(captcha_data.get('captcha_id') or '')
			image = str(captcha_data.get('image') or '')
			if not captcha_id or not image:
				error = 'CAPTCHA response has no captcha_id/image'
				print(f'[FAILED] {account_name}: {error}')
				return False, error

			result = solve_data_url(image)
			if not result.text:
				print(f'[WARN] {account_name}: CAPTCHA OCR returned no text, refreshing image')
				continue
			if not result.exact and attempt < CAPTCHA_MAX_ATTEMPTS:
				print(f'[WARN] {account_name}: CAPTCHA OCR uncertain ({result.text}), refreshing image')
				continue

			print(
				f'[NETWORK] {account_name}: Submitting CAPTCHA check-in '
				f'({attempt}/{CAPTCHA_MAX_ATTEMPTS}, exact={result.exact})'
			)
			response = client.post(
				sign_in_url,
				json={'captcha_id': captcha_id, provider_config.captcha_code_key: result.text},
				headers=checkin_headers,
				timeout=30,
			)
			body = response.text
			message = _response_message(body)
			if any(keyword in message.lower() for keyword in ALREADY_CHECKED_KEYWORDS):
				print(f'[SUCCESS] {account_name}: Already checked in today')
				return True, None
			if response.status_code == 200:
				try:
					payload = response.json()
				except json.JSONDecodeError:
					payload = None
				if isinstance(payload, dict) and (
					payload.get('success') or payload.get('code') == 0 or payload.get('ret') == 1
				):
					print(f'[SUCCESS] {account_name}: Check-in successful!')
					return True, None
			if any(keyword in message.lower() for keyword in CAPTCHA_RETRY_KEYWORDS):
				print(f'[WARN] {account_name}: CAPTCHA rejected ({message[:120]}), refreshing image')
				continue
			# 已提交的验证码在网关错误时不会被服务端消费，下一轮换新图片即可。
			if response.status_code in CAPTCHA_RETRY_STATUS_CODES and attempt < CAPTCHA_MAX_ATTEMPTS:
				print(
					f'[WARN] {account_name}: Check-in returned HTTP {response.status_code}; '
					f'retrying with a new CAPTCHA ({attempt}/{CAPTCHA_MAX_ATTEMPTS})'
				)
				time.sleep(attempt)
				continue
			error = f'Check-in failed - {message[:120]}'
			print(f'[FAILED] {account_name}: {error}')
			return False, error
		except (httpx.HTTPError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
			print(f'[WARN] {account_name}: CAPTCHA attempt {attempt} failed - {str(exc)[:120]}')

	error = f'CAPTCHA check-in failed after {CAPTCHA_MAX_ATTEMPTS} attempts'
	print(f'[FAILED] {account_name}: {error}')
	return False, error


def execute_captcha_check_in(client, account_name: str, provider_config, headers: dict) -> bool:
	"""兼容旧调用方，只返回验证码签到是否成功。"""
	success, _ = execute_captcha_check_in_result(client, account_name, provider_config, headers)
	return success


def parse_user_info_response(status_code: int, body: str) -> dict:
	"""解析 /api/user/self 响应，提取余额。"""
	if status_code != 200:
		return {'success': False, 'error': f'Failed to get user info: HTTP {status_code}'}

	try:
		data = json.loads(body)
	except json.JSONDecodeError:
		return {'success': False, 'error': 'Failed to get user info: invalid JSON'}

	if not isinstance(data, dict):
		return {'success': False, 'error': 'Failed to get user info: invalid response data'}
	if not data.get('success'):
		return {'success': False, 'error': f'Failed to get user info: {data.get("message", "unknown")}'}

	info = data.get('data')
	if not isinstance(info, dict):
		return {'success': False, 'error': 'Failed to get user info: missing or invalid balance'}
	try:
		quota, used_quota = newapi_quota_pair(info)
	except ValueError:
		return {'success': False, 'error': 'Failed to get user info: missing or invalid balance'}
	return {
		'success': True,
		'quota': quota,
		'used_quota': used_quota,
		'user_id': info.get('id'),
		'username': info.get('username'),
		'display_name': info.get('display_name'),
		'display': f':money: Current balance: ${round(quota, 2)}, Used: ${used_quota}',
	}


def parse_gorouter_refresh_response(status_code: int, body: str) -> tuple[str | None, str | None, str | None]:
	"""解析 GoRouter/NewAPI 的 refresh 响应，不输出任何认证值。"""
	if status_code != 200:
		return None, None, f'Auth refresh failed - HTTP {status_code}'

	try:
		payload = json.loads(body)
	except json.JSONDecodeError:
		return None, None, 'Auth refresh failed - invalid JSON'

	if not isinstance(payload, dict) or not payload.get('success'):
		message = payload.get('message', 'unknown error') if isinstance(payload, dict) else 'invalid response'
		return None, None, f'Auth refresh failed - {message}'

	data = payload.get('data')
	if not isinstance(data, dict):
		return None, None, 'Auth refresh failed - missing response data'

	access_token = data.get('access_token')
	if not isinstance(access_token, str) or not access_token:
		return None, None, 'Auth refresh failed - missing access token'

	session = data.get('session')
	session_id = session.get('sid') if isinstance(session, dict) else None
	if not isinstance(session_id, str) or not session_id:
		session_id = None
	return access_token, session_id, None


def parse_gorouter_checkin_status(status_code: int, body: str) -> tuple[bool, str | None]:
	"""读取 GoRouter 签到状态，只有嵌套 stats 标志为 true 才确认成功。"""
	if status_code != 200:
		return False, f'Check-in status failed - HTTP {status_code}'

	try:
		payload = json.loads(body)
	except json.JSONDecodeError:
		return False, 'Check-in status failed - invalid JSON'

	if not isinstance(payload, dict) or not payload.get('success'):
		message = payload.get('message', 'unknown error') if isinstance(payload, dict) else 'invalid response'
		return False, f'Check-in status failed - {message}'

	data = payload.get('data')
	stats = data.get('stats') if isinstance(data, dict) else None
	if not isinstance(stats, dict) or 'checked_in_today' not in stats:
		return False, 'Check-in status failed - missing checked_in_today'

	return stats.get('checked_in_today') is True, None


def parse_newapi_turnstile_settings(status_code: int, body: str) -> tuple[bool | None, str, str | None]:
	"""Parse NewAPI ``GET /api/status`` Turnstile flags.

	Returns ``(required, site_key, error)``. ``required`` is None when the
	payload does not include a boolean ``turnstile_check``. ``error`` is set for
	unreadable responses and when Turnstile is enabled without a site key.
	"""
	if status_code != 200:
		return None, '', f'Public site status failed - HTTP {status_code}'

	try:
		payload = json.loads(body)
	except json.JSONDecodeError:
		return None, '', 'Public site status failed - invalid JSON'

	data = payload.get('data') if isinstance(payload, dict) and payload.get('success') is True else None
	if not isinstance(data, dict):
		return None, '', 'Public site status failed - invalid response'

	required = data.get('turnstile_check')
	if not isinstance(required, bool):
		return None, '', None

	site_key = data.get('turnstile_site_key')
	key = site_key.strip() if isinstance(site_key, str) else ''
	if required and not key:
		return True, '', 'Turnstile is enabled but the site key is missing'
	return required, key, None


def parse_gorouter_checkin_result(status_code: int, body: str) -> tuple[bool, bool, str | None]:
	"""解析 ``POST /api/user/checkin`` 结果，返回 (成功, 需要重试 Turnstile, 错误)。

	NewAPI 的 Turnstile 中间件在校验失败时也返回 HTTP 200，只把 ``success``
	置 false 并在 message 里写 Turnstile，所以必须看 message 而不是状态码。
	"""
	try:
		payload = json.loads(body)
	except json.JSONDecodeError:
		return False, False, f'Check-in failed - HTTP {status_code} invalid JSON'

	if not isinstance(payload, dict):
		return False, False, f'Check-in failed - HTTP {status_code} invalid response'

	message = str(payload.get('message') or '')
	if payload.get('success'):
		data = payload.get('data')
		awarded = data.get('quota_awarded') if isinstance(data, dict) else None
		if isinstance(awarded, (int, float)):
			print(f'[REWARD] Check-in awarded ${round(float(awarded) / NEWAPI_QUOTA_PER_UNIT, 2)}')
		return True, False, None

	# 与前端 shouldTriggerTurnstile 一致：只有 Turnstile 相关失败才值得换 token 重试。
	if 'Turnstile' in message:
		return False, True, f'Check-in failed - {message}'
	if status_code != 200:
		return False, False, f'Check-in failed - HTTP {status_code} {message or "unknown error"}'
	return False, False, f'Check-in failed - {message or "unknown error"}'


def unwrap_api_data(payload: object) -> object:
	"""兼容直接响应与 ``{code: 0, data: ...}`` 包装。"""
	if isinstance(payload, dict) and payload.get('code') == 0 and 'data' in payload:
		return payload['data']
	return payload


def _number(value: object, default: float = 0.0) -> float:
	try:
		return float(value)  # type: ignore[arg-type]
	except (TypeError, ValueError):
		return default


def parse_sub2api_profile_response(status_code: int, body: str) -> dict:
	"""解析 Sub2API ``/api/v1/user/profile`` 响应。"""
	if status_code != 200:
		return {'success': False, 'error': f'Failed to get user info: HTTP {status_code}'}

	try:
		payload = json.loads(body)
	except json.JSONDecodeError:
		if '/_guard/auto.js' in body:
			return {'success': False, 'error': 'Failed to get user info: SafeLine WAF challenge intercepted'}
		return {'success': False, 'error': 'Failed to get user info: invalid JSON'}

	if isinstance(payload, dict) and payload.get('code') not in (None, 0):
		return {'success': False, 'error': payload.get('message', 'Failed to get user info')}

	info = unwrap_api_data(payload)
	if not isinstance(info, dict):
		return {'success': False, 'error': 'Failed to get user info: invalid response data'}

	try:
		quota = _balance_amount(info.get('balance'))
	except ValueError:
		return {'success': False, 'error': 'Failed to get user info: missing or invalid balance'}
	used_quota = round(
		_number(
			info.get(
				'used_balance',
				info.get('used_quota', info.get('total_used', info.get('total_spent', 0))),
			)
		),
		4,
	)
	return {
		'success': True,
		'quota': quota,
		'used_quota': used_quota,
		'display': f':money: Current balance: ${quota:.4f}, Used: ${used_quota:.4f}',
	}


def _sidrune_exchange_captcha_providers(client, provider_config) -> tuple[list[str] | None, str | None]:
	"""读取 Sidrune 公开配置，确认福利兑换是否启用了交互式人机验证。"""
	try:
		response = client.get(
			f'{provider_config.domain}{SIDRUNE_PUBLIC_SETTINGS_PATH}',
			timeout=30,
		)
	except httpx.HTTPError as exc:
		return (
			None,
			f'Sidrune public settings unavailable - {type(exc).__name__}; no exchange submitted; no retry',
		)
	if response.status_code != 200:
		return (
			None,
			f'Sidrune public settings unavailable - HTTP {response.status_code}; no exchange submitted; no retry',
		)
	try:
		payload = response.json()
	except ValueError:
		return None, 'Sidrune public settings invalid JSON; no exchange submitted; no retry'
	data = unwrap_api_data(payload)
	if (
		not isinstance(payload, dict)
		or type(payload.get('code')) is not int
		or payload['code'] != 0
		or not isinstance(data, dict)
	):
		return None, 'Sidrune public settings invalid response; no exchange submitted; no retry'
	enabled = [label for field, label in SIDRUNE_EXCHANGE_CAPTCHA_FIELDS if data.get(field) is True]
	return enabled, None


def exchange_sidrune_welfare_balance(
	client,
	account_name: str,
	provider_config,
	headers: dict,
	profile: dict,
	*,
	exchange_only: bool = False,
) -> str | None:
	"""把已解锁且满足门槛的 Sidrune 福利余额兑换到钱包。"""
	if profile.get('exchange_unlocked') is not True:
		print(f'[INFO] {account_name}: Sidrune welfare exchange is not unlocked; skipping')
		return None

	threshold = profile.get('exchange_spending_threshold', 0)
	if (
		isinstance(threshold, bool)
		or not isinstance(threshold, (int, float))
		or not math.isfinite(threshold)
		or threshold < 0
	):
		return 'Sidrune welfare exchange spending gate is invalid; no exchange submitted'
	if threshold > 0 and profile.get('exchange_spending_met') is not True:
		print(f'[INFO] {account_name}: Sidrune welfare exchange spending gate is not met; skipping')
		return None

	amount = profile.get('balance')
	if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount < 0:
		return 'Sidrune welfare balance is invalid; no exchange submitted'
	if amount == 0:
		print(f'[INFO] {account_name}: Sidrune welfare balance is empty; skipping exchange')
		return None

	captcha_providers, settings_error = _sidrune_exchange_captcha_providers(client, provider_config)
	if settings_error:
		return settings_error
	if captcha_providers:
		providers_text = ', '.join(captcha_providers)
		if exchange_only:
			return (
				f'Sidrune welfare exchange requires interactive captcha ({providers_text}); '
				'manual exchange required; no retry'
			)
		print(
			f'[INFO] {account_name}: Sidrune welfare exchange requires interactive captcha '
			f'({providers_text}); skipping auto-exchange'
		)
		return None

	response = client.post(
		f'{provider_config.domain}{SIDRUNE_WELFARE_EXCHANGE_PATH}',
		headers=headers,
		json={'amount': amount},
		timeout=30,
	)
	if response.status_code != 200:
		return f'Sidrune welfare exchange failed - HTTP {response.status_code}; no retry'
	try:
		payload = response.json()
	except ValueError:
		return 'Sidrune welfare exchange failed - invalid JSON response; no retry'
	if not isinstance(payload, dict) or type(payload.get('code')) is not int or payload['code'] != 0:
		return 'Sidrune welfare exchange rejected or returned invalid response; no retry'
	if payload.get('success') is False:
		return 'Sidrune welfare exchange rejected by API; no retry'
	print(f'[SUCCESS] {account_name}: Exchanged Sidrune welfare balance ${amount:.8f} to wallet')
	return None


def _sub2api_token_result(response, account_name: str) -> tuple[str | None, str | None, str | None]:
	"""解析 Bearer 登录/刷新响应，并返回可用于通知的认证错误。"""
	try:
		payload = response.json()
	except ValueError:
		error = _xiaobai_auth_error(response, 'Authentication')
		print(f'[FAILED] {account_name}: {error}')
		return None, None, error

	if response.status_code != 200:
		error = _xiaobai_auth_error(response, 'Authentication')
		print(f'[FAILED] {account_name}: {error}')
		return None, None, error

	data = unwrap_api_data(payload)
	if not isinstance(data, dict):
		error = 'Authentication response has no token data'
		print(f'[FAILED] {account_name}: {error}')
		return None, None, error
	if data.get('requires_2fa'):
		error = 'This Sub2API account requires 2FA; use refresh_token instead'
		print(f'[FAILED] {account_name}: {error}')
		return None, None, error

	access_token = data.get('access_token')
	refresh_token = data.get('refresh_token')
	access_token = access_token if isinstance(access_token, str) and access_token else None
	refresh_token = refresh_token if isinstance(refresh_token, str) and refresh_token else None
	if not access_token:
		error = 'Authentication response has no usable access token'
		print(f'[FAILED] {account_name}: {error}')
		return None, refresh_token, error
	mask_tokens(access_token, refresh_token)
	return access_token, refresh_token, None


def _sub2api_token_from_response(response, account_name: str) -> tuple[str | None, str | None]:
	"""兼容旧调用方，只返回 access_token 和 refresh_token。"""
	access_token, refresh_token, _ = _sub2api_token_result(response, account_name)
	return access_token, refresh_token


def _sub2api_refresh_token(
	client, account_name: str, provider_config, refresh_token: str
) -> tuple[str | None, str | None, str | None]:
	if not provider_config.auth_refresh_path:
		return None, None, 'Authentication refresh path is not configured'
	response = client.post(
		f'{provider_config.domain}{provider_config.auth_refresh_path}',
		json={'refresh_token': refresh_token},
		timeout=30,
	)
	return _sub2api_token_result(response, account_name)


def _xiaobai_response_data(response, account_name: str, action: str) -> tuple[dict | None, str | None]:
	"""Parse Xiaobai results without hiding HTTP errors behind JSON parse errors."""
	try:
		payload = response.json()
	except ValueError:
		content_type = getattr(response, 'headers', {}).get('content-type', 'unknown')
		error = f'{action} failed - HTTP {response.status_code}, non-JSON response ({content_type})'
		print(f'[FAILED] {account_name}: {error}')
		return None, error

	if response.status_code != 200:
		# Do not echo untrusted response bodies, which may contain credentials.
		error = f'{action} failed - HTTP {response.status_code}'
		print(f'[FAILED] {account_name}: {error}')
		return None, error
	if isinstance(payload, dict) and payload.get('ok') is False:
		error = f'{action} failed - API reported ok=false'
		print(f'[FAILED] {account_name}: {error}')
		return None, error

	data = payload.get('data') if isinstance(payload, dict) and 'data' in payload else unwrap_api_data(payload)
	if not isinstance(data, dict):
		error = f'{action} returned invalid response data'
		print(f'[FAILED] {account_name}: {error}')
		return None, error
	return data, None


def _xiaobai_auth_error(response, action: str) -> str:
	"""Report status, response type and a bounded machine code, never a body."""
	try:
		payload = response.json()
	except ValueError:
		content_type = getattr(response, 'headers', {}).get('content-type', 'unknown')
		return f'{action} failed - HTTP {response.status_code}, non-JSON response ({content_type}); check the API path'
	code = payload.get('reason') or payload.get('code') if isinstance(payload, dict) else None
	known_codes = {'TOKEN_EXPIRED', 'INVALID_TOKEN', 'REFRESH_TOKEN_INVALID', 'REFRESH_TOKEN_EXPIRED', 'UNAUTHORIZED'}
	suffix = f' ({code})' if isinstance(code, str) and code in known_codes else ''
	hint = "; update this account's login tokens" if response.status_code == 401 else ''
	return f'{action} failed - HTTP {response.status_code}{suffix}{hint}'


def _xiaobai_page_data(status_code: int, body: str, action: str) -> dict:
	"""Parse the browser contract without putting server messages or tokens in logs."""
	if status_code != 200:
		raise TokenStateError(f'{action} failed - HTTP {status_code}')
	try:
		payload = json.loads(body)
	except ValueError:
		raise TokenStateError(f'{action} returned non-JSON data') from None
	if not isinstance(payload, dict) or payload.get('ok') is False or payload.get('code') not in (None, 0):
		raise TokenStateError(f'{action} rejected by the API')
	data = payload.get('data')
	if not isinstance(data, dict):
		raise TokenStateError(f'{action} returned invalid response data')
	return data


async def _run_xiaobai_check_in_in_page(
	account_name: str,
	provider_config,
	access_token: str,
	*,
	expected_user_id: str,
	user_info_before: dict | None = None,
) -> tuple[bool, dict | None, dict | None]:
	"""Keep the account-bound challenge, one submission and confirmation in one browser."""
	context = page = None
	submitted = False
	phase = 'not_submitted'
	headers = {
		'Accept': 'application/json',
		'Content-Type': 'application/json',
		'Authorization': f'Bearer {access_token}',
	}

	async def request(path, **kwargs):
		# In-page fetch otherwise has no independent deadline.
		if page is None:
			raise TokenStateError('Browser page is unavailable; no request submitted')
		return await asyncio.wait_for(
			request_in_page(page, path, headers=headers, **kwargs),
			timeout=XIAOBAI_BROWSER_REQUEST_TIMEOUT_SECONDS,
		)

	async def reset_verification():
		if page is not None:
			await asyncio.wait_for(reset_turnstile_in_page(page), timeout=5)

	async def read_profile():
		status_code, body = await request(provider_config.user_info_path)
		data = _xiaobai_page_data(status_code, body, 'Browser authentication')
		if not data.get('id') or str(data['id']) != expected_user_id:
			raise TokenStateError('Browser authentication returned a different user identity')
		profile = parse_sub2api_profile_response(status_code, body)
		return profile if get_available_balance(profile) is not None else None

	try:
		settings = load_browser_login_settings(account_name, provider_config.name, persist_profile=False)
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
		page = await context.new_page()
		await prepare_browser_page(page)
		await page.goto(
			f'{provider_config.domain}/checkin/', wait_until='domcontentloaded', timeout=settings.wait_timeout_ms
		)
		await wait_for_waf_ready(page, settings.wait_timeout_ms)
		user_info_before = await read_profile() or user_info_before
		for attempt in range(1, GOROUTER_TURNSTILE_ATTEMPTS + 1):
			if attempt > 1:
				await asyncio.sleep(GOROUTER_TURNSTILE_RETRY_DELAY_SECONDS)
				await page.reload(wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
				await wait_for_waf_ready(page, settings.wait_timeout_ms)
			# cData belongs to the latest account status; never reuse it across retries.
			status_code, body = await request(provider_config.check_in_status_path)
			status = _xiaobai_page_data(status_code, body, 'Check-in status request')
			if status.get('signedToday') is True:
				print(f'[SUCCESS] {account_name}: Already checked in today')
				return (
					True,
					user_info_before,
					{
						**(user_info_before or {'success': False}),
						'signedToday': True,
						'check_in_phase': 'already_confirmed',
						'check_in_submitted': False,
					},
				)
			if status.get('signedToday') is not False:
				raise TokenStateError('Daily check-in status is unavailable; no check-in submitted')
			config = status.get('config')
			if not isinstance(config, dict) or config.get('enabled') is not True:
				raise TokenStateError('Daily check-in is disabled or unavailable; no check-in submitted')
			verification = status.get('verification')
			if (
				not isinstance(verification, dict)
				or verification.get('configured') is not True
				or any(
					not isinstance(verification.get(key), str) or not verification[key].strip()
					for key in ('siteKey', 'cData')
				)
				or (verification.get('action') is not None and not isinstance(verification['action'], str))
			):
				raise TokenStateError('签到安全验证配置不可用，签到未提交；需网页确认')
			try:
				# Include api.js loading in the deadline, not only widget polling.
				token, verification_error = await asyncio.wait_for(
					solve_turnstile_in_page(
						page, verification['siteKey'], action=verification.get('action'), c_data=verification['cData']
					),
					timeout=XIAOBAI_VERIFICATION_TIMEOUT_SECONDS,
				)
			except TimeoutError:
				raise TokenStateError('验证码加载超时，签到未提交；需网页确认') from None
			if isinstance(token, str) and token:
				mask_tokens(token)
				break
			await reset_verification()
			stalled = verification_error in (
				'Turnstile widget did not become interactive',
				'Turnstile challenge stalled after click',
			)
			# Only local widget stalls may retry. Do not echo arbitrary render errors.
			reason = verification_error if stalled else 'Turnstile verification failed'
			if not stalled or attempt == GOROUTER_TURNSTILE_ATTEMPTS:
				raise TokenStateError(f'验证码未完成，签到未提交；需网页确认 ({reason})')
			print(f'[WARN] {account_name}: {reason} ({attempt}/{GOROUTER_TURNSTILE_ATTEMPTS})')

		print(f'[NETWORK] {account_name}: Submitting Xiaobai check-in with browser verification')
		submitted, phase = True, 'submitted_unconfirmed'
		try:
			status_code, body = await request(
				provider_config.sign_in_path, method='POST', json_body={'turnstileToken': token}
			)
		except Exception as exc:
			status_code, body = 0, ''
			print(f'[WARN] {account_name}: Check-in submission {type(exc).__name__}; confirming without replay')
		try:
			payload = json.loads(body)
		except ValueError:
			payload = None
		if 400 <= status_code < 500 or (
			status_code == 200 and isinstance(payload, dict) and payload.get('ok') is False
		):
			phase = 'submission_rejected'
			raise TokenStateError(f'签到被站点拒绝，未重复提交 (HTTP {status_code})')
		# A response/timeout alone cannot prove credit. Confirm only with bounded GETs.
		last_error = 'Daily check-in has not been confirmed by signedToday'
		for confirmation in range(XIAOBAI_MAX_REQUEST_ATTEMPTS):
			if confirmation:
				await asyncio.sleep(2)
			status_code = 0
			try:
				status_code, body = await request(provider_config.check_in_status_path)
				status = _xiaobai_page_data(status_code, body, 'Check-in confirmation')
			except TokenStateError as exc:
				last_error = str(exc)
			except Exception as exc:
				last_error = f'Check-in confirmation failed - {type(exc).__name__}'
			else:
				if status.get('signedToday') is True:
					try:
						after = await read_profile()
					except Exception as exc:
						print(f'[WARN] {account_name}: Post-check-in balance unavailable - {type(exc).__name__}')
						after = None
					print(f'[SUCCESS] {account_name}: Xiaobai check-in confirmed by signedToday')
					return (
						True,
						user_info_before,
						{
							**(after or {'success': False}),
							'signedToday': True,
							'check_in_phase': 'confirmed',
							'check_in_submitted': True,
						},
					)
			if status_code in (401, 403, 429):
				break
		raise TokenStateError(f'签到已提交但结果未确认；未重复提交 ({last_error})')
	except TokenStateError as exc:
		error = str(exc)
	except Exception as exc:
		error = f'Xiaobai browser check-in failed - {type(exc).__name__}'
	finally:
		# Cleanup must not overwrite a confirmed result or lose submission state.
		if page is not None:
			try:
				await reset_verification()
			except Exception:
				print(f'[WARN] {account_name}: Browser verification cleanup failed')
		if context is not None:
			try:
				await asyncio.wait_for(context.close(), timeout=5)
			except Exception:
				print(f'[WARN] {account_name}: Browser context cleanup failed')
	print(f'[FAILED] {account_name}: {error}')
	return (
		False,
		user_info_before,
		{
			**(attach_check_in_error(user_info_before, error) or {}),
			'check_in_phase': phase,
			'check_in_submitted': submitted,
		},
	)


def run_xiaobai_check_in(
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	status_only: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""Authenticate via the real API, persist rotations, then access check-in."""
	client_kwargs: dict = {'http2': provider_config.http2, 'timeout': 30.0, 'trust_env': False}
	proxy_url = get_proxy_server(use_proxy=provider_config.use_proxy)
	if proxy_url:
		client_kwargs['proxy'] = proxy_url
	elif provider_config.use_proxy:
		print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL is not set')

	headers = {
		'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
		'Accept': 'application/json',
		'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
		'Content-Type': 'application/json',
		'Referer': f'{provider_config.domain}/checkin/',
		'Origin': provider_config.domain,
	}
	state = None
	access_token, refresh_token = account.access_token or '', account.refresh_token or ''
	mask_tokens(access_token, refresh_token)
	try:
		state = create_xiaobai_token_state(account, provider_config.domain)
		if state:
			access_token, refresh_token = state.load()
		if not access_token and not refresh_token:
			raise TokenStateError('Xiaobai requires access_token or refresh_token')

		with httpx.Client(headers=headers, **client_kwargs) as client:
			refresh_attempted = False
			authenticated_user_id: str | None = None

			def get_with_retry(url: str):
				# Retry read-only calls, never a check-in or rotating refresh POST.
				for attempt in range(1, XIAOBAI_MAX_REQUEST_ATTEMPTS):
					try:
						return client.get(url, headers=headers, timeout=30)
					except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
						print(
							f'[WARN] {account_name}: GET failed - {type(exc).__name__}; '
							f'retrying ({attempt}/{XIAOBAI_MAX_REQUEST_ATTEMPTS - 1})'
						)
						time.sleep(attempt)
				return client.get(url, headers=headers, timeout=30)

			def refresh():
				nonlocal access_token, refresh_token, refresh_attempted
				if refresh_attempted or not refresh_token:
					raise TokenStateError("Authentication failed; update this account's login tokens")
				if state is None:
					raise TokenStateError(
						'Token refresh requires encrypted token-state storage; refusing an unpersisted rotation'
					)
				# Verify write permission and take a CAS-protected pending marker
				# before making the non-replayable refresh request.
				state.save(access_token, refresh_token, pending=True)
				refresh_attempted = True
				print(f'[AUTH] {account_name}: Refreshing access token through /api/v1/auth/refresh')
				response = client.post(
					f'{provider_config.domain}{provider_config.auth_refresh_path}',
					json={'refresh_token': refresh_token},
					timeout=30,
				)
				if response.status_code != 200:
					if response.status_code in (400, 401):
						# A definitive rejection did not return a replacement session.
						state.save(access_token, refresh_token)
					raise TokenStateError(_xiaobai_auth_error(response, 'Authentication refresh'))
				try:
					payload = response.json()
				except ValueError:
					raise TokenStateError(_xiaobai_auth_error(response, 'Authentication refresh')) from None
				data = unwrap_api_data(payload)
				if (
					not isinstance(data, dict)
					or not isinstance(data.get('access_token'), str)
					or not data['access_token']
				):
					raise TokenStateError('Authentication refresh returned no usable access token')
				new_access = data['access_token']
				new_refresh = data.get('refresh_token') or refresh_token
				if not isinstance(new_refresh, str):
					raise TokenStateError('Authentication refresh returned an invalid refresh token')
				mask_tokens(new_access, new_refresh)
				# Save BEFORE making any subsequent API calls or reporting success.
				state.save(new_access, new_refresh)
				access_token, refresh_token = new_access, new_refresh
				print(f'[AUTH] {account_name}: Updated tokens saved encrypted')

			def authenticate(*, allow_refresh: bool = True):
				nonlocal authenticated_user_id
				if not access_token:
					refresh()
				profile_url = f'{provider_config.domain}{provider_config.user_info_path}'
				headers['Authorization'] = f'Bearer {access_token}'
				response = get_with_retry(profile_url)
				if response.status_code == 401 and allow_refresh and refresh_token and not refresh_attempted:
					refresh()
					headers['Authorization'] = f'Bearer {access_token}'
					response = get_with_retry(profile_url)
				if response.status_code != 200:
					raise TokenStateError(_xiaobai_auth_error(response, 'Authentication validation'))
				# A 200 SPA/HTML response is not evidence of a valid session.
				try:
					payload = response.json()
				except ValueError:
					raise TokenStateError(_xiaobai_auth_error(response, 'Authentication validation')) from None
				data = unwrap_api_data(payload)
				if not isinstance(data, dict) or not data.get('id'):
					raise TokenStateError('Authentication validation returned no user identity')
				if authenticated_user_id is not None and str(data['id']) != authenticated_user_id:
					raise TokenStateError('Authentication validation returned a different user identity')
				authenticated_user_id = str(data['id'])
				print(f'[AUTH] {account_name}: Main API confirmed a valid session')
				profile = parse_sub2api_profile_response(response.status_code, response.text)
				return profile if get_available_balance(profile) is not None else None

			user_info_before = authenticate()

			def request_status(url: str):
				for attempt in range(1, XIAOBAI_MAX_REQUEST_ATTEMPTS + 1):
					response = get_with_retry(url)
					if response.status_code == 401 and not refresh_attempted and refresh_token:
						refresh()
						authenticate()
						response = get_with_retry(url)
					# A check-in 502 with a verified session is a service error,
					# not justification for repeatedly rotating refresh tokens.
					if (
						response.status_code not in XIAOBAI_RETRY_STATUS_CODES
						or attempt == XIAOBAI_MAX_REQUEST_ATTEMPTS
					):
						return response
					print(f'[WARN] {account_name}: GET check-in API returned HTTP {response.status_code}; retrying')
					time.sleep(attempt)
				raise RuntimeError('Xiaobai request retry loop ended unexpectedly')

			status_response = request_status(f'{provider_config.domain}{provider_config.check_in_status_path}')
			status, status_error = _xiaobai_response_data(status_response, account_name, 'Check-in status request')
			if status is None:
				# The actual frontend disables its button on status failure too.
				# Do not hide failed authentication/state behind a blind POST.
				raise TokenStateError(status_error or 'Check-in status request failed')
			if status_only:
				print(f'[STATUS] {account_name}: Authentication and status verified; no check-in submitted')
				return (
					True,
					user_info_before,
					{
						**(user_info_before or {}),
						'success': True,
						'status_only': True,
						'signedToday': status.get('signedToday') is True,
					},
				)
			if status.get('signedToday') is True:
				print(f'[SUCCESS] {account_name}: Already checked in today')
				return True, user_info_before, user_info_before
			config = status.get('config')
			if isinstance(config, dict) and config.get('enabled') is False:
				raise TokenStateError('Daily check-in is currently disabled')

			return asyncio.run(
				_run_xiaobai_check_in_in_page(
					account_name,
					provider_config,
					access_token,
					expected_user_id=str(authenticated_user_id),
					user_info_before=user_info_before,
				)
			)
	except TokenStateError as exc:
		error = str(exc)
	except Exception as exc:
		# httpx exception strings and unexpected server errors can carry secrets.
		error = f'Xiaobai check-in error - {type(exc).__name__}'
	finally:
		if state:
			state.close()
	print(f'[FAILED] {account_name}: {error}')
	return False, None, attach_check_in_error(None, error)


def _bearer_login(client, account: AccountConfig, account_name: str, provider_config, headers: dict):
	"""只重试登录的临时网络错误，不重放签到或可能轮换的 refresh token。"""
	for attempt in range(1, BEARER_LOGIN_MAX_ATTEMPTS + 1):
		try:
			return client.post(
				f'{provider_config.domain}{provider_config.login_api_path}',
				json={'email': account.email, 'password': account.password},
				headers=headers,
				timeout=30,
			)
		except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
			reason = type(exc).__name__
			if attempt == BEARER_LOGIN_MAX_ATTEMPTS:
				raise RuntimeError(f'Bearer login failed after {attempt} attempts ({reason})') from exc
			delay = 2**attempt
			print(
				f'[WARN] {account_name}: Bearer login {reason}; '
				f'retrying in {delay}s ({attempt}/{BEARER_LOGIN_MAX_ATTEMPTS - 1})'
			)
			time.sleep(delay)
	raise RuntimeError('Bearer login retry loop ended unexpectedly')


def solve_safeline_guard(guard: str | None) -> str | None:
	"""Solve SafeLine WAF challenge cookie (guard -> guardret via RC4)."""
	if not guard or len(guard) < 13:
		return None
	key = guard[:8]
	digits_match = re.search(r'^\d+', guard[12:])
	if not digits_match:
		return None
	num_plain = int(digits_match.group(0))
	guard_arg = str(num_plain * 2 + 16)
	s = list(range(256))
	j = 0
	for i in range(256):
		j = (j + s[i] + ord(key[i % len(key)])) % 256
		s[i], s[j] = s[j], s[i]
	i = j = 0
	res = []
	for char in guard_arg:
		i = (i + 1) % 256
		j = (j + s[i]) % 256
		s[i], s[j] = s[j], s[i]
		res.append(chr(ord(char) ^ s[(s[i] + s[j]) % 256]))
	enc = ''.join(res)
	return base64.b64encode(enc.encode('latin1')).decode('ascii')


class SafeLineAuth(httpx.Auth):
	"""Bypass SafeLine WAF challenge (/_guard/auto.js) on HTTP requests."""

	requires_response_body = True

	def __init__(self):
		self.cached_guard: str | None = None
		self.cached_guardret: str | None = None

	def auth_flow(self, request: httpx.Request):
		if self.cached_guard and self.cached_guardret:
			self._inject_cookies(request, self.cached_guard, self.cached_guardret)

		response = yield request

		if b'/_guard/auto.js' in response.content:
			guard = self._extract_guard(response)
			if guard:
				guardret = solve_safeline_guard(guard)
				if guardret:
					self.cached_guard = guard
					self.cached_guardret = guardret
					self._inject_cookies(request, guard, guardret)
					yield request

	@staticmethod
	def _extract_guard(response: httpx.Response) -> str | None:
		guard = response.cookies.get('guard')
		if guard:
			return guard
		for header in response.headers.get_list('set-cookie'):
			match = re.search(r'guard=([^;]+)', header)
			if match:
				return match.group(1).strip()
		return None

	@staticmethod
	def _inject_cookies(request: httpx.Request, guard: str, guardret: str) -> None:
		existing = request.headers.get('Cookie', '')
		parts = [c.strip() for c in existing.split(';') if c.strip()]
		parts = [c for c in parts if not c.startswith(('guard=', 'guardret='))]
		parts.append(f'guard={guard}')
		parts.append(f'guardret={guardret}')
		request.headers['Cookie'] = '; '.join(parts)


def _require_mtnapi_json(response: httpx.Response) -> None:
	media_type = response.headers.get('content-type', '').partition(';')[0].strip().lower()
	if (
		response.status_code not in (200, 400, 401)
		or media_type != 'application/json'
		or response.headers.get('cf-mitigated', '').strip().lower() == 'challenge'
	):
		raise TokenStateError(f'MTN API refused the request or returned non-API content (HTTP {response.status_code})')
	response.read()
	try:
		payload = response.json()
	except ValueError:
		payload = None
	code = payload.get('code') if isinstance(payload, dict) else None
	valid_code = type(code) is int or (
		response.status_code in (400, 401) and isinstance(code, str) and bool(code.strip())
	)
	if not valid_code:
		raise TokenStateError('MTN API returned an invalid API response; stopped')


def _chatflowsai_checkin_status(response) -> dict:
	try:
		data = _rotation_response_data(response, 'ChatflowsAI check-in status')
	except ValueError as exc:
		raise TokenStateError(str(exc)) from exc
	if (
		type(data.get('can_checkin')) is not bool
		or not isinstance(data.get('period_key'), str)
		or not data['period_key'].strip()
		or not data['can_checkin']
		and (not isinstance(data.get('checked_in_at'), str) or not data['checked_in_at'].strip())
	):
		raise TokenStateError('ChatflowsAI check-in status invalid; no further submission attempted')
	return data


def _gogo_checked_in_today(response) -> bool:
	try:
		data = _rotation_response_data(response, 'Gogo check-in status')
	except ValueError as exc:
		raise TokenStateError(str(exc)) from exc
	checked_in, enabled = data.get('checked_in_today'), data.get('enabled')
	if not isinstance(checked_in, bool) or not isinstance(enabled, bool):
		raise TokenStateError('Gogo returned an invalid daily check-in status')
	if not enabled and not checked_in:
		raise TokenStateError('Gogo daily check-in is disabled')
	return checked_in


def _apikeycasa_checked_in_today(response) -> bool:
	try:
		data = _rotation_response_data(response, 'APIKeyCasa check-in status')
	except ValueError as exc:
		raise TokenStateError(str(exc)) from exc
	checked_in, reward = data.get('checked_in'), data.get('reward')
	if (
		type(checked_in) is not bool
		or isinstance(reward, bool)
		or not isinstance(reward, (int, float))
		or not math.isfinite(reward)
	):
		raise TokenStateError('APIKeyCasa returned an invalid daily check-in status')
	if not checked_in and reward <= 0:
		raise TokenStateError('APIKeyCasa daily check-in is disabled')
	return checked_in


def run_bearer_check_in(
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	exchange_only: bool = False,
	checkin_only: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""使用 Bearer API 登录、查询余额并签到。"""
	if checkin_only and (exchange_only or provider_config.name != 'sidrune'):
		return False, None, attach_check_in_error(None, 'Check-in-only mode is restricted to Sidrune')
	if exchange_only and provider_config.name != 'sidrune':
		return False, None, attach_check_in_error(None, 'Exchange-only mode is restricted to Sidrune')
	client_kwargs: dict = {
		'http2': provider_config.http2,
		'timeout': 30.0,
		'trust_env': False,
	}
	mtn_http_only = account.provider == 'mtnapi' and account.http_only
	if mtn_http_only:
		if provider_config.domain != 'https://mtnapi.com' or account.has_login_credentials():
			return False, None, attach_check_in_error(None, 'MTN HTTP-only mode requires the official API and tokens')
		client_kwargs.update(follow_redirects=False, event_hooks={'response': [_require_mtnapi_json]})
	else:
		if provider_config.name not in ('chatflowsai', 'gogo', 'apikeycasa'):
			client_kwargs['auth'] = SafeLineAuth()
		proxy_url = get_proxy_server(use_proxy=provider_config.use_proxy)
		if proxy_url:
			client_kwargs['proxy'] = proxy_url
			print(f'[INFO] {account_name}: Bearer HTTP client proxy enabled')
		elif provider_config.use_proxy:
			print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL is not set')

	headers = {
		'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
		'Accept': 'application/json, text/plain, */*',
		'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
		'Content-Type': 'application/json',
		'Referer': f'{provider_config.domain}/dashboard',
		'Origin': provider_config.domain,
	}

	if mtn_http_only:
		headers = {'Accept': 'application/json'}
	state = None
	access_token, refresh_token = account.access_token or '', account.refresh_token or ''
	mask_tokens(access_token, refresh_token)
	try:
		# Password-login accounts can recover by logging in again. Token-only
		# accounts must use the latest durable state, never stale Secret tokens.
		if not account.has_login_credentials():
			state = create_xiaobai_token_state(account, provider_config.domain)
			if state:
				access_token, refresh_token = state.load()
		with httpx.Client(headers=headers, **client_kwargs) as client:
			authentication_error: str | None = None
			refresh_attempted = False

			def refresh():
				nonlocal access_token, refresh_token, refresh_attempted
				if refresh_attempted or not refresh_token:
					raise TokenStateError("Authentication failed; update this account's login tokens")
				if state is None:
					raise TokenStateError(
						'Token refresh requires encrypted token-state storage; refusing an unpersisted rotation'
					)
				if not provider_config.auth_refresh_path:
					raise TokenStateError('Authentication refresh path is not configured')
				state.save(access_token, refresh_token, pending=True)
				refresh_attempted = True
				response = client.post(
					f'{provider_config.domain}{provider_config.auth_refresh_path}',
					json={'refresh_token': refresh_token},
					timeout=30,
				)
				if response.status_code in (400, 401):
					state.save(access_token, refresh_token)
				new_access, new_refresh, error = _sub2api_token_result(response, account_name)
				if error or not new_access:
					raise TokenStateError(error or 'Authentication refresh returned no usable access token')
				new_refresh = new_refresh or refresh_token
				mask_tokens(new_access, new_refresh)
				state.save(new_access, new_refresh)
				access_token, refresh_token = new_access, new_refresh
				print(f'[AUTH] {account_name}: Updated tokens saved encrypted')

			if account.has_login_credentials():
				if not provider_config.login_api_path:
					error = 'Bearer login_api_path is not configured'
					print(f'[FAILED] {account_name}: {error}')
					return False, None, attach_check_in_error(None, error)
				print(f'[AUTH] {account_name}: Logging in through Bearer email/password API')
				response = _bearer_login(client, account, account_name, provider_config, headers)
				access_token, login_refresh_token, authentication_error = _sub2api_token_result(response, account_name)
				refresh_token = login_refresh_token or refresh_token
				mask_tokens(access_token, refresh_token)
			elif not access_token and refresh_token:
				print(f'[AUTH] {account_name}: Refreshing Bearer access token')
				refresh()

			if not access_token:
				error = authentication_error or 'No usable Bearer access token'
				print(f'[FAILED] {account_name}: {error}')
				return False, None, attach_check_in_error(None, error)

			headers['Authorization'] = f'Bearer {access_token}'
			profile_url = f'{provider_config.domain}{provider_config.user_info_path}'
			status_path = provider_config.check_in_status_path or provider_config.sign_in_path
			status_url = f'{provider_config.domain}{status_path}'
			check_in_url = f'{provider_config.domain}{provider_config.sign_in_path}'

			def get_profile():
				response = client.get(profile_url, headers=headers, timeout=30)
				return response, parse_sub2api_profile_response(response.status_code, response.text)

			profile_response, user_info_before = get_profile()
			if profile_response.status_code == 401 and refresh_token:
				refresh()
				headers['Authorization'] = f'Bearer {access_token}'
				_, user_info_before = get_profile()

			if not user_info_before.get('success'):
				error = authentication_error or user_info_before.get('error', 'Unable to get profile')
				print(f'[FAILED] {account_name}: {error}')
				return False, attach_check_in_error(user_info_before, error), None
			print(user_info_before['display'])

			status_response = client.get(status_url, headers=headers, timeout=30)
			status_document = None
			try:
				status_document = status_response.json()
			except ValueError:
				pass
			status_payload = unwrap_api_data(status_document)
			if provider_config.name == 'chatflowsai':
				status_payload = _chatflowsai_checkin_status(status_response)
			if provider_config.name == 'mtnapi' and (
				status_response.status_code != 200
				or not isinstance(status_document, dict)
				or status_document.get('code') != 0
				or not isinstance(status_payload, dict)
				or type(status_payload.get('claimed')) is not bool
			):
				raise TokenStateError('MTN API check-in status invalid; no submission attempted')

			if provider_config.name == 'livelove':
				if (
					status_response.status_code != 200
					or not isinstance(status_document, dict)
					or status_document.get('code') != 0
					or not isinstance(status_payload, dict)
					or any(type(status_payload.get(key)) is not bool for key in ('checked_in', 'enabled', 'eligible'))
				):
					raise TokenStateError('LiveLove check-in status invalid; no submission attempted')
				if not status_payload['checked_in'] and not status_payload['enabled']:
					raise TokenStateError('LiveLove daily check-in is disabled; no submission attempted')

			check_in_error: str | None = None
			if provider_config.name in ('gogo', 'apikeycasa'):
				is_gogo = provider_config.name == 'gogo'
				checked_in_today = _gogo_checked_in_today if is_gogo else _apikeycasa_checked_in_today
				label = 'Gogo' if is_gogo else 'APIKeyCasa'
				if checked_in_today(status_response):
					print(f'[SUCCESS] {account_name}: Already checked in today')
				else:
					try:
						client.post(check_in_url, headers=headers, timeout=30)
					except httpx.RequestError:
						print(f'[WARN] {account_name}: Submission outcome unknown, checking status')
					if not checked_in_today(client.get(status_url, headers=headers, timeout=30)):
						raise TokenStateError(f'{label} daily check-in was not confirmed by the server')
					print(f'[SUCCESS] {account_name}: Daily check-in confirmed by server')
				success = True
			elif exchange_only:
				print(f'[TEST] {account_name}: Exchange only; no check-in submitted')
				success = True
			elif status_response.status_code == 200 and (
				provider_config.name != 'chatflowsai'
				and is_checked_in_status(status_payload)
				or provider_config.name == 'mtnapi'
				and status_payload['claimed'] is True
				or provider_config.name == 'chatflowsai'
				and status_payload['can_checkin'] is False
			):
				print(f'[SUCCESS] {account_name}: Already checked in today')
				success = True
			elif (
				provider_config.name != 'chatflowsai'
				and status_response.status_code == 200
				and isinstance(status_payload, dict)
				and status_payload.get('eligible') is False
			):
				reason_key = status_payload.get('ineligible_reason') or status_payload.get('reason') or ''
				reason_map = {
					'recent_usage_required': '近 30 天内需有真实 API 使用记录',
					'account_too_new': '账号注册满 24 小时后方可参与',
					'account_inactive': '当前账号状态暂不符合参与条件',
					'feature_disabled': '签到活动暂未开放',
				}
				detail = reason_map.get(str(reason_key), str(reason_key)) if reason_key else ''
				check_in_error = f'Daily check-in is currently not eligible{": " + detail if detail else ""}'
				print(f'[FAILED] {account_name}: {check_in_error}')
				success = False
			elif provider_config.name == 'chatflowsai':
				print(f'[NETWORK] {account_name}: Executing ChatflowsAI check-in once')
				try:
					client.post(check_in_url, headers=headers, timeout=30)
				except httpx.HTTPError:
					print(f'[WARN] {account_name}: Submission outcome unknown; checking status without resubmitting')
				confirmed = _chatflowsai_checkin_status(client.get(status_url, headers=headers, timeout=30))
				if confirmed['can_checkin'] or confirmed['period_key'] != status_payload['period_key']:
					raise TokenStateError('ChatflowsAI check-in not confirmed in the same period; no retry')
				print(f'[SUCCESS] {account_name}: ChatflowsAI check-in confirmed by server')
				success = True
			else:
				print(f'[NETWORK] {account_name}: Executing Bearer daily check-in')
				if provider_config.name == 'livelove':
					check_response = client.post(check_in_url, headers=headers, json={}, timeout=30)
				else:
					check_response = client.post(check_in_url, headers=headers, timeout=30)
				success, check_in_error = parse_check_in_result(
					account_name, check_response.status_code, check_response.text
				)
				if success and provider_config.name == 'livelove':
					confirmed = client.get(status_url, headers=headers, timeout=30)
					try:
						confirmed_data = _rotation_response_data(confirmed, 'LiveLove check-in confirmation')
					except ValueError as exc:
						raise TokenStateError(str(exc)) from exc
					if confirmed_data.get('checked_in') is not True:
						raise TokenStateError('LiveLove check-in not confirmed by server; no retry')
				if success and provider_config.name == 'mtnapi':
					confirmed = client.get(status_url, headers=headers, timeout=30)
					try:
						confirmed_data = _rotation_response_data(confirmed, 'MTN API check-in confirmation')
					except ValueError as exc:
						raise TokenStateError(str(exc)) from exc
					if confirmed_data.get('claimed') is not True:
						raise TokenStateError('MTN API check-in not confirmed by server; no retry')

			welfare_profile = None
			if (success or checkin_only) and provider_config.name == 'sidrune':
				try:
					# 签到奖励到账后重新读取，已签到的账号也补兑剩余福利余额。
					welfare_response = (
						status_response if exchange_only else client.get(status_url, headers=headers, timeout=30)
					)
					welfare_profile = _rotation_response_data(welfare_response, 'Sidrune welfare profile')
					if not exchange_only and welfare_profile.get('checked_in_today') is not True:
						check_in_error = 'Sidrune check-in is not confirmed; no exchange submitted'
					elif not checkin_only:
						check_in_error = exchange_sidrune_welfare_balance(
							client,
							account_name,
							provider_config,
							headers,
							welfare_profile,
							exchange_only=exchange_only,
						)
				except Exception as exc:
					check_in_error = (
						f'Sidrune welfare exchange not confirmed - {type(exc).__name__}; '
						'check welfare records before rerunning; no retry'
					)
				if check_in_error:
					print(f'[FAILED] {account_name}: {check_in_error}')
					success = False

			_, user_info_after = get_profile()
			if checkin_only:
				user_info_after['sidrune_checkin'] = {
					'already_checked_in': is_checked_in_status(status_payload),
					'checked_in_today': (welfare_profile or {}).get('checked_in_today'),
					'welfare_before': status_payload.get('balance') if isinstance(status_payload, dict) else None,
					'welfare_after': (welfare_profile or {}).get('balance'),
				}
			if not success:
				user_info_after = attach_check_in_error(user_info_after, check_in_error)
			return success, user_info_before, user_info_after
	except TokenStateError as exc:
		error = str(exc)
	except Exception as exc:
		error = f'Bearer check-in error - {type(exc).__name__}'
	finally:
		if state:
			state.close()
	print(f'[FAILED] {account_name}: {error}')
	return False, None, attach_check_in_error(None, error)


async def run_twinkle_check_in(account, account_name, provider_config):
	"""Follow Twinkle's JSON check-in contract in one browser session; never replay a challenge."""
	settings = load_browser_login_settings(account_name, provider_config.name, persist_profile=False)
	context = None
	before = None
	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
		page = await context.new_page()
		await prepare_browser_page(page)
		await page.goto(
			provider_config.domain + provider_config.login_path,
			wait_until='domcontentloaded',
			timeout=settings.wait_timeout_ms,
		)
		await wait_for_waf_ready(page, settings.wait_timeout_ms)
		headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}

		async def request(path, method='GET', body=None):
			result = await page.evaluate(
				"""async ({path, method, headers, body}) => {
					const response = await fetch(path, {method, headers, credentials: 'include',
						...(body === null ? {} : {body: JSON.stringify(body)})});
					return {status: response.status, body: await response.text()};
				}""",
				{'path': path, 'method': method, 'headers': headers, 'body': body},
			)
			return result['status'], result['body']

		access = account.access_token
		if account.has_login_credentials():
			status, body = await request(
				provider_config.login_api_path,
				'POST',
				{'email': account.get_login_identifier(), 'password': account.password},
			)
			if status != 200:
				raise ValueError(f'Twinkle login failed - HTTP {status}')
			data = unwrap_api_data(json.loads(body))
			access = data.get('access_token') if isinstance(data, dict) and not data.get('requires_2fa') else None
		if not access:
			raise ValueError('Twinkle requires a valid login; no refresh token was replayed')
		mask_tokens(access)
		headers['Authorization'] = f'Bearer {access}'
		status, body = await request(provider_config.user_info_path)
		before = parse_sub2api_profile_response(status, body)
		if not before.get('success'):
			raise ValueError(f'Twinkle profile failed - HTTP {status}')
		status, body = await request(provider_config.sign_in_path)
		state = unwrap_api_data(json.loads(body))
		if status != 200 or not isinstance(state, dict):
			raise ValueError('Twinkle check-in status unavailable; no submission attempted')
		if is_checked_in_status(state):
			return True, before, before
		if state.get('enabled') is False or state.get('eligible') is False:
			raise ValueError('Twinkle check-in is disabled or not eligible')
		status, body = await request('/api/v1/settings/public')
		config = unwrap_api_data(json.loads(body))
		if status != 200 or not isinstance(config, dict):
			raise ValueError('Twinkle verification settings unavailable; no submission attempted')
		payload = {}
		if config.get('captcha_checkin_enabled'):
			if not config.get('turnstile_enabled') or not config.get('turnstile_site_key'):
				raise ValueError('Twinkle requires unsupported verification; complete check-in on the website')
			for attempt in range(1, GOROUTER_TURNSTILE_ATTEMPTS + 1):
				if attempt > 1:
					await asyncio.sleep(GOROUTER_TURNSTILE_RETRY_DELAY_SECONDS)
					await page.reload(wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
					await wait_for_waf_ready(page, settings.wait_timeout_ms)
				token, verification_error = await solve_turnstile_in_page(page, config['turnstile_site_key'])
				if token:
					break
				await reset_turnstile_in_page(page)
				# Retry only a stalled widget, never a rejected verification or a submitted check-in.
				if verification_error not in (
					'Turnstile widget did not become interactive',
					'Turnstile challenge stalled after click',
				):
					break
				print(f'[WARN] {account_name}: {verification_error} ({attempt}/{GOROUTER_TURNSTILE_ATTEMPTS})')
			if not token:
				reason = 'Turnstile did not return a token'
				if verification_error in (
					'Turnstile widget did not become interactive',
					'Turnstile challenge stalled after click',
				):
					reason = verification_error
				elif (
					verification_error
					and verification_error.startswith('Turnstile failed - ')
					and verification_error.rsplit(' ', 1)[-1].isdigit()
				):
					reason = verification_error
				elif verification_error and verification_error.startswith('Turnstile render failed'):
					reason = 'Turnstile render failed'
				raise ValueError(f'Twinkle verification incomplete: {reason}; no check-in submitted')
			mask_tokens(token)
			payload['turnstile_token'] = token
		status, body = await request(provider_config.sign_in_path, 'POST', payload)
		if status != 200:
			if 'TURNSTILE_VERIFICATION_FAILED' in body or 'turnstile verification failed' in body.lower():
				raise ValueError('Twinkle human verification failed; complete check-in on the website (no retry)')
			raise ValueError(f'Twinkle check-in failed - HTTP {status} (no retry)')
		status, body = await request(provider_config.sign_in_path)
		if status != 200 or not is_checked_in_status(unwrap_api_data(json.loads(body))):
			raise ValueError('Twinkle check-in not confirmed by server; no retry')
		status, body = await request(provider_config.user_info_path)
		return True, before, parse_sub2api_profile_response(status, body)
	except ValueError as exc:
		# Only locally constructed errors are safe; JSON decoding errors can contain response details.
		error = 'Twinkle invalid response; no retry' if isinstance(exc, json.JSONDecodeError) else str(exc)
	except Exception as exc:
		error = f'Twinkle browser check-in failed - {type(exc).__name__}; no retry'
	finally:
		if context:
			await context.close()
	return False, before, attach_check_in_error(None, error)


async def run_newapi_login_check_in_in_page(
	account: AccountConfig,
	account_name: str,
	provider_config,
) -> tuple[bool, dict | None, dict | None]:
	"""Complete NewAPI credential login and check-in in one isolated browser session."""
	identifier = account.get_login_identifier()
	if not identifier or not account.password or not provider_config.login_api_path:
		return False, None, attach_check_in_error(None, 'Browser login requires account credentials')
	settings = load_browser_login_settings(account_name, provider_config.name, persist_profile=False)
	context = None
	page = None
	logout_headers = None
	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
		page = await context.new_page()
		await prepare_browser_page(page)
		await page.goto(
			f'{provider_config.domain}{provider_config.login_path}',
			wait_until='domcontentloaded',
			timeout=settings.wait_timeout_ms,
		)
		await wait_for_waf_ready(page, settings.wait_timeout_ms)
		headers = {
			'Accept': 'application/json, text/plain, */*',
			'Content-Type': 'application/json',
			'X-Requested-With': 'XMLHttpRequest',
		}
		status, body = await request_in_page(page, '/api/status', headers=headers)
		if status != 200:
			raise ValueError(f'Public login settings unavailable: HTTP {status}; no login submitted')
		payload = json.loads(body)
		config = payload.get('data') if isinstance(payload, dict) and payload.get('success') is True else None
		if not isinstance(config, dict) or not isinstance(config.get('turnstile_check'), bool):
			raise ValueError('Public login verification settings are invalid; no login submitted')
		if config.get('password_login_enabled') is False:
			raise ValueError('Account credential login is disabled; no login submitted')
		if config.get('password_login_encryption_enabled'):
			raise ValueError('Encrypted credential login is required; use the website to sign in')
		if config.get('checkin_enabled') is not True:
			raise ValueError('Daily check-in is disabled; no login submitted')
		turnstile_required = config['turnstile_check']
		site_key = config.get('turnstile_site_key')
		login_path = provider_config.login_api_path
		if turnstile_required:
			if not isinstance(site_key, str) or not site_key.strip():
				raise ValueError('Login verification site key is missing; no login submitted')
			token, _ = await solve_turnstile_in_page(page, site_key)
			if not token:
				raise ValueError('Login verification incomplete; no login submitted')
			separator = '&' if '?' in login_path else '?'
			login_path = f'{login_path}{separator}turnstile={quote(token, safe="")}'
		print(f'[AUTH] {account_name}: Submitting browser credential login')
		try:
			status, body = await request_in_page(
				page,
				login_path,
				method='POST',
				headers=headers,
				json_body={'username': identifier, 'password': account.password},
			)
		finally:
			if turnstile_required:
				await reset_turnstile_in_page(page)
		if status != 200:
			raise ValueError(f'Browser login rejected: HTTP {status}; login was not repeated')
		payload = json.loads(body)
		data = payload.get('data') if isinstance(payload, dict) and payload.get('success') is True else None
		if not isinstance(data, dict):
			raise ValueError('Browser login rejected by the site; login was not repeated')
		if data.get('requires_2fa'):
			raise ValueError('Browser login requires 2FA; complete login on the website')
		access_token = data.get('access_token')
		if not isinstance(access_token, str) or not access_token:
			raise ValueError('Browser login did not return an access token')
		session = data.get('session')
		session_id = session.get('sid') if isinstance(session, dict) else None
		headers = {**headers, 'Authorization': f'Bearer {access_token}'}
		if isinstance(session_id, str) and session_id:
			headers['X-Auth-Session'] = session_id
		logout_headers = headers.copy()
		user = data.get('user')
		if not isinstance(user, dict) or not user.get('id'):
			raise ValueError('Browser login did not return a verifiable account identity')
		user_id = str(user['id'])
		if account.api_user and str(account.api_user) != user_id:
			raise ValueError('Browser login user ID does not match account configuration')
		if account.username and user.get('username') != account.username:
			raise ValueError('Browser login username does not match account configuration')
		if not account.username and account.email and str(user.get('email', '')).casefold() != account.email.casefold():
			raise ValueError('Browser login email does not match account configuration')
		if provider_config.api_user_key:
			headers[provider_config.api_user_key] = user_id
		print(f'[AUTH] {account_name}: Browser login identity verified')
		return await _check_in_in_authenticated_page(
			page,
			account_name,
			provider_config,
			headers,
			settings,
			turnstile_required=turnstile_required,
			turnstile_site_key=site_key,
			expected_user_id=user_id,
		)
	except ValueError as exc:
		error = 'Browser login returned invalid JSON; no retry' if isinstance(exc, json.JSONDecodeError) else str(exc)
	except Exception as exc:
		# Browser exceptions can contain a URL with a challenge token or credential payload.
		error = f'Browser login/check-in failed: {type(exc).__name__}; no request replay'
	finally:
		if page is not None and logout_headers is not None:
			try:
				await request_in_page(page, '/api/user/auth/logout', method='POST', headers=logout_headers)
			except Exception:
				print(f'[WARN] {account_name}: Temporary browser session could not be closed on the site')
		if context is not None:
			await context.close()
	print(f'[FAILED] {account_name}: {error}')
	return False, None, attach_check_in_error(None, error)


def run_newapi_password_check_in(
	account: AccountConfig,
	account_name: str,
	provider_config,
) -> tuple[bool, dict | None, dict | None]:
	"""通过新版 NewAPI 登录接口执行签到，完成后注销临时会话。"""
	identifier = account.get_login_identifier()
	if not identifier or not account.password or not provider_config.login_api_path:
		return False, None, None

	client_kwargs: dict = {'http2': provider_config.http2, 'timeout': 30.0}
	proxy_url = get_proxy_server(use_proxy=provider_config.use_proxy)
	if proxy_url:
		client_kwargs['proxy'] = proxy_url
		print(f'[INFO] {account_name}: NewAPI HTTP client proxy enabled')
	elif provider_config.use_proxy:
		print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL is not set')

	base_headers = {
		'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
		'Accept': 'application/json, text/plain, */*',
		'Content-Type': 'application/json',
		'Origin': provider_config.domain,
		'Referer': f'{provider_config.domain}{provider_config.login_path}',
	}

	try:
		with httpx.Client(headers=base_headers, **client_kwargs) as client:
			print(f'[AUTH] {account_name}: Logging in through NewAPI username/password API')
			response = client.post(
				f'{provider_config.domain}{provider_config.login_api_path}',
				json={'username': identifier, 'password': account.password},
				timeout=30,
			)
			if response.status_code != 200:
				error = f'Login failed - HTTP {response.status_code}'
				print(f'[FAILED] {account_name}: {error}')
				return False, None, attach_check_in_error(None, error)

			payload = response.json()
			if not payload.get('success'):
				error = f'Login failed - {payload.get("message", "unknown error")}'
				print(f'[FAILED] {account_name}: {error}')
				return False, None, attach_check_in_error(None, error)
			data = payload.get('data') or {}
			if data.get('requires_2fa'):
				error = 'Login requires 2FA'
				print(f'[FAILED] {account_name}: {error}')
				return False, None, attach_check_in_error(None, error)

			access_token = data.get('access_token')
			session = data.get('session') or {}
			session_id = session.get('sid')
			user = data.get('user') or {}
			api_user = str(user.get('id')) if user.get('id') is not None else None
			if not access_token:
				error = 'Login response did not include access token'
				print(f'[FAILED] {account_name}: {error}')
				return False, None, attach_check_in_error(None, error)

			headers = {**base_headers, 'Authorization': f'Bearer {access_token}'}
			if api_user and provider_config.api_user_key:
				headers[provider_config.api_user_key] = api_user
			user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
			user_info_before = get_user_info(
				client,
				headers,
				user_info_url,
				api_user_key=provider_config.api_user_key,
			)
			if not user_info_before.get('success'):
				print(f'[FAILED] {account_name}: {user_info_before.get("error", "Unable to get profile")}')
				return False, user_info_before, None
			print(user_info_before['display'])

			success, check_in_error = execute_check_in_result(client, account_name, provider_config, headers)
			user_info_after = get_user_info(
				client,
				headers,
				user_info_url,
				api_user_key=provider_config.api_user_key,
			)

			logout_headers = headers.copy()
			if session_id:
				logout_headers['X-Auth-Session'] = session_id
			try:
				client.post(
					f'{provider_config.domain}/api/user/auth/logout',
					headers=logout_headers,
					timeout=15,
				)
			except Exception:
				debug_print(f'[WARN] {account_name}: Failed to close temporary login session')
			if not success:
				user_info_after = attach_check_in_error(user_info_after, check_in_error)
			return success, user_info_before, user_info_after
	except Exception as e:
		error = f'NewAPI password check-in error - {str(e)[:100]}'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)


def execute_check_in_result(client, account_name: str, provider_config, headers: dict) -> tuple[bool, str | None]:
	"""执行签到请求并保留失败原因。"""
	if provider_config.checkin_captcha:
		return execute_captcha_check_in_result(client, account_name, provider_config, headers)

	print(f'[NETWORK] {account_name}: Executing check-in')

	checkin_headers = headers.copy()
	checkin_headers.update({'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'})
	header_variants = [checkin_headers]
	if provider_config.api_user_key in checkin_headers:
		header_variants.append({k: v for k, v in checkin_headers.items() if k != provider_config.api_user_key})

	sign_in_url = f'{provider_config.domain}{provider_config.sign_in_path}'
	for attempt, variant in enumerate(header_variants):
		response = client.post(sign_in_url, headers=variant, timeout=30)

		# 与用户信息接口保持一致：new-api-user 失效时，退回到 session-only 请求。
		if response.status_code in (401, 403) and attempt < len(header_variants) - 1:
			continue

		return parse_check_in_result(account_name, response.status_code, response.text)

	return False, 'Check-in failed after all header variants'


def execute_check_in(client, account_name: str, provider_config, headers: dict) -> bool:
	"""兼容旧调用方，只返回签到是否成功。"""
	success, _ = execute_check_in_result(client, account_name, provider_config, headers)
	return success


def format_check_in_notification(detail: dict) -> str:
	"""格式化带余额与变化的单个账号通知。"""
	name = detail['name']
	quota = detail['after_quota']
	usage = detail['usage_increase']
	# Snapshot differences do not establish a new check-in award.
	balance_change = detail.get('balance_change', detail['check_in_reward'] - usage)
	success = detail.get('success', True)
	icon = '✅' if success else '❌'
	parts = [f'{icon} {name}｜余额 ${quota:.2f}']

	if not success:
		parts.append('签到失败')
	elif balance_change > 0:
		parts.append(f'+${balance_change:.2f}')
	if usage > 0:
		parts.append(f'消耗 ${usage:.2f}')
	extra_note = detail.get('extra_note')
	if isinstance(extra_note, str) and extra_note.strip():
		parts.append(extra_note.strip())

	return '｜'.join(parts)


def _gorouter_status_path(provider_config, month: str) -> str:
	status_path = provider_config.check_in_status_path or provider_config.sign_in_path
	separator = '&' if '?' in status_path else '?'
	return f'{status_path}{separator}month={month}'


async def _check_in_in_authenticated_page(
	page,
	account_name: str,
	provider_config,
	headers: dict,
	settings,
	*,
	status_only: bool = False,
	turnstile_required: bool = True,
	turnstile_site_key: str | None = None,
	expected_user_id: str | None = None,
) -> tuple[bool, dict | None, dict | None]:
	"""Read identity and daily status, submit at most once, then confirm with GETs.

	AnyRouter honors live ``GET /api/status`` Turnstile flags before the single
	POST so the site can toggle verification without a hardcoded site key.
	"""
	status, body = await request_in_page(page, provider_config.user_info_path, headers=headers)
	user_info_before = parse_user_info_response(status, body)
	if not user_info_before.get('success'):
		error = user_info_before.get('error', 'Unable to verify GoRouter identity')
		print(f'[FAILED] {account_name}: {error}')
		return False, user_info_before, attach_check_in_error(None, error)

	if expected_user_id is not None and str(user_info_before.get('user_id')) != expected_user_id:
		error = 'Authenticated profile does not match the logged-in account; no check-in submitted'
		return False, user_info_before, attach_check_in_error(user_info_before, error)

	identity = user_info_before.get('display_name') or user_info_before.get('username')
	identity_suffix = f' ({identity})' if identity else ''
	print(f'[SUCCESS] {account_name}: GoRouter identity verified{identity_suffix}')
	print(user_info_before['display'])

	month = datetime.now(ZoneInfo(DEFAULT_CHECK_IN_TIMEZONE)).strftime('%Y-%m')
	status_path = _gorouter_status_path(provider_config, month)
	status, body = await request_in_page(page, status_path, headers=headers)
	checked_today, status_error = parse_gorouter_checkin_status(status, body)
	if status_error:
		print(f'[FAILED] {account_name}: {status_error}')
		return False, user_info_before, attach_check_in_error(user_info_before, status_error)

	if status_only:
		print(f'[STATUS] {account_name}: Identity and daily status verified; checked_in_today={checked_today}')
		return True, user_info_before, {**user_info_before, 'status_only': True, 'checked_in_today': checked_today}

	if checked_today:
		print(f'[SUCCESS] {account_name}: Already checked in today')
		try:
			status, body = await request_in_page(page, provider_config.user_info_path, headers=headers)
			after = parse_user_info_response(status, body)
		except Exception as exc:
			after = {'success': False, 'balance_read_error': type(exc).__name__}
		return True, user_info_before, {**after, 'checked_in_today': True}

	if provider_config.name == 'anyrouter' and not turnstile_required:
		status, body = await request_in_page(page, '/api/status', headers=headers)
		detected, detected_key, settings_error = parse_newapi_turnstile_settings(status, body)
		if detected is True:
			if settings_error:
				print(f'[FAILED] {account_name}: {settings_error}')
				return (
					False,
					user_info_before,
					{
						**(attach_check_in_error(user_info_before, settings_error) or {}),
						'check_in_phase': 'not_submitted',
						'check_in_submitted': False,
					},
				)
			turnstile_required = True
			turnstile_site_key = detected_key
			print(f'[INFO] {account_name}: AnyRouter check-in requires Turnstile')
		elif settings_error:
			print(f'[WARN] {account_name}: {settings_error}; submitting without a Turnstile token')

	sign_in_path = provider_config.sign_in_path or provider_config.check_in_status_path
	last_error = None
	for attempt in range(1, GOROUTER_TURNSTILE_ATTEMPTS + 1):
		if attempt > 1:
			# 连续在同一页面铸 token 会被 Cloudflare 冷处理（停在 before-interactive
			# 既不回调也不报错），重新加载页面换一个干净的挑战上下文再试。
			await asyncio.sleep(GOROUTER_TURNSTILE_RETRY_DELAY_SECONDS)
			try:
				await page.reload(wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
				await wait_for_waf_ready(page, settings.wait_timeout_ms)
			except Exception as exc:
				debug_print(f'[WARN] {account_name}: Page reload before retry failed: {str(exc)[:80]}')

		token: str | None = ''
		turnstile_error: str | None = None
		if turnstile_required:
			token, turnstile_error = await solve_turnstile_in_page(
				page, turnstile_site_key or provider_config.turnstile_site_key
			)
		if turnstile_required and not token:
			last_error = turnstile_error or 'Turnstile token was not obtained'
			print(f'[WARN] {account_name}: {last_error} (attempt {attempt}/{GOROUTER_TURNSTILE_ATTEMPTS})')
			await reset_turnstile_in_page(page)
			continue

		if token:
			print(f'[NETWORK] {account_name}: Turnstile token minted, submitting check-in')
		else:
			print(f'[NETWORK] {account_name}: Submitting check-in')
		checkin_path = sign_in_path
		checkin_headers = headers.copy()
		if token and provider_config.turnstile_header:
			checkin_headers[provider_config.turnstile_header] = token
		elif token:
			separator = '&' if '?' in sign_in_path else '?'
			checkin_path = f'{sign_in_path}{separator}turnstile={quote(token, safe="")}'
		try:
			status, body = await request_in_page(
				page,
				checkin_path,
				method='POST',
				headers=checkin_headers,
			)
			submission_error = None
		except Exception as exc:
			# The write may have committed; do not log a URL containing the challenge token.
			status, body = 0, ''
			submission_error = f'Check-in submission transport error - {type(exc).__name__}'
			print(f'[WARN] {account_name}: {submission_error}; checking status without resubmitting')
		if turnstile_required:
			await reset_turnstile_in_page(page)
		succeeded, retry_turnstile, checkin_error = (
			(False, False, submission_error) if submission_error else parse_gorouter_checkin_result(status, body)
		)
		already_checked = any(keyword in (checkin_error or '').lower() for keyword in ALREADY_CHECKED_KEYWORDS)
		try:
			submission_payload = json.loads(body)
		except json.JSONDecodeError:
			submission_payload = None
		business_rejected = (
			status == 200 and isinstance(submission_payload, dict) and submission_payload.get('success') is False
		)
		if not succeeded and not already_checked and (business_rejected or retry_turnstile or 400 <= status < 500):
			# An explicit business/challenge/auth/rate rejection is not an ambiguous write.
			error = checkin_error or 'Check-in submission rejected'
			if business_rejected:
				error = f'签到被站点拒绝；未重复提交 ({error})'
			print(f'[FAILED] {account_name}: {error}')
			return (
				False,
				user_info_before,
				{
					**(attach_check_in_error(user_info_before, error) or {}),
					'check_in_phase': 'submission_rejected',
					'check_in_submitted': True,
				},
			)

		# Once POST was attempted, only bounded GET confirmation is permitted.
		last_error = checkin_error
		for confirmation in range(3):
			if confirmation:
				await asyncio.sleep(2)
			try:
				status, body = await request_in_page(page, status_path, headers=headers)
				checked_today, status_error = parse_gorouter_checkin_status(status, body)
			except Exception as exc:
				checked_today, status_error = False, f'Check-in status read error - {type(exc).__name__}'
			if checked_today:
				print(f'[SUCCESS] {account_name}: Check-in confirmed by checked_in_today')
				try:
					status, body = await request_in_page(page, provider_config.user_info_path, headers=headers)
					after = parse_user_info_response(status, body)
				except Exception as exc:
					after = {'success': False, 'balance_read_error': type(exc).__name__}
				return (
					True,
					user_info_before,
					{
						**after,
						'checked_in_today': True,
						'check_in_phase': 'confirmed',
						'check_in_submitted': True,
					},
				)
			last_error = status_error or last_error or 'Check-in was not reflected by checked_in_today'
			if status in (401, 403, 429):
				break
		error = f'签到已提交但结果未确认；未重复提交 ({last_error})'
		print(f'[FAILED] {account_name}: {error}')
		return (
			False,
			user_info_before,
			{
				**(attach_check_in_error(user_info_before, error) or {}),
				'check_in_phase': 'submitted_unconfirmed',
				'check_in_submitted': True,
			},
		)

	error = f'验证码未完成，签到未提交；需网页确认 ({last_error or "Turnstile token was not obtained"})'
	print(f'[FAILED] {account_name}: {error}')
	return (
		False,
		user_info_before,
		{
			**(attach_check_in_error(user_info_before, error) or {}),
			'check_in_phase': 'not_submitted',
			'check_in_submitted': False,
		},
	)


async def run_gorouter_check_in_in_page(
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	api_user_override: str | None = None,
	access_token_override: str | None = None,
	status_only: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""使用 GoRouter 官方页面的 Turnstile 流程执行签到。

	凭据优先用 access_token（NewAPI 的 PAT，不过期、无 session 绑定）；只有在
	没有 PAT 时才退回 ``new_api_refresh`` cookie —— 后者每次刷新都会轮换，重放
	超过 30 秒宽限期会连带吊销整个会话族，所以用持久化 Profile 保存轮换结果。
	签到通过站点配置的请求头或查询参数提交 token；token 由运行器自己渲染
	同一个 sitekey 取得，不依赖站点签到卡片的弹窗。结果只认服务端
	``checked_in_today``。
	"""
	if status_only and not (access_token_override or account.access_token):
		error = 'GoRouter status-only requires access_token'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)

	print(f'[PROCESSING] {account_name}: Starting browser for GoRouter check-in...')
	settings = load_browser_login_settings(
		account_name,
		provider_config.name,
		persist_profile=provider_config.persist_profile,
	)
	context = None

	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
		page = await context.new_page()
		await prepare_browser_page(page)

		user_cookies = parse_cookies(account.cookies) if account.cookies else {}
		refresh_cookie = user_cookies.get('new_api_refresh')
		if not isinstance(refresh_cookie, str) or not refresh_cookie:
			refresh_cookie = None

		access_token = access_token_override or account.access_token
		session_id = account.session_id
		# PAT 是不过期的凭据，有它就完全不用碰会轮换的 refresh cookie。
		use_refresh_flow = not access_token

		context_cookies = await context.cookies()
		has_persisted_refresh = any(
			cookie.get('name') == 'new_api_refresh' and cookie.get('value') for cookie in context_cookies
		)
		if not use_refresh_flow:
			print(f'[AUTH] {account_name}: Using access token from account configuration')
		elif refresh_cookie and not has_persisted_refresh:
			domain = provider_config.domain.split('://', 1)[-1].split('/', 1)[0]
			await context.add_cookies(
				[
					{
						'name': 'new_api_refresh',
						'value': refresh_cookie,
						'domain': domain,
						'path': '/api/user/auth',
						'httpOnly': True,
						'secure': True,
					}
				]
			)
			print(f'[AUTH] {account_name}: Loaded refresh cookie from account configuration')
		elif has_persisted_refresh:
			print(f'[AUTH] {account_name}: Reusing refresh cookie from browser profile')
		else:
			print(f'[WARN] {account_name}: No refresh cookie found in account or browser profile')

		login_url = f'{provider_config.domain}{provider_config.login_path}'
		for attempt in range(2):
			try:
				await page.goto(login_url, wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
				break
			except PlaywrightTimeoutError:
				if attempt:
					raise
				print(f'[WARN] {account_name}: Page navigation timed out; retrying once before account requests')
				await asyncio.sleep(2)
		await wait_for_waf_ready(page, settings.wait_timeout_ms)

		headers = {
			'Accept': 'application/json, text/plain, */*',
			'Content-Type': 'application/json',
			'X-Requested-With': 'XMLHttpRequest',
		}

		if use_refresh_flow and (has_persisted_refresh or refresh_cookie):
			refresh_status, refresh_body = await request_in_page(
				page,
				provider_config.auth_refresh_path,
				method='POST',
				headers=headers,
			)
			access_token, refreshed_session_id, refresh_error = parse_gorouter_refresh_response(
				refresh_status,
				refresh_body,
			)
			session_id = refreshed_session_id or session_id
			if not access_token and refresh_cookie and has_persisted_refresh:
				# A stale cache must not permanently hide a still-valid Secret cookie.
				domain = provider_config.domain.split('://', 1)[-1].split('/', 1)[0]
				await context.add_cookies(
					[
						{
							'name': 'new_api_refresh',
							'value': refresh_cookie,
							'domain': domain,
							'path': '/api/user/auth',
							'httpOnly': True,
							'secure': True,
						}
					]
				)
				refresh_status, refresh_body = await request_in_page(
					page,
					provider_config.auth_refresh_path,
					method='POST',
					headers=headers,
				)
				access_token, refreshed_session_id, refresh_error = parse_gorouter_refresh_response(
					refresh_status,
					refresh_body,
				)
				session_id = refreshed_session_id or session_id
			if not access_token:
				error = refresh_error or 'No usable GoRouter access token'
				print(f'[FAILED] {account_name}: {error}')
				return False, None, attach_check_in_error(None, error)

		if not access_token:
			error = 'GoRouter requires new_api_refresh or access_token'
			print(f'[FAILED] {account_name}: {error}')
			return False, None, attach_check_in_error(None, error)

		headers['Authorization'] = f'Bearer {access_token}'
		if session_id:
			headers['X-Auth-Session'] = session_id

		# 部分站点（如老魔公益站）除 Bearer 外还强制要求 New-Api-User，缺失时
		# 一律返回 401 "New-Api-User header not provided"。
		api_user = api_user_override or account.api_user
		if api_user and provider_config.api_user_key:
			headers[provider_config.api_user_key] = api_user

		return await _check_in_in_authenticated_page(
			page,
			account_name,
			provider_config,
			headers,
			settings,
			status_only=status_only,
			turnstile_required=provider_config.checkin_turnstile,
			expected_user_id=str(api_user) if provider_config.name == 'anyrouter' and api_user else None,
		)

	except Exception as e:
		error = f'Error during GoRouter check-in: {str(e)[:100]}'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)
	finally:
		if context is not None:
			await context.close()


async def run_check_in_in_page(
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	cookies_override: dict | None = None,
	api_user_override: str | None = None,
	access_token_override: str | None = None,
	page=None,
) -> tuple[bool, dict | None, dict | None]:
	"""在浏览器页面内完成查询与签到。

	机房 IP 上 Cloudflare 会校验 TLS(JA3)/HTTP2 指纹，Python 侧的 httpx 过不去；
	由页面自己发 fetch，指纹与挑战通过时一致，凭据也直接复用页面 cookie。

	传入 page（刚刚完成邮箱密码登录的那个页面）时直接复用，不再开第二个浏览器、
	不再 goto 登录页重新过 WAF —— 这一步以前是 30s 超时的主要来源。此时 page 的
	生命周期由调用方负责关闭。
	"""
	reuse_page = page is not None
	browser = None
	settings = None

	if reuse_page:
		print(f'[PROCESSING] {account_name}: Reusing logged-in page for in-page requests...')
	else:
		print(f'[PROCESSING] {account_name}: Starting browser for in-page requests...')
		settings = load_browser_login_settings(
			account_name,
			provider_config.name,
			persist_profile=provider_config.persist_profile,
		)
		launch_kwargs: dict = {'headless': True}
		proxy = get_playwright_proxy(use_proxy=provider_config.use_proxy)
		if proxy:
			launch_kwargs['proxy'] = proxy
		browser = await launch_async(**launch_kwargs)

	try:
		if not reuse_page:
			assert settings is not None
			timeout_ms = settings.wait_timeout_ms
			page = await browser.new_page()
			await prepare_browser_page(page)
			login_url = f'{provider_config.domain}{provider_config.login_path}'
			await page.goto(login_url, wait_until='domcontentloaded', timeout=timeout_ms)
			await wait_for_waf_ready(page, timeout_ms)
			await wait_for_cookies(page, provider_config.waf_cookie_names or [])

			# When email/password login was performed just before this function, the
			# authenticated cookies live in ``cookies_override`` rather than in the
			# original account configuration.  Reuse them in the browser context so
			# providers whose Python client stalls can still use the browser network
			# stack without losing the login session.
			user_cookies = cookies_override or (parse_cookies(account.cookies) if account.cookies else {})
			if user_cookies:
				# WAF cookies are tied to the runner's current IP/browser fingerprint. Keep the
				# fresh values obtained above instead of overwriting them with cookies copied
				# from the user's local browser.
				waf_cookie_names = set(provider_config.waf_cookie_names or [])
				user_cookies = {name: value for name, value in user_cookies.items() if name not in waf_cookie_names}
				domain = provider_config.domain.split('://', 1)[-1]
				await page.context.add_cookies(
					[
						{'name': name, 'value': value, 'domain': domain, 'path': '/'}
						for name, value in user_cookies.items()
					]
				)

		headers = {'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}
		api_user = api_user_override or account.api_user
		if api_user:
			headers[provider_config.api_user_key] = api_user
		access_token = access_token_override or account.access_token
		if access_token:
			headers['Authorization'] = f'Bearer {access_token}'

		status, body = await request_in_page(page, provider_config.user_info_path, headers=headers)
		user_info_before = parse_user_info_response(status, body)
		if user_info_before.get('success'):
			print(user_info_before['display'])
		else:
			print(f'[WARN] {account_name}: {user_info_before.get("error")}')
			if status in (401, 403):
				error = (
					f'Authentication failed - HTTP {status}; session cookie may be expired. '
					'Update the cookie or configure username/password for automatic login.'
				)
				print(f'[FAILED] {account_name}: {error}')
				return False, user_info_before, attach_check_in_error(user_info_before, error)

		success = True
		check_in_error: str | None = None
		if provider_config.needs_manual_check_in():
			print(f'[NETWORK] {account_name}: Executing check-in')
			status, body = await request_in_page(
				page,
				provider_config.sign_in_path,
				method='POST',
				headers=headers,
			)
			success, check_in_error = parse_check_in_result(account_name, status, body)

		status, body = await request_in_page(page, provider_config.user_info_path, headers=headers)
		user_info_after = parse_user_info_response(status, body)

		if not provider_config.needs_manual_check_in():
			success = user_info_after.get('success', False)
			if success:
				print(f'[INFO] {account_name}: Check-in completed automatically (triggered by user info request)')
			else:
				check_in_error = user_info_after.get('error', 'Auto check-in failed')

		if not success:
			user_info_after = attach_check_in_error(user_info_after, check_in_error)

		return success, user_info_before, user_info_after

	except Exception as e:
		error = f'Error during in-page check-in: {str(e)[:100]}'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)
	finally:
		# 复用外部传入的 page 时不关浏览器，交回调用方统一释放。
		if browser is not None:
			await browser.close()


_PROXY_ALLOCATOR = None
_FREE_PROXY_ROTATOR: FreeProxyRotator | None = None


def _get_free_proxy_rotator() -> FreeProxyRotator | None:
	global _FREE_PROXY_ROTATOR
	config = load_free_proxy_config()
	if config is None:
		return None
	mask_tokens(config.password, config.base_url)
	if _FREE_PROXY_ROTATOR is None or _FREE_PROXY_ROTATOR.config != config:
		_FREE_PROXY_ROTATOR = FreeProxyRotator(config)
	return _FREE_PROXY_ROTATOR


async def _run_with_free_proxy_rotation(
	account: AccountConfig,
	account_name: str,
	provider_config,
	rotator: FreeProxyRotator,
	runner,
	label: str,
	should_retry=None,
) -> tuple[bool, dict | None, dict | None]:
	"""从 Free Proxy 池分配独立住宅出口；失败即冷却节点并自动切换下一个节点重试。"""
	if not provider_config.use_proxy or not get_proxy_server(use_proxy=provider_config.use_proxy):
		error = f'{label} requires a proxy with a verified distinct exit IP'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)
	available_nodes = get_mihomo_nodes(include_unhealthy=True)
	if rotator.config.proxy_node not in available_nodes:
		error = f'{label} Free Proxy gateway node "{rotator.config.proxy_node}" is not in the Mihomo pool'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)

	tried_node_ids: set[str] = set()
	last_result: tuple[bool, dict | None, dict | None] | None = None
	for attempt in range(1, rotator.config.max_attempts + 1):
		try:
			node_id, verified_ip = rotator.switch_next_distinct_node(
				account.provider,
				account_name,
				ip_probe=lambda node: probe_proxy_ip(node, provider_config.domain),
				tried_node_ids=tried_node_ids,
			)
		except ProxyNodeSwitchError as exc:
			error = str(exc)
			print(f'[FAILED] {account_name}: {error}')
			return last_result or (False, None, attach_check_in_error(None, error))

		try:
			with active_proxy_node(rotator.config.proxy_node, account_name=account_name):
				result = await runner()
		except ProxyNodeSwitchError as exc:
			rotator.mark_used(account.provider, account_name, node_id, verified_ip, cooldown=True)
			error = str(exc)
			print(
				f'[WARN] {account_name}: Free Proxy "{node_id}" switch failed ({attempt}/{rotator.config.max_attempts}): {error}'
			)
			last_result = (False, None, attach_check_in_error(None, error))
			continue

		if result[0]:
			rotator.mark_used(account.provider, account_name, node_id, verified_ip, cooldown=False)
			return result

		rotator.mark_used(account.provider, account_name, node_id, verified_ip, cooldown=True)
		last_result = result
		if should_retry is not None and not should_retry(result):
			print(
				f'[INFO] {account_name}: {label} failure is not retryable on another exit; stopping Free Proxy rotation'
			)
			return result
		if attempt < rotator.config.max_attempts:
			print(
				f'[WARN] {account_name}: {label} check-in failed on Free Proxy "{node_id}" '
				f'({attempt}/{rotator.config.max_attempts}), rotating to next node...'
			)
	return last_result or (
		False,
		None,
		attach_check_in_error(None, f'{label} check-in failed across Free Proxy nodes'),
	)


async def _process_91token_with_free_proxy(
	account: AccountConfig,
	account_name: str,
	provider_config,
	rotator: FreeProxyRotator,
) -> tuple[bool, dict | None, dict | None]:
	return await _run_with_free_proxy_rotation(
		account,
		account_name,
		provider_config,
		rotator,
		lambda: run_91token_check_in(account, provider_config, turnstile_attempts=1),
		'91Token',
	)


async def _process_nianhuacloud_with_free_proxy(
	account: AccountConfig,
	account_name: str,
	provider_config,
	rotator: FreeProxyRotator,
) -> tuple[bool, dict | None, dict | None]:
	return await _run_with_free_proxy_rotation(
		account,
		account_name,
		provider_config,
		rotator,
		lambda: run_nianhuacloud_check_in(account, account_name, provider_config),
		'NianhuaCloud',
		should_retry=_should_retry_nianhuacloud_result,
	)


def _should_retry_nianhuacloud_result(result: tuple[bool, dict | None, dict | None]) -> bool:
	_success, _before, after = result
	if not isinstance(after, dict):
		return True
	if after.get('check_in_submitted') is True or after.get('check_in_submission_uncertain') is True:
		return False
	if after.get('checked_in_today') is True:
		return False
	error = str(after.get('check_in_error') or after.get('error') or '')
	lowered = error.lower()
	non_retryable_markers = (
		'invalid_credentials',
		'incorrect password',
		'invalid password',
		'account id is invalid',
		'does not match configured',
		'requires a session cookie',
		'session cookie 已过期',
		'read-only',
		'今日签到未开放',
		'规则不可用',
	)
	return not any(marker in lowered or marker in error for marker in non_retryable_markers)


def resolve_account_proxy_node(account: AccountConfig, provider_config, provider_account_index: int) -> str | None:
	"""从当前 GLaDOS 订阅动态分配节点，并跨运行保持 24 小时不重复。"""
	global _PROXY_ALLOCATOR
	if account.proxy_node or provider_config.proxy_node or provider_config.proxy_nodes:
		raise ValueError(f'Provider "{account.provider}" contains a fixed proxy node configuration')
	# 未启用代理或本地无 Mihomo 端点（如本地/测试）时不切换节点。
	requires_distinct_ip = account.provider in {'sheapi', '91token'}
	if not provider_config.use_proxy or not get_proxy_server(use_proxy=provider_config.use_proxy):
		if requires_distinct_ip:
			raise ProxyNodeSwitchError(f'{account.provider} requires a proxy with a verified distinct exit IP')
		return None
	nodes = get_mihomo_nodes()
	if account.provider == '91token' and _91token_proxy_allowlist():
		available = set(nodes)
		nodes = [node for node in _91token_proxy_allowlist() if node in available]
		if len(nodes) == 1:
			return nodes[0]
	if not nodes:
		if requires_distinct_ip:
			raise ProxyNodeSwitchError(
				f'{account.provider} residential proxy node is not in the Mihomo pool'
				if account.provider == '91token' and _91token_proxy_allowlist()
				else f'{account.provider} proxy node pool is unavailable'
			)
		return None
	if _PROXY_ALLOCATOR is None or _PROXY_ALLOCATOR.nodes != nodes:
		_PROXY_ALLOCATOR = ProxyNodeAllocator(nodes)
	ip_probe = (lambda node: probe_proxy_ip(node, provider_config.domain)) if requires_distinct_ip else None
	allocation_provider = account.provider
	return _PROXY_ALLOCATOR.assign(
		allocation_provider, account.name or f'account-{provider_account_index + 1}', ip_probe=ip_probe
	)


def _parse_91token_http_response(response) -> dict | None:
	if response.status_code != 200 or response.headers.get('cf-mitigated', '').strip().lower() == 'challenge':
		return None
	try:
		payload = response.json()
	except (ValueError, RecursionError):
		return None
	if not isinstance(payload, dict) or payload.get('success') is not True:
		return None

	return payload


def _91token_rejection_reason(response: httpx.Response) -> str:
	"""只向公开日志写入已知的站点提示，登录响应可能包含凭据。"""
	if response.headers.get('cf-mitigated', '').strip().lower() == 'challenge':
		return '请在官网完成网页验证'
	try:
		payload = response.json()
	except (ValueError, RecursionError):
		return ''
	if not isinstance(payload, dict) or payload.get('success') is not False:
		return ''
	if payload.get('code') == 'AUTH_SESSION_LIMIT':
		return '活跃登录会话已达上限，请在官网「安全与访问」退出其他会话'
	if payload.get('code') == 'AUTH_SESSION_ISSUANCE_LIMIT':
		return '近期登录次数过多，请稍后再登录'
	message = payload.get('message')
	for english, chinese in (
		('Already checked in today', '今日已签到'),
		('This IP address has already checked in today', '该 IP 今天已经签到过了'),
		('Check-in failed: quota update error', '签到失败：更新额度出错'),
		('Check-in failed, please try again later', '签到失败，请稍后重试'),
		('Turnstile token is empty', '请在官网完成网页验证'),
		('Captcha token is empty', '请在官网完成网页验证'),
		('Captcha verification failed, please refresh and try again!', '验证码校验失败，请刷新后重试'),
	):
		if message in (english, chinese):
			return chinese
	return '站点拒绝了请求，请在官网查看提示'


class _91TokenPageResponse:
	def __init__(self, status_code: int, body: str):
		self.status_code = status_code
		self._body = body
		self.headers: dict[str, str] = {}

	def json(self):
		return json.loads(self._body)


class _91TokenPageClient:
	"""用页面内 fetch 提交 91Token 请求，保留阿里云验证参数绑定的浏览器会话。"""

	def __init__(self, page):
		self.page = page
		self.headers = {'Accept': 'application/json'}

	async def get(self, path: str, params: dict | None = None) -> _91TokenPageResponse:
		url = f'{path}?{urlencode(params)}' if params else path
		status, body = await request_in_page(self.page, url, headers=self.headers)
		return _91TokenPageResponse(status, body)

	async def post(self, path: str, headers: dict | None = None, json: dict | None = None) -> _91TokenPageResponse:
		merged = {**self.headers, **(headers or {})}
		if json is not None:
			merged.setdefault('Content-Type', 'application/json')
		status, body = await request_in_page(self.page, path, method='POST', headers=merged, json_body=json)
		return _91TokenPageResponse(status, body)


def _91token_captcha_provider(config: dict) -> str:
	"""Match the site's captcha picker: explicit provider, then Aliyun, then Turnstile."""
	provider = str(config.get('captcha_provider') or '').strip().lower()
	if provider in ('slider', 'turnstile', 'aliyun'):
		return provider
	if config.get('aliyun_captcha_enabled') is True:
		return 'aliyun'
	site_key = config.get('turnstile_site_key')
	if config.get('turnstile_check') is True and isinstance(site_key, str) and site_key.strip():
		return 'turnstile'
	return 'slider'


def _91token_aliyun_settings(config: dict, purpose: str) -> tuple[str, str, str]:
	prefix = str(config.get('aliyun_captcha_prefix') or '').strip()
	region = str(config.get('aliyun_captcha_region') or 'cn').strip().lower() or 'cn'
	scene_key = 'aliyun_captcha_checkin_scene_id' if purpose == 'checkin' else 'aliyun_captcha_scene_id'
	scene_id = str(config.get(scene_key) or config.get('aliyun_captcha_scene_id') or '').strip()
	if not prefix or not scene_id or region not in ('cn', 'sgp'):
		raise ValueError('91Token Aliyun captcha settings are invalid; no verification submitted')
	return prefix, region, scene_id


async def _91token_aliyun_captcha_token(page, purpose: str, config: dict) -> str:
	prefix, region, scene_id = _91token_aliyun_settings(config, purpose)
	encrypted_scene_id = ''
	if config.get('aliyun_captcha_encrypted') is True:
		status, body = await request_in_page(
			page,
			f'/api/captcha/aliyun/scene?purpose={purpose}',
			headers={'Accept': 'application/json'},
		)
		payload = _parse_91token_http_response(_91TokenPageResponse(status, body))
		data = payload.get('data') if payload is not None else None
		if not isinstance(data, dict):
			raise ValueError(f'91Token Aliyun captcha scene unavailable (HTTP {status})')
		encrypted_scene_id = str(data.get('encrypted_scene_id') or '').strip()
		scene_id = str(data.get('scene_id') or scene_id).strip() or scene_id
		if not encrypted_scene_id:
			raise ValueError('91Token Aliyun captcha encrypted scene is unavailable')
	last_error = 'Aliyun captcha token was not obtained'
	for attempt in range(1, 4):
		token, error = await solve_aliyun_captcha_in_page(
			page,
			scene_id=scene_id,
			prefix=prefix,
			region=region,
			encrypted_scene_id=encrypted_scene_id,
		)
		if isinstance(token, str) and re.fullmatch(r'[!-~]+', token):
			mask_tokens(token)
			await reset_aliyun_captcha_in_page(page)
			return token
		last_error = error or last_error
		await reset_aliyun_captcha_in_page(page)
		if attempt < 3:
			print(f'[WARN] 91Token Aliyun captcha retry ({attempt}/3): {last_error}')
			if config.get('aliyun_captcha_encrypted') is True:
				status, body = await request_in_page(
					page,
					f'/api/captcha/aliyun/scene?purpose={purpose}',
					headers={'Accept': 'application/json'},
				)
				payload = _parse_91token_http_response(_91TokenPageResponse(status, body))
				data = payload.get('data') if payload is not None else None
				if isinstance(data, dict) and data.get('encrypted_scene_id'):
					encrypted_scene_id = str(data['encrypted_scene_id']).strip()
					scene_id = str(data.get('scene_id') or scene_id).strip() or scene_id
	raise ValueError(f'91Token Aliyun captcha incomplete ({last_error}); no check-in submitted')


_91TOKEN_SIGN_IN_URL = 'https://91token.com/sign-in'


def _91token_proxy_allowlist() -> list[str]:
	"""Named Mihomo nodes that 91Token may use. Empty means the normal distinct-IP pool."""
	return [item.strip() for item in os.getenv('CHECKIN_91TOKEN_PROXY_NODES', '').split(',') if item.strip()]


def _91token_turnstile_rejected(error: str) -> bool:
	"""Reserve an exit after any Turnstile failure, including 600*, 300*, stalls and render errors.

	One public IP can check in only one account per day, so a later account must not reuse it.
	"""
	return 'Turnstile' in error


def _rotate_91token_rejected_exit(account: AccountConfig) -> None:
	"""Retire the exit Cloudflare just rejected and switch Mihomo before the next widget."""
	if len(_91token_proxy_allowlist()) == 1:
		return
	if _PROXY_ALLOCATOR is None or not account.name:
		return
	current = get_current_mihomo_node()
	if not current:
		return
	try:
		replacement = _PROXY_ALLOCATOR.replace(account.provider, account.name, current)
	except ProxyNodeSwitchError as exc:
		print(f'[WARN] {account.name}: 91Token exit was not replaced: {exc}')
		return
	if not replacement or replacement == current:
		return
	if switch_mihomo_node(replacement):
		print(f'[INFO] {account.name}: Rotated 91Token exit from "{current}" to "{replacement}"')
		return
	print(f'[WARN] {account.name}: Failed to switch 91Token exit to "{replacement}"')


async def _91token_turnstile_token(
	page,
	config: dict,
	account: AccountConfig,
	*,
	timeout_ms: int,
	max_attempts: int = GOROUTER_TURNSTILE_ATTEMPTS,
) -> str:
	site_key = str(config.get('turnstile_site_key') or '').strip()
	if not site_key:
		raise ValueError('91Token Turnstile settings are invalid; no verification submitted')
	attempts = max(1, max_attempts)
	last_error = 'Turnstile token was not obtained'
	for attempt in range(1, attempts + 1):
		# Match the sites that already pass Turnstile: solve on the freshly loaded
		# official page with the full timeout, and only reload after a stall. A
		# short timeout plus continue_after_error keeps a dead widget alive and
		# reports the stall before Cloudflare finishes the interactive challenge.
		token, error = await solve_turnstile_in_page(page, site_key)
		await reset_turnstile_in_page(page)
		if isinstance(token, str) and re.fullmatch(r'[!-~]+', token):
			mask_tokens(token)
			return token
		last_error = error or last_error
		stalled = 'stalled' in str(last_error) or 'did not become interactive' in str(last_error)
		if not stalled or attempt >= attempts:
			break
		print(f'[WARN] 91Token Turnstile retry ({attempt}/{attempts}): {last_error}')
		await page.goto(_91TOKEN_SIGN_IN_URL, wait_until='domcontentloaded', timeout=timeout_ms)
		await wait_for_waf_ready(page, timeout_ms)
		await asyncio.sleep(GOROUTER_TURNSTILE_RETRY_DELAY_SECONDS)
	raise ValueError(f'91Token Turnstile incomplete ({last_error}); no check-in submitted')


async def _91token_captcha_token(client: httpx.AsyncClient, path: str) -> str:
	from captcha_ocr.slider import solve_challenge

	# Pace CAPTCHA requests when processing multiple accounts from one IP.
	await asyncio.sleep(5)
	headers = {'X-Captcha-Request': '1'}
	started = time.monotonic()
	response = await client.post(path, headers=headers)
	payload = _parse_91token_http_response(response)
	challenge = payload.get('data') if payload is not None else None
	if not isinstance(challenge, dict):
		raise ValueError(f'91Token slider challenge unavailable (HTTP {response.status_code})')
	challenge_id, expires = challenge.get('id'), challenge.get('expires_in')
	if not isinstance(challenge_id, str) or not challenge_id or type(expires) is not int or expires <= 0:
		raise ValueError('91Token slider challenge has invalid identity or expiry')
	try:
		x = solve_challenge(challenge)
	except ValueError:
		raise ValueError('91Token slider match invalid or ambiguous; no verification submitted') from None
	if time.monotonic() - started >= expires:
		raise ValueError('91Token slider challenge expired; no verification submitted')
	started = time.monotonic()
	response = await client.post(f'{path}/verify', headers=headers, json={'id': challenge_id, 'x': x})
	payload = _parse_91token_http_response(response)
	verification = payload.get('data') if payload is not None else None
	if not isinstance(verification, dict):
		raise ValueError(f'91Token slider verification rejected (HTTP {response.status_code}); no check-in submitted')
	token, expires = verification.get('token'), verification.get('expires_in')
	if (
		not isinstance(token, str)
		or not re.fullmatch(r'[!-~]+', token)
		or type(expires) is not int
		or expires <= 0
		or time.monotonic() - started >= expires
	):
		raise ValueError('91Token slider verification returned an invalid or expired token; no check-in submitted')
	mask_tokens(token)
	return token


async def _91token_dashboard_logout(client: httpx.AsyncClient) -> None:
	try:
		response = await client.post(
			'/api/user/auth/logout', headers={'Origin': 'https://91token.com', 'Referer': 'https://91token.com/'}
		)
		if _parse_91token_http_response(response) is not None:
			return
	except httpx.HTTPError:
		pass
	print('WARNING: 91Token temporary dashboard session logout was not confirmed')


async def _91token_dashboard_login(
	client, username: str, password: str, config: dict, captcha_token: str | None = None
) -> tuple[str, str, dict]:
	if config.get('password_login_enabled') is not True:
		raise ValueError('91Token password login settings unavailable or login disabled; no login submitted')
	if config.get('password_login_encryption_enabled') is not False:
		raise ValueError('91Token password encryption is required or unknown; use the website to log in')
	if type(config.get('login_captcha_required')) is not bool:
		raise ValueError('91Token login verification settings are invalid; no login submitted')
	headers = {}
	if config['login_captcha_required']:
		token = captcha_token
		if not token:
			if _91token_captcha_provider(config) != 'slider':
				raise ValueError('91Token login verification was not completed; no login submitted')
			token = await _91token_captcha_token(client, '/api/captcha/login')
		headers['X-Captcha-Token'] = token
	response = await client.post('/api/user/login', headers=headers, json={'username': username, 'password': password})
	payload = _parse_91token_http_response(response)
	bundle = payload.get('data') if payload is not None else None
	if not isinstance(bundle, dict):
		reason = _91token_rejection_reason(response) or '请在官网登录时查看提示'
		raise ValueError(f'91Token dashboard login rejected (HTTP {response.status_code}): {reason}')
	token, expires, session, user = (
		bundle.get(key) for key in ('access_token', 'access_expires_at', 'session', 'user')
	)
	sid = session.get('sid') if isinstance(session, dict) else None
	mask_tokens(token if isinstance(token, str) else None, sid if isinstance(sid, str) else None)
	if (
		not isinstance(token, str)
		or not re.fullmatch(r'[!-~]+', token)
		or not isinstance(sid, str)
		or not re.fullmatch(r'[!-~]+', sid)
	):
		raise ValueError('91Token dashboard login requires a valid login session; no check-in submitted')
	client.headers.update({'Authorization': f'Bearer {token}', 'X-Auth-Session': sid})
	if (
		type(expires) not in (int, float)
		or not math.isfinite(expires)
		or expires <= time.time()
		or not isinstance(user, dict)
		or not re.fullmatch(r'[0-9]+', str(user.get('id', '')))
	):
		await _91token_dashboard_logout(client)
		raise ValueError('91Token dashboard login requires a valid login session; no check-in submitted')
	return token, sid, user


def _finalize_91token_proxy_allocation(
	account: AccountConfig,
	result: tuple[bool, dict | None, dict | None],
) -> None:
	if _PROXY_ALLOCATOR is None or not account.name:
		return
	success, _before, after = result
	if not isinstance(after, dict):
		return
	error = str(after.get(CHECK_IN_ERROR_KEY, ''))
	if after.get('check_in_submitted') is False:
		if _91token_turnstile_rejected(error):
			_PROXY_ALLOCATOR.quarantine(account.provider, account.name)
		else:
			_PROXY_ALLOCATOR.release(account.provider, account.name)
	elif not success and '该 IP 今天已经签到过了' in error:
		_PROXY_ALLOCATOR.quarantine(account.provider, account.name)


async def run_91token_check_in(
	account: AccountConfig,
	provider_config=None,
	*,
	turnstile_attempts: int | None = None,
) -> tuple[bool, dict | None, dict | None]:
	result = await _run_91token_check_in_impl(account, provider_config, turnstile_attempts=turnstile_attempts)
	_finalize_91token_proxy_allocation(account, result)
	return result


async def _run_91token_check_in_impl(
	account: AccountConfig,
	provider_config=None,
	*,
	turnstile_attempts: int | None = None,
) -> tuple[bool, dict | None, dict | None]:
	before: dict | None = None
	submitted = False
	phase = 'not_submitted'

	def failed(error: str) -> tuple[bool, dict | None, dict | None]:
		return (
			False,
			before,
			{
				'success': False,
				CHECK_IN_ERROR_KEY: error,
				'check_in_phase': phase,
				'check_in_submitted': submitted,
			},
		)

	expected_id = str(account.api_user or '').strip()
	access_token = account.access_token
	username, password = account.get_login_identifier(), account.password
	try:
		logins = json.loads(os.getenv('CHECKIN_91TOKEN_LOGINS') or '{}')
	except (ValueError, RecursionError):
		return failed('91Token login Secret is not valid JSON')
	if not isinstance(logins, dict):
		return failed('91Token login Secret must map account names to login credentials')
	if account.name in logins:
		login = logins[account.name]
		if not isinstance(login, dict):
			return failed('91Token login Secret has invalid account credentials')
		username, password = login.get('username'), login.get('password')
		if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
			return failed('91Token login Secret requires a username and password')
	password_login = (
		isinstance(username, str) and bool(username.strip()) and isinstance(password, str) and bool(password)
	)
	if (username or password) and not password_login:
		return failed('91Token password login requires complete credentials')
	if (
		not re.fullmatch(r'[0-9]+', expected_id)
		or not password_login
		and (not isinstance(access_token, str) or not re.fullmatch(r'[!-~]+', access_token))
	):
		return failed('91Token requires a valid account ID and access token')
	mask_tokens(password, access_token)
	redactions = [password, access_token]
	use_proxy = provider_config.use_proxy if provider_config is not None else True
	client_kwargs: dict = {
		'base_url': 'https://91token.com',
		'headers': {'Accept': 'application/json'},
		'trust_env': False,
		'follow_redirects': False,
		'timeout': 30.0,
	}
	proxy_url = get_proxy_server(use_proxy=use_proxy)
	if proxy_url:
		client_kwargs['proxy'] = proxy_url
		print(f'[INFO] {account.name or "91Token"}: HTTP client proxy enabled')
	elif use_proxy:
		return failed('91Token requires a proxy with a verified distinct exit IP')
	context = None
	try:
		async with httpx.AsyncClient(**client_kwargs) as status_client:
			payload = _parse_91token_http_response(await status_client.get('/api/status'))
			config = payload.get('data') if payload is not None else None
		if not isinstance(config, dict) or not config:
			return failed('91Token 验证配置不可用，签到未提交')
		captcha_provider = _91token_captcha_provider(config)
		aliyun = captcha_provider == 'aliyun'
		if captcha_provider == 'turnstile' and not str(config.get('turnstile_site_key') or '').strip():
			return failed('91Token Turnstile settings are invalid; no verification submitted')
		reward_requires_captcha = aliyun and config.get('checkin_captcha_required') is True

		async def run_with_client(client) -> tuple[bool, dict | None, dict | None]:
			nonlocal before, submitted, phase, access_token
			client.headers['New-Api-User'] = expected_id
			session_id = None
			try:
				if password_login:
					try:
						login_token = None
						if config.get('login_captcha_required') is True:
							if aliyun:
								login_token = await _91token_aliyun_captcha_token(client.page, 'login', config)
							elif captcha_provider == 'turnstile':
								login_token = await _91token_turnstile_token(
									client.page,
									config,
									account,
									timeout_ms=settings.wait_timeout_ms,
									max_attempts=turnstile_attempts or GOROUTER_TURNSTILE_ATTEMPTS,
								)
						access_token, session_id, user = await _91token_dashboard_login(
							client, username, password, config, captcha_token=login_token
						)
					except ValueError as exc:
						return failed(f'91Token dashboard login: {exc}')
					client.headers['New-Api-User'] = str(user['id'])
					redactions.extend((access_token, session_id))
					if str(user['id']) != expected_id or user.get('username') != username:
						return failed('91Token dashboard login identity does not match the configured account')
				else:
					client.headers['Authorization'] = f'Bearer {access_token}'
				response = await client.get('/api/user/self')
				payload = _parse_91token_http_response(response)
				profile = payload.get('data') if payload is not None else None
				if not isinstance(profile, dict) or str(profile.get('id')) != expected_id:
					return failed(f'91Token profile could not be verified (HTTP {response.status_code})')

				before = {'success': True}
				try:
					quota, used_quota = newapi_quota_pair(profile)
				except (ValueError, OverflowError):
					pass
				else:
					before.update(quota=quota, used_quota=used_quota)

				month = datetime.now(ZoneInfo(DEFAULT_CHECK_IN_TIMEZONE)).strftime('%Y-%m')
				checkin_path = '/api/user/daily-reward'
				response = await client.get(checkin_path, params={'month': month})
				payload = _parse_91token_http_response(response)
				data = payload.get('data') if payload is not None else None
				stats = data.get('stats') if isinstance(data, dict) else None
				checked_today = stats.get('checked_in_today') if isinstance(stats, dict) else None
				if not isinstance(checked_today, bool):
					reason = ''
					try:
						error_payload = response.json()
					except ValueError:
						pass
					else:
						message = error_payload.get('message') if isinstance(error_payload, dict) else None
						if isinstance(message, str):
							for secret in redactions:
								if secret:
									message = message.replace(secret, '[REDACTED]')
							reason = ': ' + ' '.join(message.split())[:180]
					return failed(
						f'91Token check-in status could not be verified (HTTP {response.status_code}){reason}'
					)
				if checked_today:
					return True, before, {**before, 'checked_in_today': True, 'check_in_submitted': False}

				try:
					if aliyun:
						if not reward_requires_captcha:
							raise ValueError('暂不支持当前签到配置，签到未提交')
						token = await _91token_aliyun_captcha_token(client.page, 'checkin', config)
					elif captcha_provider == 'turnstile':
						token = await _91token_turnstile_token(
							client.page, config, account, timeout_ms=settings.wait_timeout_ms
						)
					else:
						token = await _91token_captcha_token(client, f'{checkin_path}/captcha')
				except ValueError as exc:
					return failed(f'91Token reward verification: {exc}')
				submitted = True
				phase = 'submitted_unconfirmed'
				reason = ''
				try:
					response = await client.post(checkin_path, headers={'X-Captcha-Token': token})
				except httpx.HTTPError:
					pass
				else:
					reason = _91token_rejection_reason(response)
					if 300 <= response.status_code < 500 or (
						response.status_code == 200 and reason and reason != '今日已签到'
					):
						phase = 'submission_rejected'
						return failed(
							f'91Token check-in rejected (HTTP {response.status_code}): {reason or "请在官网查看提示"}'
						)
				response = await client.get(checkin_path, params={'month': month})
				payload = _parse_91token_http_response(response)
				data = payload.get('data') if payload is not None else None
				stats = data.get('stats') if isinstance(data, dict) else None
				if not isinstance(stats, dict) or stats.get('checked_in_today') is not True:
					if reason == '今日已签到':
						return failed('91Token 提示今日已签到，但当前账号的签到记录尚未确认')
					return failed(f'91Token check-in was not confirmed (HTTP {response.status_code}); not resubmitted')
				after = {'success': False}
				try:
					response = await client.get('/api/user/self')
					payload = _parse_91token_http_response(response)
					profile = payload.get('data') if payload is not None else None
					if isinstance(profile, dict) and str(profile.get('id')) == expected_id:
						quota, used_quota = newapi_quota_pair(profile)
						after.update(success=True, quota=quota, used_quota=used_quota)
				except (httpx.HTTPError, ValueError, OverflowError):
					pass
				return (
					True,
					before,
					{
						**after,
						'checked_in_today': True,
						'check_in_submitted': True,
						'check_in_phase': 'confirmed',
					},
				)
			finally:
				if session_id:
					await _91token_dashboard_logout(client)

		if captcha_provider in ('aliyun', 'turnstile'):
			settings = load_browser_login_settings(account.name or '91Token', '91token', persist_profile=False)
			context = await launch_login_context(settings, use_proxy=use_proxy)
			page = await context.new_page()
			await prepare_browser_page(page)
			entry_url = _91TOKEN_SIGN_IN_URL if captcha_provider == 'turnstile' else 'https://91token.com/'
			await page.goto(entry_url, wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
			await wait_for_waf_ready(page, settings.wait_timeout_ms)
			kind = 'Aliyun captcha' if captcha_provider == 'aliyun' else 'Turnstile'
			print(f'[INFO] {account.name or "91Token"}: Browser {kind} session enabled')
			return await run_with_client(_91TokenPageClient(page))

		async with httpx.AsyncClient(**client_kwargs) as client:
			return await run_with_client(client)
	except (httpx.HTTPError, ValueError, ZoneInfoNotFoundError):
		return failed('91Token HTTP request failed')
	except Exception as exc:
		return failed(f'91Token browser request failed ({type(exc).__name__})')
	finally:
		if context is not None:
			await context.close()


class _RuachatError(ValueError):
	pass


def _ruachat_response(response: httpx.Response, operation: str) -> dict:
	try:
		payload = response.json()
	except (ValueError, RecursionError):
		payload = None
	if (
		response.status_code != 200
		or not isinstance(payload, dict)
		or payload.get('success') is not True
		or not isinstance(payload.get('data'), dict)
	):
		raise _RuachatError(f'rua.chat {operation} failed (HTTP {response.status_code})')
	return payload['data']


async def _ruachat_follow_redirects(client: httpx.AsyncClient, response: httpx.Response) -> httpx.Response:
	for _ in range(12):
		if not response.is_redirect:
			if response.status_code != 200:
				raise _RuachatError(f'rua.chat SSO navigation failed (HTTP {response.status_code})')
			return response
		url = response.url.join(response.headers.get('location', ''))
		if (
			url.scheme != 'https'
			or url.host not in ('api.rua.chat', 'auth.rua.chat')
			or url.port not in (None, 443)
			or url.userinfo
		):
			raise _RuachatError('rua.chat SSO returned an untrusted redirect')
		response = await client.get(url)
	raise _RuachatError('rua.chat SSO redirect limit reached')


async def _ruachat_sso_login(client: httpx.AsyncClient, identifier: str, password: str) -> dict:
	response = await _ruachat_follow_redirects(
		client, await client.get('/api/sso/start', params={'redirect': '/rewards/checkin'})
	)
	if response.url.host != 'auth.rua.chat' or response.url.path != '/account/':
		raise _RuachatError('rua.chat SSO did not reach the account login page')
	query_items = parse_qsl(response.url.query.decode('ascii'), keep_blank_values=True)
	flow = 'rua-chat-authentication-flow'
	if dict(query_items).get('flow') != flow:
		raise _RuachatError('rua.chat SSO returned an unsupported login flow')
	query = urlencode([(key, value) for key, value in query_items if key != 'flow'])
	auth_origin = 'https://auth.rua.chat'
	if not any(cookie.name == 'authentik_csrf' for cookie in client.cookies.jar):
		await _ruachat_follow_redirects(client, await client.get(f'{auth_origin}/if/flow/{flow}/?{query}&ak_native=1'))
	executor = f'{auth_origin}/api/v3/flows/executor/{flow}/'
	response = await client.get(executor, params={'query': query})
	stages = set()
	for _ in range(6):
		if response.is_redirect:
			response = await client.get(executor, params={'query': query})
			continue
		try:
			challenge = response.json()
		except (ValueError, RecursionError):
			challenge = None
		if response.status_code != 200 or not isinstance(challenge, dict) or challenge.get('response_errors'):
			raise _RuachatError('rua.chat SSO login rejected; verify the configured email and password')
		component = challenge.get('component')
		if component == 'xak-flow-redirect':
			destination = challenge.get('to')
			if not isinstance(destination, str) or not destination:
				raise _RuachatError('rua.chat SSO returned no authorization destination')
			redirect = httpx.Response(302, headers={'Location': destination}, request=response.request)
			landing = await _ruachat_follow_redirects(client, redirect)
			if landing.url.host != 'api.rua.chat':
				raise _RuachatError('rua.chat SSO authorization did not return to the application')
			return _ruachat_response(
				await client.post(
					'/api/sso/exchange',
					headers={'Origin': 'https://api.rua.chat', 'Referer': 'https://api.rua.chat/rewards/'},
				),
				'SSO exchange',
			)
		if (
			component not in ('ak-stage-identification', 'ak-stage-password')
			or component in stages
			or challenge.get('captcha_stage') is not None
		):
			raise _RuachatError('rua.chat SSO requires an unsupported login challenge; no rewards submitted')
		stages.add(component)
		fields = {'component': component}
		if component == 'ak-stage-password' or challenge.get('password_fields') is True:
			fields['password'] = password
		if component == 'ak-stage-identification':
			if challenge.get('user_fields') == ['email'] and '@' not in identifier:
				raise _RuachatError('rua.chat SSO requires the registration email in the account Secret')
			fields['uid_field'] = identifier
		csrf = next((c.value for c in client.cookies.jar if c.name == 'authentik_csrf'), None)
		response = await client.post(
			executor,
			params={'query': query},
			json=fields,
			headers={
				'Origin': auth_origin,
				'Referer': str(response.url),
				**({'X-authentik-CSRF': csrf} if csrf else {}),
			},
		)
	raise _RuachatError('rua.chat SSO login stage limit reached')


def _ruachat_points(value: object) -> str:
	if (
		not isinstance(value, (str, int))
		or isinstance(value, bool)
		or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', str(value))
	):
		raise _RuachatError('rua.chat points amount is missing or invalid')
	return str(value)


async def run_ruachat_check_in(account: AccountConfig) -> tuple[bool, dict | None, dict | None]:
	before = None
	submitted = False
	expected_id = str(account.api_user or '').strip()
	password_login = account.has_login_credentials()
	mask_tokens(account.password, account.access_token, account.session_id)
	try:
		if expected_id and not re.fullmatch(r'[1-9][0-9]*', expected_id):
			raise _RuachatError('rua.chat account ID is invalid')
		if not password_login and not account.has_access_token():
			raise _RuachatError('rua.chat requires an email and password or an access token')
		async with httpx.AsyncClient(
			base_url='https://api.rua.chat',
			headers={'Accept': 'application/json'},
			trust_env=False,
			follow_redirects=False,
			timeout=30.0,
		) as client:
			temporary_session = False
			try:
				settings = _ruachat_response(await client.get('/api/status'), 'site status')
				if settings.get('turnstile_check') is not False or settings.get('checkin_enabled') is not True:
					raise _RuachatError('rua.chat check-in is disabled or requires a new verification challenge')
				if password_login:
					bundle = await _ruachat_sso_login(
						client, account.email or account.get_login_identifier(), account.password
					)
					temporary_session = True
					token = bundle.get('access_token')
					session = bundle.get('session')
					sid = session.get('sid') if isinstance(session, dict) else None
					mask_tokens(token if isinstance(token, str) else None, sid if isinstance(sid, str) else None)
					if isinstance(token, str) and re.fullmatch(r'[!-~]+', token):
						client.headers['Authorization'] = f'Bearer {token}'
					else:
						raise _RuachatError('rua.chat SSO exchange returned an invalid access token')
					if isinstance(sid, str) and re.fullmatch(r'[!-~]+', sid):
						client.headers['X-Auth-Session'] = sid
					else:
						raise _RuachatError('rua.chat SSO exchange returned an invalid session')
					user = bundle.get('user')
					if not isinstance(user, dict) or type(user.get('id')) is not int or user['id'] <= 0:
						raise _RuachatError('rua.chat SSO exchange returned an invalid user')
					if expected_id and str(user['id']) != expected_id:
						raise _RuachatError('rua.chat SSO user does not match the configured account ID')
					expected_id = str(user['id'])
				else:
					if not re.fullmatch(r'[!-~]+', account.access_token):
						raise _RuachatError('rua.chat access token is invalid')
					client.headers['Authorization'] = f'Bearer {account.access_token}'
					if account.session_id:
						if not re.fullmatch(r'[!-~]+', account.session_id):
							raise _RuachatError('rua.chat session ID is invalid')
						client.headers['X-Auth-Session'] = account.session_id
				client.headers.update({'Origin': 'https://api.rua.chat', 'Referer': 'https://api.rua.chat/rewards/'})
				if expected_id:
					client.headers['New-Api-User'] = expected_id
				profile = _ruachat_response(await client.get('/api/user/self'), 'profile')
				if (
					type(profile.get('id')) is not int
					or profile['id'] <= 0
					or expected_id
					and str(profile['id']) != expected_id
				):
					raise _RuachatError('rua.chat profile does not match the authenticated account')
				expected_id = str(profile['id'])
				client.headers['New-Api-User'] = expected_id
				quota, used = newapi_quota_pair(profile)
				before = {'success': True, 'quota': quota, 'used_quota': used}
				month = format_check_in_time()[:7]

				async def status_for_month():
					return _ruachat_response(
						await client.get('/api/user/checkin', params={'month': month}), 'check-in status'
					)

				status = await status_for_month()
				business_date = status.get('business_date')
				if not isinstance(business_date, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', business_date):
					raise _RuachatError('rua.chat check-in status has no valid business date')
				if business_date[:7] != month:
					month = business_date[:7]
					status = await status_for_month()
					if status.get('business_date') != business_date:
						raise _RuachatError('rua.chat business date changed; no rewards submitted')

				def checked(data):
					stats = data.get('stats')
					value = data.get('checked_today')
					if value is None and isinstance(stats, dict):
						value = stats.get('checked_in_today')
					if type(value) is not bool:
						raise _RuachatError('rua.chat check-in status is missing the daily result')
					return value

				already_checked = checked(status)
				if not already_checked:
					if status.get('configured') is False:
						raise _RuachatError('rua.chat daily rewards are not configured; no rewards submitted')
					access = status.get('access')
					if isinstance(access, dict) and access.get('allowed') is False:
						reason = access.get('reason')
						reason = (
							reason
							if isinstance(reason, str) and re.fullmatch(r'[a-z_]{1,64}', reason)
							else 'not_eligible'
						)
						raise _RuachatError(f'rua.chat check-in is not eligible: {reason}')
					submitted = True
					try:
						await client.post('/api/user/checkin')
					except httpx.HTTPError:
						pass
					status = await status_for_month()
					if status.get('business_date') != business_date or not checked(status):
						raise _RuachatError('rua.chat check-in was not confirmed; the reward request was not repeated')
				records = status.get('records')
				record = next(
					(
						row
						for row in (records if isinstance(records, list) else [])
						if isinstance(row, dict) and row.get('checkin_date') == business_date
					),
					None,
				)
				earnings = record.get('earnings') if record else None
				if not isinstance(earnings, dict):
					raise _RuachatError('rua.chat checked in, but the daily points receipt is missing')
				points = _ruachat_points(earnings.get('points'))
				points_balance = _ruachat_points(
					_ruachat_response(await client.get('/api/rewards/self/points'), 'points balance').get('balance')
				)
				profile = _ruachat_response(await client.get('/api/user/self'), 'final profile')
				if str(profile.get('id')) != expected_id:
					raise _RuachatError('rua.chat final profile does not match the authenticated account')
				quota, used = newapi_quota_pair(profile)
				detail = {
					'business_date': business_date,
					'points_awarded': points,
					'already_checked_in': already_checked,
				}
				for key in ('grant_quota', 'recharge_quota', 'cards'):
					value = earnings.get(key)
					if type(value) is not int or value < 0:
						raise _RuachatError('rua.chat daily reward receipt is incomplete')
					detail[key] = value
				print(
					f'[SUCCESS] rua.chat: {business_date} check-in and daily points confirmed; points {points}, balance {points_balance}'
				)
				print(f'[INFO] rua.chat: reward receipt {json.dumps(detail, ensure_ascii=False)}')
				return (
					True,
					before,
					{
						'success': True,
						'quota': quota,
						'used_quota': used,
						'checked_in_today': True,
						'check_in_submitted': submitted,
						'ruachat_checkin': detail,
						'points_balance': points_balance,
					},
				)
			finally:
				if temporary_session:
					try:
						response = await client.post(
							'/api/user/auth/logout',
							headers={
								'Origin': 'https://api.rua.chat',
								'Referer': 'https://api.rua.chat/rewards/',
							},
						)
						if response.status_code != 200 or response.json().get('success') is not True:
							print('[WARN] rua.chat temporary session logout was not confirmed')
					except (httpx.HTTPError, ValueError, AttributeError):
						print('[WARN] rua.chat temporary session logout was not confirmed')
	except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
		error = str(exc) if isinstance(exc, _RuachatError) else 'rua.chat HTTP request or response is invalid'
		return False, before, attach_check_in_error({'success': False, 'check_in_submitted': submitted}, error)


async def check_in_account(
	account: AccountConfig,
	account_index: int,
	app_config: AppConfig,
	*,
	provider_account_index: int = 0,
):
	"""为单个账号执行签到操作"""
	account_name = account.get_display_name(account_index)
	print(f'\n[PROCESSING] Starting to process {account_name}')

	provider_config = app_config.get_provider(account.provider)
	if not provider_config:
		error = f'Provider "{account.provider}" not found in configuration'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)

	print(f'[INFO] {account_name}: Using provider "{account.provider}" ({provider_config.domain})')
	if account.provider == 'mtnapi' and account.http_only:
		return run_bearer_check_in(account, account_name, provider_config)

	if account.provider == '91token':
		try:
			rotator = _get_free_proxy_rotator()
		except ProxyNodeSwitchError as exc:
			error = str(exc)
			print(f'[FAILED] {account_name}: {error}')
			return False, None, attach_check_in_error(None, error)
		allowlist = _91token_proxy_allowlist()
		if rotator is not None and (not allowlist or allowlist == [rotator.config.proxy_node]):
			return await _process_91token_with_free_proxy(account, account_name, provider_config, rotator)
	if account.provider == 'nianhuacloud':
		try:
			rotator = _get_free_proxy_rotator()
		except ProxyNodeSwitchError as exc:
			error = str(exc)
			print(f'[FAILED] {account_name}: {error}')
			return False, None, attach_check_in_error(None, error)
		if rotator is not None:
			return await _process_nianhuacloud_with_free_proxy(account, account_name, provider_config, rotator)

	try:
		target_proxy_node = resolve_account_proxy_node(account, provider_config, provider_account_index)
	except (ValueError, ProxyNodeSwitchError) as exc:
		error = str(exc)
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)

	try:
		with active_proxy_node(target_proxy_node, account_name=account_name):
			return await _run_account_checkin(account, account_name, provider_config)
	except ProxyNodeSwitchError as exc:
		error = str(exc)
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)


async def _run_account_checkin(account: AccountConfig, account_name: str, provider_config):
	if account.provider == '91token':
		return await run_91token_check_in(account, provider_config)
	if account.provider == 'ruachat':
		return await run_ruachat_check_in(account)
	if account.provider == 'nianhuacloud':
		return await run_nianhuacloud_check_in(account, account_name, provider_config)

	if provider_config.name == 'anyrouter':
		if not account.access_token or not account.api_user:
			error = 'AnyRouter requires a personal access token and user ID; no check-in submitted'
			return False, None, attach_check_in_error(None, error)
		return await run_gorouter_check_in_in_page(account, account_name, provider_config)

	if provider_config.name == 'twinkle':
		return await run_twinkle_check_in(account, account_name, provider_config)

	if provider_config.login_in_page and account.has_login_credentials():
		return await run_newapi_login_check_in_in_page(account, account_name, provider_config)

	if provider_config.api_style == 'xiaobai':
		# The sync API also serves the standalone diagnostic entrypoint. A worker
		# gives its browser coroutine an event loop without nesting the main loop.
		return await asyncio.to_thread(run_xiaobai_check_in, account, account_name, provider_config)
	if provider_config.checkin_turnstile:
		return await run_gorouter_check_in_in_page(account, account_name, provider_config)
	if provider_config.api_style in ('sub2api', 'tokenrouter'):
		return run_bearer_check_in(account, account_name, provider_config)
	if provider_config.login_api_path and account.has_login_credentials():
		return run_newapi_password_check_in(account, account_name, provider_config)

	# 邮箱密码优先
	all_cookies = None
	resolved_api_user: str | None = None
	resolved_access_token: str | None = None
	resolved_session_id: str | None = None
	auth_method = None
	login_context = None
	login_page = None
	if account.has_login_credentials():
		print(f'[INFO] {account_name}: Attempting email/password login (priority)...')
		login_identifier = account.get_login_identifier()
		assert login_identifier is not None and account.password is not None
		login_result = await login_with_credentials(
			account_name,
			provider_config,
			account.provider,
			login_identifier,
			account.password,
			# 页内请求的 provider 直接复用登录页面，避免再开一个浏览器重新过 WAF。
			keep_open=bool(provider_config.request_in_page),
		)
		if login_result:
			all_cookies = login_result.cookies
			resolved_api_user = login_result.api_user
			resolved_access_token = login_result.access_token
			resolved_session_id = login_result.session_id
			login_context = login_result.context
			login_page = login_result.page
			auth_method = 'email/password'
			if resolved_access_token:
				auth_method = 'email/password + bearer token'
		elif account.cookies or account.has_access_token():
			print(f'[WARN] {account_name}: Email/password login failed; falling back to configured cookies/token')
			user_cookies = parse_cookies(account.cookies) if account.cookies else {}
			if provider_config.request_in_page:
				all_cookies = user_cookies
			else:
				all_cookies = (
					await get_waf_cookies_with_browser(account_name, provider_config, user_cookies=user_cookies)
					if provider_config.bypass_method == 'waf_cookies'
					else user_cookies
				)
			resolved_api_user = account.api_user
			resolved_access_token = account.access_token
			auth_method = 'cookies/token (fallback)'
		else:
			error = 'Email/password login failed; stale session cookies were not used'
			print(f'[FAILED] {account_name}: {error}')
			return False, None, attach_check_in_error(None, error)
	else:
		user_cookies = parse_cookies(account.cookies) if account.cookies else {}
		if not user_cookies and not account.has_access_token():
			error = 'Invalid account configuration: missing cookies/access_token'
			print(f'[FAILED] {account_name}: {error}')
			return False, None, attach_check_in_error(None, error)
		# request_in_page 会在自己的浏览器上下文里拿 WAF cookie，这里不必再开一次。
		if provider_config.request_in_page:
			all_cookies = user_cookies
		else:
			all_cookies = (
				await prepare_cookies(account_name, provider_config, user_cookies)
				if user_cookies or provider_config.needs_waf_cookies()
				else {}
			)
		auth_method = 'bearer token' if account.has_access_token() else 'session cookies'

	try:
		if not all_cookies and not account.has_access_token():
			error = 'Unable to prepare authentication cookies'
			return False, None, attach_check_in_error(None, error)

		print(f'[AUTH] {account_name}: Using auth method -> {auth_method}')

		if provider_config.request_in_page:
			return await run_check_in_in_page(
				account,
				account_name,
				provider_config,
				cookies_override=all_cookies,
				api_user_override=resolved_api_user,
				access_token_override=resolved_access_token,
				page=login_page,
			)

		return run_check_in_requests(
			all_cookies,
			account,
			account_name,
			provider_config,
			api_user_override=resolved_api_user,
			access_token_override=resolved_access_token,
			session_id_override=resolved_session_id,
			use_proxy=provider_config.use_proxy,
		)
	finally:
		# keep_open 借出的浏览器上下文在这里统一释放。
		if login_context is not None:
			await login_context.close()


def run_check_in_requests(
	all_cookies: dict,
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	api_user_override: str | None = None,
	access_token_override: str | None = None,
	session_id_override: str | None = None,
	use_proxy: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""执行 HTTP 签到请求（同步，避免在 async 上下文中使用阻塞 httpx）。"""
	try:
		client_kwargs: dict = {'http2': provider_config.http2, 'timeout': 30.0, 'auth': SafeLineAuth()}
		if not provider_config.http2:
			debug_print(f'[INFO] {account_name}: HTTP/2 disabled for this provider (Cloudflare h2 fingerprinting)')
		proxy_url = get_proxy_server(use_proxy=use_proxy)
		if proxy_url:
			client_kwargs['proxy'] = proxy_url
			if is_debug_enabled():
				print(f'[INFO] {account_name}: HTTP client proxy enabled: {proxy_url}')
			else:
				print(f'[INFO] {account_name}: HTTP client proxy enabled')
		elif use_proxy:
			print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL is not set')

		with httpx.Client(**client_kwargs) as client:
			client.cookies.update(all_cookies)

			headers = {
				'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
				'Accept': 'application/json, text/plain, */*',
				'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
				'Referer': provider_config.domain,
				'Origin': provider_config.domain,
				'Connection': 'keep-alive',
				'Sec-Fetch-Dest': 'empty',
				'Sec-Fetch-Mode': 'cors',
				'Sec-Fetch-Site': 'same-origin',
			}

			api_user = api_user_override or account.api_user
			if api_user:
				headers[provider_config.api_user_key] = api_user
			access_token = access_token_override or account.access_token
			if access_token:
				headers['Authorization'] = f'Bearer {access_token}'

			user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
			user_info_before = get_user_info(
				client,
				headers,
				user_info_url,
				api_user_key=provider_config.api_user_key,
			)

			# A retired SheApi PAT cannot be repaired by a session refresh or by
			# submitting a CAPTCHA. Preserve the explicit auth failure and stop.
			if provider_config.name == 'sheapi' and not (user_info_before and user_info_before.get('success')):
				error = (user_info_before or {}).get('error', 'SheApi authentication not confirmed')
				after = attach_check_in_error(user_info_before, error) or {}
				after.update(check_in_phase='not_submitted', check_in_submitted=False)
				return False, user_info_before, after

			# access_token 是分钟级短效凭据：认证失败时先用 refresh cookie 轮换一次，
			# 再决定是否真的判账号失效。
			if user_info_before and not user_info_before.get('success'):
				refreshed = refresh_access_token(
					client,
					headers,
					provider_config,
					account_name,
					session_id=session_id_override or account.session_id,
					refresh_token=getattr(account, 'refresh_token', None),
				)
				if refreshed:
					headers['Authorization'] = f'Bearer {refreshed}'
					user_info_before = get_user_info(
						client,
						headers,
						user_info_url,
						api_user_key=provider_config.api_user_key,
					)

			if user_info_before and user_info_before.get('success'):
				print(user_info_before['display'])
			elif user_info_before:
				print(user_info_before.get('error', 'Unknown error'))
				if not access_token:
					print(
						f'[HINT] {account_name}: This site may be Bearer-only (new NewAPI). '
						'Session cookies alone cannot authenticate — configure email+password '
						'so the browser can capture access_token, or supply a fresh access_token.'
					)

			if provider_config.needs_manual_check_in():
				success, check_in_error = execute_check_in_result(client, account_name, provider_config, headers)
				user_info_after = get_user_info(
					client,
					headers,
					user_info_url,
					api_user_key=provider_config.api_user_key,
				)
				if not success:
					user_info_after = attach_check_in_error(user_info_after, check_in_error)
				return success, user_info_before, user_info_after

			user_info_after = get_user_info(
				client,
				headers,
				user_info_url,
				api_user_key=provider_config.api_user_key,
			)
			if user_info_after and user_info_after.get('success'):
				print(f'[INFO] {account_name}: Check-in completed automatically (triggered by user info request)')
				return True, user_info_before, user_info_after
			error = user_info_after.get('error', 'Unknown error') if user_info_after else 'Unknown error'
			print(f'[FAILED] {account_name}: Auto check-in failed - {error}')
			return False, user_info_before, user_info_after

	except Exception as e:
		error = f'Error occurred during check-in process - {str(e)[:100]}'
		print(f'[FAILED] {account_name}: {error}')
		return False, None, attach_check_in_error(None, error)


def write_run_summary(
	success_count: int,
	total_count: int,
	*,
	state_failed: bool = False,
	not_attempted_count: int = 0,
) -> None:
	"""Expose partial failure and checkpoint errors in Actions."""
	path = os.getenv('GITHUB_STEP_SUMMARY')
	if not path:
		return
	failed_count = total_count - success_count - not_attempted_count
	status = (
		'All accounts succeeded'
		if total_count > 0 and failed_count == 0 and not state_failed and not not_attempted_count
		else 'Check-in failures require attention'
	)
	try:
		with open(path, 'a', encoding='utf-8') as summary:
			summary.write(
				f'## {status}\n\n'
				f'| Total | Successful | Failed |\n| --- | --- | --- |\n'
				f'| {total_count} | {success_count} | {failed_count} |\n\n'
				'An already-completed check-in counts as success. See the account-specific log for details.\n'
			)
			if not_attempted_count:
				summary.write(f'Not attempted: {not_attempted_count}\n')
			if state_failed:
				summary.write(
					'Daily success state could not be saved; verify the account-level log before another run.\n'
				)
	except OSError:
		print('[WARN] Could not write GitHub Actions job summary')


def filter_accounts_by_target(accounts: list[AccountConfig], target_expr: str) -> list[AccountConfig]:
	"""Filter accounts by target names or providers.

	target_expr is a comma-separated list of account names or provider names.
	Matching rules:
	1. Target matches account display name exactly (case-insensitive).
	2. Target matches account provider exactly (case-insensitive, e.g. 'lunora').
	3. Account display name starts with target prefix (e.g. 'lunora' matches 'Lunora-1125').
	"""
	if not target_expr or not target_expr.strip():
		return accounts

	targets = [t.strip().lower() for t in target_expr.split(',') if t.strip()]
	if not targets:
		return accounts

	filtered: list[AccountConfig] = []
	for i, acc in enumerate(accounts):
		name = acc.get_display_name(i).strip().lower()
		provider = (acc.provider or '').strip().lower()
		for t in targets:
			if t == name or t == provider:
				filtered.append(acc)
				break
			if name.startswith(f'{t}-') or name.startswith(f'{t}_'):
				filtered.append(acc)
				break

	return filtered


async def main():
	"""主函数"""
	if is_debug_enabled():
		print('[INFO] DEBUG_MODE enabled')
		proxy_server = os.getenv('CHECKIN_PROXY_URL', '').strip()
		if proxy_server:
			print(f'[INFO] Proxy endpoint available: {proxy_server} (enabled per provider use_proxy)')
		else:
			print('[INFO] CHECKIN_PROXY_URL not set; providers with use_proxy=true will run without proxy')
	else:
		print('[INFO] Debug mode disabled (set DEBUG_MODE=true to enable screenshots and verbose logs)')

	print('[SYSTEM] AnyRouter.top multi-account auto check-in script started')
	print(f'[TIME] Execution time: {format_check_in_time()}')

	app_config = AppConfig.load_from_env()
	print(f'[INFO] Loaded {len(app_config.providers)} provider configuration(s)')
	if is_debug_enabled():
		for provider_name, provider in sorted(app_config.providers.items()):
			print(
				f'[INFO] Provider "{provider_name}": use_proxy={provider.use_proxy}, '
				f'request_in_page={provider.request_in_page}'
			)

	accounts = load_accounts_config()
	if not accounts:
		error_msg = '[FAILED] Unable to load account configuration, program exits'
		print(error_msg)
		if are_notifications_disabled():
			print('[INFO] External push notifications disabled by CHECKIN_DISABLE_NOTIFICATIONS')
		else:
			notify.push_message('AnyRouter Check-in Alert', error_msg, msg_type='text')
		sys.exit(1)

	print(f'[INFO] Found {len(accounts)} account configurations')

	target_accounts_env = os.getenv('CHECKIN_TARGET_ACCOUNTS', '').strip()
	if target_accounts_env:
		accounts = filter_accounts_by_target(accounts, target_accounts_env)
		display_names = [acc.get_display_name(i) for i, acc in enumerate(accounts)]
		print(f'[INFO] Filtered to {len(accounts)} target account(s) by CHECKIN_TARGET_ACCOUNTS: {display_names}')
		if not accounts:
			error_msg = f'[FAILED] No accounts matched CHECKIN_TARGET_ACCOUNTS="{target_accounts_env}", program exits'
			print(error_msg)
			sys.exit(1)

	last_balance_hash = load_balance_hash()
	daily_state = None if target_accounts_env else create_daily_success_state(format_check_in_time())
	skipped_count = 0
	state_failed = False
	stop_after_state_failure = False
	attempted_count = 0

	success_count = 0
	total_count = len(accounts)
	notification_content = []
	login_unconfirmed_content = []
	login_success_content = []
	check_in_success_items = []
	current_balances = {}
	account_check_in_details = {}
	need_notify = False
	balance_changed = False
	provider_account_counts: dict[str, int] = {}
	previously_completed = {
		i
		for i, account in enumerate(accounts)
		if daily_state and not target_accounts_env and daily_state.contains(account, i)
	}
	skipped_count = len(previously_completed)
	success_count = skipped_count

	for i, account in enumerate(accounts):
		account_key = f'account_{i + 1}'
		provider_account_index = provider_account_counts.get(account.provider, 0)
		provider_account_counts[account.provider] = provider_account_index + 1
		if i in previously_completed:
			print(f'[SKIP] {account.get_display_name(i)}: Confirmed successful today; no account request')
			continue
		attempted_count += 1
		try:
			success, user_info_before, user_info_after = await check_in_account(
				account,
				i,
				app_config,
				provider_account_index=provider_account_index,
			)
			before_balance = get_available_balance(user_info_before)
			after_balance = get_available_balance(user_info_after)
			if success:
				if account.provider == 'anyrouter':
					error = (
						None
						if user_info_after and user_info_after.get('checked_in_today') is True
						else '未确认签到：缺少服务端今日签到状态'
					)
				else:
					# Restore provider-confirmed success, including already-checked
					# responses. Balance reads remain optional report data.
					error = None
				if error:
					success = False
					user_info_after = attach_check_in_error(user_info_after, error)
			if success:
				success_count += 1
				if daily_state:
					try:
						daily_state.mark_success(account, i)
						daily_state.save()
					except DailyStateError as state_error:
						state_failed = True
						stop_after_state_failure = True
						need_notify = True
						notification_content.append(
							f'❌ {account.get_display_name(i)} · daily success state was not saved; '
							'no further accounts processed'
						)
						print(f'[FAILED] {state_error}')
					if stop_after_state_failure:
						break

			should_notify_this_account = False

			if not success:
				should_notify_this_account = True
				need_notify = True
				account_name = account.get_display_name(i)
				print(f'[NOTIFY] {account_name} failed, will send notification')
			elif account.provider == 'anyrouter':
				balance_text = f'余额 ${after_balance:.2f}' if after_balance is not None else '余额暂不可用'
				login_success_content.append(f'✅ {account.get_display_name(i)} · 今日签到已确认｜{balance_text}')
			elif account.provider in ('xiaobai', 'sheapi', 'superapi', 'guyscode', 'aiaiai', 'nianhua', 'twinkle'):
				check_in_success_items.append(
					{
						'provider': account.provider,
						'name': account.get_display_name(i),
						'account_key': account_key,
					}
				)

			if after_balance is not None:
				current_quota = after_balance
				current_used = user_info_after['used_quota']
				current_balances[account_key] = {'quota': current_quota, 'used': current_used}
				if before_balance is not None:
					before_quota = before_balance
					before_used = user_info_before['used_quota']
					after_quota = after_balance
					after_used = user_info_after['used_quota']

					total_before = before_quota + before_used
					total_after = after_quota + after_used

					check_in_reward = total_after - total_before
					usage_increase = after_used - before_used
					balance_change = after_quota - before_quota

					account_check_in_details[account_key] = {
						'name': account.get_display_name(i),
						'provider': account.provider,
						'index': i,
						'before_quota': before_quota,
						'before_used': before_used,
						'after_quota': after_quota,
						'after_used': after_used,
						'check_in_reward': check_in_reward,
						'usage_increase': usage_increase,
						'balance_change': balance_change,
						'success': success,
					}
					extra_note = user_info_after.get('extra_note')
					if isinstance(extra_note, str) and extra_note.strip():
						account_check_in_details[account_key]['extra_note'] = extra_note.strip()

			if should_notify_this_account:
				account_name = account.get_display_name(i)
				if success:
					notification_content.append(f'✅ {account_name} · 今日已签到')
				else:
					error = resolve_check_in_error(user_info_before, user_info_after)
					balance_text = f'余额 ${after_balance:.2f}' if after_balance is not None else '余额暂不可用'
					if account.provider == 'anyrouter':
						login_unconfirmed_content.append(f'⚠️ {account_name} · {error}｜{balance_text}')
					else:
						notification_content.append(f'❌ {account_name} · {error}｜{balance_text}')

		except Exception as e:
			account_name = account.get_display_name(i)
			print(f'[FAILED] {account_name} processing exception: {e}')
			need_notify = True
			notification_content.append(f'[FAIL] {account_name} exception: {str(e)[:50]}...')

	not_attempted_count = max(0, total_count - skipped_count - attempted_count)
	if daily_state:
		try:
			if not state_failed:
				daily_state.save()
		except DailyStateError as state_error:
			state_failed = True
			print(f'[FAILED] {state_error}')
		finally:
			daily_state.close()
	current_balance_hash = generate_balance_hash(current_balances) if current_balances else None
	if current_balance_hash:
		if last_balance_hash is None:
			balance_changed = True
			need_notify = True
			print('[NOTIFY] First run detected, will send notification with current balances')
		elif current_balance_hash != last_balance_hash:
			balance_changed = True
			need_notify = True
			print('[NOTIFY] Balance changes detected, will send notification')
		else:
			print('[INFO] No balance changes detected')

	if current_balance_hash and not target_accounts_env and not skipped_count and not not_attempted_count:
		save_balance_hash(current_balance_hash)

	notify_every_run = should_notify_every_run()
	if notify_every_run and not need_notify and attempted_count:
		print('[NOTIFY] No failures or balance changes, but every-run notification is enabled')
	need_notify = (need_notify or notify_every_run) and (attempted_count > 0 or state_failed)

	if need_notify:
		failed_count = total_count - success_count - not_attempted_count
		round_total_count = total_count - skipped_count
		round_success_count = success_count - skipped_count
		if failed_count == 0 and not state_failed and not not_attempted_count:
			result_icon = '✅'
		elif success_count > 0 or login_unconfirmed_content:
			result_icon = '⚠️'
		else:
			result_icon = '❌'
		summary = [
			f'{result_icon} 签到结果：{round_success_count}/{round_total_count} 成功',
			f'🕘 {format_check_in_time()}',
		]
		if skipped_count:
			summary.append(f'⏭️ 今日此前已成功：{skipped_count} 个；本次执行：{attempted_count} 个')
		if not_attempted_count:
			summary.append(f'⏸️ 本次未执行：{not_attempted_count} 个')
		if state_failed:
			summary.append('⚠️ 当日成功记录保存失败，请检查运行日志')
		if failed_count - len(login_unconfirmed_content):
			summary.append(f'❌ 失败：{failed_count - len(login_unconfirmed_content)} 个')
		if login_unconfirmed_content:
			summary.append(f'⚠️ 签到未确认：{len(login_unconfirmed_content)} 个')
		if notification_content:
			summary.extend(['', '❌ 失败详情', '\n'.join(notification_content)])
		if login_unconfirmed_content:
			summary.extend(['', '⚠️ 签到查询详情', '\n'.join(login_unconfirmed_content)])
		if login_success_content:
			summary.extend(['', '✅ 今日签到已确认', '\n'.join(login_success_content)])
		if check_in_success_items:
			summary.extend(['', '✅ 独立签到成功'])
			provider_order = ['xiaobai', 'sheapi', 'superapi', 'guyscode', 'aiaiai', 'nianhua', 'twinkle']
			grouped_items = {}
			for item in check_in_success_items:
				p = item['provider']
				grouped_items.setdefault(p, []).append(item)

			sorted_providers = sorted(
				grouped_items.keys(), key=lambda x: provider_order.index(x) if x in provider_order else 999
			)
			for idx, p in enumerate(sorted_providers):
				if idx > 0:
					summary.append('')
				# 站内账号自然排序
				for item in sorted(grouped_items[p], key=lambda x: x['name']):
					acc_key = item.get('account_key')
					if acc_key and acc_key in account_check_in_details:
						summary.append(format_check_in_notification(account_check_in_details[acc_key]))
					else:
						summary.append(f'✅ {item["name"]} · 今日已签到')
		balance_keys = [
			key
			for key in sorted(
				account_check_in_details,
				key=lambda k: (
					account_check_in_details[k].get('provider', ''),
					account_check_in_details[k].get('index', 0),
				),
			)
			if account_check_in_details[key].get('provider')
			not in ('xiaobai', 'sheapi', 'superapi', 'guyscode', 'aiaiai', 'nianhua', 'twinkle')
		]
		if balance_keys:
			summary.extend(['', '💰 余额明细'])
			summary.extend(format_check_in_notification(account_check_in_details[key]) for key in balance_keys)

		notify_content = group_account_report('\n'.join(summary), accounts)
		screenshot_paths = take_pending_screenshots() if is_debug_enabled() else []
		if screenshot_paths:
			github_run_id = os.getenv('GITHUB_RUN_ID', '').strip()
			github_repo = os.getenv('GITHUB_REPOSITORY', '').strip()
			screenshot_hint = f'[SCREENSHOT] {len(screenshot_paths)} debug screenshot(s) saved'
			if github_run_id and github_repo:
				run_url = f'https://github.com/{github_repo}/actions/runs/{github_run_id}'
				screenshot_hint += f'. Download artifact `checkin-screenshots-{github_run_id}` from: {run_url}'
			else:
				screenshot_hint += ' to `checkin_screenshots/`'
			notify_content += f'\n\n{screenshot_hint}'

		print(notify_content)
		if target_accounts_env:
			print('[INFO] Manual targeted account run: external push notification skipped')
		elif are_notifications_disabled():
			print('[INFO] External push notifications disabled by CHECKIN_DISABLE_NOTIFICATIONS')
		else:
			delivery_results = notify.push_message('AnyRouter Check-in Alert', notify_content, msg_type='text')
			delivered = [name for name, success in delivery_results.items() if success]
			if delivered:
				print(f'[NOTIFY] Notification delivered via: {", ".join(delivered)}')
			else:
				print('[WARN] Notification delivery failed: no channel confirmed delivery')
	else:
		print('[INFO] All accounts successful and no balance changes detected, notification skipped')

	write_run_summary(
		success_count,
		total_count,
		state_failed=state_failed,
		not_attempted_count=not_attempted_count,
	)
	sys.exit(0 if total_count > 0 and success_count == total_count and not state_failed else 1)


def run_main():
	"""运行主函数的包装函数"""
	try:
		asyncio.run(main())
	except KeyboardInterrupt:
		print('\n[WARNING] Program interrupted by user')
		sys.exit(1)
	except Exception as e:
		print(f'\n[FAILED] Error occurred during program execution: {e}')
		sys.exit(1)


if __name__ == '__main__':
	run_main()
