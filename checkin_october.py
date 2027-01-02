"""Run the October 4 engine with current credentials and explicit site adapters.

The frozen source is kept separately so the rollback can be inspected against
852253d9befa060d2d14a941da110fa45fc22706 without rewriting current diagnostics.
"""

import os
import sys

import checkin as current
from legacy import checkin_20261004 as october
from utils.config import AccountConfig
from utils.daily_success import DailyStateError, create_daily_success_state
from utils.notification_layout import group_account_report

BASELINE_COMMIT = '852253d9befa060d2d14a941da110fa45fc22706'
BASELINE_DATE = '2026-10-04'
OCTOBER_PROVIDERS = frozenset(
	{
		'anyrouter',
		'agentrouter',
		'futureppo',
		'twinkle',
		'42w',
		'kapibala',
		'qingjiu',
		'nianhua',
		'sheapi',
		'aiaiai',
		'guyscode',
		'xiaobai',
		'ciyuan',
		'yuecheng',
		'elysiver',
		'windhub',
		'gorouter',
		'justwoker',
		'tabitoken',
		'laomo',
		'nhh123',
		'llmpm',
		'xiaojimao',
		'superapi',
		'gemai',
		'motomoto',
	}
)

# Save the original function before installing this module's routing adapter.
_october_dispatch = october._run_account_checkin
_october_requests = october.run_check_in_requests


def usable_balance(info):
	"""Older reporting assumes both balance fields exist; unavailable is not zero."""
	if current.get_available_balance(info) is None:
		return None
	try:
		used = current._balance_amount(info.get('used_quota'))
	except ValueError:
		return None
	return {**info, 'quota': current.get_available_balance(info), 'used_quota': used}


async def dispatch_account(account, account_name, provider):
	"""Use October for legacy sites; retain required post-October API contracts."""
	if (
		provider.name not in OCTOBER_PROVIDERS
		or provider.name in ('anyrouter', 'twinkle', 'ciyuan')
		or provider.api_style == 'xiaobai'
		or provider.login_in_page
		or provider.checkin_turnstile
	):
		result = await current._run_account_checkin(account, account_name, provider)
	else:
		result = await _october_dispatch(account, account_name, provider)
	success, before, after = result
	# Preserve the original provider outcome even if a supplementary balance read
	# failed. Keep errors available to the historical notification builder.
	return success, usable_balance(before) or _without_balance(before), usable_balance(after) or _without_balance(after)


def _without_balance(info):
	if info is None:
		return None
	return {key: value for key, value in info.items() if key not in ('quota', 'used_quota')} | {'success': False}


def load_current_accounts():
	accounts = current.load_accounts_config()
	target = os.getenv('CHECKIN_TARGET_ACCOUNTS', '').strip()
	if accounts and target:
		accounts = current.filter_accounts_by_target(accounts, target)
	if isinstance(october.notify, GroupedNotifications):
		october.notify.accounts = accounts or []
	return accounts


class GroupedNotifications:
	def __init__(self, sender):
		self.sender = sender
		self.accounts: list[AccountConfig] = []

	def push_message(self, title, content, msg_type='text'):
		return self.sender.push_message(title, group_account_report(content, self.accounts), msg_type=msg_type)


class TargetedNotifications:
	def push_message(self, *args, **kwargs):
		print('[INFO] Manual targeted account run: external push notification skipped')
		return {}


class DisabledNotifications:
	def push_message(self, *args, **kwargs):
		print('[INFO] External push notifications disabled by CHECKIN_DISABLE_NOTIFICATIONS')
		return {}


