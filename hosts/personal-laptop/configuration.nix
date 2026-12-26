{
  config,
  pkgs,
  ...
}: {
  imports = [
    ./hardware-configuration.nix
    ./disko-config.nix
    ../../modules/core/base.nix
    ../../modules/desktop/hyprland.nix
    ../../modules/desktop/greetd.nix
    ../../modules/profiles/dev-workstation.nix
    ../../modules/services/gaming.nix
    ../../modules/services/restic-backup.nix
  ];

  networking.hostName = "personal-laptop";
  networking.networkmanager.enable = true;
  networking.networkmanager.wifi.powersave = false;

  # Hardware: Lenovo ThinkPad E15 Gen 2 (AMD Ryzen 7 4700U with Radeon Graphics)
  boot.kernelParams = [
    "amd_pstate=active"
    "acpi_backlight=native"
  ];

  # Disable Intel Wi-Fi firmware power-saving scheme (1=active) to eliminate latency jitter
  boot.extraModprobeConfig = ''
    options iwlmvm power_scheme=1
  '';

  # Hardware & Firmware support for modern notebooks
  hardware.enableRedistributableFirmware = true;
  services.fwupd.enable = true;
  hardware.graphics = {
    enable = true;
    enable32Bit = true;
  };
  hardware.bluetooth = {
    enable = true;
    powerOnBoot = true;
  };
  services.blueman.enable = true;
  services.udev.packages = [pkgs.game-devices-udev-rules];

  # Trash/mount/network-share backend Thunar needs for real copy-paste
  # (without it, cut/paste and the trash can silently no-op).
  services.gvfs.enable = true;

  # Bootloader: systemd-boot with portable fallback executable
  boot.loader.systemd-boot.enable = true;
  boot.loader.systemd-boot.extraInstallCommands = ''
    ${pkgs.coreutils}/bin/mkdir -p /boot/EFI/BOOT
    ${pkgs.coreutils}/bin/cp -f /boot/EFI/systemd/systemd-bootx64.efi /boot/EFI/BOOT/BOOTX64.EFI || true
  '';
  boot.loader.efi.canTouchEfiVariables = true;

  # User account configuration
  users.users.johannes = {
    extraGroups = ["networkmanager" "wheel" "video" "render" "input" "docker" "libvirtd"];
    shell = pkgs.zsh;
  };

  # Enable zsh system-wide as login shell for johannes
  programs.zsh.enable = true;

  # Tailscale client for secure mesh networking
  services.tailscale = {
    enable = true;
    useRoutingFeatures = "client";
  };
  networking.firewall.trustedInterfaces = ["tailscale0"];

  # Secondary 2TB NVMe storage (/data) auto-unlock and ownership
  environment.etc."crypttab".text = ''
    crypted-data /dev/disk/by-id/nvme-WD_BLACK_SN7100_2TB_25516P802787-part1 /etc/cryptkey.d/data.key discard
  '';

  systemd.tmpfiles.rules = [
    "d /data 0755 johannes users -"
    "d /data/Games 0755 johannes users -"
  ];

  # Local PC gaming via Heroic Games Launcher (Epic Games Store / GOG / Amazon)
  homelab.services.gaming = {
    enable = true;
    heroic.enable = true;
    steam.enable = false;
    sunshine.enable = false;
    emulators.enable = false;
  };

  # Daily encrypted Restic backup of /home/johannes to homelab over Tailscale
  homelab.services.restic-backup = {
    enable = true;
    name = "homelab";
    repository = "rest:https://backup.homelab.lan/personal-laptop/";
    healthCheckUrl = "https://backup.homelab.lan/";
    passwordFile = config.sops.secrets."restic/repo_password".path;
    environmentFile = config.sops.secrets."restic/rest_env".path;
    paths = ["/home/johannes"];
  };

  # Per-host SOPS secrets
  sops = {
    defaultSopsFile = ../../secrets/personal-laptop.yaml;
    secrets = {
      "restic/repo_password" = {
        mode = "0400";
      };
      "restic/rest_env" = {
        mode = "0400";
      };
    };
  };

  # System state version
  system.stateVersion = "25.11";
}
