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
    AuthenticityAlert,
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
from app.services.report import build_adjudication_report_pdf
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

app = FastAPI(title="ClaimDesk", version="0.1.0")

_storage_instance: StorageBackend | None = None
_extractor_instance: DocumentExtractor | None = None


def get_storage() -> StorageBackend:
    global _storage_instance
    if _storage_instance is None:
        settings = get_settings()
        if settings.storage_backend.strip().lower() == "gcp":
            from app.storage.gcp import GCPStorageBackend

            _storage_instance = GCPStorageBackend(
                bucket_name=settings.gcs_bucket_name,
                project_id=settings.gcp_project_id or None,
                firestore_database=settings.firestore_database,
            )
        else:
            _storage_instance = LocalStorageBackend(settings.local_data_dir)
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
        "storage_backend": settings.storage_backend.strip().lower(),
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
    authenticity_alerts: list[AuthenticityAlert] = []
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
        if item.authenticity and item.authenticity.risk_level in ("medium", "high"):
            authenticity_alerts.append(
                AuthenticityAlert(
                    doc_key=doc_key,
                    filename=item.filename,
                    risk_level=item.authenticity.risk_level,
                    signals=item.authenticity.signals,
                    summary=item.authenticity.summary,
                )
            )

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
    if duplicate_alerts or authenticity_alerts:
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
        authenticity_alerts=authenticity_alerts,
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


@app.get("/api/claims/{claim_id}/report")
def download_claim_report(
    claim_id: str,
    _reviewer: UserSession = Depends(require_reviewer),
    storage: StorageBackend = Depends(get_storage),
):
    claim = storage.get_claim(claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found.")
    pdf_bytes = build_adjudication_report_pdf(claim)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{claim_id}-adjudication-report.pdf"'
        },
    )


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
        if item.authenticity and item.authenticity.risk_level in ("medium", "high"):
            claim.authenticity_alerts.append(
                AuthenticityAlert(
                    doc_key=doc_key,
                    filename=item.filename,
                    risk_level=item.authenticity.risk_level,
                    signals=item.authenticity.signals,
                    summary=item.authenticity.summary,
                )
            )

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
    if duplicate_alerts or claim.authenticity_alerts:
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


def _serialize_claim_for_assistant(active: ClaimRecord) -> dict:
    pol = active.extracted.policy
    return {
        "claim_id": active.claim_id,
        "customer_name": active.customer_name,
        "documents": [
            {"doc_key": k, "category": m.category, "filename": m.filename}
            for k, m in active.documents.items()
        ],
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
                str(pol.opd_sublimit.value) if pol.opd_sublimit.value is not None else None
            ),
            "currency": pol.currency.value,
        },
        "prescriptions": [
            {
                "index": idx,
                "doctor_name": rx.doctor_name.value,
                "prescription_date": rx.prescription_date.value,
                "doctor_signature_present": rx.doctor_signature_present.value,
                "medicines": [
                    {
                        "name": m.name.value,
                        "dosage": m.dosage.value,
                        "quantity": str(m.quantity.value) if m.quantity.value is not None else None,
                    }
                    for m in rx.prescribed_medicines
                ],
            }
            for idx, rx in enumerate(active.extracted.prescriptions, start=1)
        ],
        "bills": [
            {
                "index": idx,
                "vendor_name": b.vendor_name.value,
                "invoice_number": b.invoice_number.value,
                "bill_date": b.bill_date.value,
                "total_amount": (
                    str(b.total_amount.value) if b.total_amount.value is not None else None
                ),
                "line_items": [
                    {
                        "description": li.description.value,
                        "item_type": li.item_type,
                        "quantity": (
                            str(li.quantity.value) if li.quantity.value is not None else None
                        ),
                        "line_total": (
                            str(li.line_total.value) if li.line_total.value is not None else None
                        ),
                    }
                    for li in b.line_items
                ],
            }
            for idx, b in enumerate(active.extracted.bills, start=1)
        ],
        "payout": {
            "total_billed": str(active.payout.total_billed),
            "excluded": str(active.payout.excluded_non_covered),
            "eligible": str(active.payout.eligible_amount),
            "copay_deducted": str(active.payout.copay_deducted),
            "final_payout": str(active.payout.final_payout),
            "currency": active.payout.currency,
        },
        "duplicate_invoice_alerts": active.duplicate_invoice_alerts,
        "authenticity_alerts": [
            {
                "doc_key": a.doc_key,
                "filename": a.filename,
                "risk_level": a.risk_level,
                "signals": a.signals,
                "summary": a.summary,
            }
            for a in active.authenticity_alerts
        ],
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


