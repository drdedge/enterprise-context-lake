import type {
  ChangeItemDTO,
  ChangeSetDTO,
  ChangeSetSummaryDTO,
  CuratorOtlpConfigDTO,
  NuggetKind,
  NuggetStatus,
  PrincipalMeDTO,
  TraceSourcePlatform,
  WallSide,
} from "../types/api";

export type ChangeSetTargetKind =
  | "skill_procedure"
  | "data_access_guidance"
  | "domain_knowledge"
  | "claim"
  | "skill_subscription"
  | "entity"
  | "topic"
  | "other";

export type ChangeSetTargetFilter =
  | "all"
  | "skill_procedure"
  | "data_access_guidance"
  | "domain_knowledge"
  | "claim"
  | "other";

export interface OtlpEndpointValidationResult {
  valid: boolean;
  normalized?: string;
  reason?: string;
}

export type OtelPolicyDecision =
  | "disabled"
  | "exported_metadata_only"
  | "exported_with_content"
  | "dropped";

export interface OtelWallPolicyRow {
  classification:
    | "public_side"
    | "private_side"
    | "above_the_wall"
    | "unmarked"
    | "revoked";
  label: string;
  exported: boolean;
  decision: OtelPolicyDecision;
  actionLabel: string;
  detail: string;
}

export interface BadgeStyleSpec {
  label: string;
  shortLabel?: string;
  className: string;
}

const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f-\u009f]/;
const CANONICAL_WALL_ORDER: WallSide[] = [
  "public_side",
  "private_side",
  "above_the_wall",
];

const BLOCKED_METADATA_HOSTS = new Set<string>([
  "169.254.169.254",
  "192.0.0.192",
  "0.0.0.0",
  "::",
  "0:0:0:0:0:0:0:0",
  "metadata.google.internal",
  "metadata.goog",
  "metadata",
  "instance-data",
  "instance-data.ec2.internal",
  "metadata.azure.internal",
  "metadata.aws.internal",
  "100.100.100.200",
  "fd00:ec2::254",
  "::ffff:100.100.100.200",
  "::ffff:6464:64c8",
  "::ffff:0:100.100.100.200",
  "::ffff:0:6464:64c8",
  "::100.100.100.200",
  "::6464:64c8",
  "::ffff:192.0.0.192",
  "::ffff:c000:c0",
  "::ffff:c000:00c0",
  "::ffff:0:192.0.0.192",
  "::ffff:0:c000:c0",
  "::ffff:0:c000:00c0",
  "::192.0.0.192",
  "::c000:c0",
  "::c000:00c0",
  "::ffff:0.0.0.0",
  "::ffff:0:0",
  "::ffff:0:0.0.0.0",
  "::ffff:0:0:0",
]);

const BLOCKED_METADATA_SUFFIXES = [
  ".metadata.google.internal",
  ".metadata.goog",
  ".instance-data.ec2.internal",
  ".metadata.azure.internal",
  ".metadata.aws.internal",
];

function isBlockedMetadataOrLinkLocalHost(hostname: string): boolean {
  const normalized = hostname
    .toLowerCase()
    .replace(/^\[|\]$/g, "")
    .replace(/\.+$/, "");
  if (!normalized) return true;
  if (BLOCKED_METADATA_HOSTS.has(normalized)) return true;
  if (BLOCKED_METADATA_SUFFIXES.some((suffix) => normalized.endsWith(suffix))) {
    return true;
  }
  // IPv4 link-local (169.254.0.0/16) and multicast (224.0.0.0/4: 224-239)
  if (normalized.startsWith("169.254.")) return true;
  if (/^(?:22[4-9]|23\d)\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(normalized)) {
    return true;
  }
  // IPv6 link-local (fe80::/10), multicast (ff00::/8), AWS IPv6 IMDS (fd00:ec2::/32)
  if (/^fe[89ab][0-9a-f]:/i.test(normalized)) return true;
  if (/^ff[0-9a-f]{2}:/i.test(normalized)) return true;
  if (normalized.startsWith("fd00:ec2:")) return true;
  // RFC 6052 / RFC 8215 NAT64 (64:ff9b::/96 & 64:ff9b:1::/48)
  if (normalized.startsWith("64:ff9b:")) return true;
  // 6to4 (2002::/16) embedding link-local, Alibaba/Oracle metadata, unspecified, or multicast IPv4
  if (
    normalized.startsWith("2002:a9fe:") ||
    normalized.startsWith("2002:6464:") ||
    normalized.startsWith("2002:c000:c0:") ||
    normalized.startsWith("2002:c000:00c0:") ||
    normalized.startsWith("2002:0:") ||
    normalized.startsWith("2002:0000:") ||
    normalized.startsWith("2002::") ||
    /^2002:e[0-9a-f][0-9a-f]{2}:/i.test(normalized)
  ) {
    return true;
  }
  // Teredo tunneling (2001::/32) can encapsulate arbitrary/metadata IPv4 targets
  if (
    normalized === "2001::" ||
    normalized.startsWith("2001:0:") ||
    normalized.startsWith("2001:0000:") ||
    normalized.startsWith("2001::")
  ) {
    return true;
  }
  // IPv4-mapped / SIIT / IPv4-compat IPv6 embedding link-local or multicast IPv4
  if (
    normalized.startsWith("::ffff:169.254.") ||
    normalized.startsWith("::ffff:a9fe:") ||
    normalized.startsWith("::ffff:0:169.254.") ||
    normalized.startsWith("::ffff:0:a9fe:") ||
    normalized.startsWith("::169.254.") ||
    normalized.startsWith("::a9fe:") ||
    /^::(?:ffff:(?:0:)?)?(?:22[4-9]|23\d)\./.test(normalized) ||
    /^::(?:ffff:(?:0:)?)?e[0-9a-f][0-9a-f]{2}:/i.test(normalized)
  ) {
    return true;
  }
  return false;
}

