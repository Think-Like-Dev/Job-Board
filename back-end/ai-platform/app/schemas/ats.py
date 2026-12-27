"""ATS request/response schemas."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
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


class ResumeSummarySchema(BaseModel):
    """The one field repaired when an extraction has no usable summary."""

    executive_summary: str = ""

    @field_validator("executive_summary", mode="before")
    @classmethod
    def _coerce_text(cls, value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return " ".join(str(item).strip() for item in value if str(item).strip())
        return str(value).strip()


class ComponentScores(BaseModel):
    skills: float = 0.0
    experience: float = 0.0
    semantic: float = 0.0
    role: float = 0.0
    projects: float = 0.0
    certifications: float = 0.0
    education: float = 0.0


@dataclass(frozen=True)
class DeterministicScore:
    score: float
    components: ComponentScores
    matching_skills: list[str]
    missing_skills: list[str]
    knockout_reason: str | None = None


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


# The fit analysis is a short list, not a paragraph: the recruiter scans it.
MAX_FIT_BULLETS = 5

# A line that already is a bullet: "- ", "* ", "• " or "1. ".
_BULLET = re.compile(r"^(?:[-*•]|\d+[.)])\s+")


class SeniorityLevel(StrEnum):
    JUNIOR = "junior"
    MID = "mid"
    SENIOR = "senior"
    LEAD = "lead"
    UNKNOWN = "unknown"


class JobSpec(BaseModel):
    title: str = ""
    seniority: SeniorityLevel = SeniorityLevel.UNKNOWN
    min_years_experience: float = 0.0
    must_have_skills: list[str] = Field(default_factory=list)
    nice_to_have_skills: list[str] = Field(default_factory=list)
    required_certifications: list[str] = Field(default_factory=list)
    required_education: str | None = None
    summary: str = ""


class RequirementCheck(BaseModel):
    """Whether the resume shows one requirement, with a supporting quote."""

    requirement: str = ""
    matched: bool = False
    evidence: str = ""

    @field_validator("requirement", "evidence", mode="before")
    @classmethod
    def _coerce_text(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("matched", mode="before")
    @classmethod
    def _coerce_matched(cls, value: object) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().casefold() in {"true", "yes", "1", "matched"}
        return bool(value)


RATING_FIELDS: tuple[str, ...] = ("role", "projects", "certifications", "education")


class ComponentRatings(BaseModel):
    """The model's 0-100 rubric for components it has to judge semantically."""

    role: float | None = None
    projects: float | None = None
    certifications: float | None = None
    education: float | None = None

    @field_validator(*RATING_FIELDS, mode="before")
    @classmethod
    def _coerce_score(cls, value: object) -> float | None:
        if value is None or value == "":
            return None
        try:
            return max(0.0, min(100.0, float(value)))
        except TypeError, ValueError:
            return None


def _coerce_ratings(value: object) -> object:
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except TypeError, ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return value


def _item_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return " ".join(_item_text(item) for item in value.values()).strip()
    return str(value).strip()


class QualitativeEvaluationSchema(BaseModel):
    """The LLM's narrative about the fit."""

    fit_analysis: str = ""
    strengths: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    interview_questions: list[str] = Field(default_factory=list)

    @field_validator("fit_analysis", mode="before")
    @classmethod
    def _coerce_text(cls, value: object) -> str:
        """A small model sometimes answers the narrative as a list."""
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            lines = [str(item).strip() for item in value if str(item).strip()]
            return "\n".join(f"- {line}" for line in lines)
        return str(value)

    @field_validator("strengths", "risks", "interview_questions", mode="before")
    @classmethod
    def _coerce_list(cls, value: object) -> list[str]:
        """Accepts a string, a dict or a list for the three bullet fields."""
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            try:
                parsed = json.loads(text)
            except TypeError, ValueError:
                parsed = None
            if isinstance(parsed, list):
                return [line for line in map(_item_text, parsed) if line]
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            return lines if len(lines) > 1 else [text]
        if isinstance(value, dict):
            return [line for line in map(_item_text, value.values()) if line]
        if isinstance(value, (list, tuple)):
            return [line for line in map(_item_text, value) if line]
        return [str(value)]

    @field_validator("fit_analysis", mode="after")
    @classmethod
    def _tidy_summary(cls, value: str) -> str:
        """Keeps a bulleted summary to five bullets, one per line."""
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
        """Trims, drops empties and repeats, and keeps the three asked for."""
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


def _coerce_checks(value: object) -> object:
    """Accepts a keyed object (`{"Python": true}`) as well as a list."""
    if value is None:
        return []
    if isinstance(value, dict):
        checks: list[dict[str, object]] = []
        for requirement, item in value.items():
            if isinstance(item, dict):
                checks.append({"requirement": requirement, **item})
            else:
                checks.append({"requirement": requirement, "matched": item})
        return checks
    if isinstance(value, list):
        checks = []
        for item in value:
            if isinstance(item, BaseModel):
                checks.append(item.model_dump())
            elif isinstance(item, dict):
                checks.append(item)
            elif isinstance(item, str):
                checks.append({"requirement": item, "matched": True})
            else:
                checks.append({"requirement": _item_text(item), "matched": bool(item)})
        return checks
    return value


class FitAssessmentSchema(QualitativeEvaluationSchema):
    """The model's complete judgement of a resume against a job spec.

    The model checks every requirement with a supporting quote and rates the
    components that need semantic judgement. The service validates every quote
    against the resume text, computes experience from dates and embeddings in
    code, and aggregates the seven score components.
    """

    must_have_checks: list[RequirementCheck] = Field(default_factory=list)
    nice_to_have_checks: list[RequirementCheck] = Field(default_factory=list)
    ratings: ComponentRatings = Field(default_factory=ComponentRatings)

    @field_validator("must_have_checks", "nice_to_have_checks", mode="before")
    @classmethod
    def _coerce_checks(cls, value: object) -> object:
        return _coerce_checks(value)

    @field_validator("ratings", mode="before")
    @classmethod
    def _coerce_ratings(cls, value: object) -> object:
        return _coerce_ratings(value)


class AssessmentRepairSchema(QualitativeEvaluationSchema):
    """A complete narrative and rubric reply for repairing an invalid assessment."""

    ratings: ComponentRatings = Field(default_factory=ComponentRatings)

    @field_validator("ratings", mode="before")
    @classmethod
    def _coerce_ratings(cls, value: object) -> object:
        return _coerce_ratings(value)


class RequirementChecksSchema(BaseModel):
    """The repair pass returns checks only, one per missing requirement."""

    must_have_checks: list[RequirementCheck] = Field(default_factory=list)
    nice_to_have_checks: list[RequirementCheck] = Field(default_factory=list)

    @field_validator("must_have_checks", "nice_to_have_checks", mode="before")
    @classmethod
    def _coerce_checks(cls, value: object) -> object:
        return _coerce_checks(value)
