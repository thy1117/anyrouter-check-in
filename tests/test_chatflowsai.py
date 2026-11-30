import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock, call

import httpx
import pytest

import checkin_october
from checkin import run_bearer_check_in
from utils.config import AccountConfig, AppConfig, _account_env_names, load_accounts_config

ACCESS = 'fixture-access'
REFRESH = 'fixture-refresh'
ROTATED_ACCESS = 'rotated-access'
ROTATED_REFRESH = 'rotated-refresh'
PERIOD = '2026-11-30'
CHECKED_AT = '2026-11-30T05:00:00Z'


@pytest.fixture
def provider(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	return AppConfig.load_from_env().providers['chatflowsai']


def account():
	return AccountConfig(
		cookies=None, name='ChatflowsAI', provider='chatflowsai', access_token=ACCESS, refresh_token=REFRESH
	)


def status(can_checkin, *, period=PERIOD):
	return {'can_checkin': can_checkin, 'period_key': period, 'checked_in_at': None if can_checkin else CHECKED_AT}


def install_client(monkeypatch, handler):
	client = httpx.Client
	monkeypatch.setattr(
		'checkin.httpx.Client', lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)
	)


@pytest.mark.parametrize(
	('initial', 'status_code', 'business_code', 'submit_code', 'confirm', 'success', 'posts'),
	[
		(status(False), 200, 0, 200, status(False), True, 0),
		(status(True), 200, 0, 200, status(False), True, 1),
		(status(True) | {'checked_in': True, 'eligible': False}, 200, 0, 200, status(False), True, 1),
		(status(True), 200, 0, 200, status(True), False, 1),
		(status(True), 200, 0, 409, status(False), True, 1),
		(status(True), 200, 0, 409, status(True), False, 1),
		(status(True), 200, 0, 503, status(False), True, 1),
		(status(True), 200, 0, None, status(False), True, 1),
		(status(True), 200, 0, None, status(True), False, 1),
		(status(True), 200, 0, 200, status(False, period='2026-12-01'), False, 1),
		(status(True), 503, 0, 200, status(False), False, 0),
		(status(True), 200, 1, 200, status(False), False, 0),
		({'can_checkin': 'false', 'period_key': PERIOD}, 200, 0, 200, status(False), False, 0),
		({'period_key': PERIOD}, 200, 0, 200, status(False), False, 0),
		(status(True, period=''), 200, 0, 200, status(False), False, 0),
		({'can_checkin': False, 'period_key': PERIOD, 'checked_in_at': None}, 200, 0, 200, status(False), False, 0),
	],
)
def test_chatflowsai_status_gate_and_confirmation(
	monkeypatch, provider, initial, status_code, business_code, submit_code, confirm, success, posts
):
	monkeypatch.setattr('checkin.create_xiaobai_token_state', lambda *args: None)
	requests = []
	submitted = False

	def handler(request):
		nonlocal submitted
		requests.append(request)
		assert request.url.host == 'ai.chatflowsai.com'
		assert request.headers['Authorization'] == f'Bearer {ACCESS}'
		if request.url.path == '/api/v1/auth/me':
			return httpx.Response(200, json={'code': 0, 'data': {'balance': 12.5}})
		if request.url.path == '/api/checkin':
			assert request.method == 'POST' and request.content == b''
			assert not submitted, 'Check-in must not be replayed'
			submitted = True
			if submit_code is None:
				raise httpx.ReadTimeout('Submission response was not received', request=request)
			return httpx.Response(submit_code, json={'code': 0 if submit_code == 200 else 409, 'data': {'amount': 50}})
		assert request.method == 'GET' and request.url.path == '/api/checkin/status'
		return httpx.Response(
			200 if submitted else status_code,
			json={'code': 0 if submitted else business_code, 'data': confirm if submitted else initial},
		)

	install_client(monkeypatch, handler)
	result, before, after = run_bearer_check_in(account(), 'ChatflowsAI', provider)
	assert result is success
	assert sum(request.method == 'POST' for request in requests) == posts
	if success:
		assert before['quota'] == after['quota'] == 12.5
	else:
		assert after['check_in_error']
	if posts:
		assert sum(request.url.path == '/api/checkin/status' for request in requests) == 2


