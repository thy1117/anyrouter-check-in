import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import checkin
import checkin_october
from utils.config import AppConfig, _account_env_names, load_accounts_config


def test_runtoken_configuration_and_account_slots(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	monkeypatch.delenv('CHECKIN_DISABLED_PROVIDERS', raising=False)
	provider = AppConfig.load_from_env().providers['runtoken']
	assert provider.domain == 'https://www.runtoken.ai'
	assert provider.login_path == '/profile'
	assert provider.user_info_path == '/api/user/self'
	assert provider.sign_in_path == provider.check_in_status_path == '/api/user/checkin'
	assert provider.api_user_key == 'New-Api-User'
	assert provider.checkin_turnstile and provider.persist_profile and provider.turnstile_site_key
	assert provider.use_proxy is False and provider.turnstile_header == ''
	for name in _account_env_names():
		monkeypatch.delenv(name, raising=False)
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'name': 'Existing', 'access_token': 'old'}]))
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_150',
		json.dumps(
			[{'name': 'RunToken-1117', 'provider': 'runtoken', 'api_user': '4874', 'access_token': 'dummy-pat'}]
		),
	)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_151',
		json.dumps(
			[{'name': 'RunToken-1118', 'provider': 'runtoken', 'api_user': '4898', 'access_token': 'test-token'}]
		),
	)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_152',
		json.dumps([{'name': 'RunToken-1119', 'provider': 'runtoken', 'api_user': '4961', 'access_token': 'unused'}]),
	)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_153',
		json.dumps([{'name': 'RunToken-1120', 'provider': 'runtoken', 'api_user': '5043', 'access_token': 'unused'}]),
	)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_154',
		json.dumps([{'name': 'RunToken-1121', 'provider': 'runtoken', 'api_user': '5105', 'access_token': 'unused'}]),
	)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_155',
		json.dumps([{'name': 'RunToken-1122', 'provider': 'runtoken', 'api_user': '5158', 'access_token': 'unused'}]),
	)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_156',
		json.dumps([{'name': 'RunToken-1123', 'provider': 'runtoken', 'api_user': '5176', 'access_token': 'unused'}]),
	)
	monkeypatch.setenv(
		'EXTRA_ACCOUNTS_157',
		json.dumps([{'name': 'RunToken-1125', 'provider': 'runtoken', 'api_user': '5215', 'access_token': 'unused'}]),
	)
	accounts = load_accounts_config()
	assert [account.name for account in accounts] == [
		'Existing',
		'RunToken-1117',
		'RunToken-1118',
		'RunToken-1119',
		'RunToken-1120',
		'RunToken-1121',
		'RunToken-1122',
		'RunToken-1123',
		'RunToken-1125',
	]
	assert [(account.provider, account.api_user) for account in accounts[1:]] == [
		('runtoken', '4874'),
		('runtoken', '4898'),
		('runtoken', '4961'),
		('runtoken', '5043'),
		('runtoken', '5105'),
		('runtoken', '5158'),
		('runtoken', '5176'),
		('runtoken', '5215'),
	]
	workflow = Path('.github/workflows/checkin.yml').read_text().split('\n  gorouter-status:', 1)[0]
	assert workflow.count('EXTRA_ACCOUNTS_150: ${{ secrets.EXTRA_ACCOUNTS_150 }}') == 1
	assert workflow.count('EXTRA_ACCOUNTS_151: ${{ secrets.EXTRA_ACCOUNTS_151 }}') == 1
	assert workflow.count('EXTRA_ACCOUNTS_152: ${{ secrets.EXTRA_ACCOUNTS_152 }}') == 1
	assert workflow.count('EXTRA_ACCOUNTS_153: ${{ secrets.EXTRA_ACCOUNTS_153 }}') == 1
	assert workflow.count('EXTRA_ACCOUNTS_154: ${{ secrets.EXTRA_ACCOUNTS_154 }}') == 1
	assert workflow.count('EXTRA_ACCOUNTS_155: ${{ secrets.EXTRA_ACCOUNTS_155 }}') == 1
	assert workflow.count('EXTRA_ACCOUNTS_156: ${{ secrets.EXTRA_ACCOUNTS_156 }}') == 1
	assert workflow.count('EXTRA_ACCOUNTS_157: ${{ secrets.EXTRA_ACCOUNTS_157 }}') == 1


@pytest.mark.parametrize('checked', [False, True])
async def test_runtoken_production_entrypoint_confirms_status_without_duplicate_reward(monkeypatch, checked):
	from utils.config import AccountConfig

	provider = AppConfig.load_from_env().providers['runtoken']
	account = AccountConfig(cookies=None, provider='runtoken', access_token='dummy-pat', api_user='4874')
	page = SimpleNamespace(goto=AsyncMock())
	context = SimpleNamespace(
		new_page=AsyncMock(return_value=page), cookies=AsyncMock(return_value=[]), close=AsyncMock()
	)
	monkeypatch.setattr(checkin, 'load_browser_login_settings', lambda *a, **kw: SimpleNamespace(wait_timeout_ms=1000))
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	monkeypatch.setattr(checkin, 'prepare_browser_page', AsyncMock())
	monkeypatch.setattr(checkin, 'wait_for_waf_ready', AsyncMock())
	solve = AsyncMock(return_value=('dummy/challenge+', None))
	monkeypatch.setattr(checkin, 'solve_turnstile_in_page', solve)
	monkeypatch.setattr(checkin, 'reset_turnstile_in_page', AsyncMock())
	profile = (200, json.dumps({'success': True, 'data': {'id': 4874, 'username': 'thy1117', 'quota': 1721476}}))
	status = lambda value: (200, json.dumps({'success': True, 'data': {'stats': {'checked_in_today': value}}}))
	responses = [profile, status(checked)]
	if not checked:
		responses.extend([(200, '{"success":true}'), status(True)])
	request = AsyncMock(side_effect=[*responses, profile])
	monkeypatch.setattr(checkin, 'request_in_page', request)
	success, before, after = await checkin_october.dispatch_account(account, 'RunToken-1117', provider)
	assert success and before['success'] and after['checked_in_today']
	posts = [call for call in request.await_args_list if call.kwargs.get('method') == 'POST']
	assert len(posts) == solve.await_count == int(not checked)
	if posts:
		assert posts[0].args[1] == '/api/user/checkin?turnstile=dummy%2Fchallenge%2B'
		solve.assert_awaited_once_with(page, provider.turnstile_site_key)
	for call in request.await_args_list:
		assert call.kwargs['headers']['Authorization'] == 'Bearer dummy-pat'
		assert call.kwargs['headers']['New-Api-User'] == '4874'
	context.close.assert_awaited_once()
