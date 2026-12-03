---
name: curator-companion
display_name: Curator Companion
description: Zero-credentials steward skill for triaging incoming knowledge nuggets and ADR-007 ChangeSet redlines, configuring Curator cadence and instructions, and enforcing fail-closed wall-isolated curation in Enterprise Context Lake.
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
    - propose_update
---

# Curator Companion Skill Procedure

## Purpose & Steward Governance Scope

This zero-credentials skill guides human stewards and steward-authorized harness agents through two governed workflows in **Enterprise Context Lake**:

1. **Knowledge Nugget & ADR-007 Redline Triage**: Inspect incoming nuggets from external harnesses, verify trace provenance and Q&A clarifications, open missing `ChangeSet` proposals, and ratify or reject redlines without bypassing `approval_rules.yaml`.
2. **Background Curator Profile & Cadence Operations**: Inspect and configure `CuratorConfig` (cadence, allowed `wall_sides`, custom instructions, model, skills scope, and fail-closed OTel export sink) and trigger single-`wall_side` curation runs safely.

## Step-by-Step Steward Workflow

### Step 1 — Inspect the Triage Queue (Post-ACL)

- Fetch open nuggets via `GET /api/v1/knowledge/nuggets?status=proposed` (and `?status=ingested` for nuggets not yet proposed).
- Review each nugget's `kind`, `wall_side`, `trace_url`, `snippet_excerpt`, `suggested_fix`, and user `clarifications[]`.
- Fetch full redline detail via `GET /api/v1/knowledge/nuggets/{nugget_id}` to inspect the linked ADR-007 `ChangeSet` word-level diff.

### Step 2 — Propose or Triage Nuggets

- If an `ingested` nugget does not yet have a linked `ChangeSet`, generate one via `POST /api/v1/knowledge/nuggets/{nugget_id}/propose`.
- Verify target accuracy using `search`, `read`, and `pull_skill_context` before ratifying.
- Execute steward triage via `POST /api/v1/knowledge/nuggets/{nugget_id}/triage` with `{"action": "approve" | "reject" | "archive", "comment": "..."}`.
  - Approving delegates to `ChangeSetService`, merges the redline, bumps `data_epoch` across SQLite and OKF Markdown Vault, marks the nugget `ratified`, and notifies subscribed skills.
  - Rejecting marks the linked `ChangeSet` and nugget `rejected` with an immutable audit trail.

### Step 3 — Manage Curator Configuration & Cadence

- Inspect current configuration, scheduler state, and OTel sink counters via `GET /api/v1/curator/config` and `GET /api/v1/curator/status`.
- Update steward-managed settings via `PUT /api/v1/curator/config`:
  - `enabled` and `interval_minutes` for opt-in background cadence.
  - `wall_sides` (strictly validated against the caller's own `wall_side` clearance).
  - `instructions`, `model`, `model_boundary`, `skills`, `target_knowledge_kinds`, and `create_change_sets`.
  - `otlp` (`enabled`, `otlp_endpoint`, `service_name`, `allow_content`, `headers` — secret header values are always masked as `"***"` on GET).

### Step 4 — Execute Single-Wall Manual Curator Passes

- Trigger an on-demand pass via `POST /api/v1/curator/run` with an explicit single `wall_side` (for example, `{"wall_side": "public_side"}`) and optional `skills`, `instructions`, or `create_change_sets` overrides.
- Verify `created_change_sets`, `processed_nugget_ids`, and `staleness_report` in the response before approving newly created redlines.

## Mandatory Information-Barrier & OTel Invariants

- **Strict single-`wall_side` passes**: Every `CuratorScheduler` and `BackgroundCurator` pass runs under a least-privilege wall-scoped service principal (`agent:curator:<wall_side>`) and NEVER mixes records across wall boundaries.
- **No self-approval deadlock**: Curator service principals are excluded from `fund-stewards` so human stewards retain final ratification authority over generated `ChangeSet`s.
- **Fail-closed `WallSideExportFilter`**: Even when `otlp.enabled=true`, OTLP trace export is unconditionally wrapped in `WallSideExportFilter`. `private_side`, `above_the_wall`, unmarked, and revoked traces are ALWAYS dropped fail-closed.

## Companion Files

- `references/triage-workflow.md` — Detailed endpoint contracts, `CuratorConfig` field guide, single-wall pass rules, and OTel sink guarantees.
