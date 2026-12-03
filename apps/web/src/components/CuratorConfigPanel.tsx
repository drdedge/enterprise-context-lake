import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Lock,
  Plus,
  RotateCcw,
  Save,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import { ApiError, curatorApi } from "../api/client";
import type {
  AuthContextState,
  CuratorConfigDTO,
  CuratorConfigPatchDTO,
  CuratorConfigResponseDTO,
  PrincipalMeDTO,
  SkillSummaryDTO,
  WallSide,
} from "../types/api";
import {
  deriveOtelWallPolicy,
  filterAllowedWalls,
  isWallAllowedForCaller,
  validateOtlpEndpoint,
} from "../utils/curatorHelpers";
import {
  formatShortDate,
  isStewardPrincipal,
  wallDotClass,
} from "../utils/platform";

export interface CuratorConfigPanelProps {
  auth: AuthContextState;
  me: PrincipalMeDTO | null;
  skills: SkillSummaryDTO[];
  configResponse: CuratorConfigResponseDTO | null;
  loading: boolean;
  onSaved: (updated: CuratorConfigResponseDTO) => void;
  onError: (message: string) => void;
}

const ALL_WALL_SIDES: WallSide[] = [
  "public_side",
  "private_side",
  "above_the_wall",
];

const TARGET_KNOWLEDGE_KINDS: Array<{ key: string; label: string }> = [
  { key: "skill_procedure", label: "SKILL.md (skill_procedure)" },
  { key: "data_access_guidance", label: "Data Access Guidance" },
  { key: "domain_knowledge", label: "Domain Knowledge" },
];

const DEFAULT_MODELS = [
  "deterministic",
  "gemini-2.5-flash",
  "gemini-2.5-pro",
];

const FALLBACK_CONFIG: CuratorConfigDTO = {
  enabled: false,
  interval_minutes: 60,
  wall_sides: ["public_side"],
  instructions:
    "Prioritize actionable corrections, schema drift, and stale evidence into concise Markdown redlines.",
  model: "deterministic",
  model_boundary: "external",
  skills: [],
  target_knowledge_kinds: [
    "skill_procedure",
    "data_access_guidance",
    "domain_knowledge",
  ],
  create_change_sets: true,
  otlp: {
    enabled: false,
    otlp_endpoint: null,
    service_name: "enterprise-context-lake-curator",
    allow_content: false,
    headers: {},
  },
  updated_at: "",
  updated_by: "system",
};

