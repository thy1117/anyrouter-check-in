import base64
import io
import json
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

import checkin
from captcha_ocr.slider import solve_challenge
from utils.config import AccountConfig, AppConfig, load_accounts_config


def test_91token_accounts_keep_their_ids_and_are_removed_from_workflow(monkeypatch):
	for name in list(checkin.os.environ):
		if name in ('ANYROUTER_ACCOUNTS', 'EXTRA_ACCOUNTS', 'CHECKIN_DISABLED_PROVIDERS') or name.startswith(
			'EXTRA_ACCOUNTS_'
		):
			monkeypatch.delenv(name)
	workflow = Path('.github/workflows/checkin.yml').read_text(encoding='utf-8')
	for slot, name, uid in (
		(139, '1117', '1791'),
		(140, '1118', '2098'),
		(141, '1119', '2108'),
		(142, '1120', '2110'),
		(143, '1121', '2113'),
		(144, '1122', '2115'),
		(145, '1123', '2117'),
		(146, '1125', '2120'),
	):
		monkeypatch.setenv(
			f'EXTRA_ACCOUNTS_{slot}',
			json.dumps(
				[{'name': f'91Token-{name}', 'provider': '91token', 'api_user': uid, 'access_token': 'test-pat'}]
			),
		)
		assert f'EXTRA_ACCOUNTS_{slot}:' not in workflow
		assert f'secrets.EXTRA_ACCOUNTS_{slot}' not in workflow
	accounts = load_accounts_config()
	assert [(account.name, account.api_user) for account in accounts] == [
		('91Token-1117', '1791'),
		('91Token-1118', '2098'),
		('91Token-1119', '2108'),
		('91Token-1120', '2110'),
		('91Token-1121', '2113'),
		('91Token-1122', '2115'),
		('91Token-1123', '2117'),
		('91Token-1125', '2120'),
	]
	assert checkin.filter_accounts_by_target(accounts, '91token') == accounts


HTTP_ONLY_ACCOUNT = {
	'name': '91Token-1126',
	'provider': '91token',
	'api_user': '90001',
	'access_token': 'test-http-only-pat',
	'http_only': True,
}
PROFILE_PATH = '/api/user/self'
CHECKIN_PATH = '/api/user/daily-reward'
CHECKIN_STATUS_PATH = f'{CHECKIN_PATH}?month=2026-11'
CAPTCHA_PATH = f'{CHECKIN_PATH}/captcha'
VERIFY_PATH = f'{CAPTCHA_PATH}/verify'
LOGIN_PATH = '/api/user/login'
LOGIN_CAPTCHA_PATH = '/api/captcha/login'
LOGOUT_PATH = '/api/user/auth/logout'
LOGIN_CREDENTIALS = {'username': 'thy1126', 'password': 'test-password-91'}
LOGIN_SECRET = {'91Token-1126': LOGIN_CREDENTIALS}


@pytest.mark.parametrize(('slot', 'suffix'), [(147, '1126'), (148, '1127')])
def test_91token_http_only_account_is_removed_from_workflow(monkeypatch, slot, suffix):
	for name in tuple(checkin.os.environ):
		if name in ('ANYROUTER_ACCOUNTS', 'EXTRA_ACCOUNTS', 'CHECKIN_DISABLED_PROVIDERS') or name.startswith(
			'EXTRA_ACCOUNTS_'
		):
			monkeypatch.delenv(name)
	account = {**HTTP_ONLY_ACCOUNT, 'name': f'91Token-{suffix}'}
	monkeypatch.setenv(f'EXTRA_ACCOUNTS_{slot}', json.dumps([account]))

	workflow = Path('.github/workflows/checkin.yml').read_text(encoding='utf-8')
	assert f'EXTRA_ACCOUNTS_{slot}:' not in workflow
	assert f'secrets.CHECKIN_ACCOUNT_{suffix}' not in workflow
	accounts = load_accounts_config()
	assert accounts is not None
	assert len(accounts) == 1
	assert accounts[0].name == account['name']
	assert accounts[0].provider == '91token'
	assert accounts[0].api_user == HTTP_ONLY_ACCOUNT['api_user']
	assert accounts[0].http_only is True


@pytest.mark.parametrize(('slot', 'suffix', 'uid'), [(159, '1128', '5289'), (160, '1129', '5291')])
def test_91token_inline_login_account_is_removed_from_workflow(monkeypatch, slot, suffix, uid):
	for name in tuple(checkin.os.environ):
		if name in ('ANYROUTER_ACCOUNTS', 'EXTRA_ACCOUNTS', 'CHECKIN_DISABLED_PROVIDERS') or name.startswith(
			'EXTRA_ACCOUNTS_'
		):
			monkeypatch.delenv(name)
	monkeypatch.setenv(
		f'EXTRA_ACCOUNTS_{slot}',
		json.dumps(
			[
				{
					'name': f'91Token-{suffix}',
					'provider': '91token',
					'api_user': uid,
					'username': f'thy{suffix}',
					'password': f'test-password-{suffix}',
				}
			]
		),
	)

	workflow = Path('.github/workflows/checkin.yml').read_text(encoding='utf-8')
	assert f'EXTRA_ACCOUNTS_{slot}:' not in workflow
	assert f'secrets.EXTRA_ACCOUNTS_{slot}' not in workflow
	accounts = load_accounts_config()
	assert accounts is not None
	assert len(accounts) == 1
	assert accounts[0].name == f'91Token-{suffix}'
	assert accounts[0].provider == '91token'
	assert accounts[0].api_user == uid
	assert accounts[0].get_login_identifier() == f'thy{suffix}'
	assert accounts[0].password == f'test-password-{suffix}'


@pytest.mark.parametrize('value', ['true', 'false', 1])
def test_91token_http_only_requires_a_boolean(value):
	with pytest.raises(ValueError, match='http_only'):
		AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'http_only': value}, 0)


