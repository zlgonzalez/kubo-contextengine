"""Configuration settings for Kubo Context Engine."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-driven settings for PostgreSQL/AGE, LanceDB, Lakekeeper, AI Gateway, and OIDC."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # PostgreSQL + Apache AGE
    pg_rw_dsn: str = Field(
        default="postgresql://postgres:postgres@localhost:5432/context_engine",
        alias="PG_RW_DSN",
    )
    pg_ro_dsn: str = Field(
        default="postgresql://context_engine_ro:context_engine_ro@localhost:5432/context_engine",
        alias="PG_RO_DSN",
    )
    age_graph_name: str = Field(default="context_graph", alias="AGE_GRAPH_NAME")

    # Lakekeeper Iceberg REST Catalog & S3/MinIO
    lakekeeper_uri: str = Field(default="http://localhost:8181/catalog", alias="LAKEKEEPER_URI")
    lakekeeper_warehouse: str = Field(default="lakehouse", alias="LAKEKEEPER_WAREHOUSE")
    s3_endpoint: str = Field(default="http://localhost:9000", alias="S3_ENDPOINT")
    s3_region: str = Field(default="us-east-1", alias="S3_REGION")
    aws_access_key_id: str = Field(default="minioadmin", alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: str = Field(default="minioadmin", alias="AWS_SECRET_ACCESS_KEY")

    # LanceDB
    lancedb_uri: str = Field(default="s3://lancedb/context_engine", alias="LANCEDB_URI")
    lancedb_table_name: str = Field(default="context_chunks", alias="LANCEDB_TABLE_NAME")

    # LiteLLM-compatible AI Gateway (FR-055, FR-056, FR-057)
    ai_gateway_base_url: str = Field(default="http://localhost:4000/v1", alias="AI_GATEWAY_BASE_URL")
    ai_gateway_api_key: str = Field(default="", alias="AI_GATEWAY_API_KEY")
    extraction_model: str = Field(default="gpt-4o-mini", alias="EXTRACTION_MODEL")
    embedding_model: str = Field(default="text-embedding-3-small", alias="EMBEDDING_MODEL")
    linkage_embedding_model: str = Field(
        default="text-embedding-3-small", alias="LINKAGE_EMBEDDING_MODEL"
    )
    ai_gateway_timeout_s: float = Field(default=30.0, alias="AI_GATEWAY_TIMEOUT_S")
    ai_gateway_max_retries: int = Field(default=3, alias="AI_GATEWAY_MAX_RETRIES")

    # OIDC / JWT Verified User Auth (FR-058)
    oidc_jwks_url: str = Field(default="", alias="OIDC_JWKS_URL")
    oidc_issuer: str = Field(default="", alias="OIDC_ISSUER")
    oidc_audience: str = Field(default="", alias="OIDC_AUDIENCE")

    # Query Guardrails & Limits (FR-047)
    query_statement_timeout_ms: int = Field(default=3000, alias="QUERY_STATEMENT_TIMEOUT_MS")
    query_max_hops: int = Field(default=4, alias="QUERY_MAX_HOPS")
    query_max_results: int = Field(default=100, alias="QUERY_MAX_RESULTS")
    query_max_token_budget: int = Field(default=16000, alias="QUERY_MAX_TOKEN_BUDGET")
    query_allow_raw_cypher: bool = Field(default=False, alias="QUERY_ALLOW_RAW_CYPHER")
    query_rate_limit_per_min: int = Field(default=120, alias="QUERY_RATE_LIMIT_PER_MIN")
    query_cache_ttl_s: int = Field(default=30, alias="QUERY_CACHE_TTL_S")
