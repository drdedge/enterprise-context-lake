"""Security helpers for MCP & Code Mode: anti-SSRF URI validation, query-secret stripping, and output caps."""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from context_core.compression import canonical_json, to_posix_path
from context_core.exceptions import ValidationError
from context_core.nuggets import strip_uri_userinfo, validate_trace_url
from context_core.policy import (
    is_non_global_or_blocked_ip,
    normalize_uri_host_candidates,
    parse_ip_host,
    scrub_malformed_uri_secrets,
    scrub_uri_fragment,
    scrub_uri_path_params,
    scrub_uri_query,
)

MAX_CODEMODE_OUTPUT_BYTES = 65_536

SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "key",
        "apikey",
        "api_key",
        "sig",
        "signature",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "pwd",
        "auth",
        "authorization",
        "bearer",
        "jwt",
        "session",
        "session_id",
        "cookie",
        "sv",
        "se",
        "sp",
        "sr",
        "st",
        "spr",
        "skoid",
        "sktid",
        "skt",
        "ske",
        "sks",
        "skv",
    }
)

SENSITIVE_QUERY_PREFIXES = ("x-amz-", "x-goog-", "amz-")

BLOCKED_SCHEMES = frozenset(
    {
        "file",
        "gopher",
        "ftp",
        "ftps",
        "dict",
        "ldap",
        "ldaps",
        "telnet",
        "ssh",
        "javascript",
        "data",
        "vbscript",
    }
)

ALLOWED_REMOTE_SCHEMES = frozenset({"https", "http", "s3", "context"})

BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "169.254.169.254",
        "0.0.0.0",
        "::1",
        "::",
    }
)

_WINDOWS_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")


def _is_sensitive_param(key: str) -> bool:
    low = key.strip().lower()
    if low in SENSITIVE_QUERY_KEYS:
        return True
    return any(low.startswith(prefix) for prefix in SENSITIVE_QUERY_PREFIXES)


def sanitize_uri_secrets(uri: str | None) -> str | None:
    """Strip sensitive query-string, path matrix, fragment, and userinfo secrets from any URI/URL."""
    if uri is None:
        return None
    raw = uri.strip()
    if not raw:
        return raw

    # Normalize backslashes only for relative/non-URL paths without query/fragment/matrix markers
    if (
        "://" not in raw
        and "?" not in raw
        and "#" not in raw
        and ";" not in raw
        and "%3b" not in raw.lower()
    ):
        return to_posix_path(raw)

    cleaned = strip_uri_userinfo(raw) if "://" in raw else raw
    assert cleaned is not None
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return scrub_malformed_uri_secrets(
            cleaned,
            extra_keys=SENSITIVE_QUERY_KEYS,
            extra_prefixes=SENSITIVE_QUERY_PREFIXES,
        )
    if (
        not parsed.query
        and not parsed.fragment
        and not parsed.params
        and ";" not in parsed.path
        and "%3b" not in parsed.path.lower()
    ):
        return to_posix_path(cleaned) if not parsed.scheme else cleaned

    new_path, new_params = scrub_uri_path_params(
        parsed.path,
        parsed.params,
        extra_keys=SENSITIVE_QUERY_KEYS,
        extra_prefixes=SENSITIVE_QUERY_PREFIXES,
    )
    new_query = (
        scrub_uri_query(
            parsed.query,
            extra_keys=SENSITIVE_QUERY_KEYS,
            extra_prefixes=SENSITIVE_QUERY_PREFIXES,
        )
        if parsed.query
        else ""
    )
    new_fragment = (
        scrub_uri_fragment(
            parsed.fragment,
            extra_keys=SENSITIVE_QUERY_KEYS,
            extra_prefixes=SENSITIVE_QUERY_PREFIXES,
        )
        if parsed.fragment
        else ""
    )
    rebuilt = urlunparse(
        (parsed.scheme, parsed.netloc, new_path, new_params, new_query, new_fragment)
    )
    return to_posix_path(rebuilt) if not parsed.scheme else rebuilt


