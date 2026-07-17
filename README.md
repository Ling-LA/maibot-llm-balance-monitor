# MaiBot LLM 余额与用量统计（LLM Balance Monitor）

💰 **一个让麦麦通过 `/余额` 查看 DeepSeek、硅基流动、阿里百炼、火山方舟、智谱 AI 和小米 MiMo 余额与消费趋势的小工具。**

> 本版本基于 **MaiBot SDK v2** 开发，使用 `PluginConfigBase` 强类型配置模型，支持配置热重载和 Web UI 配置。**推荐通过 Web UI 修改配置**。

> **项目来源：**本插件由 [TAIY2020/llm_balance_plugin](https://github.com/TAIY2020/llm_balance_plugin) 二次修改而来，保留原项目的 MIT 许可证和作者版权声明。当前仓库由 Ling-LA 维护，新增平台、用量统计、折线图及多项接口兼容修复不代表原作者立场。

## ✨ 功能特性

- **一条命令查所有平台**: `/余额` 同时查询所有已启用平台的余额和近 7 天消费。
- **按日用量折线图**: 每个平台的金额下方展示每日消费曲线；支持近 7 天、今日和本月三个范围。
- **支持多个余额来源**: 支持 **DeepSeek**、**SiliconFlow（硅基流动）**、**阿里百炼**、**火山方舟**、**智谱 AI** 和 **小米 MiMo**。
- **支持百炼扣费账户余额**: 通过阿里云费用中心 `QueryAccountBalance` 查询账号级可用额度，可用于判断百炼后付费扣费账户是否还有余额。
- **支持方舟扣费账户余额**: 通过火山引擎费用中心 `QueryBalanceAcct` OpenAPI 查询账号级可用余额、现金余额和信控额度。
- **图片卡片输出**: 默认把结果渲染成一张漂亮的卡片图片，带状态徽标、币种分组，比纯文本好看得多。
- **权限控制**: 默认仅指定的管理员能查，避免被群友刷接口。
- **配置热重载**: 通过 Web UI 修改配置后无需重启，插件会自动应用新配置。

---

## 🚀 快速开始

### 1. 安装

- 自动安装：通过 Web UI 在插件市场下载安装（**推荐**）
- 手动安装：下载 `maibot-llm-balance-monitor` 文件夹放入麦麦主程序的 `plugins` 目录下，然后重启主程序即可完成插件的注册和加载。

### 2. 环境要求

- **MaiBot 主程序**: v1.0.0+
- **MaiBot SDK**: v2.0.0+

### 3. 配置

首次启动麦麦后，插件会在其目录下自动生成 `config.toml`，开箱即用。**推荐通过 Web UI 在线修改配置**，修改后会自动热重载生效；下面的字段名仅供进阶用户直接编辑配置文件时参考。

**⚠️ 重要安全提示**（Web UI 同名项）:

- **「管理员列表」**: 允许使用 `/余额` 命令的 QQ 号字符串列表。**默认 `admin_only = true` + 列表为空** 意味着没人能查，需要你自己加上自己的 QQ 号。例如：`["12345", "67890"]`。
- **「API Key / AccessKey」**: 各平台凭证都是**敏感信息**，建议通过 Web UI 配置（密码框会自动遮挡输入）。`API Key`、`AccessKey`、`Authorization Token` 和 `Cookie` 均属于私密凭证，严禁上传、提交或粘贴到公开 Issue；不要把带有真实凭证的 `config.toml` 提交到公开仓库。如果怀疑泄露，请立刻轮换或撤销凭证并退出对应平台的全部网页登录会话。
- **「仅管理员可用」**: 默认开启。**强烈建议保留**——这玩意儿会暴露你账号的真实余额，不该让群友能查。

### 命令

| 命令 | 统计范围 |
| --- | --- |
| `/余额`、`/用量` | 近 7 天（默认） |
| `/余额 今日`、`/用量 今日` | 当天 |
| `/余额 本月`、`/用量 本月` | 本月 1 日至当天 |

`今天`、`当天`、`当月`、`近7天` 和 `7天` 也可以作为范围别名。所有页面都会保留余额金额，并在金额下方展示所选范围的按日消费折线图。

### 配置项说明

下表第一列为 Web UI 中显示的配置项名称（括号内为对应的 TOML 字段名）。

#### 通用设置

| 配置项（Web UI / TOML） | 默认值 | 说明 |
| ------ | ------ | ---- |
| 请求超时（秒）（`timeout`） | `10` | 单个平台查询的最长等待时间（1~60 秒） |
| 仅管理员可用（`admin_only`） | `true` | 是否只允许管理员查余额 |
| 管理员列表（`admin_user_ids`） | `[]` | 允许查余额的 QQ 号列表，仅在「仅管理员可用」打开时生效 |
| 输出格式（`output_format`） | `"image"` | 输出格式：`text` 纯文字 / `image` 卡片图片 / `both` 两个都发 |

#### 平台配置（DeepSeek / SiliconFlow）

| 配置项（Web UI / TOML） | 默认值 | 说明 |
| ------ | ------ | ---- |
| 启用 XXX（`enabled`） | `false` | 是否启用该平台 |
| API Key（`api_key`） | `""` | 平台官方 API Key |
| API 基地址（`base_url`） | 各平台默认 | 直连受限时可换成代理或自建网关地址。**必须是 HTTPS**：为保护 API Key，插件会拒绝 `http://` 地址并报「配置错误」，自建网关也需启用 HTTPS |

DeepSeek 的公开模型 API Key 只能查询余额，历史消费来自控制台接口。若需要 DeepSeek 折线图，还要填写：

| 配置项（Web UI / TOML） | 默认值 | 说明 |
| ------ | ------ | ---- |
| 用量查询 Authorization（`usage_authorization`） | `""` | 必填。登录 `platform.deepseek.com` 后，从 `/api/v0/usage/by_api_key/cost` 请求复制完整 `Authorization` 请求头值，可包含 `Bearer ` 前缀 |
| 用量查询 Cookie（`usage_session_cookie`） | `""` | 可选。从同一请求复制完整 Cookie 请求头；遇到风控校验时需要配置 |
| 用量查询基地址（`usage_base_url`） | `"https://platform.deepseek.com"` | 一般保持默认 |

获取方式：打开 DeepSeek 控制台的「用量信息」页面，按 `F12` 打开开发者工具，在「网络 / Network」中筛选 `by_api_key/cost`，选中请求后到「请求标头 / Request Headers」复制 `Authorization` 的值。不要复制页面文档请求的 Cookie；仅包含 `HWWAFSESID`、`HWWAFSESTIME` 等风控字段的 Cookie 不能代表登录 Token。

硅基流动公开 API 目前只提供账户余额，没有历史消费接口，因此卡片会明确显示“官方 API 暂不提供历史用量查询”，不会用余额差值伪造消费。

#### 平台配置（阿里云 / 百炼扣费账户）

阿里云余额查询使用的是费用中心 BSSOpenAPI：`QueryAccountBalance`。它查询的是**阿里云账号级余额**，可用于判断百炼后付费扣费账户的可用额度；它**不等同于**百炼免费额度、Token 剩余额度或资源包剩余量。

| 配置项（Web UI / TOML） | 默认值 | 说明 |
| ------ | ------ | ---- |
| 启用阿里云余额（`enabled`） | `false` | 是否启用阿里云账号余额查询 |
| AccessKey ID（`access_key_id`） | `""` | 阿里云 RAM 用户的 AccessKey ID |
| AccessKey Secret（`access_key_secret`） | `""` | 阿里云 RAM 用户的 AccessKey Secret |
| Endpoint（`endpoint`） | `"https://business.aliyuncs.com"` | 阿里云费用中心 BSSOpenAPI Endpoint，一般保持默认即可 |

阿里云调用权限：用于查询的 RAM 用户需要允许调用 `QueryAccountBalance` 和 `QueryAccountBill`。最省事的方式是绑定系统策略 `AliyunBSSReadOnlyAccess`；若希望控制在最小范围，请按下文创建自定义策略。

#### 平台配置（火山方舟 / 火山引擎扣费账户）

火山方舟按量推理使用火山引擎资金账户扣费。本插件调用费用中心公开接口 `QueryBalanceAcct`，查询的是**火山引擎账号级余额**，不是方舟模型免费 Token 或资源包剩余量。

| 配置项（Web UI / TOML） | 默认值 | 说明 |
| ------ | ------ | ---- |
| 启用火山方舟余额（`enabled`） | `false` | 是否启用查询 |
| AccessKey ID（`access_key_id`） | `""` | 火山引擎 IAM 用户 AccessKey ID |
| Secret Access Key（`secret_access_key`） | `""` | 火山引擎 IAM 用户 Secret Access Key |
| Endpoint（`endpoint`） | `"https://open.volcengineapi.com"` | 火山引擎 OpenAPI 公共接入地址 |

推荐为插件单独创建 IAM 用户并授予系统策略 `BillingCenterReadOnlyAccess`。该策略包含费用中心只读页面及相关查询 OpenAPI 权限。

#### 平台配置（智谱 AI / 小米 MiMo）

智谱与 MiMo 的模型 API Key 目前没有公开的余额查询接口；官方控制台余额由网页登录会话鉴权，不能填写模型 API Key。两者的控制台鉴权方式不同：智谱使用登录 Token，MiMo 使用完整 Cookie。

| 配置项（Web UI / TOML） | 默认值 | 说明 |
| ------ | ------ | ---- |
| 启用平台（`enabled`） | `false` | 是否启用查询 |
| 智谱 Authorization Token（`authorization_token`） | `""` | `bigmodel_token_production` Cookie 的值，不要添加 `Bearer` |
| MiMo Session Cookie（`session_cookie`） | `""` | 浏览器登录 MiMo 控制台后的完整 Cookie 请求头 |
| 控制台基地址（`base_url`） | 平台默认 | 一般不要修改，必须使用 HTTPS |

智谱 Token 获取方式：

1. 登录 `https://open.bigmodel.cn`，按 `F12` 打开开发者工具。
2. 进入「应用程序 / Application」→「Cookie」→ `https://open.bigmodel.cn`。
3. 找到 `bigmodel_token_production`，复制它的 **Value**。
4. 填入智谱配置的 `authorization_token`。只填 Value，不要填写 Cookie 名称，也不要添加 `Bearer`。

插件也兼容粘贴包含 `bigmodel_token_production` 的完整 Cookie，并会自动提取 Token。

MiMo Cookie 获取方式：登录 MiMo 控制台并打开「用量」页面，在开发者工具「网络 / Network」中找到 `/api/v1/usage/detail/list`，复制该请求的「请求标头 / Request Headers」中的完整 `Cookie` 值，填入 MiMo 的 `session_cookie`。不要从「应用 / Application → Cookie」列表逐项拼接。Cookie 必须包含 `api-platform_serviceToken` 和 `api-platform_ph`；插件会按官方前端逻辑自动去除 `api-platform_ph` 两侧引号并完成 URL 解码。其有效期较短，过期后余额仍可能可查，但用量接口会返回 401，此时需要从新的 `detail/list` 请求重新复制。

登录 Token 和 Session Cookie 都会过期。查询出现 `HTTP 401/302`、错误码 `1001` 或“会话失效”后，需要重新登录控制台并更新配置。

### API Key / AccessKey 在哪里拿？

- **DeepSeek**: 登录 [DeepSeek 控制台](https://platform.deepseek.com/api_keys) → 「API Keys」→ 「创建 API Key」
- **SiliconFlow（硅基流动）**: 登录 [硅基流动控制台](https://cloud.siliconflow.cn/account/ak) → 「API 密钥」→ 「新建 API 密钥」
- **火山引擎**: 登录 [访问控制](https://console.volcengine.com/iam/keymanage/) → 「密钥管理」→ 创建 AccessKey；建议使用独立 IAM 用户

#### 阿里云 `access_key_id` / `access_key_secret` 获取方式

推荐为这个插件单独创建一个 RAM 用户，不建议直接使用主账号 AccessKey。

1. 登录阿里云控制台，确认当前账号就是百炼实际扣费的阿里云账号，或其有权限访问该账号的费用中心。
2. 进入 [RAM 访问控制](https://ram.console.aliyun.com/users/create)，新建 RAM 用户
3. 填写登录名称，比如 `llm_balance`，勾选【使用永久 AccessKey 访问】，再点击【我确认必须创建 AccessKey】，点击确定
4. 创建完成后会得到两项：
   - `AccessKey ID`：填写到 WebUI 插件配置 `access_key_id`
   - `AccessKey Secret`：填写到 WebUI 插件配置 `access_key_secret`
5. 创建一个最小权限自定义策略，只允许查询账户余额、结算账单和按日账单。点击左侧 **RAM 访问控制** → **权限管理** → **权限策略** → **创建权限策略**，选择 **脚本编辑**，填入：

```json
{
  "Version": "1",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "bssapi:QueryAccountBalance",
        "bssapi:QueryAccountBill"
      ],
      "Resource": "*"
    }
  ]
}
```

> `bssapi:QueryAccountBalance` 和 `bssapi:QueryAccountBill` 是写入自定义策略 JSON 的 Action，不是可在系统策略列表里搜索的策略名称。阿里云官方文档也将后者写作 `bss:QueryAccountBill`。插件使用 `QueryAccountBill` 的 `DAILY` 粒度生成每日费用曲线；旧配置若缺少该 Action，阿里卡片会明确提示权限不足。

策略名称可以写成：`LLMBalanceReadOnly`。

6. 返回 [RAM 用户列表](https://ram.console.aliyun.com/users)，点击刚添加的 RAM 用户右侧的【新增授权】，点击【所有策略类型】，下拉列表选择【自定义策略】或直接搜索刚创建的策略名，勾选 `LLMBalanceReadOnly`，点击【确认新增授权】。
7. 然后在 WebUI 中启用阿里百炼余额查询，保存配置即可

> 注意：AccessKey Secret 只在创建时完整显示一次，请立刻复制并妥善保存。若遗失，只能重新创建或轮换。

---

## 🔒 安全说明

- 插件只调用余额、控制台统计和账单查询接口，不会触发模型推理计费。
- API Key、AccessKey、Authorization Token 和 Session Cookie 保存在本地 `config.toml` 中，请确保该文件不会被意外泄露（不要 commit 到 git、不要发给别人）。
- 控制台 Token/Cookie 权限等同于网页登录状态，比模型 API Key 更敏感；建议缩短控制台登录有效期，不使用时关闭对应平台并清空凭证。
- 若怀疑凭证泄漏，请立刻到对应平台后台**更换/撤销**凭证并退出全部网页登录会话。
- SiliconFlow 平台的官方查询 api 返回结果可能因为各种券太多，显示有差异，请以官方控制台为准。

---

## 📝 注意事项

- **额度敏感**: 不要把「仅管理员可用」关掉之后公开命令——虽然查询本身免费，但仍可能被恶意刷接口。
- **请求超时**: 默认 10 秒；某家平台响应较慢可以把「请求超时（秒）」调高。
- **消息发送超时**: 插件会给 MaiBot 平台发送能力最多 90 秒确认时间。若图片发送确认超时，发送结果处于未知状态，插件不会立即补发文字，以免平台稍后完成图片发送后出现重复消息。
- **后台执行**: `/余额` 和 `/用量` 会立即登记后台查询任务，避免平台查询、卡片渲染和消息发送累计耗时触发 MaiBot 的 60 秒命令调用上限；同一会话同时只会运行一个余额查询任务。
- **统计口径**: 阿里云和火山方舟折线图为账号级账单，不只包含模型服务；智谱、MiMo 与 DeepSeek 使用各自控制台的消费口径，当天数据可能存在结算延迟。

Enjoy! 🎉
