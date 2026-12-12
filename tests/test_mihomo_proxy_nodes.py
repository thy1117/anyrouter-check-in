import base64
import os
import subprocess
from pathlib import Path

import yaml  # type: ignore[import-untyped]

SCRIPT = Path(__file__).parent.parent / 'scripts' / 'setup_mihomo_proxy.sh'
SETUP_SCRIPT = SCRIPT


def _run_setup_with_stub_tools(tmp_path: Path, extra_env: dict[str, str]) -> tuple[dict, str]:
	bin_dir = tmp_path / 'bin'
	bin_dir.mkdir(parents=True)

	curl_stub = bin_dir / 'curl'
	curl_stub.write_text(
		'#!/usr/bin/env bash\n'
		'out=""\n'
		'while [[ $# -gt 0 ]]; do\n'
		'  case "$1" in\n'
		'    -o) out="$2"; shift 2 ;;\n'
		'    *) shift ;;\n'
		'  esac\n'
		'done\n'
		'if [[ -n "$out" ]]; then\n'
		'  : > "$out"\n'
		'fi\n'
		'exit 0\n',
		encoding='utf-8',
	)
	curl_stub.chmod(0o755)

	gunzip_stub = bin_dir / 'gunzip'
	gunzip_stub.write_text(
		'#!/usr/bin/env bash\n'
		'target="${@: -1}"\n'
		'bin="${target%.gz}"\n'
		'cat <<\'MIHOMO\' > "$bin"\n'
		'#!/usr/bin/env bash\n'
		'sleep 10\n'
		'MIHOMO\n'
		'rm -f "$target"\n',
		encoding='utf-8',
	)
	gunzip_stub.chmod(0o755)

	runner_temp = tmp_path / 'runner_temp'
	runner_temp.mkdir()
	github_env = tmp_path / 'github_env'
	github_env.write_text('', encoding='utf-8')

	env = {
		'PATH': f'{bin_dir}:{os.environ["PATH"]}',
		'RUNNER_TEMP': str(runner_temp),
		'GITHUB_ENV': str(github_env),
		'PROXY_SUBSCRIPTION_URL': '',
		'PROXY_SUBSCRIPTION_URL_2': '',
		'PROXY_NODES': '',
		'PROXY_REQUIRED': 'true',
		**extra_env,
	}
	try:
		subprocess.run(['bash', str(SETUP_SCRIPT)], env=env, check=True, capture_output=True, text=True)
	finally:
		pid_file = runner_temp / 'checkin-proxy' / 'mihomo.pid'
		if pid_file.exists():
			try:
				os.kill(int(pid_file.read_text(encoding='utf-8').strip()), 15)
			except OSError:
				pass

	config = yaml.safe_load((runner_temp / 'checkin-proxy' / 'config.yaml').read_text(encoding='utf-8'))
	return config, github_env.read_text(encoding='utf-8')


def _conversion_script() -> str:
	text = SCRIPT.read_text(encoding='utf-8')
	start_marker = 'PROXY_NODES="${PROXY_NODES}" python3 - > "${CUSTOM_NODES_FILE}" <<\'PY\'\n'
	start = text.index(start_marker) + len(start_marker)
	end = text.index('\nPY\n', start)
	return text[start:end]


def test_socks_share_link_converts_to_mihomo_node():
	auth = base64.urlsafe_b64encode(b'user:password').decode().rstrip('=')
	env = os.environ | {'PROXY_NODES': f'socks://{auth}@proxy.example:9527#jiakuan'}
	result = subprocess.run(
		['python3', '-'],
		input=_conversion_script(),
		text=True,
		capture_output=True,
		env=env,
		check=True,
	)

	lines = result.stdout.splitlines()
	assert '  - name: "jiakuan"' in lines
	assert '    type: "socks5"' in lines
	assert '    server: "proxy.example"' in lines
	assert '    port: 9527' in lines
	assert '    username: "user"' in lines
	assert '    password: "password"' in lines


