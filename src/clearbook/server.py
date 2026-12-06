"""FastAPI 后端服务：对账管理 API、人工审批门禁、复式分录导出与原生静态工作台托管."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .accounting import export_journal_csv, generate_clearing_journal
from .adapters import detect_profile, parse_csv_records
from .engine import reconcile_records
from .eval_suite import evaluate_all_benchmarks, seed_demo_workspaces
from .models import ResolutionProposal, RunConfig
from .storage import ClearbookStore
from .triage import run_auto_triage


class ImportCsvRequest(BaseModel):
    workspace_id: str = Field(..., min_length=1)
    workspace_name: str | None = None
    currency: str = "CNY"
    profile: str = "auto"
    csv_text: str = Field(..., min_length=1)


class RunReconcileRequest(BaseModel):
    workspace_id: str
    currency: str | None = None
    fee_rate_bps: int | None = None
    fixed_fee_minor: int | None = None
    rounding_tolerance_minor: int | None = None
    settlement_lag_hours: int | None = None
    auto_triage: bool = True


class ProposalSubmitRequest(BaseModel):
    author_name: str = "analyst-agent"
    root_cause: str
    recommended_action: str
    evidence_record_ids: list[str]
    proposed_adjustment_minor: int = 0
    rationale: str
    confidence: float = 0.9


class ProposalReviewRequest(BaseModel):
    decision: str = Field(..., pattern="^(approved|rejected)$")
    reviewer: str = Field(..., min_length=1)
    note: str = ""


def create_app(
    db_path: str | Path = "data/clearbook.db",
    web_dir: str | Path | None = None,
    auto_seed_if_empty: bool = True,
) -> FastAPI:
    store = ClearbookStore(db_path)
    actual_web_dir = Path(web_dir) if web_dir else Path(__file__).resolve().parents[2] / "web"

    if auto_seed_if_empty and not store.list_workspaces():
        sample_dir = Path(db_path).parent / "samples" if str(db_path) != ":memory:" else None
        seed_demo_workspaces(store, sample_dir=sample_dir)

    app = FastAPI(
        title="清账 Clearbook API",
        version="0.1.0",
        description="确定性规则优先 + 受控 Agent 兜底的跨源对账与异常核查工作台",
    )
    app.state.store = store

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": "0.1.0"}

    @app.get("/api/workspaces")
    def list_workspaces() -> dict[str, Any]:
        return {"workspaces": store.list_workspaces()}

    @app.post("/api/demo/reset")
    def reset_demo() -> dict[str, Any]:
        runs = seed_demo_workspaces(store)
        return {"seeded": runs}

    @app.post("/api/import/csv")
    def import_csv(req: ImportCsvRequest) -> dict[str, Any]:
        detected = detect_profile(req.csv_text) if req.profile == "auto" else req.profile
        store.ensure_workspace(
            workspace_id=req.workspace_id,
            name=req.workspace_name or req.workspace_id,
            currency=req.currency.upper(),
        )
        try:
            records = parse_csv_records(
                req.csv_text,
                workspace_id=req.workspace_id,
                profile=detected,
                default_currency=req.currency.upper(),
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"CSV 解析失败: {exc}") from exc
        count = store.upsert_records(records, actor="web-importer", source_label=detected)
        return {"workspace_id": req.workspace_id, "profile": detected, "imported_count": count}

    @app.post("/api/reconcile/run")
    def trigger_reconcile(req: RunReconcileRequest) -> dict[str, Any]:
        workspaces = {w["workspace_id"]: w for w in store.list_workspaces()}
        if req.workspace_id not in workspaces:
            raise HTTPException(status_code=404, detail=f"工作区不存在: {req.workspace_id}")
        base_cfg = workspaces[req.workspace_id]["default_config"]
        cfg = RunConfig(
            currency=(req.currency or base_cfg.get("currency", "CNY")).upper(),
            fee_rate_bps=req.fee_rate_bps if req.fee_rate_bps is not None else base_cfg.get("fee_rate_bps", 60),
            fixed_fee_minor=req.fixed_fee_minor if req.fixed_fee_minor is not None else base_cfg.get("fixed_fee_minor", 0),
            rounding_tolerance_minor=(
                req.rounding_tolerance_minor
                if req.rounding_tolerance_minor is not None
                else base_cfg.get("rounding_tolerance_minor", 2)
            ),
            fee_anomaly_tolerance_minor=base_cfg.get("fee_anomaly_tolerance_minor", 5),
            match_window_hours=base_cfg.get("match_window_hours", 96),
            settlement_lag_hours=(
                req.settlement_lag_hours
                if req.settlement_lag_hours is not None
                else base_cfg.get("settlement_lag_hours", 48)
            ),
            cutoff_at=base_cfg.get("cutoff_at"),
        )
        records = store.get_records(req.workspace_id)
        ts_tag = datetime.now(timezone.utc).strftime("%H%M%S%f")
        run_id = f"run_{req.workspace_id}_{hashlib.sha1(ts_tag.encode()).hexdigest()[:6]}"
        result = reconcile_records(req.workspace_id, records, cfg, run_id=run_id)
        store.save_run(
            run_id=result.run_id,
            workspace_id=req.workspace_id,
            config=cfg,
            summary=result.summary,
            matches=result.matches,
            exceptions=result.exceptions,
            actor="web-operator",
        )
        proposals = run_auto_triage(store, result.run_id) if req.auto_triage else []
        return {
            "run_id": result.run_id,
            "summary": result.summary.to_dict(),
            "proposals_count": len(proposals),
        }

    @app.get("/api/workspaces/{workspace_id}/overview")
    def workspace_overview(workspace_id: str) -> dict[str, Any]:
        run = store.get_latest_run(workspace_id)
        if not run:
            raise HTTPException(status_code=404, detail="该工作区尚无对账记录")
        run_id = run["run_id"]
        all_records = store.get_records(workspace_id)
        by_id = {r.record_id: r.to_dict() for r in all_records}

        matches = []
        for m in store.list_matches(run_id):
            md = m.to_dict()
            md["orders"] = [by_id[oid] for oid in m.order_ids if oid in by_id]
            md["settlements"] = [by_id[sid] for sid in m.settlement_ids if sid in by_id]
            matches.append(md)

        proposals_by_exc: dict[str, list[dict[str, Any]]] = {}
        for p in store.list_proposals(run_id):
            proposals_by_exc.setdefault(p.exception_id, []).append(p.to_dict())

        exceptions = []
        for e in store.list_exceptions(run_id):
            ed = e.to_dict()
            ed["primary_records"] = [by_id[rid] for rid in e.primary_record_ids if rid in by_id]
            ed["candidate_records"] = [by_id[rid] for rid in e.candidate_record_ids if rid in by_id]
            ed["proposals"] = proposals_by_exc.get(e.exception_id, [])
            exceptions.append(ed)

        journal = generate_clearing_journal(store, run_id)
        audit_status = store.verify_audit(workspace_id)
        audit_logs = store.list_audit_logs(workspace_id, limit=50)

        return {
            "run": run,
            "matches": matches,
            "exceptions": exceptions,
            "journal": journal,
            "audit_verification": audit_status,
            "audit_logs": audit_logs,
        }

    @app.post("/api/exceptions/{exception_id}/proposals")
    def submit_proposal(exception_id: str, req: ProposalSubmitRequest) -> dict[str, Any]:
        exc = store.get_exception(exception_id)
        if not exc:
            raise HTTPException(status_code=404, detail="异常不存在")
        pid = f"prp_{hashlib.sha1(f'{exception_id}|api|{req.author_name}'.encode()).hexdigest()[:10]}"
        prop = ResolutionProposal(
            proposal_id=pid,
            exception_id=exc.exception_id,
            run_id=exc.run_id,
            author_kind="mcp_agent",
            author_name=req.author_name,
            root_cause=req.root_cause,
            recommended_action=req.recommended_action,
            evidence_record_ids=req.evidence_record_ids,
            proposed_adjustment_minor=req.proposed_adjustment_minor,
            currency=exc.currency,
            rationale=req.rationale,
            confidence=req.confidence,
        )
        try:
            saved = store.save_proposal(prop)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        return {"proposal": saved.to_dict()}

    @app.post("/api/proposals/{proposal_id}/review")
    def review_proposal_endpoint(proposal_id: str, req: ProposalReviewRequest) -> dict[str, Any]:
        try:
            updated = store.review_proposal(
                proposal_id=proposal_id,
                decision=req.decision,
                reviewer=req.reviewer,
                note=req.note,
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
        journal = generate_clearing_journal(store, updated.run_id)
        return {"proposal": updated.to_dict(), "journal": journal}

    @app.get("/api/runs/{run_id}/journal.csv", response_class=PlainTextResponse)
    def download_journal_csv(run_id: str) -> PlainTextResponse:
        try:
            journal = generate_clearing_journal(store, run_id)
        except ValueError as err:
            raise HTTPException(status_code=404, detail=str(err)) from err
        csv_body = export_journal_csv(journal)
        return PlainTextResponse(
            content=csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="clearing_journal_{run_id}.csv"'},
        )

    @app.get("/api/eval/benchmark")
    def run_eval_benchmark() -> dict[str, Any]:
        return evaluate_all_benchmarks()

    if actual_web_dir.exists():
        app.mount("/static", StaticFiles(directory=str(actual_web_dir)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(actual_web_dir / "index.html")

    return app
