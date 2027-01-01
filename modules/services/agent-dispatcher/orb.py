#!/usr/bin/env python3
"""orb: pausable per-repo agent microVMs on homelab (ADR-0005/0006).

Single deep module encapsulating the host orb lifecycle, slot pool, locking
discipline, ZFS workspace storage, atomic credential/security metadata writes,
and log unit resolution behind the `OrbHostAdapter` seam.

Configured via a single JSON file referenced by `ORB_CONFIG`, plus
`ORB_SELF_BIN` for systemd `ExecStopPost=+<self_bin> _finalize <id>`.
Strictly stdlib-only.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, NoReturn, Protocol

PAUSE_TIMEOUT = 60
EXPIRE_DAYS = 14
TRASH_DAYS = 7

ORB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
BATCH_ISSUE_SUFFIX_RE = re.compile(r"-i(\d+)$")
ACTIVE_UNIT_STATES = frozenset(
    {"active", "activating", "deactivating", "reloading", "refreshing"}
)

USAGE = """\
usage: orb spawn OWNER/REPO [--name ID] [--branch B]   default id = repo name
       orb spawn ID                      resume a paused orb (running: no-op)
       orb pause ID                      guest poweroff, keep the workspace
       orb delete ID                     stop, destroy the dataset, forget it
       orb list [--json]
       orb attach ID [ssh args, e.g. -L 8080:localhost:8080]
       orb logs [TARGETS...] [--vm-only] [--no-follow] [journalctl args]
                                         follow VM + batch wrapper logs (slots, IDs, or all running)
       orb wait ID                       block until stopped, print result JSON
       orb refresh-tokens                re-mint GitHub tokens of running orbs
       orb gc                            expire idle orbs, purge trash, reap orphans
