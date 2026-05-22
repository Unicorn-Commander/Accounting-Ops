# Workspace + Entity + User Model

The three-level isolation model that supersedes the original "tenant" terminology.

## Levels

### 1. Workspace (customer/org)
The unit of billing + hard isolation. One customer of Accounting-Ops = one workspace.

Examples:
- "Aaron Stransky" (Aaron's own workspace, contains all his entities)
- "Smith & Co Law Firm" (a future customer)
- "Acme Federal Contractor LLC" (a future customer)

Implementation: each workspace gets its own Postgres schema (`accounting_ops_<workspace_uuid>`), FalkorDB subgraph (`workspace_<workspace_uuid>`), and Garage bucket. Cross-workspace data leakage is a SQL impossibility — the schema boundary makes it physically impossible.

### 2. Entity (legal entity within a workspace)
The unit of bookkeeping. One legal entity = one set of books.

Examples within Aaron's workspace:
- Magic Unicorn Unconventional Technology & Stuff Inc. (C-Corp)
- Aaron Stransky personal
- Partner venture
- Partner venture

Examples within a hypothetical law-firm workspace:
- Smith & Co Law PLLC
- Smith Trust IOLTA (separate book per trust account rules)
- John Smith personal

Implementation: an `entity` table inside each workspace schema. Tables that should be entity-scoped (journal_entry, approval_queue, compliance_rule, agent_session, decision_audit, activity_event, recon_link, receipt, connector_state) have an `entity_id` column. Tables that are workspace-shared (vendor, counterparty, fx_rate) do NOT have entity_id.

### 3. User (human)
The unit of auth. A human with login credentials. Users can belong to multiple workspaces with different roles per workspace.

Examples:
- Aaron — owner of his own workspace, possibly viewer on a customer workspace if he consults
- Aaron's CPA — viewer or accountant on Aaron's workspace, plus owner on their own
- A future hire — accountant on Aaron's workspace

Implementation: `public.user_account` with `uc_uid` from Keycloak. `public.workspace_membership` joins (user, workspace) with a role + optional entity_scope.

### 3b. Agent identity (non-human caller)
A non-human caller. Either a Brigade-owned agent or a third-party agent integrating via MCP/A2A.

Implementation: `public.agent_identity` with stable `agent_id` (used in OAuth `act` claim per RFC 8693). An agent always acts ON BEHALF OF a human user, which the JWT carries via the `act` claim chain.

## Roles per workspace

Hierarchy (higher inherits lower):
- `owner` — full control + billing + invite/remove members
- `admin` — full control minus billing
- `accountant` — read-write on books, can approve, can't change rules/billing
- `viewer` — read-only (CPA-handoff role)

Plus the optional `entity_scope` column on workspace_membership: if set, the role applies only to those specific entities within the workspace (CPA scoped to one entity, e.g.).

Agent identities don't have workspace roles. They authenticate via OBO (RFC 8693), inheriting the delegating user's permissions, scoped by their own OAuth client's allowed scopes.

## Isolation tiers (per workspace)

| Tier | Architecture | When to use | Cost shape |
|---|---|---|---|
| **shared** (default) | One Postgres + one FalkorDB + one Garage. Workspace-schema isolation. | 99% of workspaces. Solo founders, SMBs, professionals. | ~$0 marginal per workspace |
| **premium** | Dedicated Postgres database per workspace (still one Postgres instance). | Customers wanting "physical isolation" promise without paying for compute. | ~$5/mo extra |
| **enterprise** | Dedicated Postgres instance + dedicated compute (per-workspace docker stack). | HIPAA-strict healthcare. Federal contractors. Customers who literally can't share infra. | ~$50/mo extra, manual provisioning |

Application code is identical across all three. A workspace can graduate up tiers by migrating its schema + data — no code change needed.

## URL pattern

```
/api/workspaces/{workspace_id}/entities/{entity_id}/...     # entity-scoped operations
/api/workspaces/{workspace_id}/consolidated/...             # workspace-level (owner/admin only)
/api/workspaces/{workspace_id}/members                      # workspace administration
/api/me                                                     # caller identity
```

MCP tools accept `(workspace_id, entity_id, ...)` for entity-scoped operations and `(workspace_id, ...)` for workspace-level consolidated views.

## Code surface

- `migrations/public/versions/0001_public_initial.py` — workspace + user_account + workspace_membership + agent_identity tables
- `migrations/tenant/versions/0001_tenant_initial.py` — entity table + accounting tables with entity_id columns
- `app/workspace_session.py` — workspace_session() + entity_session() async context managers
- `app/falkordb.py` — FalkorDB client scoped to workspace subgraph, entity_id property on every node
- `app/tenancy.py` — resolve_workspace() + resolve_entity() FastAPI deps + require_role()
- `app/api/tools.py` — HTTP routes at /api/workspaces/{workspace_id}/entities/{entity_id}/...
- `app/tools/*.py` — tool function signatures all take (workspace_id, entity_id, ...) as first args
- `scripts/provision_workspace.py` — workspace provisioning with optional entity seeding

## Migration from old "tenant" naming

Backwards-compat shims:
- `app.workspace_session.schema_for_tenant` is an alias for `schema_for_workspace`
- `app.falkordb.subgraph_for_tenant` is an alias for `subgraph_for_workspace`
- `app.tenancy.resolve_tenant` still works for legacy callers; raises a deprecation hint in the error message
- `TenantContext` dataclass still exists alongside `WorkspaceContext` + `EntityContext`

These shims will be removed in v0.2.
