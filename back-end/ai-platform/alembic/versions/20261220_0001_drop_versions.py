"""drop extraction and weights versions

Revision ID: 20261220_0001
Revises: 20261201_0005
Create Date: 2026-12-20

Prompt and scoring changes no longer key cached rows by a version string:
`resume_analysis` is unique by file hash, `job_analysis` by content hash, and
`candidate_job_match` no longer carries a weights version.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261220_0001"
down_revision = "20261201_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("resume_analysis_sha_version_key", "resume_analysis", type_="unique")
    op.drop_constraint("job_analysis_hash_version_key", "job_analysis", type_="unique")
    op.drop_column("resume_analysis", "extraction_version")
    op.drop_column("job_analysis", "extraction_version")
    op.drop_column("candidate_job_match", "weights_version")

    op.create_unique_constraint("resume_analysis_sha256_key", "resume_analysis", ["sha256"])
    op.create_unique_constraint("job_analysis_content_hash_key", "job_analysis", ["content_hash"])


def downgrade() -> None:
    op.drop_constraint("job_analysis_content_hash_key", "job_analysis", type_="unique")
    op.drop_constraint("resume_analysis_sha256_key", "resume_analysis", type_="unique")

    op.add_column(
        "candidate_job_match",
        sa.Column(
            "weights_version",
            sa.String(length=20),
            server_default=sa.text("'v2'"),
            nullable=False,
        ),
    )
    op.add_column(
        "job_analysis",
        sa.Column(
            "extraction_version",
            sa.String(length=20),
            server_default=sa.text("'v1'"),
            nullable=False,
        ),
    )
    op.add_column(
        "resume_analysis",
        sa.Column(
            "extraction_version",
            sa.String(length=20),
            server_default=sa.text("'v1'"),
            nullable=False,
        ),
    )

    op.create_unique_constraint(
        "resume_analysis_sha_version_key",
        "resume_analysis",
        ["sha256", "extraction_version"],
    )
    op.create_unique_constraint(
        "job_analysis_hash_version_key",
        "job_analysis",
        ["content_hash", "extraction_version"],
    )