def test_vless_mlkem_and_hysteria2_share_links_convert_to_mihomo_nodes():
	links = '\n'.join(
		[
			(
				'vless://11111111-1111-1111-1111-111111111111@203.0.113.10:443'
				'?encryption=mlkem768x25519plus.native.0rtt.sample&flow=xtls-rprx-vision'
				'&security=reality&sni=apple.com&fp=chrome&pbk=pub123&sid=5f8c6b10&type=tcp#google-tw'
			),
			(
				'vless://22222222-2222-2222-2222-222222222222@example.net:443'
				'?encryption=none&flow=xtls-rprx-vision&security=reality&sni=apple.com'
				'&fp=chrome&pbk=pub456&sid=af8b2f50&type=tcp#Huawei-SG'
			),
			(
				'hysteria2://secret-pass@203.0.113.20:8443'
				'?sni=www.bing.com&insecure=1&pinSHA256=abcdef1234&mport=20000-25000#google-us'
			),
		]
	)
	result = subprocess.run(
		['python3', '-'],
		input=_conversion_script(),
		text=True,
		capture_output=True,
		env=os.environ | {'PROXY_NODES': links},
		check=True,
	)
	parsed = yaml.safe_load(result.stdout)
	by_name = {node['name']: node for node in parsed['proxies']}

	assert by_name['google-tw']['encryption'] == 'mlkem768x25519plus.native.0rtt.sample'
	assert by_name['google-tw']['reality-opts'] == {
		'public-key': 'pub123',
		'short-id': '5f8c6b10',
		'support-x25519mlkem768': True,
	}
	assert 'encryption' not in by_name['Huawei-SG']
	assert by_name['Huawei-SG']['reality-opts'] == {'public-key': 'pub456', 'short-id': 'af8b2f50'}
	assert by_name['google-us'] == {
		'name': 'google-us',
		'type': 'hysteria2',
		'server': '203.0.113.20',
		'port': 8443,
		'password': 'secret-pass',
		'ports': '20000-25000',
		'sni': 'www.bing.com',
		'skip-cert-verify': True,
		'fingerprint': 'abcdef1234',
	}


def test_setup_merges_two_subscriptions_into_checkin_group(tmp_path):
	config, github_env = _run_setup_with_stub_tools(
		tmp_path,
		{
			'PROXY_SUBSCRIPTION_URL': 'https://example.com/sub1?token=a&b=1',
			'PROXY_SUBSCRIPTION_URL_2': 'https://example.com/sub2?token=c&d=2',
		},
	)

	assert list(config['proxy-providers']) == ['subscription', 'subscription_2']
	assert config['proxy-providers']['subscription']['url'] == 'https://example.com/sub1?token=a&b=1'
	assert config['proxy-providers']['subscription']['proxy'] == 'DIRECT'
	assert config['proxy-providers']['subscription_2']['url'] == 'https://example.com/sub2?token=c&d=2'
	assert config['proxy-providers']['subscription_2']['proxy'] == 'DIRECT'
	assert config['proxy-providers']['subscription_2']['path'] == './subscription_2.yaml'
	assert '丨V6' in config['proxy-providers']['subscription_2']['exclude-filter']
	assert config['proxy-groups'] == [{'name': 'CHECKIN', 'type': 'select', 'use': ['subscription', 'subscription_2']}]
	assert 'CHECKIN_PROXY_URL=http://127.0.0.1:7890' in github_env


def test_setup_supports_single_or_second_subscription_and_node_fallback(tmp_path):
	sub2_only, _ = _run_setup_with_stub_tools(
		tmp_path / 'sub2_only',
		{'PROXY_SUBSCRIPTION_URL_2': 'https://example.com/sub2?token=only'},
	)
	assert list(sub2_only['proxy-providers']) == ['subscription_2']
	assert sub2_only['proxy-groups'] == [{'name': 'CHECKIN', 'type': 'select', 'use': ['subscription_2']}]

	auth = base64.urlsafe_b64encode(b'user:password').decode().rstrip('=')
	nodes_only, _ = _run_setup_with_stub_tools(
		tmp_path / 'nodes_only',
		{'PROXY_NODES': f'socks://{auth}@proxy.example:9527#jiakuan'},
	)
	assert list(nodes_only['proxy-providers']) == ['subscription']
	assert nodes_only['proxy-providers']['subscription']['type'] == 'file'
	assert nodes_only['proxy-groups'] == [{'name': 'CHECKIN', 'type': 'select', 'use': ['subscription']}]

	merged, _ = _run_setup_with_stub_tools(
		tmp_path / 'merged',
		{
			'PROXY_SUBSCRIPTION_URL': 'https://example.com/sub1',
			'PROXY_SUBSCRIPTION_URL_2': 'https://example.com/sub2',
			'PROXY_NODES': f'socks://{auth}@proxy.example:9527#jiakuan',
		},
	)
	assert list(merged['proxy-providers']) == ['subscription', 'subscription_2', 'custom_nodes']
	assert merged['proxy-providers']['custom_nodes']['type'] == 'file'
	assert merged['proxy-providers']['custom_nodes']['path'] == './custom_nodes.yaml'
	assert merged['proxy-groups'] == [
		{'name': 'CHECKIN', 'type': 'select', 'use': ['subscription', 'subscription_2', 'custom_nodes']}
	]


