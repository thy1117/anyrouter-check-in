"""浏览器登录辅助函数"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from utils.debug import debug_print, is_debug_enabled
from utils.popups import dismiss_popups, setup_popup_guard
from utils.proxy import get_playwright_proxy

if TYPE_CHECKING:
	from playwright.async_api import BrowserContext, Locator, Page

EMAIL_LOGIN_BUTTON_NAMES = (
	re.compile(r'邮箱或用户名'),
	re.compile(r'使用.*邮箱'),
	re.compile(r'Email or Username', re.I),
	re.compile(r'Sign in with Email', re.I),
	re.compile(r'Sign in with Email or Username', re.I),
)
EMAIL_LOGIN_ENTRY_SELECTORS = (
	'.semi-card button:has(.semi-icon-mail):not(form.semi-form button)',
	'.semi-card button:has([aria-label="mail"]):not(form.semi-form button)',
	'.semi-card button.semi-button-primary:has(.semi-icon-mail)',
	'button:has(.semi-icon-mail):not(form.semi-form button)',
)
LOGIN_PAGE_READY_SELECTORS = (
	'input[name="uid_field"]',
	'.semi-card button:has(.semi-icon-mail)',
	'.semi-card',
	'button:has(.semi-icon-mail)',
)
LOGIN_FORM_SELECTOR = 'form.semi-form'
USERNAME_SELECTORS = (
	'#username',
	'input[name="username"]',
	'input[name="uidField"]',
	'input[name="uid_field"]',
	'input[name="email"]',
	'input[type="email"]',
)
PASSWORD_SELECTORS = ('#password', 'input[name="password"]', 'input[type="password"]')  # nosec B105
SUBMIT_SELECTORS = (
	f'{LOGIN_FORM_SELECTOR} button[type="submit"]',
	'button[type="submit"]',
	'button:has-text("Log in")',
)
SESSION_COOKIE_NAME = 'session'
REFRESH_COOKIE_NAME = 'new_api_refresh'
USER_SELF_API_SUFFIX = '/api/user/self'
CONSOLE_PATH = '/console'
DEFAULT_SCREENSHOT_DIR = 'checkin_screenshots'
DEFAULT_TIMEOUT_MS = 60_000
_pending_notify_screenshots: list[Path] = []
FORM_ACTION_TIMEOUT_MS = 15_000
EMAIL_TAB_TIMEOUT_MS = 8_000
WAF_READY_TIMEOUT_MS = 30_000
WAF_COOKIE_TIMEOUT_MS = 20_000
SESSION_WAIT_TIMEOUT_MS = 45_000
TURNSTILE_TIMEOUT_MS = 60_000
TURNSTILE_POST_CLICK_TIMEOUT_MS = 25_000
TURNSTILE_MANAGED_WAIT_MS = 20_000
TURNSTILE_CHECKBOX_OFFSET_X = 22

_VISIBLE_CHECK_JS = """
	const isVisible = (el) => {
		if (!el || !el.isConnected) return false;
		const style = window.getComputedStyle(el);
		if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
			return false;
		}
		const rect = el.getBoundingClientRect();
		return rect.width > 0 && rect.height > 0;
	};
	const countVisible = (selector) => [...document.querySelectorAll(selector)].filter(isVisible).length;