def test_chatflowsai_refresh_persists_rotated_pair(monkeypatch, provider, capsys):
	state = MagicMock()
	state.load.return_value = (ACCESS, REFRESH)
	monkeypatch.setattr('checkin.create_xiaobai_token_state', lambda *args: state)
	requests = []

	def handler(request):
		requests.append(request)
		if request.url.path == '/api/v1/auth/refresh':
			assert request.method == 'POST'
			assert json.loads(request.content) == {'refresh_token': REFRESH}
			state.save.assert_called_once_with(ACCESS, REFRESH, pending=True)
			return httpx.Response(
				200, json={'code': 0, 'data': {'access_token': ROTATED_ACCESS, 'refresh_token': ROTATED_REFRESH}}
			)
		if request.headers['Authorization'] == f'Bearer {ACCESS}':
			assert request.url.path == '/api/v1/auth/me'
			return httpx.Response(401, json={'code': 401})
		assert request.headers['Authorization'] == f'Bearer {ROTATED_ACCESS}'
		if request.url.path == '/api/v1/auth/me':
			return httpx.Response(200, json={'code': 0, 'data': {'balance': 12.5}})
		assert request.url.path == '/api/checkin/status'
		return httpx.Response(200, json={'code': 0, 'data': status(False)})

	install_client(monkeypatch, handler)
	assert run_bearer_check_in(account(), 'ChatflowsAI', provider)[0] is True
	assert state.save.call_args_list == [call(ACCESS, REFRESH, pending=True), call(ROTATED_ACCESS, ROTATED_REFRESH)]
	state.close.assert_called_once()
	assert sum(request.url.path == '/api/v1/auth/refresh' for request in requests) == 1
	output = capsys.readouterr().out
	assert not any(value in output for value in (ACCESS, REFRESH, ROTATED_ACCESS, ROTATED_REFRESH))


@pytest.mark.parametrize('phase', ['checkin', 'refresh'])
def test_chatflowsai_guard_does_not_replay_post(monkeypatch, provider, phase):
	monkeypatch.setattr('checkin.SafeLineAuth', lambda: pytest.fail('ChatflowsAI must not install replaying auth'))
	state = MagicMock()
	state.load.return_value = (ACCESS, REFRESH)
	monkeypatch.setattr('checkin.create_xiaobai_token_state', lambda *args: state)
	requests = []
	post_path = '/api/checkin' if phase == 'checkin' else '/api/v1/auth/refresh'

	def handler(request):
		requests.append((request.method, request.url.path))
		if request.method == 'POST':
			assert request.url.path == post_path
			return httpx.Response(200, text='<html><script src="/_guard/auto.js"></script></html>')
		if request.url.path == '/api/v1/auth/me':
			return httpx.Response(401 if phase == 'refresh' else 200, json={'code': 0, 'data': {'balance': 12.5}})
		assert request.url.path == '/api/checkin/status'
		return httpx.Response(200, json={'code': 0, 'data': status(True)})

	install_client(monkeypatch, handler)
	success, _, after = run_bearer_check_in(account(), 'ChatflowsAI', provider)
	assert success is False and after['check_in_error']
	assert requests.count(('POST', post_path)) == 1
	assert not any('/_guard/' in path for _, path in requests)
	if phase == 'checkin':
		assert requests[-1] == ('GET', '/api/checkin/status')
		assert requests.count(('GET', '/api/checkin/status')) == 2
	else:
		state.save.assert_called_once_with(ACCESS, REFRESH, pending=True)


def test_chatflowsai_production_dispatch_and_slot(monkeypatch, provider):
	for name in _account_env_names():
		monkeypatch.delenv(name, raising=False)
	monkeypatch.delenv('CHECKIN_DISABLED_PROVIDERS', raising=False)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_158',
		json.dumps(
			[{'name': 'ChatflowsAI', 'provider': 'chatflowsai', 'access_token': ACCESS, 'refresh_token': REFRESH}]
		),
	)
	(configured,) = load_accounts_config()
	assert configured.name == 'ChatflowsAI' and configured.provider == 'chatflowsai'
	assert configured.access_token == ACCESS and configured.refresh_token == REFRESH
	assert provider.domain == 'https://ai.chatflowsai.com' and provider.api_style == 'sub2api'
	assert provider.auth_refresh_path == '/api/v1/auth/refresh'
	assert provider.use_proxy is False
	monkeypatch.setattr('checkin.create_xiaobai_token_state', lambda *args: None)
	requests = []

	def handler(request):
		requests.append(request)
		assert request.method == 'GET'
		if request.url.path == '/api/v1/auth/me':
			return httpx.Response(200, json={'code': 0, 'data': {'balance': 12.5}})
		assert request.url.path == '/api/checkin/status'
		return httpx.Response(200, json={'code': 0, 'data': status(False)})

	install_client(monkeypatch, handler)
	result = asyncio.run(checkin_october.dispatch_account(configured, configured.name, provider))
	assert result[0] is True and result[2]['quota'] == 12.5
	assert [request.url.path for request in requests] == ['/api/v1/auth/me', '/api/checkin/status', '/api/v1/auth/me']
	workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/checkin.yml').read_text()
	binding = 'EXTRA_ACCOUNTS_158: ${{ secrets.EXTRA_ACCOUNTS_158 }}'
	regular_job = workflow.split('\n  checkin:\n', 1)[1].split('\n  gorouter-status:', 1)[0]
	assert workflow.count(binding) == regular_job.count(binding) == 1
