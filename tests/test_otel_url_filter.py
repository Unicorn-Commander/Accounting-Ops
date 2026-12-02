"""AO-LOGLEAK-1c: OTel export drops query strings."""
from types import SimpleNamespace

from app.otel import _RedactingSpanExporter, _scrub_span_url, _strip_query


def test_strip_query():
    assert _strip_query("/a/b?token=x&y=1") == "/a/b"
    assert _strip_query("/a/b") == "/a/b"


def test_span_url_attributes_lose_query():
    span = SimpleNamespace(_attributes={
        "http.target": "/api/invitations/accept?token=abc1234567",
        "http.url": "http://example.com/cb?code=abc&state=xyz",
        "url.query": "token=abc1234567",
        "http.method": "GET",
    })
    _scrub_span_url(span)
    assert span._attributes["http.target"] == "/api/invitations/accept"
    assert span._attributes["http.url"] == "http://example.com/cb"
    assert "url.query" not in span._attributes
    assert span._attributes["http.method"] == "GET"


def test_exporter_applies_url_scrub():
    seen = []
    exp = _RedactingSpanExporter(SimpleNamespace(export=lambda spans: seen.extend(spans)))
    span = SimpleNamespace(_attributes={"http.target": "/x?token=abc"}, status=None, events=[])
    exp.export([span])
    assert seen[0]._attributes["http.target"] == "/x"
