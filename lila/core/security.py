"""Lila Framework Security Utilities.
Provides HTML-parser-based sanitization, path traversal checks, proxy-aware
client IP extraction (Nginx / reverse proxy / Desktop), and security headers.
"""

from __future__ import annotations

import html
import ipaddress
import os
import posixpath
import re
from html.parser import HTMLParser
from functools import lru_cache
from typing import Any, Iterable, Optional, Set


DANGEROUS_PATTERNS = re.compile(
    r"(<\s*(?:script|iframe|object|embed|svg|math|base|meta|link|form)\b|"
    r"(?:javascript|vbscript|data)\s*:|"
    r"\bon[a-z]+\s*=)",
    re.IGNORECASE,
)

_STRIP_CONTENT_TAGS: Set[str] = {"script", "style", "iframe", "object", "embed", "noscript", "template"}
_BLOCKED_TAGS: Set[str] = {
    "script", "style", "iframe", "object", "embed", "svg", "math",
    "base", "meta", "link", "form", "input", "button", "textarea", "select", "applet", "frame", "frameset",
}
_URL_ATTRS: Set[str] = {"href", "src", "action", "formaction", "xlink:href", "poster", "data", "background"}
_SAFE_URL_SCHEMES = ("http://", "https://", "mailto:", "tel:", "/", "#")
_VOID_TAGS: Set[str] = {"br", "hr", "img", "wbr"}


def _is_safe_attr_url(raw: str) -> bool:
    cleaned = re.sub(r"[\x00-\x20\u00a0]+", "", html.unescape(raw or "")).strip()
    if not cleaned:
        return True
    if cleaned.startswith("//"):
        return False
    lower = cleaned.lower()
    if ":" not in cleaned.split("/", 1)[0]:
        return True  # relative path without scheme
    return any(lower.startswith(scheme) for scheme in _SAFE_URL_SCHEMES)


