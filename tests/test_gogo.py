import httpx
import pytest

from checkin_october import dispatch_account
from utils.config import AccountConfig, AppConfig


@pytest.mark.parametrize(
	('enabled', 'today', 'confirmed', 'timeout', 'success', 'posts'),
	[
		(True, True, True, False, True, 0),
		(True, False, True, False, True, 1),
		(True, False, True, True, True, 1),
		(True, False, False, False, False, 1),
		(False, False, False, False, False, 0),
		(True, 'false', False, False, False, 0),
	],
)
async def test_gogo_daily_checkin(monkeypatch, enabled, today, confirmed, timeout, success, posts):
	account = AccountConfig(cookies=None, name='轻享AI', provider='gogo', access_token='example-access')
	provider = AppConfig.load_from_env().providers['gogo']
	monkeypatch.setattr('checkin.create_xiaobai_token_state', lambda *args: None)
	requests = []

	def handler(request):
		assert request.url.host == 'gogo.aiqingxiang.xyz'
		assert request.headers['Authorization'] == 'Bearer example-access'
		step = (request.method, request.url.path)
		requests.append(step)
		if step == ('GET', '/api/v1/auth/me'):
			data = {'balance': 1.25}
		elif step == ('GET', '/api/v1/check-in/status'):
			data = {'enabled': enabled, 'checked_in_today': confirmed if requests.count(step) > 1 else today}
		else:
			assert step == ('POST', '/api/v1/check-in')
			assert not request.content
			if timeout:
				raise httpx.ReadTimeout('test timeout', request=request)
			data = {'reward_amount': 0.25}
		return httpx.Response(200, json={'code': 0, 'data': data})

	client = httpx.Client
	monkeypatch.setattr('checkin.httpx.Client', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
	result, _, _ = await dispatch_account(account, account.name, provider)
	assert result is success
	assert requests.count(('POST', '/api/v1/check-in')) == posts
	assert requests.count(('GET', '/api/v1/check-in/status')) == 1 + posts