def test_setup_switches_to_healthy_node_when_default_node_is_dead(tmp_path):
	bin_dir = tmp_path / 'bin'
	bin_dir.mkdir(parents=True)
	state_file = tmp_path / 'selected_node'
	state_file.write_text('Fast-B1-1', encoding='utf-8')

	curl_stub = bin_dir / 'curl'
	curl_stub.write_text(
		f'#!/usr/bin/env bash\n'
		f'STATE="{state_file}"\n'
		'out=""\n'
		'data=""\n'
		'proxy=""\n'
		'url=""\n'
		'while [[ $# -gt 0 ]]; do\n'
		'  case "$1" in\n'
		'    -o) out="$2"; shift 2 ;;\n'
		'    -d) data="$2"; shift 2 ;;\n'
		'    -x) proxy="$2"; shift 2 ;;\n'
		'    -X|-H|--max-time|--retry|--retry-delay) shift 2 ;;\n'
		'    -*) shift ;;\n'
		'    *) url="$1"; shift ;;\n'
		'  esac\n'
		'done\n'
		'if [[ -n "$out" && "$url" == *mihomo-linux-amd64* ]]; then\n'
		'  : > "$out"\n'
		'  exit 0\n'
		'fi\n'
		'if [[ "$url" == */providers/proxies ]]; then\n'
		'  printf \'%s\' \'{"providers":{"subscription":{"proxies":[{"name":"Fast-B1-1"}]},"subscription_2":{"proxies":[{"name":"Sub2-SG-1"}]}}}\'\n'
		'  exit 0\n'
		'fi\n'
		'if [[ "$url" == */group/CHECKIN/delay* ]]; then\n'
		'  printf \'%s\' \'{"Sub2-SG-1":180,"Fast-B1-2":320}\'\n'
		'  exit 0\n'
		'fi\n'
		'if [[ "$url" == */proxies/CHECKIN && -n "$data" ]]; then\n'
		'  python3 -c \'import json, sys; print(json.loads(sys.argv[1])["name"])\' "$data" > "$STATE"\n'
		'  exit 0\n'
		'fi\n'
		'if [[ -n "$proxy" ]]; then\n'
		'  current="$(cat "$STATE")"\n'
		'  [[ "$current" == "Sub2-SG-1" ]] && exit 0\n'
		'  exit 22\n'
		'fi\n'
		'exit 0\n',
		encoding='utf-8',
	)
	curl_stub.chmod(0o755)

	gunzip_stub = bin_dir / 'gunzip'
	gunzip_stub.write_text(
		'#!/usr/bin/env bash\n'
		'target="${@: -1}"\n'
		'bin="${target%.gz}"\n'
		'cat <<\'MIHOMO\' > "$bin"\n'
		'#!/usr/bin/env bash\n'
		'sleep 10\n'
		'MIHOMO\n'
		'rm -f "$target"\n',
		encoding='utf-8',
	)
	gunzip_stub.chmod(0o755)

	runner_temp = tmp_path / 'runner_temp'
	runner_temp.mkdir()
	github_env = tmp_path / 'github_env'
	github_env.write_text('', encoding='utf-8')
	env = {
		'PATH': f'{bin_dir}:{os.environ["PATH"]}',
		'RUNNER_TEMP': str(runner_temp),
		'GITHUB_ENV': str(github_env),
		'PROXY_SUBSCRIPTION_URL': 'https://example.com/sub1',
		'PROXY_SUBSCRIPTION_URL_2': 'https://example.com/sub2',
		'PROXY_REQUIRED': 'true',
	}
	try:
		result = subprocess.run(['bash', str(SETUP_SCRIPT)], env=env, check=True, capture_output=True, text=True)
	finally:
		pid_file = runner_temp / 'checkin-proxy' / 'mihomo.pid'
		if pid_file.exists():
			try:
				os.kill(int(pid_file.read_text(encoding='utf-8').strip()), 15)
			except OSError:
				pass

	assert state_file.read_text(encoding='utf-8').strip() == 'Sub2-SG-1'
	assert '[INFO] Proxy providers loaded: subscription=1, subscription_2=1' in result.stdout
	assert '[INFO] Selected healthy proxy node: Sub2-SG-1' in result.stdout
	assert 'CHECKIN_PROXY_URL=http://127.0.0.1:7890' in github_env.read_text(encoding='utf-8')
