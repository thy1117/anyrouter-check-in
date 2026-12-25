#!/usr/bin/env python3
"""Temporary Turnstile probe for GitHub Actions. Not part of the daily check-in."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from utils.browser import (
	launch_login_context,
	load_browser_login_settings,
	prepare_browser_page,
	reset_turnstile_in_page,
	solve_turnstile_in_page,
	wait_for_waf_ready,
)

METRICS_JS = """() => ({
	url: location.href,
	inner: [window.innerWidth, window.innerHeight],
	outer: [window.outerWidth, window.outerHeight],
	screen: [screen.width, screen.height],
	platform: navigator.platform,
	language: navigator.language,
	webdriver: navigator.webdriver,
	timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
})"""

CASES = [
	('dummy-pass-laomo', 'https://api.2020111.xyz/', '1x00000000000000000000AA', True),
	('justwoker', 'https://api.justwoker.icu/', '0x4AAAAAAEQ0v37GMr9cC_Kw', True),
	('runtoken', 'https://www.runtoken.ai/', '0x4AAAAAAFuHCLnm9-4qcuku', True),
	('laomo-click', 'https://api.2020111.xyz/', '0x4AAAAAAD5FNNbWZboF0Wzx', True),
	('laomo-wait', 'https://api.2020111.xyz/', '0x4AAAAAAD5FNNbWZboF0Wzx', False),
	('superqiyu-click', 'https://www.superqiyu.org/', '0x4AAAAAAFSF3WVv-F5gEfno', True),
]


async def _wait_without_click(page, site_key: str, timeout_ms: int) -> tuple[str | None, str | None]:
	from utils.browser import _TURNSTILE_POLL_JS, _TURNSTILE_RENDER_JS

	await page.evaluate(_TURNSTILE_RENDER_JS, {'sitekey': site_key})
	deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
	while asyncio.get_event_loop().time() < deadline:
		state = await page.evaluate(_TURNSTILE_POLL_JS)
		if state['token']:
			return state['token'], None
		if state['error']:
			return None, f'Turnstile failed - {state["error"][:80]}'
		await asyncio.sleep(0.5)
	return None, 'Turnstile wait-only timed out'


async def probe(name: str, url: str, site_key: str, click: bool) -> dict:
	settings = load_browser_login_settings(f'probe-{name}', 'probe', persist_profile=False)
	context = await launch_login_context(settings, use_proxy=False)
	page = await context.new_page()
	await prepare_browser_page(page)
	result: dict = {'name': name, 'click': click}
	try:
		await page.goto(url, wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
		await wait_for_waf_ready(page, settings.wait_timeout_ms)
		result.update(await page.evaluate(METRICS_JS))
		if click:
			token, error = await solve_turnstile_in_page(
				page,
				site_key,
				timeout_ms=45_000,
				managed_wait_ms=8_000,
				post_click_timeout_ms=12_000,
			)
		else:
			token, error = await _wait_without_click(page, site_key, 30_000)
		result['token'] = bool(token)
		result['error'] = error
		shot_dir = Path(os.getenv('CHECKIN_SCREENSHOT_DIR', 'checkin_screenshots'))
		shot_dir.mkdir(parents=True, exist_ok=True)
		await page.screenshot(path=str(shot_dir / f'{name}.png'), full_page=False)
		await reset_turnstile_in_page(page)
	except Exception as exc:
		result['error'] = f'{type(exc).__name__}: {exc}'
		result['token'] = False
	finally:
		await context.close()
	print(json.dumps(result, ensure_ascii=False), flush=True)
	return result


async def main() -> int:
	print('[PROBE] cloakbrowser turnstile probe starting', flush=True)
	failed = 0
	for case in CASES:
		result = await probe(*case)
		if not result.get('token'):
			failed += 1
	print(f'[PROBE] done failed={failed}/{len(CASES)}', flush=True)
	return 1 if failed else 0


if __name__ == '__main__':
	raise SystemExit(asyncio.run(main()))