@pytest.fixture
def run_91token_http_only(monkeypatch):
	monkeypatch.delenv('CHECKIN_91TOKEN_LOGINS', raising=False)
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', None)
	app_config = AppConfig.load_from_env()
	account = AccountConfig.from_dict(HTTP_ONLY_ACCOUNT, 0)
	assert account.http_only is True

	class FixedDatetime(datetime):
		@classmethod
		def now(cls, tz=None):
			return cls(2026, 10, 31, 16, 15, tzinfo=UTC).astimezone(tz)

	monkeypatch.setattr(checkin, 'datetime', FixedDatetime)
	monkeypatch.setattr('captcha_ocr.slider.solve_challenge', Mock(return_value=128))
	captcha_delay = AsyncMock()
	monkeypatch.setattr(checkin.asyncio, 'sleep', captcha_delay)

	def forbid_browser(*args, **kwargs):
		pytest.fail('91Token unexpectedly initiated browser verification')

	for name in (
		'get_waf_cookies_with_browser',
		'launch_login_context',
		'run_gorouter_check_in_in_page',
		'solve_turnstile_in_page',
		'solve_aliyun_captcha_in_page',
	):
		monkeypatch.setattr(checkin, name, forbid_browser)

	resolve_proxy = Mock(return_value='test-91token-node')
	monkeypatch.setattr(checkin, 'resolve_account_proxy_node', resolve_proxy)
	switched_nodes = []

	from contextlib import contextmanager

	@contextmanager
	def fake_active_proxy(node_name, *, account_name=''):
		if node_name:
			switched_nodes.append(node_name)
		yield

	monkeypatch.setattr(checkin, 'active_proxy_node', fake_active_proxy)

	client = httpx.AsyncClient

	async def run(*expected_requests, use_account_entrypoint=False, http_only=True, logins=None):
		resolve_proxy.reset_mock()
		switched_nodes.clear()
		account.http_only = http_only
		if logins is not None:
			monkeypatch.setenv('CHECKIN_91TOKEN_LOGINS', json.dumps(logins))
		pending = deque(expected_requests)
		requests = []

		def handle(request):
			if not pending:
				pytest.fail(f'Unexpected request: {request.method} {request.url}')
			if request.url.path in (CAPTCHA_PATH, LOGIN_CAPTCHA_PATH):
				captcha_delay.assert_awaited_with(5)
			requests.append(request)
			response = pending.popleft()[2]
			if isinstance(response, Exception):
				raise response
			return response

		def make_client(**kwargs):
			assert kwargs.pop('proxy', None) == 'http://127.0.0.1:7890'
			assert kwargs.get('trust_env') is False
			return client(transport=httpx.MockTransport(handle), **kwargs)

		monkeypatch.setattr(httpx, 'AsyncClient', make_client)
		if use_account_entrypoint:
			result = await checkin.check_in_account(account, 0, app_config)
			resolve_proxy.assert_called_once()
			assert switched_nodes == ['test-91token-node']
		else:
			provider = app_config.providers['91token']
			result = await checkin._run_account_checkin(account, account.get_display_name(0), provider)
			resolve_proxy.assert_not_called()
			assert switched_nodes == []
		assert not pending
		uses_password = logins is not None and account.name in logins
		login_user_id = None
		logged_in = False
		for request, (method, path, response) in zip(requests, expected_requests, strict=True):
			assert request.method == method
			assert str(request.url) == f'https://91token.com{path}'
			if path == '/api/status':
				assert 'Authorization' not in request.headers
				assert 'New-Api-User' not in request.headers
				assert 'X-Captcha-Token' not in request.headers
				assert not request.content
				continue
			if logged_in:
				assert request.headers['Authorization'] == 'Bearer test-dashboard-access'
				assert request.headers['X-Auth-Session'] == 'test-dashboard-sid'
				assert request.headers['Cookie'] == 'dashboard=test-session-cookie'
			elif uses_password:
				assert 'Authorization' not in request.headers
			else:
				assert request.headers['Authorization'] == 'Bearer test-http-only-pat'
			assert request.headers['New-Api-User'] == str(login_user_id or HTTP_ONLY_ACCOUNT['api_user'])
			assert 'X-Turnstile-Token' not in request.headers
			if request.method == 'POST' and request.url.path == CHECKIN_PATH:
				assert request.headers['X-Captcha-Token'] == 'test-slider-token'
			elif request.url.path == LOGIN_PATH:
				required = expected_requests[0][2].json()['data']['login_captcha_required']
				assert request.headers.get('X-Captcha-Token') == ('test-login-captcha-token' if required else None)
				assert json.loads(request.content) == LOGIN_CREDENTIALS
				bundle = response.json().get('data', {})
				if isinstance(bundle, dict) and bundle.get('access_token'):
					logged_in = True
					if isinstance(bundle.get('user'), dict):
						login_user_id = bundle['user'].get('id')
			else:
				assert 'X-Captcha-Token' not in request.headers
			if request.url.path in (CAPTCHA_PATH, VERIFY_PATH, LOGIN_CAPTCHA_PATH, LOGIN_CAPTCHA_PATH + '/verify'):
				assert request.headers['X-Captcha-Request'] == '1'
			if request.url.path in (VERIFY_PATH, LOGIN_CAPTCHA_PATH + '/verify'):
				assert json.loads(request.content) == {'id': 'test-puzzle', 'x': 128}
			if request.url.path == LOGOUT_PATH:
				assert request.headers['Origin'] == 'https://91token.com'
				assert request.headers['Referer'] == 'https://91token.com/'
		assert account.username is None and account.password is None
		assert account.access_token == HTTP_ONLY_ACCOUNT['access_token']
		return result

	return run


def _profile_response(user_id=90001):
	return httpx.Response(200, json={'success': True, 'data': {'id': user_id, 'quota': 500000}})


def _status_response(checked):
	return httpx.Response(200, json={'success': True, 'data': {'stats': {'checked_in_today': checked}}})


def _captcha_response(**overrides):
	return httpx.Response(
		200,
		json={'success': True, 'data': {'id': 'test-puzzle', 'expires_in': 120, **overrides}},
	)


def _verification_response(**overrides):
	return httpx.Response(
		200,
		json={'success': True, 'data': {'token': 'test-slider-token', 'expires_in': 60, **overrides}},
	)


def _login_settings_response(**overrides):
	return httpx.Response(
		200,
		json={
			'success': True,
			'data': {
				'password_login_enabled': True,
				'password_login_encryption_enabled': False,
				'login_captcha_required': True,
				**overrides,
			},
		},
	)


def _login_response(**user_overrides):
	return httpx.Response(
		200,
		headers={'Set-Cookie': 'dashboard=test-session-cookie; Path=/; Secure; HttpOnly'},
		json={
			'success': True,
			'data': {
				'access_token': 'test-dashboard-access',
				'access_expires_at': 9_999_999_999,
				'session': {'sid': 'test-dashboard-sid'},
				'user': {'id': 90001, 'username': 'thy1126', **user_overrides},
			},
		},
	)


def _login_requests(response=None):
	return [
		('GET', '/api/status', _login_settings_response()),
		('POST', LOGIN_CAPTCHA_PATH, _captcha_response()),
		('POST', LOGIN_CAPTCHA_PATH + '/verify', _verification_response(token='test-login-captcha-token')),
		('POST', LOGIN_PATH, response if response is not None else _login_response()),
	]


def _logout_request(response=None):
	return ('POST', LOGOUT_PATH, response if response is not None else httpx.Response(200, json={'success': True}))


@pytest.mark.parametrize('http_only', [False, True])
@pytest.mark.parametrize('use_account_entrypoint', [False, True])
async def test_password_login_preserves_session_and_confirms_reward(
	run_91token_http_only, capsys, http_only, use_account_entrypoint
):
	success, before, after = await run_91token_http_only(
		*_login_requests(),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, _verification_response()),
		('POST', CHECKIN_PATH, httpx.Response(200, json={'success': True})),
		('GET', CHECKIN_STATUS_PATH, _status_response(True)),
		('GET', PROFILE_PATH, _profile_response()),
		_logout_request(),
		logins=LOGIN_SECRET,
		http_only=http_only,
		use_account_entrypoint=use_account_entrypoint,
	)
	assert success is True
	assert before['success'] is True
	assert after['check_in_phase'] == 'confirmed'
	assert after['checked_in_today'] is True
	assert after['check_in_submitted'] is True
	output = capsys.readouterr().out + str(after)
	for secret in ('test-password-91', 'test-dashboard-access', 'test-dashboard-sid', 'test-login-captcha-token'):
		assert secret not in output


async def test_password_login_logs_out_when_already_checked_in(run_91token_http_only):
	success, _, after = await run_91token_http_only(
		*_login_requests(),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(True)),
		_logout_request(),
		logins=LOGIN_SECRET,
	)
	assert success is True
	assert after['check_in_submitted'] is False


async def test_password_login_rate_limited_verification_stops_and_logs_out(run_91token_http_only):
	success, _, after = await run_91token_http_only(
		*_login_requests(),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, httpx.Response(429, headers={'Retry-After': '60'})),
		_logout_request(),
		logins=LOGIN_SECRET,
	)
	assert success is False
	assert 'reward verification' in after['check_in_error'] and '429' in after['check_in_error']
	assert after['check_in_submitted'] is False


@pytest.mark.parametrize('user', [{'id': 90002}, {'username': 'another-user'}])
async def test_password_login_wrong_identity_logs_out_without_checkin(run_91token_http_only, user):
	success, _, after = await run_91token_http_only(
		*_login_requests(_login_response(**user)), _logout_request(), logins=LOGIN_SECRET
	)
	assert success is False
	assert 'identity does not match' in after['check_in_error']
	assert after['check_in_submitted'] is False


@pytest.mark.parametrize('field', ['user', 'access_expires_at'])
async def test_password_login_invalid_bundle_still_logs_out_created_session(run_91token_http_only, field):
	response = _login_response()
	payload = response.json()
	payload['data'][field] = None
	success, _, after = await run_91token_http_only(
		*_login_requests(httpx.Response(200, json=payload, headers=response.headers)),
		_logout_request(),
		logins=LOGIN_SECRET,
	)
	assert success is False
	assert after['check_in_submitted'] is False


