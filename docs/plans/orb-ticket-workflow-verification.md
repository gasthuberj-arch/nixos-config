# Orb Ticket Workflow — Pre-Flight & Verification Plan

Minimal, YAGNI-trimmed plan to validate the autonomous ticket-to-orb pipeline before relying on unattended polling.

## Current Working-Tree State

All implementation edits are currently uncommitted (new files tracked with `git add -N` for Nix flake visibility):

- **Skill:** `.agents/skills/orb-implementer/SKILL.md` (repo-agnostic), copied into `~/.gemini/config/skills/orb-implementer/SKILL.md` per boot in `modules/microvms/agent-worker.nix` and referenced by `modules/microvms/agent-job-runner.sh`.
- **Helpers & tests:** `modules/services/agent-dispatcher/dispatch_helpers.py` + `scripts/test-agent-dispatcher-dispatch.py` (`15/15` passing; `scripts/test-agent-dispatcher-security.py` `18/18` passing).
- **Control plane:**
  - `modules/services/agent-dispatcher/agent-dispatch-once.sh`: ingests paginated issue comments into `spec.md` and removes stale outcome labels on retry.
  - `modules/services/agent-dispatcher/orb.sh`: adds `orb list --json`.
  - `modules/services/agent-dispatcher/agent-dispatch-poll.sh`: parallel, slot-aware, blocker-aware (`blocked_by` + Markdown `Blocked by` fallback), async `systemd-run` dispatch.
  - `modules/services/agent-dispatcher.nix`: wires `dispatch_helpers.py` and sets `triggerLabel` default to `ready-for-agent`.
  - `hosts/homelab/configuration.nix`: enables `repositories = ["gasthuberj-arch/nixos-config"]`.
- **Tracker docs:** `docs/agents/{issue-tracker,triage-labels,domain}.md` and `## Agent skills` in `AGENTS.md`.
- **Not yet run:** Nix checks (`pre-commit-check`, `nix flake check`, `writeShellApplication` build-time `shellcheck`), because `nix` was not installed in the previous container.

---

## Pre-Flight Fixes (After YAGNI)

### Keep

1. **Cap orb RAM concurrency on `homelab`** — `worker.memMb = 16384` × default `orbs.maxConcurrent = 4` = 66 GiB `MemoryMax` on a 64 GiB host. Set `orbs.maxConcurrent = 2;` (32 GiB ceiling) or lower `worker.memMb = 8192;` with `maxConcurrent = 3;` (24 GiB ceiling) in `hosts/homelab/configuration.nix`.
2. **Trusted comment filter (only if any polled repo is public)** — Filter `render_spec` in `modules/services/agent-dispatcher/dispatch_helpers.py` to `author_association` in `{"OWNER", "MEMBER", "COLLABORATOR"}` plus dispatcher clarification comments (prefix `Agent marked this issue as needing clarification:`) so third-party comments cannot inject prompts. Skip if all polled repos remain private.

### Explicitly cut (YAGNI)

- No force-push / PR-reuse retry logic in `agent-job-runner.sh` (only matters if push succeeds and `gh pr create` fails; fix only if hit).
- No extra `AGENTS.md` flake-staging prose unless encountered in Gate 2.
- No `proxy.enforceMode = "kill"` switch or `learning-records/` entry yet (keep `"monitor"` until real runs show zero false positives).
- No separate 3-issue concurrency choreography or separate clarification-only dry-run unless needed.

---

## 3-Gate Verification Checklist

### Gate 1 — Static & Nix checks (Nix workstation)

```bash
python3 scripts/test-agent-dispatcher-dispatch.py -v && python3 scripts/test-agent-dispatcher-security.py -v
nix build .#checks.x86_64-linux.pre-commit-check --no-link
nix flake check --no-build --all-systems
nix build --no-link \
  .#nixosConfigurations.homelab.config.systemd.services.agent-dispatcher.serviceConfig.ExecStart \
  .#nixosConfigurations.homelab.config.system.build.toplevel
```

