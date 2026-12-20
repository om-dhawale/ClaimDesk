"""Google Cloud Firestore + Cloud Storage (GCS) backend for ClaimDesk."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import PurePosixPath

from google.api_core.exceptions import AlreadyExists, NotFound
from google.cloud import firestore, storage as gcs
from google.cloud.firestore_v1.base_query import FieldFilter

from app.models import AdjusterDecision, ClaimRecord, ClaimSummary, PolicyRecord
from app.storage.local import count_claim_docs


class GCPStorageBackend:
    """Stateless Cloud Run storage backed by Firestore (records) and GCS (blobs)."""

    def __init__(
        self,
        *,
        bucket_name: str,
        project_id: str | None = None,
        firestore_database: str = "(default)",
    ) -> None:
        if not bucket_name.strip():
            raise ValueError("GCS_BUCKET_NAME must be set when STORAGE_BACKEND=gcp.")
        proj = (project_id or "").strip() or None
        db_name = (firestore_database or "(default)").strip() or "(default)"

        self.bucket_name = bucket_name.strip()
        self._db = firestore.Client(project=proj, database=db_name)
        self._gcs = gcs.Client(project=proj)
        self._bucket = self._gcs.bucket(self.bucket_name)

        self._customers = self._db.collection("customers")
        self._policies = self._db.collection("policies")
        self._claims = self._db.collection("claims")

    @staticmethod
    def _normalize_blob_key(storage_key: str) -> str:
        raw = storage_key.replace("\\", "/").lstrip("/")
        parts = PurePosixPath(raw).parts
        if not parts or any(p in ("..", ".", "") for p in parts):
            raise ValueError("Invalid storage path.")
        return "blobs/" + "/".join(parts)

    # --- Blobs (GCS) ---

    def save_blob(self, storage_key: str, data: bytes) -> None:
        blob = self._bucket.blob(self._normalize_blob_key(storage_key))
        blob.upload_from_string(data)

    def read_blob(self, storage_key: str) -> bytes:
        blob = self._bucket.blob(self._normalize_blob_key(storage_key))
        try:
            return blob.download_as_bytes()
        except NotFound as exc:
            raise FileNotFoundError(storage_key) from exc

    def delete_blob(self, storage_key: str) -> None:
        blob = self._bucket.blob(self._normalize_blob_key(storage_key))
        try:
            blob.delete()
        except NotFound:
            pass

    # --- Customers (Firestore) ---

    def create_customer(self, *, username: str, password_hash: str, full_name: str) -> dict:
        now_iso = datetime.now(timezone.utc).isoformat()
        u = username.strip().lower()
        name = full_name.strip()
        doc = {
            "username": u,
            "password_hash": password_hash,
            "full_name": name,
            "created_at": now_iso,
        }
        try:
            self._customers.document(u).create(doc)
        except AlreadyExists as exc:
            raise ValueError(f"Customer '{u}' already exists.") from exc
        return doc

    def get_customer(self, username: str) -> dict | None:
        u = username.strip().lower()
        snap = self._customers.document(u).get()
        if not snap.exists:
            return None
        return snap.to_dict()

    # --- Policies (Firestore) ---

    def save_policy(self, policy: PolicyRecord) -> None:
        self._policies.document(policy.policy_id).set(
            {
                "policy_id": policy.policy_id,
                "owner_username": policy.owner_username.lower(),
                "created_at": policy.created_at.isoformat(),
                "payload": policy.model_dump_json(),
            }
        )

    def get_policy(self, policy_id: str) -> PolicyRecord | None:
        snap = self._policies.document(policy_id).get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        return PolicyRecord.model_validate_json(data["payload"])

    def list_policies_for_customer(self, username: str) -> list[PolicyRecord]:
        u = username.strip().lower()
        snaps = self._policies.where(filter=FieldFilter("owner_username", "==", u)).stream()
        policies = [
            PolicyRecord.model_validate_json((s.to_dict() or {})["payload"]) for s in snaps
        ]
        policies.sort(key=lambda p: p.created_at, reverse=True)
        return policies

    def delete_policy(self, policy_id: str, owner_username: str) -> PolicyRecord | None:
        u = owner_username.strip().lower()
        existing = self.get_policy(policy_id)
        if existing is None or existing.owner_username.lower() != u:
            return None
        self._policies.document(policy_id).delete()
        self.delete_blob(existing.storage_key)
        return existing

    # --- Claims (Firestore) ---

    def save_claim(self, claim: ClaimRecord) -> None:
        self._claims.document(claim.claim_id).set(
            {
                "claim_id": claim.claim_id,
                "submitted_by": claim.submitted_by.lower(),
                "created_at": claim.created_at.isoformat(),
                "updated_at": claim.updated_at.isoformat(),
                "payload": claim.model_dump_json(),
            }
        )

    def get_claim(self, claim_id: str) -> ClaimRecord | None:
        snap = self._claims.document(claim_id).get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        return ClaimRecord.model_validate_json(data["payload"])

    def list_claims(self, limit: int = 100) -> list[ClaimSummary]:
        snaps = (
            self._claims.order_by("created_at", direction=firestore.Query.DESCENDING)
            .limit(limit)
            .stream()
        )
        summaries: list[ClaimSummary] = []
        for snap in snaps:
            data = snap.to_dict() or {}
            claim = ClaimRecord.model_validate_json(data["payload"])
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
        snaps = self._claims.where(filter=FieldFilter("submitted_by", "==", u)).stream()
        claims = [ClaimRecord.model_validate_json((s.to_dict() or {})["payload"]) for s in snaps]
        claims.sort(key=lambda c: c.created_at, reverse=True)
        return claims[:limit]

    def update_decision(self, claim_id: str, decision: AdjusterDecision) -> ClaimRecord | None:
        claim = self.get_claim(claim_id)
        if claim is None:
            return None
        claim.adjuster_decision = decision
        claim.updated_at = datetime.now(timezone.utc)
        self.save_claim(claim)
        return claim
