import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Bot,
  Check,
  CheckCircle2,
  FileCode2,
  FileText,
  Layers,
  Pin,
  PinOff,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  X,
  XCircle,
} from "lucide-react";
import { ApiError, skillsApi, versionsApi } from "../api/client";
import type {
  ApprovalAgentDecisionDTO,
  ApprovalAgentStatusDTO,
  AuthContextState,
  EntitySummaryDTO,
  PrincipalMeDTO,
  SkillChangesFeedDTO,
  SkillContextPackDTO,
  SkillDetailDTO,
  SkillSubscriptionProposalDTO,
  SkillSummaryDTO,
  SubscriptionPinMode,
  SubscriptionTargetType,
  TemporalSnapshot,
  TopicDTO,
  ViewKey,
} from "../types/api";
import {
  formatReceiptShort,
  formatWallSideLabel,
  isStewardPrincipal,
  wallDotClass,
} from "../utils/platform";
import { isZeroCredentialsSkill } from "../utils/skillBundle";
import { SkillBundlePanel } from "./SkillBundlePanel";

interface SkillsViewProps {
  auth: AuthContextState;
  me: PrincipalMeDTO | null;
  snapshot: TemporalSnapshot;
  entities: EntitySummaryDTO[];
  topics: TopicDTO[];
  dataEpoch: number;
  onSelectEntity: (idOrKey: string) => void;
  onMutated: () => void;
  onNavigateView?: (view: ViewKey) => void;
}

type SkillTab = "subscriptions" | "proposals" | "context" | "procedure" | "install";

const TARGET_TYPES: Array<{ value: SubscriptionTargetType; label: string; hint: string }> = [
  { value: "entity", label: "Entity", hint: "Pin structured claims, directives & conflicts for an entity" },
  { value: "knowledge_item", label: "Knowledge File / Chunk", hint: "Pin a full note or specific Markdown headings" },
  { value: "topic", label: "Topic Subtree", hint: "Pin entities, claims & notes under a SKOS topic" },
  { value: "wiki_page", label: "Wiki Entity Page", hint: "Pin wall-cut entity page sections & citations" },
  { value: "claim_slice", label: "Claim Slice", hint: "Pin filtered claims across an entity or '*' (steward review)" },
];

function decisionPillClass(decision: ApprovalAgentDecisionDTO["decision"]): string {
  if (decision === "approved") {
    return "border-[#34D399]/30 bg-[#34D399]/10 text-[#34D399]";
  }
  if (decision === "dry_run_would_approve") {
    return "border-[#38BDF8]/30 bg-[#38BDF8]/10 text-[#38BDF8]";
  }
  if (decision === "escalated") {
    return "border-[#F59E0B]/30 bg-[#F59E0B]/10 text-[#F59E0B]";
  }
  return "border-white/10 bg-white/[0.04] text-[#A1A1AA]";
}

