#!/usr/bin/env bash
# 通过 mihomo 拉取订阅、启动本地代理并探测可用节点。
# 环境变量:
#   PROXY_SUBSCRIPTION_URL    Clash/Mihomo 订阅链接
#   PROXY_SUBSCRIPTION_URL_2  可选；第二个 Clash/Mihomo 订阅链接，与主订阅合并进 CHECKIN 节点池
#   PROXY_NODES               换行分隔的 vless://、vmess://、socks:// 或 hysteria2:// 节点（私有 Secret，可与订阅合并）
#   PROXY_NODES_EXTRA         可选；追加到 PROXY_NODES 的私有节点，用于服务器上的家宽出口
#   PROXY_TEST_URL          探测目标，默认 https://www.google.com/generate_204
#   PROXY_REQUIRED          true 时探测失败则退出 1
#   PROXY_PORT              本地 mixed-port，默认 7890
#   PROXY_NODE_NAME         可选；固定使用指定节点，避免 url-test 自动选到被目标站拦截的出口

set -euo pipefail

if [[ -n "${PROXY_NODES_EXTRA:-}" ]]; then
	if [[ -n "${PROXY_NODES:-}" ]]; then
		PROXY_NODES="${PROXY_NODES}"$'\n'"${PROXY_NODES_EXTRA}"
	else
		PROXY_NODES="${PROXY_NODES_EXTRA}"
	fi
fi

if [[ -z "${PROXY_SUBSCRIPTION_URL:-}" && -z "${PROXY_SUBSCRIPTION_URL_2:-}" && -z "${PROXY_NODES:-}" ]]; then
	echo "[INFO] No proxy subscription or node list configured, skip proxy setup"
	exit 0
fi

PROXY_DIR="${RUNNER_TEMP:-/tmp}/checkin-proxy"
PROXY_PORT="${PROXY_PORT:-7890}"
PROXY_TEST_URL="${PROXY_TEST_URL:-https://www.google.com/generate_204}"
MIHOMO_VERSION="${MIHOMO_VERSION:-v1.19.0}"
PROXY_REQUIRED="${PROXY_REQUIRED:-false}"
PROXY_NODE_NAME="${PROXY_NODE_NAME:-}"
CONTROLLER_PORT="${PROXY_CONTROLLER_PORT:-9090}"

mkdir -p "${PROXY_DIR}"
cd "${PROXY_DIR}"

echo "[INFO] Downloading mihomo ${MIHOMO_VERSION}..."
ARCHIVE="mihomo-linux-amd64-${MIHOMO_VERSION}.gz"
if ! curl --retry 3 --retry-delay 5 --retry-all-errors -fsSL -o "${ARCHIVE}" \
	"https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VERSION}/${ARCHIVE}"; then
	echo "[WARN] Failed to download mihomo ${MIHOMO_VERSION}, skip proxy setup"
	if [[ "${PROXY_REQUIRED}" == "true" ]]; then
		exit 1
	fi
	exit 0
fi
gunzip -f "${ARCHIVE}"
chmod +x "mihomo-linux-amd64-${MIHOMO_VERSION}"
MIHOMO_BIN="${PROXY_DIR}/mihomo-linux-amd64-${MIHOMO_VERSION}"

PROXY_PROVIDERS_YAML=""
CHECKIN_USE_YAML=""
SUB_EXCLUDE_FILTER='剩余流量|套餐到期|建议：|丢失|官网|丨V6'

append_subscription_provider() {
	local provider_name="$1"
	local sub_url="$2"
	local sub_path="$3"
	local quoted_url
	quoted_url="$(SUB_URL="${sub_url}" python3 -c 'import json, os; print(json.dumps(os.environ["SUB_URL"]))')"
	PROXY_PROVIDERS_YAML+="  ${provider_name}:
    type: http
    url: ${quoted_url}
    proxy: DIRECT
    interval: 3600
    path: ${sub_path}
    exclude-filter: \"${SUB_EXCLUDE_FILTER}\"
    health-check:
      enable: true
      interval: 300
      url: https://www.gstatic.com/generate_204
"
	CHECKIN_USE_YAML+="      - ${provider_name}
"
}

