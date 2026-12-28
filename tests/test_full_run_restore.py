from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import checkin
import checkin_october
from utils.config import AccountConfig

yaml = import_module('yaml')

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_provider_limits_pause_only_remaining_accounts_in_round(monkeypatch):
	engine = checkin_october.october
	providers = ['91token', 'sheapi', '91token', 'sheapi', 'other']
	accounts = [AccountConfig(cookies=None, provider=p, name=f'user-{i}') for i, p in enumerate(providers)]
	monkeypatch.setattr(engine.AppConfig, 'load_from_env', lambda: SimpleNamespace(providers={}))
	monkeypatch.setattr(engine, 'load_accounts_config', lambda: accounts)
	monkeypatch.setattr(engine, 'load_balance_hash', lambda: None)
	monkeypatch.setattr(engine, 'write_run_summary', Mock())
	monkeypatch.setattr(checkin_october, 'create_daily_success_state', lambda _: None)
	monkeypatch.setenv('CHECKIN_TARGET_ACCOUNTS', '')
	sender = Mock(return_value={'Telegram': True})
	monkeypatch.setattr(engine.notify, 'push_message', sender)
	runner = AsyncMock(
		side_effect=[
			(False, None, {'check_in_error': '91Token dashboard login: 91Token Turnstile incomplete (600010)'}),
			(False, None, {'check_in_error': 'Check-in failed - 该 IP 签到账号数量过多，请稍后再试'}),
			(False, None, {'check_in_error': '91Token dashboard login: 91Token Turnstile incomplete (600010)'}),
			(True, None, None),
		]
	)
	monkeypatch.setattr(engine, 'check_in_account', runner)
	with pytest.raises(SystemExit) as result:
		await checkin_october.main()
	assert result.value.code == 1
	assert [call.args[1] for call in runner.await_args_list] == [0, 1, 2, 4]
	message = sender.call_args.args[1]
	assert '签到结果：1/4 成功' in message
	assert '失败：3 个' in message
	assert '未执行：1 个（user-3）' in message
	assert '手动验证' not in message and '等待平台解除限制' in message


@pytest.mark.parametrize('legacy_input', [None, False, True])
def test_full_dispatch_uses_october_entrypoint_with_legacy_muse_input(legacy_input):
	import os
	import shutil
	import subprocess
	import tempfile

	workflow = yaml.safe_load((ROOT / '.github/workflows/checkin.yml').read_text())
	inputs = workflow.get('on', workflow.get(True))['workflow_dispatch']['inputs']
	assert inputs['manual_no_challenges']['type'] == 'boolean'
	assert inputs['manual_no_challenges']['default'] is False
	step = next(step for step in workflow['jobs']['checkin']['steps'] if step.get('name') == '执行签到')
	bash = shutil.which('bash')
	if bash is None and os.name == 'nt':
		git = shutil.which('git')
		if git:
			candidate = Path(git).resolve().parents[1] / 'bin' / 'bash.exe'
			if candidate.is_file():
				bash = str(candidate)
	if bash is None:
		pytest.skip('Bash is needed to execute the production workflow step')

	with tempfile.TemporaryDirectory(prefix='checkin-normal-') as directory:
		root = Path(directory)
		(root / 'xvfb-run').write_text(
			'#!/bin/sh\nif [ "$1" = "-a" ]; then shift; fi\ncase "$1" in --server-args=*) shift ;; esac\nexec "$@"\n',
			encoding='utf-8',
		)
		(root / 'uv').write_text('#!/bin/sh\nprintf "%s\\n" "$*" > observed.txt\n', encoding='utf-8')
		(root / 'xvfb-run').chmod(0o755)
		(root / 'uv').chmod(0o755)
		(root / 'workflow-step.sh').write_text(step['run'], encoding='utf-8')
		env = os.environ.copy()
		env.pop('CHECKIN_MANUAL_NO_CHALLENGES', None)
		if legacy_input is not None:
			env['CHECKIN_MANUAL_NO_CHALLENGES'] = str(legacy_input).lower()
		result = subprocess.run(
			[bash, '-c', 'PATH="$PWD:$PATH"; export PATH; bash workflow-step.sh'],
			cwd=root,
			env=env,
			capture_output=True,
			text=True,
			timeout=10,
		)
		assert result.returncode == 0, result.stderr
		assert (root / 'observed.txt').read_text(encoding='utf-8').strip() == 'run checkin_october.py'


