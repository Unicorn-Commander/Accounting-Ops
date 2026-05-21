# Per-Tenant Schema Implementation Notes

Synthesized from research swarm 2026-05-21. Reference for the migration to per-tenant schemas.

## Decision

Schema-per-tenant. `tenant` registry in `public`. Each tenant gets `accounting_ops_<uuid_underscored>` schema with all tenant-scoped tables + own `alembic_version`.

## Key patterns

1. **Models define `schema=None`** — never hardcode schemas on tables.
2. **Single global AsyncEngine** + per-request session with `SET LOCAL search_path = "<tenant>", public` inside transaction.
3. **`SET LOCAL` auto-resets at COMMIT/ROLLBACK** — no pool bleed, no DISCARD ALL needed.
4. **`schema_translate_map` reserved** for read-only cross-tenant consolidation overlay only (has compiled-cache interaction issues per SQLA #5004).
5. **Alembic env.py runs schemaless** with `-x tenant=<schema>` arg. `version_table_schema=current_tenant` puts alembic_version inside each tenant schema.
6. **Provision is two-phase**: in-process `CREATE SCHEMA` + tenant INSERT; subprocess `alembic upgrade head`. Don't combine.
7. **Cross-tenant reads** use UNION ALL with schema-qualified Tables, NOT FDWs, NOT schema_translate_map looping.

## Anti-patterns (do NOT do)

1. `connect` event listener with tenant closure — fires once per connection, sticks until close, cross-tenant leak
2. `SET search_path` without `LOCAL` — persists on pooled connection
3. Per-tenant engines (`{tid: AsyncEngine}`) — multiplies pool slots by N
4. `schema_translate_map` rotating across many keys per session — hits SQLA #5004 cache bug
5. Alembic autogenerate against a real tenant — use a dedicated `accounting_ops_template` schema
6. `alembic_version` in `public` — can't tell if tenant is on head
7. In-process Alembic during a web request — catalog locks, half-migrated tenants if timeout
8. Forgetting `public` in search_path — shared lookups (currencies, etc.) break

## When this model breaks down

- Beyond ~2,000 tenants: operational toil from N-loop migrations dominates
- More than 2 migrations/week: same
- Flip point: schema-based sharding via Citus 12, or split clusters

For Magic Unicorn's expected scale (dozens of tenants, monthly migrations), schema-per-tenant is correct.

## Reference implementation

Full code lifted into:
- `app/db.py` — global engine, no per-tenant pinning
- `app/db/tenant_session.py` — `tenant_session(tenant_id)` context manager
- `migrations/env.py` — `-x tenant=<schema>` mode
- `scripts/provision_tenant.py` — Python (replaces shell script, no SQL injection risk)
