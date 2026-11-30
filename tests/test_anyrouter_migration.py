"""Exercise AnyRouter's new backend through the production dispatch, offline."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import checkin
import checkin_october
from utils.config import AccountConfig, AppConfig


@pytest.fixture
def provider(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	monkeypatch.delenv('EXTRA_PROVIDERS', raising=False)
	return AppConfig.load_from_env().providers['anyrouter']


def test_anyrouter_new_backend_configuration(provider):
	assert provider.domain == 'https://anyrouter.top'
	assert provider.login_path == '/profile'
	assert provider.user_info_path == '/api/user/self'
	assert provider.sign_in_path == provider.check_in_status_path == '/api/user/checkin'
	assert provider.api_user_key == 'New-Api-User'
	assert provider.request_in_page and provider.persist_profile
	assert provider.use_proxy is False
	assert provider.checkin_turnstile is False
	assert provider.turnstile_site_key == ''


@pytest.fixture
def browser(monkeypatch):
	page = SimpleNamespace(goto=AsyncMock())
	context = SimpleNamespace(
		new_page=AsyncMock(return_value=page), cookies=AsyncMock(return_value=[]), close=AsyncMock()
	)
	monkeypatch.setattr(checkin, 'load_browser_login_settings', lambda *a, **kw: SimpleNamespace(wait_timeout_ms=1000))
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	monkeypatch.setattr(checkin, 'prepare_browser_page', AsyncMock())
	monkeypatch.setattr(checkin, 'wait_for_waf_ready', AsyncMock())
	monkeypatch.setattr(
		checkin, 'solve_turnstile_in_page', AsyncMock(side_effect=AssertionError('No CAPTCHA required'))
	)
	monkeypatch.setattr(checkin, 'reset_turnstile_in_page', AsyncMock())
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())
	monkeypatch.setattr(
		checkin_october, '_october_dispatch', AsyncMock(side_effect=AssertionError('Obsolete AnyRouter backend'))
	)
	account = AccountConfig(
		cookies=None, provider='anyrouter', name='AnyRouter', access_token='dummy-pat', api_user='7'
	)
	return account, page, context


def profile(user_id=7):
	return 200, json.dumps({'success': True, 'data': {'id': user_id, 'quota': 500000, 'used_quota': 0}})


def status(checked):
	return 200, json.dumps({'success': True, 'data': {'stats': {'checked_in_today': checked}}})


@pytest.mark.parametrize('missing', ['access_token', 'api_user'])
async def test_anyrouter_missing_credentials_stop_before_browser_or_requests(provider, browser, missing):
	account, _, _ = browser
	setattr(account, missing, None)
	success, _, after = await checkin_october.dispatch_account(account, account.name, provider)
	assert not success and 'requires a personal access token and user ID' in after['check_in_error']
	checkin.launch_login_context.assert_not_awaited()


@pytest.mark.parametrize('checked', [True, False])
async def test_anyrouter_production_dispatch_requires_confirmed_status_without_captcha(
	monkeypatch, provider, browser, checked
):
	account, page, context = browser
	responses = [profile(), status(checked)]
	if not checked:
		responses.extend([(200, '{"success":true}'), status(True)])
	request = AsyncMock(side_effect=[*responses, profile()])
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, before, after = await checkin_october.dispatch_account(account, account.name, provider)

	assert success is True and before['success'] is True
	assert after['checked_in_today'] is True
	posts = [call for call in request.await_args_list if call.kwargs.get('method') == 'POST']
	assert len(posts) == int(not checked)
	if posts:
		assert posts[0].args[1] == '/api/user/checkin'
	assert any(call.args[1].startswith('/api/user/checkin?month=') for call in request.await_args_list)
	for call in request.await_args_list:
		assert call.kwargs['headers']['Authorization'] == 'Bearer dummy-pat'
		assert call.kwargs['headers']['New-Api-User'] == '7'
		assert 'turnstile' not in call.args[1]
	checkin.solve_turnstile_in_page.assert_not_awaited()
	checkin.reset_turnstile_in_page.assert_not_awaited()
	checkin.launch_login_context.assert_awaited_once()
	assert checkin.launch_login_context.await_args.kwargs['use_proxy'] is False
	page.goto.assert_awaited_once()
	assert page.goto.await_args.args[0] == 'https://anyrouter.top/profile'
	context.close.assert_awaited_once()


async def test_anyrouter_mismatched_identity_never_queries_or_submits_checkin(monkeypatch, provider, browser):
	account, _, context = browser
	request = AsyncMock(side_effect=[profile(user_id=8)])
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, _, after = await checkin_october.dispatch_account(account, account.name, provider)

	assert success is False
	assert 'does not match' in after['check_in_error']
	assert request.await_count == 1
	assert request.await_args.args[1] == '/api/user/self'
	checkin.solve_turnstile_in_page.assert_not_awaited()
	context.close.assert_awaited_once()


async def test_anyrouter_successful_post_without_server_confirmation_is_not_replayed(monkeypatch, provider, browser):
	account, _, context = browser
	request = AsyncMock(
		side_effect=[profile(), status(False), (200, '{"success":true}'), status(False), status(False), status(False)]
	)
	monkeypatch.setattr(checkin, 'request_in_page', request)

	success, before, after = await checkin_october.dispatch_account(account, account.name, provider)

	assert success is False and before['success'] is True
	assert after['check_in_phase'] == 'submitted_unconfirmed'
	assert after['check_in_submitted'] is True
	assert not after.get('checked_in_today')
	assert len([call for call in request.await_args_list if call.kwargs.get('method') == 'POST']) == 1
	assert request.await_count == 6
	checkin.solve_turnstile_in_page.assert_not_awaited()
	context.close.assert_awaited_once()
