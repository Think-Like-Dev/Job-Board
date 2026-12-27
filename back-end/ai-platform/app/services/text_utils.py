"""Domain-neutral text helpers: grounding, dates, rendering and output cleanup.

A quote a model claims comes from a resume is only trusted when it appears in
the resume text after case, Unicode and punctuation normalisation. Dates are
parsed into one representation so overlapping roles can be merged. The
canonical resume rendering is what embeddings are computed from, and model
output is cleaned (grounded/normalised) before it is stored or shown. No
keyword, skill or role list is consulted.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date

from app.schemas.ats import (
    EducationEntry,
    ExperienceEntry,
    QualitativeEvaluationSchema,
    ResumeExtractionSchema,
)

_SEPARATORS = re.compile(r"[\W_]+", re.UNICODE)
_ELLIPSIS = re.compile(r"\.{2,}|…")

_PRESENT_WORDS = {"present", "current", "now", "ongoing", "today"}
_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_YEAR_MONTH_DAY = re.compile(r"(?<!\d)((?:19|20)\d{2})[-/.](\d{1,2})(?:[-/.]\d{1,2})?(?!\d)")
_MONTH_YEAR = re.compile(r"(?<!\d)(\d{1,2})[-/.]((?:19|20)\d{2})(?!\d)")
_NAMED_MONTH_YEAR = re.compile(r"(?<![A-Za-z])([A-Za-z]{3,9})\.?[\s,'-]*((?:19|20)\d{2})(?!\d)")
_DAY_NAMED_MONTH_YEAR = re.compile(
    r"(?<!\d)\d{1,2}(?:st|nd|rd|th)?[\s,'-]+([A-Za-z]{3,9})\.?[\s,'-]+((?:19|20)\d{2})"
)
_YEAR_ONLY = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")


def normalise_text(value: str | None) -> str:
    """Casefold, NFKC-normalise and reduce punctuation to single spaces."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", value).casefold()
    text = _SEPARATORS.sub(" ", text)
    return " ".join(text.split())


def is_grounded(phrase: str | None, source: str | None) -> bool:
    """True when ``phrase`` occurs in ``source`` as a contiguous phrase.

    An empty source cannot disprove anything, so it accepts any non-empty
    phrase. This matches the fallback used when a profile snapshot stands in
    for unreadable resume text.
    """
    wanted = normalise_text(phrase)
    if not wanted:
        return False
    if not normalise_text(source):
        return True
    return f" {wanted} " in f" {normalise_text(source)} "


def evidence_is_grounded(evidence: str | None, source: str | None) -> bool:
    """Whether a quoted piece of evidence is present in the resume.

    A quote may join two passages with an ellipsis; each non-empty fragment
    must be grounded on its own. Empty resume text can never ground a quote.
    """
    if not evidence or not evidence.strip() or not normalise_text(source):
        return False
    fragments = [part for part in _ELLIPSIS.split(evidence) if normalise_text(part)]
    if not fragments:
        return False
    return all(is_grounded(fragment, source) for fragment in fragments)


def _month_date(year: int, month: int) -> date | None:
    if not 1 <= month <= 12:
        return None
    return date(year, month, 1)


def parse_month(value: str | None) -> date | None:
    """Parse a single date into the first day of its month."""
    if not value or not str(value).strip():
        return None
    text = str(value).strip()
    lowered = text.casefold().strip(" .,-")
    if lowered in _PRESENT_WORDS:
        return None

    match = _YEAR_MONTH_DAY.search(text)
    if match:
        return _month_date(int(match.group(1)), int(match.group(2)))

    match = _NAMED_MONTH_YEAR.search(text)
    if match:
        month = _MONTHS.get(match.group(1).casefold())
        if month is not None:
            return _month_date(int(match.group(2)), month)

    match = _DAY_NAMED_MONTH_YEAR.search(text)
    if match:
        month = _MONTHS.get(match.group(1).casefold())
        if month is not None:
            return _month_date(int(match.group(2)), month)

    match = _MONTH_YEAR.search(text)
    if match:
        return _month_date(int(match.group(2)), int(match.group(1)))

    match = _YEAR_ONLY.search(text)
    if match:
        return _month_date(int(match.group(1)), 1)

    return None


def normalise_month(value: str | None) -> str | None:
    """Return ``YYYY-MM`` for a parseable date, otherwise ``None``."""
    parsed = parse_month(value)
    if parsed is None:
        return None
    return f"{parsed.year:04d}-{parsed.month:02d}"


