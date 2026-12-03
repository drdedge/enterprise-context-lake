"""Wall-aware OpenTelemetry tracing with LangSmith export (ADR-006).

Every trace is buffered until its local root span ends, then routed:

- **Internal collector** (``CONTEXT_TRACING_INTERNAL_OTLP_ENDPOINT``): receives every
  span, unfiltered. Point this only at infrastructure the firm runs itself.
- **LangSmith** (``CONTEXT_TRACING_LANGSMITH=true``): receives a trace only when it was
  explicitly marked ``public_side`` and nothing in it was marked otherwise. Unmarked,
  ``private_side``, ``above_the_wall`` and revoked-principal traces are dropped
  (fail-closed). Exported spans have prompt/response content attributes and span events
  stripped unless ``CONTEXT_TRACE_CONTENT=true``.

Traces are marked from two places: principal resolution (``mark_trace_wall_side``) and
``ContextAssemblyReceipt`` construction (``record_receipt``). Both are no-ops when
OpenTelemetry is not installed or no span is recording, so offline runs are unaffected.
"""

from __future__ import annotations

import ipaddress
import os
import re
import threading
import unicodedata
import weakref
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from context_core.exceptions import ValidationError
from context_core.policy import sanitize_uri_secrets, scrub_uri_path_params, scrub_uri_query

if TYPE_CHECKING:  # pragma: no cover
    from context_core.models import ContextAssemblyReceipt, Principal

try:  # OpenTelemetry is optional at import time; everything degrades to no-ops without it.
    from opentelemetry import trace as _otel_trace

    _OTEL_API = True
except ImportError:  # pragma: no cover - exercised only in minimal installs
    _otel_trace = None  # type: ignore[assignment]
    _OTEL_API = False

try:
    from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor

    _OTEL_SDK = True
except ImportError:  # pragma: no cover
    ReadableSpan = object  # type: ignore[assignment,misc]
    SpanProcessor = object  # type: ignore[assignment,misc]
    _OTEL_SDK = False


TRACER_NAME = "enterprise-context-lake"
DEFAULT_CURATOR_SERVICE_NAME = "enterprise-context-lake-curator"
OTLP_HEADER_MASK = "***"
EXPORTABLE_WALL_SIDE = "public_side"
WALL_SIDE_ATTR = "context.wall_side"
_RESTRICTED = "restricted"

# Attribute keys (or prefixes) that can carry prompt, completion or tool payload text.
# Covers OpenTelemetry GenAI semconv, OpenInference, OpenLLMetry/Traceloop and LangSmith-native keys.
CONTENT_ATTRIBUTE_PREFIXES: tuple[str, ...] = (
    "gen_ai.prompt",
    "gen_ai.completion",
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "input.value",
    "output.value",
    "llm.input_messages",
    "llm.output_messages",
    "llm.prompts",
    "tool.parameters",
    "traceloop.entity.input",
    "traceloop.entity.output",
    "langsmith.inputs",
    "langsmith.outputs",
    "context.content",
    "http.url",
    "url.query",
    "url.full",
    "exception.message",
    "exception.stacktrace",
)

_MAX_TRACKED_TRACES = 10_000


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _wall_value(wall_side: Any) -> str:
    return str(getattr(wall_side, "value", wall_side) or "")


def is_exportable_wall_side(wall_side: Any, *, revoked: bool = False) -> bool:
    """Only non-revoked ``public_side`` context may leave the firm in a trace."""
    return not revoked and _wall_value(wall_side) == EXPORTABLE_WALL_SIDE


def is_principal_exportable(principal: Principal | None) -> bool:
    if principal is None:
        return False
    return is_exportable_wall_side(principal.wall_side, revoked=bool(principal.revoked))


# ---------------------------------------------------------------------------
# Trace wall-side registry (sticky: once restricted, a trace never becomes exportable)
# ---------------------------------------------------------------------------


class _TraceWallRegistry:
    def __init__(self, max_traces: int = _MAX_TRACKED_TRACES) -> None:
        self._lock = threading.Lock()
        self._walls: OrderedDict[int, str] = OrderedDict()
        self._max = max_traces

    def mark(self, trace_id: int, wall_side: str) -> None:
        value = wall_side if wall_side == EXPORTABLE_WALL_SIDE else _RESTRICTED
        with self._lock:
            current = self._walls.get(trace_id)
            if current == _RESTRICTED:
                self._walls.move_to_end(trace_id)
                return
            self._walls[trace_id] = value
            self._walls.move_to_end(trace_id)
            while len(self._walls) > self._max:
                evict_key: int | None = None
                for k, v in self._walls.items():
                    if v == EXPORTABLE_WALL_SIDE and k != trace_id:
                        evict_key = k
                        break
                if evict_key is not None:
                    del self._walls[evict_key]
                else:
                    self._walls.popitem(last=False)

    def get(self, trace_id: int) -> str | None:
        with self._lock:
            return self._walls.get(trace_id)

    def pop(self, trace_id: int) -> str | None:
        with self._lock:
            return self._walls.pop(trace_id, None)

    def clear(self) -> None:
        with self._lock:
            self._walls.clear()


TRACE_WALLS = _TraceWallRegistry()


def _current_recording_span() -> Any | None:
    if not _OTEL_API:
        return None
    span = _otel_trace.get_current_span()
    if span is None or not span.is_recording():
        return None
    return span


