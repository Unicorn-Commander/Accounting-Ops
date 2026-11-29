"""AO-INV-10: the invoice detail route carries the live public /pay link.

Offline (stubbed session, no Postgres): the read answers public_url for a
sent/partial invoice with a live pay token, and null for a draft, a paid, a
void, an expired and a revoked invoice. A GET never mints a token: the fake
session fails any INSERT, so a test that lets the route mint would error.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.api import invoices as invoices_api
from app.tenancy import resolve_workspace


class _StubResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


class _Row(dict):
    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError as e:
            raise AttributeError(k) from e


def _invoice_row(status: str, entity_id: str) -> dict:
    return {
        "id": uuid.uuid4(),
        "entity_id": uuid.UUID(entity_id),
        "customer_name": "Example Customer LLC",
        "customer_email": None,
        "customer_billing_address": None,
        "entity_display_name": "Test Co",
        "entity_slug": "test-co",
        "legal_name": None,
        "brand_slug": None,
        "logo_url": None,
        "color_primary": None,
        "color_accent": None,
        "color_background": None,
        "footer_line": None,
        "from_address": None,
        "reply_to": None,
        "invoice_address": None,
        "invoice_number": "INV-2026-0042",
        "status": status,
        "currency": "USD",
        "issue_date": "2026-10-01",
        "due_date": "2026-10-31",
        "subtotal": Decimal("100.00"),
        "discount_total": Decimal("0"),
        "tax_total": Decimal("0"),
        "total": Decimal("100.00"),
        "balance_due": Decimal("100.00"),
        "notes": None,
        "po_number": None,
        "external_source": "manual",
        "external_ref": None,
        "journal_entry_id": uuid.uuid4() if status != "draft" else None,
        "void_reason": None,
        "hosted_pay_url": None,
        "pdf_key": None,
    }


def _make_session(invoice: dict, *, token_rows: list[dict]) -> SimpleNamespace:
    """Fake workspace session: serves the invoice view read + the token read,
    refuses every write (a GET must never mint a token)."""

    async def execute(query, params=None):
        sql = " ".join(str(query).split())
        if "INSERT INTO" in sql.upper():
            raise AssertionError("the detail GET must never write to the database")
        if "FROM invoice i" in sql:
            row = dict(invoice)
            row["id"] = str(row["id"])
            row["entity_id"] = str(row["entity_id"])
            row["journal_entry_id"] = (
                str(row["journal_entry_id"]) if row["journal_entry_id"] else None
            )
            return _StubResult([_Row(**row)])
        if "FROM invoice_line" in sql:
            return _StubResult([])
        if "FROM invoice_payment" in sql:
            return _StubResult([])
        if "FROM public.invoice_pay_token" in sql:
            return _StubResult([_Row(**r) for r in token_rows])
        return _StubResult([])

    return SimpleNamespace(execute=execute)


@asynccontextmanager
async def _fake_workspace_session(_factory, _wid):
    yield _SESSION


_SESSION = None  # set per test


def _ctx(role: str = "viewer"):
    from app.tenancy import WorkspaceContext

    return WorkspaceContext(
        workspace_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        workspace_slug="detail-test",
        role=role,
        user_uc_uid="detail-tester",
        agent_id=None,
        entity_scope=None,
        hipaa_protected=False,
    )


def _client(ctx: SimpleNamespace) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(invoices_api.router)
    # Bearer auth + membership are out of scope here: the route's own
    # require_role/viewer floor is what this test exercises.
    app.dependency_overrides[resolve_workspace] = lambda: ctx
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ao.example.com"
    )


async def _get_detail(ctx: SimpleNamespace, ws_id: uuid.UUID, inv_id: uuid.UUID) -> dict:
    async with _client(ctx) as client:
        resp = await client.get(f"/api/workspaces/{ws_id}/invoices/{inv_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _live_token() -> str:
    return "tok_live_0123456789abcdef0123456789abcdef"


@pytest.mark.asyncio
async def test_detail_carries_the_live_public_url_for_a_sent_invoice(monkeypatch):
    monkeypatch.setattr(
        invoices_api, "get_settings",
        lambda: SimpleNamespace(public_base_url="https://ao.example.com/"),
    )
    ws_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    inv_id = uuid.uuid4()
    global _SESSION
    _SESSION = _make_session(
        _invoice_row("sent", str(ws_id)),
        token_rows=[{"token_hash": _live_token(), "created_at": "2026-10-01"}],
    )
    monkeypatch.setattr(invoices_api, "workspace_session", _fake_workspace_session)
    body = await _get_detail(_ctx(), ws_id, inv_id)
    assert body["public_url"] == "https://ao.example.com/pay/" + _live_token()
    assert body["status"] == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["draft", "paid", "void"])
async def test_detail_never_carries_the_public_url_for_draft_paid_or_void(
    monkeypatch, status
):
    monkeypatch.setattr(
        invoices_api, "get_settings",
        lambda: SimpleNamespace(public_base_url="https://ao.example.com/"),
    )
    ws_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    inv_id = uuid.uuid4()
    global _SESSION
    _SESSION = _make_session(
        _invoice_row(status, str(ws_id)),
        token_rows=[{"token_hash": _live_token(), "created_at": "2026-10-01"}],
    )
    monkeypatch.setattr(invoices_api, "workspace_session", _fake_workspace_session)
    body = await _get_detail(_ctx(), ws_id, inv_id)
    assert body["public_url"] is None, status
    assert body["status"] == status


def test_live_public_token_filters_revoked_and_expired_rows():
    """The token read returns only rows with revoked_at NULL and a future
    expiry: the SQL predicate is what keeps a dead link out of the detail
    response (offline: the predicate is asserted, not the database)."""
    import asyncio

    from app.ar.invoicing import live_public_token

    seen: dict[str, list] = {}

    class _FilterSession:
        async def execute(self, query, params=None):
            sql = " ".join(str(query).split())
            assert "t.revoked_at IS NULL" in sql, "must not return revoked links"
            assert "t.expires_at > now()" in sql, "must not return expired links"
            assert "t.workspace_id = :wid" in sql, "must stay inside the workspace"
            assert "t.invoice_id = :iid" in sql
            seen["params"] = params
            return _StubResult([_Row(token_hash=_live_token(), created_at="2026-10-01")])

    assert (
        asyncio.run(
            live_public_token(
                _FilterSession(),
                workspace_id="ws-1",
                invoice_id="inv-1",
            )
        )
        == _live_token()
    )
    assert seen["params"] == {"wid": "ws-1", "iid": "inv-1"}
