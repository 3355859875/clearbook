"""可复现的脏数据对账基准集（Ground-Truth Benchmark）与三基线量化评测器."""

from __future__ import annotations

import csv
from dataclasses import dataclass
import io
from pathlib import Path
from typing import Any

from .adapters import parse_csv_records
from .engine import reconcile_records, run_exact_only_baseline, run_naive_fuzzy_baseline
from .models import LedgerRecord, RunConfig, compute_expected_fee
from .storage import ClearbookStore
from .triage import run_auto_triage


@dataclass(slots=True)
class BenchmarkScenario:
    scenario_id: str
    name: str
    description: str
    config: RunConfig
    orders_csv: str
    settlements_csv_list: list[tuple[str, str]]  # (profile, csv_text)
    ground_truth_order_ext_to_stl_ext: set[tuple[str, str]]
    expected_exception_categories: dict[str, str]  # external_id -> expected category


def _fmt_yuan(minor: int) -> str:
    return f"{minor / 100:.2f}"


def build_saas_cn_scenario() -> BenchmarkScenario:
    """场景一：国内 API / SaaS 平台多渠道充值与公户结算对账（CNY，0.60% 手续费，含 10 类边缘脏数据）."""
    cfg = RunConfig(
        currency="CNY",
        fee_rate_bps=60,
        fixed_fee_minor=0,
        rounding_tolerance_minor=2,
        fee_anomaly_tolerance_minor=5,
        match_window_hours=96,
        settlement_lag_hours=48,
        cutoff_at="2026-12-05T18:00:00Z",
    )

    order_rows: list[list[str]] = [
        ["order_id", "amount", "currency", "status", "kind", "occurred_at", "customer", "memo"]
    ]
    alipay_lines: list[str] = [
        "# 商户结算对账单导出（含制表符与等号包裹测试）",
        "渠道流水号,商户订单号,交易金额,服务费,实收净额,业务类型,入账时间,对方账号,备注",
    ]
    bank_rows: list[list[str]] = [
        ["银行流水号", "交易时间", "贷方金额", "借方金额", "币种", "对方户名", "摘要附言", "关联单号"]
    ]

    gt_pairs: set[tuple[str, str]] = set()
    gt_excs: dict[str, str] = {}

    # 1. 20 笔常规线上订单（含奇数金额触发四舍五入分位计算、Excel `=".."` 包裹）
    sample_amounts = [
        1990, 2990, 4900, 8880, 9900, 12800, 19900, 29900, 36500, 50000,
        1580, 6600, 10800, 25600, 39900, 64800, 7990, 14900, 21500, 99900,
    ]
    for i, gross in enumerate(sample_amounts, start=1):
        oid = f"NL-20261201-{i:04d}"
        sid = f"ALI2026120199{i:04d}"
        fee = compute_expected_fee(gross, 60, 0)
        net = gross - fee
        hour = (i % 10) + 1
        order_rows.append([oid, _fmt_yuan(gross), "CNY", "paid", "charge", f"2026-12-01T{hour:02d}:15:00Z", f"user_{100+i}", "API额度充值"])
        alipay_lines.append(
            f'\t="{sid}",\t"{oid}",{_fmt_yuan(gross)},{_fmt_yuan(fee)},{_fmt_yuan(net)},交易,2026-12-01T{hour:02d}:15:08Z,buyer_{100+i}@alipay,线上扫码充值'
        )
        gt_pairs.add((oid, sid))

    # 2. 3 笔公户转账：无关联单号列，仅在摘要里带残缺尾号或靠唯一企业户名匹配
    oid_m1, sid_m1 = "NL-20261202-0031", "BK20261202001"
    order_rows.append([oid_m1, "1880.00", "CNY", "paid", "charge", "2026-12-02T03:00:00Z", "杭州云帆智算科技有限公司", "企业团队包年"])
    bank_rows.append([sid_m1, "2026-12-02T06:20:00Z", "1880.00", "", "CNY", "杭州云帆智算科技有限公司", "货款 尾号12020031", ""])
    gt_pairs.add((oid_m1, sid_m1))

    oid_m2, sid_m2 = "NL-20261202-0032", "BK20261202002"
    order_rows.append([oid_m2, "2460.00", "CNY", "paid", "charge", "2026-12-02T04:10:00Z", "宁波极光数据有限公司", "私有部署授权"])
    bank_rows.append([sid_m2, "2026-12-02T09:05:00Z", "2460.00", "", "CNY", "宁波极光数据有限公司", "技术服务费", ""])
    gt_pairs.add((oid_m2, sid_m2))

    oid_m3, sid_m3 = "NL-20261202-0033", "BK20261202003"
    order_rows.append([oid_m3, "3150.00", "CNY", "paid", "charge", "2026-12-02T05:00:00Z", "苏州星河实验室", "算力储值卡"])
    bank_rows.append([sid_m3, "2026-12-02T11:30:00Z", "3150.00", "", "CNY", "其他代付户", "代付 NL-20261202-0033", ""])
    gt_pairs.add((oid_m3, sid_m3))

    # 3. 1:N 拆单付款：单笔 5000 元订单受限额拆成 3000 + 2000 两笔公户打款
    oid_split = "NL-20261202-0035"
    sid_sp1, sid_sp2 = "BK20261202011", "BK20261202012"
    order_rows.append([oid_split, "5000.00", "CNY", "paid", "charge", "2026-12-02T07:00:00Z", "上海青禾电商服务部", "企业大额储值"])
    bank_rows.append([sid_sp1, "2026-12-02T07:30:00Z", "3000.00", "", "CNY", "上海青禾电商服务部", "分批打款1 12020035", ""])
    bank_rows.append([sid_sp2, "2026-12-02T07:35:00Z", "2000.00", "", "CNY", "上海青禾电商服务部", "分批打款2 12020035", ""])
    gt_pairs.add((oid_split, sid_sp1))
    gt_pairs.add((oid_split, sid_sp2))

    # 4. N:1 合并汇款：同一客户 3 笔订单 (1200 + 850 + 1450 = 3500) 合并一笔公户电汇
    m_oids = [("NL-20261203-0045", "1200.00"), ("NL-20261203-0046", "850.00"), ("NL-20261203-0047", "1450.00")]
    sid_merge = "BK20261203020"
    for oid, amt in m_oids:
        order_rows.append([oid, amt, "CNY", "paid", "charge", "2026-12-03T02:00:00Z", "深圳远景跨境物流", "子团队月结"])
        gt_pairs.add((oid, sid_merge))
    bank_rows.append([sid_merge, "2026-12-03T08:00:00Z", "3500.00", "", "CNY", "深圳远景跨境物流", "三部门合并批量入账清算", ""])

    # 5. 正常已登记退款链
    oid_ref, sid_ref = "NL-20261201-R001", "ALI20261203REF01"
    order_rows.append([oid_ref, "-99.00", "CNY", "refunded", "refund", "2026-12-03T04:00:00Z", "user_105", "误充申请退款"])
    alipay_lines.append(f"{sid_ref},{oid_ref},-99.00,-0.59,-98.41,交易退款,2026-12-03T04:01:00Z,buyer_105@alipay,原路退回")
    gt_pairs.add((oid_ref, sid_ref))

    # ================== 真实异常注入 ==================
    # 异常 A：Webhook 超时掉单（渠道已收款 ¥200，业务库仍是 pending 未发货！）
    oid_drop1, sid_drop1 = "NL-20261203-0081", "ALI20261203DROP1"
    order_rows.append([oid_drop1, "200.00", "CNY", "pending", "charge", "2026-12-03T10:00:00Z", "user_drop_81", "充值未回调"])
    alipay_lines.append(f"{sid_drop1},{oid_drop1},200.00,1.20,198.80,交易,2026-12-03T10:00:12Z,buyer_81@alipay,扫码支付")
    gt_excs[sid_drop1] = "drop_order"

    # 异常 B：孤立收款码入账（业务库根本没有这笔订单）
    sid_drop2 = "ALI20261203ORPHAN"
    alipay_lines.append(f"{sid_drop2},,100.00,0.60,99.40,交易,2026-12-03T12:30:00Z,unknown_payer@alipay,门店收款码直付")
    gt_excs[sid_drop2] = "drop_order"

    # 异常 C：逾期未收款 / 疑似伪造回调虚增额度（4 天前标记 paid，全渠道无钱！）
    oid_ghost = "NL-20261201-0099"
    order_rows.append([oid_ghost, "600.00", "CNY", "paid", "charge", "2026-12-01T09:00:00Z", "suspect_acct_09", "大额充值"])
    gt_excs[oid_ghost] = "missing_settlement"

    # 异常 D：同一笔订单客户重复扫码扣款两次（间隔 19 秒）
    oid_dup = "NL-20261203-0085"
    sid_dup1, sid_dup2 = "ALI20261203DUP01", "ALI20261203DUP02"
    order_rows.append([oid_dup, "299.00", "CNY", "paid", "charge", "2026-12-03T14:00:00Z", "user_dup_85", "套餐购买"])
    alipay_lines.append(f"{sid_dup1},{oid_dup},299.00,1.79,297.21,交易,2026-12-03T14:00:05Z,buyer_85@alipay,首次支付")
    alipay_lines.append(f"{sid_dup2},{oid_dup},299.00,1.79,297.21,交易,2026-12-03T14:00:24Z,buyer_85@alipay,重复扣款")
    gt_pairs.add((oid_dup, sid_dup1))
    gt_excs[sid_dup2] = "duplicate_settlement"

    # 异常 E：渠道单边退款（后台直接点退款，业务侧没扣回额度）
    sid_unref = "ALI20261204UNREF"
    alipay_lines.append(f"{sid_unref},NL-20261201-0008,-299.00,-1.79,-297.21,投诉全额退款,2026-12-04T06:00:00Z,buyer_108@alipay,风控直退")
    gt_excs[sid_unref] = "unmatched_refund"

    # 异常 F：高危同金额撞单陷阱（两笔匿名 168 元订单同时段创建，真实世界是 0091 付的款，但回单缺失单号信息！）
    oid_amb1, oid_amb2, sid_amb = "NL-20261204-0091", "NL-20261204-0092", "BK20261204AMB"
    order_rows.append([oid_amb1, "168.00", "CNY", "paid", "charge", "2026-12-04T08:00:00Z", "", "个人转账购买A"])
    order_rows.append([oid_amb2, "168.00", "CNY", "paid", "charge", "2026-12-04T08:06:00Z", "", "个人转账购买B"])
    bank_rows.append([sid_amb, "2026-12-04T08:30:00Z", "168.00", "", "CNY", "个人网银跨行", "转账", ""])
    gt_pairs.add((oid_amb1, sid_amb))  # 真实归属为 0091，但凭证信息不足，正确行为是拒识转人工而非盲猜
    gt_excs[sid_amb] = "ambiguous_match"

    # 异常 G：手续费超标异常（国际卡/分期贴息扣了 2.3%，订单本身仍应正常勾稽）
    oid_fee, sid_fee = "NL-20261204-0095", "ALI20261204FEE"
    order_rows.append([oid_fee, "1000.00", "CNY", "paid", "charge", "2026-12-04T09:00:00Z", "user_intl_95", "年度订阅"])
    alipay_lines.append(f"{sid_fee},{oid_fee},1000.00,23.00,977.00,交易,2026-12-04T09:00:10Z,intl_card@alipay,花呗分期商户贴息")
    gt_pairs.add((oid_fee, sid_fee))
    gt_excs[sid_fee] = "fee_anomaly"

    # 期末正常 T+N 在途订单（距离截止点 2026-12-05T18:00Z 仅 5 小时，不应误报为漏收款！）
    for idx_tr, amt_tr in [(1, "199.00"), (2, "399.00")]:
        oid_tr = f"NL-20261205-T00{idx_tr}"
        order_rows.append([oid_tr, amt_tr, "CNY", "paid", "charge", f"2026-12-05T13:0{idx_tr}:00Z", f"user_tr_{idx_tr}", "期末T+1待结算"])
        gt_excs[oid_tr] = "in_transit"

    orders_buf = io.StringIO()
    csv.writer(orders_buf).writerows(order_rows)
    bank_buf = io.StringIO()
    csv.writer(bank_buf).writerows(bank_rows)

    return BenchmarkScenario(
        scenario_id="saas_cn",
        name="API与SaaS多渠道充值对账 (CNY)",
        description="覆盖支付宝/微信制表符账单、0.6%手续费净额、公户残缺备注、拆单/合单、掉单、重复扣款与同额撞单拒识。",
        config=cfg,
        orders_csv=orders_buf.getvalue(),
        settlements_csv_list=[
            ("alipay_wechat_csv", "\n".join(alipay_lines)),
            ("bank_statement_csv", bank_buf.getvalue()),
        ],
        ground_truth_order_ext_to_stl_ext=gt_pairs,
        expected_exception_categories=gt_excs,
    )