**Pass:** All commands exit `0` (includes `alejandra`, `deadnix`, `statix`, `shellcheck`, `gitleaks`, `ruff`, `no-device-allow-globs`, and Nixpkgs build-time `shellcheck`).

---

### Gate 2 — `--test` deploy, cross-repo skill discovery, and one batch dry-run (`homelab`)

Deploy safely and pause the timer until the dry-run passes:

```bash
./deploy.sh homelab --test
```

On `homelab`:

```bash
sudo systemctl stop agent-dispatcher.timer
systemctl status orbs-init agent-dispatcher-network agent-dispatcher-dns \
  agent-dispatcher-proxy agent-dispatcher-watcher agent-dispatcher-killswitch
sudo ls -la /persist/orbs/agy-cred
sudo orb list --json
```

Ensure `ready-for-agent` exists on GitHub:

```bash
gh label create ready-for-agent --repo gasthuberj-arch/nixos-config --force --color 0e8a16 \
  --description "Fully specified, ready for autonomous orb implementation"
```

**Unverified assumption check (global skill discovery across repos):** spawn an interactive orb for a `gasthuberj-arch/*` repo **without** `.agents/skills/orb-implementer`:

```bash
id=$(sudo orb spawn gasthuberj-arch/<other-repo> --name orb-smoke)
sudo orb attach "$id"
```

Inside the orb:

```bash
ls -la ~/.gemini/config/skills/orb-implementer/SKILL.md
agy -p "List your available skills and quote the first line of the orb-implementer skill." --dangerously-skip-permissions
gh repo view --json nameWithOwner
curl -m 3 -I https://vaultwarden.homelab.lan || echo "LAN_BLOCKED_OK"
```

Clean up: `sudo orb delete orb-smoke`.

**Single batch dry-run (tests comment ingestion + check execution + commit):** create one tiny test issue with a follow-up comment containing a concrete requirement, then run on `homelab`:

```bash
sudo agent-dispatch-once --repo gasthuberj-arch/nixos-config --issue <N> --dry-run
journalctl -u orb-nixos-config-i<N> -n 80
journalctl -u agent-dispatcher-proxy -u agent-dispatcher-watcher --since "15 min ago"
```

**Pass:**
- All core units `active`, `/persist/orbs/agy-cred` non-empty, `sudo orb list --json` valid JSON.
- `agy` discovers and reads `orb-implementer` from `~/.gemini/config/skills/` on the repo without `.agents/`, `gh repo view` succeeds, and `vaultwarden.homelab.lan` is blocked.
- Dry-run reads the comment, passes repo checks, commits `Fixes #<N>`, exits `0`, and produces no unexpected proxy/DNS alerts.

---

### Gate 3 — Live poller test (blocker gate + real PR)

Switch to permanent deploy (`./deploy.sh homelab`) or start `agent-dispatcher.timer`. Create 2 tiny disposable issues:

- `#A`: labelled `ready-for-agent` (unblocked)
- `#B`: labelled `ready-for-agent`, `--blocked-by <A>` (or `Blocked by: #<A>`)

Trigger and observe:

```bash
sudo systemctl start agent-dispatcher.service
journalctl -u agent-dispatcher -f
```

**Pass:**
- `#A` spawns via `agent-dispatch-*`, opens a PR referencing `Fixes #<A>`, comments the PR URL, and transitions `ready-for-agent` → `agent-in-progress` → `agent-completed`.
- `#B` is skipped while `#A` is open, then automatically picked up on the next poll tick after `#A` is closed.
- Clean up test issues, PRs, and branches.

---

## Fresh-Session Next Step

1. Ask the user to confirm the 2 pre-flight fixes (`orbs.maxConcurrent` / `worker.memMb` sizing, and whether polled repos are public for comment filtering).
2. Apply the confirmed fix(es) and walk through Gates 1–3.