export function sanitizeTraceUrl(url: string | null | undefined): string | null {
  if (!url || typeof url !== "string") return null;
  if (CONTROL_CHAR_RE.test(url)) return null;

  const trimmed = url.trim();
  if (!trimmed || trimmed.startsWith("//")) return null;

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return null;
  }
  if (!parsed.hostname) return null;
  if (parsed.username || parsed.password) return null;

  return parsed.toString();
}

export function validateOtlpEndpoint(
  url: string | null | undefined,
  options?: { required?: boolean },
): OtlpEndpointValidationResult {
  if (url !== null && url !== undefined && typeof url !== "string") {
    return {
      valid: false,
      reason: "Enter a valid http:// or https:// OTLP endpoint URL.",
    };
  }
  if (url && CONTROL_CHAR_RE.test(url)) {
    return {
      valid: false,
      reason: "OTLP endpoint URL cannot contain control characters.",
    };
  }

  const trimmed = (url || "").trim();
  if (!trimmed) {
    if (options?.required) {
      return {
        valid: false,
        reason: "OTLP endpoint URL is required when the OTel sink is enabled.",
      };
    }
    return { valid: true, normalized: "" };
  }

  if (/\s/.test(trimmed)) {
    return {
      valid: false,
      reason: "OTLP endpoint URL cannot contain whitespace.",
    };
  }

  if (trimmed.startsWith("//")) {
    return {
      valid: false,
      reason: "Only http:// and https:// OTLP endpoints are allowed.",
    };
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return {
      valid: false,
      reason: "Enter a valid http:// or https:// OTLP endpoint URL.",
    };
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return {
      valid: false,
      reason: "Only http:// and https:// OTLP endpoints are allowed.",
    };
  }

  if (parsed.username || parsed.password) {
    return {
      valid: false,
      reason: "OTLP endpoint URL cannot embed credentials; use OTLP headers instead.",
    };
  }

  if (!parsed.hostname) {
    return {
      valid: false,
      reason: "OTLP endpoint URL must include a valid hostname.",
    };
  }

  if (isBlockedMetadataOrLinkLocalHost(parsed.hostname)) {
    return {
      valid: false,
      reason:
        "Cloud metadata and link-local hosts (e.g., 169.254.169.254, metadata.google.internal) are blocked.",
    };
  }

  parsed.hash = "";
  return { valid: true, normalized: parsed.toString() };
}

