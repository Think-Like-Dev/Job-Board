"""Domain-neutral text helpers: rendering, grounding, extraction cleanup and narrative sanitisation."""

from __future__ import annotations

import re

from app.schemas.ats import (
    EducationEntry,
    ExperienceEntry,
    QualitativeEvaluationSchema,
    ResumeExtractionSchema,
)
from app.services.scoring import contains_skill

FALLBACK_SUMMARY = "Candidate profile snapshot (resume text was unreadable)."

def render_resume_text(extracted: ResumeExtractionSchema) -> str:
    """Renders the extraction as sectioned plain text, omitting empty sections."""
    sections: list[str] = []

    identity = _identity(extracted)
    if identity:
        sections.append(identity)

    summary = _real_summary(extracted)
    if summary:
        sections.append(f"SUMMARY\n{summary}")

    if extracted.skills:
        sections.append("SKILLS\n" + ", ".join(_unique(extracted.skills)))

    if extracted.experience:
        sections.append("EXPERIENCE\n" + "\n\n".join(_experience(e) for e in extracted.experience))

    if extracted.projects:
        sections.append(
            "PROJECTS\n" + "\n".join(f"- {item}" for item in _unique(extracted.projects))
        )

    if extracted.education:
        sections.append("EDUCATION\n" + "\n".join(_education(e) for e in extracted.education))

    if extracted.certifications:
        sections.append(
            "CERTIFICATIONS\n"
            + "\n".join(f"- {item}" for item in _unique(extracted.certifications))
        )

    return "\n\n".join(sections).strip()

def embedding_text(
    *,
    canonical_text: str,
    extracted_data: dict | None,
    raw_text: str,
    summary: str,
) -> str:
    """The text an embedding is computed from.

    New rows carry `canonical_text`. Rows written before that column existed
    are rendered from their stored JSON on demand, so a model swap never needs
    a new extraction. Raw text is only the last resort for a row whose
    extraction produced nothing at all.
    """
    if canonical_text and canonical_text.strip():
        return canonical_text.strip()

    if extracted_data:
        try:
            rendered = render_resume_text(ResumeExtractionSchema.model_validate(extracted_data))
        except Exception:
            rendered = ""
        if rendered:
            return rendered

    return (raw_text or summary or "").strip()

def is_empty_extraction(extracted: ResumeExtractionSchema | None) -> bool:
    """True when the extraction carries no candidate data at all.

    A student with education but no experience is not empty. An object with
    every list empty and only the fallback summary is.
    """
    if extracted is None:
        return True
    return not (
        extracted.skills
        or extracted.experience
        or extracted.education
        or extracted.certifications
        or extracted.projects
        or _real_summary(extracted)
    )

def _identity(extracted: ResumeExtractionSchema) -> str:
    name = " ".join(part for part in (extracted.first_name, extracted.last_name) if part).strip()
    contact = " | ".join(
        part for part in (extracted.email, extracted.phone, extracted.location) if part
    )
    return "\n".join(part for part in (name, contact) if part)

def _real_summary(extracted: ResumeExtractionSchema) -> str:
    summary = (extracted.executive_summary or "").strip()
    return "" if summary == FALLBACK_SUMMARY else summary

def _experience(entry: ExperienceEntry) -> str:
    heading = " at ".join(part for part in (entry.role, entry.company) if part).strip()
    dates = _dates(entry.start_date, entry.end_date)
    if dates:
        heading = f"{heading} ({dates})" if heading else dates
    lines = [heading] if heading else []
    lines.extend(f"- {achievement}" for achievement in entry.achievements if achievement)
    return "\n".join(lines)

def _education(entry: EducationEntry) -> str:
    degree = " in ".join(part for part in (entry.degree, entry.field_of_study) if part).strip()
    text = ", ".join(part for part in (degree, entry.institution) if part).strip()
    if entry.graduation_year:
        text = f"{text} ({entry.graduation_year})" if text else str(entry.graduation_year)
    return text

def _dates(start: str | None, end: str | None) -> str:
    if start and end:
        return f"{start} - {end}"
    return start or end or ""

def _unique(values: list[str]) -> list[str]:
    """Keeps the first spelling of each value, case-insensitively."""
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = value.strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            result.append(text)
    return result


_HEADINGS = {
    "skills",
    "technicalskills",
    "programminglanguages",
    "languages",
    "corelanguages",
    "frameworks",
    "libraries",
    "databases",
    "tools",
    "softskills",
    "projects",
    "experience",
    "workexperience",
    "education",
    "certifications",
    "summary",
    "profile",
    "aiframeworks",
    "aiagenticframeworks",
}

_ROLE_WORDS = {"developer", "engineer", "manager", "analyst", "intern", "consultant"}

_NON_SKILL_PREFIXES = {
    "a",
    "an",
    "and",
    "built",
    "created",
    "designed",
    "developed",
    "for",
    "implemented",
    "integrated",
    "introduction",
    "led",
    "managed",
    "the",
    "using",
    "with",
    "worked",
}

_SOFT_SKILLS = {
    "adaptability",
    "analytical",
    "communication",
    "creativity",
    "critical thinking",
    "flexible",
    "hardworking",
    "interpersonal",
    "leadership",
    "organizational",
    "problem solving",
    "punctual",
    "self-motivated",
    "teamwork",
    "time management",
}

