# SPEC.md — ClaimDesk (OPD Claim Triage MVP)

**ClaimDesk** is a local-first, human-in-the-loop **Outpatient (OPD) medical reimbursement** platform for health insurance agencies and their policyholders.

- **Customers** register, save one or more Policy PDFs on their account, and file OPD claims by selecting **1 saved policy** and dropping a **folder or multiple files** (prescriptions and bills).
- **Gemini (`gemini-4-hydrogen`)** automatically classifies/segregates each uploaded file (`prescription`, `bill`, `other`) and extracts structured fields with **verbatim citations and page numbers**.
- A **deterministic Python rule engine** evaluates all **6 OPD checks**, computes exact reimbursement math, and routes each claim (`Fast-Track Approve`, `Request More Info`, `Escalate to Adjuster`) for a **Claims Adjuster** to review and **Confirm** or **Override**.

---

## Scope

### In Scope (Local MVP)
- **Two user roles:**
  - **Customer (Policyholder):** Real registration (`full_name`, `username`, `password`) and login stored in local SQLite with PBKDF2-SHA256 hashed passwords and HMAC-signed HTTP-only session cookies.
  - **Reviewer (Claims Adjuster):** Single default adjuster login configured via `.env` (`reviewer` / `reviewer123`).
- **Policy Management (Customer):** Customers can upload and save 1 or more Policy PDFs under **My Policies**. Gemini extracts policy terms + citations; ClaimDesk stores both the PDF and extracted fields in SQLite.
- **Claim Submission (Customer):** 1 Claim = 1 selected saved policy + 1 or more uploaded visit files (folder drop or multi-file select; PDF, PNG, JPEG, WebP; max 8 MB/file, 24 MB total). Gemini automatically segregates files into `prescription`, `bill`, or `other` and extracts structured fields.
- **Deterministic 6-Check Rule Engine:** Pure Python (`decimal.Decimal`, ISO-8601 dates) evaluating all 6 checks across the selected policy and all segregated prescriptions and bills.
- **Two Clean Dashboards (Vanilla HTML + 1 CSS file + minimal JS):**
  - **Customer Dashboard:** Top bar, **My Policies** (add/preview/delete saved policies), **My Claims** (`+ New Claim` modal + status tracker showing `Under Review` while pending—never exposing internal AI triage flags before adjuster adjudication—and final decision + payout/note once adjudicated).
  - **Reviewer Dashboard:** Top bar, **Claims Queue** (4-stat clickable KPI strip, `All / Pending / Reviewed` filter, search), and **Split-Screen Review Workbench** (Left: segregated document tabs + inline preview via backend proxy; Right: Payout Breakdown, 6 expandable rule cards with verbatim citations, Confirm/Override + note).
- **Local Persistence Only:** SQLite database + local blob directory (`.local_data/`) behind a clean `app/storage/` interface.
- **Compliance & Hygiene:** Never log raw document text, full Gemini outputs, or patient PII; never commit real keys in `.env.example`.

### Out of Scope (MVP)
- Cloud Run / GCP adapters (GCS, Firestore, Dockerfile).
- Hardcoded demo scenarios (`approve`/`needs_info`/`escalate`), synthetic `system_policies/` or `member_records/` catalogs, preflight dry-run checks, PDF adjudication report downloads, assisted adjuster uploads, or member-admin CRUD modals.
- Automated test suite (`pytest`) and linter (`ruff`).
- Inpatient/hospitalization claims, ICD/CPT coding, Coordination of Benefits across multiple policies in a single claim, live insurer APIs, or model training.

---

## Architecture

1. **Auth & Session:** PBKDF2-SHA256 password hashing for registered customers; default reviewer credentials from `.env`; HMAC-signed HTTP-only cookie (`opd_session`).
2. **Policy Save:** `POST /api/policies` saves the Policy PDF blob, calls Gemini (`gemini-4-hydrogen`) to extract `PolicyExtraction` with citations, and stores the policy record under the customer in SQLite.
3. **Claim Upload & AI Segregation:** `POST /api/claims` accepts `policy_id` + `files[]` (folder/multi-file upload), saves blobs to `.local_data/blobs/<claim_id>/`, and runs parallel Gemini calls:
   - Classify each file as `prescription`, `bill`, or `other`.
   - Extract `PrescriptionExtraction` for each prescription and `BillExtraction` for each bill with `{ value, status: "found"|"missing"|"illegible", source_quote, page_number }`.
4. **Deterministic Evaluation:** Pure Python rule engine (`app/rules/engine.py`) runs all 6 checks, computes payout breakdown, aggregates the verdict, and saves the `ClaimRecord` in SQLite.
5. **Adjudication:** Reviewer inspects segregated documents (via authenticated backend preview proxy), rule checks, and citations, then saves `Confirm` or `Override` + note via `PATCH /api/claims/{claim_id}/decision`.

