"""Deterministic scoring primitives. No LLM or database access here."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.core.constants import WEIGHTS_VERSION
from app.schemas.ats import (
    ComponentScores,
    EducationEntry,
    ExperienceEntry,
    JobSpec,
    ResumeExtractionSchema,
    SeniorityLevel,
)


@dataclass(frozen=True)
class DeterministicScore:
    score: float
    components: ComponentScores
    matching_skills: list[str]
    missing_skills: list[str]
    knockout_reason: str | None


_ALIASES = {
    "react js": "react",
    "react.js": "react",
    "reactjs": "react",
    "node": "nodejs",
    "node js": "nodejs",
    "node.js": "nodejs",
    "postgres": "postgresql",
    "postgre sql": "postgresql",
    "js": "javascript",
    "ts": "typescript",
    "golang": "go",
    "k8s": "kubernetes",
}

_COMPOUND = {"c++": "cpp", "c#": "csharp", ".net": "dotnet"}


def _normalise(value: str) -> str:
    text = value.lower().strip()
    for token, replacement in _COMPOUND.items():
        text = text.replace(token, f" {replacement} ")
    text = re.sub(r"\(.*?\)", " ", text)  # drop "(3.11)" style detail
    text = re.sub(r"(?<=[a-z])\d+(?:\.\d+)*", " ", text)  # python3.11 -> python
    text = re.sub(r"\b\d+(?:\.\d+)*\b", " ", text)  # 3.11 -> (gone)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    normalised = " ".join(text.split())
    return _ALIASES.get(normalised, normalised)


def skill_tokens(value: str) -> set[str]:
    return set(_normalise(value).split())


def contains_skill(text: str, skill: str) -> bool:
    """True when every word of ``skill`` appears in ``text``."""
    wanted = skill_tokens(skill)
    return bool(wanted) and wanted <= skill_tokens(text)


def score_skills(
    candidate_skills: list[str],
    must_have: list[str],
    nice_to_have: list[str],
) -> tuple[float, list[str], list[str]]:
    """0.70 must-have coverage + 0.30 nice-to-have coverage.

    No requirement lists at all means the JD says nothing about skills, so the
    component is worth nothing; an empty JD must not look like a perfect match.
    """
    candidate = {_normalise(skill) for skill in candidate_skills}
    must_hits = [skill for skill in must_have if _normalise(skill) in candidate]
    nice_hits = [skill for skill in nice_to_have if _normalise(skill) in candidate]
    missing = [skill for skill in must_have if _normalise(skill) not in candidate]

    if not must_have and not nice_to_have:
        return 0.0, [], []

    must_score = len(must_hits) / len(must_have) * 100.0 if must_have else 0.0
    nice_score = len(nice_hits) / len(nice_to_have) * 100.0 if nice_to_have else 0.0
    if must_have and nice_to_have:
        score = 0.70 * must_score + 0.30 * nice_score
    else:
        score = must_score if must_have else nice_score

    return score, must_hits + nice_hits, missing


_DATE_FORMATS = ("%Y-%m", "%Y-%m-%d", "%b %Y", "%B %Y", "%Y")

_FRESHNESS_DAYS = 730

_FRESHNESS_PENALTY = 0.85


def parse_month(value: str | None) -> date | None:
    if not value:
        return None
    cleaned = value.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _intervals(entries: list[ExperienceEntry], today: date) -> list[tuple[date, date]]:
    intervals: list[tuple[date, date]] = []
    for entry in entries:
        start = parse_month(entry.start_date)
        if start is None:
            continue
        end = parse_month(entry.end_date) or today
        if end >= start:
            intervals.append((start, end))
    return sorted(intervals)


def merged_months(entries: list[ExperienceEntry], today: date) -> float:
    intervals = _intervals(entries, today)
    if not intervals:
        return 0.0

    total_days = 0
    current_start, current_end = intervals[0]
    for start, end in intervals[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
        else:
            total_days += (current_end - current_start).days
            current_start, current_end = start, end
    total_days += (current_end - current_start).days
    return total_days / 30.4375


def score_experience(
    entries: list[ExperienceEntry],
    spec: JobSpec,
    today: date | None = None,
) -> float:
    today = today or date.today()
    years = merged_months(entries, today) / 12.0
    required = spec.min_years_experience

    base = 100.0 if required <= 0 else min(100.0, years / required * 100.0)

    if spec.must_have_skills:
        cutoff = today - timedelta(days=_FRESHNESS_DAYS)
        recent_text = " ".join(
            " ".join([entry.role, entry.company, *entry.achievements])
            for entry in entries
            if (parse_month(entry.end_date) or today) >= cutoff
        ).lower()
        if not any(contains_skill(recent_text, skill) for skill in spec.must_have_skills):
            base *= _FRESHNESS_PENALTY

    return base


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


WEIGHTS: dict[str, float] = {
    "skills": 0.35,
    "experience": 0.20,
    "semantic": 0.20,
    "role": 0.10,
    "projects": 0.05,
    "certifications": 0.05,
    "education": 0.05,
}

_STOPWORDS = {
    "a",
    "an",
    "and",
    "at",
    "developer",
    "engineer",
    "for",
    "in",
    "of",
    "the",
}

_LEVELS = {
    "intern": 0,
    "junior": 1,
    "mid": 2,
    "middle": 2,
    "senior": 3,
    "lead": 4,
    "staff": 4,
    "principal": 5,
}

_DEGREE_RANKS = (
    ("phd", 5),
    ("doctor", 5),
    ("master", 4),
    ("mba", 4),
    ("bachelor", 3),
    ("b.tech", 3),
    ("b.sc", 3),
    ("associate", 2),
    ("diploma", 2),
    ("high school", 1),
)


def _tokens(value: str) -> set[str]:
    return {
        token for token in re.findall(r"[a-z0-9+#.]+", value.lower()) if token not in _STOPWORDS
    }


_TITLE_REPLACEMENTS = (
    ("front end", "frontend"),
    ("front-end", "frontend"),
    ("back end", "backend"),
    ("back-end", "backend"),
    ("full stack", "fullstack"),
    ("full-stack", "fullstack"),
    ("machine learning", "ml"),
    ("artificial intelligence", "ai"),
)


def _title_tokens(value: str) -> set[str]:
    lowered = (value or "").lower()
    for old, new in _TITLE_REPLACEMENTS:
        lowered = lowered.replace(old, new)
    return _tokens(lowered)


def _infer_level(title: str) -> int | None:
    tokens = _title_tokens(title)
    for token, level in _LEVELS.items():
        if token in tokens:
            return level
    return None


def _level_from_years(years: float) -> int | None:
    if years >= 8:
        return 4
    if years >= 5:
        return 3
    if years >= 2:
        return 2
    if years >= 1:
        return 1
    return None


def score_role(
    entries: list[ExperienceEntry],
    spec: JobSpec,
    today: date | None = None,
) -> float:
    today = today or date.today()
    latest = max(
        (entry for entry in entries if entry.role),
        key=lambda entry: parse_month(entry.end_date) or date.max,
        default=None,
    )
    candidate_title = latest.role if latest else ""
    job_tokens = _title_tokens(spec.title)
    title_score = (
        len(job_tokens & _title_tokens(candidate_title)) / len(job_tokens) * 100.0
        if job_tokens
        else 0.0
    )

    candidate_level = _infer_level(candidate_title)
    if candidate_level is None:
        # A title without "senior"/"junior" still has years behind it.
        candidate_level = _level_from_years(merged_months(entries, today) / 12.0)

    job_level = (
        _LEVELS.get(spec.seniority.value) if spec.seniority != SeniorityLevel.UNKNOWN else None
    )
    if candidate_level is None or job_level is None:
        # No level on one side: title overlap is the only honest signal.
        return title_score

    difference = abs(candidate_level - job_level)
    level_score = 100.0 if difference == 0 else 60.0 if difference == 1 else 25.0
    return 0.5 * title_score + 0.5 * level_score


def score_projects(entries: list[ExperienceEntry], spec: JobSpec) -> float:
    if not spec.must_have_skills:
        return 0.0
    text = " ".join(" ".join([entry.role, entry.company, *entry.achievements]) for entry in entries)
    hits = sum(1 for skill in spec.must_have_skills if contains_skill(text, skill))
    return hits / len(spec.must_have_skills) * 100.0


def score_certifications(certifications: list[str], spec: JobSpec) -> float:
    if not spec.required_certifications:
        return 0.0
    text = " | ".join(certifications)
    hits = sum(1 for cert in spec.required_certifications if contains_skill(text, cert))
    return hits / len(spec.required_certifications) * 100.0


def _degree_rank(value: str | None) -> int | None:
    if not value:
        return None
    lowered = value.lower()
    for keyword, rank in _DEGREE_RANKS:
        if keyword in lowered:
            return rank
    return None


def score_education(education: list[EducationEntry], spec: JobSpec) -> float:
    required = _degree_rank(spec.required_education)
    if required is None:
        return 0.0
    candidate = max((_degree_rank(entry.degree) or 0 for entry in education), default=0)
    if candidate == 0:
        return 0.0
    return 100.0 if candidate >= required else candidate / required * 100.0


def evaluate_knockout(_: ResumeExtractionSchema, __: JobSpec) -> str | None:
    # shortcut: the profile has no work-authorization/location-willingness fields yet,
    # so K stays 1. Revisit when the core profile carries them.
    return None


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


def score_candidate(
    resume: ResumeExtractionSchema,
    spec: JobSpec,
    resume_vectors: list[list[float]] | None = None,
    job_vector: list[float] | None = None,
    today: date | None = None,
) -> DeterministicScore:
    """Scores a candidate against a job.

    `resume_vectors` holds one vector per chunk of the resume; the job has
    one vector. The semantic component is the best chunk against the job.
    """
    skills, matching_skills, missing_skills = score_skills(
        resume.skills, spec.must_have_skills, spec.nice_to_have_skills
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
        role=round(score_role(resume.experience, spec, today) if applicable["role"] else 0.0, 2),
        projects=round(
            score_projects(resume.experience, spec) if applicable["projects"] else 0.0,
            2,
        ),
        certifications=round(
            score_certifications(resume.certifications, spec)
            if applicable["certifications"]
            else 0.0,
            2,
        ),
        education=round(
            score_education(resume.education, spec) if applicable["education"] else 0.0,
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
    knockout_reason = evaluate_knockout(resume, spec)
    final_score = 0.0 if knockout_reason else weighted
    return DeterministicScore(
        score=round(min(100.0, max(0.0, final_score)), 2),
        components=components,
        matching_skills=matching_skills,
        missing_skills=missing_skills,
        knockout_reason=knockout_reason,
    )


__all__ = ["WEIGHTS", "WEIGHTS_VERSION", "DeterministicScore", "score_candidate"]
