# ADR-010: Skill Context Subscriptions, Pinning, Governed Push & FastMCP 4.2.6

- **Status:** Accepted (2026-12-02)
- **Builds on:** ADR-002 (Hexagonal Ports), ADR-003 (MNPI Walls & ACLs), ADR-004 (Dual FastMCP & Code Mode), ADR-007 (Context Version Control & Approval Rules), ADR-009 (Entity Pages)
- **Scope:** `context_core/models.py`, `context_core/skill_context.py`, `context_core/approval_rules.yaml`, `context_core/versioning.py`, `context_core/change_service.py`, `context_adapters/{sqlite_store,okf_store,versioned_store,retrieval}.py`, `context_mcp/{skill_provider,skill_tools,server,codemode}.py`, `context_api/{skills_routes,bootstrap,app,versioning_routes,routes,discovery}.py`

---

## Context

Institutional skills (`crm-fund-mapping`, `gips-portfolio-reporting`, `cashflow-wire-reconciliation`, and future domain skills) need two bidirectional capabilities against the Context Lake:

1. **Pub/Sub Context Pinning & One-Call Pull:** A skill should be able to subscribe to / pin specific pieces of context it depends on — entities (with predicate/purpose filters), knowledge files or specific Markdown heading chunks, SKOS topic subtrees, wall-cut wiki entity pages / sections, or claim slices — and pull all caller-authorized subscribed context in a single API or MCP call, while receiving change notifications when subscribed context mutates.
2. **Governed Skill Push:** Skills need to push observations, claim batches, knowledge notes, or `SKILL.md` updates back into the lake — and request new context subscriptions — governed by ADR-007 change sets and `approval_rules.yaml`.

Previously, `SkillBinding` was entity-only, had no CRUD API, was ignored by `resolve_context`, and `/mcp` exposed only a custom JSON resource `context://skills/{skill_id}` without FastMCP 4.2 native Skills over MCP or `subscriptions/listen` notifications.

---

## Decision

### 1. First-Class `SkillSubscription` Model (Coequal SQLite + OKF + Versioned Ledger)

`SkillSubscription` supports polymorphic targets (`entity`, `knowledge_item`, `topic`, `wiki_page`, `claim_slice`), narrowing selectors (`predicates`, `context_purpose`, `section_ids`, `facets`, `include_subtopics`), and version/pin semantics (`pin_mode: "live" | "pinned"`, `channel`, `pinned_release`, `pinned_version_no`) with automatic drift detection.

Legacy `SkillBinding` rows remain supported and are automatically folded into `pull_skill_context` when not shadowed by an explicit subscription.

### 2. Governance & Bounded Subscription Approval Agent (`approval_rules.yaml`, `subscription_approver.py`)

- **`skill-subscription-steward`:** Stewards (`author_is_steward: true`) may pin, edit, or remove skill subscriptions immediately (auto-approved and recorded in the version ledger).
- **`skill-subscription-request` (public-side) & `skill-subscription-request-private` (MNPI):** Skills, agents, and non-stewards proposing subscriptions create a governed `ChangeSet` (`status="proposed"`, `approvers=["steward"]`) carrying a structured `scope_summary`. Public-side proposals explicitly delegate approval to `subscription-approval-agents` (`delegated_approver_groups`); private-side/MNPI proposals and mixed multi-type change sets NEVER delegate (fail-closed intersection in `combine_decisions`).
- **`BoundedSubscriptionApprovalAgent` (`agent:subscription-approver`, `wall_side=public_side`):** Subscribes to `lake.proposal.created` (`record_types=["skill_subscription"]`) via opaque SEP-3415 cursors (and optional live `on_lake_event` hook), verifies 11 explicit policy bounds (`SubscriptionApprovalBounds`: public-side only, within skill wall, `upsert`-only, no wildcard `*`, allowed target types, public read ACL allowlist, active subscription cap, non-empty rationale), auto-approves in-bounds proposals with an auditable check log, and escalates out-of-bounds proposals to human stewards. Operated via `GET /api/v1/skills/approval-agent`, `POST /api/v1/skills/approval-agent/run`, `PUT /api/v1/skills/approval-agent/bounds`, and the `Skills` workspace in `apps/web`.
- **`skill_push` (`source="skill"`):** Low-risk observations (`unverified_observation`, `candidate_sop`, `disputed`) auto-land quarantined; privileged facts, directives, entities, and `knowledge_item` / `SKILL.md` pushes park for steward approval.
- **Fail-closed MNPI barrier:** Pinning never elevates caller permissions. Authors cannot propose subscriptions to records they cannot read, targets never downgrade `wall_side`, and every pull filters strictly through caller `PolicyPort` + `wall_side`, redacts restricted evidence, and emits a SHA-256 `ContextAssemblyReceipt`.

