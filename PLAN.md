# PLAN.md — ClaimDesk Local MVP Building Plan

Clean, phase-by-phase plan to strip out legacy noise and build the **ClaimDesk** local MVP defined in `SPEC.md`.

---

## Phase 1 — Cleanup & Baseline Hygiene
- Remove obsolete out-of-scope files and directories:
  - `demo_data/`, `system_policies/`, `member_records/`
  - `scripts/generate_demo_fixtures.py`, `scripts/generate_member_records.py`
  - `app/services/demo_fixtures.py`, `app/services/policies.py`, `app/services/report.py`
  - `tests/` (pytest/ruff skipped for this MVP)
  - `static/theme.css`, `static/patient.js` (consolidate into one clean CSS + JS)
  - Reset `.local_data/` so SQLite starts fresh with the new schema.
- Clean up `.env.example` (remove the leaked `GEMINI_API_KEY`, keep `GEMINI_MODEL=gemini-4-hydrogen` and `REVIEWER_USERNAME`/`REVIEWER_PASSWORD` defaults) and trim unused dependencies (`reportlab`, `pillow`, dev test/lint groups) from `pyproject.toml`.

---

## Phase 2 — Data Models, Config & Local SQLite Storage
- **`app/config.py`:** Settings for `gemini_api_key`, `gemini_model="gemini-4-hydrogen"`, `local_data_dir`, upload limits (`8 MB` / `24 MB`), rule parameters (`7` days, `1.00` tolerance), `session_secret`, and default reviewer credentials.
- **`app/models.py`:** Clean Pydantic v2 contracts for:
  - Auth (`RegisterRequest`, `LoginRequest`, `UserSession`)
  - Saved policies (`PolicyRecord`, `PolicySummary`)
  - Extraction schemas (`ExtractedField[T]`, `PolicyExtraction`, `PrescriptionExtraction`, `BillExtraction`, `ClassifiedDocument`)
  - Claims (`ClaimRecord`, `ClaimSummary`, `PatientClaimSummary`, `RuleResult`, `PayoutBreakdown`, `AdjusterDecision`)
- **`app/auth.py`:** PBKDF2-SHA256 password hashing for registered customers, default reviewer credential verification, and HMAC-signed HTTP-only cookie helpers.
- **`app/storage/local.py` (and `base.py`):** Clean SQLite schema with 3 tables (`customers`, `policies`, `claims`) + local blob storage under `.local_data/blobs/`.

---

## Phase 3 — Gemini Classifier & Structured Extractor (`gemini-4-hydrogen`)
- **`app/services/extractor.py`:**
  - `extract_policy(data, mime_type)` → extracts `PolicyExtraction` with verbatim quotes and page numbers when a customer saves a Policy PDF.
  - `classify_and_extract_claim_files(files)` → runs parallel `google-genai` calls:
    1. Classifies each uploaded file as `prescription`, `bill`, or `other` (with a short label/confidence reason).
    2. Extracts `PrescriptionExtraction` for every `prescription` file and `BillExtraction` for every `bill` file.
  - Strict prompt rules: zero guessing, zero math/verdicts, ISO-8601 dates, explicit `missing` / `illegible` status.

---

## Phase 4 — Pure Deterministic Rule Engine
- **`app/rules/engine.py`:** Clean, focused, zero-external-import rule engine evaluating all 6 checks across 1 saved `PolicyExtraction` + `list[PrescriptionExtraction]` + `list[BillExtraction]`:
  1. Policy & Waiting Period
  2. Bill Math (`<= 1.00` tolerance)
  3. Date Alignment (`0–7` day window)
  4. Medicine Match (partial fills OK, consumables excluded, over-qty/unprescribed escalates)
  5. Mandatory Details (signature, invoice #, doctor, vendor, patient name match)
  6. Payout Math (`Decimal` co-pay then OPD sub-limit cap, currency match)
- Handle empty/missing segregated doc sets cleanly (e.g., if the folder had no prescription or no bill, affected rules return `NEEDS_INFO` with clear guidance).

---

## Phase 5 — FastAPI Backend (`app/main.py`)
- Wire clean, focused routes matching `SPEC.md`:
  - Auth: `/api/auth/register`, `/api/auth/login`, `/api/auth/logout`, `/api/auth/me`
  - Customer Policies: `GET/POST /api/policies`, `GET /api/policies/{id}/document`, `DELETE /api/policies/{id}`
  - Claims: `POST /api/claims` (`policy_id` + `files[]`), `GET /api/my-claims`, `GET /api/claims`, `GET /api/claims/{id}`, `GET /api/claims/{id}/documents/{doc_key}`, `PATCH /api/claims/{id}/decision`
  - Health: `GET /api/health`
- Strict RBAC: customers can only read/delete their own policies and view their own claims (with internal AI triage flags hidden until adjudicated); reviewers access the full queue, previews, and adjudication endpoint.

---

## Phase 6 — Clean Frontend (`static/index.html`, `static/styles.css`, `static/app.js`)
- **Shared shell:** Minimal top bar + Sign In / Register view (no demo banners or unnecessary notices).
- **Customer Dashboard:**
  - **My Policies** tab: `+ Add Policy` PDF upload, policy cards with extracted summary, preview link, delete.
  - **My Claims** tab: `+ New Claim` modal (select 1 saved policy + drop folder or multi-select files), claims status list (`Under Review` → `Approved` / `More Info Needed` / `In Specialist Review`).
- **Reviewer Dashboard:**
  - **Claims Queue:** 4-stat clickable KPI strip, `All / Pending / Reviewed` filter, search, claims list.
  - **Split-Screen Review Workbench:** Left pane with segregated document tabs (`Policy`, `Prescription 1..N`, `Bill 1..N`, `Other`) + inline PDF/image viewer; Right pane with Payout Breakdown, 6 expandable rule check cards with verbatim citations, and Confirm / Override controls.

---

## Phase 7 — Manual End-to-End Verification
- Start the local server (`uv run uvicorn app.main:app --reload --port 8080`) and manually walk through the full loop:
  1. Register a customer → upload & save a Policy PDF → verify extracted terms.
  2. Submit a claim by selecting that policy and dropping a folder/files of prescription(s) + bill(s) → verify AI segregation and `Under Review` status on the customer side.
  3. Sign in as Reviewer → inspect the queue → open the split-screen workbench → verify document previews, citations, payout math, and 6 rule checks → Confirm or Override with a note.
  4. Sign back in as Customer → verify the final adjudicated status, payout, and adjuster note appear.
