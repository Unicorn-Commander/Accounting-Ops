"""Provision a new tenant: CREATE SCHEMA + run tenant migrations + INSERT registry row.

Two-phase. In-process CREATE SCHEMA + INSERT; subprocess `alembic upgrade head`
against the new schema (so Alembic owns its own event loop + transactions).

Usage:
    python -m scripts.provision_tenant <tenant_uuid> "Display Name" [--slug=auto] [--hipaa]

Or programmatically:
    from scripts.provision_tenant import provision_tenant
    await provision_tenant(engine, uuid.UUID("..."), "Magic Unicorn Inc")
"""
from __future__ import annotations

import argparse
import asyncio
import re
import subprocess
import sys
import uuid
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# Insert project root into path so we can import app.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import engine as default_engine  # noqa: E402
from app.tenant_session import schema_for_tenant  # noqa: E402


def slugify(display_name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")
    return s[:96] or "tenant"


async def create_tenant_record(
    engine: AsyncEngine,
    tenant_id: uuid.UUID,
    display_name: str,
    slug: str,
    hipaa_protected: bool = False,
) -> str:
    """Phase A: CREATE SCHEMA + insert tenant registry row. Idempotent."""
    schema = schema_for_tenant(str(tenant_id))
    subgraph = f"tenant_{str(tenant_id).replace('-', '_')}"
    bucket = f"accounting-ops-{tenant_id}"

    async with engine.begin() as conn:
        # CREATE SCHEMA is idempotent
        await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        # Insert tenant row using parameterized query (no SQL injection)
        await conn.execute(
            text(
                """
                INSERT INTO public.tenant (
                    id, slug, display_name, postgres_schema,
                    falkordb_subgraph, garage_bucket, hipaa_protected, status
                )
                VALUES (
                    :id, :slug, :display_name, :schema,
                    :subgraph, :bucket, :hipaa, 'provisioning'
                )
                ON CONFLICT (id) DO UPDATE
                SET display_name = EXCLUDED.display_name,
                    hipaa_protected = EXCLUDED.hipaa_protected
                """
            ),
            {
                "id": str(tenant_id),
                "slug": slug,
                "display_name": display_name,
                "schema": schema,
                "subgraph": subgraph,
                "bucket": bucket,
                "hipaa": hipaa_protected,
            },
        )
    return schema


def run_alembic_upgrade(schema: str) -> None:
    """Phase B: spawn `alembic -c alembic-tenant.ini -x tenant=<schema> upgrade head`."""
    project_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            "alembic",
            "-c",
            "alembic-tenant.ini",
            "-x",
            f"tenant={schema}",
            "upgrade",
            "head",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=project_root,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"alembic upgrade failed for {schema}:\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )


async def mark_tenant_active(engine: AsyncEngine, tenant_id: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE public.tenant SET status = 'active' WHERE id = :id"),
            {"id": str(tenant_id)},
        )


async def provision_tenant(
    engine: AsyncEngine,
    tenant_id: uuid.UUID,
    display_name: str,
    *,
    slug: str | None = None,
    hipaa_protected: bool = False,
) -> str:
    """End-to-end tenant provisioning. Returns the schema name."""
    slug = slug or slugify(display_name)
    schema = await create_tenant_record(
        engine, tenant_id, display_name, slug, hipaa_protected
    )
    # Subprocess so Alembic owns its own event loop + transactions.
    # Run in thread to keep our event loop free.
    await asyncio.to_thread(run_alembic_upgrade, schema)
    await mark_tenant_active(engine, tenant_id)
    return schema


async def upgrade_all_tenants(engine: AsyncEngine) -> list[tuple[str, bool]]:
    """Run `alembic upgrade head` against every active tenant. Sequential.

    Returns list of (schema, success) tuples.
    """
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT postgres_schema FROM public.tenant WHERE status = 'active'")
            )
        ).all()
    results: list[tuple[str, bool]] = []
    for (schema,) in rows:
        try:
            await asyncio.to_thread(run_alembic_upgrade, schema)
            results.append((schema, True))
        except Exception as exc:
            print(f"FAILED {schema}: {exc}", file=sys.stderr)
            results.append((schema, False))
    return results


async def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="Provision a new Accounting-Ops tenant")
    parser.add_argument("tenant_id", help="UUID for the new tenant (will be generated if 'new')")
    parser.add_argument("display_name", help="Human-readable tenant name")
    parser.add_argument("--slug", help="URL slug (auto-derived from display_name if omitted)")
    parser.add_argument(
        "--hipaa", action="store_true", help="Mark tenant as HIPAA-protected"
    )
    args = parser.parse_args()

    if args.tenant_id == "new":
        tid = uuid.uuid4()
    else:
        tid = uuid.UUID(args.tenant_id)

    schema = await provision_tenant(
        default_engine,
        tid,
        args.display_name,
        slug=args.slug,
        hipaa_protected=args.hipaa,
    )
    print(f"provisioned tenant {tid} ({args.display_name}) -> {schema}")


if __name__ == "__main__":
    asyncio.run(_cli_main())
