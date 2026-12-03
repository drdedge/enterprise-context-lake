import type {
  WallSide,
  WallSideName,
  WikiPageDTO,
  AdapterConfigDTO,
  AgentChatResponseDTO,
  ApiErrorBody,
  AuthContextState,
  ChangeSetDTO,
  ChangeSetSummaryDTO,
  ClaimDTO,
  CompareMemoryResponseDTO,
  ConflictSetDTO,
  CuratorConfigPatchDTO,
  CuratorConfigResponseDTO,
  CuratorPatchDTO,
  CuratorRunRequestDTO,
  CuratorRunResponseDTO,
  CuratorStatusResponseDTO,
  DiffDTO,
  EntitiesResponseDTO,
  EntityDetailDTO,
  GraphDirection,
  GraphLens,
  GraphResponseDTO,
  HealthDTO,
  HistoryDTO,
  ImpactResponseDTO,
  KnowledgeNuggetCreateInputDTO,
  MemoryDTO,
  MemoryNotesResponseDTO,
  NuggetDetailResponseDTO,
  NuggetIngestResponseDTO,
  NuggetKind,
  NuggetListResponseDTO,
  NuggetProposeResponseDTO,
  NuggetStatus,
  NuggetTriageAction,
  NuggetTriageResponseDTO,
  PersonaDTO,
  PrincipalMeDTO,
  PromoteMemoryResponseDTO,
  SearchResponseDTO,
  ApprovalAgentBoundsDTO,
  ApprovalAgentRunResultDTO,
  ApprovalAgentStatusDTO,
  SkillBundleDTO,
  SkillChangesFeedDTO,
  SkillContextPackDTO,
  SkillDetailDTO,
  SkillMutationResponseDTO,
  SkillSubscriptionInputDTO,
  SkillSubscriptionProposalDTO,
  SkillSummaryDTO,
  StreamResponseDTO,
  TopicDTO,
  TopicsResponseDTO,
  TraceSourcePlatform,
  UploadResponseDTO,
  WatchlistResponseDTO,
} from "../types/api";
import { sanitizeDownloadFilename } from "../utils/skillBundle";

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

function buildHeaders(
  auth: AuthContextState,
  extra?: Record<string, string>,
): HeadersInit {
  const headers: Record<string, string> = {
    "X-Mock-User": auth.userId,
    "X-Mock-Actor-Mode": auth.actorMode,
    "X-Mock-Channel-Mode": auth.channelMode,
    "X-Mock-Groups-Overage": auth.groupsOverage ? "true" : "false",
    ...extra,
  };
  return headers;
}

function buildQuery(
  params: Record<string, string | number | boolean | undefined | null>,
): string {
  const search = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") {
      search.set(k, String(v));
    }
  }
  const qs = search.toString();
  return qs ? `?${qs}` : "";
}

function formatApiErrorDetail(detail: unknown): string | null {
  if (typeof detail === "string") {
    const trimmed = detail.trim();
    return trimmed || null;
  }
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") return item.trim();
        if (item && typeof item === "object") {
          const obj = item as { loc?: unknown; msg?: unknown; message?: unknown };
          const msg =
            typeof obj.msg === "string"
              ? obj.msg.trim()
              : typeof obj.message === "string"
                ? obj.message.trim()
                : "";
          const loc = Array.isArray(obj.loc)
            ? obj.loc
                .filter((seg) => typeof seg === "string" || typeof seg === "number")
                .join(".")
            : "";
          if (loc && msg) return `${loc}: ${msg}`;
          if (msg) return msg;
          if (loc) return loc;
        }
        return "";
      })
      .filter(Boolean);
    return parts.length > 0 ? parts.join("; ") : null;
  }
  if (detail && typeof detail === "object") {
    const obj = detail as { message?: unknown; msg?: unknown };
    if (typeof obj.message === "string" && obj.message.trim()) {
      return obj.message.trim();
    }
    if (typeof obj.msg === "string" && obj.msg.trim()) {
      return obj.msg.trim();
    }
  }
  return null;
}