class _SafeHTMLSanitizer(HTMLParser):
    """Stdlib HTMLParser sanitizer stripping active/executable tags and attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._out: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _STRIP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0 or t in _BLOCKED_TAGS:
            return
        safe_attrs: list[str] = []
        for attr_name, attr_val in attrs:
            an = (attr_name or "").lower().strip()
            if not an or an.startswith("on") or an == "srcdoc":
                continue
            val = "" if attr_val is None else str(attr_val)
            if an in _URL_ATTRS and not _is_safe_attr_url(val):
                continue
            if an == "style" and re.search(r"expression\s*\(|javascript\s*:|url\s*\(\s*['\"]?\s*(?:javascript|data):", val, re.IGNORECASE):
                continue
            if attr_val is None:
                safe_attrs.append(f" {an}")
            else:
                safe_attrs.append(f' {an}="{html.escape(val, quote=True)}"')
        self._out.append(f"<{t}{''.join(safe_attrs)}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _STRIP_CONTENT_TAGS or t in _BLOCKED_TAGS or self._skip_depth > 0:
            return
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _STRIP_CONTENT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or t in _BLOCKED_TAGS or t in _VOID_TAGS:
            return
        self._out.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._out.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._out.append(f"&#{name};")

    def get_html(self) -> str:
        return "".join(self._out)


# ─── Proxy-aware Client IP extraction (Nginx / Cloudflare / Desktop) ─────────

def _parse_trusted_proxies(raw: Optional[str] = None) -> tuple[bool, tuple]:
    """Parses comma-separated trusted proxy IPs / CIDRs (or '*').

    Defaults to loopback (127.0.0.1, ::1) so standard Nginx-on-same-host setups
    work automatically while Desktop (.exe / localhost without X-Forwarded-For)
    still resolves to 127.0.0.1 and untrusted direct internet peers cannot spoof
    X-Forwarded-For.
    """
    if raw is None:
        raw = os.environ.get("TRUSTED_PROXIES") or os.environ.get("LILA_FORWARDED_ALLOW_IPS")
        if raw is None:
            try:
                from lila.core.config import ENV_CONFIG
                raw = ENV_CONFIG.get("TRUSTED_PROXIES") or ENV_CONFIG.get("LILA_FORWARDED_ALLOW_IPS")
            except Exception:
                raw = None
    return _parse_proxy_spec(str(raw if raw is not None else "127.0.0.1,::1").strip())


@lru_cache(maxsize=32)
def _parse_proxy_spec(spec: str) -> tuple[bool, tuple]:
    """Runs on every request: the same text is parsed only once."""
    if not spec or spec.lower() in ("none", "false", "0", "off"):
        return False, ()
    if spec == "*":
        return True, ()
    entries: list[Any] = []
    for part in spec.split(","):
        token = part.strip()
        if not token:
            continue
        if token.lower() == "localhost":
            entries.append(ipaddress.ip_network("127.0.0.1/32"))
            entries.append(ipaddress.ip_network("::1/128"))
            continue
        try:
            if "/" in token:
                entries.append(ipaddress.ip_network(token, strict=False))
            else:
                entries.append(ipaddress.ip_address(token))
        except ValueError:
            entries.append(token)
    return False, tuple(entries)


def _is_trusted_ip(ip_str: str, trust_all: bool, entries: Iterable[Any]) -> bool:
    if trust_all:
        return True
    if not ip_str:
        return False
    cleaned = ip_str.strip()
    if cleaned == "testclient":
        return False
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return any(isinstance(e, str) and e == cleaned for e in entries)
    for entry in entries:
        if isinstance(entry, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            if addr in entry:
                return True
        elif isinstance(entry, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            if addr == entry:
                return True
    return False


def _header_value(source: Any, name: str) -> str:
    if isinstance(source, dict):
        target = name.lower().encode("latin-1")
        for k, v in source.get("headers", []):
            if k.lower() == target:
                return v.decode("latin-1").strip()
        return ""
    headers = getattr(source, "headers", None)
    if headers is not None:
        return str(headers.get(name, "") or "").strip()
    return ""


def _peer_ip(source: Any) -> str:
    if isinstance(source, dict):
        client = source.get("client")
        if client and len(client) >= 1 and client[0]:
            return str(client[0]).strip()
        return "unknown"
    client = getattr(source, "client", None)
    if client is not None and getattr(client, "host", None):
        return str(client.host).strip()
    return "unknown"


def get_client_ip(request_or_scope: Any, trusted_proxies: Optional[str] = None) -> str:
    """Returns the real client IP, safely honouring Nginx / reverse-proxy headers.

    - Behind Nginx on localhost (default trusted ``127.0.0.1,::1``): reads
      ``CF-Connecting-IP`` (if present), ``X-Real-IP``, or the rightmost untrusted
      hop in ``X-Forwarded-For``.
    - In Desktop builds (``127.0.0.1`` with no proxy headers): returns ``127.0.0.1``.
    - Directly exposed without a trusted proxy: ignores spoofable forwarded headers
      and returns the socket peer IP.
    """
    peer = _peer_ip(request_or_scope)
    trust_all, entries = _parse_trusted_proxies(trusted_proxies)
    if not _is_trusted_ip(peer, trust_all, entries):
        return peer

    # 1. X-Forwarded-For: walk right-to-left skipping trusted proxy hops so an
    #    attacker cannot spoof the leftmost IP.
    xff = _header_value(request_or_scope, "x-forwarded-for")
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if hops:
            if trust_all:
                return hops[0]
            for hop in reversed(hops):
                if not _is_trusted_ip(hop, False, entries):
                    return hop
            return hops[0]

    # 2. Cloudflare / Nginx X-Real-IP fallbacks
    for hdr in ("cf-connecting-ip", "x-real-ip"):
        val = _header_value(request_or_scope, hdr)
        if val:
            return val.split(",")[0].strip()

    return peer


class Security:
    """Security utility class for sanitization and vulnerability prevention."""

    @staticmethod
    def escape(val: str) -> str:
        """HTML escapes untrusted input."""
        return html.escape(str(val))

    @staticmethod
    def check_xss(text: str) -> bool:
        """Returns True if input contains malicious script or event handler patterns."""
        if not text:
            return False
        return bool(DANGEROUS_PATTERNS.search(str(text)))

    @staticmethod
    def sanitize_str(text: str) -> str:
        """Sanitizes HTML using a parser-based allowlist, stripping active content."""
        if not text:
            return ""
        raw = str(text)
        if "<" not in raw and ">" not in raw:
            return DANGEROUS_PATTERNS.sub("", raw)
        parser = _SafeHTMLSanitizer()
        try:
            parser.feed(raw)
            parser.close()
            return parser.get_html()
        except Exception:
            return html.escape(raw)

    @classmethod
    def sanitize_data(cls, data: Any) -> Any:
        """Recursively sanitizes dict, list or string payloads when explicitly requested."""
        if isinstance(data, str):
            return cls.sanitize_str(data)
        if isinstance(data, dict):
            return {k: cls.sanitize_data(v) for k, v in data.items()}
        if isinstance(data, list):
            return [cls.sanitize_data(item) for item in data]
        return data

    @staticmethod
    def is_safe_path(path_str: str) -> bool:
        """Checks if a path attempts directory traversal or escapes the base."""
        if not path_str:
            return False
        raw = str(path_str)
        slash_path = raw.replace("\\", "/")
        normalized = posixpath.normpath(slash_path)
        if (
            normalized in ("..", ".")
            or normalized.startswith("../")
            or "/../" in normalized
            or normalized.startswith("/")
        ):
            return False
        if os.path.isabs(raw):
            return False
        if len(normalized) > 1 and normalized[1] == ":":
            return False
        return True

    @staticmethod
    def default_security_headers() -> dict[str, str]:
        """Returns recommended security headers for ASGI responses."""
        return {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "X-XSS-Protection": "1; mode=block",
            "Referrer-Policy": "strict-origin-when-cross-origin",
        }
