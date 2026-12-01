"""Typer CLI (`kubo-ctx`) conforming to contracts/cli-contract.md."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from contextengine.acl.auth import OIDCVerifier, VerifiedPrincipal
from contextengine.config import Settings
from contextengine.db.backend import InMemoryStore
from contextengine.db.postgres import PostgresDatabase
from contextengine.eval.harness import EvalHarness
from contextengine.linkage.clusters import ClusterManager
from contextengine.linkage.interface import LinkageRulesetSpec
from contextengine.linkage.ledger import LinkageLedger
from contextengine.mapping.introspect import MappingIntrospector
from contextengine.query.http_api import create_http_app
from contextengine.query.mcp_server import ContextEngineMCPServer
from contextengine.query.service import QueryError, QueryService
from contextengine.registry.models import (
    EntityTypeSpec,
    MappingSpec,
    RelationshipTypeSpec,
    SourceSpec,
)
from contextengine.registry.store import RegistryStore, SchemaValidationError
from contextengine.targets.lancedb_target import LanceDBTarget

app = typer.Typer(name="kubo-ctx", help="Kubo Context Engine CLI", no_args_is_help=True)
db_app = typer.Typer(help="Database migrations")
entity_type_app = typer.Typer(help="Manage EntityType schemas")
rel_type_app = typer.Typer(help="Manage RelationshipType schemas")
source_app = typer.Typer(help="Manage data sources")
mapping_app = typer.Typer(help="Manage relational-to-graph mappings")
extract_app = typer.Typer(help="Preview, test, and run unstructured extraction")
linkage_app = typer.Typer(help="Manage record linkage rulesets, reviews, and clusters")
sync_app = typer.Typer(help="Run and monitor CocoIndex incremental sync")
query_app = typer.Typer(help="Query context graph & unstructured chunks (mirrors MCP tools)")
eval_app = typer.Typer(help="Run and compare retrieval evaluation sets")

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
        _emit(rec.model_dump(), as_json)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@source_app.command("list")
def source_list(as_json: bool = typer.Option(False, "--json")) -> None:
    store = RegistryStore(_DEFAULT_STORE)
    _emit([s.model_dump() for s in store.list_sources()], as_json)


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


@linkage_app.command("clusters")
def linkage_clusters(
    entity_type: str | None = typer.Option(None, "--entity-type"),
    min_size: int = typer.Option(1, "--min-size"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    clusters = ClusterManager(_DEFAULT_STORE)
    _emit(clusters.list_clusters(entity_type=entity_type, min_size=min_size), as_json)


@app.command("serve")
def serve(
    mcp: str | None = typer.Option(None, "--mcp", help="stdio or http"),
    api: bool = typer.Option(False, "--api", help="Serve FastAPI HTTP API"),
    host: str = typer.Option("0.0.0.0", "--host"),
    port: int = typer.Option(8080, "--port"),
) -> None:
    """Start the read-only MCP and/or FastAPI agent query service."""
    settings = Settings()
    service = QueryService(_DEFAULT_STORE, _DEFAULT_LANCEDB, settings=settings)
    if mcp == "stdio":
        server = ContextEngineMCPServer(service).build_fastmcp()
        server.run()
        return
    if api or mcp == "http":
        import uvicorn

        http_app = create_http_app(service, OIDCVerifier(settings))
        uvicorn.run(http_app, host=host, port=port)
        return
    typer.echo("Specify --mcp stdio|http and/or --api", err=True)
    raise typer.Exit(code=2)


@query_app.command("ontology")
def query_ontology(
    as_user: str = typer.Option("operator@local", "--as"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    service = QueryService(_DEFAULT_STORE, _DEFAULT_LANCEDB)
    _emit(service.describe_ontology(principal=_principal_from_as(as_user)).to_dict(), as_json)


@query_app.command("context")
def query_context(
    question: str = typer.Argument(...),
    view: str = typer.Option("resolved", "--view"),
    token_budget: int = typer.Option(4000, "--token-budget"),
    as_user: str = typer.Option("operator@local", "--as"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    service = QueryService(_DEFAULT_STORE, _DEFAULT_LANCEDB)
    try:
        res = service.get_context(
            principal=_principal_from_as(as_user),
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
    service = QueryService(_DEFAULT_STORE, _DEFAULT_LANCEDB)
    harness = EvalHarness(_DEFAULT_STORE, service)
    qset = RegistryStore.load_yaml_or_json(questions_file)
    res = harness.run(qset, principal=_principal_from_as(as_user))
    _emit(
        {"run_id": res.run_id, "metrics": res.metrics, "per_question": res.per_question},
        as_json,
    )


if __name__ == "__main__":
    app()
