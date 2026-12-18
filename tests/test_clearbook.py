"""清账 Clearbook 自动化测试套件：精确金额、适配器清洗、四级对账引擎、审计篡改检测、MCP 权限边界与 HTTP API."""

from __future__ import annotations

from decimal import Decimal
import pytest
from fastapi.testclient import TestClient

from clearbook.accounting import export_journal_csv, generate_clearing_journal
from clearbook.adapters import detect_profile, parse_csv_records
from clearbook.eval_suite import evaluate_all_benchmarks, seed_demo_workspaces
from clearbook.mcp_server import MCP_TOOLS, handle_jsonrpc_message, handle_mcp_tool_call
from clearbook.models import (
    ResolutionProposal,
    compute_expected_fee,
    format_minor,
    parse_money_to_minor,
)
from clearbook.server import create_app
from clearbook.storage import ClearbookStore


def test_exact_money_rejects_float_and_handles_dirty_formats() -> None:
    with pytest.raises(TypeError, match="禁止直接传入 float"):
        parse_money_to_minor(19.90, "CNY")

    assert parse_money_to_minor("19.90", "CNY") == 1990
    assert parse_money_to_minor('\t="1,280.55"', "CNY") == 128055
    assert parse_money_to_minor("($94.00)", "USD") == -9400
    assert parse_money_to_minor(Decimal("0.01"), "USD") == 1
    assert format_minor(128055, "CNY") == "¥1,280.55"
    assert format_minor(-9400, "USD") == "-$94.00"
    # 19.90 元 * 0.60% = 0.1194 元 -> 四舍五入 12 分
    assert compute_expected_fee(1990, 60, 0) == 12
    # $49.00 * 2.9% + $0.30 = 142.1c + 30c = 172c
    assert compute_expected_fee(4900, 290, 30) == 172


def test_alipay_wechat_adapter_strips_excel_wrappers_and_comments() -> None:
    raw_csv = "\n".join(
        [
            "# 支付宝商户对账单 2026-12",
            "渠道流水号,商户订单号,交易金额,服务费,实收净额,业务类型,入账时间,对方账号,备注",
            '\t="2026120100099",\t="ORD-8801",199.00,1.19,197.81,交易,2026-12-01 10:20:30,u1@ali,充值',
            "# 汇总结束行",
        ]
    )
    assert detect_profile(raw_csv) == "alipay_wechat_csv"
    recs = parse_csv_records(raw_csv, workspace_id="ws_test")
    assert len(recs) == 1
    r = recs[0]
    assert r.external_id == "2026120100099"
    assert r.reference_id == "ORD-8801"
    assert r.gross_minor == 19900
    assert r.fee_minor == 119
    assert r.net_minor == 19781


def test_benchmark_zero_false_matches_and_full_exception_recall() -> None:
    report = evaluate_all_benchmarks()
    cb = report["overall"]["clearbook"]
    fuzzy = report["overall"]["naive_fuzzy"]
    exact = report["overall"]["exact_only"]

    # 核心安全指标：Clearbook 必须保持 0 误平账，同时显著优于传统精确对账召回率
    assert cb["fp"] == 0
    assert cb["precision"] == 1.0
    assert cb["recall"] > 0.90
    assert cb["recall"] > exact["recall"] + 0.25
    # 朴素无拒识基线必然在撞单/未付掉单上踩坑产生 FP
    assert fuzzy["fp"] >= 2
    assert report["exception_classification_recall"] == 1.0


def test_audit_hash_chain_detects_tampering(tmp_path) -> None:
    db_file = tmp_path / "audit_test.db"
    store = ClearbookStore(db_file)
    seed_demo_workspaces(store)

    ok_res = store.verify_audit("saas_cn")
    assert ok_res["valid"] is True
    assert ok_res["checked_count"] >= 3

    # 模拟恶意直接篡改 SQLite 审计表内容
    with store.connect() as conn:
        conn.execute(
            "UPDATE audit_logs SET actor = 'tampered_actor' WHERE workspace_id = 'saas_cn' AND seq = (SELECT MIN(seq) FROM audit_logs WHERE workspace_id = 'saas_cn')"
        )
    bad_res = store.verify_audit("saas_cn")
    assert bad_res["valid"] is False
    assert "校验失败" in bad_res["reason"]


