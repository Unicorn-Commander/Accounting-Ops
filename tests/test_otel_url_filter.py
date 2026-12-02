"""AO-LOGLEAK-1c: OTel drops query strings."""
import re
from pathlib import Path


def test_otel_url_filter_drops_query():
    from app.otel import _strip_query

    assert _strip_query("/a/b?token=x&y=1") == "/a/b"
    assert _strip_query("/a/b") == "/a/b"
    src = (Path(__file__).resolve().parent.parent / "app" / "otel.py").read_text()
    assert re.search(r"instrument_app\([^)]*url_filter=_strip_query", src, re.S)
