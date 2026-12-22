"""unique keys for applicationless stored documents

Revision ID: 20261201_0005
Revises: 20261122_0004
Create Date: 2026-12-01

`resume_documents` already has a unique `(application_id, sha256)` index, but
PostgreSQL treats NULL `application_id` values as distinct. These partial
unique indexes extend the same reuse guarantee to applicationless documents:
one per `(resume_file_id, sha256)` when a file id is known, and one per
`sha256` when neither owner id is present.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261201_0005"
down_revision = "20261122_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "resume_documents_file_sha_key",
        "resume_documents",
        ["resume_file_id", "sha256"],
        unique=True,
        postgresql_where=sa.text("application_id IS NULL AND resume_file_id IS NOT NULL"),
    )
    op.create_index(
        "resume_documents_anon_sha_key",
        "resume_documents",
        ["sha256"],
        unique=True,
        postgresql_where=sa.text("application_id IS NULL AND resume_file_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("resume_documents_anon_sha_key", table_name="resume_documents")
    op.drop_index("resume_documents_file_sha_key", table_name="resume_documents")
