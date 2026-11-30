"""Smoke: bulk-skip enforces per-row entity scope (AO-IDOR-1).

The single-decide endpoint (approvals.py) calls ``assert_entity_in_scope``
per row, so a scoped member can only decide approvals for their own entities.
The bulk-skip path (approval_clusters.py:bulk_decide, decision="skip") looped
over ``approval_ids`` and flipped status without that check, so a scoped
member could bulk-skip another entity's rows by id. The fix adds the same
per-row check; one out-of-scope id refuses the whole call with 403 and
nothing is changed (the workspace_session transaction rolls back).
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.api import approval_clusters as ac
from app.api.approval_clusters import BulkDecideRequest
from app.tenancy import WorkspaceContext

WID = uuid4()
MY_ENTITY = uuid4()
OUT_OF_SCOPE_ENTITY = uuid4()
APPROVAL_ID = str(uuid4())


def _ctx(entity_scope: tuple[UUID, ...] | None = None) -> WorkspaceContext:
    return WorkspaceContext(
        workspace_id=WID,
        workspace_slug="fixture",
        role="accountant",
        user_uc_uid="fixture-human",
        agent_id=None,
        entity_scope=entity_scope,
        hipaa_protected=False,
    )


class _Result:
    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def mappings(self) -> "_Result":
        return self

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _Session:
    """Fake async session: returns one pending approval row on the SELECT and
    records any UPDATE / audit write so the test can assert nothing was
    changed on a 403."""

    def __init__(self, row: dict[str, Any] | None):
        self._row = row
        self.updates: list[dict[str, Any]] = []
        self.audits: list[dict[str, Any]] = []

    async def execute(self, query: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = str(query)
        params = params or {}
        if "FROM approval_queue" in sql:
            if self._row is not None and self._row["id"] == params.get("id"):
                return _Result([self._row])
            return _Result([])
        if "UPDATE approval_queue" in sql:
            self.updates.append(params)
            return _Result([])
        raise AssertionError(f"unexpected SQL: {sql}")


async def _fake_audit(session: Any, **kwargs: Any) -> UUID:
    session.audits.append(kwargs)
    return uuid4()


def _patch_skip_path(
    monkeypatch: pytest.MonkeyPatch, session: _Session
) -> None:
    """Patch workspace_session + write_decision_audit for the skip path.

    The audit is imported locally inside bulk_decide
    (``from app.tools._audit import write_decision_audit``), so patch the
    source module attribute to intercept the call. monkeypatch restores both
    on teardown."""
    import app.tools._audit as audit_mod

    @asynccontextmanager
    async def fake_workspace_session(_factory: Any, workspace_id: Any):
        yield session

    monkeypatch.setattr(ac, "workspace_session", fake_workspace_session)
    monkeypatch.setattr(audit_mod, "write_decision_audit", _fake_audit)


@pytest.fixture()
def scoped_session(monkeypatch: pytest.MonkeyPatch) -> _Session:
    """A scoped member about to bulk-skip an OUT-OF-SCOPE pending row."""
    row = {
        "id": APPROVAL_ID,
        "entity_id": str(OUT_OF_SCOPE_ENTITY),
        "subject_type": "ap_entry",
        "status": "pending",
    }
    session = _Session(row)
    _patch_skip_path(monkeypatch, session)
    return session


async def test_bulk_skip_refuses_out_of_scope_with_403_and_changes_nothing(
    scoped_session: _Session,
) -> None:
    """A scoped member bulk-skipping an entity outside their scope -> 403, and
    neither the status UPDATE nor the audit write may have happened."""
    body = BulkDecideRequest(
        decision="skip",
        approval_ids=[APPROVAL_ID],
        note="fictional bulk skip",
    )
    with pytest.raises(HTTPException) as exc:
        await ac.bulk_decide(WID, body, workspace=_ctx(entity_scope=(MY_ENTITY,)))
    assert exc.value.status_code == 403
    # Nothing was changed: no status UPDATE, no audit row.
    assert scoped_session.updates == []
    assert scoped_session.audits == []


async def test_bulk_skip_allows_in_scope_entity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive control: an in-scope pending row is skipped (UPDATE + audit),
    proving the guard does not block legitimate scoped decisions."""
    row = {
        "id": APPROVAL_ID,
        "entity_id": str(MY_ENTITY),
        "subject_type": "ap_entry",
        "status": "pending",
    }
    session = _Session(row)
    _patch_skip_path(monkeypatch, session)

    body = BulkDecideRequest(
        decision="skip",
        approval_ids=[APPROVAL_ID],
        note="fictional bulk skip",
    )
    out = await ac.bulk_decide(WID, body, workspace=_ctx(entity_scope=(MY_ENTITY,)))

    assert out["skipped"] == 1
    assert out["failed"] == 0
    assert len(session.updates) == 1
    assert len(session.audits) == 1
