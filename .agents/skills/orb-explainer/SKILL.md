---
name: orb-explainer
description: Produce a short, accurate prompt explaining how homelab agent orbs work, ready to paste to another agent.
argument-hint: "Optional focus (e.g. security, batch workflow, storage, or target audience)"
disable-model-invocation: true
---

# Orb Explainer

Emit a concise, copy-pasteable prompt explaining how homelab agent orbs work in `gasthuberj-arch/nixos-config`.

## Steps

1. Check for any optional focus or target audience passed as arguments. Without arguments, default to a concise ~150–250 word overview aimed at another coding agent.
2. Output a single self-contained Markdown prompt inside a fenced code block, grounded strictly in the Reference below. Keep it crisp and free of filler.
3. If the requested focus needs implementation details absent from the Reference, cite the relevant primary source path under `gasthuberj-arch/nixos-config` instead of guessing.

Done when the output is a self-contained, copy-pasteable prompt tailored to the requested focus, factually consistent with the Reference, and under ~250 words unless deeper detail was requested.

## Reference

### Architecture & CLI

- Homelab "orbs" are Cloud Hypervisor NixOS microVMs built with `microvm.nix`, each bound to one repo and branch.
- The host CLI `orb` manages lifecycle idempotently: `spawn`, `pause`, `delete`, `attach`, `logs`, `wait`, `list`, `refresh-tokens`, and `gc`.

### Slot pool & lifecycle

- `homelab.services.orbs.maxConcurrent` (default `4`) pre-evaluates static NixOS VM slots (`1..K`). Each slot derives its own `tap-orb<N>`, IP `10.240.0.(10+N)`, MAC, and vsock CID `10+N`.
- State lives in `/persist/orbs/state/<id>.json`, guarded by `/run/orbs/lock`.
- Pausing performs a clean guest poweroff and frees the slot while keeping the workspace; resuming cold-boots into any free slot.
- Daily `orb gc` moves interactive orbs paused more than 14 days to `rpool/orbs-trash/<id>-<epoch>` and destroys trash entries older than 7 days.

### Interactive vs. batch mode

- **Interactive**: no wall-clock limit. `orb attach <id>` connects via SSH over Cloud Hypervisor hybrid `AF_VSOCK` (`systemd-ssh-proxy`) into `tmux` session `main`.
- **Batch**: `agent-dispatch-poll` / `agent-dispatch-once` spawns an ephemeral orb (`<repo>-i<N>`) with `spec.md` in `/run/orb-job` and a `RuntimeMaxSec` wall-clock cap. Inside the guest, `agent-job-runner` runs the configured backend (default `agy`, following `orb-implementer`), pushes the branch, and opens a PR—or exits `10` with `.agent-clarification.md` if blocked. The host then relabels/comments on the issue and deletes the orb.

### Storage

- Read-only host `/nix/store` plus a guest tmpfs overlay; root, `/tmp`, and `~/.gemini` are RAM-only.
- Only `/home/user` persists, backed by a per-orb 20G ZFS dataset (`rpool/orbs/<id>`) shared over `virtiofs` so the host can inspect or diff workspaces directly.

### Network & containment

- Per-slot `nftables` (`isolation.nft`) enforces egress quotas (`slot<N>_egress`), DNS-populated `allowed_v4`, no TCP `22` forwarding, and `kill_src` drop sets.
- Host MITM inspection proxy (`agent-proxy`), policy watcher, and kill-switch track state per slot so killing or throttling one orb never disrupts sibling slots.

### Credentials

- **GitHub (secretless guest)**: guests receive a random canary in `/run/orb-job/github_token` (re-read on every `git`/`gh` call), while `agent-proxy` injects the real 1-hour single-repo GitHub App token (re-minted every 30 min) strictly for exact pinned repo endpoints.
- **Agent OAuth (`agy`)**: for allowlisted repos, the owner's Google OAuth credentials are copied per boot into guest tmpfs `~/.gemini` and never persisted on the ZFS dataset (not secretless-swapped because `agy` manages its own refresh token).

### Debugging & observability

- **Poller:** `systemctl status agent-dispatcher.timer` and `journalctl -u agent-dispatcher.service` (logs configured repos, `TRIGGER_LABEL`, free slots, and matched/dispatched counts each tick; sorts open matching issues ascending by issue number).
- **Live logs:** `sudo orb logs [1,2 | <id>] [--vm-only] [--no-follow] [journalctl args]` (defaults to all running orbs, following VM + batch wrapper logs live; supports empty-slot warnings and post-mortem IDs).
- **Batch job wrapper:** `journalctl -u agent-dispatch-<repo-slug>-i<N>.service`.
- **Guest VM console:** `journalctl -u orb-<id>`.
- **Live inventory:** `sudo orb list` (or `--json`).
- **Security plane & root-only state (`0700 root:root`):** `agent-dispatcher-{dns,proxy,watcher,killswitch}.service`, `/persist/orbs/state`, `/run/orbs/results`, `/run/agent-dispatcher/{slots,incidents,kill-reasons}`.

### Primary sources (`gasthuberj-arch/nixos-config`)

- `docs/adr/0006-persistent-agent-orbs.md`
- `modules/services/agent-dispatcher/orb.sh`
- `modules/services/agent-dispatcher/agent-dispatch-once.sh`
- `modules/microvms/agent-worker.nix`
- `modules/microvms/agent-job-runner.sh`
