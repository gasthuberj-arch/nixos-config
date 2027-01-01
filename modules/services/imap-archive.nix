{
  config,
  lib,
  pkgs,
  mkHardenedService,
  mkHardeningOptions,
  ...
}: let
  cfg = config.homelab.services.imap-archive;
  caddyEnabled = config.homelab.services.caddy.enable or false;
  caddyDomain = config.homelab.services.caddy.domain or "homelab.lan";
  lanFqdn = "${cfg.lanSubdomain}.${caddyDomain}";
  certDir = "/var/lib/dovecot/certs";
  defaultCert =
    if cfg.tailscaleDomain != null
    then "${certDir}/ts.crt"
    else "${certDir}/lan.crt";
  defaultKey =
    if cfg.tailscaleDomain != null
    then "${certDir}/ts.key"
    else "${certDir}/lan.key";
  backupParentDir = builtins.dirOf cfg.backup.repository;

  syncCertsScript = pkgs.writeShellApplication {
    name = "dovecot-sync-certs";
    runtimeInputs =
      [
        pkgs.coreutils
        pkgs.diffutils
        pkgs.dovecot
        pkgs.systemd
      ]
      ++ lib.optional (cfg.tailscaleDomain != null) pkgs.tailscale
      ++ lib.optional caddyEnabled pkgs.curl;
    text = ''
      set -euo pipefail

      cert_dir=${lib.escapeShellArg certDir}
      tmp_dir="$(mktemp -d)"
      trap 'rm -rf "$tmp_dir"' EXIT
      changed=0

      install -d -m 0750 -o root -g dovecot2 "$cert_dir"

      sync_file() {
        local src="$1"
        local dst="$2"
        if [ ! -f "$dst" ] || ! cmp -s "$src" "$dst"; then
          install -m 0640 -o root -g dovecot2 "$src" "$dst.tmp"
          mv -f "$dst.tmp" "$dst"
          changed=1
        fi
      }

      ${lib.optionalString (cfg.tailscaleDomain != null) ''
        ts_domain=${lib.escapeShellArg cfg.tailscaleDomain}
        if tailscale cert --cert-file "$tmp_dir/ts.crt" --key-file "$tmp_dir/ts.key" "$ts_domain"; then
          sync_file "$tmp_dir/ts.crt" "$cert_dir/ts.crt"
          sync_file "$tmp_dir/ts.key" "$cert_dir/ts.key"
        elif [ -f "$cert_dir/ts.crt" ] && [ -f "$cert_dir/ts.key" ]; then
          echo "Warning: tailscale cert failed for $ts_domain; keeping persisted certs." >&2
        else
          echo "Error: tailscale cert failed for $ts_domain and no persisted certs exist." >&2
          exit 1
        fi
      ''}

      ${lib.optionalString caddyEnabled ''
        lan_fqdn=${lib.escapeShellArg lanFqdn}
        caddy_cert="/var/lib/caddy/data/certificates/local/$lan_fqdn/$lan_fqdn.crt"
        caddy_key="/var/lib/caddy/data/certificates/local/$lan_fqdn/$lan_fqdn.key"

        if [ ! -f "$caddy_cert" ] || [ ! -f "$caddy_key" ]; then
          for _ in $(seq 1 10); do
            curl -sk --max-time 10 --resolve "$lan_fqdn:443:127.0.0.1" "https://$lan_fqdn/" >/dev/null || true
            if [ -f "$caddy_cert" ] && [ -f "$caddy_key" ]; then
              break
            fi
            sleep 2
          done
        fi

        if [ -f "$caddy_cert" ] && [ -f "$caddy_key" ]; then
          sync_file "$caddy_cert" "$cert_dir/lan.crt"
          sync_file "$caddy_key" "$cert_dir/lan.key"
        elif [ -f "$cert_dir/lan.crt" ] && [ -f "$cert_dir/lan.key" ]; then
          echo "Warning: Caddy cert missing for $lan_fqdn; keeping persisted certs." >&2
        else
          echo "Error: Caddy cert missing for $lan_fqdn and no persisted certs exist." >&2
          exit 1
        fi
      ''}

      if [ "$changed" -eq 1 ] && systemctl is-active --quiet dovecot.service; then
        doveadm reload
      fi
    '';
  };

  expungePurgeScript = pkgs.writeShellApplication {
    name = "dovecot-expunge-purge";
    runtimeInputs = [pkgs.dovecot];
    text = ''
      set -euo pipefail

      user=${lib.escapeShellArg cfg.user}
      days=${lib.escapeShellArg (toString cfg.expungeRetentionDays)}

      if doveadm mailbox status -u "$user" messages '.EXPUNGED/EXPUNGED' >/dev/null 2>&1; then
        doveadm expunge -u "$user" mailbox '.EXPUNGED/EXPUNGED' savedbefore "''${days}d"
      fi
    '';
  };
