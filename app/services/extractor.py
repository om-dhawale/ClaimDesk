"""Gemini 4 Hydrogen multimodal document classifier and structured extractor.

Invariant: Gemini is used ONLY for document classification/segregation and
structured extraction with verbatim citations. Never ask Gemini to perform math,
check waiting periods, or assign triage verdicts.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import subprocess
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import httpx
from pydantic import BaseModel

from app.config import Settings
from app.models import (
    BillExtraction,
    ClaimDocCategory,
    DocumentAuthenticity,
    DocumentClassification,
    PolicyExtraction,
    PrescriptionExtraction,
)
from app.services.forensics import inspect_file_metadata

logger = logging.getLogger(__name__)
ModelT = TypeVar("ModelT", bound=BaseModel)

_CLASSIFY_PROMPT = """
Classify this uploaded outpatient medical claim file into exactly one category:
- "prescription": A doctor's prescription, clinical consultation note with prescribed medicines, or Rx slip.
- "bill": A pharmacy receipt, clinic invoice, consultation bill, or itemized medical receipt with charges/totals.
- "other": Any other document (policy brochure, ID card, lab report without billing, blank/unreadable page).

Return JSON with `category` and a brief 1-sentence `reason`.
""".strip()

_POLICY_PROMPT = """
Extract structured fields from this outpatient (OPD) health insurance policy document.
Rules:
- Do NOT guess, infer, or calculate missing values.
- For every field return: value, status ("found", "missing", or "illegible"),
  source_quote (short verbatim text from the document), and page_number (1-indexed).
- Format all dates strictly as ISO-8601 YYYY-MM-DD.
- Return opd_covered as true/false only if explicitly stated; otherwise status="missing".
- Return copay_percentage as a plain number (e.g., 20 for 20%).
""".strip()

_PRESCRIPTION_PROMPT = """
Extract structured fields from this doctor's prescription.
Rules:
- Do NOT guess blurry or handwritten text; mark unclear fields status="illegible" with value=null.
- For doctor_signature_present, set value=true only if a visible signature/stamp is present;
  if blank set value=false, status="found" and describe it in source_quote;
  if cropped/blurry set value=null, status="illegible".
- For every field include source_quote and page_number (1-indexed).
- Format prescription_date as ISO-8601 YYYY-MM-DD.
- List every prescribed medicine with name, dosage, and total numeric quantity if shown.
""".strip()

_BILL_PROMPT = """
Extract structured fields from this pharmacy or clinic bill/invoice.
Rules:
- Do NOT perform arithmetic or fix totals; transcribe exact printed numbers only.
- Mark unreadable or cropped fields (like a blurred invoice number) status="illegible", value=null.
- Classify each line item item_type as one of: "medicine", "consultation", "consumable", "other".
- Include source_quote and page_number (1-indexed) for every field.
- Format bill_date as ISO-8601 YYYY-MM-DD.
""".strip()


_AUTHENTICITY_PROMPT = """
Inspect this outpatient medical claim document (prescription or bill) for signs of
visual tampering, forgery, or digital editing.
Look specifically for:
- Mismatched fonts, font sizes, ink color, or misaligned baselines on key fields (especially
  Grand Total, line totals, quantities, invoice number, or dates).
- Visible whiteout rectangles, background color patches, cut-and-paste boxes, or blurred
  overlays covering original text.
- Obvious template placeholders or digitally pasted/duplicated stamps or signatures.

Rules:
- Be conservative: normal clean printed PDFs or ordinary clinic/pharmacy receipts with
  consistent typography MUST return risk_level="low" with signals=[].
- Return risk_level="medium" if there are subtle suspicious visual inconsistencies worth
  a human adjuster double-checking.
- Return risk_level="high" ONLY when there are clear, concrete signs of visual tampering
  or overlaid/altered text.
