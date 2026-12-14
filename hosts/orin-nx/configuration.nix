{
  pkgs,
  self,
  ...
}: let
  jtopPkg = pkgs.callPackage ../../pkgs/jetson-stats.nix {};
in {
  imports = [
    # Universal baseline & server profile
    ../../modules/core/base.nix
    ../../modules/profiles/server.nix
    ../../modules/services/edge-anonymizer.nix
  ];

  nixpkgs.overlays = [
    (_final: prev: {
      pythonPackagesExtensions =
        prev.pythonPackagesExtensions
        ++ [
          (_pyFinal: pyPrev: {
            pygount = pyPrev.pygount.overridePythonAttrs (_old: {
              dontCheckRuntimeDeps = true;
            });
          })
        ];
      nvidia-jetpack6 = prev.nvidia-jetpack6.overrideScope (_jFinal: jPrev: {
        jetsonStandaloneMMOptee = jPrev.jetsonStandaloneMMOptee.overrideAttrs (_old: {
          buildPhase = ''
            export PYTHONPATH="$(find /nix/store -maxdepth 4 -name 'pkg_resources' 2>/dev/null | head -n 1 | xargs -r dirname):$PYTHONPATH"
            python3 -c "import sys; print('Available sys.path:', sys.path)"
            python3 -c "import setuptools; import pkg_resources; print('pkg_resources FOUND at', pkg_resources.__file__)"
            stuart_setup -c "edk2-nvidia/Platform/NVIDIA/StandaloneMmOptee/PlatformBuild.py"
            stuart_build -c "edk2-nvidia/Platform/NVIDIA/StandaloneMmOptee/PlatformBuild.py" --target RELEASE
          '';
        });
      });
    })
  ];

  hardware.nvidia-jetpack = {
    enable = true;
    som = "orin-nx";
    carrierBoard = "devkit";
    maxClock = true;
  };

  services.nvpmodel.profileNumber = 0;

  boot.loader.grub = {
    enable = true;
    device = "nodev";
    efiSupport = true;
    efiInstallAsRemovable = true;
    extraConfig = ''
      set root=(hd0,gpt1)
    '';
  };
  boot.loader.efi.efiSysMountPoint = "/boot/efi";
  boot.loader.efi.canTouchEfiVariables = false;

  # NVMe storage configuration for root and EFI boot filesystems
  fileSystems."/" = {
    device = "/dev/disk/by-partlabel/APP";
    fsType = "ext4";
    autoResize = true;
  };

  fileSystems."/boot/efi" = {
    device = "/dev/disk/by-partlabel/esp";
    fsType = "vfat";
  };

  # Networking & Tailscale
  networking.hostName = "orin-nx";
  networking.networkmanager.enable = true;
  networking.firewall.trustedInterfaces = ["tailscale0"];
  # Allow home LAN (192.168.178.0/24) to reach edge-anonymizer RTSP (8554) and MQTT (1883)
  # so LAN hosts without Tailscale/SSH access (e.g. work-laptop) can run the live demo dashboard.
  networking.firewall.extraCommands = ''
    iptables -w -A nixos-fw -s 192.168.178.0/24 -p tcp --dport 8554 -j nixos-fw-accept
    iptables -w -A nixos-fw -s 192.168.178.0/24 -p tcp --dport 1883 -j nixos-fw-accept
  '';
  services.tailscale.enable = true;

  # Dual-homed network configuration (Prevents ARP Flux & Asymmetric Routing drops on same subnet)
  boot.kernel.sysctl = {
    "net.ipv4.conf.all.arp_ignore" = 1;
    "net.ipv4.conf.all.arp_announce" = 2;
    "net.ipv4.conf.default.arp_ignore" = 1;
    "net.ipv4.conf.default.arp_announce" = 2;
    "net.ipv4.conf.all.rp_filter" = 2;
    "net.ipv4.conf.default.rp_filter" = 2;
  };

  networking.networkmanager.dispatcherScripts = [
    {
      source = pkgs.writeShellScript "dual-homed-routing" ''
        IFACE="$1"
        ACTION="$2"
        if [ "$IFACE" = "enP1p1s0" ] && [ "$ACTION" = "up" ]; then
          IP="$DHCP4_IP_ADDRESS"
          ROUTER="$DHCP4_ROUTERS"
          if [ -n "$IP" ] && [ -n "$ROUTER" ]; then
            ip route replace default via "$ROUTER" dev "$IFACE" table 100
            ip rule del from "$IP" table 100 2>/dev/null || true
            ip rule add from "$IP" table 100 priority 100
          fi
        fi
      '';
      type = "basic";
    }
  ];

  # LLM utilities
  services.ollama = {
    enable = true;
  };

  # Enable nix-ld to execute dynamically linked binaries from uv/pip/npm
  programs.nix-ld.enable = true;

  environment.systemPackages = with pkgs; [
    uv
    python3
    llama-cpp
    iotop
    sysstat
    btop
    jtopPkg
    ffmpeg-headless
    mosquitto
  ];

  # Expose NVIDIA Jetson hardware telemetry via jtop daemon (/run/jtop.sock)
  users.groups.jtop = {};
  users.users.johannes.extraGroups = ["jtop"];

  systemd.services.jtop = {
    description = "Jetson Stats (jtop) monitoring service";
    wantedBy = ["multi-user.target"];
    after = ["systemd-modules-load.service" "nvpmodel.service"];
    path = with pkgs; [
      bash
      coreutils
      kmod
      procps
      util-linux
      nvidia-jetpack.l4t-nvpmodel
      nvidia-jetpack.l4t-tools
    ];
    environment.JTOP_SERVICE = "True";
    serviceConfig = {
      StateDirectory = "jtop";
      ExecStart = "${jtopPkg}/bin/jtop --force";
      Restart = "on-failure";
      RestartSec = "10s";
    };
  };

  homelab.services.edgeAnonymizer = {
    enable = true;
    package = self.packages.aarch64-linux.edge-anonymizer;
    modelsDir = self.packages.aarch64-linux.edge-anonymizer-models;
    source = "usb";
    device = "/dev/v4l/by-id/usb-046d_Logitech_Webcam_C925e_AEA6BB7F-video-index0";
    backend = "tensorrt";
    postproc = "cpu-simd";
    decoder = "nvdec";
    encoder = "nvenc";
    width = 1920;
    height = 1080;
    fps = 30;
    maxInferenceMs = 33;
    allowLiveControl = true;
  };

  # Ensure GPU services start after nvpmodel sets MAXN so no GPU golden context locks TPC_PG_MASK.
  systemd.services.edge-anonymizer.after = ["nvpmodel.service" "jetson_clocks.service"];
  systemd.services.ollama.after = ["nvpmodel.service"];

  # Per-host SOPS secrets
  sops.defaultSopsFile = ../../secrets/orin-nx.yaml;

  system.stateVersion = "24.11";
}
