"""Gemini 4 Hydrogen multimodal document classifier and structured extractor.

Invariant: Gemini is used ONLY for document classification/segregation and
structured extraction with verbatim citations. Never ask Gemini to perform math,
check waiting periods, or assign triage verdicts.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
import wave
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel

from app.config import Settings
from app.models import (
    BillExtraction,
    ClaimDocCategory,
    DocumentClassification,
    PolicyExtraction,
    PrescriptionExtraction,
)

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


_VOICE_NOTE_PROMPT = """
You are assisting a health insurance claims adjuster.
Listen to the adjuster's short voice recording and turn it into a clear, polite,
concise 1-2 sentence message addressed to the policyholder explaining the decision
or requested information.
Rules:
- Preserve all specific facts, medicine names, amounts, or reasons the adjuster stated.
- Do NOT invent new reasons, numbers, or policy rules that the adjuster did not say.
- Return plain text only (no markdown, no quotes, no preamble).
""".strip()


_VOICE_ASSISTANT_PROMPT = """
You are ClaimDesk Voice Assistant for a health insurance claims adjuster.
Listen to the adjuster's spoken question and answer it accurately using ONLY the
provided structured claim data (queue summary and, if open, the active claim details).
Rules:
- Be concise, direct, and conversational (2-4 sentences max, suitable to be read aloud).
- Never invent claims, amounts, policy terms, or dates not present in the provided data.
- If the answer is not in the data, say so briefly.
- Return JSON with `transcript` (short clean transcription of what the adjuster asked)
  and `answer` (your concise spoken-ready answer).
""".strip()


class VoiceAssistantReply(BaseModel):
    transcript: str
    answer: str


@dataclass
class SegregatedFile:
    filename: str
    mime_type: str
    data: bytes
    category: ClaimDocCategory
    reason: str
    extraction: PrescriptionExtraction | BillExtraction | None = None


class DocumentExtractor:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = None
        self._tts_client = None

    @property
    def configured(self) -> bool:
        return bool(self.settings.gemini_api_key.strip())

    def _get_client(self):
        if not self.configured:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured. Set GEMINI_API_KEY in .env to process documents."
            )
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.settings.gemini_api_key.strip())
        return self._client

    def _call_structured(
        self,
        data: bytes,
        mime_type: str,
        prompt: str,
        schema: type[ModelT],
    ) -> ModelT:
        from google.genai import types

        client = self._get_client()
        response = client.models.generate_content(
            model=self.settings.gemini_model,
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

        # Step 2: Parallel structured extraction for classified prescriptions & bills
        extract_indices: list[int] = []
        extract_tasks = []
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

        if extract_tasks:
            extractions = await asyncio.gather(*extract_tasks)
            for idx, extracted in zip(extract_indices, extractions):
                segregated[idx].extraction = extracted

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

    def _transcribe_voice_sync(self, data: bytes, mime_type: str, context: str) -> str:
        from google.genai import types

        client = self._get_client()
        prompt = _VOICE_NOTE_PROMPT
        if context:
            prompt = f"{_VOICE_NOTE_PROMPT}\n\nClaim context (for spelling reference only):\n{context}"
        response = client.models.generate_content(
            model=self.settings.gemini_model,
            contents=[
                types.Part.from_bytes(data=data, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(temperature=0.1),
        )
        return (response.text or "").strip()

    async def transcribe_voice_note(
        self, *, claim_id: str, data: bytes, mime_type: str, context: str = ""
    ) -> str:
        started = time.perf_counter()
        text = await asyncio.to_thread(self._transcribe_voice_sync, data, mime_type, context)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.info("claim_id=%s action=voice_note elapsed_ms=%d", claim_id, elapsed_ms)
        return text

    def _voice_assistant_sync(
        self, data: bytes, mime_type: str, context_json: str
    ) -> VoiceAssistantReply:
        from google.genai import types

        client = self._get_client()
        prompt = f"{_VOICE_ASSISTANT_PROMPT}\n\nStructured Claim Data:\n{context_json}"
        response = client.models.generate_content(
            model=self.settings.gemini_model,
            contents=[
                types.Part.from_bytes(data=data, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=VoiceAssistantReply,
                temperature=0.1,
            ),
        )
        return VoiceAssistantReply.model_validate_json(response.text)

    async def answer_voice_query(
        self, *, data: bytes, mime_type: str, context_json: str, claim_id: str | None = None
    ) -> VoiceAssistantReply:
        started = time.perf_counter()
        reply = await asyncio.to_thread(self._voice_assistant_sync, data, mime_type, context_json)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.info(
            "action=voice_assistant claim_id=%s elapsed_ms=%d",
            claim_id or "all",
            elapsed_ms,
        )
        return reply

    def _get_tts_client(self):
        if not self.configured:
            raise RuntimeError("GEMINI_API_KEY is not configured.")
        if self._tts_client is None:
            from google import genai
            from google.genai import types

            self._tts_client = genai.Client(
                api_key=self.settings.gemini_api_key.strip(),
                http_options=types.HttpOptions(api_version="v1beta"),
            )
        return self._tts_client

    def _synthesize_speech_sync(self, text: str) -> bytes:
        from google.genai import types

        tts_client = self._get_tts_client()
        prompt = f"Read the following health claim update clearly and naturally:\n{text}"
        try:
            response = tts_client.models.generate_content(
                model=self.settings.gemini_tts_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name=self.settings.gemini_tts_voice
                            )
                        )
                    ),
                ),
            )
        except Exception:
            # Fallback if the endpoint rejects speech_config and uses the default voice
            response = tts_client.models.generate_content(
                model=self.settings.gemini_tts_model,
                contents=prompt,
                config=types.GenerateContentConfig(response_modalities=["AUDIO"]),
            )
        parts = response.candidates[0].content.parts
        audio_part = next(
            (p for p in parts if getattr(p, "inline_data", None) and p.inline_data.data),
            None,
        )
        if audio_part is None:
            raise RuntimeError("Gemini TTS did not return audio data.")
        raw_bytes = audio_part.inline_data.data
        mime = (audio_part.inline_data.mime_type or "").lower()
        if "wav" in mime:
            return raw_bytes
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(raw_bytes)
        return buf.getvalue()

    async def synthesize_speech(self, text: str) -> bytes:
        started = time.perf_counter()
        wav_bytes = await asyncio.to_thread(self._synthesize_speech_sync, text)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.info("action=tts_synthesize bytes=%d elapsed_ms=%d", len(wav_bytes), elapsed_ms)
        return wav_bytes
