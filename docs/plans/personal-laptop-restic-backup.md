# Plan: Automated `personal-laptop` → `homelab` Restic Backups (Zero-Loss GMX Archive)

## Goal & Context

Prepare to downgrade GMX to FreeMail (**1 GB hard quota**; full mailboxes permanently bounce new incoming mail without queueing) with **zero email loss** and **without placing GMX credentials on `homelab`**.

Strategy:
1. Archive old/heavy mail from GMX into Thunderbird **Local Folders** (Maildir format) on `personal-laptop`.
2. Protect `personal-laptop:/home/johannes` (including full `~/.thunderbird` and `~/Downloads`) with automated daily, encrypted, append-only **Restic** backups to `homelab`'s 3-disk SATA RAIDZ1 `/backups` ZFS dataset over Tailscale.
3. Verify backups and test-restore archived mail **before** deleting anything from GMX.

---

## Architecture

```mermaid
flowchart LR
  subgraph Laptop["personal-laptop (LUKS + Btrfs NVMe)"]
    TB["Thunderbird Local Folders (Maildir)"]
    HOME["/home/johannes (incl. ~/Downloads & ~/.thunderbird)"]
    RB["restic-backups-homelab.service (daily + backup-now)"]
    STATUS["/var/lib/restic-backup-status/homelab.last-success"]
    WB["Waybar custom/backup-stale (warns > 3d)"]
    TB --> HOME
    HOME --> RB
    RB -->|"ExecStartPost (on exit 0)"| STATUS
    STATUS --> WB
  end

  subgraph Homelab["homelab (Tailscale 100.98.72.36)"]
    CADDY["Caddy https://backup.homelab.lan (tls internal)"]
    RS["restic-rest-server (127.0.0.1:8002, append-only, privateRepos)"]
    REPO["/backups/restic/personal-laptop (SATA RAIDZ1)"]
    PRUNE["restic-prune-personal-laptop (weekly Sun 04:00, forget+prune+check 5%)"]
    CADDY --> RS
    RS --> REPO
    PRUNE --> REPO
  end

  RB -->|"Tailscale + HTTP Basic Auth (sops)"| CADDY
```

---

## Settled Design Decisions

| Area | Decision |
| --- | --- |
| **Copies (3-2-1 stance)** | 2 copies now (`personal-laptop` NVMe + `homelab` 3-disk SATA RAIDZ1 `/backups/restic`), append-only + weekly integrity checks. Repository layout remains easy to mirror off-site (e.g., Hetzner Storage Box / Backblaze B2 / offline USB) later. |
| **Backup scope** | `/home/johannes` on `personal-laptop`, **including** `~/Downloads` and full `~/.thunderbird` (`Mail` + `ImapMail`). Exclude only caches, build artifacts, and VM/ISO images (see list below). |
| **File consistency** | Direct read-only backup (`ProtectHome = "read-only"`, tightest systemd confinement, no `CAP_SYS_ADMIN`/Btrfs snapshot complexity) + Thunderbird `Local Folders` configured as **Maildir** (one immutable file per message, avoiding giant `mbox` corruption/re-upload risk). |
| **Transport & auth** | `services.restic.server` (`rest-server`) on `homelab`, bound to `127.0.0.1:8002` (port `8000` is used by Audiobookshelf), `dataDir = "/backups/restic"`, `appendOnly = true`, `privateRepos = true`, `.htpasswd` via `sops-nix`. Reverse-proxied by Caddy at `https://backup.homelab.lan` (`tls internal`, already trusted across hosts via `modules/core/base.nix`; no Authelia SSO because Restic uses HTTP Basic Auth directly). Reached via Tailscale Split DNS (`*.homelab.lan` → `100.98.72.36`). |
| **Schedule & power** | Daily (`OnCalendar = "daily"`, `Persistent = true`, `RandomizedDelaySec = "15m"`), runs on AC or battery (fast incrementals; wakes `homelab` SATA HDDs only once/day alongside the 15-minute `hdd-spindown`). Includes a `backup-now` CLI helper on `personal-laptop` for manual runs after large archives. |
| **Silent failure protection** | `ExecCondition` probes `https://backup.homelab.lan/` with `curl` (no `-f`, so HTTP `401` counts as reachable; offline/DNS/TLS errors skip cleanly without failing the unit). `ExecStartPost` (runs **only** on exit code 0) records a Unix epoch timestamp in `/var/lib/restic-backup-status/homelab.last-success`. A Waybar `custom/backup-stale` badge warns if last success is `> 3 days` old or `never` (silent on hosts without that state directory, so `work-laptop` stays clean). |
| **Retention & integrity** | Weekly server-side `restic-prune-personal-laptop.service` + `.timer` on `homelab` (`Sun *-*-* 04:00:00`, `Persistent = true`), running `restic forget --prune --keep-daily 14 --keep-weekly 8 --keep-monthly 24 --keep-yearly 5` and `restic check --read-data-subset=5%` as user `restic`. Skips cleanly (`exit 0`) if `/backups/restic/personal-laptop/config` does not exist yet. Restic repo encryption password lives in `sops` on both `personal-laptop` and `homelab`. |
| **Explicitly out of scope** | `work-laptop` backups, `homelab` ZFS auto-snapshots (`services.zfs.autoSnapshot`/`sanoid`), and automated off-site 3rd copy (deferred). |

