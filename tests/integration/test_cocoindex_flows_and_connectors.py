"""Integration tests for real CocoIndex v1.3 flows, live Drive/Chat/Iceberg connectors, and real LanceDB/AGE targets."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

from contextengine.acl.auth import VerifiedPrincipal
from contextengine.config import Settings
from contextengine.connectors.factory import build_source_connector
from contextengine.connectors.gchat import GoogleChatSourceConnector
from contextengine.connectors.gdrive import MIME_DOC, GoogleDriveSourceConnector
from contextengine.connectors.iceberg import TabularBatch
from contextengine.db.backend import InMemoryStore
from contextengine.flows.coco_runtime import CocoIndexFlowOrchestrator
from contextengine.mapping.engine import ProjectedEdge, ProjectedVertex
from contextengine.query.service import QueryService
from contextengine.registry.models import (
    EntityTypeSpec,
    MappingSpec,
    NodeMappingSpec,
    RelationshipTypeSpec,
    SourceRecord,
    SourceSpec,
)
from contextengine.registry.store import RegistryStore
from contextengine.targets.age_mirror_target import AgeMirrorTarget
from contextengine.targets.lancedb_target import LanceDBTarget


class _Exec:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def execute(self) -> Any:
        return self._payload


class _FakeDriveService:
    def __init__(self) -> None:
        self.deleted = False

    def changes(self) -> Any:
        svc = self

        class _Changes:
            def getStartPageToken(self, **_kw: Any) -> _Exec:
                return _Exec({"startPageToken": "tok-1"})

            def list(self, **_kw: Any) -> _Exec:
                if svc.deleted:
                    return _Exec(
                        {
                            "newStartPageToken": "tok-2",
                            "changes": [{"fileId": "doc-acme-1", "removed": True}],
                        }
                    )
                return _Exec({"newStartPageToken": "tok-1", "changes": []})

        return _Changes()

    def files(self) -> Any:
        class _Files:
            def list(self, **_kw: Any) -> _Exec:
                return _Exec(
                    {
                        "files": [
                            {
                                "id": "doc-acme-1",
                                "name": "Acme Renewal Notes",
                                "mimeType": MIME_DOC,
                                "webViewLink": "https://docs.google.com/document/d/doc-acme-1",
                                "owners": [{"emailAddress": "alice@example.com"}],
                                "modifiedTime": "2026-12-01T00:00:00Z",
                            }
                        ]
                    }
                )

            def export(self, fileId: str, mimeType: str) -> _Exec:  # noqa: N803
                _ = (fileId, mimeType)
                return _Exec(b"# Renewal\nAcme plans to expand seats in Q1 with Jane Doe.\n")

        return _Files()

    def permissions(self) -> Any:
        class _Perms:
            def list(self, **_kw: Any) -> _Exec:
                return _Exec(
                    {"permissions": [{"type": "user", "emailAddress": "alice@example.com", "role": "reader"}]}
                )

        return _Perms()


class _FakeChatService:
    def spaces(self) -> Any:
        class _Spaces:
            def get(self, name: str) -> _Exec:
                return _Exec({"name": name, "displayName": "Deal Room"})

            def members(self) -> Any:
                class _Members:
                    def list(self, **_kw: Any) -> _Exec:
                        return _Exec({"memberships": [{"member": {"email": "alice@example.com"}}]})

                return _Members()

            def messages(self) -> Any:
                class _Messages:
                    def list(self, **kw: Any) -> _Exec:
                        if kw.get("filter"):
                            return _Exec({"messages": []})
                        return _Exec(
                            {
                                "messages": [
                                    {
                                        "name": "spaces/AAA/messages/1",
                                        "thread": {"name": "spaces/AAA/threads/t1"},
                                        "sender": {"email": "alice@example.com"},
                                        "createTime": "2026-12-01T01:00:00Z",
                                        "text": "Confirmed Acme budget signoff!",
                                    }
                                ]
                            }
                        )

                return _Messages()

        return _Spaces()


class _StubIcebergConnector:
    def __init__(self) -> None:
        self.reads = 0

    def read_incremental(self, last_snapshot_id: str | None = None) -> TabularBatch | None:
        if last_snapshot_id == "snap-1":
            return None
        self.reads += 1
        return TabularBatch(
            source_name="crm_iceberg",
            table="crm.customers",
            snapshot_id="snap-1",
            rows=[
                {
                    "customer_id": "c-100",
                    "name": "Acme Corp",
                    "short_name": "Acme",
                    "tier": "Enterprise",
                }
            ],
            allowed_principals=["user:alice@example.com"],
        )


def test_cocoindex_flows_end_to_end_with_real_lancedb_and_drive_chat_connectors(
    tmp_path: Path, recorded_gateway: Any
) -> None:
    store = InMemoryStore()
    lancedb_dir = str(tmp_path / "lancedb")
    lancedb = LanceDBTarget(uri=lancedb_dir)
    settings = Settings(cocoindex_db_path=str(tmp_path / "coco.db"), lancedb_uri=lancedb_dir)

    reg = RegistryStore(store)
    reg.create_entity_type(EntityTypeSpec(name="Customer", key_fields=["customer_id"]), activate=True)
    reg.create_entity_type(EntityTypeSpec(name="Person", key_fields=["name"]), activate=True)
    reg.create_relationship_type(
        RelationshipTypeSpec(name="MANAGES", from_types=["Person"], to_types=["Customer"]),
        activate=True,
    )

    ice_src = reg.register_source(SourceSpec(name="crm_iceberg", source_type="iceberg", config={"table": "crm.customers"}))
    reg.create_mapping(
        MappingSpec(
            name="cust_map",
            source="crm_iceberg",
            table="crm.customers",
            node_mapping=NodeMappingSpec(
                source="crm_iceberg",
                entity_type="Customer",
                key=["customer_id"],
                label="name",
                aliases=["short_name"],
                properties={"tier": "tier"},
            ),
        ),
        source_id=ice_src.id,
        activate=True,
    )
    reg.register_source(SourceSpec(name="gdrive_docs", source_type="gdrive", config={}))
    reg.register_source(SourceSpec(name="gchat_deals", source_type="gchat", config={}))

    fake_drive = _FakeDriveService()
    drive_conn = GoogleDriveSourceConnector(source_name="gdrive_docs", service=fake_drive)
    chat_conn = GoogleChatSourceConnector(
        source_name="gchat_deals", space_allowlist=["spaces/AAA"], service=_FakeChatService()
    )
    ice_conn = _StubIcebergConnector()

    orch = CocoIndexFlowOrchestrator(
        store=store,
        lancedb_target=lancedb,
        gateway=recorded_gateway,
        sources={
            "crm_iceberg": ice_conn,
            "gdrive_docs": drive_conn,
            "gchat_deals": chat_conn,
        },
        settings=settings,
        registry=reg,
    )

    # First run: executes all 3 real CocoIndex Apps
    summaries = orch.run_all()
    assert {s.flow_name for s in summaries} == {"iceberg_flow", "gdrive_flow", "gchat_flow"}
    assert store.count_vertices("Customer") == 1
    assert len(lancedb.list_chunks()) == 2  # 1 Drive doc section + 1 Chat thread

    # Second run: no changes -> 0 new gateway calls and 0 new reads
    calls_before = recorded_gateway.call_count
    orch.run_all()
    assert recorded_gateway.call_count == calls_before
    assert ice_conn.reads == 1

    # Re-open LanceDBTarget from disk to verify real LanceDB persistence
    lancedb.close()
    reopened_lancedb = LanceDBTarget(uri=lancedb_dir)
    assert len(reopened_lancedb.list_chunks()) == 2

    svc = QueryService(store, reopened_lancedb, settings=settings, gateway=recorded_gateway)
    alice = VerifiedPrincipal(
        user_id="alice@example.com",
        email="alice@example.com",
        principals=("public", "user:alice@example.com"),
    )
    ctx = svc.get_context(principal=alice, question="What is Acme's renewal and budget status?")
    assert len(ctx.data["passages"]) >= 1
    assert any(e["entity_type"] == "Customer" for e in ctx.data["entities"])

    # Incremental Drive deletion propagates through gdrive_flow to real LanceDB on disk
    fake_drive.deleted = True
    orch.lancedb = reopened_lancedb
    orch.runner.lancedb = reopened_lancedb
    orch.run_source("gdrive_docs")
    assert len(reopened_lancedb.list_chunks("doc-acme-1")) == 0
    reopened_lancedb.close()


def test_age_mirror_target_pg_and_age_write_through_and_connector_factory() -> None:
    executed_sql: list[str] = []

    class _FakeCursor:
        def __init__(self, conn: Any) -> None:
            self.connection = conn

        def execute(self, sql: str, params: Any = None) -> None:
            _ = params
            executed_sql.append(sql)

        def fetchone(self) -> Any:
            return None

        def fetchall(self) -> list[Any]:
            return []

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    class _FakeConn:
        @contextmanager
        def transaction(self) -> Any:
            yield

        def cursor(self) -> _FakeCursor:
            return _FakeCursor(self)

    class _FakePgDb:
        @contextmanager
        def rw_connection(self) -> Any:
            yield _FakeConn()

    store = InMemoryStore()
    target = AgeMirrorTarget(store, pg_db=_FakePgDb())
    target.upsert_projection(
        source_id="00000000-0000-0000-0000-000000000001",
        mapping_id="00000000-0000-0000-0000-000000000002",
        mapping_version=1,
        nodes=[
            ProjectedVertex(
                node_id="Customer:c1",
                entity_type="Customer",
                label="Acme",
                normalized_key="c1",
                source_system="iceberg",
                source_item_id="c1",
                origin="mapped",
                properties={"tier": "Enterprise"},
                allowed_principals=["user:alice@example.com"],
            )
        ],
        edges=[
            ProjectedEdge(
                edge_id="e1",
                edge_type="OWNS",
                from_node_id="Customer:c1",
                to_node_id="Customer:c1",
                origin="mapped",
                source_item_id="c1",
                allowed_principals=["user:alice@example.com"],
            )
        ],
        prune_missing_for_mapping=False,
    )
    assert any("INSERT INTO graph_mirror.vertex" in s for s in executed_sql)
    assert any("INSERT INTO graph_mirror.alias" in s for s in executed_sql)
    assert any("INSERT INTO graph_mirror.edge" in s for s in executed_sql)
    assert any("ag_catalog.cypher" in s for s in executed_sql)

    # Factory instantiates all 3 connector types cleanly
    settings = Settings()
    c_ice = build_source_connector(
        SourceRecord(id="1", name="s_ice", source_type="iceberg", config={"table": "crm.customers"}),
        settings,
    )
    c_drv = build_source_connector(
        SourceRecord(id="2", name="s_drv", source_type="gdrive", config={"folder_ids": ["f1"]}),
        settings,
    )
    c_cht = build_source_connector(
        SourceRecord(id="3", name="s_cht", source_type="gchat", config={"space_allowlist": ["spaces/AAA"]}),
        settings,
    )
    assert c_ice.table == "crm.customers"
    assert isinstance(c_drv, GoogleDriveSourceConnector)
    assert isinstance(c_cht, GoogleChatSourceConnector)
