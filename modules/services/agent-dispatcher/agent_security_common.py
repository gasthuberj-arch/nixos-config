"""Shared policy primitives, slot registry, and kill-switch IPC for agent orbs.

Stdlib-only so the host daemons, mitmdump addon, and unit tests can all import
this module without extra Python dependencies.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import ipaddress
import json
import math
import socket
import sys
import threading
from typing import Any


DEFAULT_DOH_HOSTS: frozenset[str] = frozenset(
    {
        "dns.google",
        "cloudflare-dns.com",
        "mozilla.cloudflare-dns.com",
        "dns.quad9.net",
        "doh.opendns.com",
        "dns.nextdns.io",
        "doh.cleanbrowsing.org",
    }
)


class EnforceMode(str, Enum):
    """Configured policy enforcement mode for the proxy and watcher."""

    MONITOR = "monitor"
    BLOCK = "block"
    KILL = "kill"

    @classmethod
    def from_str(cls, raw: str | None) -> EnforceMode:
        val = (raw or "kill").strip().lower()
        for mode in cls:
            if mode.value == val:
                return mode
        raise ValueError(f"Unsupported enforce_mode: {raw!r}")


class DecisionAction(str, Enum):
    """Action returned by policy evaluation."""

    ALLOW = "allow"
    BLOCK = "block"
    KILL = "kill"
    MONITOR_ALERT = "monitor_alert"


def resolve_enforcement_action(
    mode: EnforceMode,
    *,
    supports_block: bool = True,
) -> DecisionAction:
    """Map an EnforceMode to the concrete action supported by the caller."""
    if mode is EnforceMode.KILL:
        return DecisionAction.KILL
    if mode is EnforceMode.BLOCK and supports_block:
        return DecisionAction.BLOCK
    return DecisionAction.MONITOR_ALERT


def is_ip_literal(host: str) -> bool:
    """Return True if host is an IPv4 or IPv6 literal (with or without brackets)."""
    cleaned = host.strip().strip("[]")
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def normalize_host(raw_host: str) -> str:
    """Normalize Host/SNI string by removing trailing dot and optional :port."""
    h = raw_host.strip().lower()
    if h.startswith("[") and "]" in h:
        return h[1 : h.index("]")]
    if ":" in h:
        h = h.rsplit(":", 1)[0]
    return h.rstrip(".")


def shannon_entropy(text: str) -> float:
    """Compute Shannon entropy in bits per character."""
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


class HostMatcher:
    """Exact and single-wildcard (*.domain) hostname allowlist matcher."""

    def __init__(
        self,
        allowed_hosts: list[str] | tuple[str, ...],
        doh_hosts: set[str] | frozenset[str] = DEFAULT_DOH_HOSTS,
    ) -> None:
        self.exact: set[str] = set()
        self.wildcards: list[str] = []
        self.doh_hosts = {h.strip().lower().rstrip(".") for h in doh_hosts if h.strip()}

        for raw in allowed_hosts:
            pat = raw.strip().lower().rstrip(".")
            if not pat:
                continue
            if pat.startswith("*."):
                self.wildcards.append(pat[1:])  # ".example.com"
            else:
                self.exact.add(pat)

    def is_doh(self, host: str) -> bool:
        h = normalize_host(host)
        return any(h == d or h.endswith(f".{d}") for d in self.doh_hosts)

    def is_allowed(self, host: str) -> bool:
        h = normalize_host(host)
        if not h or is_ip_literal(h) or self.is_doh(h):
            return False
        if h in self.exact:
            return True
        return any(h.endswith(suffix) and len(h) > len(suffix) for suffix in self.wildcards)


@dataclass(frozen=True)
class SlotInfo:
    """Evaluated per-slot metadata emitted by agent-dispatcher.nix."""

    slot: int
    ip: str
    tap: str
    job_dir: str
    slot_dir: str


class SlotRegistry:
    """Lookup table over orb-slots.json keyed by slot number or guest IP."""

    def __init__(self, slots: list[SlotInfo]) -> None:
        self._by_slot: dict[int, SlotInfo] = {s.slot: s for s in slots}
        self._by_ip: dict[str, SlotInfo] = {s.ip: s for s in slots if s.ip}

    @classmethod
    def from_json_data(cls, data: dict[str, Any]) -> SlotRegistry:
        slots: list[SlotInfo] = []
        for raw_key, entry in sorted(data.items(), key=lambda kv: int(kv[0])):
            if not isinstance(entry, dict):
                continue
            slot_num = int(raw_key)
            slots.append(
                SlotInfo(
                    slot=slot_num,
                    ip=str(entry.get("ip") or ""),
                    tap=str(entry.get("tapId") or entry.get("tap") or ""),
                    job_dir=str(entry.get("jobDir") or ""),
                    slot_dir=str(entry.get("slotDir") or ""),
                )
            )
        return cls(slots)

    @classmethod
    def from_file(cls, path: str) -> SlotRegistry:
        if not path:
            return cls([])
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return cls([])
        return cls.from_json_data(data)

    def by_ip(self, ip: str) -> SlotInfo | None:
        return self._by_ip.get(ip.strip())

    def by_slot(self, slot: int | str) -> SlotInfo | None:
        try:
            return self._by_slot.get(int(slot))
        except (TypeError, ValueError):
            return None

    def all_slots(self) -> list[SlotInfo]:
        return [self._by_slot[k] for k in sorted(self._by_slot)]


METRIC_DEFINITIONS: dict[str, tuple[str, str]] = {
    "agent_vm_egress_bytes_total": (
        "counter",
        "Total outbound HTTP/S bytes observed by the agent proxy by host and bucket.",
    ),
    "agent_vm_egress_quota_used_bytes": (
        "gauge",
        "Current nftables slot<N>_egress quota byte usage by slot.",
    ),
    "agent_vm_dns_queries_total": (
        "counter",
        "Total DNS queries and replies observed on br-agent.",
    ),
    "agent_vm_policy_events_total": (
        "counter",
        "Total agent network policy events by source, rule, and action.",
    ),
    "agent_vm_kill_switch_triggers_total": (
        "counter",
        "Total times the automated VM kill-switch fired by rule and source.",
    ),
}


class KillSwitchClient:
    """Thread-safe typed reporter and AF_UNIX JSON-lines client for agent-dispatcher-killswitch."""

    def __init__(
        self,
        socket_path: str,
        *,
        log_event: str = "killswitch_ipc_error",
        transport: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.log_event = log_event
        self._transport = transport
        self._lock = threading.Lock()

    def send(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self._transport is not None:
            return self._transport(payload)
        if not self.socket_path:
            return None
        line = (json.dumps(payload) + "\n").encode("utf-8")
        with self._lock:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(3.0)
                    sock.connect(self.socket_path)
                    sock.sendall(line)
                    data = sock.recv(8192)
                    if data:
                        first_line = data.decode("utf-8", errors="replace").splitlines()[0]
                        parsed = json.loads(first_line)
                        return parsed if isinstance(parsed, dict) else None
            except Exception as exc:  # noqa: BLE001
                print(
                    json.dumps({"event": self.log_event, "error": str(exc)}),
                    file=sys.stderr,
                    flush=True,
                )
        return None

    def report_violation(
        self,
        *,
        source: str,
        rule: str,
        action: str,
        slot: int | None,
        src_ip: str = "",
        host: str = "",
        detail: str = "",
        trigger_kill: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        base: dict[str, Any] = {
            "source": source,
            "rule": rule,
            "slot": slot,
            "src_ip": src_ip,
            "dst_host": host,
            "host": host,
            "detail": detail,
        }
        if extra:
            base.update(extra)
        event_resp = self.send({**base, "type": "event", "action": action})
        if trigger_kill:
            return self.send({**base, "type": "kill"})
        return event_resp

    def _record_metric(
        self,
        kind: str,
        name: str,
        labels: dict[str, str],
        value: float,
    ) -> dict[str, Any] | None:
        if name not in METRIC_DEFINITIONS:
            raise ValueError(f"unknown metric: {name!r}")
        expected_kind, _ = METRIC_DEFINITIONS[name]
        if kind != expected_kind:
            raise ValueError(f"metric {name!r} expects kind {expected_kind!r}, got {kind!r}")
        return self.send(
            {
                "type": "metric",
                "kind": kind,
                "name": name,
                "labels": {str(k): str(v) for k, v in labels.items()},
                "value": value,
            }
        )

    def record_counter(
        self,
        name: str,
        labels: dict[str, str],
        value: float = 1.0,
    ) -> dict[str, Any] | None:
        return self._record_metric("counter", name, labels, value)

    def set_gauge(
        self,
        name: str,
        labels: dict[str, str],
        value: float,
    ) -> dict[str, Any] | None:
        return self._record_metric("gauge", name, labels, value)

    def clear_slot(self, slot: int | None) -> dict[str, Any] | None:
        return self.send({"type": "clear_slot", "slot": slot})
