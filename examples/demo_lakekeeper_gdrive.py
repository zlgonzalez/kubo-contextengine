#!/usr/bin/env python3
"""End-to-end demo: Lakekeeper (Iceberg) + Google Drive -> CocoIndex v1.3 -> PG/AGE + LanceDB -> GraphRAG Q&A.

Usage:
    # Interactive (prompts for Google Drive credentials/folder and LiteLLM gateway):
    uv run python examples/demo_lakekeeper_gdrive.py

    # Non-interactive smoke run using the bundled sample Google Doc markdown:
    uv run python examples/demo_lakekeeper_gdrive.py --local-doc --no-interactive
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
from pyiceberg.catalog import load_catalog

from contextengine.acl.auth import VerifiedPrincipal
from contextengine.config import Settings
from contextengine.connectors.gdrive import (
    GoogleDriveSourceConnector,
    UnstructuredItem,
    parse_drive_doc,
)
from contextengine.connectors.iceberg import IcebergSourceConnector
from contextengine.db.backend import PostgresBackedStore
from contextengine.db.postgres import PostgresDatabase
from contextengine.extraction.extractor import (
    ExtractedMention,
    ExtractedRelationship,
    ExtractionPayload,
)
from contextengine.flows.coco_runtime import CocoIndexFlowOrchestrator
from contextengine.gateway.client import (
    AIGatewayClient,
    EmbeddingResult,
    StructuredResult,
    deterministic_test_embedding,
)
from contextengine.query.service import QueryService
from contextengine.query.sql_mcp_server import LakehouseSQLMCPServer, LakehouseSQLService
from contextengine.registry.models import (
    EdgeMappingSpec,
    EntityTypeSpec,
    MappingSpec,
    NodeMappingSpec,
    RelationshipTypeSpec,
    SourceSpec,
)
from contextengine.registry.store import RegistryStore
from contextengine.targets.lancedb_target import LanceDBTarget

SAMPLE_DOCS: list[tuple[str, str, Path]] = [
    (
        "demo-doc-acme-q4",
        "Acme Corp Q4 Executive Renewal Notes",
        Path(__file__).resolve().parent / "sample_acme_renewal_notes.md",
    ),
    (
        "demo-doc-initech-esc",
        "Initech LLC Executive Escalation & Churn Risk Notes",
        Path(__file__).resolve().parent / "sample_initech_escalation_notes.md",
    ),
    (
        "demo-doc-globex-qbr",
        "Globex Inc Q4 QBR & Upgrade Notes",
        Path(__file__).resolve().parent / "sample_globex_qbr_notes.md",
    ),
]
SAMPLE_DOC_PATH = SAMPLE_DOCS[0][2]
FOLDER_URL_RE = re.compile(r"/folders/([A-Za-z0-9_-]+)")


class LocalDemoGateway:
    """Deterministic local fallback when no LiteLLM AI Gateway API key is supplied."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings(
            extraction_model="local-demo-extract", embedding_model="local-demo-embed"
        )
        self.call_count = 0

    def close(self) -> None:
        pass

    def embed(
        self, text: str, purpose: str = "search", *, max_retries_override: int | None = None
    ) -> EmbeddingResult:
        _ = (purpose, max_retries_override)
        self.call_count += 1
        return EmbeddingResult(
            vector=deterministic_test_embedding(text),
            model_name="local-demo-embed",
            model_version="v1",
        )

    def extract_structured(
        self,
        prompt: str,
        system_prompt: str,
        response_model: Any,
        model_override: str | None = None,
    ) -> StructuredResult:
        _ = (system_prompt, response_model, model_override)
        self.call_count += 1
        mentions: list[ExtractedMention] = []
        rels: list[ExtractedRelationship] = []

        for surface, etype in [
            ("Acme Corp", "Customer"),
            ("Acme", "Customer"),
            ("Globex Inc", "Customer"),
            ("Globex", "Customer"),
            ("Initech LLC", "Customer"),
            ("Initech", "Customer"),
            ("Jane Doe", "Person"),
            ("Marcus Vance", "Person"),
            ("Priya Nair", "Person"),
        ]:
            idx = prompt.find(surface)
            if idx >= 0:
                mentions.append(
                    ExtractedMention(
                        entity_type=etype,
                        surface_text=surface,
                        span_start=idx,
                        span_end=idx + len(surface),
                        confidence=0.95,
                    )
                )

        for mgr, cust_full, cust_short in [
            ("Jane Doe", "Acme Corp", "Acme"),
            ("Marcus Vance", "Initech LLC", "Initech"),
            ("Priya Nair", "Globex Inc", "Globex"),
        ]:
            if mgr in prompt and (cust_full in prompt or cust_short in prompt):
                obj = cust_full if cust_full in prompt else cust_short
                rels.append(
                    ExtractedRelationship(
                        subject=mgr,
                        predicate="MANAGES",
                        object=obj,
                        confidence=0.93,
                        span_start=0,
                        span_end=min(len(prompt), 120),
                    )
                )

        return StructuredResult(
            payload=ExtractionPayload(mentions=mentions, relationships=rels),
            model_name="local-demo-extract",
            model_version="v1",
        )


