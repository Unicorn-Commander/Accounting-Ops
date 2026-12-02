"""AO-LOGLEAK-1: log redaction, quiet clients, OTel url_filter."""
import logging
import re
from pathlib import Path

from uvicorn.logging import AccessFormatter

from app.log_redact import (
    RedactionFilter,
    redact,
)


def _access(path):
    rec = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1234", "GET", path, "1.1", 200), None,
    )
    RedactionFilter().filter(rec)
    return AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(rec)


def test_invite_token_masked_in_access_log():
    out = _access("/api/invitations/accept?token=abc1234567")
    assert "abc1234567" not in out and "token=***" in out
    assert "/api/invitations/accept" in out


def test_ebay_code_and_state_masked_in_access_log():
    out = _access("/api/connectors/ebay/oauth/callback?code=abc&state=xyz")
    assert "code=***" in out and "state=***" in out
    assert "state=xyz" not in out


def test_plain_log_masks_with_args_and_no_logging_error(capsys):
    logger = logging.getLogger("test_log_redact.plain")
    logger.propagate = False
    handler = logging.StreamHandler()
    handler.addFilter(RedactionFilter())
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.info("link ?token=%s", "abc123")
    logger.info("plain %s line", "ok")
    err = capsys.readouterr().err
    assert "link ?token=***" in err
    assert "abc123" not in err
    assert "plain ok line" in err
    assert "--- Logging error ---" not in err


def test_other_secrets_masked_and_normal_line_unchanged():
    assert redact("GET https://u:pw@example.com/x") == "GET https://***@example.com/x"
    assert "s3cr3t" not in redact("a?api_key=s3cr3t&X-Amz-Signature=zzz&q=1")
    assert "q=1" in redact("a?api_key=s3cr3t&q=1")
    assert redact("Authorization: Bearer abc.def-1") == "Authorization: Bearer ***"
    assert redact("nothing to see, count=3") == "nothing to see, count=3"


def test_filter_never_raises_on_bad_record():
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "%d", ("notint",), None)
    assert RedactionFilter().filter(rec) is True
