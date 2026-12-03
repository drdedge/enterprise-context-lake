---
name: knowledge-harvester
display_name: Knowledge Harvester
description: Zero-credentials harness skill for inspecting local and internal tools under the caller's own permissions, resolving nuance via interactive Q&A, and submitting grounded knowledge nuggets to Enterprise Context Lake.
scope: skill
wall_side: public_side
read_acl_groups: ["firm-all"]
topics: ["operational-admin"]
version: "1.0.0"
metadata:
  zero_credentials: true
  harness_bundle: true
  harness_targets:
    - claude-code
    - cursor
    - deepagents
    - codex
  include_tools:
    - search
    - read
    - pull_skill_context
    - flag_knowledge_gap
    - skill_push
    - propose_update
---

# Knowledge Harvester Skill Procedure

## Zero-Credentials Operating Model

This skill runs **inside your own agent harness** (Claude Code, Cursor, DeepAgents, Codex, or any FastMCP 4.2 client) strictly under **your existing local and internal tool permissions**. Enterprise Context Lake never requests or stores Slack, Notion, GitHub, Snowflake, or observability OAuth app tokens on the server.

Instead of shipping raw trace databases or broad SaaS credentials into the lake, your harness agent:

1. Reads authoritative context from Enterprise Context Lake.
2. Inspects your local workspace, internal tools, and external trace URLs (LangSmith, Langfuse, Phoenix, Braintrust, Datadog, OTel) under your own session.
3. Distills concrete findings into structured **Knowledge Nuggets**.
4. Conducts a short interactive Q&A clarification interview with you to resolve ambiguity, conflicts, and information-barrier (`wall_side`) scope.
5. Submits grounded nuggets back to Enterprise Context Lake as governed ADR-007 `ChangeSet` redlines.

## Step-by-Step Harvesting Workflow

### Step 1 — Pull Authoritative Enterprise Context Lake State

Before flagging a gap or suggesting an edit, read what Enterprise Context Lake already knows for the target domain or skill:

- Call MCP `pull_skill_context(skill_id="<target-skill>")` or REST `GET /api/v1/skills/{skill_id}/context` to inspect pinned entities, active claims, directives, conflicts, and section structure.
- Call MCP `search(query="<topic or entity>")` and `read(entity_id_or_key="<key>")` to verify existing canonical facts, aliases, and `knowledge_item_id`s.
- Note the exact `skill_id`, `knowledge_item_id`, `entity_key`, and Markdown heading `section_id` you intend to patch.

### Step 2 — Inspect Local & Internal Tools Under Caller Permissions

Using only the tools already authorized in your local harness (for example, local Git repositories, Slack threads, Notion pages, GitHub PRs, Snowflake schemas, or trace links from LangSmith/Langfuse/Phoenix/Braintrust/Datadog/OTel):

- Compare live operational evidence against the lake context retrieved in Step 1.
- Extract concise, verbatim supporting evidence (`snippet_excerpt`) and a clear, minimal proposed replacement or addition (`suggested_fix`).
- Keep raw traces in your existing observability platform; pass only lightweight pointers (`trace_id`, `trace_url`, `source_platform`).

### Step 3 — Classify the Nugget

Assign exactly one canonical `kind` (see `references/nugget-schema.md`):

- `correction`: An existing fact, mapping, SQL filter, or procedure step in the lake is factually wrong or outdated.
- `schema_drift`: An upstream table, column, API field, or identifier convention changed and drifted from documented guidance.
- `nuance`: A valid exception, edge case, or scope boundary (e.g., `fund_family` vs `legal_vehicle` vs `consolidated_group`) is missing.
- `conflict`: Two authoritative sources or teams disagree and require steward adjudication or bitemporal resolution.
- `workflow_pattern`: A proven recurring procedure or guardrail observed in successful agent runs should be codified in a skill.

### Step 4 — Conduct the Interactive Clarification Interview

Never submit an ambiguous nugget silently. Before posting to Enterprise Context Lake, follow `references/clarification-interview.md` and ask the user concise, targeted questions to confirm:

1. **Target scope & granularity**: Exact `skill_id`, `knowledge_item_id`, `entity_key`, and `section_id`.
2. **Bitemporal validity & conflict**: Is this a retroactive correction or effective from a specific `valid_from` date? Does it supersede an older rule?
3. **Exact Markdown redline**: Confirm `snippet_excerpt` and `suggested_fix` read cleanly as a minimal diff.
4. **MNPI & `wall_side` safety**: Confirm whether the nugget contains strictly `public_side` information or requires a restricted `wall_side` and `read_acl_groups`.
5. **Q&A capture**: Record every resolved question and answer in `clarifications[]` (`question`, `answer`, `answered_by`, `answered_at`).

### Step 5 — Submit Grounded Nugget to Enterprise Context Lake

Submit the validated payload using one of the supported interfaces (see `references/nugget-schema.md` and `templates/nugget-payload.json`):

- **REST API**: `POST /api/v1/knowledge/nuggets` with `auto_propose: true` to create the `KnowledgeNugget` and route it directly into an ADR-007 `ChangeSet` redline for steward review.
- **MCP Tool**: Call `flag_knowledge_gap(...)` with `kind`, `trace_id`, `trace_url`, `source_platform`, `skill_id` / `knowledge_item_id`, `section_id`, `snippet_excerpt`, `suggested_fix`, `clarifications`, and `auto_propose=True`.
- **Server-Side Code Mode**: Call `lake.flagKnowledgeGap({...})` with the same structured fields.

After submission, report the returned `nugget_id`, `change_set_id` / `change_id`, `receipt_id`, and `status` to the user so a steward can review and ratify the redline in Enterprise Context Lake.

## Security, Privacy & Governance Guardrails

- **Fail-closed `wall_side` barriers**: Never downgrade `wall_side` below the target record's classification, and never embed restricted deal or confidential text into a `public_side` nugget or skill.
- **Zero secret leakage in `trace_url`**: Strip query tokens, API keys, signatures, and session cookies before submitting `trace_url`. Only submit public `http://` or `https://` URLs (never localhost, RFC1918 private IPs, or cloud metadata addresses).
- **Governed writes only**: Never overwrite `approved_fact` claims or skill procedures directly; always route through `POST /api/v1/knowledge/nuggets`, `flag_knowledge_gap`, or `propose_update` / `skill_push` so ADR-007 redlines and immutable SHA-256 receipts are preserved.

## Companion Files

- `references/nugget-schema.md` — Exact REST & MCP contracts, enums, status codes, and URL hygiene rules.
- `references/clarification-interview.md` — Structured 5-part interactive Q&A rubric.
- `templates/nugget-payload.json` — Copy-ready `KnowledgeNuggetCreateInput` JSON template.
- `templates/mcp-config.json` — Copy-ready MCP client configuration pointing at `/mcp` and `/mcp/codemode`.
