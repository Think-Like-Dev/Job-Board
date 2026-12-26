"""Nodes and state for the resume scoring graph. Services are injected as closures.

The graph follows the document pipeline:

    ingest -> extract -> persist_resume -> embed_job -> evaluation
           -> deterministic_scoring -> persist_match

`manual_review` is a terminal branch: a document the pipeline could not read
well enough is stored for review and never scored.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings
from app.core.exceptions import (
    AllProvidersExhausted,
    NoActiveProvider,
    UnreadableDocument,
)
from app.models.ats import CandidateJobMatch, ResumeAnalysis
from app.schemas.ats import (
    DeterministicScore,
    EducationEntry,
    ExperienceEntry,
    FitAssessmentSchema,
    JobSpec,
    QualitativeEvaluationSchema,
    ResumeExtractionSchema,
)
from app.services.document import DocumentStore, ingest_document
from app.services.embedding_service import EmbeddingService
from app.services.evaluation import (
    assessment_quality_issues,
    evaluation_narrative_is_safe,
    finalise_assessment,
)
from app.services.job_service import JobService, build_deterministic_job_spec
from app.services.matching_service import upsert_match
from app.services.orchestrator import LLMOrchestrator
from app.services.prompts import (
    EVALUATION_SYSTEM,
    RESUME_EXTRACTION_SYSTEM,
    evaluation_user_prompt,
)
from app.services.resume_service import ensure_executive_summary
from app.services.scoring import missing_requirement_checks, score_candidate
from app.services.text_utils import (
    clean_extraction,
    has_executive_summary,
    is_empty_extraction,
    render_resume_text,
    sanitise_evaluation,
)

logger = logging.getLogger(__name__)


class ScoringState(BaseModel):
    """Everything the graph carries from one node to the next."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    application_id: UUID | None = None
    candidate_id: UUID | None = None
    job_id: UUID | None = None

    resume_file_id: UUID | None = None
    resume_filename: str | None = None
    resume_bytes: bytes | None = None
    resume_sha256: str | None = None
    resume_text: str = ""
    profile_snapshot: dict[str, Any] | None = None
    resume_analysis_id: UUID | None = None

    job_title: str = ""
    job_description_text: str = ""
    # The recruiter's own skill list and experience requirement. They let the
    # pipeline build a job spec without a language model.
    job_skills: list[str] = []
    job_years_of_experience: str | None = None
    # The language the narrative is written in (the recruiter's UI language).
    output_language: str = "en"

    # The ingested document's quality gate and stored chunk vectors.
    chunk_vectors: list[list[float]] = Field(default_factory=list)
    quality_ok: bool = True
    quality_issues: tuple[str, ...] = ()
    # True when the extraction was not trustworthy and the document went to
    # the manual review queue instead of being scored.
    needs_review: bool = False

    # False when no language model is configured. The run then degrades to the
    # profile snapshot and the deterministic score (reported as "score only").
    llm_available: bool = False

    extracted: ResumeExtractionSchema | None = None
    job_spec: JobSpec | None = None
    job_vector: list[float] | None = None
    deterministic: DeterministicScore | None = None
    qualitative: FitAssessmentSchema | None = None
    match_id: UUID | None = None


@dataclass(frozen=True)
class GraphDependencies:
    session: AsyncSession
    orchestrator: LLMOrchestrator
    embedder: EmbeddingService
    job_service: JobService
    settings: Settings


def _snapshot_to_extraction(snapshot: dict[str, Any]) -> ResumeExtractionSchema:
    experience = []
    for item in snapshot.get("experience", []):
        description = item.get("description")
        experience.append(
            ExperienceEntry(
                company=item.get("companyName", ""),
                role=item.get("jobTitle", ""),
                start_date=item.get("startDate"),
                end_date=item.get("endDate"),
                achievements=[description] if description else [],
            )
        )

    education = []
    for item in snapshot.get("education", []):
        end_date = str(item.get("endDate") or "")
        year = int(end_date[:4]) if end_date[:4].isdigit() else None
        education.append(
            EducationEntry(
                institution=item.get("institution", ""),
                degree=item.get("degree", ""),
                field_of_study=item.get("fieldOfStudy"),
                graduation_year=year,
            )
        )

    return ResumeExtractionSchema(
        first_name=snapshot.get("firstName"),
        last_name=snapshot.get("lastName"),
        email=snapshot.get("email"),
        phone=snapshot.get("phone"),
        location=snapshot.get("currentLocation"),
        skills=[item["name"] for item in snapshot.get("skills", []) if item.get("name")],
        experience=experience,
        education=education,
        certifications=[
            item["title"] for item in snapshot.get("certifications", []) if item.get("title")
        ],
        executive_summary="Candidate profile snapshot (resume text was unreadable).",
    )


