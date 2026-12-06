"""精确金额换算与核心领域模型（全链路使用最小货币整数单位，禁止浮点数参与算账）."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any

CURRENCY_DECIMALS: dict[str, int] = {
    "CNY": 2,
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "HKD": 2,
    "JPY": 0,
}

CURRENCY_SYMBOLS: dict[str, str] = {
    "CNY": "¥",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "HKD": "HK$",
    "JPY": "¥",
}

_CLEAN_AMOUNT_RE = re.compile(r"[,$\s¥€£￥]|^(CNY|USD|EUR|GBP|HKD|JPY)", re.IGNORECASE)
_EXCEL_WRAP_RE = re.compile(r'^[\t\s]*=?"?(.*?)"?[\t\s]*$')


def clean_cell(val: Any) -> str:
    """清理支付宝/微信/网银 CSV 常见的 `\\t`、`="12345"` 包裹与首尾空白."""
    if val is None:
        return ""
    text = str(val).strip()
    m = _EXCEL_WRAP_RE.match(text)
    return m.group(1).strip() if m else text


def normalize_ref(ref: str) -> str:
    """标准化单号以供精确比对：去前缀空白、常见包裹符，保留字母数字，统一大写."""
    cleaned = clean_cell(ref)
    if not cleaned:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", cleaned).upper()


def parse_money_to_minor(value: Any, currency: str = "CNY") -> int:
    """将字符串或 Decimal 金额精确转换为整数最小单位（如分 / cent），拒绝 float 直传."""
    if isinstance(value, float):
        raise TypeError("禁止直接传入 float 金额，请传入字符串、Decimal 或整数分")
    cur = currency.upper()
    decimals = CURRENCY_DECIMALS.get(cur, 2)
    cleaned = clean_cell(value)
    if not cleaned or cleaned in {"-", "--"}:
        return 0
    # 处理会计括号负数，例如 (12.34)
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1]
    cleaned = _CLEAN_AMOUNT_RE.sub("", cleaned).strip()
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"无法解析金额: {value!r}") from exc
    if negative:
        dec = -abs(dec)
    scale = Decimal(10) ** decimals
    minor = (dec * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(minor)


def format_minor(minor: int, currency: str = "CNY", with_symbol: bool = True) -> str:
    """将最小整数单位格式化为可读金额字符串."""
    cur = currency.upper()
    decimals = CURRENCY_DECIMALS.get(cur, 2)
    sym = CURRENCY_SYMBOLS.get(cur, f"{cur} ") if with_symbol else ""
    sign = "-" if minor < 0 else ""
    abs_val = Decimal(abs(minor)) / (Decimal(10) ** decimals)
    quant = Decimal("1") if decimals == 0 else Decimal(f"0.{'0' * decimals}")
    formatted = f"{abs_val.quantize(quant):,}"
    return f"{sign}{sym}{formatted}"


def compute_expected_fee(gross_minor: int, rate_bps: int, fixed_minor: int = 0) -> int:
    """按基点费率（1 bps = 0.01%，如 60 bps = 0.6%，290 bps = 2.9%）+ 固定费四舍五入计算预期手续费."""
    if gross_minor <= 0:
        return 0
    pct_fee = (Decimal(gross_minor) * Decimal(rate_bps) / Decimal(10_000)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(pct_fee) + fixed_minor


def parse_iso_dt(value: str) -> datetime:
    """解析常见日期时间格式并统一转为 UTC datetime."""
    cleaned = clean_cell(value)
    if not cleaned:
        raise ValueError("空时间戳")
    normalized = cleaned.replace("/", "-")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(normalized, fmt)
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"无法解析时间: {value!r}")
    if dt.tzinfo is None:
        # 国内默认北京时间 +08:00，统一折算为 UTC 存储比较
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(slots=True)
class LedgerRecord:
    record_id: str
    workspace_id: str
    side: str  # "order" | "settlement"
    source_type: str
    external_id: str
    reference_id: str
    payout_batch_ref: str
    record_kind: str  # "charge" | "refund" | "payout"
    status: str
    currency: str
    gross_minor: int
    fee_minor: int
    net_minor: int
    occurred_at: str
    counterparty: str
    memo: str
    raw_json: str = "{}"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["gross_display"] = format_minor(self.gross_minor, self.currency)
        d["fee_display"] = format_minor(self.fee_minor, self.currency)
        d["net_display"] = format_minor(self.net_minor, self.currency)
        return d


@dataclass(slots=True)
class RunConfig:
    currency: str = "CNY"
    fee_rate_bps: int = 60  # 默认 0.60%（国内微信/支付宝常见费率；Stripe 用 290 + 30c）
    fixed_fee_minor: int = 0
    rounding_tolerance_minor: int = 2  # 允许最多 2 分钱四舍五入尾差
    fee_anomaly_tolerance_minor: int = 5  # 手续费偏离超过 5 分钱触发费率异常提醒
    match_window_hours: int = 96  # 允许渠道结算晚于订单最多 96 小时
    settlement_lag_hours: int = 48  # 期末 48 小时内未结算订单归为正常「在途资金」
    cutoff_at: str | None = None  # 对账截止时点（为空则取数据集中最大时间）
    max_subset_size: int = 6  # 子集和求解最大阶数


@dataclass(slots=True)
class MatchGroup:
    match_id: str
    run_id: str
    stage: str
    confidence: float
    currency: str
    order_ids: list[str]
    settlement_ids: list[str]
    order_gross_minor: int
    settlement_gross_minor: int
    settlement_fee_minor: int
    settlement_net_minor: int
    diff_minor: int
    explanation: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["order_gross_display"] = format_minor(self.order_gross_minor, self.currency)
        d["settlement_net_display"] = format_minor(self.settlement_net_minor, self.currency)
        d["settlement_fee_display"] = format_minor(self.settlement_fee_minor, self.currency)
        d["diff_display"] = format_minor(self.diff_minor, self.currency)
        return d


@dataclass(slots=True)
class ReconcileException:
    exception_id: str
    run_id: str
    severity: str  # "critical" | "high" | "medium" | "low"
    category: str
    currency: str
    exposure_minor: int
    primary_record_ids: list[str]
    candidate_record_ids: list[str]
    title: str
    detail: str
    status: str = "open"  # "open" | "proposed" | "approved" | "rejected"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["exposure_display"] = format_minor(self.exposure_minor, self.currency)
        return d


@dataclass(slots=True)
class ResolutionProposal:
    proposal_id: str
    exception_id: str
    run_id: str
    author_kind: str  # "rule_investigator" | "mcp_agent" | "llm_investigator" | "human"
    author_name: str
    root_cause: str
    recommended_action: str
    evidence_record_ids: list[str]
    proposed_adjustment_minor: int
    currency: str
    rationale: str
    confidence: float
    review_status: str = "pending"  # "pending" | "approved" | "rejected"
    reviewed_by: str = ""
    review_note: str = ""
    created_at: str = ""
    reviewed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["proposed_adjustment_display"] = format_minor(self.proposed_adjustment_minor, self.currency)
        return d


@dataclass(slots=True)
class JournalLine:
    line_no: int
    account_code: str
    account_name: str
    debit_minor: int
    credit_minor: int
    currency: str
    memo: str
    source_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["debit_display"] = format_minor(self.debit_minor, self.currency)
        d["credit_display"] = format_minor(self.credit_minor, self.currency)
        return d


@dataclass(slots=True)
class ClearingSummary:
    run_id: str
    workspace_id: str
    currency: str
    total_orders_count: int
    total_settlements_count: int
    matched_groups_count: int
    exceptions_count: int
    open_critical_high_count: int
    order_gross_total_minor: int
    order_refund_total_minor: int
    matched_order_net_expect_minor: int
    settlement_gross_total_minor: int
    settlement_fee_total_minor: int
    settlement_net_total_minor: int
    in_transit_minor: int
    unexplained_gap_minor: int
    auto_match_rate: float
    extra_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for key in (
            "order_gross_total_minor",
            "order_refund_total_minor",
            "settlement_gross_total_minor",
            "settlement_fee_total_minor",
            "settlement_net_total_minor",
            "in_transit_minor",
            "unexplained_gap_minor",
        ):
            base = key.removesuffix("_minor")
            d[f"{base}_display"] = format_minor(getattr(self, key), self.currency)
        return d
