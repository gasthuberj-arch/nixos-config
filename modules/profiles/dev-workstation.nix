{
  lib,
  pkgs,
  pkgs-unstable,
  ...
}: {
  imports = [../nix-ld-ldconfig.nix];

  # k3s/Longhorn now live in libvirt VMs instead of bare metal — NixOS's
  # non-FHS layout fights Longhorn's hardcoded /usr/bin path assumptions,
  # and a real guest kernel avoids that class of problem entirely.
  virtualisation.libvirtd.enable = true;
  # nixos-26.05's cloud-hypervisor-53.1 is marked insecure (GHSA-v7p5-939x-236r)
  # and pulled in unconditionally by libvirtd's virtchd.service; use patched 55.0
  # from nixpkgs-unstable until nixos-26.05 backports >= 54.2.
  systemd.services.virtchd.path = lib.mkForce [pkgs-unstable.cloud-hypervisor];
  programs.virt-manager.enable = true;
  environment.systemPackages = with pkgs; [
    virt-viewer
    cloud-utils
  ];

  # Container Runtime (Docker daemon for standard dev & test workflows)
  virtualisation.docker = {
    enable = true;
    package = pkgs-unstable.docker;
    autoPrune = {
      enable = true;
      dates = "weekly";
    };
  };

  # Binary compatibility for prebuilt binaries (e.g. agy, VS Code remote, language servers,
  # Playwright's downloaded Chromium)
  programs.nix-ld.enable = true;
  programs.nix-ld.libraries = with pkgs; [
    libseccomp

    # Playwright/Chromium runtime deps
    glib
    nss
    nspr
    at-spi2-atk
    cups
    dbus
    expat
    mesa
    cairo
    pango
    libx11
    libxcomposite
    libxdamage
    libxext
    libxfixes
    libxrandr
    libxcb
    libxkbcommon
    alsa-lib
    libgbm
  ];

  # System fonts
  fonts.packages = with pkgs; [
    nerd-fonts.jetbrains-mono
    nerd-fonts.fira-code
    noto-fonts
    noto-fonts-cjk-sans
    noto-fonts-color-emoji
    font-awesome
  ];
}