async function extractApiError(response: Response): Promise<ApiError> {
  let code = "http_error";
  let message = `HTTP ${response.status}`;
  try {
    const raw: unknown = await response.json();
    if (raw && typeof raw === "object" && !Array.isArray(raw)) {
      const body = raw as ApiErrorBody;
      const errObj =
        body.error && typeof body.error === "object" && !Array.isArray(body.error)
          ? (body.error as { code?: unknown; message?: unknown })
          : null;
      if (errObj && typeof errObj.code === "string" && errObj.code.trim()) {
        code = errObj.code.trim();
      }
      const errMessage =
        errObj && typeof errObj.message === "string" && errObj.message.trim()
          ? errObj.message.trim()
          : null;
      message = errMessage || formatApiErrorDetail(body.detail) || message;
    }
  } catch {
    // Ignore non-JSON error body
  }
  return new ApiError(response.status, code, message);
}

async function requestJson<T>(
  path: string,
  auth: AuthContextState,
  init?: RequestInit & { extraHeaders?: Record<string, string>; allow202?: boolean },
): Promise<T> {
  const isFormData = init?.body instanceof FormData;
  const headers = buildHeaders(auth, {
    ...(isFormData ? {} : { "Content-Type": "application/json" }),
    ...(init?.extraHeaders || {}),
  });

  const response = await fetch(path, {
    ...init,
    headers,
  });

  if (!response.ok) {
    throw await extractApiError(response);
  }

  const body = (await response.json()) as T;
  if (response.status === 202 && !init?.allow202) {
    const raw = body as { pending_approval?: { message?: unknown; change_id?: unknown } | boolean; change_id?: unknown };
    const pending = raw.pending_approval;
    if (pending) {
      const pendingMsg =
        typeof pending === "object" &&
        pending !== null &&
        typeof pending.message === "string" &&
        pending.message.trim()
          ? pending.message
          : null;
      const pendingId =
        typeof pending === "object" &&
        pending !== null &&
        typeof pending.change_id === "string"
          ? pending.change_id
          : typeof raw.change_id === "string"
            ? raw.change_id
            : "";
      const msg = pendingMsg || `Sent for approval as ${pendingId}`;
      // The write was filed as a proposed change set that needs approval (ADR-007).
      throw new ApiError(202, "pending_approval", msg.trim());
    }
  }
  return body;
}

export function isPendingApproval(err: unknown): err is ApiError {
  return err instanceof ApiError && err.code === "pending_approval";
}

