{
  config,
  lib,
  pkgs,
  mkHardenedService,
  mkHardeningOptions,
  ...
}: let
  cfg = config.homelab.services.restic-backup;
  defaultStatusDir = "/var/lib/restic-backup-status";
  statusFile = "${cfg.statusDir}/${cfg.name}.last-success";
  serviceName = "restic-backups-${cfg.name}";

  recordBackupSuccess = pkgs.writeShellApplication {
    name = "restic-record-backup-success-${cfg.name}";
    runtimeInputs = [pkgs.coreutils];
    text = ''
      mkdir -p ${lib.escapeShellArg cfg.statusDir}
      tmp="$(mktemp ${lib.escapeShellArg "${cfg.statusDir}/.${cfg.name}.last-success.XXXXXX"})"
      date +%s > "$tmp"
      chmod 0644 "$tmp"
      mv -f "$tmp" ${lib.escapeShellArg statusFile}
    '';
  };

  backupNow = pkgs.writeShellApplication {
    name = "backup-now";
    # Omit pkgs.sudo: NixOS setuid sudo comes from /run/wrappers/bin/sudo on PATH.
    runtimeInputs = [pkgs.systemd pkgs.coreutils];
    text = ''
      unit=${lib.escapeShellArg "${serviceName}.service"}
      status_file=${lib.escapeShellArg statusFile}

      echo "Starting $unit..."
      sudo systemctl start "$unit"
      systemctl status "$unit" --no-pager -n 15 || true

      if [ -r "$status_file" ]; then
        ts="$(tr -d '[:space:]' < "$status_file")"
        if [[ "$ts" =~ ^[0-9]+$ ]]; then
          echo "Last recorded success: $(date -d "@$ts" '+%Y-%m-%d %H:%M:%S %Z')"
        fi
      fi
    '';
  };
in {
  options.homelab.services.restic-backup = {
    enable = lib.mkEnableOption "Automated Restic client backups";

    name = lib.mkOption {
      type = lib.types.str;
      default = "homelab";
      description = "Backup job name (creates restic-backups-<name>.service and restic-<name> CLI wrapper).";
    };

    repository = lib.mkOption {
      type = lib.types.str;
      description = "Restic repository URL or path.";
    };

    passwordFile = lib.mkOption {
      type = lib.types.path;
      description = "Runtime path to the file containing the Restic repository encryption password.";
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional runtime EnvironmentFile holding RESTIC_REST_USERNAME and RESTIC_REST_PASSWORD.";
    };

    paths = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      description = "List of paths to include in the backup.";
    };

    exclude = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "**/.cache"
        "**/node_modules"
        "**/target"
        "**/.venv"
        "**/__pycache__"
        "*.iso"
        "*.qcow2"
        "/home/*/.local/share/Trash"
        "/home/*/.local/share/Steam"
        "/home/*/Games"
        "/home/*/.local/share/umu"
        "/home/*/.config/heroic/tools"
        "/home/*/.config/heroic/Cache"
        "/home/*/.config/heroic/Code Cache"
        "/home/*/.config/heroic/GPUCache"
        "/home/*/.local/share/containers"
        "/home/*/.local/share/mise"
        "/home/*/.cargo/registry"
        "/home/*/.cargo/git"
        "/home/*/.rustup"
        "/home/*/.npm"
        "/home/*/.pnpm-store"
        "/home/*/.thunderbird/*/cache2"
        "/home/*/.thunderbird/*/startupCache"
        "/home/*/.config/Code/Cache*"
        "/home/*/.config/Code/CachedData"
        "/home/*/.config/google-chrome/*/Cache*"
        "/home/*/.config/mozilla/firefox/*/cache2"
        "/home/*/.mozilla/firefox/*/cache2"
      ];
      description = "Exclude patterns passed to restic backup.";
    };

    extraBackupArgs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "--exclude-caches"
        "--one-file-system"
        "--compression=auto"
      ];
      description = "Extra arguments passed to restic backup.";
    };

    timerConfig = lib.mkOption {
      type = lib.types.attrs;
      default = {
        OnCalendar = "daily";
        Persistent = true;
        RandomizedDelaySec = "15m";
      };
      description = "Systemd timerConfig for periodic backup runs.";
    };

    healthCheckUrl = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional URL probed via ExecCondition before starting the backup.";
    };

    statusDir = lib.mkOption {
      type = lib.types.str;
      default = defaultStatusDir;
      description = "World-readable directory storing <name>.last-success epoch timestamp files.";
    };

    hardening = mkHardeningOptions {
      service = "Restic Backup";
    };
  };

  config = lib.mkIf cfg.enable {
    services.restic.backups.${cfg.name} = {
      initialize = true;
      # Server runs in append-only mode and forbids client-side pruning.
      pruneOpts = [];
      inherit (cfg) repository paths exclude extraBackupArgs timerConfig;
      passwordFile = toString cfg.passwordFile;
      environmentFile =
        if cfg.environmentFile != null
        then toString cfg.environmentFile
        else null;
    };

    systemd.services.${serviceName} = {
      after = [
        "network-online.target"
        "tailscaled.service"
      ];
      wants = ["network-online.target"];
      serviceConfig =
        {
          ExecStartPost = lib.getExe recordBackupSuccess;
        }
        // lib.optionalAttrs (cfg.statusDir == defaultStatusDir) {
          StateDirectory = "restic-backup-status";
          StateDirectoryMode = "0755";
        }
        // lib.optionalAttrs (cfg.healthCheckUrl != null) {
          # Omit -f so HTTP 401 (Basic Auth required) counts as reachable;
          # offline/DNS/TLS errors exit 1..254 and skip cleanly without failing the unit.
          ExecCondition = "${pkgs.curl}/bin/curl --silent --show-error --max-time 10 --output /dev/null ${lib.escapeShellArg cfg.healthCheckUrl}";
        }
        // lib.optionalAttrs cfg.hardening.enable (mkHardenedService {
          inherit (cfg.hardening) allowJit;
          readWritePaths = lib.optional (cfg.statusDir != defaultStatusDir) cfg.statusDir;
          # Override mkHardenedService's ProtectHome = true so /home/* can be read.
          extraConfig = {
            ProtectHome = "read-only";
          };
        });
    };

    environment.systemPackages = [backupNow];

    homelab.hardening.secretPaths =
      [(toString cfg.passwordFile)]
      ++ lib.optional (cfg.environmentFile != null) (toString cfg.environmentFile);
  };
}
