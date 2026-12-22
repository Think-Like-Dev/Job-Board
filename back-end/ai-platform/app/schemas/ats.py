"""ATS request/response schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.resume import ResumeExtractionSchema
from app.schemas.scoring import ComponentScores


class ParseResumeResponse(BaseModel):
    resume_analysis_id: UUID
    sha256: str
    cached: bool
    extracted: ResumeExtractionSchema
    summary: str


class EvaluateMatchRequest(BaseModel):
    resume_analysis_id: UUID
    job_description_text: str = Field(min_length=50, max_length=100_000)
    application_id: UUID | None = None
    candidate_id: UUID | None = None
    job_id: UUID | None = None


class EvaluateMatchResponse(BaseModel):
    candidate_job_match_id: UUID
    score: float
    component_scores: ComponentScores
    matching_skills: list[str]
    missing_skills: list[str]
    fit_analysis: str
    strengths: list[str]
    risks: list[str]
    interview_questions: list[str]
    knockout_reason: str | None = None


class StoredChunkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    chunk_index: int
    section: str
    text: str
    approx_tokens: int
    model: str
    embedding: list[float] | None = None


class StoredDocumentResponse(BaseModel):
    id: UUID
    resume_file_id: UUID | None = None
    application_id: UUID | None = None
    sha256: str
    filename: str | None = None
    suffix: str
    method: str
    page_count: int
    quality: dict[str, Any]
    status: str
    created_at: datetime
    chunks: list[StoredChunkResponse] = Field(default_factory=list)


class ExtractionReviewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    document_id: UUID
    application_id: UUID | None = None
    reason: str
    status: str
    created_at: datetime
    resolved_at: datetime | None = None
