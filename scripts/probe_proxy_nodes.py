"""Read-only connectivity probe for the Mihomo CHECKIN node pool.

Reports node name, alive status and delay. It never logs in or submits a check-in.
"""
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path

CONTROLLER_PORT = int(os.getenv('PROXY_CONTROLLER_PORT', '9090'))
TEST_URL = os.getenv('PROXY_TEST_URL', 'https://www.gstatic.com/generate_204')
TIMEOUT_MS = 5000
OUTPUT = Path('proxy-node-probe.json')


def controller(path: str) -> dict:
	url = f'http://127.0.0.1:{CONTROLLER_PORT}{path}'
	with urllib.request.urlopen(url, timeout=30) as response:
		return json.loads(response.read().decode('utf-8'))


def main() -> None:
	proxies = controller('/proxies').get('proxies', {})
	group = proxies.get('CHECKIN', {})
	nodes = [name for name in group.get('all', []) if name not in {'DIRECT', 'REJECT'}]
	if not nodes:
		raise SystemExit('CHECKIN node pool is empty; refusing an unverified report')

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


if __name__ == '__main__':
	main()
