# ClaimDesk

Human-in-the-loop **Outpatient (OPD) medical reimbursement triage and adjudication** platform built for health insurance claims adjusters and policyholders.

---

## Core Architecture

ClaimDesk enforces a strict boundary between **AI perception** and **deterministic adjudication** so no black-box LLM ever decides a claim payout:

1. **AI Extraction & Forensics (`google-genai` / `gemini-4-hydrogen`):**
   - Automatically segregates messy multi-file claim uploads into `prescription`, `bill`, or `other`.
   - Extracts structured policy, prescription, and bill fields with **verbatim source quotes and page numbers** — never guessing missing or illegible values.
   - Runs visual document authenticity inspection (font inconsistencies, whiteout patches, digital edits).
2. **Deterministic Python Rule Engine (`app/rules/engine.py`):**
   - Pure Python with `decimal.Decimal` math and ISO-8601 dates — zero LLM or storage imports.
   - Evaluates all **6 OPD adjudication checks** on every claim:
     1. Policy Active & Waiting Period
     2. Bill Arithmetic Verification
     3. Prescription-to-Bill Date Window
     4. Medicine & Quantity Match
     5. Mandatory Document Details & Patient Identity
     6. Co-Pay & Sub-Limit Payout Calculation
   - Cross-claim **Duplicate Invoice Detection** and **PDF/Image Metadata Forensics** (`app/services/forensics.py`).
3. **Multilingual Gemini Live Voice Copilot (`gemini-live-1`):**
   - Real-time WebSocket voice assistant (`WS /api/assistant/live`) grounded in the live claims queue and active claim.
   - Hands-free tools to navigate customers, claims, and document previews, edit line-item quantities, export PDF reports, and draft/confirm adjuster decisions.

---

## Key Features

### Claims Adjuster Workbench
- **Queue Drill-Down:** KPI-filtered `Customers → Customer's Claims → Split-Screen Workbench`.
- **Document Forensics & Citations:** Segregated document preview tabs with clickable, grouped `Source Evidence` citations, duplicate-invoice flags, and metadata/visual tampering alerts.
- **Interactive Line-Item Audit:** Toggle line items, adjust approved quantities (`Cap to Rx`), recalculate partial payouts live, or `Reset Payout`.
- **Adjudication & Reporting:** Permanent `Approved` / `Rejected` locking, `Request More Info` loop, and downloadable **PDF Adjudication Report** (`GET /api/claims/{claim_id}/report`).

### Policyholder Portal
- Local customer registration & login (`PBKDF2-SHA256` password hashing + `HttpOnly` HMAC session cookies).
- Save multiple Policy PDFs with automatic term extraction.
- Drag-and-drop file or folder claim submission with non-blocking background processing.
- Missing-document resubmission flow (internal AI triage flags remain hidden until adjudicated).

---

## Tech Stack

- **Backend:** Python 3.11+, FastAPI, Pydantic v2, Uvicorn (`uv`)
- **AI Models:** Google Gemini (`google-genai`) — structured extraction, visual forensics, and Gemini Live API voice copilot
- **Storage:** SQLite + local filesystem blobs (`.local_data/`) isolated behind `app/storage/`
- **Frontend:** Vanilla HTML, CSS, and modular ES JS (`static/`)
- **PDF Reports:** ReportLab

---

## Local Setup & Run

1. **Install dependencies:**
   ```bash
   uv sync
   ```

2. **Configure environment:**
   Copy `.env.example` to `.env` and add your `GEMINI_API_KEY`:
   ```bash
   cp .env.example .env
   ```

3. **Start the server:**
   ```bash
   uv run uvicorn app.main:app --reload --port 8080
   ```

4. **Open the app:**
   Visit `http://127.0.0.1:8080`
   - **Policyholders:** Register on the Sign In / Register screen.
   - **Adjuster:** Switch to the **Adjuster** tab (default credentials in `.env.example`: `reviewer` / `reviewer123`).

---

## Deploying to Google Cloud Run

ClaimDesk includes a production-ready `Dockerfile` and `.dockerignore` for single-command deployment to **Google Cloud Run** (with automatic HTTPS for microphone/WebSocket support):

```bash
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com

SESSION_SECRET=$(openssl rand -hex 32)
GEMINI_API_KEY="YOUR_GEMINI_API_KEY"

gcloud run deploy claimdesk \
  --source . \
  --region asia-south1 \
  --allow-unauthenticated \
  --min-instances 1 \
  --max-instances 1 \
  --memory 512Mi \
  --timeout 3600 \
  --set-env-vars "GEMINI_API_KEY=${GEMINI_API_KEY},SESSION_SECRET=${SESSION_SECRET}"
```

> **Note on production persistence:** For a long-running multi-instance production deployment, swap `app/storage/local.py` for a managed database (Cloud SQL / Firestore) + Cloud Storage bucket, and store `GEMINI_API_KEY` / `SESSION_SECRET` in GCP Secret Manager.

---

## Sample Documents

Synthetic policies and realistic OPD claim packets for **5 policyholders (9 policies, 17 claim scenarios)** are included in `sample_documents/` organized as `Customer / Policy / policy.pdf + claims / <packet>/`. Scenarios cover clean fast-track visits, multi-visit folders, missing signatures, missing prescriptions, over-dispensed/OTC items, expired and waiting-period policies, non-OPD policies, and digitally tampered pharmacy bills.
