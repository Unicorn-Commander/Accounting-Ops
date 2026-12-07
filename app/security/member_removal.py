# Copyright (C) 2026 Magic Unicorn Unconventional Technology & Stuff Inc
# and the Accounting-Ops contributors.
# SPDX-License-Identifier: Apache-2.0
"""One transactional removal policy for control-plane and local member deletion."""

import json
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.auth import _load_service_tokens
from app.db import SessionLocal
from app.tenancy import WorkspaceContext, require_role


async def cancel_elevated_invitations_created_by(
    session, workspace_id: UUID, creator_uc_uid: str
) -> list:
    """Cancel pending admin/owner invitations this person sent (AO-ROLE-1b).

    An elevated invitation carries its creator's authority. Once the creator is
    removed or no longer an owner, the link must not still grant the role.
    Returns the cancelled invitation rows (``.id``) for the caller's audit.
    """
    await session.execute(
        text("SELECT set_config('app.current_workspace', :wid, true)"),
        {"wid": str(workspace_id)},
    )
    return (
        await session.execute(
            text("""
        UPDATE public.workspace_invitation SET cancelled_at = clock_timestamp()
        WHERE workspace_id = :wid AND accepted_at IS NULL AND cancelled_at IS NULL
          AND created_by_uc_uid = :creator
          AND role IN ('owner', 'client_owner', 'admin')
        RETURNING id
    """),
            {"wid": workspace_id, "creator": creator_uc_uid},
        )
    ).all()


