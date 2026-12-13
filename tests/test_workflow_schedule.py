import re
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).parent.parent / '.github' / 'workflows' / 'checkin.yml'


@pytest.mark.parametrize('removed_slot', range(132, 139))
def test_retired_newcodex_secrets_are_absent_from_every_workflow(removed_slot):
	for workflow in WORKFLOW.parent.glob('*.yml'):
		identifiers = set(re.findall(r'\bEXTRA_ACCOUNTS_\d+\b', workflow.read_text(encoding='utf-8')))
		assert f'EXTRA_ACCOUNTS_{removed_slot}' not in identifiers


def test_retired_sidrune_and_42_slots_are_absent_from_every_workflow():
	retired = {f'EXTRA_ACCOUNTS_{n}' for n in (5, 69, 70, 71, 72, *range(98, 110), 120, 121)}
	for workflow in WORKFLOW.parent.iterdir():
		if workflow.suffix in {'.yml', '.yaml'}:
			identifiers = set(re.findall(r'\bEXTRA_ACCOUNTS_\d+\b', workflow.read_text(encoding='utf-8')))
			assert not retired & identifiers


def test_checkin_workflow_is_dispatch_only_for_external_scheduler():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'schedule:' not in text
	assert 'workflow_dispatch:' in text
	assert 'CHECKIN_TARGET_ACCOUNTS: ${{ inputs.target_accounts }}' in text
	assert 'CHECKIN_DAILY_STATE_FILE: checkin-state/daily-success.json' in text
	assert 'CHECKIN_STATE_GITHUB_TOKEN: ${{ github.token }}' in text
	assert "CHECKIN_TARGET_ACCOUNTS: ${{ github.event_name == 'schedule'" not in text
	assert 'NOTIFY_EVERY_RUN: true' in text
	assert "CHECKIN_DISABLE_NOTIFICATIONS: 'true'" in text


def test_removed_fate_secret_is_not_wired_into_workflow():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'EXTRA_ACCOUNTS_24' not in text


def test_removed_account_secrets_are_not_wired_into_workflow():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'EXTRA_ACCOUNTS_3: ${{ secrets.EXTRA_ACCOUNTS_3 }}' in text
	assert 'EXTRA_ACCOUNTS_33: ${{ secrets.EXTRA_ACCOUNTS_33 }}' in text
	for removed_slot in (
		2,
		15,
		17,
		18,
		22,
		25,
		27,
		28,
		29,
		30,
		31,
		32,
		35,
		64,
		65,
		83,
		84,
		85,
		*range(88, 98),
		118,
		119,
		124,
	):
		# 用完整赋值行比对，否则 EXTRA_ACCOUNTS_2 会被 EXTRA_ACCOUNTS_20 之类的前缀误判。
		assert f'EXTRA_ACCOUNTS_{removed_slot}: ' not in text


def test_retired_aiaiai_slots_are_absent_from_every_workflow():
	retired = {f'EXTRA_ACCOUNTS_{n}' for n in (11, 40, 53, 66)}
	for workflow in WORKFLOW.parent.iterdir():
		if workflow.suffix in {'.yml', '.yaml'}:
			identifiers = set(re.findall(r'\bEXTRA_ACCOUNTS_\d+\b', workflow.read_text(encoding='utf-8')))
			assert not retired & identifiers


def test_motomoto_secret_is_wired_into_workflow():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'EXTRA_ACCOUNTS_36: ${{ secrets.EXTRA_ACCOUNTS_36 }}' in text


def test_gemai_secret_is_wired_into_workflow():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'EXTRA_ACCOUNTS_34: ${{ secrets.EXTRA_ACCOUNTS_34 }}' in text


def test_ruachat_secret_is_wired_into_workflow():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'EXTRA_ACCOUNTS_37: ${{ secrets.EXTRA_ACCOUNTS_37 }}' in text


