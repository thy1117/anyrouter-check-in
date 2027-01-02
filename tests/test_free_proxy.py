"""Free Proxy 节点轮换与 91Token 失败换节点重试单元测试。"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx

import checkin
from utils.config import AccountConfig, ProviderConfig
from utils.free_proxy import FreeProxyConfig, FreeProxyRotator


def _make_mock_client(nodes: list[dict], *, fail_activate_ids: set[str] | None = None) -> httpx.Client:
	active = {'id': None}
	fail_ids = fail_activate_ids or set()

	def handler(request: httpx.Request) -> httpx.Response:
		path = request.url.path
		if path.endswith('/auth/login'):
			return httpx.Response(200, json={'ok': True})
		if path.endswith('/proxies'):
			ip_type = request.url.params.get('ip_type')
			items = [n for n in nodes if not ip_type or n.get('ip_type') == ip_type]
			return httpx.Response(200, json={'items': items, 'total': len(items)})
		if '/proxies/' in path and path.endswith('/activate'):
			node_id = path.split('/proxies/')[1].split('/activate')[0]
			if node_id in fail_ids:
				return httpx.Response(500, json={'error': 'boom'})
			active['id'] = node_id
			return httpx.Response(202, json={'status': 'pending'})
		if path.endswith('/system/status'):
			return httpx.Response(200, json={'active_node_id': active['id'], 'gateway_running': True})
		return httpx.Response(404)

	return httpx.Client(transport=httpx.MockTransport(handler))


def test_free_proxy_rotator_prefers_residential_and_skips_taken(tmp_path):
	state_file = tmp_path / 'assignments.json'
	now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
	state_file.write_text(
		json.dumps(
			{
				'91token': {
					'91Token-1117': {
						'node': 'fp:jp-1',
						'ip': '1.1.1.1',
						'assigned_at': now.isoformat(),
					}
				}
			}
		),
		encoding='utf-8',
	)
	nodes = [
		{'id': 'host-1', 'ip_address': '9.9.9.9', 'ip_type': 'hosting', 'status': 'ready', 'latency_ms': 1},
		{'id': 'jp-1', 'ip_address': '1.1.1.1', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 3},
		{'id': 'jp-2', 'ip_address': '2.2.2.2', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 10},
		{'id': 'jp-3', 'ip_address': '3.3.3.3', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 5},
	]
	cfg = FreeProxyConfig(base_url='https://example.test/api/v1', username='u', password='p', max_attempts=3)
	rotator = FreeProxyRotator(
		cfg,
		state_file=state_file,
		client=_make_mock_client(nodes),
		now=lambda: now,
		sleep=lambda _: None,
	)

	tried: set[str] = set()
	node_id, ip = rotator.switch_next_distinct_node(
		'91token',
		'91Token-1118',
		ip_probe=lambda _: '3.3.3.3',
		tried_node_ids=tried,
	)
	assert node_id == 'jp-3'
	assert ip == '3.3.3.3'


def test_91token_rotates_free_proxy_node_on_failure_and_succeeds(monkeypatch, tmp_path):
	state_file = tmp_path / 'assignments.json'
	now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
	nodes = [
		{'id': 'jp-a', 'ip_address': '10.0.0.1', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 5},
		{'id': 'jp-b', 'ip_address': '10.0.0.2', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 8},
	]
	ip_map = iter(['203.0.113.1', '203.0.113.2'])
	cfg = FreeProxyConfig(base_url='https://example.test/api/v1', username='u', password='p', max_attempts=3)
	rotator = FreeProxyRotator(
		cfg,
		state_file=state_file,
		client=_make_mock_client(nodes),
		now=lambda: now,
		sleep=lambda _: None,
	)

	@contextmanager
	def fake_active_proxy_node(node_name, *, account_name=''):
		yield

	attempts = []

	async def fake_run_91token(account, provider_config, *, turnstile_attempts=None):
		assert turnstile_attempts == 1
		attempts.append(len(attempts) + 1)
		if len(attempts) == 1:
			return False, None, {'success': False, 'check_in_error': 'Turnstile challenge stalled after click'}
		return True, {'quota': 1.0}, {'quota': 1.5}

	monkeypatch.setattr(checkin, 'get_proxy_server', lambda use_proxy=True: 'http://127.0.0.1:7890')
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda include_unhealthy=False: ['家宽', 'Fast-B1-1'])
	monkeypatch.setattr(checkin, 'probe_proxy_ip', lambda node, domain: next(ip_map))
	monkeypatch.setattr(checkin, 'active_proxy_node', fake_active_proxy_node)
	monkeypatch.setattr(checkin, 'run_91token_check_in', fake_run_91token)

	account = AccountConfig(cookies={}, name='91Token-1117', provider='91token', api_user='123')
	provider = ProviderConfig(name='91token', domain='https://91token.com', use_proxy=True)

	coro = checkin._process_91token_with_free_proxy(account, '91Token-1117', provider, rotator)
	try:
		coro.send(None)
	except StopIteration as done:
		success, _before, after = done.value
	else:
		raise AssertionError('Expected coroutine to finish immediately')
	assert success is True
	assert after == {'quota': 1.5}
	assert attempts == [1, 2]

	saved = json.loads(state_file.read_text(encoding='utf-8'))['91token']
	assert '__cooldown__:fp:jp-a' in saved
	assert saved['91Token-1117']['node'] == 'fp:jp-b'
	assert saved['91Token-1117']['ip'] == '203.0.113.2'


def test_nianhuacloud_rotates_free_proxy_node_on_failure_and_succeeds(monkeypatch, tmp_path):
	state_file = tmp_path / 'assignments.json'
	now = datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc)
	nodes = [
		{'id': 'th-a', 'ip_address': '10.0.0.1', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 5},
		{'id': 'th-b', 'ip_address': '10.0.0.2', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 8},
	]
	ip_map = iter(['203.0.113.11', '203.0.113.12'])
	cfg = FreeProxyConfig(base_url='https://example.test/api/v1', username='u', password='p', max_attempts=3)
	rotator = FreeProxyRotator(
		cfg,
		state_file=state_file,
		client=_make_mock_client(nodes),
		now=lambda: now,
		sleep=lambda _: None,
	)

	@contextmanager
	def fake_active_proxy_node(node_name, *, account_name=''):
		yield

	attempts = []

	async def fake_run_nianhua(account, account_name, provider_config):
		attempts.append(account_name)
		if len(attempts) == 1:
			return False, None, {'success': False, 'check_in_error': 'Nianhua captcha grid'}
		return True, {'quota': 1.0}, {'quota': 1.06}

	monkeypatch.setattr(checkin, 'get_proxy_server', lambda use_proxy=True: 'http://127.0.0.1:7890')
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda include_unhealthy=False: ['家宽', 'Fast-B1-1'])
	monkeypatch.setattr(checkin, 'probe_proxy_ip', lambda node, domain: next(ip_map))
	monkeypatch.setattr(checkin, 'active_proxy_node', fake_active_proxy_node)
	monkeypatch.setattr(checkin, 'run_nianhuacloud_check_in', fake_run_nianhua)

	account = AccountConfig(
		cookies={},
		name='NianhuaCloud-thy1119',
		provider='nianhuacloud',
		api_user='13586',
	)
	provider = ProviderConfig(name='nianhuacloud', domain='https://api.nianhua.cloud', use_proxy=True)

	success, _before, after = asyncio.run(
		checkin._process_nianhuacloud_with_free_proxy(account, 'NianhuaCloud-thy1119', provider, rotator)
	)
	assert success is True
	assert after == {'quota': 1.06}
	assert attempts == ['NianhuaCloud-thy1119', 'NianhuaCloud-thy1119']

	saved = json.loads(state_file.read_text(encoding='utf-8'))['nianhuacloud']
	assert '__cooldown__:fp:th-a' in saved
	assert saved['NianhuaCloud-thy1119']['node'] == 'fp:th-b'
	assert saved['NianhuaCloud-thy1119']['ip'] == '203.0.113.12'


def _run_nianhua_rotation_case(monkeypatch, tmp_path, failure_info: dict):
	state_file = tmp_path / 'assignments.json'
	now = datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc)
	nodes = [
		{'id': 'th-a', 'ip_address': '10.0.0.1', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 5},
		{'id': 'th-b', 'ip_address': '10.0.0.2', 'ip_type': 'residential', 'status': 'ready', 'latency_ms': 8},
	]
	ip_map = iter(['203.0.113.11', '203.0.113.12'])
	cfg = FreeProxyConfig(base_url='https://example.test/api/v1', username='u', password='p', max_attempts=3)
	rotator = FreeProxyRotator(
		cfg,
		state_file=state_file,
		client=_make_mock_client(nodes),
		now=lambda: now,
		sleep=lambda _: None,
	)

	@contextmanager
	def fake_active_proxy_node(node_name, *, account_name=''):
		yield

	attempts = []

	async def fake_run_nianhua(account, account_name, provider_config):
		attempts.append(account_name)
		return False, {'success': True, 'quota': 1.0}, failure_info

	monkeypatch.setattr(checkin, 'get_proxy_server', lambda use_proxy=True: 'http://127.0.0.1:7890')
	monkeypatch.setattr(checkin, 'get_mihomo_nodes', lambda include_unhealthy=False: ['家宽', 'Fast-B1-1'])
	monkeypatch.setattr(checkin, 'probe_proxy_ip', lambda node, domain: next(ip_map))
	monkeypatch.setattr(checkin, 'active_proxy_node', fake_active_proxy_node)
	monkeypatch.setattr(checkin, 'run_nianhuacloud_check_in', fake_run_nianhua)

	account = AccountConfig(
		cookies={},
		name='NianhuaCloud-thy1119',
		provider='nianhuacloud',
		api_user='13586',
	)
	provider = ProviderConfig(name='nianhuacloud', domain='https://api.nianhua.cloud', use_proxy=True)
	success, _before, after = asyncio.run(
		checkin._process_nianhuacloud_with_free_proxy(account, 'NianhuaCloud-thy1119', provider, rotator)
	)
	return success, after, attempts


def test_nianhuacloud_does_not_rotate_when_submission_is_uncertain(monkeypatch, tmp_path):
	success, after, attempts = _run_nianhua_rotation_case(
		monkeypatch,
		tmp_path,
		{
			'success': False,
			'check_in_submitted': False,
			'check_in_submission_uncertain': True,
			'check_in_error': 'NianhuaCloud HTTP error: ReadTimeout',
		},
	)

	assert success is False
	assert after is not None and after['check_in_submission_uncertain'] is True
	assert attempts == ['NianhuaCloud-thy1119']


def test_nianhuacloud_does_not_rotate_on_credential_failure(monkeypatch, tmp_path):
	success, after, attempts = _run_nianhua_rotation_case(
		monkeypatch,
		tmp_path,
		{
			'success': False,
			'check_in_submitted': False,
			'check_in_error': 'NianhuaCloud login failed (invalid_credentials)',
		},
	)

	assert success is False
	assert after is not None and 'invalid_credentials' in after['check_in_error']
	assert attempts == ['NianhuaCloud-thy1119']