def _span_existing_wall(span: Any) -> str | None:
    attrs = getattr(span, "_attributes", None)
    if attrs is None:
        attrs = getattr(span, "attributes", None)
    if isinstance(attrs, Mapping):
        val = attrs.get(WALL_SIDE_ATTR)
        return str(val) if val is not None else None
    return None


def mark_trace_wall_side(wall_side: Any, *, revoked: bool = False) -> None:
    """Mark the current trace with the wall side of the context it touches (sticky fail-closed)."""
    span = _current_recording_span()
    if span is None:
        return
    span_ctx = span.get_span_context()
    if span_ctx is None:
        return
    trace_id = span_ctx.trace_id
    value = _wall_value(wall_side) if not revoked else _RESTRICTED
    existing_attr = _span_existing_wall(span)
    existing_reg = TRACE_WALLS.get(trace_id)
    already_restricted = (
        (existing_attr is not None and existing_attr != EXPORTABLE_WALL_SIDE)
        or existing_reg == _RESTRICTED
    )
    if already_restricted:
        TRACE_WALLS.mark(trace_id, _RESTRICTED)
        if existing_attr is None or existing_attr == EXPORTABLE_WALL_SIDE:
            span.set_attribute(WALL_SIDE_ATTR, _RESTRICTED)
        return
    TRACE_WALLS.mark(trace_id, value)
    span.set_attribute(WALL_SIDE_ATTR, value or _RESTRICTED)


def mark_trace_principal(principal: Principal) -> None:
    mark_trace_wall_side(principal.wall_side, revoked=bool(principal.revoked))


def receipt_span_attributes(receipt: ContextAssemblyReceipt) -> dict[str, Any]:
    """Receipt fields as ``context.*`` attributes and mirrored ``langsmith.metadata.*`` metadata.

    Carries identifiers and counts only, never claim values, evidence or principal ids.
    """
    base: dict[str, Any] = {
        "receipt_id": receipt.receipt_id,
        "receipt_sha256": receipt.receipt_sha256,
        "data_epoch": receipt.data_epoch,
        "policy_epoch": receipt.policy_epoch,
        "as_of": receipt.as_of.isoformat(),
        "recorded_as_of": receipt.recorded_as_of.isoformat(),
        "wall_side": _wall_value(receipt.wall_side),
        "actor_mode": receipt.actor_mode,
        "channel_mode": receipt.channel_mode,
        "tool_or_endpoint": receipt.tool_or_endpoint,
        "claim_count": len(receipt.claim_ids),
        "redacted_evidence_count": len(receipt.redacted_evidence_claim_ids),
        "conflict_set_count": len(receipt.conflict_set_ids),
        "memory_count": len(receipt.memory_ids),
    }
    if receipt.snapshot_version is not None:
        base["snapshot_version"] = receipt.snapshot_version
    attrs: dict[str, Any] = {}
    for key, value in base.items():
        attrs[f"context.{key}"] = value
        attrs[f"langsmith.metadata.context_{key}"] = value
    return attrs


def record_receipt(receipt: ContextAssemblyReceipt) -> None:
    """Attach receipt metadata to the current span and mark the trace's wall side."""
    span = _current_recording_span()
    if span is None:
        return
    attrs = receipt_span_attributes(receipt)
    # Never let a receipt overwrite an already-restricted context.wall_side attribute back to public_side
    existing_attr = _span_existing_wall(span)
    span_ctx = span.get_span_context()
    existing_reg = TRACE_WALLS.get(span_ctx.trace_id) if span_ctx is not None else None
    if (
        (existing_attr is not None and existing_attr != EXPORTABLE_WALL_SIDE)
        or existing_reg == _RESTRICTED
    ):
        attrs.pop(WALL_SIDE_ATTR, None)
        attrs["langsmith.metadata.context_wall_side"] = existing_attr or _RESTRICTED
    span.set_attributes(attrs)
    mark_trace_wall_side(receipt.wall_side)