export const api = {
  getHealth(auth: AuthContextState): Promise<HealthDTO> {
    return requestJson<HealthDTO>("/healthz", auth);
  },

  getMe(auth: AuthContextState): Promise<PrincipalMeDTO> {
    return requestJson<PrincipalMeDTO>("/api/v1/me", auth);
  },

  getPersonas(auth: AuthContextState): Promise<{ personas: PersonaDTO[] }> {
    return requestJson<{ personas: PersonaDTO[] }>("/api/v1/personas", auth);
  },

  getAdapterConfig(auth: AuthContextState): Promise<AdapterConfigDTO> {
    return requestJson<AdapterConfigDTO>("/api/v1/config/adapters", auth);
  },

  updateAdapterConfig(
    auth: AuthContextState,
    payload: Partial<Pick<AdapterConfigDTO, "store" | "retrieval" | "llm_mode">>,
  ): Promise<AdapterConfigDTO> {
    return requestJson<AdapterConfigDTO>("/api/v1/config/adapters", auth, {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  getStream(
    auth: AuthContextState,
    params: {
      topic?: string;
      entity_type?: string;
      conflicts_only?: boolean;
      as_of?: string;
      recorded_as_of?: string;
      limit?: number;
      offset?: number;
    } = {},
  ): Promise<StreamResponseDTO> {
    return requestJson<StreamResponseDTO>(
      `/api/v1/stream${buildQuery(params)}`,
      auth,
    );
  },

  getEntities(
    auth: AuthContextState,
    params: {
      entity_type?: string;
      topic?: string;
      domain_nature?: string;
      modality?: string;
      epistemic_temporal?: string;
      ingestion_channel?: string;
      q?: string;
      as_of?: string;
      recorded_as_of?: string;
      limit?: number;
      offset?: number;
    } = {},
  ): Promise<EntitiesResponseDTO> {
    return requestJson<EntitiesResponseDTO>(
      `/api/v1/entities${buildQuery(params)}`,
      auth,
    );
  },

  getEntityDetail(
    auth: AuthContextState,
    idOrKey: string,
    params: { as_of?: string; recorded_as_of?: string } = {},
  ): Promise<EntityDetailDTO> {
    return requestJson<EntityDetailDTO>(
      `/api/v1/entities/${encodeURIComponent(idOrKey)}${buildQuery(params)}`,
      auth,
    );
  },

  search(
    auth: AuthContextState,
    params: {
      q: string;
      entity_type?: string;
      topic?: string;
      domain_nature?: string;
      modality?: string;
      epistemic_temporal?: string;
      as_of?: string;
      recorded_as_of?: string;
      limit?: number;
    },
  ): Promise<SearchResponseDTO> {
    return requestJson<SearchResponseDTO>(
      `/api/v1/search${buildQuery(params)}`,
      auth,
    );
  },

  getTopics(
    auth: AuthContextState,
    params: {
      include_archived?: boolean;
      as_of?: string;
      recorded_as_of?: string;
    } = {},
  ): Promise<TopicsResponseDTO> {
    return requestJson<TopicsResponseDTO>(
      `/api/v1/topics${buildQuery(params)}`,
      auth,
    );
  },

  createTopic(
    auth: AuthContextState,
    payload: {
      slug: string;
      pref_label: string;
      alt_labels?: string[];
      broader_topic_id?: string | null;
      related_topic_ids?: string[];
      topic_kind?: string;
      owner_group?: string;
    },
  ): Promise<{ topic: TopicDTO; data_epoch: number }> {
    return requestJson<{ topic: TopicDTO; data_epoch: number }>(
      "/api/v1/topics",
      auth,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    );
  },

  updateTopic(
    auth: AuthContextState,
    topicId: string,
    payload: {
      pref_label?: string;
      alt_labels?: string[];
      broader_topic_id?: string | null;
      merged_into_topic_id?: string | null;
      status?: "active" | "proposed" | "merged" | "archived";
    },
  ): Promise<{ topic: TopicDTO; data_epoch: number }> {
    return requestJson<{ topic: TopicDTO; data_epoch: number }>(
      `/api/v1/topics/${encodeURIComponent(topicId)}`,
      auth,
      {
        method: "PATCH",
        body: JSON.stringify(payload),
      },
    );
  },

  getGraph(
    auth: AuthContextState,
    params: {
      lens: GraphLens;
      focus_id?: string;
      hops?: number;
      direction?: GraphDirection;
      q?: string;
      topic?: string;
      as_of?: string;
      recorded_as_of?: string;
    },
  ): Promise<GraphResponseDTO> {
    return requestJson<GraphResponseDTO>(
      `/api/v1/graph${buildQuery(params)}`,
      auth,
    );
  },

  getImpact(
    auth: AuthContextState,
    nodeId: string,
    params: {
      max_depth?: number;
      as_of?: string;
      recorded_as_of?: string;
    } = {},
  ): Promise<ImpactResponseDTO> {
    return requestJson<ImpactResponseDTO>(
      `/api/v1/map/impact/${encodeURIComponent(nodeId)}${buildQuery(params)}`,
      auth,
    );
  },

  getConflicts(
    auth: AuthContextState,
    params: { status?: "open" | "resolved" | "all"; subject_id?: string } = {},
  ): Promise<{ conflicts: ConflictSetDTO[] }> {
    return requestJson<{ conflicts: ConflictSetDTO[] }>(
      `/api/v1/conflicts${buildQuery(params)}`,
      auth,
    );
  },

  getConflictBlastRadius(
    auth: AuthContextState,
    conflictSetId: string,
    params: { as_of?: string; recorded_as_of?: string } = {},
  ): Promise<ImpactResponseDTO> {
    return requestJson<ImpactResponseDTO>(
      `/api/v1/conflicts/${encodeURIComponent(conflictSetId)}/blast-radius${buildQuery(params)}`,
      auth,
    );
  },

  resolveConflict(
    auth: AuthContextState,
    conflictSetId: string,
    payload: {
      winning_claim_id?: string;
      replacement_object_value?: string;
      valid_from?: string;
      close_prior_valid_to?: string;
      rationale: string;
      expected_data_epoch?: number;
    },
  ): Promise<{
    conflict: ConflictSetDTO;
    approved_claim: ClaimDTO;
    affected_skills: unknown[];
    snapshot_scheduled: boolean;
    data_epoch: number;
  }> {
    return requestJson(
      `/api/v1/conflicts/${encodeURIComponent(conflictSetId)}/resolve`,
      auth,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    );
  },

  createClaim(
    auth: AuthContextState,
    payload: {
      subject_canonical_key: string;
      predicate: string;
      object_value: string;
      object_entity_id?: string | null;
      context_purpose?: string;
      scope_type: string;
      scope_id: string;
      channel?: "fact" | "directive";
      epistemic_status: string;
      kind?: string;
      is_mandatory?: boolean;
      facets?: Record<string, unknown>;
      source_system: string;
      evidence_uri?: string | null;
      evidence_acl_groups?: string[];
      valid_from?: string;
      valid_to?: string | null;
      force_supersede?: boolean;
      expected_data_epoch?: number;
    },
  ): Promise<{
    claim: ClaimDTO;
    conflict_detected: boolean;
    conflict_set_id?: string | null;
    data_epoch: number;
  }> {
    return requestJson("/api/v1/claims", auth, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  patchClaim(
    auth: AuthContextState,
    claimId: string,
    payload: {
      object_value?: string;
      epistemic_status?: string;
      valid_from?: string;
      valid_to?: string | null;
      rationale?: string;
      force_supersede?: boolean;
      expected_data_epoch?: number;
    },
  ): Promise<{
    claim: ClaimDTO;
    superseded_claim_id?: string | null;
    snapshot_scheduled?: boolean;
    data_epoch: number;
  }> {
    return requestJson(`/api/v1/claims/${encodeURIComponent(claimId)}`, auth, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
  },

  getMemoryNotes(
    auth: AuthContextState,
    skillId?: string,
  ): Promise<MemoryNotesResponseDTO> {
    return requestJson<MemoryNotesResponseDTO>(
      `/api/v1/memory/notes${buildQuery({ skill_id: skillId })}`,
      auth,
    );
  },

  createMemoryNote(
    auth: AuthContextState,
    payload: {
      scope_type: "user" | "user_x_skill";
      skill_id?: string | null;
      key: string;
      content: string;
      tags?: string[];
      linked_entity_ids?: string[];
      linked_topic_ids?: string[];
    },
  ): Promise<{ memory: MemoryDTO }> {
    return requestJson<{ memory: MemoryDTO }>("/api/v1/memory/notes", auth, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  updateMemoryNote(
    auth: AuthContextState,
    memoryId: string,
    payload: {
      scope_type?: "user" | "user_x_skill";
      skill_id?: string | null;
      key?: string;
      content?: string;
      tags?: string[];
      linked_entity_ids?: string[];
      linked_topic_ids?: string[];
    },
  ): Promise<{ memory: MemoryDTO }> {
    return requestJson<{ memory: MemoryDTO }>(
      `/api/v1/memory/notes/${encodeURIComponent(memoryId)}`,
      auth,
      {
        method: "PUT",
        body: JSON.stringify(payload),
      },
    );
  },

  deleteMemoryNote(
    auth: AuthContextState,
    memoryId: string,
  ): Promise<{ deleted: boolean }> {
    return requestJson<{ deleted: boolean }>(
      `/api/v1/memory/notes/${encodeURIComponent(memoryId)}`,
      auth,
      { method: "DELETE" },
    );
  },

  compareMemoryNote(
    auth: AuthContextState,
    memoryId: string,
    asOf?: string,
  ): Promise<CompareMemoryResponseDTO> {
    return requestJson<CompareMemoryResponseDTO>(
      `/api/v1/memory/notes/${encodeURIComponent(memoryId)}/compare`,
      auth,
      {
        method: "POST",
        body: JSON.stringify(asOf ? { as_of: asOf } : {}),
      },
    );
  },

  promoteMemoryNote(
    auth: AuthContextState,
    memoryId: string,
    payload: {
      subject_canonical_key: string;
      predicate?: string;
      rationale?: string;
    },
  ): Promise<PromoteMemoryResponseDTO> {
    return requestJson<PromoteMemoryResponseDTO>(
      `/api/v1/memory/notes/${encodeURIComponent(memoryId)}/promote`,
      auth,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    );
  },

  getWatchlist(auth: AuthContextState): Promise<WatchlistResponseDTO> {
    return requestJson<WatchlistResponseDTO>("/api/v1/memory/watchlist", auth);
  },

  updateWatchlist(
    auth: AuthContextState,
    payload: {
      entity_ids: string[];
      topic_ids: string[];
      source_ids: string[];
    },
  ): Promise<WatchlistResponseDTO> {
    return requestJson<WatchlistResponseDTO>("/api/v1/memory/watchlist", auth, {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  uploadFile(
    auth: AuthContextState,
    payload: {
      file: File;
      subject_canonical_key?: string;
      topic_slug?: string;
      wall_side?: string;
      evidence_acl_groups?: string[];
      notes?: string;
    },
  ): Promise<UploadResponseDTO> {
    const form = new FormData();
    form.append("file", payload.file);
    if (payload.subject_canonical_key) {
      form.append("subject_canonical_key", payload.subject_canonical_key);
    }
    if (payload.topic_slug) {
      form.append("topic_slug", payload.topic_slug);
    }
    if (payload.wall_side) {
      form.append("wall_side", payload.wall_side);
    }
    if (payload.evidence_acl_groups && payload.evidence_acl_groups.length > 0) {
      form.append("evidence_acl_groups", payload.evidence_acl_groups.join(","));
    }
    if (payload.notes) {
      form.append("notes", payload.notes);
    }
    return requestJson<UploadResponseDTO>("/api/v1/uploads", auth, {
      method: "POST",
      body: form,
    });
  },

  getInbox(
    auth: AuthContextState,
  ): Promise<{ items: ClaimDTO[]; total?: number }> {
    return requestJson<{ items: ClaimDTO[]; total?: number }>(
      "/api/v1/inbox",
      auth,
    );
  },

  approveInboxClaim(
    auth: AuthContextState,
    claimId: string,
    payload: { rationale?: string; expected_data_epoch?: number } = {},
  ): Promise<{ claim: ClaimDTO; data_epoch: number }> {
    return requestJson<{ claim: ClaimDTO; data_epoch: number }>(
      `/api/v1/inbox/${encodeURIComponent(claimId)}/approve`,
      auth,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    );
  },

  rejectInboxClaim(
    auth: AuthContextState,
    claimId: string,
    payload: { rationale?: string; expected_data_epoch?: number } = {},
  ): Promise<{ claim: ClaimDTO; data_epoch: number }> {
    return requestJson<{ claim: ClaimDTO; data_epoch: number }>(
      `/api/v1/inbox/${encodeURIComponent(claimId)}/reject`,
      auth,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    );
  },

  chatWithAgent(
    auth: AuthContextState,
    payload: {
      message: string;
      viewport: {
        lens?: string;
        visible_entity_ids: string[];
        selected_entity_id?: string | null;
        active_filters?: Record<string, unknown>;
        as_of?: string;
        recorded_as_of?: string;
      };
    },
  ): Promise<AgentChatResponseDTO> {
    return requestJson<AgentChatResponseDTO>("/api/v1/agent/chat", auth, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
};

// ---------------------------------------------------------------------------
// Version control (ADR-007): history, redline diffs, change sets
// ---------------------------------------------------------------------------

const enc = encodeURIComponent;

export const versionsApi = {
  history(auth: AuthContextState, recordType: string, recordId: string): Promise<HistoryDTO> {
    return requestJson<HistoryDTO>(`/api/v1/history/${enc(recordType)}/${enc(recordId)}`, auth);
  },

  diff(
    auth: AuthContextState,
    recordType: string,
    recordId: string,
    from?: number,
    to?: number,
  ): Promise<DiffDTO> {
    return requestJson<DiffDTO>(
      `/api/v1/history/${enc(recordType)}/${enc(recordId)}/diff${buildQuery({ from, to })}`,
      auth,
    );
  },

  claimSlots(
    auth: AuthContextState,
    subjectId: string,
  ): Promise<{ slots: { record_id: string; label: string; version_no: number }[] }> {
    return requestJson(`/api/v1/history/claim-slots/${enc(subjectId)}`, auth);
  },

  listChangeSets(
    auth: AuthContextState,
    params: {
      status?: string | string[];
      include_direct?: boolean;
      limit?: number;
    } = {},
  ): Promise<{ change_sets: ChangeSetSummaryDTO[] }> {
    const statusParam = Array.isArray(params.status)
      ? params.status.join(",")
      : params.status;
    return requestJson<{ change_sets: ChangeSetSummaryDTO[] }>(
      `/api/v1/change-sets${buildQuery({
        status: statusParam,
        include_direct: params.include_direct,
        limit: params.limit,
      })}`,
      auth,
    );
  },

  async getChangeSet(auth: AuthContextState, changeId: string): Promise<ChangeSetDTO> {
    const res = await requestJson<{ change_set: ChangeSetDTO }>(`/api/v1/change-sets/${enc(changeId)}`, auth);
    return res.change_set;
  },

  async approve(auth: AuthContextState, changeId: string, comment = ""): Promise<ChangeSetDTO> {
    const res = await requestJson<{ change_set: ChangeSetDTO }>(`/api/v1/change-sets/${enc(changeId)}/approve`, auth, {
      method: "POST",
      body: JSON.stringify({ comment }),
      extraHeaders: { "X-Change-Source": "ui" },
    });
    return res.change_set;
  },

  async reject(auth: AuthContextState, changeId: string, comment = ""): Promise<ChangeSetDTO> {
    const res = await requestJson<{ change_set: ChangeSetDTO }>(`/api/v1/change-sets/${enc(changeId)}/reject`, auth, {
      method: "POST",
      body: JSON.stringify({ comment }),
      extraHeaders: { "X-Change-Source": "ui" },
    });
    return res.change_set;
  },

  async revert(auth: AuthContextState, changeId: string, reason = ""): Promise<ChangeSetDTO> {
    const res = await requestJson<{ change_set: ChangeSetDTO }>(`/api/v1/change-sets/${enc(changeId)}/revert`, auth, {
      method: "POST",
      body: JSON.stringify({ reason }),
      extraHeaders: { "X-Change-Source": "ui" },
    });
    return res.change_set;
  },
};

// ---------------------------------------------------------------------------
// Entity pages (ADR-009)
// ---------------------------------------------------------------------------

export const wikiApi = {
  async page(auth: AuthContextState, key: string, side?: WallSideName): Promise<WikiPageDTO> {
    const res = await requestJson<{ page: WikiPageDTO }>(
      `/api/v1/wiki/pages/${encodeURIComponent(key)}${buildQuery({ side })}`,
      auth,
    );
    return res.page;
  },
};

// ---------------------------------------------------------------------------
// Skill Context Subscriptions, Live Pull & Bounded Approval Agent (ADR-010)
// ---------------------------------------------------------------------------

export const skillsApi = {
  listSkills(auth: AuthContextState): Promise<{ skills: SkillSummaryDTO[]; total: number }> {
    return requestJson<{ skills: SkillSummaryDTO[]; total: number }>("/api/v1/skills", auth);
  },

  getSkill(auth: AuthContextState, skillId: string): Promise<SkillDetailDTO> {
    return requestJson<SkillDetailDTO>(`/api/v1/skills/${enc(skillId)}`, auth);
  },

  pullContext(
    auth: AuthContextState,
    skillId: string,
    params: {
      as_of?: string;
      recorded_as_of?: string;
      channel?: "dev" | "staging" | "production";
      include_skill_md?: boolean;
    } = {},
  ): Promise<SkillContextPackDTO> {
    return requestJson<SkillContextPackDTO>(
      `/api/v1/skills/${enc(skillId)}/context${buildQuery(params)}`,
      auth,
    );
  },

  getChanges(
    auth: AuthContextState,
    skillId: string,
    params: { since_cursor?: string; since_epoch?: number; limit?: number } = {},
  ): Promise<SkillChangesFeedDTO> {
    return requestJson<SkillChangesFeedDTO>(
      `/api/v1/skills/${enc(skillId)}/changes${buildQuery(params)}`,
      auth,
    );
  },

  subscribe(
    auth: AuthContextState,
    skillId: string,
    payload: SkillSubscriptionInputDTO,
    source: "ui" | "skill" | "api" = "ui",
  ): Promise<SkillMutationResponseDTO> {
    return requestJson<SkillMutationResponseDTO>(
      `/api/v1/skills/${enc(skillId)}/subscriptions`,
      auth,
      {
        method: "POST",
        body: JSON.stringify(payload),
        extraHeaders: { "X-Change-Source": source },
        allow202: true,
      },
    );
  },

  unsubscribe(
    auth: AuthContextState,
    skillId: string,
    subscriptionId: string,
    rationale = "",
    source: "ui" | "skill" | "api" = "ui",
  ): Promise<SkillMutationResponseDTO> {
    return requestJson<SkillMutationResponseDTO>(
      `/api/v1/skills/${enc(skillId)}/subscriptions/${enc(subscriptionId)}${buildQuery({ rationale })}`,
      auth,
      {
        method: "DELETE",
        extraHeaders: { "X-Change-Source": source },
        allow202: true,
      },
    );
  },

  listProposals(
    auth: AuthContextState,
    skillId?: string,
  ): Promise<{ proposals: SkillSubscriptionProposalDTO[]; total: number }> {
    return requestJson<{ proposals: SkillSubscriptionProposalDTO[]; total: number }>(
      `/api/v1/skills/proposals${buildQuery({ skill_id: skillId })}`,
      auth,
    );
  },

  getApprovalAgent(auth: AuthContextState): Promise<ApprovalAgentStatusDTO> {
    return requestJson<ApprovalAgentStatusDTO>("/api/v1/skills/approval-agent", auth);
  },

  runApprovalAgent(
    auth: AuthContextState,
    payload: { dry_run?: boolean; reset_cursor?: boolean; include_open_backlog?: boolean } = {},
  ): Promise<ApprovalAgentRunResultDTO> {
    return requestJson<ApprovalAgentRunResultDTO>("/api/v1/skills/approval-agent/run", auth, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  updateApprovalAgentBounds(
    auth: AuthContextState,
    patch: Partial<ApprovalAgentBoundsDTO>,
  ): Promise<{ bounds: ApprovalAgentBoundsDTO; agent_id: string }> {
    return requestJson<{ bounds: ApprovalAgentBoundsDTO; agent_id: string }>(
      "/api/v1/skills/approval-agent/bounds",
      auth,
      {
        method: "PUT",
        body: JSON.stringify(patch),
      },
    );
  },

  getBundle(auth: AuthContextState, skillId: string): Promise<SkillBundleDTO> {
    return requestJson<SkillBundleDTO>(
      `/api/v1/skills/${enc(skillId)}/bundle?format=json`,
      auth,
    );
  },

  getBundleZipUrl(skillId: string): string {
    return `/api/v1/skills/${enc(skillId)}/bundle?format=zip`;
  },

  async downloadBundleZip(
    auth: AuthContextState,
    skillId: string,
  ): Promise<{ blob: Blob; filename: string }> {
    const url = `/api/v1/skills/${enc(skillId)}/bundle?format=zip`;
    const response = await fetch(url, {
      method: "GET",
      headers: buildHeaders(auth, { Accept: "application/zip" }),
    });
    if (!response.ok) {
      throw await extractApiError(response);
    }
    const blob = await response.blob();
    const fallback = sanitizeDownloadFilename(`${skillId}-skill`, "zip");
    const filename = parseSafeZipFilename(
      response.headers.get("content-disposition"),
      fallback,
    );
    return { blob, filename };
  },
};

function parseSafeZipFilename(header: string | null, fallback: string): string {
  if (!header) return fallback;
  let extracted = "";
  const utf8Match = header.match(/filename\*=UTF-8''([^;\s]+)/i);
  if (utf8Match?.[1]) {
    try {
      extracted = decodeURIComponent(utf8Match[1]);
    } catch {
      extracted = utf8Match[1];
    }
  } else {
    const plainMatch = header.match(/filename="?([^";\r\n]+)"?/i);
    extracted = plainMatch?.[1]?.trim() || "";
  }
  if (!extracted) return fallback;
  // Strip any directory segments before sanitizing stem; always enforce .zip extension
  const basename = extracted.split(/[\\/]/).pop()?.trim() || "";
  if (!basename || basename === "." || basename === "..") return fallback;
  const stem = basename.replace(/\.zip$/i, "").trim();
  if (!stem || stem === "." || stem === "..") return fallback;
  return sanitizeDownloadFilename(stem, "zip");
}

// ---------------------------------------------------------------------------
// BYO-Traces Knowledge Nuggets (Item 1)
// ---------------------------------------------------------------------------

export const nuggetsApi = {
  listNuggets(
    auth: AuthContextState,
    params: {
      status?: NuggetStatus | string;
      kind?: NuggetKind | string;
      skill_id?: string;
      knowledge_item_id?: string;
      source_platform?: TraceSourcePlatform | string;
      wall_side?: WallSide | string;
      limit?: number;
    } = {},
  ): Promise<NuggetListResponseDTO> {
    return requestJson<NuggetListResponseDTO>(
      `/api/v1/knowledge/nuggets${buildQuery(params)}`,
      auth,
    );
  },

  ingestNugget(
    auth: AuthContextState,
    payload: KnowledgeNuggetCreateInputDTO,
  ): Promise<NuggetIngestResponseDTO> {
    return requestJson<NuggetIngestResponseDTO>(
      "/api/v1/knowledge/nuggets",
      auth,
      {
        method: "POST",
        body: JSON.stringify(payload),
        extraHeaders: { "X-Change-Source": "ui" },
      },
    );
  },

  getNugget(
    auth: AuthContextState,
    nuggetId: string,
  ): Promise<NuggetDetailResponseDTO> {
    return requestJson<NuggetDetailResponseDTO>(
      `/api/v1/knowledge/nuggets/${enc(nuggetId)}`,
      auth,
    );
  },

  proposeNugget(
    auth: AuthContextState,
    nuggetId: string,
  ): Promise<NuggetProposeResponseDTO> {
    return requestJson<NuggetProposeResponseDTO>(
      `/api/v1/knowledge/nuggets/${enc(nuggetId)}/propose`,
      auth,
      {
        method: "POST",
        body: JSON.stringify({}),
        extraHeaders: { "X-Change-Source": "ui" },
      },
    );
  },

  triageNugget(
    auth: AuthContextState,
    nuggetId: string,
    payload: { action: NuggetTriageAction; comment?: string },
  ): Promise<NuggetTriageResponseDTO> {
    return requestJson<NuggetTriageResponseDTO>(
      `/api/v1/knowledge/nuggets/${enc(nuggetId)}/triage`,
      auth,
      {
        method: "POST",
        body: JSON.stringify({
          action: payload.action,
          comment: payload.comment ?? "",
        }),
        extraHeaders: { "X-Change-Source": "ui" },
      },
    );
  },
};

// ---------------------------------------------------------------------------
// Curator Profile, Scheduler & Fail-Closed OTel Sink (Item 3)
// ---------------------------------------------------------------------------

export const curatorApi = {
  getConfig(auth: AuthContextState): Promise<CuratorConfigResponseDTO> {
    return requestJson<CuratorConfigResponseDTO>("/api/v1/curator/config", auth);
  },

  updateConfig(
    auth: AuthContextState,
    patch: CuratorConfigPatchDTO,
  ): Promise<CuratorConfigResponseDTO> {
    return requestJson<CuratorConfigResponseDTO>("/api/v1/curator/config", auth, {
      method: "PUT",
      body: JSON.stringify(patch),
    });
  },

  getStatus(auth: AuthContextState): Promise<CuratorStatusResponseDTO> {
    return requestJson<CuratorStatusResponseDTO>("/api/v1/curator/status", auth);
  },

  runCurator(
    auth: AuthContextState,
    payload: CuratorRunRequestDTO = {},
  ): Promise<CuratorRunResponseDTO> {
    return requestJson<CuratorRunResponseDTO>("/api/v1/curator/run", auth, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  listPatches(
    auth: AuthContextState,
    status?: string,
  ): Promise<{ patches: CuratorPatchDTO[] }> {
    return requestJson<{ patches: CuratorPatchDTO[] }>(
      `/api/v1/curator/patches${buildQuery({ status })}`,
      auth,
    );
  },
};

