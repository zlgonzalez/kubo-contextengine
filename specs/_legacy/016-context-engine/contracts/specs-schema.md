# Declarative Spec Schemas (YAML/JSON)

Operator-authored definitions validated by Pydantic before persisting to `registry.*`.

## 1. EntityType Spec
```yaml
name: Customer
key_fields: [customer_id]
aliases: [Client, Account]
extraction_guidance: "Companies or organizations that purchase or use our products."
examples: ["Acme Corp", "Acme"]
attributes:
  - name: customer_id
    type: string
    required: true
  - name: name
    type: string
    required: true
  - name: tier
    type: string
    required: false
survivorship:
  default_strategy: mapped_first
  source_order: [iceberg_crm, gdrive_sheets, extracted]
  overrides:
    tier: most_recent
```

## 2. MappingSpec (Relational-to-Graph)
```yaml
name: crm_customers_and_orders
source: iceberg_crm
table: lakehouse.public.orders
filter:
  column: status
  op: "!="
  value: "cancelled"
node_mapping:
  entity_type: Order
  key: [order_id]
  label: { column: order_number, transforms: [trim] }
  aliases: []
  properties:
    total_usd: { column: amount_cents, transforms: [{ op: cast, to: float }] }
    status: { column: status, transforms: [trim, lower] }
edge_mappings:
  - edge_type: PLACED_BY
    direction: out
    to_entity_type: Customer
    to_key_columns: [customer_id]
    on_missing_target: create_stub_node   # skip | create_stub_node | error
    properties:
      ordered_at: { column: created_at }
column_to_node:
  - column: region
    entity_type: Region
    edge_type: IN_REGION
    transforms: [trim, upper]
# For M:N join tables, use `join_table_mapping` instead of `node_mapping`:
# join_table_mapping:
#   from_entity_type: Person
#   from_key_columns: [person_id]
#   to_entity_type: Project
#   to_key_columns: [project_id]
#   edge_type: WORKS_ON
#   properties: { role: { column: role } }
```
Allowed deterministic transforms: `rename`, `cast`, `trim`, `lower`, `upper`, `regex_extract`, `concat`, `constant`, `coalesce`.

## 3. LinkageRuleset Spec
```yaml
name: customer_cross_source
kind: pair               # pair | mention
engine: sql              # sql | splink
entity_types: [Customer]
max_block_size: 500
blocking:
  - type: normalized_exact
    field: email_domain
  - type: trigram
    field: label
    min_similarity: 0.45
comparisons:
  - field: label
    comparator: jaro_winkler   # exact | normalized_exact | jaro_winkler | trigram | levenshtein | numeric_tolerance | date_proximity | embedding_cosine
    weight: 0.55
  - field: email_domain
    comparator: normalized_exact
    weight: 0.35
  - field: description
    comparator: embedding_cosine
    weight: 0.10
thresholds:
  match: 0.85
  possible: 0.65
```

## 4. EvalQuestionSet Spec
```yaml
name: core_customer_qa
questions:
  - id: q1
    question: "Which projects does the customer that Jane Doe works for have open incidents on?"
    view: resolved
    expected_entity_ids: ["Customer:...", "Project:..."]
    expected_source_uris: ["https://docs.google.com/document/d/..."]
    expected_path_types: ["WORKS_ON", "HAS_INCIDENT"]
    min_recall_at_k: 0.8
```
