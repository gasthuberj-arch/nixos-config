"""Stdlib-only helper routines for autonomous agent-dispatcher polling and dispatch."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any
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
ORB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
BATCH_ISSUE_SUFFIX_RE = re.compile(r"-i(\d+)$")

STALE_OUTCOME_LABELS = (
    "agent-needs-clarification",
    "agent-failed",
    "agent-killed-policy",
)
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CLARIFICATION_COMMENT_PREFIX = "Agent marked this issue as needing clarification:"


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
    """Render issue title, body, and non-empty comments into spec.md markdown."""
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


def native_open_blocker_count(issue: dict[str, Any]) -> int | None:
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
        1 for orb in orbs if orb.get("state") == "running" and orb.get("mode") != "batch"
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


def _batch_wrapper_unit(entry: dict[str, Any], slots_run_dir: str) -> str | None:
    """Resolve the batch dispatch wrapper systemd unit for a batch orb entry."""
    if entry.get("mode") != "batch":
        return None
    repo = entry.get("repo")
    issue: int | None = None
    slot = entry.get("slot")
    if isinstance(slot, int) and slots_run_dir:
        slot_path = Path(slots_run_dir) / f"slot{slot}.json"
        if slot_path.is_file():
            try:
                slot_meta = json.loads(slot_path.read_text(encoding="utf-8"))
                if isinstance(slot_meta.get("repo"), str) and slot_meta["repo"]:
                    repo = slot_meta["repo"]
                if isinstance(slot_meta.get("issue"), int) and not isinstance(
                    slot_meta.get("issue"), bool
                ):
                    issue = slot_meta["issue"]
            except (OSError, ValueError):
                pass
    if issue is None:
        orb_id = str(entry.get("id") or "")
        match = BATCH_ISSUE_SUFFIX_RE.search(orb_id)
        if match:
            issue = int(match.group(1))
    if isinstance(repo, str) and repo and issue is not None:
        return f"{dispatch_unit_name(repo, issue)}.service"
    return None


def resolve_log_units(
    state_dir: str,
    slots_run_dir: str,
    targets: list[str],
    *,
    vm_only: bool = False,
) -> tuple[list[str], list[str]]:
    """Resolve orb slot/ID targets into deduplicated systemd unit names and warnings."""
    entries: dict[str, dict[str, Any]] = {}
    running_by_slot: dict[int, dict[str, Any]] = {}
    state_path = Path(state_dir)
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
            if data.get("state") == "running" and isinstance(slot, int) and not isinstance(slot, bool):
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
            raise ValueError("no running orbs (pass an orb ID to inspect historical logs)")
        for entry in running:
            _add(f"orb-{entry['id']}.service")
            if not vm_only:
                wrapper = _batch_wrapper_unit(entry, slots_run_dir)
                if wrapper:
                    _add(wrapper)
        return units, warnings

    for tok in tokens:
        if tok.isdigit():
            slot_num = int(tok)
            entry = running_by_slot.get(slot_num)
            if entry is None:
                warnings.append(f"slot {tok} has no running orb")
                continue
            _add(f"orb-{entry['id']}.service")
            if not vm_only:
                wrapper = _batch_wrapper_unit(entry, slots_run_dir)
                if wrapper:
                    _add(wrapper)
        else:
            if not ORB_ID_RE.match(tok):
                raise ValueError(f"invalid orb id or slot: {tok}")
            _add(f"orb-{tok}.service")
            entry = entries.get(tok)
            if not vm_only and entry is not None:
                wrapper = _batch_wrapper_unit(entry, slots_run_dir)
                if wrapper:
                    _add(wrapper)

    if not units:
        raise ValueError("no matching orbs to tail")
    return units, warnings


def _read_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent dispatcher helper CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    render_p = sub.add_parser("render-spec")
    render_p.add_argument("--issue-file", required=True)
    render_p.add_argument("--comments-file", required=True)

    blockers_p = sub.add_parser("parse-blockers")
    blockers_p.add_argument("--self-issue", type=int, default=None)

    sub.add_parser("native-blockers")

    slots_p = sub.add_parser("free-slots")
    slots_p.add_argument("--max-slots", type=int, required=True)
    slots_p.add_argument("--orbs-json-file", required=True)
    slots_p.add_argument("--active-unit", action="append", default=[])

    unit_p = sub.add_parser("unit-name")
    unit_p.add_argument("--repo", required=True)
    unit_p.add_argument("--issue", type=int, required=True)

    stale_p = sub.add_parser("stale-labels")
    stale_p.add_argument("--trigger-label", required=True)

    url_p = sub.add_parser("urlencode")
    url_p.add_argument("value")

    logs_p = sub.add_parser("resolve-log-units")
    logs_p.add_argument("--state-dir", required=True)
    logs_p.add_argument("--slots-run-dir", default="")
    logs_p.add_argument("--vm-only", action="store_true")
    logs_p.add_argument("targets", nargs="*")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "render-spec":
        issue = _read_json(args.issue_file)
        comments = _read_json(args.comments_file)
        sys.stdout.write(render_spec(issue, comments))
        return 0

    if args.command == "parse-blockers":
        body = sys.stdin.read()
        for num in parse_body_blockers(body, self_issue=args.self_issue):
            print(num)
        return 0

    if args.command == "native-blockers":
        issue = json.loads(sys.stdin.read())
        count = native_open_blocker_count(issue)
        print("unknown" if count is None else count)
        return 0

    if args.command == "free-slots":
        orbs = _read_json(args.orbs_json_file)
        print(compute_free_slots(args.max_slots, orbs, args.active_unit))
        return 0

    if args.command == "unit-name":
        print(dispatch_unit_name(args.repo, args.issue))
        return 0

    if args.command == "stale-labels":
        issue = json.loads(sys.stdin.read())
        for name in stale_labels_to_remove(issue, args.trigger_label):
            print(name)
        return 0

    if args.command == "urlencode":
        print(quote(args.value, safe=""))
        return 0

    if args.command == "resolve-log-units":
        try:
            units, warnings = resolve_log_units(
                args.state_dir,
                args.slots_run_dir,
                args.targets,
                vm_only=args.vm_only,
            )
        except ValueError as exc:
            print(f"orb logs: {exc}", file=sys.stderr)
            return 1
        for warn in warnings:
            print(f"orb logs: warning: {warn}", file=sys.stderr)
        for unit in units:
            print(unit)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