def test_production_routing_is_unchanged():
	text = WORKFLOW.read_text(encoding='utf-8').split('\n  xiaobai-test:')[0]

	assert 'PROXY_SUBSCRIPTION_URL:' in text
	assert 'PROXY_SUBSCRIPTION_URL_2: ${{ secrets.PROXY_SUBSCRIPTION_URL_2 }}' in text
	assert '${{ secrets.PROXY_NODES_BACKUP_ORACLE_SG }}' not in text
	assert '${{ secrets.PROXY_NODE_RAILWAY }}' not in text
	assert 'glados-proxy-assignments-' in text
	assert 'PROXY_NODE_NAME:' not in text
	assert 'run: bash scripts/setup_mihomo_proxy.sh' in text
	assert 'run: bash scripts/stop_mihomo_proxy.sh' in text
	assert 'PROXY_NODE_NAME: jiakuan' not in text


def test_sheapi_secrets_are_wired_without_removing_existing_secrets():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'EXTRA_ACCOUNTS_10: ${{ secrets.EXTRA_ACCOUNTS_10 }}' in text
	assert 'EXTRA_ACCOUNTS_38: ${{ secrets.EXTRA_ACCOUNTS_38 }}' in text
	assert 'EXTRA_ACCOUNTS_39: ${{ secrets.EXTRA_ACCOUNTS_39 }}' in text
	assert 'EXTRA_ACCOUNTS_41: ${{ secrets.EXTRA_ACCOUNTS_41 }}' in text
	assert 'EXTRA_ACCOUNTS_125: ${{ secrets.EXTRA_ACCOUNTS_125 }}' in text
	assert 'EXTRA_ACCOUNTS_126: ${{ secrets.EXTRA_ACCOUNTS_126 }}' in text


def test_single_account_test_cannot_run_production_job():
	text = WORKFLOW.read_text(encoding='utf-8')
	assert (
		"github.event_name != 'workflow_dispatch' || !(inputs.gorouter_status_only || inputs.xiaobai_test || inputs.xiaobai_config_only || inputs.sheapi_proxy_only || inputs.sidrune_exchange_only || inputs.sidrune_checkin_only)"
		in text
	)
	assert (
		"github.event_name == 'workflow_dispatch' && !inputs.sidrune_checkin_only && !inputs.gorouter_status_only && !inputs.sidrune_exchange_only && !inputs.sheapi_proxy_only && (inputs.xiaobai_test || inputs.xiaobai_config_only)"
		in text
	)
	assert (
		"github.event_name == 'workflow_dispatch' && !inputs.sidrune_checkin_only && !inputs.gorouter_status_only && inputs.sidrune_exchange_only"
		in text
	)
	test_job = text.split('\n  xiaobai-test:', 1)[1].split('\n  sheapi-proxy-test:', 1)[0]
	runner = test_job.split('    - name: 只验证指定的小白账号\n', 1)[1].split('\n    - ', 1)[0]
	script = runner.split('      run: |\n', 1)[1]
	assert [line.strip() for line in script.splitlines() if line.strip()] == [
		'if [ "$XIAOBAI_CONFIG_ONLY" = "true" ] || [ "$XIAOBAI_STATUS_ONLY" != "false" ]; then',
		'uv run python -m scripts.check_xiaobai',
		'else',
		'xvfb-run -a --server-args="-screen 0 1920x1080x24" uv run python -m scripts.check_xiaobai',
		'fi',
	]
	assert 'run checkin.py' not in test_job
	assert 'TELEGRAM_BOT_TOKEN' not in test_job
	assert 'ANYROUTER_ACCOUNTS' not in test_job
	assert 'PROXY_NODE_NAME: Oracle-SG' in test_job
	assert 'XIAOBAI_CONFIG_ONLY: ${{ inputs.xiaobai_config_only }}' in runner
	assert 'XIAOBAI_STATUS_ONLY: ${{ inputs.xiaobai_status_only }}' in test_job


