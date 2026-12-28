"""Read-only connectivity probe for the Mihomo CHECKIN node pool.

Reports node reachability. Exit mode opens a real connection and reads the public
IPv4 address. It never submits a check-in.
"""
import ipaddress
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONTROLLER_PORT = int(os.getenv('PROXY_CONTROLLER_PORT', '9090'))
TEST_URL = os.getenv('PROXY_TEST_URL', 'https://www.gstatic.com/generate_204')
TIMEOUT_MS = 5000
OUTPUT = Path('proxy-node-probe.json')
ASSIGNMENTS = Path(os.getenv('PROXY_ASSIGNMENTS_FILE', '.proxy_assignments.json'))
ECHO_URLS = ('https://checkip.amazonaws.com', 'https://1.1.1.1/cdn-cgi/trace')
SHARED_MARKERS = ('Balancer', 'Fast-B', 'Download', 'TLS-S')


def controller(path: str, timeout: int = 30) -> dict:
	url = f'http://127.0.0.1:{CONTROLLER_PORT}{path}'
	with urllib.request.urlopen(url, timeout=timeout) as response:
		return json.loads(response.read().decode('utf-8'))


def alive_node_names(nodes: list[str]) -> set[str] | None:
	"""Return nodes that answer a short delay test. None means the filter is off or unavailable."""
	if os.getenv('PROXY_EXIT_ALIVE_ONLY', '').strip() not in {'1', 'true', 'TRUE'}:
		return None
	encoded_url = urllib.parse.quote(TEST_URL, safe='')
	try:
		delays = controller(f'/group/CHECKIN/delay?url={encoded_url}&timeout={TIMEOUT_MS}', timeout=90)
	except (OSError, ValueError, json.JSONDecodeError):
		print('alive prefilter unavailable; probing every node', flush=True)
		return None
	if not isinstance(delays, dict):
		print('alive prefilter unavailable; probing every node', flush=True)
		return None
	alive = set()
	for name in nodes:
		delay = delays.get(name)
		if isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay > 0:
			alive.add(name)
	print(f'reachable {len(alive)}/{len(nodes)}', flush=True)
	return alive


def checkin_nodes() -> list[str]:
	proxies = controller('/proxies').get('proxies', {})
	group = proxies.get('CHECKIN', {})
	nodes = [name for name in group.get('all', []) if name not in {'DIRECT', 'REJECT'}]
	if not nodes:
		raise SystemExit('CHECKIN node pool is empty; refusing an unverified report')
	return nodes


def probe_delays() -> None:
	nodes = checkin_nodes()
	encoded_url = urllib.parse.quote(TEST_URL, safe='')
	delays = controller(f'/group/CHECKIN/delay?url={encoded_url}&timeout={TIMEOUT_MS}')
	results = []
	for name in nodes:
		delay = delays.get(name)
		reachable = isinstance(delay, (int, float)) and delay > 0
		results.append({'node': name, 'reachable': reachable, 'delay_ms': delay if reachable else None})
		status = f'{int(delay)}ms' if reachable else 'unreachable'
		print(f'{name}\t{status}', flush=True)
	alive = sum(1 for item in results if item['reachable'])
	report = {
		'mode': 'delay',
		'test_url': TEST_URL,
		'node_count': len(results),
		'reachable_count': alive,
		'unreachable_count': len(results) - alive,
		'account_requests': 0,
		'check_in_submitted_count': 0,
		'nodes': results,
	}
	OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
	print(f'reachable {alive}/{len(results)}', flush=True)
	if alive == 0:
		raise SystemExit('No CHECKIN node answered the connectivity probe')


def used_exit_ips(state, *, now=None, extra: str = '') -> set[str]:
	"""Public exits occupied in the last 24 hours, plus caller-supplied addresses."""
	moment = now or datetime.now(timezone.utc)
	cutoff = moment - timedelta(hours=24)
	found: set[str] = set()
	if isinstance(state, dict):
		for provider_state in state.values():
			if not isinstance(provider_state, dict):
				continue
			for entry in provider_state.values():
				if not isinstance(entry, dict):
					continue
				assigned_at = entry.get('assigned_at')
				try:
					assigned = datetime.fromisoformat(assigned_at) if isinstance(assigned_at, str) else None
				except ValueError:
					assigned = None
				if assigned is None or assigned <= cutoff:
					continue
				ip = entry.get('ip')
				if isinstance(ip, str) and ip.strip():
					found.add(ip.strip())
	for item in extra.split(','):
		item = item.strip()
		if item:
			found.add(item)
	return found


