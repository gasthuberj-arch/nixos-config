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

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
