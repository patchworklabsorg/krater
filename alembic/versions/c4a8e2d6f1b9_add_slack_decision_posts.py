"""when a revision was decided, and when Slack was told

Revision ID: c4a8e2d6f1b9
Revises: d2f6b8a4e1c9
Create Date: 2026-12-26 18:00:00.000000

The periodic Slack job posts a decision whose own job never told Slack, and only one with a `decided_at` in the last
week. So older decisions keep a null `decided_at`, or it would announce them all; those since 2026-12-26 get theirs.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4a8e2d6f1b9"
down_revision: str | Sequence[str] | None = "d2f6b8a4e1c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("decided_at", "slack_review_decision_at", "slack_team_decision_at")


def upgrade() -> None:
    """Upgrade schema."""
    for name in _COLUMNS:
        op.add_column("project_revisions", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    # The last review decided it, or else an admin's override, which leaves no review.
    op.execute(
        """
        UPDATE project_revisions AS r SET decided_at = d.at
        FROM (
            SELECT revision_id, max(at) AS at FROM (
                SELECT revision_id, created_at AS at FROM reviews
                UNION ALL
                SELECT (payload->>'revision_id')::uuid, created_at FROM audit_events
                WHERE action IN ('admin_approve', 'admin_reject') AND payload->>'revision_id' IS NOT NULL
            ) AS decisions
            GROUP BY revision_id
        ) AS d
        WHERE d.revision_id = r.id AND r.outcome::text IN ('approved', 'rejected')
          AND d.at >= '2026-12-26T00:00:00+00:00'
        """
    )


def downgrade() -> None:
    """Downgrade schema."""
    for name in reversed(_COLUMNS):
        op.drop_column("project_revisions", name)