if [[ -n "${PROXY_SUBSCRIPTION_URL:-}" || -n "${PROXY_SUBSCRIPTION_URL_2:-}" ]]; then
	if [[ -n "${PROXY_SUBSCRIPTION_URL:-}" ]]; then
		echo "[INFO] Using remote Mihomo subscription provider"
		append_subscription_provider "subscription" "${PROXY_SUBSCRIPTION_URL}" "./subscription.yaml"
	fi
	if [[ -n "${PROXY_SUBSCRIPTION_URL_2:-}" ]]; then
		echo "[INFO] Using second remote Mihomo subscription provider"
		append_subscription_provider "subscription_2" "${PROXY_SUBSCRIPTION_URL_2}" "./subscription_2.yaml"
	fi
fi

CUSTOM_NODES_PROVIDER=""
if [[ -n "${PROXY_NODES:-}" ]]; then
	if [[ -n "${PROXY_SUBSCRIPTION_URL:-}" || -n "${PROXY_SUBSCRIPTION_URL_2:-}" ]]; then
		CUSTOM_NODES_PROVIDER="custom_nodes"
		CUSTOM_NODES_FILE="./custom_nodes.yaml"
	else
		CUSTOM_NODES_PROVIDER="subscription"
		CUSTOM_NODES_FILE="./subscription.yaml"
	fi
	echo "[INFO] Converting private proxy nodes to a local Mihomo provider..."
	PROXY_NODES="${PROXY_NODES}" python3 - > "${CUSTOM_NODES_FILE}" <<'PY'
import base64
import json
import os
from urllib.parse import parse_qs, unquote, urlparse


def quote(value):
	return json.dumps(str(value), ensure_ascii=False)


def decode_vmess(value):
	payload = value.split('://', 1)[1].strip()
	payload += '=' * (-len(payload) % 4)
	return json.loads(base64.urlsafe_b64decode(payload).decode('utf-8'))


def vless_node(url, index):
	p = urlparse(url)
	query = parse_qs(p.query)
	name = unquote(p.fragment) or f'vless-{index}'
	node = {
		'name': name,
		'type': 'vless',
		'server': p.hostname,
		'port': p.port or 443,
		'uuid': unquote(p.username or ''),
		'udp': True,
		'network': query.get('type', ['tcp'])[0],
		'tls': query.get('security', [''])[0] in {'tls', 'reality'},
	}
	encryption = query.get('encryption', [''])[0]
	if encryption and encryption != 'none':
		node['encryption'] = encryption
	if query.get('flow', [''])[0]:
		node['flow'] = query['flow'][0]
	if query.get('sni', [''])[0]:
		node['servername'] = query['sni'][0]
	if query.get('fp', [''])[0]:
		node['client-fingerprint'] = query['fp'][0]
	if query.get('security', [''])[0] == 'reality':
		reality_opts = {
			'public-key': query.get('pbk', [''])[0],
			'short-id': query.get('sid', [''])[0],
		}
		if encryption.startswith('mlkem768'):
			reality_opts['support-x25519mlkem768'] = True
		node['reality-opts'] = reality_opts
	return node


