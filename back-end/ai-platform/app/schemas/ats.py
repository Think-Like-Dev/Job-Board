"""ATS request/response schemas."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ExperienceEntry(BaseModel):
    company: str = ""
    role: str = ""
    start_date: str | None = None
    end_date: str | None = None
    achievements: list[str] = Field(default_factory=list)

class EducationEntry(BaseModel):
    institution: str = ""
    degree: str = ""
    field_of_study: str | None = None
    graduation_year: int | None = None

class ResumeExtractionSchema(BaseModel):
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    skills: list[str] = Field(default_factory=list)
    experience: list[ExperienceEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    projects: list[str] = Field(default_factory=list)
    executive_summary: str = ""

class ComponentScores(BaseModel):
    skills: float = 0.0
    experience: float = 0.0
    semantic: float = 0.0
    role: float = 0.0
    projects: float = 0.0
    certifications: float = 0.0
    education: float = 0.0

MAX_FIT_BULLETS = 5

_BULLET = re.compile(r"^(?:[-*•]|\d+[.)])\s+")

class SeniorityLevel(StrEnum):
    JUNIOR = "junior"
    MID = "mid"
    SENIOR = "senior"
    LEAD = "lead"
    UNKNOWN = "unknown"

class KnockoutRequirements(BaseModel):
    requires_work_authorization: bool = False
    onsite_only: bool = False
    max_notice_days: int | None = None

class JobSpec(BaseModel):
    title: str = ""
    seniority: SeniorityLevel = SeniorityLevel.UNKNOWN
    min_years_experience: float = 0.0
    must_have_skills: list[str] = Field(default_factory=list)
    nice_to_have_skills: list[str] = Field(default_factory=list)
    required_certifications: list[str] = Field(default_factory=list)
    required_education: str | None = None
    knockouts: KnockoutRequirements = Field(default_factory=KnockoutRequirements)
    summary: str = ""

class QualitativeEvaluationSchema(BaseModel):
    """The LLM's narrative about the fit.

    Every field is optional on purpose: when no model is configured the
    deterministic score is still produced and stored, and the result is
    reported as "score only" instead of "scored".
    """

    fit_analysis: str = ""
    strengths: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    interview_questions: list[str] = Field(default_factory=list)

    @field_validator("fit_analysis", mode="after")
    @classmethod
    def _tidy_summary(cls, value: str) -> str:
        """Keeps a bulleted summary to five bullets, one per line.

        Older assessments - and a model that ignores the instruction - answer
        with a paragraph. That is left as it is: the recruiter reads it, and
        turning prose into bullets in code would only invent structure.
        """
        lines = [line.strip() for line in value.splitlines() if line.strip()]
        bullets = [line for line in lines if _BULLET.match(line)]
        if not bullets or len(bullets) != len(lines):
            return value.strip()

        cleaned: list[str] = []
        for line in bullets:
            text = _BULLET.sub("", line).strip()
            if text:
                cleaned.append(f"- {text}")
        return "\n".join(cleaned[:MAX_FIT_BULLETS])

    @field_validator("strengths", "risks", "interview_questions", mode="after")
    @classmethod
    def _tidy_list(cls, values: list[str]) -> list[str]:
        """Trims, drops empties and repeats, and keeps the three asked for.

        A small model tends to answer with more than it was asked for, and to
        repeat an entry; the recruiter's panel has room for three, and the
        event contract says three.
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in values:
            text = item.strip()
            key = text.casefold()
            if not text or key in seen:
                continue
            seen.add(key)
            cleaned.append(text)
        return cleaned[:3]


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