def build_ecom_stripe_scenario() -> BenchmarkScenario:
    """场景二：跨境独立站 Stripe T+2 批次净额入账与拒付对账（USD，2.9% + $0.30 复合费率）."""
    cfg = RunConfig(
        currency="USD",
        fee_rate_bps=290,
        fixed_fee_minor=30,
        rounding_tolerance_minor=2,
        fee_anomaly_tolerance_minor=8,
        match_window_hours=120,
        settlement_lag_hours=72,
        cutoff_at="2026-12-05T20:00:00Z",
    )

    order_rows = [["order_id", "amount", "currency", "status", "kind", "occurred_at", "customer", "payout_batch_ref", "memo"]]
    stripe_rows = [["balance_transaction_id", "order_id", "gross", "fee", "net", "currency", "type", "payout_id", "created_at", "customer_email", "description"]]
    bank_rows = [["bank_txn_id", "occurred_at", "credit", "debit", "currency", "counterparty", "memo", "payout_batch_ref"]]

    gt_pairs: set[tuple[str, str]] = set()
    gt_excs: dict[str, str] = {}

    # 1. 12 笔明细 Stripe 交易对账
    usd_amounts = [2500, 4900, 7900, 12000, 3500, 6400, 9900, 15000, 1900, 4200, 8800, 21000]
    for i, gross in enumerate(usd_amounts, start=1):
        oid = f"SHP-10{i:02d}"
        sid = f"txn_st_{i:04d}"
        fee = compute_expected_fee(gross, 290, 30)
        net = gross - fee
        order_rows.append([oid, _fmt_yuan(gross), "USD", "paid", "charge", f"2026-12-01T{i:02d}:10:00Z", f"cust{i}@shop.io", "", "Overseas Order"])
        stripe_rows.append([sid, oid, _fmt_yuan(gross), _fmt_yuan(fee), _fmt_yuan(net), "USD", "charge", "", f"2026-12-01T{i:02d}:10:05Z", f"cust{i}@shop.io", f"Order {oid}"])
        gt_pairs.add((oid, sid))

    # 2. 银行只收到一笔无明细的 Stripe T+2 批次净额打款（3 笔订单扣除 2.9%+$0.30 后的净额之和，无 payout_batch_ref，考子集和求解！）
    sub_orders = [("SHP-2001", 5000), ("SHP-2002", 8500), ("SHP-2003", 13000)]
    payout_net = 0
    sid_po = "BNK_STRIPE_PO_01"
    for oid, gross in sub_orders:
        fee = compute_expected_fee(gross, 290, 30)
        payout_net += gross - fee
        order_rows.append([oid, _fmt_yuan(gross), "USD", "paid", "charge", "2026-12-02T04:00:00Z", "batch_buyer@shop.io", "", "Stripe Checkout"])
        gt_pairs.add((oid, sid_po))
    bank_rows.append([sid_po, "2026-12-04T09:00:00Z", _fmt_yuan(payout_net), "", "USD", "STRIPE TRANSFER", "STRIPE PAYOUT US-BATCH", ""])

    # 3. 带显式批次号 po_batch_202 的 4 合 1 清算入账
    batch_orders = [("SHP-2011", 4000), ("SHP-2012", 6000), ("SHP-2013", 7500), ("SHP-2014", 11000)]
    po2_net = 0
    sid_po2 = "BNK_STRIPE_PO_02"
    for oid, gross in batch_orders:
        po2_net += gross - compute_expected_fee(gross, 290, 30)
        order_rows.append([oid, _fmt_yuan(gross), "USD", "paid", "charge", "2026-12-02T11:00:00Z", "vip@shop.io", "po_20261204_b2", "Batch Settled"])
        gt_pairs.add((oid, sid_po2))
    bank_rows.append([sid_po2, "2026-12-04T12:00:00Z", _fmt_yuan(po2_net), "", "USD", "STRIPE TRANSFER", "STRIPE PAYOUT", "po_20261204_b2"])

    # 4. 恶意拒付扣回 Chargeback（原单 $79，Stripe 直接扣回 -$79 本金 + $15 拒付罚金 = -$94.00）
    sid_cb = "txn_cb_9001"
    stripe_rows.append([sid_cb, "SHP-1003", "-79.00", "15.00", "-94.00", "USD", "chargeback", "", "2026-12-04T15:00:00Z", "cust3@shop.io", "Chargeback dispute fee included"])
    gt_excs[sid_cb] = "unmatched_refund"

    # 5. Webhook 漏单（Stripe 已收款 $129.00，Shopify 侧订单仍是 pending）
    oid_sdrop, sid_sdrop = "SHP-3001", "txn_st_drop1"
    sdrop_fee = compute_expected_fee(12900, 290, 30)
    order_rows.append([oid_sdrop, "129.00", "USD", "pending", "charge", "2026-12-03T16:00:00Z", "late@shop.io", "", "Unfulfilled"])
    stripe_rows.append([sid_sdrop, oid_sdrop, "129.00", _fmt_yuan(sdrop_fee), _fmt_yuan(12900 - sdrop_fee), "USD", "charge", "", "2026-12-03T16:00:04Z", "late@shop.io", "Paid checkout"])
    gt_excs[sid_sdrop] = "drop_order"

    # 6. 等额子集碰撞陷阱：(40+60=100) 与 (30+70=100) 两组双订单扣除相同费率后净额完全相等 ($96.50)，真实归属前一组但无批次号
    amb_sub_orders = [("SHP-4001", 4000), ("SHP-4002", 6000), ("SHP-4003", 3000), ("SHP-4004", 7000)]
    for oid, gross in amb_sub_orders:
        order_rows.append([oid, _fmt_yuan(gross), "USD", "paid", "charge", "2026-12-03T05:00:00Z", "anon@shop.io", "", "Unbatched"])
    amb_po_net = (4000 - compute_expected_fee(4000, 290, 30)) + (6000 - compute_expected_fee(6000, 290, 30))
    sid_amb_po = "BNK_STRIPE_PO_AMB"
    bank_rows.append([sid_amb_po, "2026-12-05T08:00:00Z", _fmt_yuan(amb_po_net), "", "USD", "STRIPE TRANSFER", "STRIPE PAYOUT COLLISION", ""])
    gt_pairs.add(("SHP-4001", sid_amb_po))
    gt_pairs.add(("SHP-4002", sid_amb_po))
    gt_excs[sid_amb_po] = "ambiguous_match"

    # 7. 期末 T+2 在途订单
    order_rows.append(["SHP-3099", "89.00", "USD", "paid", "charge", "2026-12-05T10:00:00Z", "recent@shop.io", "", "In-transit order"])
    gt_excs["SHP-3099"] = "in_transit"

    obuf, sbuf, bbuf = io.StringIO(), io.StringIO(), io.StringIO()
    csv.writer(obuf).writerows(order_rows)
    csv.writer(sbuf).writerows(stripe_rows)
    csv.writer(bbuf).writerows(bank_rows)

    return BenchmarkScenario(
        scenario_id="ecom_stripe",
        name="跨境独立站 Stripe 批次清算与拒付对账 (USD)",
        description="覆盖 2.9%+$0.30 复合扣费、无明细批次净额子集和反推、显式 Payout 批次核销与 Chargeback 拒付罚金拦截。",
        config=cfg,
        orders_csv=obuf.getvalue(),
        settlements_csv_list=[
            ("stripe_balance_csv", sbuf.getvalue()),
            ("bank_statement_csv", bbuf.getvalue()),
        ],
        ground_truth_order_ext_to_stl_ext=gt_pairs,
        expected_exception_categories=gt_excs,
    )


