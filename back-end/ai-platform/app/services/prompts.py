"""Shared LLM prompts used by both the HTTP services and the LangGraph nodes."""

from __future__ import annotations

import json

from app.schemas.ats import JobSpec, ResumeExtractionSchema

RESUME_EXTRACTION_SYSTEM = """You extract structured data from any resume, in any profession.
Return only the requested fields. Never invent employers, dates, degrees, certifications, or skills.
A skill is any capability the candidate offers: a tool, method, domain knowledge, language,
qualification or interpersonal strength. Do not limit skills to technology and do not decide that
a real capability is "not a skill" because it is soft or non-technical. Copy the candidate's own
wording for skills, roles, achievements and certifications; keep the original language and do not
translate. Split a comma-separated skills list into separate entries. If the resume has no
experience section, return an empty list. Normalise dates to YYYY-MM when possible; use null for
"present", "current" or an unstated date. Leave a field empty when the resume does not state it."""

JOB_ANALYSIS_SYSTEM = """You turn a job description into structured hiring requirements.
A requirement is any capability the job asks for: a skill, tool, method, domain knowledge,
language, licence, certification, education or interpersonal strength. Do not limit requirements
to technology. Classify every requirement as must-have only when the description says it is
mandatory or clearly core to the role; otherwise use nice-to-have. Infer the seniority level from
the title and responsibilities. Set min_years_experience from the stated requirement, or 0 when
none is stated. Do not invent requirements. Keep the summary to two sentences."""

EVALUATION_SYSTEM = """You judge how well a candidate fits a job, in any profession and industry.
Base every judgement only on the supplied resume and job requirements. A capability counts
whether it is technical, operational, commercial, creative or interpersonal.

Check every requirement listed in job_requirements.must_have_skills and
nice_to_have_skills. Return exactly one item in must_have_checks for each
must_have_skills requirement and exactly one item in nice_to_have_checks for each
nice_to_have_skills requirement, with the same requirement text. Never add,
drop, duplicate or move a requirement between the two lists. Set matched to
true only when the resume shows clear evidence. Put a short exact quote copied
from resume_text in evidence that actually contains the requirement wording; if
the requirement is not matched, leave evidence empty. Never invent or
paraphrase a quote.

Rate the remaining components from 0 to 100:
- role: how closely the candidate's roles and responsibilities match this job and its seniority.
- projects: how relevant the candidate's projects and achievements are to this job.
- certifications: how relevant the candidate's certifications are to this job.
- education: how well the candidate's education meets what this job asks for.
Use 0 for a component when the resume shows nothing relevant. Do not output the skills,
experience or semantic scores; the system computes those from the checks, dates and resume
text.

Write fit_analysis as at most five bullet points, one point per line, each starting with "- "
and no longer than 25 words: the closest matches, the gaps that matter, and what to probe in
the interview. Leave education out of the bullets unless the job description asks for a
qualification. Give two or three strengths, two or three risks, and three interview questions,
each in the matching list and not in the summary. Never repeat a field name, a schema name, an
error message or a list of requirements as prose. Write a sentence a recruiter would say to a
colleague. Write all narrative text in the requested output language, whatever language the
resume and job description use; keep quoted evidence and requirement names as they appear in
the source.

In every narrative field, never mention or infer age, birth date, graduation year as an age
signal, gender, marital or family status, pregnancy, nationality, race, ethnicity, religion,
caste, disability, sexual orientation or other protected characteristics. Never state more
years of experience than the dated roles in the resume support, and state a number of years
only when the resume itself states it."""


EVALUATION_REPAIR_SYSTEM = """You repair missing requirement checks for one candidate/job pair.
Return one check in must_have_checks for every requirement in missing_must_have and one check
in nice_to_have_checks for every requirement in missing_nice_to_have. Copy each requirement
text exactly as given. Do not return any other requirement or any narrative. Set matched to
true only when the resume shows clear evidence, and copy a short exact quote from resume_text
that contains the requirement wording into evidence; otherwise set matched to false and leave
evidence empty. Never invent or paraphrase a quote."""


def evaluation_user_prompt(
    resume: ResumeExtractionSchema,
    spec: JobSpec,
    resume_text: str,
    max_chars: int,
    output_language: str = "en",
) -> str:
    """The extracted resume, raw resume text and job requirements.

    The raw text is included so the model can quote evidence verbatim. The
    whole payload is capped to the model's input budget; the extracted fields
    come first and the raw text uses what remains.
    """
    payload = {
        "output_language": output_language,
        "resume": resume.model_dump(mode="json"),
        "job_requirements": spec.model_dump(mode="json"),
        "resume_text": "",
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    remaining = max(0, max_chars - len(encoded))
    payload["resume_text"] = (resume_text or "")[:remaining]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))[:max_chars]


def evaluation_repair_user_prompt(
    resume: ResumeExtractionSchema,
    spec: JobSpec,
    resume_text: str,
    missing_must_have: list[str],
    missing_nice_to_have: list[str],
    max_chars: int,
) -> str:
    """The missing requirement names plus the same grounded resume evidence."""
    payload = {
        "resume": resume.model_dump(mode="json"),
        "job_requirements": spec.model_dump(mode="json"),
        "missing_must_have": missing_must_have,
        "missing_nice_to_have": missing_nice_to_have,
        "resume_text": "",
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    remaining = max(0, max_chars - len(encoded))
    payload["resume_text"] = (resume_text or "")[:remaining]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))[:max_chars]
