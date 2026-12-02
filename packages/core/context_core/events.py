"""SEP-3415-Aligned Domain Event Contract, Pointer-Only Payloads, Cursors & In-Memory EventLog (ADR-010).

Keeps the core event model decoupled from experimental MCP extension SDKs while matching the
exact wire semantics of SEP-3415 (`io.modelcontextprotocol/events`):
- Deterministic upstream `eventId` so poll, push, and webhook deliveries deduplicate cleanly.
- Opaque string `cursor` (`evt:<epoch>:<seq>`) with exact `truncated` detection.
- Strict separation between server-side ACL/routing envelopes (`LakeEventEnvelope`) and
  pointer-only wire payloads (`payloadSchema`) so MNPI values and untrusted prose never ride
  on event notifications.
- Canonical event catalog with JSON Schema `inputSchema` + `payloadSchema` ready for
  `fastmcp-events` (`EventsExtension`) and bounded approval agents.
"""

from __future__ import annotations

import hashlib
import threading
from collections import deque
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from context_core.compression import format_utc, utc_now
from context_core.models import WallSide

EVENT_SKILL_CONTEXT_CHANGED = "lake.skill_context.changed"
EVENT_PROPOSAL_CREATED = "lake.proposal.created"
EVENT_CONFLICT_OPENED = "lake.conflict.opened"

LakeEventName = Literal[
    "lake.skill_context.changed",
    "lake.proposal.created",
    "lake.conflict.opened",
]

ALL_LAKE_EVENT_NAMES: tuple[LakeEventName, ...] = (
    EVENT_SKILL_CONTEXT_CHANGED,
    EVENT_PROPOSAL_CREATED,
    EVENT_CONFLICT_OPENED,
)


# ---------------------------------------------------------------------------
# Deterministic Event IDs & Opaque Cursor Helpers
# ---------------------------------------------------------------------------


def make_event_id(namespace: str, *parts: Any) -> str:
    """Derive a stable, deterministic upstream `eventId` for SEP-3415 deduplication.

    The same upstream mutation (e.g. a change-set merge, claim write, or conflict open)
    produces the identical `eventId` across poll, push, webhook, and overlapping subscriptions.
    """
    ns = (namespace or "event").strip().lower().replace(" ", "_")
    normalized = "|".join(str(p).strip() for p in parts if p is not None and str(p).strip())
    if not normalized:
        normalized = format_utc(utc_now()) or "0"
    digest = hashlib.sha256(f"{ns}|{normalized}".encode("utf-8")).hexdigest()[:20]
    return f"evt_{ns}_{digest}"


def format_cursor(seq: int, *, epoch: int = 0) -> str:
    """Encode a monotonic event sequence + data epoch into an opaque SEP-3415 cursor string."""
    safe_seq = max(0, int(seq))
    safe_epoch = max(0, int(epoch))
    return f"evt:{safe_epoch}:{safe_seq}"


def parse_cursor(cursor: str | int | None) -> int | None:
    """Decode an opaque cursor string (`evt:<epoch>:<seq>`) or legacy integer cursor into a sequence number.

    Returns `None` when `cursor` is empty/None. Raises `ValueError` on malformed cursor strings.
    """
    if cursor is None:
        return None
    if isinstance(cursor, int):
        if cursor < 0:
            raise ValueError("cursor must be non-negative")
        return cursor
    raw = str(cursor).strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    if raw.startswith("evt:"):
        parts = raw.split(":")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            return int(parts[2])
    raise ValueError(f"Malformed event cursor: {cursor!r}")


# ---------------------------------------------------------------------------
# 3 Canonical SEP-3415 Event Types (Strict Pointer-Only Wire Payloads)
# ---------------------------------------------------------------------------


