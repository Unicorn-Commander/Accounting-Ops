# Accounting-Ops

Open-source, self-hosted accounting for a small company and the AI agents it runs: agents prepare the books, people review and approve, and an append-only journal keeps the trail.

> **Accounting-Ops is software, not professional advice.** Review figures against your records and consult a qualified professional before filing, signing, or paying. See [DISCLAIMER.md](DISCLAIMER.md).

## What it does today

- **Append-only double-entry journal.** Entries are never edited in place: a recategorization appends a reversal and a restatement. Each chained entry folds in the previous hash and its canonical accounting fields, and **Verify chain** reports mismatched hashes or broken links ([app/journal/hash_chain.py](app/journal/hash_chain.py)).
- **Deterministic categorization first.** Vendor rules and saved category overrides classify transactions with no model at all; an optional model suggestion stays reviewable instead of becoming an automatic classification ([app/categorization/vendor_rules.py](app/categorization/vendor_rules.py), [app/categorization/engine.py](app/categorization/engine.py)).
- **Gates before posting.** Materiality thresholds and receipt-required categories block automatic posting until a human confirms; the approvals queue shows each proposed action with its reasoning and records the decision ([app/journal/materiality.py](app/journal/materiality.py), [app/journal/posting.py](app/journal/posting.py), [app/api/approvals.py](app/api/approvals.py)).
- **Reports from the posted journal.** Profit and loss, balance sheet, cash flow, trial balance and 1099-NEC, by period and entity ([app/api/reports.py](app/api/reports.py)).
- **Invoicing and receivables.** Draft and issue invoices, record payments, and void with reversing entries ([app/api/invoices.py](app/api/invoices.py), [migrations/tenant/versions/0019_ar_invoicing.py](migrations/tenant/versions/0019_ar_invoicing.py)).
- **Built for agents over MCP.** More than 70 registered MCP tools are served at `/mcp` over stateless Streamable HTTP behind bearer-token auth; workspace-scoped tools check membership and role, and service tokens add scope limits ([mcp_server.py](mcp_server.py), [app/main.py](app/main.py), [app/mcp_auth.py](app/mcp_auth.py)).
- **Documents and connectors.** Source files live in S3-compatible Garage storage ([app/api/documents.py](app/api/documents.py), [garage.toml](garage.toml)); Stripe and eBay reconciliation and a SimpleFIN client use credentials encrypted at rest under a local master key ([app/connectors](app/connectors), [app/api/credentials.py](app/api/credentials.py)).
- **Tax work products, honestly labeled.** Specialist drafts, form fills and work products carry DRAFT watermarks, and a populated work-product field with no source reference is refused before it is stored ([app/tax/work_product_service.py](app/tax/work_product_service.py), [app/api/specialist_pdf.py](app/api/specialist_pdf.py)). Live IRS and state e-file transmission is not implemented; the submission rails are gated stubs ([app/efile](app/efile)).
- **Self-hostable in one command.** A Compose stack with PostgreSQL, Garage, Ollama, the FastAPI API and the Next.js web app, using local admin login so no SSO service is required ([docker-compose.selfhost.yml](docker-compose.selfhost.yml), [scripts/selfhost_bootstrap.sh](scripts/selfhost_bootstrap.sh)).

Early edges worth knowing: the MCP payment-proposal tool is an unimplemented placeholder, A2A task execution is not implemented (only agent-card discovery responds), and semantic tax-knowledge search needs a populated embedding index. See [DISCLAIMER.md](DISCLAIMER.md) for the full posture.

## Part of Unicorn Commander