def merged_experience_months(
    entries: list[ExperienceEntry],
    today: date | None = None,
) -> float:
    """Months covered by dated roles, merging overlapping or adjacent jobs."""
    today = today or date.today()
    intervals: list[tuple[date, date]] = []
    for entry in entries:
        start = parse_month(entry.start_date)
        if start is None:
            continue
        end = parse_month(entry.end_date) or today
        if end >= start:
            intervals.append((start, end))
    if not intervals:
        return 0.0

    intervals.sort()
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


def grounded_evidence(requirement: str, resume_text: str | None) -> str:
    """A short resume snippet that contains ``requirement`` as a whole phrase.

    Used when the model's own quote is missing, paraphrased or misaligned.
    Falls back to the requirement itself, which is grounded by definition once
    the caller has checked it appears in the resume.
    """
    wanted = (requirement or "").strip()
    if not wanted or not is_grounded(wanted, resume_text):
        return ""
    for line in (resume_text or "").splitlines():
        if is_grounded(wanted, line):
            snippet = " ".join(line.split())
            if snippet and len(snippet) <= 240 and evidence_is_grounded(snippet, resume_text):
                return snippet
    return wanted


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


def has_executive_summary(extracted: ResumeExtractionSchema) -> bool:
    """True when a real, non-fallback executive summary is present."""
    return bool(_real_summary(extracted))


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


_LIST_SEPARATORS = re.compile(r"[,;|]")


def clean_extraction(
    extracted: ResumeExtractionSchema,
    raw_text: str,
) -> ResumeExtractionSchema:
    """Grounds extracted terms in the resume and normalises its dates."""
    source = raw_text or ""
    summary = " ".join((extracted.executive_summary or "").split()).strip()
    return extracted.model_copy(
        update={
            "skills": _clean_terms(extracted.skills, source, split=True),
            "experience": _clean_experience(extracted.experience, source),
            "education": _clean_education(extracted.education, source),
            "certifications": _clean_terms(extracted.certifications, source, split=False),
            "executive_summary": summary,
        }
    )


def _clean_terms(values: list[str], source: str, *, split: bool) -> list[str]:
    """Trims, deduplicates and grounds a list of terms.

    When a single item is not grounded as written and may be a comma-separated
    list the model left together, its pieces are grounded individually.
    """
    cleaned: list[str] = []
    seen: set[str] = set()

    def add(piece: str) -> None:
        text = " ".join(piece.split()).strip()
        if not text:
            return
        key = text.casefold()
        if key in seen or not is_grounded(text, source):
            return
        seen.add(key)
        cleaned.append(text)

    for value in values:
        text = " ".join(value.split()).strip()
        if not text:
            continue
        if is_grounded(text, source):
            add(text)
            continue
        if split and _LIST_SEPARATORS.search(text):
            for piece in _LIST_SEPARATORS.split(text):
                add(piece)
        # An ungrounded term is dropped: the model invented it or paraphrased
        # something the resume does not say.
    return cleaned


def _clean_experience(
    entries: list[ExperienceEntry],
    source: str,
) -> list[ExperienceEntry]:
    kept: list[ExperienceEntry] = []
    for entry in entries:
        if entry.company and not is_grounded(entry.company, source):
            # The model invented an employer; its dates must not count either.
            continue
        kept.append(
            entry.model_copy(
                update={
                    "start_date": normalise_month(entry.start_date),
                    "end_date": normalise_month(entry.end_date),
                }
            )
        )
    return kept


def _clean_education(entries: list[EducationEntry], source: str) -> list[EducationEntry]:
    return [
        entry
        for entry in entries
        if not entry.institution or is_grounded(entry.institution, source)
    ]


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