@pytest.mark.parametrize(
	'settings',
	[
		{'password_login_enabled': False},
		{'password_login_encryption_enabled': True},
		{'password_login_encryption_enabled': None},
		{'login_captcha_required': 'true'},
	],
)
async def test_password_login_unsupported_settings_never_send_password(run_91token_http_only, settings):
	success, _, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response(**settings)), logins=LOGIN_SECRET
	)
	assert success is False
	assert after['check_in_submitted'] is False


@pytest.mark.parametrize('data', [None, {}, []])
async def test_91token_invalid_public_settings_stop_before_credentials(run_91token_http_only, data):
	response = httpx.Response(200, json={'success': True, 'data': data})
	success, _, after = await run_91token_http_only(('GET', '/api/status', response), logins=LOGIN_SECRET)
	assert not success and not after['check_in_submitted']
	assert '验证配置不可用' in after['check_in_error']


ALIYUN_STATUS = {
	'captcha_provider': 'aliyun',
	'aliyun_captcha_enabled': True,
	'aliyun_captcha_encrypted': True,
	'aliyun_captcha_prefix': '1k7c6s',
	'aliyun_captcha_region': 'cn',
	'aliyun_captcha_scene_id': '15b85ysh',
	'aliyun_captcha_checkin_scene_id': 'c7g6603h',
	'login_captcha_required': True,
	'checkin_captcha_required': True,
}


def _page_json(data, *, success=True):
	return 200, json.dumps({'success': success, 'data': data})


@pytest.fixture
def run_91token_aliyun(monkeypatch):
	monkeypatch.delenv('CHECKIN_91TOKEN_LOGINS', raising=False)
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	monkeypatch.setenv('CHECKIN_91TOKEN_LOGINS', json.dumps(LOGIN_SECRET))
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', None)
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())

	class FixedDatetime(datetime):
		@classmethod
		def now(cls, tz=None):
			return cls(2026, 10, 31, 16, 15, tzinfo=UTC).astimezone(tz)

	monkeypatch.setattr(checkin, 'datetime', FixedDatetime)
	page = type('Page', (), {'goto': AsyncMock()})()
	context = type('Context', (), {'new_page': AsyncMock(return_value=page), 'close': AsyncMock()})()
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	monkeypatch.setattr(
		checkin, 'load_browser_login_settings', lambda *a, **kw: type('S', (), {'wait_timeout_ms': 1000})()
	)
	monkeypatch.setattr(checkin, 'prepare_browser_page', AsyncMock())
	monkeypatch.setattr(checkin, 'wait_for_waf_ready', AsyncMock())
	monkeypatch.setattr(checkin, 'reset_aliyun_captcha_in_page', AsyncMock())
	solve = AsyncMock(side_effect=[('login-aliyun-token', None), ('checkin-aliyun-token', None)])
	monkeypatch.setattr(checkin, 'solve_aliyun_captcha_in_page', solve)

	status_client = httpx.AsyncClient
	status_settings = dict(ALIYUN_STATUS)

	def make_client(**kwargs):
		assert kwargs.pop('proxy', None) == 'http://127.0.0.1:7890'

		def handle(request):
			assert request.method == 'GET' and request.url.path == '/api/status'
			return _login_settings_response(**status_settings)

		return status_client(transport=httpx.MockTransport(handle), **kwargs)

	monkeypatch.setattr(httpx, 'AsyncClient', make_client)
	account = AccountConfig.from_dict(HTTP_ONLY_ACCOUNT, 0)
	provider = AppConfig.load_from_env().providers['91token']
	return account, provider, page, context, solve, status_settings


async def test_91token_aliyun_solves_separate_login_and_checkin_sliders(monkeypatch, run_91token_aliyun, capsys):
	account, provider, _page, context, solve, _status = run_91token_aliyun
	responses = [
		_page_json({'encrypted_scene_id': 'login-scene', 'scene_id': '15b85ysh'}),
		_page_json(
			{
				'access_token': 'test-dashboard-access',
				'access_expires_at': 9_999_999_999,
				'session': {'sid': 'test-dashboard-sid'},
				'user': {'id': 90001, 'username': 'thy1126'},
			}
		),
		_page_json({'id': 90001, 'quota': 500000}),
		_page_json({'stats': {'checked_in_today': False}}),
		_page_json({'encrypted_scene_id': 'checkin-scene', 'scene_id': 'c7g6603h'}),
		(200, json.dumps({'success': True})),
		_page_json({'stats': {'checked_in_today': True}}),
		_page_json({'id': 90001, 'quota': 500000}),
		(200, json.dumps({'success': True})),
	]
	request = AsyncMock(side_effect=responses)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, before, after = await checkin.run_91token_check_in(account, provider)

	assert success is True
	assert before is not None and after is not None
	assert before['success'] is True
	assert after['check_in_phase'] == 'confirmed'
	assert after['checked_in_today'] is True
	assert solve.await_count == 2
	assert solve.await_args_list[0].kwargs['scene_id'] == '15b85ysh'
	assert solve.await_args_list[1].kwargs['scene_id'] == 'c7g6603h'
	posts = [call for call in request.await_args_list if call.kwargs.get('method') == 'POST']
	assert posts[0].args[1] == LOGIN_PATH
	assert posts[0].kwargs['headers']['X-Captcha-Token'] == 'login-aliyun-token'
	assert posts[1].args[1] == CHECKIN_PATH
	assert posts[1].kwargs['headers']['X-Captcha-Token'] == 'checkin-aliyun-token'
	assert 'login-aliyun-token' not in capsys.readouterr().out
	context.close.assert_awaited_once()


async def test_91token_aliyun_skips_checkin_slider_when_already_checked_in(monkeypatch, run_91token_aliyun):
	account, provider, _page, context, solve, _status = run_91token_aliyun
	solve.side_effect = [('login-aliyun-token', None)]
	request = AsyncMock(
		side_effect=[
			_page_json({'encrypted_scene_id': 'login-scene', 'scene_id': '15b85ysh'}),
			_page_json(
				{
					'access_token': 'test-dashboard-access',
					'access_expires_at': 9_999_999_999,
					'session': {'sid': 'test-dashboard-sid'},
					'user': {'id': 90001, 'username': 'thy1126'},
				}
			),
			_page_json({'id': 90001, 'quota': 500000}),
			_page_json({'stats': {'checked_in_today': True}}),
			(200, json.dumps({'success': True})),
		]
	)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is True
	assert after is not None
	assert after['check_in_submitted'] is False
	assert solve.await_count == 1
	assert all(call.args[1] != CHECKIN_PATH or call.kwargs.get('method') != 'POST' for call in request.await_args_list)
	context.close.assert_awaited_once()


async def test_91token_aliyun_failed_slider_never_submits_login_or_checkin(monkeypatch, run_91token_aliyun):
	account, provider, _page, context, solve, _status = run_91token_aliyun
	solve.side_effect = [(None, 'Aliyun captcha failed - refresh required')] * 3
	request = AsyncMock(return_value=_page_json({'encrypted_scene_id': 'login-scene', 'scene_id': '15b85ysh'}))
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is False
	assert after is not None
	assert after['check_in_submitted'] is False
	assert 'Aliyun captcha incomplete' in after['check_in_error']
	assert all(
		call.kwargs.get('method') != 'POST' or call.args[1] == '/api/captcha/aliyun/scene'
		for call in request.await_args_list
	)
	context.close.assert_awaited_once()


