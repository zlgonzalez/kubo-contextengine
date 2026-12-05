"""Typer CLI (`kubo-ctx`) conforming to contracts/cli-contract.md."""

from __future__ import annotations

import json
import os
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import typer

from contextengine.acl.auth import OIDCVerifier, VerifiedPrincipal
from contextengine.acl.sync import AclSyncManager
from contextengine.config import Settings
from contextengine.db.backend import InMemoryStore, create_store
from contextengine.db.postgres import PostgresDatabase
from contextengine.eval.harness import EvalHarness
from contextengine.gateway.client import AIGatewayClient
from contextengine.linkage.clusters import ClusterManager
from contextengine.linkage.interface import LinkageRulesetSpec
from contextengine.linkage.ledger import LinkageLedger
from contextengine.mapping.introspect import MappingIntrospector
from contextengine.query.http_api import create_http_app
from contextengine.query.mcp_server import ContextEngineMCPServer, MCPAuthMiddleware
from contextengine.query.service import QueryError, QueryService
from contextengine.registry.models import (
    EntityTypeSpec,
    MappingSpec,
    RelationshipTypeSpec,
    SourceSpec,
)
from contextengine.registry.store import RegistryStore, SchemaValidationError, redact_source_config
from contextengine.targets.lancedb_target import LanceDBTarget

app = typer.Typer(name="kubo-ctx", help="Kubo Context Engine CLI", no_args_is_help=True)
db_app = typer.Typer(help="Database migrations")
entity_type_app = typer.Typer(help="Manage EntityType schemas")
rel_type_app = typer.Typer(help="Manage RelationshipType schemas")
source_app = typer.Typer(help="Manage data sources")
mapping_app = typer.Typer(help="Manage relational-to-graph mappings")
extract_app = typer.Typer(help="Preview, test, and run unstructured extraction")
linkage_app = typer.Typer(help="Manage record linkage rulesets, reviews, and clusters")
linkage_review_app = typer.Typer(help="Inspect and adjudicate linkage review queue")
linkage_cluster_app = typer.Typer(help="Inspect identity clusters")
sync_app = typer.Typer(help="Run and monitor CocoIndex incremental sync")
query_app = typer.Typer(help="Query context graph & unstructured chunks (mirrors MCP tools)")
eval_app = typer.Typer(help="Run and compare retrieval evaluation sets")

linkage_app.add_typer(linkage_review_app, name="review")
linkage_app.add_typer(linkage_cluster_app, name="cluster")

app.add_typer(db_app, name="db")
app.add_typer(entity_type_app, name="entity-type")
app.add_typer(rel_type_app, name="relationship-type")
app.add_typer(source_app, name="source")
app.add_typer(mapping_app, name="mapping")
app.add_typer(extract_app, name="extract")
app.add_typer(linkage_app, name="linkage")
app.add_typer(sync_app, name="sync")
app.add_typer(query_app, name="query")
app.add_typer(eval_app, name="eval")

_DEFAULT_STORE = InMemoryStore()
_DEFAULT_LANCEDB = LanceDBTarget()


def _emit(payload: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload, indent=2, default=str))
    else:
        typer.echo(str(payload))


def _principal_from_as(as_user: str) -> VerifiedPrincipal:
    norm = as_user.strip().lower()
    if norm.startswith("user:"):
        email = norm.split(":", 1)[1]
    else:
        email = norm
    principals = ["public", f"user:{email}"]
    if "@" in email:
        principals.append(f"domain:{email.split('@', 1)[1]}")
    return VerifiedPrincipal(user_id=email, email=email, principals=tuple(sorted(set(principals))))


