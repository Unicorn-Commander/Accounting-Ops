"""AR / Invoicing HTTP routes (workspace + entity scoped) + invoice PDF.

  GET  /api/workspaces/{wid}/invoices                      — list (filters + aging)
  POST /api/workspaces/{wid}/invoices                      — create (idempotent)
  GET  /api/workspaces/{wid}/invoices/{invoice_id}         — detail
  POST /api/workspaces/{wid}/invoices/{invoice_id}/void    — void (reversing entries)
  POST /api/workspaces/{wid}/invoices/{invoice_id}/payments — record a payment
  GET  /api/workspaces/{wid}/invoices/{invoice_id}/pdf     — server-rendered PDF

These routes delegate ALL ledger work to ``app.ar`` (which posts through the
existing journal primitives / hash chain — never the ledger directly). Auth +
entity scope mirror app/api/journal.py: resolve_workspace + require_role +
assert_entity_in_scope. The cross-app (PO-originated) create path is gated by
``app.ar.entitlement`` using the caller's subscription claim.
"""
from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.ar import (
    create_invoice_from_draft,
    get_invoice,
    issue_invoice_draft,
    record_payment,
    void_invoice,
)
from app.ar.invoice_brand.email_draft import stage_invoice_email
from app.ar.invoice_brand.template import (
    PdfRenderUnavailableError,
    render_invoice_html,
    render_invoice_pdf,
)
from app.connectors.stripe.checkout import (
    PAY_LINK_UNAVAILABLE,
    CheckoutUnavailableError,
    checkout_return_url,
    create_checkout_session,
)
from app.security_headers import INVOICE_HTML_CSP
# NOTE (Community Edition carve-out): app.ar.entitlement is the enterprise
# cross-app entitlement gate (no-op for standalone). Deferred into the create
# path behind an edition check so community boot never hard-imports it.
from app.config import get_settings
from app.ar.invoicing import (
    InvoiceError,
    hash_pay_token,
    live_public_token,
    normalize_invoice_line_items,
    regenerate_pay_link,
)
from app.authz import assert_entity_in_scope
from app.core.business_time import business_today
from app.db import SessionLocal
from app.tenancy import WorkspaceContext, require_role, resolve_workspace
from app.tools._audit import write_decision_audit
from app.workspace_session import workspace_session

router = APIRouter(tags=["invoices"])


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class CustomerBody(BaseModel):
    name: str
    contact_id: str | None = None
    email: str | None = None
    billing_address: str | None = None


class LineItemBody(BaseModel):
    description: str
    quantity: Decimal = Decimal("1")
    unit_price: Decimal = Decimal("0")
    amount: Decimal | None = None
    tax_code: str | None = None
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0)
    revenue_account_id: UUID | None = None
    source_ref: str | None = None


class CreateInvoiceBody(BaseModel):
    entity_id: UUID
    external_source: str = Field(default="manual", max_length=64)
    external_ref: str | None = Field(default=None, max_length=256)
    customer: CustomerBody
    line_items: list[LineItemBody] = Field(..., min_length=1)
    currency: str = "USD"
    issue_date: date | None = None
    due_date: date | None = None
    net_terms: int | None = None
    discount: Decimal | None = None
    notes: str | None = None
    po_number: str | None = Field(default=None, max_length=128)
    auto_send: bool = False
    post_journal: bool = True
    customer_ops_customer_id: str | None = Field(default=None, max_length=128)
    presentation: dict[str, Any] | None = None


class IssueInvoiceBody(BaseModel):
    send_email: bool = False


class RecordPaymentBody(BaseModel):
    amount: Decimal
    method: str = Field(default="manual", max_length=32)
    received_date: date | None = None
    external_ref: str | None = Field(default=None, max_length=256)
    memo: str | None = None


class VoidInvoiceBody(BaseModel):
    reason: str = Field(..., min_length=1)