def load_scenario_records(scenario: BenchmarkScenario) -> list[LedgerRecord]:
    recs = parse_csv_records(
        scenario.orders_csv,
        workspace_id=scenario.scenario_id,
        profile="orders_csv",
        default_currency=scenario.config.currency,
    )
    for prof, text in scenario.settlements_csv_list:
        recs.extend(
            parse_csv_records(
                text,
                workspace_id=scenario.scenario_id,
                profile=prof,
                default_currency=scenario.config.currency,
            )
        )
    return recs


def _score_pairs(pred_ext_pairs: set[tuple[str, str]], gt_ext_pairs: set[tuple[str, str]]) -> dict[str, Any]:
    tp = len(pred_ext_pairs & gt_ext_pairs)
    fp = len(pred_ext_pairs - gt_ext_pairs)
    fn = len(gt_ext_pairs - pred_ext_pairs)
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    false_match_rate = fp / (tp + fp) if (tp + fp) else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "false_match_rate": round(false_match_rate, 4),
    }


def evaluate_all_benchmarks() -> dict[str, Any]:
    """运行全部基准场景，输出 Exact-Only、Naive-Fuzzy 与 Clearbook 的真实对比指标."""
    scenarios = [build_saas_cn_scenario(), build_ecom_stripe_scenario()]
    scenario_reports: list[dict[str, Any]] = []

    agg_counts = {
        "exact_only": {"tp": 0, "fp": 0, "fn": 0},
        "naive_fuzzy": {"tp": 0, "fp": 0, "fn": 0},
        "clearbook": {"tp": 0, "fp": 0, "fn": 0},
    }
    exc_hits = 0
    exc_total = 0

    for sc in scenarios:
        recs = load_scenario_records(sc)
        by_id = {r.record_id: r for r in recs}

        # 1. Exact-Only 基线
        exact_id_pairs = run_exact_only_baseline(recs, sc.config)
        exact_ext = {(by_id[o].external_id, by_id[s].external_id) for o, s in exact_id_pairs}

        # 2. Naive-Fuzzy 基线
        fuzzy_id_pairs = run_naive_fuzzy_baseline(recs, sc.config)
        fuzzy_ext = {(by_id[o].external_id, by_id[s].external_id) for o, s in fuzzy_id_pairs}

        # 3. Clearbook 四级引擎
        res = reconcile_records(sc.scenario_id, recs, sc.config, run_id=f"eval_{sc.scenario_id}")
        cb_ext: set[tuple[str, str]] = set()
        for m in res.matches:
            for oid in m.order_ids:
                for sid in m.settlement_ids:
                    cb_ext.add((by_id[oid].external_id, by_id[sid].external_id))

        # 评估异常分类召回准确度
        detected_ext_to_cat: dict[str, set[str]] = {}
        for e in res.exceptions:
            for rid in e.primary_record_ids:
                ext = by_id[rid].external_id
                detected_ext_to_cat.setdefault(ext, set()).add(e.category)

        sc_exc_hit = 0
        for ext_key, expected_cat in sc.expected_exception_categories.items():
            exc_total += 1
            if expected_cat in detected_ext_to_cat.get(ext_key, set()):
                sc_exc_hit += 1
                exc_hits += 1

        s_exact = _score_pairs(exact_ext, sc.ground_truth_order_ext_to_stl_ext)
        s_fuzzy = _score_pairs(fuzzy_ext, sc.ground_truth_order_ext_to_stl_ext)
        s_cb = _score_pairs(cb_ext, sc.ground_truth_order_ext_to_stl_ext)

        for name, sc_dict in [("exact_only", s_exact), ("naive_fuzzy", s_fuzzy), ("clearbook", s_cb)]:
            for k in ("tp", "fp", "fn"):
                agg_counts[name][k] += sc_dict[k]

        scenario_reports.append(
            {
                "scenario_id": sc.scenario_id,
                "name": sc.name,
                "description": sc.description,
                "ground_truth_pairs": len(sc.ground_truth_order_ext_to_stl_ext),
                "ground_truth_exceptions": len(sc.expected_exception_categories),
                "exception_category_accuracy": round(sc_exc_hit / max(1, len(sc.expected_exception_categories)), 4),
                "methods": {
                    "exact_only": s_exact,
                    "naive_fuzzy": s_fuzzy,
                    "clearbook": s_cb,
                },
            }
        )

    overall: dict[str, Any] = {}
    for name, c in agg_counts.items():
        tp, fp, fn = c["tp"], c["fp"], c["fn"]
        prec = tp / (tp + fp) if (tp + fp) else 1.0
        rec = tp / (tp + fn) if (tp + fn) else 1.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
        overall[name] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
            "false_match_rate": round(fp / (tp + fp) if (tp + fp) else 0.0, 4),
        }

    return {
        "overall": overall,
        "exception_classification_recall": round(exc_hits / max(1, exc_total), 4),
        "exception_hits": exc_hits,
        "exception_total": exc_total,
        "scenarios": scenario_reports,
    }


