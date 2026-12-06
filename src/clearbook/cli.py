"""清账 Clearbook 命令行入口：支持导入、对账、取证、人工审批、分录导出、审计验链、基准评测、MCP 与 Web 服务."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import uvicorn

from .accounting import export_journal_csv, generate_clearing_journal
from .adapters import detect_profile, parse_csv_records
from .engine import reconcile_records
from .eval_suite import evaluate_all_benchmarks, seed_demo_workspaces
from .mcp_server import run_stdio_mcp_server
from .models import RunConfig, format_minor
from .server import create_app
from .storage import ClearbookStore
from .triage import run_auto_triage


def _print_eval_markdown(report: dict) -> None:
    print("# 清账 Clearbook 脏数据对账基准评测报告\n")
    print("| 方法 | TP | FP (误平账) | FN (漏配) | Precision | Recall | F1 | 误平账率 |")
    print("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    labels = {
        "exact_only": "Baseline A：传统单号+原额精确匹配",
        "naive_fuzzy": "Baseline B：无拒识贪心模糊匹配",
        "clearbook": "**Clearbook：四级确定性瀑布流 + 歧义拒识**",
    }
    for key in ("exact_only", "naive_fuzzy", "clearbook"):
        m = report["overall"][key]
        print(
            f"| {labels[key]} | {m['tp']} | {m['fp']} | {m['fn']} | "
            f"{m['precision']*100:.1f}% | {m['recall']*100:.1f}% | {m['f1']*100:.1f}% | "
            f"{m['false_match_rate']*100:.2f}% |"
        )
    print(
        f"\n- **异常根因分类命中率**：`{report['exception_hits']}/{report['exception_total']}` "
        f"(`{report['exception_classification_recall']*100:.1f}%`)"
    )
    print("\n## 分场景明细\n")
    for sc in report["scenarios"]:
        cb = sc["methods"]["clearbook"]
        ex = sc["methods"]["exact_only"]
        fz = sc["methods"]["naive_fuzzy"]
        print(
            f"- **{sc['name']}**（真值对数 {sc['ground_truth_pairs']}，注入异常 {sc['ground_truth_exceptions']}）：\n"
            f"  - Exact-Only: Recall `{ex['recall']*100:.1f}%`, FP `{ex['fp']}`\n"
            f"  - Naive-Fuzzy: Recall `{fz['recall']*100:.1f}%`, **FP `{fz['fp']}` (产生误平账风险)**\n"
            f"  - Clearbook: Precision `{cb['precision']*100:.1f}%`, Recall `{cb['recall']*100:.1f}%`, **FP `{cb['fp']}`**, "
            f"异常分类准确度 `{sc['exception_category_accuracy']*100:.1f}%`"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clearbook", description="清账 Clearbook — 跨源对账与异常核查命令行")
    parser.add_argument("--db", default="data/clearbook.db", help="SQLite 数据库文件路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_demo = sub.add_parser("demo", help="初始化两个真实脏数据演示工作区并完成对账与自动取证")
    p_demo.add_argument("--samples-dir", default="data/samples", help="同时导出标准样本 CSV 目录")

    p_eval = sub.add_parser("eval", help="运行三基线对账评测（Exact-Only vs Naive-Fuzzy vs Clearbook）")
    p_eval.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_imp = sub.add_parser("import", help="导入订单或结算 CSV 文件")
    p_imp.add_argument("--workspace", required=True, help="工作区 ID")
    p_imp.add_argument("--file", required=True, help="CSV 文件路径")
    p_imp.add_argument("--profile", default="auto", help="orders_csv / alipay_wechat_csv / stripe_balance_csv / bank_statement_csv / auto")
    p_imp.add_argument("--currency", default="CNY", help="默认币种")

    p_run = sub.add_parser("run", help="对指定工作区执行四级确定性对账与异常取证")
    p_run.add_argument("--workspace", required=True)
    p_run.add_argument("--currency", default="CNY")
    p_run.add_argument("--fee-bps", type=int, default=60, help="渠道费率基点，如 60 表示 0.60%")
    p_run.add_argument("--fixed-fee-minor", type=int, default=0, help="每笔固定手续费（分/cent）")

    p_exc = sub.add_parser("exceptions", help="查看工作区最新批次的挂账异常与待批提案")
    p_exc.add_argument("--workspace", default="saas_cn")
    p_exc.add_argument("--json", action="store_true")

    p_rev = sub.add_parser("review", help="人工审批或驳回异常处置提案（写入防篡改审计链）")
    p_rev.add_argument("--proposal", required=True, help="提案 ID (prp_...)")
    p_rev.add_argument("--decision", required=True, choices=["approved", "rejected"])
    p_rev.add_argument("--reviewer", required=True, help="审批人姓名或账号")
    p_rev.add_argument("--note", default="", help="审批备注")

    p_jnl = sub.add_parser("journal", help="导出复式记账中转清算科目分录并检验借贷平衡")
    p_jnl.add_argument("--workspace", default="saas_cn")
    p_jnl.add_argument("--csv", action="store_true", help="输出 CSV 文本")

    p_aud = sub.add_parser("audit", help="校验指定工作区的 SHA-256 审计哈希链完整性")
    p_aud.add_argument("--workspace", default="saas_cn")

    sub.add_parser("mcp", help="启动标准 MCP stdio JSON-RPC 服务端（供外部 AI Agent 挂载）")

    p_srv = sub.add_parser("serve", help="启动 Web 复核工作台与 HTTP API 服务")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8420)

    args = parser.parse_args(argv)

    if args.cmd == "eval":
        rep = evaluate_all_benchmarks()
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            _print_eval_markdown(rep)
        return 0

    store = ClearbookStore(args.db)

    if args.cmd == "demo":
        seeded = seed_demo_workspaces(store, sample_dir=Path(args.samples_dir))
        print(json.dumps({"ok": True, "db": args.db, "workspaces": seeded}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "import":
        csv_text = Path(args.file).read_text(encoding="utf-8")
        prof = detect_profile(csv_text) if args.profile == "auto" else args.profile
        store.ensure_workspace(args.workspace, currency=args.currency.upper())
        recs = parse_csv_records(csv_text, workspace_id=args.workspace, profile=prof, default_currency=args.currency.upper())
        n = store.upsert_records(recs, actor="cli", source_label=Path(args.file).name)
        print(json.dumps({"workspace": args.workspace, "profile": prof, "imported": n}, ensure_ascii=False))
        return 0

    if args.cmd == "run":
        cfg = RunConfig(currency=args.currency.upper(), fee_rate_bps=args.fee_bps, fixed_fee_minor=args.fixed_fee_minor)
        recs = store.get_records(args.workspace)
        tag = datetime.now(timezone.utc).strftime("%H%M%S%f")
        run_id = f"run_{args.workspace}_{hashlib.sha1(tag.encode()).hexdigest()[:6]}"
        res = reconcile_records(args.workspace, recs, cfg, run_id=run_id)
        store.save_run(
            run_id=res.run_id,
            workspace_id=args.workspace,
            config=cfg,
            summary=res.summary,
            matches=res.matches,
            exceptions=res.exceptions,
            actor="cli",
        )
        props = run_auto_triage(store, res.run_id)
        print(json.dumps({"run_id": res.run_id, "summary": res.summary.to_dict(), "proposals": len(props)}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "exceptions":
        run = store.get_latest_run(args.workspace)
        if not run:
            print(f"工作区 {args.workspace} 尚无对账记录，请先运行 `clearbook demo`。", file=sys.stderr)
            return 1
        excs = store.list_exceptions(run["run_id"])
        props_by_exc: dict[str, list[dict]] = {}
        for p in store.list_proposals(run["run_id"]):
            props_by_exc.setdefault(p.exception_id, []).append(p.to_dict())
        if args.json:
            print(json.dumps([e.to_dict() | {"proposals": props_by_exc.get(e.exception_id, [])} for e in excs], ensure_ascii=False, indent=2))
        else:
            for e in excs:
                p_list = props_by_exc.get(e.exception_id, [])
                p_tag = f" | 提案: {p_list[0]['proposal_id']} ({p_list[0]['review_status']})" if p_list else ""
                print(
                    f"[{e.severity.upper():8s}] {e.exception_id} | {e.category:20s} | "
                    f"敞口 {format_minor(e.exposure_minor, e.currency):>10s} | {e.title}{p_tag}"
                )
        return 0

    if args.cmd == "review":
        updated = store.review_proposal(
            proposal_id=args.proposal,
            decision=args.decision,
            reviewer=args.reviewer,
            note=args.note,
        )
        print(json.dumps(updated.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "journal":
        run = store.get_latest_run(args.workspace)
        if not run:
            print(f"工作区 {args.workspace} 尚无对账批次", file=sys.stderr)
            return 1
        jnl = generate_clearing_journal(store, run["run_id"])
        if args.csv:
            sys.stdout.write(export_journal_csv(jnl))
        else:
            print(json.dumps(jnl, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "audit":
        res = store.verify_audit(args.workspace)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["valid"] else 2

    if args.cmd == "mcp":
        if not store.list_workspaces():
            seed_demo_workspaces(store)
        run_stdio_mcp_server(store)
        return 0

    if args.cmd == "serve":
        app = create_app(db_path=args.db, auto_seed_if_empty=True)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
