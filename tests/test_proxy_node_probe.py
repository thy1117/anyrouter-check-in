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
	assert 'uv run python -m scripts.probe_proxy_nodes' in commands
	assert 'uv run checkin.py' not in commands and 'checkin.py' not in commands
	setup = next(step for step in job['steps'] if 'setup_mihomo_proxy.sh' in step.get('run', ''))
	assert set(setup['env']) == {
		'PROXY_SUBSCRIPTION_URL',
		'PROXY_SUBSCRIPTION_URL_2',
		'PROXY_NODES',
		'PROXY_TEST_URL',
		'MIHOMO_VERSION',
		'PROXY_REQUIRED',
	}
	source = PROBE.read_text(encoding='utf-8')
	assert 'check_in_submitted_count' in source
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