batch (used by agent-dispatch-once):
       orb spawn OWNER/REPO --spec FILE --issue N --title T [--dry-run]"""


class OrbError(Exception):
    """Runtime error (exit 1)."""


class OrbUsageError(Exception):
    """CLI usage error (exit 64)."""


class OrbNoFreeSlotError(Exception):
    """All pre-evaluated VM slots are occupied (exit 75)."""

    def __init__(self, max_slots: int) -> None:
        super().__init__(f"no free slot (max {max_slots} running)")
        self.max_slots = max_slots


@dataclass(frozen=True)
class OrbConfig:
    """Typed configuration loaded from the `ORB_CONFIG` JSON file."""

    slots: dict[str, dict[str, Any]]
    orb_run_dir: Path
    orb_state_root: Path
    zfs_parent: str
    zfs_quota: str
    vm_user: str
    vm_uid: int
    vm_gid: int
    memory_max: str
    cpu_quota: str
    timeout_seconds: int
    ssh_proxy: str
    agent_run_dir: Path = Path("/run/agent-dispatcher")
    proxy_user: str = "agent-proxy"
    monitoring_enabled: bool = False
    proxy_enabled: bool = False
    secretless_guest: bool = False
    proxy_ca_cert_file: str = ""
    github_app: bool = False
    agy_repos: list[str] = field(default_factory=list)
    llm_api_key_file: str = ""
    llm_api_key_env: str = "ANTHROPIC_API_KEY"
    self_bin: str = ""

    @property
    def state_dir(self) -> Path:
        return self.orb_state_root / "state"

    @property
    def ssh_key(self) -> Path:
        return self.orb_state_root / "ssh" / "id_ed25519"

    @property
    def ssh_pub_key(self) -> Path:
        return self.orb_state_root / "ssh" / "id_ed25519.pub"

    @property
    def agy_cred(self) -> Path:
        return self.orb_state_root / "agy-cred"

    @property
    def results_dir(self) -> Path:
        return self.orb_run_dir / "results"

    @property
    def lock_path(self) -> Path:
        return self.orb_run_dir / "lock"

    @property
    def trash_parent(self) -> str:
        return f"{self.zfs_parent}-trash"

    @property
    def slots_run_dir(self) -> Path:
        return self.agent_run_dir / "slots"

    @property
    def proxy_secrets_dir(self) -> Path:
        return self.agent_run_dir / "proxy-secrets"

    @property
    def kill_reasons_dir(self) -> Path:
        return self.agent_run_dir / "kill-reasons"

    def max_slot(self) -> int:
        if not self.slots:
            raise OrbError("no slots configured")
        return max(int(k) for k in self.slots)

    def slot_get(self, slot: int | str, key: str) -> Any:
        entry = self.slots.get(str(slot))
        if entry is None or key not in entry:
            raise OrbError(f"slot {slot} missing field {key!r}")
        return entry[key]

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, self_bin: str = "") -> OrbConfig:
        raw_slots = data.get("slots")
        if raw_slots is None and data.get("slots_json"):
            raw_slots = json.loads(Path(data["slots_json"]).read_text(encoding="utf-8"))
        if not isinstance(raw_slots, dict) or not raw_slots:
            raise OrbError("ORB_CONFIG must provide non-empty 'slots' or 'slots_json'")
        agy_raw = data.get("agy_repos") or []
        if isinstance(agy_raw, str):
            agy_repos = agy_raw.split()
        else:
            agy_repos = [str(x) for x in agy_raw]
        resolved_self = self_bin or str(data.get("self_bin") or os.path.realpath(__file__))
        return cls(
            slots={str(k): dict(v) for k, v in raw_slots.items()},
            orb_run_dir=Path(data["orb_run_dir"]),
            orb_state_root=Path(data["orb_state_root"]),
            agent_run_dir=Path(data.get("agent_run_dir") or "/run/agent-dispatcher"),
            proxy_user=str(data.get("proxy_user") or "agent-proxy"),
            monitoring_enabled=bool(data.get("monitoring_enabled", False)),
            proxy_enabled=bool(data.get("proxy_enabled", False)),
            secretless_guest=bool(data.get("secretless_guest", False)),
            proxy_ca_cert_file=str(data.get("proxy_ca_cert_file") or ""),
            zfs_parent=str(data["zfs_parent"]),
            zfs_quota=str(data["zfs_quota"]),
            vm_user=str(data["vm_user"]),
            vm_uid=int(data["vm_uid"]),
            vm_gid=int(data["vm_gid"]),
            memory_max=str(data["memory_max"]),
            cpu_quota=str(data["cpu_quota"]),
            timeout_seconds=int(data["timeout_seconds"]),
            github_app=bool(data.get("github_app", False)),
            agy_repos=agy_repos,
            llm_api_key_file=str(data.get("llm_api_key_file") or ""),
            llm_api_key_env=str(data.get("llm_api_key_env") or "ANTHROPIC_API_KEY"),
            ssh_proxy=str(data["ssh_proxy"]),
            self_bin=resolved_self,
        )

    @classmethod
    def from_env(cls) -> OrbConfig:
        cfg_path = os.environ.get("ORB_CONFIG")
        if not cfg_path:
            raise OrbError("ORB_CONFIG environment variable is not set")
        try:
            data = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OrbError(f"failed to read ORB_CONFIG ({cfg_path}): {exc}") from exc
        if not isinstance(data, dict):
            raise OrbError("ORB_CONFIG must contain a JSON object")
        return cls.from_dict(data, self_bin=os.environ.get("ORB_SELF_BIN", ""))


class OrbHostAdapter(Protocol):
    """Seam isolating OS/host side effects so `orb` logic is deeply unit-testable."""

    def euid(self) -> int: ...
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def lock(self, path: Path) -> Any: ...
    def run_cmd(
        self,
        argv: list[str],
        *,
        input_text: str | None = None,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]: ...
    def exec_cmd(self, argv: list[str]) -> NoReturn: ...
    def chown(self, path: Path, uid: int, gid: int) -> None: ...
    def lookup_group_gid(self, name: str) -> int: ...
    def random_hex(self, nbytes: int) -> str: ...


class RealOrbHostAdapter:
    """Production host adapter backed by real OS, filesystem, flock, and subprocess calls."""

    def euid(self) -> int:
        return os.geteuid()

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    @contextmanager
    def lock(self, path: Path) -> Iterator[None]:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_WRONLY | os.O_CLOEXEC
        fd = os.open(path, flags, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def run_cmd(
        self,
        argv: list[str],
        *,
        input_text: str | None = None,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv,
            input=input_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=check,
        )

    def exec_cmd(self, argv: list[str]) -> NoReturn:
        os.execvp(argv[0], argv)

    def chown(self, path: Path, uid: int, gid: int) -> None:
        os.chown(path, uid, gid)

    def lookup_group_gid(self, name: str) -> int:
        return grp.getgrnam(name).gr_gid

    def random_hex(self, nbytes: int) -> str:
        return secrets.token_hex(nbytes)


def _dispatch_unit_name(repo: str, issue: int) -> str:
    """Build the deterministic systemd transient unit name for a repo+issue dispatch."""
    normalized = repo.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    if len(slug) > 40:
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
        slug = f"{slug[:31].rstrip('-')}-{digest}"
    return f"agent-dispatch-{slug}-i{issue}"


def _batch_wrapper_unit(entry: dict[str, Any], slots_run_dir: str) -> str | None:
    """Resolve the batch dispatch wrapper systemd unit for a batch orb entry."""
    if entry.get("mode") != "batch":
        return None
    repo = entry.get("repo")
    issue: int | None = None
    slot = entry.get("slot")
    if isinstance(slot, int) and not isinstance(slot, bool) and slots_run_dir:
        slot_path = Path(slots_run_dir) / f"slot{slot}.json"
        if slot_path.is_file():
            try:
                slot_meta = json.loads(slot_path.read_text(encoding="utf-8"))
                if isinstance(slot_meta.get("repo"), str) and slot_meta["repo"]:
                    repo = slot_meta["repo"]
                raw_issue = slot_meta.get("issue")
                if isinstance(raw_issue, int) and not isinstance(raw_issue, bool):
                    issue = raw_issue
            except (OSError, ValueError):
                pass
    if issue is None:
        match = BATCH_ISSUE_SUFFIX_RE.search(str(entry.get("id") or ""))
        if match:
            issue = int(match.group(1))
    if isinstance(repo, str) and repo and issue is not None:
        return f"{_dispatch_unit_name(repo, issue)}.service"
    return None


def _resolve_log_units_with_warnings(
    state_dir: str | Path,
    targets: list[str],
    *,
    slots_run_dir: str | Path | None = None,
    vm_only: bool = False,
) -> tuple[list[str], list[str]]:
    """Resolve slot/ID targets into deduplicated systemd units and warnings."""
    entries: dict[str, dict[str, Any]] = {}
    running_by_slot: dict[int, dict[str, Any]] = {}
    state_path = Path(state_dir)
    slots_dir_str = str(slots_run_dir) if slots_run_dir is not None else ""

    if state_path.is_dir():
        for path in sorted(state_path.glob("*.json")):
            if path.name.startswith("."):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            orb_id = str(data.get("id") or path.stem)
            data.setdefault("id", orb_id)
            entries[orb_id] = data
            slot = data.get("slot")
            if (
                data.get("state") == "running"
                and isinstance(slot, int)
                and not isinstance(slot, bool)
            ):
                running_by_slot[slot] = data

    tokens: list[str] = []
    for raw in targets:
        for part in raw.split(","):
            tok = part.strip()
            if tok:
                tokens.append(tok)

    units: list[str] = []
    warnings: list[str] = []
    seen: set[str] = set()

    def _add(unit: str) -> None:
        if unit not in seen:
            seen.add(unit)
            units.append(unit)

    if not tokens:
        running = sorted(
            (e for e in entries.values() if e.get("state") == "running"),
            key=lambda e: (
                e["slot"]
                if isinstance(e.get("slot"), int) and not isinstance(e.get("slot"), bool)
                else 9999,
                str(e.get("id") or ""),
            ),
        )
        if not running:
            raise ValueError(
                "no running orbs (pass an orb ID to inspect historical logs)"
            )
        for entry in running:
            _add(f"orb-{entry['id']}.service")
            if not vm_only:
                wrapper = _batch_wrapper_unit(entry, slots_dir_str)
                if wrapper:
                    _add(wrapper)
        return units, warnings

    for tok in tokens:
        if tok.isdigit():
            entry = running_by_slot.get(int(tok))
            if entry is None:
                warnings.append(f"slot {tok} has no running orb")
                continue
            _add(f"orb-{entry['id']}.service")
            if not vm_only:
                wrapper = _batch_wrapper_unit(entry, slots_dir_str)
                if wrapper:
                    _add(wrapper)
        else:
            if not ORB_ID_RE.match(tok):
                raise ValueError(f"invalid orb id or slot: {tok}")
            _add(f"orb-{tok}.service")
            entry = entries.get(tok)
            if not vm_only and entry is not None:
                wrapper = _batch_wrapper_unit(entry, slots_dir_str)
                if wrapper:
                    _add(wrapper)

    if not units:
        raise ValueError("no matching orbs to tail")
    return units, warnings


def resolve_log_units(
    state_dir: str | Path,
    targets: list[str],
    *,
    slots_run_dir: str | Path | None = None,
    vm_only: bool = False,
) -> list[str]:
    """Resolve orb slot/ID targets into deduplicated systemd unit names."""
    units, _ = _resolve_log_units_with_warnings(
        state_dir,
        targets,
        slots_run_dir=slots_run_dir,
        vm_only=vm_only,
    )
    return units


def agy_repo_allowed(repo: str, patterns: list[str]) -> bool:
    """Return True if repo matches any OWNER/REPO or OWNER/* entry."""
    for pattern in patterns:
        if pattern.endswith("/*"):
            owner = pattern[:-2]
            if owner and "/" in repo:
                r_owner, r_name = repo.split("/", 1)
                if r_name and r_owner == owner:
                    return True
        elif pattern == repo:
            return True
    return False


def _clear_dir(path: Path) -> None:
    if not path.is_dir():
        return
    for child in list(path.iterdir()):
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _parse_iso_epoch(ts: str) -> float:
    normalized = ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _format_table(rows: list[list[str]]) -> str:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = []
    for row in rows:
        padded = [
            cell.ljust(widths[i]) if i < len(row) - 1 else cell
            for i, cell in enumerate(row)
        ]
        lines.append("  ".join(padded).rstrip())
    return "\n".join(lines)


class OrbManager:
    """Deep lifecycle manager for persistent interactive and ephemeral batch orbs."""

    def __init__(self, config: OrbConfig, host: OrbHostAdapter) -> None:
        self.cfg = config
        self.host = host

    # --- Time & state helpers -----------------------------------------------
    def _now_iso(self) -> str:
        return datetime.fromtimestamp(self.host.now(), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    def _now_compact(self) -> str:
        return datetime.fromtimestamp(self.host.now(), tz=timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ"
        )

    def _state_file(self, orb_id: str) -> Path:
        return self.cfg.state_dir / f"{orb_id}.json"

    def _read_state(self, orb_id: str) -> dict[str, Any] | None:
        path = self._state_file(orb_id)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _exists(self, orb_id: str) -> bool:
        return self._state_file(orb_id).is_file()

    def _all_states(self) -> list[dict[str, Any]]:
        if not self.cfg.state_dir.is_dir():
            return []
        states: list[dict[str, Any]] = []
        for path in sorted(self.cfg.state_dir.glob("*.json")):
            if path.name.startswith("."):
                continue
            states.append(json.loads(path.read_text(encoding="utf-8")))
        return states

    def _atomic_write_bytes(
        self,
        path: Path,
        data: bytes,
        *,
        mode: int,
        uid: int | None = None,
        gid: int | None = None,
        dir_mode: int | None = None,
        dir_uid: int | None = None,
        dir_gid: int | None = None,
    ) -> None:
        if dir_mode is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            if dir_uid is not None and dir_gid is not None:
                self.host.chown(path.parent, dir_uid, dir_gid)
            os.chmod(path.parent, dir_mode)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)

        fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", dir=path.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            if uid is not None and gid is not None:
                self.host.chown(tmp_path, uid, gid)
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, path)
        except BaseException:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def _write_state(self, orb_id: str, data: dict[str, Any]) -> None:
        payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        self._atomic_write_bytes(self._state_file(orb_id), payload, mode=0o600)

    def _write_guest_secret(self, path: Path, content: str | bytes) -> None:
        data = content.encode("utf-8") if isinstance(content, str) else content
        self._atomic_write_bytes(
            path,
            data,
            mode=0o400,
            uid=self.cfg.vm_uid,
            gid=self.cfg.vm_gid,
        )

    def _write_proxy_json(self, path: Path, data: dict[str, Any]) -> None:
        proxy_gid = self.host.lookup_group_gid(self.cfg.proxy_user)
        payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        self._atomic_write_bytes(
            path,
            payload,
            mode=0o640,
            uid=0,
            gid=proxy_gid,
            dir_mode=0o750,
            dir_uid=0,
            dir_gid=proxy_gid,
        )

    def _ensure_dir(
        self,
        path: Path,
        mode: int,
        *,
        uid: int | None = None,
        gid: int | None = None,
    ) -> None:
        path.mkdir(parents=True, exist_ok=True)
        if uid is not None and gid is not None:
            self.host.chown(path, uid, gid)
        os.chmod(path, mode)

    # --- Host command queries -----------------------------------------------
    def _unit_alive(self, orb_id: str) -> bool:
        proc = self.host.run_cmd(["systemctl", "is-active", f"orb-{orb_id}"])
        return proc.stdout.strip() in ACTIVE_UNIT_STATES

    def _ds_exists(self, dataset: str) -> bool:
        proc = self.host.run_cmd(["zfs", "list", "-H", "-o", "name", dataset])
        return proc.returncode == 0

    def _ds_children(self, parent: str) -> list[str]:
        proc = self.host.run_cmd(
            ["zfs", "list", "-H", "-o", "name", "-d", "1", "-t", "filesystem", parent]
        )
        if proc.returncode != 0:
            return []
        prefix = f"{parent}/"
        children: list[str] = []
        for line in proc.stdout.splitlines():
            name = line.strip()
            if name.startswith(prefix):
                children.append(name[len(prefix) :])
        return children

    def _is_mountpoint(self, path: Path) -> bool:
        return self.host.run_cmd(["mountpoint", "-q", str(path)]).returncode == 0

    def _unmount(self, path: Path) -> None:
        if self.host.run_cmd(["umount", str(path)]).returncode != 0:
            self.host.run_cmd(["umount", "-l", str(path)])

    def _mint_token(self, repo: str) -> str | None:
        if not self.cfg.github_app:
            return None
        proc = self.host.run_cmd(["mint-github-app-token", repo])
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()

    def _run_checked(self, argv: list[str], error_prefix: str) -> None:
        proc = self.host.run_cmd(argv)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            msg = f"{error_prefix}: {detail}" if detail else error_prefix
            raise OrbError(msg)

    # --- Host bootstrap & locking -------------------------------------------
    def ensure_host(self) -> None:
        self._ensure_dir(self.cfg.orb_run_dir, 0o755)
        self._ensure_dir(self.cfg.orb_state_root, 0o700)
        self._ensure_dir(self.cfg.state_dir, 0o700)
        self._ensure_dir(self.cfg.ssh_key.parent, 0o700)
        self._ensure_dir(self.cfg.results_dir, 0o700)
        if not self.cfg.ssh_key.is_file():
            self._run_checked(
                [
                    "ssh-keygen",
                    "-q",
                    "-t",
                    "ed25519",
                    "-N",
                    "",
                    "-C",
                    "orb-host",
                    "-f",
                    str(self.cfg.ssh_key),
                ],
                "ssh-keygen failed",
            )
        for ds in (self.cfg.zfs_parent, self.cfg.trash_parent):
            if not self._ds_exists(ds):
                self._run_checked(
                    ["zfs", "create", "-o", "mountpoint=none", ds],
                    f"failed to create dataset {ds}",
                )

    def _used_slots_locked(self) -> set[int]:
        used: set[int] = set()
        for entry in self._all_states():
            slot = entry.get("slot")
            if entry.get("state") == "running" and isinstance(slot, int) and not isinstance(slot, bool):
                used.add(slot)
        return used

    def _free_slot_locked(self) -> int | None:
        used = self._used_slots_locked()
        for slot in range(1, self.cfg.max_slot() + 1):
            if slot not in used:
                return slot
        return None

    def finalize_locked(self, orb_id: str) -> None:
        """Release all host resources held by an orb. Idempotent; caller holds lock."""
        entry = self._read_state(orb_id)
        if entry is None:
            return
        slot = entry.get("slot")
        if slot is not None:
            job = Path(self.cfg.slot_get(slot, "jobDir"))
            ws = Path(self.cfg.slot_get(slot, "workspaceDir"))
            vm_state = Path(self.cfg.slot_get(slot, "stateDir"))
            ip = str(self.cfg.slot_get(slot, "ip") or "")
            tap = str(self.cfg.slot_get(slot, "tapId") or "")

            kill_src = self.cfg.kill_reasons_dir / f"{orb_id}.json"
            has_results = kill_src.is_file() or any(
                (job / name).exists()
                for name in ("status", "pr_url", "clarification.md")
            )
            if has_results:
                res_dir = self.cfg.results_dir / orb_id
                self._ensure_dir(res_dir, 0o700)
                for name in ("status", "pr_url", "clarification.md"):
                    src = job / name
                    if src.is_file():
                        shutil.copyfile(src, res_dir / name)
                if kill_src.is_file():
                    shutil.copyfile(kill_src, res_dir / "kill_reason.json")
                    kill_src.unlink(missing_ok=True)

            (self.cfg.slots_run_dir / f"slot{slot}.json").unlink(missing_ok=True)
            (self.cfg.proxy_secrets_dir / f"slot{slot}.json").unlink(missing_ok=True)

            if ip:
                self.host.run_cmd(
                    [
                        "nft",
                        "delete",
                        "element",
                        "inet",
                        "agent-isolation",
                        "kill_src",
                        f"{{ {ip} }}",
                    ]
                )
            if tap:
                self.host.run_cmd(["ip", "link", "set", tap, "up"])

            _clear_dir(job)
            _clear_dir(vm_state)
            if self._is_mountpoint(ws):
                self._unmount(ws)

        if entry.get("state") == "running":
            entry["state"] = "paused"
            entry["slot"] = None
            entry["paused_at"] = self._now_iso()
            self._write_state(orb_id, entry)

    def reconcile_locked(self) -> None:
        for entry in self._all_states():
            orb_id = str(entry.get("id") or "")
            if orb_id and entry.get("state") == "running" and not self._unit_alive(orb_id):
                self.finalize_locked(orb_id)

    def reconcile(self) -> None:
        with self.host.lock(self.cfg.lock_path):
            self.reconcile_locked()

    # --- Slot preparation & unit launch -------------------------------------
    def _copy_agy_creds(self, job: Path) -> None:
        agy_src = (
            self.cfg.agy_cred / ".gemini"
            if (self.cfg.agy_cred / ".gemini").is_dir()
            else self.cfg.agy_cred
        )
        if not agy_src.is_dir() or not any(agy_src.iterdir()):
            print(
                f"orb: warning: {agy_src} is empty; agy will not be logged in",
                file=sys.stderr,
            )
            return
        dest = job / "agy"
        shutil.copytree(agy_src, dest)
        for root, dirs, files in os.walk(dest):
            root_path = Path(root)
            self.host.chown(root_path, self.cfg.vm_uid, self.cfg.vm_gid)
            os.chmod(root_path, 0o700)
            for name in files:
                fpath = root_path / name
                if fpath.is_symlink():
                    continue
                is_exec = bool(fpath.stat().st_mode & 0o111)
                self.host.chown(fpath, self.cfg.vm_uid, self.cfg.vm_gid)
                os.chmod(fpath, 0o700 if is_exec else 0o600)
            for name in dirs:
                dpath = root_path / name
                self.host.chown(dpath, self.cfg.vm_uid, self.cfg.vm_gid)
                os.chmod(dpath, 0o700)

    def prepare_slot(
        self,
        orb_id: str,
        slot: int,
        *,
        spec: Path | None = None,
        issue: str = "",
        title: str = "",
        dry_run: bool = False,
    ) -> None:
        entry = self._read_state(orb_id)
        if entry is None:
            raise OrbError(f"no such orb: {orb_id}")
        repo = str(entry["repo"])
        branch = str(entry.get("branch") or "")
        mode = "batch" if spec is not None else "interactive"

        slot_dir = Path(self.cfg.slot_get(slot, "slotDir"))
        job = Path(self.cfg.slot_get(slot, "jobDir"))
        ws = Path(self.cfg.slot_get(slot, "workspaceDir"))
        vm_state = Path(self.cfg.slot_get(slot, "stateDir"))
        ip = str(self.cfg.slot_get(slot, "ip") or "")
        tap = str(self.cfg.slot_get(slot, "tapId") or "")

        self._ensure_dir(slot_dir.parent, 0o755)
        for path in (slot_dir, job, ws, vm_state):
            self._ensure_dir(path, 0o700, uid=self.cfg.vm_uid, gid=self.cfg.vm_gid)
        _clear_dir(job)
        _clear_dir(vm_state)

        (self.cfg.kill_reasons_dir / f"{orb_id}.json").unlink(missing_ok=True)
        if self.cfg.monitoring_enabled:
            if ip:
                self.host.run_cmd(
                    [
                        "nft",
                        "delete",
                        "element",
                        "inet",
                        "agent-isolation",
                        "kill_src",
                        f"{{ {ip} }}",
                    ]
                )
            self.host.run_cmd(
                [
                    "nft",
                    "reset",
                    "quota",
                    "inet",
                    "agent-isolation",
                    f"slot{slot}_egress",
                ]
            )
        if tap:
            self.host.run_cmd(["ip", "link", "set", tap, "up"])

        if self._is_mountpoint(ws):
            raise OrbError(f"slot {slot} workspace is still mounted")
        dataset = f"{self.cfg.zfs_parent}/{orb_id}"
        new_ds = False
        if not self._ds_exists(dataset):
            self._run_checked(
                [
                    "zfs",
                    "create",
                    "-o",
                    "mountpoint=legacy",
                    "-o",
                    f"quota={self.cfg.zfs_quota}",
                    dataset,
                ],
                f"failed to create dataset {dataset}",
            )
            new_ds = True
        self._run_checked(
            ["mount", "-t", "zfs", dataset, str(ws)],
            f"failed to mount {dataset}",
        )
        if new_ds:
            self.host.chown(ws, self.cfg.vm_uid, self.cfg.vm_gid)
            os.chmod(ws, 0o700)

        run_id = f"{orb_id}-{self._now_compact()}-{self.host.random_hex(4)}"

        orb_meta: dict[str, Any] = {
            "id": orb_id,
            "repo": repo,
            "branch": branch or None,
            "mode": mode,
        }
        if mode == "batch":
            orb_meta.update(
                {
                    "issue_number": int(issue),
                    "issue_title": title,
                    "dry_run": dry_run,
                    "llm_api_key_env": self.cfg.llm_api_key_env,
                }
            )
        self._write_guest_secret(
            job / "orb.json",
            json.dumps(orb_meta, indent=2) + "\n",
        )
        self._write_guest_secret(
            job / "authorized_keys",
            self.cfg.ssh_pub_key.read_bytes(),
        )

        if self.cfg.proxy_enabled and self.cfg.proxy_ca_cert_file:
            ca_path = Path(self.cfg.proxy_ca_cert_file)
            if ca_path.is_file() and ca_path.stat().st_size > 0:
                self._atomic_write_bytes(
                    job / "proxy-ca.pem",
                    ca_path.read_bytes(),
                    mode=0o444,
                    uid=self.cfg.vm_uid,
                    gid=self.cfg.vm_gid,
                )

        gh_canary = ""
        token = self._mint_token(repo)
        if token is not None:
            if self.cfg.proxy_enabled and self.cfg.secretless_guest:
                gh_canary = f"ghs_orb_canary_{self.host.random_hex(16)}"
                self._write_guest_secret(job / "github_token", gh_canary)
            else:
                self._write_guest_secret(job / "github_token", token)
        elif self.cfg.github_app:
            if mode == "batch":
                raise OrbError(f"cannot mint a GitHub token for {repo}")
            print(
                f"orb: warning: cannot mint a GitHub token for {repo}; orb has no push access",
                file=sys.stderr,
            )

        if agy_repo_allowed(repo, self.cfg.agy_repos):
            self._copy_agy_creds(job)

        llm_canary = ""
        llm_real = ""
        if mode == "batch":
            assert spec is not None
            self._write_guest_secret(job / "spec.md", spec.read_bytes())
            if self.cfg.llm_api_key_file:
                key_path = Path(self.cfg.llm_api_key_file)
                if key_path.is_file() and os.access(key_path, os.R_OK):
                    llm_real = key_path.read_text(encoding="utf-8").rstrip("\n")
                    if self.cfg.proxy_enabled and self.cfg.secretless_guest:
                        llm_canary = f"sk-orb-canary_{self.host.random_hex(16)}"
                        self._write_guest_secret(job / "llm_api_key", llm_canary)
                    else:
                        self._write_guest_secret(job / "llm_api_key", llm_real)

        if self.cfg.proxy_enabled and self.cfg.secretless_guest:
            self._write_proxy_json(
                self.cfg.proxy_secrets_dir / f"slot{slot}.json",
                {
                    "run_id": run_id,
                    "repo": repo,
                    "github_placeholder": gh_canary,
                    "github_token": token or "",
                    "llm_placeholder": llm_canary,
                    "llm_api_key": llm_real,
                },
            )

        self._write_proxy_json(
            self.cfg.slots_run_dir / f"slot{slot}.json",
            {
                "run_id": run_id,
                "orb_id": orb_id,
                "unit": f"orb-{orb_id}.service",
                "slot": slot,
                "ip": ip,
                "tap": tap,
                "repo": repo,
                "mode": mode,
                "issue": int(issue) if issue else None,
            },
        )

    def start_unit(self, orb_id: str, slot: int, *, is_batch: bool) -> None:
        vm_state = str(self.cfg.slot_get(slot, "stateDir"))
        # Fail closed: no firewall table, no VM.
        if (
            self.host.run_cmd(
                ["nft", "list", "table", "inet", "agent-isolation"]
            ).returncode
            != 0
        ):
            raise OrbError("nft table agent-isolation missing; refusing to boot")

        self.host.run_cmd(["systemctl", "reset-failed", f"orb-{orb_id}"])
        argv = [
            "systemd-run",
            f"--unit=orb-{orb_id}",
            "--collect",
            "--quiet",
            f"--uid={self.cfg.vm_user}",
            f"--gid={self.cfg.vm_user}",
            "-p",
            "SupplementaryGroups=kvm",
            "-p",
            f"WorkingDirectory={vm_state}",
            "-p",
            f"MemoryMax={self.cfg.memory_max}",
            "-p",
            f"CPUQuota={self.cfg.cpu_quota}",
            "-E",
            f"AGENT_VM_STATE_DIR={vm_state}",
            # "+" runs cleanup as root even though the VM unit runs as agent-vm.
            "-p",
            f"ExecStopPost=+{self.cfg.self_bin} _finalize {orb_id}",
        ]
        if is_batch:
            argv.extend(["-p", f"RuntimeMaxSec={self.cfg.timeout_seconds}"])
        argv.append(str(self.cfg.slot_get(slot, "launcher")))
        self._run_checked(argv, f"failed to start orb-{orb_id}")

    def _spawn_abort(self, orb_id: str) -> None:
        entry = self._read_state(orb_id)
        is_batch = entry is not None and entry.get("mode") == "batch"
        self.finalize_locked(orb_id)
        if is_batch:
            dataset = f"{self.cfg.zfs_parent}/{orb_id}"
            if self._ds_exists(dataset):
                self.host.run_cmd(["zfs", "destroy", "-r", dataset])
            self._state_file(orb_id).unlink(missing_ok=True)

    # --- Commands -----------------------------------------------------------
    def cmd_spawn(self, args: list[str]) -> int:
        target = ""
        name = ""
        has_name = False
        branch = ""
        spec_str = ""
        issue = ""
        title = ""
        dry_run = False
        mode = "interactive"

        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--name":
                if i + 1 >= len(args):
                    raise OrbUsageError()
                name = args[i + 1]
                has_name = True
                i += 2
            elif tok == "--branch":
                if i + 1 >= len(args):
                    raise OrbUsageError()
                branch = args[i + 1]
                i += 2
            elif tok == "--spec":
                if i + 1 >= len(args):
                    raise OrbUsageError()
                spec_str = args[i + 1]
                mode = "batch"
                i += 2
            elif tok == "--issue":
                if i + 1 >= len(args):
                    raise OrbUsageError()
                issue = args[i + 1]
                i += 2
            elif tok == "--title":
                if i + 1 >= len(args):
                    raise OrbUsageError()
                title = args[i + 1]
                i += 2
            elif tok == "--dry-run":
                dry_run = True
                i += 1
            elif tok.startswith("-"):
                raise OrbUsageError()
            else:
                if target:
                    raise OrbUsageError()
                target = tok
                i += 1

        if not target:
            raise OrbUsageError()

        spec_path: Path | None = None
        if mode == "batch":
            if has_name:
                raise OrbError("--name cannot be used with --spec")
            spec_path = Path(spec_str)
            if not spec_path.is_file() or not issue.isdigit():
                raise OrbError("batch spawn needs --spec FILE and a numeric --issue")
        elif issue or title or dry_run:
            raise OrbError("--issue, --title and --dry-run need --spec")

        if branch and (branch.startswith("-") or not BRANCH_RE.match(branch)):
            raise OrbError(f"invalid branch: {branch}")

        repo = ""
        if "/" in target:
            repo = target
            if not REPO_RE.match(repo):
                raise OrbError(f"invalid repo: {repo}")
            if has_name:
                orb_id = name
            else:
                repo_name = repo.split("/", 1)[1].lower()
                orb_id = re.sub(r"[^a-z0-9]", "-", repo_name).lstrip("-")[:32]
                if mode == "batch":
                    orb_id = f"{orb_id}-i{issue}"
        else:
            orb_id = target
            if branch or has_name or mode != "interactive":
                raise OrbError(f"resume takes no options: orb spawn {orb_id}")

        if not ORB_ID_RE.match(orb_id):
            raise OrbError(f"invalid orb id: {orb_id}")

        self.ensure_host()
        with self.host.lock(self.cfg.lock_path):
            self.reconcile_locked()
            existing = self._read_state(orb_id)
            if existing is not None:
                ex_repo = str(existing.get("repo") or "")
                ex_branch = str(existing.get("branch") or "")
                if repo and (ex_repo != repo or ex_branch != branch):
                    raise OrbError(
                        f"orb {orb_id} already exists for {ex_repo} branch '{ex_branch}'"
                    )
                if existing.get("state") == "running":
                    print(orb_id)
                    return 0
                if not repo and existing.get("mode") == "batch":
                    raise OrbError(f"orb {orb_id} is a finished batch orb; delete it")
            elif not repo:
                raise OrbError(f"no such orb: {orb_id}")

            slot = self._free_slot_locked()
            if slot is None:
                raise OrbNoFreeSlotError(self.cfg.max_slot())

            entry = existing
            if entry is None:
                entry = {
                    "id": orb_id,
                    "repo": repo,
                    "branch": branch or None,
                    "slot": None,
                    "state": "paused",
                    "created": self._now_iso(),
                    "paused_at": None,
                    "mode": mode,
                }
            entry["state"] = "running"
            entry["slot"] = slot
            self._write_state(orb_id, entry)

            try:
                self.prepare_slot(
                    orb_id,
                    slot,
                    spec=spec_path,
                    issue=issue,
                    title=title,
                    dry_run=dry_run,
                )
                self.start_unit(orb_id, slot, is_batch=(entry.get("mode") == "batch"))
            except BaseException:
                self._spawn_abort(orb_id)
                raise

        print(orb_id)
        return 0

    def cmd_pause(self, args: list[str]) -> int:
        if not args:
            raise OrbUsageError("usage: orb pause ID")
        orb_id = args[0]
        if not self._exists(orb_id):
            raise OrbError(f"no such orb: {orb_id}")

        if self._unit_alive(orb_id):
            try:
                self.host.run_cmd(
                    [self.cfg.self_bin, "_ssh", orb_id, "--", "sudo", "poweroff"],
                    timeout=15,
                )
            except subprocess.TimeoutExpired:
                pass
            for _ in range(PAUSE_TIMEOUT):
                if not self._unit_alive(orb_id):
                    break
                self.host.sleep(1)
            if self._unit_alive(orb_id):
                print(
                    f"orb: {orb_id} did not power off within {PAUSE_TIMEOUT}s; stopping",
                    file=sys.stderr,
                )
                self._run_checked(
                    ["systemctl", "stop", f"orb-{orb_id}"],
                    f"failed to stop orb-{orb_id}",
                )

        self.reconcile()
        print(f"{orb_id} paused")
        return 0

    def cmd_delete(self, args: list[str]) -> int:
        if not args:
            raise OrbUsageError("usage: orb delete ID")
        orb_id = args[0]
        if not ORB_ID_RE.match(orb_id):
            raise OrbError(f"invalid orb id: {orb_id}")

        with self.host.lock(self.cfg.lock_path):
            self.reconcile_locked()
            need_stop = self._unit_alive(orb_id)

        if need_stop:
            self.host.run_cmd(["systemctl", "stop", f"orb-{orb_id}"])

        with self.host.lock(self.cfg.lock_path):
            self.reconcile_locked()
            if self._unit_alive(orb_id):
                raise OrbError(f"orb {orb_id} is still running; not deleting")
            dataset = f"{self.cfg.zfs_parent}/{orb_id}"
            if self._ds_exists(dataset):
                self._run_checked(
                    ["zfs", "destroy", "-r", dataset],
                    f"failed to destroy dataset {dataset}",
                )
            self._state_file(orb_id).unlink(missing_ok=True)
            shutil.rmtree(self.cfg.results_dir / orb_id, ignore_errors=True)

        print(f"{orb_id} deleted")
        return 0

    def cmd_list(self, args: list[str]) -> int:
        self.reconcile()
        states = self._all_states()
        if args and args[0] == "--json":
            print(json.dumps(states, indent=2))
            return 0
        rows = [["ID", "REPO", "BRANCH", "STATE", "SLOT", "CREATED", "PAUSED_AT", "MODE"]]
        for entry in states:
            rows.append(
                [
                    str(entry.get("id") or "-"),
                    str(entry.get("repo") or "-"),
                    str(entry.get("branch") or "-"),
                    str(entry.get("state") or "-"),
                    str(entry["slot"]) if entry.get("slot") is not None else "-",
                    str(entry.get("created") or "-"),
                    str(entry.get("paused_at") or "-"),
                    str(entry.get("mode") or "-"),
                ]
            )
        print(_format_table(rows))
        return 0

    def cmd_ssh(self, args: list[str]) -> int:
        if not args:
            raise OrbUsageError("usage: orb _ssh ID [ssh args] [-- command]")
        orb_id = args[0]
        entry = self._read_state(orb_id)
        slot = entry.get("slot") if entry else None
        if slot is None or not self._unit_alive(orb_id):
            raise OrbError(f"orb {orb_id} is not running")

        opts: list[str] = []
        remote: list[str] = []
        rest = args[1:]
        for idx, tok in enumerate(rest):
            if tok == "--":
                remote = rest[idx + 1 :]
                break
            opts.append(tok)

        vsock_socket = self.cfg.slot_get(slot, "vsockSocket")
        argv = [
            "ssh",
            "-i",
            str(self.cfg.ssh_key),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-o",
            f"ProxyCommand={self.cfg.ssh_proxy} %h %p",
            "-o",
            "ProxyUseFdpass=yes",
            *opts,
            f"user@vsock-mux{vsock_socket}",
            *remote,
        ]
        self.host.exec_cmd(argv)

    def cmd_attach(self, args: list[str]) -> int:
        if not args:
            raise OrbUsageError("usage: orb attach ID [ssh args]")
        orb_id = args[0]
        if not self._exists(orb_id):
            raise OrbError(f"no such orb: {orb_id}")
        return self.cmd_ssh([orb_id, "-t", *args[1:], "--", "tmux", "new-session", "-A", "-s", "main"])

    def cmd_logs(self, args: list[str]) -> int:
        vm_only = False
        follow = True
        targets: list[str] = []
        journal_args: list[str] = []

        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--vm-only":
                vm_only = True
                i += 1
            elif tok == "--no-follow":
                follow = False
                i += 1
            elif tok == "--":
                journal_args = args[i + 1 :]
                break
            elif tok.startswith("-"):
                journal_args = args[i:]
                break
            else:
                targets.append(tok)
                i += 1

        self.reconcile()
        try:
            units, warnings = _resolve_log_units_with_warnings(
                self.cfg.state_dir,
                targets,
                slots_run_dir=self.cfg.slots_run_dir,
                vm_only=vm_only,
            )
        except ValueError as exc:
            print(f"orb logs: {exc}", file=sys.stderr)
            return 1

        for warn in warnings:
            print(f"orb logs: warning: {warn}", file=sys.stderr)

        jcmd = ["journalctl"]
        if follow:
            jcmd.append("-f")
        for unit in units:
            jcmd.extend(["-u", unit])
        jcmd.extend(journal_args)
        self.host.exec_cmd(jcmd)

    def cmd_wait(self, args: list[str]) -> int:
        if not args:
            raise OrbUsageError("usage: orb wait ID")
        orb_id = args[0]
        if not self._exists(orb_id):
            raise OrbError(f"no such orb: {orb_id}")
        while self._unit_alive(orb_id):
            self.host.sleep(5)
        self.reconcile()

        res_dir = self.cfg.results_dir / orb_id

        def _read_opt(name: str) -> str | None:
            path = res_dir / name
            if not path.is_file():
                return None
            text = path.read_text(encoding="utf-8").rstrip("\n")
            return text if text != "" else None

        kr: Any = None
        kr_path = res_dir / "kill_reason.json"
        if kr_path.is_file():
            kr = json.loads(kr_path.read_text(encoding="utf-8"))

        payload = {
            "status": _read_opt("status"),
            "pr_url": _read_opt("pr_url"),
            "clarification": _read_opt("clarification.md"),
            "kill_reason": kr,
        }
        print(json.dumps(payload, indent=2))
        return 0

    def cmd_refresh_tokens(self) -> int:
        if not self.cfg.github_app:
            return 0
        for entry in self._all_states():
            if entry.get("state") != "running":
                continue
            orb_id = str(entry["id"])
            repo = str(entry["repo"])
            slot = entry.get("slot")
            if slot is None:
                continue
            token = self._mint_token(repo)
            if token is None:
                print(
                    f"orb: cannot re-mint token for {orb_id} ({repo})",
                    file=sys.stderr,
                )
                continue
            with self.host.lock(self.cfg.lock_path):
                # Re-check under lock: the orb may have stopped while minting.
                current = self._read_state(orb_id)
                if (
                    current is None
                    or current.get("state") != "running"
                    or current.get("slot") != slot
                ):
                    continue
                if self.cfg.proxy_enabled and self.cfg.secretless_guest:
                    sec_file = self.cfg.proxy_secrets_dir / f"slot{slot}.json"
                    if sec_file.is_file():
                        sec_data = json.loads(sec_file.read_text(encoding="utf-8"))
                        sec_data["github_token"] = token
                        self._write_proxy_json(sec_file, sec_data)
                    else:
                        print(
                            f"orb: warning: missing {sec_file} for secretless orb {orb_id}; "
                            "keeping guest canary intact",
                            file=sys.stderr,
                        )
                else:
                    job = Path(self.cfg.slot_get(slot, "jobDir"))
                    self._write_guest_secret(job / "github_token", token)
        return 0

    def _to_trash(self, orb_id: str, epoch: int, reason: str) -> bool:
        src = f"{self.cfg.zfs_parent}/{orb_id}"
        dst = f"{self.cfg.trash_parent}/{orb_id}-{epoch}"
        proc = self.host.run_cmd(["zfs", "rename", src, dst])
        if proc.returncode == 0:
            print(f"orb gc: {reason} {orb_id} -> {dst}")
            return True
        return False

    def cmd_gc(self) -> int:
        epoch = int(self.host.now())
        self.ensure_host()

        # Phase 1: identify orphan transient orb-<id> units under lock,
        # then unlock to stop them (their ExecStopPost acquires the lock).
        orphans: list[str] = []
        with self.host.lock(self.cfg.lock_path):
            self.reconcile_locked()
            listing = self.host.run_cmd(
                [
                    "systemctl",
                    "list-units",
                    "--plain",
                    "--no-legend",
                    "--type=service",
                    "orb-*",
                ]
            )
            for line in listing.stdout.splitlines():
                parts = line.split()
                if not parts:
                    continue
                unit = parts[0]
                if not unit.startswith("orb-"):
                    continue
                orb_id = unit.removeprefix("orb-").removesuffix(".service")
                if self._exists(orb_id):
                    continue
                trans = self.host.run_cmd(
                    ["systemctl", "show", "-P", "Transient", unit]
                )
                if trans.stdout.strip() == "yes" and self._unit_alive(orb_id):
                    orphans.append(orb_id)

        unit_left = False
        for orb_id in orphans:
            print(f"orb gc: stopping orphan unit orb-{orb_id}")
            self.host.run_cmd(["systemctl", "stop", f"orb-{orb_id}"])
            if self._unit_alive(orb_id):
                unit_left = True

        # Phase 2: under lock, expire idle orbs, purge old trash, clean free slots.
        with self.host.lock(self.cfg.lock_path):
            self.reconcile_locked()
            expire_cutoff = epoch - EXPIRE_DAYS * 86400
            for entry in self._all_states():
                orb_id = str(entry.get("id") or "")
                paused_at = entry.get("paused_at")
                if (
                    entry.get("state") == "paused"
                    and entry.get("mode") == "interactive"
                    and isinstance(paused_at, str)
                    and paused_at
                    and _parse_iso_epoch(paused_at) < expire_cutoff
                ):
                    dataset = f"{self.cfg.zfs_parent}/{orb_id}"
                    if self._ds_exists(dataset) and not self._to_trash(
                        orb_id,
                        epoch,
                        f"expired (paused since {paused_at})",
                    ):
                        continue
                    self._state_file(orb_id).unlink(missing_ok=True)
                    shutil.rmtree(self.cfg.results_dir / orb_id, ignore_errors=True)

            trash_cutoff = epoch - TRASH_DAYS * 86400
            for trashed in self._ds_children(self.cfg.trash_parent):
                if "-" not in trashed:
                    continue
                trashed_at = trashed.rsplit("-", 1)[1]
                if trashed_at.isdigit() and int(trashed_at) < trash_cutoff:
                    target = f"{self.cfg.trash_parent}/{trashed}"
                    if self.host.run_cmd(["zfs", "destroy", "-r", target]).returncode == 0:
                        print(f"orb gc: purged {target}")

            # Safety gate: an orphan VM that refused to stop may still use any free slot.
            if unit_left:
                raise OrbError(
                    "gc: an orphan unit is still running; slots and datasets not reaped"
                )

            used = self._used_slots_locked()
            for slot in range(1, self.cfg.max_slot() + 1):
                if slot in used:
                    continue
                ws = Path(self.cfg.slot_get(slot, "workspaceDir"))
                if self._is_mountpoint(ws):
                    self._unmount(ws)
                _clear_dir(Path(self.cfg.slot_get(slot, "jobDir")))
                _clear_dir(Path(self.cfg.slot_get(slot, "stateDir")))

            for orb_id in self._ds_children(self.cfg.zfs_parent):
                if not self._exists(orb_id):
                    self._to_trash(orb_id, epoch, "orphan dataset")
        return 0

    def cmd_finalize(self, args: list[str]) -> int:
        if not args:
            raise OrbUsageError("usage: orb _finalize ID")
        with self.host.lock(self.cfg.lock_path):
            self.finalize_locked(args[0])
        return 0

    def cmd_boot(self) -> int:
        self.ensure_host()
        self.reconcile()
        return 0


def main(
    argv: list[str] | None = None,
    *,
    config: OrbConfig | None = None,
    host: OrbHostAdapter | None = None,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else ""
    rest = args[1:] if args else []

    if cmd in ("-h", "--help", "help"):
        print(USAGE)
        return 0

    adapter = host or RealOrbHostAdapter()
    if adapter.euid() != 0:
        print("orb: run as root (sudo)", file=sys.stderr)
        return 77

    if not cmd:
        print(USAGE, file=sys.stderr)
        return 64

    try:
        cfg = config or OrbConfig.from_env()
        mgr = OrbManager(cfg, adapter)
        if cmd == "spawn":
            return mgr.cmd_spawn(rest)
        if cmd == "pause":
            return mgr.cmd_pause(rest)
        if cmd == "delete":
            return mgr.cmd_delete(rest)
        if cmd in ("list", "ls"):
            return mgr.cmd_list(rest)
        if cmd == "attach":
            return mgr.cmd_attach(rest)
        if cmd == "logs":
            return mgr.cmd_logs(rest)
        if cmd == "wait":
            return mgr.cmd_wait(rest)
        if cmd == "refresh-tokens":
            return mgr.cmd_refresh_tokens()
        if cmd == "gc":
            return mgr.cmd_gc()
        if cmd == "_ssh":
            return mgr.cmd_ssh(rest)
        if cmd == "_finalize":
            return mgr.cmd_finalize(rest)
        if cmd == "_boot":
            return mgr.cmd_boot()
        print(USAGE, file=sys.stderr)
        return 64
    except OrbUsageError as exc:
        msg = str(exc) or USAGE
        print(msg, file=sys.stderr)
        return 64
    except OrbNoFreeSlotError as exc:
        print(f"orb: {exc}", file=sys.stderr)
        return 75
    except OrbError as exc:
        print(f"orb: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
