#!/usr/bin/env python3
"""mitmdump multi-orb policy enforcement, SSRF defense, and Secretless Guest addon.

Pure policy logic (RequestContext, PolicyEngine, MultiSlotSecretsStore) is
decoupled from mitmproxy imports so stdlib unittest can verify all rules
without a running mitmproxy instance.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
import io
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import types
from typing import Any
import urllib.parse
import zlib

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from agent_security_common import (  # noqa: E402
    DEFAULT_DOH_HOSTS,
    DecisionAction,
    EnforceMode,
    HostMatcher,
    KillSwitchClient,
    SlotRegistry,
    is_ip_literal,
    normalize_host,
    resolve_enforcement_action,
    shannon_entropy,
)

try:
    from mitmproxy import http, tcp, tls
    from mitmproxy.proxy import server_hooks

    HAS_MITMPROXY = True
except ImportError:  # pragma: no cover - exercised in unit tests
    HAS_MITMPROXY = False


CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")

# Constructed dynamically to avoid static secret-scanner false positives.
PEM_MARKERS = tuple(
    "-----BEGIN " + label + "-----"
    for label in (
        "PRIVATE KEY",
        "RSA PRIVATE KEY",
        "EC PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
        "DSA PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
    )
)

HIGH_ENTROPY_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{129,}")
HIGH_ENTROPY_THRESHOLD = 4.5
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})


def is_public_ipv4(ip_str: str) -> bool:
    """Return True strictly for globally routable unicast public IPv4 addresses."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if addr.version != 4:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or addr in CGNAT_NET
    ):
        return False
    return bool(addr.is_global)


def _default_resolve_ipv4(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str) and sockaddr[0] not in ips:
            ips.append(sockaddr[0])
    return ips


def validate_and_resolve_ipv4(
    host: str,
    resolver: Callable[[str], list[str]] = _default_resolve_ipv4,
) -> tuple[bool, str | None, str]:
    """Resolve host to IPv4 and reject if any resolved address is non-public."""
    clean = host.strip().rstrip(".").lower()
    if not clean:
        return False, None, "Empty hostname"
    if is_ip_literal(clean):
        return False, None, f"Direct IP literal blocked: {clean}"
    try:
        ips = resolver(clean)
    except Exception as exc:  # noqa: BLE001
        return False, None, f"DNS resolution failed for {clean}: {exc}"
    if not ips:
        return False, None, f"No IPv4 A records for {clean}"
    for ip in ips:
        if not is_public_ipv4(ip):
            return False, None, f"SSRF blocked: {clean} resolved to non-public IP {ip}"
    return True, ips[0], ""


def _bounded_decompress(raw: bytes, wbits: int, max_bytes: int) -> bytes:
    decompressor = zlib.decompressobj(wbits)
    out = io.BytesIO()
    total = 0
    chunk = decompressor.decompress(raw, max_bytes + 1)
    total += len(chunk)
    if total > max_bytes:
        raise ValueError(f"Decompressed payload exceeds {max_bytes} bytes")
    out.write(chunk)
    tail = decompressor.flush()
    total += len(tail)
    if total > max_bytes:
        raise ValueError(f"Decompressed payload exceeds {max_bytes} bytes")
    out.write(tail)
    if not decompressor.eof and wbits != -zlib.MAX_WBITS:
        raise ValueError("Truncated compressed payload")
    return out.getvalue()


def decode_request_body(
    body: bytes,
    headers: dict[str, str] | Any,
    max_bytes: int,
) -> tuple[bytes | None, str]:
    """Decode Content-Encoding safely with a strict upper size bound."""
    if not body:
        return b"", ""
    encoding_raw = _header_get(headers, "Content-Encoding").strip().lower()
    if not encoding_raw or encoding_raw == "identity":
        return body, ""

    encodings = [e.strip() for e in encoding_raw.split(",") if e.strip()]
    data = body
    for enc in reversed(encodings):
        try:
            if enc in ("gzip", "x-gzip"):
                data = _bounded_decompress(data, 16 + zlib.MAX_WBITS, max_bytes)
            elif enc == "deflate":
                try:
                    data = _bounded_decompress(data, zlib.MAX_WBITS, max_bytes)
                except zlib.error:
                    data = _bounded_decompress(data, -zlib.MAX_WBITS, max_bytes)
            elif enc == "identity":
                continue
            else:
                return None, f"Unsupported Content-Encoding '{enc}' cannot be inspected"
        except Exception as exc:  # noqa: BLE001
            return None, f"Failed to decode Content-Encoding '{enc}': {exc}"
    return data, ""


