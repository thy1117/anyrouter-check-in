import asyncio
import json
import os
from pathlib import Path

from checkin import run_nianhua_form_check_in
from utils.config import AccountConfig, AppConfig


async def main():
	if os.getenv('GITHUB_ACTIONS') != 'true' or os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch':
		print('只允许在 GitHub Actions 单账号任务中执行')
		return 1
	inputs = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())['inputs']
	username, _, user_id = inputs.get('target_accounts', '').strip().partition(':')
	if inputs.get('nianhua_test') != 'true' or not username or not user_id.isdecimal():
		print('请选择年华单账号测试并指定用户名和数字 ID')
		return 1
	try:
		entries = json.loads(os.environ.pop('NIANHUA_ACCOUNTS', ''))
	except json.JSONDecodeError:
		entries = None
	if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
		print('年华账号配置缺失或格式错误')
		return 1
	matches = [entry for entry in entries if entry.get('provider') == 'nianhua' and entry.get('username') == username]
	if len(matches) != 1:
		print('未找到唯一匹配的年华账号，未登录')
		return 1
	entry = matches[0]
	if entry.get('disabled') or not entry.get('password') or str(entry.get('api_user', user_id)) != user_id:
		print('账号已禁用、缺少密码或 ID 不符，未登录')
		return 1
	account = AccountConfig(
		cookies=None, provider='nianhua', username=username, password=entry['password'], api_user=user_id
	)
	provider = AppConfig.load_from_env().providers['nianhua']
	success, _, result = await run_nianhua_form_check_in(account, 'nianhua-test', provider)
	if not success or not result or result.get('checked_in_today') is not True:
		print((result or {}).get('check_in_error', '年华未确认今日签到'))
		return 1
	print('年华已确认本次签到' if result['check_in_submitted'] else '年华今日已签到，未重复提交')
	return 0


if __name__ == '__main__':
	raise SystemExit(asyncio.run(main()))