def _serialize_customer_claims_for_assistant(
    summaries: list[ClaimSummary], customer_key: str
) -> dict | None:
    key_l = customer_key.strip().lower()
    if not key_l:
        return None
    cust_claims = [
        {
            "claim_id": s.claim_id,
            "customer_name": s.customer_name,
            "policy_number": s.policy_number,
            "triage_verdict": s.verdict,
            "adjuster_status": s.adjuster_status,
            "final_decision": s.final_verdict,
            "payout": str(s.final_payout),
            "currency": s.currency,
            "created_at": s.created_at.strftime("%Y-%m-%d"),
        }
        for s in summaries
        if (s.submitted_by or s.customer_name).lower() == key_l
    ]
    if not cust_claims:
        return None
    return {
        "customer_key": key_l,
        "customer_name": cust_claims[0]["customer_name"],
        "claim_count": len(cust_claims),
        "claims": cust_claims,
    }


def _build_adjuster_assistant_context(
    storage: StorageBackend,
    active_claim_id: str | None,
    active_customer_key: str | None = None,
) -> dict:
    summaries = storage.list_claims(limit=100)
    current_view = (
        "claim_detail"
        if active_claim_id
        else ("customer_claims" if active_customer_key else "all_customers")
    )
    context_obj: dict = {
        "current_view": current_view,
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

    if active_customer_key:
        cust_ctx = _serialize_customer_claims_for_assistant(summaries, active_customer_key)
        if cust_ctx is not None:
            context_obj["currently_open_customer"] = cust_ctx

    if active_claim_id:
        active = storage.get_claim(active_claim_id)
        if active is not None:
            context_obj["currently_open_claim"] = _serialize_claim_for_assistant(active)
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
    active_customer_key = (
        (websocket.query_params.get("customer_key") or "").strip().lower() or None
    )
    storage = get_storage()
    context_json = json.dumps(
        _build_adjuster_assistant_context(storage, active_id, active_customer_key),
        separators=(",", ":"),
    )
    system_prompt = (
        "You are ClaimDesk Live Voice Copilot for a health insurance claims adjuster. "
        "Always default to clear, natural English. Only switch to another language (such as Hindi "
        "or another language) if the adjuster clearly speaks full sentences in that language or "
        "explicitly asks you to speak in that language; never switch away from English based on "
        "Indian names, accents, or brief noise. When drafting a policyholder note, write it in "
        "English unless the adjuster requests another language. "
        "Answer spoken questions accurately, concisely (1-3 sentences), and conversationally "
        "using ONLY the structured claims data and tool results. Never invent claims, numbers, "
        "or policy rules. "
        "SCOPE RULE: Always respect the adjuster's current screen view (`current_view`, "
        "`currently_open_customer`, `currently_open_claim`). When a specific customer's claims "
        "window is open (`current_view='customer_claims'` or after `open_customer_claims` / "
        "customer context update), resolve references like 'the flagged claim', 'the clean claim', "
        "'the pending claim', or 'how many claims' ONLY against THAT customer's claims—never "
        "across other customers—unless the adjuster explicitly asks about all customers or names "
        "another customer. "
        "Use your tools whenever the adjuster asks about another claim's details "
        "(get_claim_details), asks to filter or search the queue (filter_queue), asks to open a "
        "customer's claims list (open_customer_claims), asks to go back one screen (go_back), "
        "asks to return to the all-customers queue (show_all_customers), asks to open a claim "
        "(open_claim), asks to view a specific PDF/image (show_document), asks to include/exclude "
        "or change quantity of a billed line item or reset payout (update_line_item), asks to "
        "download the PDF report (download_report), asks to cancel an open decision modal "
        "(cancel_decision), asks to approve, reject, or request more info on the open claim "
        "(prepare_decision), or asks you to stop, stop listening, close, or end the voice "
        "session (stop_assistant). "
        "When asked what you can do, summarize your capabilities concisely in plain, natural "
        "language without ever saying internal tool or function names: answering questions about "
        "claims, rules, payouts, and alerts; filtering or searching the queue; opening any "
        "customer or claim and navigating back; switching document tabs; editing billed line "
        "items, quantities, or resetting payout; drafting policyholder notes and approving, "
        "rejecting, or requesting more info with confirmation; and downloading the PDF report. "
        "IMPORTANT DECISION FLOW: "
        "1) If the adjuster says 'reject this claim' or 'request more info' without giving a reason, "
        "immediately call `prepare_decision(verdict=..., note='')` to open the modal, then ask the "
        "adjuster what reason/message they want to include (or offer to draft one from the findings). "
        "2) Once they give a reason or ask you to draft it, call `prepare_decision(verdict=..., note=...)` "
        "to fill the modal with a clear, polite policyholder message and ask them to confirm. "
        "3) For 'approve this claim', call `prepare_decision(verdict='Approved', note='')` to open the "
        "confirmation modal, state the payout, and ask them to confirm. "
        "4) ONLY call `confirm_decision` AFTER the adjuster explicitly says yes/confirm.\n\n"
        f"Structured Claim Data:\n{context_json}"
    )

    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=settings.gemini_api_key.strip(),
        http_options=types.HttpOptions(api_version="v1beta"),
    )

    live_tools = [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="get_claim_details",
                    description=(
                        "Fetch full details (policy, prescriptions, bills, line items, doctors, "
                        "vendors, rule checks, payout, duplicate alerts) for any claim_id."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "claim_id": types.Schema(
                                type=types.Type.STRING,
                                description="Claim ID such as CLM-7696D637",
                            )
                        },
                        required=["claim_id"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="filter_queue",
                    description=(
                        "Filter or search the Adjuster Claims Queue UI (by status: all/pending/reviewed, "
                        "by verdict: Fast-Track Approve / Request More Info / Escalate to Adjuster, "
                        "by search text, or clear all filters)."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "status": types.Schema(
                                type=types.Type.STRING,
                                enum=["all", "pending", "reviewed"],
                                description="Review status filter",
                            ),
                            "verdict": types.Schema(
                                type=types.Type.STRING,
                                enum=[
                                    "all",
                                    "Fast-Track Approve",
                                    "Request More Info",
                                    "Escalate to Adjuster",
                                ],
                                description="Triage verdict filter (use 'Escalate to Adjuster' for Flagged, 'all' to clear verdict filter)",
                            ),
                            "search": types.Schema(
                                type=types.Type.STRING,
                                description="Search query for customer name or claim ID",
                            ),
                            "clear": types.Schema(
                                type=types.Type.BOOLEAN,
                                description="Set true to clear all active queue filters",
                            ),
                        },
                    ),
                ),
                types.FunctionDeclaration(
                    name="open_customer_claims",
                    description=(
                        "Open a specific customer's claims list view in the Adjuster Dashboard "
                        "(e.g. 'Ananya Sharma' or 'ananya')."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "customer_name": types.Schema(
                                type=types.Type.STRING,
                                description="Customer full name or username, e.g. Ananya Sharma",
                            )
                        },
                        required=["customer_name"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="go_back",
                    description=(
                        "Navigate back one level in the Adjuster Dashboard "
                        "(from an open claim to the customer's claims list, or from a customer's "
                        "claims list to All Customers)."
                    ),
                ),
                types.FunctionDeclaration(
                    name="show_all_customers",
                    description=(
                        "Navigate back to the top-level All Customers queue view in the "
                        "Adjuster Dashboard."
                    ),
                ),
                types.FunctionDeclaration(
                    name="open_claim",
                    description=(
                        "Open a specific claim in the Adjuster Split-Screen Workbench UI and "
                        "return its full details."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "claim_id": types.Schema(
                                type=types.Type.STRING,
                                description="Claim ID to open, e.g. CLM-7696D637",
                            )
                        },
                        required=["claim_id"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="show_document",
                    description=(
                        "Switch the left-hand Document Viewer on the currently open claim to a "
                        "specific document tab (e.g. policy, bill_1, bill_2, prescription_1, other_1)."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "doc_key": types.Schema(
                                type=types.Type.STRING,
                                description="Document key such as policy, bill_1, prescription_1",
                            )
                        },
                        required=["doc_key"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="prepare_decision",
                    description=(
                        "Open or update the decision modal on the currently open claim for "
                        "Approved, Request More Info, or Rejected. Pass an empty string for `note` "
                        "to open the modal first and ask the adjuster for a reason, then call again "
                        "with the filled `note` once they provide it."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "verdict": types.Schema(
                                type=types.Type.STRING,
                                description="One of 'Approved', 'Request More Info', or 'Rejected'",
                                enum=["Approved", "Request More Info", "Rejected"],
                            ),
                            "note": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Optional policyholder message/reason (pass empty string '' "
                                    "when opening the modal before asking for the reason)."
                                ),
                            ),
                        },
                        required=["verdict"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="update_line_item",
                    description=(
                        "Update the interactive Line-Item Audit table on the currently open claim: "
                        "include/exclude a specific billed item, change its approved quantity "
                        "(e.g. cap Azithromycin to 3), or reset all line items to default."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "item_name": types.Schema(
                                type=types.Type.STRING,
                                description="Name or partial name of the billed line item (e.g. 'Azithromycin', 'Vitamin D3', 'Consultation')",
                            ),
                            "included": types.Schema(
                                type=types.Type.BOOLEAN,
                                description="Set true to include/check the item, false to exclude/uncheck it",
                            ),
                            "quantity": types.Schema(
                                type=types.Type.NUMBER,
                                description="Optional new approved quantity (e.g. 3)",
                            ),
                            "reset_all": types.Schema(
                                type=types.Type.BOOLEAN,
                                description="Set true to reset all line items and payout back to defaults",
                            ),
                        },
                    ),
                ),
                types.FunctionDeclaration(
                    name="download_report",
                    description=(
                        "Download the PDF Adjudication Report for the currently open claim."
                    ),
                ),
                types.FunctionDeclaration(
                    name="cancel_decision",
                    description="Close/cancel the currently open Approve, Request More Info, or Reject modal.",
                ),
                types.FunctionDeclaration(
                    name="confirm_decision",
                    description=(
                        "Submit and finalize the currently open decision modal. ONLY call this "
                        "after `prepare_decision` has opened the modal and the adjuster has "
                        "explicitly confirmed."
                    ),
                ),
                types.FunctionDeclaration(
                    name="stop_assistant",
                    description=(
                        "Stop and close the Live Voice Assistant session when the adjuster says "
                        "'stop', 'stop listening', 'turn off', 'close voice assistant', or 'goodbye'."
                    ),
                ),
            ]
        )
    ]

    live_config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system_prompt,
        tools=live_tools,
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )

    from contextlib import AsyncExitStack

    live_model_used = settings.gemini_live_model
    try:
        async with AsyncExitStack() as stack:
            live_session = None
            last_connect_exc: Exception | None = None
            for candidate_model in settings.gemini_live_model_chain:
                logger.info(
                    "action=live_assistant_connect model=%s claim_id=%s",
                    candidate_model,
                    active_id or "all",
                )
                try:
                    live_session = await stack.enter_async_context(
                        client.aio.live.connect(model=candidate_model, config=live_config)
                    )
                    live_model_used = candidate_model
                    break
                except Exception as exc:
                    last_connect_exc = exc
                    logger.warning(
                        "action=live_assistant_fallback model=%s err_type=%s",
                        candidate_model,
                        type(exc).__name__,
                    )
            if live_session is None:
                raise last_connect_exc or RuntimeError("Unable to connect to any Gemini Live model.")

            await websocket.send_json({"type": "ready", "model": live_model_used})

            async def handle_tool_calls(tool_call):
                nonlocal active_id, active_customer_key
                responses = []
                for call in tool_call.function_calls or []:
                    args = call.args or {}
                    name = call.name
                    result: dict = {}
                    if name == "get_claim_details":
                        cid = str(args.get("claim_id", "")).strip()
                        rec = storage.get_claim(cid)
                        if rec is None:
                            result = {"error": f"Claim '{cid}' not found."}
                        else:
                            result = {"claim": _serialize_claim_for_assistant(rec)}
                    elif name == "filter_queue":
                        await websocket.send_json(
                            {
                                "type": "ui_action",
                                "action": "filter_queue",
                                "status": args.get("status"),
                                "verdict": args.get("verdict"),
                                "search": args.get("search"),
                                "clear": bool(args.get("clear", False)),
                            }
                        )
                        result = {"status": "queue_filtered"}
                    elif name == "cancel_decision":
                        await websocket.send_json(
                            {"type": "ui_action", "action": "cancel_decision"}
                        )
                        result = {"status": "decision_cancelled"}
                    elif name == "open_customer_claims":
                        query = str(args.get("customer_name", "")).strip().lower()
                        all_claims = storage.list_claims(limit=100)
                        matched = next(
                            (
                                s
                                for s in all_claims
                                if query
                                and (
                                    query in (s.customer_name or "").lower()
                                    or query in (s.submitted_by or "").lower()
                                )
                            ),
                            None,
                        )
                        if matched is None:
                            result = {"error": f"No customer matching '{query}' found."}
                        else:
                            active_id = None
                            cust_key = (matched.submitted_by or matched.customer_name).lower()
                            active_customer_key = cust_key
                            cust_claims = [
                                {
                                    "claim_id": s.claim_id,
                                    "policy_number": s.policy_number,
                                    "triage_verdict": s.verdict,
                                    "final_decision": s.final_verdict,
                                    "payout": str(s.final_payout),
                                    "currency": s.currency,
                                }
                                for s in all_claims
                                if (s.submitted_by or s.customer_name).lower() == cust_key
                            ]
                            await websocket.send_json(
                                {
                                    "type": "ui_action",
                                    "action": "open_customer_claims",
                                    "customer_key": cust_key,
                                    "customer_name": matched.customer_name,
                                }
                            )
                            result = {
                                "status": "opened_customer_claims",
                                "current_view": "customer_claims",
                                "customer_name": matched.customer_name,
                                "claims": cust_claims,
                            }
                    elif name == "go_back":
                        if active_id:
                            active_id = None
                            await websocket.send_json({"type": "ui_action", "action": "go_back"})
                            if active_customer_key:
                                cust_ctx = _serialize_customer_claims_for_assistant(
                                    storage.list_claims(limit=100), active_customer_key
                                )
                                result = {
                                    "status": "navigated_back",
                                    "current_view": "customer_claims",
                                    "currently_open_customer": cust_ctx,
                                }
                            else:
                                result = {
                                    "status": "navigated_back",
                                    "current_view": "all_customers",
                                }
                        else:
                            active_customer_key = None
                            await websocket.send_json({"type": "ui_action", "action": "go_back"})
                            result = {
                                "status": "navigated_back",
                                "current_view": "all_customers",
                            }
                    elif name == "show_all_customers":
                        active_id = None
                        active_customer_key = None
                        await websocket.send_json(
                            {"type": "ui_action", "action": "show_all_customers"}
                        )
                        result = {
                            "status": "showing_all_customers",
                            "current_view": "all_customers",
                        }
                    elif name == "open_claim":
                        cid = str(args.get("claim_id", "")).strip()
                        rec = storage.get_claim(cid)
                        if rec is None:
                            result = {"error": f"Claim '{cid}' not found."}
                        else:
                            active_id = rec.claim_id
                            await websocket.send_json(
                                {
                                    "type": "ui_action",
                                    "action": "open_claim",
                                    "claim_id": rec.claim_id,
                                }
                            )
                            result = {
                                "status": "opened",
                                "claim": _serialize_claim_for_assistant(rec),
                            }
                    elif name == "show_document":
                        dk = str(args.get("doc_key", "")).strip()
                        await websocket.send_json(
                            {
                                "type": "ui_action",
                                "action": "show_document",
                                "doc_key": dk,
                            }
                        )
                        result = {"status": "switched", "doc_key": dk}
                    elif name == "prepare_decision":
                        if not active_id:
                            result = {"error": "No claim is currently open."}
                        else:
                            rec = storage.get_claim(active_id)
                            if (
                                rec is not None
                                and rec.adjuster_decision is not None
                                and rec.adjuster_decision.final_verdict
                                in ("Approved", "Fast-Track Approve", "Rejected")
                            ):
                                result = {
                                    "error": (
                                        f"Claim {active_id} is already finalized "
                                        f"({rec.adjuster_decision.final_verdict}) and locked."
                                    )
                                }
                            else:
                                verdict = str(args.get("verdict", "Request More Info")).strip()
                                if verdict not in ("Approved", "Request More Info", "Rejected"):
                                    verdict = "Request More Info"
                                note = str(args.get("note", "")).strip()
                                await websocket.send_json(
                                    {
                                        "type": "ui_action",
                                        "action": "prepare_decision",
                                        "verdict": verdict,
                                        "note": note,
                                    }
                                )
                                result = {
                                    "status": "decision_modal_opened",
                                    "verdict": verdict,
                                    "note": note,
                                    "instruction": (
                                        "Ask the adjuster what reason/message they want to add."
                                        if not note and verdict in ("Rejected", "Request More Info")
                                        else "Read back the decision and ask the adjuster to confirm before calling confirm_decision."
                                    ),
                                }
                    elif name == "update_line_item":
                        if not active_id:
                            result = {"error": "No claim is currently open."}
                        else:
                            rec = storage.get_claim(active_id)
                            if (
                                rec is not None
                                and rec.adjuster_decision is not None
                                and rec.adjuster_decision.final_verdict
                                in ("Approved", "Fast-Track Approve", "Rejected")
                            ):
                                result = {
                                    "error": (
                                        f"Claim {active_id} is already finalized "
                                        f"({rec.adjuster_decision.final_verdict}) and locked; "
                                        "line items cannot be edited."
                                    )
                                }
                            else:
                                await websocket.send_json(
                                    {
                                        "type": "ui_action",
                                        "action": "update_line_item",
                                        "item_name": str(args.get("item_name", "")).strip(),
                                        "included": args.get("included"),
                                        "quantity": args.get("quantity"),
                                        "reset_all": bool(args.get("reset_all", False)),
                                    }
                                )
                                result = {
                                    "status": "updated_line_item",
                                    "item_name": args.get("item_name"),
                                    "included": args.get("included"),
                                    "quantity": args.get("quantity"),
                                    "reset_all": bool(args.get("reset_all", False)),
                                }
                    elif name == "download_report":
                        if not active_id:
                            result = {"error": "No claim is currently open to export."}
                        else:
                            await websocket.send_json(
                                {
                                    "type": "ui_action",
                                    "action": "download_report",
                                    "claim_id": active_id,
                                }
                            )
                            result = {"status": "downloading_report", "claim_id": active_id}
                    elif name == "confirm_decision":
                        if not active_id:
                            result = {"error": "No claim is currently open."}
                        else:
                            rec = storage.get_claim(active_id)
                            if (
                                rec is not None
                                and rec.adjuster_decision is not None
                                and rec.adjuster_decision.final_verdict
                                in ("Approved", "Fast-Track Approve", "Rejected")
                            ):
                                result = {
                                    "error": (
                                        f"Claim {active_id} is already finalized "
                                        f"({rec.adjuster_decision.final_verdict}) and locked."
                                    )
                                }
                            else:
                                await websocket.send_json(
                                    {"type": "ui_action", "action": "confirm_decision"}
                                )
                                result = {"status": "decision_submitted"}
                    elif name == "stop_assistant":
                        await websocket.send_json(
                            {"type": "ui_action", "action": "stop_assistant"}
                        )
                        result = {"status": "assistant_stopped"}
                    else:
                        result = {"error": f"Unknown tool '{name}'."}
                    responses.append(
                        types.FunctionResponse(id=call.id, name=name, response=result)
                    )
                if responses:
                    await live_session.send_tool_response(function_responses=responses)

            async def browser_to_gemini():
                nonlocal active_id, active_customer_key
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
                            mtype = data.get("type")
                            if mtype == "audio_stream_end":
                                await live_session.send_realtime_input(audio_stream_end=True)
                            elif mtype == "context_update":
                                new_cid = (data.get("claim_id") or "").strip() or None
                                new_ckey = (
                                    (data.get("customer_key") or "").strip().lower() or None
                                )
                                active_id = new_cid
                                active_customer_key = new_ckey
                                if new_cid:
                                    rec = storage.get_claim(new_cid)
                                    if rec is not None:
                                        payload = json.dumps(
                                            _serialize_claim_for_assistant(rec),
                                            separators=(",", ":"),
                                        )
                                        await live_session.send_client_content(
                                            turns=types.Content(
                                                role="user",
                                                parts=[
                                                    types.Part(
                                                        text=(
                                                            "[Context update: Adjuster just opened "
                                                            f"claim {new_cid}. Full details:]\n"
                                                            f"{payload}"
                                                        )
                                                    )
                                                ],
                                            ),
                                            turn_complete=False,
                                        )
                                elif new_ckey:
                                    q_status = (data.get("queue_status") or "all").strip()
                                    q_verdict = (data.get("queue_verdict") or "").strip()
                                    q_search = (data.get("queue_search") or "").strip().lower()
                                    cust_ctx = _serialize_customer_claims_for_assistant(
                                        storage.list_claims(limit=100), new_ckey
                                    )
                                    if cust_ctx is not None:
                                        filtered_ids = [
                                            c["claim_id"]
                                            for c in cust_ctx["claims"]
                                            if (q_status == "all" or c["adjuster_status"] == q_status)
                                            and (not q_verdict or c["triage_verdict"] == q_verdict)
                                            and (
                                                not q_search
                                                or q_search in c["claim_id"].lower()
                                                or q_search in c["customer_name"].lower()
                                                or q_search in (c["policy_number"] or "").lower()
                                            )
                                        ]
                                        cust_ctx["active_filters"] = {
                                            "status": q_status,
                                            "verdict": q_verdict or "all",
                                            "search": q_search,
                                            "visible_claim_ids": filtered_ids,
                                        }
                                        cust_payload = json.dumps(cust_ctx, separators=(",", ":"))
                                        await live_session.send_client_content(
                                            turns=types.Content(
                                                role="user",
                                                parts=[
                                                    types.Part(
                                                        text=(
                                                            "[Context update: Adjuster is now viewing "
                                                            f"ONLY {cust_ctx['customer_name']}'s claims "
                                                            f"window ({cust_ctx['claim_count']} claims, "
                                                            f"{len(filtered_ids)} visible with current filters). "
                                                            "Resolve references like 'the flagged claim', "
                                                            "'the clean claim', or 'open the pending one' "
                                                            "against THIS customer's visible claims only:]\n"
                                                            f"{cust_payload}"
                                                        )
                                                    )
                                                ],
                                            ),
                                            turn_complete=False,
                                        )
                                else:
                                    q_status = (data.get("queue_status") or "all").strip()
                                    q_verdict = (data.get("queue_verdict") or "").strip()
                                    q_search = (data.get("queue_search") or "").strip().lower()
                                    all_s = storage.list_claims(limit=100)
                                    filtered_ids = [
                                        s.claim_id
                                        for s in all_s
                                        if (q_status == "all" or s.adjuster_status == q_status)
                                        and (not q_verdict or s.verdict == q_verdict)
                                        and (
                                            not q_search
                                            or q_search in s.claim_id.lower()
                                            or q_search in s.customer_name.lower()
                                            or q_search in (s.policy_number or "").lower()
                                        )
                                    ]
                                    filter_note = json.dumps(
                                        {
                                            "status": q_status,
                                            "verdict": q_verdict or "all",
                                            "search": q_search,
                                            "visible_count": len(filtered_ids),
                                            "visible_claim_ids": filtered_ids,
                                        },
                                        separators=(",", ":"),
                                    )
                                    await live_session.send_client_content(
                                        turns=types.Content(
                                            role="user",
                                            parts=[
                                                types.Part(
                                                    text=(
                                                        "[Context update: Adjuster is on the "
                                                        "All Customers queue view. Active filters & "
                                                        f"visible claims:]\n{filter_note}"
                                                    )
                                                )
                                            ],
                                        ),
                                        turn_complete=False,
                                    )
                            elif mtype == "queue_refresh":
                                decided_cid = (data.get("claim_id") or "").strip()
                                all_s = storage.list_claims(limit=100)
                                summary = {
                                    "total_claims": len(all_s),
                                    "pending_count": sum(
                                        1 for s in all_s if s.adjuster_status == "pending"
                                    ),
                                    "reviewed_count": sum(
                                        1 for s in all_s if s.adjuster_status == "reviewed"
                                    ),
                                    "updated_claim": next(
                                        (
                                            {
                                                "claim_id": s.claim_id,
                                                "adjuster_status": s.adjuster_status,
                                                "final_decision": s.final_verdict,
                                                "payout": str(s.final_payout),
                                                "currency": s.currency,
                                            }
                                            for s in all_s
                                            if s.claim_id == decided_cid
                                        ),
                                        None,
                                    ),
                                }
                                await live_session.send_client_content(
                                    turns=types.Content(
                                        role="user",
                                        parts=[
                                            types.Part(
                                                text=(
                                                    "[Context update: Claim decision saved. "
                                                    "Updated live queue counts:]\n"
                                                    f"{json.dumps(summary, separators=(',', ':'))}"
                                                )
                                            )
                                        ],
                                    ),
                                    turn_complete=False,
                                )
                            elif mtype == "audit_update":
                                audit_payload = json.dumps(
                                    {
                                        "claim_id": data.get("claim_id"),
                                        "matched_item": data.get("matched_item"),
                                        "not_found": data.get("not_found"),
                                        "available_items": data.get("available_items"),
                                        "new_payout": data.get("new_payout"),
                                        "currency": data.get("currency"),
                                        "reset_all": bool(data.get("reset_all", False)),
                                    },
                                    separators=(",", ":"),
                                )
                                await live_session.send_client_content(
                                    turns=types.Content(
                                        role="user",
                                        parts=[
                                            types.Part(
                                                text=(
                                                    "[Context update: Line-item audit table "
                                                    f"updated on screen:]\n{audit_payload}"
                                                )
                                            )
                                        ],
                                    ),
                                    turn_complete=False,
                                )
                except WebSocketDisconnect:
                    pass

            async def gemini_to_browser():
                while True:
                    received_any = False
                    async for response in live_session.receive():
                        received_any = True
                        tc = getattr(response, "tool_call", None)
                        if tc and getattr(tc, "function_calls", None):
                            await handle_tool_calls(tc)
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
                    if not received_any:
                        break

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
        logger.exception("action=live_assistant_error model=%s", live_model_used)
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
            await websocket.close(code=1011)
        except Exception:
            pass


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