async def _stored_analysis(session: AsyncSession, sha256: str | None) -> ResumeAnalysis | None:
    """The extraction already stored for this file, if there is one."""
    if not sha256:
        return None
    return (
        await session.exec(select(ResumeAnalysis).where(ResumeAnalysis.sha256 == sha256))
    ).first()


def _has_narrative(evaluation: QualitativeEvaluationSchema) -> bool:
    return bool(
        evaluation.fit_analysis
        or evaluation.strengths
        or evaluation.risks
        or evaluation.interview_questions
    )


async def _stored_evaluation(
    session: AsyncSession,
    application_id: UUID | None,
    resume_analysis_id: UUID | None,
    *,
    spec: JobSpec,
    extracted: ResumeExtractionSchema,
    resume_text: str,
) -> FitAssessmentSchema | None:
    """The narrative and fit checks already stored for this application.

    A usable assessment is reused so a re-review cannot flip `SCORED` to
    `SCORE_ONLY` (or the reverse). One with missing requirement checks or
    unsafe narrative is re-run instead of replaying the bad output.
    """
    if application_id is None or resume_analysis_id is None:
        return None
    record = (
        await session.exec(
            select(CandidateJobMatch).where(
                CandidateJobMatch.application_id == application_id,
                CandidateJobMatch.resume_analysis_id == resume_analysis_id,
            )
        )
    ).first()
    if record is None or not record.qualitative:
        return None
    if not any(
        key in record.qualitative for key in ("must_have_checks", "nice_to_have_checks", "ratings")
    ):
        return None
    try:
        evaluation = FitAssessmentSchema.model_validate(record.qualitative)
    except Exception:
        return None
    must_missing, nice_missing = missing_requirement_checks(
        spec.must_have_skills,
        spec.nice_to_have_skills,
        evaluation,
    )
    if must_missing or nice_missing:
        return None
    if not evaluation_narrative_is_safe(
        evaluation,
        resume=extracted,
        resume_text=resume_text,
    ):
        return None
    evaluation = sanitise_evaluation(
        evaluation,
        resume=extracted,
        resume_text=resume_text,
    )
    if not _has_assessment(evaluation) or assessment_quality_issues(evaluation):
        return None
    return evaluation


def _has_assessment(evaluation: FitAssessmentSchema) -> bool:
    return (
        _has_narrative(evaluation)
        or bool(evaluation.must_have_checks)
        or bool(evaluation.nice_to_have_checks)
    )