export function SkillsView({
  auth,
  me,
  snapshot,
  entities,
  topics,
  dataEpoch,
  onSelectEntity,
  onMutated,
  onNavigateView,
}: SkillsViewProps) {
  const [skills, setSkills] = useState<SkillSummaryDTO[]>([]);
  const [selectedSlug, setSelectedSlug] = useState<string | null>(null);
  const [detail, setDetail] = useState<SkillDetailDTO | null>(null);
  const [allProposals, setAllProposals] = useState<SkillSubscriptionProposalDTO[]>([]);
  const [agentStatus, setAgentStatus] = useState<ApprovalAgentStatusDTO | null>(null);
  const [contextPack, setContextPack] = useState<SkillContextPackDTO | null>(null);
  const [changesFeed, setChangesFeed] = useState<SkillChangesFeedDTO | null>(null);

  const [activeTab, setActiveTab] = useState<SkillTab>("subscriptions");
  const [proposalScope, setProposalScope] = useState<"skill" | "all">("skill");
  const [contextFormat, setContextFormat] = useState<"items" | "markdown">("items");
  const [loadingList, setLoadingList] = useState(false);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [loadingPull, setLoadingPull] = useState(false);
  const [agentBusy, setAgentBusy] = useState(false);
  const [actionBusyId, setActionBusyId] = useState<string | null>(null);
  const [banner, setBanner] = useState<{ kind: "ok" | "pending" | "err"; text: string } | null>(null);

  // Pin / Request subscription form state
  const [showPinForm, setShowPinForm] = useState(false);
  const [pinTargetType, setPinTargetType] = useState<SubscriptionTargetType>("entity");
  const [pinTargetId, setPinTargetId] = useState("");
  const [pinLabel, setPinLabel] = useState("");
  const [pinSections, setPinSections] = useState("");
  const [pinPredicates, setPinPredicates] = useState("");
  const [pinMode, setPinMode] = useState<SubscriptionPinMode>("live");
  const [pinChannel, setPinChannel] = useState<"" | "dev" | "staging" | "production">("");
  const [pinRationale, setPinRationale] = useState("");
  const [pinSource, setPinSource] = useState<"ui" | "skill">("ui");
  const [submittingPin, setSubmittingPin] = useState(false);

  // Per-proposal review comment & expanded audit decision
  const [reviewComments, setReviewComments] = useState<Record<string, string>>({});
  const [expandedDecisionId, setExpandedDecisionId] = useState<string | null>(null);

  const isSteward = useMemo(() => isStewardPrincipal(me), [me]);

  const loadCatalogAndAgent = useCallback(async () => {
    setLoadingList(true);
    try {
      const [listRes, propRes, agRes] = await Promise.all([
        skillsApi.listSkills(auth),
        skillsApi.listProposals(auth),
        skillsApi.getApprovalAgent(auth),
      ]);
      setSkills(listRes.skills || []);
      setAllProposals(propRes.proposals || []);
      setAgentStatus(agRes);
      setSelectedSlug((prev) => {
        if (prev && listRes.skills.some((s) => s.skill_id === prev)) {
          return prev;
        }
        return listRes.skills[0]?.skill_id ?? null;
      });
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setBanner({ kind: "err", text: err.message });
      }
    } finally {
      setLoadingList(false);
    }
  }, [auth]);

  const loadSkillDetail = useCallback(
    async (slug: string) => {
      setLoadingDetail(true);
      try {
        const [d, ch] = await Promise.all([
          skillsApi.getSkill(auth, slug),
          skillsApi.getChanges(auth, slug, { limit: 25 }),
        ]);
        setDetail(d);
        setChangesFeed(ch);
      } catch (err: unknown) {
        if (err instanceof ApiError) {
          setBanner({ kind: "err", text: err.message });
        }
      } finally {
        setLoadingDetail(false);
      }
    },
    [auth],
  );

  const loadLivePull = useCallback(
    async (slug: string) => {
      setLoadingPull(true);
      try {
        const pack = await skillsApi.pullContext(auth, slug, {
          as_of: snapshot.asOf,
          recorded_as_of: snapshot.recordedAsOf,
          include_skill_md: false,
        });
        setContextPack(pack);
      } catch (err: unknown) {
        if (err instanceof ApiError) {
          setBanner({ kind: "err", text: err.message });
        }
      } finally {
        setLoadingPull(false);
      }
    },
    [auth, snapshot.asOf, snapshot.recordedAsOf],
  );

  useEffect(() => {
    setBanner(null);
    setContextPack(null);
    void loadCatalogAndAgent();
  }, [auth.userId, auth.actorMode, auth.channelMode, dataEpoch, loadCatalogAndAgent]);

  useEffect(() => {
    if (!selectedSlug) {
      setDetail(null);
      setContextPack(null);
      setChangesFeed(null);
      return;
    }
    void loadSkillDetail(selectedSlug);
    if (activeTab === "context") {
      void loadLivePull(selectedSlug);
    }
  }, [selectedSlug, activeTab, loadSkillDetail, loadLivePull]);

  const refreshAll = useCallback(async () => {
    await loadCatalogAndAgent();
    if (selectedSlug) {
      await loadSkillDetail(selectedSlug);
      if (activeTab === "context") {
        await loadLivePull(selectedSlug);
      }
    }
  }, [loadCatalogAndAgent, loadSkillDetail, loadLivePull, selectedSlug, activeTab]);

  const handlePinSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedSlug || !pinTargetId.trim()) return;
    setSubmittingPin(true);
    setBanner(null);
    try {
      const sectionIds = pinSections
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const predicates = pinPredicates
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);

      const res = await skillsApi.subscribe(
        auth,
        selectedSlug,
        {
          target_type: pinTargetType,
          target_id: pinTargetId.trim(),
          label: pinLabel.trim() || undefined,
          section_ids: sectionIds.length > 0 ? sectionIds : undefined,
          predicates: predicates.length > 0 ? predicates : undefined,
          pin_mode: pinMode,
          channel: pinChannel || undefined,
          rationale: pinRationale.trim(),
        },
        pinSource,
      );

      if (res.pending_approval) {
        setBanner({
          kind: "pending",
          text: `Subscription request queued for review (${res.change_id || "pending"}). Stewards or the Bounded Approval Agent can review it in Proposals.`,
        });
        setActiveTab("proposals");
      } else {
        setBanner({
          kind: "ok",
          text: `Pinned ${pinTargetType}:${pinTargetId.trim()} directly to ${selectedSlug}.`,
        });
      }
      setPinTargetId("");
      setPinLabel("");
      setPinSections("");
      setPinPredicates("");
      setPinRationale("");
      setShowPinForm(false);
      onMutated();
      await refreshAll();
    } catch (err: unknown) {
      setBanner({
        kind: "err",
        text: err instanceof Error ? err.message : "Failed to subscribe context target",
      });
    } finally {
      setSubmittingPin(false);
    }
  };

  const handleUnpin = async (subscriptionId: string) => {
    if (!selectedSlug) return;
    setActionBusyId(subscriptionId);
    setBanner(null);
    try {
      const res = await skillsApi.unsubscribe(
        auth,
        selectedSlug,
        subscriptionId,
        "Removed via Skills Workspace",
        "ui",
      );
      if (res.pending_approval) {
        setBanner({
          kind: "pending",
          text: `Unpin request queued for steward review (${res.change_id || "pending"}). Deletes require human approval.`,
        });
        setActiveTab("proposals");
      } else {
        setBanner({ kind: "ok", text: `Removed subscription ${subscriptionId}.` });
      }
      onMutated();
      await refreshAll();
    } catch (err: unknown) {
      setBanner({
        kind: "err",
        text: err instanceof Error ? err.message : "Failed to remove subscription",
      });
    } finally {
      setActionBusyId(null);
    }
  };

  const handleApproveProposal = async (changeId: string) => {
    setActionBusyId(changeId);
    setBanner(null);
    try {
      await versionsApi.approve(auth, changeId, reviewComments[changeId] || "Approved in Skills Workspace");
      setBanner({ kind: "ok", text: `Approved and merged proposal ${changeId}.` });
      onMutated();
      await refreshAll();
    } catch (err: unknown) {
      setBanner({
        kind: "err",
        text: err instanceof Error ? err.message : "Failed to approve proposal",
      });
    } finally {
      setActionBusyId(null);
    }
  };

  const handleRejectProposal = async (changeId: string) => {
    setActionBusyId(changeId);
    setBanner(null);
    try {
      await versionsApi.reject(auth, changeId, reviewComments[changeId] || "Rejected in Skills Workspace");
      setBanner({ kind: "ok", text: `Rejected proposal ${changeId}.` });
      onMutated();
      await refreshAll();
    } catch (err: unknown) {
      setBanner({
        kind: "err",
        text: err instanceof Error ? err.message : "Failed to reject proposal",
      });
    } finally {
      setActionBusyId(null);
    }
  };

  const handleRunAgent = async (dryRun: boolean) => {
    setAgentBusy(true);
    setBanner(null);
    try {
      const res = await skillsApi.runApprovalAgent(auth, {
        dry_run: dryRun,
        include_open_backlog: true,
      });
      if (dryRun) {
        setBanner({
          kind: "ok",
          text: `Dry run evaluated ${res.evaluated} proposal(s): ${res.would_approve} in-bounds, ${res.escalated} escalated to stewards.`,
        });
      } else {
        setBanner({
          kind: res.approved > 0 ? "ok" : "pending",
          text: `Sweep evaluated ${res.evaluated} proposal(s): ${res.approved} auto-approved, ${res.escalated} escalated to stewards.`,
        });
        if (res.approved > 0) onMutated();
      }
      setActiveTab("proposals");
      await refreshAll();
    } catch (err: unknown) {
      setBanner({
        kind: "err",
        text: err instanceof Error ? err.message : "Failed to run bounded approval agent",
      });
    } finally {
      setAgentBusy(false);
    }
  };

  const handleToggleAutoApprove = async () => {
    if (!agentStatus) return;
    setAgentBusy(true);
    setBanner(null);
    try {
      const next = !agentStatus.bounds.auto_approve_on_event;
      await skillsApi.updateApprovalAgentBounds(auth, { auto_approve_on_event: next });
      setBanner({
        kind: "ok",
        text: next
          ? "Live auto-approval enabled: in-bounds public skill subscription proposals will merge automatically on lake.proposal.created."
          : "Live auto-approval paused: proposals will queue for manual sweep or steward review.",
      });
      await refreshAll();
    } catch (err: unknown) {
      setBanner({
        kind: "err",
        text: err instanceof Error ? err.message : "Failed to update approval bounds",
      });
    } finally {
      setAgentBusy(false);
    }
  };

  const visibleProposals = useMemo(() => {
    if (proposalScope === "all") return allProposals;
    if (!selectedSlug) return allProposals;
    return allProposals.filter((p) => p.skill_id === selectedSlug);
  }, [allProposals, proposalScope, selectedSlug]);

  const totalPendingCount = allProposals.length;

  return (
    <div
      data-testid="skills-view"
      className="flex min-h-0 min-w-0 flex-1 overflow-hidden bg-[#0A0A0B]"
    >
      {/* Left Rail: Skill Catalog + Bounded Approval Agent Summary */}
      <aside className="flex w-72 shrink-0 flex-col border-r border-white/[0.08] bg-[#0D0D0F]">
        <div className="flex items-center justify-between border-b border-white/[0.08] px-4 py-3">
          <div>
            <div className="text-xs font-medium tracking-tight text-[#FAFAFA]">
              Institutional Skills
            </div>
            <div className="mt-0.5 font-mono text-[11px] text-[#71717A] tabular-nums">
              {skills.length} authorized · {totalPendingCount} pending
            </div>
          </div>
          <button
            type="button"
            onClick={() => void refreshAll()}
            title="Refresh skills and proposals"
            className="rounded p-1.5 text-[#71717A] transition-colors hover:bg-white/[0.05] hover:text-[#FAFAFA]"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loadingList ? "animate-spin" : ""}`} />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-2">
          {skills.length === 0 && !loadingList ? (
            <div className="px-3 py-6 text-center text-xs text-[#71717A]">
              No skills authorized for this principal.
            </div>
          ) : (
            <div className="space-y-1">
              {skills.map((sk) => {
                const active = sk.skill_id === selectedSlug;
                return (
                  <button
                    key={sk.skill_id}
                    type="button"
                    data-testid={`skill-item-${sk.skill_id}`}
                    onClick={() => {
                      setSelectedSlug(sk.skill_id);
                      setBanner(null);
                    }}
                    className={`w-full rounded-md px-3 py-2.5 text-left transition-colors ${
                      active
                        ? "bg-white/[0.08] text-[#FAFAFA]"
                        : "text-[#A1A1AA] hover:bg-white/[0.04] hover:text-[#F4F4F5]"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-2">
                        <span
                          className={`h-1.5 w-1.5 shrink-0 rounded-full ${wallDotClass(sk.wall_side)}`}
                        />
                        <span className="truncate text-xs font-medium">{sk.display_name}</span>
                      </div>
                      {sk.pending_proposal_count > 0 && (
                        <span className="shrink-0 rounded-full border border-[#F59E0B]/30 bg-[#F59E0B]/10 px-1.5 py-0.5 font-mono text-[10px] text-[#F59E0B] tabular-nums">
                          {sk.pending_proposal_count}
                        </span>
                      )}
                    </div>
                    <div className="mt-1 flex items-center justify-between gap-2 font-mono text-[10px] text-[#94949E]">
                      <span className="truncate">{sk.skill_id}</span>
                      <span className="shrink-0 tabular-nums">{sk.subscription_count} pins</span>
                    </div>
                    {isZeroCredentialsSkill(sk) && (
                      <div className="mt-1.5">
                        <span
                          data-testid="zero-creds-badge"
                          className="inline-flex items-center rounded border border-[#38BDF8]/30 bg-[#0C2233] px-1.5 py-0.5 font-mono text-[10px] text-[#7DD3FC]"
                        >
                          Zero-Creds Harness
                        </span>
                      </div>
                    )}
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {/* Bounded Subscription Approval Agent Compact Dock */}
        <div className="border-t border-white/[0.08] bg-[#111113] p-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-xs font-medium text-[#FAFAFA]">
              <Bot className="h-3.5 w-3.5 text-[#38BDF8]" />
              <span>Approval Agent</span>
            </div>
            <span className="rounded border border-[#34D399]/25 bg-[#34D399]/10 px-1.5 py-0.5 font-mono text-[10px] text-[#34D399]">
              public_side
            </span>
          </div>
          <p className="mt-1 text-[11px] leading-relaxed text-[#A1A1AA]">
            Watches <span className="font-mono text-[#E4E4E7]">lake.proposal.created</span> and
            auto-approves in-bounds pins; escalates deletes, wildcards &amp; MNPI.
          </p>
          <div className="mt-2 flex items-center justify-between font-mono text-[10px] text-[#71717A]">
            <span>mode: {agentStatus?.bounds.auto_approve_on_event ? "live" : "sweep"}</span>
            <span className="truncate">{agentStatus?.cursor || "cursor: init"}</span>
          </div>
          <div className="mt-2.5 flex items-center gap-1.5">
            {isSteward ? (
              <>
                <button
                  type="button"
                  data-testid="agent-dry-run-btn"
                  disabled={agentBusy}
                  onClick={() => void handleRunAgent(true)}
                  className="flex-1 rounded border border-white/[0.1] bg-white/[0.03] px-2 py-1 text-[11px] font-medium text-[#E4E4E7] transition-colors hover:bg-white/[0.07] disabled:opacity-50"
                >
                  Dry Run
                </button>
                <button
                  type="button"
                  data-testid="agent-run-sweep-btn"
                  disabled={agentBusy}
                  onClick={() => void handleRunAgent(false)}
                  className="flex flex-1 items-center justify-center gap-1 rounded bg-[#FAFAFA] px-2 py-1 text-[11px] font-medium text-[#0A0A0B] transition-colors hover:bg-[#E4E4E7] disabled:opacity-50"
                >
                  <Play className="h-3 w-3" />
                  <span>Sweep</span>
                </button>
              </>
            ) : (
              <button
                type="button"
                onClick={() => setActiveTab("proposals")}
                className="w-full rounded border border-white/[0.1] bg-white/[0.03] px-2 py-1 text-[11px] text-[#A1A1AA] hover:text-[#FAFAFA]"
              >
                Inspect Bounds &amp; Audit
              </button>
            )}
          </div>
        </div>
      </aside>

      {/* Main Workspace */}
      <section className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {!detail ? (
          <div className="flex flex-1 items-center justify-center p-8 text-xs text-[#71717A]">
            {loadingDetail ? "Loading skill details..." : "Select a skill to inspect its subscribed context."}
          </div>
        ) : (
          <>
            {/* Top Skill Header */}
            <div className="shrink-0 border-b border-white/[0.08] bg-[#0C0C0E] px-6 pt-4">
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div className="min-w-0">
                  <div className="flex items-center gap-2.5">
                    <h2 className="truncate text-base font-medium tracking-tight text-[#FAFAFA]">
                      {detail.display_name}
                    </h2>
                    <span className="rounded border border-white/[0.08] bg-white/[0.03] px-2 py-0.5 font-mono text-[11px] text-[#A1A1AA]">
                      {detail.skill_id}
                    </span>
                    <span className="inline-flex items-center gap-1.5 rounded border border-white/[0.08] bg-white/[0.03] px-2 py-0.5 text-[11px] text-[#D4D4D8]">
                      <span className={`h-1.5 w-1.5 rounded-full ${wallDotClass(detail.wall_side)}`} />
                      {formatWallSideLabel(detail.wall_side)}
                    </span>
                    {isZeroCredentialsSkill(detail) && (
                      <span
                        data-testid="skill-header-zero-creds-badge"
                        className="inline-flex items-center rounded border border-[#38BDF8]/30 bg-[#0C2233] px-2 py-0.5 font-mono text-[10px] text-[#7DD3FC]"
                      >
                        Zero-Creds Harness
                      </span>
                    )}
                  </div>
                  <p className="mt-1 max-w-3xl text-xs leading-relaxed text-[#A1A1AA]">
                    {detail.description}
                  </p>
                </div>

                <div className="flex shrink-0 flex-col items-end gap-1 font-mono text-[10px] text-[#94949E]">
                  <span className="rounded border border-white/[0.07] bg-[#111113] px-2 py-0.5 text-[#D4D4D8]">
                    {detail.resource_uris.skill_md}
                  </span>
                  <span className="rounded border border-white/[0.07] bg-[#111113] px-2 py-0.5 text-[#A1A1AA]">
                    {detail.resource_uris.context}
                  </span>
                </div>
              </div>

              {/* Sub-Navigation Tabs */}
              <div className="mt-4 flex items-center gap-5 overflow-x-auto">
                {(
                  [
                    {
                      key: "subscriptions" as SkillTab,
                      label: "Pinned Context",
                      count: detail.subscriptions.length,
                    },
                    {
                      key: "proposals" as SkillTab,
                      label: "Proposals & Agent",
                      count: totalPendingCount,
                      highlight: totalPendingCount > 0,
                    },
                    {
                      key: "context" as SkillTab,
                      label: "Live Context Pull",
                    },
                    {
                      key: "procedure" as SkillTab,
                      label: "Procedure (SKILL.md)",
                    },
                    {
                      key: "install" as SkillTab,
                      label: "Harness Bundle",
                    },
                  ] as Array<{ key: SkillTab; label: string; count?: number; highlight?: boolean }>
                ).map((t) => {
                  const active = activeTab === t.key;
                  return (
                    <button
                      key={t.key}
                      type="button"
                      data-testid={`skills-tab-${t.key}`}
                      onClick={() => setActiveTab(t.key)}
                      className={`relative flex shrink-0 items-center gap-1.5 whitespace-nowrap pb-2.5 text-xs font-medium transition-colors ${
                        active ? "text-[#FAFAFA]" : "text-[#94949E] hover:text-[#D4D4D8]"
                      }`}
                    >
                      <span>{t.label}</span>
                      {typeof t.count === "number" && (
                        <span
                          className={`rounded-full px-1.5 py-0.5 font-mono text-[10px] tabular-nums ${
                            t.highlight
                              ? "bg-[#F59E0B]/15 text-[#F59E0B]"
                              : "bg-white/[0.06] text-[#A1A1AA]"
                          }`}
                        >
                          {t.count}
                        </span>
                      )}
                      {active && (
                        <span className="absolute inset-x-0 bottom-0 h-[1.5px] bg-[#FAFAFA]" />
                      )}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Status Feedback Banner */}
            {banner && (
              <div
                data-testid="skills-status-banner"
                className={`flex shrink-0 items-center justify-between gap-3 border-b px-6 py-2 text-xs ${
                  banner.kind === "err"
                    ? "border-[#F43F5E]/25 bg-[#F43F5E]/10 text-[#FDA4AF]"
                    : banner.kind === "pending"
                      ? "border-[#F59E0B]/25 bg-[#F59E0B]/10 text-[#FCD34D]"
                      : "border-[#34D399]/25 bg-[#34D399]/10 text-[#6EE7B7]"
                }`}
              >
                <span>{banner.text}</span>
                <button
                  type="button"
                  onClick={() => setBanner(null)}
                  className="rounded p-0.5 opacity-70 hover:opacity-100"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            )}

            {/* Tab Content */}
            <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5">
              {/* TAB 1: PINNED CONTEXT SUBSCRIPTIONS */}
              {activeTab === "subscriptions" && (
                <div className="mx-auto max-w-5xl space-y-5">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div>
                      <h3 className="text-sm font-medium text-[#FAFAFA]">
                        Subscribed &amp; Pinned Context Targets
                      </h3>
                      <p className="mt-0.5 text-xs text-[#71717A]">
                        Materialized per-caller via <span className="font-mono">pull_skill_context</span>{" "}
                        and FastMCP 4.2 <span className="font-mono">skill://{detail.skill_id}/context/*</span>.
                      </p>
                    </div>
                    <button
                      type="button"
                      data-testid="toggle-pin-form-btn"
                      onClick={() => setShowPinForm((v) => !v)}
                      className="inline-flex items-center gap-1.5 rounded-md bg-[#FAFAFA] px-3 py-1.5 text-xs font-medium text-[#0A0A0B] transition-colors hover:bg-[#E4E4E7]"
                    >
                      <Plus className="h-3.5 w-3.5" />
                      <span>{isSteward ? "Pin Context" : "Request Context Pin"}</span>
                    </button>
                  </div>

                  {/* Inline Pin / Request Form */}
                  {showPinForm && (
                    <form
                      onSubmit={(e) => void handlePinSubmit(e)}
                      data-testid="pin-context-form"
                      className="rounded-lg border border-white/[0.1] bg-[#111113] p-4 space-y-4"
                    >
                      <div className="flex items-center justify-between">
                        <div className="flex items-center gap-2 text-xs font-medium text-[#FAFAFA]">
                          <Pin className="h-3.5 w-3.5 text-[#38BDF8]" />
                          <span>
                            {isSteward
                              ? `Pin context directly to ${detail.skill_id}`
                              : `Propose context subscription for ${detail.skill_id}`}
                          </span>
                        </div>
                        <button
                          type="button"
                          onClick={() => setShowPinForm(false)}
                          className="text-[#71717A] hover:text-[#FAFAFA]"
                        >
                          <X className="h-4 w-4" />
                        </button>
                      </div>

                      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                        <div>
                          <label className="block text-[11px] font-medium text-[#A1A1AA]">
                            Target Type
                          </label>
                          <select
                            value={pinTargetType}
                            onChange={(e) => {
                              setPinTargetType(e.target.value as SubscriptionTargetType);
                              setPinTargetId("");
                            }}
                            className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 text-xs text-[#FAFAFA]"
                          >
                            {TARGET_TYPES.map((t) => (
                              <option key={t.value} value={t.value}>
                                {t.label}
                              </option>
                            ))}
                          </select>
                          <p className="mt-1 text-[10px] text-[#71717A]">
                            {TARGET_TYPES.find((t) => t.value === pinTargetType)?.hint}
                          </p>
                        </div>

                        <div>
                          <label className="block text-[11px] font-medium text-[#A1A1AA]">
                            Target ID / Canonical Key
                          </label>
                          {(pinTargetType === "entity" || pinTargetType === "wiki_page") &&
                          entities.length > 0 ? (
                            <div className="mt-1 flex gap-1.5">
                              <select
                                value={
                                  entities.some((en) => en.canonical_key === pinTargetId)
                                    ? pinTargetId
                                    : ""
                                }
                                onChange={(e) => {
                                  const key = e.target.value;
                                  setPinTargetId(key);
                                  const found = entities.find((en) => en.canonical_key === key);
                                  if (found && !pinLabel) setPinLabel(found.display_name);
                                }}
                                className="w-1/2 rounded border border-white/[0.1] bg-[#0A0A0B] px-2 py-1.5 text-xs text-[#FAFAFA]"
                              >
                                <option value="">Pick entity...</option>
                                {entities.map((en) => (
                                  <option key={en.entity_id} value={en.canonical_key}>
                                    {en.display_name} ({en.canonical_key})
                                  </option>
                                ))}
                              </select>
                              <input
                                type="text"
                                value={pinTargetId}
                                onChange={(e) => setPinTargetId(e.target.value)}
                                placeholder="veh:alpha-credit-offshore-lp"
                                required
                                className="w-1/2 rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 font-mono text-xs text-[#FAFAFA] placeholder:text-[#52525B]"
                              />
                            </div>
                          ) : pinTargetType === "topic" && topics.length > 0 ? (
                            <div className="mt-1 flex gap-1.5">
                              <select
                                value={topics.some((t) => t.slug === pinTargetId) ? pinTargetId : ""}
                                onChange={(e) => {
                                  const slug = e.target.value;
                                  setPinTargetId(slug);
                                  const found = topics.find((t) => t.slug === slug);
                                  if (found && !pinLabel) setPinLabel(found.pref_label);
                                }}
                                className="w-1/2 rounded border border-white/[0.1] bg-[#0A0A0B] px-2 py-1.5 text-xs text-[#FAFAFA]"
                              >
                                <option value="">Pick topic...</option>
                                {topics.map((t) => (
                                  <option key={t.topic_id} value={t.slug}>
                                    {t.pref_label} ({t.slug})
                                  </option>
                                ))}
                              </select>
                              <input
                                type="text"
                                value={pinTargetId}
                                onChange={(e) => setPinTargetId(e.target.value)}
                                placeholder="topic-slug"
                                required
                                className="w-1/2 rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 font-mono text-xs text-[#FAFAFA] placeholder:text-[#52525B]"
                              />
                            </div>
                          ) : (
                            <input
                              type="text"
                              value={pinTargetId}
                              onChange={(e) => setPinTargetId(e.target.value)}
                              placeholder={
                                pinTargetType === "knowledge_item"
                                  ? "kf:dag-live-admin-nav"
                                  : pinTargetType === "claim_slice"
                                    ? "veh:alpha-credit-offshore-lp or *"
                                    : "target identifier"
                              }
                              required
                              className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 font-mono text-xs text-[#FAFAFA] placeholder:text-[#52525B]"
                            />
                          )}
                        </div>

                        <div>
                          <label className="block text-[11px] font-medium text-[#A1A1AA]">
                            Section / Chunk Slugs (optional, comma-separated)
                          </label>
                          <input
                            type="text"
                            value={pinSections}
                            onChange={(e) => setPinSections(e.target.value)}
                            placeholder="live-query-contract, overview"
                            className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 font-mono text-xs text-[#FAFAFA] placeholder:text-[#52525B]"
                          />
                        </div>

                        <div>
                          <label className="block text-[11px] font-medium text-[#A1A1AA]">
                            Predicates Filter (optional, comma-separated)
                          </label>
                          <input
                            type="text"
                            value={pinPredicates}
                            onChange={(e) => setPinPredicates(e.target.value)}
                            placeholder="has_admin_code, has_nav_source"
                            className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 font-mono text-xs text-[#FAFAFA] placeholder:text-[#52525B]"
                          />
                        </div>

                        <div>
                          <label className="block text-[11px] font-medium text-[#A1A1AA]">
                            Label (optional)
                          </label>
                          <input
                            type="text"
                            value={pinLabel}
                            onChange={(e) => setPinLabel(e.target.value)}
                            placeholder="Human-readable label for this context pin"
                            className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 text-xs text-[#FAFAFA] placeholder:text-[#52525B]"
                          />
                        </div>

                        <div className="grid grid-cols-3 gap-2">
                          <div>
                            <label className="block text-[11px] font-medium text-[#A1A1AA]">
                              Pin Mode
                            </label>
                            <select
                              value={pinMode}
                              onChange={(e) => setPinMode(e.target.value as SubscriptionPinMode)}
                              className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2 py-1.5 text-xs text-[#FAFAFA]"
                            >
                              <option value="live">live</option>
                              <option value="pinned">pinned</option>
                            </select>
                          </div>
                          <div>
                            <label className="block text-[11px] font-medium text-[#A1A1AA]">
                              Channel
                            </label>
                            <select
                              value={pinChannel}
                              onChange={(e) =>
                                setPinChannel(
                                  e.target.value as "" | "dev" | "staging" | "production",
                                )
                              }
                              className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2 py-1.5 text-xs text-[#FAFAFA]"
                            >
                              <option value="">default</option>
                              <option value="dev">dev</option>
                              <option value="staging">staging</option>
                              <option value="production">production</option>
                            </select>
                          </div>
                          <div>
                            <label className="block text-[11px] font-medium text-[#A1A1AA]">
                              Source
                            </label>
                            <select
                              value={pinSource}
                              onChange={(e) => setPinSource(e.target.value as "ui" | "skill")}
                              className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2 py-1.5 text-xs text-[#FAFAFA]"
                            >
                              <option value="ui">ui</option>
                              <option value="skill">skill</option>
                            </select>
                          </div>
                        </div>
                      </div>

                      <div>
                        <label className="block text-[11px] font-medium text-[#A1A1AA]">
                          Rationale{" "}
                          <span className="font-normal text-[#71717A]">
                            (required for bounded agent auto-approval)
                          </span>
                        </label>
                        <input
                          type="text"
                          value={pinRationale}
                          onChange={(e) => setPinRationale(e.target.value)}
                          placeholder="Why this skill requires this context target..."
                          className="mt-1 w-full rounded border border-white/[0.1] bg-[#0A0A0B] px-2.5 py-1.5 text-xs text-[#FAFAFA] placeholder:text-[#52525B]"
                        />
                      </div>

                      <div className="flex items-center justify-end gap-2 pt-1">
                        <button
                          type="button"
                          onClick={() => setShowPinForm(false)}
                          className="rounded px-3 py-1.5 text-xs text-[#A1A1AA] hover:text-[#FAFAFA]"
                        >
                          Cancel
                        </button>
                        <button
                          type="submit"
                          disabled={submittingPin || !pinTargetId.trim()}
                          className="rounded bg-[#FAFAFA] px-3.5 py-1.5 text-xs font-medium text-[#0A0A0B] hover:bg-[#E4E4E7] disabled:opacity-50"
                        >
                          {submittingPin
                            ? "Submitting..."
                            : isSteward
                              ? "Pin Directly"
                              : "Submit Request for Approval"}
                        </button>
                      </div>
                    </form>
                  )}

                  {/* Active Subscriptions List */}
                  <div className="overflow-hidden rounded-lg border border-white/[0.08] bg-[#111113]">
                    {detail.subscriptions.length === 0 ? (
                      <div className="px-4 py-8 text-center text-xs text-[#71717A]">
                        No active context subscriptions authorized for this caller.
                      </div>
                    ) : (
                      <div className="divide-y divide-white/[0.06]">
                        {detail.subscriptions.map((sub) => {
                          const canOpenInspector =
                            sub.target_type === "entity" || sub.target_type === "wiki_page";
                          return (
                            <div
                              key={sub.subscription_id}
                              data-testid={`subscription-row-${sub.subscription_id}`}
                              className="flex flex-wrap items-start justify-between gap-4 px-4 py-3.5 transition-colors hover:bg-white/[0.02]"
                            >
                              <div className="min-w-0 flex-1">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="rounded border border-white/[0.1] bg-white/[0.04] px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-wider text-[#D4D4D8]">
                                    {sub.target_type}
                                  </span>
                                  <span className="text-xs font-medium text-[#FAFAFA]">
                                    {sub.label || sub.target_id}
                                  </span>
                                  {canOpenInspector ? (
                                    <button
                                      type="button"
                                      onClick={() => onSelectEntity(sub.target_id)}
                                      className="inline-flex items-center gap-0.5 font-mono text-[11px] text-[#38BDF8] hover:underline"
                                    >
                                      <span>{sub.target_id}</span>
                                      <ArrowUpRight className="h-3 w-3" />
                                    </button>
                                  ) : (
                                    <span className="font-mono text-[11px] text-[#A1A1AA]">
                                      {sub.target_id}
                                    </span>
                                  )}
                                  <span
                                    className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[10px] ${
                                      sub.pin_mode === "pinned"
                                        ? "border border-[#38BDF8]/30 bg-[#38BDF8]/10 text-[#38BDF8]"
                                        : "border border-white/[0.08] bg-white/[0.03] text-[#A1A1AA]"
                                    }`}
                                  >
                                    {sub.pin_mode}
                                    {sub.channel ? `:${sub.channel}` : ""}
                                  </span>
                                  <span className="inline-flex items-center gap-1 font-mono text-[10px] text-[#71717A]">
                                    <span
                                      className={`h-1.5 w-1.5 rounded-full ${wallDotClass(sub.wall_side)}`}
                                    />
                                    {sub.wall_side}
                                  </span>
                                </div>

                                {(sub.section_ids.length > 0 ||
                                  sub.predicates.length > 0 ||
                                  sub.context_purpose) && (
                                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5 font-mono text-[10px] text-[#A1A1AA]">
                                    {sub.section_ids.map((s) => (
                                      <span
                                        key={s}
                                        className="rounded border border-white/[0.07] bg-[#0A0A0B] px-1.5 py-0.5"
                                      >
                                        chunk:{s}
                                      </span>
                                    ))}
                                    {sub.predicates.map((p) => (
                                      <span
                                        key={p}
                                        className="rounded border border-white/[0.07] bg-[#0A0A0B] px-1.5 py-0.5"
                                      >
                                        pred:{p}
                                      </span>
                                    ))}
                                    {sub.context_purpose && (
                                      <span className="rounded border border-white/[0.07] bg-[#0A0A0B] px-1.5 py-0.5">
                                        purpose:{sub.context_purpose}
                                      </span>
                                    )}
                                  </div>
                                )}

                                {sub.rationale && (
                                  <p className="mt-1.5 text-[11px] text-[#71717A]">
                                    {sub.rationale}
                                  </p>
                                )}
                              </div>

                              <button
                                type="button"
                                disabled={actionBusyId === sub.subscription_id}
                                onClick={() => void handleUnpin(sub.subscription_id)}
                                className="inline-flex shrink-0 items-center gap-1 rounded border border-white/[0.08] bg-white/[0.02] px-2.5 py-1 text-[11px] text-[#A1A1AA] transition-colors hover:border-[#F43F5E]/40 hover:bg-[#F43F5E]/10 hover:text-[#FDA4AF] disabled:opacity-50"
                              >
                                <PinOff className="h-3 w-3" />
                                <span>{isSteward ? "Unpin" : "Request Unpin"}</span>
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* TAB 2: PROPOSALS & BOUNDED APPROVAL AGENT */}
              {activeTab === "proposals" && (
                <div className="mx-auto max-w-5xl space-y-6">
                  {/* Pending Subscription Proposals Queue */}
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div>
                        <h3 className="text-sm font-medium text-[#FAFAFA]">
                          Pending Skill Subscription Proposals
                        </h3>
                        <p className="mt-0.5 text-xs text-[#71717A]">
                          Governed ADR-007 change sets awaiting steward review or bounded agent evaluation.
                        </p>
                      </div>
                      <div className="inline-flex rounded-md border border-white/[0.08] bg-[#111113] p-0.5 text-[11px]">
                        <button
                          type="button"
                          onClick={() => setProposalScope("skill")}
                          className={`rounded px-2.5 py-1 ${
                            proposalScope === "skill"
                              ? "bg-white/[0.1] text-[#FAFAFA]"
                              : "text-[#71717A] hover:text-[#D4D4D8]"
                          }`}
                        >
                          This Skill ({detail.pending_proposals.length})
                        </button>
                        <button
                          type="button"
                          onClick={() => setProposalScope("all")}
                          className={`rounded px-2.5 py-1 ${
                            proposalScope === "all"
                              ? "bg-white/[0.1] text-[#FAFAFA]"
                              : "text-[#71717A] hover:text-[#D4D4D8]"
                          }`}
                        >
                          All Skills ({allProposals.length})
                        </button>
                      </div>
                    </div>

                    <div className="overflow-hidden rounded-lg border border-white/[0.08] bg-[#111113]">
                      {visibleProposals.length === 0 ? (
                        <div className="px-4 py-8 text-center text-xs text-[#71717A]">
                          No pending subscription proposals in this view.
                        </div>
                      ) : (
                        <div className="divide-y divide-white/[0.06]">
                          {visibleProposals.map((p) => (
                            <div
                              key={p.change_id}
                              data-testid={`proposal-row-${p.change_id}`}
                              className="space-y-2.5 px-4 py-3.5"
                            >
                              <div className="flex flex-wrap items-start justify-between gap-3">
                                <div className="min-w-0 flex-1">
                                  <div className="flex flex-wrap items-center gap-2">
                                    <span className="rounded border border-[#F59E0B]/30 bg-[#F59E0B]/10 px-1.5 py-0.5 font-mono text-[10px] text-[#F59E0B]">
                                      {p.op || "upsert"}
                                    </span>
                                    <span className="text-xs font-medium text-[#FAFAFA]">
                                      {p.title}
                                    </span>
                                    <span className="font-mono text-[10px] text-[#71717A]">
                                      {p.change_id}
                                    </span>
                                  </div>
                                  <div className="mt-1 flex flex-wrap items-center gap-3 font-mono text-[10px] text-[#A1A1AA]">
                                    <span>skill: {p.skill_id || "—"}</span>
                                    <span>
                                      target: {p.target_type || "?"}:{p.target_id || "?"}
                                    </span>
                                    <span>source: {p.source}</span>
                                    <span>author: {p.author_name || p.author_id}</span>
                                    <span className="inline-flex items-center gap-1">
                                      <span
                                        className={`h-1.5 w-1.5 rounded-full ${wallDotClass(p.wall_side)}`}
                                      />
                                      {p.wall_side || "public_side"}
                                    </span>
                                  </div>
                                  {p.reason && (
                                    <p className="mt-1.5 text-[11px] text-[#A1A1AA]">{p.reason}</p>
                                  )}
                                </div>

                                {p.can_approve && (
                                  <div className="flex shrink-0 items-center gap-1.5">
                                    <input
                                      type="text"
                                      value={reviewComments[p.change_id] || ""}
                                      onChange={(e) =>
                                        setReviewComments((prev) => ({
                                          ...prev,
                                          [p.change_id]: e.target.value,
                                        }))
                                      }
                                      placeholder="Review note..."
                                      className="w-36 rounded border border-white/[0.1] bg-[#0A0A0B] px-2 py-1 text-[11px] text-[#FAFAFA] placeholder:text-[#52525B]"
                                    />
                                    <button
                                      type="button"
                                      disabled={actionBusyId === p.change_id}
                                      onClick={() => void handleApproveProposal(p.change_id)}
                                      className="inline-flex items-center gap-1 rounded bg-[#34D399]/15 px-2.5 py-1 text-[11px] font-medium text-[#34D399] hover:bg-[#34D399]/25 disabled:opacity-50"
                                    >
                                      <Check className="h-3 w-3" />
                                      <span>Approve</span>
                                    </button>
                                    <button
                                      type="button"
                                      disabled={actionBusyId === p.change_id}
                                      onClick={() => void handleRejectProposal(p.change_id)}
                                      className="inline-flex items-center gap-1 rounded bg-[#F43F5E]/15 px-2.5 py-1 text-[11px] font-medium text-[#FDA4AF] hover:bg-[#F43F5E]/25 disabled:opacity-50"
                                    >
                                      <X className="h-3 w-3" />
                                      <span>Reject</span>
                                    </button>
                                  </div>
                                )}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>

                  {/* Bounded Subscription Approval Agent Policy & Audit */}
                  {agentStatus && (
                    <div className="space-y-3">
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div className="flex items-center gap-2">
                          <ShieldCheck className="h-4 w-4 text-[#38BDF8]" />
                          <div>
                            <h3 className="text-sm font-medium text-[#FAFAFA]">
                              Bounded Subscription Approval Agent
                            </h3>
                            <p className="text-xs text-[#71717A]">
                              Principal{" "}
                              <span className="font-mono text-[#D4D4D8]">{agentStatus.agent_id}</span>{" "}
                              · strictly <span className="font-mono text-[#34D399]">public_side</span>{" "}
                              (zero MNPI access)
                            </p>
                          </div>
                        </div>

                        {isSteward && (
                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              disabled={agentBusy}
                              onClick={() => void handleToggleAutoApprove()}
                              className={`rounded border px-2.5 py-1 text-[11px] font-medium transition-colors ${
                                agentStatus.bounds.auto_approve_on_event
                                  ? "border-[#34D399]/40 bg-[#34D399]/10 text-[#34D399]"
                                  : "border-white/[0.1] bg-white/[0.03] text-[#A1A1AA] hover:text-[#FAFAFA]"
                              }`}
                            >
                              Live Auto-Approve:{" "}
                              {agentStatus.bounds.auto_approve_on_event ? "ON" : "OFF"}
                            </button>
                            <button
                              type="button"
                              disabled={agentBusy}
                              onClick={() => void handleRunAgent(true)}
                              className="rounded border border-white/[0.1] bg-white/[0.03] px-2.5 py-1 text-[11px] text-[#E4E4E7] hover:bg-white/[0.07]"
                            >
                              Dry Run
                            </button>
                            <button
                              type="button"
                              disabled={agentBusy}
                              onClick={() => void handleRunAgent(false)}
                              className="rounded bg-[#FAFAFA] px-2.5 py-1 text-[11px] font-medium text-[#0A0A0B] hover:bg-[#E4E4E7]"
                            >
                              Run Sweep
                            </button>
                          </div>
                        )}
                      </div>

                      {/* Policy Bounds Grid */}
                      <div className="grid grid-cols-2 gap-2.5 rounded-lg border border-white/[0.08] bg-[#111113] p-3.5 text-xs md:grid-cols-4">
                        <div>
                          <div className="text-[10px] uppercase tracking-wider text-[#71717A]">
                            Allowed Wall
                          </div>
                          <div className="mt-1 font-mono text-[#34D399]">
                            {agentStatus.bounds.allowed_wall_sides.join(", ")}
                          </div>
                        </div>
                        <div>
                          <div className="text-[10px] uppercase tracking-wider text-[#71717A]">
                            Allowed Ops
                          </div>
                          <div className="mt-1 font-mono text-[#E4E4E7]">
                            {agentStatus.bounds.allowed_ops.join(", ")}
                          </div>
                        </div>
                        <div>
                          <div className="text-[10px] uppercase tracking-wider text-[#71717A]">
                            Max Pins / Skill
                          </div>
                          <div className="mt-1 font-mono text-[#E4E4E7] tabular-nums">
                            {agentStatus.bounds.max_active_subscriptions_per_skill}
                          </div>
                        </div>
                        <div>
                          <div className="text-[10px] uppercase tracking-wider text-[#71717A]">
                            Wildcard Target (*)
                          </div>
                          <div className="mt-1 font-mono text-[#F59E0B]">
                            {agentStatus.bounds.disallow_wildcard_targets ? "escalated" : "allowed"}
                          </div>
                        </div>
                        <div className="col-span-2">
                          <div className="text-[10px] uppercase tracking-wider text-[#71717A]">
                            Allowed Target Types
                          </div>
                          <div className="mt-1 font-mono text-[11px] text-[#D4D4D8]">
                            {agentStatus.bounds.allowed_target_types.join(", ")}
                          </div>
                        </div>
                        <div className="col-span-2">
                          <div className="text-[10px] uppercase tracking-wider text-[#71717A]">
                            Public Read ACL Allowlist
                          </div>
                          <div className="mt-1 font-mono text-[11px] text-[#D4D4D8]">
                            {agentStatus.bounds.allowed_read_acl_groups.join(", ")}
                          </div>
                        </div>
                      </div>

                      {/* Recent Decisions Audit Trail */}
                      <div className="overflow-hidden rounded-lg border border-white/[0.08] bg-[#111113]">
                        <div className="flex items-center justify-between border-b border-white/[0.06] px-4 py-2 text-[11px] text-[#A1A1AA]">
                          <span>Recent Evaluation Audit ({agentStatus.decision_count})</span>
                          <span className="font-mono text-[10px] text-[#71717A]">
                            cursor: {agentStatus.cursor || "none"}
                          </span>
                        </div>
                        {agentStatus.recent_decisions.length === 0 ? (
                          <div className="px-4 py-6 text-center text-xs text-[#71717A]">
                            No proposals evaluated yet. Trigger a Dry Run or Sweep above.
                          </div>
                        ) : (
                          <div className="divide-y divide-white/[0.06]">
                            {agentStatus.recent_decisions.map((dec) => {
                              const expanded = expandedDecisionId === dec.decision_id;
                              return (
                                <div key={dec.decision_id} className="px-4 py-3">
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setExpandedDecisionId(expanded ? null : dec.decision_id)
                                    }
                                    className="flex w-full items-center justify-between gap-3 text-left"
                                  >
                                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                                      <span
                                        className={`rounded border px-1.5 py-0.5 font-mono text-[10px] ${decisionPillClass(dec.decision)}`}
                                      >
                                        {dec.decision}
                                      </span>
                                      <span className="font-mono text-[11px] text-[#FAFAFA]">
                                        {dec.change_id}
                                      </span>
                                      {dec.skill_id && (
                                        <span className="font-mono text-[11px] text-[#A1A1AA]">
                                          {dec.skill_id} → {dec.target_type}:{dec.target_id}
                                        </span>
                                      )}
                                    </div>
                                    <span className="shrink-0 text-[11px] text-[#71717A]">
                                      {dec.checks.filter((c) => c.passed).length}/
                                      {dec.checks.length} checks
                                    </span>
                                  </button>
                                  <div className="mt-1 text-[11px] text-[#A1A1AA]">{dec.summary}</div>

                                  {expanded && dec.checks.length > 0 && (
                                    <div className="mt-2.5 grid grid-cols-1 gap-1.5 border-t border-white/[0.06] pt-2.5 md:grid-cols-2">
                                      {dec.checks.map((chk) => (
                                        <div
                                          key={chk.rule}
                                          className="flex items-start gap-1.5 text-[11px]"
                                        >
                                          {chk.passed ? (
                                            <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#34D399]" />
                                          ) : (
                                            <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#F59E0B]" />
                                          )}
                                          <div className="min-w-0">
                                            <div className="font-mono text-[10px] text-[#E4E4E7]">
                                              {chk.rule}
                                            </div>
                                            <div className="text-[10px] text-[#71717A]">
                                              {chk.detail}
                                            </div>
                                          </div>
                                        </div>
                                      ))}
                                    </div>
                                  )}
                                </div>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              )}

              {/* TAB 3: LIVE CONTEXT PULL PREVIEW + SEP-3415 EVENTS */}
              {activeTab === "context" && (
                <div className="mx-auto max-w-5xl space-y-5">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div>
                      <h3 className="text-sm font-medium text-[#FAFAFA]">
                        One-Call Subscribed Context Pack
                      </h3>
                      <p className="mt-0.5 text-xs text-[#71717A]">
                        Live caller-authorized assembly from{" "}
                        <span className="font-mono">GET /api/v1/skills/{detail.skill_id}/context</span>.
                      </p>
                    </div>
                    <div className="flex items-center gap-2">
                      <div className="inline-flex rounded-md border border-white/[0.08] bg-[#111113] p-0.5 text-[11px]">
                        <button
                          type="button"
                          onClick={() => setContextFormat("items")}
                          className={`rounded px-2.5 py-1 ${
                            contextFormat === "items"
                              ? "bg-white/[0.1] text-[#FAFAFA]"
                              : "text-[#71717A]"
                          }`}
                        >
                          Structured
                        </button>
                        <button
                          type="button"
                          onClick={() => setContextFormat("markdown")}
                          className={`rounded px-2.5 py-1 ${
                            contextFormat === "markdown"
                              ? "bg-white/[0.1] text-[#FAFAFA]"
                              : "text-[#71717A]"
                          }`}
                        >
                          Markdown
                        </button>
                      </div>
                      <button
                        type="button"
                        disabled={loadingPull}
                        onClick={() => void loadLivePull(detail.skill_id)}
                        className="inline-flex items-center gap-1.5 rounded border border-white/[0.1] bg-white/[0.04] px-3 py-1.5 text-xs text-[#FAFAFA] hover:bg-white/[0.08]"
                      >
                        <RefreshCw className={`h-3.5 w-3.5 ${loadingPull ? "animate-spin" : ""}`} />
                        <span>Pull Now</span>
                      </button>
                    </div>
                  </div>

                  {contextPack && (
                    <>
                      <div className="flex flex-wrap items-center gap-4 rounded-lg border border-white/[0.08] bg-[#111113] px-4 py-2.5 font-mono text-[11px] text-[#A1A1AA] tabular-nums">
                        <span>items: {contextPack.item_count}</span>
                        <span>conflicts: {contextPack.conflict_count}</span>
                        <span>epoch: {contextPack.data_epoch}</span>
                        <span>cursor: {contextPack.cursor}</span>
                        <span>receipt: {formatReceiptShort(contextPack.receipt_id)}</span>
                      </div>

                      {contextFormat === "markdown" ? (
                        <pre className="max-h-[36rem] overflow-auto rounded-lg border border-white/[0.08] bg-[#0D0D0F] p-4 font-mono text-xs leading-relaxed text-[#D4D4D8] whitespace-pre-wrap">
                          {contextPack.markdown}
                        </pre>
                      ) : (
                        <div className="space-y-3">
                          {contextPack.items.map((item) => (
                            <div
                              key={item.subscription_id}
                              className="rounded-lg border border-white/[0.08] bg-[#111113] p-4"
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex items-center gap-2">
                                  <Layers className="h-3.5 w-3.5 text-[#71717A]" />
                                  <span className="text-xs font-medium text-[#FAFAFA]">
                                    {item.label}
                                  </span>
                                  <span className="font-mono text-[10px] text-[#A1A1AA]">
                                    {item.target_type}:{item.target_id}
                                  </span>
                                </div>
                                <div className="flex items-center gap-2 font-mono text-[10px] text-[#71717A]">
                                  {item.pin?.drifted && (
                                    <span className="inline-flex items-center gap-1 rounded border border-[#F59E0B]/30 bg-[#F59E0B]/10 px-1.5 py-0.5 text-[#F59E0B]">
                                      <AlertTriangle className="h-3 w-3" />
                                      drifted
                                    </span>
                                  )}
                                  <span>sha256:{item.content_sha256.slice(0, 10)}</span>
                                </div>
                              </div>
                              <pre className="mt-3 max-h-64 overflow-auto rounded border border-white/[0.06] bg-[#0A0A0B] p-3 font-mono text-[11px] leading-relaxed text-[#D4D4D8] whitespace-pre-wrap">
                                {item.markdown}
                              </pre>
                            </div>
                          ))}
                        </div>
                      )}
                    </>
                  )}

                  {/* Pointer-Only Change Events Feed */}
                  {changesFeed && (
                    <div className="overflow-hidden rounded-lg border border-white/[0.08] bg-[#111113]">
                      <div className="flex items-center justify-between border-b border-white/[0.06] px-4 py-2 text-[11px] text-[#A1A1AA]">
                        <span className="flex items-center gap-1.5">
                          <Sparkles className="h-3.5 w-3.5 text-[#38BDF8]" />
                          Recent Change Events (SEP-3415 Pointer-Only Feed)
                        </span>
                        <span className="font-mono text-[10px] text-[#71717A]">
                          cursor: {changesFeed.cursor}
                        </span>
                      </div>
                      {changesFeed.events.length === 0 ? (
                        <div className="px-4 py-5 text-center text-xs text-[#71717A]">
                          No recent change events recorded for this skill.
                        </div>
                      ) : (
                        <div className="divide-y divide-white/[0.06] font-mono text-[11px]">
                          {changesFeed.events.slice(-10).reverse().map((ev) => (
                            <div
                              key={`${ev.eventId}-${ev.cursor}`}
                              className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-[#D4D4D8]"
                            >
                              <div className="flex items-center gap-2">
                                <span className="rounded bg-white/[0.05] px-1.5 py-0.5 text-[10px] text-[#38BDF8]">
                                  {ev.change_kind}
                                </span>
                                <span>
                                  {ev.target_type}:{ev.target_id}
                                </span>
                              </div>
                              <div className="flex items-center gap-3 text-[10px] text-[#71717A]">
                                <span>{ev.eventId}</span>
                                <span>{ev.cursor}</span>
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}

              {/* TAB 4: SKILL.MD PROCEDURE */}
              {activeTab === "procedure" && (
                <div className="mx-auto max-w-4xl space-y-4">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[#A1A1AA]">
                      <FileCode2 className="h-3.5 w-3.5" />
                      Declared Tools:
                    </span>
                    {detail.include_tools.length > 0 ? (
                      detail.include_tools.map((tool) => (
                        <span
                          key={tool}
                          className="rounded border border-white/[0.08] bg-[#111113] px-2 py-0.5 font-mono text-[11px] text-[#D4D4D8]"
                        >
                          {tool}
                        </span>
                      ))
                    ) : (
                      <span className="text-xs text-[#71717A]">None declared</span>
                    )}
                  </div>

                  <div className="overflow-hidden rounded-lg border border-white/[0.08] bg-[#111113]">
                    <div className="flex items-center gap-2 border-b border-white/[0.06] px-4 py-2 font-mono text-[11px] text-[#A1A1AA]">
                      <FileText className="h-3.5 w-3.5" />
                      <span>{detail.resource_uris.skill_md}</span>
                    </div>
                    <pre className="overflow-x-auto p-4 font-mono text-xs leading-relaxed text-[#E4E4E7] whitespace-pre-wrap">
                      {detail.body_markdown || "_No procedure body recorded._"}
                    </pre>
                  </div>
                </div>
              )}

              {/* TAB 5: HARNESS BUNDLE */}
              {activeTab === "install" && (
                <SkillBundlePanel
                  auth={auth}
                  detail={detail}
                  onNavigateView={onNavigateView}
                />
              )}
            </div>
          </>
        )}
      </section>
    </div>
  );
}
