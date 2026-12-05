"""FastAPI read-only HTTP/JSON API mirroring the MCP agent tools (FR-049, FR-058)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from contextengine.acl.auth import AuthError, OIDCVerifier, VerifiedPrincipal
from contextengine.query.service import QueryError, QueryService


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    source_types: list[str] | None = Field(default=None, max_length=50)
    entity_ids: list[str] | None = Field(default=None, max_length=50)
    entity_type: str | None = Field(default=None, max_length=128)
    owner: str | None = Field(default=None, max_length=256)
    time_from: str | None = Field(default=None, max_length=64)
    time_to: str | None = Field(default=None, max_length=64)
    view: str = "resolved"
    limit: int = Field(default=10, ge=1, le=50)
    cursor: str | None = Field(default=None, max_length=128)


class EntitySearchRequest(BaseModel):
    query: str | None = Field(default=None, max_length=500)
    entity_type: str | None = Field(default=None, max_length=128)
    key: str | None = Field(default=None, max_length=256)
    filters: dict[str, Any] | None = None
    view: str = "resolved"
    limit: int = Field(default=10, ge=1, le=50)


class NeighborsRequest(BaseModel):
    entity_id: str = Field(min_length=1, max_length=256)
    relationship_types: list[str] | None = Field(default=None, max_length=50)
    direction: str = "both"
    include_mentions: bool = False
    max_hops: int = 1
    view: str = "resolved"
    limit: int = 25


class PathsRequest(BaseModel):
    from_entity_id: str = Field(min_length=1, max_length=256)
    to_entity_id: str = Field(min_length=1, max_length=256)
    relationship_types: list[str] | None = Field(default=None, max_length=50)
    include_mentions: bool = False
    max_hops: int = 3
    view: str = "resolved"
    limit: int = 5


class ContextRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    seed_entity_ids: list[str] | None = Field(default=None, max_length=50)
    view: str = "resolved"
    max_hops: int = Field(default=2, ge=1, le=3)
    token_budget: int = 4000


class GraphQueryRequest(BaseModel):
    template: str | None = Field(default=None, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    view: str = "resolved"
    limit: int = 50
    raw_query: str | None = Field(default=None, max_length=4000)


_ERROR_STATUS_MAP: dict[str, int] = {
    "FORBIDDEN": 403,
    "LIMIT_EXCEEDED": 429,
    "TIMEOUT": 504,
    "UNKNOWN_ENTITY_TYPE": 400,
    "INVALID_QUERY": 400,
    "AMBIGUOUS_ENTITY": 400,
}


def create_http_app(
    service: QueryService,
    verifier: OIDCVerifier,
    *,
    closeables: list[Any] | None = None,
    lifespan_contexts: list[Callable[[], Any]] | None = None,
) -> FastAPI:
    """Create the read-only FastAPI application enforcing OIDC Bearer JWTs on /v1/*."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            async with AsyncExitStack() as stack:
                for ctx_factory in lifespan_contexts or []:
                    await stack.enter_async_context(ctx_factory())
                yield
        finally:
            # Close sync resources AFTER AsyncExitStack stops active MCP sessions (SYS-05)
            seen_ids: set[int] = set()
            targets: list[Any] = [*(closeables or []), service.store, service.lancedb]
            if service.gateway is not None:
                targets.append(service.gateway)
            for res in targets:
                if id(res) in seen_ids:
                    continue
                seen_ids.add(id(res))
                close_fn = getattr(res, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

    is_dev = service.settings.env.lower() == "dev"
    app = FastAPI(
        title="Kubo Context Engine Query API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if is_dev else None,
        redoc_url="/redoc" if is_dev else None,
        openapi_url="/openapi.json" if is_dev else None,
    )

    @app.exception_handler(AuthError)
    async def _handle_auth_error(_request: Request, _exc: AuthError) -> JSONResponse:
        return JSONResponse(
            status_code=401,
            content={"error": {"code": "FORBIDDEN", "message": "Authentication required"}},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(QueryError)
    async def _handle_query_error(_request: Request, exc: QueryError) -> JSONResponse:
        status = _ERROR_STATUS_MAP.get(exc.code, 400)
        return JSONResponse(status_code=status, content=exc.to_dict())

    def require_principal(authorization: str | None = Header(default=None)) -> VerifiedPrincipal:
        return verifier.verify_bearer_header(authorization)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        checks: dict[str, str] = {"store": "ok", "lancedb": "ok"}
        pg_db = getattr(service.store, "db", None)
        if pg_db is not None and hasattr(pg_db, "ro_connection"):
            try:
                import anyio

                def _probe_pg() -> None:
                    with pg_db.ro_connection() as conn, conn.cursor() as cur:
                        cur.execute("SELECT 1")

                await anyio.to_thread.run_sync(_probe_pg)
            except Exception:
                checks["store"] = "error"
                return JSONResponse(status_code=503, content={"status": "degraded", "checks": checks})
        return JSONResponse(status_code=200, content={"status": "ok", "checks": checks})

    @app.get("/metrics")
    async def metrics(authorization: str | None = Header(default=None)) -> Response:
        if service.settings.metrics_auth_required:
            import anyio

            await anyio.to_thread.run_sync(verifier.verify_bearer_header, authorization)
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/v1/ontology")
    def get_ontology(principal: VerifiedPrincipal = Depends(require_principal)) -> dict[str, Any]:
        return service.describe_ontology(principal=principal).to_dict()

    @app.post("/v1/search")
    def post_search(
        body: SearchRequest, principal: VerifiedPrincipal = Depends(require_principal)
    ) -> dict[str, Any]:
        return service.search_context(principal=principal, **body.model_dump()).to_dict()

    @app.post("/v1/entities/search")
    def post_entities_search(
        body: EntitySearchRequest, principal: VerifiedPrincipal = Depends(require_principal)
    ) -> dict[str, Any]:
        return service.find_entities(principal=principal, **body.model_dump()).to_dict()

    @app.get("/v1/entities/{entity_id}")
    def get_entity(
        entity_id: str,
        view: str = "resolved",
        mentions_limit: int = 10,
        principal: VerifiedPrincipal = Depends(require_principal),
    ) -> dict[str, Any]:
        if mentions_limit < 1 or mentions_limit > 50:
            raise QueryError(
                "INVALID_QUERY",
                f"mentions_limit={mentions_limit} must be between 1 and 50",
            )
        return service.get_entity(
            principal=principal, entity_id=entity_id, view=view, mentions_limit=mentions_limit
        ).to_dict()

    @app.post("/v1/graph/neighbors")
    def post_neighbors(
        body: NeighborsRequest, principal: VerifiedPrincipal = Depends(require_principal)
    ) -> dict[str, Any]:
        return service.neighbors(principal=principal, **body.model_dump()).to_dict()

    @app.post("/v1/graph/paths")
    def post_paths(
        body: PathsRequest, principal: VerifiedPrincipal = Depends(require_principal)
    ) -> dict[str, Any]:
        return service.find_paths(principal=principal, **body.model_dump()).to_dict()

    @app.post("/v1/context")
    def post_context(
        body: ContextRequest, principal: VerifiedPrincipal = Depends(require_principal)
    ) -> dict[str, Any]:
        return service.get_context(principal=principal, **body.model_dump()).to_dict()

    @app.post("/v1/graph/query")
    def post_graph_query(
        body: GraphQueryRequest, principal: VerifiedPrincipal = Depends(require_principal)
    ) -> dict[str, Any]:
        return service.run_graph_query(principal=principal, **body.model_dump()).to_dict()

    @app.get("/v1/provenance/{target_kind}/{target_id}")
    def get_provenance(
        target_kind: str,
        target_id: str,
        principal: VerifiedPrincipal = Depends(require_principal),
    ) -> dict[str, Any]:
        return service.explain_provenance(
            principal=principal, target_id=target_id, target_kind=target_kind
        ).to_dict()

    return app
