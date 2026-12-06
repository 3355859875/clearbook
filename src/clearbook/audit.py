"""只追加、带 SHA-256 前后哈希链的防篡改审计日志."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any

GENESIS_HASH = "0" * 64


def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_entry_hash(
    prev_hash: str,
    created_at: str,
    actor: str,
    action: str,
    target_type: str,
    target_id: str,
    payload_json: str,
) -> str:
    raw = "|".join([prev_hash, created_at, actor, action, target_type, target_id, payload_json])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def append_audit_log(
    conn: sqlite3.Connection,
    *,
    workspace_id: str,
    actor: str,
    action: str,
    target_type: str,
    target_id: str,
    payload: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """在当前连接事务中追加一条哈希链审计记录."""
    ts = created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = conn.execute(
        "SELECT entry_hash FROM audit_logs WHERE workspace_id = ? ORDER BY seq DESC LIMIT 1",
        (workspace_id,),
    ).fetchone()
    prev_hash = row["entry_hash"] if row else GENESIS_HASH
    payload_json = _canonical_json(payload or {})
    entry_hash = compute_entry_hash(
        prev_hash=prev_hash,
        created_at=ts,
        actor=actor,
        action=action,
        target_type=target_type,
        target_id=target_id,
        payload_json=payload_json,
    )
    cur = conn.execute(
        """
        INSERT INTO audit_logs (
            workspace_id, created_at, actor, action, target_type, target_id,
            payload_json, prev_hash, entry_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            workspace_id,
            ts,
            actor,
            action,
            target_type,
            target_id,
            payload_json,
            prev_hash,
            entry_hash,
        ),
    )
    return {
        "seq": cur.lastrowid,
        "workspace_id": workspace_id,
        "created_at": ts,
        "actor": actor,
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "payload": payload or {},
        "prev_hash": prev_hash,
        "entry_hash": entry_hash,
    }


def verify_audit_chain(conn: sqlite3.Connection, workspace_id: str = "default") -> dict[str, Any]:
    """逐条校验某个工作区的完整审计哈希链，发现篡改或断链立即定位."""
    rows = conn.execute(
        """
        SELECT seq, created_at, actor, action, target_type, target_id,
               payload_json, prev_hash, entry_hash
        FROM audit_logs
        WHERE workspace_id = ?
        ORDER BY seq ASC
        """,
        (workspace_id,),
    ).fetchall()
    expected_prev = GENESIS_HASH
    for idx, row in enumerate(rows):
        if row["prev_hash"] != expected_prev:
            return {
                "valid": False,
                "checked_count": idx,
                "broken_seq": row["seq"],
                "reason": f"prev_hash 断链: 期望 {expected_prev[:12]}…, 实际 {row['prev_hash'][:12]}…",
            }
        recomputed = compute_entry_hash(
            prev_hash=row["prev_hash"],
            created_at=row["created_at"],
            actor=row["actor"],
            action=row["action"],
            target_type=row["target_type"],
            target_id=row["target_id"],
            payload_json=row["payload_json"],
        )
        if recomputed != row["entry_hash"]:
            return {
                "valid": False,
                "checked_count": idx,
                "broken_seq": row["seq"],
                "reason": "entry_hash 校验失败：日志内容被事后修改",
            }
        expected_prev = row["entry_hash"]
    return {
        "valid": True,
        "checked_count": len(rows),
        "head_hash": expected_prev,
        "broken_seq": None,
        "reason": "哈希链完整有效",
    }
