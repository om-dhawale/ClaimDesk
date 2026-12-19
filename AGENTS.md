# AGENTS.md — AI Agent Rules

Guidelines for building and maintaining **ClaimDesk** (`SPEC.md`).

## Invariants (Do Not Violate)
- **Strict AI vs. Rule Boundary:** Use Gemini (`google-genai`, model `gemini-4-hydrogen`) *only* for file classification/segregation (`prescription`, `bill`, `other`) and structured extraction with citations. Never let an LLM perform math, date checks, waiting-period checks, or final triage verdicts.
- **Evidence First:** Every extracted field uses `{ value, status: "found"|"missing"|"illegible", source_quote, page_number }`. Never prompt Gemini to guess missing or blurry fields.
- **Exact Math & Dates:** Use `decimal.Decimal` (never `float`) for all money/percentages and ISO-8601 (`YYYY-MM-DD`) for dates.
- **Triage Precedence:** `Escalate to Adjuster` > `Request More Info` > `Fast-Track Approve`. Always evaluate and return all 6 rules.
- **Role Isolation:** Customers can only access their own policies and claims, and must never see internal AI triage flags before an adjuster adjudicates the claim. Reviewers see all claims and make the final Confirm/Override decision.

## Security & Data Hygiene
- **Clean Storage Boundary:** Keep all SQLite + local blob I/O inside `app/storage/` (`.local_data/claims.db` and `.local_data/blobs/`). Never scatter raw SQL or file writes across routes.
- **Secrets & Logs:** Load `GEMINI_API_KEY` and `SESSION_SECRET` from `.env` or environment variables (never commit real API keys in `.env.example` or source code). **Never read, cat, grep, inspect, or print `.env` or any secret environment variable.** Never log raw document text, full Gemini outputs, or patient names—only IDs (`claim_id`, `policy_id`), rule outcomes, and timings.
- **Auth & Sessions:** Hash customer passwords with PBKDF2-SHA256 (never store plaintext), compare credentials/signatures with `hmac.compare_digest`, and keep session cookies `HttpOnly` + `SameSite=Lax`.
- **Uploads, Path & Injection Safety:** Enforce MIME allowlist and size limits (8 MB/file, 24 MB total), sanitize filenames, and verify resolved blob paths stay inside `.local_data/blobs/` (no path traversal). Always use parameterized SQLite queries (`?` placeholders) and escape all untrusted/extracted text (`esc()`) before rendering HTML. Serve all document previews through authenticated backend proxy endpoints.

## Scope Discipline
- Stay strictly inside `SPEC.md`:
  - **No silent scope creep:** Never add new API endpoints, SQLite tables, or Python dependencies outside `SPEC.md` without asking the user first.
  - **Minimal UI:** Never add demo banners, quick-login credential hints, or unrequested modals/widgets to the frontend.
  - **Do not add:** GCP/Cloud Run adapters, hardcoded demo scenario fixtures, `system_policies/`, `member_records/`, preflight checks, PDF report exports, assisted adjuster claim uploads, or `pytest`/`ruff` suites.
  - **Keep `app/rules/engine.py` pure:** Zero imports from FastAPI, Gemini, or `app/storage/`.
  - **Keep `static/` lean:** One HTML file (`static/index.html`), one CSS file (`static/styles.css`), and minimal modular JS (`static/app.js`). Avoid duplicate stylesheets or duplicated helper code.

## Stack & Commands
- **Stack:** Python + FastAPI + Pydantic v2 (`uv`), `google-genai` (`gemini-4-hydrogen`), SQLite + local blobs (`.local_data/`), Vanilla HTML/CSS/JS (`static/`).
- **Setup:** `uv sync`
- **Run:** `uv run uvicorn app.main:app --reload --port 8080`
