"""Pure checks for the branded invoice and the Stripe signature. No database."""
import json
import re
from decimal import Decimal
import hashlib
import hmac
import time

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from app.api.invoices import _public_token_ok
from app.api.invoices import LineItemBody, RecordPaymentBody
from app.api.stripe_webhook import stripe_webhook as checkout_webhook
from app.api import stripe_webhook as stripe_webhook_module
from app.ar.invoice_brand.email_draft import stage_invoice_email
from app.ar.invoice_brand.template import _money, _unit_price, render_invoice_html
from app.connectors.stripe import checkout
from app.connectors.stripe.checkout import create_checkout_session, verify_stripe_signature


def test_invoice_html_uses_the_special_projects_sheet():
    html = render_invoice_html(
        {
            "invoice_number": "MU-2026-0042",
            "currency": "USD",
            "total": "2500.00",
            "subtotal": "2500.00",
            "tax_total": "0.00",
            "balance_due": "2500.00",
            "issue_date": "2026-09-30",
            "customer_name": "River Green",
            "customer_email": "ap@rivergreen.test",
            "billing_address": "1 Demo St\nCharleston, SC",
            "legal_name": "Magic Unicorn Unconventional Technology & Stuff Inc",
            "invoice_address": "39 Paddlecreek Ave\nCharleston, SC 29412",
            "status": "draft",
            "due_date": "2026-09-30",
            "lines": [
                {"description": "Setup and coordination", "quantity": "1", "amount": "2500.00"}
            ],
            "presentation": {
                "headline": "Setup and coordination",
                "due_label": "on receipt",
                "deliverables": ["Written quotes", "One page"],
                "not_included": ["The car"],
                "next_steps": ["You pay this invoice", "We get it in writing"],
                "contact_name": "Studio desk",
                "contact_email": "desk@example.test",
            },
        }
    )
    assert "Magic Unicorn" in html
    assert "Special Projects" in html
    assert "MU-2026-0042" in html
    assert "$2,500.00" in html
    assert "Due <b>on receipt</b>" in html
    assert "Magic Unicorn Unconventional Technology &amp; Stuff Inc" in html
    assert "magicunicorn.dev · Charleston, SC" in html
    assert "Written quotes" in html
    assert "The car" in html
    assert "Studio desk" in html
    assert "PREVIEW for Aaron" not in html
    assert "Magic Unicorn Inc." not in html
    assert "revolutionary" not in html.lower()
    assert "game-changer" not in html.lower()
    assert "data:image/png;base64," in html
    assert "@page{size:letter;margin:0}" in html
    assert "The pay link isn't connected yet." in html


def test_invoice_html_net30_discount_tax_renders_due_discount_and_adding_up_totals():
    """AO-INV-2: a Net-30 invoice with a discount and tax shows the real due
    date, a unit price column, a discount row, and figures that add up
    exactly: total = subtotal - discount + tax."""
    html = render_invoice_html(
        {
            "invoice_number": "INV-2026-0007",
            "currency": "USD",
            "issue_date": "2026-10-01",
            "due_date": "2026-10-31",
            "status": "sent",
            "customer_name": "Hollow Pine LLC",
            "subtotal": "1200.00",
            "discount_total": "200.00",
            "tax_total": "96.00",
            "total": "1096.00",
            "balance_due": "1096.00",
            "lines": [
                {
                    "description": "Development sprint",
                    "quantity": "2",
                    "unit_price": "600.00",
                    "amount": "1200.00",
                    "tax_amount": "96.00",
                }
            ],
        }
    )
    # The real due date, not "on receipt" (due_date != issue_date).
    assert "Due <b>2026-10-31</b>" in html
    assert "on receipt" not in html
    # The unit price column: header + the line's price.
    assert "<div class=\"r\">Unit</div>" in html
    assert "$600.00" in html
    # The discount row and the figures that add up exactly.
    assert "<td>Discount</td>" in html
    assert "-$200.00" in html
    assert "$1,200.00" in html
    assert "$96.00" in html
    assert "$1,096.00" in html
    assert Decimal("1200.00") - Decimal("200.00") + Decimal("96.00") == Decimal(
        "1096.00"
    )


