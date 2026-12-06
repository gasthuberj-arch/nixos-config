# Coding Standards

Judgement calls checked during `/code-review`. Mechanical checks (`alejandra`, `deadnix`, `statix`, `gitleaks`, `shellcheck`, and systemd `DeviceAllow=` globs) run in `pre-commit-check` and CI; skip restating those in review.

## NixOS Modules & Hosts

- Place reusable service modules at `modules/services/<service>.nix` with options under `homelab.services.<name>` (avoid top-level `services.<name>` collisions).
- Harden systemd services with `mkHardenedService` from `modules/core/hardening.nix`.
- Keep host-specific wiring, network addresses, and hardware overrides in `hosts/<host>/configuration.nix` rather than duplicating host knowledge inside reusable modules.

## Multi-Arch & CUDA Scoping

- Match `pkgs-unstable` (and any secondary package sets) architecture to the host (`pkgs-unstable-aarch64` for `aarch64-linux`).
- Scope `cudaCapabilities`, `permittedInsecurePackages`, and `jetpack-nixos` overlays to dedicated package sets (such as `pkgs-aarch64-trt` in `flake.nix`) instead of enabling global `cudaSupport = true`.

## Rust & Native Nix Packages (`pkgs/`)

- Keep Nix builds offline inside the sandbox: link system libraries via Nix inputs (for example `ort` `load-dynamic` + `ORT_DYLIB_PATH`, or C++ FFI) and lock `Cargo.lock` hashes deterministically.
- Preserve `edge-anonymizer` compliance invariants on every change:
  - Volatile zeroization (`RawFrame` / `InputTensor` `ZeroizeOnDrop`, GPU input `cudaMemsetAsync(0)`).
  - Strict fail-closed behavior on inference error or budget overrun.
  - Ephemeral per-frame indices only (`subject_index: 0..N`; zero cross-frame tracking/re-ID).

## Documentation & Records

- Record significant architectural decisions as MADRs in `docs/adr/XXXX-<short-title>.md` and add them to the index in `docs/adr/README.md`.
- Record empirical hardware measurements, audits, and benchmarks in `learning-records/XXXX-<topic>.md`.
