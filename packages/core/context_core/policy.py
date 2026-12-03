"""Fail-closed PolicyEngine, MNPI wall barriers, Entra JWT/JWKS + >200-group overage, and URI hygiene (ADR-003)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlparse, urlunparse

import jwt
from cachetools import TTLCache

from context_core.compression import to_posix_path
from context_core.exceptions import (
    AuthenticationError,
    AuthorizationError,
    DirectoryUnavailableError,
    SurfacePolicyError,
    ValidationError,
)
from context_core.models import (
    clone_model,
    REDACTED_EVIDENCE_LABEL,
    ActorMode,
    ChannelMode,
    Claim,
    Entity,
    EntityLineageEvent,
    Principal,
    WallSide,
)

# Sensitive query parameter names stripped before storage/logging/serialization (ADR-003 §5, ADR-004 §1)
_SENSITIVE_QUERY_KEYS = frozenset(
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
        "ss",
        "srt",
    }
)

_FORBIDDEN_SSRF_SCHEMES = frozenset({"file", "gopher", "ftp", "dict", "ldap", "ldaps", "tftp", "jar"})
_ALLOWED_URI_SCHEMES = frozenset({"", "https", "http", "s3", "dataroom", "okf", "context", "gs", "azblob"})


def _is_sensitive_key(
    key: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> bool:
    kl = key.strip().lower()
    if kl in _SENSITIVE_QUERY_KEYS or kl in extra_keys:
        return True
    if kl.startswith("x-amz-") or kl.startswith("x-goog-"):
        return True
    return any(kl.startswith(p) for p in extra_prefixes)


def _is_sensitive_fragment_token(token: str) -> bool:
    """Detect raw or percent-encoded bearer/token/jwt secret prefixes inside fragment or matrix tokens."""
    raw_low = token.strip().lower()
    if raw_low.startswith(("bearer ", "token:", "jwt:")):
        return True
    decoded_low = unquote_plus(token).strip().lower()
    return decoded_low.startswith(("bearer ", "token:", "jwt:"))


def _is_sensitive_param_token(
    tok: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> bool:
    """Return True when a token is a bearer/token/jwt secret or a raw/%3D-encoded sensitive key=value."""
    if not tok:
        return False
    if _is_sensitive_fragment_token(tok):
        return True
    if "=" in tok:
        k_raw, _, _ = tok.partition("=")
        k_decoded = unquote_plus(k_raw.lstrip("?&"))
        if _is_sensitive_key(k_decoded, extra_keys=extra_keys, extra_prefixes=extra_prefixes):
            return True
    else:
        decoded = unquote_plus(tok)
        if "=" in decoded:
            k_dec, _, _ = decoded.partition("=")
            if _is_sensitive_key(
                k_dec.lstrip("?&"), extra_keys=extra_keys, extra_prefixes=extra_prefixes
            ):
                return True
    return False


def _scrub_matrix_param_list(
    params: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> str:
    """Scrub sensitive ';'-delimited RFC 3986 matrix parameters (incl. %3D and %3B) while preserving benign parameters."""
    if not params:
        return ""
    kept: list[str] = []
    for param in params.split(";"):
        if not param:
            continue
        if _is_sensitive_param_token(
            param, extra_keys=extra_keys, extra_prefixes=extra_prefixes
        ):
            continue
        if "%3b" in param.lower():
            decoded = unquote_plus(param)
            if ";" in decoded:
                sub_parts = [sp for sp in decoded.split(";") if sp]
                if any(
                    _is_sensitive_param_token(
                        sp, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                    )
                    for sp in sub_parts
                ):
                    clean_subs = [
                        sp
                        for sp in sub_parts
                        if not _is_sensitive_param_token(
                            sp, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                        )
                    ]
                    if clean_subs:
                        kept.append(";".join(clean_subs))
                    continue
        kept.append(param)
    return ";".join(kept)


def scrub_uri_path_params(
    path: str,
    params: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Scrub sensitive RFC 3986 path matrix parameters (';key=value') from URL path segments and params."""
    clean_params = _scrub_matrix_param_list(
        params, extra_keys=extra_keys, extra_prefixes=extra_prefixes
    )
    if not path or (";" not in path and "%3b" not in path.lower()):
        return path, clean_params
    new_segments: list[str] = []
    for seg in path.split("/"):
        if ";" in seg:
            head, _, tail = seg.partition(";")
            cleaned_tail = _scrub_matrix_param_list(
                tail, extra_keys=extra_keys, extra_prefixes=extra_prefixes
            )
            new_segments.append(f"{head};{cleaned_tail}" if cleaned_tail else head)
        elif "%3b" in seg.lower():
            decoded = unquote_plus(seg)
            if ";" in decoded:
                head, _, tail = decoded.partition(";")
                tail_parts = [p for p in tail.split(";") if p]
                has_secret = any(
                    _is_sensitive_param_token(
                        p, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                    )
                    for p in tail_parts
                )
                if has_secret:
                    cleaned_tail = _scrub_matrix_param_list(
                        tail, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                    )
                    new_segments.append(f"{head};{cleaned_tail}" if cleaned_tail else head)
                    continue
            new_segments.append(seg)
        else:
            new_segments.append(seg)
    return "/".join(new_segments), clean_params


