from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api.deps import (
    get_document_store,
    get_matching_service,
    get_resume_service,
    require_internal_token,
)
from app.core.config import Settings, get_settings
from app.db import get_session
from app.models.documents import ResumeChunk, ResumeDocument
from app.schemas.ats import (
    EvaluateMatchRequest,
    EvaluateMatchResponse,
    ExtractionReviewResponse,
    ParseResumeResponse,
    StoredChunkResponse,
    StoredDocumentResponse,
)
from app.services.document import DocumentStore
from app.services.matching_service import MatchingService
from app.services.resume_service import ResumeService

router = APIRouter(prefix="/ats", dependencies=[Depends(require_internal_token)])


@router.post(
    "/resumes/parse",
    response_model=ParseResumeResponse,
    summary="Parse a PDF/DOCX resume and cache the extraction by SHA-256",
)
async def parse_resume(
    file: Annotated[UploadFile, File(description="PDF or DOCX resume")],
    resume_file_id: UUID | None = Form(default=None, description="Garage/core file id"),
    service: ResumeService = Depends(get_resume_service),
    settings: Settings = Depends(get_settings),
) -> ParseResumeResponse:
    content = await file.read(settings.max_resume_bytes + 1)
    parsed = await service.parse(file.filename, content, resume_file_id)
    return ParseResumeResponse(
        resume_analysis_id=parsed.record.id,
        sha256=parsed.sha256,
        cached=parsed.cached,
        extracted=parsed.extracted,
        summary=parsed.record.summary,
    )


@router.get(
    "/documents",
    response_model=list[StoredDocumentResponse],
    summary="List stored resume documents, newest first",
)
async def list_documents(
    application_id: UUID | None = None,
    resume_file_id: UUID | None = None,
    sha256: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    session: AsyncSession = Depends(get_session),
    store: DocumentStore = Depends(get_document_store),
) -> list[StoredDocumentResponse]:
    documents = await store.list_documents(
        session,
        application_id=application_id,
        resume_file_id=resume_file_id,
        sha256=sha256,
        limit=limit,
    )
    return [_document_response(document) for document in documents]


@router.get(
    "/documents/{document_id}",
    response_model=StoredDocumentResponse,
    summary="Read a stored document with its chunks and vectors",
)
async def get_document(
    document_id: UUID,
    model: str | None = Query(default=None, description="Embedding model to read chunks for"),
    session: AsyncSession = Depends(get_session),
    store: DocumentStore = Depends(get_document_store),
) -> StoredDocumentResponse:
    stored = await store.get_document(session, document_id, model=model)
    if stored is None:
        raise HTTPException(status_code=404, detail="Stored document was not found")
    document, chunks = stored
    return _document_response(document, chunks)


@router.get(
    "/reviews",
    response_model=list[ExtractionReviewResponse],
    summary="List the extraction review queue",
)
async def list_reviews(
    status: str | None = None,
    application_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    session: AsyncSession = Depends(get_session),
    store: DocumentStore = Depends(get_document_store),
) -> list[ExtractionReviewResponse]:
    reviews = await store.list_reviews(
        session,
        status=status,
        application_id=application_id,
        limit=limit,
    )
    return [ExtractionReviewResponse.model_validate(review) for review in reviews]


def _document_response(
    document: ResumeDocument,
    chunks: list[ResumeChunk] | None = None,
) -> StoredDocumentResponse:
    return StoredDocumentResponse(
        id=document.id,
        resume_file_id=document.resume_file_id,
        application_id=document.application_id,
        sha256=document.sha256,
        filename=document.filename,
        suffix=document.suffix,
        method=document.method,
        page_count=document.page_count,
        quality=document.quality,
        status=document.status,
        created_at=document.created_at,
        chunks=[StoredChunkResponse.model_validate(chunk) for chunk in chunks or []],
    )


@router.post(
    "/matches/evaluate",
    response_model=EvaluateMatchResponse,
    summary="Score a parsed resume against a job description",
)
async def evaluate_match(
    payload: EvaluateMatchRequest,
    service: MatchingService = Depends(get_matching_service),
) -> EvaluateMatchResponse:
    return await service.evaluate(payload)