in {
  options.homelab.services.imap-archive = {
    enable = lib.mkEnableOption "Dovecot 2.4 IMAPS email archive";

    user = lib.mkOption {
      type = lib.types.str;
      default = "johannes";
      description = "Virtual IMAP archive username.";
    };

    mailDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/vmail";
      description = "Root directory for virtual Maildir storage and FTS indexes.";
    };

    passwdFile = lib.mkOption {
      type = lib.types.path;
      description = "Runtime path to the Dovecot passwd-file containing hashed archive credentials.";
    };

    tailscaleDomain = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional Tailscale MagicDNS domain for Let's Encrypt TLS certificate provisioning.";
    };

    lanSubdomain = lib.mkOption {
      type = lib.types.str;
      default = "imap";
      description = "Subdomain prefix under the Caddy domain for LAN SNI TLS certificates.";
    };

    expungeRetentionDays = lib.mkOption {
      type = lib.types.int;
      default = 90;
      description = "Days to retain expunged messages in the hidden .EXPUNGED namespace before purging.";
    };

    enableFts = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Enable Dovecot 2.4 built-in fts_flatcurve full-text search indexing.";
    };

    backup = lib.mkOption {
      default = {};
      description = "Local Restic backup configuration for the email archive.";
      type = lib.types.submodule {
        options = {
          enable = lib.mkOption {
            type = lib.types.bool;
            default = true;
            description = "Enable daily local Restic backup of mailDir.";
          };

          repository = lib.mkOption {
            type = lib.types.str;
            default = "/backups/restic/homelab-mail";
            description = "Local filesystem path for the mail archive Restic repository.";
          };

          passwordFile = lib.mkOption {
            type = lib.types.nullOr lib.types.path;
            default = null;
            description = "Runtime path to the file containing the Restic repository encryption password.";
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

          timerConfig = lib.mkOption {
            type = lib.types.attrs;
            default = {
              OnCalendar = "*-*-* 03:30:00";
              Persistent = true;
            };
            description = "Systemd timerConfig for periodic mail archive backups.";
          };
        };
      };
    };

    hardening = mkHardeningOptions {
      service = "Dovecot IMAP Archive";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.backup.enable -> cfg.backup.passwordFile != null;
        message = "homelab.services.imap-archive.backup.passwordFile must be set when backup is enabled.";
      }
      {
        assertion = cfg.tailscaleDomain != null || caddyEnabled;
        message = "homelab.services.imap-archive requires either tailscaleDomain or homelab.services.caddy.enable for IMAPS TLS certificates.";
      }
    ];

    services.dovecot2 = {
      enable = true;
      # homelab uses system.stateVersion = "24.11", which otherwise defaults to dovecot_2_3.
      package = pkgs.dovecot;
      enablePAM = false;
      createMailUser = true;
      settings =
        {
          dovecot_config_version = "2.4.1";
          dovecot_storage_version = "2.4.1";
          protocols = ["imap"];
          mail_driver = "maildir";
          mail_home = "${cfg.mailDir}/%{user}";
          mail_path = "${cfg.mailDir}/%{user}/Maildir";
          mail_uid = "vmail";
          mail_gid = "vmail";
          ssl = "required";
          auth_allow_cleartext = false;
          ssl_server_cert_file = defaultCert;
          ssl_server_key_file = defaultKey;
          "service imap-login" = {
            "inet_listener imap".port = 0;
            "inet_listener imaps" = {
              port = 993;
              ssl = true;
            };
          };
          "passdb passwd-file" = {
            passwd_file_path = toString cfg.passwdFile;
          };
          "userdb static" = {
            fields = {
              uid = "vmail";
              gid = "vmail";
            };
          };
          mail_plugins =
            {
              lazy_expunge = true;
            }
            // lib.optionalAttrs cfg.enableFts {
              fts = true;
              fts_flatcurve = true;
            };
          lazy_expunge_mailbox = ".EXPUNGED/EXPUNGED";
          lazy_expunge_only_last_instance = true;
          "namespace inbox" = {
            inbox = true;
            separator = "/";
            "mailbox Archive" = {
              auto = "subscribe";
              special_use = "\\Archive";
            };
            "mailbox Drafts" = {
              auto = "subscribe";
              special_use = "\\Drafts";
            };
            "mailbox Sent" = {
              auto = "subscribe";
              special_use = "\\Sent";
            };
            "mailbox Trash" = {
              auto = "subscribe";
              special_use = "\\Trash";
            };
            "mailbox Junk" = {
              auto = "subscribe";
              special_use = "\\Junk";
            };
          };
          "namespace expunged" =
            {
              prefix = ".EXPUNGED/";
              separator = "/";
              hidden = true;
              list = false;
              subscriptions = false;
              mail_driver = "maildir";
              mail_path = "${cfg.mailDir}/%{user}/expunged";
              lazy_expunge_mailbox = "";
            }
            // lib.optionalAttrs cfg.enableFts {
              fts_autoindex = false;
            };
        }
        // lib.optionalAttrs (caddyEnabled && cfg.tailscaleDomain != null) {
          "local_name ${lanFqdn}" = {
            ssl_server_cert_file = "${certDir}/lan.crt";
            ssl_server_key_file = "${certDir}/lan.key";
          };
        }
        // lib.optionalAttrs cfg.enableFts {
          fts_autoindex = true;
          fts_flatcurve_substring_search = true;
          "fts flatcurve" = {};
          "language en" = {
            language_default = true;
            language_tokenizers = ["generic" "email-address"];
            language_filters = ["lowercase" "snowball" "english-possessive" "stopwords"];
          };
          "language de" = {
            language_tokenizers = ["generic" "email-address"];
            language_filters = ["lowercase" "snowball" "stopwords"];
          };
        };
    };

    # Minimal virtual host so Caddy issues and renews the internal LAN certificate.
    homelab.services.caddy.routes.imap = {
      subdomain = cfg.lanSubdomain;
      upstream = null;
      extraConfig = "respond 404";
      dashboard.enable = false;
      healthCheck = {
        name = "IMAP Archive";
        group = "Productivity";
        url = "tls://${cfg.lanSubdomain}.${caddyDomain}:993";
        conditions = ["[CONNECTED] == true"];
        order = 110;
      };
    };

    # Non-recursive rules only (never walk /backups or large Maildir trees at boot).
    systemd.tmpfiles.rules = [
      "d ${cfg.mailDir} 0750 vmail vmail -"
      "d /var/lib/dovecot 0755 root root -"
      "d ${certDir} 0750 root dovecot2 -"
    ];

    systemd.services = {
      dovecot-sync-certs = {
        description = "Sync Tailscale and Caddy TLS certificates for Dovecot";
        wantedBy = ["multi-user.target"];
        before = ["dovecot.service"];
        after =
          ["network-online.target"]
          ++ lib.optional (cfg.tailscaleDomain != null) "tailscaled.service"
          ++ lib.optional caddyEnabled "caddy.service";
        wants =
          ["network-online.target"]
          ++ lib.optional (cfg.tailscaleDomain != null) "tailscaled.service"
          ++ lib.optional caddyEnabled "caddy.service";
        serviceConfig =
          {
            Type = "oneshot";
            ExecStart = lib.getExe syncCertsScript;
          }
          // lib.optionalAttrs cfg.hardening.enable (mkHardenedService {
            inherit (cfg.hardening) allowJit;
            readWritePaths = ["/var/lib/dovecot"];
          });
      };

      dovecot = {
        after = ["dovecot-sync-certs.service"];
        wants = ["dovecot-sync-certs.service"];
        serviceConfig = lib.mkIf cfg.hardening.enable (mkHardenedService {
          inherit (cfg.hardening) allowJit;
          readWritePaths = [
            cfg.mailDir
            "/var/lib/dovecot"
            "/run/dovecot2"
          ];
          # Upstream dovecot.nix sets ProtectHome = mkDefault false and ProtectSystem = "full";
          # preserve upstream NoNewPrivileges = false / RestrictSUIDSGID = false / CapabilityBoundingSet.
          extraConfig = {
            ProtectHome = true;
            ProtectSystem = lib.mkForce "strict";
          };
        });
      };

      dovecot-expunge-purge = {
        description = "Purge expired messages from Dovecot lazy_expunge namespace";
        after = ["dovecot.service"];
        requires = ["dovecot.service"];
        serviceConfig =
          {
            Type = "oneshot";
            ExecStart = lib.getExe expungePurgeScript;
          }
          // lib.optionalAttrs cfg.hardening.enable (mkHardenedService {
            inherit (cfg.hardening) allowJit;
            readWritePaths = [
              cfg.mailDir
              "/var/lib/dovecot"
              "/run/dovecot2"
            ];
            extraConfig = {
              NoNewPrivileges = false;
              RestrictSUIDSGID = false;
            };
          });
      };

      restic-backups-homelab-mail = lib.mkIf cfg.backup.enable {
        unitConfig.RequiresMountsFor = [backupParentDir];
        serviceConfig = lib.mkIf cfg.hardening.enable (mkHardenedService {
          inherit (cfg.hardening) allowJit;
          # Leading '-' prevents systemd 226/NAMESPACE failure before initial repo creation.
          readWritePaths = [
            "-${cfg.backup.repository}"
            "-${backupParentDir}"
          ];
        });
      };
    };

    systemd.timers = {
      dovecot-sync-certs = {
        description = "Periodically sync TLS certificates for Dovecot";
        wantedBy = ["timers.target"];
        timerConfig = {
          OnBootSec = "2min";
          OnUnitActiveSec = "6h";
          Persistent = true;
        };
      };

      dovecot-expunge-purge = {
        description = "Weekly purge of expired messages in Dovecot .EXPUNGED namespace";
        wantedBy = ["timers.target"];
        timerConfig = {
          OnCalendar = "Sun *-*-* 03:00:00";
          Persistent = true;
        };
      };
    };

    services.restic.backups.homelab-mail = lib.mkIf cfg.backup.enable {
      inherit (cfg.backup) repository pruneOpts timerConfig;
      passwordFile = toString cfg.backup.passwordFile;
      paths = [cfg.mailDir];
      initialize = true;
      checkOpts = ["--read-data-subset=${cfg.backup.readDataSubset}"];
    };

    homelab.persistence.directories = [
      cfg.mailDir
      "/var/lib/dovecot"
    ];

    homelab.hardening.secretPaths =
      [(toString cfg.passwdFile)]
      ++ lib.optional (cfg.backup.enable && cfg.backup.passwordFile != null) (toString cfg.backup.passwordFile);
  };
}
