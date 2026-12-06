"""FastMCP server exposing all 9 read-only Context Engine agent query tools with per-request OIDC auth."""

from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from collections.abc import MutableMapping
from contextvars import ContextVar
from typing import Any

import anyio

from contextengine.acl.auth import AuthError, OIDCVerifier, VerifiedPrincipal
from contextengine.query.service import QueryError, QueryService

_REQUEST_PRINCIPAL: ContextVar[VerifiedPrincipal | None] = ContextVar(
    "contextengine_mcp_principal", default=None
)


class MCPAuthMiddleware:
    """ASGI middleware enforcing verified OIDC Bearer JWTs and per-session owner binding on /mcp (FR-058, SYS-C1)."""

    def __init__(self, app: Any, verifier: OIDCVerifier) -> None:
        self.app = app
        self.verifier = verifier
        self._session_lock = threading.Lock()
        self._session_owners: OrderedDict[str, str] = OrderedDict()

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self.app(scope, receive, send)
            return

        if scope_type not in {"http", "websocket"}:
            return

        raw_headers = list(scope.get("headers") or [])
        auth_headers = [
            v.decode("latin-1") for k, v in raw_headers if k.lower() == b"authorization"
        ]
        session_headers = [
            v.decode("latin-1").strip() for k, v in raw_headers if k.lower() == b"mcp-session-id"
        ]
        if len(session_headers) > 1:
            await self._reject(
                scope_type, send, 400, "INVALID_REQUEST", "Duplicate Mcp-Session-Id header"
            )
            return
        session_id = session_headers[0] if session_headers and session_headers[0] else None

        auth_header = auth_headers[0] if len(auth_headers) == 1 else None
        try:
            if len(auth_headers) != 1:
                raise AuthError("Missing or duplicate Authorization header")
            principal = await anyio.to_thread.run_sync(
                self.verifier.verify_bearer_header, auth_header
            )
        except AuthError:
            await self._reject(
                scope_type, send, 401, "FORBIDDEN", "Invalid or missing Bearer token", www_auth=True
            )
            return

        # Enforce mcp-session-id owner binding without awaiting inside _session_lock (SYS-C1/SEC-04)
        # Fail closed on unknown client-supplied session IDs; capture server-minted IDs from response headers.
        if session_id is not None:
            with self._session_lock:
                owner = self._session_owners.get(session_id)
                if owner is not None and owner == principal.user_id:
                    self._session_owners.move_to_end(session_id)
            if owner is None or owner != principal.user_id:
                await self._reject(
                    scope_type,
                    send,
                    403,
                    "FORBIDDEN",
                    "Invalid or unauthorized MCP session",
                )
                return

        async def _wrapped_send(message: MutableMapping[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                for k, v in message.get("headers") or ():
                    if k.lower() == b"mcp-session-id":
                        minted = v.decode("latin-1").strip()
                        if minted:
                            with self._session_lock:
                                while len(self._session_owners) >= 4096:
                                    self._session_owners.popitem(last=False)
                                self._session_owners[minted] = principal.user_id
            await send(message)

        token = _REQUEST_PRINCIPAL.set(principal)
        try:
            await self.app(scope, receive, _wrapped_send)
        finally:
            _REQUEST_PRINCIPAL.reset(token)

    @classmethod
    async def _reject(
        cls,
        scope_type: str,
        send: Any,
        status: int,
        code: str,
        message: str,
        *,
        www_auth: bool = False,
    ) -> None:
        if scope_type == "websocket":
            ws_code = 4401 if status == 401 else 4403 if status == 403 else 4400
            await send({"type": "websocket.close", "code": ws_code})
            return
        await cls._send_json_error(send, status, code, message, www_auth=www_auth)

    @staticmethod
    async def _send_json_error(
        send: Any, status: int, code: str, message: str, *, www_auth: bool = False
    ) -> None:
        body = json.dumps({"error": {"code": code, "message": message}}).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        if www_auth:
            headers.append((b"www-authenticate", b"Bearer"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})


class ContextEngineMCPServer:
    """Wraps QueryService as an MCP tool server (FastMCP-compatible + in-process test callable)."""

    def __init__(
        self,
        service: QueryService,
        default_principal: VerifiedPrincipal | None = None,
        verifier: OIDCVerifier | None = None,
        *,
        transport: str = "stdio",
    ) -> None:
        self.service = service
        self.default_principal = default_principal
        self.verifier = verifier
        self.transport = transport

    def _resolve_principal(
        self,
        principal: VerifiedPrincipal | None = None,
        bearer_token: str | None = None,
    ) -> VerifiedPrincipal | None:
        if principal is not None:
            return principal

        req_principal = _REQUEST_PRINCIPAL.get()
        if req_principal is not None:
            return req_principal

        if bearer_token is not None:
            if self.verifier is None:
                raise AuthError("OIDC verifier is not configured")
            header = bearer_token if bearer_token.lower().startswith("bearer ") else f"Bearer {bearer_token}"
            return self.verifier.verify_bearer_header(header)

        if self.transport == "stdio":
            env_token = os.environ.get("CONTEXTENGINE_AUTH_TOKEN")
            if env_token:
                if self.verifier is None:
                    raise AuthError("OIDC verifier is not configured")
                header = env_token if env_token.lower().startswith("bearer ") else f"Bearer {env_token}"
                return self.verifier.verify_bearer_header(header)
            return self.default_principal

        return None

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        principal: VerifiedPrincipal | None = None,
        bearer_token: str | None = None,
    ) -> dict[str, Any]:
        # Strip private/internal kwargs and reserved 'principal' from untrusted MCP tool arguments
        safe_args = {
            k: v
            for k, v in arguments.items()
            if not str(k).startswith("_") and k != "principal"
        }
        try:
            p = self._resolve_principal(principal=principal, bearer_token=bearer_token)
        except AuthError as exc:
            return QueryError("FORBIDDEN", str(exc)).to_dict()

        if p is None:
            return QueryError(
                "FORBIDDEN",
                "Verified end-user principal is required",
                hint="Provide a verified OIDC Bearer JWT in the Authorization header.",
            ).to_dict()

        try:
            if tool_name == "describe_ontology":
                return self.service.describe_ontology(principal=p).to_dict()
            if tool_name == "search_context":
                return self.service.search_context(principal=p, **safe_args).to_dict()
            if tool_name == "find_entities":
                return self.service.find_entities(principal=p, **safe_args).to_dict()
            if tool_name == "get_entity":
                return self.service.get_entity(principal=p, **safe_args).to_dict()
            if tool_name == "neighbors":
                return self.service.neighbors(principal=p, **safe_args).to_dict()
            if tool_name == "find_paths":
                return self.service.find_paths(principal=p, **safe_args).to_dict()
            if tool_name == "get_context":
                return self.service.get_context(principal=p, **safe_args).to_dict()
            if tool_name == "run_graph_query":
                return self.service.run_graph_query(principal=p, **safe_args).to_dict()
            if tool_name == "explain_provenance":
                return self.service.explain_provenance(principal=p, **safe_args).to_dict()
            return QueryError("INVALID_QUERY", f"Unknown MCP tool: {tool_name!r}").to_dict()
        except QueryError as exc:
            return exc.to_dict()

    async def _call_tool_async(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Offload synchronous QueryService execution to worker thread so asyncio loop stays responsive (SYS-C3)."""
        principal = _REQUEST_PRINCIPAL.get()
        return await anyio.to_thread.run_sync(
            lambda: self.call_tool(tool_name, arguments, principal=principal)
        )

    def build_fastmcp(
        self,
        *,
        streamable_http_path: str = "/",
        host: str = "127.0.0.1",
    ) -> Any:
        """Build a live FastMCP server instance with all 9 contracted async tools registered."""
        from mcp.server.fastmcp import FastMCP

        mcp: Any = FastMCP(
            "kubo-contextengine",
            stateless_http=self.transport == "http",
            host=host,
            streamable_http_path=streamable_http_path,
        )

        @mcp.tool()
        async def describe_ontology() -> dict[str, Any]:
            """Discover active entity types, relationship types, SAME_AS/MENTIONS semantics, sources, and freshness."""
            return await self._call_tool_async("describe_ontology", {})

        @mcp.tool()
        async def search_context(
            query: str,
            source_types: list[str] | None = None,
            entity_ids: list[str] | None = None,
            entity_type: str | None = None,
            owner: str | None = None,
            time_from: str | None = None,
            time_to: str | None = None,
            view: str = "resolved",
            limit: int = 10,
            cursor: str | None = None,
        ) -> dict[str, Any]:
            """Hybrid semantic + keyword search over unstructured passages with citations."""
            return await self._call_tool_async(
                "search_context",
                {
                    "query": query,
                    "source_types": source_types,
                    "entity_ids": entity_ids,
                    "entity_type": entity_type,
                    "owner": owner,
                    "time_from": time_from,
                    "time_to": time_to,
                    "view": view,
                    "limit": limit,
                    "cursor": cursor,
                },
            )

        @mcp.tool()
        async def find_entities(
            query: str | None = None,
            entity_type: str | None = None,
            key: str | None = None,
            filters: dict[str, Any] | None = None,
            view: str = "resolved",
            limit: int = 10,
        ) -> dict[str, Any]:
            """Lookup and fuzzy-search entities by type, name, key, filters, or alias."""
            return await self._call_tool_async(
                "find_entities",
                {
                    "query": query,
                    "entity_type": entity_type,
                    "key": key,
                    "filters": filters,
                    "view": view,
                    "limit": limit,
                },
            )

        @mcp.tool()
        async def get_entity(
            entity_id: str,
            view: str = "resolved",
            mentions_limit: int = 10,
        ) -> dict[str, Any]:
            """Retrieve entity attributes (mapped vs extracted), cluster members, relationship counts, and MENTIONS."""
            return await self._call_tool_async(
                "get_entity",
                {"entity_id": entity_id, "view": view, "mentions_limit": mentions_limit},
            )

        @mcp.tool()
        async def neighbors(
            entity_id: str,
            relationship_types: list[str] | None = None,
            direction: str = "both",
            include_mentions: bool = False,
            max_hops: int = 1,
            view: str = "resolved",
            limit: int = 25,
        ) -> dict[str, Any]:
            """Bounded multi-hop graph traversal from an entity (hard cap 4 hops)."""
            return await self._call_tool_async(
                "neighbors",
                {
                    "entity_id": entity_id,
                    "relationship_types": relationship_types,
                    "direction": direction,
                    "include_mentions": include_mentions,
                    "max_hops": max_hops,
                    "view": view,
                    "limit": limit,
                },
            )

        @mcp.tool()
        async def find_paths(
            from_entity_id: str,
            to_entity_id: str,
            relationship_types: list[str] | None = None,
            include_mentions: bool = False,
            max_hops: int = 3,
            view: str = "resolved",
            limit: int = 5,
        ) -> dict[str, Any]:
            """Find shortest path(s) between two entities."""
            return await self._call_tool_async(
                "find_paths",
                {
                    "from_entity_id": from_entity_id,
                    "to_entity_id": to_entity_id,
                    "relationship_types": relationship_types,
                    "include_mentions": include_mentions,
                    "max_hops": max_hops,
                    "view": view,
                    "limit": limit,
                },
            )

        @mcp.tool()
        async def get_context(
            question: str,
            seed_entity_ids: list[str] | None = None,
            view: str = "resolved",
            max_hops: int = 2,
            token_budget: int = 4000,
        ) -> dict[str, Any]:
            """Assemble a ranked, deduplicated GraphRAG context bundle with citations within token_budget."""
            return await self._call_tool_async(
                "get_context",
                {
                    "question": question,
                    "seed_entity_ids": seed_entity_ids,
                    "view": view,
                    "max_hops": max_hops,
                    "token_budget": token_budget,
                },
            )

        @mcp.tool()
        async def run_graph_query(
            template: str | None = None,
            params: dict[str, Any] | None = None,
            view: str = "resolved",
            limit: int = 50,
            raw_query: str | None = None,
        ) -> dict[str, Any]:
            """Execute a bounded parameterized graph query template (count_by, filter_entities, top_connected, relationship_breakdown)."""
            return await self._call_tool_async(
                "run_graph_query",
                {
                    "template": template,
                    "params": params or {},
                    "view": view,
                    "limit": limit,
                    "raw_query": raw_query,
                },
            )

        @mcp.tool()
        async def explain_provenance(target_id: str, target_kind: str) -> dict[str, Any]:
            """Explain source item, rule/decision, and confidence provenance for any entity, edge, mention, or chunk ID."""
            return await self._call_tool_async(
                "explain_provenance",
                {"target_id": target_id, "target_kind": target_kind},
            )

        return mcp