@contextmanager
def traced(
    name: str,
    *,
    principal: Principal | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> Iterator[Any]:
    """Start a span (no-op without OpenTelemetry) and mark its trace with the principal's wall side."""
    if not _OTEL_API:
        yield None
        return
    tracer = _otel_trace.get_tracer(TRACER_NAME)
    with tracer.start_as_current_span(name, attributes=dict(attributes or {})) as span:
        if principal is not None:
            mark_trace_principal(principal)
        yield span


# ---------------------------------------------------------------------------
# Export filter
# ---------------------------------------------------------------------------


def _is_content_key(key: str) -> bool:
    low = key.lower()
    return any(low.startswith(prefix) for prefix in CONTENT_ATTRIBUTE_PREFIXES)


def scrub_span(span: Any) -> Any:
    """Copy a finished span without content-bearing attributes, events, status description, or link payloads."""
    attrs = {k: v for k, v in (span.attributes or {}).items() if not _is_content_key(k)}
    clean_status = span.status
    clean_links = span.links
    if _OTEL_API and _otel_trace is not None:
        if span.status is not None:
            clean_status = _otel_trace.Status(span.status.status_code)
        if span.links:
            clean_links = tuple(
                _otel_trace.Link(
                    lnk.context,
                    attributes={
                        k: v for k, v in (lnk.attributes or {}).items() if not _is_content_key(k)
                    },
                )
                for lnk in span.links
            )
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=attrs,
        events=(),
        links=clean_links,
        kind=span.kind,
        status=clean_status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class WallSideExportFilter(SpanProcessor):  # type: ignore[misc]
    """Buffers each trace until its local root ends, then forwards it only if it is public-side.

    Fail-closed: a trace that was never marked, was marked restricted anywhere, carries a
    non-public ``context.wall_side`` attribute on any span, or overflowed the buffer is dropped.
    """

    def __init__(
        self,
        delegate: Any,
        *,
        allow_content: bool = False,
        max_buffered_traces: int = 1_000,
        max_spans_per_trace: int = 5_000,
        registry: _TraceWallRegistry | None = None,
    ) -> None:
        self._delegate = delegate
        self._allow_content = allow_content
        self._max_traces = max_buffered_traces
        self._max_spans = max_spans_per_trace
        self._registry = registry or TRACE_WALLS
        self._lock = threading.Lock()
        self._buffers: OrderedDict[int, list[Any]] = OrderedDict()
        self._active_span_ids: dict[int, set[int]] = {}
        self._overflowed: set[int] = set()
        self.dropped_traces = 0
        self.exported_traces = 0

    def on_start(self, span: Any, parent_context: Any = None) -> None:  # noqa: D401 - SDK hook
        if span is None:
            return
        span_ctx = getattr(span, "context", None)
        if span_ctx is None and hasattr(span, "get_span_context"):
            span_ctx = span.get_span_context()
        if span_ctx is None:
            return
        with self._lock:
            self._active_span_ids.setdefault(span_ctx.trace_id, set()).add(span_ctx.span_id)

    def on_end(self, span: Any) -> None:
        if span is None or getattr(span, "context", None) is None:
            with self._lock:
                self.dropped_traces += 1
            return
        trace_id = span.context.trace_id
        span_id = span.context.span_id
        parent_is_local_root = span.parent is None or bool(getattr(span.parent, "is_remote", False))
        with self._lock:
            active_set = self._active_span_ids.get(trace_id)
            was_started = False
            if active_set is not None and span_id in active_set:
                was_started = True
                active_set.discard(span_id)
                if not active_set:
                    self._active_span_ids.pop(trace_id, None)
            has_remaining_active = bool(self._active_span_ids.get(trace_id))
            # Treat as local root when parent is None/remote, OR when this span was tracked via
            # on_start, its parent belongs to an external TracerProvider, and no active spans remain.
            is_local_root = parent_is_local_root or (was_started and not has_remaining_active)

            if trace_id in self._overflowed:
                if is_local_root:
                    self._overflowed.discard(trace_id)
                    self._active_span_ids.pop(trace_id, None)
                return
            buf = self._buffers.get(trace_id)
            if buf is None:
                buf = []
                self._buffers[trace_id] = buf
                while len(self._buffers) > self._max_traces:
                    old_id, _ = self._buffers.popitem(last=False)
                    self._active_span_ids.pop(old_id, None)
                    self._overflowed.add(old_id)
                    self.dropped_traces += 1
            if len(buf) >= self._max_spans:
                self._buffers.pop(trace_id, None)
                self._active_span_ids.pop(trace_id, None)
                self._overflowed.add(trace_id)
                self.dropped_traces += 1
                return
            buf.append(span)
            if not is_local_root:
                return
            spans = self._buffers.pop(trace_id, [])
        self._flush(trace_id, spans)

    def _flush(self, trace_id: int, spans: Sequence[Any]) -> None:
        wall = self._registry.get(trace_id)
        exportable = wall == EXPORTABLE_WALL_SIDE and all(
            (s.attributes or {}).get(WALL_SIDE_ATTR, EXPORTABLE_WALL_SIDE) == EXPORTABLE_WALL_SIDE for s in spans
        )
        if not exportable:
            with self._lock:
                self.dropped_traces += 1
            return
        with self._lock:
            self.exported_traces += 1
        for s in spans:
            try:
                self._delegate.on_end(s if self._allow_content else scrub_span(s))
            except Exception:
                # Never allow a faulty downstream exporter to crash span teardown or skip remaining spans
                continue

    def shutdown(self) -> None:
        with self._lock:
            self._buffers.clear()
            self._active_span_ids.clear()
            self._overflowed.clear()
        try:
            self._delegate.shutdown()
        except Exception:
            pass

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        try:
            return bool(self._delegate.force_flush(timeout_millis))
        except Exception:
            return False


# ---------------------------------------------------------------------------
# Provider configuration
# ---------------------------------------------------------------------------

_CONFIGURED_PROVIDER: Any | None = None
_CONFIG_LOCK = threading.Lock()


def langsmith_otlp_settings() -> tuple[str, dict[str, str]]:
    """LangSmith OTLP traces endpoint and headers derived from standard LangSmith env vars."""
    base = (os.environ.get("LANGSMITH_ENDPOINT") or "https://api.smith.langchain.com").rstrip("/")
    endpoint = os.environ.get("CONTEXT_TRACING_LANGSMITH_OTLP_ENDPOINT") or f"{base}/otel/v1/traces"
    headers = {"x-api-key": os.environ.get("LANGSMITH_API_KEY", "").strip()}
    project = os.environ.get("LANGSMITH_PROJECT", "").strip()
    if project:
        headers["Langsmith-Project"] = project
    return endpoint, headers


def configure_tracing(
    *,
    service_name: str = TRACER_NAME,
    langsmith_processor_delegate: Any | None = None,
    internal_processor: Any | None = None,
) -> Any | None:
    """Install a TracerProvider wired to the internal collector and/or the filtered LangSmith export.

    Returns the provider, or ``None`` when no destination is configured (the default: zero egress).
    ``langsmith_processor_delegate`` / ``internal_processor`` let tests inject in-memory processors.
    """
    global _CONFIGURED_PROVIDER
    if not (_OTEL_API and _OTEL_SDK):
        return None
    with _CONFIG_LOCK:
        if _CONFIGURED_PROVIDER is not None:
            if internal_processor is not None:
                _CONFIGURED_PROVIDER.add_span_processor(internal_processor)
            if langsmith_processor_delegate is not None:
                _CONFIGURED_PROVIDER.add_span_processor(
                    WallSideExportFilter(
                        langsmith_processor_delegate,
                        allow_content=_env_flag("CONTEXT_TRACE_CONTENT"),
                    )
                )
            return _CONFIGURED_PROVIDER

        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        internal_endpoint = os.environ.get("CONTEXT_TRACING_INTERNAL_OTLP_ENDPOINT", "").strip()
        langsmith_on = _env_flag("CONTEXT_TRACING_LANGSMITH") and bool(os.environ.get("LANGSMITH_API_KEY", "").strip())

        if internal_processor is None and internal_endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            internal_processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=internal_endpoint))
        if langsmith_processor_delegate is None and langsmith_on:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            endpoint, headers = langsmith_otlp_settings()
            langsmith_processor_delegate = BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, headers=headers))

        if internal_processor is None and langsmith_processor_delegate is None:
            return None

        existing = _otel_trace.get_tracer_provider()
        if hasattr(existing, "add_span_processor"):
            provider = existing
        else:
            provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
            _otel_trace.set_tracer_provider(provider)
        if internal_processor is not None:
            provider.add_span_processor(internal_processor)
        if langsmith_processor_delegate is not None:
            provider.add_span_processor(
                WallSideExportFilter(
                    langsmith_processor_delegate,
                    allow_content=_env_flag("CONTEXT_TRACE_CONTENT"),
                )
            )
        _CONFIGURED_PROVIDER = provider
        return provider


