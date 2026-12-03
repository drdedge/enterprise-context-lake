# Interactive Clarification Interview Rubric

Before submitting a `KnowledgeNugget` to **Enterprise Context Lake**, run a concise, structured Q&A interview with the user. Keep questions focused (typically 2–5 short questions total) and skip any question whose answer is already unambiguous from verified evidence.

## Part 1 — Target Scope & Granularity

Confirm exactly which artifact and granularity level the finding applies to:

- **Target binding**: Should this update patch a specific `skill_id` (e.g., `crm-fund-mapping`), a `knowledge_item_id` (e.g., `kf:skill-crm-fund-mapping`), an `entity_key` (e.g., `issuer:acme-corp`), or remain a standalone observation?
- **Section targeting**: Which Markdown section (`section_id`, such as `purpose-binding-scope` or `step-by-step-procedure`) should receive the redline?
- **Entity granularity**: Does the rule apply at the `fund_family` level, a specific `legal_vehicle`, or a `consolidated_group` composite? Never conflate these granularities.

## Part 2 — Conflict & Bitemporal Valid-Time Check

Determine how the finding relates to existing institutional knowledge over time:

- **Supersession vs. additive nuance**: Does this finding replace an incorrect statement (`correction` / `schema_drift`), add a missing boundary condition (`nuance` / `workflow_pattern`), or document an unresolved disagreement between two teams (`conflict`)?
- **Effective window (`valid_from`)**: Was the existing guidance always wrong (retroactive correction), or did a policy, vendor schema, or mapping change on a specific effective date?
- **Downstream subscribers**: If other skills subscribe to the same entity or knowledge item, should the steward review them when ratifying the `ChangeSet`?

## Part 3 — Evidence Excerpt & Exact Markdown Redline

Confirm both the evidence and the proposed wording before posting:

- **`snippet_excerpt`**: Present a short, factual summary or verbatim quote (from a local file, PR, query result, or external trace) without dumping raw credentials, PII, or full trace blobs.
- **`suggested_fix`**: Show the exact Markdown text to insert or replace inside `section_id`, keeping the diff minimal so the ADR-007 word-level redline is fast for a human steward to verify.
- **Trace pointer**: Confirm the external `trace_id`, `source_platform`, and sanitized `trace_url` (if a trace exists).

## Part 4 — Information Barrier (`wall_side`) & ACL Classification

Verify information-barrier hygiene fail-closed:

- **MNPI / confidential check**: Does `snippet_excerpt`, `suggested_fix`, or any clarification answer contain material non-public information, deal-specific pricing, side-letter terms, or restricted counterparty details?
- **Wall selection**:
  - Use `public_side` (`read_acl_groups: ["firm-all"]`) **only** when every word is safe for firm-wide public-side visibility.
  - If restricted, classify explicitly at the required `wall_side` (`private_side` or `above_the_wall`) and target group — never downgrade `wall_side` below the target record's barrier.
  - If unsure, pause and escalate to a steward or compliance reviewer instead of posting to `public_side`.

## Part 5 — `clarifications[]` Serialization Hygiene

Before calling `POST /api/v1/knowledge/nuggets` or `flag_knowledge_gap`:

1. Record each confirmed Q&A pair as an object with `question`, `answer`, `answered_by`, and UTC ISO-8601 `answered_at`.
2. Strip secrets, bearer tokens, raw SQL credentials, and sensitive URL query parameters from all strings.
3. Confirm with the user whether `auto_propose` should remain `true` (immediately opens a `proposed` ADR-007 `ChangeSet` redline) or `false` (stores as `ingested` for the next `BackgroundCurator` pass).