# mitmdump executes addon scripts without registering __name__ in sys.modules;
# Python 3.13 @dataclass with `from __future__ import annotations` requires it.
if __name__ not in sys.modules:
    _addon_mod = types.ModuleType(__name__)
    _addon_mod.__dict__.update(globals())
    sys.modules[__name__] = _addon_mod


@dataclass(frozen=True)
class RequestContext:
    """Bundled HTTP request attributes passed across policy evaluation methods."""

    host: str
    port: int
    scheme: str
    path: str
    headers: dict[str, str] | Any
    method: str = "GET"
    src_ip: str = ""
    slot: int | None = None


@dataclass(frozen=True)
class Decision:
    """Structured result of evaluating a connection or HTTP request."""

    allowed: bool
    action: DecisionAction
    rule: str = ""
    detail: str = ""
    resolved_ip: str | None = None


class MultiSlotSecretsStore:
    """Hot-reloads per-slot canary placeholders and real credentials from JSON."""

    def __init__(self, secrets_dir: str) -> None:
        self.secrets_dir = secrets_dir
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[tuple[int, int] | None, dict[str, Any]]] = {}

    def load(self, slot: int | None) -> tuple[dict[str, Any], bool]:
        """Return (secrets_dict, run_id_changed) for the given slot number."""
        if not self.secrets_dir or slot is None:
            return {}, False
        path = os.path.join(self.secrets_dir, f"slot{slot}.json")
        with self._lock:
            prev_sig, prev_data = self._cache.get(slot, (None, {}))
            try:
                st = os.stat(path)
            except FileNotFoundError:
                changed = bool(prev_data)
                self._cache.pop(slot, None)
                return {}, changed

            sig = (st.st_mtime_ns, st.st_ino)
            if sig == prev_sig:
                return prev_data, False

            prev_run = prev_data.get("run_id")
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
            except (OSError, json.JSONDecodeError):
                return prev_data, False

            data = loaded if isinstance(loaded, dict) else {}
            self._cache[slot] = (sig, data)
            return data, (data.get("run_id") != prev_run)


def _header_get(headers: dict[str, str] | Any, name: str) -> str:
    """Case-insensitive header lookup supporting both dict and mitmproxy Headers."""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val)
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v)
    return ""


def _header_set(headers: dict[str, str] | Any, name: str, value: str) -> None:
    if hasattr(headers, "fields"):
        headers[name] = value
        return
    target = name.lower()
    for k in list(headers.keys()):
        if str(k).lower() == target:
            del headers[k]
    headers[name] = value


def _headers_to_dict(headers: dict[str, str] | Any) -> dict[str, str]:
    result: dict[str, str] = {}
    for k, v in headers.items():
        result[str(k)] = str(v)
    return result


def _strip_query(path: str) -> str:
    return path.split("?", 1)[0]


def _build_canary_needles(secrets: dict[str, Any]) -> list[str]:
    needles: list[str] = []
    for key in ("github_placeholder", "llm_placeholder", "github_token", "llm_api_key"):
        val = secrets.get(key)
        if isinstance(val, str) and len(val) >= 8:
            needles.append(val)
            if key.endswith("_placeholder"):
                b64_basic = base64.b64encode(f"x-access-token:{val}".encode("utf-8")).decode("ascii")
                b64_raw = base64.b64encode(val.encode("utf-8")).decode("ascii")
                needles.append(b64_basic)
                needles.append(b64_raw)
    return needles


def _extract_client_ip(conn: Any) -> str:
    addr = getattr(conn, "peername", None) or getattr(conn, "address", None)
    if isinstance(addr, (tuple, list)) and addr:
        return str(addr[0])
    return ""


