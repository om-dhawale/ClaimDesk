from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")

FieldStatus = Literal["found", "missing", "illegible"]
RuleOutcome = Literal["PASS", "NEEDS_INFO", "ESCALATE"]
TriageVerdict = Literal["Fast-Track Approve", "Request More Info", "Escalate to Adjuster"]
AdjusterVerdict = Literal["Approved", "Request More Info", "Rejected"]
DocCategory = Literal["policy", "prescription", "bill", "other"]
ClaimDocCategory = Literal["prescription", "bill", "other"]
ItemType = Literal["medicine", "consultation", "consumable", "other"]
MedicineMatchType = Literal["exact", "normalized", "brand_generic_equiv", "unmatched", "illegible"]
UserRole = Literal["customer", "reviewer"]


class RegisterRequest(BaseModel):
    full_name: str
    username: str
    password: str


class LoginRequest(BaseModel):
    username: str
    password: str
    role: UserRole | None = None


class UserSession(BaseModel):
    username: str
    role: UserRole
    display_name: str = ""


class Citation(BaseModel):
    doc_type: str
    field: str
    source_quote: str | None = None
    page_number: int | None = None


class ExtractedField(BaseModel, Generic[T]):
    value: T | None = None
    status: FieldStatus = "missing"
    source_quote: str | None = None
    page_number: int | None = None


class DocumentClassification(BaseModel):
    category: ClaimDocCategory
    reason: str = ""


class DocumentAuthenticity(BaseModel):
    risk_level: Literal["low", "medium", "high"] = "low"
    signals: list[str] = Field(default_factory=list)
    summary: str = ""


class AuthenticityAlert(BaseModel):
    doc_key: str
    filename: str
    risk_level: Literal["medium", "high"]
    signals: list[str] = Field(default_factory=list)
    summary: str = ""


class PolicyExtraction(BaseModel):
    policy_number: ExtractedField[str] = Field(default_factory=ExtractedField)
    insured_name: ExtractedField[str] = Field(default_factory=ExtractedField)
    policy_start_date: ExtractedField[str] = Field(default_factory=ExtractedField)
    policy_end_date: ExtractedField[str] = Field(default_factory=ExtractedField)
    waiting_period_days: ExtractedField[int] = Field(default_factory=ExtractedField)
    opd_covered: ExtractedField[bool] = Field(default_factory=ExtractedField)
    copay_percentage: ExtractedField[Decimal] = Field(default_factory=ExtractedField)
    opd_sublimit: ExtractedField[Decimal] = Field(default_factory=ExtractedField)
    currency: ExtractedField[str] = Field(default_factory=ExtractedField)


class PrescribedMedicine(BaseModel):
    name: ExtractedField[str] = Field(default_factory=ExtractedField)
    dosage: ExtractedField[str] = Field(default_factory=ExtractedField)
    quantity: ExtractedField[Decimal] = Field(default_factory=ExtractedField)


class PrescriptionExtraction(BaseModel):
    patient_name: ExtractedField[str] = Field(default_factory=ExtractedField)
    doctor_name: ExtractedField[str] = Field(default_factory=ExtractedField)
    prescription_date: ExtractedField[str] = Field(default_factory=ExtractedField)
    doctor_signature_present: ExtractedField[bool] = Field(default_factory=ExtractedField)
    prescribed_medicines: list[PrescribedMedicine] = Field(default_factory=list)


class BillLineItem(BaseModel):
    description: ExtractedField[str] = Field(default_factory=ExtractedField)
    item_type: ItemType = "medicine"
    quantity: ExtractedField[Decimal] = Field(default_factory=ExtractedField)
    unit_price: ExtractedField[Decimal] = Field(default_factory=ExtractedField)
    line_total: ExtractedField[Decimal] = Field(default_factory=ExtractedField)


class BillExtraction(BaseModel):
    invoice_number: ExtractedField[str] = Field(default_factory=ExtractedField)
    vendor_name: ExtractedField[str] = Field(default_factory=ExtractedField)
    patient_name: ExtractedField[str] = Field(default_factory=ExtractedField)
    bill_date: ExtractedField[str] = Field(default_factory=ExtractedField)
    currency: ExtractedField[str] = Field(default_factory=ExtractedField)
    line_items: list[BillLineItem] = Field(default_factory=list)
    discount_amount: ExtractedField[Decimal] = Field(
        default_factory=lambda: ExtractedField(value=Decimal("0.00"), status="found")
    )
    tax_amount: ExtractedField[Decimal] = Field(
        default_factory=lambda: ExtractedField(value=Decimal("0.00"), status="found")
    )
    total_amount: ExtractedField[Decimal] = Field(default_factory=ExtractedField)


