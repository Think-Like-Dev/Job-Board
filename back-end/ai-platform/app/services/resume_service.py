"""Resume extraction and persistence."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings
from app.core.exceptions import (
    AllProvidersExhausted,
    NoActiveProvider,
    UnreadableDocument,
)
from app.models.ats import ResumeAnalysis
from app.schemas.ats import ResumeExtractionSchema, ResumeSummarySchema
from app.services.document import ingest_document
from app.services.orchestrator import LLMOrchestrator
from app.services.prompts import (
    RESUME_EXTRACTION_SYSTEM,
    RESUME_SUMMARY_REPAIR_SYSTEM,
    resume_summary_user_prompt,
)
from app.services.text_utils import (
    FALLBACK_SUMMARY,
    clean_extraction,
    has_executive_summary,
    render_resume_text,
)

logger = logging.getLogger(__name__)


async def ensure_executive_summary(
    orchestrator: LLMOrchestrator,
    extracted: ResumeExtractionSchema,
    resume_text: str,
    *,
    max_chars: int,
) -> ResumeExtractionSchema:
    """Fills a missing executive summary with one small, grounded repair call."""
    if has_executive_summary(extracted):
        return extracted

    try:
        repaired = await orchestrator.structured_output(
            ResumeSummarySchema,
            system=RESUME_SUMMARY_REPAIR_SYSTEM,
            user=resume_summary_user_prompt(extracted, resume_text, max_chars),
        )
    except (NoActiveProvider, AllProvidersExhausted) as exc:
        logger.info("Executive summary repair unavailable: %s", exc)
        return extracted
    except Exception as exc:
        logger.warning("Executive summary repair failed: %s: %s", type(exc).__name__, exc)
        return extracted

    summary = " ".join(repaired.executive_summary.split()).strip()
    if not summary or summary == FALLBACK_SUMMARY:
        return extracted
    return extracted.model_copy(update={"executive_summary": summary})


@dataclass(frozen=True)
class ParsedResume:
    sha256: str
    raw_text: str
    extracted: ResumeExtractionSchema
    cached: bool
    record: ResumeAnalysis


class ResumeService:
    def __init__(
        self,
        session: AsyncSession,
        orchestrator: LLMOrchestrator,
        settings: Settings,
    ) -> None:
        self._session = session
        self._orchestrator = orchestrator
        self._settings = settings

    async def parse(
        self,
        filename: str | None,
        content: bytes,
        resume_file_id: UUID | None = None,
    ) -> ParsedResume:
        sha256 = hashlib.sha256(content).hexdigest()
        cached = await self._find_by_hash(sha256)
        if cached is not None:
            return await self._with_file_id(cached, resume_file_id)

        # Close the read transaction so the slow ingest/LLM calls hold no pooled DB connection.
        await self._session.rollback()

        document = await asyncio.to_thread(ingest_document, filename, content, self._settings)
        if len(document.raw_text) < self._settings.min_resume_text_chars:
            raise UnreadableDocument(
                "The resume has too little extractable text; "
                "the profile snapshot fallback is required"
            )

        extracted = clean_extraction(
            await self.extract_from_text(document.raw_text), document.raw_text
        )
        extracted = await ensure_executive_summary(
            self._orchestrator,
            extracted,
            document.raw_text,
            max_chars=self._settings.prompt_char_limit,
        )
        record = ResumeAnalysis(
            resume_file_id=resume_file_id,
            source_filename=filename,
            sha256=sha256,
            raw_text=document.raw_text[: self._settings.max_text_chars],
            extracted_data=extracted.model_dump(mode="json"),
            canonical_text=render_resume_text(extracted),
            summary=extracted.executive_summary,
        )
        self._session.add(record)
        try:
            await self._session.commit()
        except IntegrityError:
            # Another request stored the same file first; use its row.
            await self._session.rollback()
            existing = await self._find_by_hash(sha256)
            if existing is None:
                raise
            return await self._with_file_id(existing, resume_file_id)

        await self._session.refresh(record)
        return ParsedResume(
            sha256=sha256,
            raw_text=document.raw_text,
            extracted=extracted,
            cached=False,
            record=record,
        )

    async def extract_from_text(self, text: str) -> ResumeExtractionSchema:
        return await self._orchestrator.structured_output(
            ResumeExtractionSchema,
            system=RESUME_EXTRACTION_SYSTEM,
            user=text[: self._settings.max_text_chars],
        )

    async def _with_file_id(
        self, record: ResumeAnalysis, resume_file_id: UUID | None
    ) -> ParsedResume:
        record_id = record.id
        if resume_file_id is not None and record.resume_file_id is None:
            record.resume_file_id = resume_file_id
            await self._session.commit()
        extracted = ResumeExtractionSchema.model_validate(record.extracted_data)
        if not has_executive_summary(extracted) and record.raw_text:
            raw_text = record.raw_text
            await self._session.rollback()
            repaired = await ensure_executive_summary(
                self._orchestrator,
                extracted,
                raw_text,
                max_chars=self._settings.prompt_char_limit,
            )
            record = await self._session.get(ResumeAnalysis, record_id) or record
            if repaired != extracted:
                record.extracted_data = repaired.model_dump(mode="json")
                record.canonical_text = render_resume_text(repaired)
                record.summary = repaired.executive_summary
                await self._session.commit()
                await self._session.refresh(record)
        return self._parsed(record, cached=True)

    @staticmethod
    def _parsed(record: ResumeAnalysis, *, cached: bool) -> ParsedResume:
        return ParsedResume(
            sha256=record.sha256,
            raw_text=record.raw_text,
            extracted=ResumeExtractionSchema.model_validate(record.extracted_data),
            cached=cached,
            record=record,
        )

    async def _find_by_hash(self, sha256: str) -> ResumeAnalysis | None:
        return (
            await self._session.exec(select(ResumeAnalysis).where(ResumeAnalysis.sha256 == sha256))
        ).first()
