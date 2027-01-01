#!/usr/bin/env python3
"""Host-side batch issue dispatcher for homelab agent orbs.

Unifies the previous bash/Python split (`agent-dispatch-poll.sh`,
`agent-dispatch-once.sh`, `dispatch_helpers.py`) into one stdlib-only module
with two CLI modes (`poll` and `once`), configured via `DISPATCH_CONFIG`.

Side effects live behind thin `GitHubAdapter`, `OrbAdapter`, and
`SystemdAdapter` seams so both orchestration loops and pure helpers are
unit-testable without GitHub, systemd, or microVMs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any, Protocol
from urllib.parse import quote

INLINE_BLOCKER_RE = re.compile(
    r"^\s*(?:\*\*|__)?Blocked\s+by(?:\*\*|__)?\s*:\s*(.*)$",
    re.IGNORECASE,
)
BLOCKER_HEADING_RE = re.compile(
    r"^\s*#{1,6}\s+Blocked\s+by\s*$",
    re.IGNORECASE,
)
ANY_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
HR_RE = re.compile(r"^\s*---+\s*$")
HASH_ISSUE_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d+)")
URL_ISSUE_RE = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/issues/(\d+)")

STALE_OUTCOME_LABELS = (
    "agent-needs-clarification",
    "agent-failed",
    "agent-killed-policy",
)
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CLARIFICATION_COMMENT_PREFIX = "Agent marked this issue as needing clarification:"
ACTIVE_UNIT_STATES = frozenset(
    {"active", "activating", "deactivating", "reloading", "refreshing"}
)

ONCE_USAGE = "usage: agent-dispatch-once --repo OWNER/REPO --issue N [--dry-run]"


# --- Pure helpers (public module interface) ---------------------------------


def _is_trusted_comment(comment: dict[str, Any], comment_body: str) -> bool:
    """Allow owner/member/collaborator comments and bot clarification comments."""
    if comment.get("author_association") in TRUSTED_AUTHOR_ASSOCIATIONS:
        return True
    user = comment.get("user")
    return (
        isinstance(user, dict)
        and user.get("type") == "Bot"
        and comment_body.startswith(CLARIFICATION_COMMENT_PREFIX)
    )


def render_spec(issue: dict[str, Any], comments: list[dict[str, Any]]) -> str:
    """Render issue title, body, and trusted non-empty comments into spec.md."""
    title = str(issue.get("title") or "").strip()
    body = str(issue.get("body") or "").rstrip()

    parts = [f"# {title}"]
    if body:
        parts.append(body)

    rendered_comments: list[str] = []
    for comment in comments:
        comment_body = str(comment.get("body") or "").strip()
        if not comment_body or not _is_trusted_comment(comment, comment_body):
            continue
        user = comment.get("user")
        author = (
            str(user.get("login") or "unknown")
            if isinstance(user, dict)
            else "unknown"
        )
        created_at = str(comment.get("created_at") or "").strip()
        header = f"### @{author} ({created_at})" if created_at else f"### @{author}"
        rendered_comments.append(f"{header}\n\n{comment_body}")

    text = "\n\n".join(parts)
    if rendered_comments:
        comments_block = "\n\n".join(rendered_comments)
        text = f"{text}\n\n---\n\n## Issue Comments\n\n{comments_block}"
    return f"{text}\n"


def _extract_issue_numbers(fragment: str) -> set[int]:
    numbers: set[int] = set()
    for match in HASH_ISSUE_RE.finditer(fragment):
        numbers.add(int(match.group(1)))
    for match in URL_ISSUE_RE.finditer(fragment):
        numbers.add(int(match.group(1)))
    return numbers


def parse_body_blockers(body: str, self_issue: int | None = None) -> list[int]:
    """Extract deduplicated, sorted blocker issue numbers from Markdown body."""
    if not body:
        return []

    blockers: set[int] = set()
    in_blocker_section = False

    for line in body.splitlines():
        if BLOCKER_HEADING_RE.match(line):
            in_blocker_section = True
            continue
        if in_blocker_section:
            if ANY_HEADING_RE.match(line) or HR_RE.match(line):
                in_blocker_section = False
            else:
                blockers.update(_extract_issue_numbers(line))
                continue

        inline_match = INLINE_BLOCKER_RE.match(line)
        if inline_match:
            blockers.update(_extract_issue_numbers(inline_match.group(1)))

    if self_issue is not None:
        blockers.discard(self_issue)
    return sorted(blockers)


def extract_native_blocked_by(issue: dict[str, Any]) -> int | None:
    """Return open native blocker count from issue_dependencies_summary, if present."""
    summary = issue.get("issue_dependencies_summary")
    if not isinstance(summary, dict):
        return None
    count = summary.get("blocked_by")
    if isinstance(count, bool) or not isinstance(count, int):
        return None
    return count


def compute_free_slots(
    max_slots: int,
    orbs: list[dict[str, Any]],
    active_dispatch_units: list[str],
) -> int:
    """Compute available orb slots without double-counting active batch dispatches."""
    running_orbs = sum(1 for orb in orbs if orb.get("state") == "running")
    running_interactive = sum(
        1
        for orb in orbs
        if orb.get("state") == "running" and orb.get("mode") != "batch"
    )
    active_dispatches = len({u.strip() for u in active_dispatch_units if u.strip()})
    used = max(running_orbs, running_interactive + active_dispatches)
    return max(0, max_slots - used)


def dispatch_unit_name(repo: str, issue: int) -> str:
    """Build a deterministic systemd transient unit name for a repo+issue dispatch."""
    normalized = repo.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    if len(slug) > 40:
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
        slug = f"{slug[:31].rstrip('-')}-{digest}"
    return f"agent-dispatch-{slug}-i{issue}"


def stale_labels_to_remove(issue: dict[str, Any], trigger_label: str) -> list[str]:
    """Return trigger and stale outcome labels currently attached to the issue."""
    targets = {trigger_label, *STALE_OUTCOME_LABELS}
    result: list[str] = []
    seen: set[str] = set()
    for label in issue.get("labels") or []:
        if not isinstance(label, dict):
            continue
        name = label.get("name")
        if isinstance(name, str) and name in targets and name not in seen:
            seen.add(name)
            result.append(name)
    return result


def urlencode(value: str) -> str:
    """Percent-encode a query parameter value."""
    return quote(value, safe="")


# --- Configuration & adapter seams -----------------------------------------


@dataclass(frozen=True)
class DispatchConfig:
    """Typed configuration loaded from `DISPATCH_CONFIG`."""

    repositories: list[str]
    trigger_label: str
    run_dir: str
    max_slots: int
    dispatch_once_bin: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DispatchConfig:
        repos_raw = data.get("repositories") or []
        if isinstance(repos_raw, str):
            repos = repos_raw.split()
        else:
            repos = [str(r) for r in repos_raw if str(r).strip()]
        return cls(
            repositories=repos,
            trigger_label=str(data.get("trigger_label") or "ready-for-agent"),
            run_dir=str(data.get("run_dir") or "/run/agent-dispatcher"),
            max_slots=int(data.get("max_slots") or 0),
            dispatch_once_bin=str(data.get("dispatch_once_bin") or ""),
        )

    @classmethod
    def from_env(cls) -> DispatchConfig:
        cfg_path = os.environ.get("DISPATCH_CONFIG")
        if not cfg_path:
            raise RuntimeError("DISPATCH_CONFIG environment variable is not set")
        data = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError("DISPATCH_CONFIG must contain a JSON object")
        return cls.from_dict(data)


class GitHubAdapter(Protocol):
    """Seam for GitHub App token minting and `gh` API/issue mutations."""

    def mint_token(self, repo: str) -> str: ...
    def get_issue(self, repo: str, issue: int, token: str) -> dict[str, Any]: ...
    def list_comments(
        self, repo: str, issue: int, token: str
    ) -> list[dict[str, Any]]: ...
    def list_open_issues(
        self, repo: str, label: str, token: str
    ) -> list[dict[str, Any]]: ...
    def list_native_blockers(
        self, repo: str, issue: int, token: str
    ) -> list[dict[str, Any]]: ...
    def get_issue_state(self, repo: str, issue: int, token: str) -> str: ...
    def ensure_label(self, repo: str, label: str, token: str) -> None: ...
    def edit_issue_labels(
        self,
        repo: str,
        issue: int,
        *,
        add: list[str],
        remove: list[str],
        token: str,
    ) -> None: ...
    def comment_issue(self, repo: str, issue: int, body: str, token: str) -> None: ...


class OrbAdapter(Protocol):
    """Seam for invoking the `orb` CLI."""

    def spawn_batch(
        self,
        repo: str,
        *,
        spec_path: Path,
        issue: int,
        title: str,
        dry_run: bool,
    ) -> tuple[int, str]: ...
    def wait(self, orb_id: str) -> dict[str, Any]: ...
    def delete(self, orb_id: str) -> None: ...
    def list_orbs(self) -> list[dict[str, Any]]: ...


class SystemdAdapter(Protocol):
    """Seam for inspecting and launching transient dispatch units."""

    def is_unit_active(self, unit: str) -> bool: ...
    def list_active_dispatch_units(self) -> list[str]: ...
    def reset_failed(self, unit: str) -> None: ...
    def run_transient(self, unit: str, argv: list[str]) -> None: ...


def _parse_json_stream_list(text: str) -> list[dict[str, Any]]:
    """Decode one or more concatenated JSON arrays from `gh api --paginate`."""
    decoder = json.JSONDecoder()
    items: list[dict[str, Any]] = []
    idx = 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, end = decoder.raw_decode(text, idx)
        idx = end
        if isinstance(obj, list):
            items.extend(obj)
        elif obj is not None:
            items.append(obj)
    return items


class RealGitHubAdapter:
    """Production GitHub adapter calling `mint-github-app-token` and `gh`."""

    def _gh_env(self, token: str) -> dict[str, str]:
        env = dict(os.environ)
        env["GH_TOKEN"] = token
        return env

    def _run_gh(self, args: list[str], token: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["gh", *args],
            env=self._gh_env(token),
            text=True,
            capture_output=True,
            check=True,
        )

    def mint_token(self, repo: str) -> str:
        proc = subprocess.run(
            ["mint-github-app-token", repo],
            text=True,
            capture_output=True,
            check=True,
        )
        return proc.stdout.strip()

    def get_issue(self, repo: str, issue: int, token: str) -> dict[str, Any]:
        proc = self._run_gh(["api", f"repos/{repo}/issues/{issue}"], token)
        return json.loads(proc.stdout)

    def list_comments(
        self, repo: str, issue: int, token: str
    ) -> list[dict[str, Any]]:
        proc = self._run_gh(
            ["api", "--paginate", f"repos/{repo}/issues/{issue}/comments"],
            token,
        )
        return _parse_json_stream_list(proc.stdout)

    def list_open_issues(
        self, repo: str, label: str, token: str
    ) -> list[dict[str, Any]]:
        encoded = urlencode(label)
        proc = self._run_gh(
            [
                "api",
                "--paginate",
                f"repos/{repo}/issues?state=open&labels={encoded}&per_page=100",
            ],
            token,
        )
        issues = [
            item
            for item in _parse_json_stream_list(proc.stdout)
            if item.get("pull_request") is None
        ]
        issues.sort(key=lambda item: int(item.get("number", 0)))
        return issues

    def list_native_blockers(
        self, repo: str, issue: int, token: str
    ) -> list[dict[str, Any]]:
        proc = self._run_gh(
            ["api", "--paginate", f"repos/{repo}/issues/{issue}/dependencies/blocked_by"],
            token,
        )
        return _parse_json_stream_list(proc.stdout)

    def get_issue_state(self, repo: str, issue: int, token: str) -> str:
        try:
            proc = self._run_gh(
                ["api", f"repos/{repo}/issues/{issue}", "--jq", ".state"],
                token,
            )
            state = proc.stdout.strip()
            return state or "open"
        except subprocess.CalledProcessError:
            return "open"

    def ensure_label(self, repo: str, label: str, token: str) -> None:
        self._run_gh(
            ["label", "create", label, "--repo", repo, "--force", "--color", "ededed"],
            token,
        )

    def edit_issue_labels(
        self,
        repo: str,
        issue: int,
        *,
        add: list[str],
        remove: list[str],
        token: str,
    ) -> None:
        args = ["issue", "edit", str(issue), "--repo", repo]
        for label in add:
            args.extend(["--add-label", label])
        for label in remove:
            args.extend(["--remove-label", label])
        self._run_gh(args, token)

    def comment_issue(self, repo: str, issue: int, body: str, token: str) -> None:
        self._run_gh(
            ["issue", "comment", str(issue), "--repo", repo, "--body", body],
            token,
        )


class RealOrbAdapter:
    """Production adapter calling the `orb` CLI."""

    def spawn_batch(
        self,
        repo: str,
        *,
        spec_path: Path,
        issue: int,
        title: str,
        dry_run: bool,
    ) -> tuple[int, str]:
        argv = [
            "orb",
            "spawn",
            repo,
            "--spec",
            str(spec_path),
            "--issue",
            str(issue),
            "--title",
            title,
        ]
        if dry_run:
            argv.append("--dry-run")
        proc = subprocess.run(argv, text=True, capture_output=True)
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        return proc.returncode, proc.stdout.strip()

    def wait(self, orb_id: str) -> dict[str, Any]:
        proc = subprocess.run(["orb", "wait", orb_id], text=True, capture_output=True)
        if proc.returncode != 0:
            return {"status": "orb wait failed"}
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return {"status": "orb wait failed"}
        return data if isinstance(data, dict) else {"status": "orb wait failed"}

    def delete(self, orb_id: str) -> None:
        subprocess.run(["orb", "delete", orb_id], text=True, capture_output=True)

    def list_orbs(self) -> list[dict[str, Any]]:
        proc = subprocess.run(
            ["orb", "list", "--json"],
            text=True,
            capture_output=True,
            check=True,
        )
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []


class RealSystemdAdapter:
    """Production adapter calling `systemctl` and `systemd-run`."""

    def is_unit_active(self, unit: str) -> bool:
        proc = subprocess.run(
            ["systemctl", "is-active", unit],
            text=True,
            capture_output=True,
        )
        return proc.stdout.strip() in ACTIVE_UNIT_STATES

    def list_active_dispatch_units(self) -> list[str]:
        proc = subprocess.run(
            [
                "systemctl",
                "list-units",
                "--plain",
                "--no-legend",
                "--type=service",
                "--state=active,activating,deactivating,reloading",
                "agent-dispatch-*",
            ],
            text=True,
            capture_output=True,
        )
        units: list[str] = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if not parts:
                continue
            unit = parts[0]
            trans = subprocess.run(
                ["systemctl", "show", "-P", "Transient", unit],
                text=True,
                capture_output=True,
            )
            if trans.stdout.strip() == "yes":
                units.append(unit)
        return units

    def reset_failed(self, unit: str) -> None:
        subprocess.run(
            ["systemctl", "reset-failed", unit],
            text=True,
            capture_output=True,
        )

    def run_transient(self, unit: str, argv: list[str]) -> None:
        subprocess.run(
            ["systemd-run", f"--unit={unit}", "--collect", "--quiet", *argv],
            check=True,
        )


# --- Orchestration modes ----------------------------------------------------


def _parse_once_args(args: list[str]) -> tuple[str, int, bool] | int:
    repo = ""
    issue_str = ""
    dry_run = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--repo":
            if i + 1 >= len(args):
                print(ONCE_USAGE, file=sys.stderr)
                return 64
            repo = args[i + 1]
            i += 2
        elif tok == "--issue":
            if i + 1 >= len(args):
                print(ONCE_USAGE, file=sys.stderr)
                return 64
            issue_str = args[i + 1]
            i += 2
        elif tok == "--dry-run":
            dry_run = True
            i += 1
        elif tok in ("-h", "--help"):
            print(ONCE_USAGE)
            return 0
        else:
            print(ONCE_USAGE, file=sys.stderr)
            return 64
    if not repo or not issue_str or not issue_str.isdigit():
        return -1  # validated after root check to match exit 77 precedence
    return repo, int(issue_str), dry_run


def run_once(
    args: list[str],
    cfg: DispatchConfig,
    *,
    github: GitHubAdapter,
    orb: OrbAdapter,
    euid_fn: Callable[[], int] = os.geteuid,
) -> int:
    """Run one batch issue job: fetch -> spawn -> relabel -> wait -> report -> delete."""
    parsed = _parse_once_args(args)
    if isinstance(parsed, int) and parsed in (0, 64):
        return parsed

    if euid_fn() != 0:
        print("agent-dispatch-once: run as root (sudo)", file=sys.stderr)
        return 77

    if isinstance(parsed, int):
        print(ONCE_USAGE, file=sys.stderr)
        return 64

    repo, issue, dry_run = parsed

    def _relabel(old_label: str, new_label: str, token: str) -> None:
        if dry_run:
            return
        github.ensure_label(repo, new_label, token)
        github.edit_issue_labels(
            repo,
            issue,
            add=[new_label],
            remove=[old_label],
            token=token,
        )

    work_dir: Path | None = None
    orb_id = ""
    prev_handlers: dict[int, Any] = {}

    def _on_signal(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        prev_handlers[sig] = signal.getsignal(sig)
        signal.signal(sig, _on_signal)

    try:
        # 1. Credentials + issue + comments
        token = github.mint_token(repo)
        run_dir = Path(cfg.run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(run_dir, 0o755)
        work_dir = Path(tempfile.mkdtemp(prefix="dispatch.", dir=run_dir))
        os.chmod(work_dir, 0o700)

        issue_data = github.get_issue(repo, issue, token)
        comments = github.list_comments(repo, issue, token)
        title = str(issue_data.get("title") or "")
        print(
            f'agent-dispatch-once: {repo}#{issue} "{title}" '
            f"(dry_run={str(dry_run).lower()})"
        )

        # 2. Spawn batch orb
        spec_path = work_dir / "spec.md"
        spec_path.write_text(render_spec(issue_data, comments), encoding="utf-8")

        rc, spawned_id = orb.spawn_batch(
            repo,
            spec_path=spec_path,
            issue=issue,
            title=title,
            dry_run=dry_run,
        )
        if rc == 75:
            print(
                f"agent-dispatch-once: no free orb slot, leaving {repo}#{issue} "
                "for the next poll",
                file=sys.stderr,
            )
            return 75
        if rc != 0:
            print(
                f"agent-dispatch-once: orb spawn failed ({rc})",
                file=sys.stderr,
            )
            return 1

        orb_id = spawned_id

        if not dry_run:
            github.ensure_label(repo, "agent-in-progress", token)
            stale = stale_labels_to_remove(issue_data, cfg.trigger_label)
            github.edit_issue_labels(
                repo,
                issue,
                add=["agent-in-progress"],
                remove=stale,
                token=token,
            )

        # 3. Wait (failed wait still reports agent-failed)
        result = orb.wait(orb_id)

        # 4. Report outcome
        raw_status = result.get("status")
        status = (
            "none (timeout or crash)"
            if raw_status is None or raw_status == ""
            else str(raw_status)
        )
        pr_url = str(result.get("pr_url") or "")
        clarification = str(result.get("clarification") or "")
        kr_raw = result.get("kill_reason")
        kr = kr_raw if isinstance(kr_raw, dict) else {}
        kill_rule = str(kr.get("rule") or "")
        kill_source = str(kr.get("source") or "")
        kill_host = str(kr.get("host") or "")
        kill_detail = str(kr.get("detail") or "")

        print(f"agent-dispatch-once: orb {orb_id} exit status: {status}")

        if kill_rule:
            print(
                f"agent-dispatch-once: orb {orb_id} killed by policy "
                f"({kill_rule} / {kill_source}): {kill_detail}",
                file=sys.stderr,
            )
            _relabel("agent-in-progress", "agent-killed-policy", token)
            if not dry_run:
                lines = [
                    "Agent run terminated by host security policy.",
                    f"- **Rule:** `{kill_rule}`",
                    f"- **Source:** `{kill_source or 'unknown'}`",
                ]
                if kill_host:
                    lines.append(f"- **Target host:** `{kill_host}`")
                if kill_detail:
                    lines.append(f"- **Detail:** {kill_detail}")
                lines.append("")
                lines.append(
                    f"See `journalctl -u orb-{orb_id}` and host incident logs for details."
                )
                github.comment_issue(repo, issue, "\n".join(lines), token)
            return 1

        if status == "0" and (dry_run or pr_url):
            _relabel("agent-in-progress", "agent-completed", token)
            if not dry_run and pr_url:
                github.comment_issue(repo, issue, f"Agent opened {pr_url}", token)
            return 0

        if status == "10":
            _relabel("agent-in-progress", "agent-needs-clarification", token)
            if not dry_run:
                body = "Agent marked this issue as needing clarification:"
                if clarification:
                    body = f"{body}\n\n{clarification}"
                github.comment_issue(repo, issue, body, token)
            return 0

        _relabel("agent-in-progress", "agent-failed", token)
        if not dry_run:
            github.comment_issue(
                repo,
                issue,
                f"Agent run failed (status: {status}). "
                f"See `journalctl -u orb-{orb_id}` on the host.",
                token,
            )
        return 1
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        if orb_id:
            orb.delete(orb_id)


def run_poll(
    cfg: DispatchConfig,
    *,
    github: GitHubAdapter,
    orb: OrbAdapter,
    systemd: SystemdAdapter,
) -> int:
    """Poll configured repositories and dispatch unblocked issues into free slots."""
    repos = cfg.repositories
    if not repos:
        print("agent-dispatch-poll: no repositories configured")
        return 0

    orbs = orb.list_orbs()
    active_units = systemd.list_active_dispatch_units()
    free_slots = compute_free_slots(cfg.max_slots, orbs, active_units)
    initial_free_slots = free_slots
    repos_str = " ".join(repos)

    if free_slots <= 0:
        print(
            f"agent-dispatch-poll: no free orb slot (0/{cfg.max_slots}) "
            f"label={cfg.trigger_label} repos=({repos_str}); retrying next tick"
        )
        return 0

    matched = 0
    dispatched = 0

    for repo in repos:
        if free_slots <= 0:
            break
        try:
            token = github.mint_token(repo)
        except Exception:
            print(
                f"agent-dispatch-poll: cannot mint token for {repo}",
                file=sys.stderr,
            )
            continue

        try:
            issues = github.list_open_issues(repo, cfg.trigger_label, token)
        except Exception:
            print(
                f"agent-dispatch-poll: failed to list issues for {repo}",
                file=sys.stderr,
            )
            continue

        matched += len(issues)
        for issue_obj in issues:
            if free_slots <= 0:
                break
            issue = int(issue_obj["number"])
            unit = dispatch_unit_name(repo, issue)
            if systemd.is_unit_active(unit):
                continue

            native_count = extract_native_blocked_by(issue_obj)
            if native_count is None:
                try:
                    deps = github.list_native_blockers(repo, issue, token)
                    native_count = sum(
                        1 for dep in deps if dep.get("state") == "open"
                    )
                except Exception:
                    native_count = 0
            if native_count > 0:
                print(
                    f"agent-dispatch-poll: skipping {repo}#{issue} "
                    f"({native_count} open native blocker(s))"
                )
                continue

            body_blockers = parse_body_blockers(
                str(issue_obj.get("body") or ""),
                self_issue=issue,
            )
            blocked = False
            for blocker in body_blockers:
                state = github.get_issue_state(repo, blocker, token)
                if state != "closed":
                    print(
                        f"agent-dispatch-poll: skipping {repo}#{issue} "
                        f"(blocked by #{blocker}, state={state})"
                    )
                    blocked = True
                    break
            if blocked:
                continue

            systemd.reset_failed(unit)
            systemd.run_transient(
                unit,
                [cfg.dispatch_once_bin, "--repo", repo, "--issue", str(issue)],
            )
            print(f"agent-dispatch-poll: dispatched {repo}#{issue} as {unit}")
            dispatched += 1
            free_slots -= 1

    print(
        f"agent-dispatch-poll: polled {len(repos)} repo(s) ({repos_str}) "
        f"label={cfg.trigger_label} free_slots={initial_free_slots}/{cfg.max_slots} "
        f"matched={matched} dispatched={dispatched}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: agent_dispatcher.py {poll|once ...}", file=sys.stderr)
        return 64
    mode, rest = args[0], args[1:]
    cfg = DispatchConfig.from_env()
    github = RealGitHubAdapter()
    orb = RealOrbAdapter()
    if mode == "poll":
        return run_poll(cfg, github=github, orb=orb, systemd=RealSystemdAdapter())
    if mode == "once":
        return run_once(rest, cfg, github=github, orb=orb)
    print("usage: agent_dispatcher.py {poll|once ...}", file=sys.stderr)
    return 64


if __name__ == "__main__":
    raise SystemExit(main())
