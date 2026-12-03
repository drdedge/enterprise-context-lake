import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Archive,
  Check,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileDiff,
  GitPullRequest,
  Plus,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { ApiError, nuggetsApi } from "../api/client";
import type {
  AuthContextState,
  ChangeSetDTO,
  KnowledgeNuggetCreateInputDTO,
  KnowledgeNuggetDTO,
  NuggetCountsByStatusDTO,
  NuggetKind,
  NuggetStatus,
  NuggetTriageAction,
  PrincipalMeDTO,
  SkillSummaryDTO,
  TraceSourcePlatform,
  WallSide,
} from "../types/api";
import {
  formatShortTraceId,
  getNuggetKindMeta,
  getNuggetStatusMeta,
  getSourcePlatformLabel,
  isWallAllowedForCaller,
  sanitizeTraceUrl,
} from "../utils/curatorHelpers";
import {
  formatShortDate,
  formatWallSideLabel,
  isStewardPrincipal,
  wallDotClass,
} from "../utils/platform";
import { ChangeSetReviewCard } from "./ChangeSetReviewCard";

export interface NuggetTriagePanelProps {
  auth: AuthContextState;
  me: PrincipalMeDTO | null;
  skills: SkillSummaryDTO[];
  dataEpoch: number;
  onCountsChange?: (counts: NuggetCountsByStatusDTO) => void;
  onSelectEntity: (idOrKey: string) => void;
  onMutated: () => void;
}

export function isNuggetSelfSubmitted(
  nugget: Pick<KnowledgeNuggetDTO, "submitted_by">,
  me: PrincipalMeDTO | null | undefined,
): boolean {
  return Boolean(me?.user_id && nugget.submitted_by === me.user_id);
}

const ALL_STATUSES: NuggetStatus[] = [
  "ingested",
  "proposed",
  "ratified",
  "rejected",
  "archived",
];

const ALL_KINDS: NuggetKind[] = [
  "correction",
  "schema_drift",
  "nuance",
  "conflict",
  "workflow_pattern",
];

const ALL_PLATFORMS: TraceSourcePlatform[] = [
  "langsmith",
  "langfuse",
  "phoenix",
  "braintrust",
  "datadog",
  "otel",
  "local_harness",
  "manual",
  "other",
];

const EMPTY_COUNTS: NuggetCountsByStatusDTO = {
  ingested: 0,
  proposed: 0,
  ratified: 0,
  rejected: 0,
  archived: 0,
};