"""

_SITE_READY_JS = f"""() => {{
{_VISIBLE_CHECK_JS}
	const text = document.body?.innerText || '';
	const blocked = /请进行验证|为了更好的访问体验|访问受限|Access denied|verify you are human/i.test(text);
	if (blocked) return false;
	const wafBlockers = document.querySelector(
		'iframe[src*="captcha"], iframe[src*="verify"], iframe[src*="slide"], .nc-container, #nocaptcha'
	);
	if (wafBlockers) {{
		const rect = wafBlockers.getBoundingClientRect?.();
		if (rect && rect.width > 0 && rect.height > 0) return false;
	}}
	if (/\\/login|\\/sign-in|\\/if\\/flow/.test(location.pathname)) {{
		if (countVisible('input[name="uid_field"]') > 0) return true;
		return countVisible('.semi-card') > 0 || countVisible('#username') > 0 || countVisible('button') >= 2;
	}}
	return countVisible('a') > 0 || countVisible('button') > 0;
}}"""

_LOGIN_SHELL_READY_JS = f"""() => {{
{_VISIBLE_CHECK_JS}
	const text = document.body?.innerText || '';
	const blocked = /请进行验证|为了更好的访问体验|访问受限|Access denied|verify you are human/i.test(text);
	if (blocked) return false;
	function queryAllDeep(selector, root = document) {{
		let results = [...root.querySelectorAll(selector)];
		for (const el of root.querySelectorAll('*')) {{
			if (el.shadowRoot) results.push(...queryAllDeep(selector, el.shadowRoot));
		}}
		return results;
	}}
	if (queryAllDeep('input[name="uidField"], input[name="uid_field"]').length > 0) return true;
	return countVisible('.semi-card') > 0 || countVisible('#username') > 0 || countVisible('button') >= 2;
}}"""

_OPEN_EMAIL_FORM_JS = """() => {
	const isVisible = (el) => {
		if (!el || !el.isConnected) return false;
		const style = window.getComputedStyle(el);
		if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
			return false;
		}
		const rect = el.getBoundingClientRect();
		return rect.width > 0 && rect.height > 0;
	};

	const inDialog = (el) => !!el?.closest('[role="dialog"][aria-modal="true"], .semi-modal-content[role="dialog"]');

	const usernameSelectors = ['#username', 'input[name="username"]', 'input[name="email"]', 'input[type="email"]'];
	const findUsername = () => {
		for (const selector of usernameSelectors) {
			const el = document.querySelector(selector);
			if (isVisible(el)) return el;
		}
		return null;
	};

	if (findUsername()) return true;

	const entrySelectors = [
		'.semi-card button:has(.semi-icon-mail)',
		'.semi-card button:has([aria-label="mail"])',
	];
	for (const selector of entrySelectors) {
		for (const btn of document.querySelectorAll(selector)) {
			if (!isVisible(btn) || inDialog(btn) || btn.closest('form.semi-form')) continue;
			btn.click();
			if (findUsername()) return true;
		}
	}

	for (const tab of document.querySelectorAll('.semi-card .semi-tabs-tab')) {
		if (!isVisible(tab) || inDialog(tab)) continue;
		tab.click();
		if (findUsername()) return true;
	}

	return !!findUsername();
}"""


@dataclass(frozen=True)
class BrowserLoginResult:
	cookies: dict[str, str]
	api_user: str | None = None
	access_token: str | None = None
	session_id: str | None = None
	# keep_open=True 时把登录用的浏览器上下文/页面一起交出来给调用方复用，
	# 复用完必须由调用方 close()，否则浏览器进程不会退出。
	context: object | None = None
	page: object | None = None


@dataclass(frozen=True)
class BrowserLoginSettings:
	headless: bool
	humanize: bool
	wait_timeout_ms: int
	profile_dir: Path
	cloakbrowser_binary_path: str | None
	persist_profile: bool


def _env_bool(name: str, default: bool) -> bool:
	raw = os.getenv(name)
	if raw is None:
		return default
	return raw.strip().lower() in {'1', 'true', 'yes', 'on'}


def load_browser_login_settings(
	account_name: str, provider: str, *, persist_profile: bool = True
) -> BrowserLoginSettings:
	profile_base = Path(os.getenv('CHECKIN_BROWSER_PROFILE_DIR', '.browser_profiles'))
	profile_dir = profile_base / provider / account_name
	humanize = _env_bool('CHECKIN_HUMANIZE', True)
	if provider == 'agentrouter':
		humanize = _env_bool('CHECKIN_HUMANIZE_AGENTROUTER', humanize)
	return BrowserLoginSettings(
		headless=_env_bool('CHECKIN_HEADLESS', True),
		humanize=humanize,
		wait_timeout_ms=int(os.getenv('CHECKIN_WAIT_TIMEOUT_MS', str(DEFAULT_TIMEOUT_MS))),
		profile_dir=profile_dir,
		cloakbrowser_binary_path=os.getenv('CLOAKBROWSER_BINARY_PATH', '').strip() or None,
		persist_profile=persist_profile,
	)


def _ensure_binary_path(settings: BrowserLoginSettings) -> None:
	if settings.cloakbrowser_binary_path:
		os.environ['CLOAKBROWSER_BINARY_PATH'] = settings.cloakbrowser_binary_path


class _EphemeralBrowserContext:
	def __init__(self, context: BrowserContext, browser) -> None:
		self._context = context
		self._browser = browser

	def __getattr__(self, name: str):
		return getattr(self._context, name)

	async def close(self, *args, **kwargs) -> None:
		try:
			await self._context.close(*args, **kwargs)
		finally:
			await self._browser.close()


async def launch_login_context(settings: BrowserLoginSettings, *, use_proxy: bool = False) -> BrowserContext:
	_ensure_binary_path(settings)

	# Chromium 146 does not auto-maximize, and an emulated viewport mismatches
	# the real window. Size the OS window to the Xvfb screen instead.
	launch_kwargs: dict = {
		'headless': settings.headless,
		'humanize': settings.humanize,
		'args': ['--window-size=1920,1080'],
		'locale': 'zh-CN',
	}
	if settings.humanize:
		launch_kwargs['human_preset'] = 'careful'

	proxy = get_playwright_proxy(use_proxy=use_proxy)
	if proxy:
		launch_kwargs['proxy'] = proxy
		launch_kwargs['geoip'] = True
		if is_debug_enabled():
			print(f'[INFO] Browser proxy enabled: {proxy["server"]}')
		else:
			print('[INFO] Browser proxy enabled')
	elif use_proxy:
		print('[WARN] Provider requires proxy but CHECKIN_PROXY_URL is not set')

	if settings.persist_profile:
		from cloakbrowser import launch_persistent_context_async

		settings.profile_dir.mkdir(parents=True, exist_ok=True)
		if settings.profile_dir.parent.name == 'vsllm':
			seed = 10000 + zlib.crc32(str(settings.profile_dir).encode()) % 90000
			launch_kwargs['args'] = ['--window-size=1920,1080', f'--fingerprint={seed}']
		return await launch_persistent_context_async(str(settings.profile_dir), **launch_kwargs)

	from cloakbrowser import launch_async

	browser = await launch_async(**launch_kwargs)
	context = await browser.new_context()
	return _EphemeralBrowserContext(context, browser)


def get_screenshot_dir() -> Path:
	return Path(os.getenv('CHECKIN_SCREENSHOT_DIR', DEFAULT_SCREENSHOT_DIR))


def _sanitize_screenshot_part(value: str) -> str:
	cleaned = re.sub(r'[^\w.-]+', '_', value.strip())
	return cleaned or 'unknown'


async def save_login_screenshot(
	page: Page,
	provider: str,
	account_name: str,
	label: str,
) -> Path | None:
	if not is_debug_enabled():
		return None

	screenshot_dir = get_screenshot_dir()
	screenshot_dir.mkdir(parents=True, exist_ok=True)
	timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	filename = (
		f'{_sanitize_screenshot_part(provider)}_{_sanitize_screenshot_part(account_name)}'
		f'_{timestamp}_{_sanitize_screenshot_part(label)}.png'
	)
	path = screenshot_dir / filename
	try:
		await page.screenshot(path=str(path), full_page=True, timeout=15_000)
		_pending_notify_screenshots.append(path)
		print(f'[INFO] Screenshot saved: {path}')
		return path
	except Exception as exc:
		print(f'[WARN] Failed to save screenshot ({label}): {exc}')
		return None


def take_pending_screenshots() -> list[Path]:
	"""取出待推送的登录截图列表并清空缓存。"""
	paths = list(_pending_notify_screenshots)
	_pending_notify_screenshots.clear()
	return paths


async def prepare_browser_page(page: Page) -> None:
	await setup_popup_guard(page)


async def wait_for_site_ready(page: Page, timeout_ms: int = WAF_READY_TIMEOUT_MS) -> None:
	"""等待 WAF 通过并关闭弹窗。"""
	waf_timeout = min(timeout_ms, WAF_READY_TIMEOUT_MS)
	await page.wait_for_load_state('domcontentloaded', timeout=waf_timeout)
	try:
		await page.wait_for_function(_SITE_READY_JS, timeout=waf_timeout)
	except Exception:
		await asyncio.sleep(3)
	closed = await dismiss_popups(page)
	if closed:
		print(f'[INFO] Dismissed {closed} popup dialog(s)')


async def _wait_for_optional_load_state(page: Page, state: str, timeout_ms: int) -> bool:
	try:
		await page.wait_for_load_state(state, timeout=timeout_ms)
		return True
	except Exception as exc:  # nosec B110
		debug_print(f'[INFO] Optional load state "{state}" not reached within {timeout_ms}ms: {exc}')
		return False


async def _settle_page(page: Page, delay_seconds: float, networkidle_timeout_ms: int) -> None:
	await asyncio.sleep(delay_seconds)
	await _wait_for_optional_load_state(page, 'networkidle', networkidle_timeout_ms)


async def _wait_for_login_shell(page: Page, timeout_ms: int) -> bool:
	shell_timeout = min(timeout_ms, 60_000)
	deadline = time.monotonic() + shell_timeout / 1000
	while time.monotonic() < deadline:
		try:
			if await page.evaluate(_LOGIN_SHELL_READY_JS):
				return True
		except Exception:
			pass
		await asyncio.sleep(1)
	return False


async def navigate_login_page(
	page: Page,
	login_url: str,
	timeout_ms: int,
	*,
	provider: str = '',
	account_name: str = '',
) -> None:
	"""预热站点、导航登录页并等待 SPA 渲染完成。"""
	from urllib.parse import urlparse

	parsed = urlparse(login_url)
	base_url = f'{parsed.scheme}://{parsed.netloc}/'
	attempt_timeout = min(timeout_ms, 60_000)

	try:
		print(f'[INFO] Warming up {base_url} before login')
		await page.goto(base_url, wait_until='load', timeout=attempt_timeout)
		await _settle_page(page, 3, 15_000)
		closed = await dismiss_popups(page)
		if closed:
			print(f'[INFO] Dismissed {closed} popup dialog(s) during warmup')
	except Exception as exc:
		print(f'[WARN] Warmup navigation failed: {exc}')

	for attempt in range(3):
		print(f'[INFO] Navigating login page (attempt {attempt + 1}/3): {login_url}')
		await page.goto(login_url, wait_until='load', timeout=attempt_timeout)
		await _settle_page(page, 5, 20_000)

		if await _wait_for_login_shell(page, attempt_timeout):
			await wait_for_site_ready(page, timeout_ms)
			if await page.evaluate(_LOGIN_SHELL_READY_JS):
				return

		print(f'[WARN] Login page shell not ready on attempt {attempt + 1}')
		await _log_login_page_state(page)
		if provider and account_name:
			await save_login_screenshot(page, provider, account_name, f'login-shell-attempt-{attempt + 1}')
		if attempt < 2:
			await asyncio.sleep(5)
			try:
				await page.reload(wait_until='load', timeout=attempt_timeout)
			except Exception:  # nosec B110
				pass

	raise TimeoutError(f'Login page never rendered: {login_url}')


async def has_session_cookie(page: Page) -> bool:
	cookies = await page.context.cookies()
	return any(c.get('name') == SESSION_COOKIE_NAME and c.get('value') for c in cookies)


def _extract_user_profile(payload: object) -> dict | None:
	if not isinstance(payload, dict):
		return None
	data = payload.get('data')
	if payload.get('success') is True and isinstance(data, dict) and data.get('id'):
		return data
	if payload.get('id'):
		return payload
	return None


async def _parse_user_self_response(response) -> dict | None:
	if USER_SELF_API_SUFFIX not in response.url or response.status != 200:
		return None
	try:
		payload = await response.json()
	except Exception:  # nosec B110
		return None
	return _extract_user_profile(payload)


async def is_logged_in(page: Page) -> bool:
	"""快速判断：是否在 /console，或仍停留在登录页。"""
	url = page.url.lower()
	if CONSOLE_PATH in url or '/dashboard' in url:
		return True
	if '/login' in url or '/signin' in url or '/sign-in' in url or '/if/flow' in url or 'auth.rua.chat' in url:
		return False

	try:
		if await page.locator('.semi-card button:has(.semi-icon-mail)').first.is_visible():
			return False
	except Exception:  # nosec B110
		pass
	return False


async def wait_for_session_cookie(page: Page, timeout_ms: int = SESSION_WAIT_TIMEOUT_MS) -> bool:
	deadline = time.monotonic() + timeout_ms / 1000
	while time.monotonic() < deadline:
		if await has_session_cookie(page):
			return True
		await asyncio.sleep(0.5)
	return False


async def wait_for_logged_in(page: Page, timeout_ms: int = SESSION_WAIT_TIMEOUT_MS) -> bool:
	deadline = time.monotonic() + timeout_ms / 1000
	while time.monotonic() < deadline:
		if await is_logged_in(page):
			return True
		await asyncio.sleep(0.5)
	return False


async def verify_browser_login(page: Page, console_url: str, timeout_ms: int) -> dict | None:
	"""跳转 /console 并拦截 /api/user/self，用浏览器会话确认登录用户。"""
	verify_timeout = min(timeout_ms, SESSION_WAIT_TIMEOUT_MS)
	captured_profile: dict | None = None
	verified = asyncio.Event()

	async def on_response(response) -> None:
		nonlocal captured_profile
		if captured_profile is not None:
			return
		profile = await _parse_user_self_response(response)
		if profile:
			captured_profile = profile
			verified.set()

	page.on('response', on_response)
	try:
		print(f'[INFO] Verifying login via {console_url} and {USER_SELF_API_SUFFIX}')
		await page.goto(console_url, wait_until='load', timeout=min(timeout_ms, 60_000))
		try:
			await page.wait_for_load_state('networkidle', timeout=20_000)
		except Exception:  # nosec B110
			pass

		if captured_profile is None:
			try:
				await asyncio.wait_for(verified.wait(), timeout=verify_timeout / 1000)
			except TimeoutError:
				pass
		if captured_profile is None:
			try:
				in_page_user = await page.evaluate(
					"""async () => {
						try {
							const ref = await fetch('/api/user/auth/refresh', {method: 'POST', credentials: 'include'});
							if (ref.status === 200) {
								const d = await ref.json();
								if (d && d.success && d.data && d.data.user) return d.data.user;
							}
							const res = await fetch('/api/user/self', {credentials: 'include'});
							if (res.status === 200) {
								const d = await res.json();
								if (d && d.success && d.data) return d.data;
							}
						} catch(e) {}
						return null;
					}"""
				)
				if in_page_user and isinstance(in_page_user, dict) and in_page_user.get('id'):
					captured_profile = in_page_user
			except Exception:
				pass
	finally:
		page.remove_listener('response', on_response)

	if captured_profile:
		if is_debug_enabled():
			user_id = captured_profile.get('id')
			username = captured_profile.get('username', '')
			print(f'[INFO] Login verified via {USER_SELF_API_SUFFIX}: id={user_id}, username={username}')
		else:
			print('[INFO] Login verified')
		return captured_profile

	if CONSOLE_PATH in page.url.lower() or '/dashboard' in page.url.lower():
		print(f'[WARN] Reached {CONSOLE_PATH} but {USER_SELF_API_SUFFIX} returned no user profile')
	else:
		debug_print(f'[WARN] Login verification failed: current URL={page.url}')
		print('[WARN] Login verification failed')
	return None


AUTH_SESSION_STORAGE_KEY = 'new-api:auth-session'


async def _read_auth_session_payload(page: Page) -> dict | None:
	"""读取并解析 localStorage 里的 ``new-api:auth-session``。"""
	try:
		raw = await page.evaluate(
			'key => window.localStorage.getItem(key)',
			AUTH_SESSION_STORAGE_KEY,
		)
	except Exception as e:  # localStorage 可能被站点或浏览器策略拦住
		debug_print(f'[WARN] Unable to read {AUTH_SESSION_STORAGE_KEY}: {e}')
		return None

	if not raw:
		return None

	try:
		payload = json.loads(raw)
	except (TypeError, ValueError):
		debug_print(f'[WARN] {AUTH_SESSION_STORAGE_KEY} is not valid JSON')
		return None

	return payload if isinstance(payload, dict) else None


def _auth_session_scopes(payload: dict) -> list[dict]:
	"""兼容扁平结构与 zustand 的 ``{state:{auth:{...}}}`` 包装。"""
	scopes = [payload]
	state = payload.get('state')
	if isinstance(state, dict):
		scopes.append(state)
		auth = state.get('auth')
		if isinstance(auth, dict):
			scopes.append(auth)
	auth = payload.get('auth')
	if isinstance(auth, dict):
		scopes.append(auth)
	return scopes


def _pick_access_token(payload: dict) -> str | None:
	for scope in _auth_session_scopes(payload):
		for key in ('access_token', 'accessToken'):
			token = scope.get(key)
			if isinstance(token, str) and token:
				return token
	return None


def _pick_session_id(payload: dict) -> str | None:
	for scope in _auth_session_scopes(payload):
		session = scope.get('session')
		if isinstance(session, dict):
			sid = session.get('sid')
			if isinstance(sid, str) and sid:
				return sid
		for key in ('sid', 'session_id'):
			sid = scope.get(key)
			if isinstance(sid, str) and sid:
				return sid
	return None


async def read_auth_session(page: Page) -> tuple[str | None, str | None]:
	"""读出 ``(access_token, session sid)``，两者都可能为 None。

	新版 NewAPI（v1.0.0-rc 起）不再用 ``session`` cookie 认证接口，而是把
	短效 access_token 放在 localStorage，靠 HttpOnly 的 ``new_api_refresh``
	cookie 轮换；轮换时前端会带上会话 sid（``X-Auth-Session``）。
	"""
	payload = await _read_auth_session_payload(page)
	if payload is None:
		try:
			refresh_data = await page.evaluate(
				"""async () => {
					try {
						const res = await fetch('/api/user/auth/refresh', {
							method: 'POST',
							credentials: 'include',
						});
						if (res.status === 200) {
							const json = await res.json();
							if (json && json.success && json.data) return json.data;
						}
					} catch(e) {}
					return null;
				}"""
			)
			if isinstance(refresh_data, dict):
				payload = refresh_data
		except Exception as exc:
			debug_print(f'[WARN] In-page refresh fallback failed: {exc}')

	if payload is None:
		return None, None

	token = _pick_access_token(payload)
	if token is None:
		debug_print(f'[WARN] No access_token found in {AUTH_SESSION_STORAGE_KEY}')
	return token, _pick_session_id(payload)


async def read_access_token(page: Page) -> str | None:
	"""只取 access_token 的便捷包装。"""
	token, _ = await read_auth_session(page)
	return token


async def wait_for_waf_ready(page: Page, timeout_ms: int = WAF_READY_TIMEOUT_MS) -> None:
	await wait_for_site_ready(page, timeout_ms)


async def request_in_page(
	page: Page,
	path: str,
	*,
	method: str = 'GET',
	headers: dict[str, str] | None = None,
	json_body: dict | None = None,
) -> tuple[int, str]:
	"""在页面里用 fetch 发同源请求，返回 (status, body)。

	机房 IP 上 Cloudflare 会连 TLS(JA3)/HTTP2 指纹一起校验，httpx 走 OpenSSL
	握手伪装不了，即便持有有效 cf_clearance 也会 403。改由页面自己发请求，
	指纹和挑战通过时完全一致，也不必把 cookie 搬来搬去。
	"""
	for attempt in range(1, 4):
		result = await page.evaluate(
			"""async ({path, method, headers, body}) => {
				const res = await fetch(path, {
					method,
					headers,
					body: body == null ? undefined : JSON.stringify(body),
					credentials: 'include',
				});
				return {status: res.status, body: await res.text()};
			}""",
			{'path': path, 'method': method, 'headers': headers or {}, 'body': json_body},
		)
		status = int(result['status'])
		# A failed POST may already have changed server state. Only replay GETs.
		if method.upper() != 'GET' or status not in (502, 503, 504, 522) or attempt == 3:
			break
		print(f'[WARN] In-page GET returned HTTP {status}; retrying ({attempt}/2)')
		await asyncio.sleep(attempt)
	return status, result.get('body') or ''


_TURNSTILE_RENDER_JS = """
async (options) => {
	if (!window.turnstile) {
		await new Promise((resolve, reject) => {
			const existing = document.getElementById('checkin-turnstile-api');
			if (existing) {
				existing.addEventListener('load', () => resolve());
				existing.addEventListener('error', () => reject(new Error('api.js failed')));
				return;
			}
			const script = document.createElement('script');
			script.id = 'checkin-turnstile-api';
			script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
			script.async = true;
			script.onload = () => resolve();
			script.onerror = () => reject(new Error('api.js failed'));
			document.head.appendChild(script);
		});
	}
	document.getElementById('checkin-turnstile-host')?.remove();
	const host = document.createElement('div');
	host.id = 'checkin-turnstile-host';
	host.style.cssText = 'position:fixed;left:24px;top:24px;z-index:2147483647;background:#fff;padding:4px';
	document.body.appendChild(host);
	window.__checkinTurnstile = {token: '', error: ''};
	const widgetId = window.turnstile.render(host, {
		...options,
		callback: (token) => { window.__checkinTurnstile.token = token; },
		'error-callback': (err) => { window.__checkinTurnstile.error = String(err); },
		'timeout-callback': () => { window.__checkinTurnstile.error = 'timeout'; },
	});
	window.__checkinTurnstile.widgetId = String(widgetId);
	return String(widgetId);
}
"""

_TURNSTILE_POLL_JS = """
() => {
	const state = window.__checkinTurnstile || {};
	let viaApi = '';
	try {
		viaApi = (window.turnstile && window.turnstile.getResponse(state.widgetId)) || '';
	} catch (e) {
		viaApi = '';
	}
	return {token: state.token || viaApi || '', error: state.error || ''};
}
"""

_TURNSTILE_CLEANUP_JS = """
() => {
	const state = window.__checkinTurnstile || {};
	try {
		if (window.turnstile && state.widgetId) window.turnstile.remove(state.widgetId);
	} catch (e) { /* widget already gone */ }
	document.getElementById('checkin-turnstile-host')?.remove();
	window.__checkinTurnstile = {token: '', error: ''};
}
"""

_TURNSTILE_HOST_BOX_JS = """
() => {
	const host = document.getElementById('checkin-turnstile-host');
	if (!host) return null;
	const rect = host.getBoundingClientRect();
	return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
}
"""


def _turnstile_box_overlaps_host(box: dict, host: dict) -> bool:
	cx = box['x'] + box['width'] / 2
	cy = box['y'] + box['height'] / 2
	return (
		host['x'] - 24 <= cx <= host['x'] + host['width'] + 24
		and host['y'] - 24 <= cy <= host['y'] + host['height'] + 24
	)


async def turnstile_widget_box(page: Page, known_frame_urls: set[str]) -> dict | None:
	"""找到新出现的 Turnstile challenge iframe 的可见区域。

	widget 挂在 closed shadow root 里，``document.querySelectorAll('iframe')``
	看不到它，只有 Playwright 的 frame 列表能穿透，所以从 frame 反查元素。
	登录页自己的 widget 可能比我们后出现，必须点注入宿主上的那个。
	"""
	try:
		host = await page.evaluate(_TURNSTILE_HOST_BOX_JS)
	except Exception:
		host = None
	fallback = None
	for frame in page.frames:
		if 'challenges.cloudflare.com' not in frame.url or frame.url in known_frame_urls:
			continue
		try:
			box = await (await frame.frame_element()).bounding_box()
		except Exception:  # nosec B112 - frame 可能在轮询间隙被替换
			continue
		if not box or box['width'] <= 100 or box['height'] <= 30:
			continue
		if isinstance(host, dict) and _turnstile_box_overlaps_host(box, host):
			return box
		if fallback is None:
			fallback = box
	return None if isinstance(host, dict) else fallback


async def click_turnstile_checkbox(page: Page, box: dict) -> None:
	# Use the iframe's visible bounds because the checkbox lives in a closed shadow root.
	x = box['x'] + TURNSTILE_CHECKBOX_OFFSET_X
	y = box['y'] + box['height'] / 2
	await page.mouse.move(x - 150, y - 80)
	await page.wait_for_timeout(380)
	await page.mouse.move(x, y, steps=14)
	await page.wait_for_timeout(260)
	await page.mouse.down()
	await page.wait_for_timeout(80)
	await page.mouse.up()


async def solve_turnstile_in_page(
	page: Page,
	site_key: str,
	*,
	action: str | None = None,
	c_data: str | None = None,
	timeout_ms: int = TURNSTILE_TIMEOUT_MS,
	post_click_timeout_ms: int = TURNSTILE_POST_CLICK_TIMEOUT_MS,
	managed_wait_ms: int = TURNSTILE_MANAGED_WAIT_MS,
) -> tuple[str | None, str | None]:
	"""在当前页面自渲染 Turnstile 并点过交互式挑战，返回 (token, error)。

	不能复用站点自己的 widget：签到卡片只在通过 ``/console/personal`` 打开的
	Profile 页里挂载，而且它只在收到"Turnstile token 为空"后才弹窗。自渲染同
	一个 sitekey 拿到的 token 服务端 siteverify 一样接受（已实测）。
	站点提供 action/cData 时原样传给 widget；省略时保持默认验证上下文。

	勾选框必须用真实鼠标事件点，``locator.click()`` 进不去 closed shadow root。
	widget 出现后会先显示“正在验证”，这时点击会直接失败；先等托管验证结束，
	仍无 token 再点“请验证您是真人”。

	被 Cloudflare 限流时 widget 会停在 ``before-interactive`` 且既不回调也不报
	错，所以点击后单独用一个较短的超时，让调用方尽快换一个新 widget 重试。
	"""
	if not site_key:
		return None, 'Turnstile site key is empty'

	render_options = {'sitekey': site_key}
	if action is not None:
		render_options['action'] = action
	if c_data is not None:
		render_options['cData'] = c_data
	known_frame_urls = {frame.url for frame in page.frames if 'challenges.cloudflare.com' in frame.url}
	try:
		await page.evaluate(_TURNSTILE_RENDER_JS, render_options)
	except Exception as exc:
		return None, f'Turnstile render failed - {str(exc)[:80]}'

	deadline = time.monotonic() + timeout_ms / 1000
	box = None
	while time.monotonic() < deadline:
		state = await page.evaluate(_TURNSTILE_POLL_JS)
		if state['token']:
			return state['token'], None
		if state['error']:
			return None, f'Turnstile failed - {state["error"][:80]}'
		box = await turnstile_widget_box(page, known_frame_urls)
		if box:
			break
		await asyncio.sleep(1)

	if not box:
		return None, 'Turnstile widget did not become interactive'

	managed_deadline = min(deadline, time.monotonic() + managed_wait_ms / 1000)
	while time.monotonic() < managed_deadline:
		state = await page.evaluate(_TURNSTILE_POLL_JS)
		if state['token']:
			return state['token'], None
		if state['error']:
			return None, f'Turnstile failed - {state["error"][:80]}'
		await asyncio.sleep(0.5)

	box = await turnstile_widget_box(page, known_frame_urls) or box
	await click_turnstile_checkbox(page, box)

	# 交互后 Cloudflare 通常 1-2 秒内回调，慢的时候要等挑战跑完。
	click_deadline = min(deadline, time.monotonic() + post_click_timeout_ms / 1000)
	while time.monotonic() < click_deadline:
		await page.wait_for_timeout(1_200)
		state = await page.evaluate(_TURNSTILE_POLL_JS)
		if state['token']:
			return state['token'], None
		if state['error']:
			return None, f'Turnstile failed - {state["error"][:80]}'
	return None, 'Turnstile challenge stalled after click'


async def reset_turnstile_in_page(page: Page) -> None:
	"""清理自渲染的 widget，让下一次重试从干净状态开始。"""
	try:
		await page.evaluate(_TURNSTILE_CLEANUP_JS)
	except Exception as exc:
		debug_print(f'[WARN] Failed to clean up Turnstile widget: {str(exc)[:80]}')


ALIYUN_CAPTCHA_TIMEOUT_MS = 45_000

_ALIYUN_RENDER_JS = """
async ({sceneId, prefix, region, encryptedSceneId}) => {
	window.AliyunCaptchaConfig = {region, prefix};
	if (!window.initAliyunCaptcha) {
		await new Promise((resolve, reject) => {
			const existing = document.getElementById('checkin-aliyun-sdk');
			if (existing) {
				existing.addEventListener('load', () => resolve());
				existing.addEventListener('error', () => reject(new Error('Aliyun captcha script is unavailable')));
				if (window.initAliyunCaptcha) resolve();
				return;
			}
			const script = document.createElement('script');
			script.id = 'checkin-aliyun-sdk';
			script.src = 'https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js';
			script.async = true;
			script.onload = () => resolve();
			script.onerror = () => reject(new Error('Failed to load Aliyun captcha script'));
			document.head.appendChild(script);
		});
	}
	document.getElementById('checkin-aliyun-host')?.remove();
	const host = document.createElement('div');
	host.id = 'checkin-aliyun-host';
	host.style.cssText = 'position:fixed;left:24px;top:80px;z-index:2147483647;background:#fff;padding:8px;width:380px';
	host.innerHTML = '<div id="checkin-aliyun-element"></div><button id="checkin-aliyun-button" type="button" style="display:none"></button>';
	document.body.appendChild(host);
	window.__checkinAliyun = {token: '', error: ''};
	const options = {
		SceneId: sceneId,
		mode: 'embed',
		element: '#checkin-aliyun-element',
		button: '#checkin-aliyun-button',
		success: (param) => {
			window.__checkinAliyun.token = typeof param === 'string' ? param : JSON.stringify(param);
		},
		fail: () => { window.__checkinAliyun.error = 'failed'; },
		onError: () => { window.__checkinAliyun.error = 'load'; },
		slideStyle: {width: 360, height: 40},
		language: 'cn',
		timeout: 10000,
	};
	if (encryptedSceneId) options.EncryptedSceneId = encryptedSceneId;
	const started = window.initAliyunCaptcha(options);
	if (started && typeof started.then === 'function') await started;
	return true;
}
"""

_ALIYUN_POLL_JS = """
() => {
	const state = window.__checkinAliyun || {};
	const host = document.getElementById('checkin-aliyun-host');
	const text = host?.querySelector('#aliyunCaptcha-sliding-text')?.innerText || '';
	const puzzle = !!(host?.querySelector('#aliyunCaptcha-puzzle, #aliyunCaptcha-img'));
	const slider = host?.querySelector('#aliyunCaptcha-sliding-slider');
	return {
		token: state.token || '',
		error: state.error || '',
		text,
		puzzle,
		ready: !!(slider && slider.getBoundingClientRect().width > 0),
	};
}
"""

_ALIYUN_CLEANUP_JS = """
() => {
	document.getElementById('checkin-aliyun-host')?.remove();
	window.__checkinAliyun = {token: '', error: ''};
}
"""


async def reset_aliyun_captcha_in_page(page: Page) -> None:
	try:
		await page.evaluate(_ALIYUN_CLEANUP_JS)
	except Exception as exc:
		debug_print(f'[WARN] Failed to clean up Aliyun captcha widget: {str(exc)[:80]}')


async def _drag_aliyun_slider(page: Page) -> None:
	slider = page.locator('#checkin-aliyun-host #aliyunCaptcha-sliding-slider')
	body = page.locator('#checkin-aliyun-host #aliyunCaptcha-sliding-body')
	await slider.wait_for(state='visible', timeout=20_000)
	await page.wait_for_timeout(800)
	slider_box = await slider.bounding_box()
	body_box = await body.bounding_box()
	if not slider_box or not body_box:
		raise RuntimeError('Aliyun slider is not visible')
	start_x = slider_box['x'] + slider_box['width'] / 2
	start_y = slider_box['y'] + slider_box['height'] / 2
	end_x = body_box['x'] + body_box['width'] - slider_box['width'] / 2 + 3
	await page.mouse.move(start_x, start_y, steps=12)
	await page.wait_for_timeout(120)
	await page.mouse.down()
	await page.mouse.move(end_x, start_y, steps=24)
	await page.wait_for_timeout(80)
	await page.mouse.up()


async def solve_aliyun_captcha_in_page(
	page: Page,
	*,
	scene_id: str,
	prefix: str,
	region: str = 'cn',
	encrypted_scene_id: str = '',
	timeout_ms: int = ALIYUN_CAPTCHA_TIMEOUT_MS,
) -> tuple[str | None, str | None]:
	"""在当前页自渲染阿里云滑块并拖到末端，返回 (captchaVerifyParam, error)。

	91Token 的登录和签到都走 Aliyun Captcha 2.0 嵌入式滑块。验证参数必须在同一
	浏览器会话里提交，换 HTTP 客户端会得到 Captcha verification failed。
	站点当前场景是“拖到最右边”，不是缺口拼图。
	"""
	if not scene_id or not prefix:
		return None, 'Aliyun captcha scene or prefix is missing'
	if region not in ('cn', 'sgp'):
		return None, 'Aliyun captcha region is invalid'
	try:
		await page.evaluate(
			_ALIYUN_RENDER_JS,
			{
				'sceneId': scene_id,
				'prefix': prefix,
				'region': region,
				'encryptedSceneId': encrypted_scene_id,
			},
		)
	except Exception as exc:
		await reset_aliyun_captcha_in_page(page)
		return None, f'Aliyun captcha render failed - {str(exc)[:80]}'

	deadline = time.monotonic() + timeout_ms / 1000
	dragged = False
	while time.monotonic() < deadline:
		state = await page.evaluate(_ALIYUN_POLL_JS)
		if state['token']:
			return state['token'], None
		if state['puzzle']:
			await reset_aliyun_captcha_in_page(page)
			return None, 'Aliyun puzzle captcha is not supported'
		if state['error']:
			return None, f'Aliyun captcha failed - {state["error"][:80]}'
		if '失败' in state['text']:
			return None, 'Aliyun captcha failed - refresh required'
		if state['ready'] and not dragged:
			try:
				await _drag_aliyun_slider(page)
			except Exception as exc:
				return None, f'Aliyun slider drag failed - {str(exc)[:80]}'
			dragged = True
		await asyncio.sleep(0.3)
	return None, 'Aliyun captcha timed out'


async def wait_for_cookies(
	page: Page,
	cookie_names: list[str],
	timeout_ms: int = WAF_COOKIE_TIMEOUT_MS,
) -> set[str]:
	"""轮询等待指定 cookie 落地，返回已拿到的名字集合。

	Cloudflare 的 ``cf_clearance`` 是挑战通过后才下发的，比页面渲染完成要晚
	一两秒。仅凭 DOM 就绪就去读 cookie 会拿到空集合，所以这里显式轮询。
	"""
	pending = set(cookie_names)
	if not pending:
		return set()

	deadline = time.monotonic() + timeout_ms / 1000
	found: set[str] = set()
	while True:
		cookies = await page.context.cookies()
		found = {c.get('name') for c in cookies if c.get('name') and c.get('value')} & pending
		if found == pending or time.monotonic() >= deadline:
			break
		await asyncio.sleep(0.5)

	missing = sorted(pending - found)
	if missing:
		debug_print(f'[WARN] Cookies not present after {timeout_ms}ms: {missing}')
	return found


async def _first_visible_locator(page: Page, selectors: tuple[str, ...]) -> Locator | None:
	for selector in selectors:
		locator = page.locator(selector).first
		try:
			if await locator.is_visible():
				return locator
		except Exception:  # nosec B112
			continue
	return None


async def _is_email_form_visible(page: Page) -> bool:
	return await _first_visible_locator(page, USERNAME_SELECTORS) is not None


async def _dismiss_blocking_overlays(page: Page) -> None:
	if await _is_email_form_visible(page):
		return
	for _ in range(3):
		closed = await dismiss_popups(page)
		if closed == 0:
			break
		await asyncio.sleep(0.3)


async def _click_locator(button: Locator) -> bool:
	try:
		await button.scroll_into_view_if_needed()
		await button.click(timeout=FORM_ACTION_TIMEOUT_MS)
		return True
	except Exception:
		try:
			await button.click(force=True, timeout=FORM_ACTION_TIMEOUT_MS)
			return True
		except Exception:  # nosec B112
			return False


async def _wait_for_login_page_ready(page: Page, timeout_ms: int) -> None:
	if await _is_email_form_visible(page):
		return

	remaining_ms = timeout_ms
	for selector in LOGIN_PAGE_READY_SELECTORS:
		if remaining_ms <= 0:
			break
		try:
			await page.locator(selector).first.wait_for(state='visible', timeout=remaining_ms)
			return
		except Exception:  # nosec B112
			continue

	for pattern in EMAIL_LOGIN_BUTTON_NAMES:
		if remaining_ms <= 0:
			break
		try:
			await page.get_by_role('button', name=pattern).first.wait_for(state='visible', timeout=remaining_ms)
			return
		except Exception:  # nosec B112
			continue


async def _click_email_login_entry(page: Page) -> bool:
	for selector in EMAIL_LOGIN_ENTRY_SELECTORS:
		buttons = page.locator(selector)
		button_count = await buttons.count()
		for index in range(button_count):
			button = buttons.nth(index)
			try:
				if await button.is_visible():
					if await _click_locator(button):
						return True
			except Exception:  # nosec B112
				continue

	for pattern in EMAIL_LOGIN_BUTTON_NAMES:
		for scope in (page.locator('.semi-card'), page):
			try:
				button = scope.get_by_role('button', name=pattern).first
				if await button.is_visible() and await _click_locator(button):
					return True
			except Exception:  # nosec B112
				continue

	return False


async def _wait_for_username_input(page: Page, timeout_ms: int) -> bool:
	if timeout_ms <= 0:
		return await _is_email_form_visible(page)

	for selector in USERNAME_SELECTORS:
		try:
			await page.locator(selector).first.wait_for(state='visible', timeout=timeout_ms)
			return True
		except Exception:  # nosec B112
			continue
	return False


async def _log_login_page_state(page: Page) -> None:
	state = await page.evaluate(
		"""() => {
			const isVisible = (el) => {
				if (!el || !el.isConnected) return false;
				const style = window.getComputedStyle(el);
				if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
				const rect = el.getBoundingClientRect();
				return rect.width > 0 && rect.height > 0;
			};
			const buttons = [...document.querySelectorAll('button')]
				.filter(isVisible)
				.map((b) => (b.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 60));
			return {
				title: document.title || '',
				readyState: document.readyState,
				bodySnippet: (document.body?.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 300),
				scriptCount: document.querySelectorAll('script').length,
				hasSemiCard: !!document.querySelector('.semi-card'),
				mailEntryCount: document.querySelectorAll('.semi-card button:has(.semi-icon-mail)').length,
				usernameVisible: isVisible(document.querySelector('#username')),
				modalVisible: [...document.querySelectorAll('div[role="dialog"][aria-modal="true"]')].some(isVisible),
				buttons: buttons.slice(0, 8),
			};
		}"""
	)
	debug_print(f'[INFO] Login page state: {state}')


async def _open_email_login_form(
	page: Page,
	timeout_ms: int,
	*,
	provider: str = '',
	account_name: str = '',
) -> None:
	deadline = time.monotonic() + timeout_ms / 1000

	await _dismiss_blocking_overlays(page)
	if await _is_email_form_visible(page):
		return

	ready_timeout = min(timeout_ms, WAF_READY_TIMEOUT_MS)
	try:
		await _wait_for_login_page_ready(page, ready_timeout)
	except Exception:  # nosec B110
		pass

	while time.monotonic() < deadline:
		remaining_ms = int((deadline - time.monotonic()) * 1000)
		if remaining_ms <= 0:
			break

		await _dismiss_blocking_overlays(page)
		if await _is_email_form_visible(page):
			return

		if await _click_email_login_entry(page):
			await asyncio.sleep(1)
			wait_ms = min(remaining_ms, FORM_ACTION_TIMEOUT_MS)
			if await _wait_for_username_input(page, wait_ms):
				return

		tabs = page.locator('.semi-card .semi-tabs-tab')
		tab_count = await tabs.count()
		for index in range(tab_count):
			tab = tabs.nth(index)
			if not await tab.is_visible():
				continue
			await tab.click(timeout=EMAIL_TAB_TIMEOUT_MS)
			wait_ms = min(int((deadline - time.monotonic()) * 1000), EMAIL_TAB_TIMEOUT_MS)
			if await _wait_for_username_input(page, wait_ms):
				return

		if await page.evaluate(_OPEN_EMAIL_FORM_JS):
			await asyncio.sleep(1)
			wait_ms = min(int((deadline - time.monotonic()) * 1000), FORM_ACTION_TIMEOUT_MS)
			if await _wait_for_username_input(page, wait_ms):
				return

		await asyncio.sleep(0.5)

	remaining_ms = int((deadline - time.monotonic()) * 1000)
	if remaining_ms > 0 and await _wait_for_username_input(page, remaining_ms):
		return

	debug_print(f'[INFO] Login page URL: {page.url}')
	await _log_login_page_state(page)
	if provider and account_name:
		await save_login_screenshot(page, provider, account_name, 'email-form-timeout')
	raise TimeoutError(f'Cannot open email login form, selectors: {USERNAME_SELECTORS}')


async def _set_input_value(locator: Locator, value: str, timeout_ms: int) -> None:
	click_timeout = min(timeout_ms, 5000)
	try:
		await locator.click(timeout=click_timeout)
	except Exception:
		try:
			await locator.click(force=True, timeout=click_timeout)
		except Exception:  # nosec B110
			pass

	try:
		await locator.fill(value, timeout=timeout_ms)
		if await locator.input_value(timeout=2000) == value:
			return
	except Exception:  # nosec B110
		pass

	await locator.evaluate(
		"""(el, v) => {
			const setter = Object.getOwnPropertyDescriptor(
				window.HTMLInputElement.prototype, 'value'
			)?.set;
			setter?.call(el, v);
			el.dispatchEvent(new Event('input', { bubbles: true }));
			el.dispatchEvent(new Event('change', { bubbles: true }));
		}""",
		value,
	)


async def fill_email_credentials(page: Page, email: str, password: str, timeout_ms: int) -> None:
	await _dismiss_blocking_overlays(page)
	action_timeout = min(timeout_ms, FORM_ACTION_TIMEOUT_MS)

	username_input = await _first_visible_locator(page, USERNAME_SELECTORS)
	if not username_input:
		for selector in USERNAME_SELECTORS:
			locator = page.locator(selector).first
			try:
				await locator.wait_for(state='visible', timeout=action_timeout)
				username_input = locator
				break
			except Exception:  # nosec B112
				continue
	if not username_input:
		raise TimeoutError(f'Cannot find username input: {USERNAME_SELECTORS}')

	password_input = await _first_visible_locator(page, PASSWORD_SELECTORS)
	if not password_input:
		for selector in PASSWORD_SELECTORS:
			locator = page.locator(selector).first
			try:
				await locator.wait_for(state='visible', timeout=action_timeout)
				password_input = locator
				break
			except Exception:  # nosec B112
				continue
	if not password_input:
		raise TimeoutError(f'Cannot find password input: {PASSWORD_SELECTORS}')

	await _set_input_value(username_input, email, action_timeout)
	await _set_input_value(password_input, password, action_timeout)


async def submit_login_form(page: Page, timeout_ms: int) -> None:
	action_timeout = min(timeout_ms, FORM_ACTION_TIMEOUT_MS)
	submit = await _first_visible_locator(page, SUBMIT_SELECTORS)
	if not submit:
		for selector in SUBMIT_SELECTORS:
			locator = page.locator(selector).first
			try:
				await locator.wait_for(state='visible', timeout=action_timeout)
				submit = locator
				break
			except Exception:  # nosec B112
				continue
	if not submit:
		raise TimeoutError(f'Cannot find submit button: {SUBMIT_SELECTORS}')
	try:
		await submit.click(timeout=action_timeout)
	except Exception:
		await submit.click(force=True, timeout=action_timeout)
	await _wait_for_optional_load_state(page, 'domcontentloaded', action_timeout)
	await _wait_for_optional_load_state(page, 'networkidle', min(timeout_ms, 30_000))
	await wait_for_logged_in(page, SESSION_WAIT_TIMEOUT_MS)


async def login_with_email_form(
	page: Page,
	email: str,
	password: str,
	timeout_ms: int,
	*,
	provider: str = '',
	account_name: str = '',
) -> None:
	await _open_email_login_form(
		page,
		timeout_ms,
		provider=provider,
		account_name=account_name,
	)
	await fill_email_credentials(page, email, password, timeout_ms)
	await submit_login_form(page, timeout_ms)
