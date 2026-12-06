"""多源账单导入适配器：标准订单、NewAPI/Sub2API 充值单、支付宝/微信结算单、Stripe 流水、企业网银回单."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from typing import Any

from .models import LedgerRecord, clean_cell, parse_iso_dt, parse_money_to_minor


def _make_record_id(workspace_id: str, side: str, source_type: str, external_id: str, row_idx: int) -> str:
    ext = clean_cell(external_id)
    seed = f"{workspace_id}|{side}|{source_type}|{ext or f'row-{row_idx}'}"
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
    prefix = "ord" if side == "order" else "stl"
    return f"{prefix}_{digest}"


def _read_clean_csv_rows(csv_text: str) -> list[dict[str, str]]:
    """读取 CSV 并自动跳过支付宝/微信对账单开头与结尾的 `#` 说明行或汇总分割线."""
    lines: list[str] = []
    for raw_line in csv_text.splitlines():
        stripped = raw_line.strip().lstrip("\ufeff")
        if not stripped:
            continue
        if stripped.startswith("#") or stripped.startswith("---"):
            continue
        lines.append(stripped)
    if not lines:
        return []
    reader = csv.DictReader(io.StringIO("\n".join(lines)))
    out: list[dict[str, str]] = []
    for row in reader:
        cleaned_row = {
            clean_cell(k): clean_cell(v)
            for k, v in row.items()
            if k is not None and clean_cell(k) != ""
        }
        if any(cleaned_row.values()):
            out.append(cleaned_row)
    return out


def _pick(row: dict[str, str], keys: list[str], default: str = "") -> str:
    lower_map = {k.lower(): v for k, v in row.items()}
    for k in keys:
        if k in row and row[k] != "":
            return row[k]
        lk = k.lower()
        if lk in lower_map and lower_map[lk] != "":
            return lower_map[lk]
    return default


def detect_profile(csv_text: str) -> str:
    """根据表头自动识别常见账单类型."""
    rows = _read_clean_csv_rows(csv_text)
    if not rows:
        return "orders_csv"
    headers = {k.lower() for k in rows[0].keys()}
    if "商户订单号" in headers and ("支付宝交易号" in headers or "微信订单号" in headers or "渠道流水号" in headers):
        return "alipay_wechat_csv"
    if "payout_id" in headers or ("balance_transaction_id" in headers and "fee" in headers):
        return "stripe_balance_csv"
    if "银行流水号" in headers or "bank_txn_id" in headers or "摘要附言" in headers:
        return "bank_statement_csv"
    if "quota" in headers or "trade_no" in headers and "payment_method" in headers:
        return "newapi_topup_csv"
    return "orders_csv"


def parse_csv_records(
    csv_text: str,
    *,
    workspace_id: str,
    profile: str = "auto",
    default_currency: str = "CNY",
) -> list[LedgerRecord]:
    """将 CSV 文本按指定或自动识别的 profile 解析为标准化 LedgerRecord 列表."""
    actual_profile = detect_profile(csv_text) if profile == "auto" else profile
    rows = _read_clean_csv_rows(csv_text)
    records: list[LedgerRecord] = []

    for idx, row in enumerate(rows, start=1):
        if actual_profile in {"orders_csv", "newapi_topup_csv"}:
            ext_id = _pick(row, ["order_id", "trade_no", "id", "订单号"])
            ref_id = _pick(row, ["channel_ref", "payment_ref", "reference_id", "外部流水号"], default="")
            cur = _pick(row, ["currency", "币种"], default=default_currency).upper()
            amt_str = _pick(row, ["amount", "gross_amount", "money", "订单金额", "实付金额"], default="0")
            gross = parse_money_to_minor(amt_str, cur)
            status_raw = _pick(row, ["status", "状态"], default="paid").lower()
            status_map = {
                "已支付": "paid",
                "已完成": "paid",
                "success": "paid",
                "completed": "paid",
                "未支付": "pending",
                "待支付": "pending",
                "已取消": "cancelled",
                "已退款": "refunded",
                "refund": "refunded",
            }
            status = status_map.get(status_raw, status_raw)
            kind = _pick(row, ["kind", "type", "类型"], default="charge").lower()
            if kind in {"refund", "退款"} or gross < 0:
                kind = "refund"
                gross = -abs(gross)
            else:
                kind = "charge"
            occurred_raw = _pick(row, ["occurred_at", "created_at", "paid_at", "下单时间", "创建时间"])
            occurred_iso = parse_iso_dt(occurred_raw).strftime("%Y-%m-%dT%H:%M:%SZ")
            counterparty = _pick(row, ["customer", "user_id", "buyer", "客户", "用户"])
            memo = _pick(row, ["memo", "note", "product", "备注", "商品名称"])
            records.append(
                LedgerRecord(
                    record_id=_make_record_id(workspace_id, "order", actual_profile, ext_id, idx),
                    workspace_id=workspace_id,
                    side="order",
                    source_type=actual_profile,
                    external_id=ext_id,
                    reference_id=ref_id,
                    payout_batch_ref=_pick(row, ["payout_batch_ref", "结算批次号"], default=""),
                    record_kind=kind,
                    status=status,
                    currency=cur,
                    gross_minor=gross,
                    fee_minor=0,
                    net_minor=gross,
                    occurred_at=occurred_iso,
                    counterparty=counterparty,
                    memo=memo,
                    raw_json=json.dumps(row, ensure_ascii=False),
                )
            )

        elif actual_profile == "alipay_wechat_csv":
            ext_id = _pick(row, ["渠道流水号", "支付宝交易号", "微信订单号", "txn_id"])
            ref_id = _pick(row, ["商户订单号", "merchant_order_id", "reference_id"])
            cur = _pick(row, ["币种", "currency"], default=default_currency).upper()
            gross = parse_money_to_minor(_pick(row, ["交易金额", "订单金额", "gross"], default="0"), cur)
            fee_raw = parse_money_to_minor(_pick(row, ["服务费", "手续费", "fee"], default="0"), cur)
            fee = abs(fee_raw) if gross >= 0 else -abs(fee_raw)
            net_str = _pick(row, ["实收净额", "结算金额", "入账金额", "net"], default="")
            net = parse_money_to_minor(net_str, cur) if net_str != "" else (gross - fee)
            biz_type = _pick(row, ["业务类型", "交易状态", "type"], default="交易").lower()
            if "退" in biz_type or "refund" in biz_type or gross < 0:
                kind = "refund"
                gross = -abs(gross)
                if net > 0:
                    net = -abs(net)
                fee = gross - net
            else:
                kind = "charge"
            occurred_iso = parse_iso_dt(
                _pick(row, ["入账时间", "完成时间", "交易时间", "occurred_at"])
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            records.append(
                LedgerRecord(
                    record_id=_make_record_id(workspace_id, "settlement", actual_profile, f"{ext_id}-{idx}", idx),
                    workspace_id=workspace_id,
                    side="settlement",
                    source_type=actual_profile,
                    external_id=ext_id,
                    reference_id=ref_id,
                    payout_batch_ref=_pick(row, ["结算批次号", "payout_id"], default=""),
                    record_kind=kind,
                    status="settled",
                    currency=cur,
                    gross_minor=gross,
                    fee_minor=fee,
                    net_minor=net,
                    occurred_at=occurred_iso,
                    counterparty=_pick(row, ["对方账号", "买家账号", "counterparty"]),
                    memo=_pick(row, ["商品名称", "备注", "memo"]),
                    raw_json=json.dumps(row, ensure_ascii=False),
                )
            )

        elif actual_profile == "stripe_balance_csv":
            ext_id = _pick(row, ["balance_transaction_id", "txn_id", "id"])
            ref_id = _pick(row, ["order_id", "metadata_order_id", "reference_id", "description_ref"])
            cur = _pick(row, ["currency"], default="USD").upper()
            gross = parse_money_to_minor(_pick(row, ["gross", "amount"], default="0"), cur)
            fee = parse_money_to_minor(_pick(row, ["fee"], default="0"), cur)
            net_str = _pick(row, ["net"], default="")
            net = parse_money_to_minor(net_str, cur) if net_str != "" else (gross - fee)
            raw_type = _pick(row, ["type", "kind"], default="charge").lower()
            if raw_type in {"refund", "chargeback", "dispute"} or (raw_type != "payout" and gross < 0):
                kind = "refund"
                gross = -abs(gross)
                if net > 0:
                    net = -abs(net)
            elif raw_type == "payout":
                kind = "payout"
                gross = abs(gross)
                net = abs(net)
            else:
                kind = "charge"
            occurred_iso = parse_iso_dt(_pick(row, ["created_at", "available_on", "occurred_at"])).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            records.append(
                LedgerRecord(
                    record_id=_make_record_id(workspace_id, "settlement", actual_profile, ext_id, idx),
                    workspace_id=workspace_id,
                    side="settlement",
                    source_type=actual_profile,
                    external_id=ext_id,
                    reference_id=ref_id,
                    payout_batch_ref=_pick(row, ["payout_id", "payout_batch_ref"], default=""),
                    record_kind=kind,
                    status=_pick(row, ["status"], default="settled").lower(),
                    currency=cur,
                    gross_minor=gross,
                    fee_minor=fee,
                    net_minor=net,
                    occurred_at=occurred_iso,
                    counterparty=_pick(row, ["customer_email", "customer", "counterparty"]),
                    memo=_pick(row, ["description", "memo"]),
                    raw_json=json.dumps(row, ensure_ascii=False),
                )
            )

        elif actual_profile == "bank_statement_csv":
            ext_id = _pick(row, ["银行流水号", "bank_txn_id", "txn_id", "id"])
            ref_id = _pick(row, ["关联单号", "reference_id"], default="")
            cur = _pick(row, ["币种", "currency"], default=default_currency).upper()
            credit_str = _pick(row, ["贷方金额", "收入金额", "credit", "amount", "net"], default="")
            debit_str = _pick(row, ["借方金额", "支出金额", "debit"], default="")
            if credit_str and parse_money_to_minor(credit_str, cur) != 0:
                amt = parse_money_to_minor(credit_str, cur)
            elif debit_str and parse_money_to_minor(debit_str, cur) != 0:
                amt = -abs(parse_money_to_minor(debit_str, cur))
            else:
                amt = 0
            memo = _pick(row, ["摘要附言", "附言", "用途", "memo", "description"])
            raw_kind = _pick(row, ["kind", "type"], default="").lower()
            if amt < 0 or raw_kind == "refund":
                kind = "refund"
            elif raw_kind == "payout" or any(
                kw in memo.lower() for kw in ("payout", "stripe", "结算", "批量入账", "清算")
            ):
                kind = "payout"
            else:
                kind = "charge"
            occurred_iso = parse_iso_dt(_pick(row, ["交易时间", "入账时间", "occurred_at", "date"])).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            records.append(
                LedgerRecord(
                    record_id=_make_record_id(workspace_id, "settlement", actual_profile, ext_id, idx),
                    workspace_id=workspace_id,
                    side="settlement",
                    source_type=actual_profile,
                    external_id=ext_id,
                    reference_id=ref_id,
                    payout_batch_ref=_pick(row, ["结算批次号", "payout_batch_ref"], default=""),
                    record_kind=kind,
                    status="settled",
                    currency=cur,
                    gross_minor=amt,
                    fee_minor=0,
                    net_minor=amt,
                    occurred_at=occurred_iso,
                    counterparty=_pick(row, ["对方户名", "对手方", "counterparty"]),
                    memo=memo,
                    raw_json=json.dumps(row, ensure_ascii=False),
                )
            )
        else:
            raise ValueError(f"不支持的导入配置类型: {actual_profile}")

    return records