def test_xiaobai_browser_installation_is_limited_to_actual_checkin():
	text = WORKFLOW.read_text(encoding='utf-8')
	test_job = text.split('\n  xiaobai-test:', 1)[1].split('\n  sheapi-proxy-test:', 1)[0]
	steps = test_job.split('\n    - ')
	browser_steps = [step for step in steps if 'path: ~/.cloakbrowser' in step or 'cloakbrowser install' in step]
	assert len(browser_steps) == 2
	for step in browser_steps:
		assert '\n      if: ${{ !inputs.xiaobai_config_only && !inputs.xiaobai_status_only }}\n' in step
	installation = next(step for step in browser_steps if 'cloakbrowser install' in step)
	assert 'uv run python -m playwright install-deps chromium' in installation
	assert 'command -v xvfb-run' in installation
	assert 'sudo apt-get install -y xvfb' in installation
	assert 'uv run python -m cloakbrowser install' in installation
	assert "CHECKIN_HEADLESS: 'false'" in test_job


def test_token_state_uses_short_lived_token_and_ciphertext_only():
	text = WORKFLOW.read_text(encoding='utf-8')
	assert 'XIAOBAI_STATE_GITHUB_TOKEN: ${{ github.token }}' in text
	assert 'XIAOBAI_TOKEN_STATE_KEY: ${{ secrets.XIAOBAI_TOKEN_STATE_KEY }}' in text
	assert 'cancel-in-progress: false' in text
	assert 'path: .xiaobai-token-recovery/*.fernet' in text


def test_config_only_lookup_skips_proxy_and_reaches_safe_entrypoint():
	text = WORKFLOW.read_text(encoding='utf-8')
	test_job = text.split('\n  xiaobai-test:')[1]
	assert 'xiaobai_config_only:' in text
	assert 'XIAOBAI_CONFIG_ONLY: ${{ inputs.xiaobai_config_only }}' in test_job
	assert '配置单账号 Oracle SG 测试代理\n      if: ${{ !inputs.xiaobai_config_only }}' in test_job


def test_superapi_secret_60_is_wired_into_workflow():
	text = WORKFLOW.read_text(encoding='utf-8')

	assert 'EXTRA_ACCOUNTS_13: ${{ secrets.EXTRA_ACCOUNTS_13 }}' in text
	assert 'EXTRA_ACCOUNTS_46: ${{ secrets.EXTRA_ACCOUNTS_46 }}' in text
	assert 'EXTRA_ACCOUNTS_52: ${{ secrets.EXTRA_ACCOUNTS_52 }}' in text
	assert 'EXTRA_ACCOUNTS_60: ${{ secrets.EXTRA_ACCOUNTS_60 }}' in text
	assert 'EXTRA_ACCOUNTS_61: ${{ secrets.EXTRA_ACCOUNTS_61 }}' in text
	assert 'EXTRA_ACCOUNTS_63: ${{ secrets.EXTRA_ACCOUNTS_63 }}' in text


def test_retired_kapibala_secret_is_absent_from_every_workflow():
	for workflow in WORKFLOW.parent.iterdir():
		if workflow.suffix in {'.yml', '.yaml'}:
			assert not re.search(r'\bEXTRA_ACCOUNTS_62\b', workflow.read_text(encoding='utf-8'))


def test_sheapi_proxy_test_only_loads_subscription_and_requires_seven_ips():
	text = WORKFLOW.read_text(encoding='utf-8')
	job = text.split('\n  sheapi-proxy-test:')[1]
	assert (
		"github.event_name == 'workflow_dispatch' && !inputs.sidrune_checkin_only && !inputs.gorouter_status_only && !inputs.sidrune_exchange_only && inputs.sheapi_proxy_only"
		in job
	)
	assert 'contents: read' in job
	assert 'secrets.PROXY_SUBSCRIPTION_URL' in job
	assert 'ACCOUNTS' not in job and 'TOKEN' not in job and 'checkin.py' not in job
	assert 'range(1117, 1124)' in job
	assert "assert len({state[account]['ip'] for account in accounts}) == 7" in job
	assert 'glados-proxy-assignments-' in job
