"""FastAPI read-only HTTP/JSON API mirroring the MCP agent tools (FR-049, FR-058)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from contextengine.acl.auth import AuthError, OIDCVerifier, VerifiedPrincipal
from contextengine.query.service import QueryError, QueryService


class SearchRequest(BaseModel):
    query: str
    source_types: list[str] | None = None
    entity_ids: list[str] | None = None
    entity_type: str | None = None
    owner: str | None = None
    time_from: str | None = None
    time_to: str | None = None
    view: str = "resolved"
    limit: int = Field(default=10, ge=1, le=50)
    cursor: str | None = None


class EntitySearchRequest(BaseModel):
    query: str | None = None
    entity_type: str | None = None
    key: str | None = None
    filters: dict[str, Any] | None = None
    view: str = "resolved"
    limit: int = Field(default=10, ge=1, le=50)


class NeighborsRequest(BaseModel):
    entity_id: str
    relationship_types: list[str] | None = None
    direction: str = "both"
    include_mentions: bool = False
    max_hops: int = 1
    view: str = "resolved"
    limit: int = 25


class PathsRequest(BaseModel):
    from_entity_id: str
    to_entity_id: str
    relationship_types: list[str] | None = None
    include_mentions: bool = False
    max_hops: int = 3
    view: str = "resolved"
    limit: int = 5


class ContextRequest(BaseModel):
    question: str
    seed_entity_ids: list[str] | None = None
    view: str = "resolved"
    max_hops: int = 2
    token_budget: int = 4000


class GraphQueryRequest(BaseModel):
    template: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    view: str = "resolved"
    limit: int = 50
    raw_query: str | None = None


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
) -> FastAPI:
    """Create the read-only FastAPI application enforcing OIDC Bearer JWTs on /v1/*."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            targets: list[Any] = list(closeables or [])
            if service.gateway is not None:
                targets.append(service.gateway)
            targets.append(service.lancedb)
            for res in targets:
                close_fn = getattr(res, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

    app = FastAPI(title="Kubo Context Engine Query API", version="0.1.0", lifespan=lifespan)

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
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> Response:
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
