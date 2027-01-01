{
  config,
  lib,
  pkgs,
  mkHardenedService,
  mkHardeningOptions,
  ...
}:
with lib; let
  cfg = config.homelab.services.caddy;

  routeList = attrValues cfg.routes;
  routeHostNames = map (r: r.hostName) routeList;
  reservedHostNames = [cfg.domain "https://:443" "http://:80"];

  copyHeadersDirective = concatStringsSep " " cfg.forwardAuth.copyHeaders;

  renderForwardAuth = route:
    if !(route.forwardAuth.enable && cfg.forwardAuth.enable)
    then ""
    else if route.forwardAuth.bypassPaths == []
    then "import authelia-auth"
    else
      concatStringsSep "\n" (
        ["@needsAuth {"]
        ++ map (p: "  not path ${p}") route.forwardAuth.bypassPaths
        ++ [
          "}"
          "forward_auth @needsAuth ${cfg.forwardAuth.address} {"
          "  uri ${cfg.forwardAuth.verifyUri}"
        ]
        ++ optional (cfg.forwardAuth.copyHeaders != []) "  copy_headers ${copyHeadersDirective}"
        ++ ["}"]
      );

  renderReverseProxy = route:
    if route.upstream == null
    then ""
    else if route.reverseProxyExtraConfig == ""
    then "reverse_proxy ${route.upstream}"
    else
      concatStringsSep "\n" [
        "reverse_proxy ${route.upstream} {"
        (removeSuffix "\n" route.reverseProxyExtraConfig)
        "}"
      ];

  renderRouteConfig = route:
    concatStringsSep "\n" (filter (s: s != "") [
      "tls ${route.tls}"
      (optionalString (route.maxBodySize != null) "request_body {\n  max_size ${route.maxBodySize}\n}")
      (renderForwardAuth route)
      (renderReverseProxy route)
      (removeSuffix "\n" route.extraConfig)
    ]);

  routeVirtualHosts = listToAttrs (map (route:
    nameValuePair route.hostName {
      extraConfig = renderRouteConfig route;
    })
  routeList);

  dashboardRoutes =
    sort (
      a: b:
        if a.dashboard.order != b.dashboard.order
        then a.dashboard.order < b.dashboard.order
        else a.dashboard.name < b.dashboard.name
    )
    (filter (r: r.dashboard.enable) routeList);

  serviceListHtml =
    lib.strings.concatMapStrings (s: ''
      <li class="service-item" data-url="https://${s.hostName}">
        <a href="https://${s.hostName}">
          <div class="status-indicator pending"></div>
          <div class="info">
              <span class="name">${s.dashboard.name}</span>
              <span class="url">https://${s.hostName}</span>
          </div>
        </a>
      </li>
    '')
    dashboardRoutes;

  dashboardPkg = pkgs.writeTextDir "index.html" ''
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <title>Homelab Dashboard</title>
      <style>
        :root { --bg: #f0f2f5; --card: #ffffff; --text: #1a202c; --subtext: #718096; --hover: #f7fafc; }
        @media (prefers-color-scheme: dark) {
          :root { --bg: #1a202c; --card: #2d3748; --text: #f7fafc; --subtext: #a0aec0; --hover: #4a5568; }
        }
        body { font-family: -apple-system, system-ui, sans-serif; background: var(--bg); color: var(--text); display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }
        .card { background: var(--card); padding: 2rem; border-radius: 16px; box-shadow: 0 10px 15px -3px rgba(0,0,0,0.1); width: 100%; max-width: 450px; }
        h1 { margin-top: 0; font-size: 1.5rem; text-align: center; border-bottom: 2px solid var(--bg); padding-bottom: 1rem; margin-bottom: 1.5rem; }
        ul { list-style: none; padding: 0; margin: 0; }
        li { margin-bottom: 0.75rem; }
        a { display: flex; align-items: center; padding: 1rem; background: var(--bg); border-radius: 10px; text-decoration: none; color: var(--text); transition: transform 0.2s, box-shadow 0.2s; }
        a:hover { transform: translateY(-2px); box-shadow: 0 4px 6px rgba(0,0,0,0.1); background: var(--hover); }
        .info { display: flex; flex-direction: column; margin-left: 12px; }
        .name { font-weight: 600; font-size: 1.1rem; }
        .url { font-size: 0.8rem; color: var(--subtext); margin-top: 2px; }
        .status-indicator { width: 12px; height: 12px; border-radius: 50%; flex-shrink: 0; transition: background 0.3s; }
        .pending { background-color: #cbd5e0; animation: pulse 1.5s infinite; }
        .online { background-color: #48bb78; box-shadow: 0 0 8px #48bb78; }
        .offline { background-color: #f56565; }
        @keyframes pulse { 0% { opacity: 0.5; } 50% { opacity: 1; } 100% { opacity: 0.5; } }
      </style>
    </head>
    <body>
      <div class="card">
        <h1>🚀 Homelab Status</h1>
        <ul>${serviceListHtml}</ul>
        <div style="margin-top: 1.5rem; text-align: center; border-top: 1px solid var(--hover); padding-top: 1rem;">
          <a href="/root.crt" download style="display: inline-flex; justify-content: center; font-size: 0.85rem; color: var(--subtext);">
            🔒 Download Root CA Certificate
          </a>
        </div>
      </div>
      <script>
        document.addEventListener('DOMContentLoaded', () => {
          const services = document.querySelectorAll('.service-item');
          services.forEach(item => {
            const url = item.dataset.url;
            const indicator = item.querySelector('.status-indicator');
            fetch(url, { mode: 'no-cors', cache: 'no-store' })
              .then(() => {
                indicator.className = 'status-indicator online';
                indicator.title = 'Online';
              })
              .catch(() => {
                indicator.className = 'status-indicator offline';
                indicator.title = 'Offline';
              });
          });
        });
      </script>
    </body>
    </html>
  '';
in {
  options.homelab.services.caddy = {
    enable = mkEnableOption "Caddy reverse proxy and webserver engine";

    domain = mkOption {
      type = types.str;
      default = "homelab.lan";
      description = "Base domain for homelab services";
    };

    email = mkOption {
      type = types.str;
      default = "";
      description = "Email for Let's Encrypt certificates";
    };

    forwardAuth = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = "Enable shared forward-auth snippet for Caddy routes.";
      };

      address = mkOption {
        type = types.str;
        default = "";
        description = "Loopback or upstream address of the forward-auth verification service (host:port).";
      };

      verifyUri = mkOption {
        type = types.str;
        default = "";
        description = "URI queried on the forward-auth service to verify requests.";
      };

      copyHeaders = mkOption {
        type = types.listOf types.str;
        default = ["Remote-User" "Remote-Groups" "Remote-Name" "Remote-Email"];
        description = "Response headers copied from the forward-auth service to the upstream.";
      };
    };

    routes = mkOption {
      type = types.attrsOf (types.submodule ({
        name,
        config,
        ...
      }: let
        routeConfig = config;
      in {
        options = {
          subdomain = mkOption {
            type = types.nullOr types.str;
            default = name;
            description = "Subdomain prefix under homelab.services.caddy.domain (null when hostName is set explicitly).";
          };

          hostName = mkOption {
            type = types.str;
            default =
              if routeConfig.subdomain != null
              then "${routeConfig.subdomain}.${cfg.domain}"
              else "";
            description = "Full virtual host name registered in Caddy.";
          };

          tls = mkOption {
            type = types.str;
            default = "internal";
            description = "Arguments passed to Caddy's tls directive for this route.";
          };

          upstream = mkOption {
            type = types.nullOr types.str;
            default = null;
            description = "Upstream address passed to reverse_proxy (null for non-proxied routes).";
          };

          maxBodySize = mkOption {
            type = types.nullOr types.str;
            default = null;
            description = "Optional Caddy request_body max_size limit (for example 50GB).";
          };

          reverseProxyExtraConfig = mkOption {
            type = types.lines;
            default = "";
            description = "Extra directives placed inside the reverse_proxy block.";
          };

          extraConfig = mkOption {
            type = types.lines;
            default = "";
            description = "Additional Caddy site block directives appended to the route.";
          };

          forwardAuth = {
            enable = mkOption {
              type = types.bool;
              default = false;
              description = "Require shared forward authentication for this route when caddy.forwardAuth.enable is true.";
            };

            bypassPaths = mkOption {
              type = types.listOf types.str;
              default = [];
              description = "Request paths exempt from forward authentication on this route.";
            };
          };

          registerLocalHost = mkOption {
            type = types.bool;
            default = !(lib.hasPrefix "*." routeConfig.hostName);
            description = "Add hostName to networking.hosts.\"127.0.0.1\".";
          };

          dashboard = {
            enable = mkOption {
              type = types.bool;
              default = false;
              description = "Show this route on the Caddy landing dashboard.";
            };

            name = mkOption {
              type = types.str;
              default = name;
              description = "Display name shown on the Caddy landing dashboard.";
            };

            order = mkOption {
              type = types.int;
              default = 100;
              description = "Sort order for this route on the Caddy landing dashboard.";
            };
          };

          healthCheck = mkOption {
            type = types.nullOr (types.submodule {
              options = {
                name = mkOption {
                  type = types.str;
                  default = routeConfig.dashboard.name;
                  description = "Display name for the generated health check endpoint.";
                };

                group = mkOption {
                  type = types.str;
                  description = "Health check dashboard group.";
                };

                path = mkOption {
                  type = types.str;
                  default = "";
                  description = "HTTP path appended to https://<hostName> when url is null.";
                };

                url = mkOption {
                  type = types.nullOr types.str;
                  default = null;
                  description = "Explicit probe URL overriding https://<hostName><path>.";
                };

                interval = mkOption {
                  type = types.str;
                  default = "1m";
                  description = "Probe interval.";
                };

                conditions = mkOption {
                  type = types.listOf types.str;
                  default = ["[STATUS] == 200"];
                  description = "Probe conditions.";
                };

                order = mkOption {
                  type = types.int;
                  default = 100;
                  description = "Sort order for the generated health check endpoint.";
                };
              };
            });
            default = null;
            description = "Optional health check metadata consumed by monitoring services such as Gatus.";
          };
        };
      }));
      default = {};
      description = "Declarative Caddy virtual host routes registered by sibling modules.";
    };

    hardening = mkHardeningOptions {service = "Caddy";};
  };

  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = all (h: h != "") routeHostNames;
        message = "Every homelab.services.caddy.routes entry must set hostName when subdomain is null.";
      }
      {
        assertion = length routeHostNames == length (unique routeHostNames);
        message = "Duplicate hostName values detected in homelab.services.caddy.routes.";
      }
      {
        assertion = all (h: !(elem h reservedHostNames)) routeHostNames;
        message = "A homelab.services.caddy.routes entry collides with a reserved Caddy virtual host (${concatStringsSep ", " reservedHostNames}).";
      }
      {
        assertion = (!cfg.forwardAuth.enable) || (cfg.forwardAuth.address != "" && cfg.forwardAuth.verifyUri != "");
        message = "homelab.services.caddy.forwardAuth.address and verifyUri must be non-empty when forwardAuth.enable is true.";
      }
    ];

    services.caddy = {
      enable = true;

      # Global settings
      globalConfig = ''
        # Admin API endpoint for validation (loopback only)
        admin 127.0.0.1:2019

        # Explicit storage path for certificates
        storage file_system {
          root /var/lib/caddy/data
        }

        # PKI configuration for internal CA
        pki {
          ca local {
            name "Homelab Local CA"
          }
        }

        # Server timeouts for large media uploads
        servers {
          timeouts {
            read_body 30m
            read_header 30s
            write 30m
            idle 5m
          }
        }

        ${optionalString (cfg.email != "") ''
          email ${cfg.email}
        ''}
      '';

      extraConfig = optionalString cfg.forwardAuth.enable ''
        (authelia-auth) {
          forward_auth ${cfg.forwardAuth.address} {
            uri ${cfg.forwardAuth.verifyUri}
            ${optionalString (cfg.forwardAuth.copyHeaders != []) "copy_headers ${copyHeadersDirective}"}
          }
        }
      '';

      virtualHosts =
        {
          # Landing page dashboard
          "${cfg.domain}" = {
            extraConfig = ''
              tls internal
              handle /root.crt {
                root * /var/lib/caddy/data/pki/authorities/local
                file_server
              }
              root * ${dashboardPkg}
              file_server
            '';
          };

          "https://:443" = {
            extraConfig = ''
              tls internal
              handle /root.crt {
                root * /var/lib/caddy/data/pki/authorities/local
                file_server
              }
              root * ${dashboardPkg}
              file_server
            '';
          };

          "http://:80" = {
            extraConfig = ''
              handle /root.crt {
                root * /var/lib/caddy/data/pki/authorities/local
                file_server
              }
              root * ${dashboardPkg}
              file_server
            '';
          };
        }
        // routeVirtualHosts;
    };

    # Populate loopback host entries from registered routes
    networking.hosts."127.0.0.1" =
      [cfg.domain]
      ++ lib.unique (map (r: r.hostName) (filter (r: r.registerLocalHost) routeList));

    # Open firewall ports
    networking.firewall.allowedTCPPorts = [80 443];

    # Ensure Caddy data directory has correct permissions
    systemd.tmpfiles.rules = [
      "d /var/lib/caddy 0750 caddy caddy -"
    ];

    # Register persistent state directory
    homelab.persistence.directories = ["/var/lib/caddy"];

    # Systemd confinement
    systemd.services.caddy.serviceConfig = mkIf cfg.hardening.enable (mkHardenedService {
      inherit (cfg.hardening) allowJit;
      readWritePaths = ["/var/lib/caddy" "/var/log/caddy"];
    });
  };
}
