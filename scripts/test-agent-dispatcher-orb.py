#!/usr/bin/env python3
"""Unit tests for modules/services/agent-dispatcher/orb.py.

Runs strictly with Python stdlib via `FakeOrbHostAdapter`.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from typing import Any, NoReturn

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORB_PATH = os.path.join(
    REPO_ROOT, "modules", "services", "agent-dispatcher", "orb.py"
)


def _load_orb():
    spec = importlib.util.spec_from_file_location("orb_mod", ORB_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["orb_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


orb_mod = _load_orb()


class ExecCalled(BaseException):
    """Raised by FakeOrbHostAdapter.exec_cmd to capture execvp without exiting."""

    def __init__(self, argv: list[str]) -> None:
        super().__init__(f"exec {argv}")
        self.argv = argv


class FakeOrbHostAdapter:
    """In-memory host seam capturing commands, locks, chowns, and exec calls."""

    def __init__(
        self,
        *,
        euid: int = 0,
        now: float = 1_760_000_000.0,
        proxy_gid: int = 990,
    ) -> None:
        self._euid = euid
        self._now = now
        self._proxy_gid = proxy_gid
        self.commands: list[list[str]] = []
        self.chowns: list[tuple[Path, int, int]] = []
        self.lock_depth = 0
        self.lock_depth_during_cmd: list[tuple[list[str], int]] = []
        self.datasets: set[str] = {"rpool/orbs", "rpool/orbs-trash"}
        self.mounted: set[str] = set()
        self.active_units: set[str] = set()
        self.transient_units: set[str] = set()
        self.nft_table_present = True
        self.tokens_by_repo: dict[str, str] = {"acme/demo": "ghs_real_token_1"}
        self.fail_cmd_match: Any = None
        self.stop_leaves_alive: set[str] = set()
        self.wait_polls_before_exit = 0
        self._hex_counter = 0

    def euid(self) -> int:
        return self._euid

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += seconds
        if self.wait_polls_before_exit > 0:
            self.wait_polls_before_exit -= 1
            if self.wait_polls_before_exit == 0:
                self.active_units.clear()

    @contextlib.contextmanager
    def lock(self, path: Path):
        self.lock_depth += 1
        try:
            yield
        finally:
            self.lock_depth -= 1

    def chown(self, path: Path, uid: int, gid: int) -> None:
        self.chowns.append((path, uid, gid))

    def lookup_group_gid(self, name: str) -> int:
        return self._proxy_gid

    def random_hex(self, nbytes: int) -> str:
        self._hex_counter += 1
        return f"{self._hex_counter:0{nbytes * 2}x}"[-nbytes * 2 :]

    def exec_cmd(self, argv: list[str]) -> NoReturn:
        raise ExecCalled(argv)

    def run_cmd(
        self,
        argv: list[str],
        *,
        input_text: str | None = None,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(argv))
        self.lock_depth_during_cmd.append((list(argv), self.lock_depth))

        if self.fail_cmd_match is not None and self.fail_cmd_match(argv):
            return subprocess.CompletedProcess(argv, 1, "", "simulated failure")

        cmd = argv[0]
        if cmd == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV", encoding="utf-8")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAA orb-host\n", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        if cmd == "zfs":
            sub = argv[1]
            if sub == "list":
                if "-d" in argv:
                    parent = argv[-1]
                    prefix = f"{parent}/"
                    children = sorted(
                        ds for ds in self.datasets if ds.startswith(prefix) and "/" not in ds[len(prefix) :]
                    )
                    return subprocess.CompletedProcess(argv, 0, "\n".join(children) + ("\n" if children else ""), "")
                ds = argv[-1]
                return subprocess.CompletedProcess(argv, 0 if ds in self.datasets else 1, ds if ds in self.datasets else "", "")
            if sub == "create":
                self.datasets.add(argv[-1])
                return subprocess.CompletedProcess(argv, 0, "", "")
            if sub == "destroy":
                ds = argv[-1]
                self.datasets = {d for d in self.datasets if d != ds and not d.startswith(f"{ds}/")}
                return subprocess.CompletedProcess(argv, 0, "", "")
            if sub == "rename":
                src, dst = argv[2], argv[3]
                if src not in self.datasets:
                    return subprocess.CompletedProcess(argv, 1, "", "missing")
                self.datasets.remove(src)
                self.datasets.add(dst)
                return subprocess.CompletedProcess(argv, 0, "", "")

        if cmd == "mountpoint":
            path = argv[-1]
            return subprocess.CompletedProcess(argv, 0 if path in self.mounted else 1, "", "")

        if cmd == "mount":
            self.mounted.add(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "", "")

        if cmd == "umount":
            self.mounted.discard(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "", "")

        if cmd == "nft":
            if argv[1:4] == ["list", "table", "inet"]:
                return subprocess.CompletedProcess(argv, 0 if self.nft_table_present else 1, "", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        if cmd == "ip":
            return subprocess.CompletedProcess(argv, 0, "", "")

        if cmd == "mint-github-app-token":
            repo = argv[1]
            tok = self.tokens_by_repo.get(repo)
            if tok is None:
                return subprocess.CompletedProcess(argv, 1, "", "denied")
            return subprocess.CompletedProcess(argv, 0, tok + "\n", "")

        if cmd == "systemd-run":
            unit = next(a.split("=", 1)[1] for a in argv if a.startswith("--unit="))
            self.active_units.add(unit)
            self.transient_units.add(unit)
            return subprocess.CompletedProcess(argv, 0, "", "")

        if cmd == "systemctl":
            sub = argv[1]
            if sub == "is-active":
                unit = argv[2]
                state = "active" if unit in self.active_units else "inactive"
                return subprocess.CompletedProcess(argv, 0 if state == "active" else 3, state + "\n", "")
            if sub == "stop":
                unit = argv[2]
                if unit not in self.stop_leaves_alive:
                    self.active_units.discard(unit)
                return subprocess.CompletedProcess(argv, 0, "", "")
            if sub == "list-units":
                lines = [f"{u}.service loaded active running orb" for u in sorted(self.active_units)]
                return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + ("\n" if lines else ""), "")
            if sub == "show":
                unit = argv[-1].removesuffix(".service")
                return subprocess.CompletedProcess(
                    argv, 0, "yes\n" if unit in self.transient_units else "no\n", ""
                )
            if sub == "reset-failed":
                return subprocess.CompletedProcess(argv, 0, "", "")

        return subprocess.CompletedProcess(argv, 0, "", "")


def _make_config(tmp: Path, *, max_slots: int = 2, secretless: bool = True) -> orb_mod.OrbConfig:
    slots: dict[str, dict[str, Any]] = {}
    for n in range(1, max_slots + 1):
        slot_dir = tmp / "run-orbs" / f"slot{n}"
        slots[str(n)] = {
            "launcher": f"/nix/store/fake/orb-slot{n}-vm",
            "slotDir": str(slot_dir),
            "jobDir": str(slot_dir / "job"),
            "workspaceDir": str(slot_dir / "workspace"),
            "stateDir": str(slot_dir / "state"),
            "vsockSocket": str(slot_dir / "vsock.sock"),
            "ip": f"10.240.0.{10 + n}",
            "tapId": f"tap-orb{n}",
        }
    llm_key = tmp / "llm.key"
    llm_key.write_text("sk-ant-real-key\n", encoding="utf-8")
    return orb_mod.OrbConfig(
        slots=slots,
        orb_run_dir=tmp / "run-orbs",
        orb_state_root=tmp / "persist-orbs",
        agent_run_dir=tmp / "run-agent",
        proxy_user="agent-proxy",
        monitoring_enabled=True,
        proxy_enabled=secretless,
        secretless_guest=secretless,
        proxy_ca_cert_file="",
        zfs_parent="rpool/orbs",
        zfs_quota="20G",
        vm_user="agent-vm",
        vm_uid=980,
        vm_gid=980,
        memory_max="4608M",
        cpu_quota="400%",
        timeout_seconds=1800,
        github_app=True,
        agy_repos=["acme/*"],
        llm_api_key_file=str(llm_key),
        llm_api_key_env="ANTHROPIC_API_KEY",
        ssh_proxy="/nix/store/fake/systemd-ssh-proxy",
        self_bin="/nix/store/fake/bin/orb",
    )


class OrbLifecycleTests(unittest.TestCase):
    def test_root_guard_and_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            host = FakeOrbHostAdapter(euid=1000)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orb_mod.main(["--help"], config=cfg, host=host), 0)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(orb_mod.main(["list"], config=cfg, host=host), 77)
            self.assertIn("run as root", err.getvalue())

    def test_spawn_batch_writes_canaries_metadata_and_execstoppost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, max_slots=1, secretless=True)
            host = FakeOrbHostAdapter()
            spec_file = root / "spec.md"
            spec_file.write_text("# Issue\nDo thing.\n", encoding="utf-8")

            chmod_calls: list[tuple[str, int]] = []
            orig_chmod = os.chmod

            def _record_chmod(path: Any, mode: int) -> None:
                chmod_calls.append((str(path), mode))
                orig_chmod(path, mode)

            buf = io.StringIO()
            os.chmod = _record_chmod  # type: ignore[assignment]
            try:
                with contextlib.redirect_stdout(buf):
                    rc = orb_mod.main(
                        ["spawn", "acme/demo", "--spec", str(spec_file), "--issue", "42", "--title", "Do thing"],
                        config=cfg,
                        host=host,
                    )
            finally:
                os.chmod = orig_chmod  # type: ignore[assignment]
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "demo-i42")

            job = Path(cfg.slot_get(1, "jobDir"))
            gh_tok = (job / "github_token").read_text(encoding="utf-8")
            llm_tok = (job / "llm_api_key").read_text(encoding="utf-8")
            self.assertTrue(gh_tok.startswith("ghs_orb_canary_"))
            self.assertTrue(llm_tok.startswith("sk-orb-canary_"))
            # Verify requested atomic-write modes (0o400 guest secrets, 0o640 host security JSONs).
            job_tmp_modes = [
                mode for p, mode in chmod_calls if p.startswith(f"{job}/.tmp.")
            ]
            self.assertEqual(job_tmp_modes, [0o400] * 5)
            sec_modes = [
                mode for p, mode in chmod_calls if "proxy-secrets/.tmp." in p or "slots/.tmp." in p
            ]
            self.assertEqual(sec_modes, [0o640, 0o640])
            # Verify chown calls applied before rename for guest secrets and proxy metadata.
            self.assertTrue(any(uid == 980 and gid == 980 for _, uid, gid in host.chowns))
            self.assertTrue(any(uid == 0 and gid == 990 for _, uid, gid in host.chowns))

            slot_meta = json.loads((cfg.slots_run_dir / "slot1.json").read_text(encoding="utf-8"))
            sec_meta = json.loads((cfg.proxy_secrets_dir / "slot1.json").read_text(encoding="utf-8"))
            self.assertEqual(slot_meta["run_id"], sec_meta["run_id"])
            self.assertEqual(sec_meta["github_placeholder"], gh_tok)
            self.assertEqual(sec_meta["github_token"], "ghs_real_token_1")
            self.assertEqual(sec_meta["llm_placeholder"], llm_tok)
            self.assertEqual(sec_meta["llm_api_key"], "sk-ant-real-key")
            self.assertEqual(stat.S_IMODE((cfg.slots_run_dir / "slot1.json").stat().st_mode), 0o640)
            self.assertEqual(stat.S_IMODE(cfg.slots_run_dir.stat().st_mode), 0o750)

            sd_run = next(c for c in host.commands if c[0] == "systemd-run")
            self.assertIn("ExecStopPost=+/nix/store/fake/bin/orb _finalize demo-i42", sd_run)
            self.assertIn("RuntimeMaxSec=1800", sd_run)

            # Second spawn hits slot exhaustion (exit 75).
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc2 = orb_mod.main(["spawn", "acme/demo", "--name", "second"], config=cfg, host=host)
            self.assertEqual(rc2, 75)
            self.assertIn("no free slot (max 1 running)", err.getvalue())

    def test_spawn_abort_fails_closed_without_nft_table_and_cleans_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, max_slots=1)
            host = FakeOrbHostAdapter()
            host.nft_table_present = False
            spec_file = root / "spec.md"
            spec_file.write_text("# Issue\n", encoding="utf-8")

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = orb_mod.main(
                    ["spawn", "acme/demo", "--spec", str(spec_file), "--issue", "9", "--title", "T"],
                    config=cfg,
                    host=host,
                )
            self.assertEqual(rc, 1)
            self.assertIn("agent-isolation missing", err.getvalue())
            self.assertFalse((cfg.state_dir / "demo-i9.json").exists())
            self.assertNotIn("rpool/orbs/demo-i9", host.datasets)
            self.assertFalse((cfg.slots_run_dir / "slot1.json").exists())

    def test_pause_delete_unlock_during_stop_and_list_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, max_slots=2)
            host = FakeOrbHostAdapter()

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orb_mod.main(["spawn", "acme/demo"], config=cfg, host=host), 0)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(orb_mod.main(["list"], config=cfg, host=host), 0)
            self.assertIn("ID", out.getvalue())
            self.assertIn("demo", out.getvalue())

            host.lock_depth_during_cmd.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orb_mod.main(["pause", "demo"], config=cfg, host=host), 0)
            self.assertEqual(
                json.loads((cfg.state_dir / "demo.json").read_text(encoding="utf-8"))["state"],
                "paused",
            )

            # Resume and delete; verify systemctl stop ran unlocked.
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orb_mod.main(["spawn", "demo"], config=cfg, host=host), 0)
            host.lock_depth_during_cmd.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orb_mod.main(["delete", "demo"], config=cfg, host=host), 0)
            stop_depths = [
                depth for argv, depth in host.lock_depth_during_cmd if argv[:2] == ["systemctl", "stop"]
            ]
            self.assertEqual(stop_depths, [0])
            self.assertFalse((cfg.state_dir / "demo.json").exists())
            self.assertNotIn("rpool/orbs/demo", host.datasets)

    def test_refresh_tokens_preserves_run_id_and_canary_and_unlocks_for_mint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, max_slots=1, secretless=True)
            host = FakeOrbHostAdapter()

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orb_mod.main(["spawn", "acme/demo"], config=cfg, host=host), 0)

            before = json.loads((cfg.proxy_secrets_dir / "slot1.json").read_text(encoding="utf-8"))
            host.tokens_by_repo["acme/demo"] = "ghs_refreshed_token_2"
            host.lock_depth_during_cmd.clear()

            self.assertEqual(orb_mod.main(["refresh-tokens"], config=cfg, host=host), 0)
            mint_depths = [
                depth for argv, depth in host.lock_depth_during_cmd if argv[0] == "mint-github-app-token"
            ]
            self.assertEqual(mint_depths, [0])

            after = json.loads((cfg.proxy_secrets_dir / "slot1.json").read_text(encoding="utf-8"))
            self.assertEqual(after["run_id"], before["run_id"])
            self.assertEqual(after["github_placeholder"], before["github_placeholder"])
            self.assertEqual(after["github_token"], "ghs_refreshed_token_2")

    def test_wait_and_finalize_collect_results_and_kill_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, max_slots=1)
            host = FakeOrbHostAdapter()
            spec_file = root / "spec.md"
            spec_file.write_text("# Job\n", encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    orb_mod.main(
                        ["spawn", "acme/demo", "--spec", str(spec_file), "--issue", "3", "--title", "T"],
                        config=cfg,
                        host=host,
                    ),
                    0,
                )

            job = Path(cfg.slot_get(1, "jobDir"))
            (job / "status").write_text("0\n", encoding="utf-8")
            (job / "pr_url").write_text("https://github.com/acme/demo/pull/7\n", encoding="utf-8")
            cfg.kill_reasons_dir.mkdir(parents=True, exist_ok=True)
            (cfg.kill_reasons_dir / "demo-i3.json").write_text(
                json.dumps({"rule": "dns_tunnel_high_entropy", "source": "watcher"}),
                encoding="utf-8",
            )

            host.wait_polls_before_exit = 1
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(orb_mod.main(["wait", "demo-i3"], config=cfg, host=host), 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "0")
            self.assertEqual(payload["pr_url"], "https://github.com/acme/demo/pull/7")
            self.assertEqual(payload["kill_reason"]["rule"], "dns_tunnel_high_entropy")
            self.assertFalse((cfg.kill_reasons_dir / "demo-i3.json").exists())

    def test_gc_expires_14d_purges_7d_and_enforces_orphan_safety_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 1_760_000_000.0
            cfg = _make_config(root, max_slots=1)
            host = FakeOrbHostAdapter(now=now)
            mgr = orb_mod.OrbManager(cfg, host)
            mgr.ensure_host()

            # Expired interactive orb (15 days paused)
            expired_ts = "2025-09-24T00:00:00Z"
            mgr._write_state(
                "old-orb",
                {
                    "id": "old-orb",
                    "repo": "acme/demo",
                    "branch": None,
                    "slot": None,
                    "state": "paused",
                    "created": "2025-09-01T00:00:00Z",
                    "paused_at": expired_ts,
                    "mode": "interactive",
                },
            )
            host.datasets.add("rpool/orbs/old-orb")

            # Old trash (8 days) + fresh trash (2 days)
            old_trash = f"rpool/orbs-trash/gone-{int(now) - 8 * 86400}"
            new_trash = f"rpool/orbs-trash/keep-{int(now) - 2 * 86400}"
            host.datasets.add(old_trash)
            host.datasets.add(new_trash)

            # Orphan dataset (no state entry)
            host.datasets.add("rpool/orbs/stray")

            # Orphan running transient unit
            host.active_units.add("orb-ghost")
            host.transient_units.add("orb-ghost")

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orb_mod.main(["gc"], config=cfg, host=host), 0)

            stop_depths = [
                depth for argv, depth in host.lock_depth_during_cmd if argv == ["systemctl", "stop", "orb-ghost"]
            ]
            self.assertEqual(stop_depths, [0])
            self.assertFalse((cfg.state_dir / "old-orb.json").exists())
            self.assertIn(f"rpool/orbs-trash/old-orb-{int(now)}", host.datasets)
            self.assertIn(f"rpool/orbs-trash/stray-{int(now)}", host.datasets)
            self.assertNotIn(old_trash, host.datasets)
            self.assertIn(new_trash, host.datasets)

            # Safety gate: unkillable orphan aborts before slot/orphan dataset reap.
            host.active_units.add("orb-stuck")
            host.transient_units.add("orb-stuck")
            host.stop_leaves_alive.add("orb-stuck")
            host.datasets.add("rpool/orbs/protected")
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = orb_mod.main(["gc"], config=cfg, host=host)
            self.assertEqual(rc, 1)
            self.assertIn("still running; slots and datasets not reaped", err.getvalue())
            self.assertIn("rpool/orbs/protected", host.datasets)

    def test_logs_resolve_and_flag_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, max_slots=2)
            cfg.state_dir.mkdir(parents=True)
            cfg.slots_run_dir.mkdir(parents=True)
            (cfg.state_dir / "deal-scout-i47.json").write_text(
                json.dumps(
                    {
                        "id": "deal-scout-i47",
                        "repo": "gasthuberj-arch/deal_scout",
                        "state": "running",
                        "slot": 1,
                        "mode": "batch",
                    }
                ),
                encoding="utf-8",
            )
            (cfg.state_dir / ".tmp.ignored.json").write_text("bad", encoding="utf-8")
            (cfg.slots_run_dir / "slot1.json").write_text(
                json.dumps({"repo": "gasthuberj-arch/deal_scout", "issue": 47}),
                encoding="utf-8",
            )

            # Public resolve_log_units API returns list[str] and skips dotfiles.
            units = orb_mod.resolve_log_units(
                cfg.state_dir, ["1"], slots_run_dir=cfg.slots_run_dir
            )
            self.assertEqual(
                units,
                [
                    "orb-deal-scout-i47.service",
                    "agent-dispatch-gasthuberj-arch-deal-scout-i47.service",
                ],
            )
            self.assertEqual(
                orb_mod.resolve_log_units(
                    cfg.state_dir, ["1"], slots_run_dir=cfg.slots_run_dir, vm_only=True
                ),
                ["orb-deal-scout-i47.service"],
            )

            host = FakeOrbHostAdapter()
            host.active_units.add("orb-deal-scout-i47")
            with self.assertRaises(ExecCalled) as ctx:
                orb_mod.main(
                    ["logs", "1", "--no-follow", "-n", "50", "--since", "1h ago"],
                    config=cfg,
                    host=host,
                )
            self.assertEqual(
                ctx.exception.argv,
                [
                    "journalctl",
                    "-u",
                    "orb-deal-scout-i47.service",
                    "-u",
                    "agent-dispatch-gasthuberj-arch-deal-scout-i47.service",
                    "-n",
                    "50",
                    "--since",
                    "1h ago",
                ],
            )

    def test_boot_reconciles_stale_running_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, max_slots=1)
            host = FakeOrbHostAdapter()
            mgr = orb_mod.OrbManager(cfg, host)
            mgr.ensure_host()
            mgr._write_state(
                "stale",
                {
                    "id": "stale",
                    "repo": "acme/demo",
                    "branch": None,
                    "slot": 1,
                    "state": "running",
                    "created": "2025-10-01T00:00:00Z",
                    "paused_at": None,
                    "mode": "interactive",
                },
            )
            self.assertEqual(orb_mod.main(["_boot"], config=cfg, host=host), 0)
            after = json.loads((cfg.state_dir / "stale.json").read_text(encoding="utf-8"))
            self.assertEqual(after["state"], "paused")
            self.assertIsNone(after["slot"])
            self.assertIsNotNone(after["paused_at"])


if __name__ == "__main__":
    unittest.main()
