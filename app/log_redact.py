# Copyright (C) 2026 Magic Unicorn Unconventional Technology & Stuff Inc
# and the Accounting-Ops contributors.
# SPDX-License-Identifier: Apache-2.0
"""Log redaction (AO-LOGLEAK-1).

Invite tokens, OAuth codes and signed state travel in query strings, and
uvicorn.access / httpx log the full request line at INFO. One logging.Filter,
attached to HANDLERS (a logger-level filter does not see records propagated
from child loggers), masks them before formatting.
"""
from __future__ import annotations

import logging
import re

_NAMES = (
    r"code|state|token|access_token|id_token|refresh_token|key|api_key|secret|"
    r"password|signature|x-amz-[\w-]+"
)
_PARAM_RE = re.compile(rf"(?i)(?<![\w-])({_NAMES})=([^&\s\"'#]+)")
_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s@]+@")
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=\-]+")

QUIET_LOGGERS = ("httpx", "httpcore", "urllib3", "requests")
_FILTERED_LOGGERS = ("", "uvicorn", "uvicorn.access", "uvicorn.error", "app", "acctops")


def redact(text: str) -> str:
    text = _USERINFO_RE.sub(r"\1***@", text)
    text = _PARAM_RE.sub(r"\1=***", text)
    return _BEARER_RE.sub(r"\1 ***", text)


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.name == "uvicorn.access":
                # AccessFormatter unpacks record.args; redact the string args
                # and leave the msg template alone.
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        redact(a) if isinstance(a, str) else a for a in record.args
                    )
                return True
            clean = redact(record.getMessage())
            if clean != record.getMessage():
                record.msg = clean
                record.args = None
        except Exception:  # never break logging
            pass
        return True


_FILTER = RedactionFilter()


def install_redaction() -> None:
    """Attach the filter to every handler of the relevant loggers (idempotent)."""
    for name in _FILTERED_LOGGERS:
        for handler in logging.getLogger(name).handlers:
            if _FILTER not in handler.filters:
                handler.addFilter(_FILTER)


def quiet_http_clients() -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def setup_log_safety() -> None:
    """Call after logging.basicConfig in workers, and at app startup."""
    install_redaction()
    quiet_http_clients()