def test_invoice_html_no_discount_has_no_discount_row():
    """AO-INV-2: an invoice without a discount renders no discount row."""
    html = render_invoice_html(
        {
            "invoice_number": "INV-2026-0008",
            "currency": "USD",
            "issue_date": "2026-10-01",
            "due_date": "2026-10-31",
            "status": "sent",
            "customer_name": "Hollow Pine LLC",
            "subtotal": "500.00",
            "discount_total": "0.00",
            "tax_total": "0.00",
            "total": "500.00",
            "balance_due": "500.00",
            "lines": [
                {
                    "description": "Retainer",
                    "quantity": "1",
                    "unit_price": "500.00",
                    "amount": "500.00",
                }
            ],
        }
    )
    assert "Discount" not in html
    assert "$500.00" in html


def test_invoice_html_due_on_receipt_only_when_due_date_equals_issue_date():
    """AO-INV-2: 'Due on receipt' appears only when due_date == issue_date."""
    same_day = render_invoice_html(
        {
            "invoice_number": "INV-2026-0009",
            "currency": "USD",
            "issue_date": "2026-10-01",
            "due_date": "2026-10-01",
            "status": "sent",
            "customer_name": "Hollow Pine LLC",
            "total": "100.00",
            "balance_due": "100.00",
            "lines": [{"description": "Work", "quantity": 1, "amount": "100.00"}],
        }
    )
    assert "Due <b>on receipt</b>" in same_day
    assert "Due <b>2026-10-01</b>" not in same_day


def test_money_rounds_half_up_like_the_invoice_service():
    """R2-1: the document must round money exactly like the invoice service
    (ROUND_HALF_UP), not Decimal's default ROUND_HALF_EVEN. A unit price of
    1.005 is $1.01 on the customer's document because the backend says 1.01."""
    assert _money("1.005") == "$1.01"
    assert _money("2.675") == "$2.68"
    assert _money("2.345") == "$2.35"
    # A negative amount keeps its sign and rounds the magnitude half-up.
    assert _money("-1.005") == "-$1.01"
    assert _money("-2.675") == "-$2.68"


def test_invoice_html_printed_lines_add_up_to_the_printed_total():
    """R2-1: a full invoice whose half-cent unit prices round half-up on the
    document, and whose printed line amounts, discount and tax add up to the
    printed total exactly."""
    html = render_invoice_html(
        {
            "invoice_number": "INV-2026-0011",
            "currency": "USD",
            "issue_date": "2026-10-01",
            "due_date": "2026-10-31",
            "status": "sent",
            "customer_name": "Hollow Pine LLC",
            "subtotal": "3.69",
            "discount_total": "0.505",
            "tax_total": "0.125",
            "total": "3.31",
            "balance_due": "3.31",
            "lines": [
                {
                    "description": "Half-cent A",
                    "quantity": "1",
                    "unit_price": "1.005",
                    "amount": "1.01",
                },
                {
                    "description": "Half-cent B",
                    "quantity": "1",
                    "unit_price": "2.675",
                    "amount": "2.68",
                },
            ],
        }
    )
    # Unit prices print with sub-cent precision (AO-INV-10c): 1.005 prints as
    # $1.005, not as the rounded $1.00. The line amounts round half-up.
    assert "$1.005" in html
    assert "$2.675" in html
    assert "$1.01" in html
    assert "$2.68" in html
    # The rounded forms are not present as standalone values (the sub-cent
    # prices 1.005 / 2.675 contain "1.00" / "2.67" as substrings, so check
    # the full cell contents).
    assert '> $1.00<' not in html
    assert '> $2.67<' not in html
    # The discount and tax round half-up too.
    assert "-$0.51" in html
    assert "$0.13" in html
    assert "$3.69" in html
    assert "$3.31" in html
    # The printed figures add up exactly: subtotal - discount + tax == total.
    assert Decimal("3.69") - Decimal("0.51") + Decimal("0.13") == Decimal("3.31")
    # And the printed line amounts sum to the printed subtotal.
    assert Decimal("1.01") + Decimal("2.68") == Decimal("3.69")


def test_unit_price_keeps_sub_cent_precision_without_trailing_zeros():
    """AO-INV-10c: a unit price with sub-cent precision prints WITH it (up to
    4 decimals), and a plain amount keeps its cents: no trailing zeros beyond
    2, and 0.3333 must not print as 0.33 (then 3 x 0.33 != 0.9999)."""
    assert _unit_price("0.3333") == "$0.3333"
    assert _unit_price("1.5") == "$1.50"
    assert _unit_price("1.0000") == "$1.00"
    assert _unit_price("600.00") == "$600.00"
    assert _unit_price("1234.5678") == "$1,234.5678"
    assert _unit_price("-2.5") == "-$2.50"
    # Non-numbers print as-is, like _money.
    assert _unit_price(None) == "$0.00"
    assert _unit_price("n/a") == "n/a"