export function CuratorConfigPanel({
  auth,
  me,
  skills,
  configResponse,
  loading,
  onSaved,
  onError,
}: CuratorConfigPanelProps) {
  const serverConfig = configResponse?.config ?? FALLBACK_CONFIG;
  const otelSink = configResponse?.otel_sink ?? null;

  const [enabled, setEnabled] = useState(serverConfig.enabled);
  const [intervalMinutes, setIntervalMinutes] = useState(
    serverConfig.interval_minutes,
  );
  const [wallSides, setWallSides] = useState<WallSide[]>(
    serverConfig.wall_sides,
  );
  const [createChangeSets, setCreateChangeSets] = useState(
    serverConfig.create_change_sets,
  );
  const [instructions, setInstructions] = useState(serverConfig.instructions);
  const [model, setModel] = useState(serverConfig.model);
  const [modelBoundary, setModelBoundary] = useState(
    serverConfig.model_boundary,
  );
  const [targetKinds, setTargetKinds] = useState<string[]>(
    serverConfig.target_knowledge_kinds,
  );
  const [selectedSkills, setSelectedSkills] = useState<string[]>(
    serverConfig.skills,
  );

  // OTel Sink state
  const [otlpEnabled, setOtlpEnabled] = useState(serverConfig.otlp.enabled);
  const [otlpEndpoint, setOtlpEndpoint] = useState(
    serverConfig.otlp.otlp_endpoint ?? "",
  );
  const [otlpServiceName, setOtlpServiceName] = useState(
    serverConfig.otlp.service_name || "enterprise-context-lake-curator",
  );
  const [otlpAllowContent, setOtlpAllowContent] = useState(
    serverConfig.otlp.allow_content,
  );
  // Only include headers in PUT payload when user explicitly edits/adds custom headers
  const [headersEdited, setHeadersEdited] = useState(false);
  const [customHeaders, setCustomHeaders] = useState<
    Array<{ key: string; value: string }>
  >([]);
  const [saving, setSaving] = useState(false);

  const isSteward = useMemo(() => isStewardPrincipal(me), [me]);
  const saveSeqRef = useRef(0);

  useEffect(() => {
    saveSeqRef.current += 1;
    setSaving(false);
    return () => {
      saveSeqRef.current += 1;
    };
  }, [
    auth.userId,
    auth.actorMode,
    auth.channelMode,
    auth.groupsOverage,
  ]);

  const syncFromConfig = (cfg: CuratorConfigDTO) => {
    setEnabled(cfg.enabled);
    setIntervalMinutes(cfg.interval_minutes);
    setWallSides(cfg.wall_sides || ["public_side"]);
    setCreateChangeSets(cfg.create_change_sets);
    setInstructions(cfg.instructions);
    setModel(cfg.model);
    setModelBoundary(cfg.model_boundary);
    setTargetKinds(cfg.target_knowledge_kinds || []);
    setSelectedSkills(cfg.skills || []);
    setOtlpEnabled(cfg.otlp.enabled);
    setOtlpEndpoint(cfg.otlp.otlp_endpoint ?? "");
    setOtlpServiceName(
      cfg.otlp.service_name || "enterprise-context-lake-curator",
    );
    setOtlpAllowContent(cfg.otlp.allow_content);
    setHeadersEdited(false);
    setCustomHeaders([]);
  };

  useEffect(() => {
    syncFromConfig(configResponse?.config ?? FALLBACK_CONFIG);
  }, [
    configResponse,
    auth.userId,
    auth.actorMode,
    auth.channelMode,
    auth.groupsOverage,
  ]);

  const modelOptions = useMemo(() => {
    const set = new Set(DEFAULT_MODELS);
    if (model) set.add(model);
    return Array.from(set);
  }, [model]);

  const endpointValidation = useMemo(
    () => validateOtlpEndpoint(otlpEndpoint, { required: otlpEnabled }),
    [otlpEndpoint, otlpEnabled],
  );

  const wallPolicyRows = useMemo(
    () =>
      deriveOtelWallPolicy({
        enabled: otlpEnabled,
        otlp_endpoint: otlpEndpoint.trim() || null,
        service_name: otlpServiceName,
        allow_content: otlpAllowContent,
        headers: serverConfig.otlp.headers || {},
      }),
    [
      otlpEnabled,
      otlpEndpoint,
      otlpServiceName,
      otlpAllowContent,
      serverConfig.otlp.headers,
    ],
  );

  const maskedServerHeaderKeys = useMemo(
    () => Object.keys(serverConfig.otlp.headers || {}),
    [serverConfig.otlp.headers],
  );

  const toggleWallSide = (wall: WallSide) => {
    if (!isWallAllowedForCaller(me, wall)) return;
    setWallSides((prev) =>
      prev.includes(wall) ? prev.filter((w) => w !== wall) : [...prev, wall],
    );
  };

  const toggleTargetKind = (kind: string) => {
    setTargetKinds((prev) =>
      prev.includes(kind) ? prev.filter((k) => k !== kind) : [...prev, kind],
    );
  };

  const toggleSkillScope = (skillId: string) => {
    setSelectedSkills((prev) =>
      prev.includes(skillId)
        ? prev.filter((s) => s !== skillId)
        : [...prev, skillId],
    );
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isSteward) return;
    if (!endpointValidation.valid) {
      onError(endpointValidation.reason || "Invalid OTLP endpoint URL.");
      return;
    }

    const allowedSelectedWalls = filterAllowedWalls(me, wallSides);
    if (allowedSelectedWalls.length === 0) {
      onError("Select at least one authorized wall side.");
      return;
    }

    const seq = ++saveSeqRef.current;
    setSaving(true);
    try {
      const otlpPatch: CuratorConfigPatchDTO["otlp"] = {
        enabled: otlpEnabled,
        otlp_endpoint: otlpEndpoint.trim()
          ? endpointValidation.normalized || otlpEndpoint.trim()
          : null,
        service_name:
          otlpServiceName.trim() || "enterprise-context-lake-curator",
        allow_content: otlpAllowContent,
      };
      if (headersEdited) {
        const nextHeaders: Record<string, string> = {};
        for (const row of customHeaders) {
          const k = row.key.trim();
          const v = row.value.trim();
          if (k && v) nextHeaders[k] = v;
        }
        otlpPatch.headers = nextHeaders;
      }

      const patch: CuratorConfigPatchDTO = {
        enabled,
        interval_minutes: Math.max(
          1,
          Math.min(10080, Math.round(Number(intervalMinutes) || 60)),
        ),
        wall_sides: allowedSelectedWalls,
        instructions,
        model,
        model_boundary: modelBoundary,
        skills: selectedSkills,
        target_knowledge_kinds: targetKinds,
        create_change_sets: createChangeSets,
        otlp: otlpPatch,
      };

      const updated = await curatorApi.updateConfig(auth, patch);
      if (seq !== saveSeqRef.current) return;
      onSaved(updated);
    } catch (err: unknown) {
      if (seq !== saveSeqRef.current) return;
      onError(
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : "Failed to save Curator configuration.",
      );
    } finally {
      if (seq === saveSeqRef.current) {
        setSaving(false);
      }
    }
  };

  if (loading && !configResponse) {
    return (
      <div className="mx-auto max-w-5xl rounded-lg border border-white/[0.08] bg-[#111113] p-8 text-center text-xs text-[#94949E]">
        Loading Curator configuration…
      </div>
    );
  }

  return (
    <form
      data-testid="curator-config-panel"
      onSubmit={(e) => void handleSave(e)}
      className="mx-auto max-w-5xl space-y-6"
    >
      {/* Non-Steward Read-Only Banner */}
      {!isSteward && (
        <div
          data-testid="curator-config-readonly-banner"
          className="flex items-start gap-2.5 rounded-lg border border-[#F59E0B]/35 bg-[#2A1E08] px-4 py-3 text-xs text-[#FCD34D]"
        >
          <Lock className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>
            Read-only view — Fund Steward or Compliance Reviewer role is
            required to modify Curator profile, schedule, or OTel sink settings.
          </span>
        </div>
      )}

      {/* Card 1: Cadence & Wall-Isolated Pass Schedule */}
      <section className="rounded-lg border border-white/[0.08] bg-[#111113] p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.06] pb-3">
          <div>
            <h2 className="text-sm font-medium text-[#FAFAFA]">
              Cadence &amp; Wall-Isolated Pass Schedule
            </h2>
            <p className="mt-0.5 text-xs text-[#94949E]">
              Opt-in background scheduler serialized via wall-scoped service
              principals.
            </p>
          </div>
          <span
            data-testid="curator-isolated-pass-badge"
            className="inline-flex items-center gap-1.5 rounded border border-[#34D399]/35 bg-[#0A221A] px-2.5 py-1 font-mono text-[11px] text-[#6EE7B7]"
          >
            <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
            Strictly 1 Wall Side Per Pass · Never Mixed
          </span>
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          {/* Enable Scheduler Switch */}
          <div className="flex items-center justify-between gap-3 rounded border border-white/[0.06] bg-[#0A0A0B] px-3 py-2.5">
            <div>
              <label
                htmlFor="curator-cfg-enabled"
                className="text-xs font-medium text-[#FAFAFA]"
              >
                Enable Background Scheduler
              </label>
              <p className="text-[11px] text-[#94949E]">
                Runs periodic wall-isolated curation passes automatically.
              </p>
            </div>
            <button
              id="curator-cfg-enabled"
              data-testid="curator-cfg-enabled"
              type="button"
              role="switch"
              aria-checked={enabled}
              disabled={!isSteward}
              onClick={() => setEnabled((v) => !v)}
              className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
                enabled
                  ? "border-[#34D399]/50 bg-[#0A221A]"
                  : "border-white/[0.14] bg-[#18181B]"
              }`}
            >
              <span
                aria-hidden="true"
                className={`inline-block h-4 w-4 transform rounded-full transition-transform ${
                  enabled
                    ? "translate-x-5 bg-[#34D399]"
                    : "translate-x-1 bg-[#A1A1AA]"
                }`}
              />
            </button>
          </div>

          {/* Interval Minutes */}
          <div className="flex flex-col justify-center gap-1 rounded border border-white/[0.06] bg-[#0A0A0B] px-3 py-2.5">
            <label
              htmlFor="curator-cfg-interval"
              className="text-xs font-medium text-[#FAFAFA]"
            >
              Interval (minutes)
            </label>
            <input
              id="curator-cfg-interval"
              data-testid="curator-cfg-interval"
              type="number"
              min={1}
              max={10080}
              disabled={!isSteward}
              value={intervalMinutes}
              onChange={(e) => setIntervalMinutes(Number(e.target.value))}
              className="h-8 w-32 rounded border border-white/[0.12] bg-[#111113] px-2.5 font-mono text-xs text-[#FAFAFA] tabular-nums disabled:opacity-40"
            />
          </div>
        </div>

        {/* Wall Sides Fieldset */}
        <fieldset className="space-y-2 rounded border border-white/[0.06] bg-[#0A0A0B] p-3">
          <legend className="px-1 text-xs font-medium text-[#FAFAFA]">
            Wall Sides to Curate
          </legend>
          <div className="flex flex-wrap items-center gap-4">
            {ALL_WALL_SIDES.map((wall) => {
              const allowed = isWallAllowedForCaller(me, wall);
              const checked = wallSides.includes(wall);
              return (
                <label
                  key={wall}
                  htmlFor={`curator-cfg-wall-${wall}`}
                  className={`inline-flex items-center gap-2 text-xs ${
                    allowed && isSteward
                      ? "cursor-pointer text-[#FAFAFA]"
                      : "cursor-not-allowed text-[#94949E]"
                  }`}
                >
                  <input
                    id={`curator-cfg-wall-${wall}`}
                    data-testid={`curator-cfg-wall-${wall}`}
                    type="checkbox"
                    checked={checked}
                    disabled={!isSteward || !allowed}
                    onChange={() => toggleWallSide(wall)}
                    className="h-4 w-4 rounded border-white/[0.2] bg-[#111113] disabled:opacity-40"
                  />
                  <span
                    className={`h-2 w-2 rounded-full ${wallDotClass(wall)}`}
                    aria-hidden="true"
                  />
                  <span className="font-mono">{wall}</span>
                  {!allowed && (
                    <span className="text-[11px] text-[#94949E]">
                      (above caller clearance)
                    </span>
                  )}
                </label>
              );
            })}
          </div>
          <p className="text-[11px] text-[#94949E]">
            Each selected wall executes in its own serialized pass under a
            least-privilege wall-scoped service principal (
            <code className="font-mono text-[#D4D4D8]">
              agent:curator:&lt;wall_side&gt;
            </code>
            ).
          </p>
        </fieldset>

        {/* Create ADR-007 ChangeSets */}
        <div className="flex items-center justify-between gap-3 rounded border border-white/[0.06] bg-[#0A0A0B] px-3 py-2.5">
          <div>
            <label
              htmlFor="curator-cfg-create-cs"
              className="text-xs font-medium text-[#FAFAFA]"
            >
              Create ADR-007 ChangeSets
            </label>
            <p className="text-[11px] text-[#94949E]">
              Emit reviewable ADR-007 ChangeSet redlines (never auto-merges
              approved facts).
            </p>
          </div>
          <button
            id="curator-cfg-create-cs"
            data-testid="curator-cfg-create-cs"
            type="button"
            role="switch"
            aria-checked={createChangeSets}
            disabled={!isSteward}
            onClick={() => setCreateChangeSets((v) => !v)}
            className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
              createChangeSets
                ? "border-[#34D399]/50 bg-[#0A221A]"
                : "border-white/[0.14] bg-[#18181B]"
            }`}
          >
            <span
              aria-hidden="true"
              className={`inline-block h-4 w-4 transform rounded-full transition-transform ${
                createChangeSets
                  ? "translate-x-5 bg-[#34D399]"
                  : "translate-x-1 bg-[#A1A1AA]"
              }`}
            />
          </button>
        </div>
      </section>

      {/* Card 2: Curator Instructions, Model & Skills Scope */}
      <section className="rounded-lg border border-white/[0.08] bg-[#111113] p-5 space-y-4">
        <div className="border-b border-white/[0.06] pb-3">
          <h2 className="text-sm font-medium text-[#FAFAFA]">
            Curator Instructions, Model &amp; Scope
          </h2>
          <p className="mt-0.5 text-xs text-[#94949E]">
            Control curation guidance, model boundary enforcement, target
            knowledge kinds, and skill scope.
          </p>
        </div>

        <div className="flex flex-col gap-1.5">
          <label
            htmlFor="curator-cfg-instructions"
            className="text-xs font-medium text-[#FAFAFA]"
          >
            Custom Curator Instructions
          </label>
          <textarea
            id="curator-cfg-instructions"
            data-testid="curator-cfg-instructions"
            rows={4}
            disabled={!isSteward}
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
            placeholder="Describe prioritization rules, style guidelines, and evidence requirements…"
            className="rounded border border-white/[0.12] bg-[#0A0A0B] p-2.5 text-xs leading-relaxed text-[#FAFAFA] placeholder-[#94949E] disabled:opacity-40"
          />
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div className="flex flex-col gap-1">
            <label
              htmlFor="curator-cfg-model"
              className="text-xs font-medium text-[#FAFAFA]"
            >
              Model
            </label>
            <select
              id="curator-cfg-model"
              data-testid="curator-cfg-model"
              disabled={!isSteward}
              value={model}
              onChange={(e) => setModel(e.target.value)}
              className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 font-mono text-xs text-[#FAFAFA] disabled:opacity-40"
            >
              {modelOptions.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col gap-1">
            <label
              htmlFor="curator-cfg-model-boundary"
              className="text-xs font-medium text-[#FAFAFA]"
            >
              Model Boundary
            </label>
            <select
              id="curator-cfg-model-boundary"
              data-testid="curator-cfg-model-boundary"
              disabled={!isSteward}
              value={modelBoundary}
              onChange={(e) => setModelBoundary(e.target.value)}
              className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2 text-xs text-[#FAFAFA] disabled:opacity-40"
            >
              <option value="external">
                external (public_side only — fail-closed on MNPI)
              </option>
              <option value="internal">
                internal (firm-hosted — private_side permitted)
              </option>
            </select>
          </div>
        </div>

        <fieldset className="space-y-2 rounded border border-white/[0.06] bg-[#0A0A0B] p-3">
          <legend className="px-1 text-xs font-medium text-[#FAFAFA]">
            Target Knowledge Kinds
          </legend>
          <div className="flex flex-wrap items-center gap-4">
            {TARGET_KNOWLEDGE_KINDS.map((tk) => (
              <label
                key={tk.key}
                htmlFor={`curator-cfg-target-${tk.key}`}
                className="inline-flex items-center gap-2 text-xs text-[#FAFAFA]"
              >
                <input
                  id={`curator-cfg-target-${tk.key}`}
                  data-testid={`curator-cfg-target-${tk.key}`}
                  type="checkbox"
                  disabled={!isSteward}
                  checked={targetKinds.includes(tk.key)}
                  onChange={() => toggleTargetKind(tk.key)}
                  className="h-4 w-4 rounded border-white/[0.2] bg-[#111113] disabled:opacity-40"
                />
                <span>{tk.label}</span>
              </label>
            ))}
          </div>
        </fieldset>

        <fieldset
          data-testid="curator-cfg-skills"
          className="space-y-2 rounded border border-white/[0.06] bg-[#0A0A0B] p-3"
        >
          <legend className="px-1 text-xs font-medium text-[#FAFAFA]">
            Skills Scope
          </legend>
          <p className="text-[11px] text-[#94949E]">
            {selectedSkills.length === 0
              ? "All authorized skills (empty = unrestricted within wall)."
              : `${selectedSkills.length} skill(s) scoped for curation.`}
          </p>
          {skills.length === 0 ? (
            <div className="text-xs text-[#94949E]">
              No authorized skills listed for current persona.
            </div>
          ) : (
            <div className="flex flex-wrap gap-2">
              {skills.map((sk) => {
                const active = selectedSkills.includes(sk.skill_id);
                return (
                  <label
                    key={sk.skill_id}
                    htmlFor={`curator-cfg-skill-${sk.skill_id}`}
                    className={`inline-flex items-center gap-1.5 rounded border px-2.5 py-1 text-xs transition-colors ${
                      active
                        ? "border-[#38BDF8]/40 bg-[#0C2233] text-[#7DD3FC]"
                        : "border-white/[0.1] bg-[#111113] text-[#D4D4D8]"
                    }`}
                  >
                    <input
                      id={`curator-cfg-skill-${sk.skill_id}`}
                      type="checkbox"
                      disabled={!isSteward}
                      checked={active}
                      onChange={() => toggleSkillScope(sk.skill_id)}
                      className="h-3.5 w-3.5 rounded border-white/[0.2] bg-[#0A0A0B] disabled:opacity-40"
                    />
                    <span className="font-mono text-[11px]">{sk.skill_id}</span>
                  </label>
                );
              })}
            </div>
          )}
        </fieldset>
      </section>

      {/* Card 3: OpenTelemetry (OTLP) Trace Sink + NON-DISMISSIBLE Fail-Closed Indicator */}
      <section className="rounded-lg border border-white/[0.08] bg-[#111113] p-5 space-y-4">
        <div className="border-b border-white/[0.06] pb-3">
          <h2 className="text-sm font-medium text-[#FAFAFA]">
            OpenTelemetry (OTLP) Trace Sink
          </h2>
          <p className="mt-0.5 text-xs text-[#94949E]">
            Export curator telemetry to your existing observability backend
            under mandatory fail-closed wall filtering.
          </p>
        </div>

        {/* NON-DISMISSIBLE Fail-Closed WallSideExportFilter Indicator Card (NO close button) */}
        <div
          data-testid="otel-wall-filter-indicator"
          className="rounded-lg border border-[#34D399]/30 bg-[#0A1713] p-4 space-y-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-xs font-medium text-[#6EE7B7]">
              <ShieldCheck className="h-4 w-4 shrink-0" aria-hidden="true" />
              <span>
                WallSideExportFilter Enforced (Fail-Closed · Non-Dismissible)
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-[#A1A1AA] tabular-nums">
              <span>
                wall_filter_enforced:{" "}
                <strong className="text-[#6EE7B7]">true</strong>
              </span>
              <span>
                exported: {otelSink?.exported_traces ?? 0}
              </span>
              <span>
                dropped: {otelSink?.dropped_traces ?? 0}
              </span>
            </div>
          </div>

          <div className="divide-y divide-white/[0.06] rounded border border-white/[0.08] bg-[#0A0A0B]">
            {wallPolicyRows.map((row) => (
              <div
                key={row.classification}
                data-testid={`otel-policy-row-${row.classification}`}
                className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="font-mono font-medium text-[#FAFAFA]">
                      {row.label}
                    </span>
                  </div>
                  <p className="mt-0.5 text-[11px] text-[#94949E]">
                    {row.detail}
                  </p>
                </div>
                <span
                  className={`inline-flex shrink-0 items-center gap-1 rounded border px-2 py-0.5 font-mono text-[10px] font-medium ${
                    row.decision === "dropped"
                      ? "border-[#F43F5E]/40 bg-[#2A1219] text-[#FDA4AF]"
                      : row.decision === "disabled"
                        ? "border-white/[0.12] bg-[#18181B] text-[#A1A1AA]"
                        : "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]"
                  }`}
                >
                  {row.decision === "dropped" && (
                    <Lock className="h-3 w-3" aria-hidden="true" />
                  )}
                  {row.actionLabel}
                </span>
              </div>
            ))}
          </div>
        </div>

        {/* Enable OTel Sink Switch */}
        <div className="flex items-center justify-between gap-3 rounded border border-white/[0.06] bg-[#0A0A0B] px-3 py-2.5">
          <div>
            <label
              htmlFor="curator-cfg-otel-enabled"
              className="text-xs font-medium text-[#FAFAFA]"
            >
              Enable OTLP Trace Sink
            </label>
            <p className="text-[11px] text-[#94949E]">
              Off by default (zero network egress). Only public_side spans can
              ever be exported.
            </p>
          </div>
          <button
            id="curator-cfg-otel-enabled"
            data-testid="curator-cfg-otel-enabled"
            type="button"
            role="switch"
            aria-checked={otlpEnabled}
            disabled={!isSteward}
            onClick={() => setOtlpEnabled((v) => !v)}
            className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
              otlpEnabled
                ? "border-[#34D399]/50 bg-[#0A221A]"
                : "border-white/[0.14] bg-[#18181B]"
            }`}
          >
            <span
              aria-hidden="true"
              className={`inline-block h-4 w-4 transform rounded-full transition-transform ${
                otlpEnabled
                  ? "translate-x-5 bg-[#34D399]"
                  : "translate-x-1 bg-[#A1A1AA]"
              }`}
            />
          </button>
        </div>

        {/* OTLP Endpoint & Service Name */}
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div className="flex flex-col gap-1">
            <label
              htmlFor="curator-cfg-otel-endpoint"
              className="text-xs font-medium text-[#FAFAFA]"
            >
              OTLP Endpoint URL
            </label>
            <input
              id="curator-cfg-otel-endpoint"
              data-testid="curator-cfg-otel-endpoint"
              type="url"
              disabled={!isSteward}
              value={otlpEndpoint}
              onChange={(e) => setOtlpEndpoint(e.target.value)}
              aria-invalid={!endpointValidation.valid}
              aria-describedby={
                !endpointValidation.valid
                  ? "curator-cfg-otel-endpoint-err"
                  : undefined
              }
              placeholder="https://api.smith.langchain.com/otel/v1/traces"
              className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E] disabled:opacity-40"
            />
            {!endpointValidation.valid && endpointValidation.reason && (
              <span
                id="curator-cfg-otel-endpoint-err"
                role="alert"
                className="text-[11px] text-[#FDA4AF]"
              >
                {endpointValidation.reason}
              </span>
            )}
          </div>

          <div className="flex flex-col gap-1">
            <label
              htmlFor="curator-cfg-otel-service"
              className="text-xs font-medium text-[#FAFAFA]"
            >
              Service Name
            </label>
            <input
              id="curator-cfg-otel-service"
              data-testid="curator-cfg-otel-service"
              type="text"
              disabled={!isSteward}
              value={otlpServiceName}
              onChange={(e) => setOtlpServiceName(e.target.value)}
              placeholder="enterprise-context-lake-curator"
              className="h-8 rounded border border-white/[0.12] bg-[#0A0A0B] px-2.5 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E] disabled:opacity-40"
            />
          </div>
        </div>

        {/* Allow Span Content Export */}
        <div className="space-y-2 rounded border border-white/[0.06] bg-[#0A0A0B] p-3">
          <div className="flex items-center justify-between gap-3">
            <div>
              <label
                htmlFor="curator-cfg-otel-allow-content"
                className="text-xs font-medium text-[#FAFAFA]"
              >
                Allow Span Content Export (allow_content)
              </label>
              <p className="text-[11px] text-[#94949E]">
                Default off — prompts, completions, and tool arguments are
                scrubbed before export.
              </p>
            </div>
            <button
              id="curator-cfg-otel-allow-content"
              data-testid="curator-cfg-otel-allow-content"
              type="button"
              role="switch"
              aria-checked={otlpAllowContent}
              disabled={!isSteward}
              onClick={() => setOtlpAllowContent((v) => !v)}
              className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
                otlpAllowContent
                  ? "border-[#F59E0B]/50 bg-[#2A1E08]"
                  : "border-white/[0.14] bg-[#18181B]"
              }`}
            >
              <span
                aria-hidden="true"
                className={`inline-block h-4 w-4 transform rounded-full transition-transform ${
                  otlpAllowContent
                    ? "translate-x-5 bg-[#FBBF24]"
                    : "translate-x-1 bg-[#A1A1AA]"
                }`}
              />
            </button>
          </div>

          <div
            data-testid="otel-allow-content-caution"
            className="flex items-start gap-2 rounded border border-[#F59E0B]/30 bg-[#2A1E08]/75 px-3 py-2 text-[11px] leading-relaxed text-[#FCD34D]"
          >
            <AlertTriangle
              className="mt-0.5 h-3.5 w-3.5 shrink-0"
              aria-hidden="true"
            />
            <span>
              Caution: Enabling span content exports prompt/response/tool
              payloads for <strong>public_side</strong> traces only.
              Private-side, above-the-wall, unmarked, and revoked traces remain
              unconditionally dropped by WallSideExportFilter.
            </span>
          </div>
        </div>

        {/* Masked Headers Notice & Optional Override */}
        <div className="space-y-2 rounded border border-white/[0.06] bg-[#0A0A0B] p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div className="text-xs font-medium text-[#FAFAFA]">
                OTLP Authentication Headers
              </div>
              <p className="text-[11px] text-[#94949E]">
                {maskedServerHeaderKeys.length > 0 && !headersEdited
                  ? `Configured masked headers (${maskedServerHeaderKeys.join(", ")}) are preserved unless replaced.`
                  : "Optional headers sent to the OTLP collector (stored server-side, masked as *** on GET)."}
              </p>
            </div>
            {isSteward && (
              <button
                type="button"
                onClick={() => {
                  setHeadersEdited(true);
                  setCustomHeaders((prev) => [...prev, { key: "", value: "" }]);
                }}
                className="inline-flex min-h-7 items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-[11px] text-[#FAFAFA] hover:bg-[#202024]"
              >
                <Plus className="h-3 w-3" aria-hidden="true" />
                {headersEdited ? "Add Header" : "Replace Headers"}
              </button>
            )}
          </div>

          {maskedServerHeaderKeys.length > 0 && !headersEdited && (
            <div className="flex flex-wrap gap-1.5">
              {maskedServerHeaderKeys.map((hk) => (
                <span
                  key={hk}
                  className="rounded border border-white/[0.08] bg-[#111113] px-2 py-0.5 font-mono text-[11px] text-[#D4D4D8]"
                >
                  {hk}: ***
                </span>
              ))}
            </div>
          )}

          {headersEdited && (
            <div className="space-y-2">
              {customHeaders.map((row, idx) => (
                <div
                  key={idx}
                  className="grid grid-cols-1 gap-2 sm:grid-cols-[1fr_1fr_auto]"
                >
                  <input
                    type="text"
                    aria-label={`OTLP header name ${idx + 1}`}
                    value={row.key}
                    onChange={(e) =>
                      setCustomHeaders((prev) =>
                        prev.map((r, i) =>
                          i === idx ? { ...r, key: e.target.value } : r,
                        ),
                      )
                    }
                    placeholder="Authorization"
                    className="h-7 rounded border border-white/[0.12] bg-[#111113] px-2 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E]"
                  />
                  <input
                    type="password"
                    aria-label={`OTLP header value ${idx + 1}`}
                    value={row.value}
                    onChange={(e) =>
                      setCustomHeaders((prev) =>
                        prev.map((r, i) =>
                          i === idx ? { ...r, value: e.target.value } : r,
                        ),
                      )
                    }
                    placeholder="Bearer …"
                    className="h-7 rounded border border-white/[0.12] bg-[#111113] px-2 font-mono text-xs text-[#FAFAFA] placeholder-[#94949E]"
                  />
                  <button
                    type="button"
                    aria-label={`Remove OTLP header ${idx + 1}`}
                    onClick={() =>
                      setCustomHeaders((prev) => prev.filter((_, i) => i !== idx))
                    }
                    className="inline-flex h-7 w-7 items-center justify-center rounded border border-white/[0.08] text-[#94949E] hover:text-[#FDA4AF]"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </section>

      {/* Sticky Action Footer */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-white/[0.08] bg-[#111113] px-4 py-3">
        <div className="font-mono text-[11px] text-[#94949E]">
          Updated by {serverConfig.updated_by || "system"}
          {serverConfig.updated_at
            ? ` · ${formatShortDate(serverConfig.updated_at)}`
            : ""}
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            data-testid="curator-cfg-reset-btn"
            disabled={!isSteward || saving}
            onClick={() => syncFromConfig(serverConfig)}
            className="inline-flex h-8 items-center gap-1.5 rounded border border-white/[0.12] bg-[#18181B] px-3 text-xs font-medium text-[#D4D4D8] hover:bg-[#202024] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Reset</span>
          </button>
          <button
            type="submit"
            data-testid="curator-cfg-save-btn"
            disabled={
              !isSteward ||
              saving ||
              !endpointValidation.valid ||
              wallSides.length === 0
            }
            title={
              !isSteward
                ? "Steward role required to save Curator configuration"
                : "Save Curator configuration"
            }
            className="inline-flex h-8 items-center gap-1.5 rounded bg-[#FAFAFA] px-4 text-xs font-medium text-[#0A0A0B] hover:bg-[#E4E4E7] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <Save className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{saving ? "Saving…" : "Save Configuration"}</span>
          </button>
        </div>
      </div>
    </form>
  );
}
