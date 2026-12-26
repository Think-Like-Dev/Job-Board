"""Validation, repair and sanitisation of model fit assessments.

The model supplies requirement checks and narrative ratings. A small local
model sometimes omits a requirement, returns checks for the wrong list, or
quotes a paraphrase. This module completes missing checks with one targeted
repair call, reconciles every requirement to a grounded check, and filters
unsafe or unsupported narrative before the match is scored and stored.
"""

from __future__ import annotations

import logging

from app.core.exceptions import AllProvidersExhausted, NoActiveProvider
from app.schemas.ats import (
    FitAssessmentSchema,
    JobSpec,
    RequirementChecksSchema,
    ResumeExtractionSchema,
)
from app.services.orchestrator import LLMOrchestrator
from app.services.prompts import EVALUATION_REPAIR_SYSTEM, evaluation_repair_user_prompt
from app.services.scoring import missing_requirement_checks, reconcile_requirement_checks
from app.services.text_utils import normalise_text, sanitise_evaluation

logger = logging.getLogger(__name__)


def _keys(requirements: list[str]) -> set[str]:
    return {normalise_text(requirement) for requirement in requirements}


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

    try:
        repaired = await orchestrator.structured_output(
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
        )
    except (NoActiveProvider, AllProvidersExhausted) as exc:
        logger.info("Requirement repair pass unavailable: %s", exc)
        return assessment
    except Exception as exc:
        # A repair failure must not lose the usable assessment already returned.
        logger.warning("Requirement repair pass failed: %s: %s", type(exc).__name__, exc)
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


async def finalise_assessment(
    orchestrator: LLMOrchestrator,
    extracted: ResumeExtractionSchema,
    spec: JobSpec,
    resume_text: str,
    assessment: FitAssessmentSchema,
    *,
    max_chars: int,
    repair: bool = True,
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
    return sanitise_evaluation(
        assessment,
        resume=extracted,
        resume_text=resume_text,
    )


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
