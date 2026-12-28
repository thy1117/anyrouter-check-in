from itertools import product
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path('.github/workflows/checkin.yml')
PROBE = Path('scripts/probe_proxy_nodes.py')
FLAGS = (
	'sidrune_checkin_only',
	'gorouter_status_only',
	'sidrune_exchange_only',
	'sheapi_proxy_only',
	'proxy_probe_only',
)


def _workflow_job_runs(job_if, flags):
	expression = job_if.removeprefix('${{ ').removesuffix(' }}')
	expression = expression.replace("github.event_name != 'workflow_dispatch'", 'False')
	expression = expression.replace("github.event_name == 'workflow_dispatch'", 'True')
	for name, value in flags.items():
		expression = expression.replace(f'inputs.{name}', str(value))
	expression = expression.replace('&&', ' and ').replace('||', ' or ').replace('!', ' not ')
	return bool(eval(expression, {'__builtins__': {}}, {}))


def test_proxy_probe_is_read_only_and_loads_both_subscriptions():
	config = yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))
	trigger = config.get('on') or config.get(True)
	assert trigger['workflow_dispatch']['inputs']['proxy_probe_only']['default'] is False
	job = config['jobs']['proxy-node-probe']
	assert job['permissions'] == {'contents': 'read'}
	commands = '\n'.join(step.get('run', '') for step in job['steps'])
	assert 'uv run python -m scripts.probe_proxy_nodes --exit' in commands
	uses = [step.get('uses', '') for step in job['steps']]
	assert any(item.startswith('actions/cache/restore@') for item in uses)
	assert not any('cache/save' in item for item in uses)
	assert 'CHECKIN_91TOKEN_PROXY_NODES: ${{ inputs.checkin_proxy_nodes }}' in WORKFLOW.read_text(encoding='utf-8')
	assert 'uv run checkin.py' not in commands and 'checkin.py' not in commands
	setup = next(step for step in job['steps'] if 'setup_mihomo_proxy.sh' in step.get('run', ''))
	assert set(setup['env']) == {
		'PROXY_SUBSCRIPTION_URL',
		'PROXY_SUBSCRIPTION_URL_2',
		'PROXY_NODES',
		'PROXY_NODES_EXTRA',
		'PROXY_TEST_URL',
		'MIHOMO_VERSION',
		'PROXY_REQUIRED',
	}
	source = PROBE.read_text(encoding='utf-8')
	assert 'check_in_submitted_count' in source
	assert 'checkip.amazonaws.com' in source
	assert '91token.com' not in source
	assert 'login' not in source.lower()


@pytest.mark.parametrize('values', product([False, True], repeat=len(FLAGS)))
def test_proxy_probe_excludes_every_other_dispatch_job(values):
	config = yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))
	flags = dict(zip(FLAGS, values))
	runs = {
		name: _workflow_job_runs(config['jobs'][name]['if'], flags)
		for name in (
			'checkin',
			'gorouter-status',
			'sidrune-exchange-test',
			'sheapi-proxy-test',
			'sidrune-checkin-test',
			'proxy-node-probe',
		)
	}
	assert runs['proxy-node-probe'] is (
		flags['proxy_probe_only']
		and not flags['sidrune_checkin_only']
		and not flags['gorouter_status_only']
		and not flags['sidrune_exchange_only']
		and not flags['sheapi_proxy_only']
	)
	assert sum(runs.values()) <= 1
def test_exit_probe_skips_occupied_and_shared_exits():
	from datetime import datetime, timezone

	from scripts.probe_proxy_nodes import exit_probe_order, take_unused, used_exit_ips

	now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
	state = {
		'provider': {
			'kept': {'node': 'used-a', 'ip': '203.0.113.10', 'assigned_at': '2026-12-28T11:00:00+00:00'},
			'__cooldown__:used-b': {
				'node': 'used-b',
				'ip': '203.0.113.11',
				'assigned_at': '2026-12-28T11:00:00+00:00',
			},
			'stale': {'node': 'old', 'ip': '203.0.113.12', 'assigned_at': '2026-12-27T11:00:00+00:00'},
		}
	}
	used = used_exit_ips(state, now=now, extra='203.0.113.13')
	assert used == {'203.0.113.10', '203.0.113.11', '203.0.113.13'}
	order = exit_probe_order(['Fast-B1-1', 'custom-a', 'US-Balancer-01', 'custom-b'])
	assert order[:2] == ['custom-b', 'custom-a']
	unused = take_unused(
		[
			('custom-b', '203.0.113.10'),
			('custom-a', '198.51.100.8'),
			('custom-c', '198.51.100.8'),
			('custom-d', '198.51.100.9'),
		],
		used,
		1,
	)
	assert unused == [{'node': 'custom-a', 'ip': '198.51.100.8'}]
