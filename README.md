# ClaimDesk

Human-in-the-loop **Outpatient (OPD) medical reimbursement triage and adjudication** platform for health insurance agencies and their policyholders.

## Core Architecture

ClaimDesk enforces a strict boundary between **AI perception** and **deterministic adjudication**:

- **Gemini (`gemini-4-hydrogen`) — Reading, Sorting & Visual Forensics Only:**
  - Automatically classifies messy uploaded folders/files into `prescription`, `bill`, or `other`.
  - Extracts structured policy, prescription, and bill fields with **verbatim source quotes and page numbers** (never guessing missing or blurry fields).
  - Runs parallel visual authenticity inspection for font mismatches, whiteout patches, and digital edits.
- **Deterministic Python Engine — All Logic, Forensics & Math:**
  - Pure Python rule engine (`app/rules/engine.py`) using `decimal.Decimal` and ISO-8601 dates to evaluate all **6 OPD checks** (Policy & Waiting Period, Bill Arithmetic, Rx-to-Bill Date Window, Medicine & Quantity Match, Mandatory Details & Identity, Co-Pay & Sub-Limit Payout).
  - Cross-claim **Duplicate Invoice Detection** and **PDF/Image Metadata Forensics** (`app/services/forensics.py`).
- **Gemini Live Voice Copilot (`gemini-live-1`) — Hands-Free Adjuster Assistant:**
  - Real-time, multilingual WebSocket voice copilot (`WS /api/assistant/live`) grounded in the full claims queue and active claim, with hands-free tools to navigate customers/claims/documents, update line-item audit quantities, export PDF reports, and draft/confirm decisions.

## Key Features

### Policyholder Portal
- Real customer registration & login (local SQLite + PBKDF2-SHA256 hashed passwords + `HttpOnly` HMAC cookies).
- Save multiple Policy PDFs (terms extracted automatically by Gemini).
- Drag-and-drop file or folder claim submission with non-blocking background processing.
- Interactive Claim Detail viewer and missing-document resubmission when an adjuster requests more info (internal triage flags remain hidden until adjudicated).

### Claims Adjuster Workbench
- KPI-filtered **Customers → Customer's Claims → Split-Screen Workbench** drill-down.
- Segregated document preview tabs with clickable, grouped `Source Evidence` citations.
- Interactive **Line-Item Audit** table with editable quantities (`Cap to Rx`), live partial-payout recalculation, and `Reset Payout`.
- **Duplicate Invoice** and **Document Authenticity** alerts.
- Permanent **Approved** / **Rejected** locking, **Request More Info** workflow, and downloadable **PDF Adjudication Report** (`GET /api/claims/{claim_id}/report`).

## Local Setup & Run

1. **Install dependencies:**
   ```bash
   uv sync
   ```

2. **Configure environment:**
   Copy `.env.example` to `.env` and set your `GEMINI_API_KEY`:
   ```bash
   cp .env.example .env
   ```

3. **Start the server:**
   ```bash
   uv run uvicorn app.main:app --reload --port 8080
   ```

4. **Open the app:**
   Visit `http://127.0.0.1:8080`
   - **Policyholders:** Register directly on the Sign In / Register screen.
   - **Adjuster:** Switch to the **Adjuster** tab (default credentials in `.env.example`: `reviewer` / `reviewer123`).

## Sample Documents

Ready-to-use synthetic policies and real-world OPD claim packets (including clean visits, multi-file folders, missing signatures, unprescribed supplements, waiting-period/expired policies, and a tampered pharmacy bill) are included under `sample_documents/` organized as `Customer / Policy / policy.pdf + claims / <packet>/`.
