{
  config,
  lib,
  mkHardenedService,
  mkHardeningOptions,
  ...
}:
with lib; let
  cfg = config.homelab.services.gatus;
  caddyCfg = config.homelab.services.caddy;
  caddyEnabled = caddyCfg.enable or false;

  routeHealthChecks =
    sort (
      a: b:
        if a.order != b.order
        then a.order < b.order
        else a.name < b.name
    )
    (map (r: {
        inherit (r.healthCheck) name group interval conditions order;
        url =
          if r.healthCheck.url != null
          then r.healthCheck.url
          else "https://${r.hostName}${r.healthCheck.path}";
      })
      (filter (r: r.healthCheck != null) (attrValues (caddyCfg.routes or {}))));

  # Build default endpoints from Caddy-registered routes
  defaultEndpoints = optionals caddyEnabled (
    [
      {
        name = "Homepage";
        group = "Core";
        url = "https://${caddyCfg.domain}";
        interval = "1m";
        conditions = ["[STATUS] == 200"];
      }
    ]
    ++ map (e: removeAttrs e ["order"]) routeHealthChecks
  );
in {
  options.homelab.services.gatus = {
    enable = mkEnableOption "Gatus declarative service health dashboard";

    port = mkOption {
      type = types.port;
      default = 3001;
      description = "Port for Gatus web interface";
    };

    subdomain = mkOption {
      type = types.str;
      default = "status";
      description = "Subdomain prefix for Caddy reverse proxy";
    };

    extraEndpoints = mkOption {
      type = types.listOf types.attrs;
      default = [];
      description = "Additional Gatus endpoint configurations to monitor";
    };

    alerting = mkOption {
      type = types.attrs;
      default = {};
      description = "Gatus alerting configuration (Discord, Telegram, Ntfy, Pushover, etc.)";
    };

    sso = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = "Enable Authelia forward authentication for Gatus status page";
      };
    };

    hardening = mkHardeningOptions {service = "Gatus";};
  };

  config = mkIf cfg.enable {
    # System user & group for impermanence compatibility (avoids DynamicUser rename bug)
    users.users.gatus = {
      isSystemUser = true;
      group = "gatus";
      home = "/var/lib/gatus";
    };
    users.groups.gatus = {};

    # Declarative Gatus service configuration
    services.gatus = {
      enable = true;
      settings = {
        web = {
          address = "127.0.0.1";
          inherit (cfg) port;
        };

        storage = {
          type = "sqlite";
          path = "/var/lib/gatus/data.db";
        };

        ui = {
          title = "Homelab Status";
          header = "Homelab Status";
          description = "Declarative real-time status of homelab services";
        };

        endpoints = defaultEndpoints ++ cfg.extraEndpoints;

        alerting = mkIf (cfg.alerting != {}) cfg.alerting;
      };
    };

    # Override DynamicUser so bind-mounted /var/lib/gatus is not renamed to /var/lib/private/gatus
    systemd.services.gatus.serviceConfig =
      {
        DynamicUser = lib.mkForce false;
        User = "gatus";
        Group = "gatus";
        PrivateUsers = lib.mkForce false;
      }
      // optionalAttrs cfg.hardening.enable (mkHardenedService {
        inherit (cfg.hardening) allowJit;
        readWritePaths = ["/var/lib/gatus"];
      });

    # Register persistent state directory
    homelab.persistence.directories = ["/var/lib/gatus"];

    systemd.tmpfiles.rules = [
      "d /var/lib/gatus 0750 gatus gatus -"
      "Z /var/lib/gatus 0750 gatus gatus -"
    ];

    # Register route with Caddy ingress
    homelab.services.caddy.routes.status = {
      inherit (cfg) subdomain;
      upstream = "127.0.0.1:${toString cfg.port}";
      forwardAuth = {
        enable = cfg.sso.enable;
        bypassPaths = [
          "/api/v1/endpoints/*/badge/*"
          "/assets/*"
          "/favicon.ico"
        ];
      };
      dashboard = {
        enable = true;
        name = "Status";
        order = 100;
      };
      healthCheck = null;
    };
  };
}
