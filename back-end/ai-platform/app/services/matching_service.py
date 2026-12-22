"""Model-judged fit + deterministic aggregation for one resume/JD pair."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AllProvidersExhausted, NoActiveProvider, ResumeNotFound
from app.models.ats import CandidateJobMatch, ResumeAnalysis
from app.schemas.ats import (
    ComponentScores,
    DeterministicScore,
    EvaluateMatchRequest,
    EvaluateMatchResponse,
    FitAssessmentSchema,
    QualitativeEvaluationSchema,
    ResumeExtractionSchema,
)
from app.services.embedding_service import EmbeddingService
from app.services.evaluation import finalise_assessment
from app.services.job_service import JobService
from app.services.orchestrator import LLMOrchestrator
from app.services.prompts import EVALUATION_SYSTEM, evaluation_user_prompt
from app.services.scoring import score_candidate

_CENT = Decimal("0.01")


async def upsert_match(
    session: AsyncSession,
    *,
    application_id: UUID | None,
    candidate_id: UUID | None,
    job_id: UUID | None,
    resume_analysis_id: UUID,
    deterministic: DeterministicScore,
    qualitative: QualitativeEvaluationSchema,
) -> CandidateJobMatch:
    """Persists one candidate/job match, updating an existing application row.

    Shared by the HTTP evaluation endpoint and the scoring graph. Callers own
    the commit so the match and the event announcing it share a transaction.
    """
    values = {
        "application_id": application_id,
        "candidate_id": candidate_id,
        "job_id": job_id,
        "resume_analysis_id": resume_analysis_id,
        "score": Decimal(str(deterministic.score)).quantize(_CENT),
        "matching_skills": deterministic.matching_skills,
        "missing_skills": deterministic.missing_skills,
        "ai_summary": qualitative.fit_analysis,
        "qualitative": qualitative.model_dump(mode="json"),
        "component_scores": deterministic.components.model_dump(),
        "knockout_reason": deterministic.knockout_reason,
    }

    if application_id is None:
        # Ad-hoc evaluations may legitimately repeat; no unique key to conflict on.
        record = CandidateJobMatch(**values)
        session.add(record)
        await session.flush()
        await session.refresh(record)
        return record

    # One row per application: an at-least-once redelivery must update, not 500.
    statement = (
        pg_insert(CandidateJobMatch)
        .values(**values)
        .on_conflict_do_update(
            index_elements=[CandidateJobMatch.application_id],
            set_={key: value for key, value in values.items() if key != "application_id"},
        )
        .returning(CandidateJobMatch.id)
    )
    result = await session.execute(statement)
    record_id = result.scalar_one()
    await session.flush()
    return (
        await session.exec(select(CandidateJobMatch).where(CandidateJobMatch.id == record_id))
    ).one()


class MatchingService:
    def __init__(
        self,
        session: AsyncSession,
        orchestrator: LLMOrchestrator,
        embedder: EmbeddingService,
        job_service: JobService,
        settings: Settings,
    ) -> None:
        self._session = session
        self._orchestrator = orchestrator
        self._embedder = embedder
        self._job_service = job_service
        self._settings = settings

    async def evaluate(self, payload: EvaluateMatchRequest) -> EvaluateMatchResponse:
        resume = await self._session.get(ResumeAnalysis, payload.resume_analysis_id)
        if resume is None:
            raise ResumeNotFound(f"Resume analysis '{payload.resume_analysis_id}' was not found")

        extracted = ResumeExtractionSchema.model_validate(resume.extracted_data)
        resume_text = resume.raw_text or ""
        resume_id = resume.id
        # Embed before the JD analysis: analyze() may roll back and expire `resume`.
        resume_vector = await self._embedder.ensure_resume_embedding(resume)
        job_record, spec = await self._job_service.analyze(
            payload.job_description_text, payload.job_id
        )
        job_vector = await self._embedder.ensure_job_embedding(job_record)

        # No pooled connection should be held during the LLM call.
        await self._session.rollback()
        max_chars = self._prompt_char_limit()
        model_unavailable = False
        try:
            assessment = await self._orchestrator.structured_output(
                FitAssessmentSchema,
                system=EVALUATION_SYSTEM,
                user=evaluation_user_prompt(
                    extracted,
                    spec,
                    resume_text,
                    max_chars,
                ),
            )
        except NoActiveProvider, AllProvidersExhausted:
            assessment = FitAssessmentSchema()
            model_unavailable = True
        qualitative = await finalise_assessment(
            self._orchestrator,
            extracted,
            spec,
            resume_text,
            assessment,
            max_chars=max_chars,
            repair=not model_unavailable,
        )
        deterministic = score_candidate(
            extracted,
            spec,
            resume_text=resume_text,
            assessment=qualitative,
            resume_vectors=[resume_vector] if resume_vector else [],
            job_vector=job_vector,
        )
        record = await upsert_match(
            self._session,
            application_id=payload.application_id,
            candidate_id=payload.candidate_id,
            job_id=payload.job_id,
            resume_analysis_id=resume_id,
            deterministic=deterministic,
            qualitative=qualitative,
        )
        # The match and anything else written in this request commit together.
        await self._session.commit()

        return EvaluateMatchResponse(
            candidate_job_match_id=record.id,
            score=float(record.score),
            component_scores=ComponentScores.model_validate(record.component_scores),
            matching_skills=deterministic.matching_skills,
            missing_skills=deterministic.missing_skills,
            fit_analysis=qualitative.fit_analysis,
            strengths=qualitative.strengths,
            risks=qualitative.risks,
            interview_questions=qualitative.interview_questions,
            knockout_reason=deterministic.knockout_reason,
        )

    def _prompt_char_limit(self) -> int:
        return min(
            self._settings.max_text_chars,
            self._settings.local_llm_max_input_chars,
        )
