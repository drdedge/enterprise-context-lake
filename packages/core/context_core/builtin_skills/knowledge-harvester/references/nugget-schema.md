# Knowledge Nugget Schema & Submission Contract

Reference specification for submitting BYO-Traces knowledge nuggets to **Enterprise Context Lake** via REST, FastMCP tools, or Server-Side Code Mode.

## Canonical Enums

| Field | Allowed Values |
|---|---|
| `kind` (`NuggetKind`) | `correction`, `schema_drift`, `nuance`, `conflict`, `workflow_pattern` |
| `status` (`NuggetStatus`) | `ingested`, `proposed`, `ratified`, `rejected`, `archived` |
| `source_platform` (`TraceSourcePlatform`) | `langsmith`, `langfuse`, `phoenix`, `braintrust`, `datadog`, `otel`, `local_harness`, `manual`, `other` |
| `wall_side` (`WallSide`) | `public_side`, `private_side`, `above_the_wall` |

## `clarifications` Element Schema (`NuggetClarification`)

Every Q&A exchange captured during the interactive clarification interview is serialized as:

```json
{
  "question": "Does this rule apply at the fund_family level or only to a single legal vehicle?",
  "answer": "Applies across the entire fund_family for CRM opportunity mapping.",
  "answered_by": "user:ops-analyst",
  "answered_at": "2026-03-01T15:30:00Z"
}
```

- `question` (`str`, required): Concise question asked to the user.
- `answer` (`str`, required): User's verbatim or confirmed answer.
- `answered_by` (`str | null`, optional): Principal ID or display handle of the responder.
- `answered_at` (`ISO-8601 UTC string`, optional): Timestamp when the clarification was confirmed.

## REST API Contract — `POST /api/v1/knowledge/nuggets`

### Request Body (`KnowledgeNuggetCreateInput`)

| Field | Type | Required | Notes |
|---|---|---|---|
| `kind` | `NuggetKind` | Yes | Classification of the harvested finding. |
| `title` | `str` | No | Short human-readable summary for the steward triage queue. |
| `trace_id` | `str \| null` | No | External trace or span identifier in your observability platform. |
| `trace_url` | `str \| null` | No | Public `http://` or `https://` deep link back to your trace (never localhost/private IP; secret query params stripped). |
| `source_platform` | `TraceSourcePlatform` | No | Originating platform (defaults to `local_harness` / `manual` when omitted). |
| `skill_id` | `str \| null` | No | Target skill slug (e.g., `crm-fund-mapping`). |
| `knowledge_item_id` | `str \| null` | No | Target `KnowledgeItem` ID (e.g., `kf:skill-crm-fund-mapping`). |
| `entity_key` | `str \| null` | No | Optional canonical entity key (e.g., `issuer:acme-corp`). |
| `section_id` | `str \| null` | No | Markdown heading slug or title to patch (e.g., `step-by-step-procedure`). |
| `snippet_excerpt` | `str` | Yes | Grounded evidence excerpt observed in local tools, docs, or traces. |
| `suggested_fix` | `str` | Yes | Proposed Markdown redline, correction, or guidance update. |
| `clarifications` | `list[NuggetClarification]` | No | Resolved Q&A clarifications from the user interview. |
| `tags` | `list[str]` | No | Optional filter tags (e.g., `["crm", "schema-drift"]`). |
| `wall_side` | `WallSide \| null` | No | Inherits target's `wall_side` fail-closed; never downgraded below target. |
| `read_acl_groups` | `list[str] \| null` | No | Explicit read groups when creating a standalone nugget. |
| `write_acl_groups` | `list[str] \| null` | No | Explicit write/steward groups when creating a standalone nugget. |
| `auto_propose` | `bool` | No | Default `true`. Routes immediately into an ADR-007 `ChangeSet` redline. |

### Response (`201 Created`)