def build_nodes(deps: GraphDependencies) -> dict[str, Any]:
    store = DocumentStore(deps.embedder)

    async def ingest(state: ScoringState) -> dict[str, Any]:
        """Reads the document and stores it with its chunk vectors."""
        ingested = ingest_document(
            state.resume_filename,
            state.resume_bytes or b"",
            deps.settings,
        )
        sha256 = hashlib.sha256(state.resume_bytes or b"").hexdigest()
        document, chunk_vectors = await store.store(
            deps.session,
            ingested,
            application_id=state.application_id,
            resume_file_id=state.resume_file_id,
            sha256=sha256,
        )
        await deps.session.commit()
        logger.info("Stored document %s for application %s", document.id, state.application_id)

        return {
            "resume_text": ingested.normalized_text,
            "quality_ok": ingested.quality.ok,
            "quality_issues": ingested.quality.issues,
            "resume_sha256": sha256,
            "chunk_vectors": chunk_vectors,
        }

    def route_after_ingest(state: ScoringState) -> str:
        """A document that could not be read goes to the review queue."""
        if not state.quality_ok:
            return "manual_review"
        return "extract"

    async def manual_review(state: ScoringState) -> dict[str, Any]:
        """The terminal branch for an unreadable or empty document."""
        reason = "; ".join(state.quality_issues) or ("the extraction produced no candidate data")
        logger.warning(
            "Application %s needs a manual review: %s",
            state.application_id,
            reason,
        )
        return {"needs_review": True}

    async def llm_extraction(state: ScoringState) -> dict[str, Any]:
        max_chars = deps.settings.prompt_char_limit
        stored = await _stored_analysis(deps.session, state.resume_sha256)
        if stored is not None:
            stored_id = stored.id
            stored_canonical_text = stored.canonical_text
            stored_extracted = ResumeExtractionSchema.model_validate(stored.extracted_data)
            extracted = clean_extraction(stored_extracted, state.resume_text)
            if not is_empty_extraction(extracted):
                # The same file was extracted before: reuse it. A re-review must
                # not depend on whether the model succeeds this time.
                logger.info(
                    "Reusing stored resume analysis %s for %s",
                    stored.id,
                    (state.resume_filename or state.resume_sha256 or "")[:60],
                )
                if state.llm_available and not has_executive_summary(extracted):
                    await deps.session.rollback()
                    extracted = await ensure_executive_summary(
                        deps.orchestrator,
                        extracted,
                        state.resume_text,
                        max_chars=max_chars,
                    )
                    if extracted != stored_extracted:
                        row = await deps.session.get(ResumeAnalysis, stored_id)
                        if row is not None:
                            row.extracted_data = extracted.model_dump(mode="json")
                            row.canonical_text = render_resume_text(extracted)
                            row.summary = extracted.executive_summary
                            await deps.session.commit()
                    return {"extracted": extracted, "resume_analysis_id": stored_id}
                if not stored_canonical_text or extracted != stored_extracted:
                    # Backfill the rendering, and persist the clean-up so the next
                    # run and the embeddings see the same data.
                    stored.extracted_data = extracted.model_dump(mode="json")
                    stored.canonical_text = render_resume_text(extracted)
                    stored.summary = extracted.executive_summary
                    await deps.session.commit()
                return {"extracted": extracted, "resume_analysis_id": stored.id}
            # An empty extraction is not a cache entry: a previous run stored
            # it because the model timed out or produced nothing usable. Try
            # again on a re-review instead of replaying the empty result.
            logger.info(
                "Stored resume analysis %s for %s is empty; extracting again",
                stored.id,
                (state.resume_filename or state.resume_sha256 or "")[:60],
            )

        if not state.llm_available and state.profile_snapshot:
            # No language model: the profile snapshot is the structured
            # candidate data.
            return {
                "extracted": clean_extraction(
                    _snapshot_to_extraction(state.profile_snapshot),
                    state.resume_text,
                )
            }
        # Do not hold a pooled connection during the slow model call.
        await deps.session.rollback()
        try:
            extracted = await deps.orchestrator.structured_output(
                ResumeExtractionSchema,
                system=RESUME_EXTRACTION_SYSTEM,
                user=state.resume_text[: deps.settings.max_text_chars],
            )
        except NoActiveProvider, AllProvidersExhausted:
            if not state.profile_snapshot:
                raise
            return {
                "extracted": clean_extraction(
                    _snapshot_to_extraction(state.profile_snapshot),
                    state.resume_text,
                )
            }
        extracted = clean_extraction(extracted, state.resume_text)
        if state.llm_available:
            extracted = await ensure_executive_summary(
                deps.orchestrator,
                extracted,
                state.resume_text,
                max_chars=max_chars,
            )
        return {"extracted": extracted}

    async def persist_resume(state: ScoringState) -> dict[str, Any]:
        if state.extracted is None:
            raise UnreadableDocument("Resume extraction did not produce any data")

        needs_review = is_empty_extraction(state.extracted)
        if state.resume_analysis_id is not None:
            return {
                "resume_analysis_id": state.resume_analysis_id,
                "resume_sha256": state.resume_sha256,
                "needs_review": needs_review,
            }

        sha256 = (
            state.resume_sha256 or hashlib.sha256(state.resume_text.encode("utf-8")).hexdigest()
        )
        record = (
            await deps.session.exec(select(ResumeAnalysis).where(ResumeAnalysis.sha256 == sha256))
        ).first()
        if record is None:
            record = ResumeAnalysis(
                resume_file_id=state.resume_file_id,
                source_filename=state.resume_filename,
                sha256=sha256,
                raw_text=state.resume_text[: deps.settings.max_text_chars],
                extracted_data=state.extracted.model_dump(mode="json"),
                canonical_text=render_resume_text(state.extracted),
                summary=state.extracted.executive_summary,
            )
            deps.session.add(record)
            try:
                await deps.session.commit()
            except IntegrityError:
                # A concurrent worker stored the same resume first.
                await deps.session.rollback()
                record = (
                    await deps.session.exec(
                        select(ResumeAnalysis).where(ResumeAnalysis.sha256 == sha256)
                    )
                ).first()
                if record is None:
                    raise
            else:
                await deps.session.refresh(record)
        elif not needs_review:
            # The row was stored empty by a failed run; replace it with the
            # usable extraction so a later re-review reuses the good data.
            previous = ResumeExtractionSchema.model_validate(record.extracted_data)
            if is_empty_extraction(previous):
                record.resume_file_id = state.resume_file_id or record.resume_file_id
                record.source_filename = state.resume_filename or record.source_filename
                record.raw_text = state.resume_text[: deps.settings.max_text_chars]
                record.extracted_data = state.extracted.model_dump(mode="json")
                record.canonical_text = render_resume_text(state.extracted)
                record.summary = state.extracted.executive_summary
                await deps.session.commit()
                await deps.session.refresh(record)
        return {
            "resume_analysis_id": record.id,
            "resume_sha256": sha256,
            "needs_review": needs_review,
        }

    def route_after_extraction(state: ScoringState) -> str:
        """An extraction with no candidate data is not scored."""
        if state.needs_review or is_empty_extraction(state.extracted):
            return "manual_review"
        return "score"

    async def embed_job(state: ScoringState) -> dict[str, Any]:
        """The job spec and the job vector."""
        try:
            job_record, job_spec = await deps.job_service.analyze(
                state.job_description_text,
                state.job_id,
                title=state.job_title,
                skills=state.job_skills,
                years=state.job_years_of_experience,
            )
        except NoActiveProvider, AllProvidersExhausted:
            # No language model: the recruiter's own skill list and experience
            # requirement are enough to score against. The embedding of the
            # job does not need a model, so the semantic part of the score
            # still works.
            job_spec = build_deterministic_job_spec(
                title=state.job_title,
                description_text=state.job_description_text,
                skills=state.job_skills,
                years_of_experience=state.job_years_of_experience,
            )
            job_record = await deps.job_service.store_spec(
                state.job_description_text,
                job_spec,
                state.job_id,
                title=state.job_title,
                skills=state.job_skills,
                years=state.job_years_of_experience,
            )
            job_vector = await deps.embedder.ensure_job_embedding(job_record)
            return {"job_spec": job_spec, "job_vector": job_vector}

        job_vector = await deps.embedder.ensure_job_embedding(job_record)
        return {"job_spec": job_spec, "job_vector": job_vector}

    async def deterministic_scoring(state: ScoringState) -> dict[str, Any]:
        if state.extracted is None or state.job_spec is None:
            raise UnreadableDocument("Scoring requires both a resume and a job specification")
        result = score_candidate(
            state.extracted,
            state.job_spec,
            resume_text=state.resume_text,
            assessment=state.qualitative,
            resume_vectors=state.chunk_vectors,
            job_vector=state.job_vector,
        )
        return {"deterministic": result}

    async def evaluation(state: ScoringState) -> dict[str, Any]:
        if state.extracted is None or state.job_spec is None:
            raise UnreadableDocument("Evaluation requires an extraction and a job specification")

        max_chars = deps.settings.prompt_char_limit
        cached = await _stored_evaluation(
            deps.session,
            state.application_id,
            state.resume_analysis_id,
            spec=state.job_spec,
            extracted=state.extracted,
            resume_text=state.resume_text,
        )
        if cached is not None:
            logger.info("Reusing the stored evaluation for application %s", state.application_id)
            qualitative = await finalise_assessment(
                deps.orchestrator,
                state.extracted,
                state.job_spec,
                state.resume_text,
                cached,
                max_chars=max_chars,
                repair=False,
                output_language=state.output_language,
            )
            return {"qualitative": qualitative}

        # No pooled connection should be held during the LLM call.
        await deps.session.rollback()
        model_unavailable = False
        try:
            qualitative = await deps.orchestrator.structured_output(
                FitAssessmentSchema,
                system=EVALUATION_SYSTEM,
                user=evaluation_user_prompt(
                    state.extracted,
                    state.job_spec,
                    state.resume_text,
                    max_chars,
                    state.output_language,
                ),
            )
        except NoActiveProvider, AllProvidersExhausted:
            # The date-based and semantic parts still produce a score; the
            # run is reported as "score only" instead of "scored".
            qualitative = FitAssessmentSchema()
            model_unavailable = True
        qualitative = await finalise_assessment(
            deps.orchestrator,
            state.extracted,
            state.job_spec,
            state.resume_text,
            qualitative,
            max_chars=max_chars,
            repair=not model_unavailable,
            output_language=state.output_language,
        )
        return {"qualitative": qualitative}

    async def persist_match(state: ScoringState) -> dict[str, Any]:
        if (
            state.resume_analysis_id is None
            or state.deterministic is None
            or state.qualitative is None
        ):
            raise UnreadableDocument("Cannot persist a match without a resume analysis")
        record = await upsert_match(
            deps.session,
            application_id=state.application_id,
            candidate_id=state.candidate_id,
            job_id=state.job_id,
            resume_analysis_id=state.resume_analysis_id,
            deterministic=state.deterministic,
            qualitative=state.qualitative,
        )
        return {"match_id": record.id}

    return {
        "ingest": ingest,
        "route_after_ingest": route_after_ingest,
        "manual_review": manual_review,
        "llm_extraction": llm_extraction,
        "persist_resume": persist_resume,
        "route_after_extraction": route_after_extraction,
        "embed_job": embed_job,
        "deterministic_scoring": deterministic_scoring,
        "evaluation": evaluation,
        "persist_match": persist_match,
    }