class LocalSampleDocConnector:
    """Reads all bundled sample Google Docs (Acme, Initech, Globex) as UnstructuredItems."""

    def __init__(
        self,
        source_name: str,
        user_email: str,
        docs: list[tuple[str, str, Path]] | None = None,
    ) -> None:
        self.source_name = source_name
        self.user_email = user_email
        self.docs = docs or SAMPLE_DOCS

    def fetch_items(self, watermark: str | None = None) -> tuple[list[UnstructuredItem], str]:
        if watermark == "local-v1":
            return [], "local-v1"
        items: list[UnstructuredItem] = []
        for doc_id, title, path in self.docs:
            items.append(
                parse_drive_doc(
                    source_name=self.source_name,
                    file_meta={
                        "id": doc_id,
                        "name": title,
                        "webViewLink": f"https://docs.google.com/document/d/{doc_id}",
                        "owners": [{"emailAddress": self.user_email}],
                        "modifiedTime": "2026-12-01T00:00:00Z",
                    },
                    markdown_text=path.read_text(encoding="utf-8"),
                    permissions=[{"type": "user", "emailAddress": self.user_email, "role": "reader"}],
                )
            )
        return items, "local-v1"


def _extract_folder_id(raw: str) -> str:
    m = FOLDER_URL_RE.search(raw)
    return m.group(1) if m else raw.strip()


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{label}{suffix}: ").strip()
    return val or default


def _setup_google_drive_connector(
    args: argparse.Namespace, user_email: str
) -> tuple[Any, str]:
    """Prompt for live Google Drive credentials & folder ID, or fall back to bundled sample doc."""
    if args.local_doc:
        names = ", ".join(p.name for _, _, p in SAMPLE_DOCS)
        print(f"Using {len(SAMPLE_DOCS)} bundled sample Google Docs: {names}")
        return LocalSampleDocConnector("gdrive_notes", user_email), "local-sample-doc"

    creds_path = args.google_creds or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    folder_id = args.gdrive_folder_id or os.environ.get("GDRIVE_FOLDER_ID", "")
    delegated_user = args.delegated_user or os.environ.get("GDRIVE_DELEGATED_USER", "")

    if not args.no_interactive and (not creds_path or not folder_id):
        print("\n=== Google Drive Connectivity Setup ===")
        print("1) Live Google Drive (Service Account or OAuth2 authorized-user JSON)")
        print(f"2) Bundled local sample Google Docs ({len(SAMPLE_DOCS)} accounts, no credentials required)")
        choice = _prompt("Select mode (1 or 2)", "1" if creds_path else "2")
        if choice == "2":
            names = ", ".join(p.name for _, _, p in SAMPLE_DOCS)
            print(f"Using {len(SAMPLE_DOCS)} bundled sample Google Docs: {names}")
            return LocalSampleDocConnector("gdrive_notes", user_email), "local-sample-doc"

        creds_path = _prompt(
            "Path to Google Service Account or OAuth2 authorized-user JSON",
            creds_path,
        )
        if creds_path and Path(creds_path).expanduser().is_file():
            import json

            raw_creds = json.loads(Path(creds_path).expanduser().read_text(encoding="utf-8"))
            if raw_creds.get("type") == "service_account" and raw_creds.get("client_email"):
                print(
                    f"  -> Share your Google Drive folder (Viewer) with: {raw_creds['client_email']}"
                )
        folder_raw = _prompt("Google Drive Folder ID or full folder URL", folder_id)
        folder_id = _extract_folder_id(folder_raw)
        delegated_user = _prompt(
            "Optional delegated workspace user email (press Enter to skip)",
            delegated_user,
        )

    if not creds_path or not folder_id:
        print(
            "Google Drive credentials/folder not provided; falling back to bundled sample doc.",
            file=sys.stderr,
        )
        return LocalSampleDocConnector("gdrive_notes", user_email), "local-sample-doc"

    resolved_creds = str(Path(creds_path).expanduser().resolve())
    connector = GoogleDriveSourceConnector(
        source_name="gdrive_notes",
        folder_ids=[_extract_folder_id(folder_id)],
        credentials_path=resolved_creds,
        delegated_user=delegated_user or None,
    )
    return connector, f"live-gdrive(folder={_extract_folder_id(folder_id)})"


