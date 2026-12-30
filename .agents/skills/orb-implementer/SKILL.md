---
name: orb-implementer
description: Autonomous implementation manual inside an agent orb microVM (/run/orb-job present). Use when implementing a GitHub issue in batch mode or working inside an orb sandbox across any repository.
---

# Orb Implementer

Contract for implementing work reliably inside an isolated agent orb microVM (`/run/orb-job` present). Applies to any repository.

## 1. Orient to the repository

Read repository guidance and the full task specification before editing code:

1. Check the repository root for `AGENTS.md` or `CLAUDE.md`, `CODING_STANDARDS.md`, `GLOSSARY.md` (or `GLOSSARY-MAP.md`), and relevant ADRs under `docs/adr/`. Follow repository conventions over defaults.
2. Read the entire spec file (and any inlined copy). When `## Issue Comments` is present:
   - Treat an `## Agent Brief` comment as the authoritative contract.
   - Treat later human replies to clarification questions as settled decisions.
3. Activate repo-local skills under `.agents/skills/` when present and applicable (for example, `tdd` for test-first changes and `code-review` before finishing).

Done when you can state the acceptance criteria, relevant conventions, and exact verification commands.

## 2. Feasibility gate (before editing)

Verify that requirements are unambiguous and every acceptance criterion is checkable inside the orb (no LAN/Tailscale access, no host secrets or private keys, no remote deployment).

In **batch mode** (`mode: "batch"` in `/run/orb-job/orb.json`), if blocked by missing requirements, unresolved design choices, or host-only steps that cannot be verified in-VM:

1. Write a concise Markdown list of the exact blocking questions or gaps to `.agent-clarification.md` in the repository root.
2. Exit immediately without staging or committing changes.

The runner treats `.agent-clarification.md` as exit code `10`, resets the working tree, and posts the questions to the issue for human input. In **interactive mode**, surface the same questions directly to the user before editing.

## 3. Orb environment and guardrails

- **Storage and RAM**: `/home/user` is a persistent 20G ZFS dataset (survives pause/resume in interactive orbs). `/`, `/tmp`, `/nix/.rw-store` (tmpfs overlay over the read-only host `/nix/store`), and `~/.gemini` are RAM-only. Keep build artifacts and temporary files trim.
- **Toolchain**: In batch mode, if `flake.nix` exposes `devShells.x86_64-linux.default`, the runner already wrapped execution in `nix develop`. Otherwise use the repository's native toolchain (`nix develop`, `cargo`, `npm`, `pytest`, `go test`, etc.) or preinstalled base tools (`git`, `gh`, `jq`, `rg`, `fd`, `python3`, `nodejs`, `gcc`, `alejandra`, `statix`, `deadnix`, `gitleaks`).
- **Time budget**: Batch runs enforce a hard wall-clock limit (default 30 min). Scope searches tightly, iterate on targeted tests, and run the full verification suite once before committing.
- **Network and credentials**: All HTTP/HTTPS traffic routes through the host inspection proxy (`HTTP_PROXY`/`HTTPS_PROXY` with merged CA trust bundle) and host DNS proxy. Stay within standard package registries, Nix caches, and GitHub, and respect egress/upload limits (500 MB total egress; 1 MB single / 10 MB total non-GitHub uploads). `/run/orb-job/github_token` holds a secretless canary placeholder injected by the host proxy strictly for this repository's GitHub endpoints—use `git` and `gh` normally and leave token files untouched.

## 4. Verify and hand off

1. Run the repository's formatter, linters, typechecks, and test suite. Fix every failure cleanly while keeping all tests and checks intact.
2. Review `git status` and `git diff` to ensure changes are minimal, scoped to the issue, and free of untracked scratch files.
3. Stage and commit clean, logical commit(s). End the final commit message with `Fixes #<issue>` when working on a GitHub issue.
4. **Handoff boundary**:
   - **Batch mode**: Stop and exit cleanly after committing. `agent-job-runner` pushes the branch and opens the pull request.
   - **Interactive mode**: Push or open a pull request only when requested.

Done when all repository checks pass, changes are committed cleanly, and the batch/interactive handoff boundary is respected.