class PolicyEngine:
    """Stateful multi-orb L7 inspection, SSRF prevention, and Secretless Guest engine."""

    def __init__(
        self,
        config: dict[str, Any],
        resolver: Callable[[str], list[str]] = _default_resolve_ipv4,
    ) -> None:
        self.enforce_mode = EnforceMode.from_str(config.get("enforce_mode", "kill"))
        self.secretless_guest = bool(config.get("secretless_guest", True))
        self.kill_on_tls_pinning = bool(config.get("kill_on_tls_pinning", False))
        self.allow_github_graphql = bool(config.get("allow_github_graphql", True))
        self.max_body_bytes = int(config.get("max_body_size_mb", 64)) * 1024 * 1024

        self.llm_api_host = normalize_host(str(config.get("llm_api_host", "api.anthropic.com")))
        self.llm_auth_header = str(config.get("llm_auth_header", "x-api-key"))
        self.llm_auth_prefix = str(config.get("llm_auth_prefix", ""))

        self.llm_max_upload_bytes = int(config.get("llm_max_upload_mb", 50)) * 1024 * 1024
        self.github_max_upload_bytes = int(config.get("github_max_upload_mb", 100)) * 1024 * 1024
        self.external_single_upload_bytes = (
            int(config.get("external_single_upload_mb", 1)) * 1024 * 1024
        )
        self.external_total_upload_bytes = (
            int(config.get("external_total_upload_mb", 10)) * 1024 * 1024
        )

        doh_hosts = set(config.get("doh_hosts", DEFAULT_DOH_HOSTS))
        self.matcher = HostMatcher(config.get("allowed_hosts", []), doh_hosts=doh_hosts)
        self.stream_matcher = HostMatcher(
            config.get(
                "stream_response_hosts",
                [
                    "cache.nixos.org",
                    "*.cachix.org",
                    "objects.githubusercontent.com",
                    "codeload.github.com",
                    "releases.nixos.org",
                ],
            ),
            doh_hosts=set(),
        )
        self.resolver = resolver
        self._lock = threading.Lock()
        self._bucket_bytes_by_slot: dict[int, tuple[str | None, dict[str, int]]] = {}
        self._sni_by_client: dict[str, str] = {}
        self._pinned_ip_by_client: dict[tuple[str, str], str] = {}

    def reset_slot(self, slot: int) -> None:
        with self._lock:
            self._bucket_bytes_by_slot.pop(slot, None)

    def release_client(self, client_id: str) -> None:
        with self._lock:
            self._sni_by_client.pop(client_id, None)
            stale_keys = [k for k in self._pinned_ip_by_client if k[0] == client_id]
            for key in stale_keys:
                self._pinned_ip_by_client.pop(key, None)

    def get_client_sni(self, client_id: str) -> str | None:
        with self._lock:
            return self._sni_by_client.get(client_id)

    def record_pinned_ip(self, client_id: str, host: str, ip: str) -> None:
        norm = normalize_host(host)
        if not norm or not ip:
            return
        with self._lock:
            self._pinned_ip_by_client[(client_id, norm)] = ip

    def _slot_buckets(self, slot: int, run_id: str | None) -> dict[str, int]:
        existing = self._bucket_bytes_by_slot.get(slot)
        if existing is None or existing[0] != run_id:
            buckets = {"llm": 0, "github": 0, "external": 0}
            self._bucket_bytes_by_slot[slot] = (run_id, buckets)
            return buckets
        return existing[1]

    def bucket_for_host(self, host: str) -> str:
        h = normalize_host(host)
        if h == self.llm_api_host:
            return "llm"
        if h in ("github.com", "api.github.com"):
            return "github"
        return "external"

    def should_stream_response(self, host: str, content_type: str) -> bool:
        h = normalize_host(host)
        if h == self.llm_api_host or "text/event-stream" in content_type.lower():
            return True
        return self.stream_matcher.is_allowed(h)

    def _reject(self, rule: str, detail: str, *, allow_block: bool = True) -> Decision:
        action = resolve_enforcement_action(self.enforce_mode, supports_block=allow_block)
        return Decision(False, action, rule=rule, detail=detail)

    def _check_host_and_resolve(self, host: str, *, label: str) -> Decision:
        h = normalize_host(host)
        if not h:
            return self._reject("egress_host_empty", f"Empty {label} host")
        if is_ip_literal(h):
            if not is_public_ipv4(h):
                return self._reject(
                    "ssrf_non_public_ip",
                    f"SSRF blocked: non-public {label} IP {h}",
                    allow_block=True,
                )
            return self._reject("raw_ip_egress", f"Direct IP {label} blocked: {h}")
        if self.matcher.is_doh(h):
            return self._reject("doh_bypass", f"DoH {label} blocked: {h}")
        if not self.matcher.is_allowed(h):
            return self._reject("egress_host_disallowed", f"{label} host not in allowlist: {h}")

        ok, resolved_ip, err = validate_and_resolve_ipv4(h, self.resolver)
        if not ok or not resolved_ip:
            return self._reject("ssrf_non_public_ip", err)
        return Decision(True, DecisionAction.ALLOW, resolved_ip=resolved_ip)

    def check_connect(self, host: str, port: int, *, client_id: str | None = None) -> Decision:
        del port
        decision = self._check_host_and_resolve(host, label="CONNECT")
        if client_id and decision.allowed and decision.resolved_ip:
            self.record_pinned_ip(client_id, host, decision.resolved_ip)
        return decision

    def check_sni(self, sni: str, *, client_id: str | None = None) -> Decision:
        if client_id and sni:
            with self._lock:
                self._sni_by_client[client_id] = sni
        decision = self._check_host_and_resolve(sni, label="TLS SNI")
        if client_id and decision.allowed and decision.resolved_ip:
            self.record_pinned_ip(client_id, sni, decision.resolved_ip)
        return decision

    def check_tls_handshake_failure(self, client_id: str | None) -> tuple[str, Decision]:
        sni = (self.get_client_sni(client_id) if client_id else None) or ""
        detail = f"Client TLS handshake failed against proxy CA for {sni or 'unknown'}"
        should_kill = self.kill_on_tls_pinning and self.enforce_mode is EnforceMode.KILL
        action = DecisionAction.KILL if should_kill else DecisionAction.MONITOR_ALERT
        return sni, Decision(False, action, rule="tls_pinning_or_handshake_fail", detail=detail)

    def resolve_server_connect(
        self,
        client_id: str | None,
        host: str,
        port: int,
    ) -> Decision:
        del port
        if is_ip_literal(host):
            if not is_public_ipv4(host):
                return self._reject(
                    "ssrf_non_public_ip",
                    f"SSRF blocked: non-public upstream IP {host}",
                )
            return Decision(True, DecisionAction.ALLOW, resolved_ip=host)

        norm = normalize_host(host)
        if client_id and norm:
            with self._lock:
                pinned_ip = self._pinned_ip_by_client.get((client_id, norm))
            if pinned_ip and is_public_ipv4(pinned_ip):
                return Decision(True, DecisionAction.ALLOW, resolved_ip=pinned_ip)

        ok, resolved_ip, err = validate_and_resolve_ipv4(host, self.resolver)
        if not ok or not resolved_ip:
            return self._reject("ssrf_non_public_ip", err)
        if client_id and norm:
            self.record_pinned_ip(client_id, norm, resolved_ip)
        return Decision(True, DecisionAction.ALLOW, resolved_ip=resolved_ip)

    def check_raw_tcp(self) -> Decision:
        return self._reject(
            "raw_tcp_blocked",
            "Raw non-HTTP TCP stream rejected by agent-proxy",
        )

    def _is_github_pinned_path(self, host: str, path: str, secrets: dict[str, Any]) -> bool:
        clean_path = _strip_query(path)
        repo = str(secrets.get("repo") or "").strip("/")
        if not repo:
            return False
        if host == "github.com":
            return clean_path == f"/{repo}.git" or clean_path.startswith(f"/{repo}.git/")
        if host == "api.github.com":
            if clean_path == f"/repos/{repo}" or clean_path.startswith(f"/repos/{repo}/"):
                return True
            if self.allow_github_graphql and clean_path == "/graphql":
                return True
            return False
        return False

    def _is_pinned_auth_header(
        self,
        ctx: RequestContext,
        header_name: str,
        secrets: dict[str, Any],
    ) -> bool:
        if ctx.scheme.lower() != "https" or ctx.port != 443:
            return False
        lname = header_name.lower()
        h = normalize_host(ctx.host)
        if h == self.llm_api_host and lname == self.llm_auth_header.lower():
            return True
        if h in ("api.github.com", "github.com") and lname == "authorization":
            return self._is_github_pinned_path(h, ctx.path, secrets)
        return False

    def _scan_canary_in_headers(
        self,
        ctx: RequestContext,
        secrets: dict[str, Any],
    ) -> Decision | None:
        needles = _build_canary_needles(secrets)
        if not needles:
            return None
        for k, v in ctx.headers.items():
            if self._is_pinned_auth_header(ctx, str(k), secrets):
                continue
            val_str = str(v)
            for needle in needles:
                if needle in val_str:
                    return self._reject(
                        "canary_exfiltration_header",
                        f"Credential/canary detected in header '{k}' to {ctx.host}",
                    )
        return None

    def check_request_headers(
        self,
        ctx: RequestContext,
        *,
        client_sni: str | None = None,
        secrets: dict[str, Any] | None = None,
    ) -> Decision:
        h = normalize_host(ctx.host)
        sec = secrets or {}

        if client_sni:
            sni_norm = normalize_host(client_sni)
            if sni_norm and h and sni_norm != h:
                return self._reject(
                    "sni_host_mismatch",
                    f"TLS SNI '{sni_norm}' does not match HTTP Host '{h}'",
                )

        if is_ip_literal(h):
            if not is_public_ipv4(h):
                return self._reject(
                    "ssrf_non_public_ip",
                    f"SSRF blocked: non-public HTTP Host {h}",
                )
            return self._reject("raw_ip_egress", f"Direct IP HTTP Host blocked: {h}")
        if self.matcher.is_doh(h):
            return self._reject("doh_bypass", f"DoH HTTP request blocked: {h}")
        if not self.matcher.is_allowed(h):
            return self._reject("egress_host_disallowed", f"HTTP Host not in allowlist: {h}")

        # Scan URL path/query for canary/secret leaks
        needles = _build_canary_needles(sec)
        decoded_path = urllib.parse.unquote(ctx.path)
        for needle in needles:
            if needle in ctx.path or needle in decoded_path:
                return self._reject(
                    "canary_exfiltration_url",
                    f"Credential/canary detected in URL path/query to {h}",
                )

        hdr_hit = self._scan_canary_in_headers(ctx, sec)
        if hdr_hit is not None:
            return hdr_hit

        cl_raw = _header_get(ctx.headers, "Content-Length")
        if cl_raw.isdigit():
            cl = int(cl_raw)
            if self.bucket_for_host(h) == "external" and cl > self.external_single_upload_bytes:
                return self._reject(
                    "external_single_upload_cap",
                    f"External upload Content-Length {cl} exceeds {self.external_single_upload_bytes} bytes",
                )

        return Decision(True, DecisionAction.ALLOW)

    def check_request_body_and_inject(
        self,
        ctx: RequestContext,
        body: bytes,
        *,
        secrets: dict[str, Any] | None = None,
    ) -> Decision:
        h = normalize_host(ctx.host)
        sec = secrets or {}
        bucket = self.bucket_for_host(h)
        raw_len = len(body)
        slot_key = ctx.slot if ctx.slot is not None else 0
        run_id = str(sec.get("run_id") or "") or None

        if bucket == "external" and raw_len > self.external_single_upload_bytes:
            return self._reject(
                "external_single_upload_cap",
                f"External request body ({raw_len} bytes) exceeds cap for {h}",
            )

        with self._lock:
            buckets = self._slot_buckets(slot_key, run_id)
            projected = buckets[bucket] + raw_len
            cap = {
                "llm": self.llm_max_upload_bytes,
                "github": self.github_max_upload_bytes,
                "external": self.external_total_upload_bytes,
            }[bucket]
            if projected > cap:
                return self._reject(
                    f"{bucket}_upload_quota_exceeded",
                    f"Cumulative {bucket} upload bytes ({projected}) exceed cap ({cap})",
                )
            buckets[bucket] = projected

        decoded_body, decode_err = decode_request_body(body, ctx.headers, self.max_body_bytes)
        if decoded_body is None:
            return self._reject("uninspectable_content_encoding", decode_err)

        body_text = decoded_body.decode("utf-8", errors="ignore")

        # Canary / secret scan across decoded request body
        for needle in _build_canary_needles(sec):
            if needle in body_text:
                return self._reject(
                    "canary_exfiltration_body",
                    f"Credential/canary detected in request body to {h}",
                )

        # PEM private key scan outside LLM context and git binary pack pushes
        clean_path = _strip_query(ctx.path)
        is_git_pack = h == "github.com" and clean_path.endswith("/git-receive-pack")
        if bucket != "llm" and not is_git_pack:
            for marker in PEM_MARKERS:
                if marker in body_text:
                    return self._reject(
                        "pem_private_key_exfiltration",
                        f"PEM private key material detected in outbound request to {h}",
                    )

        # High-entropy payload scan on POST/PUT/PATCH to non-LLM/non-GitHub hosts
        if bucket == "external" and ctx.method.upper() in WRITE_METHODS:
            for match in HIGH_ENTROPY_TOKEN_RE.finditer(body_text):
                token = match.group(0)
                entropy = shannon_entropy(token)
                if entropy > HIGH_ENTROPY_THRESHOLD:
                    return self._reject(
                        "high_entropy_external_payload",
                        f"High-entropy payload (len={len(token)}, H={entropy:.2f}) sent to {h}",
                    )

        # Secretless Guest credential injection (exact host/scheme/port/path match only)
        if self.secretless_guest and sec:
            self._inject_credentials(ctx, sec)

        return Decision(True, DecisionAction.ALLOW)

    def _inject_credentials(self, ctx: RequestContext, secrets: dict[str, Any]) -> None:
        if ctx.scheme.lower() != "https" or ctx.port != 443:
            return
        h = normalize_host(ctx.host)

        llm_ph = str(secrets.get("llm_placeholder") or "")
        llm_real = str(secrets.get("llm_api_key") or "")
        if h == self.llm_api_host and llm_ph and llm_real:
            cur = _header_get(ctx.headers, self.llm_auth_header)
            if cur == f"{self.llm_auth_prefix}{llm_ph}":
                _header_set(ctx.headers, self.llm_auth_header, f"{self.llm_auth_prefix}{llm_real}")

        gh_ph = str(secrets.get("github_placeholder") or "")
        gh_real = str(secrets.get("github_token") or "")
        if not (gh_ph and gh_real):
            return

        if not self._is_github_pinned_path(h, ctx.path, secrets):
            return

        if h == "api.github.com":
            auth = _header_get(ctx.headers, "Authorization")
            for prefix in ("Bearer ", "token "):
                if auth == f"{prefix}{gh_ph}":
                    _header_set(ctx.headers, "Authorization", f"{prefix}{gh_real}")
                    break
        elif h == "github.com":
            auth = _header_get(ctx.headers, "Authorization")
            if auth.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth[6:].strip(), validate=True).decode("utf-8")
                except Exception:  # noqa: BLE001
                    return
                if decoded == f"x-access-token:{gh_ph}":
                    reencoded = base64.b64encode(
                        f"x-access-token:{gh_real}".encode("utf-8")
                    ).decode("ascii")
                    _header_set(ctx.headers, "Authorization", f"Basic {reencoded}")


