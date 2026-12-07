# Changelog

## Unreleased

### Before deploy (PR #120)

- security(membership): a removed member stays removed. A removal now dates
  itself (`workspace_membership.revoked_at`, migration public
  `0024_membership_revoked_at`, additive; `downgrade` drops the column). Sign-in
  (REST list, MCP gate) never re-seats a revoked row, and only an invitation
  created after the removal, by an owner or admin who is still in, restarts it.
  Release effect: every row revoked before the release is stamped with the
  migration time, so a pending invitation created before the release no longer
  restarts a person who was removed before it (invite them again).
- behaviour(provisioning): `DELETE .../members/{subject}` takes an optional JSON
  body `{"email": "..."}`; pending invitations to that address are cancelled.
  Ops-Center should always send it (a subject that never signed in has no
  account here, and without the email nothing local can be removed).
- after any roll back of the image and roll forward again, re-run this statement
  (the previous image removes without a moment and re-seats people at sign-in):

  ```sql
  UPDATE public.workspace_membership
     SET revoked_at = clock_timestamp() WHERE status = 'revoked';
  ```

### Before deploy (PR #110)

- security(pat): personal access tokens with a NULL `expires_at` are
  hard-refused from release day (they used to verify forever). Before the
  release, run this read-only count on each ring; any row it returns stops
  authenticating the moment the release lands, so re-mint it first:

  ```sql
  BEGIN READ ONLY;
  SELECT count(*) FROM public.personal_access_token
  WHERE expires_at IS NULL AND revoked_at IS NULL;
  COMMIT;
  ```

  (prod-host-1 measured 0 such live rows on 2026-11-23.)
- migration(public 0021_invoice_pay_token_hash): `public.invoice_pay_token`
  now keys on `token_hash` (SHA-256), adds `expires_at` (60 days; existing rows
  get `created_at + 60 days`) and `revoked_at`, and grants the runtime role
  `UPDATE (revoked_at)` only. One head; downgrade restores the 0018 shape but
  every link minted after the upgrade stops resolving after a downgrade.
  `invoice.public_token` is no longer written or shown.
- behaviour(invoices): pay links. The raw `/pay/{token}` link is returned
  only by the create, issue and new
  `POST /api/workspaces/{wid}/invoices/{id}/pay-link` (regenerate) responses;
  GET, list and MCP `get_invoice` no longer carry `public_url`. Regenerate
  needs role owner or admin and revokes the earlier link. A link expires after 60 days and is revoked on
  issue (the draft link), full payment and void; an expired, revoked, paid,
  void or unknown token all answer the same 404. A link sent before the
  release keeps working until `created_at + 60 days`. Stripe Checkout now
  returns customers to a static `/pay/complete/{invoice_id}` page, and
  re-issuing a posted invoice whose pay link failed retries it (same
  idempotency key `invoice-checkout-<invoice_id>`). If `/pay/*` is routed by
  path at the proxy, `/pay/complete/*` is covered by the same rule.
- behaviour(mcp): an agent id that is not in `ACCTOPS_AGENT_TOOL_POLICY` is
  read-only and its `tools/list` shows only read-only tools. An agent id comes
  from a service token (`ACCTOPS_SERVICE_TOKENS[...].agent_id`) or from the
  RFC 8693 `act` claim of a Brigade/Keycloak token, so delegated Brigade
  agents are affected too. Before the release, on each ring, run this
  read-only query with that ring's policy JSON (`'{}'` when the variable is
  unset): `psql -v policy="$ACCTOPS_AGENT_TOOL_POLICY" -f query.sql`.

  ```sql
  BEGIN READ ONLY;
  -- Agents that wrote through an AO MCP write tool in the last 30 days, and
  -- what AO-MCP-1 does to each on release day. Source: books.decision_audit
  -- (model_version = the caller's agent_id, written by app/tools/_audit.py
  -- write_decision_audit).
  WITH calls AS (
    SELECT da.model_version AS agent_id,
           CASE da.tool_name
             WHEN 'add_rule' THEN 'add_specialty_rule'
             WHEN 'categorize' THEN 'categorize_transaction'
             WHEN 'link_receipt' THEN 'link_receipt_to_transaction'
             WHEN 'approval_decision' THEN 'decide_approval'
             ELSE da.tool_name
           END AS mcp_tool,
           count(*) AS calls, max(da.created_at) AS last_call
    FROM books.decision_audit da
    WHERE da.created_at > now() - interval '30 days'
      AND coalesce(da.model_version, '') <> ''
      AND da.tool_name IN ('add_rule', 'ai_categorize_pending', 'categorize',
          'create_entity_with_coa', 'link_receipt', 'post_journal_entry',
          'propose_manual_journal_entry', 'upsert_entity_owner',
          'approval_decision')
    GROUP BY 1, 2
  )
  SELECT c.agent_id, c.mcp_tool, c.calls, c.last_call,
         CASE
           WHEN NOT (:'policy'::jsonb ? c.agent_id)
             THEN 'NOT ENROLLED: read-only after release'
           WHEN (:'policy'::jsonb -> c.agent_id) ? '*'
             OR (:'policy'::jsonb -> c.agent_id) ? c.mcp_tool
             THEN 'enrolled, allowed'
           ELSE 'enrolled, tool NOT in its list: refused'
         END AS after_release
  FROM calls c
  ORDER BY c.agent_id, c.mcp_tool;
  COMMIT;
  ```

  Every `NOT ENROLLED` or `refused` row is an agent that loses that write on
  release day: enrol it in `ACCTOPS_AGENT_TOOL_POLICY` first, or decide to
  let it go read-only. Source and gap: `books.decision_audit` records only
  the write tools that call `write_decision_audit` (rule, categorize, receipt
  link, journal post, AI categorize, entity and owner setup, approval
  decisions). Writes such as invoices, payments, period close and tax tools
  leave no agent-attributed row, so after the release also watch the app log
  for `agent_tool_policy_denied` and `agent_tool_policy_observed`.