---

## Extraction Schemas

Every extracted field uses:
`{ value, status: "found" | "missing" | "illegible", source_quote, page_number }`

- **Policy:** `policy_number`, `insured_name`, `policy_start_date`, `policy_end_date`, `waiting_period_days`, `opd_covered`, `copay_percentage`, `opd_sublimit`, `currency`.
- **Prescription:** `patient_name`, `doctor_name`, `prescription_date`, `doctor_signature_present`, `prescribed_medicines[]` (`name`, `dosage`, `quantity`).
- **Bill:** `invoice_number`, `vendor_name`, `patient_name`, `bill_date`, `currency`, `line_items[]` (`description`, `item_type: medicine|consultation|consumable|other`, `quantity`, `unit_price`, `line_total`), `discount_amount`, `tax_amount`, `total_amount`.

---

## 6 Deterministic Checks

**Precedence:** `Escalate to Adjuster` > `Request More Info` > `Fast-Track Approve` *(all 6 rules always execute and return).*

| # | Check | Rule | `NEEDS_INFO` | `ESCALATE` |
|---|---|---|---|---|
| 1 | Policy & Waiting Period | `start <= bill_date <= end`, `bill_date >= start + waiting_days`, `opd_covered == true` | Missing/illegible dates, waiting period, or no bill | Inactive, expired, OPD uncovered, or inside waiting period |
| 2 | Bill Math | `qty * unit_price ≈ line_total`; `sum - discount + tax ≈ total` (`<= 1.00` tolerance) | Missing/illegible amounts or no bill | Discrepancy `> 1.00` |
| 3 | Date Alignment | Each bill dated `prescription_date <= bill_date <= prescription_date + 7 days` against a valid prescription | Missing/illegible dates or missing Rx/bill | Bill before prescription or `> 7` days after |
| 4 | Medicine Match | Each billed medicine matches a prescribed medicine with `billed_qty <= prescribed_qty` (partial fills OK; consumables excluded) | Illegible medicine line or missing Rx/bill | Unprescribed item, `billed_qty > prescribed_qty`, or brand/generic substitution |
| 5 | Mandatory Details | `doctor_signature_present == true`, `invoice_number`, `doctor_name`, `vendor_name`, matching `patient_name` | Missing/illegible signature or required field | Clear `patient_name` mismatch |
| 6 | Payout Math | `eligible = sum(verified covered)` → `after_copay = eligible * (1 - copay%/100)` → `min(after_copay, opd_sublimit)` | Missing/illegible financial field | Currency mismatch |

---

## API Endpoints

### Auth
- `POST /api/auth/register` — Register a new customer (`full_name`, `username`, `password`) and set session cookie.
- `POST /api/auth/login` — Sign in as a registered customer or default reviewer.
- `POST /api/auth/logout` — Clear session cookie.
- `GET /api/auth/me` — Return current authenticated user session.

### Customer Policies
- `GET /api/policies` — List the logged-in customer's saved policies.
- `POST /api/policies` — Upload a Policy PDF (`file`), extract terms via Gemini, save to SQLite.
- `GET /api/policies/{policy_id}/document` — Preview saved Policy PDF (owner or reviewer).
- `DELETE /api/policies/{policy_id}` — Remove a saved policy belonging to the logged-in customer.

### Claims
- `POST /api/claims` — Customer submits a claim (`policy_id` + `files[]`); Gemini segregates & extracts, rule engine evaluates, saves to SQLite.
- `GET /api/my-claims` — Customer lists their own claims (hides internal AI flags until adjudicated).
- `GET /api/claims` — Reviewer lists all claims for the queue.
- `GET /api/claims/{claim_id}` — Reviewer fetches full `ClaimRecord` (documents, extractions, rules, payout, decision).
- `GET /api/claims/{claim_id}/documents/{doc_key}` — Preview any segregated claim document (or attached policy) via backend proxy (owning customer or reviewer).
- `POST /api/claims/{claim_id}/documents` — Owning customer uploads additional files when a claim is in `Request More Info`, re-running extraction, forensics, and rule checks and returning the claim to `Under Review`.
- `GET /api/claims/{claim_id}/report` — Reviewer downloads a PDF Adjudication Report for the claim.
- `PATCH /api/claims/{claim_id}/decision` — Reviewer saves final decision (`Approved` with optional adjusted partial payout, `Request More Info`, `Rejected` with required reason); `Approved` and `Rejected` are permanently locked.
- `WS /api/assistant/live` — Reviewer-only real-time multilingual Gemini Live Voice Copilot (`gemini-live-1`) with hands-free navigation, claim lookup, report export, and confirmed decision tools.

### Health
- `GET /api/health` — Returns status, storage backend, and configured Gemini model.