class AgentPolicyAddon:
    """mitmdump addon wiring PolicyEngine to mitmproxy hooks and KillSwitchClient."""

    def __init__(
        self,
        *,
        config: dict[str, Any] | None = None,
        engine: PolicyEngine | None = None,
        killswitch: KillSwitchClient | None = None,
        secrets_store: MultiSlotSecretsStore | None = None,
        slots: SlotRegistry | None = None,
    ) -> None:
        if config is None:
            cfg_path = os.environ.get("AGENT_PROXY_CONFIG", "")
            if cfg_path and os.path.exists(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as fh:
                    config = json.load(fh)
            else:
                config = {}

        self.engine = engine or PolicyEngine(config)
        self.killswitch = killswitch or KillSwitchClient(
            str(config.get("socket_path", "/run/agent-dispatcher/killswitch.sock")),
            log_event="proxy_killswitch_ipc_error",
        )
        self.secrets_store = secrets_store or MultiSlotSecretsStore(
            str(config.get("secrets_dir", "/run/agent-dispatcher/proxy-secrets"))
        )
        self.slots = slots or SlotRegistry.from_file(str(config.get("slots_json", "")))
        self._active_flows_by_ip: dict[str, set[Any]] = {}
        self._flows_lock = threading.Lock()

    def _slot_for_ip(self, src_ip: str) -> int | None:
        info = self.slots.by_ip(src_ip)
        return info.slot if info is not None else None

    def _register_flow(self, src_ip: str, flow: Any) -> None:
        if not src_ip or flow is None:
            return
        with self._flows_lock:
            self._active_flows_by_ip.setdefault(src_ip, set()).add(flow)

    def _unregister_flow(self, src_ip: str, flow: Any) -> None:
        if not src_ip or flow is None:
            return
        with self._flows_lock:
            flows = self._active_flows_by_ip.get(src_ip)
            if flows is not None:
                flows.discard(flow)
                if not flows:
                    self._active_flows_by_ip.pop(src_ip, None)

    def _kill_all_flows_for_ip(self, src_ip: str) -> None:
        if not src_ip:
            return
        with self._flows_lock:
            flows = list(self._active_flows_by_ip.pop(src_ip, set()))
        for f in flows:
            try:
                f.kill()
            except Exception:  # noqa: BLE001
                pass

    def _current_secrets(self, slot: int | None) -> dict[str, Any]:
        data, changed = self.secrets_store.load(slot)
        if changed and slot is not None:
            self.engine.reset_slot(slot)
        return data

    def _emit_and_enforce(
        self,
        decision: Decision,
        *,
        host: str,
        src_ip: str,
        slot: int | None,
        flow: Any | None = None,
        dst_ip: str = "",
        dst_port: int | None = None,
        http_method: str = "",
        http_uri: str = "",
        http_headers: dict[str, str] | None = None,
    ) -> bool:
        if decision.allowed:
            return True

        action_label = (
            "kill"
            if decision.action is DecisionAction.KILL
            else ("block" if decision.action is DecisionAction.BLOCK else "monitor")
        )
        is_kill = decision.action is DecisionAction.KILL
        if is_kill:
            self._kill_all_flows_for_ip(src_ip)
        if flow is not None and decision.action is not DecisionAction.MONITOR_ALERT:
            if is_kill:
                flow.kill()
            elif HAS_MITMPROXY and hasattr(flow, "response"):
                flow.response = http.Response.make(
                    403,
                    f"Blocked by agent-proxy policy ({decision.rule}): {decision.detail}\n".encode(
                        "utf-8"
                    ),
                    {"Content-Type": "text/plain; charset=utf-8"},
                )
            else:
                flow.kill()

        self.killswitch.report_violation(
            source="proxy",
            rule=decision.rule,
            action=action_label,
            slot=slot,
            src_ip=src_ip,
            host=host,
            detail=decision.detail,
            trigger_kill=is_kill,
            extra={
                "dst_ip": dst_ip,
                "dst_port": dst_port,
                "http_method": http_method,
                "http_uri": http_uri,
                "http_headers": http_headers or {},
            },
        )
        return decision.action is DecisionAction.MONITOR_ALERT

    def http_connect(self, flow: http.HTTPFlow) -> None:
        src_ip = _extract_client_ip(flow.client_conn)
        slot = self._slot_for_ip(src_ip)
        self._register_flow(src_ip, flow)
        host = flow.request.host
        port = int(flow.request.port)
        decision = self.engine.check_connect(host, port, client_id=flow.client_conn.id)
        if decision.allowed and decision.resolved_ip:
            flow.metadata["pinned_ip"] = decision.resolved_ip
        self._emit_and_enforce(
            decision,
            host=host,
            src_ip=src_ip,
            slot=slot,
            flow=flow,
            dst_ip=decision.resolved_ip or "",
            dst_port=port,
            http_method="CONNECT",
            http_uri=f"{host}:{port}",
        )

    def tls_clienthello(self, data: tls.ClientHelloData) -> None:
        sni = data.client_hello.sni or ""
        if not sni:
            return
        src_ip = _extract_client_ip(data.context.client)
        slot = self._slot_for_ip(src_ip)
        decision = self.engine.check_sni(sni, client_id=data.context.client.id)
        if decision.allowed and decision.resolved_ip:
            return
        if decision.action in (DecisionAction.BLOCK, DecisionAction.KILL):
            data.ignore_connection = True
        self._emit_and_enforce(
            decision,
            host=sni,
            src_ip=src_ip,
            slot=slot,
            dst_ip=decision.resolved_ip or "",
        )

    def tls_failed_client(self, data: tls.TlsData) -> None:
        src_ip = _extract_client_ip(data.context.client)
        slot = self._slot_for_ip(src_ip)
        sni, decision = self.engine.check_tls_handshake_failure(data.context.client.id)
        self._emit_and_enforce(
            decision,
            host=sni,
            src_ip=src_ip,
            slot=slot,
        )

    def server_connect(self, data: server_hooks.ServerConnectionHookData) -> None:
        addr = data.server.address
        if not addr:
            return
        host, port = str(addr[0]), int(addr[1])
        src_ip = _extract_client_ip(data.client)
        slot = self._slot_for_ip(src_ip)

        decision = self.engine.resolve_server_connect(data.client.id, host, port)
        if not decision.allowed:
            data.server.error = decision.detail
            self._emit_and_enforce(
                decision,
                host=host,
                src_ip=src_ip,
                slot=slot,
                dst_ip=host if is_ip_literal(host) else "",
                dst_port=port,
            )
            return

        if not is_ip_literal(host) and decision.resolved_ip:
            if not data.server.sni:
                data.server.sni = host
            data.server.address = (decision.resolved_ip, port)

    def client_disconnected(self, client: Any) -> None:
        client_id = getattr(client, "id", None)
        if client_id:
            self.engine.release_client(client_id)

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        src_ip = _extract_client_ip(flow.client_conn)
        slot = self._slot_for_ip(src_ip)
        self._register_flow(src_ip, flow)
        sec = self._current_secrets(slot)
        host = flow.request.pretty_host
        client_sni = self.engine.get_client_sni(flow.client_conn.id) or getattr(
            flow.client_conn, "sni", None
        )
        ctx = RequestContext(
            host=host,
            port=int(flow.request.port),
            scheme=flow.request.scheme,
            path=flow.request.path,
            headers=flow.request.headers,
            method=flow.request.method,
            src_ip=src_ip,
            slot=slot,
        )
        decision = self.engine.check_request_headers(ctx, client_sni=client_sni, secrets=sec)
        if decision.allowed:
            pinned = flow.metadata.get("pinned_ip")
            if pinned:
                self.engine.record_pinned_ip(flow.client_conn.id, host, str(pinned))
        self._emit_and_enforce(
            decision,
            host=host,
            src_ip=src_ip,
            slot=slot,
            flow=flow,
            dst_ip=str(flow.metadata.get("pinned_ip") or ""),
            dst_port=int(flow.request.port),
            http_method=flow.request.method,
            http_uri=flow.request.path,
            http_headers=_headers_to_dict(flow.request.headers),
        )

    def request(self, flow: http.HTTPFlow) -> None:
        src_ip = _extract_client_ip(flow.client_conn)
        slot = self._slot_for_ip(src_ip)
        sec = self._current_secrets(slot)
        host = flow.request.pretty_host
        body = flow.request.raw_content or b""
        ctx = RequestContext(
            host=host,
            port=int(flow.request.port),
            scheme=flow.request.scheme,
            path=flow.request.path,
            headers=flow.request.headers,
            method=flow.request.method,
            src_ip=src_ip,
            slot=slot,
        )
        decision = self.engine.check_request_body_and_inject(ctx, body, secrets=sec)
        if not self._emit_and_enforce(
            decision,
            host=host,
            src_ip=src_ip,
            slot=slot,
            flow=flow,
            dst_ip=str(flow.metadata.get("pinned_ip") or ""),
            dst_port=int(flow.request.port),
            http_method=flow.request.method,
            http_uri=flow.request.path,
            http_headers=_headers_to_dict(flow.request.headers),
        ):
            return
        self.killswitch.record_counter(
            "agent_vm_egress_bytes_total",
            {
                "host": normalize_host(host),
                "bucket": self.engine.bucket_for_host(host),
            },
            len(body),
        )

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        if flow.response is None:
            return
        ctype = flow.response.headers.get("Content-Type", "")
        if self.engine.should_stream_response(flow.request.pretty_host, ctype):
            flow.response.stream = True

    def response(self, flow: http.HTTPFlow) -> None:
        self._unregister_flow(_extract_client_ip(flow.client_conn), flow)

    def error(self, flow: http.HTTPFlow) -> None:
        self._unregister_flow(_extract_client_ip(flow.client_conn), flow)

    def tcp_start(self, flow: tcp.TCPFlow) -> None:
        src_ip = _extract_client_ip(flow.client_conn)
        slot = self._slot_for_ip(src_ip)
        self._register_flow(src_ip, flow)
        addr = flow.server_conn.address
        host = str(addr[0]) if addr else ""
        port = int(addr[1]) if addr and len(addr) > 1 else None
        decision = self.engine.check_raw_tcp()
        self._emit_and_enforce(
            decision,
            host=host,
            src_ip=src_ip,
            slot=slot,
            flow=flow,
            dst_ip=host if is_ip_literal(host) else "",
            dst_port=port,
        )

    def tcp_end(self, flow: tcp.TCPFlow) -> None:
        self._unregister_flow(_extract_client_ip(flow.client_conn), flow)


if HAS_MITMPROXY:  # pragma: no cover
    addons = [AgentPolicyAddon()]