- security(approvals): agents and PATs can no longer approve recats, bank
  imports, manual journals, Stripe or eBay postings or activate compliance
  rules; every approve path that stamps a durable human decision now requires a
  verified interactive human. A non-human decision still records the workspace
  human's id as `decided_by` (accountability), but the real principal (agent id
  or PAT id) is now carried in `decision_audit.request_payload.metadata
  .decided_by_principal`. This is audit-only: no migration, the field lives in
  the `request_payload` JSONB column the handler already writes, and the Stripe
  and eBay connector decision records are unchanged (their approve path already
  requires a human session).

- Licence: Apache-2.0 (was AGPL-3.0-or-later).

- security: exclude the master-key source directory from application image
  builds; mount the key at `/run/secrets/accounting_ops_master_key` at runtime.

- fix(mcp): parse journal transaction date filters into `date` objects before
  binding, accepting ISO dates and datetimes and surfacing invalid values as a
  clear 400-style tool error instead of an asyncpg 500.

- fix(mcp): Serve both `/mcp` and `/mcp/` through the authenticated MCP app
  without a scheme-sensitive trailing-slash redirect.
- feat(agents): Make specialist and narrative output budgets configurable via
  `AO_MAX_OUTPUT_TOKENS` (with `MAX_OUTPUT_TOKENS` compatibility fallback),
  validated from 1 through 131072 and defaulting to 48000.
- ops: Add the dry-run-by-default
  `python -m scripts.maintain_stale_specialist_runs` maintenance command to
  report long-running specialist runs and, with `--apply`, mark stale rows
  failed with a dated audit note.

- ci(integration): namespace each Compose test stack with `AO_ITEST_PROJECT`
  (Forgejo run ID in CI, short PID/random suffix locally), explicitly namespace
  its volumes and networks, remove shared-runner host-port publications, and
  tear down through the lifecycle command's `finally` block unless `--keep` is
  requested.

- feat(ar): **Quotes seam** — Customer-Ops `quote.accepted` → Accounting-Ops DRAFT
  paper (QUOTES-CONTRACT-v1 §3 + AMENDMENT-01). `POST
  /api/workspaces/{wid}/entities/{eid}/quotes/accepted` (a write-capable M2M rail
  restricted to the `customer-ops` Keycloak client-credentials actor with machine
  proof; members ≥ accountant too) and MCP `create_invoices_from_quote` /
  `run_invoice_schedules` / `list_invoice_schedules`, all behind
  `QUOTES_ENABLED`. Creates the deposit draft (per-line `payment_split`), one draft
  per remaining part ("Due on acceptance of <label>"), recurring schedules
  (`invoice_schedules`, anchored with month-end clamping) with a draft per period,
  and — with a delivery partner + split rule — a DRAFT accounts-payable **`bill`**
  (new document class) for the fixed-scope share, the hosting pass-through and,
  per Amendment 06 / A32, the `percent_net` share of every non-hosting recurring
  line net of that period's recurring direct costs, every period. Idempotent on `quote_ref + version`; a newer version voids the
  prior version's unissued drafts. Nothing posts a journal entry; a human issues.
  Tenant migration `0031_quotes_seam`: `invoice.quote_ref`, `invoice_schedules`,
  `bill`, `engagement_policy.invoice_net_terms` — FORCE RLS per-command policies,
  no DELETE grant. Additive `post_journal=False` on `create_invoice_from_draft`.
  `AuthContext.m2m_proof` records whether a trusted M2M token is a Keycloak
  client-credentials machine token (the read-only federation rail is unchanged).

## 0.7.1 - 2026-06-16

