{
  config,
  lib,
  pkgs,
  pkgs-unstable,
  mkHardenedService,
  mkHardeningOptions,
  ...
}:
with lib; let
  cfg = config.homelab.services.grafana;
  textfileCollectorEnabled = cfg.prometheus.enable && cfg.exporters.node;
  textfileDir = "/run/node-exporter-textfile";

  mkThresholdAlert = {
    uid,
    title,
    summary,
    description,
    expr,
    threshold,
    forDuration ? "0s",
    severity ? "warning",
    service,
  }: {
    inherit uid title;
    for = forDuration;
    condition = "B";
    noDataState = "OK";
    execErrState = "Alerting";
    annotations = {
      inherit summary description;
    };
    labels = {
      inherit severity service;
    };
    data = [
      {
        refId = "A";
        datasourceUid = "prometheus";
        relativeTimeRange = {
          from = 300;
          to = 0;
        };
        model = {
          inherit expr;
          instant = true;
          refId = "A";
        };
      }
      {
        refId = "B";
        datasourceUid = "__expr__";
        relativeTimeRange = {
          from = 300;
          to = 0;
        };
        model = {
          type = "threshold";
          expression = "A";
          refId = "B";
          conditions = [
            {
              evaluator = {
                type = "gt";
                params = [threshold];
              };
              operator = {
                type = "and";
              };
              reducer = {
                type = "last";
                params = [];
              };
            }
          ];
        };
      }
    ];
  };

  agentDispatcherAlerts =
    optionals (
      (config.homelab.services.agentDispatcher.enable or false)
      && (config.homelab.services.agentDispatcher.monitoring.enable or false)
    ) [
      {
        orgId = 1;
        name = "agent-dispatcher-security";
        folder = "Security";
        interval = "1m";
        rules = [
          (mkThresholdAlert {
            uid = "agent-vm-kill-switch-triggered";
            title = "Agent orb kill-switch triggered";
            summary = "Automated agent orb kill-switch fired";
            description = "One or more agent orbs triggered host security containment (increase(agent_vm_kill_switch_triggers_total[5m]) > 0). Inspect kill-reasons and incident logs on homelab.";
            expr = "sum(increase(agent_vm_kill_switch_triggers_total[5m]))";
            threshold = 0;
            forDuration = "0s";
            severity = "critical";
            service = "agent-dispatcher";
          })
        ];
      }
    ];

  dealscoutRelayAlerts =
    optionals (
      (config.homelab.services.dealscout-relay.enable or false)
      && textfileCollectorEnabled
    ) [
      {
        orgId = 1;
        name = "dealscout-relay";
        folder = "Services";
        interval = "1m";
        rules = [
          (mkThresholdAlert {
            uid = "dealscout-relay-feed-failing";
            title = "DealScout relay feed failing";
            summary = "DealScout RSS relay feed {{ $labels.slug }} has 3+ consecutive failures";
            description = "Feed {{ $labels.slug }} has failed 3 or more consecutive checks or ingests. Inspect journald logs for dealscout-relay.service.";
            expr = "dealscout_relay_feed_consecutive_failures";
            threshold = 2;
            forDuration = "15m";
            service = "dealscout-relay";
          })
          (mkThresholdAlert {
            uid = "dealscout-relay-feed-blocked";
            title = "DealScout relay feed blocked (403/429)";
            summary = "DealScout RSS relay feed {{ $labels.slug }} is returning 403 or 429";
            description = "Upstream returned HTTP 403 or 429 for feed {{ $labels.slug }} and it remains in backoff or blocked. Inspect journald logs for dealscout-relay.service.";
            expr = "(dealscout_relay_feed_last_http_status == bool 403) + (dealscout_relay_feed_last_http_status == bool 429)";
            threshold = 0;
            forDuration = "15m";
            service = "dealscout-relay";
          })
        ];
      }
    ];

  alertRuleGroups = agentDispatcherAlerts ++ dealscoutRelayAlerts;
