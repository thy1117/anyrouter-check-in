"""Unit tests for NianhuaCloud (https://api.nianhua.cloud) monitor and store auto-redeem."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

import checkin
import checkin_october as rollback
from utils.config import AccountConfig, AppConfig
from utils.nianhua_captcha import NianhuaCaptchaError
from utils.nianhuacloud import run_nianhuacloud_check_in
from utils.notification_layout import group_account_report

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'checkin.yml'


def _provider():
	return AppConfig.load_from_env().providers['nianhuacloud']


@pytest.fixture(autouse=True)
def _stub_nianhua_browser(monkeypatch):
	monkeypatch.setattr(
		'utils.nianhuacloud.run_nianhua_browser_actions',
		AsyncMock(
			return_value={
				'checked_in_today': False,
				'check_in_submitted': False,
				'point_balance': None,
				'claimed_titles': [],
				'checkin_error': 'browser stub',
				'red_packet_error': 'browser stub',
			}
		),
	)
	monkeypatch.setattr(
		'utils.nianhuacloud.solve_nianhua_captcha',
		AsyncMock(side_effect=NianhuaCaptchaError('captcha stub')),
	)


def _make_client_factory(handler):
	transport = httpx.MockTransport(handler)
	real_async_client = httpx.AsyncClient

	def factory(*args, **kwargs):
		kwargs['transport'] = transport
		return real_async_client(*args, **kwargs)

	return factory


def _default_products():
	return [
		{
			'id': '1',
			'sku': 'NH-FLASH-05',
			'name': '0.5 美元余额·限时',
			'status': 'scheduled',
			'payment_asset': 'points',
			'price_amount': '47',
			'reward_type': 'wallet',
			'reward_amount': '250000',
			'per_user_limit': '0',
			'per_user_limit_per_window': '20',
			'purchased_in_window': '0',
			'sold_out': False,
			'limited_time': True,
			'window_end': '9999999999',
		},
		{
			'id': '4',
			'sku': 'NH-DAILY-1',
			'name': '1 美元余额',
			'status': 'scheduled',
			'payment_asset': 'points',
			'price_amount': '120',
			'reward_type': 'wallet',
			'reward_amount': '500000',
			'per_user_limit': '0',
			'per_user_limit_per_window': '0',
			'purchased_in_window': '0',
			'sold_out': False,
			'limited_time': False,
			'window_end': '9999999999',
		},
	]


def test_nianhuacloud_provider_and_workflow_slot_configured():
	provider = _provider()
	assert provider.domain == 'https://api.nianhua.cloud'
	assert provider.api_user_key == 'X-Nianhua-User'
	assert provider.use_proxy is True
	assert provider.checkin_turnstile is True
	assert provider.turnstile_header == 'X-Turnstile-Token'
	assert 'EXTRA_ACCOUNTS_168: ${{ secrets.EXTRA_ACCOUNTS_168 }}' in WORKFLOW.read_text(encoding='utf-8')
	assert 'EXTRA_ACCOUNTS_169: ${{ secrets.EXTRA_ACCOUNTS_169 }}' in WORKFLOW.read_text(encoding='utf-8')
	assert 'EXTRA_ACCOUNTS_170: ${{ secrets.EXTRA_ACCOUNTS_170 }}' in WORKFLOW.read_text(encoding='utf-8')
	assert 'EXTRA_ACCOUNTS_171: ${{ secrets.EXTRA_ACCOUNTS_171 }}' in WORKFLOW.read_text(encoding='utf-8')
	assert 'EXTRA_ACCOUNTS_172: ${{ secrets.EXTRA_ACCOUNTS_172 }}' in WORKFLOW.read_text(encoding='utf-8')
	assert 'EXTRA_ACCOUNTS_173: ${{ secrets.EXTRA_ACCOUNTS_173 }}' in WORKFLOW.read_text(encoding='utf-8')
	assert 'EXTRA_ACCOUNTS_174: ${{ secrets.EXTRA_ACCOUNTS_174 }}' in WORKFLOW.read_text(encoding='utf-8')


async def test_october_rollback_dispatches_nianhuacloud_to_current_engine(monkeypatch):
	provider = _provider()
	current_runner = AsyncMock(
		return_value=(
			True,
			{'success': True, 'quota': 1.06, 'used_quota': 0},
			{'success': True, 'quota': 1.06, 'used_quota': 0},
		)
	)
	legacy_runner = AsyncMock(side_effect=AssertionError('Must not use legacy October engine'))
	monkeypatch.setattr(checkin, '_run_account_checkin', current_runner)
	monkeypatch.setattr(rollback, '_october_dispatch', legacy_runner)

	account = AccountConfig(
		cookies={'session': 's'}, api_user='11073', provider='nianhuacloud', name='NianhuaCloud-thy1117'
	)
	success, _, _ = await rollback.dispatch_account(account, 'NianhuaCloud-thy1117', provider)

	assert success is True
	current_runner.assert_awaited_once_with(account, 'NianhuaCloud-thy1117', provider)


async def test_checked_in_today_below_store_threshold_succeeds_with_gap_note(monkeypatch):
	calls: list[tuple[str, str, dict[str, str]]] = []

	def handler(request: httpx.Request) -> httpx.Response:
		calls.append((request.method, request.url.path, dict(request.headers)))
		if request.url.path == '/api/user/self':
			assert 'x-nianhua-user' not in {k.lower() for k in request.headers}
			return httpx.Response(200, json={'success': True, 'data': {'id': 11073, 'quota': 530000, 'used_quota': 0}})
		if request.url.path == '/api/status':
			return httpx.Response(
				200, json={'success': True, 'data': {'checkin_enabled': True, 'turnstile_check': True}}
			)
		if request.url.path == '/api/user/checkin':
			assert request.headers.get('X-Nianhua-User') == '11073'
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': True, 'point_balance': 45},
					},
				},
			)
		if request.url.path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if request.url.path == '/api/activities/red-packets/active':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'server_time': 1798878500,
						'campaigns': [
							{
								'id': 1,
								'title': '新年红包',
								'rounds': [
									{
										'id': 1,
										'title': '2027元旦快乐',
										'status': 'open',
										'remaining_count': 15,
										'total_count': 100,
										'my_claim': {'amount_yuan': '1.06'},
									}
								],
							}
						],
					},
				},
			)
		if request.url.path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'test-session'},
		access_token='test-pat',
		api_user='11073',
		provider='nianhuacloud',
		name='NianhuaCloud-thy1117',
	)
	success, before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1117', _provider())

	assert success is True
	assert before == {'success': True, 'quota': 1.06, 'used_quota': 0.0}
	assert after is not None and after['quota'] == 1.06
	assert '积分 45（距 0.5 美元余额·限时 差 2 分）' in after['extra_note']
	assert not any(method == 'POST' for method, _, _ in calls)

	# Verify notification formatting and grouping stay compatible with layout rules.
	line = checkin.format_check_in_notification(
		{
			'name': 'NianhuaCloud-thy1117',
			'after_quota': after['quota'],
			'usage_increase': 0.0,
			'check_in_reward': 0.0,
			'balance_change': 0.0,
			'success': True,
			'extra_note': after['extra_note'],
		}
	)
	assert line == '✅ NianhuaCloud-thy1117｜余额 $1.06｜积分 45（距 0.5 美元余额·限时 差 2 分）'
	grouped = group_account_report(f'✅ 签到结果：1/1 成功\n\n💰 余额明细\n{line}', [account])
	assert line in grouped


async def test_auto_redeems_best_value_flash_product_before_daily(monkeypatch):
	state = {'quota': 530000, 'points': 100}
	posted_orders: list[tuple[dict[str, str], dict]] = []

	def handler(request: httpx.Request) -> httpx.Response:
		if request.url.path == '/api/user/self':
			return httpx.Response(
				200, json={'success': True, 'data': {'id': 11073, 'quota': state['quota'], 'used_quota': 0}}
			)
		if request.url.path == '/api/status':
			return httpx.Response(
				200, json={'success': True, 'data': {'checkin_enabled': True, 'turnstile_check': True}}
			)
		if request.url.path == '/api/user/checkin':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': True, 'point_balance': state['points']},
					},
				},
			)
		if request.url.path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if request.url.path == '/api/store/products/1/preview':
			assert request.url.params['quantity'] == '2'
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'product': _default_products()[0],
						'quantity': '2',
						'total_price': '94',
						'reward_total_amount': '500000',
						'available_balance': str(state['points']),
						'remaining_user_limit': '20',
					},
				},
			)
		if request.url.path == '/api/store/orders' and request.method == 'POST':
			body = json.loads(request.content.decode())
			posted_orders.append((dict(request.headers), body))
			assert body == {'product_id': '1', 'quantity': '2', 'expected_unit_price': '47'}
			assert request.headers.get('X-Nianhua-User') == '11073'
			assert request.headers.get('Sec-Fetch-Site') == 'same-origin'
			assert request.headers.get('Idempotency-Key')
			state['points'] -= 94
			state['quota'] += 500000
			return httpx.Response(
				201,
				json={
					'success': True,
					'data': {'total_price': '94', 'reward_total_amount': '500000', 'replayed': False},
				},
			)
		if request.url.path == '/api/user/points/ledger':
			return httpx.Response(200, json={'success': True, 'data': {'balance': state['points']}})
		if request.url.path == '/api/activities/red-packets/active':
			return httpx.Response(200, json={'success': True, 'data': {'server_time': 1798878500, 'campaigns': []}})
		if request.url.path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'test-session'}, api_user='11073', provider='nianhuacloud', name='NianhuaCloud-thy1117'
	)
	success, before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1117', _provider())

	assert success is True
	assert len(posted_orders) == 1
	assert before == {'success': True, 'quota': 1.06, 'used_quota': 0.0}
	assert after is not None and after['quota'] == 2.06
	assert '已兑换 2×0.5 美元余额·限时(-94分)' in after['extra_note']
	assert '积分 6（距 0.5 美元余额·限时 差 41 分）' in after['extra_note']


async def test_turnstile_unchecked_reminds_without_submitting_checkin_but_still_redeems(monkeypatch):
	state = {'quota': 530000, 'points': 125}
	methods: list[tuple[str, str]] = []

	def handler(request: httpx.Request) -> httpx.Response:
		methods.append((request.method, request.url.path))
		if request.url.path == '/api/user/self':
			return httpx.Response(
				200, json={'success': True, 'data': {'id': 11073, 'quota': state['quota'], 'used_quota': 0}}
			)
		if request.url.path == '/api/status':
			return httpx.Response(
				200, json={'success': True, 'data': {'checkin_enabled': True, 'turnstile_check': True}}
			)
		if request.url.path == '/api/user/checkin':
			assert request.method == 'GET'
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': False, 'point_balance': state['points']},
					},
				},
			)
		if request.url.path == '/api/store/products':
			# Only daily 120-pt product on sale
			return httpx.Response(200, json={'success': True, 'data': {'products': [_default_products()[1]]}})
		if request.url.path == '/api/store/products/4/preview':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'product': _default_products()[1],
						'quantity': '1',
						'total_price': '120',
						'reward_total_amount': '500000',
						'available_balance': str(state['points']),
						'remaining_user_limit': '0',
					},
				},
			)
		if request.url.path == '/api/store/orders' and request.method == 'POST':
			state['points'] -= 120
			state['quota'] += 500000
			return httpx.Response(
				200, json={'success': True, 'data': {'total_price': '120', 'reward_total_amount': '500000'}}
			)
		if request.url.path == '/api/user/points/ledger':
			return httpx.Response(200, json={'success': True, 'data': {'balance': state['points']}})
		if request.url.path == '/api/activities/red-packets/active':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'server_time': 1801900000,
						'campaigns': [
							{
								'id': 1,
								'title': '新年红包',
								'rounds': [
									{
										'id': 2,
										'title': '2027春节快乐',
										'status': 'upcoming',
										'open_at': 1801915200,
										'remaining_count': 100,
										'total_count': 100,
										'my_claim': None,
									}
								],
							}
						],
					},
				},
			)
		if request.url.path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'test-session'}, api_user='11073', provider='nianhuacloud', name='NianhuaCloud-thy1117'
	)
	success, before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1117', _provider())

	assert success is False
	assert ('POST', '/api/user/checkin') not in methods
	assert ('POST', '/api/store/orders') in methods
	assert after is not None and after['quota'] == 2.06
	assert '今日未签到（browser stub）' in after['check_in_error']
	assert '已兑换 1×1 美元余额(-120分)' in after['check_in_error']
	assert '2027春节快乐' in after['extra_note']


async def test_session_expired_falls_back_to_access_token_monitor_and_alerts(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		if request.url.path == '/api/user/self':
			return httpx.Response(401, json={'success': False, 'code': 'authentication_required'})
		if request.url.path == '/api/status':
			return httpx.Response(
				200, json={'success': True, 'data': {'checkin_enabled': True, 'turnstile_check': True}}
			)
		if request.url.path == '/api/user/checkin':
			assert request.headers.get('Authorization') == 'Bearer fallback-pat'
			assert request.headers.get('X-Nianhua-User') == '11073'
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': True, 'point_balance': 55},
					},
				},
			)
		if request.url.path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if request.url.path == '/api/activities/red-packets/active':
			return httpx.Response(200, json={'success': True, 'data': {'server_time': 1798878500, 'campaigns': []}})
		if request.url.path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'expired-session'},
		access_token='fallback-pat',
		api_user='11073',
		provider='nianhuacloud',
		name='NianhuaCloud-thy1117',
	)
	success, before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1117', _provider())

	assert success is False
	assert before is None
	assert after is not None
	assert 'Session Cookie 已过期' in after['check_in_error']
	assert '已够兑换「0.5 美元余额·限时」(47 积分)' in after['check_in_error']


async def test_unclaimed_open_red_packet_and_free_lottery_raise_alerts(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		if request.url.path == '/api/user/self':
			return httpx.Response(200, json={'success': True, 'data': {'id': 11073, 'quota': 530000, 'used_quota': 0}})
		if request.url.path == '/api/status':
			return httpx.Response(
				200, json={'success': True, 'data': {'checkin_enabled': True, 'turnstile_check': True}}
			)
		if request.url.path == '/api/user/checkin':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': True, 'point_balance': 45},
					},
				},
			)
		if request.url.path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if request.url.path == '/api/activities/red-packets/active':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'server_time': 1801915210,
						'campaigns': [
							{
								'id': 1,
								'title': '新年红包',
								'rounds': [
									{
										'id': 2,
										'title': '2027春节快乐',
										'status': 'open',
										'remaining_count': 42,
										'total_count': 100,
										'max_amount_fen': 1500,
										'my_claim': None,
									}
								],
							}
						],
					},
				},
			)
		if request.url.path == '/api/lottery/campaigns':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'items': [
							{
								'campaign': {
									'id': 3,
									'name': '付费积分抽奖',
									'entry_asset': 'points',
									'entry_cost': 5,
									'total_draw_limit': 1000,
									'per_user_draw_limit': 150,
									'draw_count': 10,
								},
								'effective_status': 'active',
								'user_draw_count': 0,
							},
							{
								'campaign': {
									'id': 9,
									'name': '新春免费抽奖',
									'entry_asset': 'free',
									'entry_cost': 0,
									'total_draw_limit': 1000,
									'per_user_draw_limit': 1,
									'draw_count': 10,
								},
								'effective_status': 'active',
								'user_draw_count': 0,
								'entry_restriction': '',
							},
						]
					},
				},
			)
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'test-session'}, api_user='11073', provider='nianhuacloud', name='NianhuaCloud-thy1117'
	)
	success, _, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1117', _provider())

	assert success is False
	assert after is not None
	assert '2027春节快乐' in after['check_in_error']
	assert '新春免费抽奖' in after['check_in_error']
	assert '付费积分抽奖' not in after['check_in_error']


async def test_turnstile_disabled_allows_direct_checkin_submission(monkeypatch):
	state = {'checked': False, 'points': 35}

	def handler(request: httpx.Request) -> httpx.Response:
		if request.url.path == '/api/user/self':
			return httpx.Response(200, json={'success': True, 'data': {'id': 11073, 'quota': 530000, 'used_quota': 0}})
		if request.url.path == '/api/status':
			return httpx.Response(
				200, json={'success': True, 'data': {'checkin_enabled': True, 'turnstile_check': False}}
			)
		if request.url.path == '/api/user/checkin' and request.method == 'GET':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': state['checked'], 'point_balance': state['points']},
					},
				},
			)
		if request.url.path == '/api/user/checkin' and request.method == 'POST':
			body = json.loads(request.content.decode())
			assert body == {'action': 'daily', 'target_date': '', 'policy_revision': '1'}
			assert request.headers.get('Sec-Fetch-Site') == 'same-origin'
			assert request.headers.get('Idempotency-Key', '').startswith('checkin-')
			state['checked'] = True
			state['points'] = 45
			return httpx.Response(200, json={'success': True, 'data': {'points_awarded': 10}})
		if request.url.path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if request.url.path == '/api/activities/red-packets/active':
			return httpx.Response(200, json={'success': True, 'data': {'server_time': 1798878500, 'campaigns': []}})
		if request.url.path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'test-session'}, api_user='11073', provider='nianhuacloud', name='NianhuaCloud-thy1117'
	)
	success, _, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1117', _provider())

	assert success is True
	assert after is not None and after['check_in_submitted'] is True and after['checked_in_today'] is True


async def test_turnstile_enabled_uses_browser_token_and_claims_red_packet(monkeypatch):
	state = {'checked': False, 'points': 22, 'claimed': False, 'quota': 2_000_000}

	def handler(request: httpx.Request) -> httpx.Response:
		if request.url.path == '/api/user/self':
			return httpx.Response(
				200, json={'success': True, 'data': {'id': 13521, 'quota': state['quota'], 'used_quota': 0}}
			)
		if request.url.path == '/api/status':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'checkin_enabled': True,
						'turnstile_check': True,
						'turnstile_site_key': '0x4AAAAAAERGudfmZBM9tWXZ',
					},
				},
			)
		if request.url.path == '/api/user/checkin':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': state['checked'], 'point_balance': state['points']},
					},
				},
			)
		if request.url.path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': []}})
		if request.url.path == '/api/activities/red-packets/active':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'server_time': 1798878500,
						'campaigns': [
							{
								'id': 1,
								'title': '新年红包',
								'rounds': [
									{
										'id': 1,
										'title': '2027元旦快乐',
										'status': 'open',
										'remaining_count': 12,
										'total_count': 100,
										'my_claim': {'amount_yuan': '1.88'} if state['claimed'] else None,
									}
								],
							}
						],
					},
				},
			)
		if request.url.path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	async def fake_browser(**kwargs):
		assert kwargs['need_checkin'] is True
		assert kwargs['need_red_packet'] is True
		assert kwargs['use_proxy'] is True
		assert kwargs['site_key'] == '0x4AAAAAAERGudfmZBM9tWXZ'
		state['checked'] = True
		state['points'] = 32
		state['claimed'] = True
		state['quota'] = 2_940_000
		return {
			'checked_in_today': True,
			'check_in_submitted': True,
			'point_balance': 32,
			'claimed_titles': ['2027元旦快乐 ¥1.88'],
			'checkin_error': None,
			'red_packet_error': None,
		}

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	monkeypatch.setattr('utils.nianhuacloud.run_nianhua_browser_actions', fake_browser)
	account = AccountConfig(
		cookies={'session': 'test-session'}, api_user='13521', provider='nianhuacloud', name='NianhuaCloud-thy1118'
	)
	success, before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1118', _provider())

	assert success is True
	assert before == {'success': True, 'quota': 4.0, 'used_quota': 0.0}
	assert after is not None and after['quota'] == 5.88
	assert after['checked_in_today'] is True and after['check_in_submitted'] is True
	assert '已领红包 2027元旦快乐 ¥1.88' in after['extra_note']
	assert '积分 32' in after['extra_note']


def _test_pow(number: int = 0) -> dict:
	salt = 'auto-login-test'
	return {
		'salt': salt,
		'challenge': hashlib.sha256(f'{salt}:{number}'.encode()).hexdigest(),
		'max_number': 1000,
	}


async def test_session_expired_auto_logs_in_with_nianhua_captcha(monkeypatch):
	from utils.nianhua_captcha import solve_nianhua_captcha

	monkeypatch.setattr('utils.nianhuacloud.solve_nianhua_captcha', solve_nianhua_captcha)
	login_posts: list[dict] = []
	profile_calls = 0

	def handler(request: httpx.Request) -> httpx.Response:
		nonlocal profile_calls
		path = request.url.path
		if path == '/api/status':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'checkin_enabled': True,
						'turnstile_check': True,
						'turnstile_site_key': '0x4AAAAAAERGudfmZBM9tWXZ',
					},
				},
			)
		if path == '/api/user/self':
			profile_calls += 1
			cookie = request.headers.get('cookie', '')
			if 'session=abc123' not in cookie:
				return httpx.Response(401, json={'success': False, 'code': 'authentication_required'})
			return httpx.Response(
				200,
				json={'success': True, 'data': {'id': 13586, 'quota': 530000, 'used_quota': 0}},
			)
		if path == '/api/captcha/config':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {'enabled': True, 'provider': 'turnstile', 'fallback_provider': 'nianhua'},
				},
			)
		if path == '/api/captcha/init':
			body = json.loads(request.content)
			assert body == {'action': 'login', 'fallback': True}
			return httpx.Response(
				200,
				json={'success': True, 'data': {'challenge_id': 'login-cid', 'pow': _test_pow()}},
			)
		if path == '/api/captcha/assess':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'status': 'challenge', 'step': 'checkbox'}},
			)
		if path == '/api/captcha/verify':
			body = json.loads(request.content)
			assert body['challenge_id'] == 'login-cid'
			assert body['step'] == 'checkbox'
			return httpx.Response(
				200,
				json={'success': True, 'data': {'status': 'passed', 'token': 'login-captcha-token'}},
			)
		if path == '/api/user/login':
			body = json.loads(request.content)
			login_posts.append(body)
			assert request.headers.get('X-Turnstile-Token') == 'login-captcha-token'
			assert body == {'username': 'thy1119', 'password': 'test-password', 'remember_me': True}
			return httpx.Response(
				200,
				json={'success': True, 'data': {'id': 13586}},
				headers={'set-cookie': 'session=abc123; Path=/; HttpOnly; Secure'},
			)
		if path == '/api/user/checkin':
			assert request.headers.get('X-Nianhua-User') == '13586'
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': True, 'point_balance': 24},
					},
				},
			)
		if path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if path == '/api/activities/red-packets/active':
			return httpx.Response(200, json={'success': True, 'data': {'campaigns': []}})
		if path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'expired-session'},
		api_user='13586',
		username='thy1119',
		password='test-password',
		provider='nianhuacloud',
		name='NianhuaCloud-thy1119',
	)
	success, before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1119', _provider())

	assert success is True
	assert login_posts == [{'username': 'thy1119', 'password': 'test-password', 'remember_me': True}]
	assert profile_calls >= 2
	assert before == {'success': True, 'quota': 1.06, 'used_quota': 0.0}
	assert after is not None and after['checked_in_today'] is True
	assert 'Session Cookie 已过期' not in (after.get('check_in_error') or '')


async def test_nianhua_captcha_checkin_submits_once_and_confirms(monkeypatch):
	state = {'checked': False, 'points': 17}
	post_count = 0
	checkin_posts: list[dict] = []
	monkeypatch.setattr(
		'utils.nianhuacloud.solve_nianhua_captcha',
		AsyncMock(return_value=('checkin-captcha-token', 'checkbox')),
	)

	def handler(request: httpx.Request) -> httpx.Response:
		nonlocal post_count
		path = request.url.path
		if path == '/api/status':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'checkin_enabled': True,
						'turnstile_check': True,
						'turnstile_site_key': '0x4AAAAAAERGudfmZBM9tWXZ',
					},
				},
			)
		if path == '/api/user/self':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'id': 13586, 'quota': 530000, 'used_quota': 0}},
			)
		if path == '/api/user/checkin' and request.method == 'GET':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': state['checked'], 'point_balance': state['points']},
					},
				},
			)
		if path == '/api/user/checkin' and request.method == 'POST':
			post_count += 1
			body = json.loads(request.content)
			checkin_posts.append(body)
			assert body == {'action': 'daily', 'target_date': '', 'policy_revision': '1'}
			assert request.headers.get('X-Turnstile-Token') == 'checkin-captcha-token'
			assert request.headers.get('X-Nianhua-User') == '13586'
			assert request.headers.get('Idempotency-Key', '').startswith('checkin-')
			state['checked'] = True
			state['points'] = 31
			return httpx.Response(200, json={'success': True, 'data': {'points_awarded': 14}})
		if path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if path == '/api/activities/red-packets/active':
			return httpx.Response(200, json={'success': True, 'data': {'campaigns': []}})
		if path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'test-session'},
		api_user='13586',
		provider='nianhuacloud',
		name='NianhuaCloud-thy1119',
	)
	success, before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1119', _provider())

	assert success is True
	assert post_count == 1
	assert checkin_posts == [{'action': 'daily', 'target_date': '', 'policy_revision': '1'}]
	assert before == {'success': True, 'quota': 1.06, 'used_quota': 0.0}
	assert after is not None
	assert after['checked_in_today'] is True
	assert after['check_in_submitted'] is True
	assert after['nianhuacloud']['points_balance'] == 31


async def test_nianhua_captcha_token_rejected_falls_back_to_turnstile_browser(monkeypatch):
	state = {'checked': False, 'points': 17}
	post_count = 0
	browser_calls = 0
	monkeypatch.setattr(
		'utils.nianhuacloud.solve_nianhua_captcha',
		AsyncMock(return_value=('checkin-captcha-token', 'checkbox')),
	)

	def handler(request: httpx.Request) -> httpx.Response:
		nonlocal post_count
		path = request.url.path
		if path == '/api/status':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'checkin_enabled': True,
						'turnstile_check': True,
						'turnstile_site_key': '0x4AAAAAAERGudfmZBM9tWXZ',
					},
				},
			)
		if path == '/api/user/self':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'id': 13586, 'quota': 530000, 'used_quota': 0}},
			)
		if path == '/api/user/checkin' and request.method == 'GET':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': state['checked'], 'point_balance': state['points']},
					},
				},
			)
		if path == '/api/user/checkin' and request.method == 'POST':
			post_count += 1
			assert request.headers.get('X-Turnstile-Token') == 'checkin-captcha-token'
			return httpx.Response(200, json={'success': False, 'code': 'turnstile_failed'})
		if path == '/api/store/products':
			return httpx.Response(200, json={'success': True, 'data': {'products': _default_products()}})
		if path == '/api/activities/red-packets/active':
			return httpx.Response(200, json={'success': True, 'data': {'campaigns': []}})
		if path == '/api/lottery/campaigns':
			return httpx.Response(200, json={'success': True, 'data': {'items': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	async def fake_browser(**kwargs):
		nonlocal browser_calls
		browser_calls += 1
		assert kwargs['need_checkin'] is True
		assert kwargs['use_proxy'] is True
		state['checked'] = True
		state['points'] = 31
		return {
			'checked_in_today': True,
			'check_in_submitted': True,
			'check_in_submission_uncertain': False,
			'point_balance': 31,
			'claimed_titles': [],
			'checkin_error': None,
			'red_packet_error': None,
		}

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	monkeypatch.setattr('utils.nianhuacloud.run_nianhua_browser_actions', fake_browser)
	account = AccountConfig(
		cookies={'session': 'test-session'},
		api_user='13586',
		provider='nianhuacloud',
		name='NianhuaCloud-thy1119',
	)
	success, _before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1119', _provider())

	assert success is True
	assert post_count == 1
	assert browser_calls == 1
	assert after is not None
	assert after['checked_in_today'] is True
	assert after['check_in_submitted'] is True
	assert after['nianhuacloud']['points_balance'] == 31


async def test_checkin_post_timeout_marks_submission_uncertain(monkeypatch):
	monkeypatch.setattr(
		'utils.nianhuacloud.solve_nianhua_captcha',
		AsyncMock(return_value=('checkin-captcha-token', 'checkbox')),
	)

	def handler(request: httpx.Request) -> httpx.Response:
		path = request.url.path
		if path == '/api/status':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'checkin_enabled': True,
						'turnstile_check': True,
						'turnstile_site_key': '0x4AAAAAAERGudfmZBM9tWXZ',
					},
				},
			)
		if path == '/api/user/self':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'id': 13586, 'quota': 530000, 'used_quota': 0}},
			)
		if path == '/api/user/checkin' and request.method == 'GET':
			return httpx.Response(
				200,
				json={
					'success': True,
					'data': {
						'enabled': True,
						'policy_revision': '1',
						'stats': {'checked_in_today': False, 'point_balance': 17},
					},
				},
			)
		if path == '/api/user/checkin' and request.method == 'POST':
			raise httpx.ReadTimeout('timed out', request=request)
		if path == '/api/activities/red-packets/active':
			return httpx.Response(200, json={'success': True, 'data': {'campaigns': []}})
		raise AssertionError(f'Unexpected request: {request.method} {request.url}')

	monkeypatch.setattr('utils.nianhuacloud.httpx.AsyncClient', _make_client_factory(handler))
	account = AccountConfig(
		cookies={'session': 'test-session'},
		api_user='13586',
		provider='nianhuacloud',
		name='NianhuaCloud-thy1119',
	)
	success, _before, after = await run_nianhuacloud_check_in(account, 'NianhuaCloud-thy1119', _provider())

	assert success is False
	assert after is not None
	assert after.get('check_in_submitted') is not True
	assert after['check_in_submission_uncertain'] is True