@pytest.mark.parametrize('settings', [{'checkin_captcha_required': None}, {'checkin_captcha_required': False}])
async def test_91token_aliyun_never_falls_back_to_legacy_puzzle(monkeypatch, run_91token_aliyun, settings):
	account, provider, _page, context, solve, status_settings = run_91token_aliyun
	status_settings.update({'login_captcha_required': False, **settings})
	monkeypatch.delenv('CHECKIN_91TOKEN_LOGINS', raising=False)
	request = AsyncMock(
		side_effect=[
			_page_json({'id': 90001, 'quota': 500000}),
			_page_json({'stats': {'checked_in_today': False}}),
		]
	)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert after is not None
	assert not success and not after['check_in_submitted']
	assert '签到未提交' in after['check_in_error']
	solve.assert_not_awaited()
	context.close.assert_awaited_once()


TURNSTILE_SITE_KEY = '0x4AAAAAApublic'
TURNSTILE_STATUS = {
	'captcha_provider': 'turnstile',
	'turnstile_check': True,
	'turnstile_site_key': TURNSTILE_SITE_KEY,
	'aliyun_captcha_enabled': False,
	'password_login_enabled': True,
	'password_login_encryption_enabled': False,
	'login_captcha_required': True,
	'checkin_captcha_required': True,
}


def test_91token_captcha_provider_follows_the_site_picker():
	assert checkin._91token_captcha_provider({'captcha_provider': 'Turnstile'}) == 'turnstile'
	assert (
		checkin._91token_captcha_provider(
			{'captcha_provider': 'slider', 'turnstile_check': True, 'turnstile_site_key': 'k'}
		)
		== 'slider'
	)
	assert (
		checkin._91token_captcha_provider(
			{
				'captcha_provider': 'other',
				'aliyun_captcha_enabled': True,
				'turnstile_check': True,
				'turnstile_site_key': 'k',
			}
		)
		== 'aliyun'
	)
	assert checkin._91token_captcha_provider({'turnstile_check': True, 'turnstile_site_key': ' k '}) == 'turnstile'
	assert checkin._91token_captcha_provider({'turnstile_check': True, 'turnstile_site_key': ' '}) == 'slider'
	assert checkin._91token_captcha_provider({}) == 'slider'


@pytest.fixture
def run_91token_turnstile(monkeypatch):
	monkeypatch.delenv('CHECKIN_91TOKEN_LOGINS', raising=False)
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	monkeypatch.setenv('CHECKIN_91TOKEN_LOGINS', json.dumps(LOGIN_SECRET))
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', None)
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())

	class FixedDatetime(datetime):
		@classmethod
		def now(cls, tz=None):
			return cls(2026, 10, 31, 16, 15, tzinfo=UTC).astimezone(tz)

	monkeypatch.setattr(checkin, 'datetime', FixedDatetime)
	page = type('Page', (), {'goto': AsyncMock()})()
	context = type('Context', (), {'new_page': AsyncMock(return_value=page), 'close': AsyncMock()})()
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	monkeypatch.setattr(
		checkin, 'load_browser_login_settings', lambda *a, **kw: type('S', (), {'wait_timeout_ms': 1000})()
	)
	monkeypatch.setattr(checkin, 'prepare_browser_page', AsyncMock())
	monkeypatch.setattr(checkin, 'wait_for_waf_ready', AsyncMock())
	monkeypatch.setattr(checkin, 'reset_turnstile_in_page', AsyncMock())
	monkeypatch.setattr(
		checkin, 'solve_aliyun_captcha_in_page', AsyncMock(side_effect=AssertionError('Aliyun captcha is not active'))
	)
	monkeypatch.setattr(
		'captcha_ocr.slider.solve_challenge', Mock(side_effect=AssertionError('slider puzzle is not active'))
	)
	solve = AsyncMock(side_effect=[('login-turnstile-token', None), ('checkin-turnstile-token', None)])
	monkeypatch.setattr(checkin, 'solve_turnstile_in_page', solve)

	status_client = httpx.AsyncClient
	status_settings = dict(TURNSTILE_STATUS)

	def make_client(**kwargs):
		assert kwargs.pop('proxy', None) == 'http://127.0.0.1:7890'

		def handle(request):
			assert request.method == 'GET' and request.url.path == '/api/status'
			return _login_settings_response(**status_settings)

		return status_client(transport=httpx.MockTransport(handle), **kwargs)

	monkeypatch.setattr(httpx, 'AsyncClient', make_client)
	account = AccountConfig.from_dict(HTTP_ONLY_ACCOUNT, 0)
	provider = AppConfig.load_from_env().providers['91token']
	return account, provider, page, context, solve, status_settings


def _turnstile_login_bundle():
	return _page_json(
		{
			'access_token': 'test-dashboard-access',
			'access_expires_at': 9_999_999_999,
			'session': {'sid': 'test-dashboard-sid'},
			'user': {'id': 90001, 'username': 'thy1126'},
		}
	)


async def test_91token_turnstile_solves_separate_login_and_checkin_tokens(monkeypatch, run_91token_turnstile, capsys):
	account, provider, page, context, solve, _status = run_91token_turnstile
	request = AsyncMock(
		side_effect=[
			_turnstile_login_bundle(),
			_page_json({'id': 90001, 'quota': 500000}),
			_page_json({'stats': {'checked_in_today': False}}),
			(200, json.dumps({'success': True})),
			_page_json({'stats': {'checked_in_today': True}}),
			_page_json({'id': 90001, 'quota': 500000}),
			(200, json.dumps({'success': True})),
		]
	)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, before, after = await checkin.run_91token_check_in(account, provider)

	assert success is True
	assert before is not None and after is not None
	assert after['check_in_phase'] == 'confirmed'
	assert after['check_in_submitted'] is True
	assert solve.await_count == 2
	assert [call.args[1] for call in solve.await_args_list] == [TURNSTILE_SITE_KEY, TURNSTILE_SITE_KEY]
	assert all(call.kwargs.get('action') is None for call in solve.await_args_list)
	posts = [call for call in request.await_args_list if call.kwargs.get('method') == 'POST']
	assert posts[0].args[1] == LOGIN_PATH
	assert posts[0].kwargs['headers']['X-Captcha-Token'] == 'login-turnstile-token'
	assert posts[0].kwargs['json_body'] == LOGIN_CREDENTIALS
	assert 'X-Turnstile-Token' not in posts[0].kwargs['headers']
	assert posts[1].args[1] == CHECKIN_PATH
	assert posts[1].kwargs['headers']['X-Captcha-Token'] == 'checkin-turnstile-token'
	assert posts[1].kwargs.get('json_body') is None
	assert len(posts) == 3
	assert posts[2].args[1] == LOGOUT_PATH
	output = capsys.readouterr().out
	assert 'login-turnstile-token' not in output
	assert 'checkin-turnstile-token' not in output
	page.goto.assert_awaited_once_with('https://91token.com/sign-in', wait_until='domcontentloaded', timeout=1000)
	checkin.reset_turnstile_in_page.assert_awaited()
	context.close.assert_awaited_once()


async def test_91token_turnstile_without_provider_field_still_uses_the_site_key(monkeypatch, run_91token_turnstile):
	account, provider, _page, _context, solve, status_settings = run_91token_turnstile
	status_settings.pop('captcha_provider')
	request = AsyncMock(
		side_effect=[
			_turnstile_login_bundle(),
			_page_json({'id': 90001, 'quota': 500000}),
			_page_json({'stats': {'checked_in_today': True}}),
			(200, json.dumps({'success': True})),
		]
	)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is True
	assert after['check_in_submitted'] is False
	assert solve.await_count == 1
	assert solve.await_args_list[0].args[1] == TURNSTILE_SITE_KEY
	assert all(call.args[1] != CHECKIN_PATH or call.kwargs.get('method') != 'POST' for call in request.await_args_list)


async def test_91token_turnstile_skips_checkin_when_already_checked_in(monkeypatch, run_91token_turnstile):
	account, provider, _page, context, solve, _status = run_91token_turnstile
	solve.side_effect = [('login-turnstile-token', None)]
	request = AsyncMock(
		side_effect=[
			_turnstile_login_bundle(),
			_page_json({'id': 90001, 'quota': 500000}),
			_page_json({'stats': {'checked_in_today': True}}),
			(200, json.dumps({'success': True})),
		]
	)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is True
	assert after['check_in_submitted'] is False
	assert solve.await_count == 1
	assert all(call.args[1] != CHECKIN_PATH or call.kwargs.get('method') != 'POST' for call in request.await_args_list)
	context.close.assert_awaited_once()


