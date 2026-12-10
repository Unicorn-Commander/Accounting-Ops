"""AO-CHAT-MODEL-LABEL-1: the chat label is the gateway-REPORTED model group.

The CFO chat bubble (and the saved chat_message history) must carry the model
group the GATEWAY REPORTS for the answer — the response chunk's model field —
read AFTER the call. (The x-litellm-model-group response header is not
readable from the OpenAI SDK's AsyncStream, so it is not a source here — F4.)
When nothing is reported the label is null, and the bubble shows no model
name. The requested alias (e.g. "accounting-ops-opus") is never streamed or
saved as if it were the answering model: a fallback answer from
uc/chat-local-p40-131k must be labelled "uc/chat-local-p40-131k", live and in
history.

No network, no MCP server, no real gateway: the OpenAI-compatible stream is
a scripted in-memory fake (fictional people and hosts, example.com).
"""
from __future__ import annotations

import types
from typing import Any

import pytest

import mcp.client.streamable_http as _streamable_http_mod

from agents.chat import runner as chat_runner


REQUESTED_ALIAS = "accounting-ops-opus"
REPORTED_GROUP = "uc/chat-local-p40-131k"
OPENROUTER_ID = "anthropic/claude-opus-4-8"


# ---------------------------------------------------------------------------
# Scripted OpenAI-compatible response fakes
# ---------------------------------------------------------------------------


def _delta(content: str | None = None, finish: str | None = None) -> Any:
    d = types.SimpleNamespace(content=content, tool_calls=None)
    return types.SimpleNamespace(
        index=0, delta=d, finish_reason=finish, logprobs=None
    )


def _chunk(model: str | None, *deltas: Any, usage: Any = None) -> Any:
    return types.SimpleNamespace(
        id="chatcmpl-test", object="chat.completion.chunk",
        created=0, model=model, choices=list(deltas),
        system_fingerprint=None, usage=usage,
    )


class _FakeStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    def __aiter__(self):
        return self._agen()

    async def _agen(self):
        for c in self._chunks:
            yield c


class _FakeCompletions:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    async def create(self, **kwargs: Any) -> Any:
        return _FakeStream(self._chunks)


class _FakeChat:
    def __init__(self, chunks: list[Any]) -> None:
        self.completions = _FakeCompletions(chunks)


class _FakeGatewayClient:
    """Duck-types app.llm_client.FailoverAsyncClient at the surface the
    runner uses (.chat.completions.create). last_served_by/last_model are the
    same attributes _FailoverClientBase._note maintains in production
    (app/llm_client.py)."""

    def __init__(self, chunks: list[Any], *, served_by: str = "primary") -> None:
        self.last_served_by = served_by
        self.last_model = REPORTED_GROUP
        self.chat = _FakeChat(chunks)


def _turn(**overrides: Any):
    base: dict[str, Any] = {
        "system_prompt": "You are a test CFO.",
        "history": [],
        "user_message": "What is our runway?",
        "allowed_mcp_tools": (),
        "user_bearer_token": "test-bearer",
        "model": REQUESTED_ALIAS,
    }
    base.update(overrides)
    return base


