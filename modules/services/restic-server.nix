{
  config,
  lib,
  pkgs,
  mkHardenedService,
  mkHardeningOptions,
  ...
}: let
  cfg = config.homelab.services.restic-server;
  caddyEnabled = config.homelab.services.caddy.enable or false;
  caddyDomain = config.homelab.services.caddy.domain or "homelab.lan";

  pruneJobModule = lib.types.submodule {
    options = {
      repository = lib.mkOption {
        type = lib.types.str;
        description = "Filesystem path to the Restic repository to prune and verify.";
      };

      passwordFile = lib.mkOption {
        type = lib.types.path;
        description = "Runtime path to the file containing the Restic repository password.";
      };

      pruneOpts = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          "--keep-daily 14"
          "--keep-weekly 8"
          "--keep-monthly 24"
          "--keep-yearly 5"
        ];
        description = "Retention flags passed to restic forget --prune.";
      };

      readDataSubset = lib.mkOption {
        type = lib.types.str;
        default = "5%";
        description = "Subset argument passed to restic check --read-data-subset.";
      };

      onCalendar = lib.mkOption {
        type = lib.types.str;
        default = "Sun *-*-* 04:00:00";
        description = "Systemd OnCalendar schedule for the prune and check timer.";
      };
    };
  };
in {
  options.homelab.services.restic-server = {
    enable = lib.mkEnableOption "Restic REST backup server";

    port = lib.mkOption {
      type = lib.types.port;
      default = 8002;
      description = "Localhost port for the Restic REST server.";
    };

    subdomain = lib.mkOption {
      type = lib.types.str;
      default = "backup";
      description = "Subdomain prefix for Caddy reverse proxy.";
    };

    dataDir = lib.mkOption {
      type = lib.types.str;
      default = "/backups/restic";
      description = "Base directory where Restic repositories are stored.";
    };

    appendOnly = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Run rest-server in append-only mode to prevent client deletions.";
    };

    privateRepos = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Restrict each authenticated user to a matching subdirectory.";
    };

    htpasswdFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Runtime path to the .htpasswd file for HTTP Basic Auth.";
    };

    pruneJobs = lib.mkOption {
      type = lib.types.attrsOf pruneJobModule;
      default = {};
      description = "Server-side weekly prune and integrity check jobs.";
    };

    hardening = mkHardeningOptions {
      service = "Restic REST Server";
    };
  };

  config = lib.mkIf cfg.enable {
    services.restic.server = {
      enable = true;
      # No leading colon: upstream systemd socket activation asserts against it.
      listenAddress = "127.0.0.1:${toString cfg.port}";
      inherit (cfg) dataDir appendOnly privateRepos;
      htpasswd-file = cfg.htpasswdFile;
    };

    # Non-recursive rule so boot does not walk cold SATA HDDs.
    systemd.tmpfiles.rules = [
      "d ${cfg.dataDir} 0750 restic restic -"
    ];

    systemd.services =
      {
        restic-rest-server = {
          unitConfig.RequiresMountsFor = [cfg.dataDir];
          serviceConfig = lib.mkIf cfg.hardening.enable (mkHardenedService {
            inherit (cfg.hardening) allowJit;
            readWritePaths = [cfg.dataDir];
          });
        };
      }
      // lib.mapAttrs' (
        name: job:
          lib.nameValuePair "restic-prune-${name}" {
            description = "Prune and verify Restic repository ${name}";
            unitConfig.RequiresMountsFor = [cfg.dataDir];
            environment = {
              RESTIC_REPOSITORY = job.repository;
              RESTIC_PASSWORD_FILE = toString job.passwordFile;
              # users.users.restic.home is cfg.dataDir; point cache away from ReadWritePaths boundary.
              RESTIC_CACHE_DIR = "/var/cache/restic-prune-${name}";
            };
            script = ''
              set -euo pipefail
              if [ ! -f "$RESTIC_REPOSITORY/config" ]; then
                echo "Repository $RESTIC_REPOSITORY not initialized yet; skipping."
                exit 0
              fi
              ${pkgs.restic}/bin/restic forget --prune ${lib.concatStringsSep " " job.pruneOpts}
              ${pkgs.restic}/bin/restic check --read-data-subset=${lib.escapeShellArg job.readDataSubset}
            '';
            serviceConfig =
              {
                Type = "oneshot";
                User = "restic";
                Group = "restic";
                CacheDirectory = "restic-prune-${name}";
                CacheDirectoryMode = "0700";
              }
              // lib.optionalAttrs cfg.hardening.enable (mkHardenedService {
                inherit (cfg.hardening) allowJit;
                # Leading '-' prevents systemd 226/NAMESPACE failure before the repo directory exists.
                readWritePaths = ["-${job.repository}"];
              });
          }
      )
      cfg.pruneJobs;

    systemd.timers =
      lib.mapAttrs' (
        name: job:
          lib.nameValuePair "restic-prune-${name}" {
            description = "Weekly prune and integrity check for Restic repository ${name}";
            wantedBy = ["timers.target"];
            timerConfig = {
              OnCalendar = job.onCalendar;
              Persistent = true;
            };
          }
      )
      cfg.pruneJobs;

    # No Authelia SSO: Restic uses HTTP Basic Auth directly against rest-server's .htpasswd.
    services.caddy.virtualHosts."${cfg.subdomain}.${caddyDomain}" = lib.mkIf caddyEnabled {
      extraConfig = ''
        tls internal
        request_body {
          max_size 1GB
        }
        reverse_proxy 127.0.0.1:${toString cfg.port}
      '';
    };

    homelab.hardening.secretPaths =
      lib.optional (cfg.htpasswdFile != null) (toString cfg.htpasswdFile)
      ++ lib.mapAttrsToList (_: job: toString job.passwordFile) cfg.pruneJobs;
  };
}
