# Plan: Self-Hosted `homelab` Dovecot IMAP Archive (Two-Way Laptop + Phone Sync)

## Goal & Context

Replace laptop-only Thunderbird **Local Folders** (from `docs/plans/personal-laptop-restic-backup.md` Phase 3) with a self-hosted, **IMAPS-only** email archive on `homelab` running **Dovecot 2.4**, so archived GMX mail is accessible and two-way synced across both `personal-laptop` (Thunderbird) and mobile phone (Thunderbird Mobile / K-9 Mail / Apple Mail) over Tailscale — with **zero GMX credentials on `homelab`** and **zero email loss**.

The existing `personal-laptop` → `homelab` Restic backup stays in place unchanged: it protects `/home/johannes`, including `~/.thunderbird` (profile and offline IMAP cache) alongside everything else.

---

## Architecture

```mermaid
flowchart LR
  subgraph Clients["Clients (Tailscale)"]
    TB["personal-laptop (Thunderbird)"]
    PH["Mobile Phone (Thunderbird Mobile / K-9 Mail)"]
    GMXSMTP["GMX SMTP (replies only)"]
  end

  subgraph Homelab["homelab (Tailscale 100.98.72.36)"]
    CERTS["dovecot-sync-certs (6h timer: tailscale cert + Caddy local CA)"]
    DC["dovecot.service (Dovecot 2.4.5, IMAPS 993, SNI, lazy_expunge, fts_flatcurve)"]
    VMAIL["/var/lib/vmail (NVMe ZFS mirror /persist, 655 GiB free)"]
    EXP["dovecot-expunge-purge (weekly: .EXPUNGED/* > 90d)"]
    RB["restic-backups-homelab-mail (daily 03:30)"]
    REPO["/backups/restic/homelab-mail (SATA RAIDZ1)"]
    GATUS["Gatus (status.homelab.lan)"]
    CERTS -->|"reload on change"| DC
    DC --> VMAIL
    EXP --> VMAIL
    VMAIL --> RB
    RB --> REPO
    GATUS -->|"IMAPS probe :993"| DC
  end

  TB -->|"IMAPS :993 (Tailscale)"| DC
  PH -->|"IMAPS :993 (Tailscale)"| DC
  TB -.->|"outgoing replies"| GMXSMTP
  PH -.->|"outgoing replies"| GMXSMTP
```

---

## Settled Design Decisions