async def test_91token_turnstile_failure_never_submits_login_or_checkin(monkeypatch, run_91token_turnstile):
	account, provider, page, context, solve, _status = run_91token_turnstile
	solve.side_effect = [(None, 'Turnstile challenge stalled after click')] * 3
	request = AsyncMock()
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is False
	assert after['check_in_submitted'] is False
	assert 'Turnstile incomplete' in after['check_in_error']
	assert solve.await_count == 3
	assert all(call.kwargs == {} for call in solve.await_args_list)
	request.assert_not_awaited()
	context.close.assert_awaited_once()
	assert [call.args[0] for call in page.goto.await_args_list] == [checkin._91TOKEN_SIGN_IN_URL] * 3


async def test_91token_turnstile_rejection_is_not_retried(monkeypatch, run_91token_turnstile):
	account, provider, page, context, solve, _status = run_91token_turnstile
	solve.side_effect = [(None, 'Turnstile failed - 600010')]
	request = AsyncMock()
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is False
	assert after['check_in_submitted'] is False
	assert '600010' in after['check_in_error']
	assert solve.await_count == 1
	request.assert_not_awaited()
	context.close.assert_awaited_once()
	page.goto.assert_awaited_once()


async def test_91token_turnstile_600_rotates_exit_and_quarantines_it(monkeypatch, run_91token_turnstile, tmp_path):
	from utils.proxy import ProxyNodeAllocator

	account, provider, page, _context, solve, _status = run_91token_turnstile
	solve.side_effect = [(None, 'Turnstile failed - 600010')] * 3
	request = AsyncMock()
	monkeypatch.setattr(checkin, 'request_in_page', request)
	allocator = ProxyNodeAllocator(['node-a', 'node-b'], state_file=tmp_path / 'state.json')
	assert allocator.assign('91token', account.name) == 'node-a'
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', allocator)
	switched = []
	monkeypatch.setattr(checkin, 'get_current_mihomo_node', lambda: 'node-a')
	monkeypatch.setattr(checkin, 'switch_mihomo_node', lambda name: switched.append(name) or True)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is False
	assert after['check_in_submitted'] is False
	assert '600010' in after['check_in_error']
	assert solve.await_count == 1
	request.assert_not_awaited()
	assert switched == []
	page.goto.assert_awaited_once()
	state = json.loads((tmp_path / 'state.json').read_text(encoding='utf-8'))['91token']
	assert account.name not in state
	assert state['__cooldown__:node-a']['node'] == 'node-a'
	assert '__cooldown__:node-b' not in state


def test_91token_rotates_rejected_exit_to_the_next_node(monkeypatch, tmp_path):
	from utils.proxy import ProxyNodeAllocator

	allocator = ProxyNodeAllocator(['node-a', 'node-b'], state_file=tmp_path / 'state.json')
	assert allocator.assign('91token', 'acct') == 'node-a'
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', allocator)
	monkeypatch.setattr(checkin, 'get_current_mihomo_node', lambda: 'node-a')
	switched = []
	monkeypatch.setattr(checkin, 'switch_mihomo_node', lambda name: switched.append(name) or True)

	checkin._rotate_91token_rejected_exit(AccountConfig(cookies=None, provider='91token', name='acct'))

	assert switched == ['node-b']
	state = json.loads((tmp_path / 'state.json').read_text(encoding='utf-8'))['91token']
	assert state['acct']['node'] == 'node-b'
	assert state['__cooldown__:node-a']['node'] == 'node-a'


def test_91token_rotation_does_nothing_without_an_allocator(monkeypatch):
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', None)
	monkeypatch.setattr(checkin, 'get_current_mihomo_node', Mock(side_effect=AssertionError('no query')))
	monkeypatch.setattr(checkin, 'switch_mihomo_node', Mock(side_effect=AssertionError('no switch')))

	checkin._rotate_91token_rejected_exit(AccountConfig(cookies=None, provider='91token', name='acct'))


def test_91token_rotation_continues_when_the_switch_fails(monkeypatch, tmp_path):
	from utils.proxy import ProxyNodeAllocator

	allocator = ProxyNodeAllocator(['node-a', 'node-b'], state_file=tmp_path / 'state.json')
	allocator.assign('91token', 'acct')
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', allocator)
	monkeypatch.setattr(checkin, 'get_current_mihomo_node', lambda: 'node-a')
	monkeypatch.setattr(checkin, 'switch_mihomo_node', lambda _name: False)

	checkin._rotate_91token_rejected_exit(AccountConfig(cookies=None, provider='91token', name='acct'))

	state = json.loads((tmp_path / 'state.json').read_text(encoding='utf-8'))['91token']
	assert state['acct']['node'] == 'node-b'
	assert state['__cooldown__:node-a']['node'] == 'node-a'


@pytest.mark.parametrize(
	'error',
	[
		'91Token Turnstile incomplete (Turnstile failed - 600010); no check-in submitted',
		'91Token Turnstile incomplete (Turnstile failed - 300030); no check-in submitted',
		'91Token Turnstile incomplete (Turnstile render failed - Page.evaluate: Error: api.js failed)',
	],
)
def test_91token_quarantines_a_rejected_turnstile_exit(monkeypatch, tmp_path, error):
	from utils.proxy import ProxyNodeAllocator

	allocator = ProxyNodeAllocator(['node-a', 'node-b'], state_file=tmp_path / 'state.json')
	allocator.assign('91token', '91Token-1117')
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', allocator)

	checkin._finalize_91token_proxy_allocation(
		AccountConfig(cookies=None, provider='91token', name='91Token-1117'),
		(False, None, {'check_in_submitted': False, 'check_in_error': error}),
	)

	state = json.loads((tmp_path / 'state.json').read_text(encoding='utf-8'))['91token']
	assert '91Token-1117' not in state
	assert state['__cooldown__:node-a']['node'] == 'node-a'


def test_91token_reserves_a_stalled_turnstile_exit(monkeypatch, tmp_path):
	from utils.proxy import ProxyNodeAllocator

	allocator = ProxyNodeAllocator(['node-a', 'node-b'], state_file=tmp_path / 'state.json')
	allocator.assign('91token', '91Token-1117')
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', allocator)

	checkin._finalize_91token_proxy_allocation(
		AccountConfig(cookies=None, provider='91token', name='91Token-1117'),
		(
			False,
			None,
			{
				'check_in_submitted': False,
				'check_in_error': (
					'91Token Turnstile incomplete (Turnstile challenge stalled after click); no check-in submitted'
				),
			},
		),
	)

	state = json.loads((tmp_path / 'state.json').read_text(encoding='utf-8'))['91token']
	assert '91Token-1117' not in state
	assert state['__cooldown__:node-a']['node'] == 'node-a'


async def test_91token_turnstile_missing_site_key_does_not_launch_or_submit(monkeypatch, run_91token_turnstile):
	account, provider, _page, context, solve, status_settings = run_91token_turnstile
	status_settings['turnstile_site_key'] = '  '
	request = AsyncMock()
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is False
	assert after['check_in_submitted'] is False
	assert 'Turnstile settings are invalid' in after['check_in_error']
	solve.assert_not_awaited()
	request.assert_not_awaited()
	checkin.launch_login_context.assert_not_awaited()
	context.close.assert_not_awaited()


