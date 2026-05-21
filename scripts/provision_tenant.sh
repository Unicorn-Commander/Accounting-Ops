#!/usr/bin/env bash
set -euo pipefail

TENANT_ID="${1:?usage: scripts/provision_tenant.sh <tenant_uuid> <display_name>}"
DISPLAY_NAME="${2:?usage: scripts/provision_tenant.sh <tenant_uuid> <display_name>}"
SLUG="$(echo "$DISPLAY_NAME" | tr '[:upper:] ' '[:lower:]-' | tr -cd 'a-z0-9-')"
SCHEMA="accounting_ops_${TENANT_ID//-/_}"
BUCKET="accounting-ops-${TENANT_ID}"
SUBGRAPH="tenant_${TENANT_ID//-/_}"

psql "${DATABASE_URL_SYNC:-postgresql://accounting_ops:${POSTGRES_PASSWORD}@localhost:5432/accounting_ops}" <<SQL
INSERT INTO tenant (id, slug, display_name, postgres_schema, falkordb_subgraph, garage_bucket)
VALUES ('$TENANT_ID', '$SLUG', '$DISPLAY_NAME', '$SCHEMA', '$SUBGRAPH', '$BUCKET')
ON CONFLICT (slug) DO UPDATE SET display_name = EXCLUDED.display_name;
CREATE SCHEMA IF NOT EXISTS "$SCHEMA";
SQL

echo "provisioned tenant $TENANT_ID ($DISPLAY_NAME)"