- fix(journal): extend `CATEGORY_TO_ACCOUNT` with categories that were silently
  blocking legitimate postings (`category_not_in_CATEGORY_TO_ACCOUNT`): **Revenue
  · Services** (4030), **Owner Contribution** (3010), **Owner Distribution**
  (3020), **Contractor · 1099-NEC** (6300), **COGS · Inventory** (5010), **Loan
  from Nate Ellison** (2400 Notes Payable), **Vehicle · Repairs** (6620). The
  accounts already existed in the chart of accounts; they just weren't wired into
  the posting map, so equity / contractor / COGS / services-revenue / loan /
  vehicle transactions couldn't be approved & posted. Surfaced during the MU Inc
  catch-up reconciliation (842 bank-import approvals).

## 0.7.0 - 2026-06-14

- feat(dashboard): **Per-number lineage** — click any figure (cash, revenue,
  expenses, net income, or a single account) to trace it to the posted journal
  entries behind it: provenance (source feed, category, materiality), the agent
  decision trail + reversal links, per-entry hash-chain verify status, and a
  reconciling net that matches the displayed number.
- feat(contacts): **Manual contact create** — a "+ New contact" form on
  `/contacts` (header + empty state) beside Import — and **"add as contact" from
  a transaction payee** in the reconciliation queue (kind inferred from the
  amount's sign). Reuses the existing counterparty upsert; no schema change.
- feat(dashboard): **Cash-ribbon daily-balance** endpoint — true end-of-day cash
  over the full posted journal, reconciling to the canonical cash figure.
- feat(dashboard): **Real-time agent stream** — the "Agents at work" ticker now
  consumes the SSE activity stream instead of polling every 6s (idle DB polling
  drops to a 30s safety net).
- feat(dashboard): **⌘K live mini-cards** — burn / cash / runway in the command
  palette, from the same CFO-brief assembler the dashboard uses.
- fix(tenancy): Stop serving one workspace's hardcoded document/decision
  checklist to other tenants — gated to the owning workspace by immutable UUID.
- fix(chat): Restore the per-entity chat session on page refresh, and never bind
  one entity's session to another on a workspace switch.
- fix(onboarding): After connecting a bank (SimpleFIN), a primary CTA routes to
  the Reconciliation Queue — connecting a bank is not the same as posted books.

## 0.6.0 - 2026-06-13

- feat(web): In-app **Guide** help agent on `/help`. A new read-only
  `product-guide` chat persona answers "how do I use Accounting-Ops?"
  (wayfinding, workflow walk-throughs, concept explanations — materiality
  gate, hash chain, sign mismatch) grounded in the real app. Reuses the
  shared chat surface: a guide-locked `EmbeddedChat` with clickable starter
  prompts sits atop the static help cards; replaces the stale "Ask the agent
  (planned)" link. Read-only tools only (no draft/queue/write); hands
  finance/tax substance to the existing CFO/tax personas. `EmbeddedChat` +
  `Composer` gained backward-compatible props (custom empty state, starter
  prompts, configurable footnote) — the global launcher is unchanged.
- fix(chat): Root-caused and fixed the gateway 403 "Your request was
  blocked". Cloudflare bot-management in front of the UC LLM gateway was
  rejecting the openai SDK's default `User-Agent`; the chat runner now sends
  a descriptive UA (override via `AO_CHAT_USER_AGENT`). Keeps the metering
  architecture intact (gateway + per-workspace keys); fixes both dogfood and
  prod. (Belt-and-suspenders follow-up: a Cloudflare WAF exemption for the
  gateway API.)
- fix(chat): Surface LLM/gateway errors instead of an infinite typing
  spinner — the SSE `error` frame is now terminal and rendered. Also repair
  the `Composer` send-arrow button, which forwarded a `MouseEvent` into the
  new `send(textOverride)` and crashed on every `EmbeddedChat` surface (the
  Cmd+Enter and starter-prompt paths masked it). And reset a surfaced error
  on session navigation (New chat / switch session) so it doesn't linger.
- polish(web): Configurable `Composer` footnote; the read-only Guide shows
  "The Guide is read-only — it explains how to use Accounting-Ops and never
  changes your books."

## 0.5.1 - 2026-06-10

- fix(web): UI/UX audit pass. Define the missing `brand-200/300/700` Tailwind
  tokens (137 colorless `text-brand-*` usages across 48 files now render their
  intended violet accents — active nav, selected filters, onboarding accents,
  tax-review tabs). Plus: mobile-safe SimpleFIN + invite dialogs (invite modal
  converted to a real Radix Dialog — focus-trap, Escape, `role`/`aria-modal`);
  `htmlFor`/`id` + `aria-describedby` on the manual journal-entry form; sticky
  table headers (transactions / journal / trial-balance / invoices / PATs);
  `cursor-pointer` cleanup on non-clickable rows (journal rows stay navigable
  with `focus-within`); shared `EmptyState` on the dashboard; contacts table
  min-width; card-radius consistency; safe-area offset for the chat launcher;
  compact setup-chat height on mobile.

## 0.5.0 - 2026-06-10

- feat(onboarding): Self-service first-run onboarding. A brand-new user (zero
  workspace memberships) can now provision their OWN workspace and become its
  `owner` via `POST /api/onboarding/provision-first-workspace` — the one
  provisioning path that does NOT require an existing admin/owner (additional
  workspaces stay admin-gated via `create_workspace`). The web `/welcome` route
  auto-catches no-workspace users (dashboard / root / setup / chat redirect
  there), provisions on one click, sets the active-workspace cookie, then hands
  off to the existing `/setup` Setup Assistant (entity → chart of accounts →
  connect bank). As `owner` the user can connect banks immediately. Idempotent
  under double-submit (returns the existing workspace, never a duplicate).
  Tests: `tests/smoke/test_onboarding_smoke.py` (model + route),
  `tests/integration/test_onboarding_provision.py` (auth + no-duplicate guard).
- feat(contacts): Contacts module — counterparties (customers/vendors) with a
  list/search page (`/contacts`, Books nav) and an **Import** flow. Two sources
  into one review-then-confirm screen (tag customer/vendor/skip; nothing
  written until confirmed; idempotent upsert matched on contact_id → email →
  name):
  - **File**: vCard (`.vcf` — macOS/iPhone/Google/Outlook) or CSV. Pure parsers
    (`app/contacts/import_parse.py`) auto-detect format + map varied headers.
  - **Contact-Ops sync** (gated go-live): pull the caller's people from
    Contact-Ops via uchub RFC-8693 token-exchange → MCP `list/search_people`,
    carrying `external_refs.contact_id` for cross-app dedup. Dormant until a
    dedicated uchub client + audience + tenant alignment are configured (button
    hidden, endpoint 503s cleanly). See `docs/CONTACT-OPS-SYNC.md`
    (depends on P-00062 KC token-exchange upgrade + P-00059 tenant confirm).
  - API: `GET/POST /counterparties`, `/parse`, `/import`, `/sources`,
    `/sync-contact-ops`. 15 unit tests (parsers + JSON-RPC unwrap + mapping).
- feat(cpa): cross-client onboarding. `POST /api/me/clients` provisions a new
  client workspace, adds the caller as a `cpa` member (runs the books, cannot
  self-grant), and optionally emails the business owner an `owner` invite.
  `GET /api/me/persona` drives a persona-aware `/start` landing (CPAs → the
  `/clients` practice view). "Add client" surfaced in the Clients page + empty
  states. Fixed a latent bug: `setup_assistant.create_workspace` referenced a
  non-existent `workspace_membership.status` column.
- security(C3): DB-enforced tenant isolation + ledger immutability.
  - New least-privilege runtime role `accounting_ops_app` (created by
    migrations; SELECT/INSERT broad, UPDATE on mutable tables, DELETE only on
    `category_override`). It is NOT the table owner and is NOSUPERUSER/NOBYPASSRLS,
    so it cannot UPDATE/DELETE/TRUNCATE or DISABLE TRIGGER the append-only ledger.
    The owner role `accounting_ops` is now used only by migrations + provisioning.
  - `BEFORE TRUNCATE` statement triggers on `journal_entry`, `event_log`,
    `credential_access_log` (row triggers don't fire on TRUNCATE).
  - Row-Level Security on every workspace-scoped table, keyed on the
    `app.current_workspace` GUC the app sets per request — a missed/stale
    search_path now yields zero rows instead of another tenant's data.
  - Migrations: `migrations/tenant/0005_rls_and_runtime_grants`,
    `migrations/public/0003_rls_and_runtime_grants` (both reversible).
  - App: `workspace_session`/`entity_session` set the `app.current_workspace`
    (+ `app.current_entity`) GUC; credential store paths set it too. New
    `ADMIN_DATABASE_URL` for owner-only migrations/provisioning (falls back to
    `DATABASE_URL`). New `accounting_ops_app` wiring in docker-compose + DEPLOY.
  - Tests: `tests/integration/test_db_rls_roles.py` proves the role cannot
    mutate/truncate the ledger or disable its trigger, and that RLS blocks
    cross-tenant reads (wrong/unset GUC) + cross-workspace inserts.

## 0.1.0 - Phase 0

- Scaffolded Accounting-Ops repository for P-00050.
- Added Docker Compose topology, FastAPI core, Alembic schema, MCP/A2A entrypoints, Keycloak scripts, OpenAPI contract, Next.js web shell, and smoke tests.
- Left Phase 1 connector, Brigade, receipt-processing, and payment execution behavior as explicit stubs.