# ---------------------------------------------------------------------------
# OTLP Endpoint & Header Validation + Fail-Closed Dynamic OTel Sink (Feature #9)
# ---------------------------------------------------------------------------

_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        "metadata.azure.internal",
        "metadata.aws.internal",
    }
)
_BLOCKED_METADATA_SUFFIXES: tuple[str, ...] = (
    ".metadata.google.internal",
    ".metadata.goog",
    ".instance-data.ec2.internal",
    ".metadata.azure.internal",
    ".metadata.aws.internal",
)
_BLOCKED_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.IPv4Address("100.100.100.200"),
        ipaddress.IPv4Address("192.0.0.192"),
        ipaddress.IPv6Address("fd00:ec2::254"),
    }
)
_AWS_IPV6_IMDS_NET = ipaddress.IPv6Network("fd00:ec2::/32")
_RFC8215_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")
_OTLP_EXTRA_SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {"client_secret", "pwd", "skoid", "sktid", "skt", "ske", "sks", "skv"}
)
_OTLP_EXTRA_SENSITIVE_PREFIXES: tuple[str, ...] = ("amz-",)
_OTLP_IPV4_PART_RE = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")


def _parse_otlp_ip_host(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard IPv4/IPv6 or BSD-style 1-to-4-part numeric IPv4 (decimal/hex/octal)."""
    bare = host.split("%", 1)[0]
    try:
        return ipaddress.ip_address(bare)
    except ValueError:
        pass

    parts = bare.split(".")
    if not (1 <= len(parts) <= 4) or not all(_OTLP_IPV4_PART_RE.match(p) for p in parts):
        return None

    nums: list[int] = []
    for part in parts:
        try:
            if part.startswith("0x"):
                if len(part) == 2:
                    raise ValidationError(f"Blocked invalid hex IP host in otlp_endpoint: {host}")
                val = int(part, 16)
            elif len(part) > 1 and part.startswith("0"):
                val = int(part, 8)
            else:
                val = int(part, 10)
        except ValueError as exc:
            raise ValidationError(f"Blocked invalid numeric IP host in otlp_endpoint: {host}") from exc
        if val < 0:
            raise ValidationError(f"Blocked invalid numeric IP host in otlp_endpoint: {host}")
        nums.append(val)

    if len(nums) == 1:
        if nums[0] > 0xFFFFFFFF:
            raise ValidationError(f"Blocked out-of-range numeric IP host in otlp_endpoint: {host}")
        addr_int = nums[0]
    elif len(nums) == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            raise ValidationError(f"Blocked out-of-range numeric IP host in otlp_endpoint: {host}")
        addr_int = (nums[0] << 24) | nums[1]
    elif len(nums) == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            raise ValidationError(f"Blocked out-of-range numeric IP host in otlp_endpoint: {host}")
        addr_int = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    else:
        if any(n > 0xFF for n in nums):
            raise ValidationError(f"Blocked out-of-range numeric IP host in otlp_endpoint: {host}")
        addr_int = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    return ipaddress.IPv4Address(addr_int)


def _extract_embedded_ipv4s(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """Extract embedded IPv4 addresses from IPv4-mapped, 6to4, Teredo, SIIT, NAT64, or IPv4-compat IPv6."""
    out: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped is not None:
        out.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        out.append(ip.sixtofour)
    if ip.teredo is not None:
        out.extend(ip.teredo)
    hi = int(ip) >> 32
    lo = int(ip) & 0xFFFFFFFF
    # ::ffff:0:0:0/96 (SIIT), 64:ff9b::/96 (RFC 6052 Well-Known NAT64), ::/96 (IPv4-compat, excluding :: and ::1)
    if hi in (0x0000_0000_0000_0000_FFFF_0000, 0x0064_FF9B_0000_0000_0000_0000) or (hi == 0 and lo > 1):
        out.append(ipaddress.IPv4Address(lo))
    # RFC 8215 Local-Use NAT64 prefix (64:ff9b:1::/48)
    if ip in _RFC8215_NAT64_LOCAL_NET:
        out.append(ipaddress.IPv4Address(lo))
    return out


def _is_blocked_otlp_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP targets link-local, cloud metadata, unspecified, or multicast addresses."""
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        candidates.extend(_extract_embedded_ipv4s(ip))
    for cand in candidates:
        if cand.is_link_local or cand.is_unspecified or cand.is_multicast:
            return True
        if cand in _BLOCKED_METADATA_IPS:
            return True
        if isinstance(cand, ipaddress.IPv6Address) and cand in _AWS_IPV6_IMDS_NET:
            return True
    return False


def validate_otlp_endpoint(endpoint: str | None) -> str | None:
    """Validate and scrub an OTLP HTTP(S) collector endpoint.

    Allows ``http://`` and ``https://`` (including ``localhost`` and internal corporate collectors),
    strips embedded userinfo and sensitive query parameters while preserving benign query params,
    and blocks non-http(s) schemes, control/whitespace/backslash injection, and cloud metadata /
    link-local / unspecified / multicast hosts (including IPv6-embedded & BSD numeric IPv4 variants).
    """
    if endpoint is None:
        return None
    if not isinstance(endpoint, str):
        raise ValidationError("otlp_endpoint must be a string or null")
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in endpoint):
        raise ValidationError("Invalid control character in otlp_endpoint")
    raw = endpoint.strip()
    if not raw:
        return None
    if any(ch.isspace() for ch in raw):
        raise ValidationError("Whitespace is not permitted inside otlp_endpoint")
    if "\\" in raw:
        raise ValidationError("Backslash is not permitted in otlp_endpoint")
    if raw.startswith("//"):
        raise ValidationError("Protocol-relative URLs are not permitted for otlp_endpoint")

    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise ValidationError(f"Malformed otlp_endpoint URL: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValidationError(
            f"otlp_endpoint must use http or https scheme, got: {scheme or 'none'}"
        )

    # Validate port explicitly before stripping userinfo
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError("Malformed port in otlp_endpoint") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValidationError("Port out of range in otlp_endpoint")

    # Strip userinfo (user:pass@) and re-parse to eliminate '@' parser differentials
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        hostname = parsed.hostname or ""
        if not hostname:
            raise ValidationError("Missing hostname in otlp_endpoint")
        host_part = f"[{hostname}]" if ":" in hostname else hostname
        clean_netloc = f"{host_part}:{port}" if port is not None else host_part
        stripped_url = urlunparse(
            (scheme, clean_netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
        )
        try:
            parsed = urlparse(stripped_url)
            port = parsed.port
        except ValueError as exc:
            raise ValidationError("Malformed otlp_endpoint after userinfo stripping") from exc
    else:
        stripped_url = urlunparse(
            (scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
        )
        parsed = urlparse(stripped_url)

    raw_host = (parsed.hostname or "").strip("[]").split("%", 1)[0]
    if not raw_host:
        raise ValidationError("otlp_endpoint must specify a hostname")

    nfkc_host = unicodedata.normalize("NFKC", raw_host).rstrip(".").lower()
    if ":" in nfkc_host:
        if not nfkc_host.isascii():
            raise ValidationError("Invalid OTLP endpoint hostname")
        idna_host = nfkc_host
        candidate_hosts: tuple[str, ...] = (nfkc_host,)
    else:
        try:
            idna_raw = raw_host.encode("idna").decode("ascii").rstrip(".").lower()
            idna_nfkc = nfkc_host.encode("idna").decode("ascii").rstrip(".").lower()
        except UnicodeError as exc:
            raise ValidationError("Invalid OTLP endpoint hostname") from exc
        idna_host = idna_raw
        candidate_hosts = tuple(dict.fromkeys((nfkc_host, idna_raw, idna_nfkc)))

    if not idna_host:
        raise ValidationError("otlp_endpoint must specify a hostname")

    for cand_host in candidate_hosts:
        if cand_host in _BLOCKED_METADATA_HOSTS or any(
            cand_host.endswith(suffix) for suffix in _BLOCKED_METADATA_SUFFIXES
        ):
            raise ValidationError(f"Blocked cloud metadata host in otlp_endpoint: {cand_host}")
        ip = _parse_otlp_ip_host(cand_host)
        if ip is not None and _is_blocked_otlp_ip(ip):
            raise ValidationError(
                f"Blocked link-local or cloud metadata IP in otlp_endpoint: {cand_host}"
            )

    # Canonicalize non-ASCII hosts to ASCII punycode/IDNA so stored URLs have zero parser differentials
    if not raw_host.isascii():
        canon_host = f"[{idna_host}]" if ":" in idna_host else idna_host
        canon_netloc = f"{canon_host}:{port}" if port is not None else canon_host
        stripped_url = urlunparse(
            (parsed.scheme, canon_netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
        )
        parsed = urlparse(stripped_url)

    # Scrub sensitive path matrix & query parameters while preserving benign query parameters (e.g. env=prod),
    # and strip URL fragments unconditionally (OTLP HTTP collectors never use fragments).
    clean_path, clean_params = scrub_uri_path_params(
        parsed.path,
        parsed.params,
        extra_keys=_OTLP_EXTRA_SENSITIVE_QUERY_KEYS,
        extra_prefixes=_OTLP_EXTRA_SENSITIVE_PREFIXES,
    )
    clean_query = (
        scrub_uri_query(
            parsed.query,
            extra_keys=_OTLP_EXTRA_SENSITIVE_QUERY_KEYS,
            extra_prefixes=_OTLP_EXTRA_SENSITIVE_PREFIXES,
        )
        if parsed.query
        else ""
    )
    clean_url = urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            clean_path,
            clean_params,
            clean_query,
            "",
        )
    )
    scrubbed = sanitize_uri_secrets(clean_url)
    return scrubbed or None


_RFC7230_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")


def _validate_header_pair(raw_k: Any, raw_v: Any) -> tuple[str, str] | None:
    ks = str(raw_k)
    vs = str(raw_v)
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in ks) or any(
        ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in vs
    ):
        raise ValidationError("Invalid control or non-ASCII character in OTLP header")
    k = ks.strip()
    v = vs.strip()
    if not k or not v:
        return None
    if not _RFC7230_HEADER_NAME_RE.fullmatch(k):
        raise ValidationError(f"Invalid RFC 7230 OTLP header name: {k!r}")
    return k, v


