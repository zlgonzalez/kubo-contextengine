"""FastMCP server exposing all 9 read-only Context Engine agent query tools."""

from __future__ import annotations

from typing import Any

from contextengine.acl.auth import VerifiedPrincipal
from contextengine.query.service import QueryError, QueryService


class ContextEngineMCPServer:
    """Wraps QueryService as an MCP tool server (FastMCP-compatible + in-process test callable)."""

    def __init__(self, service: QueryService, default_principal: VerifiedPrincipal | None = None) -> None:
        self.service = service
        self.default_principal = default_principal

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        principal: VerifiedPrincipal | None = None,
    ) -> dict[str, Any]:
        p = principal or self.default_principal
        if p is None:
            return QueryError("FORBIDDEN", "Verified end-user principal is required").to_dict()

        try:
            if tool_name == "describe_ontology":
                return self.service.describe_ontology(principal=p).to_dict()
            if tool_name == "search_context":
                return self.service.search_context(principal=p, **arguments).to_dict()
            if tool_name == "find_entities":
                return self.service.find_entities(principal=p, **arguments).to_dict()
            if tool_name == "get_entity":
                return self.service.get_entity(principal=p, **arguments).to_dict()
            if tool_name == "neighbors":
                return self.service.neighbors(principal=p, **arguments).to_dict()
            if tool_name == "find_paths":
                return self.service.find_paths(principal=p, **arguments).to_dict()
            if tool_name == "get_context":
                return self.service.get_context(principal=p, **arguments).to_dict()
            if tool_name == "run_graph_query":
                return self.service.run_graph_query(principal=p, **arguments).to_dict()
            if tool_name == "explain_provenance":
                return self.service.explain_provenance(principal=p, **arguments).to_dict()
            return QueryError("INVALID_QUERY", f"Unknown MCP tool: {tool_name!r}").to_dict()
        except QueryError as exc:
            return exc.to_dict()

    def build_fastmcp(self) -> Any:
        """Build a live FastMCP server instance with all 9 tools registered."""
        from mcp.server.fastmcp import FastMCP  # type: ignore[attr-defined]

        mcp = FastMCP("kubo-contextengine")

        @mcp.tool()
        def describe_ontology() -> dict[str, Any]:
            """Discover active entity types, relationship types, SAME_AS/MENTIONS semantics, sources, and freshness."""
            return self.call_tool("describe_ontology", {})

        @mcp.tool()
        def search_context(
            query: str,
            view: str = "resolved",
            limit: int = 10,
            entity_type: str | None = None,
        ) -> dict[str, Any]:
            """Hybrid semantic + keyword search over unstructured passages with citations."""
            return self.call_tool(
                "search_context", {"query": query, "view": view, "limit": limit, "entity_type": entity_type}
            )

        @mcp.tool()
        def find_entities(
            query: str | None = None,
            entity_type: str | None = None,
            view: str = "resolved",
            limit: int = 10,
        ) -> dict[str, Any]:
            """Lookup and fuzzy-search entities by type, name, or alias. Returns candidates on ambiguity."""
            return self.call_tool(
                "find_entities", {"query": query, "entity_type": entity_type, "view": view, "limit": limit}
            )

        @mcp.tool()
        def get_entity(entity_id: str, view: str = "resolved", mentions_limit: int = 10) -> dict[str, Any]:
            """Retrieve entity attributes (mapped vs extracted), cluster members, relationship counts, and MENTIONS."""
            return self.call_tool(
                "get_entity", {"entity_id": entity_id, "view": view, "mentions_limit": mentions_limit}
            )

        @mcp.tool()
        def neighbors(
            entity_id: str,
            max_hops: int = 1,
            include_mentions: bool = False,
            view: str = "resolved",
            limit: int = 25,
        ) -> dict[str, Any]:
            """Bounded multi-hop graph traversal from an entity (hard cap 4 hops)."""
            return self.call_tool(
                "neighbors",
                {
                    "entity_id": entity_id,
                    "max_hops": max_hops,
                    "include_mentions": include_mentions,
                    "view": view,
                    "limit": limit,
                },
            )

        @mcp.tool()
        def find_paths(
            from_entity_id: str,
            to_entity_id: str,
            max_hops: int = 3,
            include_mentions: bool = False,
            view: str = "resolved",
        ) -> dict[str, Any]:
            """Find shortest path(s) between two entities."""
            return self.call_tool(
                "find_paths",
                {
                    "from_entity_id": from_entity_id,
                    "to_entity_id": to_entity_id,
                    "max_hops": max_hops,
                    "include_mentions": include_mentions,
                    "view": view,
                },
            )

        @mcp.tool()
        def get_context(
            question: str,
            view: str = "resolved",
            max_hops: int = 2,
            token_budget: int = 4000,
        ) -> dict[str, Any]:
            """Assemble a ranked, deduplicated GraphRAG context bundle with citations within token_budget."""
            return self.call_tool(
                "get_context",
                {"question": question, "view": view, "max_hops": max_hops, "token_budget": token_budget},
            )

        @mcp.tool()
        def run_graph_query(
            template: str,
            params: dict[str, Any] | None = None,
            view: str = "resolved",
            limit: int = 50,
        ) -> dict[str, Any]:
            """Execute a bounded parameterized graph query template (count_by, filter_entities, top_connected, relationship_breakdown)."""
            return self.call_tool(
                "run_graph_query",
                {"template": template, "params": params or {}, "view": view, "limit": limit},
            )

        @mcp.tool()
        def explain_provenance(target_id: str, target_kind: str) -> dict[str, Any]:
            """Explain source item, rule/decision, and confidence provenance for any entity, edge, or chunk ID."""
            return self.call_tool("explain_provenance", {"target_id": target_id, "target_kind": target_kind})

        return mcp
