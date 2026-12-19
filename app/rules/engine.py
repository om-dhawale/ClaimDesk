"""Deterministic 6-check OPD claim triage rule engine.

Invariant: Zero imports from FastAPI, Gemini, GCS, or Firestore.
All money/percentages use ``decimal.Decimal`` and dates use ISO-8601 ``YYYY-MM-DD``.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.models import (
    BillExtraction,
    Citation,
    ExtractedField,
    MedicineMatchResult,
    PayoutBreakdown,
    PolicyExtraction,
    PrescriptionExtraction,
    RuleOutcome,
    RuleResult,
    TriageVerdict,
)

TWO_DP = Decimal("0.01")
ZERO = Decimal("0.00")

_NOISE_TOKENS = frozenset(
    {
        "tab",
        "tabs",
        "tablet",
        "tablets",
        "cap",
        "caps",
        "capsule",
        "capsules",
        "syp",
        "syrup",
        "inj",
        "injection",
        "drop",
        "drops",
        "oint",
        "ointment",
        "gel",
        "cream",
        "strip",
        "pack",
        "bottle",
        "of",
        "mg",
        "ml",
        "mcg",
        "gm",
        "g",
        "iu",
    }
)


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _to_decimal(field: ExtractedField[Decimal]) -> Decimal | None:
    if field.status != "found" or field.value is None:
        return None
    if isinstance(field.value, Decimal):
        return field.value
    try:
        return Decimal(str(field.value))
    except InvalidOperation:
        return None


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def _cite(doc_type: str, field_name: str, field: ExtractedField) -> Citation:
    return Citation(
        doc_type=doc_type,  # type: ignore[arg-type]
        field=field_name,
        source_quote=field.source_quote,
        page_number=field.page_number,
    )


def _normalize_text(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _medicine_tokens(name: str) -> tuple[str, set[str]]:
    raw = _normalize_text(name)
    # Separate attached units like "625mg" -> "625 mg" before filtering noise tokens
    raw = re.sub(r"\b(\d+(?:\.\d+)?)(mg|ml|mcg|gm|g|iu)\b", r"\1 \2", raw)
    # Remove trailing pack counts like "10s" or "15s"
    parts = [p for p in raw.split() if not re.fullmatch(r"\d+s", p)]
    core = {p for p in parts if p not in _NOISE_TOKENS and not p.isdigit()}
    normalized = " ".join(parts)
    return normalized, core or set(parts)


def _strength_tokens(name: str) -> set[str]:
    cleaned = name.lower()
    # Extract numbers attached to mg/ml/mcg/g or standalone strength numbers >= 10
    nums = set(re.findall(r"\b(\d+(?:\.\d+)?)\s*(?:mg|ml|mcg|gm|g)\b", cleaned))
    if not nums:
        nums = set(re.findall(r"\b(\d{2,4})\b", cleaned))
    return nums


def _names_compatible(a: str, b: str) -> bool:
    norm_a = _normalize_text(a)
    norm_b = _normalize_text(b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    tokens_a = norm_a.split()
    tokens_b = norm_b.split()
    if tokens_a[-1] != tokens_b[-1]:
        return False
    # Allow abbreviated first name: "R. Sharma" vs "Rahul Sharma"
    first_a, first_b = tokens_a[0], tokens_b[0]
    if first_a == first_b:
        return True
    if (len(first_a) == 1 and first_b.startswith(first_a)) or (
        len(first_b) == 1 and first_a.startswith(first_b)
    ):
        return True
    return False


def _doc_label(prefix: str, idx: int, total: int) -> str:
    return prefix if total == 1 else f"{prefix}_{idx}"


def _human_doc(label: str) -> str:
    if label == "policy":
        return "Policy"
    if label == "prescription":
        return "Prescription"
    if label == "bill":
        return "Bill"
    if label.startswith("prescription_"):
        return f"Prescription {label.split('_', 1)[1]}"
    if label.startswith("bill_"):
        return f"Bill {label.split('_', 1)[1]}"
    return label.replace("_", " ").title()


def _match_medicines(
    prescriptions: list[PrescriptionExtraction],
    bills: list[BillExtraction],
    equivalence_hints: dict[str, tuple[str, str]] | None = None,
) -> list[MedicineMatchResult]:
    """Match billed medicine line items to prescribed medicines deterministically.

    ``equivalence_hints`` optionally maps normalized billed name ->
    ``(prescribed_name, reason)`` when an external hint suggests a brand/generic
    equivalence that still requires human adjuster review (ESCALATE).
    """
    hints = {_normalize_text(k): v for k, v in (equivalence_hints or {}).items()}
    rx_entries: list[tuple[str, str, set[str], set[str], Decimal | None, bool]] = []
    for prescription in prescriptions:
        for med in prescription.prescribed_medicines:
            if med.name.status == "illegible" or not med.name.value:
                rx_entries.append(("", "", set(), set(), _to_decimal(med.quantity), True))
                continue
            norm, core = _medicine_tokens(med.name.value)
            rx_entries.append(
                (
                    med.name.value,
                    norm,
                    core,
                    _strength_tokens(med.name.value),
                    _to_decimal(med.quantity),
                    False,
                )
            )

    matches: list[MedicineMatchResult] = []
    for bill in bills:
        for item in bill.line_items:
            if item.item_type != "medicine":
                continue
            billed_qty = _to_decimal(item.quantity)
            if item.description.status != "found" or not item.description.value:
                matches.append(
                    MedicineMatchResult(
                        billed_item=item.description.value or "[illegible item]",
                        billed_qty=billed_qty,
                        match_type="illegible",
                        reason="Billed medicine line item is missing or illegible.",
                    )
                )
                continue

            billed_name = item.description.value
            b_norm, b_core = _medicine_tokens(billed_name)
            b_strength = _strength_tokens(billed_name)

            matched_entry = None
            match_type = "unmatched"
            for rx_name, rx_norm, rx_core, rx_strength, rx_qty, is_illegible in rx_entries:
                if is_illegible:
                    continue
                if _normalize_text(billed_name) == _normalize_text(rx_name):
                    matched_entry = (rx_name, rx_qty)
                    match_type = "exact"
                    break
                if b_norm == rx_norm or (
                    b_core
                    and rx_core
                    and (b_core == rx_core or b_core.issubset(rx_core) or rx_core.issubset(b_core))
                ):
                    if not b_strength or not rx_strength or b_strength == rx_strength:
                        matched_entry = (rx_name, rx_qty)
                        match_type = "normalized"
                        break

            if matched_entry is not None:
                rx_name, rx_qty = matched_entry
                if billed_qty is not None and rx_qty is not None and billed_qty > rx_qty:
                    reason = f"Billed qty ({billed_qty}) exceeds prescribed qty ({rx_qty})."
                elif billed_qty is not None and rx_qty is not None and billed_qty < rx_qty:
                    reason = f"Partial fill accepted ({billed_qty} of {rx_qty} prescribed)."
                else:
                    reason = "Matched prescribed medicine."
                matches.append(
                    MedicineMatchResult(
                        billed_item=billed_name,
                        prescribed_item=rx_name,
                        billed_qty=billed_qty,
                        prescribed_qty=rx_qty,
                        match_type=match_type,  # type: ignore[arg-type]
                        reason=reason,
                    )
                )
                continue

            # Check optional brand/generic equivalence hint
            hint = hints.get(_normalize_text(billed_name))
            if hint is not None:
                rx_name, reason = hint
                matches.append(
                    MedicineMatchResult(
                        billed_item=billed_name,
                        prescribed_item=rx_name,
                        billed_qty=billed_qty,
                        match_type="brand_generic_equiv",
                        reason=f"Possible brand/generic substitution — review required: {reason}",
                    )
                )
                continue

            matches.append(
                MedicineMatchResult(
                    billed_item=billed_name,
                    billed_qty=billed_qty,
                    match_type="unmatched",
                    reason="No matching medicine found on doctor's prescription.",
                )
            )

    return matches


def _check_policy_waiting_period(
    policy: PolicyExtraction, bills: list[BillExtraction]
) -> RuleResult:
    citations = [
        _cite("policy", "policy_start_date", policy.policy_start_date),
        _cite("policy", "policy_end_date", policy.policy_end_date),
        _cite("policy", "waiting_period_days", policy.waiting_period_days),
        _cite("policy", "opd_covered", policy.opd_covered),
    ]
    for idx, bill in enumerate(bills, start=1):
        citations.append(_cite(_doc_label("bill", idx, len(bills)), "bill_date", bill.bill_date))

    missing_or_illegible: list[str] = []
    start_dt = (
        _parse_iso_date(policy.policy_start_date.value)
        if policy.policy_start_date.status == "found"
        else None
    )
    end_dt = (
        _parse_iso_date(policy.policy_end_date.value)
        if policy.policy_end_date.status == "found"
        else None
    )
    bill_dates: list[tuple[str, date | None]] = []
    for idx, bill in enumerate(bills, start=1):
        label = _doc_label("bill", idx, len(bills))
        b_dt = _parse_iso_date(bill.bill_date.value) if bill.bill_date.status == "found" else None
        bill_dates.append((label, b_dt))
        if b_dt is None:
            missing_or_illegible.append(f"{_human_doc(label)} date ({bill.bill_date.status})")

    if start_dt is None:
        missing_or_illegible.append(f"Policy start date ({policy.policy_start_date.status})")
    if end_dt is None:
        missing_or_illegible.append(f"Policy end date ({policy.policy_end_date.status})")
    if policy.waiting_period_days.status != "found" or policy.waiting_period_days.value is None:
        missing_or_illegible.append(f"Waiting period ({policy.waiting_period_days.status})")
    if policy.opd_covered.status != "found" or policy.opd_covered.value is None:
        missing_or_illegible.append(f"OPD coverage status ({policy.opd_covered.status})")

    if missing_or_illegible:
        return RuleResult(
            rule_id="policy_waiting_period",
            rule_number=1,
            name="Policy Active & Waiting Period",
            outcome="NEEDS_INFO",
            summary="Required policy coverage or bill date information is missing or illegible.",
            details=[f"Unreadable/missing: {', '.join(missing_or_illegible)}"],
            citations=citations,
        )

    assert start_dt and end_dt
    waiting_days = policy.waiting_period_days.value
    assert waiting_days is not None
    waiting_end_dt = start_dt + timedelta(days=waiting_days)
    issues: list[str] = []

    if not policy.opd_covered.value:
        issues.append("Policy explicitly indicates OPD coverage is not included.")
    for label, bill_dt in bill_dates:
        assert bill_dt is not None
        h_label = _human_doc(label)
        if bill_dt < start_dt or bill_dt > end_dt:
            issues.append(
                f"{h_label} date ({bill_dt.isoformat()}) is outside the active policy period "
                f"({start_dt.isoformat()} to {end_dt.isoformat()})."
            )
        elif bill_dt < waiting_end_dt:
            issues.append(
                f"{h_label} date ({bill_dt.isoformat()}) falls within the {waiting_days}-day "
                f"waiting period (eligible from {waiting_end_dt.isoformat()})."
            )

    if issues:
        return RuleResult(
            rule_id="policy_waiting_period",
            rule_number=1,
            name="Policy Active & Waiting Period",
            outcome="ESCALATE",
            summary=issues[0],
            details=issues,
            citations=citations,
        )

    dates_str = ", ".join(b_dt.isoformat() for _, b_dt in bill_dates if b_dt)
    return RuleResult(
        rule_id="policy_waiting_period",
        rule_number=1,
        name="Policy Active & Waiting Period",
        outcome="PASS",
        summary=f"Policy active and past {waiting_days}-day waiting period on {dates_str}.",
        details=[
            f"Coverage period: {start_dt.isoformat()} to {end_dt.isoformat()}",
            f"Waiting period ended: {waiting_end_dt.isoformat()}",
        ],
        citations=citations,
    )


def _check_bill_math(bills: list[BillExtraction], tolerance: Decimal) -> RuleResult:
    citations: list[Citation] = []
    missing: list[str] = []
    discrepancies: list[str] = []
    summaries: list[str] = []

    for b_idx, bill in enumerate(bills, start=1):
        b_label = _doc_label("bill", b_idx, len(bills))
        h_bill = _human_doc(b_label)
        citations.append(_cite(b_label, "total_amount", bill.total_amount))
        line_sum = ZERO
        bill_missing = False

        if not bill.line_items:
            missing.append(f"{h_bill}: no line items found")
            bill_missing = True

        for idx, item in enumerate(bill.line_items, start=1):
            label = item.description.value or f"Line {idx}"
            qty = _to_decimal(item.quantity)
            unit = _to_decimal(item.unit_price)
            line_total = _to_decimal(item.line_total)
            citations.append(_cite(b_label, f"line_items[{idx}].line_total", item.line_total))

            if qty is None or unit is None or line_total is None:
                missing.append(f"{h_bill} — {label}: missing quantity, unit price, or line total")
                bill_missing = True
                continue

            expected_line = _q2(qty * unit)
            diff = abs(expected_line - _q2(line_total))
            if diff > tolerance:
                discrepancies.append(
                    f"{h_bill} — {label}: {qty} x {unit} = {expected_line}, "
                    f"but billed {_q2(line_total)} (difference {diff})."
                )
            line_sum += _q2(line_total)

        discount = (
            _to_decimal(bill.discount_amount) if bill.discount_amount.status == "found" else ZERO
        )
        tax = _to_decimal(bill.tax_amount) if bill.tax_amount.status == "found" else ZERO
        if bill.discount_amount.status == "illegible":
            missing.append(f"{h_bill}: discount amount is unreadable")
            bill_missing = True
        if bill.tax_amount.status == "illegible":
            missing.append(f"{h_bill}: tax amount is unreadable")
            bill_missing = True

        total = _to_decimal(bill.total_amount)
        if total is None:
            missing.append(f"{h_bill}: grand total is {bill.total_amount.status}")
            bill_missing = True

        if not bill_missing and total is not None and discount is not None and tax is not None:
            expected_total = _q2(line_sum - discount + tax)
            total_diff = abs(expected_total - _q2(total))
            if total_diff > tolerance:
                discrepancies.append(
                    f"{h_bill} total mismatch: line items add up to {expected_total}, "
                    f"but billed {_q2(total)} (difference {total_diff})."
                )
            else:
                summaries.append(
                    f"{h_bill}: expected {expected_total}, billed {_q2(total)} (diff {total_diff})"
                )

    if discrepancies:
        return RuleResult(
            rule_id="bill_math",
            rule_number=2,
            name="Bill Math Verification",
            outcome="ESCALATE",
            summary=discrepancies[0],
            details=discrepancies,
            citations=citations,
        )

    if missing:
        return RuleResult(
            rule_id="bill_math",
            rule_number=2,
            name="Bill Math Verification",
            outcome="NEEDS_INFO",
            summary="Missing or illegible amounts prevent verifying bill arithmetic.",
            details=missing,
            citations=citations,
        )

    return RuleResult(
        rule_id="bill_math",
        rule_number=2,
        name="Bill Math Verification",
        outcome="PASS",
        summary=f"All {len(bills)} bill(s) add up within tolerance (<= {_q2(tolerance)}).",
        details=summaries,
        citations=citations,
    )


def _check_date_alignment(
    prescriptions: list[PrescriptionExtraction],
    bills: list[BillExtraction],
    max_days: int,
) -> RuleResult:
    citations: list[Citation] = []
    rx_dates: list[tuple[str, date]] = []
    missing: list[str] = []

    for idx, rx in enumerate(prescriptions, start=1):
        label = _doc_label("prescription", idx, len(prescriptions))
        citations.append(_cite(label, "prescription_date", rx.prescription_date))
        dt = (
            _parse_iso_date(rx.prescription_date.value)
            if rx.prescription_date.status == "found"
            else None
        )
        if dt is None:
            missing.append(f"{_human_doc(label)} date ({rx.prescription_date.status})")
        else:
            rx_dates.append((_human_doc(label), dt))

    bill_dates: list[tuple[str, date | None]] = []
    for idx, bill in enumerate(bills, start=1):
        label = _doc_label("bill", idx, len(bills))
        citations.append(_cite(label, "bill_date", bill.bill_date))
        dt = _parse_iso_date(bill.bill_date.value) if bill.bill_date.status == "found" else None
        bill_dates.append((_human_doc(label), dt))
        if dt is None:
            missing.append(f"{_human_doc(label)} date ({bill.bill_date.status})")

    if not rx_dates or any(dt is None for _, dt in bill_dates):
        return RuleResult(
            rule_id="date_alignment",
            rule_number=3,
            name="Prescription & Bill Date Alignment",
            outcome="NEEDS_INFO",
            summary="Prescription or bill date is missing or illegible.",
            details=missing,
            citations=citations,
        )

    escalations: list[str] = []
    details: list[str] = []
    for b_label, bill_dt in bill_dates:
        assert bill_dt is not None
        deltas = [(rx_label, rx_dt, (bill_dt - rx_dt).days) for rx_label, rx_dt in rx_dates]
        valid = [(rl, rd, d) for rl, rd, d in deltas if 0 <= d <= max_days]
        if valid:
            best_rl, best_rd, best_d = min(valid, key=lambda x: x[2])
            details.append(
                f"{b_label} ({bill_dt.isoformat()}) is {best_d} day(s) after "
                f"{best_rl} ({best_rd.isoformat()})."
            )
            continue

        # No prescription within [0, max_days]
        non_negative = [(rl, rd, d) for rl, rd, d in deltas if d >= 0]
        if non_negative:
            nearest_rl, nearest_rd, nearest_d = min(non_negative, key=lambda x: x[2])
            escalations.append(
                f"{b_label} date ({bill_dt.isoformat()}) is {nearest_d} days after "
                f"{nearest_rl} ({nearest_rd.isoformat()}) (max window: {max_days} days)."
            )
        else:
            nearest_rl, nearest_rd, nearest_d = max(deltas, key=lambda x: x[2])
            escalations.append(
                f"{b_label} date ({bill_dt.isoformat()}) is {abs(nearest_d)} day(s) before "
                f"{nearest_rl} ({nearest_rd.isoformat()})."
            )

    if escalations:
        return RuleResult(
            rule_id="date_alignment",
            rule_number=3,
            name="Prescription & Bill Date Alignment",
            outcome="ESCALATE",
            summary=escalations[0],
            details=escalations + details,
            citations=citations,
        )

    return RuleResult(
        rule_id="date_alignment",
        rule_number=3,
        name="Prescription & Bill Date Alignment",
        outcome="PASS",
        summary=f"All {len(bills)} bill(s) fall within {max_days}-day prescription window.",
        details=details,
        citations=citations,
    )


def _check_medicine_match(
    prescriptions: list[PrescriptionExtraction],
    bills: list[BillExtraction],
    matches: list[MedicineMatchResult],
) -> RuleResult:
    citations: list[Citation] = []
    for r_idx, rx in enumerate(prescriptions, start=1):
        r_label = _doc_label("prescription", r_idx, len(prescriptions))
        for i, m in enumerate(rx.prescribed_medicines):
            citations.append(_cite(r_label, f"prescribed_medicines[{i + 1}]", m.name))
    for b_idx, bill in enumerate(bills, start=1):
        b_label = _doc_label("bill", b_idx, len(bills))
        for i, it in enumerate(bill.line_items):
            if it.item_type == "medicine":
                citations.append(_cite(b_label, f"line_items[{i + 1}]", it.description))

    escalate_reasons: list[str] = []
    needs_info_reasons: list[str] = []

    if any(
        m.name.status == "illegible"
        for rx in prescriptions
        for m in rx.prescribed_medicines
    ):
        needs_info_reasons.append(
            "One or more prescribed medicine lines on a prescription are illegible."
        )

    for m in matches:
        if m.match_type == "unmatched":
            escalate_reasons.append(f"Unprescribed item billed: {m.billed_item} ({m.reason})")
        elif m.match_type == "brand_generic_equiv":
            escalate_reasons.append(
                f"Substitution review needed: {m.billed_item} vs {m.prescribed_item}"
            )
        elif m.match_type == "illegible":
            needs_info_reasons.append(f"Illegible billed medicine line: {m.billed_item}")
        elif (
            m.billed_qty is not None
            and m.prescribed_qty is not None
            and m.billed_qty > m.prescribed_qty
        ):
            escalate_reasons.append(
                f"Over-quantity billed for {m.billed_item}: "
                f"billed {m.billed_qty} > prescribed {m.prescribed_qty}."
            )

    if escalate_reasons:
        return RuleResult(
            rule_id="medicine_match",
            rule_number=4,
            name="Prescribed vs. Billed Medicine Match",
            outcome="ESCALATE",
            summary=escalate_reasons[0],
            details=escalate_reasons + needs_info_reasons,
            citations=citations,
        )

    if needs_info_reasons:
        return RuleResult(
            rule_id="medicine_match",
            rule_number=4,
            name="Prescribed vs. Billed Medicine Match",
            outcome="NEEDS_INFO",
            summary=needs_info_reasons[0],
            details=needs_info_reasons,
            citations=citations,
        )

    consumables = [
        it.description.value or "consumable"
        for bill in bills
        for it in bill.line_items
        if it.item_type in ("consumable", "other")
    ]
    details = [f"{m.billed_item} -> {m.prescribed_item}: {m.reason}" for m in matches]
    if consumables:
        details.append(f"Excluded non-covered items: {', '.join(consumables)}")

    return RuleResult(
        rule_id="medicine_match",
        rule_number=4,
        name="Prescribed vs. Billed Medicine Match",
        outcome="PASS",
        summary=f"All {len(matches)} billed medicine line(s) match the prescription(s).",
        details=details or ["No medicine items billed; consultation/covered fees only."],
        citations=citations,
    )


def _check_mandatory_details(
    policy: PolicyExtraction,
    prescriptions: list[PrescriptionExtraction],
    bills: list[BillExtraction],
) -> RuleResult:
    citations: list[Citation] = [_cite("policy", "insured_name", policy.insured_name)]
    needs_info: list[str] = []
    escalate: list[str] = []
    names: list[tuple[str, str]] = []

    if policy.insured_name.status != "found" or not (policy.insured_name.value or "").strip():
        needs_info.append(f"Policyholder name on Policy is {policy.insured_name.status}.")
    else:
        names.append(("Policy", policy.insured_name.value.strip()))

    rx_doctors: list[str] = []
    for idx, rx in enumerate(prescriptions, start=1):
        r_label = _doc_label("prescription", idx, len(prescriptions))
        h_rx = _human_doc(r_label)
        citations.extend(
            [
                _cite(r_label, "doctor_signature_present", rx.doctor_signature_present),
                _cite(r_label, "doctor_name", rx.doctor_name),
                _cite(r_label, "patient_name", rx.patient_name),
            ]
        )
        sig = rx.doctor_signature_present
        if sig.status != "found" or sig.value is not True:
            needs_info.append(
                f"Doctor's signature is missing or unreadable on {h_rx}."
                if sig.status != "found" or sig.value is None
                else f"Doctor's signature is missing on {h_rx}."
            )
        if rx.doctor_name.status != "found" or not (rx.doctor_name.value or "").strip():
            needs_info.append(f"Doctor's name is {rx.doctor_name.status} on {h_rx}.")
        else:
            rx_doctors.append(rx.doctor_name.value.strip())
        if rx.patient_name.status != "found" or not (rx.patient_name.value or "").strip():
            needs_info.append(f"Name on {h_rx} is {rx.patient_name.status}.")
        else:
            names.append((h_rx, rx.patient_name.value.strip()))

    bill_invoices: list[str] = []
    for idx, bill in enumerate(bills, start=1):
        b_label = _doc_label("bill", idx, len(bills))
        h_bill = _human_doc(b_label)
        citations.extend(
            [
                _cite(b_label, "invoice_number", bill.invoice_number),
                _cite(b_label, "vendor_name", bill.vendor_name),
                _cite(b_label, "patient_name", bill.patient_name),
            ]
        )
        if bill.invoice_number.status != "found" or not (bill.invoice_number.value or "").strip():
            needs_info.append(f"Invoice number is {bill.invoice_number.status} on {h_bill}.")
        else:
            bill_invoices.append(bill.invoice_number.value.strip())
        if bill.vendor_name.status != "found" or not (bill.vendor_name.value or "").strip():
            needs_info.append(f"Pharmacy or clinic name is {bill.vendor_name.status} on {h_bill}.")
        if bill.patient_name.status != "found" or not (bill.patient_name.value or "").strip():
            needs_info.append(f"Name on {h_bill} is {bill.patient_name.status}.")
        else:
            names.append((h_bill, bill.patient_name.value.strip()))

    if len(names) >= 2:
        ref_label, ref_name = names[0]
        for label, other_name in names[1:]:
            if not _names_compatible(ref_name, other_name):
                escalate.append(
                    f"Name mismatch: {ref_label} ('{ref_name}') does not match "
                    f"{label} ('{other_name}')."
                )

    if escalate:
        return RuleResult(
            rule_id="mandatory_details",
            rule_number=5,
            name="Mandatory Document Details",
            outcome="ESCALATE",
            summary=escalate[0],
            details=escalate + needs_info,
            citations=citations,
        )

    if needs_info:
        return RuleResult(
            rule_id="mandatory_details",
            rule_number=5,
            name="Mandatory Document Details",
            outcome="NEEDS_INFO",
            summary=needs_info[0],
            details=needs_info,
            citations=citations,
        )

    return RuleResult(
        rule_id="mandatory_details",
        rule_number=5,
        name="Mandatory Document Details",
        outcome="PASS",
        summary="Doctor signature, invoice number, provider names, and patient identity verified.",
        details=[
            f"Invoice(s): {', '.join(bill_invoices)}",
            f"Doctor(s): {', '.join(rx_doctors)}",
        ],
        citations=citations,
    )


def _check_payout_math(
    policy: PolicyExtraction,
    bills: list[BillExtraction],
    matches: list[MedicineMatchResult],
) -> tuple[RuleResult, PayoutBreakdown]:
    citations: list[Citation] = [
        _cite("policy", "copay_percentage", policy.copay_percentage),
        _cite("policy", "opd_sublimit", policy.opd_sublimit),
        _cite("policy", "currency", policy.currency),
    ]
    bill_currencies: list[tuple[str, str]] = []
    total_billed = ZERO
    for idx, bill in enumerate(bills, start=1):
        b_label = _doc_label("bill", idx, len(bills))
        citations.append(_cite(b_label, "currency", bill.currency))
        b_curr = (
            (bill.currency.value or "").strip().upper()
            if bill.currency.status == "found"
            else None
        )
        if b_curr:
            bill_currencies.append((b_label, b_curr))
        total_billed += _to_decimal(bill.total_amount) or ZERO

    policy_curr = (
        (policy.currency.value or "").strip().upper() if policy.currency.status == "found" else None
    )
    first_bill_curr = bill_currencies[0][1] if bill_currencies else None
    copay_pct = _to_decimal(policy.copay_percentage)
    sublimit = _to_decimal(policy.opd_sublimit)

    payout = PayoutBreakdown(
        currency=policy_curr or first_bill_curr,
        total_billed=_q2(total_billed),
        copay_percentage=copay_pct,
        opd_sublimit=_q2(sublimit) if sublimit is not None else None,
    )

    for b_label, b_curr in bill_currencies:
        if policy_curr and b_curr != policy_curr:
            return (
                RuleResult(
                    rule_id="payout_math",
                    rule_number=6,
                    name="Co-Pay & Sub-Limit Payout Calculation",
                    outcome="ESCALATE",
                    summary=(
                        f"Currency mismatch between Policy ({policy_curr}) and "
                        f"{_human_doc(b_label)} ({b_curr})."
                    ),
                    details=["Cross-currency reimbursement requires manual adjuster conversion."],
                    citations=citations,
                ),
                payout,
            )

    missing: list[str] = []
    if copay_pct is None:
        missing.append(f"Co-pay percentage ({policy.copay_percentage.status})")
    if sublimit is None:
        missing.append(f"OPD benefit cap ({policy.opd_sublimit.status})")

    verified_med_names = {
        m.billed_item
        for m in matches
        if m.match_type in ("exact", "normalized")
        and not (
            m.billed_qty is not None
            and m.prescribed_qty is not None
            and m.billed_qty > m.prescribed_qty
        )
    }

    eligible = ZERO
    excluded = ZERO
    for idx, bill in enumerate(bills, start=1):
        b_label = _doc_label("bill", idx, len(bills))
        b_eligible = ZERO
        b_excluded = ZERO
        for item in bill.line_items:
            amount = _to_decimal(item.line_total)
            if amount is None:
                missing.append(
                    f"Line total for {item.description.value or 'item'} ({_human_doc(b_label)})"
                )
                continue
            if item.item_type == "consultation":
                b_eligible += _q2(amount)
            elif (
                item.item_type == "medicine"
                and (item.description.value or "") in verified_med_names
            ):
                b_eligible += _q2(amount)
            else:
                b_excluded += _q2(amount)

        discount = (
            _to_decimal(bill.discount_amount) if bill.discount_amount.status == "found" else ZERO
        )
        tax = _to_decimal(bill.tax_amount) if bill.tax_amount.status == "found" else ZERO
        if discount is None or tax is None:
            missing.append(f"{_human_doc(b_label)} discount or tax amount is unreadable")
        elif b_eligible > ZERO and (discount > ZERO or tax > ZERO):
            gross = b_eligible + b_excluded
            if gross > ZERO:
                ratio = b_eligible / gross
                b_eligible = _q2(b_eligible - (discount * ratio) + (tax * ratio))
        else:
            b_eligible = _q2(b_eligible)

        if b_eligible < ZERO:
            b_eligible = ZERO
        eligible += b_eligible
        excluded += b_excluded

    payout.eligible_amount = _q2(eligible)
    payout.excluded_non_covered = _q2(excluded)

    if missing:
        return (
            RuleResult(
                rule_id="payout_math",
                rule_number=6,
                name="Co-Pay & Sub-Limit Payout Calculation",
                outcome="NEEDS_INFO",
                summary="Missing or illegible financial fields prevent payout calculation.",
                details=missing,
                citations=citations,
            ),
            payout,
        )

    assert copay_pct is not None and sublimit is not None
    copay_deducted = _q2(eligible * (copay_pct / Decimal("100")))
    after_copay = _q2(eligible - copay_deducted)
    sublimit_q = _q2(sublimit)
    cap_applied = after_copay > sublimit_q
    final_payout = min(after_copay, sublimit_q)

    payout.copay_deducted = copay_deducted
    payout.after_copay = after_copay
    payout.opd_sublimit = sublimit_q
    payout.sublimit_cap_applied = cap_applied
    payout.final_payout = final_payout

    curr_prefix = f"{payout.currency} " if payout.currency else ""
    details = [
        f"Eligible amount: {curr_prefix}{_q2(eligible)} (excluded: {curr_prefix}{_q2(excluded)})",
        f"Co-pay ({copay_pct}%): -{curr_prefix}{copay_deducted} -> {curr_prefix}{after_copay}",
        (
            f"OPD sub-limit cap: {curr_prefix}{sublimit_q} "
            f"({'applied' if cap_applied else 'not reached'})"
        ),
    ]
    return (
        RuleResult(
            rule_id="payout_math",
            rule_number=6,
            name="Co-Pay & Sub-Limit Payout Calculation",
            outcome="PASS",
            summary=f"Calculated payout: {curr_prefix}{final_payout}.",
            details=details,
            citations=citations,
        ),
        payout,
    )


def aggregate_verdict(rule_results: list[RuleResult]) -> TriageVerdict:
    """Enforce strict precedence: ESCALATE > NEEDS_INFO > PASS."""
    outcomes: set[RuleOutcome] = {r.outcome for r in rule_results}
    if "ESCALATE" in outcomes:
        return "Escalate to Adjuster"
    if "NEEDS_INFO" in outcomes:
        return "Request More Info"
    return "Fast-Track Approve"


def evaluate_claim(
    policy: PolicyExtraction,
    prescription: PrescriptionExtraction | None = None,
    bill: BillExtraction | None = None,
    *,
    prescriptions: list[PrescriptionExtraction] | None = None,
    bills: list[BillExtraction] | None = None,
    rx_bill_max_days: int = 7,
    math_tolerance: Decimal = Decimal("1.00"),
    equivalence_hints: dict[str, tuple[str, str]] | None = None,
) -> tuple[list[RuleResult], list[MedicineMatchResult], PayoutBreakdown, TriageVerdict]:
    """Run all 6 deterministic checks and return results, matches, payout, and verdict."""
    rx_list = (
        prescriptions
        if prescriptions is not None
        else ([prescription] if prescription is not None else [])
    )
    bill_list = (
        bills if bills is not None else ([bill] if bill is not None else [])
    )

    matches = (
        _match_medicines(rx_list, bill_list, equivalence_hints=equivalence_hints)
        if rx_list and bill_list
        else []
    )

    if bill_list:
        rule_1 = _check_policy_waiting_period(policy, bill_list)
        rule_2 = _check_bill_math(bill_list, tolerance=math_tolerance)
    else:
        rule_1 = RuleResult(
            rule_id="policy_waiting_period",
            rule_number=1,
            name="Policy Active & Waiting Period",
            outcome="NEEDS_INFO",
            summary="No bill document found in the uploaded packet to verify policy coverage dates.",
            details=["Upload at least one pharmacy or clinic bill."],
        )
        rule_2 = RuleResult(
            rule_id="bill_math",
            rule_number=2,
            name="Bill Arithmetic Verification",
            outcome="NEEDS_INFO",
            summary="No bill document found in the uploaded packet.",
            details=["Upload at least one pharmacy or clinic bill."],
        )

    if rx_list and bill_list:
        rule_3 = _check_date_alignment(rx_list, bill_list, max_days=rx_bill_max_days)
        rule_4 = _check_medicine_match(rx_list, bill_list, matches)
    else:
        missing_docs = []
        if not rx_list:
            missing_docs.append("No prescription document found in the uploaded packet.")
        if not bill_list:
            missing_docs.append("No bill document found in the uploaded packet.")
        rule_3 = RuleResult(
            rule_id="date_alignment",
            rule_number=3,
            name="Prescription-to-Bill Date Alignment",
            outcome="NEEDS_INFO",
            summary="Both a prescription and a bill are required to verify date alignment.",
            details=missing_docs,
        )
        rule_4 = RuleResult(
            rule_id="medicine_match",
            rule_number=4,
            name="Prescription-to-Bill Medicine Matching",
            outcome="NEEDS_INFO",
            summary="Both a prescription and a bill are required to verify prescribed medicines.",
            details=missing_docs,
        )

    rule_5 = _check_mandatory_details(policy, rx_list, bill_list)
    if not rx_list or not bill_list:
        extra = []
        if not rx_list:
            extra.append("No prescription document found in the uploaded packet")
        if not bill_list:
            extra.append("No bill document found in the uploaded packet")
        rule_5.details.extend(extra)
        if rule_5.outcome == "PASS":
            rule_5.outcome = "NEEDS_INFO"
            rule_5.summary = "Required claim documents are missing from the uploaded packet."

    if bill_list:
        rule_6, payout = _check_payout_math(policy, bill_list, matches)
    else:
        payout = PayoutBreakdown(
            currency=policy.currency.value if policy.currency.status == "found" else None
        )
        rule_6 = RuleResult(
            rule_id="payout_math",
            rule_number=6,
            name="Co-Pay & Sub-Limit Payout Calculation",
            outcome="NEEDS_INFO",
            summary="No bill document found to calculate reimbursement payout.",
            details=["Upload at least one pharmacy or clinic bill."],
        )

    results = [rule_1, rule_2, rule_3, rule_4, rule_5, rule_6]
    verdict = aggregate_verdict(results)
    return results, matches, payout, verdict