def validate_otlp_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Validate and normalize OTLP export headers against RFC 7230, rejecting control chars and injection."""
    if headers is None:
        return {}
    if not isinstance(headers, Mapping):
        raise ValidationError("OTLP headers must be a mapping")
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in headers.items():
        pair = _validate_header_pair(raw_k, raw_v)
        if pair is None:
            continue
        k, v = pair
        cleaned[k] = v
    return cleaned


def mask_otlp_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Mask every non-empty OTLP header value as ``***`` (fail-closed)."""
    if not headers:
        return {}
    return {str(k).strip(): OTLP_HEADER_MASK for k in headers if str(k).strip()}


def merge_otlp_headers(
    existing: Mapping[str, str] | None,
    incoming: Mapping[str, str] | None,
) -> dict[str, str]:
    """Merge incoming OTLP header updates against stored secrets.

    - ``incoming is None``: preserve ``existing`` verbatim.
    - ``incoming == {}``: clear all headers.
    - Value ``"***"``: preserve existing secret for that key (case-insensitive lookup);
      never store literal ``"***"`` for an unknown key.
    - Omitted keys or empty values are removed.
    """
    if incoming is None:
        return dict(existing or {})
    if not isinstance(incoming, Mapping):
        raise ValidationError("OTLP headers must be a mapping")
    if len(incoming) == 0:
        return {}

    existing_ci: dict[str, str] = {
        str(k).strip().lower(): str(v)
        for k, v in (existing or {}).items()
        if str(k).strip()
    }
    result: dict[str, str] = {}
    for raw_k, raw_v in incoming.items():
        pair = _validate_header_pair(raw_k, raw_v)
        if pair is None:
            continue
        k, v = pair
        if v == OTLP_HEADER_MASK:
            if k.lower() in existing_ci:
                result[k] = existing_ci[k.lower()]
            continue
        result[k] = v
    return result