# Names the model sees in the prompt or the schema. A line made only of these
# is an echo, not an assessment.
_ECHO_KEYS = {
    "certifications",
    "component_scores",
    "education",
    "experience",
    "fit_analysis",
    "interview_questions",
    "must_have_checks",
    "nice_to_have_checks",
    "projects",
    "ratings",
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

# Protected-characteristic language must never appear in recruiter-facing
# model narrative, even if the model inferred it from dates or personal data.
_PROTECTED_PATTERNS = (
    re.compile(r"\bage\b", re.IGNORECASE),
    re.compile(r"\b(?:date of birth|dob|birth date|birthday|born in)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:young|younger|too young|older worker|elderly|senior citizen)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:marital status|married|unmarried|divorced|spouse|pregnan\w*|"
        r"maternity|paternity|parental status|family planning)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:gender|sex|male|female|woman|women|man|men)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:race|racial|ethnicity|ethnic|nationality|national origin|"
        r"country of origin)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:religion|religious|religious belief|caste|tribe|skin colou?r)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:disabilit\w*|disabled|handicap\w*|medical condition|"
        r"health condition|mental health|chronic illness|hiv)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:sexual orientation|lgbt\w*|gay|lesbian|bisexual|transgender)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:political affiliation|union member)\b", re.IGNORECASE),
)

# A model may compress a dated employment history into a claimed number of
# years. Claims beyond the dated roles (plus rounding headroom) are dropped
# unless the candidate's own resume states that same number of years.
_YEARS_CLAIM = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:\+|plus)?(?:\s*-\s*|\s*)"
    r"(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EXPERIENCE_CONTEXT_AFTER = re.compile(
    r"\b(?:of\s+)?(?:[a-z-]+\s+){0,4}(?:experience|exp|work|working|building|"
    r"developing|engineering|software|development|industry|professional|"
    r"hands-on|background|career)\b",
    re.IGNORECASE,
)
_EXPERIENCE_CONTEXT_BEFORE = re.compile(
    r"\b(?:experience|over|more than|at least|with|proven)\b[^.\n]{0,30}$",
    re.IGNORECASE,
)
_REQUIREMENT_CONTEXT = re.compile(
    r"\b(?:required|requirement|minimum|min requirement|expected|asks?|expects?|"
    r"prefers?|role requires?|job requires?|position requires?)\b",
    re.IGNORECASE,
)
_EXPERIENCE_TOLERANCE_YEARS = 0.75


def sanitise_evaluation[EvaluationT: QualitativeEvaluationSchema](
    evaluation: EvaluationT,
    *,
    resume: ResumeExtractionSchema | None = None,
    resume_text: str = "",
    today: date | None = None,
) -> EvaluationT:
    """Drops junk, protected-characteristic and hallucinated-experience prose."""
    actual_years: float | None = None
    if resume is not None:
        actual_years = merged_experience_months(resume.experience, today) / 12.0

    return evaluation.model_copy(
        update={
            "fit_analysis": _clean_narrative(
                evaluation.fit_analysis,
                actual_years=actual_years,
                resume_text=resume_text,
            ),
            "strengths": _clean_items(
                evaluation.strengths,
                actual_years=actual_years,
                resume_text=resume_text,
            ),
            "risks": _clean_items(
                evaluation.risks,
                actual_years=actual_years,
                resume_text=resume_text,
            ),
            "interview_questions": _clean_items(
                evaluation.interview_questions,
                actual_years=actual_years,
                resume_text=resume_text,
            ),
        }
    )


def _narrative_allowed(
    text: str,
    *,
    actual_years: float | None,
    resume_text: str,
) -> bool:
    if any(pattern.search(text) for pattern in _PROTECTED_PATTERNS):
        return False
    return not _unsupported_experience_claim(
        text,
        actual_years=actual_years,
        resume_text=resume_text,
    )


def _unsupported_experience_claim(
    text: str,
    *,
    actual_years: float | None,
    resume_text: str,
) -> bool:
    if actual_years is None:
        return False
    source_claims = {
        round(float(match.group(1)), 2) for match in _YEARS_CLAIM.finditer(resume_text or "")
    }
    for match in _YEARS_CLAIM.finditer(text):
        before = text[max(0, match.start() - 50) : match.start()]
        after = text[match.end() : match.end() + 70]
        if _REQUIREMENT_CONTEXT.search(before) or _REQUIREMENT_CONTEXT.search(after):
            continue
        if not (
            _EXPERIENCE_CONTEXT_AFTER.search(after) or _EXPERIENCE_CONTEXT_BEFORE.search(before)
        ):
            continue
        claimed = float(match.group(1))
        if claimed <= actual_years + _EXPERIENCE_TOLERANCE_YEARS:
            continue
        if round(claimed, 2) in source_claims:
            continue
        return True
    return False


def _clean_narrative(
    value: str,
    *,
    actual_years: float | None = None,
    resume_text: str = "",
) -> str:
    lines: list[str] = []
    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line or _is_junk(line):
            continue
        if not _narrative_allowed(
            line,
            actual_years=actual_years,
            resume_text=resume_text,
        ):
            continue
        lines.append(line)
    text = "\n".join(lines).strip()
    if not text:
        return ""

    words = _WORDS.findall(text.casefold())
    if len(words) < 8:
        return ""
    return text


def _clean_items(
    values: list[str],
    *,
    actual_years: float | None = None,
    resume_text: str = "",
) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _BULLET.sub("", value).strip()
        if not (5 <= len(text) <= 200) or _is_junk(text):
            continue
        if not _narrative_allowed(
            text,
            actual_years=actual_years,
            resume_text=resume_text,
        ):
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