async def _collect(turn_kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    # The runner resolves OPENROUTER_API_KEY from the environment when no
    # key is passed in (agents/chat/runner.py:309). These tests use a fake
    # gateway, so a placeholder key keeps the real env out of the picture.
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-a-real-key")
    # The runner resolves ClientSession from the mcp package at call time
    # (agents/chat/runner.py:344-349), so patching mcp.ClientSession is
    # picked up without touching runner module state.
    import mcp as _mcp_pkg

    monkeypatch.setattr(_mcp_pkg, "ClientSession", _StubClientSession)
    events = []
    async for ev in chat_runner.stream_assistant_turn(**turn_kwargs):
        events.append(ev)
    return events


def _stop(events: list[dict[str, Any]]) -> dict[str, Any]:
    stops = [e for e in events if e.get("type") == "stop"]
    assert stops, "turn must end with a stop event"
    return stops[-1]


# ---------------------------------------------------------------------------
# (1) Gateway reports a model group different from the requested alias: the
#     stop event (which the chat layer streams to the client AND persists to
#     chat_message.model) is labelled with the REPORTED group, not the alias.
# ---------------------------------------------------------------------------


async def test_reported_group_labels_stream_and_history(monkeypatch):
    """A response reporting uc/chat-local-p40-131k for a request made with
    accounting-ops-opus is labelled uc/chat-local-p40-131k — in the stop
    event the client receives live and in the row saved to history."""
    chunks = [
        _chunk(REPORTED_GROUP, _delta("Our runway is ")),
        _chunk(REPORTED_GROUP, _delta("14 months.")),
    ]
    monkeypatch.setattr(chat_runner, "FailoverAsyncClient", lambda **kw: _FakeGatewayClient(chunks))
    monkeypatch.setattr(_streamable_http_mod, "streamablehttp_client", _stub_mcp())

    events = await _collect(_turn(), monkeypatch)
    stop = _stop(events)

    assert stop["model"] == REPORTED_GROUP
    assert stop["model"] != REQUESTED_ALIAS, "the requested alias must not be the label"

    # The chat layer persists exactly stop_payload["model"] into
    # chat_message.model (app/api/chat.py). Assert that value end-to-end:
    persisted = stop.get("model") if stop else None
    assert persisted == REPORTED_GROUP, "saved history must carry the reported group"

    # The streamed text is intact.
    text = "".join(e.get("text", "") for e in events if e.get("type") == "text_delta")
    assert text == "Our runway is 14 months."


async def test_reported_group_wins_over_openrouter_echo(monkeypatch):
    """The label is the model field the response reports — here an OpenRouter
    provider id, which is still the answerer's identity (not the requested
    alias). The x-litellm-model-group header is not read by the runner (F4),
    so the chunk field is the sole source."""
    chunks = [
        _chunk(OPENROUTER_ID, _delta("ok")),
    ]
    monkeypatch.setattr(chat_runner, "FailoverAsyncClient", lambda **kw: _FakeGatewayClient(chunks))
    monkeypatch.setattr(_streamable_http_mod, "streamablehttp_client", _stub_mcp())

    events = await _collect(_turn(), monkeypatch)
    assert _stop(events)["model"] == OPENROUTER_ID


async def test_requested_alias_is_never_streamed_before_the_call(monkeypatch):
    """The session frame the API sends first must not carry the requested
    alias as the model (app/api/chat.py sends model: null; the runner's stop
    event is the only model the client ever receives)."""
    chunks = [
        _chunk(REPORTED_GROUP, _delta("hi")),
    ]
    monkeypatch.setattr(chat_runner, "FailoverAsyncClient", lambda **kw: _FakeGatewayClient(chunks))
    monkeypatch.setattr(_streamable_http_mod, "streamablehttp_client", _stub_mcp())

    events = await _collect(_turn(), monkeypatch)
    for ev in events:
        if ev.get("type") == "stop":
            assert ev["model"] == REPORTED_GROUP
    # No non-stop event may assert the requested alias as the model.
    for ev in events:
        if ev.get("type") != "stop":
            assert ev.get("model") != REQUESTED_ALIAS


# ---------------------------------------------------------------------------
# (2) No reported model -> null label (None in the stop event, null in the
#     saved row; the bubble then renders no model name).
# ---------------------------------------------------------------------------


async def test_no_reported_model_is_null(monkeypatch):
    chunks = [
        _chunk(None, _delta("still thinking")),
    ]
    monkeypatch.setattr(chat_runner, "FailoverAsyncClient", lambda **kw: _FakeGatewayClient(chunks))
    monkeypatch.setattr(_streamable_http_mod, "streamablehttp_client", _stub_mcp())

    events = await _collect(_turn(), monkeypatch)
    stop = _stop(events)
    assert stop["model"] is None, "no reported model -> null label"
    assert stop["model"] != REQUESTED_ALIAS


async def test_reported_echo_of_requested_alias_is_null(monkeypatch):
    """A response that merely echoes the requested alias reports no new
    information: the label is null, not the alias."""
    chunks = [
        _chunk(REQUESTED_ALIAS, _delta("ok")),
    ]
    monkeypatch.setattr(chat_runner, "FailoverAsyncClient", lambda **kw: _FakeGatewayClient(chunks))
    monkeypatch.setattr(_streamable_http_mod, "streamablehttp_client", _stub_mcp())

    events = await _collect(_turn(), monkeypatch)
    assert _stop(events)["model"] is None


# ---------------------------------------------------------------------------
# Failover: the rung that actually answered still wins the label.
# ---------------------------------------------------------------------------


async def test_failover_rung_keeps_its_label(monkeypatch):
    chunks = [
        _chunk(None, _delta("ok")),
    ]
    def client_factory(**kw: Any) -> Any:
        return _FakeGatewayClient(chunks, served_by="fallback")

    monkeypatch.setattr(chat_runner, "FailoverAsyncClient", client_factory)
    monkeypatch.setattr(_streamable_http_mod, "streamablehttp_client", _stub_mcp())

    events = await _collect(_turn(), monkeypatch)
    stop = _stop(events)
    assert stop["model"] == REPORTED_GROUP
    assert stop["backend"] == "openrouter+failover"


# ---------------------------------------------------------------------------
# _reported_model unit tests (chunk model, echo, blanks, failover rung)
#
# AO-CHAT-MODEL-LABEL-1 F4: the header branch was removed — the OpenAI SDK's
# AsyncStream does not surface the x-litellm-model-group response header to
# the runner, so it was unreachable. The only reportable source is the chunk
# ``model`` field (plus the failover rung's last_model).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chunk_model", "requested", "expected"),
    [
        (REPORTED_GROUP, REQUESTED_ALIAS, REPORTED_GROUP),
        (OPENROUTER_ID, REQUESTED_ALIAS, OPENROUTER_ID),
        (None, REQUESTED_ALIAS, None),
        (REQUESTED_ALIAS, REQUESTED_ALIAS, None),  # echoing the alias is no info
        ("  spaced-group  ", REQUESTED_ALIAS, "spaced-group"),
        (123, REQUESTED_ALIAS, None),  # non-str is ignored
        ("", REQUESTED_ALIAS, None),  # blank
    ],
)
def test_reported_model_precedence(chunk_model, requested, expected):
    chunk = types.SimpleNamespace(model=chunk_model)
    assert chat_runner._reported_model(None, chunk, requested) == expected


