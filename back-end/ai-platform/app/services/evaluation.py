"""Validation, repair and sanitisation of model fit assessments.

The model supplies requirement checks, narrative ratings and rubric scores. A
small local model sometimes omits a requirement, returns checks for the wrong
list, quotes a paraphrase, gives too few narrative items or returns an
unusable rating block. This module completes missing checks and narrative with
targeted repair calls, reconciles every requirement to a grounded check, and
filters unsafe or unsupported narrative before the match is scored and stored.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

from app.core.exceptions import AllProvidersExhausted, NoActiveProvider
from app.schemas.ats import (
    RATING_FIELDS,
    AssessmentRepairSchema,
    ComponentRatings,
    FitAssessmentSchema,
    JobSpec,
    RequirementChecksSchema,
    ResumeExtractionSchema,
)
from app.services.orchestrator import LLMOrchestrator
from app.services.prompts import (
    EVALUATION_QUALITY_REPAIR_SYSTEM,
    EVALUATION_REPAIR_SYSTEM,
    evaluation_quality_repair_user_prompt,
    evaluation_repair_user_prompt,
)
from app.services.scoring import (
    fallback_ratings,
    missing_requirement_checks,
    reconcile_requirement_checks,
)
from app.services.text_utils import normalise_text, sanitise_evaluation

logger = logging.getLogger(__name__)

_QUALITY_REPAIR_ATTEMPTS = 2


def _keys(requirements: list[str]) -> set[str]:
    return {normalise_text(requirement) for requirement in requirements}


async def _repair_output[RepairT: BaseModel](
    orchestrator: LLMOrchestrator,
    schema: type[RepairT],
    *,
    system: str,
    user: str,
    label: str,
) -> RepairT | None:
    """Runs one optional repair call without losing the existing assessment."""
    try:
        return await orchestrator.structured_output(schema, system=system, user=user)
    except (NoActiveProvider, AllProvidersExhausted) as exc:
        logger.info("%s unavailable: %s", label, exc)
        return None
    except Exception as exc:
        logger.warning("%s failed: %s: %s", label, type(exc).__name__, exc)
        return None


def _fit_analysis_issue(text: str) -> bool:
    cleaned = text.strip()
    if not 20 <= len(cleaned) <= 1200:
        return True
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not 1 <= len(lines) <= 5:
        return True
    for line in lines:
        if not line.startswith("- "):
            return True
        bullet = line[2:].strip()
        if not bullet or len(bullet.split()) > 25:
            return True
    return False


def _count_issue(values: list[str], minimum: int, maximum: int) -> bool:
    return not minimum <= len(values) <= maximum


def _ratings_issue(ratings: ComponentRatings) -> bool:
    values = [getattr(ratings, field) for field in RATING_FIELDS]
    if any(value is None for value in values):
        return True
    return all(value <= 0.0 for value in values)


def assessment_quality_issues(assessment: FitAssessmentSchema) -> list[str]:
    """Content requirements the schema alone cannot enforce for the local model."""
    issues: list[str] = []
    if _fit_analysis_issue(assessment.fit_analysis):
        issues.append(
            'fit_analysis must be one to five "- " bullet points '
            "(20-1200 characters, at most 25 words each)."
        )
    if _count_issue(assessment.strengths, 2, 3):
        issues.append(
            f"strengths must contain two or three items (currently {len(assessment.strengths)})."
        )
    if _count_issue(assessment.risks, 2, 3):
        issues.append(f"risks must contain two or three items (currently {len(assessment.risks)}).")
    if len(assessment.interview_questions) != 3:
        issues.append(
            "interview_questions must contain exactly three items "
            f"(currently {len(assessment.interview_questions)})."
        )
    rating_values = [getattr(assessment.ratings, field) for field in RATING_FIELDS]
    if any(value is None for value in rating_values):
        issues.append(
            "ratings must include numbers from 0 to 100 for role, projects, "
            "certifications and education."
        )
    elif all(value <= 0.0 for value in rating_values):
        issues.append("ratings are all zero; rate every component that has evidence in the resume.")
    return issues


async def repair_requirement_checks(
    orchestrator: LLMOrchestrator,
    extracted: ResumeExtractionSchema,
    spec: JobSpec,
    resume_text: str,
    assessment: FitAssessmentSchema,
    *,
    max_chars: int,
) -> FitAssessmentSchema:
    """Makes one targeted model call for requirements that have no check item."""
    must_missing, nice_missing = missing_requirement_checks(
        spec.must_have_skills,
        spec.nice_to_have_skills,
        assessment,
    )
    if not must_missing and not nice_missing:
        return assessment

    repaired = await _repair_output(
        orchestrator,
        RequirementChecksSchema,
        system=EVALUATION_REPAIR_SYSTEM,
        user=evaluation_repair_user_prompt(
            extracted,
            spec,
            resume_text,
            must_missing,
            nice_missing,
            max_chars,
        ),
        label="Requirement repair pass",
    )
    if repaired is None:
        return assessment

    must_keys = _keys(must_missing)
    nice_keys = _keys(nice_missing)
    extra_must = [
        check
        for check in repaired.must_have_checks
        if normalise_text(check.requirement) in must_keys
    ]
    extra_nice = [
        check
        for check in repaired.nice_to_have_checks
        if normalise_text(check.requirement) in nice_keys
    ]
    logger.info(
        "Requirement repair returned %s must-have and %s nice-to-have check(s) for %s missing",
        len(extra_must),
        len(extra_nice),
        len(must_missing) + len(nice_missing),
    )
    return assessment.model_copy(
        update={
            "must_have_checks": [*assessment.must_have_checks, *extra_must],
            "nice_to_have_checks": [*assessment.nice_to_have_checks, *extra_nice],
        }
    )


def _merge_repaired_assessment(
    assessment: FitAssessmentSchema,
    repaired: AssessmentRepairSchema,
) -> FitAssessmentSchema:
    """Merge only the fields that the repair improved."""
    updates: dict[str, object] = {}
    if _fit_analysis_issue(assessment.fit_analysis) and not _fit_analysis_issue(
        repaired.fit_analysis
    ):
        updates["fit_analysis"] = repaired.fit_analysis
    if _count_issue(assessment.strengths, 2, 3) and (
        not _count_issue(repaired.strengths, 2, 3)
        or len(repaired.strengths) > len(assessment.strengths)
    ):
        updates["strengths"] = repaired.strengths
    if _count_issue(assessment.risks, 2, 3) and (
        not _count_issue(repaired.risks, 2, 3) or len(repaired.risks) > len(assessment.risks)
    ):
        updates["risks"] = repaired.risks
    if len(assessment.interview_questions) != 3 and (
        len(repaired.interview_questions) == 3
        or len(repaired.interview_questions) > len(assessment.interview_questions)
    ):
        updates["interview_questions"] = repaired.interview_questions
    if _ratings_issue(assessment.ratings):
        merged_values: dict[str, float | None] = {}
        for field in RATING_FIELDS:
            current = getattr(assessment.ratings, field)
            replacement = getattr(repaired.ratings, field)
            merged_values[field] = replacement if replacement is not None else current
        merged_ratings = ComponentRatings(**merged_values)
        if merged_ratings != assessment.ratings:
            updates["ratings"] = merged_ratings
    return assessment.model_copy(update=updates) if updates else assessment


async def repair_assessment_quality(
    orchestrator: LLMOrchestrator,
    extracted: ResumeExtractionSchema,
    spec: JobSpec,
    resume_text: str,
    assessment: FitAssessmentSchema,
    issues: list[str],
    *,
    max_chars: int,
    output_language: str = "en",
) -> FitAssessmentSchema | None:
    """Makes one targeted repair call for incomplete narrative or ratings."""
    repaired = await _repair_output(
        orchestrator,
        AssessmentRepairSchema,
        system=EVALUATION_QUALITY_REPAIR_SYSTEM,
        user=evaluation_quality_repair_user_prompt(
            extracted,
            spec,
            resume_text,
            assessment,
            issues,
            max_chars,
            output_language,
        ),
        label="Assessment quality repair",
    )
    if repaired is None:
        return None
    return _merge_repaired_assessment(assessment, repaired)


def _complete_ratings(
    assessment: FitAssessmentSchema,
    extracted: ResumeExtractionSchema,
    spec: JobSpec,
) -> FitAssessmentSchema:
    """Stores numeric ratings, using deterministic fallbacks for missing/zero blocks."""
    fallbacks = fallback_ratings(extracted, spec)
    current = {field: getattr(assessment.ratings, field) for field in RATING_FIELDS}
    if all(value is None or value <= 0.0 for value in current.values()):
        values = {field: fallbacks[field] for field in RATING_FIELDS}
    else:
        values = {
            field: current[field] if current[field] is not None else fallbacks[field]
            for field in RATING_FIELDS
        }
    return assessment.model_copy(update={"ratings": ComponentRatings(**values)})


async def finalise_assessment(
    orchestrator: LLMOrchestrator,
    extracted: ResumeExtractionSchema,
    spec: JobSpec,
    resume_text: str,
    assessment: FitAssessmentSchema,
    *,
    max_chars: int,
    repair: bool = True,
    output_language: str = "en",
) -> FitAssessmentSchema:
    """Repairs, reconciles and sanitises one assessment before scoring."""
    if repair:
        assessment = await repair_requirement_checks(
            orchestrator,
            extracted,
            spec,
            resume_text,
            assessment,
            max_chars=max_chars,
        )

    assessment = assessment.model_copy(
        update={
            "must_have_checks": reconcile_requirement_checks(
                spec.must_have_skills,
                assessment.must_have_checks,
                resume_text,
            ),
            "nice_to_have_checks": reconcile_requirement_checks(
                spec.nice_to_have_skills,
                assessment.nice_to_have_checks,
                resume_text,
            ),
        }
    )
    assessment = sanitise_evaluation(
        assessment,
        resume=extracted,
        resume_text=resume_text,
    )

    if repair:
        for _ in range(_QUALITY_REPAIR_ATTEMPTS):
            issues = assessment_quality_issues(assessment)
            if not issues:
                break
            repaired = await repair_assessment_quality(
                orchestrator,
                extracted,
                spec,
                resume_text,
                assessment,
                issues,
                max_chars=max_chars,
                output_language=output_language,
            )
            if repaired is None:
                break
            assessment = sanitise_evaluation(
                repaired,
                resume=extracted,
                resume_text=resume_text,
            )
        remaining = assessment_quality_issues(assessment)
        if remaining:
            logger.warning(
                "Assessment quality still incomplete after repair: %s",
                "; ".join(remaining),
            )

    return _complete_ratings(assessment, extracted, spec)


def evaluation_narrative_is_safe(
    assessment: FitAssessmentSchema,
    *,
    resume: ResumeExtractionSchema,
    resume_text: str,
) -> bool:
    """True when stored narrative survives the protected/experience filters."""
    cleaned = sanitise_evaluation(
        assessment,
        resume=resume,
        resume_text=resume_text,
    )
    return (
        cleaned.fit_analysis == assessment.fit_analysis
        and cleaned.strengths == assessment.strengths
        and cleaned.risks == assessment.risks
        and cleaned.interview_questions == assessment.interview_questions
    )
