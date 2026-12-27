"""Deterministic scoring primitives. No LLM or database access here.

The model decides whether a requirement is met and quotes its evidence; this
module only verifies that the quote exists in the resume text, parses dates,
reads embeddings and aggregates the seven components into one score.
"""

from __future__ import annotations

import math
from datetime import date

from app.schemas.ats import (
    RATING_FIELDS,
    ComponentScores,
    DeterministicScore,
    ExperienceEntry,
    FitAssessmentSchema,
    JobSpec,
    RequirementCheck,
    ResumeExtractionSchema,
)
from app.services.text_utils import (
    evidence_is_grounded,
    grounded_evidence,
    is_grounded,
    merged_experience_months,
    normalise_text,
)

WEIGHTS: dict[str, float] = {
    "skills": 0.35,
    "experience": 0.20,
    "semantic": 0.20,
    "role": 0.10,
    "projects": 0.05,
    "certifications": 0.05,
    "education": 0.05,
}


def _unique(requirements: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for requirement in requirements:
        text = " ".join(requirement.split())
        key = normalise_text(text)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _checks_by_requirement(
    checks: list[RequirementCheck],
) -> dict[str, RequirementCheck]:
    by_requirement: dict[str, RequirementCheck] = {}
    for check in checks:
        key = normalise_text(check.requirement)
        if key and key not in by_requirement:
            by_requirement[key] = check
    return by_requirement


def _model_match_is_supported(
    requirement: str,
    check: RequirementCheck | None,
    resume_text: str,
) -> bool:
    """A model match counts only when its quote exists and names the requirement."""
    return bool(
        check
        and check.matched
        and check.evidence
        and evidence_is_grounded(check.evidence, resume_text)
        and is_grounded(requirement, check.evidence)
    )


def _direct_requirement_match(requirement: str, resume_text: str) -> bool:
    """Direct phrase fallback; an empty resume cannot ground a requirement."""
    return bool(normalise_text(resume_text)) and is_grounded(requirement, resume_text)


def missing_requirement_checks(
    must_have: list[str],
    nice_to_have: list[str],
    assessment: FitAssessmentSchema,
) -> tuple[list[str], list[str]]:
    """Requirements that have no check item at all in the model's answer."""
    must_keys = {normalise_text(check.requirement) for check in assessment.must_have_checks}
    nice_keys = {normalise_text(check.requirement) for check in assessment.nice_to_have_checks}
    must_missing = [
        requirement
        for requirement in _unique(must_have)
        if normalise_text(requirement) not in must_keys
    ]
    nice_missing = [
        requirement
        for requirement in _unique(nice_to_have)
        if normalise_text(requirement) not in nice_keys
    ]
    return must_missing, nice_missing


def reconcile_requirement_checks(
    requirements: list[str],
    checks: list[RequirementCheck],
    resume_text: str,
) -> list[RequirementCheck]:
    """Returns exactly one grounded check per requirement, in requirement order.

    The model's grounded, supporting quote is kept. Otherwise a reviewer's
    requirement is matched deterministically when the resume itself contains
    that phrase; extra or paraphrased check items are dropped.
    """
    by_requirement = _checks_by_requirement(checks)
    reconciled: list[RequirementCheck] = []
    for requirement in _unique(requirements):
        check = by_requirement.get(normalise_text(requirement))
        if _model_match_is_supported(requirement, check, resume_text):
            reconciled.append(
                RequirementCheck(
                    requirement=requirement,
                    matched=True,
                    evidence=check.evidence,
                )
            )
        elif _direct_requirement_match(requirement, resume_text):
            reconciled.append(
                RequirementCheck(
                    requirement=requirement,
                    matched=True,
                    evidence=grounded_evidence(requirement, resume_text) or requirement,
                )
            )
        else:
            reconciled.append(RequirementCheck(requirement=requirement, matched=False, evidence=""))
    return reconciled


def validate_requirement_checks(
    requirements: list[str],
    checks: list[RequirementCheck],
    resume_text: str,
) -> tuple[list[str], list[str]]:
    """Splits requirements into model/grounded matches and the rest."""
    by_requirement = _checks_by_requirement(checks)
    matched: list[str] = []
    missing: list[str] = []
    for requirement in _unique(requirements):
        check = by_requirement.get(normalise_text(requirement))
        grounded = _model_match_is_supported(requirement, check, resume_text) or (
            _direct_requirement_match(requirement, resume_text)
        )
        (matched if grounded else missing).append(requirement)
    return matched, missing


def _fallback_checks(
    requirements: list[str],
    resume_text: str,
) -> tuple[list[str], list[str]]:
    """Degraded check used when no usable assessment is available."""
    matched: list[str] = []
    missing: list[str] = []
    for requirement in _unique(requirements):
        if _direct_requirement_match(requirement, resume_text):
            matched.append(requirement)
        else:
            missing.append(requirement)
    return matched, missing


def _assessment_is_empty(assessment: FitAssessmentSchema | None) -> bool:
    if assessment is None:
        return True
    return not (
        assessment.fit_analysis
        or assessment.strengths
        or assessment.risks
        or assessment.interview_questions
        or assessment.must_have_checks
        or assessment.nice_to_have_checks
        or any((getattr(assessment.ratings, field) or 0.0) > 0 for field in RATING_FIELDS)
    )


def score_requirements(
    must_have: list[str],
    nice_to_have: list[str],
    assessment: FitAssessmentSchema | None,
    resume_text: str,
) -> tuple[float, list[str], list[str]]:
    """0.70 must-have coverage + 0.30 nice-to-have coverage.

    No requirement lists at all means the JD says nothing about skills, so the
    component scores nothing and is excluded from the weighted total.
    """
    must_have = _unique(must_have)
    nice_to_have = [
        item
        for item in _unique(nice_to_have)
        if normalise_text(item) not in {normalise_text(req) for req in must_have}
    ]
    if not must_have and not nice_to_have:
        return 0.0, [], []

    if _assessment_is_empty(assessment):
        must_matched, must_missing = _fallback_checks(must_have, resume_text)
        nice_matched, _ = _fallback_checks(nice_to_have, resume_text)
    else:
        must_matched, must_missing = validate_requirement_checks(
            must_have, assessment.must_have_checks, resume_text
        )
        nice_matched, _ = validate_requirement_checks(
            nice_to_have, assessment.nice_to_have_checks, resume_text
        )

    must_score = len(must_matched) / len(must_have) * 100.0 if must_have else 0.0
    nice_score = len(nice_matched) / len(nice_to_have) * 100.0 if nice_to_have else 0.0
    if must_have and nice_to_have:
        score = 0.70 * must_score + 0.30 * nice_score
    else:
        score = must_score if must_have else nice_score

    return score, must_matched + nice_matched, must_missing


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def _grounded_fraction(terms: list[str], text: str) -> float:
    if not terms or not normalise_text(text):
        return 0.0
    return sum(1 for term in terms if is_grounded(term, text)) / len(terms) * 100.0


def _fallback_role(resume: ResumeExtractionSchema, spec: JobSpec) -> float:
    roles_text = " ".join(entry.role for entry in resume.experience if entry.role)
    if normalise_text(roles_text) and is_grounded(spec.title, roles_text):
        return 100.0
    return 0.0


def _fallback_projects(resume: ResumeExtractionSchema, spec: JobSpec) -> float:
    project_text = " ".join(
        [
            *resume.projects,
            *(achievement for entry in resume.experience for achievement in entry.achievements),
        ]
    )
    return _grounded_fraction(spec.must_have_skills, project_text)


def _fallback_certifications(resume: ResumeExtractionSchema, spec: JobSpec) -> float:
    return _grounded_fraction(spec.required_certifications, " | ".join(resume.certifications))


def _fallback_education(resume: ResumeExtractionSchema, spec: JobSpec) -> float:
    if not spec.required_education:
        return 0.0
    education_text = " | ".join(
        " ".join(part for part in (entry.degree, entry.field_of_study, entry.institution) if part)
        for entry in resume.education
    )
    return (
        100.0
        if normalise_text(education_text) and is_grounded(spec.required_education, education_text)
        else 0.0
    )


def fallback_ratings(
    resume: ResumeExtractionSchema,
    spec: JobSpec,
) -> dict[str, float]:
    """Deterministic stand-ins for rubric ratings the model did not supply."""
    return {
        "role": _clamp(_fallback_role(resume, spec)),
        "projects": _clamp(_fallback_projects(resume, spec)),
        "certifications": _clamp(_fallback_certifications(resume, spec)),
        "education": _clamp(_fallback_education(resume, spec)),
    }


def _rating(
    assessment: FitAssessmentSchema | None,
    field: str,
    fallback: float,
) -> float:
    if assessment is None:
        return _clamp(fallback)
    value = getattr(assessment.ratings, field)
    if value is None:
        return _clamp(fallback)
    return _clamp(value)


def _applicable_components(spec: JobSpec, has_vectors: bool) -> dict[str, bool]:
    """Components the JD actually asks about; the rest are excluded from scoring."""
    return {
        "skills": bool(spec.must_have_skills or spec.nice_to_have_skills),
        "experience": spec.min_years_experience > 0,
        "semantic": has_vectors,
        "role": bool(spec.title.strip()),
        "projects": bool(spec.must_have_skills),
        "certifications": bool(spec.required_certifications),
        "education": bool(spec.required_education),
    }


def merged_months(entries: list[ExperienceEntry], today: date) -> float:
    return merged_experience_months(entries, today)


def score_experience(
    entries: list[ExperienceEntry],
    spec: JobSpec,
    today: date | None = None,
) -> float:
    """Coverage of the stated minimum experience, from merged dated roles."""
    today = today or date.today()
    required = spec.min_years_experience
    years = merged_months(entries, today) / 12.0
    if required <= 0:
        return 100.0
    return min(100.0, years / required * 100.0)


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


def score_semantic(
    candidate_vectors: list[list[float]],
    job_vector: list[float] | None,
) -> float:
    """The best similarity between a job and the candidate's chunks.

    A resume is a set of chunks (skills, one role, one qualification), so the
    match is the best chunk against the job, not one vector against another.
    """
    if not job_vector or not candidate_vectors:
        return 0.0

    best = max(cosine_similarity(candidate, job_vector) for candidate in candidate_vectors)
    return max(0.0, min(1.0, best)) * 100.0


def score_candidate(
    resume: ResumeExtractionSchema,
    spec: JobSpec,
    resume_text: str = "",
    assessment: FitAssessmentSchema | None = None,
    resume_vectors: list[list[float]] | None = None,
    job_vector: list[float] | None = None,
    today: date | None = None,
) -> DeterministicScore:
    """Aggregates the seven components into one score.

    The model supplies requirement checks and rubric ratings; code verifies
    evidence against ``resume_text``, computes experience from dated roles
    and semantic similarity from embeddings, then renormalises the weights of
    the applicable components.
    """
    skills, matching_skills, missing_skills = score_requirements(
        spec.must_have_skills,
        spec.nice_to_have_skills,
        assessment,
        resume_text,
    )
    candidate_vectors = resume_vectors or []
    applicable = _applicable_components(spec, bool(candidate_vectors and job_vector))
    components = ComponentScores(
        skills=round(skills, 2),
        experience=round(
            score_experience(resume.experience, spec, today) if applicable["experience"] else 0.0,
            2,
        ),
        semantic=round(
            score_semantic(candidate_vectors, job_vector) if applicable["semantic"] else 0.0,
            2,
        ),
        role=round(
            _rating(assessment, "role", _fallback_role(resume, spec))
            if applicable["role"]
            else 0.0,
            2,
        ),
        projects=round(
            _rating(assessment, "projects", _fallback_projects(resume, spec))
            if applicable["projects"]
            else 0.0,
            2,
        ),
        certifications=round(
            _rating(
                assessment,
                "certifications",
                _fallback_certifications(resume, spec),
            )
            if applicable["certifications"]
            else 0.0,
            2,
        ),
        education=round(
            _rating(assessment, "education", _fallback_education(resume, spec))
            if applicable["education"]
            else 0.0,
            2,
        ),
    )

    active_weight = sum(weight for component, weight in WEIGHTS.items() if applicable[component])
    weighted = (
        sum(
            weight * getattr(components, component)
            for component, weight in WEIGHTS.items()
            if applicable[component]
        )
        / active_weight
        if active_weight
        else 0.0
    )
    return DeterministicScore(
        score=round(min(100.0, max(0.0, weighted)), 2),
        components=components,
        matching_skills=matching_skills,
        missing_skills=missing_skills,
    )
