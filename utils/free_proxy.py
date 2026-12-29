"""Free Proxy 控制面客户端：为 91Token 账号分配独立出口并在失败时切换节点。"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import httpx

from utils.proxy import ProxyNodeSwitchError

_DEFAULT_USER_AGENT = (
	'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)


@dataclass(frozen=True)
class FreeProxyConfig:
	base_url: str
	username: str
	password: str
	proxy_node: str = '家宽'
	max_attempts: int = 3
	switch_timeout_seconds: float = 25.0


def load_free_proxy_config() -> FreeProxyConfig | None:
	raw = os.getenv('FREE_PROXY_API_CONFIG', '').strip()
	if not raw:
		return None
	try:
		data = json.loads(raw)
	except ValueError as exc:
		raise ProxyNodeSwitchError(f'FREE_PROXY_API_CONFIG is not valid JSON: {exc}') from None
	if not isinstance(data, dict):
		raise ProxyNodeSwitchError('FREE_PROXY_API_CONFIG must be a JSON object')
	base_url = str(data.get('base_url') or '').strip().rstrip('/')
	username = str(data.get('username') or '').strip()
	password = str(data.get('password') or '')
	if not base_url or not username or not password:
		raise ProxyNodeSwitchError('FREE_PROXY_API_CONFIG requires base_url, username, and password')
	proxy_node = str(data.get('proxy_node') or '家宽').strip() or '家宽'
	max_attempts = max(1, int(os.getenv('FREE_PROXY_MAX_ATTEMPTS') or data.get('max_attempts') or 3))
	switch_timeout = max(5.0, float(data.get('switch_timeout_seconds') or 25.0))
	return FreeProxyConfig(
		base_url=base_url,
		username=username,
		password=password,
		proxy_node=proxy_node,
		max_attempts=max_attempts,
		switch_timeout_seconds=switch_timeout,
	)


class FreeProxyRotator:
	"""管理 Free Proxy 节点切换，并与 .proxy_assignments.json 共享 24 小时占用/冷却记录。"""

	def __init__(
		self,
		config: FreeProxyConfig,
		*,
		state_file: Path | str | None = None,
		client: httpx.Client | None = None,
		now: Callable[[], datetime] | None = None,
		sleep: Callable[[float], None] | None = None,
	):
		self.config = config
		self.state_file = Path(state_file or os.getenv('PROXY_ASSIGNMENTS_FILE', '.proxy_assignments.json'))
		parsed = urlparse(config.base_url)
		origin = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''
		default_headers = {'User-Agent': _DEFAULT_USER_AGENT}
		if origin:
			default_headers['Origin'] = origin
			default_headers['Referer'] = f'{origin}/'
		self._client = client or httpx.Client(trust_env=False, timeout=20.0, headers=default_headers)
		self._now = now or (lambda: datetime.now(timezone.utc))
		self._sleep = sleep or time.sleep
		self._logged_in = False
		self._cached_nodes: list[dict] | None = None

	def _read_state(self) -> dict:
		try:
			return json.loads(self.state_file.read_text(encoding='utf-8'))
		except (OSError, json.JSONDecodeError):
			return {}

	def _write_state(self, state: dict) -> None:
		self.state_file.parent.mkdir(parents=True, exist_ok=True)
		tmp = self.state_file.with_suffix(self.state_file.suffix + '.tmp')
		tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
		tmp.replace(self.state_file)

	def _active_assignments(self, state: dict, provider: str) -> dict:
		cutoff = self._now() - timedelta(hours=24)
		return {
			key: value
			for key, value in state.get(provider, {}).items()
			if isinstance(value, dict)
			and isinstance(value.get('assigned_at'), str)
			and datetime.fromisoformat(value['assigned_at']) > cutoff
		}

	def _taken_nodes_and_ips(self, provider: str) -> tuple[set[str], set[str]]:
		state = self._read_state()
		assignments = self._active_assignments(state, provider)
		taken_nodes = {entry['node'] for entry in assignments.values() if entry.get('node')}
		taken_ips = {entry['ip'] for entry in assignments.values() if entry.get('ip')}
		return taken_nodes, taken_ips

	def mark_used(self, provider: str, account: str, node_id: str, ip: str, *, cooldown: bool = False) -> None:
		state = self._read_state()
		assignments = self._active_assignments(state, provider)
		key = f'__cooldown__:fp:{node_id}' if cooldown else account
		assignments[key] = {
			'node': f'fp:{node_id}',
			'ip': ip,
			'assigned_at': self._now().isoformat(),
		}
		state[provider] = assignments
		self._write_state(state)

	def _ensure_login(self) -> None:
		if self._logged_in:
			return
		try:
			resp = self._client.post(
				f'{self.config.base_url}/auth/login',
				json={'username': self.config.username, 'password': self.config.password},
			)
		except httpx.HTTPError as exc:
			raise ProxyNodeSwitchError(f'Free Proxy login error ({type(exc).__name__})') from None
		if resp.status_code != 200:
			raise ProxyNodeSwitchError(f'Free Proxy login failed (HTTP {resp.status_code})')
		self._logged_in = True

	def _fetch_ready_nodes(self) -> list[dict]:
		if self._cached_nodes is not None:
			return self._cached_nodes
		self._ensure_login()
		nodes: list[dict] = []
		seen_ids: set[str] = set()
		# 住宅 IP 优先，其次移动，最后兜底普通 ready 节点
		for params in (
			{'status': 'ready', 'ip_type': 'residential', 'limit': 200},
			{'status': 'ready', 'ip_type': 'mobile', 'limit': 50},
			{'status': 'ready', 'limit': 200},
		):
			try:
				resp = self._client.get(f'{self.config.base_url}/proxies', params=params)
			except httpx.HTTPError:
				continue
			if resp.status_code != 200:
				continue
			payload = resp.json()
			items = payload.get('items') if isinstance(payload, dict) else payload
			if not isinstance(items, list):
				continue
			ranked = sorted(
				(item for item in items if isinstance(item, dict) and item.get('status') == 'ready' and item.get('id')),
				key=lambda item: (item.get('latency_ms') is None, item.get('latency_ms') or 99999),
			)
			for item in ranked:
				nid = str(item['id'])
				if nid not in seen_ids:
					seen_ids.add(nid)
					nodes.append(item)
		self._cached_nodes = nodes
		return nodes

	def activate_node(self, node_id: str) -> None:
		self._ensure_login()
		try:
			resp = self._client.post(f'{self.config.base_url}/proxies/{node_id}/activate', json={})
		except httpx.HTTPError as exc:
			raise ProxyNodeSwitchError(f'Free Proxy activate "{node_id}" error ({type(exc).__name__})') from None
		if resp.status_code not in (200, 202):
			raise ProxyNodeSwitchError(f'Free Proxy activate "{node_id}" failed (HTTP {resp.status_code})')
		deadline = time.monotonic() + self.config.switch_timeout_seconds
		while time.monotonic() < deadline:
			self._sleep(1.5)
			try:
				st_resp = self._client.get(f'{self.config.base_url}/system/status')
			except httpx.HTTPError:
				continue
			if st_resp.status_code != 200:
				continue
			st = st_resp.json()
			if st.get('active_node_id') == node_id and st.get('gateway_running') is True:
				return
		raise ProxyNodeSwitchError(f'Free Proxy node "{node_id}" did not become active within timeout')

	def switch_next_distinct_node(
		self,
		provider: str,
		account: str,
		*,
		ip_probe: Callable[[str], str],
		tried_node_ids: set[str],
	) -> tuple[str, str]:
		"""切换到下一个未占用且可达的独立 IP 节点，返回 (node_id, verified_ip)。"""
		nodes = self._fetch_ready_nodes()
		taken_nodes, taken_ips = self._taken_nodes_and_ips(provider)
		for item in nodes:
			node_id = str(item['id'])
			node_ip = str(item.get('ip_address') or '').strip()
			if node_id in tried_node_ids or f'fp:{node_id}' in taken_nodes:
				continue
			if node_ip and node_ip in taken_ips:
				continue
			tried_node_ids.add(node_id)
			try:
				self.activate_node(node_id)
				verified_ip = ip_probe(self.config.proxy_node)
			except ProxyNodeSwitchError as exc:
				print(f'[WARN] {account}: Free Proxy node "{node_id}" unavailable: {exc}')
				self.mark_used(provider, account, node_id, node_ip, cooldown=True)
				continue
			if verified_ip in taken_ips:
				print(f'[WARN] {account}: Skipping Free Proxy node "{node_id}": duplicate exit IP {verified_ip}')
				self.mark_used(provider, account, node_id, verified_ip, cooldown=True)
				continue
			ip_type = item.get('ip_type') or 'unknown'
			country = item.get('country_code') or ''
			print(f'[INFO] {account}: Free Proxy active "{node_id}" ({country}/{ip_type}) verified IP {verified_ip}')
			return node_id, verified_ip
		raise ProxyNodeSwitchError(f'Provider {provider}: no unused Free Proxy node with a distinct exit IP is available')