def _seed_lakekeeper_iceberg(settings: Settings) -> tuple[str, str]:
    """Create and populate crm.customers and crm.contracts in kubo-datastack Lakekeeper."""
    print(f"\n[1/5] Seeding Apache Iceberg tables in Lakekeeper ({settings.lakekeeper_uri})...")
    s3_key = (
        settings.aws_access_key_id.get_secret_value()
        if settings.aws_access_key_id is not None
        else "minioadmin"
    )
    s3_secret = (
        settings.aws_secret_access_key.get_secret_value()
        if settings.aws_secret_access_key is not None
        else "minioadmin"
    )
    catalog = load_catalog(
        "lakehouse_demo",
        type="rest",
        uri=settings.lakekeeper_uri,
        warehouse=settings.lakekeeper_warehouse,
        **{
            "s3.endpoint": settings.s3_endpoint,
            "s3.region": settings.aws_region,
            "s3.access-key-id": s3_key,
            "s3.secret-access-key": s3_secret,
            "s3.path-style-access": "true",
        },
    )
    catalog.create_namespace_if_not_exists("crm")

    customers_pa = pa.table(
        {
            # Mapped into the Context Engine graph:
            "customer_id": ["c-100", "c-200", "c-300"],
            "name": ["Acme Corp", "Globex Inc", "Initech LLC"],
            "short_name": ["Acme", "Globex", "Initech"],
            "tier": ["Enterprise", "Growth", "Enterprise"],
            "arr": [250000, 85000, 410000],
            "renewal_date": ["2027-01-31", "2027-06-30", "2027-03-15"],
            # Intentionally UNMAPPED columns (only in Iceberg; queried via separate SQL MCP tool):
            "billing_address": [
                "500 Market St, San Francisco, CA 94105",
                "200 Congress Ave, Austin, TX 78701",
                "10 Bishopsgate, London EC2N 4BQ, UK",
            ],
            "payment_terms": ["Net 30", "Net 45", "Net 60"],
            "billing_contact_email": [
                "ap@acme.example.com",
                "finance@globex.example.com",
                "accounts@initech.example.com",
            ],
            "industry": ["FinTech", "E-Commerce", "Cloud Infrastructure"],
            "region": ["US-West", "US-Central", "EU-West"],
        }
    )
    cust_tbl = catalog.create_table_if_not_exists("crm.customers", schema=customers_pa.schema)
    with cust_tbl.update_schema() as update:
        update.union_by_name(customers_pa.schema)
    cust_tbl.overwrite(customers_pa)

    contracts_pa = pa.table(
        {
            # Mapped into the Context Engine graph:
            "contract_id": ["ctr-100", "ctr-200", "ctr-300"],
            "customer_id": ["c-100", "c-200", "c-300"],
            "title": ["Acme Enterprise MSA", "Globex Growth Order", "Initech Global MSA"],
            "seats": [200, 60, 500],
            "sla": ["99.95%", "99.9%", "99.99%"],
            "status": ["active", "active", "at_risk"],
            # Intentionally UNMAPPED columns (only in Iceberg; queried via separate SQL MCP tool):
            "auto_renew": [True, True, False],
            "discount_cap_pct": [15.0, 10.0, 20.0],
            "payment_method": ["ACH", "Wire", "SEPA"],
            "legal_entity": [
                "Acme Corp. (Delaware)",
                "Globex Holdings Inc.",
                "Initech Europe Ltd.",
            ],
        }
    )
    ctr_tbl = catalog.create_table_if_not_exists("crm.contracts", schema=contracts_pa.schema)
    with ctr_tbl.update_schema() as update:
        update.union_by_name(contracts_pa.schema)
    ctr_tbl.overwrite(contracts_pa)

    cust_snap = str(cust_tbl.current_snapshot().snapshot_id)
    ctr_snap = str(ctr_tbl.current_snapshot().snapshot_id)
    print(f"  -> crm.customers seeded (snapshot={cust_snap}, rows=3, cols={len(customers_pa.schema)} [3 props mapped, 5 unmapped])")
    print(f"  -> crm.contracts seeded (snapshot={ctr_snap}, rows=3, cols={len(contracts_pa.schema)} [3 props mapped, 4 unmapped])")
    return cust_snap, ctr_snap


