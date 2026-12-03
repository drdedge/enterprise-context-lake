import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  Clock,
  Play,
  RefreshCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { ApiError, curatorApi, skillsApi, versionsApi } from "../api/client";
import type {
  AdapterConfigDTO,
  AuthContextState,
  ChangeSetDTO,
  ChangeSetSummaryDTO,
  CuratorConfigResponseDTO,
  CuratorPassSummaryDTO,
  CuratorPatchDTO,
  CuratorRunResponseDTO,
  NuggetCountsByStatusDTO,
  PrincipalMeDTO,
  SkillSummaryDTO,
  ViewKey,
  WallSide,
} from "../types/api";
import {
  filterChangeSetsByTargetKind,
  getAllowedCuratorWalls,
  isWallAllowedForCaller,
  type ChangeSetTargetFilter,
} from "../utils/curatorHelpers";
import {
  formatShortDate,
  isStewardPrincipal,
  wallDotClass,
} from "../utils/platform";
import { ChangeSetReviewCard } from "./ChangeSetReviewCard";
import { CuratorConfigPanel } from "./CuratorConfigPanel";
import { NuggetTriagePanel } from "./NuggetTriagePanel";

export interface CuratorViewProps {
  auth: AuthContextState;
  me: PrincipalMeDTO | null;
  adapters?: AdapterConfigDTO | null;
  dataEpoch: number;
  onSelectEntity: (idOrKey: string) => void;
  onNavigateView?: (view: ViewKey) => void;
  onMutated: () => void;
}

type CuratorTab = "nuggets" | "runs" | "config";
type CsStatusFilter = "proposed" | "merged" | "rejected" | "all";

const CS_STATUS_FILTERS: Array<{ value: CsStatusFilter; label: string }> = [
  { value: "proposed", label: "Proposed" },
  { value: "merged", label: "Merged" },
  { value: "rejected", label: "Rejected" },
  { value: "all", label: "All" },
];

const CS_KIND_FILTERS: Array<{ value: ChangeSetTargetFilter; label: string }> = [
  { value: "all", label: "All Targets" },
  { value: "skill_procedure", label: "SKILL.md" },
  { value: "data_access_guidance", label: "Data Access" },
  { value: "domain_knowledge", label: "Domain Knowledge" },
  { value: "claim", label: "Claims" },
  { value: "other", label: "Other" },
];

const EMPTY_COUNTS: NuggetCountsByStatusDTO = {
  ingested: 0,
  proposed: 0,
  ratified: 0,
  rejected: 0,
  archived: 0,
};