def _is_blocked_ip(host: str) -> bool:
    try:
        _idna, candidates = normalize_uri_host_candidates(host)
    except ValidationError:
        return True
    for cleaned in candidates:
        if (
            cleaned in BLOCKED_HOSTNAMES
            or cleaned.endswith(".localhost")
            or cleaned.endswith(".local")
            or cleaned.endswith(".internal")
        ):
            return True
        try:
            ip = parse_ip_host(cleaned)
        except ValidationError:
            return True
        if ip is not None and is_non_global_or_blocked_ip(ip):
            return True
    return False


def validate_safe_uri(uri: str | None, *, field_name: str = "evidence_uri") -> str | None:
    """Validate URI against SSRF / local-file / private-IP attacks and strip query/fragment/userinfo secrets."""
    if uri is None:
        return None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in uri):
        raise ValidationError(
            f"Blocked control character in {field_name}",
            code="ssrf_blocked",
            status_code=400,
        )
    raw = uri.strip()
    if not raw:
        return None

    # Reject Windows drive letters or UNC paths (e.g. C:\Windows\... or \\server\share)
    if _WINDOWS_DRIVE_RE.match(raw) or raw.startswith("\\\\") or raw.startswith("//"):
        raise ValidationError(
            f"Blocked local/UNC URI in {field_name}",
            code="ssrf_blocked",
            status_code=400,
        )

    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise ValidationError(
            f"Malformed URI in {field_name}: {exc}",
            code="ssrf_blocked",
            status_code=400,
        ) from exc
    scheme = parsed.scheme.lower()
    if scheme:
        if scheme in BLOCKED_SCHEMES or scheme not in ALLOWED_REMOTE_SCHEMES:
            raise ValidationError(
                f"Blocked URI scheme '{scheme}' in {field_name}",
                code="ssrf_blocked",
                status_code=400,
            )
        if scheme in ("http", "https"):
            try:
                return validate_trace_url(raw)
            except ValidationError as exc:
                raise ValidationError(
                    str(exc),
                    code="ssrf_blocked",
                    status_code=400,
                ) from exc
    else:
        # Relative path — forbid traversal or absolute root paths
        posix = to_posix_path(raw)
        if posix.startswith("/") or ".." in posix.split("/"):
            raise ValidationError(
                f"Blocked path traversal in {field_name}",
                code="ssrf_blocked",
                status_code=400,
            )

    return sanitize_uri_secrets(raw)


def sanitize_error_message(message: str) -> str:
    """Scrub query secrets from URLs embedded inside error strings or logs."""

    def _repl(match: re.Match[str]) -> str:
        return sanitize_uri_secrets(match.group(0)) or ""

    return re.sub(r"https?://[^\s'\"<>]+", _repl, message)


def truncate_output_payload(
    value: Any,
    logs: list[str],
    *,
    max_bytes: int = MAX_CODEMODE_OUTPUT_BYTES,
) -> tuple[Any, list[str], dict[str, Any]]:
    """Enforce deterministic <=64 KiB UTF-8 output truncation with structured metadata."""
    combined = {"value": value, "logs": logs}
    encoded = canonical_json(combined).encode("utf-8")
    original_bytes = len(encoded)
    if original_bytes <= max_bytes:
        return (
            value,
            logs,
            {
                "truncated": False,
                "original_bytes": original_bytes,
                "max_bytes": max_bytes,
            },
        )

    # Reserve headroom for JSON wrapper and logs summary so final serialized result <= max_bytes.
    budget = max(1024, max_bytes - 1024)
    raw_value_json = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    value_bytes = raw_value_json.encode("utf-8")
    if len(value_bytes) > budget:
        clipped_preview = value_bytes[:budget].decode("utf-8", errors="ignore")
        truncated_value: Any = {
            "_truncated": True,
            "preview": clipped_preview,
            "original_value_bytes": len(value_bytes),
        }
    else:
        truncated_value = value

    # Cap logs to remaining budget
    remaining_logs: list[str] = []
    used = len(json.dumps(truncated_value, ensure_ascii=False, default=str).encode("utf-8"))
    for entry in logs:
        eb = entry.encode("utf-8")
        if used + len(eb) + 4 > budget:
            break
        remaining_logs.append(entry)
        used += len(eb) + 4

    return (
        truncated_value,
        remaining_logs,
        {
            "truncated": True,
            "original_bytes": original_bytes,
            "max_bytes": max_bytes,
        },
    )
