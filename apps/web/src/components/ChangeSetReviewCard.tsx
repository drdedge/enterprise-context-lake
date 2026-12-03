import { useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  GitCommitVertical,
  RotateCcw,
  XCircle,
} from "lucide-react";
import { ApiError, versionsApi } from "../api/client";
import type {
  AuthContextState,
  ChangeItemDTO,
  ChangeSetDTO,
  ChangeSetSummaryDTO,
  PrincipalMeDTO,
} from "../types/api";
import {
  classifyChangeSetTargetKind,
  getChangeSetWallSide,
  getTargetKindLabel,
} from "../utils/curatorHelpers";
import {
  formatShortDate,
  formatWallSideLabel,
  isStewardPrincipal,
  wallDotClass,
} from "../utils/platform";
import { Redline } from "./HistoryPanel";

export interface ChangeSetReviewCardProps {
  auth: AuthContextState;
  me?: PrincipalMeDTO | null;
  isSteward?: boolean;
  changeSet?: ChangeSetDTO | ChangeSetSummaryDTO | null;
  changeId?: string | null;
  onTriageAction?: (action: "approve" | "reject", comment: string) => Promise<void>;
  onUpdated?: (updated: ChangeSetDTO) => void;
  onMutated?: () => void;
  compact?: boolean;
  defaultExpanded?: boolean;
  testIdPrefix?: string;
}

function statusPillClass(status: ChangeSetDTO["status"]): string {
  switch (status) {
    case "proposed":
      return "border-[#F59E0B]/35 bg-[#2A1E08] text-[#FCD34D]";
    case "merged":
      return "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]";
    case "rejected":
      return "border-[#F43F5E]/40 bg-[#2A1219] text-[#FDA4AF]";
    case "conflict":
    case "failed":
      return "border-[#F43F5E]/40 bg-[#2A1219] text-[#FDA4AF]";
  }
}