---

## Default Exclude List (`personal-laptop`)

Keeps `~/Downloads` and `~/.thunderbird` (`Mail` + `ImapMail`) intact while skipping regenerable caches, build artifacts, and VM/ISO blobs:

- `**/.cache`
- `**/node_modules`
- `**/target`
- `**/.venv`
- `**/__pycache__`
- `*.iso`
- `*.qcow2`
- `/home/*/.local/share/Trash`
- `/home/*/.local/share/Steam`
- `/home/*/.local/share/containers`
- `/home/*/.local/share/mise`
- `/home/*/.cargo/registry`
- `/home/*/.cargo/git`
- `/home/*/.rustup`
- `/home/*/.npm`
- `/home/*/.pnpm-store`
- `/home/*/.thunderbird/*/cache2`
- `/home/*/.thunderbird/*/startupCache`
- `/home/*/.config/Code/Cache*`
- `/home/*/.config/Code/CachedData`
- `/home/*/.config/google-chrome/*/Cache*`
- `/home/*/.config/mozilla/firefox/*/cache2`
- `/home/*/.mozilla/firefox/*/cache2`

---

## Implementation Steps (for Execution Session)

Follow `CODING_STANDARDS.md`:
- Options under `homelab.services.<name>`.
- Harden systemd services with `mkHardenedService` and expose `mkHardeningOptions` from `modules/core/hardening.nix`.
- Register all secret paths in `homelab.hardening.secretPaths`.
- Keep host-specific wiring in `hosts/<host>/configuration.nix`.
- Prefer explicit `lib.*` over `with lib;`.

### 1. Create `modules/services/restic-server.nix`
- Define `options.homelab.services.restic-server`:
  - `enable` (`mkEnableOption`)
  - `port` (`types.port`, default `8002`)
  - `subdomain` (`types.str`, default `"backup"`)
  - `dataDir` (`types.str`, default `"/backups/restic"`)
  - `appendOnly` (`types.bool`, default `true`)
  - `privateRepos` (`types.bool`, default `true`)
  - `htpasswdFile` (`types.nullOr types.path`, default `null`)
  - `pruneJobs` (`types.attrsOf (types.submodule ...)`, default `{}`):
    - `repository` (`types.str`)
    - `passwordFile` (`types.path`)
    - `pruneOpts` (`types.listOf types.str`, default `["--keep-daily 14" "--keep-weekly 8" "--keep-monthly 24" "--keep-yearly 5"]`)
    - `readDataSubset` (`types.str`, default `"5%"`)
    - `onCalendar` (`types.str`, default `"Sun *-*-* 04:00:00"`)
  - `hardening = mkHardeningOptions { service = "Restic REST Server"; }`
