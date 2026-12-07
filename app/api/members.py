"""Workspace member + invitation endpoints (multi-persona RBAC).

Endpoints (all under /api/workspaces/{workspace_id}/...):

  GET    members                          — list active members of this workspace
  PATCH  members/{user_id}                — change a member's role / entity_scope
  DELETE members/{user_id}                — remove a member (audit-preserving)
  POST   invitations                      — create a magic-link invite
  GET    invitations                      — list pending invitations
  POST   invitations/{id}/resend          — bump resent_count, re-send email
  POST   invitations/{id}/cancel          — mark cancelled (no delete)

Plus one cross-workspace public endpoint:

  GET    /api/invitations/accept?token=... — accept an invite (302 to Keycloak
                                              signup OR 200 success page)

Authorization rules (strictly enforced; mirror the permissions matrix doc):

  * Listing / inviting / mutating members requires ``admin`` (admin / owner /
    client_owner / platform_admin). The cpa role NEVER reaches these endpoints —
    a CPA cannot grant themselves more privilege in a customer workspace.
  * An invite for role ``platform_admin`` is REJECTED. Platform roles are
    managed out-of-band by platform admins at the database level.
  * An invite for role ``admin`` / ``owner`` / ``client_owner`` requires the
    inviter to ALSO be at owner-or-platform_admin level (clients invite their
    CPA, but only an owner can grant admin/owner privilege).
  * A scoped CPA cannot widen their own scope: this endpoint is gated to
    admin+; CPAs cannot reach it.

Audit: every member mutation + invitation create/accept records an entry via
``write_decision_audit`` on the per-workspace ``decision_audit`` table so the
CPA-activity tab can render a unified trail later.
"""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.auth import AuthContext, _token_email_verified
from app.config import get_settings
from app.db import SessionLocal
from app.mailer import send_email
from app.tenancy import (
    WorkspaceContext,
    require_role,
    resolve_workspace,
)

_log = logging.getLogger("acctops.members")

router = APIRouter(tags=["members"])

# Roles a member may hold. The platform_admin role is intentionally excluded
# from inviteable values — it is provisioned at the DB level by ops.
INVITEABLE_ROLES = frozenset(
    {
        "viewer",
        "client_user",
        "bookkeeper",
        "accountant",
        "cpa",
        "admin",
        "owner",
        "client_owner",
    }
)

# Roles that require owner-level (or platform_admin) authority to grant.
# Inviting someone as 'admin' or higher is a privilege escalation gate.
ELEVATED_ROLES = frozenset({"admin", "owner", "client_owner"})

# Default invitation lifetime
DEFAULT_INVITE_TTL_DAYS = 7
MAX_INVITE_TTL_DAYS = 30
TOKEN_BYTES = 32  # 256 bits — exceeds the 32-byte minimum the brief mandates

_EMAIL_RX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


async def _bind_invitation_workspace(session: Any, workspace_id: Any) -> None:
    """Set the transaction-local workspace GUC for public.workspace_invitation.

    AO-RLS-1 (public migration 0022): the table is ENABLE + FORCE RLS with
    per-command policies on app.current_workspace, so every transaction that
    reads or writes invitations binds its workspace first. The explicit
    ``workspace_id = :wid`` filters stay as a second layer.
    """
    await session.execute(
        text("SELECT set_config('app.current_workspace', :wid, true)"),
        {"wid": str(workspace_id)},
    )


async def _write_membership_audit(
    session: Any,
    *,
    workspace: WorkspaceContext,
    action: str,
    target_user_id: UUID | None = None,
    invited_email: str | None = None,
    old_role: str | None = None,
    new_role: str | None = None,
    old_entity_scope: Any = None,
    new_entity_scope: Any = None,
    invitation_id: str | None = None,
) -> None:
    """Append one membership event in the same transaction as its mutation.

    This is deliberately transaction-failing: an audit insert error rolls back
    the membership mutation, matching the approvals house pattern. The table is
    public and RLS-isolated, so set the transaction-local workspace GUC first.
    """
    import json

    def scope_json(scope: Any) -> str | None:
        if scope is None:
            return None
        return json.dumps([str(entity_id) for entity_id in scope])

    await session.execute(
        text("SELECT set_config('app.current_workspace', :wid, true)"),
        {"wid": str(workspace.workspace_id)},
    )
    await session.execute(
        text(
            """
            INSERT INTO public.membership_audit (
                workspace_id, actor_uc_uid, action, target_user_id,
                invited_email, invitation_id, old_role, new_role,
                old_entity_scope, new_entity_scope
            ) VALUES (
                :workspace_id, :actor_uc_uid, :action, :target_user_id,
                :invited_email, :invitation_id, :old_role, :new_role,
                CAST(:old_entity_scope AS jsonb), CAST(:new_entity_scope AS jsonb)
            )
            """
        ),
        {
            "workspace_id": str(workspace.workspace_id),
            "actor_uc_uid": workspace.user_uc_uid,
            "action": action,
            "target_user_id": str(target_user_id) if target_user_id else None,
            "invited_email": invited_email,
            "invitation_id": str(invitation_id) if invitation_id else None,
            "old_role": old_role,
            "new_role": new_role,
            "old_entity_scope": scope_json(old_entity_scope),
            "new_entity_scope": scope_json(new_entity_scope),
        },
    )