- Return concise, factual bullet strings in `signals` and a 1-sentence `summary`.
""".strip()


@dataclass
class SegregatedFile:
    filename: str
    mime_type: str
    data: bytes
    category: ClaimDocCategory
    reason: str
    extraction: PrescriptionExtraction | BillExtraction | None = None
    authenticity: DocumentAuthenticity | None = None


_GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

_RETRYABLE_STATUS_CODES = {401, 403, 404, 408, 429, 500, 502, 503, 504}
_RETRYABLE_MARKERS = (
    "resource_exhausted",
    "quota",
    "rate limit",
    "rate_limit",
    "too many requests",
    "not found",
    "permission",
    "expired",
    "unavailable",
    "overloaded",
    "model_not_found",
    "model_decommissioned",
    "429",
    "403",
    "404",
    "503",
)


def _is_retryable_provider_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(code, int) and code in _RETRYABLE_STATUS_CODES:
        return True
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) in _RETRYABLE_STATUS_CODES:
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _RETRYABLE_MARKERS)


def _strip_json_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _render_pdf_to_jpeg_data_urls(data: bytes, max_pages: int = 5) -> list[str]:
    """Render up to `max_pages` of a PDF into JPEG data URLs using pdftoppm."""
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pdf_path = tmp / "input.pdf"
            out_prefix = tmp / "page"
            pdf_path.write_bytes(data)
            proc = subprocess.run(
                [
                    "pdftoppm",
                    "-jpeg",
                    "-r",
                    "140",
                    "-f",
                    "1",
                    "-l",
                    str(max_pages),
                    str(pdf_path),
                    str(out_prefix),
                ],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode != 0:
                return []
            urls: list[str] = []
            for img_path in sorted(tmp.glob("page-*.jpg")):
                b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
                urls.append(f"data:image/jpeg;base64,{b64}")
            return urls
    except Exception:
        return []


def _extract_pdf_text_fallback(data: bytes) -> str:
    """Best-effort pure-Python text extraction from PDF FlateDecode streams."""
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.DOTALL):
        raw_stream = match.group(1)
        try:
            decoded = zlib.decompress(raw_stream)
        except Exception:
            decoded = raw_stream
        for tok in re.findall(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)", decoded):
            try:
                text = tok.decode("latin-1").replace("\\(", "(").replace("\\)", ")").strip()
                if text:
                    chunks.append(text)
            except Exception:
                continue
    return "\n".join(chunks)[:16000]


class DocumentExtractor:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = None

    @property
    def has_gemini(self) -> bool:
        return bool(self.settings.gemini_api_key.strip())

    @property
    def has_groq(self) -> bool:
        return bool(self.settings.groq_api_key.strip())

    @property
    def configured(self) -> bool:
        return self.has_gemini or self.has_groq

    def _get_client(self):
        if not self.has_gemini:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured. Set GEMINI_API_KEY in .env to process documents."
            )
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.settings.gemini_api_key.strip())
        return self._client

    def _call_gemini(
        self,
        model_name: str,
        data: bytes,
        mime_type: str,
        prompt: str,
        schema: type[ModelT],
    ) -> ModelT:
        from google.genai import types

        client = self._get_client()
        response = client.models.generate_content(
            model=model_name,
            contents=[
                types.Part.from_bytes(data=data, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
                temperature=0.0,
            ),
        )
        return schema.model_validate_json(response.text)

    def _call_groq(
        self,
        model_name: str,
        data: bytes,
        mime_type: str,
        prompt: str,
        schema: type[ModelT],
    ) -> ModelT:
        schema_json = json.dumps(schema.model_json_schema(), separators=(",", ":"))
        full_prompt = (
            f"{prompt}\n\n"
            "Return ONLY a single valid JSON object matching this exact JSON schema "
            "(no markdown, no explanation):\n"
            f"{schema_json}"
        )

        content_parts: list[dict] = [{"type": "text", "text": full_prompt}]
        if mime_type.startswith("image/"):
            b64 = base64.b64encode(data).decode("ascii")
            content_parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}}
            )
        elif mime_type == "application/pdf":
            page_urls = _render_pdf_to_jpeg_data_urls(data)
            if page_urls:
                for url in page_urls:
                    content_parts.append({"type": "image_url", "image_url": {"url": url}})
            else:
                pdf_text = _extract_pdf_text_fallback(data)
                if not pdf_text:
                    raise RuntimeError("Unable to render PDF pages for Groq vision fallback.")
                content_parts[0]["text"] = (
                    f"{full_prompt}\n\nExtracted PDF text (page 1):\n{pdf_text}"
                )
        else:
            raise RuntimeError(f"Unsupported MIME type for Groq fallback: {mime_type}")

        resp = httpx.post(
            _GROQ_CHAT_URL,
            headers={
                "Authorization": f"Bearer {self.settings.groq_api_key.strip()}",
                "Content-Type": "application/json",
            },
            json={
                "model": model_name,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": content_parts}],
            },
            timeout=60.0,
        )
        resp.raise_for_status()
        body = resp.json()
        raw_content = body["choices"][0]["message"]["content"]
        return schema.model_validate_json(_strip_json_fences(raw_content))

    def _call_structured(
        self,
        data: bytes,
        mime_type: str,
        prompt: str,
        schema: type[ModelT],
    ) -> ModelT:
        if not self.configured:
            raise RuntimeError(
                "No AI provider configured. Set GEMINI_API_KEY (and/or GROQ_API_KEY) in .env."
            )

        last_error: Exception | None = None

        if self.has_gemini:
            for model_name in self.settings.gemini_model_chain:
                try:
                    return self._call_gemini(model_name, data, mime_type, prompt, schema)
                except Exception as exc:
                    last_error = exc
                    if _is_retryable_provider_error(exc):
                        logger.warning(
                            "provider=gemini model=%s action=fallback_next err_type=%s",
                            model_name,
                            type(exc).__name__,
                        )
                        continue
                    raise

        if self.has_groq:
            for model_name in self.settings.groq_model_chain:
                try:
                    result = self._call_groq(model_name, data, mime_type, prompt, schema)
                    logger.info("provider=groq model=%s action=extract_fallback_ok", model_name)
                    return result
                except Exception as exc:
                    last_error = exc
                    if _is_retryable_provider_error(exc):
                        logger.warning(
                            "provider=groq model=%s action=fallback_next err_type=%s",
                            model_name,
                            type(exc).__name__,
                        )
                        continue
                    raise

        assert last_error is not None
        raise last_error

    async def extract_policy(
        self, *, policy_id: str, data: bytes, mime_type: str
    ) -> PolicyExtraction:
        started = time.perf_counter()
        result = await asyncio.to_thread(
            self._call_structured, data, mime_type, _POLICY_PROMPT, PolicyExtraction
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.info("policy_id=%s action=extract_policy elapsed_ms=%d", policy_id, elapsed_ms)
        return result

    async def classify_and_extract_claim_files(
        self,
        *,
        claim_id: str,
        files: list[tuple[str, str, bytes]],
    ) -> list[SegregatedFile]:
        """Classify each uploaded file (prescription/bill/other), then extract in parallel."""
        if not files:
            raise ValueError("At least one claim file is required.")

        started = time.perf_counter()

        # Step 1: Parallel document classification
        classifications = await asyncio.gather(
            *[
                asyncio.to_thread(
                    self._call_structured,
                    data,
                    mime_type,
                    _CLASSIFY_PROMPT,
                    DocumentClassification,
                )
                for _, mime_type, data in files
            ]
        )

        segregated: list[SegregatedFile] = [
            SegregatedFile(
                filename=filename,
                mime_type=mime_type,
                data=data,
                category=cls.category,
                reason=cls.reason,
            )
            for (filename, mime_type, data), cls in zip(files, classifications)
        ]

        # Step 2: Parallel structured extraction + visual authenticity check
        extract_indices: list[int] = []
        extract_tasks = []
        auth_indices: list[int] = []
        auth_tasks = []
        for idx, item in enumerate(segregated):
            if item.category == "prescription":
                extract_indices.append(idx)
                extract_tasks.append(
                    asyncio.to_thread(
                        self._call_structured,
                        item.data,
                        item.mime_type,
                        _PRESCRIPTION_PROMPT,
                        PrescriptionExtraction,
                    )
                )
                auth_indices.append(idx)
                auth_tasks.append(
                    asyncio.to_thread(
                        self._call_structured,
                        item.data,
                        item.mime_type,
                        _AUTHENTICITY_PROMPT,
                        DocumentAuthenticity,
                    )
                )
            elif item.category == "bill":
                extract_indices.append(idx)
                extract_tasks.append(
                    asyncio.to_thread(
                        self._call_structured,
                        item.data,
                        item.mime_type,
                        _BILL_PROMPT,
                        BillExtraction,
                    )
                )
                auth_indices.append(idx)
                auth_tasks.append(
                    asyncio.to_thread(
                        self._call_structured,
                        item.data,
                        item.mime_type,
                        _AUTHENTICITY_PROMPT,
                        DocumentAuthenticity,
                    )
                )

        if extract_tasks or auth_tasks:
            all_results = await asyncio.gather(*extract_tasks, *auth_tasks)
            ext_results = all_results[: len(extract_tasks)]
            auth_results = all_results[len(extract_tasks) :]
            for idx, extracted in zip(extract_indices, ext_results):
                segregated[idx].extraction = extracted
            for idx, auth in zip(auth_indices, auth_results):
                meta_signals = inspect_file_metadata(
                    segregated[idx].data, segregated[idx].mime_type
                )
                combined_signals = list(meta_signals) + list(auth.signals or [])
                risk = auth.risk_level
                if meta_signals and risk == "low":
                    risk = "high" if len(meta_signals) >= 2 else "medium"
                elif meta_signals and risk == "medium":
                    risk = "high"
                summary = auth.summary.strip()
                if not summary and combined_signals:
                    summary = combined_signals[0]
                segregated[idx].authenticity = DocumentAuthenticity(
                    risk_level=risk,
                    signals=combined_signals,
                    summary=summary,
                )

        rx_count = sum(1 for s in segregated if s.category == "prescription")
        bill_count = sum(1 for s in segregated if s.category == "bill")
        other_count = sum(1 for s in segregated if s.category == "other")
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.info(
            "claim_id=%s action=segregate_extract rx=%d bill=%d other=%d elapsed_ms=%d",
            claim_id,
            rx_count,
            bill_count,
            other_count,
            elapsed_ms,
        )
        return segregated
