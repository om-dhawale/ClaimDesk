"""Generate a clean 1-2 page PDF Adjudication Report for Claims Adjusters."""

from __future__ import annotations

import io
import textwrap
from datetime import datetime, timezone

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.models import ClaimRecord


def _fmt_money(amount, currency: str | None) -> str:
    val = f"{amount:.2f}" if amount is not None else "0.00"
    return f"{currency} {val}" if currency else val


def build_adjudication_report_pdf(claim: ClaimRecord) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    margin = 42

    def new_page() -> float:
        c.showPage()
        c.setFillColor(colors.black)
        return h - 48

    def ensure_space(y_pos: float, needed: float) -> float:
        if y_pos - needed < 48:
            return new_page()
        return y_pos

    # Header band
    c.setFillColor(colors.HexColor("#1e3a8a"))
    c.rect(0, h - 76, w, 76, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(margin, h - 34, f"ClaimDesk — Adjudication Report ({claim.claim_id})")
    c.setFont("Helvetica", 9)
    gen_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    c.drawString(
        margin,
        h - 54,
        f"Policyholder: {claim.customer_name}  |  "
        f"Submitted: {claim.created_at.strftime('%Y-%m-%d %H:%M UTC')}  |  "
        f"Generated: {gen_ts}",
    )
    c.setFillColor(colors.black)
    y = h - 100

    # --- 1. Decision & Policy Summary ---
    dec = claim.adjuster_decision
    pol = claim.extracted.policy
    p = claim.payout
    effective_payout = (
        dec.approved_payout
        if dec and dec.approved_payout is not None and dec.final_verdict in ("Approved", "Fast-Track Approve")
        else p.final_payout
    )
    decision_str = (
        f"{dec.final_verdict} ({dec.decided_at.strftime('%Y-%m-%d %H:%M UTC')})"
        if dec
        else f"Pending Adjuster Decision (Triage: {claim.verdict})"
    )

    c.setFont("Helvetica-Bold", 11)
    c.drawString(margin, y, "1. Adjudication Summary & Policy Terms")
    y -= 18

    summary_rows = [
        ("Final Decision:", decision_str),
        ("Automated Triage:", claim.verdict),
        ("Policy Number:", claim.policy_number or pol.policy_number.value or "Not extracted"),
        (
            "Policy Active Dates:",
            f"{pol.policy_start_date.value or '?'} to {pol.policy_end_date.value or '?'} "
            f"(Waiting: {pol.waiting_period_days.value if pol.waiting_period_days.value is not None else '?'} days)",
        ),
        (
            "Co-Pay / Sub-Limit:",
            f"{p.copay_percentage if p.copay_percentage is not None else '?'}% co-pay  |  "
            f"Sub-limit: {_fmt_money(p.opd_sublimit, p.currency) if p.opd_sublimit is not None else 'N/A'}",
        ),
    ]
    for label, val in summary_rows:
        y = ensure_space(y, 16)
        c.setFont("Helvetica-Bold", 9.5)
        c.drawString(margin, y, label)
        c.setFont("Helvetica", 9.5)
        c.drawString(margin + 135, y, val)
        y -= 16

    if dec and dec.note:
        y = ensure_space(y, 28)
        c.setFont("Helvetica-Bold", 9.5)
        c.drawString(margin, y, "Adjuster Note:")
        c.setFont("Helvetica", 9.5)
        for line in textwrap.wrap(dec.note, width=76):
            y = ensure_space(y, 14)
            c.drawString(margin + 135, y, line)
            y -= 14

    y -= 10

    # --- 2. Payout Breakdown ---
    y = ensure_space(y, 70)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(margin, y, "2. Reimbursement Breakdown")
    y -= 18
    payout_rows = [
        ("Total Billed:", _fmt_money(p.total_billed, p.currency)),
        ("Excluded Non-Covered:", _fmt_money(p.excluded_non_covered, p.currency)),
        ("Eligible Amount:", _fmt_money(p.eligible_amount, p.currency)),
        ("Co-Pay Deducted:", f"-{_fmt_money(p.copay_deducted, p.currency)}"),
        ("Rule Engine Payout:", _fmt_money(p.final_payout, p.currency)),
        ("Final Approved Payout:", _fmt_money(effective_payout, p.currency)),
    ]
    for label, val in payout_rows:
        y = ensure_space(y, 15)
        is_final = label == "Final Approved Payout:"
        c.setFont("Helvetica-Bold" if is_final else "Helvetica", 9.5)
        c.drawString(margin, y, label)
        c.drawString(margin + 160, y, val)
        y -= 15

    y -= 10

    # --- 3. Alerts (Authenticity & Duplicates) ---
    if claim.duplicate_invoice_alerts or claim.authenticity_alerts:
        y = ensure_space(y, 44)
        c.setFillColor(colors.HexColor("#991b1b"))
        c.setFont("Helvetica-Bold", 11)
        c.drawString(margin, y, "3. Fraud, Duplicate & Authenticity Alerts")
        c.setFillColor(colors.black)
        y -= 16
        c.setFont("Helvetica", 9)
        for alert in claim.duplicate_invoice_alerts:
            for line in textwrap.wrap(f"[Duplicate] {alert}", width=92):
                y = ensure_space(y, 14)
                c.drawString(margin + 8, y, f"- {line}")
                y -= 13
        for a in claim.authenticity_alerts:
            sig_text = "; ".join(a.signals) if a.signals else a.summary
            header = f"[Authenticity - {a.risk_level.upper()}] {a.filename}: {sig_text}"
            for line in textwrap.wrap(header, width=92):
                y = ensure_space(y, 14)
                c.drawString(margin + 8, y, f"- {line}")
                y -= 13
        y -= 8

    # --- 4. Deterministic Rule Checks ---
    y = ensure_space(y, 40)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(margin, y, "4. Deterministic Rule Checks (All 6 Rules)")
    y -= 18

    for r in claim.rule_results:
        y = ensure_space(y, 34)
        outcome_color = (
            colors.HexColor("#166534")
            if r.outcome == "PASS"
            else colors.HexColor("#92400e")
            if r.outcome == "NEEDS_INFO"
            else colors.HexColor("#991b1b")
        )
        c.setFont("Helvetica-Bold", 9.5)
        c.setFillColor(colors.black)
        c.drawString(margin, y, f"{r.rule_number}. {r.name}")
        c.setFillColor(outcome_color)
        c.drawRightString(w - margin, y, r.outcome)
        c.setFillColor(colors.black)
        y -= 14
        c.setFont("Helvetica", 9)
        for line in textwrap.wrap(r.summary, width=92):
            y = ensure_space(y, 13)
            c.drawString(margin + 12, y, line)
            y -= 13
        y -= 5

    # --- 5. Attached Documents ---
    y = ensure_space(y, 36)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(margin, y, "5. Claim Documents on File")
    y -= 16
    c.setFont("Helvetica", 9)
    for key, meta in claim.documents.items():
        y = ensure_space(y, 14)
        c.drawString(margin + 8, y, f"- {key}: {meta.filename} ({meta.category})")
        y -= 13

    c.save()
    return buf.getvalue()