```json
{
  "nugget": {
    "nugget_id": "nug-...",
    "kind": "correction",
    "status": "proposed",
    "title": "...",
    "trace_id": "tr_123",
    "trace_url": "https://smith.langchain.com/...",
    "source_platform": "langsmith",
    "skill_id": "crm-fund-mapping",
    "knowledge_item_id": "kf:skill-crm-fund-mapping",
    "entity_key": null,
    "section_id": "step-by-step-procedure",
    "snippet_excerpt": "...",
    "suggested_fix": "...",
    "clarifications": [],
    "tags": [],
    "wall_side": "public_side",
    "read_acl_groups": ["firm-all"],
    "write_acl_groups": ["fund-stewards"],
    "submitted_by": "user:ops-analyst",
    "agent_id": null,
    "run_id": null,
    "change_set_id": "chg-...",
    "claim_id": null,
    "content_sha256": "...",
    "created_at": "2026-03-01T15:31:00Z",
    "updated_at": "2026-03-01T15:31:00Z"
  },
  "change_set": { "change_id": "chg-...", "status": "proposed" },
  "change_id": "chg-...",
  "receipt_id": "rcpt-...",
  "data_epoch": 2
}
```

### Status Codes

- `201 Created`: Nugget persisted (and `ChangeSet` opened when `auto_propose=true`) with SHA-256 `receipt_id`.
- `401 Unauthorized`: Caller principal is missing, invalid, or revoked.
- `403 Forbidden`: Caller attempted a `wall_side` downgrade or lacks write permission for the requested wall.
- `404 Not Found`: Explicit target (`skill_id`, `knowledge_item_id`, or `entity_key`) does not exist or is outside the caller's ACL/wall clearance (uniform response for zero existence leakage).
- `422 Unprocessable Entity`: Invalid enum value, missing required fields, or `trace_url` failed scheme/SSRF validation.

## MCP Tool (`flag_knowledge_gap`) & Code Mode (`lake.flagKnowledgeGap`)

The upgraded `flag_knowledge_gap` tool preserves all legacy parameters and accepts BYO-Traces nugget fields directly:

| Parameter | Type | Default | Purpose |
|---|---|---|---|
| `subject_key_or_topic` | `str \| null` | `null` | Entity key or topic name (legacy & cross-linking). |
| `kind` | `gap \| stale \| wrong \| observation \| correction \| schema_drift \| nuance \| conflict \| workflow_pattern` | `"gap"` | Using a nugget kind routes directly through `KnowledgeNuggetService`. |
| `description` | `str` | `""` | Human summary or fallback description. |
| `severity` | `low \| medium \| high` | `"medium"` | Legacy gap severity indicator. |
| `suggested_source` | `str \| null` | `null` | Optional source reference or URI. |
| `trace_id` | `str \| null` | `null` | External trace/span ID. |
| `trace_url` | `str \| null` | `null` | Sanitized public `http(s)` trace link. |
| `source_platform` | `TraceSourcePlatform \| null` | `null` | Originating trace platform. |
| `skill_id` | `str \| null` | `null` | Target skill slug. |
| `knowledge_item_id` | `str \| null` | `null` | Target `KnowledgeItem` ID. |
| `section_id` | `str \| null` | `null` | Target Markdown section slug/title. |
| `snippet_excerpt` | `str \| null` | `null` | Observed evidence excerpt. |
| `suggested_fix` | `str \| null` | `null` | Proposed redline update. |
| `clarifications` | `list[dict[str, str]] \| null` | `null` | User Q&A clarifications. |
| `auto_propose` | `bool` | `true` | Automatically open an ADR-007 `ChangeSet` proposal. |

When routed as a nugget, the return object preserves legacy keys (`quarantined`, `kind`, `severity`, `claim`, `conflict_detected`, `conflict_set_id`, `data_epoch`, `policy_epoch`, `receipt_id`) and adds `nugget`, `nugget_id`, `change_set_id`, `change_id`, and `status`.

## SSRF & Secret-Stripping Hygiene (`trace_url`)

Enterprise Context Lake enforces `validate_no_ssrf` and `sanitize_uri_secrets` on every `trace_url`:

1. Only `http://` and `https://` schemes are permitted (`file://`, `javascript:`, `data:`, `gopher://` are rejected).
2. Loopback (`127.0.0.1`, `localhost`, `::1`), RFC1918 private networks (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), link-local, and cloud metadata endpoints (`169.254.169.254`, `metadata.google.internal`) are rejected fail-closed.
3. Sensitive query parameters (`token`, `api_key`, `key`, `secret`, `password`, `sig`, `signature`, `auth`, `access_token`, `session`, `jwt`) and embedded `user:pass@` URL credentials MUST be stripped prior to submission.