def _synthesize_answer(
    question: str,
    bundle: dict[str, Any],
    svc: QueryService,
    principal: VerifiedPrincipal,
    gateway: Any,
    sql_mcp: LakehouseSQLMCPServer | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Synthesize a concise, cited answer from GraphRAG (graph + LanceDB) and optional separate SQL MCP tools."""
    entities_detail: list[dict[str, Any]] = []
    for e in bundle["data"].get("entities", []):
        if e["entity_type"] == "Chunk":
            continue
        card = svc.get_entity(principal=principal, entity_id=e["id"], view="resolved").data.get("entity")
        prov = svc.explain_provenance(principal=principal, target_id=e["id"], target_kind="entity").data
        attrs = {k: v["value"] for k, v in (card or {}).get("attributes", {}).items()}
        entities_detail.append(
            {
                "type": e["entity_type"],
                "label": e["label"],
                "origin": e["origin"],
                "source_system": prov.get("source_system"),
                "source_item_id": prov.get("source_item_id"),
                "attributes": attrs,
            }
        )

    id_to_entity = {
        e["id"]: {"type": e["entity_type"], "label": e["label"]}
        for e in bundle["data"].get("entities", [])
        if e["entity_type"] != "Chunk"
    }
    relationships_detail = [
        {
            "edge_type": r["edge_type"],
            "from": id_to_entity.get(r["from_id"], {"id": r["from_id"]}),
            "to": id_to_entity.get(r["to_id"], {"id": r["to_id"]}),
            "origin": r.get("origin"),
        }
        for r in bundle["data"].get("relationships", [])
        if r.get("edge_type") != "MENTIONS"
    ]
    ont_data = svc.describe_ontology(principal=principal).data
    ontology_summary = {
        "entity_types": [
            {"name": et["name"], "key_fields": et.get("key_fields", [])}
            for et in ont_data.get("entity_types", [])
        ],
        "relationship_types": [
            {
                "name": rt["name"],
                "from_types": rt.get("from_types", []),
                "to_types": rt.get("to_types", []),
            }
            for rt in ont_data.get("relationship_types", [])
        ],
        "sources": [
            {"name": s["name"], "source_type": s["source_type"]}
            for s in ont_data.get("sources", [])
        ],
    }

    passages_detail = [
        {"citation_id": p["citation_id"], "section": p["structure_path"], "text": p["text"]}
        for p in bundle["data"].get("passages", [])
    ]
    sql_tool_trace: list[dict[str, Any]] = []

    if isinstance(gateway, AIGatewayClient):
        context_payload = json.dumps(
            {
                "ontology": ontology_summary,
                "entities": entities_detail,
                "relationships": relationships_detail,
                "passages": passages_detail,
            },
            indent=2,
        )
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "Answer the user's question concisely and directly using the provided "
                    "Context Engine ontology (entity types, relationship types, sources), "
                    "graph entities (mapped attributes + source_system + source_item_id), "
                    "graph relationships, and LanceDB unstructured passages. "
                    "Use the ontology and relationships (e.g. Customer -[HAS_CONTRACT]-> Contract) "
                    "to see how entities and backing Iceberg tables connect across hops. "
                    "If the question asks for relational attributes that are NOT present in the "
                    "mapped entity attributes (for example: billing address, payment terms, "
                    "billing contact email, industry, region, auto-renew / automatic renewal, "
                    "discount cap, payment method, or legal entity), you MUST call the separate "
                    "Lakehouse SQL MCP tools (list_lakehouse_tables / describe_lakehouse_table / "
                    "run_lakehouse_sql) to discover all relevant tables (joining across related "
                    "tables such as crm.customers and crm.contracts when needed) using each "
                    "entity's source_item_id (such as customer_id='c-100' or contract_id='ctr-100') "
                    "and combine them with the LanceDB passages. "
                    "If all needed facts are already in the provided context, do NOT call SQL tools. "
                    "Cite sources inline using [citation_id], [Iceberg: <Entity>], or [SQL MCP: <table>]. "
                    "Never fabricate values."
                ),
            },
            {
                "role": "user",
                "content": f"Question: {question}\n\nContext Engine (Ontology + Graph + LanceDB):\n{context_payload}",
            },
        ]
        tools = sql_mcp.openai_tool_schemas() if sql_mcp is not None else None
        for _ in range(6):
            req_body: dict[str, Any] = {
                "model": gateway.settings.extraction_model,
                "temperature": 0.0,
                "messages": messages,
            }
            if tools:
                req_body["tools"] = tools
                req_body["tool_choice"] = "auto"
            resp = gateway._post_with_retry("chat/completions", req_body)
            msg = resp["choices"][0]["message"]
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls or sql_mcp is None:
                return str(msg.get("content") or "").strip(), sql_tool_trace

            messages.append(msg)
            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                raw_args = tc["function"].get("arguments") or "{}"
                fn_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                result = sql_mcp.call_tool(fn_name, fn_args)
                sql_tool_trace.append({"tool": fn_name, "arguments": fn_args, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": fn_name,
                        "content": json.dumps(result, default=str),
                    }
                )
        return "Unable to complete tool-augmented answer within step budget.", sql_tool_trace

    # Concise fallback summary when running without an LLM gateway
    lines: list[str] = []
    if entities_detail:
        lines.append("Relational (Iceberg mapped) facts:")
        for ed in entities_detail:
            attr_str = ", ".join(f"{k}={v}" for k, v in ed["attributes"].items()) or "no attributes"
            lines.append(f"  - {ed['type']} '{ed['label']}' (source_item_id={ed['source_item_id']}): {attr_str}")
    if sql_mcp is not None:
        q_low = question.lower()
        unmapped_hints = (
            "billing",
            "address",
            "payment",
            "discount",
            "auto_renew",
            "auto-renew",
            "auto renew",
            "automatic renewal",
            "legal",
            "industry",
            "region",
        )
        if any(h in q_low for h in unmapped_hints):
            cust_ids = list(
                dict.fromkeys(
                    str(ed["source_item_id"]).replace("'", "''")
                    for ed in entities_detail
                    if ed["type"] == "Customer" and ed.get("source_item_id")
                )
            )
            if cust_ids:
                in_clause = ", ".join(f"'{cid}'" for cid in cust_ids)
                sql = (
                    "SELECT c.customer_id, c.name, c.billing_address, c.payment_terms, "
                    "c.billing_contact_email, c.industry, c.region, "
                    "k.contract_id, k.auto_renew, k.discount_cap_pct, k.payment_method, k.legal_entity "
                    "FROM crm.customers c "
                    "LEFT JOIN crm.contracts k ON k.customer_id = c.customer_id "
                    f"WHERE c.customer_id IN ({in_clause})"
                )
                res = sql_mcp.call_tool("run_lakehouse_sql", {"sql": sql, "limit": 10})
                sql_tool_trace.append({"tool": "run_lakehouse_sql", "arguments": {"sql": sql}, "result": res})
                if res.get("rows"):
                    lines.append("Lakehouse SQL MCP (unmapped Iceberg columns):")
                    for row in res["rows"]:
                        lines.append(f"  - {json.dumps(row)}")
    if passages_detail:
        lines.append("Unstructured (LanceDB / Google Drive) excerpts:")
        for p in passages_detail[:3]:
            lines.append(f"  - [{p['citation_id']}] {p['text'].replace(chr(10), ' ')[:240]}")
    return (
        "\n".join(lines) if lines else "No matching context found for your permissions.",
        sql_tool_trace,
    )


def _print_correlated_answer(
    title: str,
    question: str,
    bundle: dict[str, Any],
    svc: QueryService,
    principal: VerifiedPrincipal,
    gateway: Any,
    *,
    sql_mcp: LakehouseSQLMCPServer | None = None,
    verbose: bool = False,
) -> None:
    answer, sql_trace = _synthesize_answer(
        question, bundle, svc, principal, gateway, sql_mcp=sql_mcp
    )
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")
    if sql_trace:
        print("\nSeparate Lakehouse SQL MCP Tool Calls:")
        for call in sql_trace:
            print(f"  -> {call['tool']}({json.dumps(call['arguments'])})")
    print(f"\nAnswer:\n{answer}\n")

    # Compact citations list
    seen_sources: set[str] = set()
    sources_out: list[str] = []
    for c in bundle.get("citations", []):
        key = f"{c['source_system']}: {c['title']} ({c['source_uri']})"
        if key not in seen_sources:
            seen_sources.add(key)
            sources_out.append(key)
    if sources_out:
        print("Sources:")
        for s in sources_out[:5]:
            print(f"  - {s}")

    if verbose:
        entities = bundle["data"].get("entities", [])
        rels = bundle["data"].get("relationships", [])
        passages = bundle["data"].get("passages", [])
        print(f"\n[verbose] Entities ({len(entities)}), Relationships ({len(rels)}), Passages ({len(passages)})")
        for e in entities:
            print(f"  - [{e['entity_type']}] {e['label']} (id={e['id']}, origin={e['origin']})")
        for r in rels:
            print(f"  - {r['from_id']} -[{r['edge_type']}]-> {r['to_id']} (origin={r['origin']})")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="End-to-end Lakekeeper (Iceberg) + Google Drive Context Engine demo"
    )
    parser.add_argument("--local-doc", action="store_true", help="Use bundled sample Google Doc")
    parser.add_argument("--google-creds", default="", help="Path to Google credentials JSON")
    parser.add_argument("--gdrive-folder-id", default="", help="Google Drive folder ID or URL")
    parser.add_argument("--delegated-user", default="", help="Optional Workspace delegated user email")
    parser.add_argument("--user-email", default="", help="End-user email for ACL principal context")
    parser.add_argument("--no-interactive", action="store_true", help="Skip interactive Q&A loop")
    parser.add_argument("--verbose", action="store_true", help="Show raw graph nodes/edges and debug logs")
    args = parser.parse_args()

    # Keep demo output focused on answers unless --verbose is requested
    log_level = logging.INFO if args.verbose else logging.WARNING
    logging.basicConfig(level=log_level)
    for noisy in ("httpx", "httpcore", "contextengine", "pyiceberg", "cocoindex"):
        logging.getLogger(noisy).setLevel(log_level)

    # Defaults targeting local kubo-datastack
    pg_rw = os.environ.get(
        "PG_RW_DSN", "postgresql://context_engine_rw:context_engine_rw@localhost:5432/context_engine"
    )
    pg_ro = os.environ.get(
        "PG_RO_DSN", "postgresql://context_engine_ro:context_engine_ro@localhost:5432/context_engine"
    )
    os.environ.setdefault("PG_RW_DSN", pg_rw)
    os.environ.setdefault("PG_RO_DSN", pg_ro)
    os.environ.setdefault("CONTEXTENGINE_ENV", "dev")
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "minioadmin")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "minioadmin")

    user_email = args.user_email or os.environ.get("DEMO_USER_EMAIL", "")
    if not user_email:
        user_email = (
            "alice@example.com"
            if args.no_interactive
            else _prompt("Your email (for ACL principal matching)", "alice@example.com")
        )

    # Auto-detect OPENROUTER_API_KEY if AI_GATEWAY_API_KEY is not explicitly set
    if not os.environ.get("AI_GATEWAY_API_KEY") and os.environ.get("OPENROUTER_API_KEY"):
        os.environ["AI_GATEWAY_API_KEY"] = os.environ["OPENROUTER_API_KEY"]
        os.environ.setdefault("AI_GATEWAY_BASE_URL", "https://openrouter.ai/api/v1")
        os.environ.setdefault("EXTRACTION_MODEL", "openai/gpt-4o-mini")
        os.environ.setdefault("EMBEDDING_MODEL", "openai/text-embedding-3-small")

    settings = Settings(
        lancedb_uri="./data/demo_lancedb",
        cocoindex_db_path="./data/demo_cocoindex.db",
    )

    # Optional LiteLLM AI Gateway setup
    gateway: Any
    if settings.ai_gateway_api_key is not None:
        print(f"Using LiteLLM AI Gateway at {settings.ai_gateway_base_url}")
        gateway = AIGatewayClient(settings)
    elif not args.no_interactive:
        gw_key = _prompt(
            "LiteLLM AI Gateway API key (press Enter to use local deterministic demo extractor)", ""
        )
        if gw_key:
            os.environ["AI_GATEWAY_API_KEY"] = gw_key
            settings = Settings(
                lancedb_uri="./data/demo_lancedb",
                cocoindex_db_path="./data/demo_cocoindex.db",
            )
            gateway = AIGatewayClient(settings)
        else:
            gateway = LocalDemoGateway()
    else:
        gateway = LocalDemoGateway()

    gdrive_conn, gdrive_mode = _setup_google_drive_connector(args, user_email)

    # Step 1: Seed Lakekeeper Iceberg tables
    _seed_lakekeeper_iceberg(settings)

    # Step 2: Connect to PostgreSQL 16 + Apache AGE and ensure migrations 001..005 are applied
    print("\n[2/5] Connecting to PostgreSQL 16 + Apache AGE and verifying migrations...")
    pg_db = PostgresDatabase(settings)
    applied = pg_db.run_migrations()
    print(f"  -> Migrations applied this run: {applied or ['already up to date']}")

    store = PostgresBackedStore(pg_db, readonly=False)
    store.load_from_postgres()
    lancedb = LanceDBTarget(
        uri=settings.lancedb_uri, storage_options=settings.lancedb_storage_options()
    )
    reg = RegistryStore(store)

    # Step 3: Register Ontology & Declarative Relational-to-Graph Mappings
    print("\n[3/5] Registering Ontology (Customer, Contract, Person) & Iceberg Mappings...")
    reg.create_entity_type(EntityTypeSpec(name="Customer", key_fields=["customer_id"]), activate=True)
    reg.create_entity_type(EntityTypeSpec(name="Contract", key_fields=["contract_id"]), activate=True)
    reg.create_entity_type(EntityTypeSpec(name="Person", key_fields=["name"]), activate=True)
    reg.create_relationship_type(
        RelationshipTypeSpec(name="HAS_CONTRACT", from_types=["Customer"], to_types=["Contract"]),
        activate=True,
    )
    reg.create_relationship_type(
        RelationshipTypeSpec(name="MANAGES", from_types=["Person"], to_types=["Customer"]),
        activate=True,
    )

    cust_src = reg.register_source(
        SourceSpec(name="crm_customers", source_type="iceberg", config={"table": "crm.customers"})
    )
    ctr_src = reg.register_source(
        SourceSpec(name="crm_contracts", source_type="iceberg", config={"table": "crm.contracts"})
    )
    reg.register_source(SourceSpec(name="gdrive_notes", source_type="gdrive", config={}))

    reg.create_mapping(
        MappingSpec(
            name="customers_map",
            source="crm_customers",
            table="crm.customers",
            node_mapping=NodeMappingSpec(
                source="crm_customers",
                entity_type="Customer",
                key=["customer_id"],
                label="name",
                aliases=["short_name"],
                properties={"tier": "tier", "arr": "arr", "renewal_date": "renewal_date"},
            ),
        ),
        source_id=cust_src.id,
        activate=True,
    )
    reg.create_mapping(
        MappingSpec(
            name="contracts_map",
            source="crm_contracts",
            table="crm.contracts",
            node_mapping=NodeMappingSpec(
                source="crm_contracts",
                entity_type="Contract",
                key=["contract_id"],
                label="title",
                properties={"seats": "seats", "sla": "sla", "status": "status"},
            ),
            edge_mappings=[
                EdgeMappingSpec(
                    to_entity_type="Customer",
                    to_key_columns=["customer_id"],
                    edge_type="HAS_CONTRACT",
                    direction="in",
                    on_missing_target="skip",
                )
            ],
        ),
        source_id=ctr_src.id,
        activate=True,
    )

    s3_key = (
        settings.aws_access_key_id.get_secret_value()
        if settings.aws_access_key_id is not None
        else "minioadmin"
    )
    s3_secret = (
        settings.aws_secret_access_key.get_secret_value()
        if settings.aws_secret_access_key is not None
        else "minioadmin"
    )
    cust_conn = IcebergSourceConnector(
        source_name="crm_customers",
        lakekeeper_uri=settings.lakekeeper_uri,
        warehouse=settings.lakekeeper_warehouse,
        table="crm.customers",
        s3_endpoint=settings.s3_endpoint,
        aws_access_key_id=s3_key,
        aws_secret_access_key=s3_secret,
        allowed_principals=[f"user:{user_email}"],
    )
    ctr_conn = IcebergSourceConnector(
        source_name="crm_contracts",
        lakekeeper_uri=settings.lakekeeper_uri,
        warehouse=settings.lakekeeper_warehouse,
        table="crm.contracts",
        s3_endpoint=settings.s3_endpoint,
        aws_access_key_id=s3_key,
        aws_secret_access_key=s3_secret,
        allowed_principals=[f"user:{user_email}"],
    )

    # Step 4: Execute Real CocoIndex v1.3 Incremental Flows
    print(f"\n[4/5] Running CocoIndex v1.3 flows (Iceberg x2 + {gdrive_mode})...")
    with CocoIndexFlowOrchestrator(
        store=store,
        lancedb_target=lancedb,
        gateway=gateway,
        sources={
            "crm_customers": cust_conn,
            "crm_contracts": ctr_conn,
            "gdrive_notes": gdrive_conn,
        },
        settings=settings,
        registry=reg,
    ) as orch:
        for summary in orch.run_all():
            print(
                f"  -> [{summary.flow_name}] {summary.source_name}: "
                f"vertices={summary.stats.vertices_written}, edges={summary.stats.edges_written}, "
                f"chunks={summary.stats.chunks_written}, mentions_linked={summary.stats.mentions_linked}"
            )

    # Step 5: Run Correlated Sample Use Cases
    print("\n[5/5] Running Sample Cross-Source Correlation Use Cases...")
    svc = QueryService(store, lancedb, settings=settings, gateway=gateway)
    sql_mcp = LakehouseSQLMCPServer(LakehouseSQLService(settings), require_auth=False)
    principal = VerifiedPrincipal(
        user_id=user_email,
        email=user_email,
        principals=("public", f"user:{user_email}", f"domain:{user_email.split('@')[-1]}"),
    )

    # Use Case 1: Correlate Iceberg Customer/Contract financials with Google Drive renewal notes
    uc1_q = (
        "What is Acme Corp's contract tier, ARR, and seat count, "
        "and what renewal expansion or SOC2 blockers were noted?"
    )
    uc1 = svc.get_context(
        principal=principal,
        question=uc1_q,
        view="resolved",
        max_hops=2,
    ).to_dict()
    _print_correlated_answer(
        "Use Case 1: Correlated Iceberg Financials + Google Drive Renewal Context",
        uc1_q,
        uc1,
        svc,
        principal,
        gateway,
        sql_mcp=sql_mcp,
        verbose=args.verbose,
    )

    # Use Case 2: Inspect unified Acme Corp entity card (Iceberg attributes + Drive MENTIONS)
    acme_hits = svc.find_entities(principal=principal, query="Acme", entity_type="Customer").data["entities"]
    if acme_hits:
        acme_id = acme_hits[0]["id"]
        card = svc.get_entity(principal=principal, entity_id=acme_id, view="resolved").data["entity"]
        print(f"\n{'=' * 72}\nUse Case 2: Unified Entity Card for {card['label']} ({acme_id})\n{'=' * 72}")
        print("  Iceberg Relational Attributes (mapped subset only):")
        for attr_k, attr_v in card["attributes"].items():
            print(f"    - {attr_k}: {attr_v['value']} (origin={attr_v['origin']})")
        print(f"  Relationship Counts: {card['relationship_counts']}")
        print(f"  Google Drive MENTIONS ({len(card['mentions'])}):")
        for m in card["mentions"]:
            print(f"    - [{m['citation_id']}] {m['excerpt'][:160]}...")

    # Use Case 3: Verify ACL Zero-Leakage for an unauthorized user
    outsider = VerifiedPrincipal(
        user_id="outsider@other.com",
        email="outsider@other.com",
        principals=("public", "user:outsider@other.com"),
    )
    uc3 = svc.get_context(
        principal=outsider,
        question="What is Acme Corp's ARR and SOC2 blocker?",
        view="resolved",
    ).to_dict()
    print(f"\n{'=' * 72}\nUse Case 3: ACL Zero-Leakage Check (outsider@other.com)\n{'=' * 72}")
    print(
        f"  Visible entities={len(uc3['data']['entities'])}, "
        f"visible passages={len(uc3['data']['passages'])} (expected: 0, 0)"
    )

    # Use Case 4: Unmapped Iceberg columns (via separate SQL MCP tool) + LanceDB unstructured notes
    uc4_q = (
        "For Acme Corp, what are their billing address, payment terms, and contract discount cap, "
        "and does their requested Q1 renewal discount fit within that cap given the renewal notes?"
    )
    uc4 = svc.get_context(
        principal=principal,
        question=uc4_q,
        view="resolved",
        max_hops=2,
    ).to_dict()
    _print_correlated_answer(
        "Use Case 4: Unmapped Iceberg Columns (Separate SQL MCP) + LanceDB Unstructured Notes",
        uc4_q,
        uc4,
        svc,
        principal,
        gateway,
        sql_mcp=sql_mcp,
        verbose=args.verbose,
    )

    if not args.no_interactive:
        print("\n=== Interactive GraphRAG + Lakehouse SQL MCP Q&A (type 'quit' to exit) ===")
        while True:
            q = input("\nAsk a question: ").strip()
            if not q or q.lower() in {"quit", "exit"}:
                break
            ans = svc.get_context(principal=principal, question=q, view="resolved", max_hops=2).to_dict()
            _print_correlated_answer(
                f"Question: {q}", q, ans, svc, principal, gateway, sql_mcp=sql_mcp, verbose=args.verbose
            )

    gateway.close()
    lancedb.close()
    store.close()


if __name__ == "__main__":
    main()