def hysteria2_node(url, index):
	parsed = urlparse(url)
	query = parse_qs(parsed.query)
	name = unquote(parsed.fragment) or f'hysteria2-{index}'
	password = unquote(parsed.username or '')
	if not parsed.hostname or not password:
		raise SystemExit(f'invalid Hysteria2 endpoint at line {index}')
	node = {
		'name': name,
		'type': 'hysteria2',
		'server': parsed.hostname,
		'port': parsed.port or 443,
		'password': password,
	}
	if query.get('mport', [''])[0]:
		node['ports'] = query['mport'][0]
	if query.get('sni', [''])[0]:
		node['sni'] = query['sni'][0]
	if query.get('insecure', [''])[0].lower() in {'1', 'true'}:
		node['skip-cert-verify'] = True
	pin = query.get('pinSHA256', [''])[0] or query.get('pinsha256', [''])[0]
	if pin:
		node['fingerprint'] = pin
	if query.get('obfs', [''])[0]:
		node['obfs'] = query['obfs'][0]
	if query.get('obfs-password', [''])[0]:
		node['obfs-password'] = query['obfs-password'][0]
	return node


def socks_node(url, index):
	p = urlparse(url)
	encoded_auth = unquote(p.username or '')
	encoded_auth += '=' * (-len(encoded_auth) % 4)
	try:
		auth = base64.urlsafe_b64decode(encoded_auth).decode('utf-8')
	except Exception as exc:
		raise SystemExit(f'invalid SOCKS credentials at line {index}: {exc}') from exc
	if ':' not in auth:
		raise SystemExit(f'invalid SOCKS credentials at line {index}')
	username, password = auth.split(':', 1)
	if not p.hostname or not p.port:
		raise SystemExit(f'invalid SOCKS endpoint at line {index}')
	return {
		'name': unquote(p.fragment) or f'socks-{index}',
		'type': 'socks5',
		'server': p.hostname,
		'port': p.port,
		'username': username,
		'password': password,
		'udp': True,
	}


def vmess_node(url, index):
	payload = decode_vmess(url)
	name = payload.get('ps') or f'vmess-{index}'
	node = {
		'name': name,
		'type': 'vmess',
		'server': payload['add'],
		'port': int(payload.get('port', 443)),
		'uuid': payload['id'],
		'alterId': int(payload.get('aid', 0)),
		'cipher': payload.get('scy', 'auto') or 'auto',
		'udp': True,
		'tls': payload.get('tls') == 'tls',
		'network': payload.get('net', 'ws'),
	}
	if payload.get('sni'):
		node['servername'] = payload['sni']
	if payload.get('net') == 'ws':
		node['ws-opts'] = {
			'path': payload.get('path', '/') or '/',
			'headers': {'Host': payload.get('host', '')},
		}
	return node


nodes = []
for index, raw in enumerate(os.environ['PROXY_NODES'].splitlines(), 1):
	raw = raw.strip()
	if not raw:
		continue
	if raw.startswith('vless://'):
		nodes.append(vless_node(raw, index))
	elif raw.startswith('vmess://'):
		nodes.append(vmess_node(raw, index))
	elif raw.startswith('socks://'):
		nodes.append(socks_node(raw, index))
	elif raw.startswith(('hysteria2://', 'hy2://')):
		nodes.append(hysteria2_node(raw, index))
	else:
		raise SystemExit(f'unsupported proxy node scheme at line {index}')

if not nodes:
	raise SystemExit('PROXY_NODES contains no usable nodes')

print('proxies:')
for node in nodes:
	print(f'  - name: {quote(node.pop("name"))}')
	for key, value in node.items():
		if isinstance(value, dict):
			print(f'    {key}:')
			for subkey, subvalue in value.items():
				if isinstance(subvalue, dict):
					print(f'      {subkey}:')
					for leafkey, leafvalue in subvalue.items():
						print(f'        {leafkey}: {quote(leafvalue)}')
				else:
					print(f'      {subkey}: {quote(subvalue) if isinstance(subvalue, str) else str(subvalue).lower()}')
		elif isinstance(value, str):
			print(f'    {key}: {quote(value)}')
		else:
			print(f'    {key}: {str(value).lower()}')
PY
	PROXY_PROVIDERS_YAML+="  ${CUSTOM_NODES_PROVIDER}:
    type: file
    path: ${CUSTOM_NODES_FILE}
    health-check:
      enable: true
      interval: 300
      url: https://www.gstatic.com/generate_204
