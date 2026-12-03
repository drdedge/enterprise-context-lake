# Steward Triage & Curator Operations Runbook

Operational reference for **Enterprise Context Lake** stewards reviewing BYO-Traces knowledge nuggets and managing `CuratorConfig`, `CuratorScheduler`, and fail-closed OTel telemetry.

## 1. Knowledge Nugget Triage Endpoints (Item 1)

| Endpoint | Method | Access | Purpose |
|---|---|---|---|
| `/api/v1/knowledge/nuggets` | `GET` | Any active principal (post-ACL) | Filter by `status`, `kind`, `skill_id`, `knowledge_item_id`, `source_platform`, `wall_side`, `limit`. Returns `nuggets`, `total`, and post-ACL `counts_by_status`. |
| `/api/v1/knowledge/nuggets/{nugget_id}` | `GET` | Authorized reader (`404` otherwise) | Returns `{"nugget": ..., "change_set": ...}` including word-level ADR-007 redline diffs. |
| `/api/v1/knowledge/nuggets/{nugget_id}/propose` | `POST` | Authorized caller (`404` otherwise) | Routes an `ingested` nugget into a new `proposed` ADR-007 `ChangeSet` targeting `section_id`. Returns `201 Created`. |
| `/api/v1/knowledge/nuggets/{nugget_id}/triage` | `POST` | Steward-only (`403` non-steward, `404` unauthorized nugget) | Accepts `{"action": "approve" \| "reject" \| "archive", "comment": "..."}`. Delegates approve/reject to `ChangeSetService`, syncs nugget status, and bumps `data_epoch` across SQLite and OKF Markdown Vault on ratification. |

### Steward Verification Checklist Before Approving a Nugget

1. **Evidence & provenance**: Confirm `snippet_excerpt`, `source_platform`, and `trace_url` (if present) substantiate `suggested_fix`.
2. **Clarifications**: Verify `clarifications[]` resolved scope, granularity, and bitemporal valid-time ambiguity.
3. **Wall-side integrity**: Confirm no restricted or confidential information is being proposed into a `public_side` skill or knowledge item.
4. **Redline diff quality**: Inspect `change_set` redline sections to verify only the intended `section_id` is modified cleanly.
5. **Downstream propagation**: Ratification triggers `SkillContextService.notify_for_target_change`, notifying subscribed skills over SEP-3415 / FastMCP resource updates.

## 2. Curator Configuration & Scheduler Endpoints (Item 3)

| Endpoint | Method | Access | Purpose |
|---|---|---|---|
| `/api/v1/curator/config` | `GET` | Active principal | Returns `config` (with OTLP secret header values masked as `"***"`), `scheduler` telemetry, and `otel_sink` status. |
| `/api/v1/curator/config` | `PUT` | Steward-only (`403` non-steward) | Persists `CuratorConfig` across SQLite and OKF Markdown Vault, reconfigures `CuratorScheduler` and `DynamicWallFilteredSink`. |
| `/api/v1/curator/status` | `GET` | Active principal | Returns `{"scheduler": ..., "otel_sink": ..., "enabled": bool}`. |
| `/api/v1/curator/run` | `POST` | Steward-only (`403` non-steward) | Triggers an explicit single-`wall_side` curation pass with optional `wall_side`, `skills`, `instructions`, and `create_change_sets` overrides. |
| `/api/v1/curator/patches` | `GET` | Active principal (ACL/wall filtered) | Lists legacy and current `CuratorDraftPatch` artifacts visible to the caller. |

### `CuratorConfig` Field Reference

- `enabled` (`bool`, default `false`): Opt-in flag enabling periodic background scheduling.
- `interval_minutes` (`int`, default `60`): Cadence between scheduled passes.
- `wall_sides` (`list[WallSide]`, default `["public_side"]`): Deduplicated list of walls to curate sequentially. Every requested wall is validated with `wall_allows(principal.wall_side, ws)` on `PUT /api/v1/curator/config` (`403` if above caller's clearance).
- `instructions` (`str`): Steward guidance injected into `BackgroundCurator` when drafting Markdown redlines.
- `model` (`str`, default `"deterministic"`): Curator execution model identifier.
- `model_boundary` (`str`, default `"external"`): Enforces `model_boundary.external_model_allowed` before any non-deterministic model invocation.
- `skills` (`list[str]`, default `[]`): Optional allowlist of skill slugs to scope curation; empty means all authorized targets in the active wall pass.
- `target_knowledge_kinds` (`list[str]`, default `["skill_procedure", "data_access_guidance", "domain_knowledge"]`): Knowledge kinds eligible for automated ADR-007 `ChangeSet` proposals.
- `create_change_sets` (`bool`, default `true`): Emit idempotent ADR-007 `ChangeSet` proposals alongside `CuratorDraftPatch` compatibility records.
- `otlp` (`CuratorOtlpConfig`):
  - `enabled` (`bool`, default `false`)
  - `otlp_endpoint` (`str | null`): Must use `http://` or `https://`; cloud metadata hosts (`169.254.169.254`, `metadata.google.internal`) are rejected fail-closed and secret query params are stripped.
  - `service_name` (`str`, default `"enterprise-context-lake-curator"`)
  - `allow_content` (`bool`, default `false`): Controls whether trace attribute content is permitted on `public_side` spans.
  - `headers` (`dict[str, str]`): Optional OTLP HTTP headers; values are masked as `"***"` on all `GET /api/v1/curator/config` responses.

## 3. Single-`wall_side` Isolation & Fail-Closed `WallSideExportFilter`

- **One wall at a time**: `CuratorScheduler` is serialized with an `asyncio.Lock` and executes strictly one `wall_side` pass at a time under a dedicated least-privilege service principal (`agent:curator:public_side`, `agent:curator:private_side`, or `agent:curator:above_the_wall`). Cross-wall reads are physically impossible within a pass.
- **Fail-closed OTel sink**: `DynamicWallFilteredSink` unconditionally wraps every configured OTLP exporter in `WallSideExportFilter(allow_content=...)`.
  - `public_side` spans from active principals may be exported when `otlp.enabled=true` and a valid endpoint is configured.
  - `private_side`, `above_the_wall`, unmarked, and revoked-principal spans are **ALWAYS dropped fail-closed** and counted under `otel_sink.dropped_traces`.
- **Zero-egress default**: When `otlp.enabled=false` or running in offline deterministic mode, zero outbound OTLP network calls occur.