- Configure `services.restic.server`:
  - `enable = true`
  - `listenAddress = "127.0.0.1:${toString cfg.port}"` (**no leading colon**; systemd socket activation asserts against it)
  - `inherit (cfg) dataDir appendOnly privateRepos`
  - `htpasswd-file = cfg.htpasswdFile`
- Storage & mount ordering:
  - `systemd.tmpfiles.rules = ["d ${cfg.dataDir} 0750 restic restic -"];` (non-recursive `d`, never `Z`, so boot does not walk HDDs)
  - `systemd.services.restic-rest-server.unitConfig.RequiresMountsFor = [cfg.dataDir];` (since `/backups` is a `nofail` ZFS mount on `sata-pool`)
  - `systemd.services.restic-rest-server.serviceConfig = lib.mkIf cfg.hardening.enable (mkHardenedService { inherit (cfg.hardening) allowJit; readWritePaths = [cfg.dataDir]; });`
- Caddy reverse proxy (when `config.homelab.services.caddy.enable`):
  - Virtual host `"${cfg.subdomain}.${caddyCfg.domain}"`:
    ```caddyfile
    tls internal
    request_body {
      max_size 1GB
    }
    reverse_proxy 127.0.0.1:${toString cfg.port}
    ```
  - No Authelia SSO (`forward_auth`) — Restic uses HTTP Basic Auth against `rest-server`'s `.htpasswd`.
- Server-side `pruneJobs`:
  - For each `<name>` in `cfg.pruneJobs`, create `systemd.services."restic-prune-${name}"` and matching `systemd.timers."restic-prune-${name}"` (`OnCalendar = job.onCalendar`, `Persistent = true`, `wantedBy = ["timers.target"]`).
  - Run as `User = "restic"`, `Group = "restic"`, `CacheDirectory = "restic-prune-${name}"`, `CacheDirectoryMode = "0700"`, `RequiresMountsFor = [cfg.dataDir]`, `Type = "oneshot"`, hardened with `mkHardenedService { inherit (cfg.hardening) allowJit; readWritePaths = [job.repository]; }`.
  - Script sets `RESTIC_REPOSITORY` and `RESTIC_PASSWORD_FILE`, checks `if [ ! -f "$RESTIC_REPOSITORY/config" ]; then echo "Repository not initialized yet; skipping."; exit 0; fi`, then runs:
    - `${pkgs.restic}/bin/restic forget --prune ${lib.concatStringsSep " " job.pruneOpts}`
    - `${pkgs.restic}/bin/restic check --read-data-subset=${lib.escapeShellArg job.readDataSubset}`
- Register `cfg.htpasswdFile` (when non-null) and all `job.passwordFile` paths in `homelab.hardening.secretPaths`.

### 2. Create `modules/services/restic-backup.nix`
- Define `options.homelab.services.restic-backup`:
  - `enable` (`mkEnableOption`)
  - `name` (`types.str`, default `"homelab"`) — also auto-installs the `restic-${cfg.name}` CLI wrapper via nixpkgs' `services.restic.backups`.
  - `repository` (`types.str`)
  - `passwordFile` (`types.path`)
  - `environmentFile` (`types.nullOr types.path`, default `null`) — holds `RESTIC_REST_USERNAME` and `RESTIC_REST_PASSWORD`.
  - `paths` (`types.listOf types.str`)
  - `exclude` (`types.listOf types.str`, defaulting to the exclude list above)
  - `extraBackupArgs` (`types.listOf types.str`, default `["--exclude-caches" "--one-file-system" "--compression=auto"]`)
  - `timerConfig` (`types.attrs`, default `{ OnCalendar = "daily"; Persistent = true; RandomizedDelaySec = "15m"; }`)
  - `healthCheckUrl` (`types.nullOr types.str`, default `null`)
  - `statusDir` (`types.str`, default `"/var/lib/restic-backup-status"`)
  - `hardening = mkHardeningOptions { service = "Restic Backup"; }`
