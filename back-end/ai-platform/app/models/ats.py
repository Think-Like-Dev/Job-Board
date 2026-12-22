"""Resume analysis, embeddings, and candidate/job match records."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlmodel import Field, SQLModel

from app.core.config import get_settings
from app.core.constants import EXTRACTION_VERSION, WEIGHTS_VERSION
from app.models.llm_config import created_at_column, uuid_pk

# The vector size follows the configured embedding model, so swapping the model
# (and its size) is a configuration change plus the Alembic migration that
# alters the column type.
EMBEDDING_DIM = get_settings().embedding_dim


class ResumeAnalysis(SQLModel, table=True):
    __tablename__ = "resume_analysis"
    __table_args__ = (
        UniqueConstraint("sha256", "extraction_version", name="resume_analysis_sha_version_key"),
    )

    id: UUID = Field(sa_column=uuid_pk())
    resume_file_id: UUID | None = Field(
        sa_column=Column(PG_UUID(as_uuid=True), nullable=True, index=True)
    )
    source_filename: str | None = Field(sa_column=Column(String(255), nullable=True))
    sha256: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    extraction_version: str = Field(
        sa_column=Column(
            String(20),
            nullable=False,
            server_default=text(f"'{EXTRACTION_VERSION}'"),
        )
    )
    raw_text: str = Field(sa_column=Column(Text, nullable=False, server_default=text("''")))
    extracted_data: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    # The deterministic rendering of `extracted_data`: what the embeddings are
    # computed from. Kept next to the JSON so a model swap re-embeds without a
    # new extraction.
    canonical_text: str = Field(sa_column=Column(Text, nullable=False, server_default=text("''")))
    summary: str = Field(sa_column=Column(Text, nullable=False, server_default=text("''")))
    created_at: datetime = Field(sa_column=created_at_column())


class ResumeEmbedding(SQLModel, table=True):
    __tablename__ = "resume_embeddings"
    __table_args__ = (
        UniqueConstraint("resume_analysis_id", "model", name="resume_embeddings_resume_model_key"),
        Index(
            "ix_resume_embeddings_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: UUID = Field(sa_column=uuid_pk())
    resume_analysis_id: UUID = Field(
        sa_column=Column(
            PG_UUID(as_uuid=True),
            ForeignKey("resume_analysis.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    embedding: list[float] = Field(sa_column=Column(Vector(EMBEDDING_DIM), nullable=False))
    model: str = Field(sa_column=Column(String(150), nullable=False))
    created_at: datetime = Field(sa_column=created_at_column())


class JobAnalysis(SQLModel, table=True):
    __tablename__ = "job_analysis"
    __table_args__ = (
        UniqueConstraint(
            "content_hash", "extraction_version", name="job_analysis_hash_version_key"
        ),
    )

    id: UUID = Field(sa_column=uuid_pk())
    job_id: UUID | None = Field(sa_column=Column(PG_UUID(as_uuid=True), nullable=True, index=True))
    content_hash: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    extraction_version: str = Field(
        sa_column=Column(
            String(20),
            nullable=False,
            server_default=text(f"'{EXTRACTION_VERSION}'"),
        )
    )
    extracted_data: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    summary: str = Field(sa_column=Column(Text, nullable=False, server_default=text("''")))
    # The job description as it was submitted, kept so a job can be re-embedded
    # later without asking the core API for it again.
    source_text: str = Field(sa_column=Column(Text, nullable=False, server_default=text("''")))
    created_at: datetime = Field(sa_column=created_at_column())


class JobEmbedding(SQLModel, table=True):
    __tablename__ = "job_embeddings"
    __table_args__ = (
        UniqueConstraint("job_id", "model", name="job_embeddings_job_model_key"),
        Index(
            "ix_job_embeddings_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: UUID = Field(sa_column=uuid_pk())
    job_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), nullable=False, index=True))
    embedding: list[float] = Field(sa_column=Column(Vector(EMBEDDING_DIM), nullable=False))
    model: str = Field(sa_column=Column(String(150), nullable=False))
    created_at: datetime = Field(sa_column=created_at_column())


class CandidateJobMatch(SQLModel, table=True):
    __tablename__ = "candidate_job_match"

    id: UUID = Field(sa_column=uuid_pk())
    application_id: UUID | None = Field(
        sa_column=Column(PG_UUID(as_uuid=True), nullable=True, unique=True, index=True)
    )
    candidate_id: UUID | None = Field(
        sa_column=Column(PG_UUID(as_uuid=True), nullable=True, index=True)
    )
    job_id: UUID | None = Field(sa_column=Column(PG_UUID(as_uuid=True), nullable=True, index=True))
    resume_analysis_id: UUID | None = Field(
        sa_column=Column(
            PG_UUID(as_uuid=True),
            ForeignKey("resume_analysis.id", ondelete="SET NULL"),
            nullable=True,
        )
    )
    score: Decimal = Field(sa_column=Column(Numeric(5, 2), nullable=False))
    matching_skills: list[str] = Field(
        sa_column=Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    )
    missing_skills: list[str] = Field(
        sa_column=Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    )
    ai_summary: str = Field(sa_column=Column(Text, nullable=False, server_default=text("''")))
    # The whole qualitative evaluation, so a re-review reuses the narrative and
    # the status instead of calling the model again and flipping the badge.
    qualitative: dict[str, Any] = Field(
        sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )
    component_scores: dict[str, float] = Field(
        sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )
    weights_version: str = Field(
        sa_column=Column(String(20), nullable=False, server_default=text(f"'{WEIGHTS_VERSION}'"))
    )
    knockout_reason: str | None = Field(sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(sa_column=created_at_column())


class CancelledApplication(SQLModel, table=True):
    """Applications the AI service must not score (or must stop scoring).

    The core API cannot be read from this service, so a withdrawal or a
    rejection travels over the broker and is recorded here. The scoring
    consumer checks this table before it starts a run and again before it
    publishes a result.
    """

    __tablename__ = "cancelled_applications"

    application_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), primary_key=True))
    reason: str | None = Field(sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(sa_column=created_at_column())


def _timestamp(nullable: bool) -> Column:
    return Column(
        DateTime(timezone=True),
        nullable=nullable,
        server_default=func.now(),
    )


class OutboxEvent(SQLModel, table=True):
    """The AI service's own outbox, written in the match transaction."""

    __tablename__ = "event_outbox"

    id: UUID = Field(sa_column=uuid_pk())
    aggregate_type: str = Field(sa_column=Column(String(100), nullable=False))
    aggregate_id: UUID = Field(sa_column=Column(PG_UUID(as_uuid=True), nullable=False, index=True))
    event_type: str = Field(sa_column=Column(String(100), nullable=False))
    routing_key: str = Field(sa_column=Column(String(100), nullable=False))
    payload: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    status: str = Field(sa_column=Column(String(20), nullable=False, server_default="PENDING"))
    attempts: int = Field(sa_column=Column(Integer, nullable=False, server_default="0"))
    last_error: str | None = Field(sa_column=Column(Text, nullable=True))
    next_attempt_at: datetime = Field(sa_column=_timestamp(nullable=False))
    published_at: datetime | None = Field(sa_column=_timestamp(nullable=True))
    created_at: datetime = Field(sa_column=_timestamp(nullable=False))