def test_invoice_html_unit_price_prints_3_x_03333_without_rounding():
    """AO-INV-10c: qty 3 at 0.3333 prints the unit price unrounded (3 x 0.3333
    = 0.9999), so the line total and invoice totals stay consistent with the
    printed unit price instead of silently diverging from it."""
    html = render_invoice_html(
        {
            "invoice_number": "INV-2026-0044",
            "currency": "USD",
            "issue_date": "2026-10-01",
            "due_date": "2026-10-31",
            "status": "sent",
            "customer_name": "Hollow Pine LLC",
            "subtotal": "1.00",
            "discount_total": "0.00",
            "tax_total": "0.00",
            "total": "1.00",
            "balance_due": "1.00",
            "lines": [
                {
                    "description": "Consulting",
                    "quantity": "3",
                    "unit_price": "0.3333",
                    "amount": "1.00",
                }
            ],
        }
    )
    # The unit price keeps its 4 decimals; it is never printed rounded to
    # $0.33 (then 3 x $0.33 = $0.99 would not match the printed line total).
    assert "$0.3333" in html
    # The rounded form $0.33 must not appear as a standalone value. The
    # sub-cent price $0.3333 contains "$0.33" as a substring, so use a regex.
    assert not re.search(r"\$0\.33(?!\d)", html)
    # The line total and invoice totals are exactly as stored.
    assert "$1.00" in html
    # qty x unit is consistent with the stored line total.
    assert Decimal("3") * Decimal("0.3333") == Decimal("0.9999")
    assert Decimal("0.9999").quantize(Decimal("0.01")) == Decimal("1.00")
    # The document's own money still rounds half-up (regression, R2-1).
    assert _money("1.005") == "$1.01"


def test_invoice_html_hides_the_contact_column_without_a_name():
    html = render_invoice_html(
        {
            "invoice_number": "MU-1",
            "total": "10.00",
            "balance_due": "10.00",
            "customer_name": "River Green",
            "lines": [{"description": "Work", "quantity": 1, "amount": "10.00"}],
        }
    )
    assert "Your contact" not in html


def test_logo_url_data_uri_is_used_as_stored(caplog):
    """A data: logo_url is used as-is, no warning, no fallback."""
    import logging

    from app.ar.invoice_brand.template import render_invoice_html

    uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
    with caplog.at_level(logging.WARNING, logger="app.ar.invoice_brand.template"):
        html = render_invoice_html(
            {
                "invoice_number": "MU-2",
                "total": "10.00",
                "balance_due": "10.00",
                "customer_name": "River Green",
                "logo_url": uri,
                "lines": [{"description": "Work", "quantity": 1, "amount": "10.00"}],
            }
        )
    assert uri in html, "the data: logo was not used as stored"
    assert not any("logo_url" in rec.message for rec in caplog.records), (
        "a data: logo_url must not trigger a drop warning"
    )


def test_logo_url_http_is_dropped_with_a_warning(caplog):
    """An http(s) logo_url is dropped (the safe renderer refuses it) and the
    drop is logged so the operator knows.  The invoice falls back to the
    default logo.
    """
    import logging

    from app.ar.invoice_brand.template import render_invoice_html

    with caplog.at_level(logging.WARNING, logger="app.ar.invoice_brand.template"):
        html = render_invoice_html(
            {
                "invoice_number": "MU-3",
                "total": "10.00",
                "balance_due": "10.00",
                "customer_name": "River Green",
                "logo_url": "https://example.com/logo.png",
                "lines": [{"description": "Work", "quantity": 1, "amount": "10.00"}],
            }
        )
    assert any("logo_url" in rec.message for rec in caplog.records), (
        "the dropped logo_url was not logged"
    )
    assert "https://example.com/logo.png" not in html, (
        "the http logo_url was passed into the renderer input"
    )
    assert "data:image/png;base64," in html, "the default logo fallback was not used"