async def test_91token_rejected_turnstile_submission_is_not_replayed(monkeypatch, run_91token_turnstile):
	account, provider, _page, _context, solve, _status = run_91token_turnstile
	request = AsyncMock(
		side_effect=[
			_turnstile_login_bundle(),
			_page_json({'id': 90001, 'quota': 500000}),
			_page_json({'stats': {'checked_in_today': False}}),
			(200, json.dumps({'success': False, 'message': 'Turnstile token is empty'})),
			(200, json.dumps({'success': True})),
		]
	)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin.run_91token_check_in(account, provider)

	assert success is False
	assert after['check_in_submitted'] is True
	assert after['check_in_phase'] == 'submission_rejected'
	assert solve.await_count == 2
	reward_posts = [
		call for call in request.await_args_list if call.kwargs.get('method') == 'POST' and call.args[1] == CHECKIN_PATH
	]
	assert len(reward_posts) == 1


@pytest.mark.parametrize('data', [None, {'two_factor_required': True}])
async def test_password_login_rejection_is_not_retried_or_leaked(run_91token_http_only, capsys, data):
	success, _, after = await run_91token_http_only(
		*_login_requests(httpx.Response(200, json={'success': False, 'data': data, 'message': 'test-password-91'})),
		logins=LOGIN_SECRET,
	)
	assert success is False
	assert after['check_in_submitted'] is False
	assert 'test-password-91' not in capsys.readouterr().out + str(after)


@pytest.mark.parametrize(
	('status', 'code', 'reason'),
	[(409, 'AUTH_SESSION_LIMIT', '退出其他会话'), (429, 'AUTH_SESSION_ISSUANCE_LIMIT', '稍后再登录')],
)
async def test_91token_reports_the_site_login_limit(run_91token_http_only, status, code, reason):
	response = httpx.Response(status, json={'success': False, 'code': code, 'message': 'private-response'})
	success, _, after = await run_91token_http_only(*_login_requests(response), logins=LOGIN_SECRET)
	assert not success and not after['check_in_submitted']
	assert reason in after['check_in_error']
	assert 'private-response' not in after['check_in_error']


@pytest.mark.parametrize('logout_response', [httpx.Response(500), httpx.ReadTimeout('test-dashboard-sid')])
async def test_logout_failure_does_not_undo_confirmed_status(run_91token_http_only, capsys, logout_response):
	success, _, _ = await run_91token_http_only(
		*_login_requests(),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(True)),
		_logout_request(logout_response),
		logins=LOGIN_SECRET,
	)
	assert success is True
	output = capsys.readouterr().out
	assert 'logout was not confirmed' in output
	assert 'test-dashboard-sid' not in output


async def test_password_login_status_failure_logs_out_and_redacts_credentials(run_91token_http_only, capsys):
	secrets = ['test-password-91', 'test-dashboard-access', 'test-dashboard-sid', HTTP_ONLY_ACCOUNT['access_token']]
	success, _, after = await run_91token_http_only(
		*_login_requests(),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, httpx.Response(403, json={'message': ' '.join(secrets)})),
		_logout_request(),
		logins=LOGIN_SECRET,
	)
	assert success is False
	assert after['check_in_submitted'] is False
	for secret in secrets:
		assert secret not in capsys.readouterr().out + str(after)


@pytest.mark.parametrize('confirmed', [True, False])
async def test_password_login_uncertain_reward_is_never_replayed(run_91token_http_only, confirmed):
	requests = [
		*_login_requests(),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, _verification_response()),
		('POST', CHECKIN_PATH, httpx.ReadTimeout('private request')),
		('GET', CHECKIN_STATUS_PATH, _status_response(confirmed)),
	]
	if confirmed:
		requests.append(('GET', PROFILE_PATH, _profile_response()))
	success, _, after = await run_91token_http_only(*requests, _logout_request(), logins=LOGIN_SECRET)
	assert success is confirmed
	assert after['check_in_submitted'] is True


async def test_login_secret_matches_complete_account_name_only(run_91token_http_only):
	success, _, _ = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(True)),
		logins={'91Token-112': LOGIN_CREDENTIALS},
	)
	assert success is True


@pytest.mark.parametrize('raw', ['{invalid', '[]', '{"91Token-1126":null}', '{"91Token-1126":{"password":"secret"}}'])
async def test_invalid_login_secret_stops_without_requests(monkeypatch, run_91token_http_only, raw):
	monkeypatch.setenv('CHECKIN_91TOKEN_LOGINS', raw)
	success, _, after = await run_91token_http_only()
	assert success is False
	assert after['check_in_submitted'] is False
	assert raw not in after['check_in_error']


def test_password_login_secret_is_removed_from_workflow():
	workflow = Path('.github/workflows/checkin.yml').read_text(encoding='utf-8')
	assert 'CHECKIN_91TOKEN_LOGINS:' not in workflow
	assert 'secrets.CHECKIN_91TOKEN_LOGINS' not in workflow


@pytest.mark.parametrize('user_id', [None, 90002], ids=['missing', 'different'])
async def test_91token_http_only_requires_matching_profile_id(run_91token_http_only, user_id):
	success, _before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response(user_id)),
	)

	assert success is False
	assert after['check_in_error']
	assert after['check_in_submitted'] is False


async def test_91token_http_only_does_not_submit_when_status_is_forbidden(run_91token_http_only):
	success, before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, httpx.Response(403, text='<html>Forbidden</html>')),
		use_account_entrypoint=True,
	)

	assert success is False
	assert before['success'] is True
	assert after['check_in_error']
	assert after['check_in_submitted'] is False


async def test_91token_forbidden_status_reports_reason_without_access_token(run_91token_http_only):
	success, _before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		(
			'GET',
			CHECKIN_STATUS_PATH,
			httpx.Response(
				403, json={'success': False, 'message': 'Access denied\n' + HTTP_ONLY_ACCOUNT['access_token']}
			),
		),
	)

	assert success is False
	assert after['check_in_error'].endswith(': Access denied [REDACTED]')
	assert HTTP_ONLY_ACCOUNT['access_token'] not in after['check_in_error']
	assert after['check_in_submitted'] is False


async def test_91token_http_only_skips_an_already_checked_in_account(run_91token_http_only):
	success, before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(True)),
	)

	assert success is True
	assert before['success'] is True
	assert after['checked_in_today'] is True


@pytest.mark.parametrize('http_only', [False, True])
@pytest.mark.parametrize('use_account_entrypoint', [False, True])
async def test_91token_verifies_slider_submits_once_and_confirms_status(
	run_91token_http_only, http_only, use_account_entrypoint
):
	success, before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, _verification_response()),
		('POST', CHECKIN_PATH, httpx.Response(200, json={'success': True})),
		('GET', CHECKIN_STATUS_PATH, _status_response(True)),
		('GET', PROFILE_PATH, _profile_response()),
		http_only=http_only,
		use_account_entrypoint=use_account_entrypoint,
	)

	assert success is True
	assert before['success'] is True
	assert after['checked_in_today'] is True
	assert after['check_in_phase'] == 'confirmed'


@pytest.mark.parametrize('failure', ['turnstile', 'verification_page', 'redirect', 'unknown_reason'])
async def test_91token_http_only_stops_after_a_rejected_submission(run_91token_http_only, failure):
	if failure == 'turnstile':
		response = httpx.Response(200, json={'success': False, 'message': 'Turnstile token is empty'})
	elif failure == 'verification_page':
		response = httpx.Response(403, text='<html>Website verification required</html>')
	elif failure == 'redirect':
		response = httpx.Response(307, headers={'Location': '/profile'})
	else:
		response = httpx.Response(200, json={'success': False, 'message': 'private-response'})

	success, before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, _verification_response()),
		('POST', CHECKIN_PATH, response),
	)

	assert success is False
	assert before['success'] is True
	assert after['check_in_error']
	assert 'private-response' not in after['check_in_error']
	assert after['check_in_submitted'] is True
	assert after['check_in_phase'] == 'submission_rejected'