export function deriveOtelWallPolicy(
  otlp: CuratorOtlpConfigDTO | null | undefined,
): OtelWallPolicyRow[] {
  const endpointPresent = Boolean(otlp?.otlp_endpoint && otlp.otlp_endpoint.trim());
  const publicExported = Boolean(otlp?.enabled && endpointPresent);
  const allowContent = Boolean(otlp?.allow_content);

  const publicDecision: OtelPolicyDecision = !publicExported
    ? "disabled"
    : allowContent
      ? "exported_with_content"
      : "exported_metadata_only";

  const publicActionLabel = !publicExported
    ? "Export disabled (zero egress)"
    : allowContent
      ? "Exported (content enabled)"
      : "Exported (metadata only — content scrubbed)";

  const publicDetail = !publicExported
    ? "OTel sink is disabled or has no endpoint configured; zero traces leave the firm."
    : allowContent
      ? "Non-revoked public_side traces export with span content attributes enabled."
      : "Only non-revoked public_side traces leave the firm; prompts, completions, tool args, and URLs are scrubbed.";

  return [
    {
      classification: "public_side",
      label: "public_side",
      exported: publicExported,
      decision: publicDecision,
      actionLabel: publicActionLabel,
      detail: publicDetail,
    },
    {
      classification: "private_side",
      label: "private_side",
      exported: false,
      decision: "dropped",
      actionLabel: "Always dropped (fail-closed)",
      detail:
        "MNPI barrier — WallSideExportFilter unconditionally drops private_side traces.",
    },
    {
      classification: "above_the_wall",
      label: "above_the_wall",
      exported: false,
      decision: "dropped",
      actionLabel: "Always dropped (fail-closed)",
      detail:
        "Above-the-wall principals can see MNPI; traces never leave the firm.",
    },
    {
      classification: "unmarked",
      label: "unmarked",
      exported: false,
      decision: "dropped",
      actionLabel: "Always dropped (fail-closed)",
      detail:
        "Spans without an explicit context.wall_side=public_side mark are dropped.",
    },
    {
      classification: "revoked",
      label: "revoked",
      exported: false,
      decision: "dropped",
      actionLabel: "Always dropped (fail-closed)",
      detail: "Revoked-principal traces are marked restricted and dropped.",
    },
  ];
}

export function getAllowedCuratorWalls(
  me: PrincipalMeDTO | null | undefined,
): WallSide[] {
  if (!me) return ["public_side"];
  if (me.wall_side === "above_the_wall") {
    return ["public_side", "private_side", "above_the_wall"];
  }
  if (me.wall_side === "private_side") {
    return ["public_side", "private_side"];
  }
  return ["public_side"];
}

export function isWallAllowedForCaller(
  me: PrincipalMeDTO | null | undefined,
  wall: WallSide,
): boolean {
  return getAllowedCuratorWalls(me).includes(wall);
}

export function filterAllowedWalls(
  me: PrincipalMeDTO | null | undefined,
  walls: WallSide[],
): WallSide[] {
  const allowed = new Set(getAllowedCuratorWalls(me));
  const requested = new Set(walls);
  return CANONICAL_WALL_ORDER.filter((w) => allowed.has(w) && requested.has(w));
}

type ChangeSetClassifiable = {
  items?: ChangeItemDTO[];
  title?: string;
  kind?: string;
};

function classifyKnowledgeItem(item: ChangeItemDTO): ChangeSetTargetKind {
  const kindValue =
    (item.after?.knowledge_kind as string | undefined) ??
    (item.before?.knowledge_kind as string | undefined) ??
    "";
  if (kindValue === "skill_procedure") return "skill_procedure";
  if (kindValue === "data_access_guidance") return "data_access_guidance";
  if (kindValue === "domain_knowledge") return "domain_knowledge";

  const recordId = (item.record_id || "").toLowerCase();
  const label = (item.label || "").toLowerCase();
  if (recordId.startsWith("kf:skill-") || /skill\.md/i.test(label)) {
    return "skill_procedure";
  }
  if (recordId.startsWith("kf:dag-") || /data.?access/i.test(label)) {
    return "data_access_guidance";
  }
  if (
    recordId.startsWith("kf:dk-") ||
    recordId.startsWith("kf:domain-") ||
    /domain.?knowledge/i.test(label)
  ) {
    return "domain_knowledge";
  }
  return "domain_knowledge";
}

export function classifyChangeSetTargetKind(
  cs: ChangeSetClassifiable,
): ChangeSetTargetKind {
  const items = cs.items || [];
  if (items.length > 0) {
    const knowledgeItem = items.find((i) => i.record_type === "knowledge_item");
    if (knowledgeItem) {
      return classifyKnowledgeItem(knowledgeItem);
    }
    if (items.some((i) => i.record_type === "claim")) return "claim";
    if (items.some((i) => i.record_type === "skill_subscription")) {
      return "skill_subscription";
    }
    if (items.some((i) => i.record_type === "entity")) return "entity";
    if (items.some((i) => i.record_type === "topic")) return "topic";
    return "other";
  }

  const text = `${cs.title || ""} ${cs.kind || ""}`.toLowerCase();
  if (
    text.includes("skill.md") ||
    text.includes("skill_procedure") ||
    text.includes("kf:skill-")
  ) {
    return "skill_procedure";
  }
  if (
    text.includes("data_access_guidance") ||
    text.includes("data access") ||
    text.includes("kf:dag-")
  ) {
    return "data_access_guidance";
  }
  if (
    text.includes("domain_knowledge") ||
    text.includes("domain knowledge") ||
    text.includes("kf:dk-") ||
    text.includes("kf:domain-")
  ) {
    return "domain_knowledge";
  }
  if (text.includes("claim")) return "claim";
  if (text.includes("subscription")) return "skill_subscription";
  return "other";
}