def test_logo_url_file_is_dropped_with_a_warning(caplog):
    """A file: logo_url is dropped and logged, like an http: one."""
    import logging

    from app.ar.invoice_brand.template import render_invoice_html

    with caplog.at_level(logging.WARNING, logger="app.ar.invoice_brand.template"):
        html = render_invoice_html(
            {
                "invoice_number": "MU-4",
                "total": "10.00",
                "balance_due": "10.00",
                "customer_name": "River Green",
                "logo_url": "file:///etc/hostname",
                "lines": [{"description": "Work", "quantity": 1, "amount": "10.00"}],
            }
        )
    assert any("logo_url" in rec.message for rec in caplog.records), (
        "the dropped logo_url was not logged"
    )
    assert "file:///etc/hostname" not in html


def test_stripe_signature_accepts_a_known_secret_and_rejects_the_rest():
    secret = "whsec_unit_test_only"
    payload = b'{"id":"evt_1","type":"checkout.session.completed"}'
    stamp = 1_700_000_000
    signed = f"{stamp}.".encode() + payload
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    header = f"t={stamp},v1={digest}"
    assert verify_stripe_signature(payload, header, secret, now=stamp + 10) is True
    assert verify_stripe_signature(payload, header, "other", now=stamp + 10) is False
    assert verify_stripe_signature(payload, header, secret, now=stamp + 600) is False
    assert verify_stripe_signature(payload, "", secret, now=time.time()) is False
    assert verify_stripe_signature(payload, header, "", now=stamp) is False


def test_public_invoice_tokens_require_urlsafe_128_bit_length():
    assert not _public_token_ok("a" * 21)
    assert _public_token_ok("a" * 22)
    assert not _public_token_ok("é" * 22)
    assert not _public_token_ok("a" * 22 + "/")


def test_invoice_money_models_materialize_decimal_values():
    line = LineItemBody(description="Work", quantity="1", unit_price="10.005", amount="10.01")
    payment = RecordPaymentBody(amount="10.01")
    assert isinstance(line.unit_price, Decimal)
    assert isinstance(line.amount, Decimal)
    assert line.tax_amount == Decimal("0")
    explicit_zero = LineItemBody(description="Work", tax_amount="0.00")
    assert str(explicit_zero.tax_amount) == "0.00"
    assert isinstance(payment.amount, Decimal)


def test_invoice_line_tax_amount_rejects_negative_values():
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        LineItemBody(description="Work", tax_amount="-0.01")


@pytest.mark.asyncio
async def test_invoice_email_is_always_staged_even_if_send_mode_is_requested(monkeypatch):
    captured: dict[str, object] = {}

    class _Response:
        status_code = 200

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *, json, headers):
            captured.update({"url": url, "json": json, "headers": headers})
            return _Response()

    monkeypatch.setenv("EMAIL_OPS_BASE_URL", "https://email-ops.test")
    monkeypatch.setenv("EMAIL_OPS_TOKEN", "unit-token")
    monkeypatch.setenv("EMAIL_OPS_WORKSPACE_ID", "workspace-1")
    monkeypatch.setenv("INVOICE_EMAIL_MODE", "send")
    monkeypatch.setattr("app.ar.invoice_brand.email_draft.httpx.AsyncClient", _Client)

    result = await stage_invoice_email(
        {
            "id": "invoice-1",
            "invoice_number": "INV-2026-0001",
            "customer_email": "ap@example.test",
            "total": Decimal("10.00"),
            "currency": "USD",
        }
    )
    assert result == "draft"
    assert captured["json"]["params"]["arguments"]["mode"] == "draft"


def _email_env(monkeypatch) -> None:
    monkeypatch.setenv("EMAIL_OPS_BASE_URL", "https://email-ops.test")
    monkeypatch.setenv("EMAIL_OPS_TOKEN", "unit-token")
    monkeypatch.setenv("EMAIL_OPS_WORKSPACE_ID", "workspace-1")


def _email_view() -> dict[str, object]:
    return {
        "id": "invoice-1",
        "invoice_number": "INV-2026-0001",
        "customer_email": "ap@example.test",
        "total": Decimal("10.00"),
        "currency": "USD",
    }


@pytest.mark.asyncio
async def test_stage_invoice_email_refused_by_email_ops_is_error(monkeypatch):
    """AO-INV-10b: a staging attempt Email-Ops REFUSES (HTTP >= 400) is
    reported as 'error', not folded into 'skipped': the send answer really
    says failed, and the issue route's copy says failed."""

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *, json, headers):
            class _Response:
                status_code = 422

            return _Response()

    _email_env(monkeypatch)
    monkeypatch.setattr("app.ar.invoice_brand.email_draft.httpx.AsyncClient", _Client)
    result = await stage_invoice_email(_email_view())
    assert result == "error"