Accounting-Ops is one app of **Unicorn Commander**, an open-source suite of business applications that share one sign-in and expose their capabilities to AI agents over MCP. In a suite deployment, people authenticate once through Keycloak/OIDC (`AO_AUTH_MODE=keycloak`); run standalone, the same app uses a local admin login (`AO_AUTH_MODE=local`) with no external identity service ([.env.example](.env.example)). The other apps live under the [Unicorn-Commander GitHub organization](https://github.com/Unicorn-Commander).

## Run it yourself

Prerequisites: Git, Docker with the Compose plugin, and Python 3.12 or newer on the host.

```bash
git clone https://github.com/Unicorn-Commander/Accounting-Ops.git
cd Accounting-Ops
make selfhost
```

`make selfhost` runs [scripts/selfhost_bootstrap.sh](scripts/selfhost_bootstrap.sh): it writes `.env` with generated secrets, stores only a scrypt hash of the admin password, generates the credential master key, builds and starts the stack, runs the public and tenant migrations, provisions one workspace, grants the admin, and seeds a chart of accounts. It prompts for the admin password on a terminal. The quick start runs the Community Edition (`AO_EDITION=community`). Then open **http://localhost:3000**.

For a scripted install, pass the password in; it is never written to `.env`:

```bash
AO_LOCAL_ADMIN_EMAIL=you@example.com AO_LOCAL_ADMIN_PASSWORD='choose-a-strong-one' make selfhost
```

Configuration lives in [.env.example](.env.example), the annotated reference for the main variables. Names you will meet first (values come from your own environment, never commit them):

| Variable(s) | Purpose |
|---|---|
| `AO_EDITION` | Community versus enterprise application surfaces. |
| `AO_AUTH_MODE` | `local` admin login or `keycloak` OIDC. |
| `AO_LOCAL_ADMIN_EMAIL`, `AO_LOCAL_ADMIN_UC_UID`, `AO_LOCAL_ADMIN_PASSWORD_HASH`, `AO_LOCAL_AUTH_SECRET` | Local admin identity, password verifier and signing secret. |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `DATABASE_URL` | Database initialization and runtime connection. |
| `KEYCLOAK_REALM_URL`, `KEYCLOAK_CLIENT_ID`, `KEYCLOAK_CLIENT_SECRET` | SSO realm and client, only in `keycloak` mode. |
| `GARAGE_S3_ENDPOINT`, `GARAGE_S3_ACCESS_KEY`, `GARAGE_S3_SECRET_KEY` | Object storage for document uploads. |
| `LLM_ENDPOINT_URL`, `LLM_MODEL`, `LLM_API_KEY` | Optional receipt/vision model route. |
| `ACCTOPS_SERVICE_TOKENS` | Scoped service tokens for worker agents; set in the environment as a JSON map, not in [.env.example](.env.example) (see [app/auth.py](app/auth.py)). |

`AO_LOCAL_ADMIN_PASSWORD` is read by the bootstrap script only, to produce the stored hash; it is not part of [.env.example](.env.example).

Optional Compose profiles add services on demand: `embeddings` (Infinity, tax-knowledge search), `graph` (FalkorDB agent-memory projection) and `sentinel` (scheduled workspace checks). Lifecycle helpers: `make selfhost-logs`, `make selfhost-down`, `make selfhost-up`.

The quick start runs the app as a least-privilege database role. Ports bind to loopback by default. Before sharing a deployment, add TLS, backups and your own secret management; see DEPLOY.md and [docs/SELFHOST.md](docs/SELFHOST.md).

## Multi-user and multi-tenant

- A **workspace** is the authorization and data-isolation boundary; **entities** (legal entities) live inside a workspace and carry their own chart of accounts, postings and hash chain ([app/workspace_session.py](app/workspace_session.py), DEPLOY.md).
- People join a workspace with a **membership and a role**: viewer, client user, bookkeeper, accountant, admin and owner are separate ranks, and bookkeeper proposals queue for review instead of auto-posting ([docs/roles.md](docs/roles.md), [app/tenancy.py](app/tenancy.py)).
- Accounting rows live in a shared PostgreSQL schema; each request sets a per-transaction workspace context and **row-level security** policies enforce it ([app/workspace_session.py](app/workspace_session.py), [migrations/tenant/versions/0005_rls_and_runtime_grants.py](migrations/tenant/versions/0005_rls_and_runtime_grants.py), FORCE RLS in [migrations/tenant/versions/0027_sentinel_check_state.py](migrations/tenant/versions/0027_sentinel_check_state.py)).
- Agents act through personal access tokens that obey their owner's memberships, or through service tokens that can restrict workspace ids, entity ids and effective role ([app/api/personal_access_tokens.py](app/api/personal_access_tokens.py), [app/agent_tool_policy.py](app/agent_tool_policy.py)).
- A database superuser, or the owner role used for migrations, can bypass row policies (DEPLOY.md).

## Hosted version

Hosted by Magic Unicorn at [https://unicorncommander.ai](https://unicorncommander.ai).

## Contributing and security

Read [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) before opening a pull request. Contributions use the Developer Certificate of Origin: sign every commit with `git commit -s`. Use synthetic data in examples and tests. CI runs `ruff check tests scripts` and `pytest` (see the [CI workflow](.forgejo/workflows/ci.yml)); locally, `make test-fast` is the quick subset.

Report security vulnerabilities privately following [SECURITY.md](SECURITY.md). Never include real secrets or financial data in issues.

## Licence

Accounting-Ops is licensed under the [Apache License 2.0](LICENSE). You can use, change and redistribute it, including commercially, under its terms. Copyright 2026 Magic Unicorn Unconventional Technology & Stuff Inc. ([NOTICE](NOTICE)). "Magic Unicorn" and "Unicorn Commander" are trademarks; see [TRADEMARKS.md](TRADEMARKS.md). PyMuPDF is licensed AGPL-3.0; using it brings its terms.
