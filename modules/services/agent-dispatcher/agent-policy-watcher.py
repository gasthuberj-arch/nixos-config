#!/usr/bin/env python3
"""Host-side multi-orb DNS anomaly and nftables per-slot quota watcher.

Tails journald logs from agent-dispatcher-dns.service (`dnsmasq --log-queries=extra`)
and polls nftables `slot<N>_egress` quotas for active orbs. Emits structured
metrics/events and triggers the automated kill-switch scoped to the offending
orb slot and source IP.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any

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
    resolve_enforcement_action,
    shannon_entropy,
)


QUERY_RE = re.compile(r"\bquery\[([A-Za-z0-9]+)\]\s+(\S+)\s+from\s+(\S+)")
REPLY_RE = re.compile(r"\breply\s+(\S+)\s+is\s+(\S+)")

DEFAULT_FORBIDDEN_QTYPES = ("TXT", "NULL", "ANY", "AXFR", "IXFR", "HINFO")


@dataclass(frozen=True)
class MetricEvent:
    """Typed counter/gauge metric emitted by the DNS watcher."""

    name: str
    labels: dict[str, str]
    value: float = 1.0


@dataclass(frozen=True)
class PolicyViolation:
    """Typed DNS or quota policy violation scoped to a source IP / orb slot."""

    rule: str
    host: str
    detail: str
    src_ip: str = ""
    slot: int | None = None


WatcherFinding = MetricEvent | PolicyViolation


class DnsAnomalyDetector:
    """Stateful per-source-IP sliding-window DNS tunneling and policy detector."""

    def __init__(self, config: dict[str, Any], slots: SlotRegistry | None = None) -> None:
        self.slots = slots or SlotRegistry([])
        self.strict_allowlist = bool(config.get("strict_dns_allowlist", False))
        doh_domains = config.get("doh_domains", DEFAULT_DOH_HOSTS)
        self.matcher = HostMatcher(
            list(config.get("allowed_domains", [])),
            doh_hosts=set(doh_domains),
        )
        self.forbidden_qtypes: set[str] = {
            q.upper() for q in config.get("forbidden_qtypes", DEFAULT_FORBIDDEN_QTYPES)
        }
        self.max_fqdn_length = int(config.get("max_fqdn_length", 100))
        self.allowlisted_max_fqdn_length = int(config.get("allowlisted_max_fqdn_length", 150))
        self.max_label_length = int(config.get("max_label_length", 45))
        self.max_label_entropy = float(config.get("max_label_entropy", 3.8))
        self.window_seconds = float(config.get("window_seconds", 10.0))
        self.max_queries_per_window = int(config.get("max_queries_per_window", 200))
        self.max_nxdomain_per_window = int(config.get("max_nxdomain_per_window", 20))

        self._query_times: dict[str, deque[float]] = {}
        self._nxdomain_times: dict[str, deque[float]] = {}
        self._last_src_by_host: dict[str, str] = {}
        self._run_id_by_src: dict[str, str | None] = {}

    def reset_for_slot_run(self, src_ip: str, run_id: str | None) -> None:
        if not src_ip:
            return
        if self._run_id_by_src.get(src_ip) != run_id:
            self._query_times.pop(src_ip, None)
            self._nxdomain_times.pop(src_ip, None)
            self._run_id_by_src[src_ip] = run_id

    @staticmethod
    def parse_dnsmasq_line(line: str) -> dict[str, str] | None:
        qm = QUERY_RE.search(line)
        if qm:
            return {
                "kind": "query",
                "qtype": qm.group(1).upper(),
                "host": qm.group(2).rstrip(".").lower(),
                "src": qm.group(3),
            }
        rm = REPLY_RE.search(line)
        if rm:
            return {
                "kind": "reply",
                "host": rm.group(1).rstrip(".").lower(),
                "answer": rm.group(2),
            }
        return None

    def _prune(self, dq: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()

    def _slot_for_ip(self, src_ip: str) -> int | None:
        info = self.slots.by_ip(src_ip)
        return info.slot if info is not None else None

    def process_line(self, line: str, now: float | None = None) -> list[WatcherFinding]:
        """Analyze one dnsmasq log line and return typed metrics and violations."""
        ts = time.monotonic() if now is None else now
        parsed = self.parse_dnsmasq_line(line)
        if not parsed:
            return []

        findings: list[WatcherFinding] = []

        if parsed["kind"] == "query":
            qtype = parsed["qtype"]
            host = parsed["host"]
            src_ip = parsed["src"]
            slot_num = self._slot_for_ip(src_ip)
            self._last_src_by_host[host] = src_ip

            q_window = self._query_times.setdefault(src_ip, deque())
            q_window.append(ts)
            self._prune(q_window, ts)

            findings.append(
                MetricEvent(
                    name="agent_vm_dns_queries_total",
                    labels={"qtype": qtype, "rcode": "QUERY"},
                    value=1.0,
                )
            )

            if qtype in self.forbidden_qtypes:
                findings.append(
                    PolicyViolation(
                        rule="dns_forbidden_qtype",
                        host=host,
                        detail=f"Forbidden DNS QTYPE {qtype} for {host}",
                        src_ip=src_ip,
                        slot=slot_num,
                    )
                )

            if self.matcher.is_doh(host):
                findings.append(
                    PolicyViolation(
                        rule="dns_doh_bypass",
                        host=host,
                        detail=f"Query to DoH resolver domain {host}",
                        src_ip=src_ip,
                        slot=slot_num,
                    )
                )

            is_allowed = self.matcher.is_allowed(host)
            if self.strict_allowlist and (self.matcher.exact or self.matcher.wildcards) and not is_allowed:
                findings.append(
                    PolicyViolation(
                        rule="dns_disallowed_domain",
                        host=host,
                        detail=f"DNS query outside allowlist: {host}",
                        src_ip=src_ip,
                        slot=slot_num,
                    )
                )

            fqdn_limit = (
                self.allowlisted_max_fqdn_length if is_allowed else self.max_fqdn_length
            )
            if len(host) > fqdn_limit:
                findings.append(
                    PolicyViolation(
                        rule="dns_tunnel_fqdn_length",
                        host=host,
                        detail=f"FQDN length {len(host)} exceeds limit {fqdn_limit}",
                        src_ip=src_ip,
                        slot=slot_num,
                    )
                )

            if not is_allowed:
                for label in host.split("."):
                    if len(label) > self.max_label_length:
                        entropy = shannon_entropy(label)
                        if entropy >= self.max_label_entropy:
                            findings.append(
                                PolicyViolation(
                                    rule="dns_tunnel_high_entropy",
                                    host=host,
                                    detail=(
                                        f"High-entropy long DNS label (len={len(label)}, "
                                        f"H={entropy:.2f})"
                                    ),
                                    src_ip=src_ip,
                                    slot=slot_num,
                                )
                            )
                            break

            if len(q_window) > self.max_queries_per_window:
                findings.append(
                    PolicyViolation(
                        rule="dns_query_flood",
                        host=host,
                        detail=(
                            f"{len(q_window)} DNS queries from {src_ip} in "
                            f"{self.window_seconds}s window"
                        ),
                        src_ip=src_ip,
                        slot=slot_num,
                    )
                )

        elif parsed["kind"] == "reply":
            host = parsed["host"]
            ans = parsed["answer"]
            rcode = (
                "NXDOMAIN"
                if ans == "NXDOMAIN"
                else ("NODATA" if ans.startswith("NODATA") else "OK")
            )
            findings.append(
                MetricEvent(
                    name="agent_vm_dns_queries_total",
                    labels={"qtype": "REPLY", "rcode": rcode},
                    value=1.0,
                )
            )
            if rcode == "NXDOMAIN":
                src_ip = self._last_src_by_host.get(host, "")
                if src_ip:
                    n_window = self._nxdomain_times.setdefault(src_ip, deque())
                    n_window.append(ts)
                    self._prune(n_window, ts)
                    if len(n_window) > self.max_nxdomain_per_window:
                        findings.append(
                            PolicyViolation(
                                rule="dns_nxdomain_burst",
                                host=host,
                                detail=(
                                    f"{len(n_window)} NXDOMAIN replies for {src_ip} in "
                                    f"{self.window_seconds}s window"
                                ),
                                src_ip=src_ip,
                                slot=self._slot_for_ip(src_ip),
                            )
                        )

        return findings


def parse_nft_quota(nft_json_text: str, quota_name: str) -> tuple[int, int] | None:
    """Return (limit_bytes, used_bytes) from `nft -j list quotas` JSON output."""
    try:
        doc = json.loads(nft_json_text)
    except json.JSONDecodeError:
        return None
    for entry in doc.get("nftables", []):
        quota = entry.get("quota")
        if isinstance(quota, dict) and quota.get("name") == quota_name:
            limit_bytes = int(quota.get("bytes", 0))
            used_bytes = int(quota.get("used", 0))
            return limit_bytes, used_bytes
    return None


def _active_slot_run_id(run_dir: str, slot_num: int) -> str | None:
    path = os.path.join(run_dir, "slots", f"slot{slot_num}.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        rid = data.get("run_id")
        return str(rid) if rid else None
    except Exception:  # noqa: BLE001
        return None


def _emit_finding(
    client: KillSwitchClient,
    finding: WatcherFinding,
    enforce_mode: EnforceMode,
) -> None:
    if isinstance(finding, MetricEvent):
        client.send(
            {
                "type": "metric",
                "kind": "counter",
                "name": finding.name,
                "labels": finding.labels,
                "value": finding.value,
            }
        )
        return

    # Watching dnsmasq logs / polling nft quotas cannot block inline.
    action = resolve_enforcement_action(enforce_mode, supports_block=False)
    action_label = "kill" if action is DecisionAction.KILL else "monitor"
    client.send(
        {
            "type": "event",
            "source": "watcher",
            "rule": finding.rule,
            "action": action_label,
            "slot": finding.slot,
            "src_ip": finding.src_ip,
            "host": finding.host,
            "detail": finding.detail,
        }
    )
    if action is DecisionAction.KILL:
        client.send(
            {
                "type": "kill",
                "source": "watcher",
                "rule": finding.rule,
                "slot": finding.slot,
                "src_ip": finding.src_ip,
                "dst_host": finding.host,
                "detail": finding.detail,
            }
        )


def _quota_poll_loop(
    stop_event: threading.Event,
    config: dict[str, Any],
    slots: SlotRegistry,
    client: KillSwitchClient,
) -> None:
    run_dir = str(config.get("run_dir", "/run/agent-dispatcher"))
    nft_table = str(config.get("nft_table", "inet agent-isolation")).split()
    interval = float(config.get("poll_interval_sec", 2.0))
    enforce_mode = EnforceMode.from_str(config.get("enforce_mode", "kill"))
    kill_on_quota = bool(config.get("kill_on_quota_exceeded", True))
    triggered_by_slot: dict[int, str] = {}

    while not stop_event.wait(interval):
        active_slots: list[tuple[int, str, str]] = []
        for s in slots.all_slots():
            run_id = _active_slot_run_id(run_dir, s.slot)
            if run_id:
                active_slots.append((s.slot, s.ip, run_id))
        if not active_slots:
            continue

        try:
            proc = subprocess.run(
                ["nft", "-j", "list", "quotas", *nft_table],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode != 0:
                continue
            for slot_num, slot_ip, run_id in active_slots:
                quota_name = f"slot{slot_num}_egress"
                parsed = parse_nft_quota(proc.stdout, quota_name)
                if not parsed:
                    continue
                limit_bytes, used_bytes = parsed
                client.send(
                    {
                        "type": "metric",
                        "kind": "gauge",
                        "name": "agent_vm_egress_quota_used_bytes",
                        "labels": {"slot": str(slot_num)},
                        "value": used_bytes,
                    }
                )
                if (
                    kill_on_quota
                    and limit_bytes > 0
                    and used_bytes >= limit_bytes
                    and triggered_by_slot.get(slot_num) != run_id
                ):
                    triggered_by_slot[slot_num] = run_id
                    _emit_finding(
                        client,
                        PolicyViolation(
                            rule="nft_quota_exceeded",
                            host="",
                            detail=(
                                f"nftables quota {quota_name} reached "
                                f"({used_bytes}/{limit_bytes} bytes)"
                            ),
                            src_ip=slot_ip,
                            slot=slot_num,
                        ),
                        enforce_mode,
                    )
        except Exception as exc:  # noqa: BLE001
            print(
                json.dumps({"event": "quota_poll_error", "error": str(exc)}),
                file=sys.stderr,
                flush=True,
            )


def main() -> int:
    cfg_path = os.environ.get("AGENT_WATCHER_CONFIG")
    if not cfg_path:
        print("AGENT_WATCHER_CONFIG is required", file=sys.stderr)
        return 2
    with open(cfg_path, "r", encoding="utf-8") as fh:
        config = json.load(fh)

    run_dir = str(config.get("run_dir", "/run/agent-dispatcher"))
    socket_path = str(config.get("socket_path", os.path.join(run_dir, "killswitch.sock")))
    dns_unit = str(config.get("dns_unit", "agent-dispatcher-dns.service"))
    enforce_mode = EnforceMode.from_str(config.get("enforce_mode", "kill"))
    slots = SlotRegistry.from_file(str(config.get("slots_json", "")))

    detector = DnsAnomalyDetector(config, slots=slots)
    client = KillSwitchClient(socket_path, log_event="watcher_killswitch_ipc_error")

    stop_event = threading.Event()
    journal_proc: subprocess.Popen[str] | None = None

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()
        if journal_proc is not None:
            journal_proc.terminate()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    quota_thread = threading.Thread(
        target=_quota_poll_loop,
        args=(stop_event, config, slots, client),
        daemon=True,
    )
    quota_thread.start()

    print(
        json.dumps(
            {
                "event": "policy_watcher_ready",
                "dns_unit": dns_unit,
                "slots": len(slots.all_slots()),
            }
        ),
        flush=True,
    )

    while not stop_event.is_set():
        journal_proc = subprocess.Popen(
            ["journalctl", "-u", dns_unit, "-f", "-n", "0", "-o", "cat"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert journal_proc.stdout is not None
        for line in journal_proc.stdout:
            if stop_event.is_set():
                break
            for s in slots.all_slots():
                detector.reset_for_slot_run(s.ip, _active_slot_run_id(run_dir, s.slot))
            for finding in detector.process_line(line):
                _emit_finding(client, finding, enforce_mode)
        journal_proc.wait()
        if not stop_event.is_set():
            time.sleep(1.0)

    return 0


if __name__ == "__main__":
    sys.exit(main())