"
	CHECKIN_USE_YAML+="      - ${CUSTOM_NODES_PROVIDER}
"
fi

cat > config.yaml <<EOF
mixed-port: ${PROXY_PORT}
external-controller: 127.0.0.1:${CONTROLLER_PORT}
allow-lan: false
ipv6: false
mode: rule
log-level: warning
unified-delay: true

proxy-providers:
${PROXY_PROVIDERS_YAML}
proxy-groups:
  - name: CHECKIN
    type: select
    use:
${CHECKIN_USE_YAML}
rules:
  - MATCH,CHECKIN
EOF

echo "[INFO] Starting mihomo on 127.0.0.1:${PROXY_PORT}..."
nohup "${MIHOMO_BIN}" -d "${PROXY_DIR}" -f config.yaml > mihomo.log 2>&1 &
echo $! > mihomo.pid

switch_checkin_node() {
	local node_name="$1"
	local payload
	payload="$(NODE_NAME="${node_name}" python3 -c 'import json, os; print(json.dumps({"name": os.environ["NODE_NAME"]}))')"
	curl -fsS --max-time 5 -X PUT \
		-H 'Content-Type: application/json' \
		-d "${payload}" \
		"http://127.0.0.1:${CONTROLLER_PORT}/proxies/CHECKIN" -o /dev/null 2>/dev/null
}

if [[ -n "${PROXY_NODE_NAME}" ]]; then
	echo "[INFO] Pinning proxy group CHECKIN to node: ${PROXY_NODE_NAME}"
	SELECTED=false
	for attempt in $(seq 1 30); do
		if switch_checkin_node "${PROXY_NODE_NAME}"; then
			SELECTED=true
			break
		fi
		sleep 1
	done
	if [[ "${SELECTED}" != "true" ]]; then
		echo "[FAILED] Unable to select proxy node: ${PROXY_NODE_NAME}"
		tail -n 30 mihomo.log || true
		if [[ "${PROXY_REQUIRED}" == "true" ]]; then
			exit 1
		fi
	fi
fi

EXPECTED_PROVIDERS=""
if [[ -n "${PROXY_SUBSCRIPTION_URL:-}" ]]; then
	EXPECTED_PROVIDERS+=" subscription"
fi
if [[ -n "${PROXY_SUBSCRIPTION_URL_2:-}" ]]; then
	EXPECTED_PROVIDERS+=" subscription_2"
fi
if [[ "${CUSTOM_NODES_PROVIDER}" == "custom_nodes" ]]; then
	EXPECTED_PROVIDERS+=" custom_nodes"
fi
if [[ -n "${EXPECTED_PROVIDERS}" ]]; then
	PROVIDERS_READY=false
	LAST_PROVIDER_SUMMARY=""
	for attempt in $(seq 1 15); do
		if PROVIDERS_JSON="$(curl -fsS --max-time 3 "http://127.0.0.1:${CONTROLLER_PORT}/providers/proxies" 2>/dev/null)"; then
			if [[ -z "${PROVIDERS_JSON}" ]]; then
				break
			fi
		else
			sleep 1
			continue
		fi
		PROVIDER_CHECK="$(EXPECTED="${EXPECTED_PROVIDERS}" python3 -c '
import json, os, sys
expected = os.environ["EXPECTED"].split()
data = json.load(sys.stdin)
providers = data.get("providers", {})
counts = {name: len(providers.get(name, {}).get("proxies") or []) for name in expected}
summary = ", ".join(f"{name}={counts[name]}" for name in expected)
ready = all(counts[name] > 0 for name in expected)
print(("1" if ready else "0") + "|" + summary)
' <<<"${PROVIDERS_JSON}" 2>/dev/null || true)"
		LAST_PROVIDER_SUMMARY="${PROVIDER_CHECK#*|}"
		if [[ "${PROVIDER_CHECK}" == 1\|* ]]; then
			PROVIDERS_READY=true
			break
		fi
		sleep 1
	done
	if [[ -n "${LAST_PROVIDER_SUMMARY}" ]]; then
		echo "[INFO] Proxy providers loaded: ${LAST_PROVIDER_SUMMARY}"
		if [[ "${PROVIDERS_READY}" != "true" ]]; then
			echo "[WARN] Not all subscription providers loaded within 15s (${LAST_PROVIDER_SUMMARY}); continuing with available nodes"
		fi
	fi
