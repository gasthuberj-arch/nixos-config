# Repository Guidelines

## Context Pointers

- When editing `hosts/orin-nx/`, CUDA/TensorRT derivations, or deploying to `orin-nx`, read `docs/orin-nx.md`.
- When creating or reviewing NixOS modules or `pkgs/` derivations, follow `CODING_STANDARDS.md`.

## Repository Layout

- `flake.nix`: Entry point for hosts, packages, devShells, and checks.
- `hosts/<host>/`: Host-specific `configuration.nix` and `disko-config.nix`.
- `modules/`: Reusable NixOS modules (`modules/services/<service>.nix`, `modules/core/hardening.nix`).
- `pkgs/`: Custom Nix derivations (such as `pkgs/edge-anonymizer/`).
- `docs/`: Setup guides, `docs/plans/`, and ADRs (`docs/adr/`).
- `learning-records/`: Benchmark and hardware verification logs.
- `scripts/`: Deployment, validation, and host helper scripts.

## Commands

- `nix develop`: Enter dev shell and install GC-rooted pre-commit hooks.
- `nix build .#checks.x86_64-linux.pre-commit-check --no-link`: Run full pre-commit suite (`alejandra`, `gitleaks`, `statix`, `deadnix`, `shellcheck`, `no-device-allow-globs`).
- `nix flake check --no-build --all-systems`: Evaluate all hosts, packages, checks, and devShells across `x86_64-linux` and `aarch64-linux`.
- `nix run nixpkgs#alejandra -- .`: Format Nix files.
- `./deploy.sh <host>`: Deploy NixOS config remotely (`homelab`, `rpi5`, `orin-nx`).
- `./scripts/build-orin-pkg.sh <attr>`: Evaluate locally and natively build an `aarch64-linux` package on `orin-nx`.
- `scripts/check-authelia-v2.sh`: Render and validate Authelia config.
- `nix build .#iso`: Build the installer ISO.

## Secrets

- Encrypt tracked secrets with `sops-nix` and initialize host secrets with `scripts/setup-secrets.sh`.

## Agent skills

### Issue tracker

Issues live in GitHub (`gasthuberj-arch/nixos-config`). See `docs/agents/issue-tracker.md`.

### Triage labels

Canonical labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`); `ready-for-agent` triggers homelab orb dispatch. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` + `docs/adr/`). See `docs/agents/domain.md`.
