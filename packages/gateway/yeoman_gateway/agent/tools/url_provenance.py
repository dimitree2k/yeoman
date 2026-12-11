"""Canonical URL and redirect provenance rules for web tools."""

from __future__ import annotations

import ipaddress
from urllib.parse import SplitResult, urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _canonical_host(host: str, *, strip_www: bool) -> str | None:
    candidate = host.rstrip(".").lower()
    if not candidate:
        return None
    try:
        canonical = ipaddress.ip_address(candidate).compressed.lower()
    except ValueError:
        try:
            canonical = candidate.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return None
    if strip_www and canonical.startswith("www."):
        canonical = canonical[4:]
    return canonical or None


def _parse_http_url(raw_url: str) -> tuple[SplitResult, str] | None:
    try:
        parsed = urlsplit(raw_url)
        scheme = parsed.scheme.lower()
        if (
            scheme not in _DEFAULT_PORTS
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        host = _canonical_host(parsed.hostname, strip_www=False)
        if host is None:
            return None
        parsed.port
    except ValueError:
        return None
    return parsed, host


def provenance_transition_error(
    requested_url: str,
    final_url: str,
) -> str | None:
    """Return a stable error code unless final URL is a safe same-host transition."""
    requested_result = _parse_http_url(requested_url)
    final_result = _parse_http_url(final_url)
    if requested_result is None or final_result is None:
        return "invalid_provenance_url"
    requested, requested_host = requested_result
    final, final_host = final_result
    if (
        _canonical_host(requested_host, strip_www=True)
        != _canonical_host(final_host, strip_www=True)
    ):
        return "cross_host_redirect"
    requested_scheme = requested.scheme.lower()
    final_scheme = final.scheme.lower()
    if (
        requested.port is not None
        and requested.port != _DEFAULT_PORTS[requested_scheme]
    ) or (
        final.port is not None
        and final.port != _DEFAULT_PORTS[final_scheme]
    ):
        return "unsafe_port_redirect"
    requested_port = requested.port or _DEFAULT_PORTS[requested_scheme]
    final_port = final.port or _DEFAULT_PORTS[final_scheme]
    if requested_scheme == "https" and final_scheme == "http":
        return "scheme_downgrade"
    if requested_scheme == final_scheme:
        return (
            None
            if requested_port == final_port
            else "unsafe_port_redirect"
        )
    if requested_scheme == "http" and final_scheme == "https":
        return (
            None
            if requested_port == 80 and final_port == 443
            else "unsafe_port_redirect"
        )
    return "invalid_provenance_url"