@pytest.mark.asyncio
async def test_production_runs_skip_confirmed_accounts_and_notify_each_active_round(monkeypatch, tmp_path):
	workflow = yaml.safe_load((ROOT / '.github/workflows/checkin.yml').read_text())
	production_env = workflow['jobs']['checkin']['env']
	assert production_env['CHECKIN_DAILY_STATE_FILE'] == 'checkin-state/daily-success.json'
	assert production_env['CHECKIN_STATE_GITHUB_TOKEN'] == '${{ github.token }}'
	assert 'CHECKIN_DISABLE_NOTIFICATIONS' not in production_env
	accounts = [AccountConfig(cookies=None, provider='test', name=f'test-{i}') for i in range(3)]
	state_file = tmp_path / 'daily-success.json'
	monkeypatch.delenv('CHECKIN_DISABLE_NOTIFICATIONS', raising=False)
	for key, value in production_env.items():
		if isinstance(value, bool):
			monkeypatch.setenv(key, str(value).lower())
		elif isinstance(value, str) and not value.startswith('${{'):
			monkeypatch.setenv(key, value)
	monkeypatch.setenv('CHECKIN_TARGET_ACCOUNTS', '')
	monkeypatch.setenv('CHECKIN_DAILY_STATE_FILE', str(state_file))
	monkeypatch.delenv('CHECKIN_STATE_GITHUB_TOKEN', raising=False)
	for name in (
		'_run_account_checkin',
		'load_accounts_config',
		'main',
		'notify',
		'save_balance_hash',
		'check_in_account',
		'format_check_in_time',
		'load_balance_hash',
		'is_debug_enabled',
	):
		monkeypatch.setattr(checkin_october.october, name, getattr(checkin_october.october, name))
	checkin_october.configure_engine()
	monkeypatch.setattr(checkin_october.october, 'format_check_in_time', lambda: '2026-12-14 01:18:00')
	monkeypatch.setattr(checkin_october.october.AppConfig, 'load_from_env', lambda: SimpleNamespace(providers={}))
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: accounts)
	monkeypatch.setattr(checkin_october.october, 'load_balance_hash', lambda: None)
	saver = Mock()
	monkeypatch.setattr(checkin_october.october, 'save_balance_hash', saver)
	monkeypatch.setattr(checkin_october.october, 'is_debug_enabled', lambda: False)
	sender = Mock(return_value={'Telegram': True})
	monkeypatch.setattr(checkin.notify, 'push_message', sender)
	before = {'success': True, 'quota': 10.0, 'used_quota': 0.0}
	after = {'success': True, 'quota': 10.25, 'used_quota': 0.0}
	failed = {'check_in_error': '验证码未完成，签到未提交'}

	# Round 1: test-0 succeeds, test-1 and test-2 fail; all three are notified.
	runner = AsyncMock(side_effect=[(True, before, after), (False, None, failed), (False, None, failed)])
	monkeypatch.setattr(checkin_october.october, 'check_in_account', runner)
	with pytest.raises(SystemExit) as r1:
		await checkin_october.october.main()
	assert r1.value.code == 1
	assert runner.await_count == 3
	saver.assert_called_once()
	sender.assert_called_once()
	msg1 = sender.call_args.args[1]
	assert '签到结果：1/3 成功' in msg1
	assert '今日此前已成功' not in msg1
	assert 'test-0' in msg1 and 'test-1' in msg1 and 'test-2' in msg1

	# Round 2: test-0 is skipped and omitted from notification; test-1 succeeds, test-2 fails.
	sender.reset_mock()
	monkeypatch.setattr(checkin_october.october, 'format_check_in_time', lambda: '2026-12-14 09:09:00')
	runner.reset_mock(side_effect=True)
	runner.side_effect = [(True, before, after), (False, None, failed)]
	with pytest.raises(SystemExit) as r2:
		await checkin_october.october.main()
	assert r2.value.code == 1
	assert [call.args[0].name for call in runner.await_args_list] == ['test-1', 'test-2']
	assert [call.kwargs['provider_account_index'] for call in runner.await_args_list] == [1, 2]
	sender.assert_called_once()
	msg2 = sender.call_args.args[1]
	assert '签到结果：1/2 成功' in msg2
	assert '⏭️ 今日此前已成功：1 个；本次执行：2 个' in msg2
	assert 'test-1' in msg2 and 'test-2' in msg2
	assert 'test-0' not in msg2
	assert '今日此前已跳过' not in msg2
	assert saver.call_count == 1  # Partial round does not overwrite full balance hash.

	# Round 3: test-0 and test-1 are skipped and omitted from notification; test-2 succeeds.
	sender.reset_mock()
	monkeypatch.setattr(checkin_october.october, 'format_check_in_time', lambda: '2026-12-14 18:08:00')
	runner.reset_mock(side_effect=True)
	runner.side_effect = [(True, before, after)]
	with pytest.raises(SystemExit) as r3:
		await checkin_october.october.main()
	assert r3.value.code == 0
	assert [call.args[0].name for call in runner.await_args_list] == ['test-2']
	sender.assert_called_once()
	msg3 = sender.call_args.args[1]
	assert '签到结果：1/1 成功' in msg3
	assert '⏭️ 今日此前已成功：2 个；本次执行：1 个' in msg3
	assert 'test-2' in msg3
	assert 'test-0' not in msg3 and 'test-1' not in msg3
	assert '今日此前已跳过' not in msg3

	# Subsequent same-day run with 0 remaining accounts stays silent and exits 0.
	sender.reset_mock()
	runner.reset_mock(side_effect=True)
	with pytest.raises(SystemExit) as r4:
		await checkin_october.october.main()
	assert r4.value.code == 0
	runner.assert_not_awaited()
	sender.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('balance', [10, None])
