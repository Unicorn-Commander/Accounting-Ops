"""public schema: workspace_membership += revoked_at (AOREM-R2-1)

Revision ID: 0024_membership_revoked_at
Revises: 0023_force_rls_audit_logs
Create Date: 2026-11-28

A revoked row must carry the moment it was revoked, so that nothing issued
BEFORE that moment (an invitation created earlier, a delayed provisioning
call) can bring it back, and anything issued AFTER it (a fresh invitation)
can. ``revoked_at TIMESTAMPTZ NULL`` records that moment from the DATABASE
clock (``clock_timestamp()``); the invitation's ``created_at`` comes from the
same clock, so the comparison is same-source.

Backfill: existing revoked rows get ``revoked_at = clock_timestamp()`` at
migration time. The backfill UPDATE must be RE-RUN after any roll back and
roll forward: an old image (pre-this-change) writes ``status='revoked'`` with
a NULL ``revoked_at``, and a revoked row with a NULL ``revoked_at`` is CLOSED
(no revive predicate accepts it), so those rows would otherwise never be
revivable through the time fence.

Additive and reversible. Grants/RLS: the runtime role holds TABLE-LEVEL
``GRANT SELECT, INSERT, UPDATE ON public.workspace_membership`` (public/0003
upgrade step 2) which covers new columns automatically, and the table has no
RLS policies (public/0003 RLS_TABLES does not list it) — same as 0015, no
extra grant or policy needed.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024_membership_revoked_at"
down_revision: str | None = "0023_force_rls_audit_logs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _column_exists() -> bool:
    bind = op.get_bind()
    return bool(
        bind.execute(
            sa.text(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'workspace_membership'
                  AND column_name = 'revoked_at'
                """
            )
        ).first()
    )


def upgrade() -> None:
    if not _column_exists():
        op.execute(
            "ALTER TABLE public.workspace_membership "
            "ADD COLUMN revoked_at TIMESTAMPTZ NULL"
        )
    # Idempotent backfill (also the statement to re-run after a roll back +
    # roll forward, see the docstring): every revoked row without a moment
    # gets one, from the database clock.
    op.execute(
        "UPDATE public.workspace_membership "
        "SET revoked_at = clock_timestamp() "
        "WHERE status = 'revoked' AND revoked_at IS NULL"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE public.workspace_membership DROP COLUMN IF EXISTS revoked_at"
    )