def exit_probe_order(nodes: list[str]) -> list[str]:
	"""Probe dedicated nodes before balancer groups that often share one exit."""
	indexed = list(enumerate(nodes))

	def rank(item: tuple[int, str]) -> tuple[int, int]:
		index, name = item
		shared = any(marker in name for marker in SHARED_MARKERS)
		return (1 if shared else 0, -index)

	return [name for _, name in sorted(indexed, key=rank)]


def take_unused(observations, used: set[str], target: int) -> list[dict[str, str]]:
	accepted: list[dict[str, str]] = []
	seen = set(used)
	for node, ip in observations:
		if not ip or ip in seen:
			continue
		accepted.append({'node': node, 'ip': ip})
		seen.add(ip)
		if len(accepted) >= target:
			break
	return accepted


def _parse_public_ipv4(text: str) -> str:
	fields = dict(line.split('=', 1) for line in text.splitlines() if '=' in line)
	raw_ip = fields['ip'].strip() if 'ip' in fields else text.strip()
	parsed = ipaddress.ip_address(raw_ip)
	if parsed.version != 4 or not parsed.is_global:
		raise ValueError('Exit is not a public IPv4 address')
	return str(parsed)


def read_exit_ip(proxy_url: str) -> str:
	last_error: Exception | None = None
	for url in ECHO_URLS:
		try:
			first = _read_once(proxy_url, url)
			second = _read_once(proxy_url, url)
			if first != second:
				raise ValueError('Exit IP changed during probe')
			return first
		except (OSError, ValueError) as exc:
			last_error = exc
	raise last_error or ValueError('Unable to read exit IP')


def _read_once(proxy_url: str, url: str) -> str:
	opener = urllib.request.build_opener(
		urllib.request.ProxyHandler({'http': proxy_url, 'https': proxy_url})
	)
	request = urllib.request.Request(
		url,
		headers={'Cache-Control': 'no-cache', 'Connection': 'close', 'Pragma': 'no-cache'},
	)
	with opener.open(request, timeout=12) as response:
		return _parse_public_ipv4(response.read().decode('utf-8', 'replace'))


def probe_exits() -> None:
	from utils.proxy import get_current_mihomo_node, switch_mihomo_node

	proxy_url = os.getenv('CHECKIN_PROXY_URL', '').strip()
	if not proxy_url:
		raise SystemExit('Exit probe requires CHECKIN_PROXY_URL')
	required = int(os.getenv('PROXY_EXIT_REQUIRED', '7'))
	target = int(os.getenv('PROXY_EXIT_TARGET', '14'))
	try:
		state = json.loads(ASSIGNMENTS.read_text(encoding='utf-8'))
	except (OSError, json.JSONDecodeError):
		state = {}
	used = used_exit_ips(state, extra=os.getenv('PROXY_KNOWN_USED_IPS', ''))
	print(f'occupied exits {len(used)}', flush=True)
	ordered = exit_probe_order(checkin_nodes())
	alive = alive_node_names(ordered)
	observations = []
	unreachable = []
	duplicates = []
	for name in ordered:
		if len(take_unused(observations, used, target)) >= target:
			break
		if alive is not None and name not in alive:
			unreachable.append(name)
			print(f'UNREACHABLE\t{name}\tdelay', flush=True)
			continue
		if not switch_mihomo_node(name) or get_current_mihomo_node() != name:
			unreachable.append(name)
			print(f'UNREACHABLE\t{name}\tswitch failed', flush=True)
			continue
		try:
			ip = read_exit_ip(proxy_url)
		except (OSError, ValueError) as exc:
			unreachable.append(name)
			print(f'UNREACHABLE\t{name}\t{type(exc).__name__}', flush=True)
			continue
		observations.append((name, ip))
		if ip in used or any(item[1] == ip for item in observations[:-1]):
			duplicates.append({'node': name, 'ip': ip})
			print(f'DUPLICATE\t{name}\t{ip}', flush=True)
		else:
			print(f'UNUSED\t{name}\t{ip}', flush=True)
	unused = take_unused(observations, used, target)
	report = {
		'mode': 'exit',
		'echo_urls': list(ECHO_URLS),
		'occupied_exit_count': len(used),
		'reachable_count': None if alive is None else len(alive),
		'probed_count': len(observations) + len(unreachable),
		'unused_count': len(unused),
		'unused': unused,
		'duplicate_count': len(duplicates),
		'unreachable_count': len(unreachable),
		'account_requests': 0,
		'check_in_submitted_count': 0,
	}
	OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
	print(f'unused {len(unused)} distinct exits, probed {report["probed_count"]}', flush=True)
	if len(unused) < required:
		raise SystemExit(f'Only {len(unused)} distinct unused exits; need {required} before another check-in')


def main() -> None:
	if '--exit' in sys.argv:
		probe_exits()
	else:
		probe_delays()


if __name__ == '__main__':
	main()
