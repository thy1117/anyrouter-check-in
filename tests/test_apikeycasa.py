import json
from pathlib import Path

import httpx
import pytest

from checkin_october import dispatch_account
from utils.config import AccountConfig, AppConfig, load_accounts_config

WORKFLOW = Path(__file__).parent.parent / '.github' / 'workflows' / 'checkin.yml'


@pytest.mark.parametrize(
	('reward', 'today', 'confirmed', 'timeout', 'success', 'posts'),
	[
		(20, True, True, False, True, 0),
		(20, False, True, False, True, 1),
		(20, False, True, True, True, 1),
		(20, False, False, False, False, 1),
		(0, False, False, False, False, 0),
		(-1, False, False, False, False, 0),
		(20, 'false', False, False, False, 0),
		(True, False, False, False, False, 0),
	],
)
async def test_apikeycasa_daily_checkin(monkeypatch, reward, today, confirmed, timeout, success, posts):
	account = AccountConfig(
		cookies=None,
		name='APIKeyCasa',
		provider='apikeycasa',
		email='user@example.com',
		password='example-password',
	)
	provider = AppConfig.load_from_env().providers['apikeycasa']
	requests = []

	def handler(request):
		assert request.url.host == 'apikey.casa'
		step = (request.method, request.url.path)
		requests.append(step)
		if step == ('POST', '/api/v1/auth/login'):
			body = json.loads(request.content.decode('utf-8'))
			assert body == {'email': 'user@example.com', 'password': 'example-password'}
			data = {'access_token': 'example-access', 'refresh_token': 'example-refresh', 'expires_in': 86400}
		elif step == ('GET', '/api/v1/auth/me'):
			assert request.headers['Authorization'] == 'Bearer example-access'
			data = {'balance': 40.0}
		elif step == ('GET', '/api/v1/redeem/checkin'):
			assert request.headers['Authorization'] == 'Bearer example-access'
			data = {
				'reward': reward,
				'checked_in': confirmed if requests.count(step) > 1 else today,
				'date': '2026-12-09',
			}
		else:
			assert step == ('POST', '/api/v1/redeem/checkin')
			assert request.headers['Authorization'] == 'Bearer example-access'
			assert not request.content
			if timeout:
				raise httpx.ReadTimeout('test timeout', request=request)
			data = {'reward': reward, 'checked_in': True, 'date': '2026-12-09'}
		return httpx.Response(200, json={'code': 0, 'data': data})

	client = httpx.Client
	monkeypatch.setattr('checkin.httpx.Client', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
	result, before, after = await dispatch_account(account, account.name, provider)
	assert result is success
	assert requests.count(('POST', '/api/v1/auth/login')) == 1
	assert requests.count(('POST', '/api/v1/redeem/checkin')) == posts
	assert requests.count(('GET', '/api/v1/redeem/checkin')) == 1 + posts
	if success:
		assert before and before['quota'] == 40.0
		assert after and after['quota'] == 40.0


def test_apikeycasa_provider_config_and_slot_loading(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	provider = AppConfig.load_from_env().providers['apikeycasa']

	assert provider.domain == 'https://apikey.casa'
	assert provider.api_style == 'sub2api'
	assert provider.login_path == '/redeem'
	assert provider.login_api_path == '/api/v1/auth/login'
	assert provider.sign_in_path == '/api/v1/redeem/checkin'
	assert provider.check_in_status_path == '/api/v1/redeem/checkin'
	assert provider.user_info_path == '/api/v1/auth/me'
	assert provider.auth_refresh_path == '/api/v1/auth/refresh'
	assert provider.use_proxy is False

	assert 'EXTRA_ACCOUNTS_166: ${{ secrets.EXTRA_ACCOUNTS_166 }}' in WORKFLOW.read_text(encoding='utf-8')

	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_166',
		json.dumps(
			[
				{
					'name': 'APIKeyCasa',
					'provider': 'apikeycasa',
					'email': 'user@example.com',
					'password': 'example-password',
				}
			]
		),
	)
	accounts = load_accounts_config()
	assert accounts is not None
	matched = [acc for acc in accounts if acc.provider == 'apikeycasa']
	assert len(matched) == 1
	assert matched[0].name == 'APIKeyCasa'
	assert matched[0].has_login_credentials() is True