class _OfflineNoopSpanProcessor(SpanProcessor):  # type: ignore[misc]
    """Zero-I/O in-process SpanProcessor used under CONTEXT_LAKE_OFFLINE=1.

    Wrapped inside WallSideExportFilter so exported_traces and dropped_traces increment
    deterministically with zero DNS, TCP, HTTP, or background exporter threads.
    """

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        return None

    def on_end(self, span: Any) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True


class DynamicWallFilteredSink(SpanProcessor):  # type: ignore[misc]
    """Runtime-reconfigurable SpanProcessor unconditionally wrapped in WallSideExportFilter."""

    def __init__(self, *, registry: _TraceWallRegistry | None = None) -> None:
        self._lock = threading.RLock()
        self._registry = registry or TRACE_WALLS
        self._active_filter: WallSideExportFilter | None = None
        self._enabled: bool = False
        self._otlp_endpoint: str | None = None
        self._service_name: str = DEFAULT_CURATOR_SERVICE_NAME
        self._allow_content: bool = False
        self._headers: dict[str, str] = {}
        self._prior_exported_traces: int = 0
        self._prior_dropped_traces: int = 0
        self._offline_mode_active: bool = False

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active_filter is not None

    @property
    def exported_traces(self) -> int:
        with self._lock:
            return self._prior_exported_traces + (
                self._active_filter.exported_traces if self._active_filter is not None else 0
            )

    @property
    def dropped_traces(self) -> int:
        with self._lock:
            return self._prior_dropped_traces + (
                self._active_filter.dropped_traces if self._active_filter is not None else 0
            )

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self._active_filter is not None,
                "wall_filter_enforced": True,
                "otlp_endpoint": self._otlp_endpoint,
                "service_name": self._service_name,
                "allow_content": self._allow_content,
                "exported_traces": self._prior_exported_traces
                + (self._active_filter.exported_traces if self._active_filter is not None else 0),
                "dropped_traces": self._prior_dropped_traces
                + (self._active_filter.dropped_traces if self._active_filter is not None else 0),
            }

    def reconfigure(
        self,
        *,
        enabled: bool,
        otlp_endpoint: str | None = None,
        service_name: str = DEFAULT_CURATOR_SERVICE_NAME,
        allow_content: bool = False,
        headers: Mapping[str, str] | None = None,
        delegate: Any | None = None,
        reset_counters: bool = False,
    ) -> dict[str, Any]:
        # Validate atomically before mutating any state (fail-closed)
        clean_endpoint = validate_otlp_endpoint(otlp_endpoint)
        clean_headers = validate_otlp_headers(headers)
        clean_service = (service_name or "").strip() or DEFAULT_CURATOR_SERVICE_NAME

        new_filter: WallSideExportFilter | None = None
        offline_noop = False
        if enabled and (clean_endpoint is not None or delegate is not None):
            if delegate is not None:
                eff_delegate = delegate
            elif _env_flag("CONTEXT_LAKE_OFFLINE", default=False):
                eff_delegate = _OfflineNoopSpanProcessor()
                offline_noop = True
            else:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                from opentelemetry.sdk.trace.export import BatchSpanProcessor

                exporter = OTLPSpanExporter(
                    endpoint=clean_endpoint,
                    headers=clean_headers or None,
                )
                eff_delegate = BatchSpanProcessor(exporter)
            # Unconditional fail-closed WallSideExportFilter wrap
            new_filter = WallSideExportFilter(
                eff_delegate,
                allow_content=bool(allow_content),
                registry=self._registry,
            )

        with self._lock:
            old_filter = self._active_filter
            if old_filter is not None:
                self._prior_exported_traces += old_filter.exported_traces
                self._prior_dropped_traces += old_filter.dropped_traces
            if reset_counters:
                self._prior_exported_traces = 0
                self._prior_dropped_traces = 0
            self._active_filter = new_filter
            self._enabled = bool(enabled)
            self._otlp_endpoint = clean_endpoint
            self._service_name = clean_service
            self._allow_content = bool(allow_content)
            self._headers = dict(clean_headers)
            self._offline_mode_active = offline_noop

        if old_filter is not None:
            try:
                old_filter.shutdown()
            except Exception:
                pass
        return self.status()

    def configure(
        self,
        config: Any | None = None,
        *,
        enabled: bool | None = None,
        otlp_endpoint: str | None = None,
        service_name: str | None = None,
        allow_content: bool | None = None,
        headers: Mapping[str, str] | None = None,
        delegate: Any | None = None,
        reset_counters: bool = False,
    ) -> dict[str, Any]:
        """Accept either a CuratorOtlpConfig / mapping or explicit kwargs."""
        eff_enabled, eff_endpoint, eff_service, eff_allow_content, eff_headers = _extract_otlp_args(
            config,
            enabled=enabled,
            otlp_endpoint=otlp_endpoint,
            service_name=service_name,
            allow_content=allow_content,
            headers=headers,
        )
        return self.reconfigure(
            enabled=eff_enabled,
            otlp_endpoint=eff_endpoint,
            service_name=eff_service,
            allow_content=eff_allow_content,
            headers=eff_headers,
            delegate=delegate,
            reset_counters=reset_counters,
        )

    def disable(self, *, reset_counters: bool = False) -> dict[str, Any]:
        with self._lock:
            endpoint = self._otlp_endpoint
            service = self._service_name
            allow_content = self._allow_content
            headers = dict(self._headers)
        return self.reconfigure(
            enabled=False,
            otlp_endpoint=endpoint,
            service_name=service,
            allow_content=allow_content,
            headers=headers,
            reset_counters=reset_counters,
        )

    def reset_counters(self) -> None:
        with self._lock:
            self._prior_exported_traces = 0
            self._prior_dropped_traces = 0
            if self._active_filter is not None:
                self._active_filter.exported_traces = 0
                self._active_filter.dropped_traces = 0

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        if span is None:
            return
        with self._lock:
            filt = self._active_filter
        if filt is not None:
            try:
                filt.on_start(span, parent_context)
            except Exception:
                pass

    def on_end(self, span: Any) -> None:
        if span is None:
            return
        with self._lock:
            filt = self._active_filter
        if filt is not None:
            try:
                filt.on_end(span)
            except Exception:
                pass

    def shutdown(self) -> None:
        with self._lock:
            old_filter = self._active_filter
            if old_filter is not None:
                self._prior_exported_traces += old_filter.exported_traces
                self._prior_dropped_traces += old_filter.dropped_traces
            self._active_filter = None
            self._enabled = False
            self._offline_mode_active = False
        if old_filter is not None:
            try:
                old_filter.shutdown()
            except Exception:
                pass

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        with self._lock:
            filt = self._active_filter
        if filt is not None:
            try:
                return bool(filt.force_flush(timeout_millis))
            except Exception:
                return False
        return True