def _resolve_cli_principal(as_user: str | None, settings: Settings) -> VerifiedPrincipal:
    token = os.environ.get("CONTEXTENGINE_AUTH_TOKEN")
    if token:
        verifier = OIDCVerifier(
            settings, principal_resolver=AclSyncManager(_DEFAULT_STORE).resolve_user_principals
        )
        header = token if token.lower().startswith("bearer ") else f"Bearer {token}"
        return verifier.verify_bearer_header(header)
    if settings.env.lower() != "dev":
        typer.echo(
            "Error: --as principal impersonation is forbidden outside CONTEXTENGINE_ENV=dev; "
            "set CONTEXTENGINE_AUTH_TOKEN with a verified OIDC Bearer JWT.",
            err=True,
        )
        raise typer.Exit(code=3)
    if as_user:
        return _principal_from_as(as_user)
    return _principal_from_as("operator@local")


@db_app.command("migrate")
def db_migrate(as_json: bool = typer.Option(False, "--json")) -> None:
    """Apply ordered PostgreSQL SQL migrations."""
    db = PostgresDatabase(Settings())
    try:
        applied = db.run_migrations()
        _emit({"applied": applied}, as_json)
    finally:
        db.close()


@entity_type_app.command("validate")
def entity_type_validate(
    file: Path = typer.Option(..., "--file", exists=True),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    try:
        raw = RegistryStore.load_yaml_or_json(file)
        spec = EntityTypeSpec.model_validate(raw)
        _emit({"valid": True, "name": spec.name}, as_json)
    except Exception as exc:
        typer.echo(f"Validation error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@entity_type_app.command("create")
def entity_type_create(
    file: Path = typer.Option(..., "--file", exists=True),
    activate: bool = typer.Option(False, "--activate"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    try:
        raw = RegistryStore.load_yaml_or_json(file)
        spec = EntityTypeSpec.model_validate(raw)
        rec = store.create_entity_type(spec, activate=activate, dry_run=dry_run)
        _emit({"dry_run": dry_run, "entity_type": rec}, as_json)
    except (ValueError, SchemaValidationError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@entity_type_app.command("list")
def entity_type_list(
    status: str | None = typer.Option(None, "--status"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    _emit(store.list_entity_types(status=status), as_json)


@entity_type_app.command("activate")
def entity_type_activate(
    name: str = typer.Argument(...),
    version: int = typer.Option(..., "--version"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    try:
        _emit(store.activate_entity_type(name, version), as_json)
    except SchemaValidationError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@entity_type_app.command("deprecate")
def entity_type_deprecate(
    name: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    try:
        _emit(store.deprecate_entity_type(name), as_json)
    except SchemaValidationError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@rel_type_app.command("create")
def rel_type_create(
    file: Path = typer.Option(..., "--file", exists=True),
    activate: bool = typer.Option(False, "--activate"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    try:
        raw = RegistryStore.load_yaml_or_json(file)
        spec = RelationshipTypeSpec.model_validate(raw)
        rec = store.create_relationship_type(spec, activate=activate, dry_run=dry_run)
        _emit({"dry_run": dry_run, "relationship_type": rec}, as_json)
    except (ValueError, SchemaValidationError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@source_app.command("add")
def source_add(
    name: str = typer.Option(..., "--name"),
    source_type: str = typer.Option(..., "--type"),
    config: Path = typer.Option(..., "--config", exists=True),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    try:
        cfg = RegistryStore.load_yaml_or_json(config)
        rec = store.register_source(SourceSpec(name=name, source_type=source_type, config=cfg))  # type: ignore[arg-type]
        out = rec.model_dump()
        out["config"] = redact_source_config(out["config"])
        _emit(out, as_json)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@source_app.command("list")
def source_list(as_json: bool = typer.Option(False, "--json")) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    items = []
    for s in store.list_sources():
        d = s.model_dump()
        d["config"] = redact_source_config(d["config"])
        items.append(d)
    _emit(items, as_json)


@mapping_app.command("validate")
def mapping_validate(
    file: Path = typer.Option(..., "--file", exists=True),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    try:
        raw = RegistryStore.load_yaml_or_json(file)
        spec = MappingSpec.model_validate(raw)
        _emit({"valid": True, "name": spec.name}, as_json)
    except Exception as exc:
        typer.echo(f"Validation error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@mapping_app.command("preview")
def mapping_preview(
    file: Path = typer.Option(..., "--file", exists=True),
    sample_file: Path | None = typer.Option(None, "--sample-file"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    introspector = MappingIntrospector(store)
    spec = MappingSpec.model_validate(RegistryStore.load_yaml_or_json(file))
    sample_rows = RegistryStore.load_yaml_or_json(sample_file) if sample_file else []
    res = introspector.preview(spec, sample_rows if isinstance(sample_rows, list) else [])
    _emit(
        {"nodes": len(res.nodes), "edges": len(res.edges), "violations": res.violations},
        as_json,
    )
    if res.violations:
        raise typer.Exit(code=4)


@linkage_app.command("validate-ruleset")
def linkage_validate_ruleset(
    file: Path = typer.Option(..., "--file", exists=True),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    try:
        spec = LinkageRulesetSpec.model_validate(RegistryStore.load_yaml_or_json(file))
        _emit({"valid": True, "name": spec.name, "kind": spec.kind}, as_json)
    except Exception as exc:
        typer.echo(f"Validation error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@linkage_app.command("review-list")
def linkage_review_list(
    kind: str | None = typer.Option(None, "--kind"),
    status: str = typer.Option("pending", "--status"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    ledger = LinkageLedger(_DEFAULT_STORE)
    _emit(ledger.list_review_queue(kind=kind, status=status), as_json)


@linkage_review_app.command("list")
def linkage_review_sub_list(
    kind: str | None = typer.Option(None, "--kind"),
    status: str = typer.Option("pending", "--status"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    ledger = LinkageLedger(_DEFAULT_STORE)
    _emit(ledger.list_review_queue(kind=kind, status=status), as_json)


@linkage_review_app.command("accept")
def linkage_review_accept(
    review_id: str = typer.Argument(...),
    by: str = typer.Option("operator", "--by"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    ledger = LinkageLedger(_DEFAULT_STORE)
    try:
        _emit(ledger.accept_review(review_id, decided_by=by), as_json)
    except (KeyError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@linkage_review_app.command("reject")
def linkage_review_reject(
    review_id: str = typer.Argument(...),
    by: str = typer.Option("operator", "--by"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    ledger = LinkageLedger(_DEFAULT_STORE)
    try:
        _emit(ledger.reject_review(review_id, decided_by=by), as_json)
    except (KeyError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@linkage_review_app.command("undo")
def linkage_review_undo(
    decision_id: str = typer.Argument(...),
    by: str = typer.Option("operator", "--by"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    ledger = LinkageLedger(_DEFAULT_STORE)
    try:
        _emit(ledger.undo_decision(decision_id, decided_by=by), as_json)
    except (KeyError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@linkage_app.command("clusters")
def linkage_clusters(
    entity_type: str | None = typer.Option(None, "--entity-type"),
    min_size: int = typer.Option(1, "--min-size"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    clusters = ClusterManager(_DEFAULT_STORE)
    _emit(clusters.list_clusters(entity_type=entity_type, min_size=min_size), as_json)


@linkage_cluster_app.command("explain")
def linkage_cluster_explain(
    cluster_id: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    clusters = ClusterManager(_DEFAULT_STORE)
    _emit(clusters.explain_cluster(cluster_id), as_json)


@sync_app.command("status")
def sync_status(as_json: bool = typer.Option(False, "--json")) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    status = [
        {
            "name": s.name,
            "source_type": s.source_type,
            "enabled": s.enabled,
            "last_sync_at": s.last_sync_at,
            "last_sync_status": s.last_sync_status,
        }
        for s in store.list_sources()
    ]
    _emit(status, as_json)


@sync_app.command("run")
def sync_run(
    source: str | None = typer.Option(None, "--source", help="Run only this registered source"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Run incremental CocoIndex flows for one or all registered sources."""
    from contextengine.connectors.factory import build_source_connector
    from contextengine.flows.coco_runtime import CocoIndexFlowOrchestrator

    settings = Settings()
    with ExitStack() as stack:
        store = create_store(settings, readonly=False)
        stack.callback(store.close)
        lancedb = LanceDBTarget(
            uri=settings.lancedb_uri, storage_options=settings.lancedb_storage_options()
        )
        stack.callback(lancedb.close)
        gateway = AIGatewayClient(settings) if settings.ai_gateway_api_key is not None else None
        if gateway is not None:
            stack.callback(gateway.close)

        reg = RegistryStore(store)
        connectors = {
            s.name: build_source_connector(s, settings)
            for s in reg.list_sources()
            if s.enabled and (source is None or s.name == source)
        }
        orch = CocoIndexFlowOrchestrator(
            store=store,
            lancedb_target=lancedb,
            gateway=gateway,
            sources=connectors,
            settings=settings,
            registry=reg,
        )
        stack.callback(orch.close)
        summaries = orch.run_all(source_name=source)
        payload = [
            {
                "flow": s.flow_name,
                "source": s.source_name,
                "vertices_written": s.stats.vertices_written,
                "edges_written": s.stats.edges_written,
                "chunks_written": s.stats.chunks_written,
                "mentions_linked": s.stats.mentions_linked,
            }
            for s in summaries
        ]
        _emit(payload, as_json)


@sync_app.command("watch")
def sync_watch(
    source: str | None = typer.Option(None, "--source"),
    interval: float = typer.Option(30.0, "--interval", help="Polling interval in seconds"),
) -> None:
    """Continuously watch and sync sources using CocoIndex incremental flows."""
    from contextengine.connectors.factory import build_source_connector
    from contextengine.flows.coco_runtime import CocoIndexFlowOrchestrator

    settings = Settings()
    with ExitStack() as stack:
        store = create_store(settings, readonly=False)
        stack.callback(store.close)
        lancedb = LanceDBTarget(
            uri=settings.lancedb_uri, storage_options=settings.lancedb_storage_options()
        )
        stack.callback(lancedb.close)
        gateway = AIGatewayClient(settings) if settings.ai_gateway_api_key is not None else None
        if gateway is not None:
            stack.callback(gateway.close)

        reg = RegistryStore(store)
        connectors = {
            s.name: build_source_connector(s, settings)
            for s in reg.list_sources()
            if s.enabled and (source is None or s.name == source)
        }
        orch = CocoIndexFlowOrchestrator(
            store=store,
            lancedb_target=lancedb,
            gateway=gateway,
            sources=connectors,
            settings=settings,
            registry=reg,
        )
        stack.callback(orch.close)
        orch.watch(source_name=source, interval_seconds=interval)


@app.command("serve")
def serve(
    mcp: str | None = typer.Option(None, "--mcp", help="stdio or http"),
    api: bool = typer.Option(False, "--api", help="Serve FastAPI HTTP API"),
    host: str = typer.Option("0.0.0.0", "--host"),
    port: int = typer.Option(8080, "--port"),
) -> None:
    """Start the read-only MCP and/or FastAPI agent query service."""
    settings = Settings()
    with ExitStack() as stack:
        store = create_store(settings, readonly=True)
        stack.callback(store.close)
        lancedb = LanceDBTarget(
            uri=settings.lancedb_uri, storage_options=settings.lancedb_storage_options()
        )
        stack.callback(lancedb.close)
        gateway = AIGatewayClient(settings) if settings.ai_gateway_api_key is not None else None
        if gateway is not None:
            stack.callback(gateway.close)

        from contextengine.db.backend import PostgresBackedStore

        if isinstance(store, PostgresBackedStore):
            principal_resolver: Any = store.db.resolve_user_principals
        else:
            acl_sync = AclSyncManager(store)
            principal_resolver = acl_sync.resolve_user_principals
        verifier = OIDCVerifier(settings, principal_resolver=principal_resolver)
        service = QueryService(store, lancedb, settings=settings, gateway=gateway)

        if mcp == "stdio":
            server = ContextEngineMCPServer(service, verifier=verifier, transport="stdio").build_fastmcp()
            server.run()
            return

        if api or mcp == "http":
            import uvicorn

            lifespan_contexts: list[Any] = []
            mcp_subapp: Any = None
            if mcp == "http":
                mcp_server = ContextEngineMCPServer(
                    service, verifier=verifier, transport="http"
                ).build_fastmcp(streamable_http_path="/", host=host)
                streamable_app = getattr(mcp_server, "streamable_http_app", None)
                if callable(streamable_app):
                    mcp_subapp = streamable_app()
                    session_mgr = getattr(mcp_server, "session_manager", None)
                    if session_mgr is not None and callable(getattr(session_mgr, "run", None)):
                        lifespan_contexts.append(session_mgr.run)

            http_app = create_http_app(
                service, verifier, closeables=[store], lifespan_contexts=lifespan_contexts
            )
            if mcp_subapp is not None:
                http_app.mount("/mcp", MCPAuthMiddleware(mcp_subapp, verifier))
            uvicorn.run(http_app, host=host, port=port)
            return

        typer.echo("Specify --mcp stdio|http and/or --api", err=True)
        raise typer.Exit(code=2)


@app.command("serve-sql")
def serve_sql(
    mcp: str = typer.Option("stdio", "--mcp", help="MCP transport (stdio)"),
) -> None:
    """Start the separate read-only Lakehouse SQL MCP server over Apache Iceberg (Lakekeeper)."""
    from contextengine.query.sql_mcp_server import LakehouseSQLMCPServer, LakehouseSQLService

    if mcp != "stdio":
        typer.echo("Only --mcp stdio is supported for serve-sql", err=True)
        raise typer.Exit(code=2)
    settings = Settings()
    verifier = OIDCVerifier(settings)
    service = LakehouseSQLService(settings)
    server = LakehouseSQLMCPServer(
        service,
        verifier=verifier,
        require_auth=settings.env.lower() != "dev",
    ).build_fastmcp()
    server.run()


@query_app.command("ontology")
def query_ontology(
    as_user: str = typer.Option("operator@local", "--as"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings = Settings()
    service = QueryService(_DEFAULT_STORE, _DEFAULT_LANCEDB, settings=settings)
    _emit(service.describe_ontology(principal=_resolve_cli_principal(as_user, settings)).to_dict(), as_json)


@query_app.command("context")
def query_context(
    question: str = typer.Argument(...),
    view: str = typer.Option("resolved", "--view"),
    token_budget: int = typer.Option(4000, "--token-budget"),
    as_user: str = typer.Option("operator@local", "--as"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings = Settings()
    service = QueryService(_DEFAULT_STORE, _DEFAULT_LANCEDB, settings=settings)
    try:
        res = service.get_context(
            principal=_resolve_cli_principal(as_user, settings),
            question=question,
            view=view,
            token_budget=token_budget,
        )
        _emit(res.to_dict(), as_json)
    except QueryError as exc:
        typer.echo(json.dumps(exc.to_dict()), err=True)
        raise typer.Exit(code=2) from exc


@eval_app.command("run")
def eval_run(
    questions_file: Path = typer.Argument(..., exists=True),
    as_user: str = typer.Option("operator@local", "--as"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings = Settings()
    service = QueryService(_DEFAULT_STORE, _DEFAULT_LANCEDB, settings=settings)
    harness = EvalHarness(_DEFAULT_STORE, service)
    qset = RegistryStore.load_yaml_or_json(questions_file)
    res = harness.run(qset, principal=_resolve_cli_principal(as_user, settings))
    _emit(
        {"run_id": res.run_id, "metrics": res.metrics, "per_question": res.per_question},
        as_json,
    )


if __name__ == "__main__":
    app()
