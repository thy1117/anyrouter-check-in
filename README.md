# Any Router 多账号自动签到

[![GitHub Actions](https://github.com/millylee/anyrouter-check-in/workflows/PR%20Quality%20Checks/badge.svg)](https://github.com/millylee/anyrouter-check-in/actions)
[![codecov](https://codecov.io/gh/millylee/anyrouter-check-in/branch/main/graph/badge.svg)](https://codecov.io/gh/millylee/anyrouter-check-in)
[![pre-commit.ci status](https://results.pre-commit.ci/badge/github/millylee/anyrouter-check-in/main.svg)](https://results.pre-commit.ci/latest/github/millylee/anyrouter-check-in/main)
[![Python Version](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![License](https://img.shields.io/github/license/millylee/anyrouter-check-in)](LICENSE)

多平台多账号自动签到，理论上支持所有 NewAPI、OneAPI 平台，目前内置支持 Any Router 与 Agent Router，其它可根据文档进行摸索配置。

推荐搭配使用[Auo](https://github.com/millylee/auo)，支持任意 Claude Code Token 切换的工具。

**维护开源不易，如果本项目帮助到了你，请帮忙点个 Star，谢谢!**

用于 Claude Code 中转站 Any Router 网站多账号每日签到，一次 $25，限时注册即送 100 美金，[点击这里注册](https://anyrouter.top/register?aff=gSsN)。业界良心，支持 Claude Sonnet 4.5、GPT-5-Codex、Claude Code 百万上下文（使用 `/model sonnet[1m]` 开启），`gemini-2.5-pro` 模型。

## 功能特性

- ✅ 多平台（兼容 NewAPI 与 OneAPI）
- ✅ 单个/多账号自动签到
- ✅ 多种机器人通知（可选）
- ✅ 沿用外部每天三次调度，每轮处理并报告全部有效账号
- ✅ 绕过 WAF 限制

常规 Actions 沿用外部每天三次触发，每轮重新处理全部有效账号，不因当天以前成功而在客户端跳过；生产工作流设置 `CHECKIN_DISABLE_NOTIFICATIONS: 'true'`，仍每轮在标准输出和作业摘要保留完整报告（供晚上 8 点外部总结读取），但不再发送三次全量外部推送通知。停用生产 `CHECKIN_DAILY_STATE_FILE`／`CHECKIN_STATE_GITHUB_TOKEN`，旧成功记录保留但不再参与生产筛选；不新建第二套定时调度。恢复原有服务端结果判定：签到流程明确成功或服务端明确今日已签到均计为成功，不强制本轮余额增加。AnyRouter 已适配新版 `/api/user/checkin`，核对账号身份后以服务端 `checked_in_today` 确认签到。余额只用于展示真实快照和变化，缺失不补零、没有增额不宣称新奖励；验证码、IP冷却、认证拒绝及提交未确认仍按各站原流程停止，不以改判定绕过。最新个人令牌、SheApi 全部七账号的 GLaDOS 实测独立出口及已移除账号均保持不变。手动填写 `target_accounts` 仍只核对指定账号且不发送常规通知。

Telegram 通知使用纯文本逐行分段；每段连同 `[序号/总段数]` 前缀保守限制为 4096 UTF-8 字节及 4096 UTF-16 单位，完整正文不截断，逐段保留消息 ID、大小和摘要，全部收到回执才报告送达。此字节上限是客户端保守限制，不把 Telegram 文档的字符限制误说成字节限制。

Muse 手动触发和每天三次调度共用正常签到入口，使用原有浏览器、登录和验证码流程。全量触发时 `target_accounts` 留空，各单项诊断开关保持默认关闭。旧参数 `manual_no_challenges` 仅为兼容已有触发器保留，其值不再改变执行模式，所有全量运行均执行正常签到流程。

## 使用方法

### 1. Fork 本仓库

点击右上角的 "Fork" 按钮，将本仓库 fork 到你的账户。

### 2. 获取账号信息

对于每个需要签到的账号，你需要获取：(可借助 [在线 Secrets 配置生成器](https://millylee.github.io/anyrouter-check-in/))

1. **Cookies**: 用于身份验证
2. **API User**: 用于请求头的 new-api-user 参数（自己配置其它平台时该值需要注意匹配）

#### 获取 Cookies：

1. 打开浏览器，访问 https://anyrouter.top/
2. 登录你的账户
3. 打开开发者工具 (F12)
4. 切换到 "Application" 或 "存储" 选项卡
5. 找到 "Cookies" 选项
6. 复制所有 cookies

#### 获取 API User：

按照下方图片教程操作获得。

### 3. 设置 GitHub Environment Secret

1. 在你 fork 的仓库中，点击 "Settings" 选项卡
2. 在左侧菜单中找到 "Environments" -> "New environment"
3. 新建一个名为 `production` 的环境
4. 点击新建的 `production` 环境进入环境配置页
5. 点击 "Add environment secret" 创建 secret：
   - Name: `ANYROUTER_ACCOUNTS`
   - Value: 你的多账号配置数据

#### 追加账号用的备用 Secret

除了 `ANYROUTER_ACCOUNTS`，还可以用 `EXTRA_ACCOUNTS`、`EXTRA_ACCOUNTS_2`、`EXTRA_ACCOUNTS_3`…… 存放额外账号，格式完全一样。脚本会按编号顺序加载并合并成一份账号列表。

之所以分多个 Secret：GitHub Secret 写入后无法再读出，如果所有账号都挤在一个 Secret 里，之后想加一个新站点就得把整份 JSON 重新写一遍，
很容易把已有账号漏掉、覆盖没了。新站点单独占一个编号 Secret 就不会互相影响。

同名账号（`name` 相同）后加载的会覆盖先加载的，可以用这个特性单独更新某个账号的凭据，而不用动原来的 Secret。

### 4. 多账号配置格式

支持单个与多个账号配置，可选 `name` 和 `provider` 字段：

```json
[
  {
    "name": "我的主账号",
    "email": "account1@example.com",
    "password": "account1_password"
  },
  {
    "name": "备用账号",
    "provider": "agentrouter",
    "email": "account2@example.com",
    "password": "account2_password"
  }
]
```

**字段说明**：

- `email` + `password`：推荐的浏览器登录方式，登录成功后会自动获取 cookies 与用户标识
- `cookies`：兼容旧版的 session cookies 登录方式
- `access_token`：新版 NewAPI/Ark717 等站点使用的 Bearer token；可单独使用，不需要 cookies 或 `api_user`
- `refresh_token`：Bearer access token 过期后用于自动换取新 token；GuysCode、小白 Code 等站点建议同时配置
- `api_user`：session cookies 登录时用于请求头的 new-api-user 参数；邮箱密码登录可省略
- `provider` (可选)：指定使用的服务商，默认为 `anyrouter`
- `name` (可选)：自定义账号显示名称，用于通知和日志中标识账号

**默认值说明**：

- 如果未提供 `provider` 字段，默认使用 `anyrouter`（向后兼容）
- 如果未提供 `name` 字段，会使用 `Account 1`、`Account 2` 等默认名称
- `anyrouter`、`agentrouter` 与 `futureppo` 配置已内置，无需填写 Provider

如果使用 session cookies 登录，接下来获取 cookies 与 api_user 的值。

通过 F12 工具，切到 Application 面板，拿到 session 的值，最好重新登录下，该值 1 个月有效期，但有可能提前失效，失效后报 401 错误，到时请再重新获取。

![获取 cookies](./assets/request-session.png)

通过 F12 工具，切到 Network 面板，可以过滤下，只要 Fetch/XHR，找到带 `New-Api-User`，这个值正常是 5 位数，如果是负数或者个位数，正常是未登录。

![获取 api_user](./assets/request-api-user.png)

部分站点已切换到新版 Bearer token 认证（NewAPI v1.0.0-rc 起）。这类站点的 `/api/user/self`
**完全不认 session cookie**，只认 `Authorization: Bearer`，所以只配 cookies 一定是
`401 Unauthorized, invalid access token`。

这类站点**推荐配邮箱密码**，让脚本自己登录并从 localStorage 取 token：

```json
{
  "name": "站点-账号",
  "provider": "your_provider",
  "email": "your@email.com",
  "password": "your_password"
}
```

原因是 access_token 只有**分钟级**有效期，靠 HttpOnly 的 `new_api_refresh` cookie 轮换。
手工从 F12 → Application → Local Storage 的 `new-api:auth-session` 里复制出来的
`access_token`，通常在下一次定时任务跑之前就已经过期：

```json
{
  "name": "站点-账号",
  "provider": "your_provider",
  "access_token": "替换成最新 access_token"
}
```

脚本在认证失败时会自动 POST `/api/user/auth/refresh` 尝试轮换一次 token，因此如果你
复制的是完整 Cookie 请求头（其中含 `new_api_refresh`），也可以撑过 token 过期。但只有
邮箱密码方式能长期免维护。

不要把 token 发到聊天或提交到仓库，只更新 GitHub Actions 的 `ANYROUTER_ACCOUNTS` Secret。

### 5. 启用 GitHub Actions

1. 在你的仓库中，点击 "Actions" 选项卡
2. 如果提示启用 Actions，请点击启用
3. 找到 "AnyRouter 自动签到" workflow
4. 点击 "Enable workflow"

### 6. 测试运行

你可以手动触发一次签到来测试：

1. 在 "Actions" 选项卡中，点击 "AnyRouter 自动签到"
2. 点击 "Run workflow" 按钮
3. 确认运行

![运行结果](./assets/check-in.png)

## 执行时间

### AnyRouter 新版后端签到

AnyRouter（`https://anyrouter.top/profile`）使用个人访问令牌 `access_token` 和用户 ID `api_user`，保存在 production 环境的 `ANYROUTER_ACCOUNTS` Secret；账号名保持 `AnyRouter`。旧 `/api/user/sign_in` 已返回 404，生产入口改用当前适配器，在页面内调用新版 API。

先读取 `/api/user/self`，核对返回 ID 与配置一致，再查询 `GET /api/user/checkin?month=YYYY-MM`。`stats.checked_in_today` 已为 `true` 时直接成功；否则最多提交一次 `POST /api/user/checkin`，随后只用 GET 确认，不能因超时或状态不明重复领奖。仅确认身份或收到 HTTP 200 不算签到成功，余额不增加也不影响已确认的今日签到。

2026-11-30 官方 `/api/status` 的 `checkin_enabled` 为 `true`、`turnstile_check` 为 `false`，因此不请求 Turnstile。网站验证页、身份不匹配、认证拒绝或签到状态未确认均停止并报告失败；不输出令牌、Cookie 或接口原文。其他站点保留各自验证码配置和流程。


- 脚本每天北京时间 03:07、09:07、15:07、21:07 各触发一次；GitHub Actions 的定时任务是尽力而为，可能延迟数小时甚至跳过，多跑几次用于提高命中率（重复签到会被判定为「今日已签到」，不会有副作用）
- 你也可以随时手动触发签到

## 注意事项

- 请确保每个账号的 cookies 和 API User 都是正确的
- 可以在 Actions 页面查看详细的运行日志
- 支持部分账号失败，只要有账号成功签到，整个任务就不会失败
- 报 401 错误，请先确认站点仍使用 session cookies；若返回 `invalid access token`，说明站点已是 Bearer-only，改配邮箱密码（见上文），手填 `access_token` 会很快过期。旧版 cookies 理论 1 个月失效，但有 Bug，详见 [#6](https://github.com/millylee/anyrouter-check-in/issues/6)
- 请求 200，但出现 Error 1040（08004）：Too many connections，官方数据库问题，目前已修复，但遇到几次了，详见 [#7](https://github.com/millylee/anyrouter-check-in/issues/7)

## 配置示例

### 基础配置（向后兼容）

假设你有两个账号需要签到，不指定 provider 时默认使用 anyrouter：

```json
[
  {
    "cookies": {
      "session": "abc123session"
    },
    "api_user": "user123"
  },
  {
    "cookies": {
      "session": "xyz789session"
    },
    "api_user": "user456"
  }
]
```

### 多服务商配置

如果你需要同时使用多个服务商（如 anyrouter 和 agentrouter）：

```json
[
  {
    "name": "AnyRouter 主账号",
    "provider": "anyrouter",
    "cookies": {
      "session": "abc123session"
    },
    "api_user": "user123"
  },
  {
    "name": "AgentRouter 备用",
    "provider": "agentrouter",
    "cookies": {
      "session": "xyz789session"
    },
    "api_user": "user456"
  }
]
```

### FuturePPO 配置

FuturePPO 已内置，账号只需指定 `provider: "futureppo"`。该站只支持 GitHub / LinuxDO / Passkey 等第三方登录，没有邮箱密码表单，所以要用 session cookie：

```json
{
  "name": "FuturePPO-Dodo",
  "provider": "futureppo",
  "cookies": { "session": "浏览器里的 session cookie" },
  "api_user": "你的用户 id"
}
```

`session` 与 `api_user` 的取法：登录后打开开发者工具，`Application → Cookies` 里复制 `session` 的值，`api_user` 就是 `/api/user/self` 返回的 `data.id`。

更推荐用「系统访问令牌」：控制台 → 个人设置 → 安全设置 → 系统访问令牌，复制后填 `access_token`，比 session 稳定：

```json
{
  "name": "FuturePPO-Dodo",
  "provider": "futureppo",
  "access_token": "系统访问令牌",
  "api_user": "你的用户 id"
}
```

站点挂在 Cloudflare 后面，有两点需要注意：

- `cf_clearance` 由脚本内置的浏览器自动获取，**不需要**手动填。
- 该 provider 的请求由浏览器页面内的 `fetch` 发出（`request_in_page: true`），而不是 Python 侧的 httpx。在 GitHub Actions 这类机房 IP 上，Cloudflare 会连 TLS(JA3) 与 HTTP/2 指纹一起校验，httpx 走 OpenSSL 握手伪装不了，即便持有刚拿到的有效 `cf_clearance` 也一律返回 403；改由页面自己发请求，指纹与挑战通过时完全一致。同时保留 `http2: false`，用于本机直连等仍走 httpx 的场景。

请只把凭据保存到 GitHub Actions 的 Secret，不要提交到仓库。

### MTN API 签到

MTN API（`https://mtnapi.com/checkin`）使用 Sub2API Bearer 认证。`MTNAPI-1125` 和 `MTNAPI-5237` 分别保存在仓库级 Secret `EXTRA_ACCOUNTS_130` 和 `EXTRA_ACCOUNTS_131`，配置 `provider: "mtnapi"` 和 `refresh_token`，随普通签到任务运行。首次运行先刷新并加密保存登录状态，后续运行读取保存的令牌。`GET /api/v1/redeem/checkin` 返回 `claimed: true` 时跳过提交；未签到时向同一路径 POST。

千山账号 `MTNAPI-8746` 单独使用仓库级 Secret `EXTRA_ACCOUNTS_149`，包含 `access_token`、`refresh_token` 和 `http_only: true`。普通任务仅通过官方 API 直连；遇到验证页、重定向或限流即停止。此 Secret 不含模型 key。

令牌刷新复用现有 `XIAOBAI_TOKEN_STATE_KEY` 和 `main` 加密存储，凭据不写入代码。

### LiveLove 签到

LiveLove 已内置，`LiveLove-112581647` 使用仓库级 Secret `EXTRA_ACCOUNTS_129`，随普通签到任务运行。账号配置为 `provider: "livelove"`、`access_token` 和 `refresh_token`，不保存登录密码。读取 `/api/v1/user/checkin` 的 `checked_in` 状态后再决定是否提交，已签到时不重复 POST。

令牌刷新复用现有 `XIAOBAI_TOKEN_STATE_KEY` 和 `main` 加密存储；未配置持久化存储时拒绝轮换 refresh token。

### ChatflowsAI 签到

ChatflowsAI（`https://ai.chatflowsai.com/custom/daily-checkin`）使用独立接口，账号 `ChatflowsAI` 保存在仓库级 Secret `EXTRA_ACCOUNTS_158`，随普通签到任务运行。配置 `provider: "chatflowsai"`、`access_token` 和 `refresh_token`，凭据不写入代码；令牌刷新复用现有加密存储。

先读取 `/api/checkin/status` 的 `can_checkin`、`period_key` 和 `checked_in_at`；本轮已签到时不提交。可领取时向 `/api/checkin` POST 一次，再查询确认同一轮次已签到。提交超时或返回冲突也只读回查，不重复领奖；状态异常或跨轮次时不误报成功。页面按北京时间每天 12:00 重置。

### GuysCode 签到

2026-11-17 已移除被封的 7 个 GuysCode 账号及其专用 Secret、工作流映射和加密运行令牌记录。Lunora 全部账号继续保留，包含 `Lunora-wechat1`。

### 小白 Code 外站签到

小白 Code 使用独立签到页 `https://token.dialoguedui.com/checkin/`，不是 NewAPI 的通用签到接口。内置 `xiaobai` Provider 会先读取签到状态，未签到时再提交签到；access token 失效后会使用 refresh token 自动刷新。余额取自 `/api/v1/auth/me` 的 `balance`：复用身份验证时的签到前余额，提交后只读查询一次最新余额，并在通知中显示。该余额查询不会触发额外签到或令牌轮换；缺少有效的前后余额时不确认到账。

签到页启用 Cloudflare Turnstile 后，脚本从当前账号的 `/checkin/api/status` 读取动态 `verification.siteKey`、`verification.action` 和 `verification.cData`，在签到域名的浏览器页面中完成验证，再以 JSON `{"turnstileToken": "验证结果"}` 提交 `/checkin/api/checkin`。验证、提交和状态回读使用同一浏览器会话；每轮仅提交一次，随后通过 GET 状态的 `signedToday` 确认结果。验证未完成时不提交签到，并报告需要网页确认。生产使用的 October 入口也会将小白账号路由到这一专用适配器。

```json
{
  "name": "小白Code-112581647",
  "provider": "xiaobai",
  "access_token": "Application → Local Storage 中的 auth_token",
  "refresh_token": "Application → Local Storage 中的 refresh_token"
}
```

该站的账号密码登录带 Turnstile 校验，GitHub Actions 不使用账号密码登录。请把上述 JSON 保存到 production Environment Secret `EXTRA_ACCOUNTS_13`，不要把 token 提交到仓库。

`xiaobai-test` 默认只验证身份和签到状态，不启动浏览器；仅配置查询也不安装浏览器。关闭 `xiaobai_status_only` 并执行实际签到时，工作流才安装浏览器与系统依赖，并通过 Xvfb 运行验证。

新增账号 `小白Code-wechat` 保存在仓库级 Secret `EXTRA_ACCOUNTS_122`（`production` Environment Secret 已达到 GitHub 的 100 个上限），随普通签到任务运行；不加入 `xiaobai-test` 专用入口。

新增账号 `小白Code-wechat1` 保存在仓库级 Secret `EXTRA_ACCOUNTS_123`，随普通签到任务运行；不加入 `xiaobai-test` 专用入口。

### Sidrune 福利签到

内置 `sidrune` Provider 使用 `https://sidrune.ai/welfare` 的网页登录令牌。当前保留 `Sidrune-dodo`、`Sidrune-tthxyc`，分别保存在 `production` Environment Secret `EXTRA_ACCOUNTS_67`、`EXTRA_ACCOUNTS_68`：

```json
[
  {
    "name": "Sidrune-dodo",
    "provider": "sidrune",
    "access_token": "网页登录后的 auth_token",
    "refresh_token": "网页登录后的 refresh_token"
  }
]
```

脚本读取 `/api/v1/welfare/profile`，今日已签到则跳过重复签到，资格不足不提交；符合条件时调用 `/api/v1/welfare/checkin`。签到成功或确认今日已签到后，重新读取福利余额，对已解锁且满足消费门槛的账号调用 `/api/v1/welfare/exchange/balance`，把全部福利余额兑换到钱包。未解锁、未满足门槛或福利余额为零时跳过兑换；不自动抽奖、解锁或兑换套餐。兑换失败会保留错误并通知，本次不重放请求，下次任务会重新查询余额后再尝试。各账号复用自己的登录令牌，无需修改现有 Secret。令牌过期后复用已有的加密 Token 状态存储进行刷新，不把令牌提交到仓库。

单独验证兑换时，在 Actions 的手动运行选项中勾选 `sidrune_exchange_only`。该入口只加载上述两个账号，不执行任何签到、抽奖或其他站点任务；记录每个账号兑换前后的钱包余额，必要时安全刷新并保存加密令牌状态。

### Aotera

Aotera（`https://aotera.cc`）使用新版 NewAPI，签到接口 `POST /api/user/checkin` 带 Cloudflare Turnstile 校验。凭据使用**个人访问令牌（access_token）**加**用户 ID（api_user）**。

将账号 JSON 保存到 `production` Environment Secret `EXTRA_ACCOUNTS_73`（后续账号可用 `EXTRA_ACCOUNTS_74` ~ `EXTRA_ACCOUNTS_77`）：

```json
[
  {
    "name": "Aotera-thy1117",
    "provider": "aotera",
    "access_token": "nap_xxxxxx",
    "api_user": "1136"
  }
]
```

### SuperQiyu

SuperQiyu（`https://www.superqiyu.org/profile`）使用 NewAPI 的个人访问令牌（`access_token`）和用户 ID（`api_user`）。内置 `superqiyu` Provider 复用浏览器 Turnstile 签到流程，先读取今日状态，未签到时提交一次，再由服务端状态确认结果。

`SuperQiyu-554` 保存在 `production` Environment Secret `EXTRA_ACCOUNTS_110`：

```json
[
  {
    "name": "SuperQiyu-554",
    "provider": "superqiyu",
    "access_token": "个人访问令牌",
    "api_user": "554"
  }
]
```

### RunToken

RunToken（`https://www.runtoken.ai/profile`）使用个人访问令牌，以下账号分别保存在独立的仓库级 Secret 中，随常规签到任务运行：

| 账号 | 用户 ID | Secret |
| --- | --- | --- |
| RunToken-1117 | 4874 | `EXTRA_ACCOUNTS_150` |
| RunToken-1118 | 4898 | `EXTRA_ACCOUNTS_151` |
| RunToken-1119 | 4961 | `EXTRA_ACCOUNTS_152` |
| RunToken-1120 | 5043 | `EXTRA_ACCOUNTS_153` |
| RunToken-1121 | 5105 | `EXTRA_ACCOUNTS_154` |
| RunToken-1122 | 5158 | `EXTRA_ACCOUNTS_155` |
| RunToken-1123 | 5176 | `EXTRA_ACCOUNTS_156` |
| RunToken-1125 | 5215 | `EXTRA_ACCOUNTS_157` |

内置 `runtoken` Provider 复用 Turnstile 流程：先查今日状态，已签到则跳过；未签到时完成验证并提交一次，再读取服务端状态确认，不重复提交未确认的领奖请求。令牌不写入仓库。

### Zero.cat

Zero.cat（`https://zero.cat/profile`）使用 NewAPI 的个人访问令牌（`access_token`）和用户 ID（`api_user`）。内置 `zerocat` Provider 复用浏览器 Turnstile 签到流程，先读取今日状态，未签到时提交一次，再由服务端状态确认结果。

`ZeroCat-1117`、`ZeroCat-1118` 已从自动签到中移除；对应的 `production` Environment Secret `EXTRA_ACCOUNTS_111`、仓库级 Secret `EXTRA_ACCOUNTS_112` 和工作流加载引用一并删除。内置 `zerocat` Provider 保留供以后复用，不影响其他站点。

### 91Token

91Token（`https://91token.com/profile`）配置 `provider: "91token"`。账号 ID（`api_user`）及原有个人访问令牌（`access_token`）分别保存在以下仓库级 Secret 中：

| 账号 | 签到用户 ID | Secret |
| --- | --- | --- |
| 91Token-1117 | 1791 | `EXTRA_ACCOUNTS_139` |
| 91Token-1118 | 2098 | `EXTRA_ACCOUNTS_140` |
| 91Token-1119 | 2108 | `EXTRA_ACCOUNTS_141` |
| 91Token-1120 | 2110 | `EXTRA_ACCOUNTS_142` |
| 91Token-1121 | 2113 | `EXTRA_ACCOUNTS_143` |
| 91Token-1122 | 2115 | `EXTRA_ACCOUNTS_144` |
| 91Token-1123 | 2117 | `EXTRA_ACCOUNTS_145` |
| 91Token-1125 | 2120 | `EXTRA_ACCOUNTS_146` |
| 91Token-1126 | 见 Secret | `CHECKIN_ACCOUNT_1126`（载入分片 147） |
| 91Token-1127 | 见 Secret | `CHECKIN_ACCOUNT_1127`（载入分片 148） |

签到接口还要求有效的网页登录会话，个人访问令牌不能替代它。`CHECKIN_91TOKEN_LOGINS` Secret 按完整账号名映射 `username` 和 `password`，配置十个密码账号（1117～1127，跳过 1124）；1117 原使用 LinuxDO OAuth，设置本站密码后也使用相同登录流程。脚本先读取公开登录设置，完成 `/api/captcha/login` 拼图验证，再向 `/api/user/login` 登录；核对返回的用户 ID 和用户名后，保留登录 Cookie，使用新签发的 Bearer token 和 `X-Auth-Session` 访问签到接口。临时会话在流程结束后注销，密码和会话令牌不写入文件。

登录后读取 `/api/user/daily-reward?month=YYYY-MM`，已签到则跳过；未签到时向 `/api/user/daily-reward/captcha` 获取独立的领奖拼图，用背景和透明拼块匹配横坐标，再提交至 `/api/user/daily-reward/captcha/verify`。验证返回的一次性令牌仅通过 `X-Captcha-Token` 请求头用于本账号的领奖请求，不与登录验证码令牌混用。

高光、低纹理拼块在颜色匹配不明确时使用缺口轮廓匹配，仍拒绝重复缺口；每次获取验证码前等待 5 秒，降低批量请求触发限流的概率。拼图不明确、响应无效、验证失败（含 HTTP 429）或令牌过期时停止，不猜测重试；领奖最多提交一次，随后读取服务端的 `checked_in_today` 确认结果，再读取当前余额。`91Token-1126` 和 `91Token-1127` 仍只使用 HTTP，不启动浏览器或切换代理。个人访问令牌仍仅保存在原有 GitHub Secret 中。

### Kapibala

Kapibala（`https://kapibala.asia/sign-in`）使用现有 `provider: "kapibala"` 的用户名和密码配置。脚本在独立浏览器会话中读取站点验证设置，完成登录验证码后按官网协议提交 `/api/user/login?turnstile=...`。登录后核对用户身份与今日签到状态，未签到时使用新的验证码提交一次签到，并读取服务端状态和余额确认结果。登录和签到验证码不会复用；临时登录会话在处理结束后注销。

验证未完成、身份不匹配、登录被拒绝或站点要求暂未支持的加密登录时会停止该账号。签到提交后只查询结果，不重复提交。现有账号 Secret 和定时触发配置无需修改。

### ChuanAPI

ChuanAPI（`https://chuanapi.com/profile`）使用 NewAPI 的个人访问令牌（`access_token`）和用户 ID（`api_user`）。内置 `chuanapi` Provider 复用 HTTP 签到流程，调用 `/api/user/checkin`，服务端返回今日已签到时也视为成功；无需浏览器或 Turnstile。

### NewCodex

站点已关闭签到。原有 7 个 NewCodex 账号已按用户要求从自动签到凭据和工作流加载中移除，不再查询余额、提交签到或产生相关失败通知。网站账号未删除；通用 Provider 实现和协议测试保留，不代表仍有活跃账号。

### Lunora 每日签到

内置 `lunora` Provider 使用 `https://www.uselunora.com/checkin` 的网页登录令牌。`Lunora-1125`、`Lunora-5237`、`Lunora-8746`、`Lunora-9308`、`Lunora-3069` 分别保存在 `production` Environment Secret `EXTRA_ACCOUNTS_78`、`EXTRA_ACCOUNTS_79`、`EXTRA_ACCOUNTS_80`、`EXTRA_ACCOUNTS_81`、`EXTRA_ACCOUNTS_82`（后续账号可用 `EXTRA_ACCOUNTS_83` ~ `EXTRA_ACCOUNTS_87`）：

```json
[
  {
    "name": "Lunora-1125",
    "provider": "lunora",
    "access_token": "网页登录后的 auth_token",
    "refresh_token": "网页登录后的 refresh_token"
  }
]
```

脚本读取 `/api/v1/checkin/status`，今日已签到则跳过，未达资格不提交；符合条件时调用 `/api/v1/checkin/claim`。令牌过期后复用已有的加密 Token 状态存储进行刷新，不把令牌提交到仓库。

### GoRouter

GoRouter（`https://gorouter.app`）是新版 NewAPI，只支持 GitHub OAuth 登录，签到接口 `POST /api/user/checkin` 带 Cloudflare Turnstile 校验。因为无法在 CI 里跑 OAuth，凭据用**个人访问令牌（access_token）**：

1. 浏览器登录 GoRouter，打开 <https://gorouter.app/console/personal>
2. 找到「访问令牌 / Access Token」，点「重新生成」并复制（旧令牌会立刻作废，一个账号只有一个令牌位）
3. 把三个账号的令牌写成一份 JSON，存到 production Environment Secret `EXTRA_ACCOUNTS_15`

```json
[
  { "name": "GoRouter-account-1", "provider": "gorouter", "access_token": "xxx" },
  { "name": "GoRouter-account-2", "provider": "gorouter", "access_token": "xxx" },
  { "name": "GoRouter-account-3", "provider": "gorouter", "access_token": "xxx" }
]
```

实现要点：

- **为什么用 access_token 而不是 cookie**：NewAPI 的登录态是 15 分钟的 JWT 加一个会轮换的 `new_api_refresh` cookie，重放超过 30 秒宽限期会触发防重放并吊销整个会话族，CI 里极易把凭据用死。access_token 是不过期、不绑定会话的凭据，`/api/user/self`、`/api/user/checkin` 都接受它。仍然支持填 `cookies.new_api_refresh` 作为备选（会用持久化浏览器 Profile 保存轮换后的值）。
- **Turnstile 由运行器自己解**：签到卡片的 widget 挂在 closed shadow root 里，且只在服务端回「Turnstile token 为空」后才弹出。脚本改为在页面里显式渲染同一个 sitekey 的 widget，用真实鼠标事件点勾选框拿到 token，再作为 `?turnstile=` 查询参数提交——服务端 siteverify 同样接受。
- **成功判据只看服务端**：Turnstile 中间件校验失败时也返回 HTTP 200，只把 `success` 置 false，所以脚本以 `GET /api/user/checkin` 返回的 `stats.checked_in_today` 为唯一成功标准，Turnstile 相关失败会换新 token 重试最多 3 次。

请只把凭据保存到 GitHub Actions 的 Secret，不要提交到仓库。

### JustWoker

JustWoker（`https://api.justwoker.icu`）与 GoRouter 同为新版 NewAPI，签到接口 `POST /api/user/checkin` 同样带 Cloudflare Turnstile 校验，走完全一致的实现（页内渲染 widget 拿 token → 作为 `?turnstile=` 查询参数提交 → 以 `stats.checked_in_today` 判定成功）。凭据同样用**个人访问令牌（access_token）**：

1. 浏览器登录，打开 <https://api.justwoker.icu/console/personal>
2. 复制「访问令牌 / Access Token」（如未生成过则点「重新生成」，旧令牌会立刻作废）
3. 第一个账号保留在 production Environment Secret `EXTRA_ACCOUNTS_17`；新增账号单独存入 `EXTRA_ACCOUNTS_35`，避免覆盖无法读回的已有 Secret

`EXTRA_ACCOUNTS_17`：

```json
[{ "name": "JustWoker-thy1117", "provider": "justwoker", "access_token": "账号 13397 的个人访问令牌", "api_user": "13397" }]
```

`EXTRA_ACCOUNTS_35`：

```json
[{ "name": "JustWoker-thy1117-13751", "provider": "justwoker", "access_token": "账号 13751 的个人访问令牌", "api_user": "13751" }]
```

### TaBiToken

TaBiToken（`https://tabitoken.com`，站点名 TaBiAI）同为新版 NewAPI，签到接口与 Turnstile 处理和 GoRouter 完全一致（`/profile` 会 302，签到卡片挂在 `/console/personal`）。凭据用**个人访问令牌（access_token）**，把三个账号写成一份 JSON 存到 production Environment Secret `EXTRA_ACCOUNTS_18`：

```json
[
  { "name": "TaBiToken-account-1", "provider": "tabitoken", "access_token": "xxx" },
  { "name": "TaBiToken-account-2", "provider": "tabitoken", "access_token": "xxx" },
  { "name": "TaBiToken-account-3", "provider": "tabitoken", "access_token": "xxx" }
]
```

### Ark API（WindHub）

Ark API（`https://windhub.cc`）是挂在 Cloudflare 后面的新版 NewAPI，签到接口 `POST /api/user/checkin`，站点设置里 `turnstile_check` 为关闭，所以**不需要** Turnstile。凭据用**系统访问令牌（access_token）**加**用户 ID（api_user）**：

1. 浏览器登录后打开 <https://windhub.cc/console/personal>
2. 复制「系统访问令牌 / Access Token」（如未生成过则点「重新生成」，旧令牌会立刻作废）
3. `api_user` 就是 `/api/user/self` 返回的 `data.id`，也显示在个人设置页
4. 写成一份 JSON 存到 production Environment Secret `EXTRA_ACCOUNTS_22`

```json
[{ "name": "WindHub-thy1117", "provider": "windhub", "access_token": "xxx", "api_user": "28157" }]
```

说明：

- 该站的令牌校验要求 `Authorization: Bearer <token>` 与 `New-Api-User: <用户 ID>` 同时带上，缺少后者会返回 `Unauthorized, New-Api-User header not provided`，所以 `api_user` 是必填项。
- 虽然站点在 Cloudflare 后面，但 `/api` 下的接口不触发挑战，httpx 直连即可拿到 200，因此不用开代理、WAF cookie 或页内请求。
- 重复签到时接口返回 HTTP 200 + `{"success": false, "message": "今日已签到"}`，脚本的 `ALREADY_CHECKED_KEYWORDS` 已覆盖「今日已签到」，会判定为成功。

### 老魔公益站

老魔公益站（`https://api.2020111.xyz`）与 GoRouter/JustWoker/TaBiToken 同构：新版 NewAPI，签到接口 `POST /api/user/checkin` 带 Cloudflare Turnstile 校验（站点 `turnstile_check` 为开启，缺少 token 时服务端返回「Turnstile token 为空」），走完全一致的实现（页内渲染 widget 拿 token → 作为 `?turnstile=` 查询参数提交 → 以 `stats.checked_in_today` 判定成功）。凭据用**系统访问令牌（access_token）**加**用户 ID（api_user）**：

1. 浏览器登录后打开 <https://api.2020111.xyz/console/personal>
2. 复制「系统访问令牌 / Access Token」（如未生成过则点「重新生成」，旧令牌会立刻作废）
3. `api_user` 就是 `/api/user/self` 返回的 `data.id`
4. 写成一份 JSON 存到 production Environment Secret `EXTRA_ACCOUNTS_23`

```json
[{ "name": "老魔公益站-thy1117", "provider": "laomo", "access_token": "xxx", "api_user": "4703" }]
```

### 123NHH

123NHH（`https://api.123nhh.com`）是新版 NewAPI，签到接口为 `POST /api/user/checkin`。站点关闭了 Turnstile，因此直接使用**系统访问令牌（access_token）**加**用户 ID（api_user）**即可：

1. 浏览器登录后打开 <https://api.123nhh.com/profile>
2. 复制「系统访问令牌 / Access Token」
3. `api_user` 就是个人资料页显示的用户 ID，或 `/api/user/self` 返回的 `data.id`
4. 写成一份 JSON 存到 production Environment Secret `EXTRA_ACCOUNTS_25`

```json
[{ "name": "123NHH-thy1117", "provider": "nhh123", "access_token": "xxx", "api_user": "3813" }]
```

### SuperAPI

SuperAPI（`https://superapi.buzz`）是新版 NewAPI，签到接口为 `POST /api/user/checkin`。站点关闭了 Turnstile，直接使用**系统访问令牌（access_token）**加**用户 ID（api_user）**：

1. 浏览器登录后打开 <https://superapi.buzz/profile>
2. 复制「系统访问令牌 / Access Token」
3. `api_user` 就是个人资料页显示的用户 ID，或 `/api/user/self` 返回的 `data.id`
4. 写成一份 JSON 存到 production Environment Secret `EXTRA_ACCOUNTS_26`

```json
[{ "name": "SuperAPI-thy1117", "provider": "superapi", "access_token": "xxx", "api_user": "8831" }]
```

### AIAIAI

AIAIAI（<https://api.aiaiai001.com>）使用 Cookie 登录态。新增账号建议单独保存到 `production` Environment Secret `EXTRA_ACCOUNTS_40`，不要覆盖已有的 `EXTRA_ACCOUNTS_11`。

1. 登录 AIAIAI 后打开浏览器开发者工具（F12）。
2. 在 **Application/存储 → Cookies** 中复制 `web_device_id` 和 `session` 两个 Cookie 的值。
3. 在 **Network → Fetch/XHR** 中找到 AIAIAI 的 `/api/user/self` 或签到请求；`New-Api-User` 请求头的值就是 `api_user`。也可以使用 `/api/user/self` 返回的 `data.id`。
4. 在 GitHub 仓库进入 **Settings → Environments → production → Environment secrets**，新建 Secret：
   - Name：`EXTRA_ACCOUNTS_40`
   - Value：下面的 JSON（替换占位符；保持为合法 JSON）

```json
[{"name":"AIAIAI-account-2","provider":"aiaiai","cookies":{"web_device_id":"替换成 Cookie 值","session":"替换成 Cookie 值"},"api_user":"替换成用户 ID"}]
```

不要把真实 Cookie 或用户 ID 发到聊天、提交到仓库或写进 Issue；Cookie 失效后重新获取并更新该 Secret 即可。

### Gemai（哈基米 API 站）

Gemai（<https://api.gemai.cc/profile>）使用 NewAPI，签到接口为 `POST /api/user/checkin`。站点关闭了 Turnstile，使用**系统访问令牌（access_token）**加**用户 ID（api_user）**即可，无需浏览器验证。

将账号 JSON 保存到 production Environment Secret `EXTRA_ACCOUNTS_34`；该槽位会追加账号，不会覆盖已有账号：

```json
[{ "name": "Gemai-account-1", "provider": "gemai", "access_token": "替换成系统访问令牌", "api_user": "替换成用户 ID" }]
```

令牌仅存入 GitHub Secret，不要写进仓库。账号沿用现有每天两次的定时任务，重复签到按成功处理。

### MotoMoto

MotoMoto（<https://motomoto.lol/console/personal>）使用 NewAPI，签到接口 `POST /api/user/checkin` 带 Cloudflare Turnstile 校验。凭据使用**个人访问令牌（access_token）**加**用户 ID（api_user）**。账号单独存入 production Environment Secret `EXTRA_ACCOUNTS_36`，避免覆盖其他账号：

```json
[{ "name": "MotoMoto-thy1117", "provider": "motomoto", "access_token": "替换成个人访问令牌", "api_user": "5032" }]
```

脚本会在真实浏览器页面中渲染站点同一 sitekey 的 Turnstile widget，取得 token 后再提交签到，并以 `checked_in_today` 二次确认结果。令牌仅存入 GitHub Secret，不要写进仓库。

### rua.chat

新版入口为 <https://api.rua.chat/rewards/>。运行器通过账号中心的 Authentik SSO 完成 HTTP 登录，使用返回的 Bearer 与会话 Cookie 签到，不再查找旧版登录表单。当前未启用验证码；若站点启用新验证或要求 MFA，会停止领取。

账号保存在 production Environment Secret `EXTRA_ACCOUNTS_37`，使用注册邮箱和账号中心密码：

```json
[
  {
    "name": "rua-chat-account-1",
    "provider": "ruachat",
    "email": "你的注册邮箱",
    "password": "你的密码"
  }
]
```

`POST /api/user/checkin` 同时发放当天签到奖励和积分，无需再点击刮卡。脚本先查询今日状态，仅在未签到且具备资格时提交一次，再用服务器业务日期对应的签到记录核对 `earnings.points`、额度和卡券，并读取积分余额。奖励预览和余额差额不作为积分到账证据；缺少签到回执会明确报错。每次密码登录产生的临时应用会话会在结束时退出。

已有有效访问令牌时也可直接使用（可选填用户 ID 和 `session_id`）；短时令牌过期后需要更新，长期运行建议配置上面的邮箱密码方式：

```json
[
  {
    "name": "rua-chat-account-1",
    "provider": "ruachat",
    "access_token": "你的访问令牌",
    "api_user": "你的用户 ID"
  }
]
```

不要把真实用户名、密码或访问令牌提交到仓库；只保存到 GitHub 的 `production` Environment Secret。截图中的临时密码也不应写入代码，建议先在站点修改后再配置 Secret。

## 自定义 Provider 配置（可选）

默认情况下，`anyrouter`、`agentrouter`、`futureppo`、`twinkle`、`42w`、`kapibala`、`nianhua`、`sheapi`、`aiaiai`、`guyscode`、`livelove`、`xiaobai`、`gorouter`、`qingjiu`、`justwoker`、`tabitoken`、`windhub`、`laomo`、`nhh123`、`superapi`、`gemai`、`motomoto`、`ruachat` 已内置配置，无需额外设置。如果你需要使用其他服务商，可以通过环境变量 `PROVIDERS` 配置：

### 基础配置（仅域名）

大多数情况下，只需提供 `domain` 即可，其他路径会自动使用默认值：

```json
{
  "customrouter": {
    "domain": "https://custom.example.com"
  }
}
```

### 完整配置（自定义路径）

如果服务商使用了不同的 API 路径、请求头或需要 WAF 绕过，可以额外指定：

```json
{
  "customrouter": {
    "domain": "https://custom.example.com",
    "login_path": "/auth/login",
    "sign_in_path": "/api/checkin",
    "user_info_path": "/api/profile",
    "api_user_key": "New-Api-User",
    "bypass_method": "waf_cookies",
    "waf_cookie_names": ["acw_tc", "cdn_sec_tc", "acw_sc__v2"]
  }
}
```

**关于 `bypass_method`**：

- 不设置或设置为 `null`：直接使用用户提供的 cookies 进行请求（适合无 WAF 保护的网站）
- 设置为 `"waf_cookies"`：使用 CloakBrowser 打开浏览器获取 WAF cookies 后再进行请求（适合有 WAF 保护的网站）

> 注：`anyrouter` 和 `agentrouter` 已内置默认配置，无需在 `PROVIDERS` 中配置

### 在 GitHub Actions 中配置

1. 进入你的仓库 Settings -> Environments -> production
2. 添加新的 secret：
   - Name: `PROVIDERS`
   - Value: 你的 provider 配置（JSON 格式）

**字段说明**：

- `domain` (必需)：服务商的域名
- `login_path` (可选)：登录页面路径，默认为 `/login`（仅在 `bypass_method` 为 `"waf_cookies"` 时使用）
- `sign_in_path` (可选)：签到 API 路径，默认为 `/api/user/sign_in`
- `login_in_page` (可选)：在同一浏览器中完成 NewAPI 账号密码验证登录与签到，默认关闭；Kapibala 内置开启
- `turnstile_header` (可选)：Turnstile 验证码使用的请求头名称；留空时保留 `turnstile` 查询参数
- `user_info_path` (可选)：用户信息 API 路径，默认为 `/api/user/self`
- `api_user_key` (可选)：API 用户标识请求头名称，默认为 `new-api-user`
- `bypass_method` (可选)：WAF 绕过方法
  - `"waf_cookies"`：使用 CloakBrowser 打开浏览器获取 WAF cookies 后再执行签到
  - 不设置或 `null`：直接使用用户 cookies 执行签到（适合无 WAF 保护的网站）
- `waf_cookie_names` (可选)：绕过 WAF 所需 cookie 的名称列表，`bypass_method` 为 `waf_cookies` 时必须设置

**配置示例**（完整）：

```json
{
  "customrouter": {
    "domain": "https://custom.example.com",
    "login_path": "/auth/login",
    "sign_in_path": "/api/checkin",
    "user_info_path": "/api/profile",
    "api_user_key": "x-user-id",
    "bypass_method": "waf_cookies"
  }
}
```

**内置配置说明**：

- `anyrouter`：
  - `bypass_method: "waf_cookies"`（需要先获取 WAF cookies，然后执行签到）
  - `sign_in_path: "/api/user/sign_in"`
- `agentrouter`：
  - `bypass_method: "waf_cookies"`（需要获取 `acw_tc`）
  - `sign_in_path: null`（查询用户信息时自动签到）
  - `use_proxy: true`

**重要提示**：

- `PROVIDERS` 是可选的，不配置则使用内置的 `anyrouter` 和 `agentrouter`
- 自定义的 provider 配置会覆盖同名的默认配置

## 代理配置（可选）

内置的 `agentrouter` 默认 `use_proxy: true`。如果你的运行环境访问该平台不稳定，可以在 GitHub Actions 中配置 mihomo 订阅代理。

在仓库 Settings -> Environments -> production -> Environment secrets 中添加：

- `PROXY_SUBSCRIPTION_URL`：Clash/Mihomo 订阅链接。设置后，workflow 会运行 `scripts/setup_mihomo_proxy.sh`，启动本地代理并写入 `CHECKIN_PROXY_URL`。

本地运行时也可以直接使用已有代理：

```bash
CHECKIN_PROXY_URL=http://127.0.0.1:7890
PROVIDERS={"agentrouter":{"use_proxy":true}}
```

如果使用订阅脚本，默认会用 `https://www.google.com/generate_204` 测试代理连通性；也可以通过 `PROXY_TEST_URL` 覆盖。

## 开启通知

脚本支持多种通知方式，可以通过配置以下环境变量开启，如果 `webhook` 有要求安全设置，例如钉钉，可以在新建机器人时选择自定义关键词，填写 `AnyRouter`。

### 邮箱通知(STMP)

- `EMAIL_USER`: 发件人邮箱地址/STMP 登录地址
- `EMAIL_PASS`: 发件人邮箱密码/授权码
- `EMAIL_SENDER`: 邮件显示的发件人地址(可选，默认: EMAIL_USER)
- `CUSTOM_SMTP_SERVER`: 自定义发件人 SMTP 服务器(可选)
- `EMAIL_TO`: 收件人邮箱地址

### 钉钉机器人

- `DINGDING_WEBHOOK`: 钉钉机器人的 Webhook 地址

### 飞书机器人

- `FEISHU_WEBHOOK`: 飞书机器人的 Webhook 地址

### 企业微信机器人

- `WEIXIN_WEBHOOK`: 企业微信机器人的 Webhook 地址

### PushPlus 推送

- `PUSHPLUS_TOKEN`: PushPlus 的 Token

### Server 酱

- `SERVERPUSHKEY`: Server 酱的 SendKey

### Telegram Bot

- `TELEGRAM_BOT_TOKEN`: Telegram Bot 的 Token
- `TELEGRAM_CHAT_ID`: Telegram Chat ID

### Gotify 推送

- `GOTIFY_URL`: Gotify 服务的 URL 地址（例如: https://your-gotify-server/message）
- `GOTIFY_TOKEN`: Gotify 应用的访问令牌
- `GOTIFY_PRIORITY`: Gotify 消息优先级 (1-10, 默认为 9)

### Bark 推送

- `BARK_KEY`: Bark 应用的 Key（APP 打开时即可看到）
- `BARK_SERVER`: 自建 Bark 服务器地址 (可选，默认: https://api.day.app)

配置步骤：

1. 在仓库的 Settings -> Environments -> production -> Environment secrets 中添加上述环境变量
2. 每个通知方式都是独立的，可以只配置你需要的推送方式
3. 如果某个通知方式配置不正确或未配置，脚本会自动跳过该通知方式

## 故障排除

如果签到失败，请检查：

1. 账号配置格式是否正确
2. cookies 是否过期
3. API User 是否正确
4. 网站是否更改了签到接口
5. 查看 Actions 运行日志获取详细错误信息

## 本地开发环境设置

如果你需要在本地测试或开发，请按照以下步骤设置：

```bash
# 安装所有依赖
uv sync --dev

# 安装 CloakBrowser 浏览器
uv run python -m cloakbrowser install
# 如需使用本地浏览器，可设置 CLOAKBROWSER_BINARY_PATH=/path/to/browser

# 创建 .env 文件并配置（注意：JSON 必须是单行格式）
# 示例：
# ANYROUTER_ACCOUNTS=[{"name":"账号1","email":"your@email.com","password":"your_password"}]
# PROVIDERS={"agentrouter":{"domain":"https://agentrouter.org"}}
# PROXY_SUBSCRIPTION_URL=https://example.com/sub?token=xxx
# CHECKIN_PROXY_URL=http://127.0.0.1:7890

# 运行签到脚本
uv run checkin.py
```

## 测试

```bash
uv sync --dev

# 浏览器相关测试或本地登录可安装 CloakBrowser，或设置 CLOAKBROWSER_BINARY_PATH 指向本地浏览器
uv run python -m cloakbrowser install

# 运行测试
uv run pytest tests/

# 查看测试覆盖率
uv run pytest tests/ --cov=. --cov-report=html
```

## 贡献指南

欢迎贡献代码！在提交 Pull Request 之前，请阅读[贡献指南](CONTRIBUTING.md)。

### 代码质量

本项目使用以下工具确保代码质量：

- **Ruff**: 代码风格检查和格式化
- **MyPy**: 静态类型检查
- **Bandit**: 安全漏洞扫描
- **Pytest**: 自动化测试
- **pre-commit**: Git 提交前自动检查

所有 Pull Request 会自动运行以下检查：

- ✅ 代码风格检查（Ruff Lint & Format）
- ✅ 类型检查（MyPy）
- ✅ 安全扫描（Bandit）
- ✅ 测试运行（Pytest）
- ✅ 测试覆盖率报告（Codecov）

### 本地开发

```bash
# 安装开发依赖
uv sync --dev

# 安装 pre-commit 钩子
uv run pre-commit install

# 运行代码检查
uv run ruff check .
uv run ruff format .
uv run mypy .
uv run bandit -r . -c pyproject.toml

# 运行测试
uv run pytest tests/ --cov=.
```

## 免责声明

本脚本仅用于学习和研究目的，使用前请确保遵守相关网站的使用条款.
