"""AO-LOGLEAK-1b: quiet HTTP client loggers."""
import logging
from pathlib import Path

from app.log_redact import QUIET_LOGGERS, quiet_http_clients


def test_quiet_http_clients():
    for n in QUIET_LOGGERS:
        logging.getLogger(n).setLevel(logging.INFO)
    quiet_http_clients()
    for n in QUIET_LOGGERS:
        assert logging.getLogger(n).level == logging.WARNING


def test_workers_install_log_safety():
    root = Path(__file__).resolve().parent.parent / "scripts"
    for name in ("stripe_sync", "ebay_sync", "drain_email_outbox",
                 "purge_due_erasures", "ingest_bofa_live"):
        assert "setup_log_safety()" in (root / f"{name}.py").read_text(), name
