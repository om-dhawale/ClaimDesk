# ClaimDesk

**Human-in-the-loop Outpatient (OPD) Medical Reimbursement Triage & Adjudication Platform**

[![Live Demo](https://img.shields.io/badge/Live%20App-Cloud%20Run%20(asia--south1)-2563eb?style=for-the-badge&logo=googlecloud&logoColor=white)](https://claimdesk-418882518156.asia-south1.run.app/)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Gemini AI](https://img.shields.io/badge/Gemini-4%20Hydrogen%20%26%20Live%20API-8E75B2?style=for-the-badge&logo=google&logoColor=white)](https://ai.google.dev/)
[![Firestore & GCS](https://img.shields.io/badge/GCP-Firestore%20%2B%20Cloud%20Storage-4285F4?style=for-the-badge&logo=googlecloud&logoColor=white)](https://cloud.google.com/)

> **Live Deployment:** [https://claimdesk-418882518156.asia-south1.run.app/](https://claimdesk-418882518156.asia-south1.run.app/)

Health insurance claim teams cannot trust a black-box LLM to calculate payouts or approve reimbursements. **ClaimDesk** enforces a strict architectural boundary between **AI perception** (document segregation, citation-backed extraction, visual forensics, and live voice assistance) and **deterministic Python adjudication** (exact `decimal.Decimal` arithmetic, ISO-8601 date rules, and auditable 6-rule triage)—keeping a human Claims Adjuster in full control of every final decision.

---

## Architecture

```mermaid
flowchart LR
    UI["Web App (Desktop & Mobile)<br/>Policyholder Portal & Adjuster Workbench"]
    API["FastAPI Backend<br/>Google Cloud Run (asia-south1)"]
    AI["Gemini AI (google-genai)<br/>• File Segregation & Extraction (gemini-4-hydrogen)<br/>• Visual Tampering Forensics<br/>• Real-Time Voice Copilot (gemini-live-1)"]
    RULES["Pure Python Rule Engine<br/>(app/rules/engine.py)<br/>• 6 Deterministic OPD Checks<br/>• Exact Decimal Payout Math<br/>• Duplicate Invoice & Metadata Forensics"]
    FS[("Cloud Firestore<br/>Customers, Policies, Claims")]
    GCS[("Cloud Storage (GCS)<br/>Private Policy/Claim PDFs & Images")]

    UI <-->|"HTTPS + WebSocket (/api/assistant/live)"| API
    API -->|"Documents + Verbatim Quote Schema"| AI
    API -->|"Structured Extractions"| RULES
    API <-->|"Records (StorageBackend)"| FS
    API <-->|"Authenticated Proxy Previews"| GCS
```

- **Strict AI vs. Rule Boundary:** Gemini never performs arithmetic, waiting-period date math, or final triage verdicts—every extracted field returns `{ value, status: "found"|"missing"|"illegible", source_quote, page_number }`.
- **Stateless Cloud Run Container:** Built directly from GitHub (`main`) via Cloud Build, with persistent storage in **Cloud Firestore** + **Cloud Storage (GCS)** (and automatic fallback to local SQLite for zero-config local development).

---

## Product Screenshots

### 1. Claims Adjuster Queue & KPI Triage
Real-time KPI filter cards (`Pending Review`, `Fast-Track`, `Needs Info`, `Flagged`), search, status filters, and customer drill-down.

![Adjuster Claims Queue](docs/images/adjuster-queue.png)

### 2. Split-Screen Adjudication Workbench & Tampering Forensics
Segregated document tabs (`Policy`, `Prescription`, `Bill`, `Other`), automated **Document Authenticity Alerts** (metadata + visual tampering detection), live **Reimbursement Breakdown**, and interactive **Line-Item Audit** (`Cap to Rx` quantity steppers).

![Split-Screen Adjudication Workbench](docs/images/adjuster-workbench.png)

### 3. Deterministic Rule Checks, Verbatim Source Evidence & Final Decision
All 6 rule checks always execute and link directly to **verbatim source quotes and page numbers** in the uploaded documents, followed by permanently locked `Approve` / `Request More Info` / `Reject` controls.

![Deterministic Rule Checks and Source Citations](docs/images/rule-checks-citations.png)

### 4. Mobile-Optimized Experience
Responsive phone layout with single-row header, compact Voice Assistant trigger, 2×2 KPI grid, and touch-friendly stacked cards.

<p align="center">
  <img src="docs/images/mobile-view.png" alt="ClaimDesk Mobile View" width="320" />
</p>

---

## Deterministic 6-Rule Adjudication Matrix

**Precedence:** `Escalate to Adjuster` > `Request More Info` > `Fast-Track Approve` *(all 6 checks always execute and return).*

| # | Check | Deterministic Rule | `NEEDS_INFO` | `ESCALATE` |
|---|---|---|---|---|
| **1** | **Policy & Waiting Period** | `start <= bill_date <= end`, `bill_date >= start + waiting_days`, `opd_covered == true` | Missing/illegible dates, waiting period, or bill | Expired/inactive policy, no OPD cover, or inside waiting period |
| **2** | **Bill Arithmetic** | `qty × unit_price ≈ line_total`; `sum − discount + tax ≈ total` (`≤ 1.00` tolerance) | Missing/illegible amounts or no bill | Discrepancy `> 1.00` |
| **3** | **Prescription–Bill Date Window** | `prescription_date <= bill_date <= prescription_date + 7 days` | Missing/illegible dates or missing Rx/bill | Bill dated before prescription or `> 7` days after |
| **4** | **Medicine & Quantity Match** | Billed medicines match prescribed items with `billed_qty <= rx_qty` (consumables excluded) | Illegible medicine line or missing Rx/bill | Unprescribed item, over-dispensed quantity, or substitution |
| **5** | **Mandatory Details & Identity** | Doctor signature present, invoice #, doctor, vendor, and matching `patient_name` | Missing/illegible signature or required field | Clear `patient_name` mismatch |
| **6** | **Co-Pay & Sub-Limit Payout** | `eligible = sum(covered)` → `eligible × (1 − copay%)` → `min(after_copay, sublimit)` | Missing/illegible financial field | Currency mismatch |

---

## Key Features

### Claims Adjuster Workbench
- **Queue Drill-Down:** KPI-filtered `Customers → Customer's Claims → Split-Screen Workbench`.
- **AI Segregation & Citations:** Drop messy multi-file claim folders—Gemini automatically separates prescriptions, bills, and other files and extracts verbatim source quotes with page numbers.
- **Fraud & Tampering Forensics:** Cross-claim **Duplicate Invoice Detection**, PDF/image metadata forensics (e.g., Photoshop/Canva signatures, multiple `%%EOF` markers), and visual authenticity inspection.
- **Interactive Line-Item Audit:** Include/exclude items, adjust approved quantities (`Cap to Rx`), recalculate partial payouts live with `Decimal` precision, or `Reset Payout`.
- **Hands-Free Gemini Live Voice Copilot (`WS /api/assistant/live`):** Real-time voice assistant grounded in the live queue and open claim—navigates customers/claims/document tabs, edits line items, downloads PDF reports, drafts & confirms decisions, and stops on voice command.
- **PDF Adjudication Report:** One-click downloadable **PDF Adjudication Report** (`GET /api/claims/{claim_id}/report`) via ReportLab.

### Policyholder Portal
- Local customer registration & login (`PBKDF2-SHA256` hashing + `HttpOnly` HMAC cookies).
- Save multiple Policy PDFs with automatic term extraction.
- Drag-and-drop file or folder claim submission with non-blocking background processing.
- Missing-document resubmission flow (`Request More Info` → upload additional files → automatic re-evaluation), while internal AI triage flags stay hidden until an adjuster adjudicates the claim.

---

## Tech Stack & Project Structure

- **Backend:** Python 3.11+, FastAPI, Pydantic v2, Uvicorn (`uv`)
- **AI Models:** Google Gemini (`google-genai`) — `gemini-4-hydrogen` (structured extraction & visual forensics) and `gemini-live-1` (real-time WebSocket voice copilot)
- **Cloud Persistence:** Google Cloud Firestore (Native) + Google Cloud Storage (GCS), with local SQLite + disk fallback
- **Frontend:** Vanilla HTML, CSS, and modular JS (`static/`), desktop & mobile responsive
- **PDF Generation:** ReportLab

```text
ClaimDesk/
├── app/
│   ├── main.py                # FastAPI routes, RBAC, WebSocket Live Voice Copilot
│   ├── config.py              # Pydantic Settings (local + GCP env config)
│   ├── models.py              # Pydantic v2 schemas (ExtractedField, Claims, Policies)
│   ├── auth.py                # PBKDF2-SHA256 password hashing & HMAC HttpOnly cookies
│   ├── rules/
│   │   └── engine.py          # Pure deterministic 6-rule engine (Decimal + ISO dates)
│   ├── services/
│   │   ├── extractor.py       # Gemini segregation, citation extraction & visual forensics
│   │   ├── forensics.py       # PDF/image metadata & cross-claim duplicate detection
│   │   └── report.py          # ReportLab PDF adjudication report generator
│   └── storage/
│       ├── base.py            # StorageBackend protocol
│       ├── local.py           # Local SQLite + disk blob backend (default for dev)
│       └── gcp.py             # Cloud Firestore + Cloud Storage backend (Cloud Run)
├── static/
│   ├── index.html             # Single-page Policyholder & Adjuster UI
│   ├── styles.css             # Desktop + mobile-responsive stylesheet
│   └── app.js                 # Frontend state, Line-Item Audit & Live Voice audio client
├── scripts/
│   └── migrate_local_to_gcp.py # One-time SQLite/blobs -> Firestore/GCS migration tool
├── sample_documents/          # 5 synthetic policyholders, 9 policies, 17 claim scenarios
├── Dockerfile                 # Stateless Cloud Run container image
└── pyproject.toml             # uv dependencies
```

---

## Local Development Setup

1. **Install dependencies:**
   ```bash
   uv sync
   ```
2. **Configure environment:**
   ```bash
   cp .env.example .env
   # Add your GEMINI_API_KEY inside .env
   ```
3. **Run the server:**
   ```bash
   uv run uvicorn app.main:app --reload --port 8080
   ```
4. **Open `http://127.0.0.1:8080`:**
   - **Policyholders:** Register a new account under the **Policyholder** tab.
   - **Claims Adjuster:** Switch to the **Adjuster** tab (default credentials in `.env.example`: `reviewer` / `reviewer123`).

---

## Deploying to Google Cloud Run (GitHub Continuous Deployment)

ClaimDesk deploys as a **stateless container** on **Cloud Run** backed by **Cloud Firestore** + **Cloud Storage (GCS)** so every `git push` to `main` builds and deploys automatically with zero data loss:

1. **Create Firestore (Native mode):** In GCP Console → **Firestore** → Create Database (**Standard edition**, ID `(default)`, region `asia-south1`).
2. **Create a Private GCS Bucket:** In GCP Console → **Cloud Storage → Buckets** → Create bucket in `asia-south1` with **Uniform** access and **Public access prevention** enabled.
3. **Connect GitHub in Cloud Run:**
   - **Cloud Run → Create Service → Continuously deploy from a repository** → select this repo (`^main$`, Build Type: **Dockerfile** `/Dockerfile`).
   - Region: **`asia-south1`**, Allow public access, Memory **`512 MiB`**, Request timeout **`3600`** seconds.
   - Add environment variables: `STORAGE_BACKEND=gcp`, `GCS_BUCKET_NAME=<your-bucket>`, `GEMINI_API_KEY=<your-key>`, `SESSION_SECRET=<32-byte-random-string>`.
4. **Verify:** Visit `<your-cloud-run-url>/api/health` and confirm `"storage_backend": "gcp"`.

*(Optional)* To migrate existing local `.local_data/` records & PDFs into Firestore + GCS once:
```bash
GCS_BUCKET_NAME=<your-bucket> PYTHONPATH=. python3 scripts/migrate_local_to_gcp.py
```

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `STORAGE_BACKEND` | `local` | `local` (SQLite + disk) or `gcp` (Firestore + GCS) |
| `GCS_BUCKET_NAME` | `""` | GCS bucket name (required when `STORAGE_BACKEND=gcp`) |
| `GCP_PROJECT_ID` | `""` | Optional GCP project ID (auto-detected on Cloud Run) |
| `FIRESTORE_DATABASE` | `(default)` | Firestore database ID |
| `GEMINI_API_KEY` | `""` | Google Gemini API key (required for extraction & Live Voice) |
| `GEMINI_MODEL` | `gemini-4-hydrogen` | Primary extraction/forensics model |
| `GEMINI_LIVE_MODEL` | `gemini-live-1` | Primary real-time Voice Copilot model |
| `SESSION_SECRET` | `change-this-session-secret` | Secret key for HMAC-signed `HttpOnly` session cookies |
| `REVIEWER_USERNAME` | `reviewer` | Claims Adjuster username |
| `REVIEWER_PASSWORD` | `reviewer123` | Claims Adjuster password *(override with a strong password in production)* |

---

## Security & Data Hygiene

- **Zero-Guessing Evidence Policy:** Every extracted field carries verbatim quotes and page numbers; missing/blurry values are explicitly flagged rather than hallucinated.
- **Role Isolation:** Policyholders can only access their own policies/claims and never see internal AI triage flags before adjudication.
- **Authenticated Document Proxy:** All PDF/image previews stream through authenticated backend endpoints—GCS buckets remain completely private.
- **Auth & Input Safety:** PBKDF2-SHA256 password hashing, constant-time `hmac.compare_digest` checks, `HttpOnly` + `SameSite=Lax` cookies, MIME allowlists (`8 MB`/file, `24 MB` total), path-traversal guards, parameterized queries, and PII-safe logging.

---

## Sample Documents

Synthetic policies and realistic OPD claim packets for **5 policyholders (9 policies, 17 claim scenarios)** are included in `sample_documents/`—covering clean fast-track visits, multi-visit folders, missing signatures, missing prescriptions, over-dispensed/OTC items, expired and waiting-period policies, non-OPD policies, and digitally tampered pharmacy bills.