@pytest.mark.asyncio
async def test_stage_invoice_email_transport_failure_is_error(monkeypatch):
    """AO-INV-10b: a staging attempt that never reaches Email-Ops (a
    transport error) is reported as 'error', not 'skipped': an attempt was
    made and it failed, which is not 'no draft was made'."""

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *, json, headers):
            raise httpx.ConnectError("connection refused")

    _email_env(monkeypatch)
    monkeypatch.setattr("app.ar.invoice_brand.email_draft.httpx.AsyncClient", _Client)
    result = await stage_invoice_email(_email_view())
    assert result == "error"


@pytest.mark.asyncio
async def test_stage_invoice_email_skipped_only_without_an_attempt(monkeypatch):
    """AO-INV-10b regression: 'skipped' is reserved for the no-attempt cases
    (Email-Ops not configured, no customer email). Each skips BEFORE any
    call, so no client is even constructed."""

    class _Client:
        def __init__(self, *args, **kwargs):
            raise AssertionError("no attempt may be made for a skip")

        async def __aenter__(self):
            raise AssertionError("no attempt may be made for a skip")

        async def post(self, url, *, json, headers):
            raise AssertionError("no attempt may be made for a skip")

    monkeypatch.setattr("app.ar.invoice_brand.email_draft.httpx.AsyncClient", _Client)
    # No Email-Ops configured at all: skip, no attempt.
    monkeypatch.delenv("EMAIL_OPS_BASE_URL", raising=False)
    monkeypatch.delenv("EMAIL_OPS_TOKEN", raising=False)
    monkeypatch.setenv("EMAIL_OPS_WORKSPACE_ID", "workspace-1")
    assert await stage_invoice_email(_email_view()) == "skipped"
    # Configured but the customer has no email: skip, no attempt.
    _email_env(monkeypatch)
    no_email = _email_view()
    no_email["customer_email"] = None
    assert await stage_invoice_email(no_email) == "skipped"


@pytest.mark.asyncio
async def test_checkout_uses_invoice_idempotency_key(monkeypatch):
    captured: dict[str, object] = {}

    class _Response:
        status_code = 200

        def json(self):
            return {"url": "https://checkout.stripe.test/cs_test"}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *, data, headers):
            captured.update({"url": url, "data": data, "headers": headers})
            return _Response()

    monkeypatch.setenv("STRIPE_CHECKOUT_SECRET_KEY", "sk_test_unit")
    monkeypatch.setattr(checkout.httpx, "AsyncClient", _Client, raising=False)
    url = await create_checkout_session(
        amount=Decimal("12.34"),
        currency="USD",
        invoice_id="invoice-1",
        workspace_id="workspace-1",
        invoice_number="INV-2026-0001",
        success_url="https://app.test/pay/abc",
        cancel_url="https://app.test/pay/abc",
    )
    assert url == "https://checkout.stripe.test/cs_test"
    assert captured["headers"]["Idempotency-Key"] == "invoice-checkout-invoice-1"


def _request_with_body(payload: bytes, headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/stripe/webhook",
        "headers": headers or [],
        "query_string": b"",
        "server": ("test", 80),
        "client": ("test", 1),
        "scheme": "http",
    }
    return Request(scope, receive)


@pytest.mark.asyncio
async def test_checkout_webhook_requires_the_env_signature_secret(monkeypatch):
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    with pytest.raises(HTTPException) as exc:
        await checkout_webhook(_request_with_body(b"{}"))
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_checkout_webhook_does_not_post_without_event_id(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_unit")
    monkeypatch.setattr(stripe_webhook_module, "verify_stripe_signature", lambda *args, **kwargs: True)

    async def unexpected_payment(*args, **kwargs):
        raise AssertionError("a webhook without an event id must not post")

    monkeypatch.setattr(stripe_webhook_module, "record_payment", unexpected_payment)
    payload = json.dumps(
        {
            "type": "checkout.session.completed",
            "data": {"object": {"amount_total": 100, "metadata": {"invoice_id": "i", "workspace_id": "w"}}},
        }
    ).encode()
    result = await checkout_webhook(_request_with_body(payload))
    assert result == {"received": True, "applied": False}