def test_mcp_guardrails_forbid_hallucinated_evidence_and_omit_approval() -> None:
    store = ClearbookStore(":memory:")
    seed_demo_workspaces(store)

    # 1. MCP 工具表不得包含任何审批放行工具
    tool_names = {t["name"] for t in MCP_TOOLS}
    assert "propose_resolution" in tool_names
    assert not any("approve" in name or "review" in name for name in tool_names)

    # 2. 获取一条真实异常
    exc_resp = handle_mcp_tool_call(store, "list_exceptions", {"workspace_id": "saas_cn", "category": "drop_order"})
    assert exc_resp["count"] >= 1
    target_exc = exc_resp["exceptions"][0]

    # 3. 若 Agent 编造不存在的证据 ID，存储层必须拦截报错
    bad_rpc = handle_jsonrpc_message(
        store,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "propose_resolution",
                "arguments": {
                    "exception_id": target_exc["exception_id"],
                    "agent_name": "rogue-agent",
                    "root_cause": "guessed",
                    "recommended_action": "backfill_order",
                    "evidence_record_ids": ["ord_FAKE_HALLUCINATION_999"],
                    "proposed_adjustment_minor": 1000,
                    "rationale": "编造凭证测试",
                },
            },
        },
    )
    assert bad_rpc is not None
    assert bad_rpc["result"]["isError"] is True
    assert "不存在的凭证证据 ID" in bad_rpc["result"]["content"][0]["text"]

    # 4. 传入真实证据 ID 时成功落库，但状态强制为 pending，异常状态仍非 approved
    ok_res = handle_mcp_tool_call(
        store,
        "propose_resolution",
        {
            "exception_id": target_exc["exception_id"],
            "agent_name": "mcp-investigator",
            "root_cause": "verified_webhook_drop",
            "recommended_action": "backfill_order",
            "evidence_record_ids": target_exc["primary_record_ids"],
            "proposed_adjustment_minor": target_exc["exposure_minor"],
            "rationale": "核实渠道流水与订单一致",
        },
    )
    assert ok_res["proposal"]["review_status"] == "pending"
    reloaded_exc = store.get_exception(target_exc["exception_id"])
    assert reloaded_exc is not None and reloaded_exc.status != "approved"


def test_double_entry_clearing_journal_stays_balanced_before_and_after_approval(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "api.db", auto_seed_if_empty=True)
    client = TestClient(app)

    # 1. 首页与健康检查
    assert client.get("/api/health").json()["ok"] is True
    html_res = client.get("/")
    assert html_res.status_code == 200
    assert "清账" in html_res.text

    # 2. 审批前复式分录借贷完全平衡
    ov = client.get("/api/workspaces/saas_cn/overview").json()
    assert ov["journal"]["balanced"] is True
    assert ov["journal"]["total_debit_minor"] == ov["journal"]["total_credit_minor"]
    assert ov["audit_verification"]["valid"] is True

    # 3. 人工审批一条掉单提案后，分录更新为『掉单补记』且借贷依然严格相等
    drop_exc = next(e for e in ov["exceptions"] if e["category"] == "drop_order" and e["proposals"])
    prop_id = drop_exc["proposals"][0]["proposal_id"]
    rev_res = client.post(
        f"/api/proposals/{prop_id}/review",
        json={"decision": "approved", "reviewer": "finance-lead", "note": "已核对支付宝商户后台回单"},
    )
    assert rev_res.status_code == 200
    rev_body = rev_res.json()
    assert rev_body["proposal"]["review_status"] == "approved"
    assert rev_body["journal"]["balanced"] is True
    assert any("掉单补记" in line["account_name"] for line in rev_body["journal"]["lines"])

    # 4. 导出 CSV 与 US Stripe 工作区核验
    csv_res = client.get(f"/api/runs/{ov['run']['run_id']}/journal.csv")
    assert csv_res.status_code == 200
    assert "应收在途清算款" in csv_res.text

    ov_usd = client.get("/api/workspaces/ecom_stripe/overview").json()
    assert ov_usd["journal"]["balanced"] is True
    jnl_csv_str = export_journal_csv(generate_clearing_journal(app.state.store, ov_usd["run"]["run_id"]))
    assert "$" in jnl_csv_str


