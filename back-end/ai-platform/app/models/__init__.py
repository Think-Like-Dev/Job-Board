"""SQLModel tables persisted in the ``job_board_ai_ats`` database."""

from sqlmodel import SQLModel

from app.models.ats import (
    CancelledApplication,
    CandidateJobMatch,
    JobAnalysis,
    JobEmbedding,
    OutboxEvent,
    ResumeAnalysis,
    ResumeEmbedding,
)
from app.models.documents import ExtractionReview, ResumeChunk, ResumeDocument
from app.models.llm_config import (
    AICredential,
    AIModel,
    AIModelFailure,
    AIProvider,
)

__all__ = [
    "AICredential",
    "AIModel",
    "AIModelFailure",
    "AIProvider",
    "CancelledApplication",
    "CandidateJobMatch",
    "ExtractionReview",
    "JobAnalysis",
    "JobEmbedding",
    "OutboxEvent",
    "ResumeAnalysis",
    "ResumeChunk",
    "ResumeDocument",
    "ResumeEmbedding",
    "SQLModel",
]