def _extract_otlp_args(
    config: Any | None = None,
    *,
    enabled: bool | None = None,
    otlp_endpoint: str | None = None,
    service_name: str | None = None,
    allow_content: bool | None = None,
    headers: Mapping[str, str] | None = None,
) -> tuple[bool, str | None, str, bool, Mapping[str, str] | None]:
    cfg_enabled = False
    cfg_endpoint: str | None = None
    cfg_service = DEFAULT_CURATOR_SERVICE_NAME
    cfg_allow_content = False
    cfg_headers: Mapping[str, str] | None = None

    if config is not None:
        if isinstance(config, Mapping):
            cfg_enabled = bool(config.get("enabled", False))
            cfg_endpoint = config.get("otlp_endpoint")
            cfg_service = str(config.get("service_name") or DEFAULT_CURATOR_SERVICE_NAME)
            cfg_allow_content = bool(config.get("allow_content", False))
            cfg_headers = config.get("headers")
        else:
            cfg_enabled = bool(getattr(config, "enabled", False))
            cfg_endpoint = getattr(config, "otlp_endpoint", None)
            cfg_service = str(getattr(config, "service_name", None) or DEFAULT_CURATOR_SERVICE_NAME)
            cfg_allow_content = bool(getattr(config, "allow_content", False))
            cfg_headers = getattr(config, "headers", None)

    eff_enabled = cfg_enabled if enabled is None else bool(enabled)
    eff_endpoint = cfg_endpoint if (otlp_endpoint is None and config is not None) else otlp_endpoint
    eff_service = cfg_service if service_name is None else service_name
    eff_allow_content = cfg_allow_content if allow_content is None else bool(allow_content)
    eff_headers = cfg_headers if headers is None else headers
    return eff_enabled, eff_endpoint, eff_service, eff_allow_content, eff_headers


