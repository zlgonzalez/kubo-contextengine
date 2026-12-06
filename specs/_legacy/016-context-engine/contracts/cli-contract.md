# CLI Contract: `kubo-ctx`

**Framework**: Typer (Python 3.12+)
**Global Flags**:
- `--json`: Emit machine-readable JSON to `stdout` (errors to `stderr`).
- `--dry-run`: Validate and preview mutations without writing to PostgreSQL, AGE, or LanceDB (supported on all mutating commands).
- `--config <path>`: Optional config file override.

**Exit Codes**:
- `0`: Success
- `1`: General / runtime error
- `2`: Validation / schema / argument error
- `3`: Auth / permission error (`FORBIDDEN`)
- `4`: Dry-run detected violations (e.g., mapping preview errors)

---

## Command Tree

### 1. `kubo-ctx entity-type`
- `create --file <yaml|json>` (or flags `--name`, `--key`, `--attr`, `--alias`, `--guidance`)
- `list [--status active|draft|deprecated]`
- `show <name> [--version N]`
- `update <name> --file <yaml|json>` (creates new draft/active version; validates non-breaking)
- `validate --file <yaml|json>`
- `activate <name> --version N`
- `deprecate <name>`
- `delete <name>` (only if unused/draft)
- `export <name> [--output <path>]`
- `import --file <yaml|json>`

### 2. `kubo-ctx relationship-type`
- `create | list | show | update | validate | activate | deprecate | export | import`

### 3. `kubo-ctx source`
- `add --name <name> --type iceberg|gdrive|gchat --config <yaml|json>`
- `list`
- `show <name>`
- `test <name>` (verifies connectivity, credentials, catalog/folder/space access)
- `remove <name>`

### 4. `kubo-ctx mapping`
- `create --file <yaml|json>`
- `list [--source <name>] [--status active|draft|deprecated]`
- `show <name> [--version N]`
- `suggest --source <name> [--table <ns.tbl>] [--output <path>]`
- `validate --file <yaml|json>`
- `preview --file <yaml|json> [--sample-rows 20]` (prints proposed nodes/edges + violations; writes nothing)
- `activate <name> --version N`
- `deprecate <name>`
- `export <name>` / `import --file <yaml|json>`

### 5. `kubo-ctx extract`
- `preview --source <name> --item <id>` or `preview --text-file <path>` (prints detected mentions, candidate links, scores; writes nothing)
- `test --sample <labeled.jsonl> [--ruleset <name>]` (reports precision, recall, F1)
- `run [--source <name>] [--full | --incremental]`

### 6. `kubo-ctx linkage`
- `ruleset create | list | show | validate | activate | deprecate`
- `ruleset test <name> --sample <labeled.jsonl> [--sweep]` (precision, recall, F1, confusion matrix, threshold sweep)
- `run [--ruleset <name>] [--full | --incremental]`
- `review list [--kind pair|mention] [--status pending]`
- `review show <review_id>`
- `review accept <review_id> [--target <node_id>] [--note <text>]`
- `review reject <review_id> [--note <text>]`
- `review undo <decision_id> [--note <text>]`
- `cluster list [--entity-type <type>] [--min-size 2]`
- `cluster show <cluster_id>`
- `cluster explain <node_a_id> <node_b_id>` (prints per-field scores + `SAME_AS` path)

### 7. `kubo-ctx sync`
- `run [--source <name>] [--full | --incremental]`
- `status` (per-source last sync, watermark, pending extraction/linkage lag)
- `watch [--interval 60s]`

### 8. `kubo-ctx serve`, `kubo-ctx serve-sql` & `kubo-ctx query`
- `serve [--mcp stdio|http] [--api] [--host 0.0.0.0] [--port 8080]`
- `serve-sql [--mcp stdio]` — starts the separate read-only Lakehouse SQL MCP server (`kubo-lakehouse-sql`) over Lakekeeper Apache Iceberg tables (`list_lakehouse_tables`, `describe_lakehouse_table`, `run_lakehouse_sql`) with OIDC auth, read-only SQLite authorizer + timeout guardrails, and optional table ACLs so agents can query unmapped relational columns alongside Context Engine graph/LanceDB context.
- `query ontology [--as <principal>] [--json]`
- `query search <text> [--source-type ...] [--entity-id ...] [--view raw|resolved] [--as <principal>] [--json]`
- `query entities [--type ...] [--query ...] [--view raw|resolved] [--as <principal>] [--json]`
- `query entity <id> [--view raw|resolved] [--as <principal>] [--json]`
- `query neighbors <id> [--rel ...] [--hops 1] [--include-mentions] [--view raw|resolved] [--as <principal>] [--json]`
- `query paths <from_id> <to_id> [--hops 3] [--include-mentions] [--view raw|resolved] [--as <principal>] [--json]`
- `query context <question> [--token-budget 4000] [--view raw|resolved] [--as <principal>] [--json]`
- `query graph --template <name> --params <json> [--view raw|resolved] [--as <principal>] [--json]`
- `query provenance <id> --kind entity|edge|mention|chunk [--as <principal>] [--json]`
- `query audit list [--principal ...] [--since ...] [--limit 50]`
- `query audit show <request_id>`

### 9. `kubo-ctx eval`
- `eval run <questions.yaml> [--as <principal>] [--output <path>]`
- `eval compare <run_id_a> <run_id_b>`