async def test_original_api_confirmation_counts_without_new_balance_credit(monkeypatch, balance):
	monkeypatch.setenv('CHECKIN_TARGET_ACCOUNTS', '')
	monkeypatch.setenv('CHECKIN_DAILY_STATE_FILE', '')
	monkeypatch.setenv('NOTIFY_EVERY_RUN', 'true')
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: SimpleNamespace(providers={}))
	monkeypatch.setattr(
		checkin, 'load_accounts_config', lambda: [AccountConfig(cookies=None, provider='test', name='confirmed')]
	)
	monkeypatch.setattr(checkin, 'load_balance_hash', lambda: None)
	monkeypatch.setattr(checkin, 'save_balance_hash', Mock())
	monkeypatch.setattr(checkin, 'is_debug_enabled', lambda: False)
	info = {'success': True, 'quota': balance, 'used_quota': 0.0}
	monkeypatch.setattr(checkin, 'check_in_account', AsyncMock(return_value=(True, info, info)))
	sender = Mock(return_value={'Telegram': True})
	monkeypatch.setattr(checkin.notify, 'push_message', sender)
	with pytest.raises(SystemExit) as outcome:
		await checkin.main()
	assert outcome.value.code == 0
	sender.assert_called_once()
	message = sender.call_args.args[1]
	assert '签到结果：1/1 成功' in message
	assert '未确认到账' not in message
	assert '签到 +$' not in message