class DocumentMeta(BaseModel):
    doc_key: str
    category: DocCategory
    filename: str
    content_type: str
    size_bytes: int
    storage_key: str
    classification_reason: str = ""


class PolicyRecord(BaseModel):
    policy_id: str
    owner_username: str
    filename: str
    content_type: str
    size_bytes: int
    storage_key: str
    extracted: PolicyExtraction
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PolicySummary(BaseModel):
    policy_id: str
    policy_number: str | None = None
    insured_name: str | None = None
    policy_start_date: str | None = None
    policy_end_date: str | None = None
    waiting_period_days: int | None = None
    opd_covered: bool | None = None
    copay_percentage: Decimal | None = None
    opd_sublimit: Decimal | None = None
    currency: str | None = None
    filename: str
    created_at: datetime


class MedicineMatchResult(BaseModel):
    billed_item: str
    prescribed_item: str | None = None
    billed_qty: Decimal | None = None
    prescribed_qty: Decimal | None = None
    match_type: MedicineMatchType
    reason: str


class RuleResult(BaseModel):
    rule_id: str
    rule_number: int
    name: str
    outcome: RuleOutcome
    summary: str
    details: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)


class PayoutBreakdown(BaseModel):
    currency: str | None = None
    total_billed: Decimal = Decimal("0.00")
    excluded_non_covered: Decimal = Decimal("0.00")
    eligible_amount: Decimal = Decimal("0.00")
    copay_percentage: Decimal | None = None
    copay_deducted: Decimal = Decimal("0.00")
    after_copay: Decimal = Decimal("0.00")
    opd_sublimit: Decimal | None = None
    sublimit_cap_applied: bool = False
    final_payout: Decimal = Decimal("0.00")


class AdjusterDecision(BaseModel):
    action: Literal["confirmed", "overridden"]
    final_verdict: AdjusterVerdict | TriageVerdict
    approved_payout: Decimal | None = None
    note: str = ""
    decided_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class AdjusterDecisionRequest(BaseModel):
    action: Literal["confirmed", "overridden"]
    final_verdict: AdjusterVerdict
    approved_payout: Decimal | None = None
    note: str = ""


class ClaimExtractionBundle(BaseModel):
    policy: PolicyExtraction
    prescriptions: list[PrescriptionExtraction] = Field(default_factory=list)
    bills: list[BillExtraction] = Field(default_factory=list)


class ClaimRecord(BaseModel):
    claim_id: str
    policy_id: str
    policy_number: str | None = None
    submitted_by: str
    customer_name: str
    documents: dict[str, DocumentMeta] = Field(default_factory=dict)
    extracted: ClaimExtractionBundle
    medicine_matches: list[MedicineMatchResult] = Field(default_factory=list)
    rule_results: list[RuleResult] = Field(default_factory=list)
    payout: PayoutBreakdown = Field(default_factory=PayoutBreakdown)
    duplicate_invoice_alerts: list[str] = Field(default_factory=list)
    authenticity_alerts: list[AuthenticityAlert] = Field(default_factory=list)
    verdict: TriageVerdict
    adjuster_decision: AdjusterDecision | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ClaimSummary(BaseModel):
    claim_id: str
    policy_id: str
    policy_number: str | None = None
    customer_name: str
    submitted_by: str
    verdict: TriageVerdict
    final_payout: Decimal
    currency: str | None = None
    adjuster_status: Literal["pending", "confirmed", "overridden"] = "pending"
    final_verdict: AdjusterVerdict | TriageVerdict | None = None
    doc_counts: dict[str, int] = Field(default_factory=dict)
    created_at: datetime


class CustomerDocumentInfo(BaseModel):
    doc_key: str
    category: DocCategory
    filename: str


class CustomerClaimSummary(BaseModel):
    claim_id: str
    policy_id: str
    policy_number: str | None = None
    status_label: str
    verdict: AdjusterVerdict | TriageVerdict | None = None
    final_payout: Decimal | None = None
    currency: str | None = None
    doc_counts: dict[str, int] = Field(default_factory=dict)
    documents: list[CustomerDocumentInfo] = Field(default_factory=list)
    missing_or_flagged_items: list[str] = Field(default_factory=list)
    adjuster_note: str | None = None
    created_at: datetime