| Area | Decision |
| --- | --- |
| **Source of truth & protocol** | **IMAPS-only** on `homelab` (port `993`, plaintext port `143` disabled). No SMTP server on `homelab`; clients reply to archived messages via GMX SMTP. |
| **GMX boundary** | **Client-side archiving only.** Zero GMX credentials ever touch `homelab`. You drag/move mail from GMX → `Homelab Archive` in Thunderbird or your phone mail app. |
| **Network exposure** | **Tailscale-only.** `tailscale0` is already trusted; TCP `993` stays closed on LAN/WAN firewalls. |
| **Hostnames & TLS (SNI)** | Both supported via Dovecot `local_name` SNI: **`homelab-1.taila115fc.ts.net:993`** (`tailscale cert` Let's Encrypt, trusted natively on Android/iOS/Linux with zero custom CA on your phone) and **`imap.homelab.lan:993`** (Caddy `Homelab Local CA`). |
| **Storage tier & HDD spindown** | Live Maildir on `homelab`'s **NVMe ZFS mirror** (`/var/lib/vmail`, persisted via `homelab.persistence.directories` on `/persist`, 655 GiB free). Phone IMAP sync/IDLE never wakes the 3 SATA HDDs. |
| **Deletion protection** | Dovecot **`lazy_expunge`** moves any client-deleted message/folder into a hidden server-side `.EXPUNGED` namespace (normal folder moves work cleanly; accidental wipes stay recoverable). Weekly `doveadm` timer purges `.EXPUNGED` items older than **90 days**. Paired with daily versioned Restic backups on SATA RAIDZ1. |
| **Full-text search** | Dovecot 2.4 built-in **`fts_flatcurve`** (Xapian index, zero external daemon) for fast server-side body search from both phone and laptop. |
| **Authentication** | Single virtual archive user **`johannes`** with an `ARGON2ID` / `BLF-CRYPT` password hash stored in `secrets/homelab.yaml` (isolated from Linux login password). |
| **Backup & laptop overlap** | Separate daily local Restic repo **`/backups/restic/homelab-mail`** on SATA RAIDZ1 with its own encryption password in `secrets/homelab.yaml` (`14d / 8w / 24m / 5y` + weekly `check --read-data-subset=5%`). Keep `~/.thunderbird` included in `personal-laptop`'s Restic backup. |
| **Monitoring** | Add an IMAPS endpoint check to **Gatus** (`modules/services/gatus.nix`, shown at `https://status.homelab.lan`). |
| **Explicitly out of scope** | SMTP server/relay, multi-user admin UI, automated server-side GMX fetch (`mbsync`/`imapsync`), and automated off-site 3rd copy (deferred). |

---

## Implementation Steps (for Execution Session)

Follow `CODING_STANDARDS.md`:
- Options under `homelab.services.<name>`.
- Harden systemd services with `mkHardenedService` and expose `mkHardeningOptions` from `modules/core/hardening.nix`.
- Register all secret paths in `homelab.hardening.secretPaths`.
- Keep host-specific wiring in `hosts/homelab/configuration.nix`.
- Prefer explicit `lib.*` over `with lib;`.

### 1. Create `modules/services/imap-archive.nix`
- Define `options.homelab.services.imap-archive`:
  - `enable` (`mkEnableOption`)
  - `user` (`types.str`, default `"johannes"`)
  - `mailDir` (`types.str`, default `"/var/lib/vmail"`)
  - `passwdFile` (`types.path`)
  - `tailscaleDomain` (`types.nullOr types.str`, default `null`)
  - `lanSubdomain` (`types.str`, default `"imap"`)
  - `expungeRetentionDays` (`types.int`, default `90`)
  - `enableFts` (`types.bool`, default `true`)
  - `backup` submodule:
    - `enable` (`types.bool`, default `true`)
    - `repository` (`types.str`, default `"/backups/restic/homelab-mail"`)
    - `passwordFile` (`types.path`)
    - `pruneOpts` (`types.listOf types.str`, default `["--keep-daily 14" "--keep-weekly 8" "--keep-monthly 24" "--keep-yearly 5"]`)
    - `readDataSubset` (`types.str`, default `"5%"`)
    - `timerConfig` (`types.attrs`, default `{ OnCalendar = "*-*-* 03:30:00"; Persistent = true; }`)
  - `hardening = mkHardeningOptions { service = "Dovecot IMAP Archive"; }`
- Configure `services.dovecot2`:
  - **Explicitly set `package = pkgs.dovecot;`** (critical: `homelab` has `system.stateVersion = "24.11"`, which otherwise defaults to `pkgs.dovecot_2_3`, lacking `fts_flatcurve` and using incompatible 2.3 syntax).
  - `enable = true;`
  - `enablePAM = false;`
  - `settings`:
    - `dovecot_config_version = "2.4.1";` and `dovecot_storage_version = "2.4.1";` *(execution session: verify exact supported version string against Dovecot 2.4.5 with `doveconf -c <generated-conf> -n`)*
    - `protocols = ["imap"];`
    - `mail_driver = "maildir";`
    - `mail_home = "${cfg.mailDir}/%{user}";`
    - `mail_path = "${cfg.mailDir}/%{user}/Maildir";`
    - `mail_uid = "vmail";`
    - `mail_gid = "vmail";`
    - `passdb passwd-file` pointing at `cfg.passwdFile` (isolated from PAM/system passwords) and `userdb static` mapping to `vmail:vmail`.
    - Disable plaintext IMAP (`port = 0` in `service imap-login { inet_listener imap { ... } }`), enable IMAPS on port `993` (`inet_listener imaps { port = 993; ssl = true; }`), `ssl = "required"`.
    - TLS SNI: default cert `/var/lib/dovecot/certs/ts.crt` + `ts.key` (Tailscale Let's Encrypt) when `cfg.tailscaleDomain != null`; `local_name "${cfg.lanSubdomain}.${caddyDomain}"` using `/var/lib/dovecot/certs/lan.crt` + `lan.key`.
    - `namespace inbox`: standard special-use mailboxes (`Archive`, `Drafts`, `Sent`, `Trash`, `Junk`).
    - Hidden `namespace expunged`: `prefix = ".EXPUNGED/"`, `hidden = true`, `list = false`, `subscriptions = false`, `mail_path = "${cfg.mailDir}/%{user}/expunged"`, wired to `lazy_expunge = ".EXPUNGED/"`.
    - `mail_plugins`: enable `lazy_expunge`, and when `cfg.enableFts` enable `fts` + `fts_flatcurve` with `fts flatcurve {}` and `fts_autoindex = true`.
    - *(Execution session: validate the generated `dovecot.conf` for `lazy_expunge`, `fts_flatcurve`, `passdb passwd-file`, and `local_name` using `doveconf -c <store-path> -n` before deploying.)*
- Certificate sync (`dovecot-sync-certs.service` + timer):
  - Runs `OnBootSec = "2min"`, `OnUnitActiveSec = "6h"`, `before = ["dovecot.service"]`.
  - When `cfg.tailscaleDomain != null`, provisions/renews cert & key via `tailscale cert` into `/var/lib/dovecot/certs/ts.{crt,key}`.
  - Registers a minimal Caddy virtual host `"${cfg.lanSubdomain}.${caddyDomain}"` (`tls internal`, `respond 404`) so Caddy auto-provisions `/var/lib/caddy/data/certificates/local/${cfg.lanSubdomain}.${caddyDomain}/${cfg.lanSubdomain}.${caddyDomain}.{crt,key}`, and syncs them into `/var/lib/dovecot/certs/lan.{crt,key}` (calling `curl -sk https://${cfg.lanSubdomain}.${caddyDomain}/` once if missing to trigger initial issuance).
  - Runs `doveadm reload` only if any synced cert/key changed (and `dovecot.service` is active).
- Weekly `.EXPUNGED` retention purge (`dovecot-expunge-purge.service` + timer):
  - Runs `doveadm expunge -A mailbox '.EXPUNGED/*' savedbefore ${toString cfg.expungeRetentionDays}d` and `mailbox '.EXPUNGED' savedbefore ${toString cfg.expungeRetentionDays}d`.
- Local Restic backup (`services.restic.backups.homelab-mail`, when `cfg.backup.enable`):
  - `repository = cfg.backup.repository;`
  - `passwordFile = toString cfg.backup.passwordFile;`
  - `paths = [cfg.mailDir];`
  - `initialize = true;`
  - `pruneOpts = cfg.backup.pruneOpts;`
  - `checkOpts = ["--read-data-subset=${cfg.backup.readDataSubset}"];`
  - `timerConfig = cfg.backup.timerConfig;`
  - `systemd.services.restic-backups-homelab-mail`:
    - `unitConfig.RequiresMountsFor = [builtins.dirOf cfg.backup.repository];` (since `/backups` is a `nofail` ZFS mount on `sata-pool`).
    - Hardened via `mkHardenedService` with `readWritePaths = ["-${cfg.backup.repository}" "-${builtins.dirOf cfg.backup.repository}"]` (avoid failing before initial repo creation).
- Persistence & hardening:
  - `homelab.persistence.directories = [cfg.mailDir "/var/lib/dovecot"];` (NVMe `/persist` for impermanence).
  - `homelab.hardening.secretPaths` registers `cfg.passwdFile` and (when `cfg.backup.enable`) `cfg.backup.passwordFile`.
  - `systemd.services.dovecot.serviceConfig`: merge `mkHardenedService` carefully so it preserves upstream's required Dovecot settings (`NoNewPrivileges = false`, `RestrictSUIDSGID = false`, `CapabilityBoundingSet`, `ReadWritePaths = [cfg.mailDir "/var/lib/dovecot" "/run/dovecot2"]`, `ProtectHome = true`).

### 2. Edit `modules/services/gatus.nix`
- Add an `optionals (config.homelab.services.imap-archive.enable or false)` endpoint in `defaultEndpoints`:
  - `name = "IMAP Archive";`
  - `group = "Productivity";`
  - `url = "tls://127.0.0.1:993";` (or `"tls://imap.${caddyCfg.domain}:993"`)
  - `interval = "1m";`
  - `conditions = ["[CONNECTED] == true"];`

### 3. Edit `hosts/homelab/configuration.nix`
- Import `../../modules/services/imap-archive.nix`.
- Add `"imap.homelab.lan"` to `networking.hosts."127.0.0.1"`.
- Enable `homelab.services.imap-archive`:
  ```nix
  imap-archive = {
    enable = true;
    user = "johannes";
    tailscaleDomain = "homelab-1.taila115fc.ts.net";
    lanSubdomain = "imap";
    passwdFile = config.sops.secrets."dovecot/passwd".path;
    backup.passwordFile = config.sops.secrets."restic/homelab_mail_password".path;
  };
  ```
- Add SOPS secrets in `sops.secrets`:
  ```nix
  "dovecot/passwd" = {
    owner = "dovecot2";
    group = "dovecot2";
    mode = "0400";
  };
  "restic/homelab_mail_password" = {
    mode = "0400";
  };
  ```
  *(Execution session: verify which user/group Dovecot's `auth` worker reads `passwdFile` as.)*

---

## Pitfalls to Watch

- **Dovecot 2.3 vs 2.4:** `homelab` uses `system.stateVersion = "24.11"`, which makes `services.dovecot2.package` default to `pkgs.dovecot_2_3`. Always set `services.dovecot2.package = pkgs.dovecot;` explicitly and validate the rendered `dovecot.conf` with `doveconf -c <file> -n`.
- **Dovecot 2.4 syntax changes:** Settings like `ssl_server_cert_file`, `ssl_server_key_file`, `mail_driver`/`mail_path`, boolean `mail_plugins`, and `passdb passwd-file { passwd_file_path = ...; }` differ completely from Dovecot 2.3.
- **Unit name & upstream hardening:** The systemd unit is `dovecot.service` (not `dovecot2.service`). Do not blindly override upstream `NoNewPrivileges = false`, `RestrictSUIDSGID = false`, or `CapabilityBoundingSet` — Dovecot master spawns per-user workers dropping privileges to `vmail`/`dovenull`.
- **Exact Tailscale cert domain:** `homelab`'s Tailscale cert domain is **`homelab-1.taila115fc.ts.net`** (not `homelab.taila115fc.ts.net`).
- **Caddy internal cert lifetime:** Caddy `tls internal` leaf certs rotate roughly every 12 hours; `dovecot-sync-certs.timer` must run at least every 6 hours and reload Dovecot when updated.
- **Impermanence:** Both `/var/lib/vmail` and `/var/lib/dovecot` must be listed in `homelab.persistence.directories` so archived mail, FTS indexes, and synced TLS certs survive reboots.
- **No recursive `Z` tmpfiles rule on `/backups`:** Never walk cold SATA HDDs at boot.
- **`RequiresMountsFor = ["/backups"]`:** Required on `restic-backups-homelab-mail.service` because `/backups` is a `nofail` ZFS mount on `sata-pool`.
- **No `secrets/*.yaml` edits by agent:** Provide operator runbook commands instead of editing encrypted files directly.

---

## Verification Checklist (Execution Session)

```bash
nix run nixpkgs#alejandra -- .
nix flake check --no-build --all-systems
nix build .#checks.x86_64-linux.pre-commit-check --no-link
```

Also validate the generated Dovecot config with `doveconf -c <dovecot.conf-store-path> -n` before deploying `homelab`.

---

## Operator Runbook (Post-Implementation)

### Phase 1: Populate SOPS Secrets

1. Generate the IMAP archive password hash and the mail Restic repository encryption password (save both in KeePassXC / Vaultwarden, and save `MAIL_REPO_PW` on an offline recovery sheet):
   ```bash
   IMAP_HASH="$(nix shell nixpkgs#dovecot -c doveadm -O pw -s ARGON2ID)"
   MAIL_REPO_PW="$(openssl rand -base64 32)"
   printf 'PASSWD_LINE=johannes:%s\nMAIL_REPO_PW=%s\n' "$IMAP_HASH" "$MAIL_REPO_PW"
   ```
2. Edit `secrets/homelab.yaml` with `nix run nixpkgs#sops -- secrets/homelab.yaml` and add:
   ```yaml
   dovecot:
     passwd: |
       johannes:<paste IMAP_HASH>
   restic:
     # keep existing htpasswd and personal_laptop_password entries
     homelab_mail_password: <paste MAIL_REPO_PW>
   ```
3. Clear shell variables once saved:
   ```bash
   unset IMAP_HASH MAIL_REPO_PW
   ```

### Phase 2: Deploy `homelab` & Verify Everything

1. Deploy `homelab`:
   ```bash
   ./deploy.sh homelab
   ```
2. Verify both TLS SNI certificates over Tailscale:
   ```bash
   openssl s_client -connect homelab-1.taila115fc.ts.net:993 -servername homelab-1.taila115fc.ts.net </dev/null 2>/dev/null | openssl x509 -noout -issuer -subject -dates
   openssl s_client -connect imap.homelab.lan:993 -servername imap.homelab.lan </dev/null 2>/dev/null | openssl x509 -noout -issuer -subject -dates
   ```
   - `homelab-1.taila115fc.ts.net` should be issued by **Let's Encrypt**.
   - `imap.homelab.lan` should be issued by **Homelab Local CA**.
3. Verify IMAP login, `lazy_expunge`, and `fts_flatcurve` search:
   - Log in from Thunderbird with user `johannes` and your `IMAP_PW`.
   - Append/copy a test message, delete it, and on `homelab` verify it landed in `/var/lib/vmail/johannes/expunged/` (via `sudo doveadm mailbox list -u johannes` or `sudo ls`).
   - Run a body search to confirm `fts_flatcurve` indexes and returns matches.
4. Trigger and verify the local Restic mail backup on `homelab`:
   ```bash
   ssh johannes@100.98.72.36 'sudo systemctl start restic-backups-homelab-mail.service && sudo restic-homelab-mail snapshots'
   ```
   Test-restore a sample file to `/tmp/mail-restore-test`, verify it opens cleanly, then delete `/tmp/mail-restore-test`.
5. Confirm Gatus (`https://status.homelab.lan`) shows **IMAP Archive** green.

### Phase 3: Client Setup & Zero-Loss GMX FreeMail Cutover

Follow strictly in order (**Copy → Sync → Backup → Verify → Delete**):

1. **Add `Homelab Archive` on `personal-laptop` (Thunderbird):**
   - Incoming: IMAP, server `homelab-1.taila115fc.ts.net` (or `imap.homelab.lan`), port `993`, SSL/TLS, Normal password, user `johannes`.
   - Outgoing: reuse your existing GMX SMTP server (no SMTP server on `homelab`).
   - Never enable *Delete messages more than X days old*.
2. **Add `Homelab Archive` on your mobile phone (Thunderbird Mobile / K-9 Mail / Apple Mail):**
   - Same settings using **`homelab-1.taila115fc.ts.net:993`** (Let's Encrypt cert works out of the box with Tailscale enabled; zero custom CA needed).
3. **Copy first, don't move:**
   - Sort GMX folders (especially *Sent* and *Inbox*) by **Size** and **Date**.
   - **Copy** (not move) old/large emails into `Homelab Archive` (e.g., `Archive/2023`, `Archive/2024`).
4. **Verify two-way sync + backup:**
   - Confirm copied folders/emails appear on both `personal-laptop` and your phone (and open a sample attachment on each).
   - Run `restic-backups-homelab-mail.service` on `homelab` and confirm a new snapshot covers the archived messages.
5. **Only then delete from GMX:**
   - Delete verified messages from GMX, empty **Trash** (and clear **Spam**), and **Compact** GMX folders in Thunderbird.
   - Aim for **≤ 300–500 MB** used on GMX (hard FreeMail quota is 1 GB).
   - Set GMX **Aufbewahrungszeit** on **Trash** (e.g., `14 days`) and **Spam** (e.g., `30 days`); keep **Important / Keep** set to `Never`.
   - Downgrade to GMX FreeMail once comfortably under 500 MB.