def test_split_payment_and_batch_payout_and_ambiguity_refusal() -> None:
    from clearbook.engine import reconcile_records
    from clearbook.eval_suite import (
        build_ecom_stripe_scenario,
        build_saas_cn_scenario,
        load_scenario_records,
    )

    # 1. 验证 CNY 场景同时跑通 1:N 拆单、N:1 合并电汇与同额撞单拒识
    sc_cn = build_saas_cn_scenario()
    recs_cn = load_scenario_records(sc_cn)
    res_cn = reconcile_records("saas_cn", recs_cn, sc_cn.config)
    stages_cn = {m.stage for m in res_cn.matches}
    assert {"exact_id", "fuzzy_memo_net", "subset_n_to_1", "subset_1_to_n", "refund_chain"} <= stages_cn
    amb_cn = [e for e in res_cn.exceptions if e.category == "ambiguous_match"]
    assert len(amb_cn) == 1
    assert len(amb_cn[0].candidate_record_ids) == 2

    # 2. 验证 USD Stripe 场景：无批次号 3 合 1 子集和唯一求解成功，等额双子集碰撞被准确拒识拦截
    sc_usd = build_ecom_stripe_scenario()
    recs_usd = load_scenario_records(sc_usd)
    res_usd = reconcile_records("ecom_stripe", recs_usd, sc_usd.config)
    subset_matches = [m for m in res_usd.matches if m.stage == "subset_n_to_1"]
    assert len(subset_matches) == 2  # 显式批次 4 合 1 + 无批次号净额子集 3 合 1
    amb_usd = [e for e in res_usd.exceptions if e.category == "ambiguous_match"]
    assert len(amb_usd) == 1
    assert len(amb_usd[0].candidate_record_ids) == 4


def test_cli_subcommands_end_to_end(tmp_path, capsys) -> None:
    from clearbook.cli import main

    db_path = str(tmp_path / "cli_test.db")
    samples_dir = str(tmp_path / "samples")

    assert main(["--db", db_path, "demo", "--samples-dir", samples_dir]) == 0
    capsys.readouterr()

    assert main(["--db", db_path, "eval", "--json"]) == 0
    eval_out = capsys.readouterr().out
    assert '"false_match_rate": 0.0' in eval_out

    assert main(["--db", db_path, "exceptions", "--workspace", "saas_cn"]) == 0
    exc_out = capsys.readouterr().out
    assert "drop_order" in exc_out

    assert main(["--db", db_path, "journal", "--workspace", "saas_cn", "--csv"]) == 0
    jnl_out = capsys.readouterr().out
    assert "1123,应收在途清算款" in jnl_out

    assert main(["--db", db_path, "audit", "--workspace", "saas_cn"]) == 0
    aud_out = capsys.readouterr().out
    assert '"valid": true' in aud_out



