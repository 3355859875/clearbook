"""四级确定性瀑布流对账引擎 + 两条评测对照基线（Exact-Only 与 Naive-Fuzzy）."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
import hashlib
from itertools import combinations

from .models import (
    ClearingSummary,
    LedgerRecord,
    MatchGroup,
    ReconcileException,
    RunConfig,
    compute_expected_fee,
    format_minor,
    normalize_ref,
    parse_iso_dt,
)


@dataclass(slots=True)
class EngineResult:
    run_id: str
    summary: ClearingSummary
    matches: list[MatchGroup]
    exceptions: list[ReconcileException]


def _make_id(prefix: str, run_id: str, idx: int, tag: str = "") -> str:
    seed = f"{run_id}|{prefix}|{idx}|{tag}"
    return f"{prefix}_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:10]}"


def _expected_net(order: LedgerRecord, cfg: RunConfig) -> int:
    if order.record_kind == "refund":
        return order.gross_minor
    fee = compute_expected_fee(order.gross_minor, cfg.fee_rate_bps, cfg.fixed_fee_minor)
    return order.gross_minor - fee


def _within_window(order: LedgerRecord, stl: LedgerRecord, cfg: RunConfig) -> bool:
    t_ord = parse_iso_dt(order.occurred_at)
    t_stl = parse_iso_dt(stl.occurred_at)
    delta_hours = (t_stl - t_ord).total_seconds() / 3600.0
    return -2.0 <= delta_hours <= float(cfg.match_window_hours)


def _memo_mentions_order(order: LedgerRecord, stl: LedgerRecord) -> bool:
    """检查银行附言或结算备注是否包含订单号全称或至少 6 位高辨识度尾部."""
    norm_ord = normalize_ref(order.external_id)
    if len(norm_ord) < 4:
        return False
    haystack = normalize_ref(f"{stl.reference_id} {stl.memo}")
    if not haystack:
        return False
    if norm_ord in haystack:
        return True
    # 常见手工备注只写后 6–8 位单号，例如 ORD-20261201-0089 写成 "尾号12010089" 或 "0089"（至少6位防误碰）
    if len(norm_ord) >= 6 and norm_ord[-6:] in haystack:
        return True
    return False


def _amount_compatible_1to1(order: LedgerRecord, stl: LedgerRecord, cfg: RunConfig) -> tuple[bool, int]:
    """判断单笔订单与单笔流水的金额是否满足确定性费率或原额关系，返回 (是否兼容, 尾差)."""
    tol = cfg.rounding_tolerance_minor
    # 情况 A：结算单自带明确 gross（如支付宝/微信/Stripe 明细）
    if stl.fee_minor != 0 or stl.gross_minor != stl.net_minor:
        diff = stl.gross_minor - order.gross_minor
        return abs(diff) <= tol, diff
    # 情况 B：银行回单只展示扣费后的实收净额，或零手续费公户直转
    diff_gross = stl.net_minor - order.gross_minor
    if abs(diff_gross) <= tol:
        return True, diff_gross
    exp_net = _expected_net(order, cfg)
    diff_net = stl.net_minor - exp_net
    if abs(diff_net) <= tol:
        return True, diff_net
    return False, diff_net


def reconcile_records(
    workspace_id: str,
    records: list[LedgerRecord],
    config: RunConfig | None = None,
    run_id: str | None = None,
) -> EngineResult:
    """执行四级确定性瀑布流对账并输出匹配组、分类异常与清算平衡摘要."""
    cfg = config or RunConfig()
    actual_run_id = run_id or f"run_{hashlib.sha1(f'{workspace_id}|{len(records)}'.encode()).hexdigest()[:8]}"

    orders = [r for r in records if r.side == "order" and r.currency == cfg.currency]
    settlements = [r for r in records if r.side == "settlement" and r.currency == cfg.currency]

    all_times = [parse_iso_dt(r.occurred_at) for r in (*orders, *settlements)]
    cutoff_dt = parse_iso_dt(cfg.cutoff_at) if cfg.cutoff_at else (max(all_times) if all_times else parse_iso_dt("2026-12-06T00:00:00Z"))

    matched_ord_ids: set[str] = set()
    matched_stl_ids: set[str] = set()
    matches: list[MatchGroup] = []
    exceptions: list[ReconcileException] = []
    match_seq = 0
    exc_seq = 0

    # 建立订单索引（含未支付/已取消订单，专门用于抓「掉单」！）
    ord_by_norm_ext: dict[str, LedgerRecord] = {}
    for o in orders:
        key = normalize_ref(o.external_id)
        if key and o.record_kind == "charge":
            ord_by_norm_ext[key] = o

    # =========================================================================
    # 预处理：检测同一笔订单被渠道重复结算（Duplicate Settlement）
    # =========================================================================
    charge_stls_by_ref: dict[str, list[LedgerRecord]] = defaultdict(list)
    for s in settlements:
        if s.record_kind == "charge":
            ref_key = normalize_ref(s.reference_id)
            if ref_key:
                charge_stls_by_ref[ref_key].append(s)

    duplicate_hold_stl_ids: set[str] = set()
    for ref_key, grp in charge_stls_by_ref.items():
        if len(grp) >= 2 and ref_key in ord_by_norm_ext:
            target_ord = ord_by_norm_ext[ref_key]
            # 若多笔结算加总明显超过订单应收（而不是 1:N 拆单刚好等于订单金额），则是重复扣款/重复回调！
            sum_gross = sum(x.gross_minor for x in grp)
            if abs(sum_gross - target_ord.gross_minor) > cfg.rounding_tolerance_minor:
                grp_sorted = sorted(grp, key=lambda x: (x.occurred_at, x.record_id))
                for dup_s in grp_sorted[1:]:
                    duplicate_hold_stl_ids.add(dup_s.record_id)
                    matched_stl_ids.add(dup_s.record_id)
                    exc_seq += 1
                    exceptions.append(
                        ReconcileException(
                            exception_id=_make_id("exc", actual_run_id, exc_seq, dup_s.record_id),
                            run_id=actual_run_id,
                            severity="critical",
                            category="duplicate_settlement",
                            currency=cfg.currency,
                            exposure_minor=dup_s.net_minor,
                            primary_record_ids=[dup_s.record_id],
                            candidate_record_ids=[target_ord.record_id, grp_sorted[0].record_id],
                            title=f"疑似重复收款/回调：{target_ord.external_id}",
                            detail=(
                                f"商户单号 {target_ord.external_id} 出现 {len(grp)} 笔渠道入账，"
                                f"首笔 {grp_sorted[0].external_id} 已进入正常勾稽，本笔 {dup_s.external_id} "
                                f"({format_minor(dup_s.net_minor, cfg.currency)}) 疑似重复扣款需原路退回或核实。"
                            ),
                        )
                    )

    # =========================================================================
    # Stage 1：单号精确匹配 + 掉单拦截 + 合同费率核验 (exact_id)
    # =========================================================================
    for s in settlements:
        if s.record_id in matched_stl_ids or s.record_kind != "charge":
            continue
        ref_key = normalize_ref(s.reference_id)
        if not ref_key or ref_key not in ord_by_norm_ext:
            continue
        o = ord_by_norm_ext[ref_key]
        if o.record_id in matched_ord_ids:
            continue

        # 关键拦截 1：渠道已收款，但业务订单处于未支付/取消状态 -> 典型 Webhook 掉单！
        if o.status in {"pending", "unpaid", "cancelled"}:
            matched_ord_ids.add(o.record_id)
            matched_stl_ids.add(s.record_id)
            exc_seq += 1
            exceptions.append(
                ReconcileException(
                    exception_id=_make_id("exc", actual_run_id, exc_seq, s.record_id),
                    run_id=actual_run_id,
                    severity="critical",
                    category="drop_order",
                    currency=cfg.currency,
                    exposure_minor=s.net_minor,
                    primary_record_ids=[s.record_id, o.record_id],
                    candidate_record_ids=[],
                    title=f"掉单未履约：渠道已收款但订单 {o.external_id} 状态为 {o.status}",
                    detail=(
                        f"渠道流水 {s.external_id} 已实收净额 {format_minor(s.net_minor, cfg.currency)} "
                        f"(交易额 {format_minor(s.gross_minor, cfg.currency)})，但业务单 {o.external_id} 状态仍为 "
                        f"'{o.status}'，客户已付款但未入账/未发放权益。"
                    ),
                )
            )
            continue

        # 关键拦截 2：单号对上，但交易总额不一致 -> 金额篡改或部分入账异常
        gross_diff = s.gross_minor - o.gross_minor
        if s.fee_minor == 0 and s.gross_minor == s.net_minor:
            # 银行净额入账但带单号的情况
            ok, diff = _amount_compatible_1to1(o, s, cfg)
            if not ok:
                matched_ord_ids.add(o.record_id)
                matched_stl_ids.add(s.record_id)
                exc_seq += 1
                exceptions.append(
                    ReconcileException(
                        exception_id=_make_id("exc", actual_run_id, exc_seq, s.record_id),
                        run_id=actual_run_id,
                        severity="high",
                        category="amount_mismatch",
                        currency=cfg.currency,
                        exposure_minor=s.net_minor - _expected_net(o, cfg),
                        primary_record_ids=[o.record_id, s.record_id],
                        candidate_record_ids=[],
                        title=f"单号匹配但入账金额不符：{o.external_id}",
                        detail=(
                            f"订单金额 {format_minor(o.gross_minor, cfg.currency)}，预期实收 "
                            f"{format_minor(_expected_net(o, cfg), cfg.currency)}，实际回单 "
                            f"{format_minor(s.net_minor, cfg.currency)}。"
                        ),
                    )
                )
                continue
            implied_fee = o.gross_minor - s.net_minor if abs(s.net_minor - o.gross_minor) > cfg.rounding_tolerance_minor else 0
            stl_gross = o.gross_minor
            stl_fee = max(0, implied_fee)
        else:
            if abs(gross_diff) > cfg.rounding_tolerance_minor:
                matched_ord_ids.add(o.record_id)
                matched_stl_ids.add(s.record_id)
                exc_seq += 1
                exceptions.append(
                    ReconcileException(
                        exception_id=_make_id("exc", actual_run_id, exc_seq, s.record_id),
                        run_id=actual_run_id,
                        severity="high",
                        category="amount_mismatch",
                        currency=cfg.currency,
                        exposure_minor=gross_diff,
                        primary_record_ids=[o.record_id, s.record_id],
                        candidate_record_ids=[],
                        title=f"单号匹配但交易原额异常：{o.external_id}",
                        detail=(
                            f"订单原额 {format_minor(o.gross_minor, cfg.currency)} 与渠道账单原额 "
                            f"{format_minor(s.gross_minor, cfg.currency)} 相差 {format_minor(gross_diff, cfg.currency)}。"
                        ),
                    )
                )
                continue
            stl_gross = s.gross_minor
            stl_fee = s.fee_minor
            diff = gross_diff

            # 检查手续费是否显著偏离约定费率（订单本身仍可勾稽，但单独生成 medium 级费率异常提醒！）
            expected_fee = compute_expected_fee(o.gross_minor, cfg.fee_rate_bps, cfg.fixed_fee_minor)
            if cfg.fee_rate_bps > 0 and abs(stl_fee - expected_fee) > cfg.fee_anomaly_tolerance_minor:
                exc_seq += 1
                exceptions.append(
                    ReconcileException(
                        exception_id=_make_id("exc", actual_run_id, exc_seq, f"fee-{s.record_id}"),
                        run_id=actual_run_id,
                        severity="medium",
                        category="fee_anomaly",
                        currency=cfg.currency,
                        exposure_minor=stl_fee - expected_fee,
                        primary_record_ids=[o.record_id, s.record_id],
                        candidate_record_ids=[],
                        title=f"渠道手续费超合同基线：{o.external_id}",
                        detail=(
                            f"按约定费率预期手续费 {format_minor(expected_fee, cfg.currency)}，"
                            f"渠道实扣 {format_minor(stl_fee, cfg.currency)}，多扣 "
                            f"{format_minor(stl_fee - expected_fee, cfg.currency)}（可能涉及跨境卡或阶梯费率变更）。"
                        ),
                    )
                )

        matched_ord_ids.add(o.record_id)
        matched_stl_ids.add(s.record_id)
        match_seq += 1
        matches.append(
            MatchGroup(
                match_id=_make_id("m", actual_run_id, match_seq),
                run_id=actual_run_id,
                stage="exact_id",
                confidence=1.0,
                currency=cfg.currency,
                order_ids=[o.record_id],
                settlement_ids=[s.record_id],
                order_gross_minor=o.gross_minor,
                settlement_gross_minor=stl_gross,
                settlement_fee_minor=stl_fee,
                settlement_net_minor=s.net_minor,
                diff_minor=diff,
                explanation=f"单号精确一致 ({o.external_id})，净额与费率校验通过",
            )
        )

    # =========================================================================
    # Stage 2：时间窗内附言单号提取 / 对手方净额唯一匹配 + 多候选歧义拒识 (fuzzy_memo_net)
    # =========================================================================
    paid_unmatched_orders = [
        o for o in orders if o.record_id not in matched_ord_ids and o.record_kind == "charge" and o.status == "paid"
    ]
    for s in settlements:
        if s.record_id in matched_stl_ids or s.record_kind != "charge":
            continue
        # 若结算单明确写了另一个不存在于订单库的商户单号，不要乱凑给别的同金额订单（防止把掉单错配给未收款订单！）
        if normalize_ref(s.reference_id) and normalize_ref(s.reference_id) not in ord_by_norm_ext:
            continue

        memo_hits: list[tuple[LedgerRecord, int]] = []
        amount_counterparty_hits: list[tuple[LedgerRecord, int]] = []
        pure_amount_hits: list[tuple[LedgerRecord, int]] = []

        for o in paid_unmatched_orders:
            if o.record_id in matched_ord_ids:
                continue
            if not _within_window(o, s, cfg):
                continue
            ok, diff = _amount_compatible_1to1(o, s, cfg)
            if not ok:
                continue
            if _memo_mentions_order(o, s):
                memo_hits.append((o, diff))
            elif (
                o.counterparty
                and s.counterparty
                and normalize_ref(o.counterparty) == normalize_ref(s.counterparty)
            ):
                amount_counterparty_hits.append((o, diff))
            else:
                pure_amount_hits.append((o, diff))

        chosen_pool = memo_hits or amount_counterparty_hits
        if len(chosen_pool) == 1:
            o, diff = chosen_pool[0]
            matched_ord_ids.add(o.record_id)
            matched_stl_ids.add(s.record_id)
            implied_fee = max(0, o.gross_minor - s.net_minor) if s.fee_minor == 0 and abs(s.net_minor - o.gross_minor) > cfg.rounding_tolerance_minor else s.fee_minor
            match_seq += 1
            reason_tag = "附言含单号尾部" if memo_hits else f"对手方一致 ({o.counterparty})"
            matches.append(
                MatchGroup(
                    match_id=_make_id("m", actual_run_id, match_seq),
                    run_id=actual_run_id,
                    stage="fuzzy_memo_net",
                    confidence=0.96 if memo_hits else 0.93,
                    currency=cfg.currency,
                    order_ids=[o.record_id],
                    settlement_ids=[s.record_id],
                    order_gross_minor=o.gross_minor,
                    settlement_gross_minor=o.gross_minor if s.fee_minor == 0 else s.gross_minor,
                    settlement_fee_minor=implied_fee,
                    settlement_net_minor=s.net_minor,
                    diff_minor=diff,
                    explanation=f"{reason_tag} + 时间窗与金额校验唯一命中 ({o.external_id})",
                )
            )
        elif len(chosen_pool) > 1 or (not chosen_pool and len(pure_amount_hits) >= 2):
            # 多笔同金额候选撞单：严格拒绝盲猜，冻结候选进入 ambiguous_match
            cands = [x[0] for x in (chosen_pool or pure_amount_hits)]
            matched_stl_ids.add(s.record_id)
            for c in cands:
                matched_ord_ids.add(c.record_id)
            exc_seq += 1
            exceptions.append(
                ReconcileException(
                    exception_id=_make_id("exc", actual_run_id, exc_seq, s.record_id),
                    run_id=actual_run_id,
                    severity="high",
                    category="ambiguous_match",
                    currency=cfg.currency,
                    exposure_minor=s.net_minor,
                    primary_record_ids=[s.record_id],
                    candidate_record_ids=[c.record_id for c in cands],
                    title=f"同金额撞单歧义：回单 {s.external_id} 命中 {len(cands)} 笔候选订单",
                    detail=(
                        f"回单 {s.external_id} ({format_minor(s.net_minor, cfg.currency)}) 在时间窗内同时匹配 "
                        f"{', '.join(c.external_id for c in cands)} 且缺少唯一单号依据，引擎拒绝盲猜平账，请人工核实对手方。"
                    ),
                )
            )

    # =========================================================================
    # Stage 3A-1：按显式结算批次号 (payout_batch_ref) 确定性聚合核销
    # =========================================================================
    payout_stls = [
        s
        for s in settlements
        if s.record_id not in matched_stl_ids and s.record_kind in {"payout", "charge"} and s.net_minor > 0
    ]
    for s in payout_stls:
        if s.record_id in matched_stl_ids or not s.payout_batch_ref:
            continue
        batch_ords = [
            o
            for o in orders
            if o.record_id not in matched_ord_ids
            and o.status == "paid"
            and o.payout_batch_ref == s.payout_batch_ref
        ]
        if len(batch_ords) >= 2:
            exp_sum = sum(_expected_net(o, cfg) for o in batch_ords)
            gross_sum = sum(o.gross_minor for o in batch_ords)
            tol = max(cfg.rounding_tolerance_minor * len(batch_ords), 2)
            if abs(exp_sum - s.net_minor) <= tol or abs(gross_sum - s.net_minor) <= tol:
                for o in batch_ords:
                    matched_ord_ids.add(o.record_id)
                matched_stl_ids.add(s.record_id)
                implied_fee = gross_sum - s.net_minor
                match_seq += 1
                matches.append(
                    MatchGroup(
                        match_id=_make_id("m", actual_run_id, match_seq),
                        run_id=actual_run_id,
                        stage="subset_n_to_1",
                        confidence=0.99,
                        currency=cfg.currency,
                        order_ids=[o.record_id for o in batch_ords],
                        settlement_ids=[s.record_id],
                        order_gross_minor=gross_sum,
                        settlement_gross_minor=gross_sum,
                        settlement_fee_minor=max(0, implied_fee),
                        settlement_net_minor=s.net_minor,
                        diff_minor=s.net_minor - exp_sum if abs(exp_sum - s.net_minor) <= tol else s.net_minor - gross_sum,
                        explanation=f"按结算批次号 {s.payout_batch_ref} 聚合 {len(batch_ords)} 笔订单净额平账",
                    )
                )

    # =========================================================================
    # Stage 3A-2：无批次号多对一合单子集和精确求解 (N:1 Subset-Sum)
    # =========================================================================
    for s in payout_stls:
        if s.record_id in matched_stl_ids or s.payout_batch_ref:
            continue
        if s.record_kind != "payout" and not (s.source_type == "bank_statement_csv" and s.counterparty):
            continue

        cands = [
            o
            for o in orders
            if o.record_id not in matched_ord_ids
            and not o.payout_batch_ref
            and o.status == "paid"
            and o.record_kind == "charge"
            and _within_window(o, s, cfg)
            and (
                s.record_kind == "payout"
                or normalize_ref(o.counterparty) == normalize_ref(s.counterparty)
            )
        ]
        if len(cands) < 2 or len(cands) > 18:
            continue

        valid_subsets: list[tuple[tuple[LedgerRecord, ...], int, str]] = []
        max_k = min(cfg.max_subset_size, len(cands))
        for k in range(2, max_k + 1):
            for combo in combinations(cands, k):
                gross_sum = sum(x.gross_minor for x in combo)
                exp_net_sum = sum(_expected_net(x, cfg) for x in combo)
                tol_k = cfg.rounding_tolerance_minor * k
                if abs(exp_net_sum - s.net_minor) <= tol_k:
                    valid_subsets.append((combo, s.net_minor - exp_net_sum, "扣费后净额合单"))
                elif abs(gross_sum - s.net_minor) <= cfg.rounding_tolerance_minor:
                    valid_subsets.append((combo, s.net_minor - gross_sum, "原额合并汇款"))

        if len(valid_subsets) == 1:
            combo, diff, mode_desc = valid_subsets[0]
            gross_sum = sum(x.gross_minor for x in combo)
            for o in combo:
                matched_ord_ids.add(o.record_id)
            matched_stl_ids.add(s.record_id)
            match_seq += 1
            matches.append(
                MatchGroup(
                    match_id=_make_id("m", actual_run_id, match_seq),
                    run_id=actual_run_id,
                    stage="subset_n_to_1",
                    confidence=0.95,
                    currency=cfg.currency,
                    order_ids=[o.record_id for o in combo],
                    settlement_ids=[s.record_id],
                    order_gross_minor=gross_sum,
                    settlement_gross_minor=gross_sum,
                    settlement_fee_minor=max(0, gross_sum - s.net_minor),
                    settlement_net_minor=s.net_minor,
                    diff_minor=diff,
                    explanation=f"子集和精确唯一求解 ({mode_desc}：{len(combo)} 笔订单合计对上 {s.external_id})",
                )
            )
        elif len(valid_subsets) > 1:
            matched_stl_ids.add(s.record_id)
            union_ids = sorted({o.record_id for combo, _, _ in valid_subsets for o in combo})
            for oid in union_ids:
                matched_ord_ids.add(oid)
            exc_seq += 1
            exceptions.append(
                ReconcileException(
                    exception_id=_make_id("exc", actual_run_id, exc_seq, s.record_id),
                    run_id=actual_run_id,
                    severity="high",
                    category="ambiguous_match",
                    currency=cfg.currency,
                    exposure_minor=s.net_minor,
                    primary_record_ids=[s.record_id],
                    candidate_record_ids=union_ids,
                    title=f"批次合单存在 {len(valid_subsets)} 组等额子集歧义：{s.external_id}",
                    detail=(
                        f"批次入账 {s.external_id} ({format_minor(s.net_minor, cfg.currency)}) 在候选池中存在 "
                        f"{len(valid_subsets)} 种不同订单组合均可凑出同等净额，拒绝猜测，需核对渠道结算明细单。"
                    ),
                )
            )

    # =========================================================================
    # Stage 3B：一对多拆单付款求解 (1:N Split Payment)
    # =========================================================================
    remaining_paid_ords = [
        o for o in orders if o.record_id not in matched_ord_ids and o.status == "paid" and o.record_kind == "charge"
    ]
    for o in remaining_paid_ords:
        if o.record_id in matched_ord_ids:
            continue
        cand_stls = [
            s
            for s in settlements
            if s.record_id not in matched_stl_ids
            and s.record_kind == "charge"
            and s.gross_minor < o.gross_minor
            and _within_window(o, s, cfg)
            and (
                _memo_mentions_order(o, s)
                or (
                    o.counterparty
                    and s.counterparty
                    and normalize_ref(o.counterparty) == normalize_ref(s.counterparty)
                )
            )
        ]
        if len(cand_stls) < 2 or len(cand_stls) > 10:
            continue
        split_hits: list[tuple[LedgerRecord, ...]] = []
        for k in range(2, min(5, len(cand_stls) + 1)):
            for combo in combinations(cand_stls, k):
                sum_gross = sum(x.gross_minor for x in combo)
                sum_net = sum(x.net_minor for x in combo)
                if abs(sum_gross - o.gross_minor) <= cfg.rounding_tolerance_minor or abs(
                    sum_net - _expected_net(o, cfg)
                ) <= cfg.rounding_tolerance_minor * k:
                    split_hits.append(combo)
        if len(split_hits) == 1:
            combo = split_hits[0]
            matched_ord_ids.add(o.record_id)
            for s in combo:
                matched_stl_ids.add(s.record_id)
            sum_gross = sum(x.gross_minor for x in combo)
            sum_fee = sum(x.fee_minor for x in combo)
            sum_net = sum(x.net_minor for x in combo)
            match_seq += 1
            matches.append(
                MatchGroup(
                    match_id=_make_id("m", actual_run_id, match_seq),
                    run_id=actual_run_id,
                    stage="subset_1_to_n",
                    confidence=0.96,
                    currency=cfg.currency,
                    order_ids=[o.record_id],
                    settlement_ids=[x.record_id for x in combo],
                    order_gross_minor=o.gross_minor,
                    settlement_gross_minor=sum_gross,
                    settlement_fee_minor=sum_fee,
                    settlement_net_minor=sum_net,
                    diff_minor=sum_gross - o.gross_minor,
                    explanation=f"拆单付款唯一闭合：订单 {o.external_id} 由 {len(combo)} 笔分次入账合计付清",
                )
            )

    # =========================================================================
    # Stage 4：跨期退款 / 冲正关联 (refund_chain) + 剩余未配项分类
    # =========================================================================
    refund_ords = {normalize_ref(o.external_id): o for o in orders if o.record_kind == "refund"}
    for o in orders:
        if o.record_kind == "refund" and o.reference_id:
            refund_ords[normalize_ref(o.reference_id)] = o

    for s in settlements:
        if s.record_id in matched_stl_ids or s.record_kind != "refund":
            continue
        ref_key = normalize_ref(s.reference_id)
        target_ref_ord = refund_ords.get(ref_key)
        if target_ref_ord and target_ref_ord.record_id not in matched_ord_ids:
            if abs(s.gross_minor - target_ref_ord.gross_minor) <= cfg.rounding_tolerance_minor:
                matched_ord_ids.add(target_ref_ord.record_id)
                matched_stl_ids.add(s.record_id)
                match_seq += 1
                matches.append(
                    MatchGroup(
                        match_id=_make_id("m", actual_run_id, match_seq),
                        run_id=actual_run_id,
                        stage="refund_chain",
                        confidence=0.99,
                        currency=cfg.currency,
                        order_ids=[target_ref_ord.record_id],
                        settlement_ids=[s.record_id],
                        order_gross_minor=target_ref_ord.gross_minor,
                        settlement_gross_minor=s.gross_minor,
                        settlement_fee_minor=s.fee_minor,
                        settlement_net_minor=s.net_minor,
                        diff_minor=s.gross_minor - target_ref_ord.gross_minor,
                        explanation=f"退款单 {target_ref_ord.external_id} 与渠道扣回流水 {s.external_id} 核对一致",
                    )
                )
                continue

        # 未在业务侧登记的渠道退款或拒付（Chargeback）！
        matched_stl_ids.add(s.record_id)
        orig_ord = ord_by_norm_ext.get(ref_key)
        exc_seq += 1
        exceptions.append(
            ReconcileException(
                exception_id=_make_id("exc", actual_run_id, exc_seq, s.record_id),
                run_id=actual_run_id,
                severity="high",
                category="unmatched_refund",
                currency=cfg.currency,
                exposure_minor=s.net_minor,
                primary_record_ids=[s.record_id],
                candidate_record_ids=[orig_ord.record_id] if orig_ord else [],
                title=f"渠道单边退款/拒付扣回：{s.external_id}",
                detail=(
                    f"渠道发生退款/拒付扣款 {format_minor(s.net_minor, cfg.currency)} "
                    f"(关联单号 {s.reference_id or '无'})，但业务订单库无对应退款单，需核查是否回收用户权益或申诉拒付。"
                ),
            )
        )

    # 剩余未匹配结算入账 -> 孤立收款 / 掉单漏建单
    for s in settlements:
        if s.record_id in matched_stl_ids:
            continue
        matched_stl_ids.add(s.record_id)
        exc_seq += 1
        exceptions.append(
            ReconcileException(
                exception_id=_make_id("exc", actual_run_id, exc_seq, s.record_id),
                run_id=actual_run_id,
                severity="critical",
                category="drop_order",
                currency=cfg.currency,
                exposure_minor=s.net_minor,
                primary_record_ids=[s.record_id],
                candidate_record_ids=[],
                title=f"渠道孤立收款（业务库无此单）：{s.external_id}",
                detail=(
                    f"渠道流水 {s.external_id} 实收 {format_minor(s.net_minor, cfg.currency)} "
                    f"(商户单号 '{s.reference_id or '空'}', 附言 '{s.memo or '空'}')，业务库未找到对应订单，疑似漏建单或外部手工收款未入账。"
                ),
            )
        )

    # 剩余未匹配已支付订单 -> 区分期末正常「在途资金 (in_transit)」与逾期「漏收款 / 虚增 (missing_settlement)」
    in_transit_minor = 0
    transit_threshold = cutoff_dt - timedelta(hours=cfg.settlement_lag_hours)
    for o in orders:
        if o.record_id in matched_ord_ids:
            continue
        if o.status in {"pending", "unpaid", "cancelled"}:
            # 未付款且渠道也未收款的取消单属于正常未成交，不产生资金异常
            continue
        ord_dt = parse_iso_dt(o.occurred_at)
        if o.record_kind == "charge" and ord_dt >= transit_threshold:
            exp_net = _expected_net(o, cfg)
            in_transit_minor += exp_net
            exc_seq += 1
            exceptions.append(
                ReconcileException(
                    exception_id=_make_id("exc", actual_run_id, exc_seq, o.record_id),
                    run_id=actual_run_id,
                    severity="low",
                    category="in_transit",
                    currency=cfg.currency,
                    exposure_minor=exp_net,
                    primary_record_ids=[o.record_id],
                    candidate_record_ids=[],
                    title=f"期末正常在途未达款：{o.external_id}",
                    detail=(
                        f"订单发生于 {o.occurred_at}，距对账截止点不足 {cfg.settlement_lag_hours}h 结算周期，"
                        f"预期净额 {format_minor(exp_net, cfg.currency)} 暂挂『应收在途清算款』，下期自动核销。"
                    ),
                )
            )
        else:
            exc_seq += 1
            exceptions.append(
                ReconcileException(
                    exception_id=_make_id("exc", actual_run_id, exc_seq, o.record_id),
                    run_id=actual_run_id,
                    severity="critical",
                    category="missing_settlement",
                    currency=cfg.currency,
                    exposure_minor=-o.gross_minor,
                    primary_record_ids=[o.record_id],
                    candidate_record_ids=[],
                    title=f"逾期未到账 / 疑似虚增履约：{o.external_id}",
                    detail=(
                        f"业务单 {o.external_id} ({format_minor(o.gross_minor, cfg.currency)}) 标记为 '{o.status}' "
                        f"且已超过 {cfg.settlement_lag_hours}h 结算期，但全渠道无对应到账流水，需严查伪造回调、测试单误发或渠道冻结。"
                    ),
                )
            )

    # 汇总清算平衡表
    active_orders = [o for o in orders if o.status not in {"pending", "unpaid", "cancelled"}]
    order_gross_total = sum(o.gross_minor for o in active_orders if o.record_kind == "charge")
    order_refund_total = sum(o.gross_minor for o in active_orders if o.record_kind == "refund")
    matched_order_net_expect = sum(_expected_net(o, cfg) for o in active_orders if o.record_id in matched_ord_ids)

    stl_gross_total = sum(s.gross_minor for s in settlements)
    stl_fee_total = sum(s.fee_minor for s in settlements)
    stl_net_total = sum(s.net_minor for s in settlements)

    # 未解释差额 = 实际结算净额总额 - (业务有效应收总额 + 业务退款总额 - 已识别手续费 - 期末在途净额)
    matched_implied_fees = sum(m.settlement_fee_minor for m in matches)
    expected_cash = order_gross_total + order_refund_total - matched_implied_fees - in_transit_minor
    unexplained_gap = stl_net_total - expected_cash

    open_crit_high = sum(1 for e in exceptions if e.severity in {"critical", "high"} and e.status == "open")
    denom = max(1, len(active_orders))
    matched_active_orders = sum(
        1
        for m in matches
        for oid in m.order_ids
    )
    auto_match_rate = round(matched_active_orders / denom, 4)

    summary = ClearingSummary(
        run_id=actual_run_id,
        workspace_id=workspace_id,
        currency=cfg.currency,
        total_orders_count=len(orders),
        total_settlements_count=len(settlements),
        matched_groups_count=len(matches),
        exceptions_count=len(exceptions),
        open_critical_high_count=open_crit_high,
        order_gross_total_minor=order_gross_total,
        order_refund_total_minor=order_refund_total,
        matched_order_net_expect_minor=matched_order_net_expect,
        settlement_gross_total_minor=stl_gross_total,
        settlement_fee_total_minor=matched_implied_fees if stl_fee_total == 0 else stl_fee_total,
        settlement_net_total_minor=stl_net_total,
        in_transit_minor=in_transit_minor,
        unexplained_gap_minor=unexplained_gap,
        auto_match_rate=auto_match_rate,
        extra_meta={
            "stage_counts": {
                stage: sum(1 for m in matches if m.stage == stage)
                for stage in ("exact_id", "fuzzy_memo_net", "subset_n_to_1", "subset_1_to_n", "refund_chain")
            }
        },
    )

    return EngineResult(
        run_id=actual_run_id,
        summary=summary,
        matches=matches,
        exceptions=exceptions,
    )


# =============================================================================
# 对照基线实现（供 `clearbook eval` 量化复现传统工具与朴素模糊脚本的缺陷）
# =============================================================================


def run_exact_only_baseline(records: list[LedgerRecord], cfg: RunConfig) -> set[tuple[str, str]]:
    """基线 A（传统 ERP / 严格一对一单号+原额核对器）：仅支持显式关联单号一对一且原额相等的正向支付单，不支持批次净额入账、拆单合单、残缺附言与退款链."""
    orders = {
        r.external_id: r
        for r in records
        if r.side == "order" and r.status == "paid" and r.record_kind == "charge"
    }
    pairs: set[tuple[str, str]] = set()
    used_ords: set[str] = set()
    for s in records:
        if s.side != "settlement" or s.record_kind != "charge":
            continue
        o = orders.get(s.reference_id)
        if o and o.record_id not in used_ords and s.gross_minor == o.gross_minor:
            pairs.add((o.record_id, s.record_id))
            used_ords.add(o.record_id)
    return pairs


def run_naive_fuzzy_baseline(records: list[LedgerRecord], cfg: RunConfig) -> set[tuple[str, str]]:
    """基线 B（模拟朴素贪心脚本 / 无拒识护栏的 LLM 模糊连线）：只要时间相近且金额在 ±3.5% 内就直接配对（无同额撞单拒识、无子集和、不查 pending 状态）."""
    orders = [r for r in records if r.side == "order" and r.record_kind == "charge"]
    settlements = [r for r in records if r.side == "settlement" and r.record_kind in {"charge", "payout"}]
    pairs: set[tuple[str, str]] = set()
    used_ords: set[str] = set()
    for s in settlements:
        t_s = parse_iso_dt(s.occurred_at)
        best: LedgerRecord | None = None
        best_dt_gap = 1e18
        for o in orders:
            if o.record_id in used_ords:
                continue
            t_o = parse_iso_dt(o.occurred_at)
            gap_h = (t_s - t_o).total_seconds() / 3600.0
            if not (-4.0 <= gap_h <= 120.0):
                continue
            # 朴素宽松容差：允许 4% 以内任何差额直接连线
            if o.gross_minor > 0 and abs(s.net_minor - o.gross_minor) / o.gross_minor <= 0.04:
                if normalize_ref(s.reference_id) == normalize_ref(o.external_id):
                    best = o
                    break
                if abs(gap_h) < best_dt_gap:
                    best = o
                    best_dt_gap = abs(gap_h)
        if best is not None:
            pairs.add((best.record_id, s.record_id))
            used_ords.add(best.record_id)
    return pairs