def dispatch_http(
	all_cookies: dict,
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	api_user_override: str | None = None,
	access_token_override: str | None = None,
	session_id_override: str | None = None,
	use_proxy: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""Keep SheApi's current PAT handling within the October HTTP dispatch."""
	runner = current.run_check_in_requests if provider_config.name == 'sheapi' else _october_requests
	return runner(
		all_cookies,
		account,
		account_name,
		provider_config,
		api_user_override=api_user_override,
		access_token_override=access_token_override,
		session_id_override=session_id_override,
		use_proxy=use_proxy,
	)


_STANDALONE_PROVIDERS = ('xiaobai', 'sheapi', 'superapi', 'guyscode', 'aiaiai', 'nianhua', 'twinkle')


async def main() -> None:
	"""Run October's loop while skipping accounts already confirmed earlier today."""
	if october.is_debug_enabled():
		print('[INFO] DEBUG_MODE enabled')
		proxy_server = os.getenv('CHECKIN_PROXY_URL', '').strip()
		if proxy_server:
			print(f'[INFO] Proxy endpoint available: {proxy_server} (enabled per provider use_proxy)')
		else:
			print('[INFO] CHECKIN_PROXY_URL not set; providers with use_proxy=true will run without proxy')
	else:
		print('[INFO] Debug mode disabled (set DEBUG_MODE=true to enable screenshots and verbose logs)')

	print('[SYSTEM] AnyRouter.top multi-account auto check-in script started')
	print(f'[TIME] Execution time: {october.format_check_in_time()}')

	app_config = october.AppConfig.load_from_env()
	print(f'[INFO] Loaded {len(app_config.providers)} provider configuration(s)')
	if october.is_debug_enabled():
		for provider_name, provider in sorted(app_config.providers.items()):
			print(
				f'[INFO] Provider "{provider_name}": use_proxy={provider.use_proxy}, '
				f'request_in_page={provider.request_in_page}'
			)

	accounts = october.load_accounts_config()
	if not accounts:
		error_msg = '[FAILED] Unable to load account configuration, program exits'
		print(error_msg)
		october.notify.push_message('AnyRouter Check-in Alert', error_msg, msg_type='text')
		sys.exit(1)

	print(f'[INFO] Found {len(accounts)} account configurations')

	target_accounts_env = os.getenv('CHECKIN_TARGET_ACCOUNTS', '').strip()
	daily_state = None if target_accounts_env else create_daily_success_state(october.format_check_in_time())
	last_balance_hash = october.load_balance_hash()

	round_success_count = 0
	attempted_count = 0
	skipped_count = 0
	total_count = len(accounts)
	notification_content: list[str] = []
	check_in_success_items: list[dict[str, str]] = []
	current_balances: dict[str, dict[str, float]] = {}
	account_check_in_details: dict[str, dict] = {}
	need_notify = False
	state_failed = False
	provider_account_counts: dict[str, int] = {}
	paused: dict[str, str] = {}
	deferred: list[str] = []

	try:
		for i, account in enumerate(accounts):
			account_key = f'account_{i + 1}'
			account_name = account.get_display_name(i)
			provider_account_index = provider_account_counts.get(account.provider, 0)
			provider_account_counts[account.provider] = provider_account_index + 1
			if daily_state and daily_state.contains(account, i):
				print(f'[SKIP] {account_name}: Confirmed successful today; no account request')
				skipped_count += 1
				continue
			if account.provider in paused:
				deferred.append(account_name)
				continue

			attempted_count += 1
			try:
				runner = (
					current.check_in_account
					if account.provider == '91token' and current._get_free_proxy_rotator() is not None
					else october.check_in_account
				)
				success, user_info_before, user_info_after = await runner(
					account,
					i,
					app_config,
					provider_account_index=provider_account_index,
				)
				if runner is current.check_in_account:
					user_info_before = usable_balance(user_info_before) or _without_balance(user_info_before)
					user_info_after = usable_balance(user_info_after) or _without_balance(user_info_after)
				if success:
					round_success_count += 1
					if daily_state:
						try:
							daily_state.mark_success(account, i)
						except DailyStateError as state_error:
							state_failed = True
							need_notify = True
							print(f'[FAILED] {state_error}')

				if not success:
					error = october.resolve_check_in_error(user_info_before, user_info_after)
					if account.provider == 'sheapi' and '该 IP 签到账号数量过多' in error:
						paused[account.provider] = 'SheApi 已达到 IP 签到账号上限，请等待平台解除限制'
					notification_content.append(f'❌ {account_name} · {error}')
					need_notify = True
					print(f'[NOTIFY] {account_name} failed, will send notification')
				elif account.provider in _STANDALONE_PROVIDERS:
					check_in_success_items.append(
						{
							'provider': account.provider,
							'name': account_name,
							'account_key': account_key,
						}
					)

				if user_info_after and user_info_after.get('success'):
					current_quota = user_info_after['quota']
					current_used = user_info_after['used_quota']
					current_balances[account_key] = {'quota': current_quota, 'used': current_used}

					if user_info_before and user_info_before.get('success'):
						before_quota = user_info_before['quota']
						before_used = user_info_before['used_quota']
						after_quota = user_info_after['quota']
						after_used = user_info_after['used_quota']

						total_before = before_quota + before_used
						total_after = after_quota + after_used

						account_check_in_details[account_key] = {
							'name': account_name,
							'provider': account.provider,
							'index': i,
							'before_quota': before_quota,
							'before_used': before_used,
							'after_quota': after_quota,
							'after_used': after_used,
							'check_in_reward': total_after - total_before,
							'usage_increase': after_used - before_used,
							'balance_change': after_quota - before_quota,
							'success': success,
						}
						extra_note = user_info_after.get('extra_note')
						if isinstance(extra_note, str) and extra_note.strip():
							account_check_in_details[account_key]['extra_note'] = extra_note.strip()

			except Exception as e:
				print(f'[FAILED] {account_name} processing exception: {e}')
				need_notify = True
				notification_content.append(f'[FAIL] {account_name} exception: {str(e)[:50]}...')
	finally:
		# ponytail: flush remote daily state once per round (local checkpoint still written per account);
		# move save() inside the loop if mid-run runner cancellation ever causes unwanted replays.
		if daily_state:
			try:
				daily_state.save()
			except DailyStateError as state_error:
				state_failed = True
				need_notify = True
				print(f'[FAILED] {state_error}')
			finally:
				daily_state.close()

	success_count = skipped_count + round_success_count
	failed_count = attempted_count - round_success_count

	current_balance_hash = october.generate_balance_hash(current_balances) if current_balances else None
	if current_balance_hash:
		if last_balance_hash is None:
			need_notify = True
			print('[NOTIFY] First run detected, will send notification with current balances')
		elif current_balance_hash != last_balance_hash:
			need_notify = True
			print('[NOTIFY] Balance changes detected, will send notification')
		else:
			print('[INFO] No balance changes detected')

	if current_balance_hash and not target_accounts_env and not skipped_count and not deferred:
		october.save_balance_hash(current_balance_hash)

	notify_every_run = october.should_notify_every_run()
	if notify_every_run and not need_notify and attempted_count:
		print('[NOTIFY] No failures or balance changes, but every-run notification is enabled')
	need_notify = (need_notify or notify_every_run) and (attempted_count > 0 or state_failed)

	if need_notify:
		if failed_count == 0 and not state_failed:
			result_icon = '✅'
		elif success_count > 0:
			result_icon = '⚠️'
		else:
			result_icon = '❌'
		summary = [
			f'{result_icon} 签到结果：{round_success_count}/{attempted_count} 成功',
			f'🕘 {october.format_check_in_time()}',
		]
		if skipped_count:
			summary.append(f'⏭️ 今日此前已成功：{skipped_count} 个；本次执行：{attempted_count} 个')
		if state_failed:
			summary.append('⚠️ 当日成功记录保存失败，请检查运行日志')
		if failed_count:
			summary.append(f'❌ 失败：{failed_count} 个')
		for reason in paused.values():
			summary.append(f'⏸️ 本轮暂停：{reason}')
		if deferred:
			summary.append(f'未执行：{len(deferred)} 个（{"、".join(deferred)}）')
		if notification_content:
			summary.extend(['', '❌ 失败详情', '\n'.join(notification_content)])
		if check_in_success_items:
			summary.extend(['', '✅ 独立签到成功'])
			grouped_items: dict[str, list[dict[str, str]]] = {}
			for item in check_in_success_items:
				grouped_items.setdefault(item['provider'], []).append(item)

			sorted_providers = sorted(
				grouped_items.keys(),
				key=lambda x: _STANDALONE_PROVIDERS.index(x) if x in _STANDALONE_PROVIDERS else 999,
			)
			for idx, p in enumerate(sorted_providers):
				if idx > 0:
					summary.append('')
				for item in sorted(grouped_items[p], key=lambda x: x['name']):
					acc_key = item.get('account_key')
					if acc_key and acc_key in account_check_in_details:
						summary.append(october.format_check_in_notification(account_check_in_details[acc_key]))
					else:
						summary.append(f'✅ {item["name"]} · 今日已签到')
		balance_lines = [
			october.format_check_in_notification(account_check_in_details[key])
			for key in sorted(
				account_check_in_details,
				key=lambda k: (
					account_check_in_details[k].get('provider', ''),
					account_check_in_details[k].get('index', 0),
				),
			)
			if account_check_in_details[key].get('provider') not in _STANDALONE_PROVIDERS
		]
		if balance_lines:
			summary.extend(['', '💰 余额明细', '\n'.join(balance_lines)])

		notify_content = '\n'.join(summary)
		screenshot_paths = october.take_pending_screenshots() if october.is_debug_enabled() else []
		if screenshot_paths:
			github_run_id = os.getenv('GITHUB_RUN_ID', '').strip()
			github_repo = os.getenv('GITHUB_REPOSITORY', '').strip()
			screenshot_hint = f'[SCREENSHOT] {len(screenshot_paths)} debug screenshot(s) saved'
			if github_run_id and github_repo:
				run_url = f'https://github.com/{github_repo}/actions/runs/{github_run_id}'
				screenshot_hint += f'. Download artifact `checkin-screenshots-{github_run_id}` from: {run_url}'
			else:
				screenshot_hint += ' to `checkin_screenshots/`'
			notify_content += f'\n\n{screenshot_hint}'

		print(notify_content)
		october.notify.push_message('AnyRouter Check-in Alert', notify_content, msg_type='text')
		print('[NOTIFY] Notification sent after check-in run')
	else:
		print('[INFO] All accounts successful and no balance changes detected, notification skipped')

	october.write_run_summary(success_count, total_count)
	sys.exit(0 if total_count > 0 and success_count == total_count and not state_failed else 1)


def configure_engine():
	"""Install bounded compatibility changes into the frozen engine only."""
	october._run_account_checkin = dispatch_account
	october.load_accounts_config = load_current_accounts
	october.main = main
	october.resolve_account_proxy_node = current.resolve_account_proxy_node
	# These parsers reject absent/invalid balance data, instead of making it $0.
	october.newapi_quota_pair = current.newapi_quota_pair
	october.get_user_info = current.get_user_info
	october.parse_user_info_response = current.parse_user_info_response
	october.parse_sub2api_profile_response = current.parse_sub2api_profile_response
	october.format_check_in_notification = current.format_check_in_notification
	# Some sites added checked_in after October; an affirmative daily status
	# must still stop a duplicate submission when running the older engine.
	october.is_checked_in_status = current.is_checked_in_status
	# A retired SheApi PAT must stop before refresh/CAPTCHA submission. Other
	# October HTTP providers keep the original browser/WAF and HTTP sequence.
	october.run_check_in_requests = dispatch_http
	if os.getenv('CHECKIN_TARGET_ACCOUNTS', '').strip():
		# This intentionally installs a smaller notification interface for a
		# targeted run; it does not instantiate or configure a notification kit.
		setattr(october, 'notify', TargetedNotifications())
		october.save_balance_hash = lambda value: None
	elif current.are_notifications_disabled():
		setattr(october, 'notify', DisabledNotifications())
		october.save_balance_hash = current.save_balance_hash
	else:
		setattr(october, 'notify', GroupedNotifications(current.notify))
		october.save_balance_hash = current.save_balance_hash


def run_main():
	print(f'[ROLLBACK] October engine: {BASELINE_DATE} ({BASELINE_COMMIT[:7]}); current account Secrets retained')
	configure_engine()
	october.run_main()


if __name__ == '__main__':
	run_main()
