"""LLM 平台余额查询插件 — MaiBot SDK v2

通过聊天命令 `/余额` 并行查询 LLM 平台的账号余额，统一汇总输出。

"""

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

import asyncio
import base64
import datetime
import hashlib
import hmac
import html
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, Command, Field, MaiBotPlugin, PluginConfigBase

logger = logging.getLogger(__name__)

# --- 常量 ---

def _load_manifest_version() -> str:
    """从 _manifest.json 读取版本号，保持插件元数据单一来源。"""
    try:
        manifest_path = Path(__file__).parent / "_manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        version = data.get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
        logger.warning(
            "_manifest.json 中 version 字段缺失或非法 (%r)，回落到 0.0.0", version,
        )
    except Exception:
        logger.warning("读取 _manifest.json 失败，回落到 0.0.0", exc_info=True)
    return "0.0.0"


PLUGIN_VERSION = _load_manifest_version()
CONFIG_SCHEMA_VERSION = "1.8.0"
DEFAULT_TIMEOUT = 10  # 秒
SEND_RPC_TIMEOUT_MS = 90_000

DEEPSEEK_DEFAULT_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_BALANCE_PATH = "/user/balance"
DEEPSEEK_USAGE_BASE_URL = "https://platform.deepseek.com"
DEEPSEEK_USAGE_PATH = "/api/v0/usage/by_api_key/cost"

SILICONFLOW_DEFAULT_BASE_URL = "https://api.siliconflow.cn"
SILICONFLOW_USER_INFO_PATH = "/v1/user/info"

ALIYUN_DEFAULT_ENDPOINT = "https://business.aliyuncs.com"
ALIYUN_BSSOPENAPI_VERSION = "2017-12-14"
ALIYUN_QUERY_ACCOUNT_BALANCE_ACTION = "QueryAccountBalance"
ALIYUN_QUERY_ACCOUNT_BILL_ACTION = "QueryAccountBill"

VOLCENGINE_DEFAULT_ENDPOINT = "https://open.volcengineapi.com"
VOLCENGINE_BILLING_ACTION = "QueryBalanceAcct"
VOLCENGINE_BILL_DETAIL_ACTION = "ListBillDetail"
VOLCENGINE_BILLING_VERSION = "2022-01-01"
VOLCENGINE_BILLING_REGION = "cn-north-1"
VOLCENGINE_BILLING_SERVICE = "billing"

ZHIPU_DEFAULT_BASE_URL = "https://open.bigmodel.cn"
ZHIPU_BALANCE_PATH = "/api/biz/account/query-customer-account-report"
ZHIPU_USAGE_PATH = "/api/finance/expenseBill/expenseBillListByDay"

MIMO_DEFAULT_BASE_URL = "https://platform.xiaomimimo.com"
MIMO_BALANCE_PATH = "/api/v1/balance"
MIMO_USAGE_PATH = "/api/v1/usage/detail/list"

CHINA_TIMEZONE = datetime.timezone(datetime.timedelta(hours=8))

CURRENCY_SYMBOLS = {"CNY": "￥", "USD": "$", "EUR": "€", "JPY": "¥"}

OUTPUT_FORMAT_TEXT = "text"
OUTPUT_FORMAT_IMAGE = "image"
OUTPUT_FORMAT_BOTH = "both"
OUTPUT_FORMATS = (OUTPUT_FORMAT_TEXT, OUTPUT_FORMAT_IMAGE, OUTPUT_FORMAT_BOTH)

MAX_FETCH_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 0.5
RETRYABLE_HTTP_STATUSES = (429, 500, 502, 503, 504)
DEFAULT_PROVIDER_CONCURRENCY = 6


# --- 网络层 ---

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止跟随 3xx 重定向的 handler。

    余额请求会带着 `Authorization: Bearer <api_key>` 头。urllib 默认会自动跟随
    重定向——若端点（尤其是用户自建网关/代理）返回 302 跳到第三方或降级到
    http://，凭证就会被原样转发给重定向目标，造成泄露。这里让 redirect_request
    返回 None，urllib 便不再构造跟随请求，3xx 会落到默认错误处理器抛
    HTTPError，由上层统一当作 HTTP 错误展示，既不泄露 key 也不会静默。
    """

    def redirect_request(self, *args, **kwargs):  # type: ignore[override]
        return None


# 携带敏感凭证的请求统一走这个不跟随重定向的 opener。
_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


# --- 自定义异常 ---

class _BalanceRequestError(RuntimeError):
    """网络层异常（连接失败、超时、JSON 解析失败等）。"""


class _BalanceHTTPError(RuntimeError):
    """HTTP 非 2xx 异常，携带状态码与可读详情。"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class _BalanceBusinessError(RuntimeError):
    """业务层异常（接口返回 2xx 但 body 表示失败）。"""


class _BalanceConfigError(RuntimeError):
    """插件配置错误（如非 HTTPS API 地址）。"""


def _is_retryable_fetch_error(exc: Exception) -> bool:
    """判断一次余额查询失败是否适合短暂重试。"""
    if isinstance(exc, _BalanceHTTPError):
        return exc.status in RETRYABLE_HTTP_STATUSES
    return isinstance(exc, _BalanceRequestError)


async def _fetch_with_retry(provider: "_BalanceProvider") -> Dict[str, Any]:
    """执行 Provider 查询，并对网络抖动、限流和 5xx 做一次轻量重试。"""
    last_exc: Optional[Exception] = None
    for attempt in range(1, MAX_FETCH_ATTEMPTS + 1):
        try:
            return await asyncio.to_thread(provider.fetch_sync)
        except Exception as exc:
            last_exc = exc
            if attempt >= MAX_FETCH_ATTEMPTS or not _is_retryable_fetch_error(exc):
                raise
            delay = RETRY_BACKOFF_SECONDS * attempt
            logger.info(
                "%s 查询失败，%.1f 秒后重试（%s/%s）：%s",
                provider.display_name,
                delay,
                attempt + 1,
                MAX_FETCH_ATTEMPTS,
                exc,
            )
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


# --- 配置模型 ---

class PluginSection(PluginConfigBase):
    """插件基本配置。"""

    __ui_label__ = "插件设置"

    name: str = Field(default="ling_llm_balance_monitor", json_schema_extra={"disabled": True})
    config_version: str = Field(default=CONFIG_SCHEMA_VERSION, json_schema_extra={"disabled": True})
    enabled: bool = Field(default=True, description="是否启用插件",
                          json_schema_extra={"label": "启用插件"})


class SettingsSection(PluginConfigBase):
    """通用设置。"""

    __ui_label__ = "通用设置"

    timeout: int = Field(
        default=DEFAULT_TIMEOUT,
        description="单平台请求超时秒数",
        ge=1, le=60,
        json_schema_extra={"label": "请求超时（秒）"},
    )
    admin_only: bool = Field(
        default=True,
        description="是否仅允许管理员使用 /余额 命令",
        json_schema_extra={"label": "仅管理员可用"},
    )
    admin_user_ids: List[str] = Field(
        default_factory=list,
        description="允许使用 /余额 命令的用户 QQ 号列表",
        json_schema_extra={"label": "管理员列表", "hint": "仅 admin_only=true 时生效"},
    )
    output_format: Literal["text", "image", "both"] = Field(
        default=OUTPUT_FORMAT_IMAGE,
        description='输出格式：text 纯文本 / image HTML 卡片 / both 卡片 + 文本',
        json_schema_extra={
            "label": "输出格式",
            "hint": "text=纯文本；image=HTML 卡片图片；both=卡片+文本（image/both 需要主程序提供 render.html2png 能力）",
        },
    )


class DeepSeekProviderSection(PluginConfigBase):
    """DeepSeek 平台配置"""

    __ui_label__ = "DeepSeek"

    enabled: bool = Field(default=False, json_schema_extra={"label": "启用 DeepSeek"})
    api_key: str = Field(default="", json_schema_extra={"label": "API Key", "x-widget": "password"})
    base_url: str = Field(default=DEEPSEEK_DEFAULT_BASE_URL,
                          json_schema_extra={"label": "API 基地址"})
    usage_session_cookie: str = Field(
        default="",
        description="DeepSeek 控制台用量请求的完整 Cookie；用于通过风控校验，可留空",
        json_schema_extra={"label": "用量查询 Cookie（可选）", "x-widget": "password"},
    )
    usage_authorization: str = Field(
        default="",
        description="DeepSeek 控制台 /api/v0/usage/ 请求的 Authorization 请求头值",
        json_schema_extra={"label": "用量查询 Authorization", "x-widget": "password"},
    )
    usage_base_url: str = Field(
        default=DEEPSEEK_USAGE_BASE_URL,
        json_schema_extra={"label": "用量查询基地址"},
    )


class SiliconFlowProviderSection(PluginConfigBase):
    """硅基流动平台配置"""

    __ui_label__ = "SiliconFlow（硅基流动）"

    enabled: bool = Field(default=False, json_schema_extra={"label": "启用硅基流动"})
    api_key: str = Field(default="", json_schema_extra={"label": "API Key", "x-widget": "password"})
    base_url: str = Field(default=SILICONFLOW_DEFAULT_BASE_URL,
                          json_schema_extra={"label": "API 基地址"})


class AliyunProviderSection(PluginConfigBase):
    """阿里云 BSSOpenAPI 账户余额配置。"""

    __ui_label__ = "阿里云（百炼扣费账户）"

    enabled: bool = Field(default=False, json_schema_extra={"label": "启用阿里云余额"})
    access_key_id: str = Field(default="", json_schema_extra={"label": "AccessKey ID"})
    access_key_secret: str = Field(
        default="",
        json_schema_extra={"label": "AccessKey Secret", "x-widget": "password"},
    )
    endpoint: str = Field(
        default=ALIYUN_DEFAULT_ENDPOINT,
        description="阿里云费用中心 BSSOpenAPI Endpoint",
        json_schema_extra={"label": "Endpoint"},
    )


class VolcengineProviderSection(PluginConfigBase):
    """火山引擎费用中心账户余额配置。"""

    __ui_label__ = "火山方舟（扣费账户）"

    enabled: bool = Field(default=False, json_schema_extra={"label": "启用火山方舟余额"})
    access_key_id: str = Field(default="", json_schema_extra={"label": "AccessKey ID"})
    secret_access_key: str = Field(
        default="",
        json_schema_extra={"label": "Secret Access Key", "x-widget": "password"},
    )
    endpoint: str = Field(
        default=VOLCENGINE_DEFAULT_ENDPOINT,
        description="火山引擎 OpenAPI Endpoint",
        json_schema_extra={"label": "Endpoint"},
    )


