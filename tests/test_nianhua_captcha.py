"""Unit tests for the Nianhua fallback captcha solver."""

from __future__ import annotations

import base64
import hashlib
import io
import json

import httpx
import numpy as np
import pytest
from PIL import Image

from utils.nianhua_captcha import (
	NianhuaCaptchaUnsupportedError,
	solve_nianhua_captcha,
	solve_pow,
	solve_slide,
)


async def _noop_sleep(_: float) -> None:
	return None


def _pow_payload(number: int = 1234) -> dict:
	salt = 'nianhua-test'
	return {
		'salt': salt,
		'challenge': hashlib.sha256(f'{salt}:{number}'.encode()).hexdigest(),
		'max_number': 5000,
	}


def _image_data_url(image: Image.Image) -> str:
	buffer = io.BytesIO()
	image.save(buffer, format='PNG')
	return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


def _slide_fixture() -> tuple[dict, int]:
	rng = np.random.default_rng(20270102)
	master = rng.integers(0, 256, size=(120, 320, 3), dtype=np.uint8)
	tile = np.zeros((80, 80, 4), dtype=np.uint8)
	mask = np.zeros((80, 80), dtype=bool)
	mask[10:70, 10:70] = True
	target_x = 137
	tile_y = 20
	tile[mask, :3] = master[tile_y : tile_y + 80, target_x : target_x + 80][mask]
	tile[mask, 3] = 255
	return (
		{
			'master_image': _image_data_url(Image.fromarray(master)),
			'tile_image': _image_data_url(Image.fromarray(tile)),
			'master_width': 320,
			'master_height': 120,
			'tile_width': 80,
			'tile_height': 80,
			'tile_y': tile_y,
		},
		target_x,
	)


def test_solve_pow_returns_expected_number():
	number, took_ms = solve_pow(_pow_payload(1234))
	assert number == 1234
	assert took_ms >= 0


async def test_solve_nianhua_captcha_checkbox_passes():
	paths: list[str] = []
	verify_body: dict = {}

	def handler(request: httpx.Request) -> httpx.Response:
		paths.append(request.url.path)
		if request.url.path == '/api/captcha/init':
			assert json.loads(request.content) == {'action': 'login', 'fallback': True}
			return httpx.Response(
				200,
				json={'success': True, 'data': {'challenge_id': 'cid-checkbox', 'pow': _pow_payload()}},
			)
		if request.url.path == '/api/captcha/assess':
			body = json.loads(request.content)
			assert body['pow_number'] == 1234
			assert isinstance(body['integrity'], dict)
			assert isinstance(body['telemetry'], dict)
			return httpx.Response(
				200,
				json={'success': True, 'data': {'status': 'challenge', 'step': 'checkbox'}},
			)
		if request.url.path == '/api/captcha/verify':
			verify_body.update(json.loads(request.content))
			return httpx.Response(
				200,
				json={'success': True, 'data': {'status': 'passed', 'token': 'captcha-token'}},
			)
		raise AssertionError(f'Unexpected request: {request.url}')

	async with httpx.AsyncClient(
		base_url='https://api.nianhua.cloud',
		transport=httpx.MockTransport(handler),
	) as client:
		token, step = await solve_nianhua_captcha(client, 'login', sleep=_noop_sleep)

	assert token == 'captcha-token'
	assert step == 'checkbox'
	assert paths == ['/api/captcha/init', '/api/captcha/assess', '/api/captcha/verify']
	assert verify_body['challenge_id'] == 'cid-checkbox'
	assert verify_body['step'] == 'checkbox'
	assert verify_body['checkbox']['keyboard_used'] is False
	assert len(verify_body['checkbox']['points']) == 18


def test_solve_slide_finds_tile_position():
	slide, target_x = _slide_fixture()
	assert solve_slide(slide) == target_x


async def test_solve_nianhua_captcha_slider_passes():
	slide, target_x = _slide_fixture()
	verify_body: dict = {}

	def handler(request: httpx.Request) -> httpx.Response:
		if request.url.path == '/api/captcha/init':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'challenge_id': 'cid-slider', 'pow': _pow_payload()}},
			)
		if request.url.path == '/api/captcha/assess':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {'status': 'challenge', 'step': 'accessible_slider', 'slide': slide},
				},
			)
		if request.url.path == '/api/captcha/verify':
			verify_body.update(json.loads(request.content))
			return httpx.Response(
				200,
				json={'success': True, 'data': {'status': 'passed', 'token': 'slider-token'}},
			)
		raise AssertionError(f'Unexpected request: {request.url}')

	async with httpx.AsyncClient(
		base_url='https://api.nianhua.cloud',
		transport=httpx.MockTransport(handler),
	) as client:
		token, step = await solve_nianhua_captcha(client, 'checkin', sleep=_noop_sleep)

	assert token == 'slider-token'
	assert step == 'accessible_slider'
	assert verify_body['step'] == 'accessible_slider'
	assert verify_body['slide_x'] == target_x
	assert verify_body['slide_track'][0]['x'] == 0.0
	assert abs(verify_body['slide_track'][-1]['x'] - target_x) < 0.2


async def test_solve_nianhua_captcha_grid_fails_without_verify():
	init_calls = 0
	verify_calls = 0

	def handler(request: httpx.Request) -> httpx.Response:
		nonlocal init_calls, verify_calls
		if request.url.path == '/api/captcha/init':
			init_calls += 1
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {'challenge_id': f'cid-grid-{init_calls}', 'pow': _pow_payload()},
				},
			)
		if request.url.path == '/api/captcha/assess':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'status': 'challenge', 'step': 'grid', 'grid': {'tiles': []}}},
			)
		if request.url.path == '/api/captcha/refresh':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'status': 'challenge', 'step': 'grid', 'grid': {'tiles': []}}},
			)
		if request.url.path == '/api/captcha/verify':
			verify_calls += 1
			return httpx.Response(200, json={'success': True, 'data': {'status': 'passed', 'token': 'bad'}})
		raise AssertionError(f'Unexpected request: {request.url}')

	async with httpx.AsyncClient(
		base_url='https://api.nianhua.cloud',
		transport=httpx.MockTransport(handler),
	) as client:
		with pytest.raises(NianhuaCaptchaUnsupportedError):
			await solve_nianhua_captcha(client, 'checkin', attempts=2, sleep=_noop_sleep)

	assert init_calls == 2
	assert verify_calls == 0
