{
  config,
  lib,
  pkgs-unstable,
  mkHardenedService,
  mkHardeningOptions,
  ...
}:
with lib; let
  cfg = config.homelab.services.homeassistant;
  caddyCfg = config.homelab.services.caddy;
in {
  options.homelab.services.homeassistant = {
    enable = mkEnableOption "Home Assistant home automation service";

    port = mkOption {
      type = types.port;
      default = 8123;
      description = "Port for Home Assistant web interface";
    };

    subdomain = mkOption {
      type = types.str;
      default = "homeassistant";
      description = "Subdomain prefix for Caddy reverse proxy";
    };

    dataDir = mkOption {
      type = types.str;
      default = "/var/lib/hass";
      description = "Path to store Home Assistant configuration and data";
    };

    openFirewall = mkOption {
      type = types.bool;
      default = false;
      description = "Whether to open the firewall for Home Assistant";
    };

    sso = {
      enable = mkOption {
        type = types.bool;
        default = config.homelab.services.authelia.enable or false;
        description = "Enable Authelia forward authentication for Home Assistant web UI";
      };
    };

    shellyPlugs = mkOption {
      type = types.attrsOf (types.submodule ({name, ...}: {
        options = {
          host = mkOption {
            type = types.str;
            description = "IP address or hostname of the Shelly Gen2+ smart plug";
          };

          displayName = mkOption {
            type = types.str;
            default = name;
            description = "Friendly prefix for Home Assistant sensor names";
          };

          scanInterval = mkOption {
            type = types.ints.positive;
            default = 30;
            description = "Polling interval in seconds for Shelly RPC status";
          };

          switchId = mkOption {
            type = types.ints.unsigned;
            default = 0;
            description = "Shelly switch channel ID (typically 0 for single plugs)";
          };
        };
      }));
      default = {};
      description = "Read-only declarative Shelly Gen2+ power monitoring plugs polled via Home Assistant REST integration";
    };

    hardening = mkHardeningOptions {
      service = "Home Assistant";
      defaultAllowJit = true;
    };
  };

  config = mkIf cfg.enable {
    services.home-assistant = {
      enable = true;
      package = pkgs-unstable.home-assistant;

      extraComponents =
        [
          # Core integrations
          "default_config"
          "met"
          "esphome"
          "mqtt"

          # Common device integrations
          "homekit"
          "homekit_controller"
          "hue"
          "cast"
          "spotify"
          "plex"

          # System monitoring
          "systemmonitor"
          "cpuspeed"
        ]
        ++ optional (cfg.shellyPlugs != {}) "rest";

      config = {
        default_config = {};

        http = {
          server_host = "127.0.0.1";
          server_port = cfg.port;
          trusted_proxies = ["127.0.0.1" "::1"];
          use_x_forwarded_for = true;
        };

        frontend = {};
        config = {};

        rest = mkIf (cfg.shellyPlugs != {}) (mapAttrsToList (name: plug: {
            resource = "http://${plug.host}/rpc/Switch.GetStatus?id=${toString plug.switchId}";
            scan_interval = plug.scanInterval;
            timeout = 10;
            sensor = [
              {
                name = "${plug.displayName} Power";
                unique_id = "shelly_${name}_power";
                value_template = "{{ value_json.apower }}";
                unit_of_measurement = "W";
                device_class = "power";
                state_class = "measurement";
              }
              {
                name = "${plug.displayName} Energy";
                unique_id = "shelly_${name}_energy";
                value_template = "{{ value_json.aenergy.total }}";
                unit_of_measurement = "Wh";
                device_class = "energy";
                state_class = "total_increasing";
              }
              {
                name = "${plug.displayName} Voltage";
                unique_id = "shelly_${name}_voltage";
                value_template = "{{ value_json.voltage }}";
                unit_of_measurement = "V";
                device_class = "voltage";
                state_class = "measurement";
              }
              {
                name = "${plug.displayName} Current";
                unique_id = "shelly_${name}_current";
                value_template = "{{ value_json.current }}";
                unit_of_measurement = "A";
                device_class = "current";
                state_class = "measurement";
              }
              {
                name = "${plug.displayName} Plug Temperature";
                unique_id = "shelly_${name}_temperature";
                value_template = "{{ value_json.temperature.tC }}";
                unit_of_measurement = "°C";
                device_class = "temperature";
                state_class = "measurement";
              }
            ];
          })
          cfg.shellyPlugs);
      };
    };

    # Register persistent state directory
    homelab.persistence.directories = [cfg.dataDir];

    # Systemd confinement
    systemd.services.home-assistant.serviceConfig = mkIf cfg.hardening.enable (mkHardenedService {
      inherit (cfg.hardening) allowJit;
      readWritePaths = [cfg.dataDir];
    });

    # Open firewall if requested
    networking.firewall.allowedTCPPorts = mkIf cfg.openFirewall [cfg.port];

    # Self-register in Caddy reverse proxy
    services.caddy.virtualHosts."${cfg.subdomain}.${caddyCfg.domain}" = mkIf caddyCfg.enable {
      extraConfig = ''
        tls internal
        ${optionalString cfg.sso.enable ''
          @needsAuth {
            not path /api/*
            not path /auth/token
          }
          forward_auth @needsAuth 127.0.0.1:${toString config.homelab.services.authelia.port} {
            uri /api/verify?rd=https://auth.${caddyCfg.domain}/
            copy_headers Remote-User Remote-Groups Remote-Name Remote-Email
          }
        ''}
        reverse_proxy 127.0.0.1:${toString cfg.port}
      '';
    };
  };
}
