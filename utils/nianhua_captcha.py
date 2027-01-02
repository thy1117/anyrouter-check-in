"""Nianhua fallback captcha solver (proof-of-work, checkbox, and slider)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import math
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import numpy as np
from PIL import Image, UnidentifiedImageError

DEFAULT_ATTEMPTS = 3
DEFAULT_USER_AGENT = (
	'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36'
)
INTEGRITY = {
	'webdriver': False,
	'automation_globals': False,
	'headless_ua': False,
	'plugins_count': 5,
	'languages_count': 2,
	'has_chrome_global': True,
	'has_webgl': True,
	'software_renderer': False,
	'has_worker': True,
	'has_subtle_crypto': True,
	'has_intl': True,
	'platform': 'Win32',
	'max_touch_points': 0,
	'screen_width': 1920,
	'screen_height': 1080,
	'outer_width': 1920,
	'outer_height': 1032,
	'dpr': 1,
	'hw_threads': 8,
}


class NianhuaCaptchaError(ValueError):
	"""Explicit Nianhua captcha protocol or solving error."""


class NianhuaCaptchaUnsupportedError(NianhuaCaptchaError):
	"""The server requested a captcha type that cannot be solved safely."""


def solve_pow(data: dict[str, Any]) -> tuple[int, int]:
	"""Find the PoW number and return ``(number, elapsed_ms)``."""
	started = time.perf_counter()
	salt = str(data.get('salt') or '')
	challenge = str(data.get('challenge') or '').lower()
	raw_max = data.get('max_number')
	try:
		max_number = int(raw_max)
	except (TypeError, ValueError) as exc:
		raise NianhuaCaptchaError('Nianhua PoW max_number is invalid') from exc
	if not salt or not challenge or max_number < 0:
		raise NianhuaCaptchaError('Nianhua PoW payload is incomplete')
	for number in range(max_number + 1):
		digest = hashlib.sha256(f'{salt}:{number}'.encode()).hexdigest()
		if digest == challenge:
			return number, round((time.perf_counter() - started) * 1000)
	raise NianhuaCaptchaError('Nianhua PoW solution was not found')


def _telemetry(dwell_ms: int) -> dict[str, Any]:
	return {
		'dwell_ms': max(900, dwell_ms),
		'pointer_moves': 16,
		'pointer_dir_changes': 4,
		'touch_events': 0,
		'key_intervals_count': 0,
		'key_interval_stddev_ms': 0,
		'focus_changes': 0,
	}


def _checkbox_payload() -> dict[str, Any]:
	rng = random.Random()
	points = []
	for index in range(18):
		progress = index / 17
		points.append(
			{
				'x': round(860 + 260 * progress + rng.uniform(-3, 3), 1),
				'y': round(470 + 55 * math.sin(progress * math.pi) + rng.uniform(-2, 2), 1),
				't': round(350 + progress * 900),
			}
		)
	return {
		'render_to_click_ms': 1480,
		'hover_ms': 420,
		'press_ms': 86,
		'offset_x': 2.4,
		'offset_y': -1.2,
		'keyboard_used': False,
		'points': points,
	}


def _decode_image(value: Any) -> Image.Image:
	if not isinstance(value, str) or ',' not in value:
		raise NianhuaCaptchaError('Nianhua slider image is invalid')
	_, encoded = value.split(',', 1)
	try:
		raw = base64.b64decode(encoded, validate=False)
		image = Image.open(io.BytesIO(raw))
		image.load()
		return image
	except (ValueError, OSError, UnidentifiedImageError) as exc:
		raise NianhuaCaptchaError('Nianhua slider image could not be decoded') from exc


def solve_slide(slide: dict[str, Any]) -> int:
	"""Locate the slider tile in the master image and return its x coordinate."""
	try:
		master_img = _decode_image(slide.get('master_image')).convert('RGB')
		tile_img = _decode_image(slide.get('tile_image')).convert('RGBA')
		width = int(slide['master_width'])
		height = int(slide['master_height'])
		tile_w = int(slide['tile_width'])
		tile_h = int(slide['tile_height'])
		y = int(slide['tile_y'])
	except (KeyError, TypeError, ValueError) as exc:
		raise NianhuaCaptchaError('Nianhua slider metadata is incomplete') from exc
	if master_img.size != (width, height) or tile_img.size != (tile_w, tile_h):
		raise NianhuaCaptchaError('Nianhua slider image size mismatch')
	if width <= tile_w or height < y + tile_h or y < 0:
		raise NianhuaCaptchaError('Nianhua slider geometry is invalid')

	master = np.asarray(master_img, dtype=np.float64)
	tile = np.asarray(tile_img, dtype=np.float64)
	mask = tile[:, :, 3] >= 250
	for _ in range(6):
		eroded = mask.copy()
		for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
			eroded &= np.roll(mask, (dy, dx), (0, 1))
		mask = eroded
	if int(mask.sum()) < 100:
		raise NianhuaCaptchaError('Nianhua slider alpha mask is too small')

	reference = tile[:, :, :3][mask].ravel()
	reference -= reference.mean()
	reference_norm = float(np.linalg.norm(reference))
	if reference_norm <= 1e-9:
		raise NianhuaCaptchaError('Nianhua slider tile has no visual features')
	scores: list[float] = []
	for x in range(width - tile_w + 1):
		candidate = master[y : y + tile_h, x : x + tile_w, :][mask].ravel()
		candidate -= candidate.mean()
		score = float(np.dot(reference, candidate) / (reference_norm * np.linalg.norm(candidate) + 1e-9))
		scores.append(score)
	best = int(np.argmax(scores))
	alternatives = [score for x, score in enumerate(scores) if abs(x - best) > 5]
	if scores[best] < 0.72 or (alternatives and scores[best] - max(alternatives) < 0.02):
		raise NianhuaCaptchaError('Nianhua slider match is ambiguous')
	return best


def _build_slide_track(target_x: int) -> list[dict[str, Any]]:
	points = []
	steps = 36
	duration_ms = 820
	for index in range(steps + 1):
		progress = index / steps
		eased = 0.5 - 0.5 * math.cos(math.pi * progress)
		points.append(
			{
				'x': round(target_x * eased, 1),
				'y': round(math.sin(progress * math.pi * 3) * 1.5, 1),
				't': round(progress * duration_ms),
			}
		)
	return points


def _captcha_headers(client: httpx.AsyncClient) -> dict[str, str]:
	base_url = str(client.base_url).rstrip('/')
	return {
		'Accept': 'application/json',
		'Content-Type': 'application/json',
		'Origin': base_url,
		'Referer': f'{base_url}/sign-in',
		'User-Agent': DEFAULT_USER_AGENT,
	}


def _parse_retry_after(response: httpx.Response, payload: Any) -> float:
	raw: Any = None
	if isinstance(payload, dict):
		raw = payload.get('retry_after_sec')
		if raw is None:
			raw = payload.get('retry_after')
		data = payload.get('data')
		if raw is None and isinstance(data, dict):
			raw = data.get('retry_after_sec')
		error = payload.get('error')
		if raw is None and isinstance(error, dict):
			raw = error.get('retry_after_sec')
	if raw is None:
		raw = response.headers.get('Retry-After')
	try:
		value = float(raw)
	except (TypeError, ValueError):
		value = 1.0
	return min(max(value, 0.5), 30.0)


def _read_captcha_data(response: httpx.Response, operation: str) -> tuple[dict[str, Any] | None, str, float]:
	try:
		payload = response.json()
	except ValueError:
		payload = None
	if response.status_code == 429:
		return None, f'{operation} rate limited (HTTP 429)', _parse_retry_after(response, payload)
	if (
		response.status_code != 200
		or not isinstance(payload, dict)
		or payload.get('success') is not True
		or not isinstance(payload.get('data'), dict)
	):
		detail = ''
		if isinstance(payload, dict):
			detail = str(payload.get('code') or payload.get('message') or '').strip()
		detail = detail or f'HTTP {response.status_code}'
		return None, f'{operation} failed ({detail})', 1.0
	return payload['data'], '', 0.0


async def solve_nianhua_captcha(
	client: httpx.AsyncClient,
	action: str,
	*,
	attempts: int = DEFAULT_ATTEMPTS,
	sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[str, str]:
	"""Obtain a Nianhua fallback captcha token and return ``(token, step)``."""
	headers = _captcha_headers(client)
	last_error = 'Nianhua captcha did not produce a token'
	saw_grid = False
	for attempt in range(1, max(1, attempts) + 1):
		init_response = await client.post(
			'/api/captcha/init',
			headers=headers,
			json={'action': action, 'fallback': True},
		)
		init_data, error, delay = _read_captcha_data(init_response, 'captcha init')
		if init_data is None:
			last_error = error
			await sleep(delay)
			continue
		challenge_id = str(init_data.get('challenge_id') or '').strip()
		pow_data = init_data.get('pow')
		if not challenge_id or not isinstance(pow_data, dict):
			last_error = 'Nianhua captcha init returned an incomplete challenge'
			await sleep(0.8)
			continue
		try:
			pow_number, pow_took_ms = solve_pow(pow_data)
		except NianhuaCaptchaError as exc:
			last_error = str(exc)
			continue
		await sleep(min(0.35, max(0.05, (pow_took_ms + 100) / 1000)))
		assess_response = await client.post(
			'/api/captcha/assess',
			headers=headers,
			json={
				'challenge_id': challenge_id,
				'pow_number': pow_number,
				'pow_took_ms': pow_took_ms,
				'integrity': INTEGRITY,
				'telemetry': _telemetry(max(900, pow_took_ms + 350)),
			},
		)
		assess_data, error, delay = _read_captcha_data(assess_response, 'captcha assess')
		if assess_data is None:
			last_error = error
			await sleep(delay)
			continue
		step = str(assess_data.get('step') or '').strip()
		if assess_data.get('status') == 'passed' and assess_data.get('token'):
			return str(assess_data['token']), step or 'passed'
		if step == 'grid':
			saw_grid = True
			refresh_response = await client.post(
				'/api/captcha/refresh',
				headers=headers,
				json={'challenge_id': challenge_id, 'mode': 'accessible'},
			)
			refresh_data, error, delay = _read_captcha_data(refresh_response, 'captcha refresh')
			if refresh_data is None:
				last_error = error
				await sleep(delay)
				continue
			assess_data = refresh_data
			step = str(refresh_data.get('step') or '').strip()
			if step == 'grid':
				last_error = 'Nianhua captcha requires image-grid selection; refusing to guess'
				await sleep(0.8)
				continue

		verify_body: dict[str, Any] = {'challenge_id': challenge_id}
		if step == 'checkbox':
			verify_body.update({'step': 'checkbox', 'checkbox': _checkbox_payload()})
		elif step in {'slide', 'accessible_slider'} and isinstance(assess_data.get('slide'), dict):
			try:
				target_x = solve_slide(assess_data['slide'])
			except NianhuaCaptchaError as exc:
				last_error = str(exc)
				await sleep(0.8)
				continue
			verify_body.update(
				{
					'step': step,
					'slide_x': target_x,
					'slide_track': _build_slide_track(target_x),
				}
			)
		else:
			last_error = f'unsupported Nianhua captcha step: {step or "unknown"}'
			await sleep(0.8)
			continue

		verify_response = await client.post('/api/captcha/verify', headers=headers, json=verify_body)
		verify_data, error, delay = _read_captcha_data(verify_response, 'captcha verify')
		if verify_data is None:
			last_error = error
			await sleep(delay)
			continue
		if verify_data.get('status') == 'passed' and verify_data.get('token'):
			return str(verify_data['token']), step
		status = str(verify_data.get('status') or verify_data.get('reason') or 'challenge')
		last_error = f'Nianhua captcha verify failed ({status})'
		await sleep(0.8)
	if saw_grid and 'grid' in last_error:
		raise NianhuaCaptchaUnsupportedError(last_error)
	raise NianhuaCaptchaError(last_error)
