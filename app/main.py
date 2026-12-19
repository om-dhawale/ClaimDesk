"""FastAPI backend for ClaimDesk — Outpatient Health Claim Triage."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.auth import (
    COOKIE_NAME,
    SESSION_TTL_SECONDS,
    authenticate_reviewer,
    create_session_token,
    hash_password,
    verify_password,
    verify_session_token,
)
from app.config import Settings, get_settings
from app.models import (
    AdjusterDecision,
    AdjusterDecisionRequest,
    BillExtraction,
    ClaimExtractionBundle,
    ClaimRecord,
    ClaimSummary,
    CustomerClaimSummary,
    CustomerDocumentInfo,
    DocumentMeta,
    LoginRequest,
    PolicyRecord,
    PolicySummary,
    PrescriptionExtraction,
    RegisterRequest,
    UserSession,
)
from app.rules.engine import evaluate_claim
from app.services.extractor import DocumentExtractor
from app.storage.base import StorageBackend
from app.storage.local import LocalStorageBackend, count_claim_docs, safe_filename

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("claimdesk")

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"

ALLOWED_MIME_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
}

ALLOWED_AUDIO_MIME_TYPES = {
    "audio/webm",
    "audio/ogg",
    "audio/mp4",
    "audio/mpeg",
    "audio/wav",
    "audio/x-wav",
}

app = FastAPI(title="ClaimDesk", version="0.1.0")

_storage_instance: StorageBackend | None = None
_extractor_instance: DocumentExtractor | None = None


def get_storage() -> StorageBackend:
    global _storage_instance
    if _storage_instance is None:
        _storage_instance = LocalStorageBackend(get_settings().local_data_dir)
    return _storage_instance


def get_extractor() -> DocumentExtractor:
    global _extractor_instance
    if _extractor_instance is None:
        _extractor_instance = DocumentExtractor(get_settings())
    return _extractor_instance


def get_current_user(request: Request, settings: Settings = Depends(get_settings)) -> UserSession:
    token = request.cookies.get(COOKIE_NAME)
    session = verify_session_token(token, settings.session_secret)
    if session is None:
        raise HTTPException(status_code=401, detail="Not authenticated. Please sign in.")
    return session


def require_customer(user: UserSession = Depends(get_current_user)) -> UserSession:
    if user.role != "customer":
        raise HTTPException(status_code=403, detail="Customer access is required for this action.")
    return user


def require_reviewer(user: UserSession = Depends(get_current_user)) -> UserSession:
    if user.role != "reviewer":
        raise HTTPException(
            status_code=403, detail="Claims Adjuster access is required for this action."
        )
    return user


def _set_session_cookie(response: Response, session: UserSession, settings: Settings) -> None:
    token = create_session_token(session, settings.session_secret)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
    )


def _normalize_mime(upload: UploadFile) -> str:
    content_type = (upload.content_type or "").lower().strip()
    if content_type == "image/jpg":
        return "image/jpeg"
    if content_type in ALLOWED_MIME_TYPES:
        return content_type
    suffix = Path(upload.filename or "").suffix.lower()
    mapping = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }
    return mapping.get(suffix, content_type or "application/octet-stream")


async def _read_and_validate(upload: UploadFile, settings: Settings) -> tuple[str, str, bytes]:
    mime = _normalize_mime(upload)
    name = safe_filename(upload.filename or "document.pdf")
    if mime not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type for '{name}': '{mime}'. Upload PDF, PNG, JPEG, or WebP.",
        )
    data = await upload.read()
    if not data:
        raise HTTPException(status_code=400, detail=f"Uploaded file '{name}' is empty.")
    if len(data) > settings.max_file_size_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"'{name}' exceeds the {settings.max_file_size_mb} MB per-file limit.",
        )
    return name, mime, data


def _to_policy_summary(record: PolicyRecord) -> PolicySummary:
    ex = record.extracted
    return PolicySummary(
        policy_id=record.policy_id,
        policy_number=ex.policy_number.value if ex.policy_number.status == "found" else None,
        insured_name=ex.insured_name.value if ex.insured_name.status == "found" else None,
        policy_start_date=(
            ex.policy_start_date.value if ex.policy_start_date.status == "found" else None
        ),
        policy_end_date=(
            ex.policy_end_date.value if ex.policy_end_date.status == "found" else None
        ),
        waiting_period_days=(
            ex.waiting_period_days.value if ex.waiting_period_days.status == "found" else None
        ),
        opd_covered=ex.opd_covered.value if ex.opd_covered.status == "found" else None,
        copay_percentage=(
            ex.copay_percentage.value if ex.copay_percentage.status == "found" else None
        ),
        opd_sublimit=ex.opd_sublimit.value if ex.opd_sublimit.status == "found" else None,
        currency=ex.currency.value if ex.currency.status == "found" else None,
        filename=record.filename,
        created_at=record.created_at,
    )


def _to_customer_claim_summary(claim: ClaimRecord) -> CustomerClaimSummary:
    doc_counts = count_claim_docs(claim)
    doc_list = [
        CustomerDocumentInfo(
            doc_key=meta.doc_key,
            category=meta.category,
            filename=meta.filename,
        )
        for meta in claim.documents.values()
    ]
    if claim.adjuster_decision is None:
        # Never expose internal AI triage verdict or flags before an adjuster decides.
        return CustomerClaimSummary(
            claim_id=claim.claim_id,
            policy_id=claim.policy_id,
            policy_number=claim.policy_number,
            status_label="Under Review",
            verdict=None,
            final_payout=None,
            currency=None,
            doc_counts=doc_counts,
            documents=doc_list,
            missing_or_flagged_items=[],
            adjuster_note=None,
            created_at=claim.created_at,
        )

    final_verdict = claim.adjuster_decision.final_verdict
    note = (claim.adjuster_decision.note or "").strip() or None
    flagged: list[str] = []
    if final_verdict == "Request More Info":
        has_rx = doc_counts.get("prescription", 0) > 0
        has_bill = doc_counts.get("bill", 0) > 0
        other_files = [m.filename for m in claim.documents.values() if m.category == "other"]

        if not has_rx and not has_bill:
            flagged.append(
                "No valid prescription or bill was detected. Please upload a doctor's prescription "
                "and an itemized pharmacy or clinic bill."
            )
        else:
            if not has_rx:
                flagged.append(
                    "Missing doctor's prescription — please upload a signed prescription."
                )
            if not has_bill:
                flagged.append(
                    "Missing pharmacy or clinic bill — please upload an itemized bill/invoice."
                )

        if other_files and (not has_rx or not has_bill):
            flagged.append(
                f"Unrecognized file(s) uploaded: {', '.join(other_files)}."
            )

        # Only surface individual field-level rule findings when both doc types exist
        # (or for rules unaffected by the missing document type).
        skip_rules: set[str] = set()
        if not has_bill:
            skip_rules.update(
                {
                    "policy_waiting_period",
                    "bill_math",
                    "date_alignment",
                    "medicine_match",
                    "mandatory_details",
                    "payout_math",
                }
            )
        if not has_rx:
            skip_rules.update({"date_alignment", "medicine_match", "mandatory_details"})

        for r in claim.rule_results:
            if r.outcome != "NEEDS_INFO" or r.rule_id in skip_rules:
                continue
            seen_local: set[str] = set()
            for raw in [r.summary, *r.details]:
                txt = raw.strip()
                norm = txt.rstrip(".").lower()
                if txt and norm not in seen_local:
                    seen_local.add(norm)
                    flagged.append(txt)
    effective_payout = (
        claim.adjuster_decision.approved_payout
        if claim.adjuster_decision.approved_payout is not None
        else claim.payout.final_payout
    )
    return CustomerClaimSummary(
        claim_id=claim.claim_id,
        policy_id=claim.policy_id,
        policy_number=claim.policy_number,
        status_label="Final Decision",
        verdict=final_verdict,
        final_payout=(
            effective_payout
            if final_verdict in ("Approved", "Fast-Track Approve")
            else None
        ),
        currency=claim.payout.currency,
        doc_counts=doc_counts,
        documents=doc_list,
        missing_or_flagged_items=flagged,
        adjuster_note=note,
        created_at=claim.created_at,
    )


def _detect_duplicate_invoices(
    *,
    claim_id: str,
    username: str,
    bills: list[BillExtraction],
    storage: StorageBackend,
) -> list[str]:
    current_invoices: dict[str, str] = {}
    for b in bills:
        if b.invoice_number.status == "found" and b.invoice_number.value:
            raw = b.invoice_number.value.strip()
            norm = raw.lower()
            if norm:
                current_invoices[norm] = raw
    if not current_invoices:
        return []

    alerts: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()
    prior_claims = storage.list_claims_for_customer(username, limit=200)
    for other in prior_claims:
        if other.claim_id == claim_id:
            continue
        for ob in other.extracted.bills:
            if ob.invoice_number.status == "found" and ob.invoice_number.value:
                norm = ob.invoice_number.value.strip().lower()
                if norm in current_invoices and (norm, other.claim_id) not in seen_pairs:
                    seen_pairs.add((norm, other.claim_id))
                    alerts.append(
                        f"Invoice '{current_invoices[norm]}' was previously submitted in "
                        f"claim {other.claim_id} ({other.created_at.strftime('%Y-%m-%d')})."
                    )
    return alerts


# --- Health ---


@app.get("/api/health")
def health(
    settings: Settings = Depends(get_settings),
    extractor: DocumentExtractor = Depends(get_extractor),
):
    return {
        "status": "ok",
        "gemini_configured": extractor.configured,
        "gemini_model": settings.gemini_model,
    }


# --- Auth ---


@app.post("/api/auth/register", response_model=UserSession, status_code=201)
def register(
    payload: RegisterRequest,
    response: Response,
    settings: Settings = Depends(get_settings),
    storage: StorageBackend = Depends(get_storage),
):
    username = payload.username.strip().lower()
    full_name = payload.full_name.strip()
    if not full_name:
        raise HTTPException(status_code=400, detail="Full name is required.")
    if len(username) < 2 or " " in username:
        raise HTTPException(
            status_code=400, detail="Username must be at least 2 characters with no spaces."
        )
    if username == settings.reviewer_username.lower():
        raise HTTPException(status_code=400, detail="That username is reserved.")
    if len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters.")
    if storage.get_customer(username) is not None:
        raise HTTPException(status_code=409, detail=f"Username '{username}' is already taken.")

    created = storage.create_customer(
        username=username,
        password_hash=hash_password(payload.password),
        full_name=full_name,
    )
    session = UserSession(
        username=created["username"],
        role="customer",
        display_name=created["full_name"],
    )
    _set_session_cookie(response, session, settings)
    logger.info("auth_register role=customer")
    return session


@app.post("/api/auth/login", response_model=UserSession)
def login(
    payload: LoginRequest,
    response: Response,
    settings: Settings = Depends(get_settings),
    storage: StorageBackend = Depends(get_storage),
):
    session: UserSession | None = None
    if payload.role in (None, "reviewer"):
        session = authenticate_reviewer(payload.username, payload.password, settings)
    if session is None and payload.role in (None, "customer"):
        customer = storage.get_customer(payload.username)
        if customer is not None and verify_password(payload.password, customer["password_hash"]):
            session = UserSession(
                username=customer["username"],
                role="customer",
                display_name=customer["full_name"],
            )
    if session is None:
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    _set_session_cookie(response, session, settings)
    logger.info("auth_login role=%s", session.role)
    return session


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(key=COOKIE_NAME)
    return {"status": "signed_out"}


@app.get("/api/auth/me", response_model=UserSession)
def me(user: UserSession = Depends(get_current_user)):
    return user


# --- Customer Policies ---


@app.get("/api/policies", response_model=list[PolicySummary])
def list_policies(
    user: UserSession = Depends(require_customer),
    storage: StorageBackend = Depends(get_storage),
):
    records = storage.list_policies_for_customer(user.username)
    return [_to_policy_summary(r) for r in records]


@app.post("/api/policies", response_model=PolicySummary, status_code=201)
async def upload_policy(
    file: UploadFile = File(...),
    user: UserSession = Depends(require_customer),
    settings: Settings = Depends(get_settings),
    storage: StorageBackend = Depends(get_storage),
    extractor: DocumentExtractor = Depends(get_extractor),
):
    filename, mime, data = await _read_and_validate(file, settings)
    policy_id = f"POL-{uuid.uuid4().hex[:8].upper()}"
    ext = Path(filename).suffix or ".pdf"
    storage_key = f"policies/{policy_id}{ext}"

    try:
        extracted = await extractor.extract_policy(policy_id=policy_id, data=data, mime_type=mime)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("policy_id=%s action=extract_policy_failed", policy_id)
        raise HTTPException(
            status_code=502, detail="Failed to extract policy document with Gemini."
        ) from exc

    storage.save_blob(storage_key, data)
    record = PolicyRecord(
        policy_id=policy_id,
        owner_username=user.username,
        filename=filename,
        content_type=mime,
        size_bytes=len(data),
        storage_key=storage_key,
        extracted=extracted,
    )
    storage.save_policy(record)
    return _to_policy_summary(record)


@app.get("/api/policies/{policy_id}/document")
def preview_policy_document(
    policy_id: str,
    user: UserSession = Depends(get_current_user),
    storage: StorageBackend = Depends(get_storage),
):
    record = storage.get_policy(policy_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Policy not found.")
    if user.role == "customer" and record.owner_username.lower() != user.username.lower():
        raise HTTPException(status_code=403, detail="You do not have access to this policy.")
    try:
        data = storage.read_blob(record.storage_key)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Stored policy file not found.") from exc
    return Response(
        content=data,
        media_type=record.content_type,
        headers={"Content-Disposition": f'inline; filename="{record.filename}"'},
    )


@app.delete("/api/policies/{policy_id}")
def delete_policy(
    policy_id: str,
    user: UserSession = Depends(require_customer),
    storage: StorageBackend = Depends(get_storage),
):
    deleted = storage.delete_policy(policy_id, user.username)
    if deleted is None:
        raise HTTPException(status_code=404, detail="Policy not found.")
    return {"status": "deleted", "policy_id": policy_id}


# --- Claims ---


@app.post("/api/claims", response_model=CustomerClaimSummary, status_code=201)
async def create_claim(
    policy_id: str = Form(...),
    files: list[UploadFile] = File(...),
    user: UserSession = Depends(require_customer),
    settings: Settings = Depends(get_settings),
    storage: StorageBackend = Depends(get_storage),
    extractor: DocumentExtractor = Depends(get_extractor),
):
    started = time.perf_counter()
    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one claim document.")

    policy_record = storage.get_policy(policy_id)
    if policy_record is None or policy_record.owner_username.lower() != user.username.lower():
        raise HTTPException(status_code=404, detail="Selected policy not found.")

    validated_files: list[tuple[str, str, bytes]] = []
    total_bytes = 0
    for upload in files:
        name, mime, data = await _read_and_validate(upload, settings)
        total_bytes += len(data)
        if total_bytes > settings.max_total_upload_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Combined upload exceeds the {settings.max_total_upload_mb} MB limit.",
            )
        validated_files.append((name, mime, data))

    claim_id = f"CLM-{uuid.uuid4().hex[:8].upper()}"

    try:
        segregated = await extractor.classify_and_extract_claim_files(
            claim_id=claim_id,
            files=validated_files,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("claim_id=%s action=segregate_extract_failed", claim_id)
        raise HTTPException(
            status_code=502, detail="Failed to classify and extract claim documents with Gemini."
        ) from exc

    # Copy the policy snapshot into claim storage so deleting a policy later never breaks old claims
    documents: dict[str, DocumentMeta] = {}
    try:
        policy_bytes = storage.read_blob(policy_record.storage_key)
        pol_ext = Path(policy_record.filename).suffix or ".pdf"
        pol_key = f"claims/{claim_id}/policy{pol_ext}"
        storage.save_blob(pol_key, policy_bytes)
        documents["policy"] = DocumentMeta(
            doc_key="policy",
            category="policy",
            filename=policy_record.filename,
            content_type=policy_record.content_type,
            size_bytes=len(policy_bytes),
            storage_key=pol_key,
        )
    except FileNotFoundError:
        pass

    prescriptions: list[PrescriptionExtraction] = []
    bills: list[BillExtraction] = []
    category_counts = {"prescription": 0, "bill": 0, "other": 0}

    for item in segregated:
        category_counts[item.category] += 1
        idx = category_counts[item.category]
        doc_key = f"{item.category}_{idx}"
        ext = Path(item.filename).suffix or ".bin"
        storage_key = f"claims/{claim_id}/{doc_key}{ext}"
        storage.save_blob(storage_key, item.data)
        documents[doc_key] = DocumentMeta(
            doc_key=doc_key,
            category=item.category,
            filename=item.filename,
            content_type=item.mime_type,
            size_bytes=len(item.data),
            storage_key=storage_key,
            classification_reason=item.reason,
        )
        if item.category == "prescription" and isinstance(item.extraction, PrescriptionExtraction):
            prescriptions.append(item.extraction)
        elif item.category == "bill" and isinstance(item.extraction, BillExtraction):
            bills.append(item.extraction)

    extracted_bundle = ClaimExtractionBundle(
        policy=policy_record.extracted,
        prescriptions=prescriptions,
        bills=bills,
    )

    rule_results, matches, payout, verdict = evaluate_claim(
        extracted_bundle.policy,
        prescriptions=extracted_bundle.prescriptions,
        bills=extracted_bundle.bills,
        rx_bill_max_days=settings.rx_bill_max_days,
        math_tolerance=settings.bill_math_tolerance,
    )
    duplicate_alerts = _detect_duplicate_invoices(
        claim_id=claim_id,
        username=user.username,
        bills=extracted_bundle.bills,
        storage=storage,
    )
    if duplicate_alerts:
        verdict = "Escalate to Adjuster"

    now = datetime.now(timezone.utc)
    policy_number = (
        policy_record.extracted.policy_number.value
        if policy_record.extracted.policy_number.status == "found"
        else None
    )
    record = ClaimRecord(
        claim_id=claim_id,
        policy_id=policy_record.policy_id,
        policy_number=policy_number,
        submitted_by=user.username,
        customer_name=user.display_name or user.username,
        documents=documents,
        extracted=extracted_bundle,
        medicine_matches=matches,
        rule_results=rule_results,
        payout=payout,
        duplicate_invoice_alerts=duplicate_alerts,
        verdict=verdict,
        created_at=now,
        updated_at=now,
    )
    storage.save_claim(record)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    outcomes = {r.rule_id: r.outcome for r in record.rule_results}
    logger.info(
        "claim_id=%s policy_id=%s verdict=%s rules=%s elapsed_ms=%d",
        claim_id,
        policy_record.policy_id,
        record.verdict,
        outcomes,
        elapsed_ms,
    )
    return _to_customer_claim_summary(record)


@app.get("/api/my-claims", response_model=list[CustomerClaimSummary])
def list_my_claims(
    user: UserSession = Depends(require_customer),
    storage: StorageBackend = Depends(get_storage),
):
    claims = storage.list_claims_for_customer(user.username)
    return [_to_customer_claim_summary(c) for c in claims]


@app.get("/api/claims", response_model=list[ClaimSummary])
def list_claims(
    _reviewer: UserSession = Depends(require_reviewer),
    storage: StorageBackend = Depends(get_storage),
):
    return storage.list_claims(limit=100)


@app.get("/api/claims/{claim_id}", response_model=ClaimRecord)
def get_claim(
    claim_id: str,
    _reviewer: UserSession = Depends(require_reviewer),
    storage: StorageBackend = Depends(get_storage),
):
    claim = storage.get_claim(claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found.")
    return claim


@app.get("/api/claims/{claim_id}/documents/{doc_key}")
def get_claim_document(
    claim_id: str,
    doc_key: str,
    user: UserSession = Depends(get_current_user),
    storage: StorageBackend = Depends(get_storage),
):
    claim = storage.get_claim(claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found.")
    if user.role == "customer" and claim.submitted_by.lower() != user.username.lower():
        raise HTTPException(status_code=403, detail="You do not have access to this claim.")
    meta = claim.documents.get(doc_key)
    if meta is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    try:
        data = storage.read_blob(meta.storage_key)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Stored file not found.") from exc
    return Response(
        content=data,
        media_type=meta.content_type,
        headers={"Content-Disposition": f'inline; filename="{meta.filename}"'},
    )


@app.post("/api/claims/{claim_id}/documents", response_model=CustomerClaimSummary)
async def add_claim_documents(
    claim_id: str,
    files: list[UploadFile] = File(...),
    user: UserSession = Depends(require_customer),
    settings: Settings = Depends(get_settings),
    storage: StorageBackend = Depends(get_storage),
    extractor: DocumentExtractor = Depends(get_extractor),
):
    started = time.perf_counter()
    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one document.")

    claim = storage.get_claim(claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found.")
    if claim.submitted_by.lower() != user.username.lower():
        raise HTTPException(status_code=403, detail="You do not have access to this claim.")
    if (
        claim.adjuster_decision is None
        or claim.adjuster_decision.final_verdict != "Request More Info"
    ):
        raise HTTPException(
            status_code=409,
            detail="Additional documents can only be uploaded when more info has been requested.",
        )

    existing_bytes = sum(
        m.size_bytes for m in claim.documents.values() if m.category != "policy"
    )
    validated_files: list[tuple[str, str, bytes]] = []
    total_bytes = existing_bytes
    for upload in files:
        name, mime, data = await _read_and_validate(upload, settings)
        total_bytes += len(data)
        if total_bytes > settings.max_total_upload_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Combined claim documents exceed the {settings.max_total_upload_mb} MB limit.",
            )
        validated_files.append((name, mime, data))

    try:
        segregated = await extractor.classify_and_extract_claim_files(
            claim_id=claim_id,
            files=validated_files,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("claim_id=%s action=add_docs_extract_failed", claim_id)
        raise HTTPException(
            status_code=502, detail="Failed to classify and extract uploaded documents with Gemini."
        ) from exc

    category_counts = count_claim_docs(claim)
    for item in segregated:
        category_counts[item.category] += 1
        idx = category_counts[item.category]
        doc_key = f"{item.category}_{idx}"
        ext = Path(item.filename).suffix or ".bin"
        storage_key = f"claims/{claim_id}/{doc_key}{ext}"
        storage.save_blob(storage_key, item.data)
        claim.documents[doc_key] = DocumentMeta(
            doc_key=doc_key,
            category=item.category,
            filename=item.filename,
            content_type=item.mime_type,
            size_bytes=len(item.data),
            storage_key=storage_key,
            classification_reason=item.reason,
        )
        if item.category == "prescription" and isinstance(item.extraction, PrescriptionExtraction):
            claim.extracted.prescriptions.append(item.extraction)
        elif item.category == "bill" and isinstance(item.extraction, BillExtraction):
            claim.extracted.bills.append(item.extraction)

    rule_results, matches, payout, verdict = evaluate_claim(
        claim.extracted.policy,
        prescriptions=claim.extracted.prescriptions,
        bills=claim.extracted.bills,
        rx_bill_max_days=settings.rx_bill_max_days,
        math_tolerance=settings.bill_math_tolerance,
    )
    duplicate_alerts = _detect_duplicate_invoices(
        claim_id=claim_id,
        username=user.username,
        bills=claim.extracted.bills,
        storage=storage,
    )
    if duplicate_alerts:
        verdict = "Escalate to Adjuster"
    claim.rule_results = rule_results
    claim.medicine_matches = matches
    claim.payout = payout
    claim.duplicate_invoice_alerts = duplicate_alerts
    claim.verdict = verdict
    claim.adjuster_decision = None
    claim.updated_at = datetime.now(timezone.utc)
    storage.save_claim(claim)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    outcomes = {r.rule_id: r.outcome for r in claim.rule_results}
    logger.info(
        "claim_id=%s action=add_documents verdict=%s rules=%s elapsed_ms=%d",
        claim_id,
        claim.verdict,
        outcomes,
        elapsed_ms,
    )
    return _to_customer_claim_summary(claim)


@app.post("/api/claims/{claim_id}/voice-note")
async def create_voice_note(
    claim_id: str,
    audio: UploadFile = File(...),
    _reviewer: UserSession = Depends(require_reviewer),
    settings: Settings = Depends(get_settings),
    storage: StorageBackend = Depends(get_storage),
    extractor: DocumentExtractor = Depends(get_extractor),
):
    claim = storage.get_claim(claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found.")

    raw_mime = (audio.content_type or "audio/webm").split(";")[0].strip().lower()
    if raw_mime not in ALLOWED_AUDIO_MIME_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported audio format '{raw_mime}'.")

    data = await audio.read()
    if not data:
        raise HTTPException(status_code=400, detail="Recorded audio is empty.")
    if len(data) > settings.max_file_size_bytes:
        raise HTTPException(status_code=413, detail="Audio clip exceeds size limit.")

    context_lines = [
        f"- {r.name}: {r.summary}"
        for r in claim.rule_results
        if r.outcome != "PASS"
    ]
    if claim.duplicate_invoice_alerts:
        context_lines.extend(f"- Duplicate: {a}" for a in claim.duplicate_invoice_alerts)

    try:
        note = await extractor.transcribe_voice_note(
            claim_id=claim_id,
            data=data,
            mime_type=raw_mime,
            context="\n".join(context_lines),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("claim_id=%s action=voice_note_failed", claim_id)
        raise HTTPException(status_code=502, detail="Failed to transcribe voice note.") from exc

    return {"note": note}


def _build_adjuster_assistant_context(
    storage: StorageBackend, active_claim_id: str | None
) -> dict:
    summaries = storage.list_claims(limit=100)
    context_obj: dict = {
        "total_claims": len(summaries),
        "claims_queue": [
            {
                "claim_id": s.claim_id,
                "customer_name": s.customer_name,
                "policy_number": s.policy_number,
                "triage_verdict": s.verdict,
                "adjuster_status": s.adjuster_status,
                "final_decision": s.final_verdict,
                "payout": str(s.final_payout),
                "currency": s.currency,
                "doc_counts": s.doc_counts,
                "created_at": s.created_at.strftime("%Y-%m-%d"),
            }
            for s in summaries
        ],
    }

    if active_claim_id:
        active = storage.get_claim(active_claim_id)
        if active is not None:
            pol = active.extracted.policy
            context_obj["currently_open_claim"] = {
                "claim_id": active.claim_id,
                "customer_name": active.customer_name,
                "policy": {
                    "policy_number": pol.policy_number.value,
                    "insured_name": pol.insured_name.value,
                    "start_date": pol.policy_start_date.value,
                    "end_date": pol.policy_end_date.value,
                    "waiting_period_days": pol.waiting_period_days.value,
                    "opd_covered": pol.opd_covered.value,
                    "copay_percentage": (
                        str(pol.copay_percentage.value)
                        if pol.copay_percentage.value is not None
                        else None
                    ),
                    "opd_sublimit": (
                        str(pol.opd_sublimit.value)
                        if pol.opd_sublimit.value is not None
                        else None
                    ),
                    "currency": pol.currency.value,
                },
                "payout": {
                    "total_billed": str(active.payout.total_billed),
                    "excluded": str(active.payout.excluded_non_covered),
                    "eligible": str(active.payout.eligible_amount),
                    "copay_deducted": str(active.payout.copay_deducted),
                    "final_payout": str(active.payout.final_payout),
                    "currency": active.payout.currency,
                },
                "duplicate_invoice_alerts": active.duplicate_invoice_alerts,
                "triage_verdict": active.verdict,
                "adjuster_decision": (
                    {
                        "final_verdict": active.adjuster_decision.final_verdict,
                        "approved_payout": (
                            str(active.adjuster_decision.approved_payout)
                            if active.adjuster_decision.approved_payout is not None
                            else None
                        ),
                        "note": active.adjuster_decision.note,
                    }
                    if active.adjuster_decision
                    else None
                ),
                "rule_results": [
                    {
                        "rule": r.name,
                        "outcome": r.outcome,
                        "summary": r.summary,
                        "details": r.details,
                    }
                    for r in active.rule_results
                ],
                "medicine_matches": [
                    {
                        "billed_item": m.billed_item,
                        "prescribed_item": m.prescribed_item,
                        "billed_qty": str(m.billed_qty) if m.billed_qty is not None else None,
                        "prescribed_qty": (
                            str(m.prescribed_qty) if m.prescribed_qty is not None else None
                        ),
                        "match_type": m.match_type,
                        "reason": m.reason,
                    }
                    for m in active.medicine_matches
                ],
            }
    return context_obj


@app.websocket("/api/assistant/live")
async def adjuster_live_voice_assistant(websocket: WebSocket):
    settings = get_settings()
    token = websocket.cookies.get(COOKIE_NAME)
    session = verify_session_token(token, settings.session_secret)
    if session is None or session.role != "reviewer":
        await websocket.close(code=4403, reason="Claims Adjuster authentication required.")
        return

    if not settings.gemini_api_key.strip():
        await websocket.close(code=4503, reason="GEMINI_API_KEY is not configured.")
        return

    await websocket.accept()
    active_id = (websocket.query_params.get("claim_id") or "").strip() or None
    storage = get_storage()
    context_json = json.dumps(
        _build_adjuster_assistant_context(storage, active_id), separators=(",", ":")
    )
    system_prompt = (
        "You are ClaimDesk Live Voice Assistant for a health insurance claims adjuster. "
        "Answer spoken questions accurately, concisely (1-3 sentences), and conversationally "
        "using ONLY the structured claims data below. Never invent claims, numbers, or rules.\n\n"
        f"Structured Claim Data:\n{context_json}"
    )

    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=settings.gemini_api_key.strip(),
        http_options=types.HttpOptions(api_version="v1beta"),
    )
    live_config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system_prompt,
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )

    logger.info(
        "action=live_assistant_connect model=%s claim_id=%s",
        settings.gemini_live_model,
        active_id or "all",
    )
    try:
        async with client.aio.live.connect(
            model=settings.gemini_live_model, config=live_config
        ) as live_session:
            await websocket.send_json({"type": "ready"})

            async def browser_to_gemini():
                try:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("bytes"):
                            await live_session.send_realtime_input(
                                audio=types.Blob(
                                    data=msg["bytes"], mime_type="audio/pcm;rate=16000"
                                )
                            )
                        elif msg.get("text"):
                            data = json.loads(msg["text"])
                            if data.get("type") == "audio_stream_end":
                                await live_session.send_realtime_input(audio_stream_end=True)
                except WebSocketDisconnect:
                    pass

            async def gemini_to_browser():
                async for response in live_session.receive():
                    sc = getattr(response, "server_content", None)
                    if not sc:
                        continue
                    if getattr(sc, "interrupted", False):
                        await websocket.send_json({"type": "interrupted"})
                    in_tr = getattr(sc, "input_transcription", None)
                    if in_tr and getattr(in_tr, "text", None):
                        await websocket.send_json(
                            {"type": "input_transcript", "text": in_tr.text}
                        )
                    out_tr = getattr(sc, "output_transcription", None)
                    if out_tr and getattr(out_tr, "text", None):
                        await websocket.send_json(
                            {"type": "output_transcript", "text": out_tr.text}
                        )
                    mt = getattr(sc, "model_turn", None)
                    if mt and getattr(mt, "parts", None):
                        for part in mt.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                await websocket.send_bytes(inline.data)
                    if getattr(sc, "turn_complete", False):
                        await websocket.send_json({"type": "turn_complete"})

            t_in = asyncio.create_task(browser_to_gemini())
            t_out = asyncio.create_task(gemini_to_browser())
            done, pending = await asyncio.wait(
                {t_in, t_out}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.exception("action=live_assistant_error model=%s", settings.gemini_live_model)
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
            await websocket.close(code=1011)
        except Exception:
            pass


@app.post("/api/assistant/voice")
async def adjuster_voice_assistant(
    audio: UploadFile = File(...),
    claim_id: str | None = Form(default=None),
    _reviewer: UserSession = Depends(require_reviewer),
    settings: Settings = Depends(get_settings),
    storage: StorageBackend = Depends(get_storage),
    extractor: DocumentExtractor = Depends(get_extractor),
):
    raw_mime = (audio.content_type or "audio/webm").split(";")[0].strip().lower()
    if raw_mime not in ALLOWED_AUDIO_MIME_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported audio format '{raw_mime}'.")

    data = await audio.read()
    if not data:
        raise HTTPException(status_code=400, detail="Recorded audio is empty.")
    if len(data) > settings.max_file_size_bytes:
        raise HTTPException(status_code=413, detail="Audio clip exceeds size limit.")

    active_id = (claim_id or "").strip() or None
    context_obj = _build_adjuster_assistant_context(storage, active_id)

    try:
        reply = await extractor.answer_voice_query(
            data=data,
            mime_type=raw_mime,
            context_json=json.dumps(context_obj, separators=(",", ":")),
            claim_id=active_id,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("action=voice_assistant_failed claim_id=%s", active_id or "all")
        raise HTTPException(
            status_code=502, detail="Voice assistant failed to process your question."
        ) from exc

    return {"transcript": reply.transcript, "answer": reply.answer}


class TtsRequest(BaseModel):
    text: str


@app.post("/api/tts")
async def text_to_speech(
    payload: TtsRequest,
    _user: UserSession = Depends(get_current_user),
    extractor: DocumentExtractor = Depends(get_extractor),
):
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Text is required.")
    if len(text) > 1000:
        text = text[:1000]
    try:
        wav_bytes = await extractor.synthesize_speech(text)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("action=tts_failed")
        raise HTTPException(status_code=502, detail="Failed to generate speech audio.") from exc
    return Response(content=wav_bytes, media_type="audio/wav")


@app.patch("/api/claims/{claim_id}/decision", response_model=ClaimRecord)
def update_claim_decision(
    claim_id: str,
    payload: AdjusterDecisionRequest,
    _reviewer: UserSession = Depends(require_reviewer),
    storage: StorageBackend = Depends(get_storage),
):
    existing = storage.get_claim(claim_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Claim not found.")
    if existing.adjuster_decision is not None and existing.adjuster_decision.final_verdict in (
        "Approved",
        "Fast-Track Approve",
        "Rejected",
    ):
        raise HTTPException(
            status_code=409,
            detail="This claim has already been finalized and cannot be modified.",
        )

    note = payload.note.strip()
    if payload.final_verdict == "Rejected" and not note:
        raise HTTPException(
            status_code=400, detail="Please provide a reason when rejecting a claim."
        )
    approved_payout: Decimal | None = None
    if payload.final_verdict == "Approved" and payload.approved_payout is not None:
        if payload.approved_payout < Decimal("0.00"):
            raise HTTPException(status_code=400, detail="Approved payout cannot be negative.")
        approved_payout = payload.approved_payout.quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    decision = AdjusterDecision(
        action=payload.action,
        final_verdict=payload.final_verdict,
        approved_payout=approved_payout,
        note=note,
    )
    updated = storage.update_decision(claim_id, decision)
    if updated is None:
        raise HTTPException(status_code=404, detail="Claim not found.")
    logger.info(
        "claim_id=%s adjuster_action=%s final_verdict=%s",
        claim_id,
        decision.action,
        decision.final_verdict,
    )
    return updated


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend static/index.html not found.")
    return FileResponse(index_path)