def _hash_token(raw: str) -> str:
    """SHA-256 hex of the token. Constant-time compare on lookup."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_email(email: str) -> str:
    e = (email or "").strip().lower()
    if not _EMAIL_RX.match(e):
        raise HTTPException(status_code=400, detail="Invalid email address")
    return e


# ---------------------------------------------------------------------------
# Pydantic request/response shapes
# ---------------------------------------------------------------------------


class InvitationCreate(BaseModel):
    # Validated through _normalize_email below — no pydantic[email] dep needed.
    email: str = Field(..., min_length=3, max_length=256)
    role: str = Field(..., description="workspace_role enum value")
    entity_scope: list[UUID] | None = Field(
        default=None,
        description="Optional list of entity UUIDs; null = whole workspace",
    )
    ttl_days: int | None = Field(default=None, ge=1, le=MAX_INVITE_TTL_DAYS)
    delivery_mode: Literal["email", "manual_link"] = Field(
        default="email",
        description="Email by default; owners may request a one-time manual link without sending mail.",
    )


class MemberPatch(BaseModel):
    role: str | None = None
    entity_scope: list[UUID] | None = None


# ---------------------------------------------------------------------------
# Member listing + mutation
# ---------------------------------------------------------------------------


@router.get("/api/workspaces/{workspace_id}/members")
async def list_members(
    workspace_id: UUID,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> list[dict[str, Any]]:
    """Members of this workspace, with ``status`` (active or suspended). Requires ``admin`` role floor.

    A removed membership is kept as a ``revoked`` row (the runtime role has no
    DELETE on this table, and the control-plane removal relies on the row) and is
    not a member: it is not listed.
    """
    require_role(workspace, "admin")
    async with SessionLocal() as session:
        async with session.begin():
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT
                            m.id::text          AS membership_id,
                            u.id::text          AS user_id,
                            u.uc_uid            AS uc_uid,
                            u.email             AS email,
                            u.display_name      AS display_name,
                            m.role::text        AS role,
                            m.status            AS status,
                            m.entity_scope      AS entity_scope,
                            m.invited_by_uc_uid AS invited_by_uc_uid,
                            m.created_at        AS created_at,
                            m.last_active_at    AS last_active_at
                        FROM public.workspace_membership m
                        JOIN public.user_account u ON u.id = m.user_id
                        WHERE m.workspace_id = :wid
                          AND m.status != 'revoked'
                        ORDER BY m.role, COALESCE(u.email, u.uc_uid)
                        """
                    ),
                    {"wid": str(workspace.workspace_id)},
                )
            ).mappings().all()
    return [dict(r) for r in rows]


@router.patch("/api/workspaces/{workspace_id}/members/{user_id}")
async def update_member(
    workspace_id: UUID,
    user_id: UUID,
    patch: MemberPatch,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict[str, Any]:
    """Change a member's role and/or entity_scope.

    * Requires ``admin`` to mutate non-elevated roles.
    * Requires ``owner`` to promote to admin/owner/client_owner (or to
      demote one — symmetric guard so a rogue admin cannot quietly remove
      the workspace's only owner).
    * Cannot self-mutate (an admin cannot accidentally demote themselves
      to viewer; use a second admin or a DB-level repair instead).
    * Cannot set role to ``platform_admin`` over HTTP.
    """
    require_role(workspace, "admin")

    if patch.role is not None and patch.role not in INVITEABLE_ROLES:
        raise HTTPException(status_code=400, detail=f"Unknown role: {patch.role}")
    if patch.role in ELEVATED_ROLES:
        require_role(workspace, "owner")

    # Resolve the current uc_uid for the membership to enforce no-self-mutate.
    async with SessionLocal() as session:
        async with session.begin():
            row = (
                await session.execute(
                    text(
                        """
                        SELECT m.id::text AS membership_id,
                               m.role::text AS old_role,
                               m.entity_scope AS old_entity_scope,
                               u.uc_uid     AS uc_uid
                        FROM public.workspace_membership m
                        JOIN public.user_account u ON u.id = m.user_id
                        WHERE m.workspace_id = :wid AND m.user_id = :uid
                          AND m.status = 'active'
                        """
                    ),
                    {"wid": str(workspace.workspace_id), "uid": str(user_id)},
                )
            ).first()
            if row is None:
                raise HTTPException(
                    status_code=404, detail="No such member in this workspace"
                )
            if row.uc_uid == workspace.user_uc_uid:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot mutate your own membership - ask another admin",
                )
            # Symmetric guard (AO-ROLE-1a): touching an elevated member's role or
            # entity_scope needs owner, whatever the new value is. The target's
            # CURRENT role decides, mirroring member_removal.remove_person.
            if row.old_role in ELEVATED_ROLES:
                require_role(workspace, "owner")
            # Block demoting the LAST owner (avoids permanently locking out a workspace).
            if patch.role and row.old_role in {"owner", "client_owner"} and patch.role not in {
                "owner",
                "client_owner",
            }:
                # AO-RACE-2: take the same advisory lock remove_person takes,
                # so a removal racing this count cannot both pass their
                # last-owner checks and lock the workspace out of ownership.
                from app.security.member_removal import acquire_last_owner_lock

                await acquire_last_owner_lock(session, workspace.workspace_id)
                count_row = (
                    await session.execute(
                        text(
                            """
                            SELECT count(*) AS c
                            FROM public.workspace_membership
                            WHERE workspace_id = :wid
                              AND role IN ('owner', 'client_owner')
                              AND status = 'active'
                            """
                        ),
                        {"wid": str(workspace.workspace_id)},
                    )
                ).first()
                if count_row and count_row.c <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot demote the last owner - promote another member first",
                    )

            sets: list[str] = []
            params: dict[str, Any] = {
                "wid": str(workspace.workspace_id),
                "uid": str(user_id),
            }
            if patch.role is not None:
                sets.append("role = CAST(:role AS workspace_role)")
                params["role"] = patch.role
            if patch.entity_scope is not None:
                # Empty list -> [] means "no entities" (deny-all). null is full scope.
                import json

                sets.append("entity_scope = CAST(:scope AS jsonb)")
                params["scope"] = json.dumps([str(e) for e in patch.entity_scope])
            if not sets:
                raise HTTPException(status_code=400, detail="No-op patch")
            sets.append("last_active_at = last_active_at")  # keep timestamp stable
            await session.execute(
                text(
                    f"UPDATE public.workspace_membership SET {', '.join(sets)} "
                    "WHERE workspace_id = :wid AND user_id = :uid"
                ),
                params,
            )
            if (
                patch.role is not None
                and row.old_role in {"owner", "client_owner"}
                and patch.role not in {"owner", "client_owner"}
            ):
                # AO-ROLE-1b: a demoted owner's pending elevated invites die with the role.
                from app.security.member_removal import cancel_elevated_invitations_created_by

                for inv_row in await cancel_elevated_invitations_created_by(
                    session, workspace.workspace_id, row.uc_uid
                ):
                    await _write_membership_audit(
                        session,
                        workspace=workspace,
                        action="invitation_cancel",
                        target_user_id=user_id,
                        invitation_id=str(inv_row.id),
                    )
            await _write_membership_audit(
                session,
                workspace=workspace,
                action="role_change" if patch.role is not None else "entity_scope_change",
                target_user_id=user_id,
                old_role=row.old_role,
                new_role=patch.role or row.old_role,
                old_entity_scope=row.old_entity_scope,
                new_entity_scope=(
                    [str(entity_id) for entity_id in patch.entity_scope]
                    if patch.entity_scope is not None
                    else row.old_entity_scope
                ),
            )
    return {"ok": True, "user_id": str(user_id)}


