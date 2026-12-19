"""Local SQLite + filesystem blob storage backend for ClaimDesk."""

from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from app.models import AdjusterDecision, ClaimRecord, ClaimSummary, PolicyRecord


def safe_filename(filename: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(filename).name)
    return cleaned or "document.bin"


def count_claim_docs(claim: ClaimRecord) -> dict[str, int]:
    counts: dict[str, int] = {"prescription": 0, "bill": 0, "other": 0}
    for meta in claim.documents.values():
        if meta.category in counts:
            counts[meta.category] += 1
    return counts


class LocalStorageBackend:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.blobs_dir = base_dir / "blobs"
        self.db_path = base_dir / "claims.db"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS customers (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS policies (
                    policy_id TEXT PRIMARY KEY,
                    owner_username TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS claims (
                    claim_id TEXT PRIMARY KEY,
                    submitted_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def _resolve_blob_path(self, storage_key: str) -> Path:
        root = self.blobs_dir.resolve()
        target = (root / storage_key).resolve()
        if root not in target.parents:
            raise ValueError("Invalid storage path.")
        return target

    def save_blob(self, storage_key: str, data: bytes) -> None:
        target = self._resolve_blob_path(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def read_blob(self, storage_key: str) -> bytes:
        target = self._resolve_blob_path(storage_key)
        if not target.exists():
            raise FileNotFoundError(storage_key)
        return target.read_bytes()

    def delete_blob(self, storage_key: str) -> None:
        target = self._resolve_blob_path(storage_key)
        if target.exists():
            target.unlink()

    # --- Customers ---

    def create_customer(self, *, username: str, password_hash: str, full_name: str) -> dict:
        now_iso = datetime.now(timezone.utc).isoformat()
        u = username.strip().lower()
        name = full_name.strip()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO customers (username, password_hash, full_name, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (u, password_hash, name, now_iso),
            )
            conn.commit()
        return {
            "username": u,
            "password_hash": password_hash,
            "full_name": name,
            "created_at": now_iso,
        }

    def get_customer(self, username: str) -> dict | None:
        u = username.strip().lower()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM customers WHERE username = ?",
                (u,),
            ).fetchone()
        return dict(row) if row is not None else None

    # --- Policies ---

    def save_policy(self, policy: PolicyRecord) -> None:
        payload = policy.model_dump_json()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO policies (policy_id, owner_username, created_at, payload)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(policy_id) DO UPDATE SET payload = excluded.payload
                """,
                (
                    policy.policy_id,
                    policy.owner_username.lower(),
                    policy.created_at.isoformat(),
                    payload,
                ),
            )
            conn.commit()

    def get_policy(self, policy_id: str) -> PolicyRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM policies WHERE policy_id = ?",
                (policy_id,),
            ).fetchone()
        if row is None:
            return None
        return PolicyRecord.model_validate_json(row["payload"])

    def list_policies_for_customer(self, username: str) -> list[PolicyRecord]:
        u = username.strip().lower()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM policies WHERE owner_username = ? ORDER BY created_at DESC",
                (u,),
            ).fetchall()
        return [PolicyRecord.model_validate_json(row["payload"]) for row in rows]

    def delete_policy(self, policy_id: str, owner_username: str) -> PolicyRecord | None:
        u = owner_username.strip().lower()
        existing = self.get_policy(policy_id)
        if existing is None or existing.owner_username.lower() != u:
            return None
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM policies WHERE policy_id = ? AND owner_username = ?",
                (policy_id, u),
            )
            conn.commit()
        self.delete_blob(existing.storage_key)
        return existing

    # --- Claims ---

    def save_claim(self, claim: ClaimRecord) -> None:
        payload = claim.model_dump_json()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO claims (claim_id, submitted_by, created_at, updated_at, payload)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(claim_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    payload = excluded.payload
                """,
                (
                    claim.claim_id,
                    claim.submitted_by.lower(),
                    claim.created_at.isoformat(),
                    claim.updated_at.isoformat(),
                    payload,
                ),
            )
            conn.commit()

    def get_claim(self, claim_id: str) -> ClaimRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM claims WHERE claim_id = ?",
                (claim_id,),
            ).fetchone()
        if row is None:
            return None
        return ClaimRecord.model_validate_json(row["payload"])

    def list_claims(self, limit: int = 100) -> list[ClaimSummary]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM claims ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        summaries: list[ClaimSummary] = []
        for row in rows:
            claim = ClaimRecord.model_validate_json(row["payload"])
            effective_payout = (
                claim.adjuster_decision.approved_payout
                if claim.adjuster_decision
                and claim.adjuster_decision.approved_payout is not None
                and claim.adjuster_decision.final_verdict in ("Approved", "Fast-Track Approve")
                else claim.payout.final_payout
            )
            summaries.append(
                ClaimSummary(
                    claim_id=claim.claim_id,
                    policy_id=claim.policy_id,
                    policy_number=claim.policy_number,
                    customer_name=claim.customer_name,
                    submitted_by=claim.submitted_by,
                    verdict=claim.verdict,
                    final_payout=effective_payout,
                    currency=claim.payout.currency,
                    adjuster_status=claim.adjuster_decision.action
                    if claim.adjuster_decision
                    else "pending",
                    final_verdict=claim.adjuster_decision.final_verdict
                    if claim.adjuster_decision
                    else None,
                    doc_counts=count_claim_docs(claim),
                    created_at=claim.created_at,
                )
            )
        return summaries

    def list_claims_for_customer(self, username: str, limit: int = 100) -> list[ClaimRecord]:
        u = username.strip().lower()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload FROM claims
                WHERE submitted_by = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (u, limit),
            ).fetchall()
        return [ClaimRecord.model_validate_json(row["payload"]) for row in rows]

    def update_decision(self, claim_id: str, decision: AdjusterDecision) -> ClaimRecord | None:
        claim = self.get_claim(claim_id)
        if claim is None:
            return None
        claim.adjuster_decision = decision
        claim.updated_at = datetime.now(timezone.utc)
        self.save_claim(claim)
        return claim