- Configure `services.restic.backups.${cfg.name}`:
  - `initialize = true`
  - `pruneOpts = []` (append-only server forbids client prune)
  - `inherit (cfg) repository passwordFile environmentFile paths exclude extraBackupArgs timerConfig`
- Harden and wire `systemd.services."restic-backups-${cfg.name}"`:
  - `after = ["network-online.target" "tailscaled.service"];`
  - `wants = ["network-online.target"];`
  - `serviceConfig`:
    - `ExecCondition` (when `cfg.healthCheckUrl != null`):
      `${pkgs.curl}/bin/curl --silent --show-error --max-time 10 --output /dev/null ${lib.escapeShellArg cfg.healthCheckUrl}`
      (deliberately omit `-f` so HTTP `401` counts as reachable; offline/DNS/TLS errors exit non-zero and skip cleanly instead of showing a failed unit).
    - `StateDirectory = "restic-backup-status";`
    - `StateDirectoryMode = "0755";` (readable by user-session Waybar)
    - `ExecStartPost`: writes Unix epoch (`date +%s`) atomically to `${cfg.statusDir}/${cfg.name}.last-success` (use `ExecStartPost` — **not** `backupCleanupCommand`/`ExecStopPost`, which runs even on failure).
    - Merge `mkHardenedService` with `extraConfig = { ProtectHome = "read-only"; }` (**critical**: default `ProtectHome = true` blocks reading `/home/johannes`).
- Install `backup-now` wrapper via `environment.systemPackages` (`pkgs.writeShellApplication`): runs `sudo systemctl start restic-backups-${cfg.name}.service` and shows status/last result.
- Register `cfg.passwordFile` and `cfg.environmentFile` (when non-null) in `homelab.hardening.secretPaths`.

### 3. Edit `hosts/homelab/configuration.nix`
- Import `../../modules/services/restic-server.nix`.
- Add `"backup.homelab.lan"` to `networking.hosts."127.0.0.1"`.
- Enable `homelab.services.restic-server`:
  ```nix
  restic-server = {
    enable = true;
    port = 8002;
    subdomain = "backup";
    dataDir = "/backups/restic";
    appendOnly = true;
    privateRepos = true;
    htpasswdFile = config.sops.secrets."restic/htpasswd".path;
    pruneJobs.personal-laptop = {
      repository = "/backups/restic/personal-laptop";
      passwordFile = config.sops.secrets."restic/personal_laptop_password".path;
    };
  };
  ```
- Add SOPS secrets in `sops.secrets`:
  ```nix
  "restic/htpasswd" = {
    owner = "restic";
    group = "restic";
    mode = "0400";
  };
  "restic/personal_laptop_password" = {
    owner = "restic";
    group = "restic";
    mode = "0400";
  };
  ```

### 4. Edit `hosts/personal-laptop/configuration.nix`
- Import `../../modules/services/restic-backup.nix`.
- Enable `homelab.services.restic-backup`:
  ```nix
  homelab.services.restic-backup = {
    enable = true;
    name = "homelab";
    repository = "rest:https://backup.homelab.lan/personal-laptop/";
    healthCheckUrl = "https://backup.homelab.lan/";
    passwordFile = config.sops.secrets."restic/repo_password".path;
    environmentFile = config.sops.secrets."restic/rest_env".path;
    paths = ["/home/johannes"];
  };
  ```
- Add SOPS secrets in `sops.secrets`:
  ```nix
  "restic/repo_password" = {
    mode = "0400";
  };
  "restic/rest_env" = {
    mode = "0400";
  };
  ```

### 5. Edit `modules/home/common.nix`
- Add a `waybarBackupStale` helper (`pkgs.writeShellApplication`, mirroring `waybarRebootNeeded`):
  - If `/var/lib/restic-backup-status` does not exist (e.g., on `work-laptop`), print `{"text": ""}` and exit 0.
  - Otherwise read `/var/lib/restic-backup-status/homelab.last-success`:
    - Missing/empty/unparseable: emit `{"text": "⚠ backup never", "class": "backup-stale", "tooltip": "No successful Restic backup recorded yet"}`.
    - Age `<= 3 * 86400` seconds (3 days): emit `{"text": ""}` (hidden when healthy).
    - Age `> 3 * 86400` seconds: emit `{"text": "⚠ backup ${days}d", "class": "backup-stale", "tooltip": "Last successful backup was ${days} days ago\nClick to inspect service status"}`.