class SkillContextChangedArgs(BaseModel):
    """Subscription filter arguments (`inputSchema`) for `lake.skill_context.changed`."""

    model_config = ConfigDict(extra="forbid")

    skill_id: str | None = Field(
        default=None,
        description="Optional normalized skill slug to watch (omit to watch all authorized skills).",
    )
    change_kinds: list[str] | None = Field(
        default=None,
        description="Optional subset of change kinds (e.g. claim_written, subscription_changed, knowledge_item_updated).",
    )


class SkillContextChangedPayload(BaseModel):
    """Pointer-only wire payload (`payloadSchema`) for `lake.skill_context.changed`.

    Deliberately excludes raw claim values, MNPI text, and free-form prose to prevent
    prompt-injection and information-barrier leakage; agents pull authorized details via MCP/REST.
    """

    model_config = ConfigDict(extra="forbid")

    skill_id: str
    change_kind: str
    target_type: str
    target_id: str
    data_epoch: int
    resource_uris: list[str] = Field(default_factory=list)


class ProposalCreatedArgs(BaseModel):
    """Subscription filter arguments (`inputSchema`) for `lake.proposal.created`.

    Designed so stewards and future bounded approval agents can subscribe specifically to
    e.g. `record_types=["skill_subscription"]` or a particular `skill_id`.
    """

    model_config = ConfigDict(extra="forbid")

    record_types: list[str] | None = Field(
        default=None,
        description="Optional record types to watch (e.g. ['skill_subscription'], ['claim']).",
    )
    skill_id: str | None = Field(
        default=None,
        description="Optional skill slug associated with the proposal.",
    )
    source: str | None = Field(
        default=None,
        description="Optional change source filter (e.g. 'skill', 'agent', 'api').",
    )


class ProposalCreatedPayload(BaseModel):
    """Pointer-only wire payload (`payloadSchema`) for `lake.proposal.created`."""

    model_config = ConfigDict(extra="forbid")

    change_id: str
    source: str
    record_types: list[str] = Field(default_factory=list)
    skill_id: str | None = None
    approvers: list[str] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)
    scope_summary: dict[str, Any] = Field(default_factory=dict)
    data_epoch: int


class ConflictOpenedArgs(BaseModel):
    """Subscription filter arguments (`inputSchema`) for `lake.conflict.opened`."""

    model_config = ConfigDict(extra="forbid")

    entity_key: str | None = Field(
        default=None,
        description="Optional entity canonical key or entity_id to watch.",
    )
    skill_id: str | None = Field(
        default=None,
        description="Optional skill slug affected by the conflict.",
    )
    predicate: str | None = Field(
        default=None,
        description="Optional claim predicate to filter on.",
    )


class ConflictOpenedPayload(BaseModel):
    """Pointer-only wire payload (`payloadSchema`) for `lake.conflict.opened`."""

    model_config = ConfigDict(extra="forbid")

    conflict_set_id: str
    entity_key: str
    predicate: str
    claim_count: int
    affected_skills: list[str] = Field(default_factory=list)
    data_epoch: int


EVENT_SCHEMAS: dict[
    LakeEventName, tuple[str, type[BaseModel], type[BaseModel]]
] = {
    EVENT_SKILL_CONTEXT_CHANGED: (
        "Emitted when a skill's pinned or subscribed context mutates, drifts, or changes membership.",
        SkillContextChangedArgs,
        SkillContextChangedPayload,
    ),
    EVENT_PROPOSAL_CREATED: (
        "Emitted when a governed change-set proposal (such as a skill subscription request or skill push) enters review.",
        ProposalCreatedArgs,
        ProposalCreatedPayload,
    ),
    EVENT_CONFLICT_OPENED: (
        "Emitted when competing claims open an N-way conflict on an institutional entity.",
        ConflictOpenedArgs,
        ConflictOpenedPayload,
    ),
}