fi

PROXY_URL="http://127.0.0.1:${PROXY_PORT}"
ENCODED_TEST_URL="$(PROXY_TEST_URL="${PROXY_TEST_URL}" python3 -c 'import os, urllib.parse; print(urllib.parse.quote(os.environ["PROXY_TEST_URL"], safe=""))')"
DELAY_URL="http://127.0.0.1:${CONTROLLER_PORT}/group/CHECKIN/delay?url=${ENCODED_TEST_URL}&timeout=5000"
MAX_ATTEMPTS=45
if [[ -z "${PROXY_NODE_NAME}" ]]; then
	MAX_ATTEMPTS=15
fi
READY=false
GROUP_TESTED=false
for attempt in $(seq 1 "${MAX_ATTEMPTS}"); do
	if curl -fsS -x "${PROXY_URL}" --max-time 10 "${PROXY_TEST_URL}" -o /dev/null 2>/dev/null; then
		READY=true
		break
	fi
	if [[ -z "${PROXY_NODE_NAME}" ]]; then
		DELAY_JSON="$(curl -fsS --max-time 15 "${DELAY_URL}" 2>/dev/null || true)"
		if [[ -n "${DELAY_JSON}" ]]; then
			GROUP_TESTED=true
			while IFS= read -r candidate; do
				[[ -z "${candidate}" ]] && continue
				if switch_checkin_node "${candidate}" && curl -fsS -x "${PROXY_URL}" --max-time 10 "${PROXY_TEST_URL}" -o /dev/null 2>/dev/null; then
					echo "[INFO] Selected healthy proxy node: ${candidate}"
					READY=true
					break 2
				fi
			done < <(python3 -c '
import json, sys
data = json.load(sys.stdin)
if isinstance(data, dict):
    pairs = [(d, n) for n, d in data.items() if isinstance(d, (int, float)) and d > 0 and n not in {"DIRECT", "REJECT"}]
    for _, name in sorted(pairs)[:10]:
        print(name)
' <<<"${DELAY_JSON}" 2>/dev/null || true)
		fi
	fi
	echo "[INFO] Waiting for proxy health check (${attempt}/${MAX_ATTEMPTS})..."
	sleep 2
done

if [[ "${READY}" != "true" ]]; then
	echo "[FAILED] Proxy health check failed for ${PROXY_TEST_URL}"
	tail -n 30 mihomo.log || true
	if [[ -f mihomo.pid ]]; then
		kill "$(cat mihomo.pid)" 2>/dev/null || true
	fi
	if [[ "${PROXY_REQUIRED}" == "true" ]]; then
		exit 1
	fi
	exit 0
fi

if [[ -z "${PROXY_NODE_NAME}" && "${GROUP_TESTED}" != "true" ]]; then
	# Warm up Mihomo alive status across all nodes so get_mihomo_nodes() filters out dead nodes.
	curl -fsS --max-time 10 "${DELAY_URL}" -o /dev/null 2>/dev/null || true
fi

echo "[SUCCESS] Proxy is ready: ${PROXY_URL}"
echo "[INFO] Proxy is scoped to CHECKIN_PROXY_URL (browser/python only, not global HTTP_PROXY)"
if [[ -n "${GITHUB_ENV:-}" ]]; then
	echo "CHECKIN_PROXY_URL=${PROXY_URL}" >> "${GITHUB_ENV}"
fi
