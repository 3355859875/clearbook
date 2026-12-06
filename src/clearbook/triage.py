"""受控异常调查器（Guardrailed Triage）：离线规则根因取证 + 可选大模型增强，只出待审批提案，绝不直接改账."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import os
import httpx

from .models import (
    LedgerRecord,
    ReconcileException,
    ResolutionProposal,
    format_minor,
    normalize_ref,
    parse_iso_dt,
)
from .storage import ClearbookStore


def _proposal_id(exc_id: str, author_kind: str) -> str:
    digest = hashlib.sha1(f"{exc_id}|{author_kind}".encode("utf-8")).hexdigest()[:10]
    return f"prp_{digest}"


def investigate_exception_offline(
    exc: ReconcileException,
    all_records_by_id: dict[str, LedgerRecord],
    all_records: list[LedgerRecord],
) -> ResolutionProposal:
    """不依赖外部 API Key 的确定性取证调查器：自动拉取关联凭证、算费率基点、查对手方历史并生成结构化提案."""
    primaries = [all_records_by_id[rid] for rid in exc.primary_record_ids if rid in all_records_by_id]
    cands = [all_records_by_id[rid] for rid in exc.candidate_record_ids if rid in all_records_by_id]
    evidence_ids = list(dict.fromkeys([*exc.primary_record_ids, *exc.candidate_record_ids]))

    root_cause = "unknown_discrepancy"
    action = "escalate_channel_dispute"
    adjustment = 0
    confidence = 0.85
    rationale = exc.detail

    if exc.category == "drop_order":
        stl = next((r for r in primaries if r.side == "settlement"), None)
        ord_rec = next((r for r in primaries if r.side == "order"), None)
        if stl and ord_rec:
            root_cause = "webhook_timeout_unfulfilled_order"
            action = "backfill_order"
            adjustment = stl.net_minor
            confidence = 0.98
            rationale = (
                f"【证据链闭环】渠道流水 {stl.external_id} 已于 {stl.occurred_at} 实收净额 "
                f"{format_minor(stl.net_minor, exc.currency)}，对应订单 {ord_rec.external_id} 状态停留在 '{ord_rec.status}'。"
                f"判定为支付回调丢失（掉单）。建议：审批后将该订单补标为已支付、补发客户权益并确认收入。"
            )
        elif stl:
            # 尝试在未成交订单里搜同对手方或同金额的临近未付单
            nearby_pending = [
                r
                for r in all_records
                if r.side == "order"
                and r.status in {"pending", "unpaid", "cancelled"}
                and abs(r.gross_minor - stl.gross_minor) <= 5
            ]
            if len(nearby_pending) == 1:
                hit = nearby_pending[0]
                if hit.record_id not in evidence_ids:
                    evidence_ids.append(hit.record_id)
                root_cause = "unlinked_manual_payment_with_pending_order"
                action = "backfill_order"
                adjustment = stl.net_minor
                confidence = 0.91
                rationale = (
                    f"孤立收款 {stl.external_id} ({format_minor(stl.net_minor, exc.currency)}) 未填单号，"
                    f"但在未付订单池中发现唯一同额待付单 {hit.external_id} (客户 {hit.counterparty})。"
                    f"建议：人工同客户确认后关联补单入账。"
                )
            else:
                root_cause = "orphan_channel_receipt"
                action = "backfill_order"
                adjustment = stl.net_minor
                confidence = 0.88
                rationale = (
                    f"渠道实收 {stl.external_id} ({format_minor(stl.net_minor, exc.currency)}) 在业务库无任何关联订单，"
                    f"可能为线下收款码直付或外部测试打款。建议：核实付款方 {stl.counterparty or '未知'} 后手工补录订单或原路退回。"
                )

    elif exc.category == "missing_settlement":
        ord_rec = primaries[0] if primaries else None
        root_cause = "unsettled_fulfilled_order"
        action = "reverse_unpaid_credit"
        adjustment = exc.exposure_minor
        confidence = 0.92
        if ord_rec:
            rationale = (
                f"业务订单 {ord_rec.external_id} ({format_minor(ord_rec.gross_minor, exc.currency)}, 客户 {ord_rec.counterparty}) "
                f"状态为已支付且超过结算窗口，但支付渠道与银行流水均无入账记录。"
                f"高危风险：疑似测试管理员手工改库未留备注，或回调签名校验缺陷导致白嫖。建议：核查操作日志并冻结/冲回未收款权益。"
            )

    elif exc.category == "duplicate_settlement":
        dup_stl = primaries[0] if primaries else None
        orig_stl = next((r for r in cands if r.side == "settlement"), None)
        delta_sec = 0
        if dup_stl and orig_stl:
            delta_sec = int(abs((parse_iso_dt(dup_stl.occurred_at) - parse_iso_dt(orig_stl.occurred_at)).total_seconds()))
        root_cause = "duplicate_customer_payment"
        action = "escalate_channel_dispute"
        adjustment = -abs(exc.exposure_minor)
        confidence = 0.97
        rationale = (
            f"同一订单在间隔 {delta_sec} 秒内收到两笔实收款（首笔 {orig_stl.external_id if orig_stl else ''}，"
            f"重复笔 {dup_stl.external_id if dup_stl else ''}）。多收净额 {format_minor(exc.exposure_minor, exc.currency)} "
            f"暂挂预收/待退科目，建议核实后通过原支付渠道发起退款。"
        )

    elif exc.category == "fee_anomaly":
        ord_rec = next((r for r in primaries if r.side == "order"), None)
        stl = next((r for r in primaries if r.side == "settlement"), None)
        implied_bps = 0
        if ord_rec and stl and ord_rec.gross_minor > 0:
            implied_bps = int((Decimal(stl.fee_minor) * Decimal(10_000) / Decimal(ord_rec.gross_minor)).quantize(Decimal("1")))
        root_cause = "international_card_or_tier_fee_surcharge"
        action = "accept_fee_variance"
        adjustment = -abs(exc.exposure_minor)
        confidence = 0.94
        rationale = (
            f"该笔实际折算费率约为 {implied_bps / 100:.2f}% ({implied_bps} bps)，高于基准合同费率，"
            f"常见于国际信用卡附加费、花呗分期商户贴息或外币转换附加费。本金已核对无误，建议批准将该笔多扣服务费计入财务费用。"
        )

    elif exc.category == "amount_mismatch":
        root_cause = "partial_payment_or_unauthorized_discount"
        action = "escalate_channel_dispute"
        adjustment = exc.exposure_minor
        confidence = 0.86
        rationale = (
            f"单号明确一致，但实收金额与订单应收存在 {format_minor(exc.exposure_minor, exc.currency)} 差额，"
            f"超出四舍五入与标准费率范围。建议核查是否存在线下协商抹零、汇款人自担电汇手续费内扣，确认后补记营业外支出或追缴差额。"
        )

    elif exc.category == "unmatched_refund":
        stl = primaries[0] if primaries else None
        orig_ord = cands[0] if cands else None
        root_cause = "out_of_band_refund_or_chargeback"
        action = "reverse_unpaid_credit"
        adjustment = exc.exposure_minor
        confidence = 0.95
        rationale = (
            f"支付渠道后台直接发生了退款/拒付扣回 ({stl.external_id if stl else ''}: "
            f"{format_minor(exc.exposure_minor, exc.currency)})，"
            + (
                f"关联原订单 {orig_ord.external_id} (客户 {orig_ord.counterparty}) 在业务系统内尚未同步扣回额度/标记退款。"
                if orig_ord
                else "且未关联到本周期原订单（跨月历史单退款）。"
            )
            + "建议：立即在业务侧同步补录退款单并回收对应账号剩余额度。"
        )

    elif exc.category == "ambiguous_match":
        stl = primaries[0] if primaries else None
        cand_desc = "、".join(f"{c.external_id}({c.counterparty or '匿名'}, {c.occurred_at})" for c in cands)
        root_cause = "identical_amount_collision_without_memo"
        action = "link_manual_match"
        adjustment = 0
        confidence = 0.82
        rationale = (
            f"回单 {stl.external_id if stl else ''} 缺少唯一单号，同时命中候选：{cand_desc}。"
            f"系统按零误平账原则挂起；建议向财务索取网银电子回单完整付款账号，选定唯一订单后再解锁其余候选。"
        )

    elif exc.category == "in_transit":
        root_cause = "normal_t_plus_n_settlement_lag"
        action = "book_in_transit"
        adjustment = 0
        confidence = 0.99
        rationale = (
            "属于结算周期切分日内的正常未达账项（Funds in Transit），无需催收；"
            "保持在『1123 应收在途清算款』科目，待下批次银行回单导入时自动冲销。"
        )

    return ResolutionProposal(
        proposal_id=_proposal_id(exc.exception_id, "rule_investigator"),
        exception_id=exc.exception_id,
        run_id=exc.run_id,
        author_kind="rule_investigator",
        author_name="clearbook-deterministic-triage",
        root_cause=root_cause,
        recommended_action=action,
        evidence_record_ids=evidence_ids,
        proposed_adjustment_minor=adjustment,
        currency=exc.currency,
        rationale=rationale,
        confidence=confidence,
    )


def _enrich_with_llm_if_configured(
    proposal: ResolutionProposal,
    exc: ReconcileException,
    evidence_records: list[LedgerRecord],
) -> ResolutionProposal:
    """若配置了环境变量 CLEARBOOK_LLM_API_KEY，则调用兼容接口润色补充根因说明，仍严守只读证据边界."""
    api_key = os.environ.get("CLEARBOOK_LLM_API_KEY", "").strip()
    if not api_key:
        return proposal
    base_url = os.environ.get("CLEARBOOK_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.environ.get("CLEARBOOK_LLM_MODEL", "gpt-4o-mini")
    prompt = {
        "exception": exc.to_dict(),
        "deterministic_draft": proposal.to_dict(),
        "evidence_records": [r.to_dict() for r in evidence_records],
    }
    try:
        resp = httpx.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "你是财务对账异常核查助手。禁止修改金额数字，禁止引用输入以外的 record_id。"
                            "请返回 JSON: {\"rationale\": \"简洁中文核查结论与建议动作\"}"
                        ),
                    },
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
                ],
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        if isinstance(parsed.get("rationale"), str) and parsed["rationale"].strip():
            proposal.rationale = parsed["rationale"].strip()
            proposal.author_kind = "llm_investigator"
            proposal.author_name = model
            proposal.proposal_id = _proposal_id(exc.exception_id, "llm_investigator")
    except Exception:
        # 外部 LLM 超时或不可用时无感回退到确定性取证提案，保障离线可靠性
        pass
    return proposal


def run_auto_triage(store: ClearbookStore, run_id: str, include_in_transit: bool = False) -> list[ResolutionProposal]:
    """对指定对账批次下的待处理异常批量执行受控取证调查并写入待审批提案."""
    run_info = store.get_run(run_id)
    if not run_info:
        raise ValueError(f"未找到对账批次: {run_id}")
    ws_id = run_info["workspace_id"]
    all_records = store.get_records(ws_id)
    by_id = {r.record_id: r for r in all_records}
    exceptions = store.list_exceptions(run_id)
    created: list[ResolutionProposal] = []

    for exc in exceptions:
        if exc.status in {"approved", "rejected"}:
            continue
        if exc.category == "in_transit" and not include_in_transit:
            continue
        draft = investigate_exception_offline(exc, by_id, all_records)
        ev_recs = [by_id[rid] for rid in draft.evidence_record_ids if rid in by_id]
        final_prop = _enrich_with_llm_if_configured(draft, exc, ev_recs)
        saved = store.save_proposal(final_prop)
        created.append(saved)
    return created
