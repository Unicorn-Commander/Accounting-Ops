from functools import lru_cache
import os

from pydantic import BaseModel


class Settings(BaseModel):
    app_name: str = "Accounting-Ops"
    public_base_url: str = "https://accounting.example.com"
    database_url: str = "postgresql+asyncpg://accounting_ops:accounting_ops@localhost/accounting_ops"

    keycloak_realm_url: str = "https://auth.unicorncommander.ai/realms/uchub"
    keycloak_client_id: str = "accounting-ops-app"
    keycloak_client_secret: str | None = None

    falkordb_host: str = "198.51.100.10"
    falkordb_port: int = 6379
    garage_s3_endpoint: str = "http://garage:3900"
    garage_bucket_prefix: str = "accounting-ops"

    otel_exporter_otlp_endpoint: str | None = None
    otel_service_name: str = "accounting-ops"

    qwen_local_url: str = "http://gpu-node-1:8000/v1"
    qwen_vlm_url: str = "http://gpu-node-1:8087/v1"
    # Default workspace+entity for single-tenant test deployments; production
    # always resolves these per-request from JWT/path.
    default_workspace_id: str | None = None
    default_entity_id: str | None = None


@lru_cache
def get_settings() -> Settings:
    defaults = Settings()
    return Settings(
        public_base_url=os.getenv("PUBLIC_BASE_URL", defaults.public_base_url),
        database_url=os.getenv("DATABASE_URL", defaults.database_url),
        keycloak_realm_url=os.getenv("KEYCLOAK_REALM_URL", defaults.keycloak_realm_url),
        keycloak_client_id=os.getenv("KEYCLOAK_CLIENT_ID", defaults.keycloak_client_id),
        keycloak_client_secret=os.getenv("KEYCLOAK_CLIENT_SECRET"),
        falkordb_host=os.getenv("FALKORDB_HOST", defaults.falkordb_host),
        falkordb_port=int(os.getenv("FALKORDB_PORT", str(defaults.falkordb_port))),
        garage_s3_endpoint=os.getenv("GARAGE_S3_ENDPOINT", defaults.garage_s3_endpoint),
        garage_bucket_prefix=os.getenv("GARAGE_BUCKET_PREFIX", defaults.garage_bucket_prefix),
        otel_exporter_otlp_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"),
        otel_service_name=os.getenv("OTEL_SERVICE_NAME", defaults.otel_service_name),
        qwen_local_url=os.getenv("QWEN_LOCAL_URL", defaults.qwen_local_url),
        qwen_vlm_url=os.getenv("QWEN_VLM_URL", defaults.qwen_vlm_url),
        default_workspace_id=os.getenv("DEFAULT_WORKSPACE_ID") or os.getenv("TENANT_ID"),
        default_entity_id=os.getenv("DEFAULT_ENTITY_ID"),
    )
