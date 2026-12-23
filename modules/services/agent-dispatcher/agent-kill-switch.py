#!/usr/bin/env python3
"""Host-side multi-orb automated kill-switch daemon and Prometheus exporter.

Listens on a root-owned Unix socket for kill, policy-event, metric, and
clear_slot JSON messages from the DNS/quota watcher and MITM proxy addon, and
executes ordered per-slot containment on policy violations:
  1. Add the offending orb's IP to nftables kill_src set
  2. Snapshot & flush conntrack entries for that IP
  3. Set the offending slot's TAP link down
  4. Launch GitHub installation token revocation in parallel (non-blocking)
  5. SIGKILL the transient orb-<id>.service cgroup
  6. Join token revocation thread after SIGKILL completes
  7. Save redacted incident forensics outside the job dir
  8. Atomically write kill-reasons/<orb_id>.json for `orb wait`
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import datetime
import grp
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from agent_security_common import SlotInfo, SlotRegistry  # noqa: E402


SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "github_token",
        "llm_api_key",
        "token",
        "secret",
        "api_key",
        "password",
        "cookie",
        "set-cookie",
    }
)

AUTH_HEADER_RE = re.compile(
    r"(?i)\b((?:Bearer|Basic|token)\s+)([A-Za-z0-9._\-+/=]{6,})"
)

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


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub known secret values and auth header payloads from text."""
    result = text
    for secret in sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True):
        result = result.replace(secret, "[REDACTED]")
    result = AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
    return result


def redact_obj(obj: Any, secrets: Iterable[str] = ()) -> Any:
    """Recursively redact sensitive keys and secret substrings in JSON objects."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in SENSITIVE_KEYS:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_obj(v, secrets)
        return cleaned
    if isinstance(obj, list):
        return [redact_obj(item, secrets) for item in obj]
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    return obj


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class MetricsRegistry:
    """Thread-safe Prometheus 0.0.4 text format metric registry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    def inc_counter(
        self,
        name: str,
        labels: dict[str, str] | None = None,
        amount: float = 1.0,
    ) -> None:
        if name not in METRIC_DEFINITIONS or amount < 0:
            return
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def set_gauge(
        self,
        name: str,
        value: float,
        labels: dict[str, str] | None = None,
    ) -> None:
        if name not in METRIC_DEFINITIONS:
            return
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._values[key] = float(value)

    def render(self) -> str:
        with self._lock:
            snapshot = list(self._values.items())

        by_name: dict[str, list[tuple[tuple[tuple[str, str], ...], float]]] = {}
        for (name, label_items), val in snapshot:
            by_name.setdefault(name, []).append((label_items, val))

        lines: list[str] = []
        for name in sorted(METRIC_DEFINITIONS):
            mtype, help_text = METRIC_DEFINITIONS[name]
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {mtype}")
            for label_items, val in sorted(by_name.get(name, [])):
                if label_items:
                    lbl_str = ",".join(
                        f'{k}="{_escape_label(v)}"' for k, v in label_items
                    )
                    lines.append(f"{name}{{{lbl_str}}} {val:g}")
                else:
                    lines.append(f"{name} {val:g}")
        return "\n".join(lines) + "\n"