@pytest.mark.parametrize(
	('message', 'checked_today', 'reason'),
	[
		('Already checked in today', True, ''),
		('今日已签到', False, '今日已签到'),
		('This IP address has already checked in today', False, '该 IP 今天已经签到过了'),
	],
)
async def test_91token_distinguishes_account_and_ip_checkins(run_91token_http_only, message, checked_today, reason):
	response = httpx.Response(200, json={'success': False, 'message': message})
	requests = [
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, _verification_response()),
		('POST', CHECKIN_PATH, response),
	]
	if message != 'This IP address has already checked in today':
		requests.append(('GET', CHECKIN_STATUS_PATH, _status_response(checked_today)))
	if checked_today:
		requests.append(('GET', PROFILE_PATH, _profile_response()))
	success, _, after = await run_91token_http_only(*requests, use_account_entrypoint=True)
	assert success is checked_today
	if success:
		assert after['checked_in_today'] is True
	else:
		assert reason in after['check_in_error']


def test_91token_allowlist_tries_named_nodes_in_given_order(monkeypatch, tmp_path):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	monkeypatch.setenv('PROXY_ASSIGNMENTS_FILE', str(tmp_path / 'state.json'))
	monkeypatch.setenv('CHECKIN_91TOKEN_PROXY_NODES', '家宽,google-us')
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', None)
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda: ['google-us', '家宽', 'Fast-B1-1'])
	monkeypatch.setattr(
		checkin,
		'probe_proxy_ip',
		lambda node, domain: {'家宽': '203.0.113.10', 'google-us': '203.0.113.11'}[node],
	)
	provider = AppConfig.load_from_env().providers['91token']
	first = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1117'}, 0)

	assert checkin.resolve_account_proxy_node(first, provider, 0) == '家宽'


def test_91token_shares_one_named_residential_exit(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	monkeypatch.setenv('CHECKIN_91TOKEN_PROXY_NODES', '家宽')
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda: ['Fast-B1-1', '家宽'])
	provider = AppConfig.load_from_env().providers['91token']
	first = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1117'}, 0)
	second = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1118'}, 1)

	assert checkin.resolve_account_proxy_node(first, provider, 0) == '家宽'
	assert checkin.resolve_account_proxy_node(second, provider, 1) == '家宽'


def test_91token_named_residential_exit_must_be_in_the_pool(monkeypatch):
	from utils.proxy import ProxyNodeSwitchError

	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	monkeypatch.setenv('CHECKIN_91TOKEN_PROXY_NODES', '家宽')
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda: ['Fast-B1-1'])
	provider = AppConfig.load_from_env().providers['91token']
	account = AccountConfig.from_dict(HTTP_ONLY_ACCOUNT, 0)

	with pytest.raises(ProxyNodeSwitchError, match='residential proxy'):
		checkin.resolve_account_proxy_node(account, provider, 0)


def test_91token_uses_current_slider_endpoints(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	provider = AppConfig.load_from_env().providers['91token']
	assert provider.domain == 'https://91token.com'
	assert provider.login_path == '/profile'
	assert provider.sign_in_path == provider.check_in_status_path == CHECKIN_PATH
	assert provider.captcha_path == CAPTCHA_PATH
	assert provider.checkin_turnstile is False
	assert provider.turnstile_header == ''
	assert provider.use_proxy is True


async def test_91token_requires_verified_proxy_and_fails_closed_without_proxy(monkeypatch):
	from utils.proxy import ProxyNodeSwitchError

	monkeypatch.delenv('CHECKIN_91TOKEN_LOGINS', raising=False)
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.delenv('CHECKIN_PROXY_URL', raising=False)
	app_config = AppConfig.load_from_env()
	provider = app_config.providers['91token']
	account = AccountConfig.from_dict(HTTP_ONLY_ACCOUNT, 0)
	client_calls = Mock(side_effect=AssertionError('must not make HTTP requests without proxy'))
	monkeypatch.setattr(httpx, 'AsyncClient', client_calls)

	with pytest.raises(ProxyNodeSwitchError):
		checkin.resolve_account_proxy_node(account, provider, 0)
	success, _, after = await checkin.run_91token_check_in(account, provider)
	assert success is False
	assert 'proxy' in after['check_in_error']
	client_calls.assert_not_called()

	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda: [])
	with pytest.raises(ProxyNodeSwitchError):
		checkin.resolve_account_proxy_node(account, provider, 0)
	success, _, after = await checkin.check_in_account(account, 0, app_config)
	assert success is False
	assert after['check_in_error']
	client_calls.assert_not_called()


def _setup_proxied_91token(monkeypatch, tmp_path, ips, pending_requests, *, logins=None):
	from contextlib import contextmanager

	from utils.proxy import ProxyNodeAllocator

	if logins is None:
		monkeypatch.delenv('CHECKIN_91TOKEN_LOGINS', raising=False)
	else:
		monkeypatch.setenv('CHECKIN_91TOKEN_LOGINS', json.dumps(logins))
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.setenv('CHECKIN_PROXY_URL', 'http://127.0.0.1:7890')
	nodes = list(ips)
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda: nodes)
	allocator = ProxyNodeAllocator(nodes, state_file=tmp_path / 'state.json')
	monkeypatch.setattr(checkin, '_PROXY_ALLOCATOR', allocator)
	monkeypatch.setattr(checkin, 'probe_proxy_ip', lambda node, domain: ips[node])

	@contextmanager
	def fake_active(node_name, *, account_name=''):
		yield

	monkeypatch.setattr(checkin, 'active_proxy_node', fake_active)
	monkeypatch.setattr('captcha_ocr.slider.solve_challenge', Mock(return_value=128))
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())

	real_async_client = httpx.AsyncClient

	def factory(**kwargs):
		assert kwargs.pop('proxy', None) == 'http://127.0.0.1:7890'
		return real_async_client(transport=httpx.MockTransport(lambda req: pending_requests.popleft()[2]), **kwargs)

	monkeypatch.setattr(httpx, 'AsyncClient', factory)
	return AppConfig.load_from_env()


@pytest.mark.parametrize('scenario', ['already_checked', 'login_409'])
async def test_91token_releases_unused_proxy_allocation_when_no_checkin_submitted(monkeypatch, tmp_path, scenario):
	if scenario == 'already_checked':
		pending = deque(
			[
				*_login_requests(_login_response(id=2113)),
				('GET', PROFILE_PATH, _profile_response(2113)),
				('GET', CHECKIN_STATUS_PATH, _status_response(True)),
				_logout_request(),
			]
		)
	else:
		pending = deque(_login_requests(httpx.Response(409, json={'success': False, 'code': 'AUTH_SESSION_LIMIT'})))

	app_config = _setup_proxied_91token(
		monkeypatch,
		tmp_path,
		{'node-a': '8.8.8.8'},
		pending,
		logins={'91Token-1121': LOGIN_CREDENTIALS, '91Token-1122': LOGIN_CREDENTIALS},
	)
	account1 = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1121', 'api_user': '2113'}, 0)
	success, _, after = await checkin.check_in_account(account1, 0, app_config)
	assert success is (scenario == 'already_checked')
	assert after['check_in_submitted'] is False
	assert not pending
	assert json.loads((tmp_path / 'state.json').read_text())['91token'] == {}

	# Next account can reuse the released node/IP because no check-in was submitted.
	account2 = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1122', 'api_user': '2115'}, 1)
	assert checkin.resolve_account_proxy_node(account2, app_config.providers['91token'], 1) == 'node-a'


async def test_91token_quarantines_node_and_ip_when_ip_already_checked_in(monkeypatch, tmp_path):
	pending = deque(
		[
			('GET', '/api/status', _login_settings_response()),
			('GET', PROFILE_PATH, _profile_response(2113)),
			('GET', CHECKIN_STATUS_PATH, _status_response(False)),
			('POST', CAPTCHA_PATH, _captcha_response()),
			('POST', VERIFY_PATH, _verification_response()),
			(
				'POST',
				CHECKIN_PATH,
				httpx.Response(200, json={'success': False, 'message': 'This IP address has already checked in today'}),
			),
		]
	)
	app_config = _setup_proxied_91token(
		monkeypatch, tmp_path, {'node-a': '8.8.8.8', 'node-b': '8.8.8.8', 'node-c': '1.1.1.1'}, pending
	)
	account1 = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1121', 'api_user': '2113'}, 0)
	success, _, after = await checkin.check_in_account(account1, 0, app_config)
	assert success is False
	assert '该 IP 今天已经签到过了' in after['check_in_error']
	state = json.loads((tmp_path / 'state.json').read_text())['91token']
	assert '91Token-1121' not in state
	assert state['__cooldown__:node-a']['ip'] == '8.8.8.8'

	# Both node-a and node-b (sharing 8.8.8.8) are skipped; node-c (1.1.1.1) is assigned.
	account2 = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1122', 'api_user': '2115'}, 1)
	assert checkin.resolve_account_proxy_node(account2, app_config.providers['91token'], 1) == 'node-c'