def _invoice_error(exc: InvoiceError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _attach_pdf_url(view: dict[str, Any], workspace_id: UUID) -> dict[str, Any]:
    out = dict(view)
    inv_id = out.get("id")
    out.setdefault("hosted_pay_url", None)
    out["pdf_url"] = (
        f"/api/workspaces/{workspace_id}/invoices/{inv_id}/pdf" if inv_id else None
    )
    token = out.get("public_token")
    if token:
        base = get_settings().public_base_url.rstrip("/")
        out["public_url"] = f"{base}/pay/{token}"
    return out


async def _with_live_public_url(
    session: Any, view: dict[str, Any], workspace_id: UUID
) -> dict[str, Any]:
    """AO-INV-10: a detail read carries the live public link when one exists.

    A GET only reads (it never mints a token); the link is shown only for the
    same window in which the customer's /pay page answers, i.e. a non-draft,
    non-paid, non-void invoice with an unrevoked, unexpired pay token. The
    value is computed from the row's hash, which is what a read of the token
    table already returns under its workspace SELECT policy.
    """
    if view.get("status") in ("draft", "paid", "void"):
        out = dict(view)
        out.setdefault("public_url", None)
        return out
    token_hash = await live_public_token(
        session, workspace_id=str(workspace_id), invoice_id=str(view.get("id"))
    )
    out = dict(view)
    if token_hash:
        base = get_settings().public_base_url.rstrip("/")
        out["public_url"] = f"{base}/pay/{token_hash}"
    else:
        out.setdefault("public_url", None)
    return out


def _aging_bucket(
    due: str,
    status_value: str,
    balance: Any,
    *,
    today: date | None = None,
) -> str:
    if status_value in ("paid", "void") or Decimal(str(balance)) <= 0:
        return "paid"
    try:
        due_d = date.fromisoformat(due)
    except (ValueError, TypeError):
        return "current"
    current_day = today if today is not None else business_today()
    days = (current_day - due_d).days
    if days <= 0:
        return "current"
    if days <= 30:
        return "1-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@router.get("/api/workspaces/{workspace_id}/invoices")
async def list_invoices(
    workspace_id: UUID,
    entity_id: UUID | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    customer_id: UUID | None = None,
    customer_ops_customer_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict:
    """List invoices with optional filters + a derived aging bucket per row.

    Filters: entity_id, status, customer_id. Aging is computed off due_date for
    rows that still carry a balance (current | 1-30 | 31-60 | 61-90 | 90+).
    Role floor: viewer.
    """
    require_role(workspace, "viewer")
    scope_restriction = assert_entity_in_scope(workspace, entity_id)

    where = ["1=1"]
    params: dict[str, Any] = {
        "limit": min(max(int(limit), 1), 500),
        "offset": max(int(offset), 0),
    }
    if entity_id:
        where.append("i.entity_id = :eid")
        params["eid"] = str(entity_id)
    if scope_restriction is not None:
        where.append("i.entity_id = ANY(:entity_scope)")
        params["entity_scope"] = [str(e) for e in scope_restriction]
    if status_filter:
        where.append("i.status = :status")
        params["status"] = status_filter
    if customer_id:
        where.append("i.counterparty_id = :cpid")
        params["cpid"] = str(customer_id)
    if customer_ops_customer_id:
        where.append("i.customer_ops_customer_id = :cocid")
        params["cocid"] = customer_ops_customer_id
    where_sql = " AND ".join(where)

    async with workspace_session(SessionLocal, workspace.workspace_id) as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT i.id::text, i.entity_id::text,
                           e.display_name AS entity_display_name,
                           i.counterparty_id::text,
                           c.display_name AS customer_name,
                           i.invoice_number, i.status, i.currency,
                           i.issue_date::text, i.due_date::text,
                           i.subtotal, i.tax_total, i.total, i.balance_due,
                           i.po_number, i.external_source, i.external_ref,
                           i.created_at
                    FROM invoice i
                    LEFT JOIN counterparty c ON c.id = i.counterparty_id
                    LEFT JOIN entity e ON e.id = i.entity_id
                    WHERE {where_sql}
                    ORDER BY i.issue_date DESC, i.created_at DESC, i.id DESC
                    LIMIT :limit OFFSET :offset
                    """
                ),
                params,
            )
        ).mappings().all()
        total = (
            await session.execute(
                text(f"SELECT count(*) FROM invoice i WHERE {where_sql}"),
                {k: v for k, v in params.items() if k not in ("limit", "offset")},
            )
        ).scalar_one()

    today = business_today()

    def _b(v: Any) -> Any:
        if v is None or isinstance(v, (int, float, bool, str, dict, list)):
            return v
        return str(v)

    out_rows = []
    for r in rows:
        d = {k: _b(v) for k, v in dict(r).items()}
        d["aging"] = _aging_bucket(d["due_date"], d["status"], d["balance_due"], today=today)
        out_rows.append(d)

    return {"invoices": out_rows, "total": int(total)}


# ---------------------------------------------------------------------------
# Create (idempotent + entitlement-gated for the cross-app path)
# ---------------------------------------------------------------------------


@router.post("/api/workspaces/{workspace_id}/invoices", status_code=status.HTTP_201_CREATED)
async def create_invoice(
    workspace_id: UUID,
    body: CreateInvoiceBody,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict:
    """Create + post an AR invoice. Idempotent on (external_source, external_ref).

    Standalone invoicing is not gated. The Project-Ops cross-app origin requires
    a subscription with BOTH Project-Ops + Accounting-Ops (token claim).
    Role floor: accountant.
    """
    require_role(workspace, "accountant")
    assert_entity_in_scope(workspace, body.entity_id)

    # Entitlement gate (no-op for standalone). The user's verified token claims
    # are not on WorkspaceContext; read them from the MCP/HTTP auth contextvar
    # (bind_http_caller sets it for tools routes, but the journal-style routes
    # don't — so we read it defensively and fall back to None, which the gate
    # treats as "no entitlement claim present").
    # Enterprise-only cross-app entitlement gate. Community Edition has no
    # cross-app subscription concept (no Brigade federation), so the gate is
    # skipped and its module never imported.
    if not get_settings().is_community:
        from app.ar.entitlement import EntitlementError, assert_entitled_for_invoice
        from app.mcp_auth import current_auth

        auth = current_auth()
        claims = auth.claims if auth is not None else None
        try:
            assert_entitled_for_invoice(
                claims, external_source=body.external_source, workspace_id=workspace_id
            )
        except EntitlementError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from exc

    line_items = normalize_invoice_line_items(
        [li.model_dump(exclude_none=False) for li in body.line_items]
    )
    # Normalize revenue_account_id UUID → str for the service layer.
    for li in line_items:
        if li.get("revenue_account_id") is not None:
            li["revenue_account_id"] = str(li["revenue_account_id"])

    try:
        async with workspace_session(SessionLocal, workspace.workspace_id) as session:
            view = await create_invoice_from_draft(
                session,
                workspace_id=str(workspace.workspace_id),
                entity_id=str(body.entity_id),
                actor_uc_uid=workspace.user_uc_uid,
                external_source=body.external_source,
                external_ref=body.external_ref,
                customer=body.customer.model_dump(exclude_none=False),
                line_items=line_items,
                currency=body.currency,
                issue_date=body.issue_date,
                due_date=body.due_date,
                net_terms=body.net_terms,
                discount=body.discount if body.discount is not None else 0,
                notes=body.notes,
                po_number=body.po_number,
                auto_send=body.auto_send,
                post_journal=body.post_journal,
                customer_ops_customer_id=body.customer_ops_customer_id,
                presentation=body.presentation,
            )
    except InvoiceError as exc:
        raise _invoice_error(exc) from exc

    return _attach_pdf_url(view, workspace_id)


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------


async def _load_invoice_scoped_view(
    workspace: WorkspaceContext, session: Any, invoice_id: UUID
) -> dict[str, Any]:
    """Load an invoice view on an OPEN session + enforce entity scope (404 if
    out-of-scope). The caller owns the session: the detail route reuses it for
    the live pay-token read."""
    try:
        view = await get_invoice(
            session,
            workspace_id=str(workspace.workspace_id),
            invoice_id=str(invoice_id),
        )
    except InvoiceError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    scope = assert_entity_in_scope(workspace, None)
    if scope is not None and UUID(view["entity_id"]) not in scope:
        raise HTTPException(status_code=404, detail="Invoice not found")
    return view


async def _load_invoice_scoped(
    workspace: WorkspaceContext, invoice_id: UUID
) -> dict[str, Any]:
    """Load an invoice view + enforce entity scope (404 if out-of-scope)."""
    async with workspace_session(SessionLocal, workspace.workspace_id) as session:
        return await _load_invoice_scoped_view(workspace, session, invoice_id)


@router.get("/api/workspaces/{workspace_id}/invoices/{invoice_id}")
async def get_invoice_detail(
    workspace_id: UUID,
    invoice_id: UUID,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict:
    """Fetch one invoice (header + lines + payments). Role floor: viewer.

    Carries the live public /pay link (AO-INV-10) when one exists; a read
    never mints a token and never shows the link for draft/paid/void.
    """
    require_role(workspace, "viewer")
    async with workspace_session(SessionLocal, workspace.workspace_id) as session:
        view = await _load_invoice_scoped_view(workspace, session, invoice_id)
        view = await _with_live_public_url(session, view, workspace_id)
    return _attach_pdf_url(view, workspace_id)


@router.post("/api/workspaces/{workspace_id}/invoices/{invoice_id}/pay-link")
async def regenerate_pay_link_route(
    workspace_id: UUID,
    invoice_id: UUID,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict:
    """Regenerate the customer's /pay link. Role floor: admin (owner/admin).

    Reads never show public_url (only a hash of the token is stored). This
    revokes every earlier link of the invoice and returns a new public_url
    once; the link that was sent before stops working. Minting a bearer link
    to customer data is an owner/admin act, not an accountant one.
    """
    require_role(workspace, "admin")
    await _load_invoice_scoped(workspace, invoice_id)
    try:
        async with workspace_session(SessionLocal, workspace.workspace_id) as session:
            view = await regenerate_pay_link(
                session,
                workspace_id=str(workspace.workspace_id),
                invoice_id=str(invoice_id),
            )
            # Same transaction as the rotation: no audit row, no new link.
            # Records who rotated which invoice's link, never the token.
            await write_decision_audit(
                session,
                workspace_id=workspace.workspace_id,
                entity_id=UUID(view["entity_id"]),
                ctx=workspace,
                tool_name="regenerate_pay_link",
                request_payload={"invoice_id": str(invoice_id)},
                response_payload={"earlier_links_revoked": True},
                reasoning="owner/admin regenerated the customer pay link",
                outcome="regenerated",
                metadata={"actor_uc_uid": workspace.user_uc_uid},
            )
    except InvoiceError as exc:
        raise _invoice_error(exc) from exc
    return _attach_pdf_url(view, workspace_id)


# ---------------------------------------------------------------------------
# Void
# ---------------------------------------------------------------------------


@router.post("/api/workspaces/{workspace_id}/invoices/{invoice_id}/void")
async def void_invoice_route(
    workspace_id: UUID,
    invoice_id: UUID,
    body: VoidInvoiceBody,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict:
    """Void an invoice via reversing journal entries. Role floor: accountant."""
    require_role(workspace, "accountant")
    # Scope check first.
    await _load_invoice_scoped(workspace, invoice_id)
    try:
        async with workspace_session(SessionLocal, workspace.workspace_id) as session:
            view = await void_invoice(
                session,
                workspace_id=str(workspace.workspace_id),
                invoice_id=str(invoice_id),
                actor_uc_uid=workspace.user_uc_uid,
                reason=body.reason,
            )
    except InvoiceError as exc:
        raise _invoice_error(exc) from exc
    return _attach_pdf_url(view, workspace_id)


# ---------------------------------------------------------------------------
# Record payment
# ---------------------------------------------------------------------------


@router.post("/api/workspaces/{workspace_id}/invoices/{invoice_id}/payments")
async def record_payment_route(
    workspace_id: UUID,
    invoice_id: UUID,
    body: RecordPaymentBody,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict:
    """Record a payment received against an invoice (DR Cash / CR AR).

    Backs the manual "mark paid" action. Role floor: accountant.
    """
    require_role(workspace, "accountant")
    await _load_invoice_scoped(workspace, invoice_id)
    try:
        async with workspace_session(SessionLocal, workspace.workspace_id) as session:
            view = await record_payment(
                session,
                workspace_id=str(workspace.workspace_id),
                invoice_id=str(invoice_id),
                actor_uc_uid=workspace.user_uc_uid,
                amount=body.amount,
                method=body.method,
                received_date=body.received_date,
                external_ref=body.external_ref,
                memo=body.memo,
            )
    except InvoiceError as exc:
        raise _invoice_error(exc) from exc
    return _attach_pdf_url(view, workspace_id)


# ---------------------------------------------------------------------------
# Issue a draft, preview, and the public pay page
# ---------------------------------------------------------------------------


async def _gate_cross_app(external_source: str | None, workspace_id: UUID) -> None:
    if get_settings().is_community:
        return
    if external_source not in ("project-ops", "customer-ops"):
        return
    from app.ar.entitlement import EntitlementError, assert_entitled_for_invoice
    from app.mcp_auth import current_auth

    auth = current_auth()
    claims = auth.claims if auth is not None else None
    try:
        assert_entitled_for_invoice(
            claims, external_source=external_source, workspace_id=workspace_id
        )
    except EntitlementError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.post("/api/workspaces/{workspace_id}/invoices/{invoice_id}/issue")
async def issue_invoice(
    workspace_id: UUID,
    invoice_id: UUID,
    body: IssueInvoiceBody | None = None,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> dict:
    """Post the journal for a draft, then (when asked) stage the email and the pay link."""
    require_role(workspace, "accountant")
    body = body or IssueInvoiceBody()
    try:
        async with workspace_session(SessionLocal, workspace.workspace_id) as session:
            existing = await get_invoice(
                session,
                workspace_id=str(workspace.workspace_id),
                invoice_id=str(invoice_id),
            )
    except InvoiceError as exc:
        raise _invoice_error(exc) from exc
    assert_entity_in_scope(workspace, existing.get("entity_id"))
    await _gate_cross_app(existing.get("external_source"), workspace_id)
    try:
        async with workspace_session(SessionLocal, workspace.workspace_id) as session:
            view = await issue_invoice_draft(
                session,
                workspace_id=str(workspace.workspace_id),
                invoice_id=str(invoice_id),
                actor_uc_uid=workspace.user_uc_uid,
            )
    except InvoiceError as exc:
        raise _invoice_error(exc) from exc
    view = _attach_pdf_url(view, workspace_id)
    view = await _attach_pay_link(workspace.workspace_id, view)
    # Issuing always stages a draft in Email-Ops when it is configured. The
    # compose_email mode is hard-coded to draft; body.send_email remains an
    # accepted compatibility field but can never send mail from this route.
    view["email_status"] = await stage_invoice_email(view)
    return view


@router.get("/api/workspaces/{workspace_id}/invoices/{invoice_id}/preview")
async def preview_invoice(
    workspace_id: UUID,
    invoice_id: UUID,
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> HTMLResponse:
    """Branded HTML for a draft or a posted invoice. Does not post.

    The response carries INVOICE_HTML_CSP (the brand template needs inline
    styles + Google Fonts + the data: logo); the security-headers middleware
    setdefaults, so this route header wins over the strict API default.
    """
    require_role(workspace, "viewer")
    view = await _load_invoice_scoped(workspace, invoice_id)
    view = _attach_pdf_url(view, workspace_id)
    return HTMLResponse(
        render_invoice_html(view),
        headers={"Content-Security-Policy": INVOICE_HTML_CSP},
    )


def _public_token_ok(token: str) -> bool:
    # token_urlsafe(16) is the minimum 128-bit source; this lane generates 32
    # random bytes, but reject weaker legacy/hand-crafted path values too.
    if not token or len(token) < 22 or len(token) > 128 or not token.isascii():
        return False
    return all(ch.isalnum() or ch in "-_" for ch in token)


async def _invoice_for_token(token: str) -> dict[str, Any] | None:
    """Resolve a public pay token to a live, unpaid invoice view, else None.

    Unknown, expired, revoked, paid and void all return None, so /pay answers
    each of them with the SAME 404 and a caller cannot tell a once-valid link
    from a guess. No customer data is rendered for any of them.
    """
    if not _public_token_ok(token):
        return None
    token_hash = hash_pay_token(token)
    async with SessionLocal() as session:
        async with session.begin():
            await session.execute(text("SET LOCAL search_path = books, public"))
            await session.execute(
                text("SELECT set_config('app.pay_token_hash', :h, true)"),
                {"h": token_hash},
            )
            row = (
                await session.execute(
                    text(
                        """
                        SELECT workspace_id::text AS workspace_id, invoice_id::text AS invoice_id,
                               (revoked_at IS NULL AND expires_at > now()) AS live
                        FROM public.invoice_pay_token
                        WHERE token_hash = :h
                        """
                    ),
                    {"h": token_hash},
                )
            ).mappings().first()
    if row is None:
        return None
    if not row["live"]:
        return None
    try:
        async with workspace_session(SessionLocal, row["workspace_id"]) as session:
            view = await get_invoice(
                session,
                workspace_id=row["workspace_id"],
                invoice_id=row["invoice_id"],
            )
    except InvoiceError:
        return None
    if view.get("status") in ("paid", "void"):
        return None
    return _attach_pdf_url(view, row["workspace_id"])


_RETURN_HTML = (
    "<!doctype html><html><head><meta charset=\"utf-8\"><title>Invoice payment</title>"
    "</head><body><p>Thank you. If your payment went through you will receive a "
    "receipt from the payment processor. You can close this page.</p></body></html>"
)


@router.get("/pay/complete/{invoice_id}", response_class=HTMLResponse)
async def public_checkout_return(invoice_id: UUID) -> HTMLResponse:
    """Static Stripe Checkout return page. Shows no invoice or customer data."""
    return HTMLResponse(_RETURN_HTML, headers={"Cache-Control": "no-store"})


@router.get("/pay/{token}", response_class=HTMLResponse)
async def public_invoice(token: str) -> HTMLResponse:
    view = await _invoice_for_token(token)
    if view is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    # The brand template renders inline <style>, style= attributes, Google
    # Fonts and a data: logo: the strict API CSP would render the page
    # unstyled. This route sets INVOICE_HTML_CSP (the middleware setdefaults,
    # so the route header wins).
    return HTMLResponse(
        render_invoice_html(view),
        headers={"Cache-Control": "no-store", "Content-Security-Policy": INVOICE_HTML_CSP},
    )


@router.get("/pay/{token}/pdf")
async def public_invoice_pdf(token: str) -> Response:
    view = await _invoice_for_token(token)
    if view is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    try:
        pdf_bytes = render_invoice_pdf(render_invoice_html(view))
    except PdfRenderUnavailableError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PDF rendering unavailable",
        ) from None
    filename = f"{view.get('invoice_number', 'invoice')}.pdf".replace(" ", "")
    return Response(content=pdf_bytes, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{filename}"',
        "Cache-Control": "no-store",
    })


async def _attach_pay_link(workspace_id: UUID, view: dict[str, Any]) -> dict[str, Any]:
    """Fill hosted_pay_url once. Leaves it null when Checkout is not configured.

    Runs on every issue, including a re-issue of an already posted invoice whose
    link is still null after an earlier Stripe failure: that is the retry.
    """
    if view.get("hosted_pay_url") or view.get("status") in ("void", "paid"):
        return view
    if not view.get("id"):
        return view
    return_url = checkout_return_url(get_settings().public_base_url, str(view["id"]))
    try:
        amount = Decimal(str(view.get("balance_due") or view.get("total") or "0"))
    except Exception:
        return view
    try:
        url = await create_checkout_session(
            amount=amount,
            currency=str(view.get("currency") or "USD"),
            invoice_id=str(view.get("id")),
            workspace_id=str(workspace_id),
            invoice_number=str(view.get("invoice_number") or "invoice"),
            success_url=return_url,
            cancel_url=return_url,
            customer_email=view.get("customer_email"),
        )
    except CheckoutUnavailableError:
        # Already logged by the connector. The invoice stays posted with a null
        # link; issuing again is idempotent and retries the session create.
        view["pay_link_status"] = "unavailable"
        view["pay_link_warning"] = PAY_LINK_UNAVAILABLE
        return view
    if not url:
        return view
    async with workspace_session(SessionLocal, workspace_id) as session:
        await session.execute(
            text("UPDATE invoice SET hosted_pay_url = :url WHERE id = :id AND hosted_pay_url IS NULL"),
            {"url": url, "id": str(view["id"])},
        )
    view["hosted_pay_url"] = url
    return view


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


@router.get("/api/workspaces/{workspace_id}/invoices/{invoice_id}/pdf")
async def get_invoice_pdf(
    workspace_id: UUID,
    invoice_id: UUID,
    disposition: str = Query("inline"),
    workspace: WorkspaceContext = Depends(resolve_workspace),
) -> Response:
    """Render the branded invoice PDF. Role floor: viewer."""
    require_role(workspace, "viewer")
    view = await _load_invoice_scoped(workspace, invoice_id)

    try:
        pdf_bytes = render_invoice_pdf(render_invoice_html(view))
    except PdfRenderUnavailableError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PDF rendering unavailable",
        ) from None
    cd_mode = "inline" if disposition.lower().strip() == "inline" else "attachment"
    filename = f"{view.get('invoice_number', 'invoice')}.pdf".replace(" ", "")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{cd_mode}; filename="{filename}"',
            "Content-Length": str(len(pdf_bytes)),
            "Cache-Control": "no-store",
        },
    )


def _money(value: Any, currency: str = "USD") -> str:
    try:
        n = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return str(value)
    sym = "$" if currency == "USD" else f"{currency} "
    neg = n < 0
    n = abs(n)
    whole = int(n)
    cents = int((n - whole) * 100)
    return f"{'-' if neg else ''}{sym}{whole:,}.{cents:02d}"


def _render_invoice_pdf(view: dict[str, Any]) -> bytes:
    """Render a clean single-page invoice PDF with reportlab (matches the
    cover_sheet.py approach — vector PDF, lazy import, graceful failure)."""
    try:
        from reportlab.lib.colors import Color, HexColor, black
        from reportlab.pdfgen import canvas
    except ImportError as exc:  # pragma: no cover - dep is in main deps
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="reportlab is required for invoice PDF generation.",
        ) from exc

    LETTER_W, LETTER_H = 612.0, 792.0
    margin_x = 54.0
    cursor_y = LETTER_H - 54.0

    currency = view.get("currency") or "USD"
    status_value = (view.get("status") or "draft").upper()

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(LETTER_W, LETTER_H))

    # Header band.
    brand = HexColor("#6D28D9")
    c.setFillColor(brand)
    c.rect(0, LETTER_H - 8, LETTER_W, 8, fill=1, stroke=0)

    c.setFillColor(black)
    c.setFont("Helvetica-Bold", 26)
    c.drawString(margin_x, cursor_y, "INVOICE")
    c.setFont("Helvetica", 11)
    c.drawRightString(LETTER_W - margin_x, cursor_y + 4, view.get("invoice_number", ""))
    c.setFont("Helvetica-Oblique", 9)
    status_color = HexColor("#16a34a") if status_value == "PAID" else (
        HexColor("#9ca3af") if status_value == "VOID" else HexColor("#d97706")
    )
    c.setFillColor(status_color)
    c.drawRightString(LETTER_W - margin_x, cursor_y - 10, status_value)
    c.setFillColor(black)
    cursor_y -= 40

    # From (entity) / To (customer).
    entity_name = view.get("entity_display_name") or "—"
    customer_name = view.get("customer_name") or "—"
    c.setFont("Helvetica-Bold", 10)
    c.drawString(margin_x, cursor_y, "FROM")
    c.drawString(margin_x + 280, cursor_y, "BILL TO")
    c.setFont("Helvetica", 10)
    c.drawString(margin_x, cursor_y - 15, entity_name[:42])
    c.drawString(margin_x + 280, cursor_y - 15, customer_name[:42])
    cursor_y -= 44

    # Dates.
    c.setFont("Helvetica", 9)
    c.setFillColor(Color(0.35, 0.35, 0.35))
    c.drawString(margin_x, cursor_y, f"Issue date: {view.get('issue_date', '')}")
    c.drawString(margin_x + 200, cursor_y, f"Due date: {view.get('due_date', '')}")
    if view.get("po_number"):
        c.drawString(margin_x + 400, cursor_y, f"PO: {view['po_number']}")
    c.setFillColor(black)
    cursor_y -= 26

    # Line-item table header.
    c.setFillColor(HexColor("#1e293b"))
    c.rect(margin_x, cursor_y - 4, LETTER_W - 2 * margin_x, 20, fill=1, stroke=0)
    c.setFillColor(Color(1, 1, 1))
    c.setFont("Helvetica-Bold", 9)
    c.drawString(margin_x + 6, cursor_y + 2, "Description")
    c.drawRightString(margin_x + 330, cursor_y + 2, "Qty")
    c.drawRightString(margin_x + 410, cursor_y + 2, "Unit")
    c.drawRightString(LETTER_W - margin_x - 6, cursor_y + 2, "Amount")
    c.setFillColor(black)
    cursor_y -= 22

    c.setFont("Helvetica", 9)
    for li in view.get("lines", []):
        if cursor_y < 160:  # simple overflow guard (MVP: one page)
            c.drawString(margin_x + 6, cursor_y, "… (additional lines truncated)")
            cursor_y -= 14
            break
        c.drawString(margin_x + 6, cursor_y, str(li.get("description", ""))[:58])
        c.drawRightString(margin_x + 330, cursor_y, str(li.get("quantity", "")))
        c.drawRightString(margin_x + 410, cursor_y, _money(li.get("unit_price", 0), currency))
        c.drawRightString(LETTER_W - margin_x - 6, cursor_y, _money(li.get("amount", 0), currency))
        cursor_y -= 16

    cursor_y -= 6
    c.setStrokeColor(Color(0.8, 0.8, 0.8))
    c.line(margin_x + 300, cursor_y, LETTER_W - margin_x, cursor_y)
    cursor_y -= 18

    # Totals block (right-aligned).
    def _total_line(label: str, value: str, bold: bool = False) -> None:
        nonlocal cursor_y
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10 if bold else 9)
        c.drawRightString(LETTER_W - margin_x - 90, cursor_y, label)
        c.drawRightString(LETTER_W - margin_x - 6, cursor_y, value)
        cursor_y -= 16

    _total_line("Subtotal", _money(view.get("subtotal", 0), currency))
    if Decimal(str(view.get("discount_total", 0) or 0)) > 0:
        _total_line("Discount", "-" + _money(view.get("discount_total", 0), currency))
    if Decimal(str(view.get("tax_total", 0) or 0)) > 0:
        _total_line("Sales tax", _money(view.get("tax_total", 0), currency))
    _total_line("Total", _money(view.get("total", 0), currency), bold=True)
    _total_line("Balance due", _money(view.get("balance_due", 0), currency), bold=True)

    # Payments (if any).
    payments = view.get("payments", [])
    if payments:
        cursor_y -= 8
        c.setFont("Helvetica-Bold", 9)
        c.drawString(margin_x, cursor_y, "Payments")
        cursor_y -= 14
        c.setFont("Helvetica", 8)
        for p in payments[:8]:
            c.drawString(
                margin_x + 6,
                cursor_y,
                f"{p.get('received_date', '')} · {p.get('method', '')} · "
                f"{_money(p.get('amount', 0), currency)}",
            )
            cursor_y -= 12

    # Notes + footer.
    if view.get("notes"):
        cursor_y -= 8
        c.setFont("Helvetica-Oblique", 8)
        c.setFillColor(Color(0.4, 0.4, 0.4))
        c.drawString(margin_x, cursor_y, f"Notes: {str(view['notes'])[:120]}")
        c.setFillColor(black)

    c.setFont("Helvetica-Oblique", 7)
    c.setFillColor(Color(0.55, 0.55, 0.55))
    c.drawString(
        margin_x,
        40,
        f"Generated by Accounting-Ops · {business_today().isoformat()}",
    )
    if status_value == "VOID":
        # Big VOID watermark.
        c.saveState()
        c.setFont("Helvetica-Bold", 90)
        c.setFillColor(Color(0.85, 0.2, 0.2, alpha=0.18))
        c.translate(LETTER_W / 2, LETTER_H / 2)
        c.rotate(30)
        c.drawCentredString(0, 0, "VOID")
        c.restoreState()

    c.save()
    buf.seek(0)
    return buf.read()