export function NuggetTriagePanel({
  auth,
  me,
  skills,
  dataEpoch,
  onCountsChange,
  onSelectEntity,
  onMutated,
}: NuggetTriagePanelProps) {
  const [nuggets, setNuggets] = useState<KnowledgeNuggetDTO[]>([]);
  const [counts, setCounts] = useState<NuggetCountsByStatusDTO>(EMPTY_COUNTS);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<{
    kind: "ok" | "err";
    text: string;
  } | null>(null);

  // Filters
  const [statusFilter, setStatusFilter] = useState<"" | NuggetStatus>("");
  const [kindFilter, setKindFilter] = useState<"" | NuggetKind>("");
  const [platformFilter, setPlatformFilter] = useState<"" | TraceSourcePlatform>(
    "",
  );

  // Per-nugget UI state (cleared on persona switch)
  const [expandedClarifications, setExpandedClarifications] = useState<
    Record<string, boolean>
  >({});
  const [expandedRedlines, setExpandedRedlines] = useState<
    Record<string, boolean>
  >({});
  const [nuggetDetailCache, setNuggetDetailCache] = useState<
    Record<string, ChangeSetDTO | null>
  >({});
  const [loadingDetailId, setLoadingDetailId] = useState<string | null>(null);
  const [busyNuggetId, setBusyNuggetId] = useState<string | null>(null);

  // Submit Nugget Modal state
  const [submitOpen, setSubmitOpen] = useState(false);
  const [formKind, setFormKind] = useState<NuggetKind>("correction");
  const [formTitle, setFormTitle] = useState("");
  const [formPlatform, setFormPlatform] =
    useState<TraceSourcePlatform>("manual");
  const [formTraceId, setFormTraceId] = useState("");
  const [formTraceUrl, setFormTraceUrl] = useState("");
  const [formSkillId, setFormSkillId] = useState("");
  const [formKnowledgeItemId, setFormKnowledgeItemId] = useState("");
  const [formSectionId, setFormSectionId] = useState("");
  const [formWallSide, setFormWallSide] = useState<WallSide>("public_side");
  const [formSnippet, setFormSnippet] = useState("");
  const [formSuggestedFix, setFormSuggestedFix] = useState("");
  const [formClarifications, setFormClarifications] = useState<
    Array<{ question: string; answer: string }>
  >([]);
  const [formAutoPropose, setFormAutoPropose] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const isSteward = useMemo(() => isStewardPrincipal(me), [me]);

  const nuggetsSeqRef = useRef(0);
  const personaSeqRef = useRef(0);

  // Clear all persona-scoped state when caller identity changes or component unmounts
  useEffect(() => {
    personaSeqRef.current += 1;
    nuggetsSeqRef.current += 1;
    setNuggets([]);
    setCounts(EMPTY_COUNTS);
    onCountsChange?.(EMPTY_COUNTS);
    setNuggetDetailCache({});
    setExpandedRedlines({});
    setExpandedClarifications({});
    setLoadingDetailId(null);
    setBusyNuggetId(null);
    setLoading(false);
    setSubmitting(false);
    setSubmitOpen(false);
    setSubmitError(null);
    setFormKind("correction");
    setFormTitle("");
    setFormPlatform("manual");
    setFormTraceId("");
    setFormTraceUrl("");
    setFormSkillId("");
    setFormKnowledgeItemId("");
    setFormSectionId("");
    setFormWallSide("public_side");
    setFormSnippet("");
    setFormSuggestedFix("");
    setFormClarifications([]);
    setFormAutoPropose(true);
    setStatusMsg(null);
    setError(null);
    return () => {
      personaSeqRef.current += 1;
      nuggetsSeqRef.current += 1;
    };
  }, [
    auth.userId,
    auth.actorMode,
    auth.channelMode,
    auth.groupsOverage,
  ]);

  // Clamp submit-form wall selection whenever caller clearance changes
  useEffect(() => {
    setFormWallSide((prev) =>
      isWallAllowedForCaller(me, prev) ? prev : "public_side",
    );
  }, [me]);

  // Escape key closes submit dialog
  useEffect(() => {
    if (!submitOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setSubmitOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [submitOpen]);

  const loadNuggets = useCallback(async () => {
    const seq = ++nuggetsSeqRef.current;
    setLoading(true);
    setError(null);
    try {
      const res = await nuggetsApi.listNuggets(auth, {
        status: statusFilter || undefined,
        kind: kindFilter || undefined,
        source_platform: platformFilter || undefined,
        limit: 200,
      });
      if (seq !== nuggetsSeqRef.current) return;
      setNuggets(res.nuggets || []);
      const nextCounts: NuggetCountsByStatusDTO = {
        ...EMPTY_COUNTS,
        ...(res.counts_by_status || {}),
      };
      setCounts(nextCounts);
      onCountsChange?.(nextCounts);
    } catch (err: unknown) {
      if (seq !== nuggetsSeqRef.current) return;
      if (err instanceof ApiError && err.status === 401) {
        setError("Session revoked (401) — switch persona to continue.");
      } else if (err instanceof ApiError && err.status === 404) {
        setError("Nugget queue is not available for your current clearance.");
      } else {
        setError(
          err instanceof ApiError
            ? err.message
            : err instanceof Error
              ? err.message
              : "Failed to load nuggets.",
        );
      }
      setNuggets([]);
      setCounts(EMPTY_COUNTS);
      onCountsChange?.(EMPTY_COUNTS);
    } finally {
      if (seq === nuggetsSeqRef.current) {
        setLoading(false);
      }
    }
  }, [auth, statusFilter, kindFilter, platformFilter, onCountsChange]);

  useEffect(() => {
    void loadNuggets();
  }, [loadNuggets, dataEpoch]);

  const totalAcrossStatuses = useMemo(
    () =>
      ALL_STATUSES.reduce((acc, st) => acc + (counts[st] ?? 0), 0),
    [counts],
  );

  const traceUrlValidationError = useMemo(() => {
    const trimmed = formTraceUrl.trim();
    if (!trimmed) return null;
    return sanitizeTraceUrl(trimmed)
      ? null
      : "Trace URL must be a valid http:// or https:// URL without embedded credentials.";
  }, [formTraceUrl]);

  const handleToggleRedline = async (nugget: KnowledgeNuggetDTO) => {
    const nextOpen = !expandedRedlines[nugget.nugget_id];
    setExpandedRedlines((prev) => ({ ...prev, [nugget.nugget_id]: nextOpen }));
    if (
      nextOpen &&
      nugget.change_set_id &&
      !(nugget.nugget_id in nuggetDetailCache)
    ) {
      const personaSeq = personaSeqRef.current;
      setLoadingDetailId(nugget.nugget_id);
      try {
        const detail = await nuggetsApi.getNugget(auth, nugget.nugget_id);
        if (personaSeq !== personaSeqRef.current) return;
        setNuggetDetailCache((prev) => ({
          ...prev,
          [nugget.nugget_id]: detail.change_set ?? null,
        }));
      } catch (err: unknown) {
        if (personaSeq !== personaSeqRef.current) return;
        setStatusMsg({
          kind: "err",
          text:
            err instanceof ApiError && err.status === 404
              ? "Target or nugget not found for your clearance."
              : err instanceof Error
                ? err.message
                : "Failed to load nugget redline.",
        });
      } finally {
        if (personaSeq === personaSeqRef.current) {
          setLoadingDetailId((cur) => (cur === nugget.nugget_id ? null : cur));
        }
      }
    }
  };

  const handlePropose = async (nuggetId: string) => {
    const personaSeq = personaSeqRef.current;
    setBusyNuggetId(nuggetId);
    setStatusMsg(null);
    try {
      const res = await nuggetsApi.proposeNugget(auth, nuggetId);
      if (personaSeq !== personaSeqRef.current) return;
      setNuggetDetailCache((prev) => ({
        ...prev,
        [nuggetId]: res.change_set,
      }));
      setExpandedRedlines((prev) => ({ ...prev, [nuggetId]: true }));
      setStatusMsg({
        kind: "ok",
        text: `Proposed ADR-007 ChangeSet ${res.change_id}.`,
      });
      await loadNuggets();
      if (personaSeq !== personaSeqRef.current) return;
      onMutated();
    } catch (err: unknown) {
      if (personaSeq !== personaSeqRef.current) return;
      setStatusMsg({
        kind: "err",
        text:
          err instanceof ApiError && err.status === 404
            ? "Target or nugget not found for your clearance."
            : err instanceof ApiError
              ? err.message
              : "Failed to propose ChangeSet.",
      });
    } finally {
      if (personaSeq === personaSeqRef.current) {
        setBusyNuggetId((cur) => (cur === nuggetId ? null : cur));
      }
    }
  };

  const handleTriage = async (
    nuggetId: string,
    action: NuggetTriageAction,
    comment = "",
  ) => {
    const personaSeq = personaSeqRef.current;
    setBusyNuggetId(nuggetId);
    setStatusMsg(null);
    try {
      const res = await nuggetsApi.triageNugget(auth, nuggetId, {
        action,
        comment,
      });
      if (personaSeq !== personaSeqRef.current) return;
      if (res.change_set) {
        setNuggetDetailCache((prev) => ({
          ...prev,
          [nuggetId]: res.change_set,
        }));
      }
      setStatusMsg({
        kind: "ok",
        text:
          action === "approve"
            ? `Nugget ${nuggetId} ratified and merged.`
            : action === "reject"
              ? `Nugget ${nuggetId} rejected.`
              : `Nugget ${nuggetId} archived.`,
      });
      await loadNuggets();
      if (personaSeq !== personaSeqRef.current) return;
      onMutated();
    } catch (err: unknown) {
      if (personaSeq !== personaSeqRef.current) return;
      const msg =
        err instanceof ApiError && err.status === 404
          ? "Target or nugget not found for your clearance."
          : err instanceof ApiError
            ? err.message
            : "Triage action failed.";
      setStatusMsg({ kind: "err", text: msg });
      throw err;
    } finally {
      if (personaSeq === personaSeqRef.current) {
        setBusyNuggetId((cur) => (cur === nuggetId ? null : cur));
      }
    }
  };

  const resetForm = () => {
    setFormKind("correction");
    setFormTitle("");
    setFormPlatform("manual");
    setFormTraceId("");
    setFormTraceUrl("");
    setFormSkillId("");
    setFormKnowledgeItemId("");
    setFormSectionId("");
    setFormWallSide("public_side");
    setFormSnippet("");
    setFormSuggestedFix("");
    setFormClarifications([]);
    setFormAutoPropose(true);
    setSubmitError(null);
  };

  const handleSubmitNugget = async (e: React.FormEvent) => {
    e.preventDefault();
    if (traceUrlValidationError) {
      setSubmitError(traceUrlValidationError);
      return;
    }
    if (!formSnippet.trim() || !formSuggestedFix.trim()) {
      setSubmitError("Snippet excerpt and suggested fix are required.");
      return;
    }

    const personaSeq = personaSeqRef.current;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const cleanedClarifications = formClarifications
        .map((c) => ({
          question: c.question.trim(),
          answer: c.answer.trim(),
        }))
        .filter((c) => c.question && c.answer);

      const payload: KnowledgeNuggetCreateInputDTO = {
        kind: formKind,
        title: formTitle.trim() || undefined,
        source_platform: formPlatform,
        trace_id: formTraceId.trim() || null,
        trace_url: formTraceUrl.trim() ? sanitizeTraceUrl(formTraceUrl.trim()) : null,
        skill_id: formSkillId || null,
        knowledge_item_id: formKnowledgeItemId.trim() || null,
        section_id: formSectionId.trim() || null,
        wall_side: formWallSide,
        snippet_excerpt: formSnippet.trim(),
        suggested_fix: formSuggestedFix.trim(),
        clarifications: cleanedClarifications,
        auto_propose: formAutoPropose,
      };

      const res = await nuggetsApi.ingestNugget(auth, payload);
      if (personaSeq !== personaSeqRef.current) return;
      if (res.change_set) {
        setNuggetDetailCache((prev) => ({
          ...prev,
          [res.nugget.nugget_id]: res.change_set,
        }));
        setExpandedRedlines((prev) => ({
          ...prev,
          [res.nugget.nugget_id]: true,
        }));
      }
      setSubmitOpen(false);
      resetForm();
      setStatusMsg({
        kind: "ok",
        text: `Ingested nugget ${res.nugget.nugget_id} (receipt ${res.receipt_id.slice(0, 14)}${
          res.change_id ? ` · proposed ${res.change_id}` : ""
        }).`,
      });
      await loadNuggets();
      if (personaSeq !== personaSeqRef.current) return;
      onMutated();
    } catch (err: unknown) {
      if (personaSeq !== personaSeqRef.current) return;
      setSubmitError(
        err instanceof ApiError && err.status === 404
          ? "Target not found or outside your clearance."
          : err instanceof ApiError
            ? err.message
            : err instanceof Error
              ? err.message
              : "Failed to ingest nugget.",
      );
    } finally {
      if (personaSeq === personaSeqRef.current) {
        setSubmitting(false);
      }
    }
  };

  const hasActiveFilters = Boolean(statusFilter || kindFilter || platformFilter);

  return (
    <div
      data-testid="nugget-triage-panel"
      className="mx-auto max-w-6xl space-y-4"
    >
      {/* Post-ACL Status Summary Strip */}
      <div
        data-testid="nugget-status-counts"
        className="flex flex-wrap items-center gap-2"
      >
        <button
          type="button"
          onClick={() => setStatusFilter("")}
          className={`inline-flex min-h-7 items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium transition-colors ${
            statusFilter === ""
              ? "border-[#FAFAFA]/40 bg-[#18181B] text-[#FAFAFA]"
              : "border-white/[0.08] bg-[#111113] text-[#A1A1AA] hover:border-white/[0.16] hover:text-[#FAFAFA]"
          }`}
        >
          <span>All</span>
          <span className="font-mono text-[11px] tabular-nums text-[#94949E]">
            {totalAcrossStatuses}
          </span>
        </button>

        {ALL_STATUSES.map((st) => {
          const meta = getNuggetStatusMeta(st);
          const active = statusFilter === st;
          return (
            <button
              key={st}
              type="button"
              onClick={() => setStatusFilter(active ? "" : st)}
              className={`inline-flex min-h-7 items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium transition-colors ${
                active
                  ? "border-[#FAFAFA]/40 bg-[#18181B] text-[#FAFAFA]"
                  : "border-white/[0.08] bg-[#111113] text-[#A1A1AA] hover:border-white/[0.16] hover:text-[#FAFAFA]"
              }`}
            >
              <span>{meta.label}</span>
              <span className="font-mono text-[11px] tabular-nums text-[#94949E]">
                {counts[st] ?? 0}
              </span>
            </button>
          );
        })}
      </div>

      {/* Filter Toolbar + Submit Button */}
      <div className="flex flex-wrap items-end justify-between gap-3 rounded-lg border border-white/[0.08] bg-[#111113] p-3">
        <div className="flex flex-wrap items-end gap-3">
          <div className="flex flex-col gap-1">
            <label
              htmlFor="nugget-filter-status"
              className="text-[11px] font-medium text-[#94949E]"
            >
              Status
            </label>
            <select
              id="nugget-filter-status"
              data-testid="nugget-filter-status"
              value={statusFilter}
              onChange={(e) =>
                setStatusFilter(e.target.value as "" | NuggetStatus)
              }
              className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA]"
            >
              <option value="">All statuses</option>
              {ALL_STATUSES.map((st) => (
                <option key={st} value={st}>
                  {getNuggetStatusMeta(st).label}
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col gap-1">
            <label
              htmlFor="nugget-filter-kind"
              className="text-[11px] font-medium text-[#94949E]"
            >
              Kind
            </label>
            <select
              id="nugget-filter-kind"
              data-testid="nugget-filter-kind"
              value={kindFilter}
              onChange={(e) => setKindFilter(e.target.value as "" | NuggetKind)}
              className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA]"
            >
              <option value="">All kinds</option>
              {ALL_KINDS.map((k) => (
                <option key={k} value={k}>
                  {getNuggetKindMeta(k).label}
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col gap-1">
            <label
              htmlFor="nugget-filter-platform"
              className="text-[11px] font-medium text-[#94949E]"
            >
              Trace Platform
            </label>
            <select
              id="nugget-filter-platform"
              data-testid="nugget-filter-platform"
              value={platformFilter}
              onChange={(e) =>
                setPlatformFilter(e.target.value as "" | TraceSourcePlatform)
              }
              className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA]"
            >
              <option value="">All platforms</option>
              {ALL_PLATFORMS.map((p) => (
                <option key={p} value={p}>
                  {getSourcePlatformLabel(p)}
                </option>
              ))}
            </select>
          </div>

          {hasActiveFilters && (
            <button
              type="button"
              onClick={() => {
                setStatusFilter("");
                setKindFilter("");
                setPlatformFilter("");
              }}
              className="h-8 rounded border border-white/[0.1] bg-[#18181B] px-2.5 text-xs text-[#A1A1AA] hover:text-[#FAFAFA]"
            >
              Clear filters
            </button>
          )}
        </div>

        <button
          type="button"
          data-testid="nugget-open-submit-btn"
          onClick={() => {
            setSubmitError(null);
            setSubmitOpen(true);
          }}
          className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#FAFAFA] px-3 text-xs font-medium text-[#0A0A0B] transition-colors hover:bg-[#E4E4E7]"
        >
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
          <span>Submit Nugget</span>
        </button>
      </div>

      {/* Inline Status / Error Feedback */}
      {statusMsg && (
        <div
          role={statusMsg.kind === "err" ? "alert" : "status"}
          className={`flex items-center justify-between gap-2 rounded-lg border px-4 py-2 text-xs ${
            statusMsg.kind === "ok"
              ? "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]"
              : "border-[#F43F5E]/40 bg-[#2A1219] text-[#FDA4AF]"
          }`}
        >
          <span>{statusMsg.text}</span>
          <button
            type="button"
            aria-label="Dismiss status message"
            onClick={() => setStatusMsg(null)}
            className="rounded p-0.5 hover:bg-white/[0.08]"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="rounded-lg border border-[#F43F5E]/40 bg-[#2A1219] px-4 py-3 text-xs text-[#FDA4AF]"
        >
          {error}
        </div>
      )}

      {/* Nugget Cards List */}
      <div data-testid="nugget-list" className="space-y-3">
        {loading && nuggets.length === 0 ? (
          <div className="rounded-lg border border-white/[0.08] bg-[#111113] p-8 text-center text-xs text-[#94949E]">
            Loading knowledge nuggets…
          </div>
        ) : nuggets.length === 0 ? (
          <div className="rounded-lg border border-white/[0.08] bg-[#111113] p-8 text-center space-y-2">
            <div className="text-sm font-medium text-[#FAFAFA]">
              {hasActiveFilters
                ? "No nuggets match the selected filters"
                : "No knowledge nuggets queued yet"}
            </div>
            <p className="text-xs text-[#94949E]">
              {hasActiveFilters
                ? "Adjust or clear the status, kind, or trace platform filters above."
                : "Submit a BYO-trace nugget manually or run the zero-credentials knowledge-harvester skill from your local harness."}
            </p>
            <div className="pt-1">
              {hasActiveFilters ? (
                <button
                  type="button"
                  onClick={() => {
                    setStatusFilter("");
                    setKindFilter("");
                    setPlatformFilter("");
                  }}
                  className="rounded border border-white/[0.12] bg-[#18181B] px-3 py-1.5 text-xs font-medium text-[#FAFAFA] hover:bg-[#202024]"
                >
                  Clear filters
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => setSubmitOpen(true)}
                  className="inline-flex items-center gap-1.5 rounded bg-[#FAFAFA] px-3 py-1.5 text-xs font-medium text-[#0A0A0B] hover:bg-[#E4E4E7]"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Submit Nugget</span>
                </button>
              )}
            </div>
          </div>
        ) : (
          nuggets.map((nugget) => {
            const kindMeta = getNuggetKindMeta(nugget.kind);
            const statusMeta = getNuggetStatusMeta(nugget.status);
            const safeTraceUrl = sanitizeTraceUrl(nugget.trace_url);
            const clarificationsOpen = Boolean(
              expandedClarifications[nugget.nugget_id],
            );
            const redlineOpen = Boolean(expandedRedlines[nugget.nugget_id]);
            const cachedChangeSet = nuggetDetailCache[nugget.nugget_id] ?? null;
            const isBusy = busyNuggetId === nugget.nugget_id;

            return (
              <article
                key={nugget.nugget_id}
                data-testid={`nugget-card-${nugget.nugget_id}`}
                className="rounded-lg border border-white/[0.08] bg-[#111113] p-4 space-y-3"
              >
                {/* Card Header */}
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <span
                      className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium ${kindMeta.className}`}
                    >
                      {kindMeta.label}
                    </span>
                    <span
                      className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium ${statusMeta.className}`}
                    >
                      {statusMeta.label}
                    </span>
                    <h3 className="text-sm font-medium text-[#FAFAFA] break-words">
                      {nugget.title || nugget.nugget_id}
                    </h3>
                  </div>

                  <div className="flex shrink-0 flex-wrap items-center gap-2 text-[11px]">
                    <span className="inline-flex items-center gap-1.5 rounded border border-white/[0.08] bg-[#18181B] px-2 py-0.5 text-[#D4D4D8]">
                      <span
                        className={`h-1.5 w-1.5 rounded-full ${wallDotClass(
                          nugget.wall_side,
                        )}`}
                        aria-hidden="true"
                      />
                      {formatWallSideLabel(nugget.wall_side)}
                    </span>
                    <span className="rounded border border-white/[0.08] bg-[#18181B] px-2 py-0.5 font-mono text-[10px] text-[#A1A1AA]">
                      {getSourcePlatformLabel(nugget.source_platform)}
                    </span>
                  </div>
                </div>

                {/* Target & Trace Provenance Row */}
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 font-mono text-[11px] text-[#A1A1AA]">
                  <span>{nugget.nugget_id}</span>
                  {nugget.skill_id && (
                    <span className="rounded bg-[#18181B] px-1.5 py-0.5 text-[#E4E4E7]">
                      skill: {nugget.skill_id}
                    </span>
                  )}
                  {nugget.knowledge_item_id && (
                    <span className="rounded bg-[#18181B] px-1.5 py-0.5 text-[#D4D4D8]">
                      item: {nugget.knowledge_item_id}
                    </span>
                  )}
                  {nugget.entity_key && (
                    <button
                      type="button"
                      onClick={() => onSelectEntity(nugget.entity_key!)}
                      className="rounded bg-[#18181B] px-1.5 py-0.5 text-[#7DD3FC] hover:underline"
                    >
                      entity: {nugget.entity_key}
                    </button>
                  )}
                  {nugget.section_id && (
                    <span className="text-[#94949E]">§{nugget.section_id}</span>
                  )}
                  {nugget.trace_id && (
                    <span
                      title={nugget.trace_id}
                      className="text-[#94949E]"
                    >
                      trace: {formatShortTraceId(nugget.trace_id)}
                    </span>
                  )}
                  {safeTraceUrl ? (
                    <a
                      data-testid={`nugget-trace-link-${nugget.nugget_id}`}
                      href={safeTraceUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-[#38BDF8] hover:underline"
                    >
                      <span>Open Trace</span>
                      <ExternalLink className="h-3 w-3" aria-hidden="true" />
                    </a>
                  ) : nugget.trace_url ? (
                    <span
                      data-testid={`nugget-trace-blocked-${nugget.nugget_id}`}
                      className="inline-flex items-center gap-1 rounded border border-[#F43F5E]/35 bg-[#2A1219] px-1.5 py-0.5 text-[10px] text-[#FDA4AF]"
                    >
                      <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                      Trace URL blocked (unsafe scheme)
                    </span>
                  ) : null}
                  <span className="text-[#94949E]">
                    by {nugget.submitted_by} ·{" "}
                    {formatShortDate(nugget.created_at)}
                  </span>
                </div>

                {/* Distilled Snippet & Suggested Fix */}
                <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                  <div className="space-y-1">
                    <div className="text-[11px] font-medium text-[#94949E]">
                      Snippet Excerpt
                    </div>
                    <blockquote className="rounded border border-white/[0.06] bg-[#0A0A0B] p-2.5 text-xs leading-relaxed text-[#E4E4E7] whitespace-pre-wrap break-words">
                      {nugget.snippet_excerpt}
                    </blockquote>
                  </div>

                  <div className="space-y-1">
                    <div className="text-[11px] font-medium text-[#94949E]">
                      Suggested Fix
                    </div>
                    <div className="rounded border border-[#34D399]/25 bg-[#0A0A0B] p-2.5 text-xs leading-relaxed text-[#FAFAFA] whitespace-pre-wrap break-words">
                      {nugget.suggested_fix}
                    </div>
                  </div>
                </div>

                {/* Collapsible Clarifications Q&A Accordion */}
                {nugget.clarifications && nugget.clarifications.length > 0 && (
                  <div className="rounded border border-white/[0.07] bg-[#0C0C0E]">
                    <button
                      type="button"
                      aria-expanded={clarificationsOpen}
                      aria-controls={`nugget-clarifications-body-${nugget.nugget_id}`}
                      data-testid={`nugget-clarifications-toggle-${nugget.nugget_id}`}
                      onClick={() =>
                        setExpandedClarifications((prev) => ({
                          ...prev,
                          [nugget.nugget_id]: !prev[nugget.nugget_id],
                        }))
                      }
                      className="flex min-h-8 w-full items-center justify-between gap-2 px-3 py-1.5 text-left text-xs font-medium text-[#D4D4D8] hover:bg-white/[0.03]"
                    >
                      <span className="inline-flex items-center gap-1.5">
                        {clarificationsOpen ? (
                          <ChevronDown
                            className="h-3.5 w-3.5 text-[#94949E]"
                            aria-hidden="true"
                          />
                        ) : (
                          <ChevronRight
                            className="h-3.5 w-3.5 text-[#94949E]"
                            aria-hidden="true"
                          />
                        )}
                        <span>
                          Clarifying Q&amp;A ({nugget.clarifications.length})
                        </span>
                      </span>
                    </button>

                    {clarificationsOpen && (
                      <div
                        id={`nugget-clarifications-body-${nugget.nugget_id}`}
                        data-testid={`nugget-clarifications-body-${nugget.nugget_id}`}
                        className="space-y-2.5 border-t border-white/[0.06] px-3 py-2.5 text-xs"
                      >
                        {nugget.clarifications.map((cl, idx) => (
                          <div key={idx} className="space-y-0.5">
                            <div className="font-medium text-[#FAFAFA]">
                              Q: {cl.question}
                            </div>
                            <div className="text-[#D4D4D8]">A: {cl.answer}</div>
                            {(cl.answered_by || cl.answered_at) && (
                              <div className="font-mono text-[10px] text-[#94949E]">
                                {cl.answered_by || "operator"}
                                {cl.answered_at
                                  ? ` · ${formatShortDate(cl.answered_at)}`
                                  : ""}
                              </div>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {/* Embedded ADR-007 ChangeSet Redline */}
                {nugget.change_set_id && redlineOpen && (
                  <div className="pt-1">
                    {loadingDetailId === nugget.nugget_id ? (
                      <div className="rounded border border-white/[0.06] bg-[#0A0A0B] px-3 py-2 text-xs text-[#94949E]">
                        Loading ChangeSet {nugget.change_set_id}…
                      </div>
                    ) : (
                      <ChangeSetReviewCard
                        auth={auth}
                        me={me}
                        isSteward={isSteward}
                        changeSet={cachedChangeSet}
                        changeId={nugget.change_set_id}
                        compact
                        defaultExpanded
                        onTriageAction={
                          isSteward
                            ? async (action, comment) => {
                                await handleTriage(
                                  nugget.nugget_id,
                                  action,
                                  comment,
                                );
                              }
                            : undefined
                        }
                        onMutated={onMutated}
                      />
                    )}
                  </div>
                )}

                {/* Action Footer */}
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-white/[0.06] pt-2.5">
                  <div className="flex flex-wrap items-center gap-2">
                    {nugget.change_set_id && (
                      <button
                        type="button"
                        aria-expanded={redlineOpen}
                        data-testid={`nugget-expand-redline-${nugget.nugget_id}`}
                        onClick={() => void handleToggleRedline(nugget)}
                        className="inline-flex min-h-7 items-center gap-1.5 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-xs font-medium text-[#FAFAFA] hover:bg-[#202024]"
                      >
                        <FileDiff
                          className="h-3.5 w-3.5 text-[#38BDF8]"
                          aria-hidden="true"
                        />
                        <span>
                          {redlineOpen ? "Hide Redline" : "Inspect Redline"} (
                          {nugget.change_set_id})
                        </span>
                      </button>
                    )}

                    {nugget.status === "ingested" && !nugget.change_set_id && (
                      <button
                        type="button"
                        data-testid={`nugget-propose-${nugget.nugget_id}`}
                        disabled={isBusy}
                        onClick={() => void handlePropose(nugget.nugget_id)}
                        className="inline-flex min-h-7 items-center gap-1.5 rounded border border-[#38BDF8]/35 bg-[#0C2233] px-2.5 py-1 text-xs font-medium text-[#7DD3FC] hover:bg-[#123047] disabled:opacity-40"
                      >
                        <GitPullRequest
                          className="h-3.5 w-3.5"
                          aria-hidden="true"
                        />
                        <span>Propose Redline</span>
                      </button>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    {isSteward ? (
                      (nugget.status === "ingested" ||
                        nugget.status === "proposed") && (() => {
                        const isSelfSubmitted = isNuggetSelfSubmitted(nugget, me);
                        return (
                        <>
                          <button
                            type="button"
                            data-testid={`nugget-approve-${nugget.nugget_id}`}
                            disabled={isBusy || isSelfSubmitted}
                            title={
                              isSelfSubmitted
                                ? "Dual-control required: submitters cannot self-approve their own nugget"
                                : "Approve and ratify nugget"
                            }
                            onClick={() =>
                              void handleTriage(nugget.nugget_id, "approve").catch(
                                () => undefined,
                              )
                            }
                            className="inline-flex min-h-7 items-center gap-1 rounded bg-[#FAFAFA] px-2.5 py-1 text-xs font-medium text-[#0A0A0B] hover:bg-[#E4E4E7] disabled:cursor-not-allowed disabled:opacity-40"
                          >
                            <Check className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>Approve</span>
                          </button>
                          <button
                            type="button"
                            data-testid={`nugget-reject-${nugget.nugget_id}`}
                            disabled={isBusy}
                            onClick={() =>
                              void handleTriage(nugget.nugget_id, "reject").catch(
                                () => undefined,
                              )
                            }
                            className="inline-flex min-h-7 items-center gap-1 rounded border border-[#F43F5E]/40 bg-[#2A1219] px-2.5 py-1 text-xs font-medium text-[#FDA4AF] hover:bg-[#3A1621] disabled:opacity-40"
                          >
                            <XCircle
                              className="h-3.5 w-3.5"
                              aria-hidden="true"
                            />
                            <span>Reject</span>
                          </button>
                          <button
                            type="button"
                            data-testid={`nugget-archive-${nugget.nugget_id}`}
                            disabled={isBusy}
                            onClick={() =>
                              void handleTriage(nugget.nugget_id, "archive").catch(
                                () => undefined,
                              )
                            }
                            className="inline-flex min-h-7 items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-xs font-medium text-[#D4D4D8] hover:bg-[#202024] disabled:opacity-40"
                          >
                            <Archive
                              className="h-3.5 w-3.5"
                              aria-hidden="true"
                            />
                            <span>Archive</span>
                          </button>
                        </>
                        );
                      })()
                    ) : (
                      <span className="text-[11px] text-[#94949E]">
                        Steward review required for ratification
                      </span>
                    )}
                  </div>
                </div>
              </article>
            );
          })
        )}
      </div>

      {/* Submit Nugget Modal */}
      {submitOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setSubmitOpen(false);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="submit-nugget-title"
            className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-xl border border-white/[0.12] bg-[#111113] p-5 shadow-2xl"
          >
            <div className="flex items-center justify-between border-b border-white/[0.08] pb-3">
              <div>
                <h2
                  id="submit-nugget-title"
                  className="text-sm font-medium text-[#FAFAFA]"
                >
                  Submit BYO-Traces Knowledge Nugget
                </h2>
                <p className="mt-0.5 text-xs text-[#94949E]">
                  Attach a lightweight trace pointer and distilled fix for
                  ADR-007 redline triage.
                </p>
              </div>
              <button
                type="button"
                aria-label="Close submit nugget dialog"
                onClick={() => setSubmitOpen(false)}
                className="rounded p-1.5 text-[#94949E] hover:bg-white/[0.06] hover:text-[#FAFAFA]"
              >
                <X className="h-4 w-4" aria-hidden="true" />
              </button>
            </div>

            <form
              data-testid="nugget-submit-form"
              onSubmit={(e) => void handleSubmitNugget(e)}
              className="mt-4 space-y-4"
            >
              {submitError && (
                <div
                  role="alert"
                  className="rounded border border-[#F43F5E]/40 bg-[#2A1219] px-3 py-2 text-xs text-[#FDA4AF]"
                >
                  {submitError}
                </div>
              )}

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="nugget-input-kind"
                    className="text-xs font-medium text-[#A1A1AA]"
                  >
                    Kind
                  </label>
                  <select
                    id="nugget-input-kind"
                    data-testid="nugget-input-kind"
                    value={formKind}
                    onChange={(e) => setFormKind(e.target.value as NuggetKind)}
                    className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA]"
                  >
                    {ALL_KINDS.map((k) => (
                      <option key={k} value={k}>
                        {getNuggetKindMeta(k).label}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="nugget-input-platform"
                    className="text-xs font-medium text-[#A1A1AA]"
                  >
                    Source Platform
                  </label>
                  <select
                    id="nugget-input-platform"
                    data-testid="nugget-input-platform"
                    value={formPlatform}
                    onChange={(e) =>
                      setFormPlatform(e.target.value as TraceSourcePlatform)
                    }
                    className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA]"
                  >
                    {ALL_PLATFORMS.map((p) => (
                      <option key={p} value={p}>
                        {getSourcePlatformLabel(p)}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div className="flex flex-col gap-1">
                <label
                  htmlFor="nugget-input-title"
                  className="text-xs font-medium text-[#A1A1AA]"
                >
                  Title (optional)
                </label>
                <input
                  id="nugget-input-title"
                  data-testid="nugget-input-title"
                  type="text"
                  value={formTitle}
                  onChange={(e) => setFormTitle(e.target.value)}
                  placeholder="e.g., Clarify Apex Fund II fee tier lookup"
                  className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 text-xs text-[#FAFAFA] placeholder-[#94949E]"
                />
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="nugget-input-trace-id"
                    className="text-xs font-medium text-[#A1A1AA]"
                  >
                    Trace ID (optional)
                  </label>
                  <input
                    id="nugget-input-trace-id"
                    data-testid="nugget-input-trace-id"
                    type="text"
                    value={formTraceId}
                    onChange={(e) => setFormTraceId(e.target.value)}
                    placeholder="tr_01J..."
                    className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E]"
                  />
                </div>

                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="nugget-input-trace-url"
                    className="text-xs font-medium text-[#A1A1AA]"
                  >
                    Trace URL (optional, http/https only)
                  </label>
                  <input
                    id="nugget-input-trace-url"
                    data-testid="nugget-input-trace-url"
                    type="url"
                    value={formTraceUrl}
                    onChange={(e) => setFormTraceUrl(e.target.value)}
                    aria-invalid={Boolean(traceUrlValidationError)}
                    aria-describedby={
                      traceUrlValidationError
                        ? "nugget-input-trace-url-err"
                        : undefined
                    }
                    placeholder="https://smith.langchain.com/r/..."
                    className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E]"
                  />
                  {traceUrlValidationError && (
                    <span
                      id="nugget-input-trace-url-err"
                      role="alert"
                      className="text-[11px] text-[#FDA4AF]"
                    >
                      {traceUrlValidationError}
                    </span>
                  )}
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="nugget-input-skill-id"
                    className="text-xs font-medium text-[#A1A1AA]"
                  >
                    Target Skill
                  </label>
                  <select
                    id="nugget-input-skill-id"
                    data-testid="nugget-input-skill-id"
                    value={formSkillId}
                    onChange={(e) => setFormSkillId(e.target.value)}
                    className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA]"
                  >
                    <option value="">
                      {skills.length === 0
                        ? "No authorized skills"
                        : "None / unspecified"}
                    </option>
                    {skills.map((sk) => (
                      <option key={sk.skill_id} value={sk.skill_id}>
                        {sk.display_name} ({sk.skill_id})
                      </option>
                    ))}
                  </select>
                </div>

                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="nugget-input-knowledge-item"
                    className="text-xs font-medium text-[#A1A1AA]"
                  >
                    Knowledge Item ID (optional)
                  </label>
                  <input
                    id="nugget-input-knowledge-item"
                    type="text"
                    value={formKnowledgeItemId}
                    onChange={(e) => setFormKnowledgeItemId(e.target.value)}
                    placeholder="kf:skill-..."
                    className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E]"
                  />
                </div>

                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="nugget-input-section-id"
                    className="text-xs font-medium text-[#A1A1AA]"
                  >
                    Section ID (optional)
                  </label>
                  <input
                    id="nugget-input-section-id"
                    type="text"
                    value={formSectionId}
                    onChange={(e) => setFormSectionId(e.target.value)}
                    placeholder="procedure"
                    className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E]"
                  />
                </div>
              </div>

              <div className="flex flex-col gap-1">
                <label
                  htmlFor="nugget-input-wall-side"
                  className="text-xs font-medium text-[#A1A1AA]"
                >
                  Wall Side Classification
                </label>
                <select
                  id="nugget-input-wall-side"
                  data-testid="nugget-input-wall-side"
                  value={formWallSide}
                  onChange={(e) => setFormWallSide(e.target.value as WallSide)}
                  className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA]"
                >
                  <option value="public_side">public_side</option>
                  <option
                    value="private_side"
                    disabled={!isWallAllowedForCaller(me, "private_side")}
                  >
                    private_side{" "}
                    {isWallAllowedForCaller(me, "private_side")
                      ? ""
                      : "(above clearance)"}
                  </option>
                  {isWallAllowedForCaller(me, "above_the_wall") && (
                    <option value="above_the_wall">above_the_wall</option>
                  )}
                </select>
              </div>

              <div className="flex flex-col gap-1">
                <label
                  htmlFor="nugget-input-snippet"
                  className="text-xs font-medium text-[#A1A1AA]"
                >
                  Snippet Excerpt *
                </label>
                <textarea
                  id="nugget-input-snippet"
                  data-testid="nugget-input-snippet"
                  required
                  rows={3}
                  value={formSnippet}
                  onChange={(e) => setFormSnippet(e.target.value)}
                  placeholder="Distilled trace observation, drift, or failure snippet…"
                  className="rounded border border-white/[0.12] bg-[#0A0A0B] p-2.5 text-xs text-[#FAFAFA] placeholder-[#94949E]"
                />
              </div>

              <div className="flex flex-col gap-1">
                <label
                  htmlFor="nugget-input-suggested-fix"
                  className="text-xs font-medium text-[#A1A1AA]"
                >
                  Suggested Fix *
                </label>
                <textarea
                  id="nugget-input-suggested-fix"
                  data-testid="nugget-input-suggested-fix"
                  required
                  rows={3}
                  value={formSuggestedFix}
                  onChange={(e) => setFormSuggestedFix(e.target.value)}
                  placeholder="Concrete Markdown redline or guidance update…"
                  className="rounded border border-white/[0.12] bg-[#0A0A0B] p-2.5 text-xs text-[#FAFAFA] placeholder-[#94949E]"
                />
              </div>

              {/* Optional Q&A Clarifications */}
              <div className="space-y-2 rounded border border-white/[0.08] bg-[#0C0C0E] p-3">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-[#A1A1AA]">
                    Clarifying Q&amp;A (optional)
                  </span>
                  <button
                    type="button"
                    onClick={() =>
                      setFormClarifications((prev) => [
                        ...prev,
                        { question: "", answer: "" },
                      ])
                    }
                    className="inline-flex items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2 py-1 text-[11px] text-[#FAFAFA] hover:bg-[#202024]"
                  >
                    <Plus className="h-3 w-3" aria-hidden="true" />
                    Add Q&amp;A
                  </button>
                </div>

                {formClarifications.map((cl, idx) => (
                  <div
                    key={idx}
                    className="grid grid-cols-1 gap-2 rounded border border-white/[0.06] bg-[#111113] p-2 sm:grid-cols-[1fr_1fr_auto]"
                  >
                    <input
                      type="text"
                      aria-label={`Clarification question ${idx + 1}`}
                      value={cl.question}
                      onChange={(e) =>
                        setFormClarifications((prev) =>
                          prev.map((row, i) =>
                            i === idx ? { ...row, question: e.target.value } : row,
                          ),
                        )
                      }
                      placeholder="Question asked"
                      className="h-7 rounded border border-white/[0.1] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA] placeholder-[#94949E]"
                    />
                    <input
                      type="text"
                      aria-label={`Clarification answer ${idx + 1}`}
                      value={cl.answer}
                      onChange={(e) =>
                        setFormClarifications((prev) =>
                          prev.map((row, i) =>
                            i === idx ? { ...row, answer: e.target.value } : row,
                          ),
                        )
                      }
                      placeholder="User answer"
                      className="h-7 rounded border border-white/[0.1] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA] placeholder-[#94949E]"
                    />
                    <button
                      type="button"
                      aria-label={`Remove clarification ${idx + 1}`}
                      onClick={() =>
                        setFormClarifications((prev) =>
                          prev.filter((_, i) => i !== idx),
                        )
                      }
                      className="inline-flex h-7 w-7 items-center justify-center rounded border border-white/[0.08] text-[#94949E] hover:text-[#FDA4AF]"
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  </div>
                ))}
              </div>

              <div className="flex items-center gap-2">
                <input
                  id="nugget-input-auto-propose"
                  data-testid="nugget-input-auto-propose"
                  type="checkbox"
                  checked={formAutoPropose}
                  onChange={(e) => setFormAutoPropose(e.target.checked)}
                  className="h-4 w-4 rounded border-white/[0.2] bg-[#0A0A0B]"
                />
                <label
                  htmlFor="nugget-input-auto-propose"
                  className="text-xs text-[#D4D4D8]"
                >
                  Auto-create ADR-007 ChangeSet redline
                </label>
              </div>

              <div className="flex items-center justify-end gap-2 border-t border-white/[0.08] pt-3">
                <button
                  type="button"
                  onClick={() => setSubmitOpen(false)}
                  className="h-8 rounded border border-white/[0.12] bg-[#18181B] px-3 text-xs font-medium text-[#D4D4D8] hover:bg-[#202024]"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={submitting || Boolean(traceUrlValidationError)}
                  className="h-8 rounded bg-[#FAFAFA] px-4 text-xs font-medium text-[#0A0A0B] hover:bg-[#E4E4E7] disabled:opacity-40"
                >
                  {submitting ? "Submitting…" : "Submit Nugget"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
