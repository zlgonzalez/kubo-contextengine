"""Pydantic Settings configuration for the Kubo Context Engine."""

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlparse

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = ".env" if os.environ.get("CONTEXTENGINE_ENV", "").lower() == "dev" else None
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "postgres", "lakekeeper", "minio", "litellm"})


def _is_loopback_or_internal(host: str | None) -> bool:
    if not host:
        return True
    h = host.lower().strip("[]")
    return h in _LOOPBACK_HOSTS or h.endswith(".local") or h.endswith(".internal")


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables (optional .env only when CONTEXTENGINE_ENV=dev)."""

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    env: str = Field(default="prod", alias="CONTEXTENGINE_ENV")

    # PostgreSQL 16 + Apache AGE (no hardcoded default passwords; supplied via env / secret manager)
    pg_rw_dsn: SecretStr | None = Field(default=None, alias="PG_RW_DSN")
    pg_ro_dsn: SecretStr | None = Field(default=None, alias="PG_RO_DSN")
    age_graph_name: str = Field(default="context_graph", alias="AGE_GRAPH_NAME")

    # Iceberg / Lakekeeper & MinIO / S3
    lakekeeper_uri: str = Field(default="http://localhost:8181/catalog", alias="LAKEKEEPER_URI")
    lakekeeper_warehouse: str = Field(default="lakehouse", alias="LAKEKEEPER_WAREHOUSE")
    s3_endpoint: str = Field(default="http://localhost:9000", alias="S3_ENDPOINT")
    aws_access_key_id: SecretStr | None = Field(default=None, alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: SecretStr | None = Field(default=None, alias="AWS_SECRET_ACCESS_KEY")
    aws_session_token: SecretStr | None = Field(default=None, alias="AWS_SESSION_TOKEN")
    aws_region: str = Field(default="us-east-1", alias="AWS_REGION")

    # LanceDB (unstructured chunks & vectors) & CocoIndex incremental state
    lancedb_uri: str = Field(default="s3://lancedb/context_engine", alias="LANCEDB_URI")
    cocoindex_db_path: str = Field(default=".cocoindex/state.db", alias="COCOINDEX_DB_PATH")

    # LiteLLM-backed AI Gateway (OpenAI-compatible)
    ai_gateway_base_url: str = Field(
        default="http://localhost:4000/v1", alias="AI_GATEWAY_BASE_URL"
    )
    ai_gateway_api_key: SecretStr | None = Field(default=None, alias="AI_GATEWAY_API_KEY")
    extraction_model: str = Field(default="context-engine-extract", alias="EXTRACTION_MODEL")
    embedding_model: str = Field(default="context-engine-embed", alias="EMBEDDING_MODEL")
    linkage_embedding_model: str = Field(default="context-engine-embed", alias="LINKAGE_EMBEDDING_MODEL")
    ai_gateway_timeout_s: float = Field(default=30.0, ge=1.0, le=120.0, alias="AI_GATEWAY_TIMEOUT_S")
    ai_gateway_max_retries: int = Field(default=3, ge=0, le=10, alias="AI_GATEWAY_MAX_RETRIES")

    # OIDC / End-User Auth (FR-058)
    oidc_issuer: str = Field(default="", alias="OIDC_ISSUER")
    oidc_audience: str = Field(default="kubo-contextengine", alias="OIDC_AUDIENCE")
    oidc_jwks_url: str = Field(default="", alias="OIDC_JWKS_URL")
    oidc_require_email_verified: bool = Field(default=True, alias="OIDC_REQUIRE_EMAIL_VERIFIED")
    oidc_allowed_domains: list[str] = Field(default_factory=list, alias="OIDC_ALLOWED_DOMAINS")

    # Query Guardrails (FR-044, FR-047)
    query_max_hops: int = Field(default=4, ge=1, le=4, alias="QUERY_MAX_HOPS")
    query_max_results: int = Field(default=50, ge=1, le=200, alias="QUERY_MAX_RESULTS")
    query_max_token_budget: int = Field(default=16000, ge=256, le=64000, alias="QUERY_MAX_TOKEN_BUDGET")
    query_statement_timeout_ms: int = Field(default=5000, ge=100, le=30000, alias="QUERY_STATEMENT_TIMEOUT_MS")
    query_rate_limit_per_min: int = Field(default=120, ge=1, le=10000, alias="QUERY_RATE_LIMIT_PER_MIN")
    query_allow_raw_cypher: bool = Field(default=False, alias="QUERY_ALLOW_RAW_CYPHER")
    metrics_auth_required: bool = Field(default=False, alias="METRICS_AUTH_REQUIRED")
    allow_insecure_internal_http: bool = Field(default=False, alias="ALLOW_INSECURE_INTERNAL_HTTP")

    @model_validator(mode="after")
    def validate_remote_tls(self) -> Settings:
        """Enforce HTTPS on non-local endpoints and SSL on remote PostgreSQL DSNs (HYG-03)."""
        is_dev = self.env.lower() == "dev"
        for field_name in ("ai_gateway_base_url", "oidc_jwks_url", "lakekeeper_uri", "s3_endpoint"):
            url = getattr(self, field_name)
            if not url:
                continue
            parsed = urlparse(url)
            scheme = parsed.scheme.lower()
            if scheme not in {"http", "https"}:
                raise ValueError(f"{field_name} must use http:// or https:// scheme")
            host_ok = _is_loopback_or_internal(parsed.hostname) if (is_dev or self.allow_insecure_internal_http) else (parsed.hostname in {"localhost", "127.0.0.1", "::1"})
            if scheme == "http" and not host_ok:
                raise ValueError(f"{field_name} must use https:// for non-local endpoints (got {url!r})")

        if self.env.lower() != "dev":
            for dsn_field in ("pg_rw_dsn", "pg_ro_dsn"):
                secret_dsn = getattr(self, dsn_field)
                if secret_dsn is None:
                    continue
                dsn_str = secret_dsn.get_secret_value()
                parsed_dsn = urlparse(dsn_str)
                if parsed_dsn.hostname and not _is_loopback_or_internal(parsed_dsn.hostname):
                    sslmode = (parse_qs(parsed_dsn.query).get("sslmode") or [""])[0].lower()
                    if sslmode not in {"require", "verify-ca", "verify-full"}:
                        raise ValueError(
                            f"{dsn_field} must specify sslmode=require|verify-ca|verify-full "
                            "for remote PostgreSQL hosts outside dev"
                        )
        return self

    def lancedb_storage_options(self) -> dict[str, str]:
        """Build S3/MinIO storage_options when LANCEDB_URI targets s3://."""
        if not self.lancedb_uri.lower().startswith("s3://"):
            return {}
        opts: dict[str, str] = {"aws_region": self.aws_region}
        if self.s3_endpoint:
            opts["aws_endpoint"] = self.s3_endpoint
            if self.s3_endpoint.lower().startswith("http://"):
                opts["allow_http"] = "true"
        if self.aws_access_key_id is not None:
            opts["aws_access_key_id"] = self.aws_access_key_id.get_secret_value()
        if self.aws_secret_access_key is not None:
            opts["aws_secret_access_key"] = self.aws_secret_access_key.get_secret_value()
        if self.aws_session_token is not None:
            opts["aws_session_token"] = self.aws_session_token.get_secret_value()
        return opts