def seed_demo_workspaces(store: ClearbookStore, sample_dir: Path | None = None) -> list[dict[str, Any]]:
    """向数据库导入两个完整演示工作区并执行对账 + 自动取证调查，同时可落地样本 CSV."""
    created_runs: list[dict[str, Any]] = []
    for sc in (build_saas_cn_scenario(), build_ecom_stripe_scenario()):
        store.ensure_workspace(
            workspace_id=sc.scenario_id,
            name=sc.name,
            description=sc.description,
            currency=sc.config.currency,
            default_config=sc.config,
        )
        store.clear_workspace_records(sc.scenario_id, actor="demo-seeder")
        recs = load_scenario_records(sc)
        store.upsert_records(recs, actor="demo-seeder", source_label=f"{sc.scenario_id}_seed")

        if sample_dir is not None:
            ws_dir = sample_dir / sc.scenario_id
            ws_dir.mkdir(parents=True, exist_ok=True)
            (ws_dir / "orders.csv").write_text(sc.orders_csv, encoding="utf-8")
            for idx, (prof, txt) in enumerate(sc.settlements_csv_list, start=1):
                (ws_dir / f"{idx:02d}_{prof}.csv").write_text(txt, encoding="utf-8")

        res = reconcile_records(sc.scenario_id, recs, sc.config, run_id=f"run_{sc.scenario_id}_v1")
        store.save_run(
            run_id=res.run_id,
            workspace_id=sc.scenario_id,
            config=sc.config,
            summary=res.summary,
            matches=res.matches,
            exceptions=res.exceptions,
            actor="demo-seeder",
        )
        proposals = run_auto_triage(store, res.run_id, include_in_transit=False)
        created_runs.append(
            {
                "workspace_id": sc.scenario_id,
                "name": sc.name,
                "run_id": res.run_id,
                "matched_groups": len(res.matches),
                "exceptions": len(res.exceptions),
                "proposals_generated": len(proposals),
            }
        )
    return created_runs