def describe_event_catalog(*, include_webhooks: bool = False) -> list[dict[str, Any]]:
    """Return the SEP-3415 `events/list` catalog descriptor for all canonical lake event types."""
    delivery = ["poll", "push", "webhook"] if include_webhooks else ["poll", "push"]
    catalog: list[dict[str, Any]] = []
    for name in ALL_LAKE_EVENT_NAMES:
        description, args_cls, payload_cls = EVENT_SCHEMAS[name]
        catalog.append(
            {
                "name": name,
                "description": description,
                "delivery": list(delivery),
                "inputSchema": args_cls.model_json_schema(),
                "payloadSchema": payload_cls.model_json_schema(),
            }
        )
    return catalog


def validate_subscription_args(name: str, arguments: dict[str, Any] | None) -> BaseModel:
    """Validate subscription arguments against the canonical event type's `inputSchema`."""
    if name not in EVENT_SCHEMAS:
        raise ValueError(f"Unknown lake event type: {name}")
    _, args_cls, _ = EVENT_SCHEMAS[name]  # type: ignore[index]
    return args_cls.model_validate(arguments or {})


def validate_event_payload(name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and serialize a strict pointer-only wire payload for `name`."""
    if name not in EVENT_SCHEMAS:
        raise ValueError(f"Unknown lake event type: {name}")
    _, _, payload_cls = EVENT_SCHEMAS[name]  # type: ignore[index]
    return payload_cls.model_validate(payload).model_dump(mode="json")


def matches_subscription_args(
    name: str,
    payload: dict[str, Any],
    arguments: dict[str, Any] | BaseModel | None,
) -> bool:
    """Pure filter matching a validated wire payload against subscription `arguments`.

    Shared between REST `/api/v1/events/poll`, `SkillContextService.list_skill_changes`,
    and the optional `fastmcp-events` (`for_subscription`) adapter.
    """
    args = (
        arguments
        if isinstance(arguments, BaseModel)
        else validate_subscription_args(name, arguments)
    )

    if name == EVENT_SKILL_CONTEXT_CHANGED:
        assert isinstance(args, SkillContextChangedArgs)
        if args.skill_id:
            want_sk = args.skill_id.strip().lower()
            got_sk = str(payload.get("skill_id") or "").strip().lower()
            if got_sk != want_sk:
                return False
        if args.change_kinds:
            allowed = {k.strip().lower() for k in args.change_kinds if k}
            if str(payload.get("change_kind") or "").strip().lower() not in allowed:
                return False
        return True

    if name == EVENT_PROPOSAL_CREATED:
        assert isinstance(args, ProposalCreatedArgs)
        if args.record_types:
            want_rt = {r.strip().lower() for r in args.record_types if r}
            got_rt = {str(r).strip().lower() for r in (payload.get("record_types") or [])}
            if not want_rt.intersection(got_rt):
                return False
        if args.skill_id:
            want_sk = args.skill_id.strip().lower()
            got_sk = str(payload.get("skill_id") or "").strip().lower()
            if got_sk != want_sk:
                return False
        if args.source:
            if str(payload.get("source") or "").strip().lower() != args.source.strip().lower():
                return False
        return True

    if name == EVENT_CONFLICT_OPENED:
        assert isinstance(args, ConflictOpenedArgs)
        if args.entity_key:
            want_ek = args.entity_key.strip().lower()
            got_ek = str(payload.get("entity_key") or "").strip().lower()
            if got_ek != want_ek:
                return False
        if args.skill_id:
            want_sk = args.skill_id.strip().lower()
            affected = {str(s).strip().lower() for s in (payload.get("affected_skills") or [])}
            if want_sk not in affected:
                return False
        if args.predicate:
            if str(payload.get("predicate") or "").strip().lower() != args.predicate.strip().lower():
                return False
        return True

    return False


# ---------------------------------------------------------------------------
# Server-Side ACL Envelope vs. SEP-3415 Wire Occurrence
# ---------------------------------------------------------------------------


class LakeEventEnvelope(BaseModel):
    """Server-side persisted event record combining wire payload with ACL routing metadata.

    ACL metadata (`wall_side`, `read_acl_groups`, `owner_user_id`) is evaluated strictly on the
    server against `PolicyPort` before delivery and is NEVER serialized to wire occurrences.
    """

    seq: int = 0
    event_id: str
    name: LakeEventName
    timestamp: str = Field(default_factory=lambda: format_utc(utc_now()) or "")
    data_epoch: int = 0
    payload: dict[str, Any] = Field(default_factory=dict)
    wall_side: WallSide = WallSide.public_side
    read_acl_groups: list[str] = Field(default_factory=lambda: ["firm-all"])
    owner_user_id: str | None = None

    @property
    def cursor(self) -> str:
        return format_cursor(self.seq, epoch=self.data_epoch)

    def to_wire_occurrence(self) -> WireEventOccurrence:
        """Project strictly the SEP-3415 wire occurrence `{eventId, name, timestamp, data, cursor}`."""
        return WireEventOccurrence(
            eventId=self.event_id,
            name=self.name,
            timestamp=self.timestamp,
            data=dict(self.payload),
            cursor=self.cursor,
        )


class WireEventOccurrence(BaseModel):
    """SEP-3415 event occurrence wire format."""

    eventId: str
    name: str
    timestamp: str
    data: dict[str, Any]
    cursor: str


class EventPollResult(BaseModel):
    """SEP-3415 `events/poll` response envelope."""

    events: list[WireEventOccurrence] = Field(default_factory=list)
    cursor: str
    truncated: bool = False
    nextPollMs: int = 5000
    count: int = 0


# ---------------------------------------------------------------------------
# Built-in In-Memory EventLogPort Adapter (Testing / Standalone Fallback)
# ---------------------------------------------------------------------------


class InMemoryEventLog:
    """Thread-safe bounded in-memory `EventLogPort` with exact `truncated` tracking."""

    def __init__(self, *, max_events: int = 2000) -> None:
        self._max_events = max(1, int(max_events))
        self._lock = threading.RLock()
        self._events: deque[LakeEventEnvelope] = deque()
        self._seq: int = 0
        self._evicted_up_to: int = 0

    def append(self, envelope: LakeEventEnvelope) -> LakeEventEnvelope:
        validated_payload = validate_event_payload(envelope.name, envelope.payload)
        with self._lock:
            self._seq += 1
            stored = envelope.model_copy(
                update={
                    "seq": self._seq,
                    "payload": validated_payload,
                }
            )
            self._events.append(stored)
            while len(self._events) > self._max_events:
                dropped = self._events.popleft()
                self._evicted_up_to = max(self._evicted_up_to, dropped.seq)
            return stored

    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def min_seq(self) -> int:
        with self._lock:
            if self._events:
                return self._events[0].seq
            return self._seq + 1 if self._seq > 0 else 0

    def query_since(
        self,
        *,
        name: str | None = None,
        since_seq: int | None = None,
        since_epoch: int | None = None,
        limit: int = 200,
    ) -> tuple[list[LakeEventEnvelope], int, bool]:
        with self._lock:
            latest = self._seq
            truncated = False
            if since_seq is not None:
                if since_seq > latest:
                    # Caller holds a cursor ahead of this instance (e.g. server reset/reseed)
                    truncated = True
                elif self._evicted_up_to > 0 and since_seq < self._evicted_up_to:
                    truncated = True

            out: list[LakeEventEnvelope] = []
            eff_since_seq = 0 if (truncated and since_seq is not None and since_seq > latest) else since_seq
            for ev in self._events:
                if name is not None and ev.name != name:
                    continue
                if eff_since_seq is not None and ev.seq <= eff_since_seq:
                    continue
                if since_epoch is not None and ev.data_epoch <= since_epoch:
                    continue
                out.append(ev)
                if len(out) >= limit:
                    break
            return out, latest, truncated

    def close(self) -> None:
        return None
