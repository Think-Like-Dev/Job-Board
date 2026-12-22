"""Document ingestion, quality assessment and persistence.

    validate -> extract -> assess -> normalise -> chunk -> store

Each step is a separate, testable function and the extracted text stays
intact: the raw text, not a rewritten version, is what extraction and
grounding check against. `DocumentStore` keeps the result (documents, chunks,
vectors and review entries) so a re-review or an embedding-model swap does not
require uploading the CV again, and repeated runs reuse stored vectors for the
current model instead of embedding every chunk again.
"""

from __future__ import annotations

import hashlib
import io
import logging
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

import pymupdf
from docx import Document
from sqlalchemy.exc import IntegrityError
from sqlmodel import delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings
from app.core.exceptions import DocumentTooLarge, UnreadableDocument, UnsupportedFileType
from app.models.documents import (
    REVIEW_OPEN,
    STATUS_ACCEPTED,
    STATUS_NEEDS_REVIEW,
    ExtractionReview,
    ResumeChunk,
    ResumeDocument,
)
from app.services.document.extract import extract_docx, extract_pdf
from app.services.document.text import (
    Chunk,
    DocumentInfo,
    ExtractedDocument,
    QualityReport,
    chunk_document,
    normalize_text,
)
from app.services.embedding_service import EmbeddingService

logger = logging.getLogger(__name__)

__all__ = [
    "Chunk",
    "DocumentInfo",
    "DocumentStore",
    "ExtractedDocument",
    "IngestedDocument",
    "QualityReport",
    "ingest_document",
]

PDF_SUFFIX = ".pdf"
DOCX_SUFFIX = ".docx"
SUPPORTED_SUFFIXES = (PDF_SUFFIX, DOCX_SUFFIX)
_MAX_DOCX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024

# Characters per page below which the extraction is considered empty.
MIN_TEXT_DENSITY = 120.0

# Share of pages that must produce text.
MIN_PAGE_COVERAGE = 0.5

# Below this mean word confidence the OCR page is treated as unusable rather
# than as text: a blurry scan produces confident-looking nonsense.
MIN_USABLE_CONFIDENCE = 40.0

# The replacement character and the zero-width characters that show up when a
# font has no glyph for a character. Built with chr() on purpose: a literal
# zero-width character is invisible in the source, and an empty string would
# match every text.
_SUSPICIOUS_CHARS = (
    chr(0xFFFD),  # replacement character
    chr(0x200B),  # zero width space
    chr(0x200C),  # zero width non-joiner
    chr(0x200D),  # zero width joiner
)


@dataclass(frozen=True)
class IngestedDocument:
    """A document after the whole pipeline has run."""

    info: DocumentInfo
    raw_text: str
    normalized_text: str
    document: ExtractedDocument
    quality: QualityReport
    chunks: list[Chunk]


def ingest_document(
    filename: str | None,
    content: bytes,
    settings: Settings,
) -> IngestedDocument:
    """Runs the whole pipeline over one file."""
    info = validate_document(filename, content, max_bytes=settings.max_resume_bytes)

    if info.suffix == PDF_SUFFIX:
        extracted = extract_pdf(content, settings)
    else:
        check_docx_integrity(content)
        extracted = extract_docx(content)

    normalized = normalize_text(extracted.text)
    quality = assess(extracted)
    chunks = chunk_document(normalized)

    logger.info(
        "Ingested %s: %s page(s), %s chunk(s), method=%s, ok=%s",
        filename or info.suffix,
        info.page_count,
        len(chunks),
        extracted.method,
        quality.ok,
    )

    return IngestedDocument(
        info=info,
        raw_text=extracted.text,
        normalized_text=normalized,
        document=extracted,
        quality=quality,
        chunks=chunks,
    )


def validate_document(
    filename: str | None,
    content: bytes,
    *,
    max_bytes: int,
) -> DocumentInfo:
    """Validates the file and returns what it is.

    Raises `DocumentTooLarge`, `UnsupportedFileType` or `UnreadableDocument`
    rather than returning a partially usable document.
    """
    if not content:
        raise UnreadableDocument("The document is empty")

    if len(content) > max_bytes:
        raise DocumentTooLarge(
            f"The document is larger than the {max_bytes // (1024 * 1024)} MB limit"
        )

    suffix = Path(filename or "").suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        supported = ", ".join(sorted(SUPPORTED_SUFFIXES))
        raise UnsupportedFileType(f"Unsupported document type; expected one of {supported}")

    if suffix == PDF_SUFFIX:
        return DocumentInfo(filename=filename, suffix=suffix, page_count=_pdf_page_count(content))

    return DocumentInfo(filename=filename, suffix=suffix)


def _pdf_page_count(content: bytes) -> int:
    """The page count, which also proves the PDF can be opened."""
    try:
        with pymupdf.open(stream=content, filetype="pdf") as document:
            if document.page_count == 0:
                raise UnreadableDocument("The PDF has no pages")
            return document.page_count
    except UnreadableDocument:
        raise
    except Exception as exc:
        raise UnreadableDocument("The PDF could not be read") from exc