def _rpc_call(store: ClearbookStore, name: str, arguments: dict, req_id: int = 1) -> dict:
    """经 JSON-RPC tools/call 调用 MCP 工具，断言成功并返回解析后的结构化结果."""
    import json

    resp = handle_jsonrpc_message(
        store,
        {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    )
    assert resp is not None and resp["id"] == req_id
    assert resp["result"]["isError"] is False, resp["result"]["content"][0]["text"]
    return json.loads(resp["result"]["content"][0]["text"])


def test_mcp_tools_list_annotations_and_every_tool_end_to_end() -> None:
    store = ClearbookStore(":memory:")
    seed_demo_workspaces(store)

    # 1. 握手与 tools/list：每个工具都带 MCP 行为标注，只有 propose_resolution 不是只读
    init = handle_jsonrpc_message(store, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    assert init is not None and "tools" in init["result"]["capabilities"]
    listed = handle_jsonrpc_message(store, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed is not None
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    assert set(tools) == {
        "list_workspaces",
        "get_clearing_summary",
        "list_exceptions",
        "inspect_exception",
        "search_records",
        "propose_resolution",
    }
    for name, tool in tools.items():
        ann = tool["annotations"]
        assert ann["title"] and ann["openWorldHint"] is False
        # 四个行为提示都必须显式给出布尔值（OpenAI 应用目录会拒收缺项的工具）
        for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann[hint], bool), f"{name} 缺少 {hint}"
        assert ann["readOnlyHint"] is (name != "propose_resolution")
    assert tools["propose_resolution"]["annotations"]["destructiveHint"] is True

    # 2. 只读工具逐个走一遍 tools/call
    ws = _rpc_call(store, "list_workspaces", {})
    ws_ids = {w["workspace_id"] for w in ws["workspaces"]}
    assert "saas_cn" in ws_ids

    summary = _rpc_call(store, "get_clearing_summary", {"workspace_id": "saas_cn"})
    assert summary["journal_balanced"] is True
    summary_by_run = _rpc_call(store, "get_clearing_summary", {"workspace_id": "saas_cn", "run_id": summary["run"]["run_id"]})
    assert summary_by_run["run"]["run_id"] == summary["run"]["run_id"]

    excs = _rpc_call(store, "list_exceptions", {"workspace_id": "saas_cn", "status": "open"})
    assert excs["count"] >= 1
    target = excs["exceptions"][0]

    detail = _rpc_call(store, "inspect_exception", {"exception_id": target["exception_id"]})
    assert detail["exception"]["exception_id"] == target["exception_id"]
    assert [r["record_id"] for r in detail["primary_records"]] == target["primary_record_ids"]

    first_record = detail["primary_records"][0]
    found = _rpc_call(store, "search_records", {"workspace_id": "saas_cn", "query": first_record["external_id"]})
    assert first_record["record_id"] in {r["record_id"] for r in found["records"]}

    # 3. 写工具：提案进入 pending；同参数重复提交幂等（同一个 proposal_id，不新增）
    args = {
        "exception_id": target["exception_id"],
        "agent_name": "coverage-agent",
        "root_cause": "verified",
        "recommended_action": "link_manual_match",
        "evidence_record_ids": target["primary_record_ids"],
        "proposed_adjustment_minor": 0,
        "rationale": "覆盖测试",
    }
    p1 = _rpc_call(store, "propose_resolution", args)
    p2 = _rpc_call(store, "propose_resolution", args)
    assert p1["proposal"]["proposal_id"] == p2["proposal"]["proposal_id"]
    assert p2["proposal"]["review_status"] == "pending"
    after = _rpc_call(store, "inspect_exception", {"exception_id": target["exception_id"]})
    assert sum(p["author_name"] == "coverage-agent" for p in after["proposals"]) == 1

    # 4. 未知工具与未知方法被拒绝
    bad_tool = handle_jsonrpc_message(
        store, {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "approve_proposal", "arguments": {}}}
    )
    assert bad_tool is not None and bad_tool["result"]["isError"] is True
    bad_method = handle_jsonrpc_message(store, {"jsonrpc": "2.0", "id": 10, "method": "resources/list"})
    assert bad_method is not None and bad_method["error"]["code"] == -32601


def test_mcp_cannot_overwrite_already_reviewed_proposal() -> None:
    """回归测试：同一 Agent 重提同 ID 提案时，已审批提案的金额与理由必须保持冻结."""
    store = ClearbookStore(":memory:")
    seed_demo_workspaces(store)
    target = handle_mcp_tool_call(store, "list_exceptions", {"workspace_id": "saas_cn", "category": "drop_order"})[
        "exceptions"
    ][0]
    args = {
        "exception_id": target["exception_id"],
        "agent_name": "mcp-investigator",
        "root_cause": "verified_webhook_drop",
        "recommended_action": "backfill_order",
        "evidence_record_ids": target["primary_record_ids"],
        "proposed_adjustment_minor": target["exposure_minor"],
        "rationale": "原始提案",
    }
    pid = handle_mcp_tool_call(store, "propose_resolution", args)["proposal"]["proposal_id"]
    store.review_proposal(proposal_id=pid, decision="approved", reviewer="finance-lead")

    tampered = handle_jsonrpc_message(
        store,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "propose_resolution",
                "arguments": dict(args, proposed_adjustment_minor=99_999_999, rationale="TAMPERED"),
            },
        },
    )
    assert tampered is not None and tampered["result"]["isError"] is True
    assert "不可再修改" in tampered["result"]["content"][0]["text"]

    stored = [p for p in store.list_proposals(target["run_id"], exception_id=target["exception_id"]) if p.proposal_id == pid]
    assert stored[0].review_status == "approved"
    assert stored[0].proposed_adjustment_minor == target["exposure_minor"]
    assert stored[0].rationale == "原始提案"