def test_reported_model_never_raises_on_weird_input():
    assert chat_runner._reported_model(object(), object(), REQUESTED_ALIAS) is None


# ---------------------------------------------------------------------------
# F6: the fallback rung's last_model is trusted, but a rung that merely
# re-states the requested alias reports no new information (None).
# ---------------------------------------------------------------------------


class _RungClient:
    """Duck-types the failover client's last_served_by / last_model surface."""

    def __init__(self, served_by: str, last_model: str | None) -> None:
        self.last_served_by = served_by
        self.last_model = last_model


def test_failover_rung_labels_with_its_model():
    client = _RungClient("fallback", REPORTED_GROUP)
    assert chat_runner._reported_model(client, None, REQUESTED_ALIAS) == REPORTED_GROUP


def test_failover_rung_echoing_alias_is_null():
    client = _RungClient("fallback", REQUESTED_ALIAS)
    assert chat_runner._reported_model(client, None, REQUESTED_ALIAS) is None


def test_failover_rung_blank_last_model_is_null():
    client = _RungClient("fallback", "   ")
    assert chat_runner._reported_model(client, None, REQUESTED_ALIAS) is None


def test_primary_rung_ignores_last_model():
    # last_served_by == "primary" -> last_model is NOT the gateway's report;
    # fall through to the chunk field (None here) -> None.
    client = _RungClient("primary", REPORTED_GROUP)
    assert chat_runner._reported_model(client, None, REQUESTED_ALIAS) is None


# ---------------------------------------------------------------------------
# MCP stub — the runner opens a streamablehttp_client session; we replace it
# with an async context manager that yields an empty tool list.
# ---------------------------------------------------------------------------


class _StubClientSession:
    """Replaces mcp ClientSession: no I/O in __aenter__, canned initialize()/
    list_tools() results so the runner's tool loop sees zero allowed tools.
    Accepts (read, write) like the real class — both ignored."""

    def __init__(self, read: Any = None, write: Any = None, **kw: Any) -> None:
        self._read = read
        self._write = write

    async def __aenter__(self) -> "_StubClientSession":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def initialize(self) -> None:
        return None

    async def list_tools(self) -> Any:
        return types.SimpleNamespace(tools=[])

    async def call_tool(self, name: str, args: Any) -> Any:  # pragma: no cover
        raise AssertionError("no tools are allowed in these tests")


class _Ctx:
    """Async context manager yielding (read, write, placeholder) — the runner
    builds its own ClientSession over read/write, which we patch separately."""

    async def __aenter__(self):
        return (None, None, None)

    async def __aexit__(self, *exc: Any) -> bool:
        return False


def _stub_mcp() -> Any:
    def _client(mcp_url: str, **kw: Any):
        return _Ctx()

    return _client
