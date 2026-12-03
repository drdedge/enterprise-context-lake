import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type {
  AuthContextState,
  ChangeSetDTO,
  CuratorConfigResponseDTO,
  PrincipalMeDTO,
} from "../types/api";
import { ChangeSetReviewCard } from "./ChangeSetReviewCard";
import { CuratorConfigPanel } from "./CuratorConfigPanel";
import { isNuggetSelfSubmitted } from "./NuggetTriagePanel";

function makeAuth(overrides: Partial<AuthContextState> = {}): AuthContextState {
  return {
    userId: "user:fund-steward",
    actorMode: "obo",
    channelMode: "direct",
    groupsOverage: false,
    ...overrides,
  };
}

function makePrincipal(overrides: Partial<PrincipalMeDTO> = {}): PrincipalMeDTO {
  return {
    user_id: "user:fund-steward",
    display_name: "Marcus Vance",
    email: "marcus@firm.example",
    roles: ["fund_steward"],
    groups: ["firm-all", "fund-stewards", "compliance-oversight"],
    wall_side: "above_the_wall",
    actor_mode: "obo",
    channel_mode: "direct",
    auth_mode: "mock",
    groups_overage_resolved: false,
    memory_enabled: true,
    ...overrides,
  };
}

function makeConfigResponse(intervalMinutes: number): CuratorConfigResponseDTO {
  return {
    config: {
      enabled: false,
      interval_minutes: intervalMinutes,
      wall_sides: ["public_side"],
      instructions: "Prioritize actionable corrections.",
      model: "deterministic",
      model_boundary: "external",
      skills: [],
      target_knowledge_kinds: ["skill_procedure"],
      create_change_sets: true,
      otlp: {
        enabled: false,
        otlp_endpoint: null,
        service_name: "enterprise-context-lake-curator",
        allow_content: false,
        headers: {},
      },
      updated_at: "2026-12-01T00:00:00Z",
      updated_by: "user:fund-steward",
    },
    scheduler: {
      running: false,
      in_progress: false,
      active_wall_side: null,
      last_run_at: null,
      next_run_at: null,
      total_runs: 0,
      last_passes: [],
    },
    otel_sink: {
      active: false,
      wall_filter_enforced: true,
      otlp_endpoint: null,
      service_name: "enterprise-context-lake-curator",
      allow_content: false,
      exported_traces: 0,
      dropped_traces: 0,
    },
  };
}

function makeSelfProposedChangeSet(): ChangeSetDTO {
  return {
    change_id: "cs-self-123",
    kind: "change",
    title: "Nugget (correction): Fix nav mapping",
    reason: "Self-submitted nugget redline",
    status: "proposed",
    approval: "review",
    author_id: "user:fund-steward",
    author_name: "Marcus Vance",
    source: "nugget",
    agent_id: null,
    run_id: null,
    created_at: "2026-12-01T00:00:00Z",
    decided_at: null,
    merged_at: null,
    reverts_change_id: null,
    reverted_by_change_id: null,
    error: null,
    rule_ids: ["nugget-proposal"],
    approvers: ["steward"],
    min_approvals: 1,
    allow_self_approval: false,
    approvals: [],
    can_approve: false,
    item_count: 1,
    items: [
      {
        seq: 1,
        record_type: "knowledge_item",
        op: "upsert",
        record_id: "kf:skill-crm-fund-mapping",
        label: "CRM Fund Mapping",
        before_version: 1,
        applied_version: null,
        rule_id: "nugget-proposal",
        wall_side_before: "public_side",
        wall_side_after: "public_side",
        before: { knowledge_kind: "skill_procedure", body_markdown: "old" },
        after: { knowledge_kind: "skill_procedure", body_markdown: "new" },
        changes: [],
        redline: undefined,
      },
    ],
  };
}

describe("Tier-5 Frontend Hardening Components (CHAL-B-07, CHAL-B-08, CHAL-B-09)", () => {
  it("locks CuratorConfigPanel read-only when steward is in actor_mode='service' (CHAL-B-07)", () => {
    const html = renderToStaticMarkup(
      createElement(CuratorConfigPanel, {
        auth: makeAuth({ actorMode: "service" }),
        me: makePrincipal({ actor_mode: "service" }),
        skills: [],
        configResponse: makeConfigResponse(60),
        loading: false,
        onSaved: () => undefined,
        onError: () => undefined,
      }),
    );

    expect(html).toContain('data-testid="curator-config-readonly-banner"');
    const saveBtnMatch = html.match(/<button[^>]*data-testid="curator-cfg-save-btn"[^>]*>/);
    expect(saveBtnMatch).not.toBeNull();
    expect(saveBtnMatch?.[0]).toContain("disabled");
  });

  it("disables ChangeSetReviewCard Approve button when can_approve is false even if onTriageAction is provided (CHAL-B-08)", () => {
    const html = renderToStaticMarkup(
      createElement(ChangeSetReviewCard, {
        auth: makeAuth(),
        me: makePrincipal(),
        isSteward: true,
        changeSet: makeSelfProposedChangeSet(),
        defaultExpanded: true,
        onTriageAction: async () => undefined,
      }),
    );

    const approveBtnMatch = html.match(/<button[^>]*data-testid="changeset-card-approve-cs-self-123"[^>]*>/);
    expect(approveBtnMatch).not.toBeNull();
    expect(approveBtnMatch?.[0]).toContain("Authors cannot approve their own change set");
    expect(approveBtnMatch?.[0]).toContain("disabled");
  });

  it("identifies self-submitted nuggets for dual-control Approve disable in NuggetTriagePanel (CHAL-B-08)", () => {
    const submitter = makePrincipal({ user_id: "user:fund-steward" });
    const peerSteward = makePrincipal({ user_id: "user:overage-director" });
    expect(isNuggetSelfSubmitted({ submitted_by: "user:fund-steward" }, submitter)).toBe(true);
    expect(isNuggetSelfSubmitted({ submitted_by: "user:fund-steward" }, peerSteward)).toBe(false);
    expect(isNuggetSelfSubmitted({ submitted_by: "user:fund-steward" }, null)).toBe(false);
  });

  it("renders CuratorConfigPanel interval_minutes input with max=10080 and preserves 2880 (CHAL-B-09)", () => {
    const html = renderToStaticMarkup(
      createElement(CuratorConfigPanel, {
        auth: makeAuth(),
        me: makePrincipal(),
        skills: [],
        configResponse: makeConfigResponse(2880),
        loading: false,
        onSaved: () => undefined,
        onError: () => undefined,
      }),
    );

    const inputMatch = html.match(/<input[^>]*data-testid="curator-cfg-interval"[^>]*>/);
    expect(inputMatch).not.toBeNull();
    expect(inputMatch?.[0]).toContain('max="10080"');
    expect(inputMatch?.[0]).toContain('value="2880"');
  });
});
