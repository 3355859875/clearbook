"""SQLite 存储层：账单流水、对账批次、匹配组、挂账异常、处置提案与审计链."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .audit import append_audit_log, verify_audit_chain
from .models import (
    ClearingSummary,
    LedgerRecord,
    MatchGroup,
    ReconcileException,
    ResolutionProposal,
    RunConfig,
)

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'CNY',
    default_config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_records (
    record_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('order', 'settlement')),
    source_type TEXT NOT NULL,
    external_id TEXT NOT NULL,
    reference_id TEXT NOT NULL DEFAULT '',
    payout_batch_ref TEXT NOT NULL DEFAULT '',
    record_kind TEXT NOT NULL CHECK (record_kind IN ('charge', 'refund', 'payout')),
    status TEXT NOT NULL,
    currency TEXT NOT NULL,
    gross_minor INTEGER NOT NULL,
    fee_minor INTEGER NOT NULL,
    net_minor INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    counterparty TEXT NOT NULL DEFAULT '',
    memo TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_records_ws_side ON ledger_records(workspace_id, side);
CREATE INDEX IF NOT EXISTS idx_records_ext ON ledger_records(workspace_id, external_id);

CREATE TABLE IF NOT EXISTS reconcile_runs (
    run_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    config_json TEXT NOT NULL,
    summary_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS match_groups (
    match_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    confidence REAL NOT NULL,
    currency TEXT NOT NULL,
    order_ids_json TEXT NOT NULL,
    settlement_ids_json TEXT NOT NULL,
    order_gross_minor INTEGER NOT NULL,
    settlement_gross_minor INTEGER NOT NULL,
    settlement_fee_minor INTEGER NOT NULL,
    settlement_net_minor INTEGER NOT NULL,
    diff_minor INTEGER NOT NULL,
    explanation TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES reconcile_runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_matches_run ON match_groups(run_id);

CREATE TABLE IF NOT EXISTS reconcile_exceptions (
    exception_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    severity TEXT NOT NULL,
    category TEXT NOT NULL,
    currency TEXT NOT NULL,
    exposure_minor INTEGER NOT NULL,
    primary_record_ids_json TEXT NOT NULL,
    candidate_record_ids_json TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    FOREIGN KEY (run_id) REFERENCES reconcile_runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_exc_run_status ON reconcile_exceptions(run_id, status);

CREATE TABLE IF NOT EXISTS resolution_proposals (
    proposal_id TEXT PRIMARY KEY,
    exception_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    author_kind TEXT NOT NULL,
    author_name TEXT NOT NULL,
    root_cause TEXT NOT NULL,
    recommended_action TEXT NOT NULL,
    evidence_record_ids_json TEXT NOT NULL,
    proposed_adjustment_minor INTEGER NOT NULL,
    currency TEXT NOT NULL,
    rationale TEXT NOT NULL,
    confidence REAL NOT NULL,
    review_status TEXT NOT NULL DEFAULT 'pending',
    reviewed_by TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    reviewed_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (exception_id) REFERENCES reconcile_exceptions(exception_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_proposals_exc ON resolution_proposals(exception_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_ws_seq ON audit_logs(workspace_id, seq);
"""


