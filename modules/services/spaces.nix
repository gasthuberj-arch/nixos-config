{
  config,
  lib,
  pkgs,
  mkHardenedService,
  mkHardeningOptions,
  ...
}: let
  cfg = config.homelab.services.spaces;
  caddyDomain = config.homelab.services.caddy.domain or "homelab.lan";
  forwardAuthEnabled = config.homelab.services.caddy.forwardAuth.enable or false;
  gamemodeEnabled = config.programs.gamemode.enable or false;
  spacesPkg = cfg.package;
in {
  options.homelab.services.spaces = {
    enable = lib.mkEnableOption "self-hosted Hugging Face Spaces gateway and Podman runner";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ../../pkgs/spaces-gateway {};
      defaultText = lib.literalExpression "pkgs.callPackage ../../pkgs/spaces-gateway {}";
      description = "The spaces-gateway package providing both spaces-gateway and spaces binaries.";
    };

    subdomain = lib.mkOption {
      type = lib.types.str;
      default = "spaces";
      description = "Subdomain prefix for the Spaces portal (<subdomain>.<domain> and *.<subdomain>.<domain>).";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 7850;
      description = "Loopback TCP port for spaces-gateway HTTP traffic.";
    };

    dataDir = lib.mkOption {
      type = lib.types.path;
      default = "/apps/spaces";
      description = "Directory containing per-Space subdirectories (<slug>/space.json, Dockerfile, data/).";
    };

    modelCacheDir = lib.mkOption {
      type = lib.types.path;
      default = "/downloads/hf-cache";
      description = "Shared Hugging Face cache directory (HF_HOME) mounted into Spaces. Use a non-snapshotted NVMe dataset.";
    };

    idleTimeout = lib.mkOption {
      type = lib.types.str;
      default = "15m";
      description = "Default idle auto-sleep timeout for Spaces that do not override idle_timeout in space.json.";
    };

    rocmGfxOverride = lib.mkOption {
      type = lib.types.str;
      default = "10.3.0";
      description = "HSA_OVERRIDE_GFX_VERSION value injected into ROCm Spaces (10.3.0 for RX 6700 XT / gfx1031).";
    };

    users = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = "Host users granted membership in the spaces group for podman.sock and control.sock access.";
    };

    gamingPriority = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Preempt running GPU Spaces when gaming or a Sunshine stream is active.";
      };

      cooldown = lib.mkOption {
        type = lib.types.str;
        default = "30s";
        description = "Cooldown duration after gaming stops before GPU Spaces may wake again.";
      };

      hookGamemode = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Wire programs.gamemode custom start/end hooks to lock/unlock the GPU via spaces CLI.";
      };
    };

    hardening = mkHardeningOptions {
      service = "Spaces Gateway";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = builtins.match "^[a-z0-9][a-z0-9-]*$" cfg.subdomain != null;
        message = "homelab.services.spaces.subdomain must match ^[a-z0-9][a-z0-9-]*$.";
      }
      {
        assertion = !(lib.hasPrefix "/persist" (toString cfg.modelCacheDir));
        message = "homelab.services.spaces.modelCacheDir should use a non-snapshotted dataset (e.g. /downloads/hf-cache), not /persist.";
      }
    ];

    # Rootful Podman backed by /var/lib/containers (existing ext4-on-ZVOL from disko-config.nix).
    # Do NOT add /var/lib/containers, cfg.dataDir, or cfg.modelCacheDir to homelab.persistence.directories.
    virtualisation.podman = {
      enable = true;
      defaultNetwork.settings.dns_enabled = true;
      autoPrune = {
        enable = true;
        dates = "weekly";
        flags = ["--all"];
      };
    };

    # Grant the `spaces` group access to /run/podman/podman.sock so spaces-gateway and
    # configured users can build and manage Space containers without sudo.
    # Trust boundary: podman.sock is root-equivalent; spaces-gateway binds strictly to
    # 127.0.0.1 behind Caddy + Authelia SSO, and Space containers drop all capabilities.
    systemd.sockets.podman = {
      wantedBy = ["sockets.target"];
      socketConfig = {
        SocketGroup = lib.mkForce "spaces";
        SocketMode = lib.mkForce "0660";
      };
    };

    users.groups.spaces = {};
    users.users =
      {
        spaces = {
          isSystemUser = true;
          group = "spaces";
          home = toString cfg.dataDir;
          description = "Spaces Gateway daemon user";
        };
      }
      // lib.genAttrs cfg.users (_: {
        extraGroups = ["spaces"];
      });

    environment.etc."spaces/templates".source = ./spaces/templates;
    environment.systemPackages = [spacesPkg];

    systemd.tmpfiles.rules = [
      "d ${toString cfg.dataDir} 2775 spaces spaces -"
      "d ${toString cfg.modelCacheDir} 2775 spaces spaces -"
    ];

    systemd.services.spaces-gateway = {
      description = "Self-hosted Hugging Face Spaces gateway and GPU arbiter";
      after = ["network-online.target" "podman.socket"];
      requires = ["podman.socket"];
      wants = ["network-online.target"];
      wantedBy = ["multi-user.target"];

      serviceConfig =
        {
          Type = "simple";
          User = "spaces";
          Group = "spaces";
          RuntimeDirectory = "spaces";
          RuntimeDirectoryMode = "0750";
          ExecStart = lib.concatStringsSep " " [
            "${spacesPkg}/bin/spaces-gateway"
            "--listen=127.0.0.1:${toString cfg.port}"
            "--control-sock=/run/spaces/control.sock"
            "--podman-sock=/run/podman/podman.sock"
            "--domain=${lib.escapeShellArg caddyDomain}"
            "--subdomain=${lib.escapeShellArg cfg.subdomain}"
            "--data-dir=${lib.escapeShellArg (toString cfg.dataDir)}"
            "--model-cache-dir=${lib.escapeShellArg (toString cfg.modelCacheDir)}"
            "--idle-timeout=${lib.escapeShellArg cfg.idleTimeout}"
            "--gaming-priority=${lib.boolToString cfg.gamingPriority.enable}"
            "--gaming-cooldown=${lib.escapeShellArg cfg.gamingPriority.cooldown}"
            "--rocm-gfx-override=${lib.escapeShellArg cfg.rocmGfxOverride}"
          ];
          Restart = "on-failure";
          RestartSec = "5s";
        }
        // lib.optionalAttrs cfg.hardening.enable (mkHardenedService {
          inherit (cfg.hardening) allowJit;
          readWritePaths = [
            (toString cfg.dataDir)
            (toString cfg.modelCacheDir)
            "/run/spaces"
          ];
          extraConfig = {
            CapabilityBoundingSet = "";
            AmbientCapabilities = "";
            RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
            # Required so the gaming watchdog can inspect /proc for running games
            # and established Sunshine streaming sockets (47998-48010).
            ProtectProc = "default";
            ProcSubset = "all";
          };
        });
    };

    # GameMode hooks lock/unlock the GPU immediately when games launch or exit.
    # Sunshine's `services.sunshine.settings` is intentionally NOT touched so the
    # Sunshine Web UI remains editable; live Sunshine streams are detected by the
    # 3-second watchdog inside spaces-gateway.
    programs.gamemode.settings.custom = lib.mkIf (cfg.gamingPriority.enable && cfg.gamingPriority.hookGamemode && gamemodeEnabled) {
      start = "${spacesPkg}/bin/spaces gaming lock --source gamemode";
      end = "${spacesPkg}/bin/spaces gaming unlock --source gamemode";
    };

    # Register portal apex and single-level wildcard Space subdomains with Caddy ingress.
    homelab.services.caddy.routes = {
      spaces = {
        inherit (cfg) subdomain;
        upstream = "127.0.0.1:${toString cfg.port}";
        forwardAuth.enable = true;
        reverseProxyExtraConfig = "flush_interval -1";
        dashboard = {
          enable = true;
          name = "Spaces";
          order = 110;
        };
        healthCheck = {
          group = "AI";
          url = "http://127.0.0.1:${toString cfg.port}/healthz";
          order = 120;
        };
      };

      spaces-wildcard = {
        subdomain = null;
        hostName = "*.${cfg.subdomain}.${caddyDomain}";
        upstream = null;
        registerLocalHost = false;
        extraConfig = ''
          handle /manifest.json {
            header Content-Type "application/manifest+json; charset=utf-8"
            respond `{"name":"Homelab Space","short_name":"Space","display":"standalone"}` 200
          }
          handle {
            ${lib.optionalString forwardAuthEnabled "import authelia-auth"}
            reverse_proxy 127.0.0.1:${toString cfg.port} {
              flush_interval -1
            }
          }
        '';
        dashboard.enable = false;
        healthCheck = null;
      };
    };
  };
}