- Register `"custom/backup-stale"` in Waybar's `modules-right` next to `"systemd-failed-units"` and `"custom/reboot-needed"` with:
  - `exec = lib.getExe waybarBackupStale;`
  - `return-type = "json";`
  - `interval = 300;`
  - `on-click = "kitty --hold sh -c 'systemctl status restic-backups-homelab.service restic-backups-homelab.timer; journalctl -u restic-backups-homelab.service -n 30 --no-pager'";`

---

## Pitfalls to Watch

- **`ProtectHome = "read-only"`:** `mkHardenedService` defaults `ProtectHome = true`, which silently hides `/home/johannes`. Override it in `extraConfig`.
- **`listenAddress` format:** `services.restic.server` uses systemd socket activation and asserts no leading colon. Use `"127.0.0.1:8002"`, never `":8002"`.
- **Port conflict:** Port `8000` is already used by Audiobookshelf; use `8002`.
- **No recursive `Z` tmpfiles rule:** Never use `Z /backups/restic` (spins up SATA HDDs and slows boot).
- **`ExecStartPost` vs `backupCleanupCommand`:** `backupCleanupCommand` runs via `ExecStopPost` even on failure. Only `ExecStartPost` guarantees the timestamp updates strictly after exit code 0.
- **`StateDirectoryMode = "0755"`:** Waybar runs as `johannes`, so `/var/lib/restic-backup-status` and the `.last-success` file must be world-readable (epoch timestamp is not sensitive).
- **`pruneOpts = []` on client:** Required because the server runs with `appendOnly = true`.
- **SOPS evaluation vs deploy:** `sops.validateSopsFiles = false` lets `nix flake check` evaluate before secrets exist, but **secrets must be added to `secrets/*.yaml` before deploying** `homelab` or rebuilding `personal-laptop`.
- **No `secrets/*.yaml` edits by agent:** The admin age private key belongs to the user; provide the operator runbook commands instead of editing encrypted files directly.

---

## Verification Checklist (Execution Session)

```bash
nix run nixpkgs#alejandra -- .
nix flake check --no-build --all-systems
nix build .#checks.x86_64-linux.pre-commit-check --no-link
```

All three must exit 0 cleanly (`alejandra`, `deadnix`, `statix`, `gitleaks`, `shellcheck`, `no-device-allow-globs`, `ruff`, plus full evaluation of `homelab`, `personal-laptop`, and all other hosts/checks).

---

## Operator Runbook (Post-Implementation)

### Phase 1: Populate SOPS Secrets

1. Generate two strong random passwords and save the **repository encryption password** in Vaultwarden/KeePassXC **and** on an offline recovery sheet:
   ```bash
   REPO_PW="$(openssl rand -base64 32)"
   REST_PW="$(openssl rand -base64 32)"
   HTPASSWD_LINE="$(nix run nixpkgs#apacheHttpd -- htpasswd -nbB personal-laptop "$REST_PW")"

   printf 'REPO_PW=%s\nREST_PW=%s\nHTPASSWD=%s\n' "$REPO_PW" "$REST_PW" "$HTPASSWD_LINE"
   ```
   *(Store `REPO_PW` in your password manager right away; without it, backups cannot be decrypted.)*

2. Edit `secrets/homelab.yaml` with `nix run nixpkgs#sops -- secrets/homelab.yaml` and add:
   ```yaml
   restic:
     htpasswd: |
       <paste HTPASSWD line>
     personal_laptop_password: <paste REPO_PW>
   ```

