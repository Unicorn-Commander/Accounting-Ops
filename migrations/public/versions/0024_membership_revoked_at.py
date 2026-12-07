"""public schema: workspace_membership += revoked_at (AOREM-R2-1)

Revision ID: 0024_membership_revoked_at
Revises: 0023_force_rls_audit_logs
Create Date: 2026-11-28

A revoked row must carry the moment it was revoked, so that nothing issued
BEFORE that moment (an invitation created earlier, a delayed provisioning
call) can bring it back, and anything issued AFTER it (a fresh invitation)
can. ``revoked_at TIMESTAMPTZ NULL`` records that moment from the DATABASE
clock (``clock_timestamp()``); the invitation's ``created_at`` comes from the
same server's clock (``now()``), so the comparison is same-source.

Backfill: every existing revoked row is stamped with the migration time, so a
pending invitation created before the release no longer restarts a person who
was removed before it (the owner invites again).

ROLL BACK AND ROLL FORWARD: when only the image goes back (the column stays),
re-run this statement after rolling forward. It stamps EVERY revoked row, not
only the ones with no moment:

    UPDATE public.workspace_membership
       SET revoked_at = clock_timestamp() WHERE status = 'revoked';

The old image writes ``status='revoked'`` without a ``revoked_at`` (a revoked
row with no moment is CLOSED: no restart accepts it), it re-seats revoked rows
at sign-in without clearing their old moment, and it removes them again
leaving that old moment. A row stamped before the old image ran would
otherwise let an invitation created in between restart a person the old image
removed later. Anyone the old image re-admitted meanwhile is active and has to
be removed again.

Additive and reversible (``downgrade`` drops the column). An image that does
not know the column keeps working against it. Grants/RLS: the runtime role
holds TABLE-LEVEL ``GRANT SELECT, INSERT, UPDATE ON public.workspace_membership``
(public/0003 upgrade step 2) which covers new columns automatically, and the
table has no RLS policies (public/0003 RLS_TABLES does not list it), the same
as 0015, so no extra grant or policy is needed.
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
    # The backfill, and the same statement to re-run after a roll back + roll
    # forward (see the docstring): every revoked row is stamped from the
    # database clock.
    op.execute(
        "UPDATE public.workspace_membership "
        "SET revoked_at = clock_timestamp() "
        "WHERE status = 'revoked'"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE public.workspace_membership DROP COLUMN IF EXISTS revoked_at"
    )