### 3. FastMCP 4.2.6 Native Skills over MCP (SEP-2640) & `subscriptions/listen`

- Upgraded minimum dependency to `fastmcp>=4.2.6`.
- **`LakeSkillProvider(SkillCatalogProvider)`** serves every caller-authorized skill natively via SEP-2640 (`skills/list`, `skills/get`, `Client.read_skill()`) and standard `resources/read`:
  - `skill://<slug>/SKILL.md`
  - `skill://<slug>/context/index.md`
  - `skill://<slug>/context/<subscription_id>.md`
  - All generated files are deterministically sorted and omit volatile timestamps/receipt IDs so SHA-256 manifest verification passes reliably.
- **MCP Tools & Resources on `/mcp` (and Code Mode `/mcp/codemode`):**
  - Tools: `pull_skill_context`, `list_skill_subscriptions`, `subscribe_skill_context`, `unsubscribe_skill_context`, `skill_push` (Code Mode equivalents: `lake.pullSkillContext`, `lake.listSkillSubscriptions`, `lake.subscribeSkillContext`, `lake.unsubscribeSkillContext`, `lake.skillPush`).
  - Resource: `context://skills/{skill_id}/context` (alongside backward-compatible `context://skills/{skill_id}`).
- **Live Change Notifications & `subscriptions/listen` Security Gate:**
  - Store/change-set/claim/conflict/channel mutations compute affected subscribed skills and publish `mcp.notify_resource_updated("context://skills/{slug}/context")` and `mcp.notify_resource_updated("skill://{slug}/SKILL.md")` (plus `mcp.notify_resources_changed()` when subscriptions change).
  - A low-level `ServerMiddleware` gates `subscriptions/listen` against `PolicyPort` with uniform error messages so callers cannot observe change timing on unauthorized skills or personal memory.

### 4. SEP-3415 Alignment (`io.modelcontextprotocol/events` / `fastmcp-events`)

- **Core `subscriptions/listen` (MCP `2026-07-28`, FastMCP `4.2.5+`)** provides in-session cache invalidation cues (no payload, no cursor replay), with injectable `subscription_bus` support on `create_primitive_mcp_server(...)` for multi-replica Redis scaling.
- **SEP-3415 (`io.modelcontextprotocol/events`, Final Nov 2026, Beta spec; `fastmcp-events` in `4.2.6+`)** adds parameterized, cursor-resumable `events/poll`, `events/stream`, and signed `events/subscribe` webhooks for unattended event-driven agents.
- **Implemented Core Alignment (`context_core/events.py`, `context_adapters/event_log.py`, `context_mcp/events_adapter.py`):**
  1. **Hexagonal `EventLogPort` (`SqliteEventLog` locally, swappable for Redis/`DocketEventLog`):** Persists monotonic event envelopes across restarts and SQLite ↔ OKF swaps with retention watermark tracking (`evicted_up_to`) so `truncated: true` is exact.
  2. **Deterministic `eventId` & opaque string `cursor` (`evt:<epoch>:<seq>`):** Upstream mutations (change sets, claim writes, conflicts) derive stable deterministic `eventId`s for SEP-3415 deduplication across `poll`/`push`/`webhook` and overlapping subscriptions.
  3. **Strict ACL envelope vs. pointer-only wire payload separation:** `LakeEventEnvelope` keeps `wall_side`, `read_acl_groups`, and `owner_user_id` strictly server-side; wire occurrences (`{eventId, name, timestamp, data, cursor}`) carry pointer-only structural fields (zero MNPI values or untrusted prose).
  4. **3 canonical lake event types (`GET /api/v1/events/catalog`, `POST /api/v1/events/poll`):**
     - `lake.skill_context.changed` (args: `{skill_id?, change_kinds?}`)
     - `lake.proposal.created` (args: `{record_types?, skill_id?, source?}` — directly enables a future bounded approval agent watching `record_types=["skill_subscription"]`)
     - `lake.conflict.opened` (args: `{entity_key?, skill_id?, predicate?}`)
  5. **Feature-flagged `fastmcp-events` adapter & MNPI webhook guardrails:** Optional extra `fastmcp[events]>=4.2.6` under `[project.optional-dependencies] events`, gated by `LAKE_ENABLE_MCP_EVENTS=false` by default. `validate_webhook_target` blocks `private_side` webhooks, requires `https://` + SSRF checks, and denies outbound webhooks unless `LAKE_MCP_EVENTS_WEBHOOK_HOSTS` is explicitly allowlisted.