def _default_run_cmd(argv: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def _default_revoke_github_token(token: str) -> tuple[bool, int]:
    req = urllib.request.Request(
        "https://api.github.com/installation/token",
        method="DELETE",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-dispatcher-kill-switch",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status == 204, resp.status
    except urllib.error.HTTPError as exc:
        return False, exc.code
    except Exception:  # noqa: BLE001
        return False, 0


def _atomic_write_json(path: str, data: dict[str, Any], mode: int = 0o600) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json_file(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class KillSwitchController:
    """Executes atomic per-slot containment, parallel token revocation, SIGKILL, and forensics."""

    def __init__(
        self,
        *,
        run_dir: str,
        incident_log_dir: str,
        slots: SlotRegistry,
        nft_table: str = "inet agent-isolation",
        metrics: MetricsRegistry | None = None,
        run_cmd: Callable[[list[str], float], tuple[int, str, str]] = _default_run_cmd,
        revoke_fn: Callable[[str], tuple[bool, int]] = _default_revoke_github_token,
        revoke_join_timeout: float = 5.0,
    ) -> None:
        self.run_dir = run_dir
        self.incident_log_dir = incident_log_dir
        self.slots = slots
        self.nft_table = nft_table
        self.metrics = metrics or MetricsRegistry()
        self.run_cmd = run_cmd
        self.revoke_fn = revoke_fn
        self.revoke_join_timeout = revoke_join_timeout
        self._lock = threading.Lock()
        self._killed_runs: dict[int, str] = {}
        self._last_records: dict[int, dict[str, Any]] = {}

    def _slot_meta_path(self, slot_num: int) -> str:
        return os.path.join(self.run_dir, "slots", f"slot{slot_num}.json")

    def _slot_secrets_path(self, slot_num: int) -> str:
        return os.path.join(self.run_dir, "proxy-secrets", f"slot{slot_num}.json")

    def _resolve_target(self, payload: dict[str, Any]) -> tuple[SlotInfo | None, dict[str, Any]]:
        slot_info: SlotInfo | None = None
        if payload.get("slot") is not None:
            slot_info = self.slots.by_slot(payload["slot"])
        if slot_info is None and payload.get("src_ip"):
            slot_info = self.slots.by_ip(str(payload["src_ip"]))

        meta: dict[str, Any] = {}
        if slot_info is not None:
            meta = _read_json_file(self._slot_meta_path(slot_info.slot))
        elif payload.get("orb_id"):
            target_orb = str(payload["orb_id"])
            for candidate in self.slots.all_slots():
                cand_meta = _read_json_file(self._slot_meta_path(candidate.slot))
                if cand_meta.get("orb_id") == target_orb:
                    slot_info = candidate
                    meta = cand_meta
                    break

        return slot_info, meta

    def _collect_secrets(self, meta: dict[str, Any], proxy_secrets: dict[str, Any]) -> list[str]:
        values: list[str] = []
        for source in (proxy_secrets, meta):
            for key in ("github_token", "llm_api_key", "github_placeholder", "llm_placeholder"):
                val = source.get(key)
                if isinstance(val, str) and len(val) >= 6:
                    values.append(val)
        return values

    def clear_slot(self, slot: int | str) -> dict[str, Any]:
        try:
            slot_num = int(slot)
        except (TypeError, ValueError):
            return {"ok": False, "error": f"invalid slot: {slot!r}"}
        with self._lock:
            self._killed_runs.pop(slot_num, None)
            self._last_records.pop(slot_num, None)
        return {"ok": True, "slot": slot_num}

    def trigger(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            slot_info, meta = self._resolve_target(payload)
            if slot_info is None:
                err_msg = "Unable to resolve target orb slot from src_ip/slot/orb_id"
                print(
                    json.dumps(
                        {"event": "kill_switch_unresolved_target", "payload": redact_obj(payload)},
                        sort_keys=True,
                    ),
                    file=sys.stderr,
                    flush=True,
                )
                return {"ok": False, "error": err_msg}

            slot_num = slot_info.slot
            vm_ip = slot_info.ip or str(meta.get("ip") or "")
            tap_dev = slot_info.tap or str(meta.get("tap") or "")
            run_id = str(meta.get("run_id") or payload.get("run_id") or "")
            orb_id = str(meta.get("orb_id") or payload.get("orb_id") or f"slot{slot_num}")
            unit_raw = str(meta.get("unit") or f"orb-{orb_id}.service")
            service_name = unit_raw if unit_raw.endswith(".service") else f"{unit_raw}.service"

            if run_id and self._killed_runs.get(slot_num) == run_id and slot_num in self._last_records:
                return {**self._last_records[slot_num], "ok": True, "already_killed": True}
            if not run_id and slot_num in self._killed_runs and slot_num in self._last_records:
                return {**self._last_records[slot_num], "ok": True, "already_killed": True}

            proxy_secrets = _read_json_file(self._slot_secrets_path(slot_num))
            secrets = self._collect_secrets(meta, proxy_secrets)

            rule = str(payload.get("rule") or "policy_violation")
            source = str(payload.get("source") or "unknown")
            dst_host = str(payload.get("dst_host") or payload.get("host") or "")
            dst_ip = str(payload.get("dst_ip") or "")
            dst_port = payload.get("dst_port")
            http_method = str(payload.get("http_method") or "")
            http_uri = str(payload.get("http_uri") or "")
            http_headers = payload.get("http_headers")
            if isinstance(http_headers, dict):
                redacted_headers: dict[str, Any] = redact_obj(http_headers, secrets)
            else:
                redacted_headers = {}
            detail = redact_text(str(payload.get("detail") or ""), secrets)

            now_utc = datetime.datetime.now(datetime.timezone.utc)
            triggered_at = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            table_parts = self.nft_table.split()
            steps: list[dict[str, Any]] = []

            # 1. Atomically add only this orb's IP to @kill_src
            if vm_ip:
                rc, _, err = self.run_cmd(
                    ["nft", "add", "element", *table_parts, "kill_src", "{", vm_ip, "}"],
                    2.0,
                )
                steps.append(
                    {"step": "nft_kill_src", "ip": vm_ip, "rc": rc, "err": redact_text(err, secrets)}
                )

            # 2. Snapshot and flush conntrack entries for this IP
            ct_out = ""
            ct_err = ""
            if vm_ip:
                _, ct_out, ct_err = self.run_cmd(["conntrack", "-L", "-s", vm_ip], 2.0)
                rc, _, err = self.run_cmd(["conntrack", "-D", "-s", vm_ip], 2.0)
                steps.append(
                    {"step": "conntrack_flush", "ip": vm_ip, "rc": rc, "err": redact_text(err, secrets)}
                )

            # 3. Drop the offending slot's TAP link
            if tap_dev:
                rc, _, err = self.run_cmd(["ip", "link", "set", tap_dev, "down"], 2.0)
                steps.append(
                    {"step": "tap_down", "tap": tap_dev, "rc": rc, "err": redact_text(err, secrets)}
                )

            # 4. Launch GitHub installation token revocation in parallel (non-blocking)
            revoke_result: dict[str, Any] = {"revoked": False, "status": 0}
            revoke_thread: threading.Thread | None = None
            gh_token = str(proxy_secrets.get("github_token") or meta.get("github_token") or "")
            if not gh_token and slot_info.job_dir:
                token_path = os.path.join(slot_info.job_dir, "github_token")
                try:
                    with open(token_path, "r", encoding="utf-8") as fh:
                        candidate_tok = fh.read().strip()
                    if candidate_tok and not candidate_tok.startswith("ghs_orb_canary_"):
                        gh_token = candidate_tok
                except OSError:
                    pass

            if gh_token:
                secrets.append(gh_token)

                def _revoke_worker() -> None:
                    ok, status = self.revoke_fn(gh_token)
                    revoke_result["revoked"] = ok
                    revoke_result["status"] = status

                revoke_thread = threading.Thread(target=_revoke_worker, daemon=True)
                revoke_thread.start()

            # 5. SIGKILL the transient orb unit immediately without waiting for HTTP revocation
            rc, _, err = self.run_cmd(
                ["systemctl", "kill", "--signal=SIGKILL", service_name],
                3.0,
            )
            steps.append(
                {
                    "step": "systemd_sigkill",
                    "unit": service_name,
                    "rc": rc,
                    "err": redact_text(err, secrets),
                }
            )

            # 6. Wait for parallel token revocation to finish (bounded)
            if revoke_thread is not None:
                deadline = time.monotonic() + self.revoke_join_timeout
                revoke_thread.join(timeout=max(0.0, deadline - time.monotonic()))
                steps.append(
                    {
                        "step": "github_token_revoke",
                        "ok": revoke_result["revoked"],
                        "status": revoke_result["status"],
                        "timed_out": revoke_thread.is_alive(),
                    }
                )

            # 7. Capture redacted incident forensics outside the job share
            safe_orb = re.sub(r"[^A-Za-z0-9_.-]+", "_", orb_id or "unknown")
            ts_slug = now_utc.strftime("%Y%m%dT%H%M%SZ")
            incident_dir = os.path.join(self.incident_log_dir, f"{ts_slug}-{safe_orb}")
            try:
                os.makedirs(incident_dir, mode=0o700, exist_ok=True)
                os.chmod(incident_dir, 0o700)

                _, nft_out, _ = self.run_cmd(["nft", "list", "table", *table_parts], 2.0)
                _, dns_out, _ = self.run_cmd(
                    [
                        "journalctl",
                        "-u",
                        "agent-dispatcher-dns.service",
                        "-n",
                        "100",
                        "--no-pager",
                        "-o",
                        "cat",
                    ],
                    3.0,
                )
                _, proxy_out, _ = self.run_cmd(
                    [
                        "journalctl",
                        "-u",
                        "agent-dispatcher-proxy.service",
                        "-n",
                        "100",
                        "--no-pager",
                        "-o",
                        "cat",
                    ],
                    3.0,
                )

                files_to_write = {
                    "nft-snapshot.txt": redact_text(nft_out, secrets),
                    "conntrack-snapshot.txt": redact_text(ct_out or ct_err, secrets),
                    "dns-recent.log": redact_text(dns_out, secrets),
                    "proxy-recent.log": redact_text(proxy_out, secrets),
                }
                for fname, content in files_to_write.items():
                    fpath = os.path.join(incident_dir, fname)
                    fd = os.open(fpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(content)
            except Exception as exc:  # noqa: BLE001
                incident_dir = f"error:{exc}"

            record: dict[str, Any] = {
                "ok": True,
                "run_id": run_id,
                "slot": slot_num,
                "orb_id": orb_id,
                "unit": service_name,
                "src_ip": vm_ip,
                "tap": tap_dev,
                "repo": meta.get("repo", ""),
                "issue": meta.get("issue"),
                "rule": rule,
                "source": source,
                "host": redact_text(dst_host, secrets),
                "dst_ip": redact_text(dst_ip, secrets),
                "dst_port": dst_port,
                "http_method": http_method,
                "http_uri": redact_text(http_uri, secrets),
                "http_headers": redacted_headers,
                "detail": detail,
                "triggered_at": triggered_at,
                "token_revoked": bool(revoke_result["revoked"]),
                "token_revoke_status": int(revoke_result["status"]),
                "incident_dir": incident_dir,
                "steps": steps,
                "payload": redact_obj(payload, secrets),
            }

            if not incident_dir.startswith("error:"):
                _atomic_write_json(os.path.join(incident_dir, "incident.json"), record, 0o600)

            # 8. Host-only kill reason for `orb wait` / agent-dispatch-once
            kill_reason_path = os.path.join(self.run_dir, "kill-reasons", f"{safe_orb}.json")
            _atomic_write_json(kill_reason_path, record, 0o600)

            self._killed_runs[slot_num] = run_id or "triggered"
            self._last_records[slot_num] = record

            self.metrics.inc_counter(
                "agent_vm_kill_switch_triggers_total",
                {"rule": rule, "source": source},
            )
            print(
                json.dumps(
                    {
                        "event": "kill_switch_triggered",
                        "run_id": run_id,
                        "slot": slot_num,
                        "orb_id": orb_id,
                        "unit": service_name,
                        "rule": rule,
                        "source": source,
                        "host": record["host"],
                        "token_revoked": record["token_revoked"],
                        "incident_dir": incident_dir,
                        "triggered_at": triggered_at,
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            return {**record, "already_killed": False}


def handle_message(controller: KillSwitchController, msg: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a single JSON protocol message from the Unix socket."""
    mtype = msg.get("type")
    if mtype == "kill":
        return controller.trigger(msg)
    if mtype == "clear_slot":
        return controller.clear_slot(msg.get("slot"))
    if mtype == "event":
        source = str(msg.get("source") or "unknown")
        rule = str(msg.get("rule") or "unknown")
        action = str(msg.get("action") or "log")
        controller.metrics.inc_counter(
            "agent_vm_policy_events_total",
            {"source": source, "rule": rule, "action": action},
        )
        print(
            json.dumps(
                {
                    "event": "policy_event",
                    "source": source,
                    "rule": rule,
                    "action": action,
                    "slot": msg.get("slot"),
                    "src_ip": msg.get("src_ip", ""),
                    "host": msg.get("dst_host") or msg.get("host", ""),
                    "detail": redact_text(str(msg.get("detail") or "")),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        return {"ok": True}
    if mtype == "metric":
        kind = str(msg.get("kind") or "counter")
        name = str(msg.get("name") or "")
        if name not in METRIC_DEFINITIONS:
            return {"ok": False, "error": f"unknown metric: {name!r}"}
        expected_kind, _ = METRIC_DEFINITIONS[name]
        if kind != expected_kind:
            return {"ok": False, "error": f"metric {name!r} expects kind {expected_kind!r}"}
        labels = {str(k): str(v) for k, v in (msg.get("labels") or {}).items()}
        try:
            val = float(msg.get("value", 1.0))
        except (TypeError, ValueError):
            return {"ok": False, "error": f"invalid metric value: {msg.get('value')!r}"}
        if kind == "gauge":
            controller.metrics.set_gauge(name, val, labels)
        else:
            controller.metrics.inc_counter(name, labels, val)
        return {"ok": True}
    return {"ok": False, "error": f"unknown message type: {mtype}"}


def _make_metrics_handler(metrics: MetricsRegistry) -> type[BaseHTTPRequestHandler]:
    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path not in ("/metrics", "/"):
                self.send_response(404)
                self.end_headers()
                return
            body = metrics.render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return MetricsHandler


def _serve_client(conn: socket.socket, controller: KillSwitchController) -> None:
    try:
        with conn, conn.makefile("r", encoding="utf-8", errors="replace") as reader:
            for line in reader:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError as exc:
                    resp = {"ok": False, "error": f"invalid json: {exc}"}
                else:
                    if isinstance(msg, dict):
                        resp = handle_message(controller, msg)
                    else:
                        resp = {"ok": False, "error": "payload must be a JSON object"}
                try:
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                except OSError:
                    break
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps({"event": "socket_client_error", "error": str(exc)}),
            file=sys.stderr,
            flush=True,
        )


def main() -> int:
    run_dir = os.environ.get("RUN_DIR", "/run/agent-dispatcher")
    socket_path = os.environ.get("SOCKET_PATH", os.path.join(run_dir, "killswitch.sock"))
    socket_group = os.environ.get("SOCKET_GROUP", "agent-proxy")
    incident_log_dir = os.environ.get(
        "INCIDENT_LOG_DIR", os.path.join(run_dir, "incidents")
    )
    metrics_port = int(os.environ.get("METRICS_PORT", "9815"))
    nft_table = os.environ.get("NFT_TABLE", "inet agent-isolation")
    slots_json = os.environ.get("ORB_SLOTS_JSON", "")

    os.makedirs(run_dir, mode=0o755, exist_ok=True)
    os.makedirs(os.path.join(run_dir, "kill-reasons"), mode=0o700, exist_ok=True)
    os.makedirs(incident_log_dir, mode=0o700, exist_ok=True)

    slots = SlotRegistry.from_file(slots_json)
    metrics = MetricsRegistry()
    controller = KillSwitchController(
        run_dir=run_dir,
        incident_log_dir=incident_log_dir,
        slots=slots,
        nft_table=nft_table,
        metrics=metrics,
    )

    http_server = ThreadingHTTPServer(("127.0.0.1", metrics_port), _make_metrics_handler(metrics))
    http_thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    http_thread.start()

    if os.path.exists(socket_path):
        os.unlink(socket_path)

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(socket_path)
    srv.listen(32)
    try:
        gid = grp.getgrnam(socket_group).gr_gid
        os.chown(socket_path, 0, gid)
        os.chmod(socket_path, 0o660)
    except KeyError:
        os.chmod(socket_path, 0o600)

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    print(
        json.dumps(
            {
                "event": "kill_switch_ready",
                "socket_path": socket_path,
                "metrics_port": metrics_port,
                "slots": len(slots.all_slots()),
            },
            sort_keys=True,
        ),
        flush=True,
    )

    while not stop_event.is_set():
        try:
            conn, _ = srv.accept()
        except OSError:
            break
        t = threading.Thread(target=_serve_client, args=(conn, controller), daemon=True)
        t.start()

    http_server.shutdown()
    try:
        if os.path.exists(socket_path):
            os.unlink(socket_path)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
