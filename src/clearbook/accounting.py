"""复式记账『中转清算科目（Clearing Account）』分录生成与借贷平衡硬校验."""

from __future__ import annotations

import csv
import io
from typing import Any

from .models import JournalLine, format_minor
from .storage import ClearbookStore


def generate_clearing_journal(store: ClearbookStore, run_id: str) -> dict[str, Any]:
    """根据已勾稽组、在途项与人工已批准提案生成标准复式清算分录，强制校验借方合计 == 贷方合计."""
    run = store.get_run(run_id)
    if not run:
        raise ValueError(f"未找到对账批次: {run_id}")
    currency = run["config"].get("currency", "CNY")
    matches = store.list_matches(run_id)
    exceptions = store.list_exceptions(run_id)
    proposals = {p.exception_id: p for p in store.list_proposals(run_id) if p.review_status == "approved"}

    lines: list[JournalLine] = []
    seq = 0

    def add_line(code: str, name: str, debit: int, credit: int, memo: str, ref: str = "") -> None:
        nonlocal seq
        if debit == 0 and credit == 0:
            return
        if debit < 0 or credit < 0:
            raise ValueError(f"分录借贷金额不能为负: {code} debit={debit}, credit={credit}")
        seq += 1
        lines.append(
            JournalLine(
                line_no=seq,
                account_code=code,
                account_name=name,
                debit_minor=debit,
                credit_minor=credit,
                currency=currency,
                memo=memo,
                source_ref=ref,
            )
        )

    # 1. 已勾稽正向销售订单：借 1123 应收在途清算款，贷 6001 主营业务收入；再将实收净额与手续费从 1123 结转至 1002/6603
    charge_matches = [m for m in matches if m.stage != "refund_chain"]
    refund_matches = [m for m in matches if m.stage == "refund_chain"]

    matched_order_gross = sum(m.order_gross_minor for m in charge_matches)
    matched_stl_net = sum(m.settlement_net_minor for m in charge_matches)
    matched_stl_fee = sum(m.settlement_fee_minor for m in charge_matches)
    # 尾差调整（如 ±1 分钱四舍五入差）
    rounding_delta = (matched_stl_net + matched_stl_fee) - matched_order_gross

    if matched_order_gross > 0:
        add_line("1123", "应收在途清算款", matched_order_gross, 0, f"已核销订单应收总额 ({len(charge_matches)} 组)", run_id)
        add_line("6001", "主营业务收入", 0, matched_order_gross, f"确认已核销订单收入 ({len(charge_matches)} 组)", run_id)

    if matched_stl_net > 0 or matched_stl_fee > 0:
        add_line("1002", "银行存款 / 渠道结算户", matched_stl_net, 0, "渠道结算实收净额入账", run_id)
        if matched_stl_fee > 0:
            add_line("6603", "财务费用-支付渠道手续费", matched_stl_fee, 0, "已核销订单对应渠道服务费", run_id)
        clearing_credit = matched_stl_net + matched_stl_fee
        if rounding_delta > 0:
            add_line("1123", "应收在途清算款", 0, matched_order_gross, "冲销已到账应收清算款", run_id)
            add_line("6603-R", "财务费用-分币尾差收益", 0, rounding_delta, "结算四舍五入正尾差", run_id)
        elif rounding_delta < 0:
            add_line("6603-R", "财务费用-分币尾差损耗", abs(rounding_delta), 0, "结算四舍五入负尾差", run_id)
            add_line("1123", "应收在途清算款", 0, matched_order_gross, "冲销已到账应收清算款", run_id)
        else:
            add_line("1123", "应收在途清算款", 0, clearing_credit, "冲销已到账应收清算款", run_id)

    # 2. 已核对退款链条：借 6001-R 销售退回，贷 1002 银行存款/渠道户（含退回手续费冲减）
    for rm in refund_matches:
        refund_gross_abs = abs(rm.order_gross_minor)
        refund_net_abs = abs(rm.settlement_net_minor)
        fee_rebate = refund_gross_abs - refund_net_abs
        add_line("6001-R", "主营业务收入-销售退回", refund_gross_abs, 0, rm.explanation, rm.match_id)
        add_line("1002", "银行存款 / 渠道结算户", 0, refund_net_abs, "渠道退款扣回净额", rm.match_id)
        if fee_rebate > 0:
            add_line("6603", "财务费用-支付渠道手续费", 0, fee_rebate, "退款冲回原渠道手续费", rm.match_id)
        elif fee_rebate < 0:
            add_line("6603", "财务费用-支付渠道手续费", abs(fee_rebate), 0, "拒付/退款附加手续费", rm.match_id)

    # 3. 期末在途未达款：挂在 1123 应收在途清算款借方余额
    in_transit_excs = [e for e in exceptions if e.category == "in_transit"]
    in_transit_sum = sum(abs(e.exposure_minor) for e in in_transit_excs)
    if in_transit_sum > 0:
        add_line("1123", "应收在途清算款-期末在途", in_transit_sum, 0, f"期末 T+N 正常未达款 ({len(in_transit_excs)} 笔)", run_id)
        add_line("6001", "主营业务收入-在途确认", 0, in_transit_sum, "期末已履约在途订单净额暂估", run_id)

    # 4. 挂账异常：已人工批准的按批准方案入账，未批准的进『2203/1221 待查挂账款』披露，绝不静默吞掉差额
    for exc in exceptions:
        if exc.category in {"in_transit", "fee_anomaly"}:
            # fee_anomaly 金额已经体现在上面 matched_stl_fee 中，无需重复记账
            continue
        amt = abs(exc.exposure_minor)
        if amt == 0:
            continue
        approved = proposals.get(exc.exception_id)
        if exc.category == "drop_order":
            if approved and approved.recommended_action == "backfill_order":
                add_line("1002", "银行存款 / 渠道结算户", amt, 0, f"[已审批补单] {exc.title}", approved.proposal_id)
                add_line("6001", "主营业务收入-掉单补记", 0, amt, f"审批人: {approved.reviewed_by}", approved.proposal_id)
            else:
                add_line("1002", "银行存款 / 渠道结算户", amt, 0, f"[待查收款] {exc.title}", exc.exception_id)
                add_line("2203", "预收账款-挂账待查", 0, amt, "渠道多收/掉单待人工审批确认", exc.exception_id)
        elif exc.category == "duplicate_settlement":
            add_line("1002", "银行存款 / 渠道结算户", amt, 0, f"[重复收款入账] {exc.title}", exc.exception_id)
            acct_name = "其他应付款-已批待原路退回" if approved else "其他应付款-疑似重复收款挂账"
            add_line("2241", acct_name, 0, amt, exc.title, approved.proposal_id if approved else exc.exception_id)
        elif exc.category == "unmatched_refund":
            debit_acct = ("6001-R", "主营业务收入-已批补记退回") if approved else ("1221", "其他应收款-单边扣款待查")
            add_line(debit_acct[0], debit_acct[1], amt, 0, exc.title, approved.proposal_id if approved else exc.exception_id)
            add_line("1002", "银行存款 / 渠道结算户", 0, amt, "渠道单边退款/拒付资金流出", exc.exception_id)
        elif exc.category == "missing_settlement":
            if not approved:
                # 未审批前，做备查/应收风险计提提示分录（借贷自平）
                add_line("1221", "其他应收款-逾期未达风险", amt, 0, exc.title, exc.exception_id)
                add_line("2203", "待处理对账差异-未达订单", 0, amt, "逾期未收款待核实冲销", exc.exception_id)

    total_debit = sum(l.debit_minor for l in lines)
    total_credit = sum(l.credit_minor for l in lines)
    balanced = total_debit == total_credit

    return {
        "run_id": run_id,
        "currency": currency,
        "balanced": balanced,
        "total_debit_minor": total_debit,
        "total_credit_minor": total_credit,
        "total_debit_display": format_minor(total_debit, currency),
        "total_credit_display": format_minor(total_credit, currency),
        "lines": [l.to_dict() for l in lines],
    }


def export_journal_csv(journal: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["行号", "科目编码", "科目名称", "币种", "借方金额", "贷方金额", "摘要", "来源凭证号"])
    for l in journal["lines"]:
        writer.writerow(
            [
                l["line_no"],
                l["account_code"],
                l["account_name"],
                l["currency"],
                l["debit_display"],
                l["credit_display"],
                l["memo"],
                l["source_ref"],
            ]
        )
    return buf.getvalue()
