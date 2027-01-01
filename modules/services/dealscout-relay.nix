{
  config,
  lib,
  pkgs,
  mkHardenedService,
  ...
}: let
  cfg = config.homelab.services.dealscout-relay;
  textfile = config.homelab.services.grafana.prometheus.textfileCollector;
  metricsEnabled = textfile.enable;

  configFile = pkgs.writeText "dealscout-relay-config.json" (builtins.toJSON {
    target_base_url = cfg.targetBaseUrl;
    user_agent = cfg.userAgent;
    inherit (cfg) feeds;
    metrics_file =
      if metricsEnabled
      then "${textfile.dir}/dealscout-relay.prom"
      else null;
  });
in {
  options.homelab.services.dealscout-relay = {
    enable = lib.mkEnableOption "DealScout Pepper RSS feed relay";

    targetBaseUrl = lib.mkOption {
      type = lib.types.str;
      description = "Base HTTPS URL of the DealScout instance receiving ingested feeds.";
    };

    tokenFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Runtime path to the bearer token file (loaded via systemd LoadCredential).";
    };

    userAgent = lib.mkOption {
      type = lib.types.str;
      description = "User-Agent header sent to upstream RSS feeds and DealScout.";
    };

    interval = lib.mkOption {
      type = lib.types.str;
      default = "5min";
      description = "Systemd OnUnitActiveSec interval between relay runs.";
    };

    feeds = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {};
      description = "Mapping of feed slug to upstream RSS/Atom XML URL.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = lib.hasPrefix "https://" cfg.targetBaseUrl;
        message = "homelab.services.dealscout-relay.targetBaseUrl must use https:// so the bearer token is never sent in plaintext.";
      }
      {
        assertion = cfg.tokenFile != null;
        message = "homelab.services.dealscout-relay.tokenFile must be set when dealscout-relay is enabled.";
      }
      {
        assertion = cfg.feeds != {};
        message = "homelab.services.dealscout-relay.feeds must contain at least one feed.";
      }
      {
        assertion = lib.all (slug: builtins.match "^[a-z0-9][a-z0-9-]*$" slug != null) (builtins.attrNames cfg.feeds);
        message = "homelab.services.dealscout-relay.feeds slugs must match ^[a-z0-9][a-z0-9-]*$.";
      }
      {
        assertion = lib.all (url: lib.hasPrefix "https://" url || lib.hasPrefix "http://" url) (builtins.attrValues cfg.feeds);
        message = "homelab.services.dealscout-relay.feeds URLs must use http:// or https://.";
      }
    ];

    users.groups.${textfile.group} = lib.mkIf metricsEnabled {};

    homelab.services.grafana.alertGroups = lib.mkIf metricsEnabled [
      {
        name = "dealscout-relay";
        folder = "Services";
        interval = "1m";
        thresholdAlerts = [
          {
            uid = "dealscout-relay-feed-failing";
            title = "DealScout relay feed failing";
            summary = "DealScout RSS relay feed {{ $labels.slug }} has 3+ consecutive failures";
            description = "Feed {{ $labels.slug }} has failed 3 or more consecutive checks or ingests. Inspect journald logs for dealscout-relay.service.";
            expr = "dealscout_relay_feed_consecutive_failures";
            threshold = 2;
            forDuration = "15m";
            service = "dealscout-relay";
          }
          {
            uid = "dealscout-relay-feed-blocked";
            title = "DealScout relay feed blocked (403/429)";
            summary = "DealScout RSS relay feed {{ $labels.slug }} is returning 403 or 429";
            description = "Upstream returned HTTP 403 or 429 for feed {{ $labels.slug }} and it remains in backoff or blocked. Inspect journald logs for dealscout-relay.service.";
            expr = "(dealscout_relay_feed_last_http_status == bool 403) + (dealscout_relay_feed_last_http_status == bool 429)";
            threshold = 0;
            forDuration = "15m";
            service = "dealscout-relay";
          }
        ];
      }
    ];

    homelab.hardening.secretPaths = lib.optional (cfg.tokenFile != null) (toString cfg.tokenFile);

    systemd.services.dealscout-relay = {
      description = "Fetch Pepper RSS feeds and relay changes to DealScout";
      after = ["network-online.target"];
      wants = ["network-online.target"];

      serviceConfig =
        {
          Type = "oneshot";
          ExecStart = "${pkgs.python3}/bin/python3 ${./dealscout-relay/relay.py} --config ${configFile}";
          DynamicUser = true;
          StateDirectory = "dealscout-relay";
          StateDirectoryMode = "0700";
          LoadCredential = ["admin_ingest_token:${toString cfg.tokenFile}"];
          SupplementaryGroups = lib.optional metricsEnabled textfile.group;
          UMask = "0077";
        }
        // mkHardenedService {
          # Leading '-' prevents 226/NAMESPACE if the textfile directory does not yet exist.
          readWritePaths = lib.optional metricsEnabled "-${textfile.dir}";
          extraConfig = {
            CapabilityBoundingSet = "";
            AmbientCapabilities = "";
            RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
            ProtectProc = "invisible";
            ProcSubset = "pid";
            SystemCallFilter = [
              "@system-service"
              "~@privileged"
              "~@resources"
              "~@mount"
              "~@swap"
              "~@reboot"
              "~@module"
              "~@raw-io"
              "~@debug"
            ];
          };
        };
    };

    systemd.timers.dealscout-relay = {
      description = "Periodically relay Pepper RSS feeds to DealScout";
      wantedBy = ["timers.target"];
      timerConfig = {
        OnBootSec = "1min";
        OnUnitActiveSec = cfg.interval;
        RandomizedDelaySec = 60;
        Persistent = false;
      };
    };
  };
}
