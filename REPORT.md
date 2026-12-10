# AO-CHAT-MODEL-LABEL-1 — review fixes (F1–F7)

The CFO chat bubble and the saved `chat_message` history must show the model
**group the gateway reports** for the answer (e.g. `uc/chat-local-p40-131k`),
not the alias the app asked for (`accounting-ops-opus`). This branch applies
the seven review findings on top of the initial implementation.

## Summary of changes

| Finding | File(s) | Change |
|---------|---------|--------|
| **F1** | `web/components/chat/use-chat-stream.ts`, `web/components/chat/types.ts` | Stop branch stamps `model: evt.model ?? null` onto the in-flight + `final` assistant message; session-frame `model` retyped `string` → `string \| null`. |
| **F2** | `tests/smoke/test_chat_endpoint_label.py` (new) | Endpoint-level proof: a real Postgres + a stub runner drive `POST /api/.../messages` and assert the session frame carries no alias, the saved row carries the reported group (or NULL), and the placeholder INSERTs with model NULL. |
| **F3** | `pyproject.toml` | Added `openai>=1.40.0` to the `dev` extra (the runner soft-imports it; the test matrix installs `dev`, not `tax-agents`). |
| **F4** | `agents/chat/runner.py`, `tests/smoke/test_chat_model_label.py` | Removed the dead `x-litellm-model-group` header branch from `_reported_model` (the OpenAI SDK's `AsyncStream` does not surface response headers to the runner). Signature is now `_reported_model(client, chunk, requested=None)`. |
| **F5** | `app/api/chat.py` | The assistant placeholder INSERT now uses `NULL` for `model` (was `(body.model or DEFAULT_MODEL)`). The answerer is only known after the call; naming the ask would be a lie. |
| **F6** | `agents/chat/runner.py`, `tests/smoke/test_chat_model_label.py` | The failover-rung (`last_model`) branch now applies the alias guard: a fallback that merely re-states the requested name returns `None`. |
| **F7** | — | Note only. Cancelled turns save no model (the completion UPDATE is skipped). Kept as-is; the F2 endpoint test (d) guards that the placeholder is NULL so a cancelled turn can't keep the alias. |

## Per-finding detail

### F1 — stream hook stamps the reported group on commit

`web/components/chat/use-chat-stream.ts:203-228` (stop branch) and
`web/components/chat/types.ts:119-122` (session frame `model: string | null`).

The session frame deliberately sends `model: null` (the answerer is not known
yet), so the **only** place the label lands on the committed bubble is the stop
handler. It now reads `evt.model ?? null` and writes it onto both the
`inflight` state and the `final` message passed to `onStreamEnd`.

### F2 — endpoint-level test (the API layer, not just the runner)

`tests/smoke/test_chat_endpoint_label.py` (new, 4 tests). The existing smoke
tests in `test_chat_model_label.py` drive the *runner*, so they go RED when the
runner's label logic breaks — but not when `app/api/chat.py` stops forwarding
the stop-frame model to the SSE stream / saved row. This test closes that gap:
a session-scoped scratch Postgres (repo migrations run against it: public then
tenant) + a stubbed `resolve_chat_inference` (the gateway call is faked) +
`TestClient` POSTing a real turn.

The scratch server must live under a short base path (the postmaster FATALs
without a unix socket and Postgres caps the socket path at 107 bytes; `$TMPDIR`
here busts the cap). Clients reach it over a random `127.0.0.1` loopback port —
the socket only exists to satisfy the postmaster. The app engine uses
`NullPool` so connections bind to the loop that checks them out (TestClient's
anyio portal runs on a different loop than the fixture's `asyncio.run()`
seeding).

### F3 — `openai` in the `dev` extra

`pyproject.toml` `dev = [...]`: added `openai>=1.40.0`. The runner
soft-imports `openai` and bails with "openai SDK not installed" when it is
absent, so the runner smoke tests (which drive the real streaming path with a
scripted fake gateway) need it. It already lives in the `tax-agents` extra in
production, but the test matrix installs `dev`, so it must be there too. No
`importorskip` is used.

### F4 — dead header branch removed

`agents/chat/runner.py:56-103` (`_reported_model`). The previous code read
`headers.get("x-litellm-model-group")` first, but the call site passed
`headers=None`, making the branch unreachable. The OpenAI SDK's `AsyncStream`
does not surface response headers to the call site (the runner consumes chunks,
not the httpx `Response`), and the client wrapper does not retain them — so the
header was never a viable source. The chunk `model` field is now the sole
reportable source (plus the failover rung's `last_model`). Signature dropped
the `headers` param.

### F5 — placeholder INSERT model → NULL

`app/api/chat.py:597-623`. The placeholder row is INSERTed before the gateway
call; it now carries `model = NULL` instead of `(body.model or DEFAULT_MODEL)`.
The answerer is only known after the call (the runner's stop frame), and naming
the ask would be a lie if the gateway routed elsewhere — or if the turn is
cancelled and the completion UPDATE never runs. The completion UPDATE (below)
sets `model` from the stop payload.

### F6 — failover-rung alias guard

`agents/chat/runner.py:92-98`. The fallback rung trusts the client's
`last_model` even when the streamed chunks report nothing, but a fallback that
merely re-states the *requested* alias is no information. The branch now
returns `None` when `last_model.strip() == requested`.

### F7 — cancelled turns (note)

Cancelled turns skip the completion UPDATE, so the saved row keeps the
placeholder's value — now `NULL` (F5), not the alias. The F2 endpoint test (d)
guards that the placeholder is NULL. No code change.

## Verification

### Backend

```
python -m pytest tests/smoke/test_chat_model_label.py \
                 tests/smoke/test_chat_endpoint_label.py -v
# 22 passed (18 runner/label + 4 endpoint)
```

Full suite (the 18 failures are pre-existing and unrelated — confirmed by
stashing this branch's tracked changes and re-running, which reproduces the
identical 18 on the base):

```
python -m pytest tests/ -q
# 3365 passed, 425 skipped, 18 failed   (with this branch)
# 3364 passed, 425 skipped, 18 failed   (base — same 18)
```

Lint (the blocking CI step):

```
ruff check tests scripts
# All checks passed!
```

### RED-on-revert proofs (F2 / F5 are real guards)

* Revert the session-frame `"model": None` back to `"model": selected_model`
  → `test_session_frame_carries_no_alias` FAILS.
* Revert the placeholder INSERT `NULL` back to the alias →
  `test_placeholder_row_model_is_null_before_update` FAILS.

### Web

```
cd web && npx tsc --noEmit        # clean
cd web && npm run test:smoke      # 6 smokes pass (incl. chat-model-label.smoke)
```

`chat-model-label.smoke.tsx` renders the bubble and asserts it shows the
reported group, shows no model name when the label is null, and never shows the
requested alias. The F1 hook wiring (stop branch → committed `model`) is the
same 2-line `evt.model ?? null` that the endpoint test (F2) proves end-to-end
(stop frame carries the reported group → saved row) and that `tsc --noEmit`
type-checks against the retyped session frame.