export function CuratorView({
  auth,
  me,
  dataEpoch,
  onSelectEntity,
  onMutated,
}: CuratorViewProps) {
  const [activeTab, setActiveTab] = useState<CuratorTab>("nuggets");
  const [configResponse, setConfigResponse] =
    useState<CuratorConfigResponseDTO | null>(null);
  const [skills, setSkills] = useState<SkillSummaryDTO[]>([]);
  const [changeSets, setChangeSets] = useState<
    Array<ChangeSetDTO | ChangeSetSummaryDTO>
  >([]);
  const [patches, setPatches] = useState<CuratorPatchDTO[]>([]);
  const [nuggetCounts, setNuggetCounts] =
    useState<NuggetCountsByStatusDTO>(EMPTY_COUNTS);

  const [loadingConfig, setLoadingConfig] = useState(false);
  const [loadingRuns, setLoadingRuns] = useState(false);
  const [runningPass, setRunningPass] = useState(false);
  const [runWall, setRunWall] = useState<WallSide>("public_side");
  const [runResult, setRunResult] = useState<CuratorRunResponseDTO | null>(null);
  const [banner, setBanner] = useState<{
    kind: "ok" | "warn" | "err";
    text: string;
  } | null>(null);

  // ChangeSet Queue Filters
  const [csStatusFilter, setCsStatusFilter] =
    useState<CsStatusFilter>("proposed");
  const [csKindFilter, setCsKindFilter] =
    useState<ChangeSetTargetFilter>("all");
  const [legacyPatchesOpen, setLegacyPatchesOpen] = useState(false);

  const isSteward = useMemo(() => isStewardPrincipal(me), [me]);
  const allowedWalls = useMemo(() => getAllowedCuratorWalls(me), [me]);

  const configSeqRef = useRef(0);
  const csSeqRef = useRef(0);
  const runSeqRef = useRef(0);

  const authKey = `${auth.userId}|${auth.actorMode}|${auth.channelMode}|${
    auth.groupsOverage ? "1" : "0"
  }`;
  const currentAuthKeyRef = useRef(authKey);
  currentAuthKeyRef.current = authKey;

  // Reset all persona-scoped state whenever caller identity changes or component unmounts
  useEffect(() => {
    configSeqRef.current += 1;
    csSeqRef.current += 1;
    runSeqRef.current += 1;
    setConfigResponse(null);
    setSkills([]);
    setNuggetCounts(EMPTY_COUNTS);
    setChangeSets([]);
    setPatches([]);
    setRunResult(null);
    setRunningPass(false);
    setLoadingConfig(false);
    setLoadingRuns(false);
    setLegacyPatchesOpen(false);
    setBanner(null);
    return () => {
      configSeqRef.current += 1;
      csSeqRef.current += 1;
      runSeqRef.current += 1;
    };
  }, [
    auth.userId,
    auth.actorMode,
    auth.channelMode,
    auth.groupsOverage,
  ]);

  // Clamp manual pass wall selection whenever caller clearance changes
  useEffect(() => {
    setRunWall((prev) => (allowedWalls.includes(prev) ? prev : "public_side"));
  }, [allowedWalls]);

  const loadConfigAndSkills = useCallback(async () => {
    const seq = ++configSeqRef.current;
    setLoadingConfig(true);
    try {
      const [cfgRes, skillsRes] = await Promise.all([
        curatorApi.getConfig(auth),
        skillsApi.listSkills(auth).catch(() => ({ skills: [], total: 0 })),
      ]);
      if (seq !== configSeqRef.current) return;
      setConfigResponse(cfgRes);
      setSkills(skillsRes.skills || []);
    } catch (err: unknown) {
      if (seq !== configSeqRef.current) return;
      setConfigResponse(null);
      setSkills([]);
      if (err instanceof ApiError && err.status === 401) {
        setBanner({
          kind: "err",
          text: "Session revoked (401) — switch persona to continue.",
        });
      } else if (err instanceof ApiError) {
        setBanner({ kind: "err", text: err.message });
      }
    } finally {
      if (seq === configSeqRef.current) {
        setLoadingConfig(false);
      }
    }
  }, [auth]);

  const loadChangeSetsAndPatches = useCallback(async () => {
    const seq = ++csSeqRef.current;
    setLoadingRuns(true);
    try {
      const [csRes, patchRes] = await Promise.all([
        versionsApi.listChangeSets(auth, {
          status: csStatusFilter === "all" ? undefined : csStatusFilter,
          include_direct: false,
          limit: 100,
        }),
        curatorApi.listPatches(auth).catch(() => ({ patches: [] })),
      ]);
      if (seq !== csSeqRef.current) return;

      const rawList = csRes.change_sets || [];
      // Eagerly hydrate top 20 proposed change sets so target-kind classification
      // and redlines are immediately accurate without blocking render.
      const toHydrate = rawList
        .filter((c) => c.status === "proposed" && !Array.isArray(c.items))
        .slice(0, 20);

      if (toHydrate.length > 0) {
        const hydratedPairs = await Promise.all(
          toHydrate.map(async (c) => {
            try {
              const full = await versionsApi.getChangeSet(auth, c.change_id);
              return [c.change_id, full] as const;
            } catch {
              return [c.change_id, null] as const;
            }
          }),
        );
        if (seq !== csSeqRef.current) return;
        const hydratedMap = new Map<string, ChangeSetDTO>();
        for (const [id, full] of hydratedPairs) {
          if (full) hydratedMap.set(id, full);
        }
        setChangeSets(
          rawList.map((c) => hydratedMap.get(c.change_id) ?? c),
        );
      } else {
        setChangeSets(rawList);
      }

      const loadedPatches = patchRes.patches || [];
      setPatches(loadedPatches);
      if (loadedPatches.length > 0) {
        setLegacyPatchesOpen(true);
      }
    } catch (err: unknown) {
      if (seq !== csSeqRef.current) return;
      setChangeSets([]);
      setPatches([]);
      if (err instanceof ApiError && err.status === 401) {
        setBanner({
          kind: "err",
          text: "Session revoked (401) — switch persona to continue.",
        });
      } else if (err instanceof ApiError && err.status === 404) {
        // Already cleared above
      } else if (err instanceof ApiError) {
        setBanner({ kind: "err", text: err.message });
      }
    } finally {
      if (seq === csSeqRef.current) {
        setLoadingRuns(false);
      }
    }
  }, [auth, csStatusFilter]);

  const refreshAll = useCallback(async () => {
    await Promise.all([loadConfigAndSkills(), loadChangeSetsAndPatches()]);
  }, [loadConfigAndSkills, loadChangeSetsAndPatches]);

  const handleNuggetCountsChange = useCallback(
    (nextCounts: NuggetCountsByStatusDTO) => {
      if (currentAuthKeyRef.current !== authKey) return;
      setNuggetCounts(nextCounts);
    },
    [authKey],
  );

  const handleGuardedMutated = useCallback(() => {
    if (currentAuthKeyRef.current !== authKey) return;
    onMutated();
  }, [authKey, onMutated]);

  const handleChangeSetUpdated = useCallback(() => {
    if (currentAuthKeyRef.current !== authKey) return;
    void loadChangeSetsAndPatches();
  }, [authKey, loadChangeSetsAndPatches]);

  const handleConfigSaved = useCallback(
    (updated: CuratorConfigResponseDTO) => {
      if (currentAuthKeyRef.current !== authKey) return;
      configSeqRef.current += 1;
      setConfigResponse(updated);
      setBanner({
        kind: "ok",
        text: "Saved Curator profile, schedule, and OTel sink settings.",
      });
      onMutated();
    },
    [authKey, onMutated],
  );

  const handleConfigError = useCallback(
    (msg: string) => {
      if (currentAuthKeyRef.current !== authKey) return;
      setBanner({ kind: "err", text: msg });
    },
    [authKey],
  );

  useEffect(() => {
    void refreshAll();
  }, [refreshAll, dataEpoch]);

  const handleRunManualPass = async () => {
    if (!isSteward || runningPass) return;
    if (!isWallAllowedForCaller(me, runWall)) {
      setBanner({
        kind: "err",
        text: `Wall side ${runWall} exceeds your current clearance.`,
      });
      return;
    }

    const seq = ++runSeqRef.current;
    setRunningPass(true);
    setBanner(null);
    try {
      const res = await curatorApi.runCurator(auth, { wall_side: runWall });
      if (seq !== runSeqRef.current) return;
      setRunResult(res);
      const pass = res.passes?.[0];
      const summaryText = pass
        ? `Completed isolated ${pass.wall_side} pass: ${pass.nuggets_processed} nugget(s) processed, ${pass.change_sets_created} ChangeSet(s), ${pass.stale_count} stale item(s), ${pass.patches_created} draft patch(es).`
        : `Completed isolated ${runWall} pass: ${res.processed_nugget_ids.length} nugget(s) processed, ${res.created_change_sets.length} ChangeSet(s), ${res.created_patches.length} patch(es).`;
      setBanner({ kind: "ok", text: summaryText });
      await refreshAll();
      if (seq !== runSeqRef.current) return;
      onMutated();
    } catch (err: unknown) {
      if (seq !== runSeqRef.current) return;
      setBanner({
        kind: "err",
        text:
          err instanceof ApiError
            ? err.message
            : err instanceof Error
              ? err.message
              : "Failed to run manual curator pass.",
      });
    } finally {
      if (seq === runSeqRef.current) {
        setRunningPass(false);
      }
    }
  };

  // Merge recent scheduler passes with most recent manual run passes
  const mergedPasses = useMemo<CuratorPassSummaryDTO[]>(() => {
    const schedulerPasses = configResponse?.scheduler?.last_passes || [];
    const manualPasses = runResult?.passes || [];
    const seen = new Set<string>();
    const combined: CuratorPassSummaryDTO[] = [];
    for (const p of [...manualPasses, ...schedulerPasses]) {
      const key = `${p.started_at}|${p.wall_side}`;
      if (!seen.has(key)) {
        seen.add(key);
        combined.push(p);
      }
    }
    return combined;
  }, [configResponse?.scheduler?.last_passes, runResult?.passes]);

  const filteredChangeSets = useMemo(
    () => filterChangeSetsByTargetKind(changeSets, csKindFilter),
    [changeSets, csKindFilter],
  );

  const pendingNuggetCount =
    (nuggetCounts.ingested ?? 0) + (nuggetCounts.proposed ?? 0);
  const pendingChangeSetCount = useMemo(
    () => changeSets.filter((c) => c.status === "proposed").length,
    [changeSets],
  );

  const scheduler = configResponse?.scheduler ?? null;
  const config = configResponse?.config ?? null;
  const otelSink = configResponse?.otel_sink ?? null;

  const schedulerBadge = useMemo(() => {
    if (scheduler?.in_progress) {
      return {
        dotClass: "bg-[#FBBF24] animate-pulse",
        text: `Running (${scheduler.active_wall_side || "pass"})`,
        pillClass: "border-[#F59E0B]/40 bg-[#2A1E08] text-[#FCD34D]",
      };
    }
    if (config?.enabled && scheduler?.running) {
      return {
        dotClass: "bg-[#34D399]",
        text: `Scheduled · every ${config.interval_minutes}m`,
        pillClass: "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]",
      };
    }
    return {
      dotClass: "bg-[#94949E]",
      text: "Scheduler Paused",
      pillClass: "border-white/[0.1] bg-[#18181B] text-[#D4D4D8]",
    };
  }, [scheduler, config]);

  return (
    <div
      data-testid="curator-view"
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[#0A0A0B]"
    >
      {/* Top Control Bar */}
      <div className="shrink-0 border-b border-white/[0.08] bg-[#0C0C0E] px-6 pt-4">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0 space-y-1.5">
            <div className="flex flex-wrap items-center gap-2.5">
              <h2 className="text-base font-medium tracking-tight text-[#FAFAFA]">
                Background Curator &amp; Nugget Triage
              </h2>

              <span
                data-testid="curator-scheduler-badge"
                className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 font-mono text-[11px] ${schedulerBadge.pillClass}`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${schedulerBadge.dotClass}`}
                  aria-hidden="true"
                />
                {schedulerBadge.text}
              </span>

              <span
                data-testid="curator-otel-pill"
                className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-mono text-[11px] ${
                  otelSink?.active
                    ? "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]"
                    : "border-white/[0.1] bg-[#18181B] text-[#A1A1AA]"
                }`}
              >
                <ShieldCheck className="h-3 w-3" aria-hidden="true" />
                {otelSink?.active ? "OTel: public_side only" : "OTel: Off"}
              </span>
            </div>

            <p className="text-xs text-[#94949E]">
              Wall-isolated curation passes turn BYO-trace nuggets and staleness
              checks into governed ADR-007 redlines.
            </p>
          </div>

          {/* Single-Wall Manual Run Pass Control */}
          <div className="flex flex-wrap items-center gap-2">
            <label htmlFor="curator-run-wall-select" className="sr-only">
              Curator pass wall side
            </label>
            <select
              id="curator-run-wall-select"
              data-testid="curator-run-wall-select"
              value={runWall}
              onChange={(e) => setRunWall(e.target.value as WallSide)}
              className="h-8 rounded-md border border-white/[0.12] bg-[#111113] px-2.5 font-mono text-xs text-[#FAFAFA]"
            >
              <option value="public_side">public_side (isolated pass)</option>
              <option
                value="private_side"
                disabled={!isWallAllowedForCaller(me, "private_side")}
              >
                private_side{" "}
                {isWallAllowedForCaller(me, "private_side")
                  ? "(isolated pass)"
                  : "(restricted)"}
              </option>
              {isWallAllowedForCaller(me, "above_the_wall") && (
                <option value="above_the_wall">
                  above_the_wall (isolated pass)
                </option>
              )}
            </select>

            <button
              type="button"
              data-testid="curator-run-btn"
              disabled={!isSteward || runningPass}
              title={
                !isSteward
                  ? "Steward role required to trigger manual curator passes"
                  : "Run a single-wall curator pass"
              }
              onClick={() => void handleRunManualPass()}
              className="inline-flex h-8 items-center gap-1.5 rounded-md bg-[#FAFAFA] px-3 text-xs font-medium text-[#0A0A0B] transition-colors hover:bg-[#E4E4E7] disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{runningPass ? "Running Pass…" : "Run Pass"}</span>
            </button>

            <button
              type="button"
              data-testid="curator-refresh-btn"
              aria-label="Refresh curator workspace"
              onClick={() => void refreshAll()}
              className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-white/[0.1] bg-[#111113] text-[#A1A1AA] transition-colors hover:border-white/[0.2] hover:text-[#FAFAFA]"
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${
                  loadingConfig || loadingRuns ? "animate-spin" : ""
                }`}
                aria-hidden="true"
              />
            </button>
          </div>
        </div>

        {/* Sub-Navigation ARIA Tabs */}
        <div
          role="tablist"
          aria-label="Curator sections"
          className="mt-4 flex items-center gap-5 overflow-x-auto"
        >
          {(
            [
              {
                key: "nuggets" as CuratorTab,
                label: "Nugget Triage",
                count: pendingNuggetCount,
                highlight: pendingNuggetCount > 0,
              },
              {
                key: "runs" as CuratorTab,
                label: "Curator ChangeSets & Runs",
                count: pendingChangeSetCount,
                highlight: pendingChangeSetCount > 0,
              },
              {
                key: "config" as CuratorTab,
                label: "Profile & OTel Sink",
              },
            ] as Array<{
              key: CuratorTab;
              label: string;
              count?: number;
              highlight?: boolean;
            }>
          ).map((t) => {
            const active = activeTab === t.key;
            return (
              <button
                key={t.key}
                type="button"
                role="tab"
                id={`curator-tab-${t.key}`}
                data-testid={`curator-tab-${t.key}`}
                aria-selected={active}
                aria-controls={`curator-panel-${t.key}`}
                onClick={() => setActiveTab(t.key)}
                className={`relative flex shrink-0 items-center gap-1.5 whitespace-nowrap pb-2.5 text-xs font-medium transition-colors ${
                  active
                    ? "text-[#FAFAFA]"
                    : "text-[#94949E] hover:text-[#E4E4E7]"
                }`}
              >
                <span>{t.label}</span>
                {typeof t.count === "number" && (
                  <span
                    className={`rounded-full px-1.5 py-0.5 font-mono text-[10px] tabular-nums ${
                      t.highlight
                        ? "bg-[#2A1E08] text-[#FCD34D]"
                        : "bg-white/[0.08] text-[#A1A1AA]"
                    }`}
                  >
                    {t.count}
                  </span>
                )}
                {active && (
                  <span
                    className="absolute inset-x-0 bottom-0 h-[1.5px] bg-[#FAFAFA]"
                    aria-hidden="true"
                  />
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* Status Feedback Banner */}
      {banner && (
        <div
          data-testid="curator-status-banner"
          role={banner.kind === "err" ? "alert" : "status"}
          className={`flex shrink-0 items-center justify-between gap-3 border-b px-6 py-2 text-xs ${
            banner.kind === "ok"
              ? "border-[#34D399]/30 bg-[#0A221A] text-[#6EE7B7]"
              : banner.kind === "warn"
                ? "border-[#F59E0B]/30 bg-[#2A1E08] text-[#FCD34D]"
                : "border-[#F43F5E]/35 bg-[#2A1219] text-[#FDA4AF]"
          }`}
        >
          <span>{banner.text}</span>
          <button
            type="button"
            aria-label="Dismiss curator notification"
            onClick={() => setBanner(null)}
            className="rounded p-0.5 hover:bg-white/[0.08]"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Active Tab Panel */}
      <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5">
        {activeTab === "nuggets" && (
          <div
            role="tabpanel"
            id="curator-panel-nuggets"
            aria-labelledby="curator-tab-nuggets"
          >
            <NuggetTriagePanel
              auth={auth}
              me={me}
              skills={skills}
              dataEpoch={dataEpoch}
              onCountsChange={handleNuggetCountsChange}
              onSelectEntity={onSelectEntity}
              onMutated={handleGuardedMutated}
            />
          </div>
        )}

        {activeTab === "runs" && (
          <div
            role="tabpanel"
            id="curator-panel-runs"
            aria-labelledby="curator-tab-runs"
            className="mx-auto max-w-6xl space-y-6"
          >
            {/* 1. Recent Wall-Isolated Run Passes */}
            <section
              data-testid="curator-passes-section"
              className="space-y-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h3 className="text-sm font-medium text-[#FAFAFA]">
                    Recent Wall-Isolated Run Passes
                  </h3>
                  <p className="text-xs text-[#94949E]">
                    Each pass runs strictly on a single wall_side under a
                    least-privilege curator principal.
                  </p>
                </div>
                {scheduler && (
                  <div className="flex items-center gap-3 font-mono text-[11px] text-[#94949E] tabular-nums">
                    <span className="inline-flex items-center gap-1">
                      <Clock className="h-3 w-3" aria-hidden="true" />
                      total runs: {scheduler.total_runs}
                    </span>
                    {scheduler.last_run_at && (
                      <span>last: {formatShortDate(scheduler.last_run_at)}</span>
                    )}
                  </div>
                )}
              </div>

              {mergedPasses.length === 0 ? (
                <div className="rounded-lg border border-white/[0.08] bg-[#111113] p-5 text-xs text-[#94949E]">
                  No curator passes recorded yet. Stewards can run a single-wall
                  pass above or enable the scheduler in Profile &amp; OTel Sink.
                </div>
              ) : (
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
                  {mergedPasses.map((pass, idx) => (
                    <div
                      key={`${pass.started_at}-${pass.wall_side}-${idx}`}
                      data-testid="curator-pass-card"
                      className="rounded-lg border border-white/[0.08] bg-[#111113] p-3.5 space-y-2.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="inline-flex items-center gap-1.5 rounded border border-white/[0.1] bg-[#18181B] px-2 py-0.5 font-mono text-[11px] text-[#FAFAFA]">
                          <span
                            className={`h-1.5 w-1.5 rounded-full ${wallDotClass(
                              pass.wall_side,
                            )}`}
                            aria-hidden="true"
                          />
                          {pass.wall_side} · isolated
                        </span>
                        <span className="rounded border border-[#34D399]/30 bg-[#0A221A] px-1.5 py-0.5 font-mono text-[10px] text-[#6EE7B7]">
                          {pass.status}
                        </span>
                      </div>

                      <div className="grid grid-cols-2 gap-2 font-mono text-[11px] tabular-nums">
                        <div className="rounded bg-[#0A0A0B] px-2 py-1.5">
                          <div className="text-[10px] text-[#94949E]">
                            Nuggets
                          </div>
                          <div className="text-sm font-medium text-[#FAFAFA]">
                            {pass.nuggets_processed}
                          </div>
                        </div>
                        <div className="rounded bg-[#0A0A0B] px-2 py-1.5">
                          <div className="text-[10px] text-[#94949E]">
                            ChangeSets
                          </div>
                          <div className="text-sm font-medium text-[#FAFAFA]">
                            {pass.change_sets_created}
                          </div>
                        </div>
                        <div className="rounded bg-[#0A0A0B] px-2 py-1.5">
                          <div className="text-[10px] text-[#94949E]">
                            Stale Items
                          </div>
                          <div className="text-sm font-medium text-[#FAFAFA]">
                            {pass.stale_count}
                          </div>
                        </div>
                        <div className="rounded bg-[#0A0A0B] px-2 py-1.5">
                          <div className="text-[10px] text-[#94949E]">
                            Draft Patches
                          </div>
                          <div className="text-sm font-medium text-[#FAFAFA]">
                            {pass.patches_created}
                          </div>
                        </div>
                      </div>

                      <div className="font-mono text-[10px] text-[#94949E]">
                        {formatShortDate(pass.started_at)} →{" "}
                        {formatShortDate(pass.finished_at)}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>

            {/* 2. ADR-007 ChangeSet Triage Queue */}
            <section
              data-testid="curator-changesets-section"
              className="space-y-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h3 className="text-sm font-medium text-[#FAFAFA]">
                    ADR-007 ChangeSet Triage Queue
                  </h3>
                  <p className="text-xs text-[#94949E]">
                    Review redlines targeting SKILL.md procedures, Data Access
                    Guidance, Domain Knowledge, and Claims.
                  </p>
                </div>
              </div>

              {/* Filter Bars */}
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-white/[0.08] bg-[#111113] p-3">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="mr-1 text-[11px] font-medium text-[#94949E]">
                    Status:
                  </span>
                  {CS_STATUS_FILTERS.map((sf) => {
                    const active = csStatusFilter === sf.value;
                    return (
                      <button
                        key={sf.value}
                        type="button"
                        data-testid={`cs-status-filter-${sf.value}`}
                        onClick={() => setCsStatusFilter(sf.value)}
                        className={`min-h-7 rounded border px-2.5 py-1 text-xs font-medium transition-colors ${
                          active
                            ? "border-[#FAFAFA]/40 bg-[#18181B] text-[#FAFAFA]"
                            : "border-white/[0.08] bg-[#0A0A0B] text-[#A1A1AA] hover:text-[#FAFAFA]"
                        }`}
                      >
                        {sf.label}
                      </button>
                    );
                  })}
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="mr-1 text-[11px] font-medium text-[#94949E]">
                    Target:
                  </span>
                  {CS_KIND_FILTERS.map((kf) => {
                    const active = csKindFilter === kf.value;
                    return (
                      <button
                        key={kf.value}
                        type="button"
                        data-testid={`cs-kind-filter-${kf.value}`}
                        onClick={() => setCsKindFilter(kf.value)}
                        className={`min-h-7 rounded border px-2.5 py-1 text-xs font-medium transition-colors ${
                          active
                            ? "border-[#38BDF8]/40 bg-[#0C2233] text-[#7DD3FC]"
                            : "border-white/[0.08] bg-[#0A0A0B] text-[#A1A1AA] hover:text-[#FAFAFA]"
                        }`}
                      >
                        {kf.label}
                      </button>
                    );
                  })}
                </div>
              </div>

              {loadingRuns && changeSets.length === 0 ? (
                <div className="rounded-lg border border-white/[0.08] bg-[#111113] p-6 text-center text-xs text-[#94949E]">
                  Loading ChangeSets…
                </div>
              ) : filteredChangeSets.length === 0 ? (
                <div className="rounded-lg border border-white/[0.08] bg-[#111113] p-6 text-center text-xs text-[#94949E]">
                  No ChangeSets match the current status and target-kind
                  filters.
                </div>
              ) : (
                <div className="space-y-3">
                  {filteredChangeSets.map((cs) => (
                    <ChangeSetReviewCard
                      key={cs.change_id}
                      auth={auth}
                      me={me}
                      isSteward={isSteward}
                      changeSet={cs}
                      onUpdated={handleChangeSetUpdated}
                      onMutated={handleGuardedMutated}
                    />
                  ))}
                </div>
              )}
            </section>

            {/* 3. Legacy Draft Patches Fallback */}
            <section
              data-testid="curator-legacy-patches-section"
              className="rounded-lg border border-white/[0.08] bg-[#111113]"
            >
              <button
                type="button"
                aria-expanded={legacyPatchesOpen}
                onClick={() => setLegacyPatchesOpen((v) => !v)}
                className="flex min-h-10 w-full items-center justify-between gap-2 px-4 py-2.5 text-left text-xs font-medium text-[#D4D4D8] hover:bg-white/[0.03]"
              >
                <span className="inline-flex items-center gap-2">
                  {legacyPatchesOpen ? (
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
                  <span>Legacy Curator Draft Patches (Fallback)</span>
                  <span className="rounded-full bg-white/[0.08] px-1.5 py-0.5 font-mono text-[10px] text-[#A1A1AA] tabular-nums">
                    {patches.length}
                  </span>
                </span>
                <span className="font-mono text-[10px] text-[#94949E]">
                  GET /api/v1/curator/patches
                </span>
              </button>

              {legacyPatchesOpen && (
                <div className="space-y-3 border-t border-white/[0.06] p-4">
                  {patches.length === 0 ? (
                    <div className="text-xs text-[#94949E]">
                      No legacy draft patches recorded.
                    </div>
                  ) : (
                    patches.map((patch) => {
                      const title =
                        patch.title || patch.summary || patch.patch_id;
                      const diffText = patch.unified_diff || patch.diff || "";
                      return (
                        <div
                          key={patch.patch_id}
                          className="rounded border border-white/[0.08] bg-[#0A0A0B] p-3 space-y-2"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-2 text-xs">
                              <span className="font-medium text-[#FAFAFA]">
                                {title}
                              </span>
                              <span className="rounded border border-white/[0.1] bg-[#18181B] px-1.5 py-0.5 font-mono text-[10px] text-[#D4D4D8]">
                                {patch.status}
                              </span>
                              {patch.target_type && (
                                <span className="font-mono text-[10px] text-[#94949E]">
                                  {patch.target_type}
                                  {patch.target_id ? `:${patch.target_id}` : ""}
                                </span>
                              )}
                            </div>
                            {patch.wall_side && (
                              <span className="inline-flex items-center gap-1.5 font-mono text-[10px] text-[#A1A1AA]">
                                <span
                                  className={`h-1.5 w-1.5 rounded-full ${wallDotClass(
                                    patch.wall_side,
                                  )}`}
                                  aria-hidden="true"
                                />
                                {patch.wall_side}
                              </span>
                            )}
                          </div>

                          {patch.rationale && (
                            <p className="text-xs text-[#A1A1AA]">
                              {patch.rationale}
                            </p>
                          )}

                          {diffText && (
                            <pre className="max-h-60 overflow-auto rounded border border-white/[0.06] bg-[#111113] p-2.5 font-mono text-[11px] leading-relaxed text-[#E4E4E7] whitespace-pre-wrap break-words">
                              {diffText}
                            </pre>
                          )}
                        </div>
                      );
                    })
                  )}
                </div>
              )}
            </section>
          </div>
        )}

        {activeTab === "config" && (
          <div
            role="tabpanel"
            id="curator-panel-config"
            aria-labelledby="curator-tab-config"
          >
            <CuratorConfigPanel
              auth={auth}
              me={me}
              skills={skills}
              configResponse={configResponse}
              loading={loadingConfig}
              onSaved={handleConfigSaved}
              onError={handleConfigError}
            />
          </div>
        )}
      </div>
    </div>
  );
}