_MAX_SKILL_WORDS = 3

_MAX_SKILL_CHARS = 60

_HEADING_KEY = re.compile(r"[^a-z]")

_PHRASE = re.compile(r"[a-z0-9+#.]+")

def clean_extraction(
    extracted: ResumeExtractionSchema,
    raw_text: str,
) -> ResumeExtractionSchema:
    """Cleans the lists and grounds them in the resume text."""
    source = raw_text or ""
    return extracted.model_copy(
        update={
            "skills": _clean_skills(extracted.skills, source),
            "experience": [
                entry for entry in extracted.experience if _keep_experience(entry, source)
            ],
            "education": [entry for entry in extracted.education if _keep_education(entry, source)],
            "certifications": [
                cert for cert in extracted.certifications if _grounded(cert, source)
            ],
        }
    )

def _clean_skills(values: list[str], source: str) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()

    for value in values:
        for piece in re.split(r"[,;|]", value):
            text = _skill_text(piece)
            if not text:
                continue
            key = " ".join(text.casefold().split())
            if key in seen:
                continue
            if not _grounded(text, source):
                continue
            seen.add(key)
            cleaned.append(text)

    return cleaned

def _skill_text(value: str) -> str:
    text = re.sub(r"\(.*?\)", " ", value).strip()
    if ":" in text:
        # "Core Languages: Python" -> "Python"
        text = text.split(":", 1)[1].strip()
    text = text.strip(" -•\t")
    if not text or len(text) > _MAX_SKILL_CHARS:
        return ""
    words = text.split()
    if len(words) > _MAX_SKILL_WORDS:
        return ""
    if words[0].casefold() in _NON_SKILL_PREFIXES:
        return ""
    if any(word.casefold() in _ROLE_WORDS for word in words):
        return ""
    if text.casefold() in _SOFT_SKILLS:
        return ""
    if _HEADING_KEY.sub("", text.casefold()) in _HEADINGS:
        return ""
    return text

def _keep_experience(entry: ExperienceEntry, source: str) -> bool:
    if not source.strip():
        return True
    # The model invented an employer when the name is absent from the source.
    return not entry.company or _phrase_grounded(entry.company, source)

def _keep_education(entry: EducationEntry, source: str) -> bool:
    if not source.strip():
        return True
    return not entry.institution or _phrase_grounded(entry.institution, source)

def _phrase_grounded(value: str, source: str) -> bool:
    """Whether the whole name appears as a phrase in the resume text.

    Skills are matched word by word; an employer or an institution is a name,
    so every word appearing somewhere in the resume is not enough.
    """
    phrase = " ".join(_PHRASE.findall(value.casefold()))
    haystack = " ".join(_PHRASE.findall(source.casefold()))
    return bool(phrase) and phrase in haystack

def _grounded(value: str, source: str) -> bool:
    """Whether every word of `value` appears in the resume text."""
    if not source.strip():
        return True
    return contains_skill(source, value)


_CONTROL = {
    "",
    "0",
    "1",
    "-",
    "...",
    "false",
    "na",
    "n/a",
    "none",
    "null",
    "true",
}

_ECHO_KEYS = {
    "certifications",
    "component_scores",
    "education",
    "experience",
    "fit_analysis",
    "interview_questions",
    "projects",
    "risks",
    "role",
    "semantic",
    "skills",
    "strengths",
}

_ERROR_PREFIXES = (
    "error",
    "json",
    "missing '",
    "schema",
    "the resume is missing",
    "validation",
)

_ERROR_MARKERS = (
    "field(s) do not match",
    "resume text was unreadable",
)

_WORDS = re.compile(r"\w+", re.UNICODE)

_BULLET = re.compile(r"^(?:[-*•]|\d+[.)])\s+")

def sanitise_evaluation(
    evaluation: QualitativeEvaluationSchema,
) -> QualitativeEvaluationSchema:
    """Drops junk prose and junk bullets, keeping only readable text."""
    return QualitativeEvaluationSchema(
        fit_analysis=_clean_narrative(evaluation.fit_analysis),
        strengths=_clean_items(evaluation.strengths),
        risks=_clean_items(evaluation.risks),
        interview_questions=_clean_items(evaluation.interview_questions),
    )

def _clean_narrative(value: str) -> str:
    text = "\n".join(line.strip() for line in value.splitlines() if line.strip()).strip()
    if not text or _is_junk(text):
        return ""

    words = _WORDS.findall(text.casefold())
    if len(words) < 8:
        return ""
    return text

def _clean_items(values: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _BULLET.sub("", value).strip()
        if not (5 <= len(text) <= 200) or _is_junk(text):
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
    return cleaned

def _is_junk(text: str) -> bool:
    lowered = " ".join(text.casefold().split()).strip(" .")
    if lowered in _CONTROL or lowered in _ECHO_KEYS:
        return True

    words = set(_WORDS.findall(lowered))
    if words and words <= _ECHO_KEYS:
        return True

    if lowered.startswith(_ERROR_PREFIXES):
        return True
    return any(marker in lowered for marker in _ERROR_MARKERS)
