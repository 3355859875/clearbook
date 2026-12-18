"""标准 MCP (Model Context Protocol) stdio JSON-RPC 2.0 服务端.

安全设计：仅向 Agent 暴露只读查询工具与 `propose_resolution`（提交待审批提案），
故意不暴露 `approve_proposal`，从协议层杜绝 Agent 自审自批修改账本状态。
"""

from __future__ import annotations

import hashlib
import json
import sys
from typing import Any

from .accounting import generate_clearing_journal
from .models import ResolutionProposal
from .storage import ClearbookStore

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_workspaces",
        "annotations": {"title": "列出对账工作区", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "description": "列出清账系统中的所有对账工作区及其最新对账批次摘要。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_clearing_summary",
        "annotations": {"title": "读取清算平衡摘要", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "description": "读取指定工作区或对账批次的清算平衡表与复式分录平衡状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string", "description": "工作区 ID，例如 saas_cn 或 ecom_stripe"},
                "run_id": {"type": "string", "description": "可选，指定对账批次 ID"},
            },
            "required": ["workspace_id"],
        },
    },
    {
        "name": "list_exceptions",
        "annotations": {"title": "列出挂账异常", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "description": "列出某个对账批次下的挂账异常清单（可按状态或异常类别过滤）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "status": {"type": "string", "enum": ["open", "proposed", "approved", "rejected"]},
                "category": {"type": "string"},
            },
            "required": ["workspace_id"],
        },
    },
    {
        "name": "inspect_exception",
        "annotations": {"title": "查看异常凭证快照", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "description": "查看单条挂账异常的完整原始凭证快照（主记录、候选记录与已有处置提案）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "exception_id": {"type": "string", "description": "异常 ID，例如 exc_xxxx"},
            },
            "required": ["exception_id"],
        },
    },
    {
        "name": "search_records",
        "annotations": {"title": "搜索凭证记录", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        "description": "在指定工作区搜索历史订单、渠道结算流水或银行回单（支持单号、客户名、备注关键词）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "query": {"type": "string"},
            },
            "required": ["workspace_id", "query"],
        },
    },
    {
        "name": "propose_resolution",
        # 只写入 pending 待审提案、不改账本；但同一 Agent 对同一异常重复提交会覆盖其旧提案内容，
        # 因此如实标注 destructiveHint=True（按 MCP 规范，False 仅适用于纯追加写入）。
        "annotations": {
            "title": "提交待审处置提案",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "description": "为某条挂账异常提交带真实证据 ID 的结构化处置提案（固定进入 pending 人工审批队列，不能直接平账）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "exception_id": {"type": "string"},
                "agent_name": {"type": "string", "description": "提交提案的 Agent 名称"},
                "root_cause": {"type": "string"},
                "recommended_action": {
                    "type": "string",
                    "enum": [
                        "backfill_order",
                        "reverse_unpaid_credit",
                        "accept_fee_variance",
                        "link_manual_match",
                        "book_in_transit",
                        "escalate_channel_dispute",
                    ],
                },
                "evidence_record_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "引用的真实凭证 record_id 列表（必须存在于该工作区，否则会被校验拒绝）",
                },
                "proposed_adjustment_minor": {
                    "type": "integer",
                    "description": "建议调账金额（最小整数单位，如分或 cent）",
                },
                "rationale": {"type": "string", "description": "证据链与处置说明"},
                "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            },
            "required": [
                "exception_id",
                "root_cause",
                "recommended_action",
                "evidence_record_ids",
                "proposed_adjustment_minor",
                "rationale",
            ],
        },
    },
]


def handle_mcp_tool_call(store: ClearbookStore, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """处理单个 MCP tools/call 请求（便于单测直接验证协议行为与安全边界）."""
    if name == "list_workspaces":
        return {"workspaces": store.list_workspaces()}

    if name == "get_clearing_summary":
        ws_id = arguments["workspace_id"]
        run = store.get_run(arguments["run_id"]) if arguments.get("run_id") else store.get_latest_run(ws_id)
        if not run:
            raise ValueError(f"工作区 {ws_id} 尚无对账批次")
        journal = generate_clearing_journal(store, run["run_id"])
        return {"run": run, "journal_balanced": journal["balanced"], "journal_totals": {
            "debit": journal["total_debit_display"],
            "credit": journal["total_credit_display"],
        }}

    if name == "list_exceptions":
        ws_id = arguments["workspace_id"]
        run = store.get_latest_run(ws_id)
        if not run:
            raise ValueError(f"工作区 {ws_id} 尚无对账批次")
        excs = store.list_exceptions(
            run["run_id"],
            status=arguments.get("status"),
            category=arguments.get("category"),
        )
        return {"run_id": run["run_id"], "count": len(excs), "exceptions": [e.to_dict() for e in excs]}

    if name == "inspect_exception":
        exc = store.get_exception(arguments["exception_id"])
        if not exc:
            raise ValueError(f"未找到异常: {arguments['exception_id']}")
        run = store.get_run(exc.run_id)
        ws_id = run["workspace_id"]
        primaries = store.get_records(ws_id, record_ids=exc.primary_record_ids)
        candidates = store.get_records(ws_id, record_ids=exc.candidate_record_ids)
        proposals = store.list_proposals(exc.run_id, exception_id=exc.exception_id)
        return {
            "exception": exc.to_dict(),
            "primary_records": [r.to_dict() for r in primaries],
            "candidate_records": [r.to_dict() for r in candidates],
            "proposals": [p.to_dict() for p in proposals],
        }

    if name == "search_records":
        recs = store.search_records(arguments["workspace_id"], arguments["query"])
        return {"count": len(recs), "records": [r.to_dict() for r in recs]}

    if name == "propose_resolution":
        exc = store.get_exception(arguments["exception_id"])
        if not exc:
            raise ValueError(f"未找到异常: {arguments['exception_id']}")
        agent_name = arguments.get("agent_name") or "mcp-client"
        pid = f"prp_{hashlib.sha1(f'{exc.exception_id}|mcp|{agent_name}'.encode()).hexdigest()[:10]}"
        proposal = ResolutionProposal(
            proposal_id=pid,
            exception_id=exc.exception_id,
            run_id=exc.run_id,
            author_kind="mcp_agent",
            author_name=agent_name,
            root_cause=arguments["root_cause"],
            recommended_action=arguments["recommended_action"],
            evidence_record_ids=list(arguments["evidence_record_ids"]),
            proposed_adjustment_minor=int(arguments["proposed_adjustment_minor"]),
            currency=exc.currency,
            rationale=arguments["rationale"],
            confidence=float(arguments.get("confidence", 0.9)),
        )
        saved = store.save_proposal(proposal)
        return {
            "proposal": saved.to_dict(),
            "guardrail_notice": "提案已进入 pending 人工审批队列，需财务人员在网页或 CLI 执行 approve 方可生效。",
        }

    raise ValueError(f"未知或受限的 MCP 工具: {name}")


def handle_jsonrpc_message(store: ClearbookStore, msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method", "")
    req_id = msg.get("id")

    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "clearbook-mcp", "version": "0.1.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

    if method == "tools/call":
        params = msg.get("params") or {}
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            payload = handle_mcp_tool_call(store, tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"调用被拒绝或出错: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"不支持的方法: {method}"},
    }


def run_stdio_mcp_server(store: ClearbookStore) -> None:
    """按行读取 JSON-RPC 2.0 消息并通过 stdout 返回响应."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON 解析错误"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_jsonrpc_message(store, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