class ZhipuProviderSection(PluginConfigBase):
    """智谱开放平台控制台余额配置。"""

    __ui_label__ = "智谱 AI"

    enabled: bool = Field(default=False, json_schema_extra={"label": "启用智谱余额"})
    authorization_token: str = Field(
        default="",
        description="智谱控制台 bigmodel_token_production Cookie 的值；不是模型 API Key",
        json_schema_extra={"label": "控制台 Authorization Token", "x-widget": "password"},
    )
    base_url: str = Field(
        default=ZHIPU_DEFAULT_BASE_URL,
        json_schema_extra={"label": "控制台基地址"},
    )


class MimoProviderSection(PluginConfigBase):
    """小米 MiMo 开放平台控制台余额配置。"""

    __ui_label__ = "小米 MiMo"

    enabled: bool = Field(default=False, json_schema_extra={"label": "启用 MiMo 余额"})
    session_cookie: str = Field(
        default="",
        description="MiMo 控制台登录后的完整 Cookie 请求头；模型 API Key 不能查询余额",
        json_schema_extra={"label": "控制台 Session Cookie", "x-widget": "password"},
    )
    base_url: str = Field(
        default=MIMO_DEFAULT_BASE_URL,
        json_schema_extra={"label": "控制台基地址"},
    )


class LLMBalanceConfig(PluginConfigBase):
    """插件完整配置。

    deepseek / siliconflow 提升到顶层 Section，以便 WebUI 正确展开
    （嵌套两层的 Pydantic Section WebUI 无法渲染，会显示成 [object Object]）。
    """

    plugin: PluginSection = Field(default_factory=PluginSection)
    settings: SettingsSection = Field(default_factory=SettingsSection)
    deepseek: DeepSeekProviderSection = Field(default_factory=DeepSeekProviderSection)
    siliconflow: SiliconFlowProviderSection = Field(default_factory=SiliconFlowProviderSection)
    aliyun: AliyunProviderSection = Field(default_factory=AliyunProviderSection)
    volcengine: VolcengineProviderSection = Field(default_factory=VolcengineProviderSection)
    zhipu: ZhipuProviderSection = Field(default_factory=ZhipuProviderSection)
    mimo: MimoProviderSection = Field(default_factory=MimoProviderSection)

# --- 用量统计模型 ---