in {
  options.homelab.services.grafana = {
    enable = mkEnableOption "Grafana monitoring stack with Prometheus and Loki";

    port = mkOption {
      type = types.port;
      default = 3000;
      description = "Port for Grafana web interface";
    };

    subdomain = mkOption {
      type = types.str;
      default = "grafana";
      description = "Subdomain prefix for Caddy reverse proxy";
    };

    dataDir = mkOption {
      type = types.str;
      default = "/var/lib/grafana";
      description = "Path to store Grafana data";
    };

    prometheus = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable Prometheus metrics collection";
      };

      port = mkOption {
        type = types.port;
        default = 9090;
        description = "Port for Prometheus web interface";
      };

      retentionTime = mkOption {
        type = types.str;
        default = "365d";
        description = "How long to retain metrics";
      };
    };

    loki = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable Loki log aggregation";
      };

      port = mkOption {
        type = types.port;
        default = 3100;
        description = "Port for Loki";
      };
    };

    exporters = {
      node = mkOption {
        type = types.bool;
        default = true;
        description = "Enable node exporter for system metrics";
      };

      systemd = mkOption {
        type = types.bool;
        default = true;
        description = "Enable systemd exporter for service metrics";
      };

      zfs = mkOption {
        type = types.bool;
        default = true;
        description = "Enable ZFS exporter for ZFS pool metrics";
      };
    };

    hardening = mkHardeningOptions {service = "Grafana, Prometheus, and Loki";};
  };

  config = mkIf cfg.enable {
    # Grafana
    services.grafana = {
      enable = true;
      package = pkgs-unstable.grafana;

      settings = {
        server = {
          http_addr = "127.0.0.1";
          http_port = cfg.port;
          domain = "${cfg.subdomain}.${config.homelab.services.caddy.domain}";
          root_url = "https://${cfg.subdomain}.${config.homelab.services.caddy.domain}";
        };

        analytics = {
          reporting_enabled = false;
          check_for_updates = false;
        };

        security = {
          admin_user = "admin";
          admin_password = "$__file{/persist/secrets/grafana/admin-password}";
          secret_key = "$__file{/persist/secrets/grafana/secret-key}";
        };

        # OIDC authentication via Authelia
        "auth.generic_oauth" = mkIf (config.homelab.services.authelia.enable or false) {
          enabled = true;
          name = "Authelia";
          allow_sign_up = true;
          auto_login = false;
          client_id = "grafana";
          client_secret = "$__file{/persist/secrets/grafana/oidc-client-secret}";
          scopes = "openid profile email groups";
          auth_url = "https://auth.${config.homelab.services.caddy.domain}/api/oidc/authorization";
          token_url = "https://auth.${config.homelab.services.caddy.domain}/api/oidc/token";
          api_url = "https://auth.${config.homelab.services.caddy.domain}/api/oidc/userinfo";
          login_attribute_path = "email";
          groups_attribute_path = "groups";
          name_attribute_path = "name";
          email_attribute_path = "email";
          use_pkce = true;
          role_attribute_path = "contains(groups[*], 'admins') && 'Admin' || 'Viewer'";
          skip_org_role_sync = false;
          use_refresh_token = true;
        };
      };

      provision = {
        enable = true;

        datasources.settings.datasources = [
          (mkIf cfg.prometheus.enable {
            name = "Prometheus";
            uid = "prometheus";
            type = "prometheus";
            access = "proxy";
            url = "http://127.0.0.1:${toString cfg.prometheus.port}";
            isDefault = true;
            jsonData = {
              timeInterval = "15s";
            };
          })
          (mkIf cfg.loki.enable {
            name = "Loki";
            type = "loki";
            access = "proxy";
            url = "http://127.0.0.1:${toString cfg.loki.port}";
          })
        ];

        dashboards.settings.providers = [
          {
            name = "default";
            options.path = "/var/lib/grafana/dashboards";
          }
        ];

        alerting.rules.settings = mkIf (cfg.prometheus.enable && alertRuleGroups != []) {
          apiVersion = 1;
          groups = alertRuleGroups;
        };
      };
    };

    # Prometheus
    services.prometheus = mkIf cfg.prometheus.enable {
      enable = true;
      listenAddress = "127.0.0.1";
      inherit (cfg.prometheus) port retentionTime;

      globalConfig = {
        scrape_interval = "15s";
        evaluation_interval = "15s";
      };

      scrapeConfigs = [
        # Prometheus itself
        {
          job_name = "prometheus";
          static_configs = [
            {
              targets = ["127.0.0.1:${toString cfg.prometheus.port}"];
            }
          ];
        }

        # Node exporter (system metrics)
        (mkIf cfg.exporters.node {
          job_name = "node";
          static_configs = [
            {
              targets = ["127.0.0.1:${toString config.services.prometheus.exporters.node.port}"];
            }
          ];
        })

        # Systemd exporter
        (mkIf cfg.exporters.systemd {
          job_name = "systemd";
          static_configs = [
            {
              targets = ["127.0.0.1:${toString config.services.prometheus.exporters.systemd.port}"];
            }
          ];
        })

        # ZFS exporter
        (mkIf cfg.exporters.zfs {
          job_name = "zfs";
          static_configs = [
            {
              targets = ["127.0.0.1:${toString config.services.prometheus.exporters.zfs.port}"];
            }
          ];
        })

        # Agent orb dispatcher security & egress metrics
        (mkIf ((config.homelab.services.agentDispatcher.enable or false) && (config.homelab.services.agentDispatcher.monitoring.enable or false)) {
          job_name = "agent-dispatcher";
          static_configs = [
            {
              targets = ["127.0.0.1:${toString config.homelab.services.agentDispatcher.monitoring.metricsPort}"];
            }
          ];
        })
      ];

      # Prometheus exporters
      exporters = {
        node = mkIf cfg.exporters.node {
          enable = true;
          listenAddress = "127.0.0.1";
          enabledCollectors =
            [
              "systemd"
              "processes"
              "cpu"
              "diskstats"
              "filesystem"
              "loadavg"
              "meminfo"
              "netdev"
              "stat"
              "time"
              "uname"
            ]
            ++ optional textfileCollectorEnabled "textfile";
          extraFlags = optional textfileCollectorEnabled "--collector.textfile.directory=${textfileDir}";
        };

        systemd = mkIf cfg.exporters.systemd {
          enable = true;
          listenAddress = "127.0.0.1";
        };

        zfs = mkIf cfg.exporters.zfs {
          enable = true;
          listenAddress = "127.0.0.1";
        };
      };
    };

    # Loki log aggregation
    services.loki = mkIf cfg.loki.enable {
      enable = true;
      configuration = {
        server = {
          http_listen_address = "127.0.0.1";
          http_listen_port = cfg.loki.port;
          grpc_listen_address = "127.0.0.1";
        };
        auth_enabled = false;

        ingester = {
          lifecycler = {
            address = "127.0.0.1";
            ring = {
              kvstore = {
                store = "inmemory";
              };
              replication_factor = 1;
            };
          };
          chunk_idle_period = "1h";
          max_chunk_age = "1h";
          chunk_target_size = 999999;
          chunk_retain_period = "30s";
        };

        schema_config = {
          configs = [
            {
              from = "2024-01-01";
              store = "tsdb";
              object_store = "filesystem";
              schema = "v13";
              index = {
                prefix = "index_";
                period = "24h";
              };
            }
          ];
        };

        storage_config = {
          tsdb_shipper = {
            active_index_directory = "/var/lib/loki/tsdb-index";
            cache_location = "/var/lib/loki/tsdb-cache";
          };
          filesystem = {
            directory = "/var/lib/loki/chunks";
          };
        };

        limits_config = {
          reject_old_samples = true;
          reject_old_samples_max_age = "168h";
          allow_structured_metadata = false;
        };

        table_manager = {
          retention_deletes_enabled = false;
          retention_period = "0s";
        };

        compactor = {
          working_directory = "/var/lib/loki";
          compactor_ring = {
            kvstore = {
              store = "inmemory";
            };
          };
        };
      };
    };

    # Grafana Alloy log collector (replaces promtail, which reached end-of-life)
    services.alloy = mkIf cfg.loki.enable {
      enable = true;
      extraFlags = ["--server.http.listen-addr=127.0.0.1:12345"];
      configPath = pkgs.writeText "alloy-config.alloy" ''
        loki.write "loki" {
          endpoint {
            url = "http://127.0.0.1:${toString cfg.loki.port}/loki/api/v1/push"
          }
        }

        loki.source.journal "journal" {
          max_age    = "12h"
          labels     = {job = "systemd-journal", host = "${config.networking.hostName}"}
          forward_to = [loki.write.loki.receiver]
        }

        local.file_match "caddy" {
          path_targets = [{
            __path__ = "/var/log/caddy/*.log",
            job      = "caddy",
            host     = "${config.networking.hostName}",
          }]
        }

        loki.source.file "caddy" {
          targets    = local.file_match.caddy.targets
          forward_to = [loki.write.loki.receiver]
        }
      '';
    };

    # Shared group for services writing Prometheus node_exporter textfile metrics
    users.groups.node-exporter-textfile = mkIf textfileCollectorEnabled {};

    # Create directories for Grafana (and node_exporter textfile collector dir under /run)
    systemd.tmpfiles.rules =
      [
        "d ${cfg.dataDir} 0750 grafana grafana -"
        "d ${cfg.dataDir}/dashboards 0750 grafana grafana -"
        "d /persist/secrets/grafana 0700 grafana grafana -"
      ]
      ++ optional textfileCollectorEnabled "d ${textfileDir} 2775 root node-exporter-textfile -";

    # Create Grafana secrets if they don't exist
    systemd.services.grafana-generate-secrets = {
      description = "Generate Grafana secrets if they don't exist";
      wantedBy = ["multi-user.target"];
      before = ["grafana.service"];

      script = ''
        SECRETS_DIR="/persist/secrets/grafana"
        mkdir -p "$SECRETS_DIR"
        chmod 700 "$SECRETS_DIR"

        # Generate admin password
        if [ ! -f "$SECRETS_DIR/admin-password" ]; then
          ${pkgs.openssl}/bin/openssl rand -base64 32 > "$SECRETS_DIR/admin-password"
          chmod 600 "$SECRETS_DIR/admin-password"
        fi

        # Generate secret_key — preserves the old Grafana default so existing
        # encrypted DB values remain readable after the 26.05 upgrade.
        if [ ! -f "$SECRETS_DIR/secret-key" ]; then
          echo "SW2YcwTIb9zpOOhoPsMm" > "$SECRETS_DIR/secret-key"
          chmod 600 "$SECRETS_DIR/secret-key"
        fi

        # Generate OIDC client secret (only used when Authelia is active)
        if [ ! -f "$SECRETS_DIR/oidc-client-secret" ]; then
          echo "insecure_secret" > "$SECRETS_DIR/oidc-client-secret"
          chmod 600 "$SECRETS_DIR/oidc-client-secret"
        fi

        chown -R grafana:grafana "$SECRETS_DIR"
      '';

      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
    };

    # Register persistent state directories and runtime secret paths
    homelab.persistence.directories =
      [cfg.dataDir]
      ++ optional cfg.prometheus.enable "/var/lib/prometheus2"
      ++ optional cfg.loki.enable "/var/lib/loki";

    homelab.hardening.secretPaths = [
      "/persist/secrets/grafana/admin-password"
      "/persist/secrets/grafana/secret-key"
      "/persist/secrets/grafana/oidc-client-secret"
    ];

    # Systemd confinement
    systemd.services.grafana.serviceConfig = mkIf cfg.hardening.enable (mkHardenedService {
      inherit (cfg.hardening) allowJit;
      readWritePaths = [cfg.dataDir "/persist/secrets/grafana"];
    });

    systemd.services.prometheus.serviceConfig = mkIf (cfg.hardening.enable && cfg.prometheus.enable) (mkHardenedService {
      inherit (cfg.hardening) allowJit;
      readWritePaths = ["/var/lib/prometheus2"];
    });

    systemd.services.loki.serviceConfig = mkIf (cfg.hardening.enable && cfg.loki.enable) (mkHardenedService {
      inherit (cfg.hardening) allowJit;
      readWritePaths = ["/var/lib/loki"];
    });

    systemd.services.alloy.serviceConfig = mkIf (cfg.hardening.enable && cfg.loki.enable) (mkHardenedService {
      # Alloy uses wasilibs/go-re2 via wazero's wazevo JIT compiler (mmapExecutable)
      allowJit = true;
    });

    # Self-register in Caddy reverse proxy
    services.caddy.virtualHosts."${cfg.subdomain}.${config.homelab.services.caddy.domain}" = mkIf config.homelab.services.caddy.enable {
      extraConfig = ''
        tls internal
        reverse_proxy 127.0.0.1:${toString cfg.port}
      '';
    };

    # System packages for debugging
    environment.systemPackages = with pkgs;
      [
        prometheus
        grafana
      ]
      ++ optionals cfg.loki.enable [
        grafana-loki
      ];
  };
}