def _scrub_delimited_fragment_params(
    text: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> str:
    """Scrub sensitive key=value or token/bearer tokens separated by '&' or ';' (including %3D, %3B, %26)."""
    amp_kept: list[str] = []
    for amp_tok in text.split("&"):
        if not amp_tok:
            continue
        semi_kept: list[str] = []
        for semi_tok in amp_tok.split(";"):
            if not semi_tok:
                continue
            if _is_sensitive_param_token(
                semi_tok, extra_keys=extra_keys, extra_prefixes=extra_prefixes
            ):
                continue
            low = semi_tok.lower()
            if "%3b" in low or "%26" in low:
                decoded = unquote_plus(semi_tok)
                if ";" in decoded or "&" in decoded:
                    has_secret = False
                    rebuilt_amp: list[str] = []
                    for d_amp in decoded.split("&"):
                        if not d_amp:
                            continue
                        rebuilt_semi: list[str] = []
                        for d_semi in d_amp.split(";"):
                            if not d_semi:
                                continue
                            if _is_sensitive_param_token(
                                d_semi, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                            ):
                                has_secret = True
                                continue
                            rebuilt_semi.append(d_semi)
                        if rebuilt_semi:
                            rebuilt_amp.append(";".join(rebuilt_semi))
                    if has_secret:
                        if rebuilt_amp:
                            semi_kept.append("&".join(rebuilt_amp))
                        continue
            semi_kept.append(semi_tok)
        if semi_kept:
            amp_kept.append(";".join(semi_kept))
    return "&".join(amp_kept)


def _scrub_fragment_part(
    part: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> str:
    """Scrub a single '?' component of a URL fragment across '/', ';', and '&' delimiters."""
    if not part:
        return ""
    if _is_sensitive_fragment_token(part):
        return ""
    if "/" not in part:
        return _scrub_delimited_fragment_params(
            part, extra_keys=extra_keys, extra_prefixes=extra_prefixes
        )
    raw_segments = part.split("/")
    kept_segments: list[str] = []
    for idx, seg in enumerate(raw_segments):
        if seg == "":
            if idx == 0:
                kept_segments.append("")
            continue
        cleaned_seg = _scrub_delimited_fragment_params(
            seg, extra_keys=extra_keys, extra_prefixes=extra_prefixes
        )
        if cleaned_seg:
            kept_segments.append(cleaned_seg)
    if not kept_segments or kept_segments == [""]:
        return ""
    return "/".join(kept_segments)


def scrub_uri_fragment(
    fragment: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> str:
    """Scrub sensitive key=value secrets inside a URL fragment while preserving benign anchors and SPA routes."""
    if not fragment:
        return ""
    if _is_sensitive_fragment_token(fragment):
        return ""
    if "?" in fragment:
        cleaned_parts = [
            _scrub_fragment_part(p, extra_keys=extra_keys, extra_prefixes=extra_prefixes)
            for p in fragment.split("?")
        ]
        non_empty = [p for p in cleaned_parts if p]
        return "?".join(non_empty)
    return _scrub_fragment_part(fragment, extra_keys=extra_keys, extra_prefixes=extra_prefixes)


def _scrub_embedded_semicolon_value(
    value: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> str:
    """Scrub sensitive ';key=val' or '&key=val' pairs embedded inside a decoded query value while preserving benign filters."""
    candidate = value
    if ";" not in candidate and "&" not in candidate:
        low = candidate.lower()
        if "%3b" not in low and "%26" not in low:
            return value
        decoded = unquote_plus(candidate)
        if ";" not in decoded and "&" not in decoded:
            return value
        candidate = decoded

    # First check semicolon-separated sub-parts
    if ";" in candidate:
        parts = candidate.split(";")
        has_secret = any(
            _is_sensitive_param_token(
                sp, extra_keys=extra_keys, extra_prefixes=extra_prefixes
            )
            for sp in parts[1:]
        )
        if has_secret:
            kept = [parts[0]]
            for sp in parts[1:]:
                if not sp or _is_sensitive_param_token(
                    sp, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                ):
                    continue
                kept.append(sp)
            candidate = ";".join(kept)
        elif "&" not in candidate:
            return value

    # Also check ampersand-separated sub-parts if present (e.g. %26token%3D...)
    if "&" in candidate:
        amp_parts = candidate.split("&")
        has_amp_secret = any(
            _is_sensitive_param_token(
                ap, extra_keys=extra_keys, extra_prefixes=extra_prefixes
            )
            for ap in amp_parts[1:]
        )
        if has_amp_secret:
            kept_amp = [amp_parts[0]]
            for ap in amp_parts[1:]:
                if not ap or _is_sensitive_param_token(
                    ap, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                ):
                    continue
                kept_amp.append(ap)
            return "&".join(kept_amp)
        if ";" not in value and "%3b" not in value.lower():
            return value

    return candidate


def scrub_uri_query(
    query: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> str:
    """Scrub sensitive key=value parameters from a URL query string across both '&' and ';' delimiters."""
    if not query:
        return ""
    kept_pairs: list[tuple[str, str]] = []
    for amp_part in query.split("&"):
        if not amp_part:
            continue
        if _is_sensitive_fragment_token(amp_part):
            continue
        if ";" in amp_part:
            semi_parts = amp_part.split(";")
            if any(
                _is_sensitive_param_token(
                    sp, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                )
                for sp in semi_parts
            ):
                for sp in semi_parts:
                    if not sp or _is_sensitive_param_token(
                        sp, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                    ):
                        continue
                    if "=" in sp:
                        for k, v in parse_qsl(sp, keep_blank_values=True):
                            if not _is_sensitive_fragment_token(k) and not _is_sensitive_key(
                                k, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                            ):
                                clean_v = _scrub_embedded_semicolon_value(
                                    v, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                                )
                                kept_pairs.append((k, clean_v))
                    else:
                        dec_sp = unquote_plus(sp)
                        if not _is_sensitive_fragment_token(dec_sp):
                            kept_pairs.append((dec_sp, ""))
                continue
        for k, v in parse_qsl(amp_part, keep_blank_values=True):
            if _is_sensitive_fragment_token(k) or _is_sensitive_key(
                k, extra_keys=extra_keys, extra_prefixes=extra_prefixes
            ):
                continue
            if (
                v == ""
                and "=" not in amp_part
                and _is_sensitive_param_token(
                    amp_part, extra_keys=extra_keys, extra_prefixes=extra_prefixes
                )
            ):
                continue
            clean_v = _scrub_embedded_semicolon_value(
                v, extra_keys=extra_keys, extra_prefixes=extra_prefixes
            )
            kept_pairs.append((k, clean_v))
    return urlencode(kept_pairs, doseq=True)


def strip_uri_userinfo(uri: str | None) -> str | None:
    """Strip embedded ``username:password@`` userinfo from a URI while preserving host & port (malformed-URI safe)."""
    if not uri:
        return uri
    try:
        parsed = urlparse(uri)
    except ValueError:
        if "://" not in uri:
            return uri
        scheme_part, _, rest = uri.partition("://")
        authority, sep, tail = rest.partition("/")
        if "@" not in authority:
            return uri
        safe_auth = authority.rsplit("@", 1)[-1]
        return f"{scheme_part}://{safe_auth}{sep}{tail}"
    if parsed.username is None and parsed.password is None and "@" not in parsed.netloc:
        return uri
    hostname = parsed.hostname or ""
    if not hostname:
        safe_netloc = parsed.netloc.rsplit("@", 1)[-1]
    else:
        host_part = f"[{hostname}]" if ":" in hostname else hostname
        try:
            port = parsed.port
        except ValueError:
            safe_netloc = parsed.netloc.rsplit("@", 1)[-1]
        else:
            safe_netloc = f"{host_part}:{port}" if port is not None else host_part
    return urlunparse(
        (
            parsed.scheme,
            safe_netloc,
            parsed.path,
            parsed.params,
            parsed.query,
            parsed.fragment,
        )
    )


def scrub_malformed_uri_secrets(
    raw: str,
    *,
    extra_keys: frozenset[str] = frozenset(),
    extra_prefixes: tuple[str, ...] = (),
) -> str:
    """Best-effort secret scrubber when ``urlparse`` raises ``ValueError`` (e.g. malformed IPv6 brackets)."""
    no_user = strip_uri_userinfo(raw) or raw
    before_frag, _, frag = no_user.partition("#")
    clean_frag = (
        scrub_uri_fragment(frag, extra_keys=extra_keys, extra_prefixes=extra_prefixes)
        if frag
        else ""
    )
    before_q, _, query = before_frag.partition("?")
    clean_q = (
        scrub_uri_query(query, extra_keys=extra_keys, extra_prefixes=extra_prefixes)
        if query
        else ""
    )
    if "://" in before_q:
        scheme_part, _, rest = before_q.partition("://")
        authority, sep, path_part = rest.partition("/")
        if path_part and (";" in path_part or "%3b" in path_part.lower()):
            clean_path, _ = scrub_uri_path_params(
                f"/{path_part}", "", extra_keys=extra_keys, extra_prefixes=extra_prefixes
            )
            before_q = f"{scheme_part}://{authority}{clean_path}"
        elif not sep and (";" in authority or "%3b" in authority.lower()):
            auth_head, _, auth_tail = authority.partition(";")
            cleaned_tail = _scrub_matrix_param_list(
                auth_tail, extra_keys=extra_keys, extra_prefixes=extra_prefixes
            )
            before_q = (
                f"{scheme_part}://{auth_head};{cleaned_tail}"
                if cleaned_tail
                else f"{scheme_part}://{auth_head}"
            )
    elif ";" in before_q or "%3b" in before_q.lower():
        before_q, _ = scrub_uri_path_params(
            before_q, "", extra_keys=extra_keys, extra_prefixes=extra_prefixes
        )
    out = before_q
    if clean_q:
        out = f"{out}?{clean_q}"
    if clean_frag:
        out = f"{out}#{clean_frag}"
    return out


def sanitize_uri_secrets(uri: str | None) -> str | None:
    """Strip credential/SAS/presigned query, path matrix, and fragment parameters while preserving POSIX path."""
    if uri is None:
        return None
    raw = to_posix_path(uri.strip())
    if not raw or (
        "?" not in raw
        and "#" not in raw
        and ";" not in raw
        and "%3b" not in raw.lower()
    ):
        return raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        return scrub_malformed_uri_secrets(raw)
    if (
        not parsed.query
        and not parsed.fragment
        and not parsed.params
        and ";" not in parsed.path
        and "%3b" not in parsed.path.lower()
    ):
        return raw
    clean_path, clean_params = scrub_uri_path_params(parsed.path, parsed.params)
    clean_query = scrub_uri_query(parsed.query) if parsed.query else ""
    clean_fragment = scrub_uri_fragment(parsed.fragment) if parsed.fragment else ""
    return urlunparse((parsed.scheme, parsed.netloc, clean_path, clean_params, clean_query, clean_fragment))


def normalize_uri_host_candidates(raw_host: str) -> tuple[str, tuple[str, ...]]:
    """Normalize a hostname via NFKC + IDNA (punycode) so Unicode homoglyphs cannot bypass SSRF guards."""
    bare = (raw_host or "").strip("[]").split("%", 1)[0]
    if not bare:
        raise ValidationError("URI missing host")
    nfkc_host = unicodedata.normalize("NFKC", bare).rstrip(".").lower()
    if ":" in nfkc_host:
        if not nfkc_host.isascii():
            raise ValidationError(f"Invalid URI hostname: {raw_host}")
        return nfkc_host, (nfkc_host,)
    try:
        idna_raw = bare.encode("idna").decode("ascii").rstrip(".").lower()
        idna_nfkc = nfkc_host.encode("idna").decode("ascii").rstrip(".").lower()
    except UnicodeError as exc:
        raise ValidationError(f"Invalid URI hostname: {raw_host}") from exc
    if not idna_raw:
        raise ValidationError("URI missing host")
    return idna_raw, tuple(dict.fromkeys((nfkc_host, idna_raw, idna_nfkc)))


_IPV4_PART_RE = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")
_AWS_IPV6_IMDS_NET = ipaddress.IPv6Network("fd00:ec2::/32")
_RFC8215_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")
_BLOCKED_SSRF_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        "metadata.azure.internal",
        "metadata.aws.internal",
    }
)
_BLOCKED_SSRF_SUFFIXES = (
    ".localhost",
    ".internal",
    ".local",
    ".metadata.google.internal",
    ".metadata.goog",
    ".instance-data.ec2.internal",
    ".metadata.azure.internal",
    ".metadata.aws.internal",
)
_BLOCKED_SSRF_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.IPv4Address("100.100.100.200"),
        ipaddress.IPv4Address("192.0.0.192"),
        ipaddress.IPv6Address("fd00:ec2::254"),
    }
)


def parse_ip_host(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard IPv4/IPv6 or BSD-style 1-to-4-part numeric IPv4 (decimal/hex/octal).

    Raises ``ValidationError`` fail-closed if the host looks like a numeric IPv4 literal
    with invalid octal digits (e.g. ``08``) or out-of-range segments.
    """
    bare = host.split("%", 1)[0]
    try:
        return ipaddress.ip_address(bare)
    except ValueError:
        pass

    parts = bare.split(".")
    if not (1 <= len(parts) <= 4) or not all(_IPV4_PART_RE.match(p) for p in parts):
        return None

    nums: list[int] = []
    for part in parts:
        try:
            if part.startswith("0x"):
                if len(part) == 2:
                    raise ValidationError(f"Blocked invalid hex IP host: {host}")
                val = int(part, 16)
            elif len(part) > 1 and part.startswith("0"):
                val = int(part, 8)
            else:
                val = int(part, 10)
        except ValueError as exc:
            raise ValidationError(f"Blocked invalid numeric IP host: {host}") from exc
        if val < 0:
            raise ValidationError(f"Blocked invalid numeric IP host: {host}")
        nums.append(val)

    if len(nums) == 1:
        if nums[0] > 0xFFFFFFFF:
            raise ValidationError(f"Blocked out-of-range numeric IP host: {host}")
        addr_int = nums[0]
    elif len(nums) == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            raise ValidationError(f"Blocked out-of-range numeric IP host: {host}")
        addr_int = (nums[0] << 24) | nums[1]
    elif len(nums) == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            raise ValidationError(f"Blocked out-of-range numeric IP host: {host}")
        addr_int = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    else:
        if any(n > 0xFF for n in nums):
            raise ValidationError(f"Blocked out-of-range numeric IP host: {host}")
        addr_int = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    return ipaddress.IPv4Address(addr_int)


def extract_embedded_ipv4s(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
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
    if ip in _RFC8215_NAT64_LOCAL_NET:
        out.append(ipaddress.IPv4Address(lo))
    return out


def is_non_global_or_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP (or any IPv6-embedded IPv4) is non-global, loopback, private, link-local, or cloud metadata."""
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.teredo is not None:
            return True
        candidates.extend(extract_embedded_ipv4s(ip))
    for cand in candidates:
        if (
            not cand.is_global
            or cand.is_loopback
            or cand.is_link_local
            or cand.is_private
            or cand.is_reserved
            or cand.is_multicast
            or cand.is_unspecified
            or cand in _BLOCKED_SSRF_IPS
            or (isinstance(cand, ipaddress.IPv6Address) and cand in _AWS_IPV6_IMDS_NET)
        ):
            return True
    return False


def validate_no_ssrf(uri: str | None) -> str | None:
    """Validate that a URI does not target loopback, link-local/cloud metadata, private IPs, or dangerous schemes."""
    if uri is None:
        return None
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in uri):
        raise ValidationError("Blocked control character in URI")
    raw_stripped = uri.strip()
    if not raw_stripped:
        return ""
    if "\\" in raw_stripped:
        raise ValidationError(f"Blocked forbidden backslash in URI: {raw_stripped}")
    try:
        urlparse(raw_stripped)
    except ValueError as exc:
        raise ValidationError(f"Malformed URI: {exc}") from exc
    cleaned = sanitize_uri_secrets(raw_stripped)
    assert cleaned is not None
    if not cleaned:
        return cleaned

    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Malformed URI: {exc}") from exc
    scheme = parsed.scheme.lower()
    if len(scheme) == 1 and scheme.isalpha() and cleaned[1:2] == ":":
        raise ValidationError(f"Blocked forbidden local filesystem path: {cleaned}")
    if cleaned.startswith("/") or cleaned.startswith(".."):
        raise ValidationError(f"Blocked forbidden absolute/traversal path: {cleaned}")
    if not scheme and (".." in cleaned.split("/") or ".." in parsed.path.split("/")):
        raise ValidationError(f"Blocked forbidden traversal path: {cleaned}")
    if scheme in _FORBIDDEN_SSRF_SCHEMES:
        raise ValidationError(f"Blocked forbidden URI scheme: {scheme}")
    if scheme and scheme not in _ALLOWED_URI_SCHEMES:
        raise ValidationError(f"Unsupported URI scheme: {scheme}")

    if scheme in ("http", "https"):
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValidationError(f"Invalid port in URI: {exc}") from exc
        if port is not None and not (1 <= port <= 65535):
            raise ValidationError(f"Port out of range in URI: {port}")
        raw_host = (parsed.hostname or "").strip()
        if not raw_host:
            raise ValidationError("HTTP(S) URI missing host")
        _idna_host, candidates = normalize_uri_host_candidates(raw_host)
        for cand_host in candidates:
            if (
                not cand_host
                or cand_host in _BLOCKED_SSRF_HOSTS
                or any(cand_host.endswith(suffix) for suffix in _BLOCKED_SSRF_SUFFIXES)
            ):
                raise ValidationError(f"Blocked SSRF host: {cand_host}")
            ip = parse_ip_host(cand_host)
            if ip is not None and is_non_global_or_blocked_ip(ip):
                raise ValidationError(f"Blocked SSRF IP address: {cand_host}")
    return cleaned


def wall_allows(principal_wall: WallSide | str, record_wall: WallSide | str) -> bool:
    """Enforce the ADR-003 §2 wall_side information-barrier matrix."""
    pw = principal_wall.value if isinstance(principal_wall, WallSide) else str(principal_wall)
    rw = record_wall.value if isinstance(record_wall, WallSide) else str(record_wall)
    if pw == WallSide.above_the_wall.value:
        return True
    if pw == WallSide.private_side.value:
        return rw in (WallSide.public_side.value, WallSide.private_side.value)
    return rw == WallSide.public_side.value


class PolicyEngine:
    """Authoritative fail-closed PolicyPort implementation (ADR-003)."""

    def is_memory_allowed(self, principal: Principal) -> bool:
        """Personal memory & user/user_x_skill claims are enabled ONLY for active OBO direct sessions."""
        if principal.revoked:
            return False
        return principal.actor_mode == "obo" and principal.channel_mode == "direct"

    def can_read_record(
        self,
        principal: Principal,
        *,
        wall_side: WallSide | str,
        read_acl_groups: list[str] | frozenset[str] | set[str],
    ) -> bool:
        """Generic fail-closed record-level check (wall_side barrier + group intersection + not revoked)."""
        if principal.revoked:
            return False
        if not wall_allows(principal.wall_side, wall_side):
            return False
        if not read_acl_groups:
            return False
        return bool(principal.groups.intersection(read_acl_groups))

    def can_read_entity(self, principal: Principal, entity: Entity) -> bool:
        return self.can_read_record(
            principal,
            wall_side=entity.wall_side,
            read_acl_groups=entity.read_acl_groups,
        )

    def can_read_claim(self, principal: Principal, claim: Claim) -> bool:
        if principal.revoked:
            return False
        if claim.scope_type in ("user", "user_x_skill"):
            if not self.is_memory_allowed(principal):
                return False
            if claim.scope_type == "user" and claim.scope_id != principal.user_id:
                return False
            if claim.scope_type == "user_x_skill" and not claim.scope_id.startswith(f"{principal.user_id}:"):
                return False
        if not wall_allows(principal.wall_side, claim.acl.wall_side):
            return False
        if not claim.acl.read_acl_groups:
            return False
        return bool(principal.groups.intersection(claim.acl.read_acl_groups))

    def can_read_evidence(self, principal: Principal, claim: Claim) -> bool:
        if not self.can_read_claim(principal, claim):
            return False
        ev_groups = claim.acl.evidence_acl_groups
        if not ev_groups:
            return True
        return bool(principal.groups.intersection(ev_groups))

    def sanitize_claim_for_principal(self, principal: Principal, claim: Claim) -> Claim | None:
        """Return caller-safe deep copy of claim with server-side evidence redaction, or None if unauthorized."""
        if not self.can_read_claim(principal, claim):
            return None
        sanitized = clone_model(claim)
        if self.can_read_evidence(principal, claim):
            sanitized.evidence_redacted = False
            sanitized.evidence_redaction_label = None
            sanitized.evidence_request_group = None
            if sanitized.provenance.evidence_uri:
                sanitized.provenance.evidence_uri = sanitize_uri_secrets(sanitized.provenance.evidence_uri)
        else:
            sanitized.provenance.evidence_uri = None
            sanitized.provenance.excerpt = None
            sanitized.provenance.span_locator = None
            sanitized.evidence_redacted = True
            sanitized.evidence_redaction_label = REDACTED_EVIDENCE_LABEL
            sanitized.evidence_request_group = (
                claim.acl.evidence_acl_groups[0] if claim.acl.evidence_acl_groups else "compliance-oversight"
            )
        return sanitized

    def sanitize_lineage_for_principal(
        self, principal: Principal, event: EntityLineageEvent
    ) -> EntityLineageEvent | None:
        """Filter and redact lineage event evidence URI when evidence_acl_groups fails."""
        if not self.can_read_record(
            principal, wall_side=event.wall_side, read_acl_groups=event.read_acl_groups
        ):
            return None
        sanitized = clone_model(event)
        ev_groups = event.evidence_acl_groups
        if ev_groups and not principal.groups.intersection(ev_groups):
            sanitized.evidence_uri = None
            sanitized.evidence_redacted = True
            sanitized.evidence_redaction_label = REDACTED_EVIDENCE_LABEL
        else:
            sanitized.evidence_redacted = False
            sanitized.evidence_redaction_label = None
            if sanitized.evidence_uri:
                sanitized.evidence_uri = sanitize_uri_secrets(sanitized.evidence_uri)
        return sanitized

    def authorize_write(
        self,
        principal: Principal,
        *,
        target_entity: Entity,
        scope_type: str,
        epistemic_status: str,
        force_supersede: bool,
        is_mandatory: bool = False,
        resolving_conflict: bool = False,
    ) -> None:
        """Enforce steward write RBAC, wall barriers, surface gating, and anti-poisoning quarantine."""
        if principal.revoked:
            raise AuthenticationError("Revoked principal cannot perform write operations")

        if scope_type in ("user", "user_x_skill"):
            if not self.is_memory_allowed(principal):
                raise SurfacePolicyError(
                    "Personal memory writes are disabled on shared channels and service identities"
                )
            if not self.can_read_entity(principal, target_entity):
                raise AuthorizationError("Caller lacks read access to target entity")
            return

        if not wall_allows(principal.wall_side, target_entity.wall_side):
            raise AuthorizationError("Information barrier prohibits writing across wall_side")

        if not self.can_read_entity(principal, target_entity):
            raise AuthorizationError("Caller lacks access to target entity")

        is_privileged = (
            epistemic_status == "approved_fact"
            or is_mandatory
            or force_supersede
            or resolving_conflict
        )
        if is_privileged:
            if (
                principal.actor_mode == "service"
                or not target_entity.write_acl_groups
                or not principal.groups.intersection(target_entity.write_acl_groups)
            ):
                raise AuthorizationError(
                    "Steward write authorization required for approved_fact, mandatory directives, "
                    "force_supersede, or conflict resolution"
                )

    def authorize_memory_access(self, principal: Principal, *, owner_user_id: str | None = None) -> None:
        """Enforce OBO + direct-channel surface gate and strict caller ownership for personal memory."""
        if principal.revoked:
            raise AuthenticationError("Revoked principal cannot access personal memory")
        if not self.is_memory_allowed(principal):
            raise SurfacePolicyError(
                "Personal memory and watchlists are automatically disabled in shared channels or service mode"
            )
        if owner_user_id is not None and owner_user_id != principal.user_id:
            raise AuthorizationError("Personal memory is strictly isolated to its owner")

    def can_access_snapshot_partition(
        self, principal: Principal, acl_tier: str, wall_side: WallSide | str
    ) -> bool:
        """Check whether a principal may download/load a compiled (acl_tier, wall_side) snapshot."""
        if principal.revoked:
            return False
        if not wall_allows(principal.wall_side, wall_side):
            return False
        return acl_tier in principal.groups

    def allowed_snapshot_partitions(self, principal: Principal) -> list[tuple[str, str]]:
        """Return ordered (acl_tier, wall_side) snapshot partitions accessible to ``principal``."""
        if principal.revoked:
            return []
        wall_candidates = [WallSide.public_side.value]
        if wall_allows(principal.wall_side, WallSide.private_side):
            wall_candidates.append(WallSide.private_side.value)
        if wall_allows(principal.wall_side, WallSide.above_the_wall):
            wall_candidates.append(WallSide.above_the_wall.value)

        preferred_tiers = [
            "firm-all",
            "custodian-legal-docs",
            "private-credit-deal-team",
            "mnpi-project-cobalt",
            "fund-stewards",
            "compliance-oversight",
        ]
        partitions: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for tier in preferred_tiers:
            if tier not in principal.groups:
                continue
            for ws in wall_candidates:
                if tier == "firm-all" and ws != WallSide.public_side.value:
                    continue
                if tier in ("private-credit-deal-team", "mnpi-project-cobalt") and ws == WallSide.public_side.value:
                    continue
                pair = (tier, ws)
                if pair not in seen:
                    seen.add(pair)
                    partitions.append(pair)
        return partitions

    def claim_eligible_for_partition(self, claim: Claim, *, acl_tier: str, wall_side: WallSide | str) -> bool:
        """Determine whether a claim may be physically stored inside a compiled (acl_tier, wall_side) snapshot.

        Enforces:
        - NEVER include personal (`user`, `user_x_skill`, `run`) claims in shared snapshots.
        - NEVER include quarantined (`unverified_observation`, `candidate_sop`) or `revoked` claims.
        - Strict wall_side isolation: a `public_side` snapshot NEVER contains `private_side` or `above_the_wall` claims!
        - Strict ACL tier match: `acl_tier` must be in `claim.acl.read_acl_groups` (or `"firm-all"` is included when
          compiling a broader `private_side` / `above_the_wall` partition only if `wall_allows(wall_side, claim.acl.wall_side)`
          and `claim.acl.read_acl_groups` contains either `acl_tier` or `"firm-all"`).
        """
        if claim.scope_type in ("user", "user_x_skill", "run"):
            return False
        if claim.epistemic_status in ("unverified_observation", "candidate_sop", "revoked"):
            return False
        ws = wall_side.value if isinstance(wall_side, WallSide) else str(wall_side)
        if not wall_allows(ws, claim.acl.wall_side):
            return False
        if acl_tier == "firm-all":
            return "firm-all" in claim.acl.read_acl_groups
        return acl_tier in claim.acl.read_acl_groups or "firm-all" in claim.acl.read_acl_groups

    def entity_eligible_for_partition(self, entity: Entity, *, acl_tier: str, wall_side: WallSide | str) -> bool:
        """Determine whether an entity may be physically stored inside a compiled (acl_tier, wall_side) snapshot."""
        ws = wall_side.value if isinstance(wall_side, WallSide) else str(wall_side)
        if not wall_allows(ws, entity.wall_side):
            return False
        if acl_tier == "firm-all":
            return "firm-all" in entity.read_acl_groups
        return acl_tier in entity.read_acl_groups or "firm-all" in entity.read_acl_groups

    def evidence_allowed_in_partition(self, claim: Claim, *, acl_tier: str) -> bool:
        """Determine whether raw evidence_uri/excerpt may be stored inside a compiled snapshot for ``acl_tier``."""
        ev_groups = claim.acl.evidence_acl_groups
        if not ev_groups:
            return True
        if acl_tier in ev_groups:
            return True
        if "firm-all" in ev_groups:
            return True
        return False


# ---------------------------------------------------------------------------
# Principal Directory, Entra >200-Group Overage Resolver & JWT Verifier
# ---------------------------------------------------------------------------


class MockDirectoryGroupResolver:
    """Deterministic Entra >200-group overage resolver backed by fixtures/principals.json."""

    def __init__(
        self,
        principals_path: Path | str | None = None,
        *,
        fail_mode: bool = False,
        cache_ttl_seconds: float = 60.0,
    ) -> None:
        self._fail_mode = fail_mode
        self._cache: TTLCache[tuple[str, int], frozenset[str]] = TTLCache(
            maxsize=512, ttl=cache_ttl_seconds
        )
        self._directory: dict[str, frozenset[str]] = {}
        if principals_path is not None:
            self.load_from_file(Path(principals_path))

    def set_fail_mode(self, fail_mode: bool) -> None:
        self._fail_mode = fail_mode

    def load_from_file(self, path: Path) -> None:
        doc = json.loads(path.read_text(encoding="utf-8"))
        for entry in doc.get("principals", []):
            uid = entry["user_id"]
            if entry.get("groups_overage"):
                core = list(entry.get("directory_core_groups", []))
                prefix = entry.get("directory_extra_group_prefix", "entra-sec-committee-")
                count = int(entry.get("directory_extra_group_count", 0))
                extra = [f"{prefix}{i:03d}" for i in range(1, count + 1)]
                self._directory[uid] = frozenset(core + extra)
            else:
                self._directory[uid] = frozenset(entry.get("groups", []))

    def register_user_groups(self, user_id: str, groups: set[str] | frozenset[str] | list[str]) -> None:
        self._directory[user_id] = frozenset(groups)

    def resolve_groups(self, user_id: str, *, policy_epoch: int = 1) -> frozenset[str]:
        if self._fail_mode:
            raise DirectoryUnavailableError(
                f"Entra group overage directory lookup failed for {user_id} (fail-closed)"
            )
        cache_key = (user_id, policy_epoch)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached
        if user_id not in self._directory:
            raise DirectoryUnavailableError(
                f"Entra group overage directory has no record for {user_id} (fail-closed)"
            )
        resolved = self._directory[user_id]
        self._cache[cache_key] = resolved
        return resolved


class PrincipalDirectory:
    """Loads seeded local mock personas and resolves principals cleanly for local dev and tests."""

    def __init__(
        self,
        principals_path: Path | str | None = None,
        *,
        group_resolver: MockDirectoryGroupResolver | None = None,
    ) -> None:
        self._raw_principals: dict[str, dict[str, Any]] = {}
        self.canaries: list[dict[str, Any]] = []
        self.expected_visibility: dict[str, dict[str, Any]] = {}
        self.group_resolver = group_resolver or MockDirectoryGroupResolver()
        if principals_path is not None:
            self.load_from_file(Path(principals_path))

    @classmethod
    def from_default_fixtures(cls, repo_root: Path | None = None) -> PrincipalDirectory:
        root = repo_root or Path(__file__).resolve().parents[3]
        path = root / "fixtures" / "principals.json"
        return cls(path)

    def load_from_file(self, path: Path) -> None:
        doc = json.loads(path.read_text(encoding="utf-8"))
        self._raw_principals = {p["user_id"]: p for p in doc.get("principals", [])}
        self.canaries = list(doc.get("canaries", []))
        self.expected_visibility = dict(doc.get("expected_visibility", {}))
        self.group_resolver.load_from_file(path)

    def list_personas(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for p in self._raw_principals.values():
            result.append(
                {
                    "user_id": p["user_id"],
                    "display_name": p["display_name"],
                    "email": p["email"],
                    "role_summary": p.get("role_summary", ""),
                    "roles": list(p.get("roles", [])),
                    "wall_side": p["wall_side"],
                    "revoked": bool(p.get("revoked", False)),
                    "groups_overage": bool(p.get("groups_overage", False)),
                }
            )
        return result

    def resolve_mock_principal(
        self,
        user_id: str,
        *,
        actor_mode: ActorMode = "obo",
        channel_mode: ChannelMode = "direct",
        force_overage: bool = False,
        policy_epoch: int = 1,
        revoked_override: bool | None = None,
    ) -> Principal:
        if os.environ.get("ENVIRONMENT", "").lower() == "production":
            raise AuthenticationError("AUTH_MODE=mock is prohibited when ENVIRONMENT=production")

        # Support synthetic service identity
        if actor_mode == "service" and user_id not in self._raw_principals:
            return Principal(
                user_id=user_id,
                display_name=f"Service Principal ({user_id})",
                email=f"{user_id.replace(':', '_')}@service.meridian.local",
                roles=frozenset({"service_runtime"}),
                groups=frozenset({"firm-all"}),
                wall_side=WallSide.public_side,
                auth_mode="local_mock",
                actor_mode="service",
                channel_mode=channel_mode,
                revoked=bool(revoked_override) if revoked_override is not None else False,
            )

        raw = self._raw_principals.get(user_id)
        if raw is None:
            raise AuthenticationError(f"Unknown mock principal: {user_id}")

        is_overage = bool(raw.get("groups_overage", False)) or force_overage
        groups_overage_resolved = False
        if is_overage:
            groups = self.group_resolver.resolve_groups(user_id, policy_epoch=policy_epoch)
            groups_overage_resolved = True
        else:
            groups = frozenset(raw.get("groups", []))

        revoked = bool(raw.get("revoked", False))
        if revoked_override is not None:
            revoked = revoked or revoked_override

        return Principal(
            user_id=raw["user_id"],
            display_name=raw["display_name"],
            email=raw["email"],
            roles=frozenset(raw.get("roles", [])),
            groups=groups,
            wall_side=WallSide(raw["wall_side"]),
            auth_mode="local_mock",
            actor_mode=actor_mode,
            channel_mode=channel_mode,
            revoked=revoked,
            groups_overage_resolved=groups_overage_resolved,
        )


class EntraAuthVerifier:
    """Local Entra OIDC RS256/JWKS JWT verifier with >200-group overage handling and mock fallback."""

    def __init__(
        self,
        *,
        jwks_url: str | None = None,
        public_key_pem: str | bytes | None = None,
        hs256_secret: str | None = None,
        issuer: str | None = None,
        audience: str | None = None,
        group_resolver: MockDirectoryGroupResolver | None = None,
        jwks_cache_ttl: int = 3600,
    ) -> None:
        self._jwks_url = jwks_url
        self._public_key_pem = public_key_pem
        self._hs256_secret = hs256_secret
        self._issuer = issuer
        self._audience = audience
        self._group_resolver = group_resolver
        self._jwk_client = (
            jwt.PyJWKClient(jwks_url, lifespan=jwks_cache_ttl) if jwks_url else None
        )

    def verify_jwt(
        self,
        token: str,
        *,
        policy_epoch: int = 1,
        actor_mode: ActorMode | None = None,
        channel_mode: ChannelMode = "direct",
    ) -> Principal:
        """Validate JWT locally (RS256 via JWKS/PEM or HS256 in non-prod) and resolve >200-group overage."""
        try:
            header = jwt.get_unverified_header(token)
            alg = str(header.get("alg", "RS256"))
            if alg == "RS256":
                if self._public_key_pem is not None:
                    key: Any = self._public_key_pem
                elif self._jwk_client is not None:
                    key = self._jwk_client.get_signing_key_from_jwt(token).key
                else:
                    raise AuthenticationError("RS256 verifier has no JWKS URL or public key configured")
                algorithms = ["RS256"]
            elif alg == "HS256":
                if os.environ.get("ENVIRONMENT", "").lower() == "production":
                    raise AuthenticationError("HS256 test tokens are prohibited in production")
                if not self._hs256_secret:
                    raise AuthenticationError("HS256 secret not configured")
                key = self._hs256_secret
                algorithms = ["HS256"]
            else:
                raise AuthenticationError(f"Unsupported JWT signing algorithm: {alg}")

            decode_kwargs: dict[str, Any] = {
                "algorithms": algorithms,
                "options": {
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_aud": self._audience is not None,
                    "verify_iss": self._issuer is not None,
                },
            }
            if self._audience is not None:
                decode_kwargs["audience"] = self._audience
            if self._issuer is not None:
                decode_kwargs["issuer"] = self._issuer

            claims: dict[str, Any] = jwt.decode(token, key, **decode_kwargs)
        except AuthenticationError:
            raise
        except jwt.PyJWTError as exc:
            raise AuthenticationError(f"JWT validation failed: {exc}") from exc

        user_id = str(claims.get("sub") or claims.get("oid") or "").strip()
        if not user_id:
            raise AuthenticationError("JWT missing sub/oid claim")

        # Detect Entra >200-group overage (_claim_names.groups or hasgroups == True)
        claim_names = claims.get("_claim_names") or {}
        has_overage = bool(claims.get("hasgroups")) or (
            isinstance(claim_names, dict) and "groups" in claim_names
        )

        groups_overage_resolved = False
        if has_overage:
            if self._group_resolver is None:
                raise DirectoryUnavailableError(
                    "Entra group overage detected but no GroupResolver is configured (fail-closed)"
                )
            groups = self._group_resolver.resolve_groups(user_id, policy_epoch=policy_epoch)
            groups_overage_resolved = True
        else:
            raw_groups = claims.get("groups") or []
            groups = frozenset(str(g) for g in raw_groups)

        wall_raw = str(claims.get("wall_side") or WallSide.public_side.value)
        try:
            wall_side = WallSide(wall_raw)
        except ValueError as exc:
            raise AuthenticationError(f"Invalid wall_side claim: {wall_raw}") from exc

        resolved_actor: ActorMode = actor_mode or (
            "service" if claims.get("actor_mode") == "service" or claims.get("idtyp") == "app" else "obo"
        )
        roles = frozenset(str(r) for r in (claims.get("roles") or []))

        return Principal(
            user_id=user_id,
            display_name=str(claims.get("name") or user_id),
            email=str(claims.get("preferred_username") or claims.get("email") or f"{user_id}@meridian.local"),
            roles=roles,
            groups=groups,
            wall_side=wall_side,
            auth_mode="entra_jwt",
            actor_mode=resolved_actor,
            channel_mode=channel_mode,
            revoked=False,
            groups_overage_resolved=groups_overage_resolved,
            token_jti=claims.get("jti"),
        )


def make_local_test_jwt(
    principal: Principal,
    *,
    private_key_pem: str | bytes | None = None,
    hs256_secret: str | None = None,
    issuer: str = "https://login.microsoftonline.com/meridian-tenant/v2.0",
    audience: str = "api://enterprise-context-lake",
    groups_overage: bool = False,
    ttl_seconds: int = 3600,
) -> str:
    """Helper for generating signed RS256 or HS256 test JWTs (including Entra overage tokens)."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": principal.user_id,
        "oid": principal.user_id,
        "name": principal.display_name,
        "preferred_username": principal.email,
        "roles": sorted(principal.roles),
        "wall_side": principal.wall_side.value,
        "actor_mode": principal.actor_mode,
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "nbf": now - 5,
        "exp": now + ttl_seconds,
        "jti": principal.token_jti or f"jti-{principal.user_id}-{now}",
    }
    if groups_overage:
        payload["hasgroups"] = True
        payload["_claim_names"] = {"groups": "src1"}
        payload["_claim_sources"] = {
            "src1": {"endpoint": f"https://graph.microsoft.com/v1.0/users/{principal.user_id}/getMemberObjects"}
        }
    else:
        payload["groups"] = sorted(principal.groups)

    if private_key_pem is not None:
        return jwt.encode(payload, private_key_pem, algorithm="RS256")
    if hs256_secret is not None:
        return jwt.encode(payload, hs256_secret, algorithm="HS256")
    raise ValueError("Provide either private_key_pem or hs256_secret")