class _UsageRange:
    """一次用量查询的自然日范围，统一按中国标准时间计算。"""

    def __init__(self, key: str, label: str,
                 start_date: datetime.date, end_date: datetime.date) -> None:
        self.key = key
        self.label = label
        self.start_date = start_date
        self.end_date = end_date

    @classmethod
    def from_command(cls, text: str) -> "_UsageRange":
        today = datetime.datetime.now(CHINA_TIMEZONE).date()
        normalized = text.strip().replace(" ", "")
        if normalized.endswith(("今日", "今天", "当天")):
            return cls("today", "今日", today, today)
        if normalized.endswith(("本月", "当月")):
            return cls("month", "本月", today.replace(day=1), today)
        return cls("7d", "近 7 天", today - datetime.timedelta(days=6), today)

    def dates(self) -> List[datetime.date]:
        day_count = (self.end_date - self.start_date).days + 1
        return [self.start_date + datetime.timedelta(days=index) for index in range(day_count)]

    def months(self) -> List[str]:
        months: List[str] = []
        cursor = self.start_date.replace(day=1)
        end_month = self.end_date.replace(day=1)
        while cursor <= end_month:
            months.append(cursor.strftime("%Y-%m"))
            cursor = (cursor.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        return months

    def epoch_bounds(self) -> Tuple[int, int]:
        start = datetime.datetime.combine(
            self.start_date, datetime.time.min, tzinfo=CHINA_TIMEZONE,
        )
        end = datetime.datetime.combine(
            self.end_date + datetime.timedelta(days=1),
            datetime.time.min,
            tzinfo=CHINA_TIMEZONE,
        )
        return int(start.timestamp()), int(end.timestamp())


class _UsageSeries:
    """单个平台的按日消费序列。"""

    def __init__(self, usage_range: _UsageRange, currency: str = "CNY",
                 values: Optional[Dict[datetime.date, Decimal]] = None,
                 note: Optional[str] = None, supported: bool = True) -> None:
        self.range = usage_range
        self.currency = currency.upper()
        raw_values = values or {}
        self.points = [
            (day, raw_values.get(day, Decimal("0")))
            for day in usage_range.dates()
        ]
        self.note = note
        self.supported = supported

    @property
    def total(self) -> Decimal:
        return sum((value for _, value in self.points), Decimal("0"))


def _decimal_amount(value: Any) -> Decimal:
    """严格解析账单金额，非法字段应暴露为解析错误。"""
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError(f"账单金额不是有限数值：{value!r}")
    return amount


def _date_in_range(value: str, usage_range: _UsageRange) -> Optional[datetime.date]:
    """解析接口日期并过滤到本次查询范围。"""
    try:
        day = datetime.date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None
    if usage_range.start_date <= day <= usage_range.end_date:
        return day
    return None


# --- Provider 抽象 ---

class _BalanceProvider:
    """单个 LLM 平台余额查询的抽象基类。

    子类需要：
      - 设置 display_name
      - 覆盖 default_base_url（属性）
      - 设置 path 或覆盖 _build_url
      - 实现 to_record(payload) 返回结构化 _BalanceRecord
    """

    display_name: str = ""
    path: str = ""
    user_agent: str = f"MaiBot-LLMBalance/{PLUGIN_VERSION}"

    def __init__(self, api_key: str, base_url: str, timeout: int) -> None:
        self.api_key = api_key
        self.base_url = self._normalize_base_url(base_url)
        self.timeout = timeout

    @property
    def default_base_url(self) -> str:
        raise NotImplementedError

    def _normalize_base_url(self, base_url: str) -> str:
        candidate = (base_url or "").strip().rstrip("/")
        return candidate or self.default_base_url

    def _require_https_base_url(self) -> str:
        parsed = urllib.parse.urlsplit(self.base_url)
        if parsed.scheme.lower() != "https":
            scheme = parsed.scheme or "空"
            raise _BalanceConfigError(
                f"{self.display_name} API 基地址必须使用 HTTPS，当前协议：{scheme}",
            )
        if not parsed.netloc:
            raise _BalanceConfigError(f"{self.display_name} API 基地址不是合法 URL")
        if parsed.username or parsed.password:
            raise _BalanceConfigError(f"{self.display_name} API 基地址不能包含用户名或密码")
        if parsed.query or parsed.fragment:
            raise _BalanceConfigError(f"{self.display_name} API 基地址不能包含查询参数或片段")
        return self.base_url

    def _build_url(self) -> str:
        return self._require_https_base_url() + self.path

    def fetch_sync(self) -> Dict[str, Any]:
        url = self._build_url()
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {self.api_key}")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", self.user_agent)

        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise _BalanceHTTPError(exc.code, self._extract_http_error_detail(exc)) from exc
        except urllib.error.URLError as exc:
            # Python 3.10+ socket.timeout == TimeoutError；urlopen 超时实际抛 URLError(reason=TimeoutError())，
            # 不会直接进 except TimeoutError——所以从 exc.reason 还原超时语义。
            if isinstance(exc.reason, TimeoutError):
                raise _BalanceRequestError(f"请求超时：{exc.reason}") from exc
            raise _BalanceRequestError(str(exc.reason or exc)) from exc

        try:
            return json.loads(body)
        except ValueError as exc:
            raise _BalanceRequestError(f"响应不是合法 JSON：{exc}") from exc

    def _read_json_request(self, request: urllib.request.Request) -> Dict[str, Any]:
        """执行已构造好的请求并统一处理网络、HTTP 与 JSON 错误。"""
        try:
            with _NO_REDIRECT_OPENER.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise _BalanceHTTPError(exc.code, self._extract_http_error_detail(exc)) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise _BalanceRequestError(f"请求超时：{exc.reason}") from exc
            raise _BalanceRequestError(str(exc.reason or exc)) from exc
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise _BalanceRequestError(f"响应不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise _BalanceBusinessError("接口返回了非对象 JSON")
        return payload

    @staticmethod
    def _extract_http_error_detail(exc: urllib.error.HTTPError) -> str:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except OSError:
            return str(exc.reason or "未知错误")[:200]
        if not raw:
            return str(exc.reason or "未知错误")[:200]
        try:
            parsed = json.loads(raw)
        except ValueError:
            return raw[:200]
        if isinstance(parsed, dict):
            metadata = parsed.get("ResponseMetadata")
            metadata_error = metadata.get("Error") if isinstance(metadata, dict) else None
            if isinstance(metadata_error, dict):
                code = str(metadata_error.get("Code") or "").strip()
                message = str(metadata_error.get("Message") or "").strip()
                if message:
                    return (f"{code}: {message}" if code else message)[:200]
            err = parsed.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
                if msg:
                    return msg[:200]
            msg = str(parsed.get("message") or parsed.get("msg") or "")
            if msg:
                return msg[:200]
            code = str(parsed.get("Code") or "").strip()
            message = str(parsed.get("Message") or "").strip()
            if message:
                return (f"{code}: {message}" if code else message)[:200]
        return raw[:200]

    def to_record(self, payload: Dict[str, Any]) -> "_BalanceRecord":
        """把原始响应转换为结构化 _BalanceRecord，由子类实现。"""
        raise NotImplementedError

    def fetch_usage_sync(self, usage_range: _UsageRange) -> _UsageSeries:
        """查询按日消费；没有官方历史接口的平台明确返回不支持。"""
        return _UsageSeries(
            usage_range,
            note="官方 API 暂不提供历史用量查询",
            supported=False,
        )

    @staticmethod
    def _format_amount(value: Any) -> Optional[str]:
        if value is None:
            return None
        try:
            amount = Decimal(str(value).strip())
            if not amount.is_finite():
                return str(value)
            return format(amount.quantize(Decimal("0.01")), "f")
        except (InvalidOperation, TypeError, ValueError):
            return str(value)


class _BalanceRecord:
    """单个平台余额的结构化结果，供文本/HTML 两种输出复用。

    一个 record 可能携带多条 entries（如 DeepSeek 同时返回 CNY/USD）。
    """

    def __init__(self, display_name: str, status: Optional[str] = None,
                 status_ok: bool = True,
                 entries: Optional[List[Dict[str, Any]]] = None,
                 note: Optional[str] = None,
                 usage: Optional[_UsageSeries] = None,
                 usage_error: Optional[str] = None) -> None:
        self.display_name = display_name
        self.status = status                    # 已格式化的状态描述
        self.status_ok = status_ok
        self.entries = entries or []            # [{currency, total, granted, topped, labels?}]
        self.note = note                        # 额外说明（如解析失败、空响应）
        self.usage = usage
        self.usage_error = usage_error


# --- 内置 Provider ---

class _DeepSeekProvider(_BalanceProvider):
    display_name = "DeepSeek"
    path = DEEPSEEK_BALANCE_PATH

    def __init__(self, api_key: str, base_url: str, timeout: int,
                 usage_session_cookie: str = "",
                 usage_authorization: str = "",
                 usage_base_url: str = DEEPSEEK_USAGE_BASE_URL) -> None:
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)
        self.usage_session_cookie = usage_session_cookie.strip()
        self.usage_authorization = usage_authorization.strip()
        self.usage_base_url = usage_base_url.strip().rstrip("/") or DEEPSEEK_USAGE_BASE_URL

    @property
    def default_base_url(self) -> str:
        return DEEPSEEK_DEFAULT_BASE_URL

    @staticmethod
    def _entry_is_all_zero(entry: Dict[str, Any]) -> bool:
        """判断一个币种的总额、赠金和充值余额是否都明确为零。"""
        values = (entry.get("total"), entry.get("granted"), entry.get("topped"))
        if any(value is None for value in values):
            return False
        try:
            return all(Decimal(str(value)) == 0 for value in values)
        except (InvalidOperation, TypeError, ValueError):
            return False

    def to_record(self, payload: Dict[str, Any]) -> _BalanceRecord:
        is_available = bool(payload.get("is_available", False))
        infos = payload.get("balance_infos") or []
        if not isinstance(infos, list):
            infos = []

        record = _BalanceRecord(
            display_name=self.display_name,
            status="正常" if is_available else "异常（余额不足或被限制）",
            status_ok=is_available,
        )
        for info in infos:
            if not isinstance(info, dict):
                continue
            currency = str(info.get("currency") or "?").upper()
            record.entries.append({
                "currency": currency,
                "total": self._format_amount(info.get("total_balance")),
                "granted": self._format_amount(info.get("granted_balance")),
                "topped": self._format_amount(info.get("topped_up_balance")),
            })

        # DeepSeek 通常同时返回 USD/CNY；当其中一个币种完全为零、另一个有余额时，
        # 隐藏无实际意义的零余额行。若所有币种都是零，则全部保留以明确反映账号状态。
        non_zero_entries = [
            entry for entry in record.entries
            if not self._entry_is_all_zero(entry)
        ]
        if non_zero_entries:
            record.entries = non_zero_entries
        if not record.entries:
            record.note = "未返回任何币种余额信息"
        return record

    def fetch_usage_sync(self, usage_range: _UsageRange) -> _UsageSeries:
        if not self.usage_authorization:
            return _UsageSeries(
                usage_range,
                note="需配置 DeepSeek 控制台 Authorization 后才能查询历史消费",
                supported=False,
            )
        parsed = urllib.parse.urlsplit(self.usage_base_url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise _BalanceConfigError("DeepSeek 用量查询基地址必须是合法 HTTPS URL")
        if "\r" in self.usage_session_cookie or "\n" in self.usage_session_cookie:
            raise _BalanceConfigError("DeepSeek 用量查询 Session Cookie 不能包含换行符")
        if "\r" in self.usage_authorization or "\n" in self.usage_authorization:
            raise _BalanceConfigError("DeepSeek 用量查询 Authorization 不能包含换行符")
        # DeepSeek 控制台把 YYYY-MM-DD 转成 UTC 零点秒级时间戳，并固定传
        # tz=0。使用中国时区零点会得到非 UTC 日界线，接口会返回 INVALID_PARAM。
        start = int(datetime.datetime.combine(
            usage_range.start_date, datetime.time.min, tzinfo=datetime.timezone.utc,
        ).timestamp())
        end = int(datetime.datetime.combine(
            usage_range.end_date + datetime.timedelta(days=1),
            datetime.time.min,
            tzinfo=datetime.timezone.utc,
        ).timestamp())
        query = urllib.parse.urlencode({"start": start, "end": end, "tz": 0})
        request = urllib.request.Request(
            f"{self.usage_base_url}{DEEPSEEK_USAGE_PATH}?{query}", method="GET",
        )
        request.add_header("Accept", "application/json")
        if self.usage_session_cookie:
            request.add_header("Cookie", self.usage_session_cookie)
        authorization = self.usage_authorization
        if authorization.lower().startswith("authorization:"):
            authorization = authorization.split(":", 1)[1].strip()
        if not authorization.lower().startswith("bearer "):
            authorization = f"Bearer {authorization}"
        request.add_header("Authorization", authorization)
        request.add_header("User-Agent", self.user_agent)
        payload = self._read_json_request(request)
        response_code = payload.get("code")
        response_message = str(payload.get("msg") or payload.get("message") or "").strip()
        if response_code not in (None, 0, "0"):
            if response_code == 40002 or response_message.lower() == "missing token":
                raise _BalanceBusinessError(
                    "DeepSeek 用量 Authorization 缺失或已失效，请从控制台请求中重新复制",
                )
            detail = f"{response_code}: {response_message}" if response_message else str(response_code)
            raise _BalanceBusinessError(f"DeepSeek 用量接口返回业务失败：{detail}")
        response_data = payload.get("data")
        if isinstance(response_data, dict):
            biz_code = response_data.get("biz_code")
            if biz_code not in (None, 0, "0"):
                biz_message = str(response_data.get("biz_msg") or "未知错误")
                raise _BalanceBusinessError(
                    f"DeepSeek 用量接口返回业务失败：{biz_code}: {biz_message}",
                )
        biz_data = response_data.get("biz_data") if isinstance(response_data, dict) else None
        currencies = biz_data.get("data") if isinstance(biz_data, dict) else None
        if not isinstance(currencies, list):
            raise _BalanceBusinessError("DeepSeek 用量响应缺少 data.biz_data.data")

        candidates: List[Tuple[str, Dict[datetime.date, Decimal]]] = []
        for currency_item in currencies:
            if not isinstance(currency_item, dict):
                continue
            currency = str(currency_item.get("currency") or "CNY").upper()
            values: Dict[datetime.date, Decimal] = {}
            for series in currency_item.get("series") or []:
                if not isinstance(series, dict):
                    continue
                for bucket in series.get("buckets") or []:
                    if not isinstance(bucket, dict) or bucket.get("time") is None:
                        continue
                    day = datetime.datetime.fromtimestamp(
                        int(bucket["time"]), CHINA_TIMEZONE,
                    ).date()
                    if usage_range.start_date <= day <= usage_range.end_date:
                        values[day] = values.get(day, Decimal("0")) + _decimal_amount(
                            bucket.get("cost") or 0,
                        )
            candidates.append((currency, values))
        if not candidates:
            return _UsageSeries(usage_range, note="该时段暂无消费记录")
        currency, values = max(
            candidates,
            key=lambda item: sum(item[1].values(), Decimal("0")),
        )
        return _UsageSeries(usage_range, currency=currency, values=values)


class _SiliconFlowProvider(_BalanceProvider):
    display_name = "硅基流动"
    path = SILICONFLOW_USER_INFO_PATH

    @property
    def default_base_url(self) -> str:
        return SILICONFLOW_DEFAULT_BASE_URL

    def fetch_sync(self) -> Dict[str, Any]:
        payload = super().fetch_sync()
        # SiliconFlow 即使 HTTP 200 也可能在 body 里返回业务失败
        if isinstance(payload, dict) and payload.get("status") is False:
            msg = str(payload.get("message") or "硅基流动返回业务失败")
            raise _BalanceBusinessError(msg)
        return payload

    def to_record(self, payload: Dict[str, Any]) -> _BalanceRecord:
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return _BalanceRecord(self.display_name, note="响应缺少 data 字段，无法解析",
                                   status_ok=False)
        status = str(data.get("status") or "").lower()
        return _BalanceRecord(
            display_name=self.display_name,
            status="正常" if status == "normal" else (status or "未知"),
            status_ok=(status == "normal"),
            note="数据来自官方 API，与控制台显示口径可能略有差异",
            entries=[{
                "currency": "CNY",
                "total": self._format_amount(data.get("totalBalance")),
                # SiliconFlow API 字段命名反直觉：balance 实际是代金券/赠金，
                # chargeBalance 才是真正的充值余额。用 labels 把展示标签改为
                # 跟硅基流动控制台一致的"代金券 / 余额"。
                "granted": self._format_amount(data.get("balance")),
                "topped": self._format_amount(data.get("chargeBalance")),
                "labels": {"granted": "代金券", "topped": "余额"},
            }],
        )


class _AliyunBssOpenApiProvider(_BalanceProvider):
    """阿里云费用中心余额查询。

    QueryAccountBalance 查询的是账号级余额，可用于判断百炼后付费扣费账户的
    可用额度，但不等同于百炼免费额度、Token 额度或资源包剩余量。
    """

    display_name = "阿里百炼"

    def __init__(self, access_key_id: str, access_key_secret: str,
                 endpoint: str, timeout: int) -> None:
        super().__init__(api_key=access_key_id, base_url=endpoint, timeout=timeout)
        self.access_key_secret = access_key_secret

    @property
    def default_base_url(self) -> str:
        return ALIYUN_DEFAULT_ENDPOINT

    def fetch_sync(self) -> Dict[str, Any]:
        return self._request_action(ALIYUN_QUERY_ACCOUNT_BALANCE_ACTION)

    def _request_action(self, action: str,
                        action_params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        base_url = self._require_https_base_url()
        params: Dict[str, str] = {
            "Action": action,
            "Version": ALIYUN_BSSOPENAPI_VERSION,
            "Format": "JSON",
            "AccessKeyId": self.api_key,
            "SignatureMethod": "HMAC-SHA1",
            "SignatureVersion": "1.0",
            "SignatureNonce": str(uuid.uuid4()),
            "Timestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        params.update(action_params or {})
        params["Signature"] = self._sign(params)
        url = f"{base_url}/?{self._canonical_query(params)}"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", self.user_agent)

        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise _BalanceHTTPError(exc.code, self._extract_http_error_detail(exc)) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise _BalanceRequestError(f"请求超时：{exc.reason}") from exc
            raise _BalanceRequestError(str(exc.reason or exc)) from exc

        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise _BalanceRequestError(f"响应不是合法 JSON：{exc}") from exc

        if isinstance(payload, dict):
            code = str(payload.get("Code") or "").strip()
            success = payload.get("Success")
            success_text = str(success).strip().lower()
            data = payload.get("Data")

            if success is False or success_text == "false":
                message = str(payload.get("Message") or "阿里云返回业务失败")
                raise _BalanceBusinessError(f"{code}: {message}" if code else message)

            # 阿里云成功响应不总是 Code=200；部分接口会返回 Success/OK，或只返回 Data。
            success_codes = {"", "200", "success", "ok"}
            has_success_flag = success is True or success_text == "true"
            has_balance_data = isinstance(data, dict)
            if code.lower() not in success_codes and not has_success_flag and not has_balance_data:
                message = str(payload.get("Message") or "阿里云返回业务失败")
                raise _BalanceBusinessError(f"{code}: {message}" if code else message)
        return payload

    def to_record(self, payload: Dict[str, Any]) -> _BalanceRecord:
        data = payload.get("Data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return _BalanceRecord(self.display_name, note="响应缺少 Data 字段，无法解析", status_ok=False)

        currency = str(data.get("Currency") or "CNY").upper()
        note = "账号级余额；可判断百炼后付费扣费账户可用额度，不代表百炼免费额度/Token/资源包剩余"

        return _BalanceRecord(
            display_name=self.display_name,
            status="正常",
            status_ok=True,
            note=note,
            entries=[{
                "currency": currency,
                "total": self._format_amount(data.get("AvailableAmount")),
                "granted": self._format_amount(data.get("CreditAmount")),
                "topped": self._format_amount(data.get("AvailableCashAmount")),
                "labels": {"total": "可用额度", "granted": "信控额度", "topped": "现金余额"},
            }],
        )

    def fetch_usage_sync(self, usage_range: _UsageRange) -> _UsageSeries:
        values: Dict[datetime.date, Decimal] = {}
        currency = "CNY"
        # QueryBill 返回结算账单，当前账期可能只包含一条整月聚合记录。
        # 其 UsageStartTime 是账单起始日，不能用来拆分每日费用，否则查询
        # 近 7 天时可能把整月金额错误地过滤为 0。QueryAccountBill 的 DAILY
        # 粒度才与费用中心“按天”账单口径一致。
        for day in usage_range.dates():
            page_num = 1
            while True:
                try:
                    payload = self._request_action(ALIYUN_QUERY_ACCOUNT_BILL_ACTION, {
                        "BillingCycle": day.strftime("%Y-%m"),
                        "BillingDate": day.isoformat(),
                        "Granularity": "DAILY",
                        "IsGroupByProduct": "false",
                        "IsHideZeroCharge": "true",
                        "PageNum": str(page_num),
                        "PageSize": "300",
                    })
                except _BalanceHTTPError as exc:
                    if "NotAuthorized" in exc.detail:
                        raise _BalanceBusinessError(
                            "阿里云 RAM 缺少 bssapi:QueryAccountBill 权限",
                        ) from exc
                    raise
                data = payload.get("Data")
                items_wrapper = data.get("Items") if isinstance(data, dict) else None
                items = items_wrapper.get("Item") if isinstance(items_wrapper, dict) else None
                if items is None:
                    items = []
                if not isinstance(items, list):
                    raise _BalanceBusinessError("阿里云按日账单响应 Data.Items.Item 格式错误")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    currency = str(item.get("Currency") or currency).upper()
                    values[day] = values.get(day, Decimal("0")) + _decimal_amount(
                        item.get("PretaxAmount") or 0,
                    )
                total_count = int(data.get("TotalCount") or 0) if isinstance(data, dict) else 0
                if len(items) < 300 or page_num * 300 >= total_count:
                    break
                page_num += 1
        return _UsageSeries(
            usage_range,
            currency=currency,
            values=values,
            note="阿里云账号级按日账单消费",
        )

    def _sign(self, params: Dict[str, str]) -> str:
        canonical = self._canonical_query(params)
        string_to_sign = f"GET&%2F&{self._percent_encode(canonical)}"
        key = f"{self.access_key_secret}&".encode("utf-8")
        digest = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha1).digest()
        return base64.b64encode(digest).decode("utf-8")

    @classmethod
    def _canonical_query(cls, params: Dict[str, str]) -> str:
        return "&".join(
            f"{cls._percent_encode(key)}={cls._percent_encode(value)}"
            for key, value in sorted(params.items())
        )

    @staticmethod
    def _percent_encode(value: Any) -> str:
        return urllib.parse.quote(str(value), safe="~")


class _VolcengineBillingProvider(_BalanceProvider):
    """通过火山引擎费用中心 OpenAPI 查询火山方舟扣费账户余额。"""

    display_name = "火山方舟"

    def __init__(self, access_key_id: str, secret_access_key: str,
                 endpoint: str, timeout: int) -> None:
        super().__init__(api_key=access_key_id, base_url=endpoint, timeout=timeout)
        self.secret_access_key = secret_access_key

    @property
    def default_base_url(self) -> str:
        return VOLCENGINE_DEFAULT_ENDPOINT

    def fetch_sync(self) -> Dict[str, Any]:
        return self._request_action(VOLCENGINE_BILLING_ACTION)

    def _request_action(self, action: str,
                        body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        method = "POST" if body is not None else "GET"
        request = self._build_signed_request(action=action, method=method, body=body)
        payload = self._read_json_request(request)
        metadata = payload.get("ResponseMetadata") if isinstance(payload, dict) else None
        error = metadata.get("Error") if isinstance(metadata, dict) else None
        if isinstance(error, dict):
            code = str(error.get("Code") or "").strip()
            message = str(error.get("Message") or "火山引擎返回业务失败").strip()
            raise _BalanceBusinessError(f"{code}: {message}" if code else message)
        return payload

    def _build_signed_request(self, action: str = VOLCENGINE_BILLING_ACTION,
                              method: str = "GET",
                              body: Optional[Dict[str, Any]] = None,
                              now: Optional[datetime.datetime] = None) -> urllib.request.Request:
        """按火山引擎 HMAC-SHA256 V4 规则构造费用中心请求。"""
        base_url = self._require_https_base_url()
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.path not in ("", "/"):
            raise _BalanceConfigError("火山引擎 Endpoint 不能包含路径")

        request_time = now or datetime.datetime.now(datetime.timezone.utc)
        if request_time.tzinfo is None:
            request_time = request_time.replace(tzinfo=datetime.timezone.utc)
        request_time = request_time.astimezone(datetime.timezone.utc)
        x_date = request_time.strftime("%Y%m%dT%H%M%SZ")
        short_date = request_time.strftime("%Y%m%d")
        query_params = {
            "Action": action,
            "Version": VOLCENGINE_BILLING_VERSION,
        }
        canonical_query = "&".join(
            f"{self._percent_encode(key)}={self._percent_encode(value)}"
            for key, value in sorted(query_params.items())
        )
        payload_bytes = (
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if body is not None else b""
        )
        payload_hash = hashlib.sha256(payload_bytes).hexdigest()
        signed_headers = "content-type;host;x-content-sha256;x-date"
        canonical_headers = (
            "content-type:application/json\n"
            f"host:{parsed.netloc}\n"
            f"x-content-sha256:{payload_hash}\n"
            f"x-date:{x_date}\n"
        )
        canonical_request = "\n".join([
            method,
            "/",
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ])
        credential_scope = (
            f"{short_date}/{VOLCENGINE_BILLING_REGION}/"
            f"{VOLCENGINE_BILLING_SERVICE}/request"
        )
        string_to_sign = "\n".join([
            "HMAC-SHA256",
            x_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ])
        signing_key = self._derive_signing_key(short_date)
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        authorization = (
            f"HMAC-SHA256 Credential={self.api_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        request = urllib.request.Request(
            f"{base_url}/?{canonical_query}", data=payload_bytes or None, method=method,
        )
        request.add_header("Authorization", authorization)
        request.add_header("Content-Type", "application/json")
        request.add_header("Host", parsed.netloc)
        request.add_header("X-Content-Sha256", payload_hash)
        request.add_header("X-Date", x_date)
        request.add_header("User-Agent", self.user_agent)
        return request

    def fetch_usage_sync(self, usage_range: _UsageRange) -> _UsageSeries:
        values: Dict[datetime.date, Decimal] = {}
        currency = "CNY"
        for month in usage_range.months():
            offset = 0
            while True:
                payload = self._request_action(VOLCENGINE_BILL_DETAIL_ACTION, {
                    "BillPeriod": month,
                    "GroupPeriod": 1,
                    "Limit": 300,
                    "Offset": offset,
                    "IgnoreZero": 1,
                    "NeedRecordNum": 1,
                })
                result = payload.get("Result")
                items = result.get("List") if isinstance(result, dict) else None
                if items is None:
                    items = []
                if not isinstance(items, list):
                    raise _BalanceBusinessError("火山引擎账单响应 Result.List 格式错误")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    day = _date_in_range(str(item.get("ExpenseDate") or ""), usage_range)
                    if day is None:
                        continue
                    currency = str(item.get("Currency") or currency).upper()
                    values[day] = values.get(day, Decimal("0")) + _decimal_amount(
                        item.get("PayableAmount") or 0,
                    )
                record_num = int(result.get("Total") or 0) if isinstance(result, dict) else 0
                offset += len(items)
                if len(items) < 300 or (record_num and offset >= record_num):
                    break
        return _UsageSeries(
            usage_range,
            currency=currency,
            values=values,
            note="火山引擎账号级账单消费",
        )

    def _derive_signing_key(self, short_date: str) -> bytes:
        key_date = hmac.new(
            self.secret_access_key.encode("utf-8"), short_date.encode("utf-8"), hashlib.sha256,
        ).digest()
        key_region = hmac.new(
            key_date, VOLCENGINE_BILLING_REGION.encode("utf-8"), hashlib.sha256,
        ).digest()
        key_service = hmac.new(
            key_region, VOLCENGINE_BILLING_SERVICE.encode("utf-8"), hashlib.sha256,
        ).digest()
        return hmac.new(key_service, b"request", hashlib.sha256).digest()

    @staticmethod
    def _percent_encode(value: Any) -> str:
        return urllib.parse.quote(str(value), safe="~")

    def to_record(self, payload: Dict[str, Any]) -> _BalanceRecord:
        result = payload.get("Result") if isinstance(payload, dict) else None
        if not isinstance(result, dict):
            return _BalanceRecord(self.display_name, note="响应缺少 Result 字段，无法解析", status_ok=False)
        return _BalanceRecord(
            display_name=self.display_name,
            status="正常",
            status_ok=True,
            note="火山引擎账号级余额；火山方舟按量计费从该账户扣费",
            entries=[{
                "currency": "CNY",
                "total": self._format_amount(result.get("AvailableBalance")),
                "granted": self._format_amount(result.get("CreditLimit")),
                "topped": self._format_amount(result.get("CashBalance")),
                "labels": {"total": "可用余额", "granted": "信控额度", "topped": "现金余额"},
            }],
        )


class _ConsoleCredentialProvider(_BalanceProvider):
    """使用官方控制台会话凭证查询未提供公开余额 API 的平台。"""

    def __init__(self, credential: str, base_url: str, timeout: int) -> None:
        super().__init__(api_key="", base_url=base_url, timeout=timeout)
        self.credential = credential.strip()

    def fetch_sync(self) -> Dict[str, Any]:
        return self._request_console(self.path)

    def _request_console(self, path: str, method: str = "GET",
                         query: Optional[Dict[str, Any]] = None,
                         body: Optional[Dict[str, Any]] = None,
                         headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        base_url = self._require_https_base_url()
        query_string = urllib.parse.urlencode(query or {})
        url = f"{base_url}{path}"
        if query_string:
            url = f"{url}?{query_string}"
        body_bytes = (
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if body is not None else None
        )
        request = urllib.request.Request(url, data=body_bytes, method=method)
        request.add_header("Accept", "application/json")
        if body_bytes is not None:
            request.add_header("Content-Type", "application/json")
        for header_name, header_value in self._auth_headers().items():
            request.add_header(header_name, header_value)
        for header_name, header_value in (headers or {}).items():
            request.add_header(header_name, header_value)
        request.add_header("User-Agent", self.user_agent)
        try:
            with _NO_REDIRECT_OPENER.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise _BalanceHTTPError(exc.code, self._extract_http_error_detail(exc)) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise _BalanceRequestError(f"请求超时：{exc.reason}") from exc
            raise _BalanceRequestError(str(exc.reason or exc)) from exc
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise _BalanceRequestError(f"响应不是合法 JSON：{exc}") from exc
        self._validate_business_response(payload)
        return payload

    def _auth_headers(self) -> Dict[str, str]:
        raise NotImplementedError

    def _validate_business_response(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            raise _BalanceBusinessError("控制台接口返回了非对象响应")
        code = payload.get("code")
        if code is None or str(code).strip().lower() in {"0", "200", "success", "ok"}:
            return
        message = payload.get("msg") or payload.get("message") or "控制台会话已失效或接口返回业务失败"
        raise _BalanceBusinessError(f"{code}: {message}")

    @staticmethod
    def _unwrap_data(payload: Dict[str, Any]) -> Dict[str, Any]:
        data = payload.get("data")
        return data if isinstance(data, dict) else payload


class _ConsoleCookieProvider(_ConsoleCredentialProvider):
    """使用完整 Cookie 请求头进行控制台鉴权。"""

    def __init__(self, session_cookie: str, base_url: str, timeout: int) -> None:
        super().__init__(credential=session_cookie, base_url=base_url, timeout=timeout)

    def _auth_headers(self) -> Dict[str, str]:
        if not self.credential or "=" not in self.credential:
            raise _BalanceConfigError(f"{self.display_name} Session Cookie 格式无效")
        if "\r" in self.credential or "\n" in self.credential:
            raise _BalanceConfigError(f"{self.display_name} Session Cookie 不能包含换行符")
        return {"Cookie": self.credential}


class _ZhipuProvider(_ConsoleCredentialProvider):
    display_name = "智谱 AI"
    path = ZHIPU_BALANCE_PATH

    def __init__(self, authorization_token: str, base_url: str, timeout: int) -> None:
        super().__init__(credential=authorization_token, base_url=base_url, timeout=timeout)

    @property
    def default_base_url(self) -> str:
        return ZHIPU_DEFAULT_BASE_URL

    def _auth_headers(self) -> Dict[str, str]:
        if not self.credential:
            raise _BalanceConfigError("智谱控制台 Authorization Token 为空")
        if "\r" in self.credential or "\n" in self.credential:
            raise _BalanceConfigError("智谱控制台 Authorization Token 不能包含换行符")
        token = self.credential
        if "=" in token:
            cookie_values = dict(
                part.strip().split("=", 1)
                for part in token.split(";")
                if "=" in part
            )
            token = cookie_values.get("bigmodel_token_production", "").strip()
            if not token:
                raise _BalanceConfigError(
                    "智谱 Cookie 中缺少 bigmodel_token_production；请填写该 Cookie 的值",
                )
        if token.lower().startswith("bearer "):
            raise _BalanceConfigError("智谱 Token 请只填写原始值，不要添加 Bearer 前缀")
        return {"Authorization": token}

    def fetch_usage_sync(self, usage_range: _UsageRange) -> _UsageSeries:
        values: Dict[datetime.date, Decimal] = {}
        currency = "CNY"
        for month in usage_range.months():
            page_num = 1
            while True:
                payload = self._request_console(ZHIPU_USAGE_PATH, query={
                    "billingMonth": month,
                    "billStatus": "",
                    "modelProductName": "",
                    "paymentType": "",
                    "pageNum": page_num,
                    "pageSize": 200,
                })
                data = payload.get("data")
                rows = data.get("rows") if isinstance(data, dict) else None
                if rows is None:
                    rows = payload.get("rows")
                if rows is None:
                    rows = []
                if not isinstance(rows, list):
                    raise _BalanceBusinessError("智谱账单响应 rows 格式错误")
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    day = _date_in_range(str(row.get("billingDate") or ""), usage_range)
                    if day is None:
                        continue
                    currency = str(row.get("currency") or currency).upper()
                    values[day] = values.get(day, Decimal("0")) + _decimal_amount(
                        row.get("settlementAmount") or 0,
                    )
                total = int(data.get("total") or 0) if isinstance(data, dict) else 0
                if len(rows) < 200 or page_num * 200 >= total:
                    break
                page_num += 1
        return _UsageSeries(usage_range, currency=currency, values=values)

    def to_record(self, payload: Dict[str, Any]) -> _BalanceRecord:
        data = self._unwrap_data(payload)
        balance = data.get("balance")
        if balance is None:
            return _BalanceRecord(self.display_name, note="响应缺少 data.balance 字段，无法解析", status_ok=False)
        return _BalanceRecord(
            display_name=self.display_name,
            status="正常",
            status_ok=True,
            note="来自智谱官方控制台；Authorization Token 过期后需要重新配置",
            entries=[{
                "currency": "CNY",
                "total": self._format_amount(balance),
                "labels": {"total": "账户余额"},
            }],
        )


class _MimoProvider(_ConsoleCookieProvider):
    display_name = "小米 MiMo"
    path = MIMO_BALANCE_PATH

    @property
    def default_base_url(self) -> str:
        return MIMO_DEFAULT_BASE_URL

    def fetch_usage_sync(self, usage_range: _UsageRange) -> _UsageSeries:
        values: Dict[datetime.date, Decimal] = {}
        currency = "CNY"
        cookie_values = dict(
            part.strip().split("=", 1)
            for part in self.credential.split(";")
            if "=" in part
        )
        # 浏览器的 Cookie 请求头可能用双引号包裹 Base64 值，而 MiMo 前端在把
        # api-platform_ph 追加到 POST 查询参数前会先 URL 解码并移除两侧引号。
        platform_ph = urllib.parse.unquote(
            cookie_values.get("api-platform_ph", "").strip().strip('"'),
        )
        if not platform_ph:
            raise _BalanceConfigError(
                "MiMo Session Cookie 缺少 api-platform_ph，请重新复制完整 Cookie 请求头",
            )
        for month in usage_range.months():
            year_text, month_text = month.split("-", 1)
            try:
                payload = self._request_console(
                    MIMO_USAGE_PATH,
                    method="POST",
                    query={"api-platform_ph": platform_ph},
                    body={"year": int(year_text), "month": int(month_text)},
                    headers={
                        "Accept-Language": "zh",
                        "Referer": f"{self.base_url}/console/usage",
                        "X-Timezone": "Asia/Shanghai",
                    },
                )
            except _BalanceHTTPError as exc:
                if exc.status == 401:
                    raise _BalanceBusinessError(
                        "MiMo 用量会话无效，请从用量页面的 detail/list 请求重新复制完整 Cookie",
                    ) from exc
                raise
            rows = payload.get("data")
            if rows is None:
                rows = []
            if not isinstance(rows, list):
                raise _BalanceBusinessError("MiMo 用量响应 data 格式错误")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                day = _date_in_range(str(row.get("date") or ""), usage_range)
                if day is None:
                    continue
                currency = str(row.get("currency") or currency).upper()
                values[day] = values.get(day, Decimal("0")) + _decimal_amount(
                    row.get("consumedAmount") or 0,
                )
        return _UsageSeries(
            usage_range,
            currency=currency,
            values=values,
            note="MiMo 控制台按日消费；当日数据可能延迟结算",
        )

    def to_record(self, payload: Dict[str, Any]) -> _BalanceRecord:
        data = self._unwrap_data(payload)
        balance = data.get("balance")
        if balance is None:
            return _BalanceRecord(self.display_name, note="响应缺少 data.balance 字段，无法解析", status_ok=False)
        currency = str(data.get("currency") or "CNY").upper()
        return _BalanceRecord(
            display_name=self.display_name,
            status="正常",
            status_ok=True,
            note="来自 MiMo 官方控制台；Session Cookie 过期后需要重新配置",
            entries=[{
                "currency": currency,
                "total": self._format_amount(balance),
                "granted": self._format_amount(data.get("giftBalance")),
                "topped": self._format_amount(data.get("cashBalance")),
                "labels": {"total": "可用余额", "granted": "赠送余额", "topped": "现金余额"},
            }],
        )


# --- 主插件类 ---

class LLMBalancePlugin(MaiBotPlugin):
    """LLM 平台余额查询插件。"""

    config_model = LLMBalanceConfig

    def __init__(self) -> None:
        super().__init__()
        self._admin_set: set[str] = set()
        self._balance_tasks: Dict[str, asyncio.Task[Tuple[bool, str, int]]] = {}

    async def on_load(self) -> None:
        self._refresh_admin_cache()
        logger.info("LLM 余额查询插件(v%s)初始化完成。", PLUGIN_VERSION)

    async def on_unload(self) -> None:
        tasks = list(self._balance_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._balance_tasks.clear()
        logger.info("LLM 余额查询插件已卸载。")

    async def on_config_update(
        self,
        scope: str,
        config_data: dict[str, object],
        version: str,
    ) -> None:
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            self._refresh_admin_cache()
            self.ctx.logger.info("LLM 余额插件配置已更新: version=%s", version)
        del config_data

    # ===== 辅助 =====

    def _refresh_admin_cache(self) -> None:
        self._admin_set = {str(uid) for uid in self.config.settings.admin_user_ids}

    def _check_admin(self, user_id: str) -> bool:
        return str(user_id) in self._admin_set

    def _finish_balance_task(
        self,
        stream_id: str,
        task: asyncio.Task[Tuple[bool, str, int]],
    ) -> None:
        """回收后台查询任务，并消费异常以免出现未处理 Task 警告。"""
        if self._balance_tasks.get(stream_id) is task:
            self._balance_tasks.pop(stream_id, None)
        if task.cancelled():
            return
        try:
            success, message, _ = task.result()
        except Exception:
            logger.exception("余额后台任务执行异常: stream_id=%s", stream_id)
            return
        if not success:
            logger.warning("余额后台任务未完成: stream_id=%s message=%s", stream_id, message)

    @staticmethod
    def _capability_error_message(result: Any) -> Optional[str]:
        """兼容部分能力调用以返回值(bool 或 dict)而不是异常表达失败的情况。

        send.* 系列经 SDK 归一化后返回 bool（失败为 False）；render.html2png 等
        多字段能力在失败时返回带 success=False 的 dict。两种都要能识破，否则会把
        "发送/渲染失败"误判为成功——例如 image 模式下发图失败时静默吞掉结果。
        """
        if result is False:
            return "能力调用返回失败(success=false)"
        if isinstance(result, dict) and result.get("success") is False:
            error = result.get("error") or result.get("message")
            return str(error or "能力调用返回 success=false")
        return None

    @staticmethod
    def _is_rpc_timeout(exc: Exception) -> bool:
        """识别 SDK/Host 的 RPC 超时，不依赖 MaiBot 主程序内部异常类型。"""
        code = getattr(exc, "code", None)
        code_value = getattr(code, "value", code)
        return str(code_value or "").upper() == "E_TIMEOUT"

    async def _send_text_checked(
        self,
        text: str,
        stream_id: str,
    ) -> Tuple[bool, Optional[str], bool]:
        """发送文字并收敛能力异常；第三个返回值表示发送结果是否未知。"""
        try:
            result = await self.ctx.send.text(
                text,
                stream_id,
                rpc_timeout_ms=SEND_RPC_TIMEOUT_MS,
            )
        except Exception as exc:
            timed_out = self._is_rpc_timeout(exc)
            message = (
                "文字发送等待平台确认超时，发送结果未知"
                if timed_out else f"文字发送异常：{exc}"
            )
            if timed_out:
                logger.warning("%s", message)
            else:
                logger.error("%s", message, exc_info=True)
            return False, message, timed_out
        error = self._capability_error_message(result)
        return error is None, error, False

    async def _send_image_checked(
        self,
        image_base64: str,
        stream_id: str,
    ) -> Tuple[bool, Optional[str], bool]:
        """发送图片并收敛能力异常；超时时不应立即补发文字。"""
        try:
            result = await self.ctx.send.image(
                image_base64,
                stream_id,
                rpc_timeout_ms=SEND_RPC_TIMEOUT_MS,
            )
        except Exception as exc:
            timed_out = self._is_rpc_timeout(exc)
            message = (
                "图片发送等待平台确认超时，发送结果未知"
                if timed_out else f"图片发送异常：{exc}"
            )
            if timed_out:
                logger.warning("%s", message)
            else:
                logger.error("%s", message, exc_info=True)
            return False, message, timed_out
        error = self._capability_error_message(result)
        return error is None, error, False

    def _collect_providers(self) -> Tuple[List[_BalanceProvider], List[str]]:
        """根据当前配置构造所有 enabled 平台的 Provider 实例。

        Returns:
            (providers, skipped_notes)：providers 为可查询的 Provider 列表；
            skipped_notes 为"已启用但凭证不完整、已跳过"的平台提示，用于在结果里
            明确告知用户，而不是只写进日志后静默消失。
        """
        settings = self.config.settings
        result: List[_BalanceProvider] = []
        skipped: List[str] = []

        if self.config.deepseek.enabled:
            api_key = self.config.deepseek.api_key.strip()
            if api_key:
                result.append(_DeepSeekProvider(
                    api_key=api_key,
                    base_url=self.config.deepseek.base_url.strip(),
                    timeout=settings.timeout,
                    usage_session_cookie=self.config.deepseek.usage_session_cookie.strip(),
                    usage_authorization=self.config.deepseek.usage_authorization.strip(),
                    usage_base_url=self.config.deepseek.usage_base_url.strip(),
                ))
            else:
                logger.warning("DeepSeek 已启用 (enabled=true) 但 api_key 为空，已跳过查询")
                skipped.append("DeepSeek：已启用但未配置 API Key")
        if self.config.siliconflow.enabled:
            api_key = self.config.siliconflow.api_key.strip()
            if api_key:
                result.append(_SiliconFlowProvider(
                    api_key=api_key,
                    base_url=self.config.siliconflow.base_url.strip(),
                    timeout=settings.timeout,
                ))
            else:
                logger.warning("硅基流动已启用 (enabled=true) 但 api_key 为空，已跳过查询")
                skipped.append("硅基流动：已启用但未配置 API Key")
        if self.config.aliyun.enabled:
            access_key_id = self.config.aliyun.access_key_id.strip()
            access_key_secret = self.config.aliyun.access_key_secret.strip()
            if access_key_id and access_key_secret:
                result.append(_AliyunBssOpenApiProvider(
                    access_key_id=access_key_id,
                    access_key_secret=access_key_secret,
                    endpoint=self.config.aliyun.endpoint.strip(),
                    timeout=settings.timeout,
                ))
            else:
                logger.warning("阿里云已启用 (enabled=true) 但 AccessKey 配置不完整，已跳过查询")
                skipped.append("阿里百炼：已启用但 AccessKey ID/Secret 不完整")
        if self.config.volcengine.enabled:
            access_key_id = self.config.volcengine.access_key_id.strip()
            secret_access_key = self.config.volcengine.secret_access_key.strip()
            if access_key_id and secret_access_key:
                result.append(_VolcengineBillingProvider(
                    access_key_id=access_key_id,
                    secret_access_key=secret_access_key,
                    endpoint=self.config.volcengine.endpoint.strip(),
                    timeout=settings.timeout,
                ))
            else:
                logger.warning("火山方舟已启用 (enabled=true) 但 AccessKey 配置不完整，已跳过查询")
                skipped.append("火山方舟：已启用但 AccessKey ID/Secret 不完整")
        if self.config.zhipu.enabled:
            authorization_token = self.config.zhipu.authorization_token.strip()
            if authorization_token:
                result.append(_ZhipuProvider(
                    authorization_token=authorization_token,
                    base_url=self.config.zhipu.base_url.strip(),
                    timeout=settings.timeout,
                ))
            else:
                logger.warning("智谱已启用 (enabled=true) 但 Authorization Token 为空，已跳过查询")
                skipped.append("智谱 AI：已启用但未配置控制台 Authorization Token")
        if self.config.mimo.enabled:
            session_cookie = self.config.mimo.session_cookie.strip()
            if session_cookie:
                result.append(_MimoProvider(
                    session_cookie=session_cookie,
                    base_url=self.config.mimo.base_url.strip(),
                    timeout=settings.timeout,
                ))
            else:
                logger.warning("小米 MiMo 已启用 (enabled=true) 但 Session Cookie 为空，已跳过查询")
                skipped.append("小米 MiMo：已启用但未配置控制台 Session Cookie")
        return result, skipped

    # ===== 命令处理 =====

    @Command(
        "llm_balance_query",
        description="查询余额及用量。格式：/余额 [今日|本月|近7天]",
        pattern=r"^\/(?:余额|用量)(?:\s*(?:今日|今天|当天|本月|当月|近\s*7\s*天|7\s*天))?$",
    )
    async def handle_balance(self, stream_id: str = "", group_id: str = "",
                             user_id: str = "", text: str = "",
                             plugin_config: Optional[dict] = None, **kwargs):
        """立即登记后台任务，避免超过 Host 的 60 秒命令调用上限。"""
        existing_task = self._balance_tasks.get(stream_id)
        if existing_task is not None and not existing_task.done():
            return True, "当前会话的余额查询仍在执行", 1

        task = asyncio.create_task(
            self._handle_balance_async(
                stream_id=stream_id,
                group_id=group_id,
                user_id=user_id,
                text=text,
                plugin_config=plugin_config,
                **kwargs,
            ),
            name=f"llm-balance:{stream_id}",
        )
        self._balance_tasks[stream_id] = task
        task.add_done_callback(
            lambda finished, current_stream_id=stream_id: self._finish_balance_task(
                current_stream_id,
                finished,
            ),
        )
        return True, "余额查询已在后台启动", 1

    async def _handle_balance_async(self, stream_id: str = "", group_id: str = "",
                                    user_id: str = "", text: str = "",
                                    plugin_config: Optional[dict] = None, **kwargs):
        """查询余额与用量：默认近 7 天，可指定今日或本月。"""
        usage_range = _UsageRange.from_command(text)
        if self.config.settings.admin_only and not self._check_admin(user_id):
            if not self._admin_set:
                # admin_only=true 但没人配进白名单 → 所有人(含部署者自己)都被拒。
                # 这种"全员拒绝"最容易让人摸不着头脑，给出针对性引导而非笼统提示。
                deny_msg = (
                    "❌ 『仅管理员可用』已开启，但管理员列表为空，当前没有人能查询。\n"
                    "请在配置 [settings].admin_user_ids 中加入你的 QQ 号，或把 admin_only 关掉。"
                )
            else:
                deny_msg = "❌ 你没有权限查询 LLM 平台余额"
            sent, send_error, _ = await self._send_text_checked(deny_msg, stream_id)
            if not sent:
                return False, send_error or "权限提示发送失败", 1
            return False, "用户 %s 无权限" % user_id, 1

        providers, skipped_notes = self._collect_providers()
        if not providers:
            if skipped_notes:
                # 平台都 enabled 了，只是凭证没填全：给出针对性的缺失清单，
                # 而不是笼统的"未启用任何平台"，方便用户直接定位要补哪个凭证。
                detail = "\n".join(f"· {note}" for note in skipped_notes)
                sent, send_error, _ = await self._send_text_checked(
                    "❌ 已启用的平台都没有配置完整凭证，无法查询：\n" + detail,
                    stream_id,
                )
                if not sent:
                    return False, send_error or "配置提示发送失败", 1
                return False, "启用的平台凭证不完整", 1
            sent, send_error, _ = await self._send_text_checked(
                "❌ 未启用任何平台，请在配置文件的平台配置段设置 enabled=true 并填入对应凭证",
                stream_id,
            )
            if not sent:
                return False, send_error or "配置提示发送失败", 1
            return False, "无可用平台", 1

        # 并行查询；阻塞式 urllib 放进线程池时限制并发，避免多平台扩展后压垮默认线程池。
        fetch_semaphore = asyncio.Semaphore(
            max(1, min(DEFAULT_PROVIDER_CONCURRENCY, len(providers))),
        )

        async def _run(provider: _BalanceProvider) -> Tuple[_BalanceProvider, Any, Any]:
            balance_result: Any
            usage_result: Any
            async with fetch_semaphore:
                try:
                    balance_result = await _fetch_with_retry(provider)
                except Exception as exc:
                    balance_result = exc
                try:
                    usage_result = await asyncio.to_thread(
                        provider.fetch_usage_sync, usage_range,
                    )
                except Exception as exc:
                    usage_result = exc
            return provider, balance_result, usage_result

        results = await asyncio.gather(*[_run(p) for p in providers])

        # 转换为结构化记录（成功项保留 record，失败项保留异常）
        records: List[Tuple[_BalanceProvider, Any]] = []
        for provider, payload_or_exc, usage_or_exc in results:
            if isinstance(payload_or_exc, Exception):
                records.append((provider, payload_or_exc))
                continue
            try:
                record = provider.to_record(payload_or_exc)
                if isinstance(usage_or_exc, _UsageSeries):
                    record.usage = usage_or_exc
                elif isinstance(usage_or_exc, Exception):
                    record.usage_error = self._format_usage_error(usage_or_exc)
                    logger.warning("%s 用量查询失败：%s", provider.display_name, usage_or_exc)
                records.append((provider, record))
            except Exception as exc:
                records.append((provider, exc))

        self._log_provider_errors(records)

        # 按 output_format 输出
        fmt = (self.config.settings.output_format or OUTPUT_FORMAT_TEXT).lower()
        if fmt not in OUTPUT_FORMATS:
            fmt = OUTPUT_FORMAT_TEXT
        render_fallback_notice: Optional[str] = None

        if fmt in (OUTPUT_FORMAT_IMAGE, OUTPUT_FORMAT_BOTH):
            # 拆三段 try：render_html / html2png / send.image 分别报错，避免发图失败
            # 时仍提示"卡片渲染失败"误导用户排查方向。
            image_b64: Optional[str] = None
            failure_stage: str = ""
            failure_exc: Optional[Exception] = None
            try:
                html_doc = self._render_html_card(records, skipped_notes, usage_range)
            except Exception as exc:
                failure_stage = "html_compose"
                failure_exc = exc
            else:
                try:
                    rendered = await self.ctx.render.html2png(
                        html_doc,
                        selector="body",
                        viewport={"width": 720, "height": self._estimate_card_viewport_height(records)},
                        device_scale_factor=2.0,
                        full_page=True,
                        render_timeout_ms=max(1, self.config.settings.timeout) * 1000,
                    )
                except Exception as exc:
                    failure_stage = "html2png"
                    failure_exc = exc
                else:
                    if isinstance(rendered, dict):
                        render_error = self._capability_error_message(rendered)
                        if render_error:
                            failure_stage = "html2png"
                            failure_exc = RuntimeError(render_error)
                        else:
                            image_b64 = rendered.get("image_base64")
                    if not image_b64 and not failure_stage:
                        failure_stage = "html2png_empty"

            if image_b64:
                image_sent, image_error, image_result_unknown = await self._send_image_checked(
                    image_b64,
                    stream_id,
                )
                if not image_sent and image_result_unknown:
                    # RPC 超时只表示没有在时限内收到确认，平台仍可能已经发送成功。
                    # 此时补发文字会制造重复消息，因此直接结束并返回可诊断结果。
                    return False, image_error or "图片发送确认超时，结果未知", 1
                if not image_sent:
                    failure_stage = "send_image"
                    failure_exc = RuntimeError(image_error or "图片发送失败")

            if failure_stage:
                stage_msg = {
                    "html_compose": ("HTML 卡片组装失败", "⚠️ 卡片组装失败，已自动切换为文本。"),
                    "html2png": ("html2png 渲染失败", "⚠️ 卡片渲染失败，已自动切换为文本。"),
                    "html2png_empty": ("html2png 未返回 image_base64", "⚠️ 渲染结果为空，已自动切换为文本。"),
                    "send_image": ("图片发送失败", "⚠️ 图片发送失败，已自动切换为文本。"),
                }[failure_stage]
                if failure_exc is not None:
                    logger.error("%s，回退文本模式: %s", stage_msg[0], failure_exc, exc_info=True)
                else:
                    logger.warning("%s，回退文本模式", stage_msg[0])
                render_fallback_notice = stage_msg[1]
                fmt = OUTPUT_FORMAT_TEXT

        if fmt in (OUTPUT_FORMAT_TEXT, OUTPUT_FORMAT_BOTH):
            report = self._format_text_report(records, skipped_notes, usage_range)
            if render_fallback_notice:
                report = f"{render_fallback_notice}\n\n{report}"
            text_sent, text_error, _ = await self._send_text_checked(report, stream_id)
            if not text_sent:
                logger.error("余额文本报告发送失败：%s", text_error)
                return False, "文本报告发送失败：%s" % (text_error or "未知错误"), 1

        return True, "余额查询完成", 1

    # ===== 报告组装：文本 =====

    @classmethod
    def _format_text_report(cls,
                            records: Sequence[Tuple[_BalanceProvider, Any]],
                            skipped_notes: Sequence[str] = (),
                            usage_range: Optional[_UsageRange] = None) -> str:
        """把所有 Provider 的结果（record 或异常）汇总为发送给用户的文本。"""
        range_label = usage_range.label if usage_range else "近 7 天"
        lines: List[str] = [f"💰 LLM 平台余额 · {range_label}用量"]
        for provider, item in records:
            lines.append("———")
            lines.append(f"【{provider.display_name}】")
            error_line = cls._format_error_line(provider, item)
            if error_line is not None:
                lines.append(error_line)
                continue
            assert isinstance(item, _BalanceRecord)
            lines.extend(cls._format_record_text_lines(item))
        for note in skipped_notes:
            lines.append("———")
            lines.append(f"⚠️ {note}")
        return "\n".join(lines)

    @staticmethod
    def _log_provider_errors(records: Sequence[Tuple[_BalanceProvider, Any]]) -> None:
        """集中记录 Provider 异常，避免文本和 HTML 两种输出重复打日志。"""
        for provider, item in records:
            if isinstance(item, _BalanceHTTPError):
                logger.warning("%s 查询 HTTP %s: %s",
                               provider.display_name, item.status, item.detail)
            elif isinstance(item, _BalanceBusinessError):
                logger.warning("%s 业务失败: %s", provider.display_name, item)
            elif isinstance(item, _BalanceRequestError):
                logger.warning("%s 网络异常: %s", provider.display_name, item)
            elif isinstance(item, _BalanceConfigError):
                logger.warning("%s 配置错误: %s", provider.display_name, item)
            elif isinstance(item, Exception):
                logger.error(
                    "%s 查询或解析失败: %s",
                    provider.display_name,
                    item,
                    exc_info=(type(item), item, item.__traceback__),
                )

    @staticmethod
    def _format_error_line(provider: _BalanceProvider, item: Any) -> Optional[str]:
        """识别异常类型并返回单行错误描述；非异常返回 None。"""
        if isinstance(item, _BalanceHTTPError):
            if item.status in (401, 403):
                return "❌ API Key 无效或权限不足"
            return f"❌ HTTP {item.status}：{item.detail}"
        if isinstance(item, _BalanceBusinessError):
            return f"❌ 业务失败：{item}"
        if isinstance(item, _BalanceRequestError):
            return f"❌ 网络错误：{item}"
        if isinstance(item, _BalanceConfigError):
            return f"❌ 配置错误：{item}"
        if isinstance(item, Exception):
            return "❌ 内部错误（详见日志）"
        return None

    @staticmethod
    def _format_usage_error(item: Exception) -> str:
        """把用量查询异常转换成适合卡片展示的短消息。"""
        if isinstance(item, _BalanceHTTPError):
            if item.status in (401, 403):
                return "用量凭证无效或缺少账单查询权限"
            return f"用量接口 HTTP {item.status}：{item.detail}"
        if isinstance(item, _BalanceConfigError):
            return f"用量配置错误：{item}"
        if isinstance(item, (_BalanceBusinessError, _BalanceRequestError)):
            return f"用量查询失败：{item}"
        return "用量查询出现内部错误（详见日志）"
    @classmethod
    def _format_record_text_lines(cls, record: _BalanceRecord) -> List[str]:
        lines: List[str] = []
        if record.status:
            mark = "✅" if record.status_ok else "⚠️"
            lines.append(f"状态：{mark} {record.status}")
        if record.note:
            lines.append(f"（{record.note}）")
        for entry in record.entries:
            currency = entry.get("currency") or "?"
            symbol = CURRENCY_SYMBOLS.get(currency, "")
            labels = entry.get("labels") or {}
            total = entry.get("total")
            granted = entry.get("granted")
            topped = entry.get("topped")
            if total is not None:
                total_label = labels.get("total") or "总余额"
                lines.append(f"[{currency}] {total_label}：{symbol}{total}")
            if granted is not None:
                granted_label = labels.get("granted") or "赠金余额"
                lines.append(f"{granted_label}：{symbol}{granted}")
            if topped is not None:
                topped_label = labels.get("topped") or "充值余额"
                lines.append(f"{topped_label}：{symbol}{topped}")
        if record.usage is not None:
            usage = record.usage
            if usage.supported:
                symbol = CURRENCY_SYMBOLS.get(usage.currency, "")
                lines.append(
                    f"{usage.range.label}消费：{symbol}{cls._format_usage_amount(usage.total)}"
                )
            elif usage.note:
                lines.append(f"用量：暂不可用（{usage.note}）")
        elif record.usage_error:
            lines.append(f"用量：{record.usage_error}")
        return lines

    # ===== 报告组装：HTML 卡片 =====

    @classmethod
    def _estimate_card_viewport_height(cls,
                                       records: Sequence[Tuple[_BalanceProvider, Any]]) -> int:
        """估算初始视口高度；实际截图仍使用 full_page，避免卡片内容被裁切。"""
        height = 160
        for _, item in records:
            height += 86
            if isinstance(item, _BalanceRecord):
                if item.note:
                    height += 24
                height += max(1, len(item.entries)) * 64
                height += 190
            else:
                height += 32
        return min(max(height, 480), 4200)

    @classmethod
    def _render_html_card(cls,
                         records: Sequence[Tuple[_BalanceProvider, Any]],
                         skipped_notes: Sequence[str] = (),
                         usage_range: Optional[_UsageRange] = None) -> str:
        """把所有平台的结果渲染为单张 HTML 卡片，供 html2png 截图。"""
        sections: List[str] = []
        for provider, item in records:
            sections.append(cls._render_provider_section(provider, item))
        for note in skipped_notes:
            sections.append(
                f'<div class="provider">'
                f'  <div class="provider-head">'
                f'    <span class="provider-name">⚠️ 已跳过</span>'
                f'    <span class="status-pill status-warn">未配置</span>'
                f'  </div>'
                f'  <div class="error-text">{html.escape(note)}</div>'
                f'</div>'
            )
        range_label = usage_range.label if usage_range else "近 7 天"
        return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><style>
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
  background: linear-gradient(135deg, #f6f7fb 0%, #e9edf7 100%);
  padding: 24px;
  color: #1f2937;
}}
#card {{
  width: 672px;
  background: #ffffff;
  border-radius: 16px;
  padding: 24px 28px;
  box-shadow: 0 16px 48px -16px rgba(20, 30, 60, 0.18);
}}
.card-title {{
  font-size: 22px;
  font-weight: 600;
  margin: 0 0 4px 0;
  letter-spacing: 0.5px;
}}
.card-subtitle {{
  font-size: 13px;
  color: #6b7280;
  margin: 0 0 18px 0;
}}
.provider {{
  border: 1px solid #e5e7eb;
  border-radius: 12px;
  padding: 14px 16px 12px 16px;
  margin-bottom: 12px;
  background: #fafbff;
}}
.provider:last-child {{ margin-bottom: 0; }}
.provider-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}}
.provider-name {{
  font-size: 16px;
  font-weight: 600;
  color: #111827;
}}
.status-pill {{
  font-size: 12px;
  padding: 2px 10px;
  border-radius: 999px;
  font-weight: 500;
}}
.status-ok    {{ background: #dcfce7; color: #166534; }}
.status-warn  {{ background: #fee2e2; color: #991b1b; }}
.status-info  {{ background: #e0e7ff; color: #3730a3; }}
.entry {{
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  padding: 8px 0 0 0;
  border-top: 1px dashed #e5e7eb;
  margin-top: 8px;
}}
.entry:first-of-type {{ border-top: 0; margin-top: 0; padding-top: 0; }}
.entry-cell .label {{
  font-size: 11px;
  color: #6b7280;
  margin-bottom: 2px;
}}
.entry-cell .value {{
  font-size: 16px;
  font-weight: 600;
  color: #111827;
  font-variant-numeric: tabular-nums;
}}
.entry-cell .value.total {{ color: #2563eb; }}
.entry-currency {{
  font-size: 11px;
  color: #6b7280;
  margin-bottom: 6px;
  letter-spacing: 0.5px;
}}
.error-text {{
  color: #991b1b;
  font-size: 13px;
  padding: 4px 0;
}}
.note-text {{
  color: #6b7280;
  font-size: 12px;
  padding: 2px 0 6px 0;
}}
.usage-box {{
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px dashed #dbe2ef;
}}
.usage-head {{
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  margin-bottom: 6px;
}}
.usage-title {{ font-size: 12px; font-weight: 600; color: #374151; }}
.usage-total {{ font-size: 13px; font-weight: 600; color: #2563eb; }}
.usage-note {{ font-size: 11px; color: #6b7280; margin-top: 3px; }}
.usage-unavailable {{
  margin-top: 10px;
  padding: 9px 10px;
  border-radius: 8px;
  background: #f3f4f6;
  color: #6b7280;
  font-size: 12px;
}}
.usage-svg {{ width: 100%; height: 126px; display: block; }}
.footer {{
  text-align: right;
  font-size: 11px;
  color: #9ca3af;
  margin-top: 16px;
}}
</style></head>
<body>
<div id="card">
  <h1 class="card-title">💰 LLM 平台余额</h1>
  <p class="card-subtitle">共 {len(records)} 个平台 · {html.escape(range_label)}用量</p>
  {''.join(sections)}
  <div class="footer">MaiBot · LLM Balance Monitor v{PLUGIN_VERSION}</div>
</div>
</body></html>"""

    @staticmethod
    def _format_usage_amount(value: Decimal) -> str:
        precision = Decimal("0.0001") if value != 0 and abs(value) < Decimal("0.01") else Decimal("0.01")
        return format(value.quantize(precision), "f")

    @classmethod
    def _render_usage_section(cls, record: _BalanceRecord) -> str:
        if record.usage_error:
            return (
                f'<div class="usage-unavailable">⚠️ {html.escape(record.usage_error)}</div>'
            )
        usage = record.usage
        if usage is None:
            return '<div class="usage-unavailable">用量数据未返回</div>'
        if not usage.supported:
            message = usage.note or "官方 API 暂不支持历史用量查询"
            return f'<div class="usage-unavailable">用量统计：{html.escape(message)}</div>'

        width, height = 580, 126
        left, right, top, bottom = 38, 10, 12, 23
        plot_width = width - left - right
        plot_height = height - top - bottom
        numeric_values = [value for _, value in usage.points]
        maximum = max(numeric_values, default=Decimal("0"))
        scale_max = maximum if maximum > 0 else Decimal("1")
        coordinates: List[Tuple[float, float]] = []
        point_count = len(usage.points)
        for index, (_, value) in enumerate(usage.points):
            x = left + (plot_width / 2 if point_count == 1 else plot_width * index / (point_count - 1))
            y = top + plot_height * (1 - float(value / scale_max))
            coordinates.append((x, y))
        polyline = " ".join(f"{x:.1f},{y:.1f}" for x, y in coordinates)
        circles = "".join(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.8" fill="#2563eb"/>'
            for x, y in coordinates
        )
        label_indexes = sorted({0, max(0, point_count // 2), max(0, point_count - 1)})
        date_labels = "".join(
            f'<text x="{coordinates[index][0]:.1f}" y="121" text-anchor="middle" '
            f'font-size="9" fill="#6b7280">{usage.points[index][0].strftime("%m-%d")}</text>'
            for index in label_indexes if coordinates
        )
        symbol = CURRENCY_SYMBOLS.get(usage.currency, "")
        max_label = cls._format_usage_amount(maximum)
        total_label = cls._format_usage_amount(usage.total)
        note_html = (
            f'<div class="usage-note">{html.escape(usage.note)}</div>' if usage.note else ""
        )
        return (
            f'<div class="usage-box">'
            f'  <div class="usage-head">'
            f'    <span class="usage-title">{html.escape(usage.range.label)}每日消费</span>'
            f'    <span class="usage-total">合计 {html.escape(symbol + total_label)} {html.escape(usage.currency)}</span>'
            f'  </div>'
            f'  <svg class="usage-svg" viewBox="0 0 {width} {height}" role="img">'
            f'    <line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_height}" stroke="#dbe2ef"/>'
            f'    <line x1="{left}" y1="{top + plot_height}" x2="{width - right}" y2="{top + plot_height}" stroke="#dbe2ef"/>'
            f'    <line x1="{left}" y1="{top + plot_height / 2:.1f}" x2="{width - right}" y2="{top + plot_height / 2:.1f}" stroke="#eef2f7"/>'
            f'    <text x="2" y="{top + 4}" font-size="9" fill="#6b7280">{html.escape(max_label)}</text>'
            f'    <text x="24" y="{top + plot_height + 3}" font-size="9" fill="#6b7280">0</text>'
            f'    <polyline points="{polyline}" fill="none" stroke="#2563eb" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>'
            f'    {circles}{date_labels}'
            f'  </svg>'
            f'  {note_html}'
            f'</div>'
        )

    @classmethod
    def _render_provider_section(cls, provider: _BalanceProvider, item: Any) -> str:
        name_esc = html.escape(provider.display_name)
        error_line = cls._format_error_line(provider, item)
        if error_line is not None:
            return (
                f'<div class="provider">'
                f'  <div class="provider-head">'
                f'    <span class="provider-name">{name_esc}</span>'
                f'    <span class="status-pill status-warn">错误</span>'
                f'  </div>'
                f'  <div class="error-text">{html.escape(error_line)}</div>'
                f'</div>'
            )

        assert isinstance(item, _BalanceRecord)
        pill_cls = "status-ok" if item.status_ok else "status-warn"
        pill_text = html.escape(item.status or ("正常" if item.status_ok else "异常"))
        note_html = (
            f'<div class="note-text">{html.escape(item.note)}</div>'
            if item.note else ""
        )

        entry_blocks: List[str] = []
        for entry in item.entries:
            currency = (entry.get("currency") or "?").upper()
            symbol = CURRENCY_SYMBOLS.get(currency, "")
            labels = entry.get("labels") or {}
            cells: List[str] = []
            for default_label, key, klass in (
                ("总余额", "total", "value total"),
                ("赠金", "granted", "value"),
                ("充值", "topped", "value"),
            ):
                v = entry.get(key)
                if v is None:
                    continue
                label = labels.get(key) or default_label
                cells.append(
                    f'<div class="entry-cell">'
                    f'  <div class="label">{html.escape(label)}</div>'
                    f'  <div class="{klass}">{html.escape(symbol + str(v))}</div>'
                    f'</div>'
                )
            if not cells:
                continue
            entry_blocks.append(
                f'<div class="entry-currency">{html.escape(currency)}</div>'
                f'<div class="entry">{"".join(cells)}</div>'
            )

        entries_html = "".join(entry_blocks) or '<div class="note-text">无可展示的余额条目</div>'
        usage_html = cls._render_usage_section(item)

        return (
            f'<div class="provider">'
            f'  <div class="provider-head">'
            f'    <span class="provider-name">{name_esc}</span>'
            f'    <span class="status-pill {pill_cls}">{pill_text}</span>'
            f'  </div>'
            f'  {note_html}'
            f'  {entries_html}'
            f'  {usage_html}'
            f'</div>'
        )


def create_plugin() -> LLMBalancePlugin:
    """创建 LLM 余额查询插件实例。"""
    return LLMBalancePlugin()
