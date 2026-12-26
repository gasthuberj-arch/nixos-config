{
  config,
  lib,
  pkgs,
  ...
}:
with lib; let
  cfg = config.homelab.services.gaming;
  steamrt4 = pkgs.callPackage ../../pkgs/steamrt4.nix {};
  heroicPkg = pkgs.heroic.override {
    extraLibraries = p: [p.SDL2];
    extraEnv =
      {
        UMU_RUNTIME_UPDATE = "0";
        PRESSURE_VESSEL_VARIABLE_DIR = "/home/${cfg.user}/.local/share/umu/steamrt4-var";
      }
      // optionalAttrs cfg.sunshine.enable {
        # Sunshine's virtual BLE Xbox Series gamepad (045e:0b13) is PID-spoofed to 045e:028e
        # by xpadneo, breaking SDL3 HIDAPI parsing on /dev/hidraw*. Force Proton + SDL onto
        # Linux evdev (/dev/input/event*), where xpadneo decodes reports cleanly.
        PROTON_PREFER_SDL = "1";
        SDL_JOYSTICK_HIDAPI = "0";
      };
  };

  # Helper to reduce repetition for emulator options
  mkEmulator = name: desc: {
    inherit name;
    value = mkOption {
      type = types.bool;
      default = true;
      description = desc;
    };
  };