_DYNAMIC_OTLP_SINK: DynamicWallFilteredSink | None = None
_DYNAMIC_SINK_ATTACHED_PROVIDERS: weakref.WeakSet[Any] = weakref.WeakSet()


def get_dynamic_otlp_sink() -> DynamicWallFilteredSink:
    """Return the process-wide DynamicWallFilteredSink singleton without installing a TracerProvider."""
    global _DYNAMIC_OTLP_SINK
    with _CONFIG_LOCK:
        if _DYNAMIC_OTLP_SINK is None:
            _DYNAMIC_OTLP_SINK = DynamicWallFilteredSink()
        return _DYNAMIC_OTLP_SINK


def _active_override_provider() -> Any | None:
    """Return a local TracerProvider if ``opentelemetry.trace.get_tracer`` is bound to one."""
    if not _OTEL_API:
        return None
    owner = getattr(_otel_trace.get_tracer, "__self__", None)
    if owner is not None and hasattr(owner, "add_span_processor"):
        return owner
    return None


def _ensure_dynamic_sink_attached(sink: DynamicWallFilteredSink) -> Any | None:
    """Attach the dynamic sink at most once to the active TracerProvider when active."""
    global _CONFIGURED_PROVIDER
    if not (_OTEL_API and _OTEL_SDK):
        return None
    with _CONFIG_LOCK:
        override = _active_override_provider()
        if override is not None:
            if override not in _DYNAMIC_SINK_ATTACHED_PROVIDERS:
                override.add_span_processor(sink)
                _DYNAMIC_SINK_ATTACHED_PROVIDERS.add(override)
            return override

        if _CONFIGURED_PROVIDER is None:
            existing = _otel_trace.get_tracer_provider()
            if hasattr(existing, "add_span_processor"):
                _CONFIGURED_PROVIDER = existing
            else:
                from opentelemetry.sdk.resources import Resource
                from opentelemetry.sdk.trace import TracerProvider

                provider = TracerProvider(resource=Resource.create({"service.name": TRACER_NAME}))
                _otel_trace.set_tracer_provider(provider)
                _CONFIGURED_PROVIDER = provider
        provider = _CONFIGURED_PROVIDER
        if provider not in _DYNAMIC_SINK_ATTACHED_PROVIDERS:
            provider.add_span_processor(sink)
            _DYNAMIC_SINK_ATTACHED_PROVIDERS.add(provider)
        return provider


def configure_dynamic_otlp_sink(
    config: Any | None = None,
    *,
    enabled: bool | None = None,
    otlp_endpoint: str | None = None,
    service_name: str | None = None,
    allow_content: bool | None = None,
    headers: Mapping[str, str] | None = None,
    delegate: Any | None = None,
    reset_counters: bool = False,
    attach_provider: bool = True,
) -> dict[str, Any]:
    """Reconfigure the global DynamicWallFilteredSink and attach it to the active TracerProvider when active."""
    sink = get_dynamic_otlp_sink()
    status = sink.configure(
        config,
        enabled=enabled,
        otlp_endpoint=otlp_endpoint,
        service_name=service_name,
        allow_content=allow_content,
        headers=headers,
        delegate=delegate,
        reset_counters=reset_counters,
    )
    if attach_provider and sink.active:
        _ensure_dynamic_sink_attached(sink)
    return status


def configure_langsmith_sdk_defaults() -> None:
    """Hide inputs/outputs on LangSmith SDK (callback) traces unless content export is explicitly enabled."""
    if _env_flag("CONTEXT_TRACE_CONTENT"):
        return
    os.environ.setdefault("LANGSMITH_HIDE_INPUTS", "true")
    os.environ.setdefault("LANGSMITH_HIDE_OUTPUTS", "true")


@contextmanager
def langsmith_sdk_tracing_scope(principal: Principal | None) -> Iterator[None]:
    """Disable LangSmith SDK/callback tracing for anything that is not public-side context.

    LangChain model calls trace straight to LangSmith when ``LANGSMITH_TRACING=true``, bypassing
    OpenTelemetry, so they need their own gate.
    """
    if is_principal_exportable(principal):
        yield
        return
    try:
        from langsmith import tracing_context
    except ImportError:  # pragma: no cover
        yield
        return
    with tracing_context(enabled=False):
        yield