async def test_91token_keeps_proxy_allocation_locked_after_confirmed_checkin(monkeypatch, tmp_path):
	pending = deque(
		[
			('GET', '/api/status', _login_settings_response()),
			('GET', PROFILE_PATH, _profile_response(2113)),
			('GET', CHECKIN_STATUS_PATH, _status_response(False)),
			('POST', CAPTCHA_PATH, _captcha_response()),
			('POST', VERIFY_PATH, _verification_response()),
			('POST', CHECKIN_PATH, httpx.Response(200, json={'success': True})),
			('GET', CHECKIN_STATUS_PATH, _status_response(True)),
			('GET', PROFILE_PATH, _profile_response(2113)),
		]
	)
	app_config = _setup_proxied_91token(
		monkeypatch, tmp_path, {'node-a': '8.8.8.8', 'node-b': '8.8.8.8', 'node-c': '1.1.1.1'}, pending
	)
	account1 = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1121', 'api_user': '2113'}, 0)
	success, _, after = await checkin.check_in_account(account1, 0, app_config)
	assert success is True
	assert after['check_in_submitted'] is True

	account2 = AccountConfig.from_dict({**HTTP_ONLY_ACCOUNT, 'name': '91Token-1122', 'api_user': '2115'}, 1)
	assert checkin.resolve_account_proxy_node(account2, app_config.providers['91token'], 1) == 'node-c'


@pytest.mark.parametrize('stage', ['issue', 'verify', 'token'])
async def test_91token_failed_slider_never_submits_checkin(run_91token_http_only, stage):
	requests = [
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, httpx.Response(403) if stage == 'issue' else _captcha_response()),
	]
	if stage != 'issue':
		requests.append(
			('POST', VERIFY_PATH, httpx.Response(403) if stage == 'verify' else _verification_response(token=''))
		)
	success, _before, after = await run_91token_http_only(*requests)
	assert success is False
	assert after['check_in_phase'] == 'not_submitted'
	assert after['check_in_submitted'] is False


async def test_91token_ambiguous_slider_never_verifies(monkeypatch, run_91token_http_only):
	monkeypatch.setattr('captcha_ocr.slider.solve_challenge', Mock(side_effect=ValueError('ambiguous')))
	success, _before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
	)
	assert success is False
	assert 'ambiguous' in after['check_in_error']
	assert after['check_in_submitted'] is False


@pytest.mark.parametrize('expired_stage', ['challenge', 'token'])
async def test_91token_never_submits_expired_challenge_or_token(monkeypatch, run_91token_http_only, expired_stage):
	clock = [0, 121] if expired_stage == 'challenge' else [0, 0, 0, 61]
	monkeypatch.setattr(checkin, 'time', SimpleNamespace(monotonic=Mock(side_effect=clock)))
	requests = [
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
	]
	if expired_stage == 'token':
		requests.append(('POST', VERIFY_PATH, _verification_response()))
	success, _before, after = await run_91token_http_only(*requests)
	assert success is False
	assert 'expired' in after['check_in_error']
	assert after['check_in_submitted'] is False


@pytest.mark.parametrize('submission', [httpx.Response(502), httpx.ReadTimeout('private-request'), httpx.Response(200)])
async def test_91token_uncertain_submission_is_confirmed_without_replay(run_91token_http_only, submission, capsys):
	success, _before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, _verification_response()),
		('POST', CHECKIN_PATH, submission),
		('GET', CHECKIN_STATUS_PATH, _status_response(True)),
		('GET', PROFILE_PATH, _profile_response()),
	)
	assert success is True
	assert after['check_in_phase'] == 'confirmed'
	assert after['check_in_submitted'] is True
	assert 'test-slider-token' not in capsys.readouterr().out


async def test_91token_reward_response_alone_does_not_confirm_checkin(run_91token_http_only):
	success, _before, after = await run_91token_http_only(
		('GET', '/api/status', _login_settings_response()),
		('GET', PROFILE_PATH, _profile_response()),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
		('POST', CAPTCHA_PATH, _captcha_response()),
		('POST', VERIFY_PATH, _verification_response()),
		('POST', CHECKIN_PATH, httpx.Response(200, json={'success': True})),
		('GET', CHECKIN_STATUS_PATH, _status_response(False)),
	)
	assert success is False
	assert after['check_in_phase'] == 'submitted_unconfirmed'
	assert after['check_in_submitted'] is True


def _data_url(image, image_format):
	output = io.BytesIO()
	image.save(output, image_format)
	return f'data:image/{image_format.lower()};base64,' + base64.b64encode(output.getvalue()).decode()


def _slider_challenge(*, duplicate=False, highlighted=False):
	rng = np.random.default_rng(91)
	background = Image.fromarray(rng.integers(0, 256, (40, 80, 3), dtype=np.uint8)).resize((320, 160))
	if highlighted:
		yy, xx = np.mgrid[:160, :320]
		background = Image.fromarray(np.stack((60 + xx * 0.1, 80 + yy * 0.15, 160 + xx * 0.1), axis=2).astype('uint8'))
		ImageDraw.Draw(background).polygon([(0, 5), (190, 0), (220, 160)], fill=(65, 80, 165))
	x, y, size = 192, 56, 52
	mask = Image.new('L', (size, size))
	draw = ImageDraw.Draw(mask)
	draw.rectangle((8, 8, 44, 44), fill=255)
	draw.ellipse((18, 0, 34, 16), fill=255)
	piece = background.crop((x, y, x + size, y + size)).convert('RGBA')
	shade = Image.fromarray((np.asarray(piece)[:, :, :3] * 0.45).astype(np.uint8))
	if highlighted:
		border = Image.fromarray(
			(np.asarray(mask, dtype=int) - np.asarray(mask.filter(ImageFilter.MinFilter(7)), dtype=int)).astype('uint8')
		).filter(ImageFilter.GaussianBlur(2))
		piece.paste((225, 225, 255, 255), (0, 0, size, size), border)
		piece.putalpha(mask.filter(ImageFilter.GaussianBlur(0.5)))
	else:
		piece.putalpha(mask)
	for offset in (64, x) if duplicate else (x,):
		background.paste(shade, (offset, y), mask)
	return {
		'width': 320,
		'height': 160,
		'piece_size': size,
		'y': y,
		'background': _data_url(background, 'JPEG'),
		'piece': _data_url(piece, 'PNG'),
	}


def test_slider_matches_a_shaded_jpeg_puzzle():
	assert solve_challenge(_slider_challenge()) == 192


def test_slider_matches_a_highlighted_low_texture_piece():
	assert solve_challenge(_slider_challenge(highlighted=True)) == 192


@pytest.mark.parametrize('highlighted', [False, True])
def test_slider_rejects_ambiguous_positions(highlighted):
	with pytest.raises(ValueError, match='ambiguous'):
		solve_challenge(_slider_challenge(duplicate=True, highlighted=highlighted))


@pytest.mark.parametrize(
	'override',
	[{'y': -1}, {'height': 4096}, {'piece_size': True}, {'background': 'invalid'}, {'width': 321}],
)
def test_slider_rejects_invalid_geometry_or_image_data(override):
	with pytest.raises(ValueError):
		solve_challenge({**_slider_challenge(), **override})