in {
  options.homelab.services.gaming = {
    enable = mkEnableOption "gaming services and emulators";

    user = mkOption {
      type = types.str;
      default = "johannes";
      description = "The user for gaming persistence and services";
    };

    sunshine = {
      enable = mkEnableOption "Sunshine game streaming server";

      openFirewall = mkOption {
        type = types.bool;
        default = false; # Default to FALSE for security (Rely on Tailscale)
        description = "Open ports on the physical LAN. Keep false if using Tailscale.";
      };

      lockOnBoot = mkOption {
        type = types.bool;
        default = true;
        description = "Immediately lock the screen after auto-login to secure physical access.";
      };
    };

    emulators = {
      enable = mkEnableOption "gaming emulators";
      # Generate options using the helper
      retroarch = (mkEmulator "retroarch" "Multi-system emulator").value;
      dolphin = (mkEmulator "dolphin" "GameCube/Wii emulator").value;
      pcsx2 = (mkEmulator "pcsx2" "PS2 emulator").value;
      rpcs3 = (mkEmulator "rpcs3" "PS3 emulator").value;
      cemu = (mkEmulator "cemu" "Wii U emulator").value;
      ryubing = (mkEmulator "ryubing" "Switch emulator (Ryubing)").value;
      ppsspp = (mkEmulator "ppsspp" "PSP emulator").value;
      pegasus = (mkEmulator "pegasus" "Unified retro frontend (Pegasus)").value;

      duckstation = mkOption {
        type = types.bool;
        default = false;
        description = "PS1 emulator (Non-commercial license)";
      };
    };

    heroic = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable Heroic Games Launcher (Epic Games Store, GOG, Amazon) with Nix-managed steamrt4 for umu-launcher.";
      };
    };

    steam = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable Steam with Proton, GameScope, and remote play.";
      };

      openFirewall = mkOption {
        type = types.bool;
        default = false;
        description = "Open Steam Remote Play and dedicated server ports on the physical LAN.";
      };
    };

    controllers = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable udev rules and drivers for game controllers (Xbox, PlayStation, Switch Pro).";
      };
    };

    isolation = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Isolate gaming services in a dedicated gaming.slice for cgroup resource accounting.";
      };
    };
  };

  config = mkIf cfg.enable {
    # --- Security: Firewall & Networking ---

    # 1. Trust Tailscale implicitly
    # This allows Sunshine to work perfectly over Tailscale without opening LAN ports.
    networking.firewall.trustedInterfaces = ["tailscale0"];

    # This mitigates the risk of "Auto Login". The user is logged in (so Sunshine starts),
    # but the screen is immediately locked so nobody can physically use the PC.
    systemd.user.services.secure-gaming-lock = mkIf (cfg.sunshine.enable && cfg.sunshine.lockOnBoot) {
      description = "Lock screen immediately for secure auto-login";
      after = ["graphical-session.target"];
      partOf = ["graphical-session.target"];
      script = ''
        sleep 4
        for s in $(${pkgs.systemd}/bin/loginctl list-sessions --no-legend | ${pkgs.gawk}/bin/awk '$4 ~ /^seat/ {print $1}'); do
          ${pkgs.systemd}/bin/loginctl lock-session "$s"
        done
      '';
      serviceConfig = {
        Type = "oneshot";
        Restart = "on-failure";
        RestartSec = "5s";
      };
      wantedBy = ["graphical-session.target"];
    };

    # --- Sunshine Service Configuration ---

    services.sunshine = mkIf cfg.sunshine.enable {
      enable = true;
      autoStart = true;
      capSysAdmin = true;
      openFirewall = cfg.sunshine.openFirewall;
    };

    security.wrappers = mkIf cfg.sunshine.enable {
      sunshine.capabilities = lib.mkForce "cap_sys_admin,cap_sys_nice+p";
    };

    users.users.${cfg.user}.extraGroups = optional cfg.sunshine.enable "uinput";

    # --- Workload Containment & Persistent State ---
    homelab.persistence.directories = optional cfg.sunshine.enable "/var/lib/sunshine";

    systemd.user.slices.gaming = mkIf cfg.isolation.enable {
      description = "Isolated user slice for gaming workloads";
      sliceConfig = {
        CPUAccounting = true;
        MemoryAccounting = true;
        TasksAccounting = true;
      };
    };

    # Fix Wayland environment and place Sunshine in gaming.slice.
    # In an unprivileged systemd --user unit, NoNewPrivileges, seccomp filters
    # (RestrictSUIDSGID, LockPersonality), and mount-namespace directives
    # (PrivateTmp, Protect*, InaccessiblePaths) force NoNewPrivs=1 and/or a
    # private user namespace, which strips file capabilities
    # (cap_sys_admin,cap_sys_nice+p) from /run/wrappers/bin/sunshine and breaks
    # KMS DRM capture. Secret/service directories under /persist/secrets,
    # /run/secrets.d, and /var/lib/* are already protected from UID 1000 by
    # UNIX permissions (0700/0750).
    systemd.user.services.sunshine = mkIf cfg.sunshine.enable {
      serviceConfig =
        {
          Environment = ["WAYLAND_DISPLAY=wayland-0"];
        }
        // optionalAttrs cfg.isolation.enable {
          Slice = "gaming.slice";
        };
    };

    systemd.user.services.umu-steamrt4 = mkIf cfg.heroic.enable {
      description = "Link Nix-managed Steam Linux Runtime 4 for umu-launcher";
      wantedBy = ["default.target"];
      unitConfig.ConditionUser = cfg.user;
      restartTriggers = [steamrt4];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        set -euo pipefail
        umu_dir="$HOME/.local/share/umu"
        target="$umu_dir/steamrt4"
        stamp="$target/.nix-source"
        mkdir -p "$umu_dir" "$umu_dir/steamrt4-var"

        if [ -L "$target" ] || [ ! -d "$target" ] || [ "$(cat "$stamp" 2>/dev/null || true)" != "${steamrt4}" ]; then
          staging="$umu_dir/.steamrt4.staging"
          rm -rf "$staging"
          mkdir -p "$staging"
          cp -a "${steamrt4}/." "$staging/"
          ${pkgs.findutils}/bin/find "$staging" -not -type l -exec chmod u+w {} +
          printf '%s\n' "${steamrt4}" > "$staging/.nix-source"
          rm -rf "$target"
          mv "$staging" "$target"
        fi
      '';
    };

    # --- Packages & Emulators ---

    environment.systemPackages = with pkgs;
      [
        mangohud
        protonup-qt
      ]
      ++ (optional cfg.heroic.enable heroicPkg)
      ++ (optional cfg.sunshine.enable sunshine)
      ++ (optionals cfg.emulators.enable (
        (optional cfg.emulators.retroarch retroarch)
        ++ (optional cfg.emulators.dolphin dolphin-emu)
        ++ (optional cfg.emulators.pcsx2 pcsx2)
        ++ (optional cfg.emulators.rpcs3 rpcs3)
        ++ (optional cfg.emulators.duckstation duckstation)
        ++ (optional cfg.emulators.cemu cemu)
        ++ (optional cfg.emulators.ryubing ryubing)
        ++ (optional cfg.emulators.ppsspp ppsspp-qt)
        ++ (optional cfg.emulators.pegasus pegasus-frontend)
      ));

    # --- Steam & Compatibility ---

    programs.steam = mkIf cfg.steam.enable {
      enable = true;
      remotePlay.openFirewall = cfg.steam.openFirewall;
      dedicatedServer.openFirewall = cfg.steam.openFirewall;
      gamescopeSession.enable = true;
      extraCompatPackages = with pkgs; [
        proton-ge-bin
      ];
    };

    programs.gamescope.enable = mkIf cfg.steam.enable true;

    # --- Controller Support ---

    hardware.xpadneo.enable = mkIf cfg.controllers.enable true;
    services.udev.packages = mkIf cfg.controllers.enable [pkgs.game-devices-udev-rules];
    hardware.bluetooth = mkIf cfg.controllers.enable {
      enable = true;
      powerOnBoot = true;
    };

    # --- Hardware & Performance ---

    hardware.graphics = {
      enable = true;
      enable32Bit = true;
    };

    programs.gamemode.enable = true;
  };
}