class ClearbookStore:
    """线程/请求友好的轻量 SQLite 持久化封装."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._mem_conn: sqlite3.Connection | None = None
        if str(self.db_path) == ":memory:":
            self._mem_conn = self._open_raw()
            self._mem_conn.executescript(SCHEMA_SQL)
        else:
            with self.connect() as conn:
                conn.executescript(SCHEMA_SQL)

    def _open_raw(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def connect(self) -> sqlite3.Connection:
        if self._mem_conn is not None:
            return self._mem_conn
        return self._open_raw()

    def ensure_workspace(
        self,
        workspace_id: str,
        name: str | None = None,
        description: str = "",
        currency: str = "CNY",
        default_config: RunConfig | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cfg_json = json.dumps(asdict(default_config or RunConfig(currency=currency)), ensure_ascii=False)
        conn = self.connect()
        try:
            with conn:
                existing = conn.execute(
                    "SELECT * FROM workspaces WHERE workspace_id = ?",
                    (workspace_id,),
                ).fetchone()
                if existing:
                    if name or description or default_config is not None:
                        conn.execute(
                            """
                            UPDATE workspaces
                            SET name = COALESCE(?, name),
                                description = CASE WHEN ? != '' THEN ? ELSE description END,
                                currency = ?,
                                default_config_json = ?
                            WHERE workspace_id = ?
                            """,
                            (name, description, description, currency, cfg_json, workspace_id),
                        )
                else:
                    conn.execute(
                        """
                        INSERT INTO workspaces (workspace_id, name, description, currency, default_config_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (workspace_id, name or workspace_id, description, currency, cfg_json, now),
                    )
                    append_audit_log(
                        conn,
                        workspace_id=workspace_id,
                        actor="system",
                        action="workspace.create",
                        target_type="workspace",
                        target_id=workspace_id,
                        payload={"name": name or workspace_id, "currency": currency},
                    )
                row = conn.execute(
                    "SELECT * FROM workspaces WHERE workspace_id = ?",
                    (workspace_id,),
                ).fetchone()
                return dict(row)
        finally:
            if self._mem_conn is None:
                conn.close()

    def list_workspaces(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute("SELECT * FROM workspaces ORDER BY created_at ASC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["default_config"] = json.loads(d["default_config_json"])
                latest = conn.execute(
                    "SELECT run_id, created_at, summary_json FROM reconcile_runs WHERE workspace_id = ? ORDER BY created_at DESC LIMIT 1",
                    (r["workspace_id"],),
                ).fetchone()
                d["latest_run"] = (
                    {
                        "run_id": latest["run_id"],
                        "created_at": latest["created_at"],
                        "summary": json.loads(latest["summary_json"]),
                    }
                    if latest
                    else None
                )
                out.append(d)
            return out
        finally:
            if self._mem_conn is None:
                conn.close()

    def clear_workspace_records(self, workspace_id: str, actor: str = "system") -> None:
        conn = self.connect()
        try:
            with conn:
                conn.execute("DELETE FROM ledger_records WHERE workspace_id = ?", (workspace_id,))
                append_audit_log(
                    conn,
                    workspace_id=workspace_id,
                    actor=actor,
                    action="records.clear",
                    target_type="workspace",
                    target_id=workspace_id,
                )
        finally:
            if self._mem_conn is None:
                conn.close()

    def upsert_records(
        self,
        records: list[LedgerRecord],
        actor: str = "importer",
        source_label: str = "",
    ) -> int:
        if not records:
            return 0
        ws_id = records[0].workspace_id
        conn = self.connect()
        try:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO ledger_records (
                        record_id, workspace_id, side, source_type, external_id, reference_id,
                        payout_batch_ref, record_kind, status, currency,
                        gross_minor, fee_minor, net_minor, occurred_at, counterparty, memo, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(record_id) DO UPDATE SET
                        status = excluded.status,
                        gross_minor = excluded.gross_minor,
                        fee_minor = excluded.fee_minor,
                        net_minor = excluded.net_minor,
                        reference_id = excluded.reference_id,
                        payout_batch_ref = excluded.payout_batch_ref,
                        memo = excluded.memo,
                        raw_json = excluded.raw_json
                    """,
                    [
                        (
                            r.record_id,
                            r.workspace_id,
                            r.side,
                            r.source_type,
                            r.external_id,
                            r.reference_id,
                            r.payout_batch_ref,
                            r.record_kind,
                            r.status,
                            r.currency,
                            r.gross_minor,
                            r.fee_minor,
                            r.net_minor,
                            r.occurred_at,
                            r.counterparty,
                            r.memo,
                            r.raw_json,
                        )
                        for r in records
                    ],
                )
                append_audit_log(
                    conn,
                    workspace_id=ws_id,
                    actor=actor,
                    action="records.import",
                    target_type="batch",
                    target_id=source_label or records[0].source_type,
                    payload={
                        "count": len(records),
                        "side": records[0].side,
                        "source_type": records[0].source_type,
                    },
                )
            return len(records)
        finally:
            if self._mem_conn is None:
                conn.close()

    def get_records(
        self,
        workspace_id: str,
        side: str | None = None,
        record_ids: list[str] | None = None,
    ) -> list[LedgerRecord]:
        conn = self.connect()
        try:
            if record_ids is not None:
                if not record_ids:
                    return []
                placeholders = ",".join("?" for _ in record_ids)
                rows = conn.execute(
                    f"SELECT * FROM ledger_records WHERE workspace_id = ? AND record_id IN ({placeholders}) ORDER BY occurred_at ASC, record_id ASC",
                    [workspace_id, *record_ids],
                ).fetchall()
            elif side:
                rows = conn.execute(
                    "SELECT * FROM ledger_records WHERE workspace_id = ? AND side = ? ORDER BY occurred_at ASC, record_id ASC",
                    (workspace_id, side),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ledger_records WHERE workspace_id = ? ORDER BY occurred_at ASC, record_id ASC",
                    (workspace_id,),
                ).fetchall()
            return [LedgerRecord(**dict(r)) for r in rows]
        finally:
            if self._mem_conn is None:
                conn.close()

    def search_records(self, workspace_id: str, query: str, limit: int = 30) -> list[LedgerRecord]:
        q = f"%{query.strip()}%"
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM ledger_records
                WHERE workspace_id = ?
                  AND (
                      record_id LIKE ? OR external_id LIKE ? OR reference_id LIKE ?
                      OR counterparty LIKE ? OR memo LIKE ? OR payout_batch_ref LIKE ?
                  )
                ORDER BY occurred_at DESC
                LIMIT ?
                """,
                (workspace_id, q, q, q, q, q, q, limit),
            ).fetchall()
            return [LedgerRecord(**dict(r)) for r in rows]
        finally:
            if self._mem_conn is None:
                conn.close()

    def save_run(
        self,
        *,
        run_id: str,
        workspace_id: str,
        config: RunConfig,
        summary: ClearingSummary,
        matches: list[MatchGroup],
        exceptions: list[ReconcileException],
        actor: str = "engine",
    ) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = self.connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO reconcile_runs (run_id, workspace_id, created_at, config_json, summary_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        workspace_id,
                        now,
                        json.dumps(asdict(config), ensure_ascii=False),
                        json.dumps(summary.to_dict(), ensure_ascii=False),
                    ),
                )
                conn.executemany(
                    """
                    INSERT INTO match_groups (
                        match_id, run_id, stage, confidence, currency,
                        order_ids_json, settlement_ids_json,
                        order_gross_minor, settlement_gross_minor,
                        settlement_fee_minor, settlement_net_minor, diff_minor, explanation
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            m.match_id,
                            m.run_id,
                            m.stage,
                            m.confidence,
                            m.currency,
                            json.dumps(m.order_ids),
                            json.dumps(m.settlement_ids),
                            m.order_gross_minor,
                            m.settlement_gross_minor,
                            m.settlement_fee_minor,
                            m.settlement_net_minor,
                            m.diff_minor,
                            m.explanation,
                        )
                        for m in matches
                    ],
                )
                conn.executemany(
                    """
                    INSERT INTO reconcile_exceptions (
                        exception_id, run_id, severity, category, currency,
                        exposure_minor, primary_record_ids_json, candidate_record_ids_json,
                        title, detail, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            e.exception_id,
                            e.run_id,
                            e.severity,
                            e.category,
                            e.currency,
                            e.exposure_minor,
                            json.dumps(e.primary_record_ids),
                            json.dumps(e.candidate_record_ids),
                            e.title,
                            e.detail,
                            e.status,
                        )
                        for e in exceptions
                    ],
                )
                append_audit_log(
                    conn,
                    workspace_id=workspace_id,
                    actor=actor,
                    action="reconcile.run",
                    target_type="run",
                    target_id=run_id,
                    payload={
                        "matched_groups": len(matches),
                        "exceptions": len(exceptions),
                        "unexplained_gap_minor": summary.unexplained_gap_minor,
                    },
                )
        finally:
            if self._mem_conn is None:
                conn.close()

    def get_latest_run(self, workspace_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM reconcile_runs WHERE workspace_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (workspace_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "run_id": row["run_id"],
                "workspace_id": row["workspace_id"],
                "created_at": row["created_at"],
                "config": json.loads(row["config_json"]),
                "summary": json.loads(row["summary_json"]),
            }
        finally:
            if self._mem_conn is None:
                conn.close()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM reconcile_runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            return {
                "run_id": row["run_id"],
                "workspace_id": row["workspace_id"],
                "created_at": row["created_at"],
                "config": json.loads(row["config_json"]),
                "summary": json.loads(row["summary_json"]),
            }
        finally:
            if self._mem_conn is None:
                conn.close()

    def list_runs(self, workspace_id: str) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM reconcile_runs WHERE workspace_id = ? ORDER BY created_at DESC, rowid DESC",
                (workspace_id,),
            ).fetchall()
            return [
                {
                    "run_id": r["run_id"],
                    "workspace_id": r["workspace_id"],
                    "created_at": r["created_at"],
                    "config": json.loads(r["config_json"]),
                    "summary": json.loads(r["summary_json"]),
                }
                for r in rows
            ]
        finally:
            if self._mem_conn is None:
                conn.close()

    def list_matches(self, run_id: str, stage: str | None = None) -> list[MatchGroup]:
        conn = self.connect()
        try:
            if stage:
                rows = conn.execute(
                    "SELECT * FROM match_groups WHERE run_id = ? AND stage = ? ORDER BY match_id ASC",
                    (run_id, stage),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM match_groups WHERE run_id = ? ORDER BY match_id ASC",
                    (run_id,),
                ).fetchall()
            return [
                MatchGroup(
                    match_id=r["match_id"],
                    run_id=r["run_id"],
                    stage=r["stage"],
                    confidence=r["confidence"],
                    currency=r["currency"],
                    order_ids=json.loads(r["order_ids_json"]),
                    settlement_ids=json.loads(r["settlement_ids_json"]),
                    order_gross_minor=r["order_gross_minor"],
                    settlement_gross_minor=r["settlement_gross_minor"],
                    settlement_fee_minor=r["settlement_fee_minor"],
                    settlement_net_minor=r["settlement_net_minor"],
                    diff_minor=r["diff_minor"],
                    explanation=r["explanation"],
                )
                for r in rows
            ]
        finally:
            if self._mem_conn is None:
                conn.close()

    def list_exceptions(
        self,
        run_id: str,
        status: str | None = None,
        category: str | None = None,
    ) -> list[ReconcileException]:
        conn = self.connect()
        try:
            sql = "SELECT * FROM reconcile_exceptions WHERE run_id = ?"
            params: list[Any] = [run_id]
            if status:
                sql += " AND status = ?"
                params.append(status)
            if category:
                sql += " AND category = ?"
                params.append(category)
            sql += """
                ORDER BY CASE severity
                    WHEN 'critical' THEN 1
                    WHEN 'high' THEN 2
                    WHEN 'medium' THEN 3
                    ELSE 4
                END ASC, ABS(exposure_minor) DESC, exception_id ASC
            """
            rows = conn.execute(sql, params).fetchall()
            return [
                ReconcileException(
                    exception_id=r["exception_id"],
                    run_id=r["run_id"],
                    severity=r["severity"],
                    category=r["category"],
                    currency=r["currency"],
                    exposure_minor=r["exposure_minor"],
                    primary_record_ids=json.loads(r["primary_record_ids_json"]),
                    candidate_record_ids=json.loads(r["candidate_record_ids_json"]),
                    title=r["title"],
                    detail=r["detail"],
                    status=r["status"],
                )
                for r in rows
            ]
        finally:
            if self._mem_conn is None:
                conn.close()

    def get_exception(self, exception_id: str) -> ReconcileException | None:
        conn = self.connect()
        try:
            r = conn.execute(
                "SELECT * FROM reconcile_exceptions WHERE exception_id = ?",
                (exception_id,),
            ).fetchone()
            if not r:
                return None
            return ReconcileException(
                exception_id=r["exception_id"],
                run_id=r["run_id"],
                severity=r["severity"],
                category=r["category"],
                currency=r["currency"],
                exposure_minor=r["exposure_minor"],
                primary_record_ids=json.loads(r["primary_record_ids_json"]),
                candidate_record_ids=json.loads(r["candidate_record_ids_json"]),
                title=r["title"],
                detail=r["detail"],
                status=r["status"],
            )
        finally:
            if self._mem_conn is None:
                conn.close()

    def save_proposal(self, proposal: ResolutionProposal) -> ResolutionProposal:
        """保存 Agent 或诊断器提交的处置提案（只允许进入 pending 审批态，绝不直接改账）."""
        now = proposal.created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        proposal.created_at = now
        proposal.review_status = "pending"
        conn = self.connect()
        try:
            with conn:
                run_row = conn.execute(
                    "SELECT workspace_id FROM reconcile_runs WHERE run_id = ?",
                    (proposal.run_id,),
                ).fetchone()
                if not run_row:
                    raise ValueError(f"对账批次不存在: {proposal.run_id}")
                ws_id = run_row["workspace_id"]

                # 校验引用的证据记录真实存在于同一工作区，阻止 Agent 编造证据 ID
                if proposal.evidence_record_ids:
                    placeholders = ",".join("?" for _ in proposal.evidence_record_ids)
                    found = conn.execute(
                        f"SELECT record_id FROM ledger_records WHERE workspace_id = ? AND record_id IN ({placeholders})",
                        [ws_id, *proposal.evidence_record_ids],
                    ).fetchall()
                    found_ids = {r["record_id"] for r in found}
                    missing = [rid for rid in proposal.evidence_record_ids if rid not in found_ids]
                    if missing:
                        raise ValueError(f"提案引用了不存在的凭证证据 ID: {missing}")

                # 已人工审批（approved / rejected）的提案冻结，禁止同 ID 重新提交覆盖其金额与理由
                existing = conn.execute(
                    "SELECT review_status FROM resolution_proposals WHERE proposal_id = ?",
                    (proposal.proposal_id,),
                ).fetchone()
                if existing and existing["review_status"] != "pending":
                    raise ValueError(
                        f"提案 {proposal.proposal_id} 已被人工审批为 {existing['review_status']}，不可再修改"
                    )

                conn.execute(
                    """
                    INSERT INTO resolution_proposals (
                        proposal_id, exception_id, run_id, author_kind, author_name,
                        root_cause, recommended_action, evidence_record_ids_json,
                        proposed_adjustment_minor, currency, rationale, confidence,
                        review_status, reviewed_by, review_note, created_at, reviewed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '', ?, '')
                    ON CONFLICT(proposal_id) DO UPDATE SET
                        root_cause = excluded.root_cause,
                        recommended_action = excluded.recommended_action,
                        evidence_record_ids_json = excluded.evidence_record_ids_json,
                        proposed_adjustment_minor = excluded.proposed_adjustment_minor,
                        rationale = excluded.rationale,
                        confidence = excluded.confidence
                    """,
                    (
                        proposal.proposal_id,
                        proposal.exception_id,
                        proposal.run_id,
                        proposal.author_kind,
                        proposal.author_name,
                        proposal.root_cause,
                        proposal.recommended_action,
                        json.dumps(proposal.evidence_record_ids),
                        proposal.proposed_adjustment_minor,
                        proposal.currency,
                        proposal.rationale,
                        proposal.confidence,
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE reconcile_exceptions SET status = CASE WHEN status = 'open' THEN 'proposed' ELSE status END WHERE exception_id = ?",
                    (proposal.exception_id,),
                )
                append_audit_log(
                    conn,
                    workspace_id=ws_id,
                    actor=f"{proposal.author_kind}:{proposal.author_name}",
                    action="proposal.submit",
                    target_type="exception",
                    target_id=proposal.exception_id,
                    payload={
                        "proposal_id": proposal.proposal_id,
                        "recommended_action": proposal.recommended_action,
                        "proposed_adjustment_minor": proposal.proposed_adjustment_minor,
                        "evidence_record_ids": proposal.evidence_record_ids,
                        "confidence": proposal.confidence,
                    },
                )
            return proposal
        finally:
            if self._mem_conn is None:
                conn.close()

    def list_proposals(self, run_id: str, exception_id: str | None = None) -> list[ResolutionProposal]:
        conn = self.connect()
        try:
            if exception_id:
                rows = conn.execute(
                    "SELECT * FROM resolution_proposals WHERE run_id = ? AND exception_id = ? ORDER BY created_at DESC",
                    (run_id, exception_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM resolution_proposals WHERE run_id = ? ORDER BY created_at DESC",
                    (run_id,),
                ).fetchall()
            return [
                ResolutionProposal(
                    proposal_id=r["proposal_id"],
                    exception_id=r["exception_id"],
                    run_id=r["run_id"],
                    author_kind=r["author_kind"],
                    author_name=r["author_name"],
                    root_cause=r["root_cause"],
                    recommended_action=r["recommended_action"],
                    evidence_record_ids=json.loads(r["evidence_record_ids_json"]),
                    proposed_adjustment_minor=r["proposed_adjustment_minor"],
                    currency=r["currency"],
                    rationale=r["rationale"],
                    confidence=r["confidence"],
                    review_status=r["review_status"],
                    reviewed_by=r["reviewed_by"],
                    review_note=r["review_note"],
                    created_at=r["created_at"],
                    reviewed_at=r["reviewed_at"],
                )
                for r in rows
            ]
        finally:
            if self._mem_conn is None:
                conn.close()

    def review_proposal(
        self,
        *,
        proposal_id: str,
        decision: str,  # "approved" | "rejected"
        reviewer: str,
        note: str = "",
    ) -> ResolutionProposal:
        """人工审批门禁：只有人工操作才能将 pending 提案改为 approved / rejected."""
        if decision not in {"approved", "rejected"}:
            raise ValueError("decision 必须是 approved 或 rejected")
        if not reviewer.strip():
            raise ValueError("必须记录人工审批人标识")
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = self.connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM resolution_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if not row:
                    raise ValueError(f"未找到提案: {proposal_id}")
                run_row = conn.execute(
                    "SELECT workspace_id FROM reconcile_runs WHERE run_id = ?",
                    (row["run_id"],),
                ).fetchone()
                ws_id = run_row["workspace_id"]
                conn.execute(
                    """
                    UPDATE resolution_proposals
                    SET review_status = ?, reviewed_by = ?, review_note = ?, reviewed_at = ?
                    WHERE proposal_id = ?
                    """,
                    (decision, reviewer.strip(), note.strip(), now, proposal_id),
                )
                new_exc_status = "approved" if decision == "approved" else "rejected"
                conn.execute(
                    "UPDATE reconcile_exceptions SET status = ? WHERE exception_id = ?",
                    (new_exc_status, row["exception_id"]),
                )
                append_audit_log(
                    conn,
                    workspace_id=ws_id,
                    actor=f"human:{reviewer.strip()}",
                    action=f"proposal.{decision}",
                    target_type="proposal",
                    target_id=proposal_id,
                    payload={
                        "exception_id": row["exception_id"],
                        "recommended_action": row["recommended_action"],
                        "proposed_adjustment_minor": row["proposed_adjustment_minor"],
                        "note": note.strip(),
                    },
                )
                updated = conn.execute(
                    "SELECT * FROM resolution_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                return ResolutionProposal(
                    proposal_id=updated["proposal_id"],
                    exception_id=updated["exception_id"],
                    run_id=updated["run_id"],
                    author_kind=updated["author_kind"],
                    author_name=updated["author_name"],
                    root_cause=updated["root_cause"],
                    recommended_action=updated["recommended_action"],
                    evidence_record_ids=json.loads(updated["evidence_record_ids_json"]),
                    proposed_adjustment_minor=updated["proposed_adjustment_minor"],
                    currency=updated["currency"],
                    rationale=updated["rationale"],
                    confidence=updated["confidence"],
                    review_status=updated["review_status"],
                    reviewed_by=updated["reviewed_by"],
                    review_note=updated["review_note"],
                    created_at=updated["created_at"],
                    reviewed_at=updated["reviewed_at"],
                )
        finally:
            if self._mem_conn is None:
                conn.close()

    def list_audit_logs(self, workspace_id: str, limit: int = 100) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM audit_logs WHERE workspace_id = ? ORDER BY seq DESC LIMIT ?",
                (workspace_id, limit),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                out.append(d)
            return out
        finally:
            if self._mem_conn is None:
                conn.close()

    def verify_audit(self, workspace_id: str) -> dict[str, Any]:
        conn = self.connect()
        try:
            return verify_audit_chain(conn, workspace_id)
        finally:
            if self._mem_conn is None:
                conn.close()