def check_docx_integrity(content: bytes) -> None:
    """Makes sure the DOCX is a readable archive.

    A DOCX is a ZIP: the compressed upload cap does not bound the
    decompressed XML, so both are checked.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            uncompressed = sum(info.file_size for info in archive.infolist())
            if uncompressed > _MAX_DOCX_UNCOMPRESSED_BYTES:
                raise DocumentTooLarge("The DOCX expands beyond the allowed size")
        Document(io.BytesIO(content))
    except DocumentTooLarge:
        raise
    except Exception as exc:
        raise UnreadableDocument("The DOCX could not be read") from exc


def assess(document: ExtractedDocument) -> QualityReport:
    """Builds the quality report for an extracted document."""
    issues: list[str] = []

    page_count = max(document.page_count, len(document.pages), 1)
    text = document.text
    density = len(text.strip()) / page_count

    pages_with_text = sum(1 for page in document.pages if page.text.strip())
    coverage = pages_with_text / page_count if document.pages else (1.0 if text else 0.0)

    unicode_ok = not any(char in text for char in _SUSPICIOUS_CHARS)
    if not unicode_ok:
        issues.append("the text contains replacement characters")

    # A page that looks like it has columns but could not be separated is not
    # silently accepted: the text layer's order is interleaved and the
    # extraction must go to a human.
    reading_order_ok = all(page.reading_order_ok for page in document.pages)
    if not reading_order_ok:
        issues.append("the text may be out of reading order")
    confidences = [
        page.ocr_confidence for page in document.pages if page.ocr_confidence is not None
    ]
    min_confidence = min(confidences) if confidences else None
    if min_confidence is not None and min_confidence < MIN_USABLE_CONFIDENCE:
        issues.append(f"the OCR confidence is low ({min_confidence:.0f}%)")

    if density < MIN_TEXT_DENSITY:
        issues.append(f"the text is too sparse ({density:.0f} characters per page)")

    if coverage < MIN_PAGE_COVERAGE:
        issues.append(f"only {coverage:.0%} of the pages produced text")

    if not text.strip():
        issues.append("no text could be extracted at all")

    return QualityReport(
        ok=not issues,
        text_density=round(density, 2),
        page_coverage=round(coverage, 4),
        unicode_ok=unicode_ok,
        reading_order_ok=reading_order_ok,
        min_ocr_confidence=round(min_confidence, 2) if min_confidence is not None else None,
        issues=tuple(issues),
    )


class DocumentStore:
    """Writes and reads ingested documents, their chunks and review entries."""

    def __init__(self, embedder: EmbeddingService) -> None:
        self._embedder = embedder

    async def store(
        self,
        session: AsyncSession,
        ingested: IngestedDocument,
        *,
        application_id: UUID | None = None,
        resume_file_id: UUID | None = None,
        sha256: str | None = None,
    ) -> tuple[ResumeDocument, list[list[float]]]:
        """Stores the document, its chunks and, when needed, a review entry.

        Returns the document and the chunk vectors for the current embedding
        model. An existing document reuses its stored chunks/vectors and only
        embeds missing or changed chunks.
        """
        digest = sha256 or hashlib.sha256(ingested.raw_text.encode("utf-8")).hexdigest()
        existing = await self._find(session, application_id, resume_file_id, digest)
        if existing is not None:
            logger.info(
                "Reusing document %s (%s)",
                existing.id,
                digest[:12],
            )
            vectors = await self._ensure_chunks(session, existing, ingested.chunks)
            return existing, vectors

        needs_review = not ingested.quality.ok
        document = ResumeDocument(
            resume_file_id=resume_file_id,
            application_id=application_id,
            sha256=digest,
            filename=ingested.info.filename,
            suffix=ingested.info.suffix,
            raw_text=ingested.raw_text,
            normalized_text=ingested.normalized_text,
            language=None,
            method=ingested.document.method,
            page_count=ingested.info.page_count,
            quality=asdict(ingested.quality),
            status=STATUS_NEEDS_REVIEW if needs_review else STATUS_ACCEPTED,
        )
        try:
            session.add(document)
            await session.flush()
        except IntegrityError:
            # A concurrent worker stored the same file first.
            await session.rollback()
            existing = await self._find(session, application_id, resume_file_id, digest)
            if existing is None:
                raise
            vectors = await self._ensure_chunks(session, existing, ingested.chunks)
            return existing, vectors

        vectors = await self._ensure_chunks(session, document, ingested.chunks)

        if needs_review:
            await self._open_review(session, document, application_id)

        logger.info(
            "Stored document %s (%s chunk(s), status=%s)",
            document.id,
            len(ingested.chunks),
            document.status,
        )
        return document, vectors

    async def _find(
        self,
        session: AsyncSession,
        application_id: UUID | None,
        resume_file_id: UUID | None,
        digest: str,
    ) -> ResumeDocument | None:
        """The document already stored for this owner and file hash."""
        statement = select(ResumeDocument).where(ResumeDocument.sha256 == digest)
        if application_id is not None:
            statement = statement.where(ResumeDocument.application_id == application_id)
        else:
            statement = statement.where(ResumeDocument.application_id.is_(None))
            if resume_file_id is not None:
                statement = statement.where(ResumeDocument.resume_file_id == resume_file_id)
            else:
                statement = statement.where(ResumeDocument.resume_file_id.is_(None))
        return (await session.exec(statement)).first()

    async def _ensure_chunks(
        self,
        session: AsyncSession,
        document: ResumeDocument,
        chunks: list[Chunk],
    ) -> list[list[float]]:
        """Replaces stale chunks and embeds only what has no vector yet."""
        current_indices = {chunk.index for chunk in chunks}
        stale = ResumeChunk.document_id == document.id
        if not current_indices:
            await session.exec(delete(ResumeChunk).where(stale))
            return []
        await session.exec(
            delete(ResumeChunk).where(
                stale,
                ~ResumeChunk.chunk_index.in_(current_indices),
            )
        )

        model = self._embedder.model_name
        existing_rows = (
            await session.exec(
                select(ResumeChunk).where(
                    ResumeChunk.document_id == document.id,
                    ResumeChunk.model == model,
                )
            )
        ).all()
        by_index = {row.chunk_index: row for row in existing_rows}
        has_provider = await self._embedder.has_embedding_provider()
        vectors: list[list[float]] = []

        for chunk in chunks:
            row = by_index.get(chunk.index)
            if row is None:
                vector = await self._embed_chunk(chunk.text) if has_provider else None
                row = ResumeChunk(
                    document_id=document.id,
                    chunk_index=chunk.index,
                    section=chunk.section,
                    text=chunk.text,
                    approx_tokens=chunk.approx_tokens,
                    model=model,
                    embedding=vector,
                )
                session.add(row)
            else:
                changed = row.text != chunk.text
                if changed:
                    row.text = chunk.text
                    row.section = chunk.section
                    row.approx_tokens = chunk.approx_tokens
                if (changed or row.embedding is None) and has_provider:
                    row.embedding = await self._embed_chunk(chunk.text)
            if row.embedding is not None:
                vectors.append(list(row.embedding))

        return vectors

    async def _embed_chunk(self, text: str) -> list[float] | None:
        try:
            return await self._embedder.embed_passage(text)
        except Exception as exc:
            logger.warning("Could not embed a chunk: %s", exc)
            return None

    async def get_document(
        self,
        session: AsyncSession,
        document_id: UUID,
        *,
        model: str | None = None,
    ) -> tuple[ResumeDocument, list[ResumeChunk]] | None:
        """Reads a stored document and its chunks for one embedding model."""
        document = await session.get(ResumeDocument, document_id)
        if document is None:
            return None
        chunks = (
            await session.exec(
                select(ResumeChunk)
                .where(
                    ResumeChunk.document_id == document_id,
                    ResumeChunk.model == (model or self._embedder.model_name),
                )
                .order_by(ResumeChunk.chunk_index)
            )
        ).all()
        return document, list(chunks)

    async def list_documents(
        self,
        session: AsyncSession,
        *,
        application_id: UUID | None = None,
        resume_file_id: UUID | None = None,
        sha256: str | None = None,
        limit: int = 50,
    ) -> list[ResumeDocument]:
        """Lists stored documents, newest first, filtered by any of their keys."""
        statement = select(ResumeDocument)
        if application_id is not None:
            statement = statement.where(ResumeDocument.application_id == application_id)
        if resume_file_id is not None:
            statement = statement.where(ResumeDocument.resume_file_id == resume_file_id)
        if sha256 is not None:
            statement = statement.where(ResumeDocument.sha256 == sha256)
        statement = statement.order_by(ResumeDocument.created_at.desc()).limit(limit)
        return list((await session.exec(statement)).all())

    async def list_reviews(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        application_id: UUID | None = None,
        limit: int = 50,
    ) -> list[ExtractionReview]:
        """Lists extraction-review queue entries, newest first."""
        statement = select(ExtractionReview)
        if status is not None:
            statement = statement.where(ExtractionReview.status == status)
        if application_id is not None:
            statement = statement.where(ExtractionReview.application_id == application_id)
        statement = statement.order_by(ExtractionReview.created_at.desc()).limit(limit)
        return list((await session.exec(statement)).all())

    async def _open_review(
        self,
        session: AsyncSession,
        document: ResumeDocument,
        application_id: UUID | None,
    ) -> None:
        """Puts the document in the manual review queue."""
        reason = "; ".join(
            document.quality.get("issues", []) or ["the extraction was not reliable"]
        )
        existing = (
            await session.exec(
                select(ExtractionReview).where(
                    ExtractionReview.document_id == document.id,
                    ExtractionReview.status == REVIEW_OPEN,
                )
            )
        ).first()
        if existing is not None:
            return

        session.add(
            ExtractionReview(
                document_id=document.id,
                application_id=application_id,
                reason=reason,
                status=REVIEW_OPEN,
            )
        )