3. Edit `secrets/personal-laptop.yaml` with `nix run nixpkgs#sops -- secrets/personal-laptop.yaml` and add:
   ```yaml
   restic:
     repo_password: <paste REPO_PW>
     rest_env: |
       RESTIC_REST_USERNAME=personal-laptop
       RESTIC_REST_PASSWORD=<paste REST_PW>
   ```

4. Clear shell variables once saved:
   ```bash
   unset REPO_PW REST_PW HTPASSWD_LINE
   ```

### Phase 2: Deploy & Prove Restore Works

1. Deploy `homelab`:
   ```bash
   ./deploy.sh homelab
   ```
2. Rebuild `personal-laptop`:
   ```bash
   rebuild
   ```
3. Run the first backup and confirm it succeeds:
   ```bash
   backup-now
   sudo restic-homelab snapshots
   sudo restic-homelab ls latest | grep -i thunderbird | head -n 30
   ```
4. Prove restore actually works (test-restore a sample file or folder):
   ```bash
   mkdir -p /tmp/restic-restore-test
   sudo restic-homelab restore latest --target /tmp/restic-restore-test --include /home/johannes/Downloads
   ls -la /tmp/restic-restore-test/home/johannes/Downloads
   rm -rf /tmp/restic-restore-test
   ```
5. Verify server-side prune/check on `homelab`:
   ```bash
   ssh homelab 'sudo systemctl start restic-prune-personal-laptop.service && sudo journalctl -u restic-prune-personal-laptop.service -n 30 --no-pager'
   ```
6. Confirm Waybar shows **no** `backup-stale` warning badge.

### Phase 3: Zero-Data-Loss Thunderbird + GMX FreeMail Cutover

> [!NOTE]
> Phase 1 and Phase 2 above are implemented and deployed (protecting `/home/johannes`, including `~/.thunderbird`). For Phase 3, if you want two-way email archive sync across both `personal-laptop` and your mobile phone instead of laptop-only Local Folders, follow [homelab-imap-archive.md](./homelab-imap-archive.md) instead.

Follow strictly in order (**Copy → Backup → Verify → Delete**):

1. **Configure Thunderbird `Local Folders` as Maildir** (before archiving):
   - In Thunderbird: *Settings → General → Message Store Type* → select **File per message (maildir)** (note: applies to newly created accounts/folders; if Local Folders is already populated as mbox, verify or create a fresh Maildir-backed Local Folders layout before bulk archiving).
   - In *Account Settings → GMX → Copies & Folders → Keep message archives in* → **Other** → `Local Folders`.
   - **Never** enable *Synchronization & Storage → Disk Space → "Delete messages more than X days old"*.
2. **Copy first, don't move:**
   - Sort GMX folders (especially *Sent* and *Inbox*) by **Size** and **Date**.
   - **Copy** (not move) old/large emails into `Local Folders` (e.g., organized by year like `Archive/2023`, `Archive/2024`). Remember: Thunderbird's `ImapMail` folder is only a synced cache, not a backup.
3. **Close Thunderbird, back up, and verify:**
   ```bash
   backup-now
   sudo restic-homelab ls latest | grep -i "Local Folders" | head -n 30
   ```
   Test-restore one archived email file from `/home/johannes/.thunderbird/.../Mail/Local Folders/...` to `/tmp/restic-mail-test` and open it to confirm attachments and headers are intact, then delete `/tmp/restic-mail-test`.
4. **Only then delete from GMX:**
   - Delete the verified emails from GMX (in Thunderbird or webmail).
   - Empty GMX **Trash** (and clear **Spam**).
   - In Thunderbird, right-click GMX folders → **Compact**.
5. **Add FreeMail headroom & hygiene:**
   - Check GMX webmail storage bar and aim for **≤ 300–500 MB** (leaving generous buffer under the hard 1 GB cutoff).
   - Set GMX **Aufbewahrungszeit** (folder gear/wrench icon) on **Trash** (e.g., `14 days`) and **Spam** (e.g., `30 days`).
   - Keep **Important / Keep** folders set to `Never`.
   - Downgrade to GMX FreeMail once storage is comfortably under 500 MB.