export function filterChangeSetsByTargetKind<T extends ChangeSetClassifiable>(
  changeSets: T[],
  filter: ChangeSetTargetFilter,
): T[] {
  if (filter === "all") return changeSets;
  if (filter === "other") {
    return changeSets.filter((cs) => {
      const k = classifyChangeSetTargetKind(cs);
      return (
        k === "skill_subscription" ||
        k === "entity" ||
        k === "topic" ||
        k === "other"
      );
    });
  }
  return changeSets.filter((cs) => classifyChangeSetTargetKind(cs) === filter);
}

const WALL_PRECEDENCE: Record<string, number> = {
  public_side: 1,
  private_side: 2,
  above_the_wall: 3,
};

export function getChangeSetWallSide(
  cs: Pick<ChangeSetDTO | ChangeSetSummaryDTO, "items">,
): WallSide | null {
  const items = cs.items || [];
  if (items.length === 0) return null;

  let highest: WallSide | null = null;
  let highestRank = 0;

  for (const item of items) {
    const candidates = [item.wall_side_after, item.wall_side_before];
    for (const c of candidates) {
      if (
        c === "public_side" ||
        c === "private_side" ||
        c === "above_the_wall"
      ) {
        const rank = WALL_PRECEDENCE[c];
        if (rank > highestRank) {
          highestRank = rank;
          highest = c;
        }
      }
    }
  }
  return highest;
}

export function formatShortTraceId(traceId: string | null | undefined): string {
  if (!traceId) return "";
  const trimmed = traceId.trim();
  if (!trimmed) return "";
  if (trimmed.length <= 16) return trimmed;
  return `${trimmed.slice(0, 12)}…${trimmed.slice(-4)}`;
}

export function getNuggetKindMeta(kind: NuggetKind): BadgeStyleSpec {
  switch (kind) {
    case "correction":
      return {
        label: "Correction",
        className: "border-[#F59E0B]/35 bg-[#2A1E08] text-[#FCD34D]",
      };
    case "schema_drift":
      return {
        label: "Schema Drift",
        className: "border-[#38BDF8]/35 bg-[#0C2233] text-[#7DD3FC]",
      };
    case "nuance":
      return {
        label: "Nuance",
        className: "border-[#A78BFA]/35 bg-[#1E1633] text-[#C4B5FD]",
      };
    case "conflict":
      return {
        label: "Conflict",
        className: "border-[#F43F5E]/40 bg-[#2A1219] text-[#FDA4AF]",
      };
    case "workflow_pattern":
      return {
        label: "Workflow Pattern",
        className: "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]",
      };
  }
}

export function getNuggetStatusMeta(status: NuggetStatus): BadgeStyleSpec {
  switch (status) {
    case "ingested":
      return {
        label: "Ingested",
        className: "border-white/[0.14] bg-[#18181B] text-[#E4E4E7]",
      };
    case "proposed":
      return {
        label: "Proposed",
        className: "border-[#F59E0B]/35 bg-[#2A1E08] text-[#FCD34D]",
      };
    case "ratified":
      return {
        label: "Ratified",
        className: "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]",
      };
    case "rejected":
      return {
        label: "Rejected",
        className: "border-[#F43F5E]/40 bg-[#2A1219] text-[#FDA4AF]",
      };
    case "archived":
      return {
        label: "Archived",
        className: "border-white/[0.1] bg-[#111113] text-[#A1A1AA]",
      };
  }
}

export function getSourcePlatformLabel(
  platform: TraceSourcePlatform | string | null | undefined,
): string {
  switch (platform) {
    case "langsmith":
      return "LangSmith";
    case "langfuse":
      return "Langfuse";
    case "phoenix":
      return "Arize Phoenix";
    case "braintrust":
      return "Braintrust";
    case "datadog":
      return "Datadog";
    case "otel":
      return "OpenTelemetry";
    case "local_harness":
      return "Local Harness";
    case "manual":
      return "Manual";
    case "other":
      return "Other";
    default:
      return platform ? String(platform) : "Unknown";
  }
}

export function getTargetKindLabel(kind: ChangeSetTargetKind): string {
  switch (kind) {
    case "skill_procedure":
      return "SKILL.md";
    case "data_access_guidance":
      return "Data Access Guidance";
    case "domain_knowledge":
      return "Domain Knowledge";
    case "claim":
      return "Claim";
    case "skill_subscription":
      return "Skill Pin";
    case "entity":
      return "Entity";
    case "topic":
      return "Topic";
    case "other":
      return "Other";
  }
}