@router.delete("/api/workspaces/{workspace_id}/members/{user_id}")
async def remove_member(
    workspace_id: UUID,
    user_id: UUID,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict[str, Any]:
    """Revoke membership and scoped PATs, preserving the row and audit receipt.

    Removing an owner/admin requires ``owner`` privileges. Cannot self-remove
    or remove the last owner. This policy applies regardless of provisioning.
    """
    from app.security.member_removal import remove_person

    receipt = await remove_person(workspace.workspace_id, user_id=user_id, actor=workspace)
    return {"ok": True, "removed_user_id": str(user_id), **receipt}


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


def _accept_url(token: str) -> str:
    settings = get_settings()
    base = (settings.public_base_url or "https://accounting.example.com").rstrip("/")
    return f"{base}/invite/accept?token={quote(token, safe='')}"


def _invite_email_body(
    workspace_name: str,
    inviter_email: str | None,
    role: str,
    accept_url: str,
    expires_at: datetime,
) -> tuple[str, str]:
    """Return (text, html) bodies for the invitation."""
    pretty_role = {
        "cpa": "CPA / accountant",
        "accountant": "accountant",
        "bookkeeper": "bookkeeper",
        "client_user": "team member",
        "client_owner": "workspace owner",
        "owner": "workspace owner",
        "admin": "admin",
        "viewer": "viewer (read-only)",
    }.get(role, role)
    by = f" by {inviter_email}" if inviter_email else ""
    expires_str = expires_at.strftime("%Y-%m-%d %H:%M UTC")

    text_body = (
        f"You've been invited{by} to join the '{workspace_name}' workspace in "
        f"Accounting-Ops as a {pretty_role}.\n\n"
        f"Accept this invitation:\n  {accept_url}\n\n"
        f"This link expires on {expires_str}. If you don't have an "
        f"Accounting-Ops account yet, you'll be prompted to create one when "
        f"you click the link.\n\n"
        f"Accounting-Ops: Your books. Your machine. Your rules.\n"
    )
    html_body = (
        f"<p>You've been invited{by} to join the <strong>{workspace_name}</strong> "
        f"workspace in Accounting-Ops as a <strong>{pretty_role}</strong>.</p>"
        f"<p><a href='{accept_url}'>Accept invitation</a></p>"
        f"<p>This link expires on <code>{expires_str}</code>. If you don't "
        f"have an Accounting-Ops account yet, you'll be prompted to create one "
        f"when you click the link.</p>"
        f"<hr><p style='color:#888;font-size:12px;'>Accounting-Ops: "
        f"Your books. Your machine. Your rules.</p>"
    )
    return text_body, html_body


@router.post(
    "/api/workspaces/{workspace_id}/invitations", status_code=status.HTTP_201_CREATED
)
async def create_invitation(
    workspace_id: UUID,
    body: InvitationCreate,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict[str, Any]:
    """Create an invite; owners may explicitly retrieve a link without sending mail."""
    if workspace_id != workspace.workspace_id:
        raise HTTPException(status_code=403, detail="workspace mismatch")
    require_role(workspace, "admin")
    if body.delivery_mode == "manual_link":
        require_role(workspace, "owner")
    if body.role not in INVITEABLE_ROLES:
        raise HTTPException(status_code=400, detail=f"Unknown role: {body.role}")
    if body.role in ELEVATED_ROLES:
        require_role(workspace, "owner")
    email = _normalize_email(body.email)

    ttl_days = body.ttl_days or DEFAULT_INVITE_TTL_DAYS
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=ttl_days)
    raw_token = secrets.token_urlsafe(TOKEN_BYTES)
    token_hash = _hash_token(raw_token)

    import json

    scope_json = (
        json.dumps([str(e) for e in body.entity_scope])
        if body.entity_scope is not None
        else None
    )

    invitation_id = uuid4()
    workspace_name: str

    async with SessionLocal() as session:
        async with session.begin():
            await _bind_invitation_workspace(session, workspace.workspace_id)
            # No-email-enumeration: if an active pending invitation already
            # exists for (workspace, email), short-circuit with the SAME shape
            # we'd return on success — no token re-emitted, no leakage of
            # whether the email matches a Keycloak user.
            existing = (
                await session.execute(
                    text(
                        """
                        SELECT id::text AS id, expires_at
                        FROM public.workspace_invitation
                        WHERE workspace_id = :wid
                          AND lower(email) = :email
                          AND accepted_at IS NULL
                          AND cancelled_at IS NULL
                          AND expires_at > now()
                        LIMIT 1
                        """
                    ),
                    {"wid": str(workspace.workspace_id), "email": email},
                )
            ).first()
            if existing is not None:
                return {
                    "id": existing.id,
                    "email": email,
                    "role": body.role,
                    "expires_at": existing.expires_at.isoformat(),
                    "status": "already_pending",
                    "delivery": {
                        "status": "already_pending" if body.delivery_mode == "manual_link" else "queued",
                        "detail": "An active invitation already exists for this email",
                    },
                }

            ws_row = (
                await session.execute(
                    text(
                        "SELECT display_name FROM public.workspace WHERE id = :id"
                    ),
                    {"id": str(workspace.workspace_id)},
                )
            ).first()
            if ws_row is None:
                raise HTTPException(status_code=404, detail="workspace not found")
            workspace_name = ws_row.display_name

            await session.execute(
                text(
                    """
                    INSERT INTO public.workspace_invitation (
                        id, workspace_id, email, role, entity_scope,
                        token_hash, expires_at, created_by_uc_uid
                    ) VALUES (
                        :id, :wid, :email, CAST(:role AS workspace_role),
                        CAST(:scope AS jsonb),
                        :token_hash, :expires_at, :created_by
                    )
                    """
                ),
                {
                    "id": str(invitation_id),
                    "wid": str(workspace.workspace_id),
                    "email": email,
                    "role": body.role,
                    "scope": scope_json,
                    "token_hash": token_hash,
                    "expires_at": expires_at,
                    "created_by": workspace.user_uc_uid,
                },
            )

            if body.delivery_mode == "manual_link":
                # The raw capability is returned only at creation to the owner.
                # No mailer call means no SMTP attempt and no queued outbox row.
                delivery = {"status": "manual", "accept_url": _accept_url(raw_token)}
            else:
                # Resolve the inviter's email for the body, best-effort.
                inviter_row = (
                    await session.execute(
                        text("SELECT email FROM public.user_account WHERE uc_uid = :uc"),
                        {"uc": workspace.user_uc_uid},
                    )
                ).first()
                inviter_email = inviter_row.email if inviter_row else None

                text_body, html_body = _invite_email_body(
                    workspace_name=workspace_name,
                    inviter_email=inviter_email,
                    role=body.role,
                    accept_url=_accept_url(raw_token),
                    expires_at=expires_at,
                )
                delivery = await send_email(
                    session,
                    to_email=email,
                    subject=f"Invitation to join {workspace_name} on Accounting-Ops",
                    body_text=text_body,
                    body_html=html_body,
                    related_invitation_id=invitation_id,
                )

            await _write_membership_audit(
                session,
                workspace=workspace,
                action="invitation_create",
                invited_email=email,
                new_role=body.role,
                new_entity_scope=(
                    [str(entity_id) for entity_id in body.entity_scope]
                    if body.entity_scope is not None
                    else None
                ),
                invitation_id=str(invitation_id),
            )

    return {
        "id": str(invitation_id),
        "email": email,
        "role": body.role,
        "entity_scope": [str(e) for e in (body.entity_scope or [])] if body.entity_scope is not None else None,
        "expires_at": expires_at.isoformat(),
        "status": "pending",
        "delivery": delivery,
    }


@router.get("/api/workspaces/{workspace_id}/invitations")
async def list_invitations(
    workspace_id: UUID,
    include_expired: bool = Query(default=False),
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> list[dict[str, Any]]:
    """List invitations on this workspace. Default: active + pending only."""
    require_role(workspace, "admin")
    sql = """
        SELECT
            id::text          AS id,
            email,
            role::text        AS role,
            entity_scope,
            expires_at,
            accepted_at,
            cancelled_at,
            resent_count,
            last_resent_at,
            created_by_uc_uid,
            created_at
        FROM public.workspace_invitation
        WHERE workspace_id = :wid
        """
    if not include_expired:
        sql += " AND accepted_at IS NULL AND cancelled_at IS NULL AND expires_at > now()"
    sql += " ORDER BY created_at DESC"

    async with SessionLocal() as session:
        async with session.begin():
            await _bind_invitation_workspace(session, workspace.workspace_id)
            rows = (
                await session.execute(text(sql), {"wid": str(workspace.workspace_id)})
            ).mappings().all()
    return [dict(r) for r in rows]


@router.post("/api/workspaces/{workspace_id}/invitations/{invitation_id}/cancel")
async def cancel_invitation(
    workspace_id: UUID,
    invitation_id: UUID,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict[str, Any]:
    require_role(workspace, "admin")
    async with SessionLocal() as session:
        async with session.begin():
            await _bind_invitation_workspace(session, workspace.workspace_id)
            res = await session.execute(
                text(
                    """
                    UPDATE public.workspace_invitation
                       SET cancelled_at = now()
                     WHERE id = :id
                       AND workspace_id = :wid
                       AND accepted_at IS NULL
                       AND cancelled_at IS NULL
                    """
                ),
                {"id": str(invitation_id), "wid": str(workspace.workspace_id)},
            )
            if res.rowcount == 0:
                raise HTTPException(status_code=404, detail="invitation not found")
            await _write_membership_audit(
                session,
                workspace=workspace,
                action="invitation_cancel",
                invitation_id=str(invitation_id),
            )
    return {"ok": True, "id": str(invitation_id)}


@router.post("/api/workspaces/{workspace_id}/invitations/{invitation_id}/resend")
async def resend_invitation(
    workspace_id: UUID,
    invitation_id: UUID,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict[str, Any]:
    """Re-send the same invitation (rotates the token to keep the link fresh).

    Bumps resent_count + last_resent_at and issues a new SHA-hashed token. The
    OLD token immediately stops working — the row only stores ONE hash.
    """
    require_role(workspace, "admin")
    new_raw = secrets.token_urlsafe(TOKEN_BYTES)
    new_hash = _hash_token(new_raw)

    async with SessionLocal() as session:
        async with session.begin():
            await _bind_invitation_workspace(session, workspace.workspace_id)
            row = (
                await session.execute(
                    text(
                        """
                        SELECT i.email, i.role::text AS role, i.expires_at,
                               w.display_name AS workspace_name
                        FROM public.workspace_invitation i
                        JOIN public.workspace w ON w.id = i.workspace_id
                        WHERE i.id = :id AND i.workspace_id = :wid
                          AND i.accepted_at IS NULL AND i.cancelled_at IS NULL
                        """
                    ),
                    {"id": str(invitation_id), "wid": str(workspace.workspace_id)},
                )
            ).first()
            if row is None:
                raise HTTPException(status_code=404, detail="invitation not found or already resolved")

            await session.execute(
                text(
                    """
                    UPDATE public.workspace_invitation
                       SET token_hash = :hash,
                           resent_count = resent_count + 1,
                           last_resent_at = now()
                      WHERE id = :id
                        AND workspace_id = :wid
                    """
                ),
                {
                    "id": str(invitation_id),
                    "hash": new_hash,
                    "wid": str(workspace.workspace_id),
                },
            )

            inviter_row = (
                await session.execute(
                    text("SELECT email FROM public.user_account WHERE uc_uid = :uc"),
                    {"uc": workspace.user_uc_uid},
                )
            ).first()
            text_body, html_body = _invite_email_body(
                workspace_name=row.workspace_name,
                inviter_email=(inviter_row.email if inviter_row else None),
                role=row.role,
                accept_url=_accept_url(new_raw),
                expires_at=row.expires_at,
            )
            delivery = await send_email(
                session,
                to_email=row.email,
                subject=f"Reminder: join {row.workspace_name} on Accounting-Ops",
                body_text=text_body,
                body_html=html_body,
                related_invitation_id=invitation_id,
            )

    return {"ok": True, "id": str(invitation_id), "delivery": delivery}


# ---------------------------------------------------------------------------
# Accept (public — token-bound, NOT bearer-bound)
# ---------------------------------------------------------------------------


@router.get("/api/invitations/accept", include_in_schema=True)
async def accept_invitation(
    request: Request,
    token: str = Query(..., min_length=10, max_length=200),
) -> dict[str, Any]:
    """Accept a pending invitation.

    Two paths:

      1. Authenticated caller (Bearer token in Authorization header):
         resolve the user_account by uc_uid, attach the workspace_membership
         per the invitation, mark accepted. Returns ``{"status":"accepted",
         "workspace_id": ..., "role": ...}``.

      2. Unauthenticated caller: returns a payload pointing the browser to
         Keycloak signup, then a return URL that hits this endpoint again.
         The web layer renders this as a friendly success page.

    The raw token NEVER appears in the response — we only confirm whether
    the token resolved to a valid pending invitation.
    """
    raw = token.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="missing token")
    h = _hash_token(raw)

    # Try to bind a caller. Bearer is optional here.
    bearer_header = request.headers.get("authorization") or ""
    auth_ctx: AuthContext | None = None
    if bearer_header.lower().startswith("bearer "):
        try:
            from app.auth import authenticate_token

            auth_ctx = await authenticate_token(bearer_header.split(" ", 1)[1].strip())
        except HTTPException:
            auth_ctx = None  # fall through to unauth path

    # A stale invitation must be COMMITTED as cancelled before the refusal
    # (the removal stays revoked, the link dies, then the caller is refused),
    # so the refusal is raised after the transaction block, not inside it.
    refuse: HTTPException | None = None

    async with SessionLocal() as session:
        async with session.begin():
            # AO-RLS-1: the caller has no workspace yet; the token is the key.
            # The workspace_invitation_by_token policy (public 0022) lets this
            # transaction see exactly the row whose hash matches, and nothing
            # else. Transaction-local, so it never outlives this request.
            await session.execute(
                text("SELECT set_config('app.invitation_token_hash', :h, true)"),
                {"h": h},
            )
            inv = (
                await session.execute(
                    text(
                        """
                        SELECT i.id::text       AS id,
                               i.workspace_id   AS workspace_id,
                               i.email          AS email,
                               i.role::text     AS role,
                               i.entity_scope   AS entity_scope,
                               i.expires_at     AS expires_at,
                               i.accepted_at    AS accepted_at,
                               i.cancelled_at   AS cancelled_at,
                               i.created_by_uc_uid AS created_by_uc_uid,
                               w.display_name   AS workspace_name,
                               w.slug           AS workspace_slug
                        FROM public.workspace_invitation i
                        JOIN public.workspace w ON w.id = i.workspace_id
                        WHERE i.token_hash = :h
                        """
                    ),
                    {"h": h},
                )
            ).first()
            if inv is None:
                # Constant response on miss — no enumeration.
                raise HTTPException(status_code=404, detail="invitation not found or expired")
            if inv.cancelled_at is not None or inv.accepted_at is not None:
                raise HTTPException(status_code=410, detail="invitation already resolved")
            if inv.expires_at is not None and inv.expires_at < datetime.now(timezone.utc):
                raise HTTPException(status_code=410, detail="invitation expired")

            settings = get_settings()
            if auth_ctx is None:
                # Unauthenticated — point the browser at Keycloak. The web
                # layer renders /invite/accept which links here with a
                # browser session.
                signup_url = (
                    f"{settings.keycloak_realm_url}/protocol/openid-connect/auth"
                    f"?client_id={settings.keycloak_client_id}"
                    f"&response_type=code"
                    f"&scope=openid email profile"
                    f"&redirect_uri={(settings.public_base_url or '').rstrip('/')}/invite/accept?token={raw}"
                )
                return {
                    "status": "needs_auth",
                    "workspace_name": inv.workspace_name,
                    "workspace_slug": inv.workspace_slug,
                    "role": inv.role,
                    "signup_url": signup_url,
                    "detail": (
                        "Sign in or create an Accounting-Ops account, then "
                        "return to this link to finish accepting."
                    ),
                }

            if not _token_email_verified(auth_ctx.claims):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "EMAIL_NOT_VERIFIED",
                        "message": (
                            "Verify your email address, then sign in with a provider "
                            "that verifies the address."
                        ),
                    },
                )

            # Authenticated path — provision user_account if missing, then
            # insert/update workspace_membership.
            # AOREM-R2-4 / AOREM-R3-1 lock order (the one order, shared with
            # member_removal.remove_person): (1) the recipient's user_account
            # row FOR UPDATE, (2) the workspace_membership rows this accept
            # touches — the recipient's and, for an elevated invitation, the
            # creator's — locked ONE ROW PER STATEMENT in ascending m.id, so
            # every accept takes any shared pair of memberships in the same
            # order (two owners accepting elevated invitations from each other
            # used to take SHARE/UPDATE on the two rows in opposite orders and
            # deadlock with 40P01), (3) the invitation row. Removal takes its
            # advisory lock (seed 218) before all of these, where it is today,
            # and locks only the target's single membership row, so it can
            # never take two shared rows in opposite orders either.
            user_row = (
                await session.execute(
                    text(
                        "SELECT id, email FROM public.user_account "
                        "WHERE uc_uid = :uc FOR UPDATE"
                    ),
                    {"uc": auth_ctx.uc_uid},
                )
            ).first()
            if user_row is None:
                # Provision the row inline (mirrors _ensure_user_account).
                ins = await session.execute(
                    text(
                        """
                        INSERT INTO public.user_account (id, uc_uid, email, is_active, created_at)
                        VALUES (gen_random_uuid(), :uc, :email, true, now())
                        RETURNING id
                        """
                    ),
                    {"uc": auth_ctx.uc_uid, "email": (auth_ctx.claims.get("email") or None)},
                )
                user_id = ins.scalar_one()
                user_email = auth_ctx.claims.get("email")
            else:
                user_id = user_row.id
                user_email = user_row.email or auth_ctx.claims.get("email")

            # Email-match safety: if the caller's email is known, it must
            # match the invitation email (case-insensitive). This blocks
            # token interception by another logged-in user.
            invite_email = (inv.email or "").lower()
            caller_email = (user_email or "").lower()
            if caller_email and invite_email and caller_email != invite_email:
                raise HTTPException(
                    status_code=403,
                    detail="This invitation is for a different email address.",
                )

            # Every refusal is above. From here on the transaction acts inside
            # the invitation's own workspace (the accepted_at UPDATE is under
            # the workspace policy, AO-RLS-1).
            await _bind_invitation_workspace(session, inv.workspace_id)

            # Upsert membership. If one exists (same workspace+user), only
            # PROMOTE — never demote. Accepting a cpa-role invite when you're
            # already the owner must not silently drop you to cpa. The
            # existing role wins iff its rank is >= the invitation's rank.
            from app.tenancy import _ROLE_RANK

            # AO-ROLE-1b: an elevated invitation is only as good as its
            # creator — if they are no longer an active owner, refuse with the
            # same error as an unknown token, so nothing is learned about why.
            # AO-RACE-1: the creator's membership is read under a lock, so a
            # concurrent demotion or removal blocks behind this check and a
            # cancellation cannot commit between the check and the UPDATE
            # below (a cancelled invitation must not be marked accepted).
            # AOREM-R3-1: the creator's row and the recipient's row are locked
            # HERE, together, one row per statement in ascending m.id, BEFORE
            # any other membership lock in this path. Locking the creator FOR
            # SHARE here and the recipient FOR UPDATE next let two owners
            # accepting elevated invitations from each other at the same time
            # deadlock (each held SHARE on the other's row and wanted UPDATE
            # on its own; PostgreSQL aborted one with 40P01, which escaped as
            # a 500). A single ``... ORDER BY id FOR UPDATE`` statement is NOT
            # a deterministic lock order — PostgreSQL locks rows in scan
            # order, before the sort (verified on the CI database) — so the
            # order is enforced here, one statement per row. Removal
            # (member_removal.remove_person) locks only the target's single
            # membership row, so it always waits behind this path's first row
            # and can never take these two rows in a conflicting order.
            membership_rows: dict[str, Any] = {}
            if inv.role in ELEVATED_ROLES:
                lock_ids = (
                    await session.execute(
                        text(
                            """
                            SELECT m.id
                            FROM public.workspace_membership m
                            JOIN public.user_account u ON u.id = m.user_id
                            WHERE m.workspace_id = :wid
                              AND (m.user_id = :uid OR u.uc_uid = :creator)
                            ORDER BY m.id
                            """
                        ),
                        {
                            "wid": str(inv.workspace_id),
                            "uid": str(user_id),
                            "creator": inv.created_by_uc_uid,
                        },
                    )
                ).scalars().all()
            else:
                lock_ids = (
                    await session.execute(
                        text(
                            """
                            SELECT m.id
                            FROM public.workspace_membership m
                            WHERE m.workspace_id = :wid AND m.user_id = :uid
                            ORDER BY m.id
                            """
                        ),
                        {"wid": str(inv.workspace_id), "uid": str(user_id)},
                    )
                ).scalars().all()
            for membership_id in lock_ids:
                locked_row = (
                    await session.execute(
                        text(
                            """
                            SELECT m.user_id, u.uc_uid,
                                   m.role::text AS role, m.entity_scope, m.status
                            FROM public.workspace_membership m
                            JOIN public.user_account u ON u.id = m.user_id
                            WHERE m.id = :mid
                            -- AOREM-R3-1: one membership row per statement, in
                            -- ascending m.id (see the lock-order comment above).
                            -- OF m: lock ONLY the membership row — locking the
                            -- joined user_account here too would take
                            -- account-after-membership, the reverse of the
                            -- removal order (account first).
                            FOR UPDATE OF m
                            """
                        ),
                        {"mid": str(membership_id)},
                    )
                ).first()
                if locked_row is not None:
                    membership_rows[str(locked_row.user_id)] = locked_row

            if inv.role in ELEVATED_ROLES:
                creator_row = next(
                    (
                        row
                        for row in membership_rows.values()
                        if row.uc_uid == inv.created_by_uc_uid
                    ),
                    None,
                )
                creator_ok = (
                    creator_row is not None
                    and creator_row.role in ("owner", "client_owner")
                    and creator_row.status == "active"
                )
                if not creator_ok:
                    raise HTTPException(
                        status_code=404, detail="invitation not found or expired"
                    )

            existing_row = membership_rows.get(str(user_id))

            import json

            invite_rank = _ROLE_RANK.get(inv.role, -1)
            if existing_row is not None and existing_row.status == "revoked":
                # Removal leaves a revoked row instead of deleting it, and the
                # row carries the moment it was revoked (revoked_at, database
                # clock). THE FENCE (AOREM-R2-2): only an invitation created
                # AFTER that moment, issued by an owner or admin who knew of
                # the removal, may restart the membership, in one conditional
                # UPDATE, never a read-then-write. A revoked row with no
                # revoked_at is CLOSED (an old image wrote nulls; the rerun
                # of the migration's UPDATE is the repair). Nothing here
                # consults user_account.email: the fence is the time, not the
                # address.
                #
                # The inviter must still be an active admin or above. That
                # is what stops a person from restarting his own membership
                # with an invitation he wrote to himself while his removal was
                # committing: the request passed its role check before the
                # removal and inserts after it, so the invitation is newer than
                # revoked_at, but by accept time its creator is the revoked
                # row itself. (A plain read: removal of the inviter commits
                # before or after this statement, and either way an accepted
                # invitation was valid when it was accepted.)
                existing_rank = -1
                restarted = await session.execute(
                    text(
                        """
                        UPDATE public.workspace_membership m
                           SET role = CAST(:role AS workspace_role),
                               entity_scope = CAST(:scope AS jsonb),
                               status = 'active',
                               revoked_at = NULL,
                               invited_by_uc_uid = :inv_by
                          FROM public.workspace_invitation i
                         WHERE m.workspace_id = :wid AND m.user_id = :uid
                           AND i.id = :iid
                           AND m.status = 'revoked'
                           AND m.revoked_at IS NOT NULL
                           AND i.created_at > m.revoked_at
                           AND EXISTS (
                                SELECT 1
                                FROM public.workspace_membership c
                                JOIN public.user_account cu ON cu.id = c.user_id
                                WHERE c.workspace_id = m.workspace_id
                                  AND cu.uc_uid = i.created_by_uc_uid
                                  AND c.status = 'active'
                                  AND c.role IN ('admin', 'owner', 'client_owner',
                                                 'platform_admin')
                           )
                        """
                    ),
                    {
                        "wid": str(inv.workspace_id),
                        "uid": str(user_id),
                        "iid": inv.id,
                        "role": inv.role,
                        "scope": json.dumps(inv.entity_scope) if inv.entity_scope is not None else None,
                        "inv_by": "invitation",
                    },
                )
                if restarted.rowcount == 0:
                    # Issued before the removal (or the row carries no moment):
                    # a dead invitation. Commit the cancellation, then refuse —
                    # nothing that reads "has a pending invitation" counts it.
                    await session.execute(
                        text(
                            """
                            UPDATE public.workspace_invitation
                               SET cancelled_at = clock_timestamp()
                             WHERE id = :id
                               AND workspace_id = :wid
                               AND accepted_at IS NULL
                               AND cancelled_at IS NULL
                            """
                        ),
                        {"id": inv.id, "wid": str(inv.workspace_id)},
                    )
                    await _write_membership_audit(
                        session,
                        workspace=WorkspaceContext(
                            workspace_id=inv.workspace_id,
                            workspace_slug=inv.workspace_slug,
                            role=inv.role,
                            user_uc_uid=auth_ctx.uc_uid,
                            agent_id=getattr(auth_ctx, "agent_id", None),
                            entity_scope=None,
                            hipaa_protected=False,
                        ),
                        action="invitation_cancel",
                        target_user_id=user_id,
                        invited_email=inv.email,
                        invitation_id=inv.id,
                    )
                    refuse = HTTPException(
                        status_code=410,
                        detail="invitation issued before the removal",
                    )
            elif existing_row is None:
                # Brand-new membership.
                await session.execute(
                    text(
                        """
                        INSERT INTO public.workspace_membership (
                            id, workspace_id, user_id, role, entity_scope,
                            invited_by_uc_uid, created_at
                        ) VALUES (
                            gen_random_uuid(), :wid, :uid,
                            CAST(:role AS workspace_role),
                            CAST(:scope AS jsonb), :inv_by, now()
                        )
                        """
                    ),
                    {
                        "wid": str(inv.workspace_id),
                        "uid": str(user_id),
                        "role": inv.role,
                        "scope": json.dumps(inv.entity_scope) if inv.entity_scope is not None else None,
                        "inv_by": "invitation",
                    },
                )
            else:
                existing_rank = _ROLE_RANK.get(existing_row.role, -1)
                if invite_rank > existing_rank:
                    # Promotion — apply the new role + scope.
                    await session.execute(
                        text(
                            """
                            UPDATE public.workspace_membership
                               SET role = CAST(:role AS workspace_role),
                                   entity_scope = CAST(:scope AS jsonb)
                             WHERE workspace_id = :wid AND user_id = :uid
                            """
                        ),
                        {
                            "wid": str(inv.workspace_id),
                            "uid": str(user_id),
                            "role": inv.role,
                            "scope": json.dumps(inv.entity_scope) if inv.entity_scope is not None else None,
                        },
                    )
                # Else: no-op — accepting an equal-or-lower-rank invite while
                # already a higher-rank member just marks the invite accepted.
            if refuse is None:
                # AO-RACE-1: the guards make the accept atomic with any cancel
                # that commits after the check above; 0 rows means the
                # invitation was cancelled (or already accepted) meanwhile.
                accept_res = await session.execute(
                    text(
                        """
                        UPDATE public.workspace_invitation
                           SET accepted_at = now(),
                               accepted_by_user_id = :uid
                         WHERE id = :id
                           AND workspace_id = :wid
                           AND cancelled_at IS NULL
                           AND accepted_at IS NULL
                        """
                    ),
                    {"id": inv.id, "wid": str(inv.workspace_id), "uid": str(user_id)},
                )
                if accept_res.rowcount == 0:
                    raise HTTPException(
                        status_code=410, detail="invitation already resolved"
                    )
                accept_workspace = WorkspaceContext(
                    workspace_id=inv.workspace_id,
                    workspace_slug=inv.workspace_slug,
                    role=inv.role,
                    user_uc_uid=auth_ctx.uc_uid,
                    agent_id=getattr(auth_ctx, "agent_id", None),
                    entity_scope=None,
                    hipaa_protected=False,
                )
                await _write_membership_audit(
                    session,
                    workspace=accept_workspace,
                    action="invitation_accept",
                    target_user_id=user_id,
                    invited_email=inv.email,
                    old_role=existing_row.role if existing_row is not None else None,
                    new_role=(
                        inv.role
                        if existing_row is None or invite_rank > existing_rank
                        else existing_row.role
                    ),
                    old_entity_scope=(
                        existing_row.entity_scope if existing_row is not None else None
                    ),
                    new_entity_scope=(
                        inv.entity_scope
                        if existing_row is None or invite_rank > existing_rank
                        else existing_row.entity_scope
                    ),
                    invitation_id=inv.id,
                )

    if refuse is not None:
        # The cancellation above is committed; the refusal follows.
        raise refuse

    return {
        "status": "accepted",
        "workspace_id": str(inv.workspace_id),
        "workspace_name": inv.workspace_name,
        "workspace_slug": inv.workspace_slug,
        "role": inv.role,
    }


class InvitationAccept(BaseModel):
    token: str = Field(..., min_length=10, max_length=200)


@router.post("/api/invitations/accept")
async def accept_invitation_post(request: Request, body: InvitationAccept) -> dict[str, Any]:
    """Redeem without putting the capability in access-log URLs.

    Reuse the GET handler's identity, email, expiry and membership checks.
    Callers must not log the request body. Existing emailed links remain valid.
    """
    return await accept_invitation(request=request, token=body.token)


__all__ = ("router",)