function formatFieldValue(val: unknown): string {
  if (val === null || val === undefined) return "null";
  if (typeof val === "string") return val;
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function itemKnowledgeKindBadge(item: ChangeItemDTO): string | null {
  if (item.record_type !== "knowledge_item") return null;
  const k =
    (item.after?.knowledge_kind as string | undefined) ??
    (item.before?.knowledge_kind as string | undefined);
  if (k === "skill_procedure") return "SKILL.md";
  if (k === "data_access_guidance") return "data_access_guidance";
  if (k === "domain_knowledge") return "domain_knowledge";
  return null;
}

export function ChangeSetReviewCard({
  auth,
  me,
  isSteward: isStewardProp,
  changeSet,
  changeId,
  onTriageAction,
  onUpdated,
  onMutated,
  compact = false,
  defaultExpanded,
  testIdPrefix = "changeset-card",
}: ChangeSetReviewCardProps) {
  const resolvedId = changeSet?.change_id ?? changeId ?? null;
  const hasFullItems = Boolean(changeSet && Array.isArray(changeSet.items));
  const initialExpanded = defaultExpanded ?? hasFullItems;

  const [expanded, setExpanded] = useState<boolean>(initialExpanded);
  const [loadedDetail, setLoadedDetail] = useState<ChangeSetDTO | null>(
    hasFullItems ? (changeSet as ChangeSetDTO) : null,
  );
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{
    kind: "ok" | "err";
    text: string;
  } | null>(null);

  const callerIsSteward = useMemo(
    () => (typeof isStewardProp === "boolean" ? isStewardProp : isStewardPrincipal(me)),
    [isStewardProp, me],
  );

  const actionSeqRef = useRef(0);

  // Clear cached full detail, review drafts, and invalidate in-flight actions
  // on persona/channel switch or unmount to prevent cross-persona leakage.
  // Declared before the changeSet-sync effect so pre-hydrated cards are not
  // cleared on initial mount (avoiding a redundant GET /api/v1/change-sets/{id}).
  useEffect(() => {
    actionSeqRef.current += 1;
    setLoadedDetail(null);
    setLoadError(null);
    setLoadingDetail(false);
    setFeedback(null);
    setComment("");
    setBusy(false);
    return () => {
      actionSeqRef.current += 1;
    };
  }, [auth.userId, auth.actorMode, auth.channelMode, auth.groupsOverage]);

  useEffect(() => {
    if (changeSet && Array.isArray(changeSet.items)) {
      setLoadedDetail(changeSet as ChangeSetDTO);
      setLoadError(null);
    } else if (resolvedId) {
      setLoadedDetail((prev) =>
        prev && prev.change_id !== resolvedId ? null : prev,
      );
      setLoadError(null);
    }
  }, [changeSet, resolvedId]);

  // Lazy-load full ChangeSetDTO when expanded and items were omitted
  useEffect(() => {
    if (!expanded || !resolvedId) return;
    if (loadedDetail && loadedDetail.change_id === resolvedId) return;

    let cancelled = false;
    setLoadingDetail(true);
    setLoadError(null);

    versionsApi
      .getChangeSet(auth, resolvedId)
      .then((full) => {
        if (!cancelled) {
          setLoadedDetail(full);
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          setLoadError("Change set not found or not authorized.");
        } else {
          setLoadError(
            err instanceof Error ? err.message : "Failed to load change set.",
          );
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingDetail(false);
      });

    return () => {
      cancelled = true;
    };
  }, [expanded, resolvedId, loadedDetail, auth]);

  const activeData: ChangeSetDTO | ChangeSetSummaryDTO | null =
    loadedDetail ?? changeSet ?? null;

  if (!resolvedId && !activeData) {
    return null;
  }

  const displayId = activeData?.change_id ?? resolvedId ?? "unknown";
  const items: ChangeItemDTO[] =
    loadedDetail?.items ?? (Array.isArray(changeSet?.items) ? changeSet.items : []);
  const itemCount =
    items.length > 0 ? items.length : (activeData?.item_count ?? 0);
  const targetKind = activeData
    ? classifyChangeSetTargetKind({
        items,
        title: activeData.title,
        kind: activeData.kind,
      })
    : "other";
  const wallSide = getChangeSetWallSide({ items });

  const canApprove = Boolean(activeData?.can_approve);
  const isAuthor = activeData?.author_id === auth.userId;
  const canReject =
    Boolean(activeData) &&
    (isAuthor || canApprove || callerIsSteward);
  const canRevert =
    activeData?.status === "merged" &&
    !activeData.reverted_by_change_id &&
    activeData.kind !== "import" &&
    callerIsSteward;

  const approveDisabledTitle = !activeData
    ? "Change set details unavailable"
    : !canApprove
      ? isAuthor && !activeData.allow_self_approval
        ? "Authors cannot approve their own change set"
        : `Needs ${(activeData.approvers || []).join(" + ") || "steward approval"}`
      : "Approve and merge change set";

  const handleAction = async (action: "approve" | "reject" | "revert") => {
    if (!displayId) return;
    const seq = ++actionSeqRef.current;
    setBusy(true);
    setFeedback(null);
    try {
      if ((action === "approve" || action === "reject") && onTriageAction) {
        await onTriageAction(action, comment.trim());
        if (seq !== actionSeqRef.current) return;
        setComment("");
        setFeedback({
          kind: "ok",
          text: action === "approve" ? "Approved and ratified." : "Rejected.",
        });
        onMutated?.();
        return;
      }

      let updated: ChangeSetDTO;
      if (action === "approve") {
        updated = await versionsApi.approve(auth, displayId, comment.trim());
      } else if (action === "reject") {
        updated = await versionsApi.reject(auth, displayId, comment.trim());
      } else {
        updated = await versionsApi.revert(
          auth,
          displayId,
          comment.trim() || "Reverted from review card",
        );
      }
      if (seq !== actionSeqRef.current) return;
      setLoadedDetail(updated);
      setComment("");
      setFeedback({
        kind: "ok",
        text:
          action === "approve"
            ? "Change set approved and merged."
            : action === "reject"
              ? isAuthor
                ? "Change set withdrawn."
                : "Change set rejected."
              : "Change set reverted.",
      });
      onUpdated?.(updated);
      onMutated?.();
    } catch (err: unknown) {
      if (seq !== actionSeqRef.current) return;
      setFeedback({
        kind: "err",
        text:
          err instanceof ApiError
            ? err.message
            : err instanceof Error
              ? err.message
              : "Action failed.",
      });
    } finally {
      if (seq === actionSeqRef.current) {
        setBusy(false);
      }
    }
  };

  const commentInputId = `${testIdPrefix}-comment-${displayId}`;

  return (
    <div
      data-testid={`${testIdPrefix}-${displayId}`}
      className={`rounded-lg border border-white/[0.08] bg-[#111113] ${
        compact ? "p-3" : "p-4"
      }`}
    >
      {/* Header Row */}
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              aria-expanded={expanded}
              data-testid={`${testIdPrefix}-toggle-${displayId}`}
              onClick={() => setExpanded((v) => !v)}
              className="inline-flex min-h-7 min-w-7 items-center gap-1 rounded px-1 py-0.5 text-left text-xs font-medium text-[#FAFAFA] hover:bg-white/[0.05]"
            >
              {expanded ? (
                <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[#94949E]" aria-hidden="true" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[#94949E]" aria-hidden="true" />
              )}
              <GitCommitVertical className="h-3.5 w-3.5 shrink-0 text-[#A1A1AA]" aria-hidden="true" />
              <span className="break-words">
                {activeData?.title || displayId}
              </span>
            </button>

            {activeData && (
              <span
                className={`rounded border px-1.5 py-0.5 font-mono text-[10px] font-medium ${statusPillClass(
                  activeData.status,
                )}`}
              >
                {activeData.status}
              </span>
            )}

            <span className="rounded border border-white/[0.1] bg-[#18181B] px-1.5 py-0.5 font-mono text-[10px] text-[#D4D4D8]">
              {getTargetKindLabel(targetKind)}
            </span>

            {wallSide && (
              <span className="inline-flex items-center gap-1.5 rounded border border-white/[0.08] bg-[#18181B] px-1.5 py-0.5 text-[10px] text-[#D4D4D8]">
                <span
                  className={`h-1.5 w-1.5 rounded-full ${wallDotClass(wallSide)}`}
                  aria-hidden="true"
                />
                {formatWallSideLabel(wallSide)}
              </span>
            )}
          </div>

          {activeData && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 pl-1 font-mono text-[11px] text-[#94949E]">
              <span>{displayId}</span>
              <span>by {activeData.author_name || activeData.author_id}</span>
              <span>source: {activeData.source}</span>
              <span className="tabular-nums">
                {itemCount} {itemCount === 1 ? "item" : "items"}
              </span>
              <span>{formatShortDate(activeData.created_at)}</span>
            </div>
          )}

          {activeData?.reason && (
            <p className="pl-1 text-xs leading-relaxed text-[#A1A1AA] break-words">
              {activeData.reason}
            </p>
          )}
        </div>
      </div>

      {/* Expanded Redline & Items */}
      {expanded && (
        <div className="mt-3 space-y-3 border-t border-white/[0.06] pt-3">
          {loadingDetail && (
            <div className="text-xs text-[#94949E]">Loading redline diff…</div>
          )}

          {loadError && (
            <div
              role="alert"
              className="rounded border border-[#F43F5E]/35 bg-[#2A1219] px-3 py-2 text-xs text-[#FDA4AF]"
            >
              {loadError}
            </div>
          )}

          {!loadingDetail && !loadError && items.length > 0 && (
            <div className="space-y-2.5">
              {items.map((item) => {
                const kkBadge = itemKnowledgeKindBadge(item);
                return (
                  <div
                    key={`${displayId}-item-${item.seq}`}
                    className="rounded border border-white/[0.07] bg-[#0A0A0B] p-3 space-y-2"
                  >
                    <div className="flex flex-wrap items-center gap-2 font-mono text-[11px]">
                      <span className="rounded bg-[#18181B] px-1.5 py-0.5 text-[#E4E4E7]">
                        {item.record_type}
                      </span>
                      <span className="text-[#94949E]">{item.op}</span>
                      <span className="truncate text-[#FAFAFA]">
                        {item.label || item.record_id || `#${item.seq}`}
                      </span>
                      {kkBadge && (
                        <span className="rounded border border-[#38BDF8]/30 bg-[#0C2233] px-1.5 py-0.5 text-[10px] text-[#7DD3FC]">
                          {kkBadge}
                        </span>
                      )}
                      {item.rule_id && (
                        <span className="text-[10px] text-[#94949E]">
                          rule: {item.rule_id}
                        </span>
                      )}
                    </div>

                    <div className="text-xs">
                      {item.redline && item.redline.length > 0 ? (
                        <Redline segments={item.redline} />
                      ) : item.changes && item.changes.length > 0 ? (
                        <div className="space-y-1 font-mono text-[11px]">
                          {item.changes.map((fc, idx) => (
                            <div
                              key={`${fc.field}-${idx}`}
                              className="flex flex-wrap items-baseline gap-1.5 break-words"
                            >
                              <span className="text-[#94949E]">{fc.field}:</span>
                              {fc.kind !== "added" && (
                                <del className="rounded bg-[#2A1219] px-1 text-[#FB7185]">
                                  {formatFieldValue(fc.old)}
                                </del>
                              )}
                              {fc.kind === "changed" && (
                                <span className="text-[#94949E]" aria-hidden="true">
                                  →
                                </span>
                              )}
                              {fc.kind !== "removed" && (
                                <ins className="rounded bg-[#0A221A] px-1 text-[#34D399] no-underline">
                                  {formatFieldValue(fc.new)}
                                </ins>
                              )}
                            </div>
                          ))}
                        </div>
                      ) : (
                        <span className="text-[#94949E]">No field diff preview</span>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {!loadingDetail && !loadError && items.length === 0 && (
            <div className="text-xs text-[#94949E]">
              No item diff entries available.
            </div>
          )}

          {/* Approval History */}
          {activeData && activeData.approvals && activeData.approvals.length > 0 && (
            <div className="space-y-1 border-t border-white/[0.06] pt-2">
              <div className="text-[11px] font-medium text-[#A1A1AA]">
                Decisions
              </div>
              {activeData.approvals.map((ap, i) => (
                <div
                  key={`${ap.approver_id}-${i}`}
                  className="flex flex-wrap items-center gap-2 text-[11px] text-[#A1A1AA]"
                >
                  <span
                    className={
                      ap.decision === "approve"
                        ? "font-medium text-[#6EE7B7]"
                        : "font-medium text-[#FDA4AF]"
                    }
                  >
                    {ap.decision}
                  </span>
                  <span>{ap.approver_name || ap.approver_id}</span>
                  {ap.comment && (
                    <span className="text-[#D4D4D8]">“{ap.comment}”</span>
                  )}
                  <span className="font-mono text-[#94949E]">
                    {formatShortDate(ap.at)}
                  </span>
                </div>
              ))}
            </div>
          )}

          {/* Feedback Banner */}
          {feedback && (
            <div
              role={feedback.kind === "err" ? "alert" : "status"}
              className={`rounded border px-3 py-1.5 text-xs ${
                feedback.kind === "ok"
                  ? "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]"
                  : "border-[#F43F5E]/40 bg-[#2A1219] text-[#FDA4AF]"
              }`}
            >
              {feedback.text}
            </div>
          )}

          {/* Review Controls for Proposed ChangeSets */}
          {activeData?.status === "proposed" && (
            <div className="flex flex-wrap items-center gap-2 border-t border-white/[0.06] pt-3">
              <label htmlFor={commentInputId} className="sr-only">
                Review comment
              </label>
              <input
                id={commentInputId}
                type="text"
                value={comment}
                onChange={(e) => setComment(e.target.value)}
                disabled={busy}
                placeholder="Optional review comment…"
                aria-label="Review comment"
                className="min-w-[180px] flex-1 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 py-1.5 text-xs text-[#FAFAFA] placeholder-[#94949E] disabled:opacity-50"
              />
              <button
                type="button"
                data-testid={`${testIdPrefix}-approve-${displayId}`}
                disabled={busy || !canApprove}
                title={approveDisabledTitle}
                onClick={() => void handleAction("approve")}
                className="inline-flex min-h-7 items-center gap-1 rounded bg-[#FAFAFA] px-3 py-1 text-xs font-medium text-[#0A0A0B] transition-colors hover:bg-[#E4E4E7] disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Check className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Approve</span>
              </button>
              <button
                type="button"
                data-testid={`${testIdPrefix}-reject-${displayId}`}
                disabled={busy || !canReject}
                title={
                  canReject
                    ? isAuthor
                      ? "Withdraw proposal"
                      : "Reject change set"
                    : "Steward or author permission required"
                }
                onClick={() => void handleAction("reject")}
                className="inline-flex min-h-7 items-center gap-1 rounded border border-[#F43F5E]/40 bg-[#2A1219] px-3 py-1 text-xs font-medium text-[#FDA4AF] transition-colors hover:bg-[#3A1621] disabled:cursor-not-allowed disabled:opacity-40"
              >
                <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{isAuthor ? "Withdraw" : "Reject"}</span>
              </button>
            </div>
          )}

          {/* Revert Control for Merged ChangeSets */}
          {canRevert && (
            <div className="flex flex-wrap items-center justify-end gap-2 border-t border-white/[0.06] pt-3">
              <button
                type="button"
                data-testid={`${testIdPrefix}-revert-${displayId}`}
                disabled={busy}
                onClick={() => void handleAction("revert")}
                className="inline-flex min-h-7 items-center gap-1 rounded border border-white/[0.14] bg-[#18181B] px-3 py-1 text-xs font-medium text-[#FAFAFA] transition-colors hover:bg-[#202024] disabled:opacity-40"
              >
                <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Revert</span>
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