async def acquire_last_owner_lock(session, workspace_id: UUID) -> None:
    """Serialize local last-owner checks for one workspace in this transaction.

    Keyed on (workspace id, 218) — the same key remove_person uses, so a
    removal racing an owner demotion blocks behind one or the other instead
    of both passing the last-owner count.

    Ordering rule (AO-RACE-2b): every caller acquires THIS advisory lock
    before taking any FOR UPDATE row lock on user_account or
    workspace_membership for the workspace it guards. Both last-owner paths
    (remove_person and the demotion guard in members.update_member) then take
    the lock in the same order, so a demotion racing a removal of the same
    owner serializes on the lock instead of deadlocking on the row locks.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:wid, 218))"),
        {"wid": str(workspace_id)},
    )


async def _lock_person(
    session, *, subject: str | None, user_id: UUID | None, nowait: bool = False
):
    """The person's ``user_account`` row, locked FOR UPDATE; None when there is none.

    Every removal takes this lock first, so it serializes with sign-in
    provisioning (FOR NO KEY UPDATE) and with invitation accept (FOR UPDATE).
    ``nowait`` is for the one look made while invitation rows are already held
    (see remove_person): it must never wait there, or it could close a cycle
    with an accept that holds the person's row and wants one of those invitations.
    """
    return (
        await session.execute(
            text(
                "SELECT id, uc_uid FROM public.user_account WHERE "
                + ("id = :person" if user_id is not None else "uc_uid = :person")
                + (" FOR UPDATE NOWAIT" if nowait else " FOR UPDATE")
            ),
            {"person": user_id if user_id is not None else subject},
        )
    ).first()


async def remove_person(
    workspace_id: UUID,
    *,
    subject: str | None = None,
    user_id: UUID | None = None,
    actor: WorkspaceContext | None = None,
    email: str | None = None,
) -> dict:
    """End membership, revoke scoped PATs, and record a receipt atomically.

    The user row lock serializes removals across workspaces and fresh JIT
    entitlement reads. Local callers must have a non-revoked membership target
    before any changes or credential counts; only the control plane may clean
    credentials left behind by an earlier local removal.

    A removal also ends what could undo it: an invitation sent to this person
    for this workspace and not yet accepted is cancelled, so an old link does
    not bring them back. The owner's next invitation starts the membership again.
    A paused owner cannot act, so only active owners count as "the last owner".

    A removal leaves a trace when it can (AOREM-R2-3): a control-plane removal
    of a subject WITH an account but NO membership row inserts a revoked row
    (lowest role, no entity scope, ``revoked_at`` set from the database clock)
    so a later sign-in JIT sees a removal, not an empty slate. For a subject
    with NO account there is no key to a membership row: the caller may send
    an optional email in the body and pending invitations to that email are
    cancelled; without it nothing local can be done. That is the accepted
    limit — Ops-Center is the authority for such a subject, and the entitlement
    answer at sign-in is the gate there (no account means no seat to revoke,
    and a later sign-in seats nothing unless Ops-Center says so). Ops-Center
    should therefore always send the email.

    The email in the body is also honoured for a subject WITH an account: the
    invitations to it are cancelled in addition to those to the account's own
    email (an account may have no email on file, or another one). What
    actually keeps an invitation issued before the removal from restarting the
    membership is the time fence in ``accept_invitation``, not this cancel.

    Lock order (AOREM-R2-4 / AOREM-R3-1, the one order shared with invitation
    accept in app/api/members.py): (1) the workspace advisory lock (seed 218)
    where this caller takes it, (2) the target's ``user_account`` row FOR
    UPDATE, (3) the ``workspace_membership`` row FOR UPDATE, (4) the
    ``workspace_invitation`` rows (locked and revoked unconditionally).
    Accept takes (2) the recipient's account, (3) the membership rows it
    touches — recipient's plus, for an elevated invitation, the creator's —
    one row per statement in ascending ``m.id``, then (4) the invitation, in
    the same order. Removal locks only the target's SINGLE membership row, so
    it can never take two shared memberships in a conflicting order; accept's
    ascending-id rule keeps two concurrent accepts from doing so either. The
    moment of removal (``revoked_at``) is stamped by the statement that runs
    AFTER (3) is held, never before a lock wait: a statement that waits for a
    row lock does not re-evaluate ``clock_timestamp()`` when the holder only
    locked the row, so a stamp taken in the UPDATE that waits would be older
    than an invitation created during the wait.
    """
    if actor is not None:
        require_role(actor, "admin")
    named_email = (email or "").strip().lower() or None
    async with SessionLocal() as session, session.begin():
        if not (
            await session.execute(
                text("SELECT 1 FROM public.workspace WHERE id = :wid"), {"wid": workspace_id}
            )
        ).first():
            raise HTTPException(404, "Workspace not found")
        if actor is not None:
            # AO-RACE-2b: the owner branch below FOR UPDATEs the membership
            # row; take the shared last-owner lock FIRST (see the ordering
            # rule on acquire_last_owner_lock) so a racing owner demotion in
            # update_member, which locks in the same order, serializes on the
            # advisory lock instead of deadlocking on the row locks. The
            # target role is unknown until the row reads, so a local owner
            # removal takes the lock unconditionally; non-owner removals and
            # control-plane removals (actor is None) pay the uncontended lock
            # or none at all.
            await acquire_last_owner_lock(session, workspace_id)
        person = await _lock_person(session, subject=subject, user_id=user_id)
        if person is None:
            if actor is not None:
                raise HTTPException(404, "No such member")
            # AOREM-R2-3: no account key means no membership row can record
            # the removal; the only local trace left is cancelling pending
            # invitations, and only when the caller named the email. Both
            # sides lower-case: invitation rows are written lower-cased, but
            # a legacy or hand-seeded mixed-case row must still match.
            if named_email:
                await session.execute(
                    text("SELECT set_config('app.current_workspace', :wid, true)"),
                    {"wid": str(workspace_id)},
                )
                orphaned = (
                    await session.execute(
                        text("""
                    UPDATE public.workspace_invitation SET cancelled_at = clock_timestamp()
                    WHERE workspace_id = :wid AND accepted_at IS NULL AND cancelled_at IS NULL
                      AND lower(email) = :email
                    RETURNING id
                """),
                        {"wid": workspace_id, "email": named_email},
                    )
                ).all()
                for invitation in orphaned:
                    await session.execute(
                        text("""
                        INSERT INTO public.membership_audit (
                            workspace_id, actor_uc_uid, action, invited_email,
                            invitation_id, occurred_at
                        ) VALUES (:wid, :actor, 'invitation_cancel', :email,
                                  :invitation, clock_timestamp())
                    """),
                        {
                            "wid": workspace_id,
                            "actor": "ops-center",
                            "email": named_email,
                            "invitation": invitation.id,
                        },
                    )
                # The UPDATE above may have waited for an invitation accept that
                # was creating this very person's account: it finds nothing left
                # to cancel (the invitation is accepted now), and the person
                # exists. Look again, as a new statement that sees what committed,
                # and remove them through the normal path below instead of
                # answering 204 for a member who is in. NOWAIT: this look is made
                # holding the invitation rows just cancelled, the reverse of the
                # order above, so it may not wait; a person row that is busy then
                # fails the call (retry) instead of risking a deadlock.
                person = await _lock_person(
                    session, subject=subject, user_id=user_id, nowait=True
                )
            if person is None:
                return {"revoked_pat_count": 0, "static_service_token_count": 0}
        params = {"wid": workspace_id, "uid": person.id}
        member = (
            await session.execute(
                text("""
            SELECT role::text AS role, entity_scope, status
            FROM public.workspace_membership
            WHERE workspace_id = :wid AND user_id = :uid FOR UPDATE
        """),
                params,
            )
        ).first()
        if actor is not None:
            if member is None or member.status == "revoked":
                raise HTTPException(404, "No such member")
            if person.uc_uid == actor.user_uc_uid:
                raise HTTPException(400, "Cannot remove yourself")
            if member.role in {"owner", "admin", "client_owner"}:
                require_role(actor, "owner")
            if member.role in {"owner", "client_owner"}:
                # The lock is already held from before the row reads above.
                owners = (
                    await session.execute(
                        text("""
                    SELECT count(*) FROM public.workspace_membership
                    WHERE workspace_id = :wid AND role IN ('owner', 'client_owner')
                      AND status = 'active'
                """),
                        {"wid": workspace_id},
                    )
                ).scalar_one()
                if owners <= 1:
                    raise HTTPException(400, "Cannot remove the last owner")
        if member is None and actor is None:
            # AOREM-R2-3 trace: an account with no membership row still gets a
            # revoked row (lowest role, no entity scope) so a later sign-in JIT
            # and old invitations meet a removal, not an empty slate. The
            # person row is locked above, and JIT / accept take that same lock
            # before writing a membership, so nothing can insert concurrently.
            await session.execute(
                text("""
                INSERT INTO public.workspace_membership
                    (id, workspace_id, user_id, role, status, revoked_at)
                VALUES (gen_random_uuid(), :wid, :uid,
                        CAST('viewer' AS workspace_role), 'revoked', clock_timestamp())
                ON CONFLICT ON CONSTRAINT uq_workspace_membership
                DO UPDATE SET status = 'revoked', revoked_at = clock_timestamp()
            """),
                params,
            )
        # A tombstone uses existing UPDATE grants, preserves pause semantics and
        # remains excluded by the unmodified active-membership authorization.
        # Every removal moves revoked_at FORWARD from the DATABASE clock — also
        # for an already-revoked row (a repeated removal re-dates the fence, so
        # an invitation created between the two removals stays dead). The row
        # is locked above; the clock is clock_timestamp(), never the app clock.
        await session.execute(
            text("""
            UPDATE public.workspace_membership
               SET status = 'revoked', revoked_at = clock_timestamp()
            WHERE workspace_id = :wid AND user_id = :uid
        """),
            params,
        )
        revoked = (
            await session.execute(
                text("""
            UPDATE public.personal_access_token SET revoked_at = clock_timestamp()
            WHERE owner_user_id = :uid AND revoked_at IS NULL
              AND (
                workspace_scope = ARRAY[CAST(:wid AS uuid)]
                OR ((workspace_scope IS NULL OR cardinality(workspace_scope) != 1)
                    AND NOT EXISTS (
                        SELECT 1 FROM public.workspace_membership
                        WHERE user_id = :uid AND status = 'active'
                    ))
              )
            RETURNING id
        """),
                params,
            )
        ).all()
        static_count = sum(
            entry.get("uc_uid") == person.uc_uid for entry in _load_service_tokens().values()
        )
        receipt = {"revoked_pat_count": len(revoked), "static_service_token_count": static_count}
        await session.execute(
            text("SELECT set_config('app.current_workspace', :wid, true)"),
            {"wid": str(workspace_id)},
        )
        # Repeated removal intentionally advances occurred_at (rule 13), without
        # revoking a credential twice. No owner email or bearer is recorded.
        await session.execute(
            text("""
            INSERT INTO public.membership_audit (
                workspace_id, actor_uc_uid, action, target_user_id, old_role, old_entity_scope,
                revoked_pat_count, static_service_token_count, occurred_at
            ) VALUES (:wid, :actor, 'removal', :uid, :role, CAST(:scope AS jsonb), :revoked_pat_count,
                      :static_service_token_count, clock_timestamp())
        """),
            {
                **params,
                **receipt,
                "actor": actor.user_uc_uid if actor else "ops-center",
                "role": member.role if member else None,
                "scope": (
                    json.dumps(member.entity_scope)
                    if member and member.entity_scope is not None else None
                ),
            },
        )
        # Invitation emails are lower-cased on write, but compare lower on BOTH
        # sides so a legacy or hand-seeded mixed-case invitation row is still
        # matched (AOREM-3). The addresses are the account's own and the one
        # the caller named in the DELETE body, if any; a person with neither has
        # nothing to match here and is protected by the time fence at accept.
        cancelled = (
            await session.execute(
                text("""
            UPDATE public.workspace_invitation SET cancelled_at = clock_timestamp()
            WHERE workspace_id = :wid AND accepted_at IS NULL AND cancelled_at IS NULL
              AND lower(email) IN (
                    SELECT lower(email) FROM public.user_account WHERE id = :uid
                    UNION
                    SELECT CAST(:named AS text)
                  )
            RETURNING id
        """),
                {**params, "named": named_email},
            )
        ).all()
        # Elevated invitations this person created lose their authority too.
        cancelled = list(cancelled) + list(
            await cancel_elevated_invitations_created_by(session, workspace_id, person.uc_uid)
        )
        for invitation in cancelled:
            await session.execute(
                text("""
                INSERT INTO public.membership_audit (
                    workspace_id, actor_uc_uid, action, target_user_id, invitation_id, occurred_at
                ) VALUES (:wid, :actor, 'invitation_cancel', :uid, :invitation, clock_timestamp())
            """),
                {
                    **params,
                    "actor": actor.user_uc_uid if actor else "ops-center",
                    "invitation": invitation.id,
                },
            )
        return receipt
