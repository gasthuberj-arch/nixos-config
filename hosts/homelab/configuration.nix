{
  config,
  lib,
  pkgs,
  inputs,
  self,
  ...
}: {
  imports = [
    # System core baseline & profiles
    ../../modules/core/base.nix
    ../../modules/profiles/server.nix
    ../../modules/profiles/desktop.nix

    # Storage & Root modules
    ../../modules/zfs-root.nix
    ./hardware-configuration.nix
    ./disko-config.nix
    ./persistence.nix
    "${inputs.impermanence}/nixos.nix"

    # Application service modules
    ../../modules/services/caddy.nix
    ../../modules/services/authelia.nix
    ../../modules/services/immich.nix
    ../../modules/services/paperless.nix
    ../../modules/services/nextcloud.nix
    ../../modules/services/homeassistant.nix
    ../../modules/services/grafana.nix
    ../../modules/services/gaming.nix
    ../../modules/services/vaultwarden.nix
    ../../modules/services/audiobookshelf.nix
    ../../modules/services/actual.nix
    ../../modules/services/gatus.nix
    ../../modules/services/hdd-spindown.nix
    ../../modules/services/gpu-power.nix
    ../../modules/services/agent-dispatcher.nix
    ../../modules/services/restic-server.nix
    ../../modules/services/imap-archive.nix
    ../../modules/services/dealscout-relay.nix
    ../../modules/services/spaces.nix
  ];

  # --- ZFS Boot & Pool Hardware Configuration ---
  zfs-root = {
    bootDevices = [
      "nvme-eui.e8238fa6bf530001001b444a41dec6c0" # WD Blue SN580 1TB
      "nvme-eui.0000000624098582caf25b0310000218" # Lexar SSD NM790 1TB
    ];
    sataDevices = [
      "wwn-0x5000c500e9cad552" # ST4000VN006 - sda
      "wwn-0x5000c500e9cb50d6" # ST4000VN006 - sdb
      "wwn-0x5000c500e99f1472" # ST4000VN006 - sdc
    ];
  };

  # Bootloader - Mirrored EFI configuration
  boot.loader.efi.canTouchEfiVariables = true;
  boot.loader.efi.efiSysMountPoint = "/boot/efis/nvme-eui.e8238fa6bf530001001b444a41dec6c0-part2";
  boot.loader.systemd-boot.enable = true;
  boot.loader.grub.efiInstallAsRemovable = lib.mkForce false;
  boot.loader.grub.mirroredBoots = [
    {
      devices = ["nodev"];
      path = "/boot/efis/nvme-eui.0000000624098582caf25b0310000218-part2";
    }
  ];

  # Force virtual display on HDMI-A-1 for headless game streaming
  boot.kernelParams = ["video=HDMI-A-1:1920x1080@60e"];

  # ZFS filesystems & maintenance
  boot.supportedFilesystems = ["zfs"];
  boot.zfs.forceImportRoot = false;
  networking.hostId = "8425e349";

  # Rollback root filesystem on boot (impermanence)
  # postDeviceCommands is removed in 26.05 systemd initrd; use a service instead
  boot.initrd.systemd.services.rollback = {
    description = "Rollback root filesystem to blank snapshot";
    wantedBy = ["initrd.target"];
    after = ["zfs-import-rpool.service"];
    before = ["sysroot.mount"];
    unitConfig.DefaultDependencies = "no";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.zfs}/bin/zfs rollback -r rpool/nixos/empty@start";
    };
  };

  services.zfs.autoScrub.enable = true;
  services.zfs.autoScrub.interval = "monthly";
  services.zfs.trim.enable = true;

  # Filesystem mount options
  fileSystems."/persist".neededForBoot = true;
  fileSystems."/persist".options = ["nosuid" "nodev"];
  fileSystems."/home".neededForBoot = true;
  fileSystems."/home".options = ["nosuid" "nodev"];

  fileSystems."/media".options = ["nofail" "nosuid" "nodev" "x-systemd.after=zfs-import.target"];
  fileSystems."/pictures".options = ["nofail" "nosuid" "nodev" "x-systemd.after=zfs-import.target"];
  fileSystems."/archive".options = ["nofail" "nosuid" "nodev" "x-systemd.after=zfs-import.target"];
  fileSystems."/backups".options = ["nofail" "nosuid" "nodev" "x-systemd.after=zfs-import.target"];

  # --- Virtual Input Devices (Sunshine Game Streaming) ---
  boot.kernelModules = ["uinput"];
  services.udev.extraRules = ''
    KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput", GROUP="input", MODE="0660"
  '';

  # --- Networking & Host Identification ---
  networking.hostName = "homelab";
  networking.networkmanager.enable = true;
  networking.hosts = {
    "127.0.0.1" = [
      "homelab.lan"
      "auth.homelab.lan"
      "immich.homelab.lan"
      "paperless.homelab.lan"
      "nextcloud.homelab.lan"
      "homeassistant.homelab.lan"
      "grafana.homelab.lan"
      "vaultwarden.homelab.lan"
      "audiobookshelf.homelab.lan"
      "actual.homelab.lan"
      "headscale.homelab.lan"
      "status.homelab.lan"
      "backup.homelab.lan"
      "imap.homelab.lan"
      "spaces.homelab.lan"
    ];
  };

  # --- Declarative Homelab Application Services ---
  homelab.services = {
    # Agent orbs (`sudo orb spawn OWNER/REPO`, `sudo orb attach ID`) on an
    # isolated bridge, plus the batch issue poller. Polling and orb GitHub
    # tokens stay off until the GitHub App secrets exist in sops.
    agentDispatcher = {
      enable = true;
      repositories = [
        "gasthuberj-arch/nixos-config"
        "gasthuberj-arch/deal_scout"
      ];
      githubAppId = "5944341";
      githubAppInstallationId = "186299969";
      githubPrivateKeyFile = config.sops.secrets."agent_dispatcher/github_app_private_key".path;
      worker.memMb = 16384;
      # llmApiKeyFile = config.sops.secrets."agent_dispatcher/llm_api_key".path;
      # worker.agentPackages = [pkgs.claude-code];
    };
    orbs = {
      maxConcurrent = 2;
      agyRepos = ["gasthuberj-arch/*"];
    };

    # Caddy reverse proxy engine
    caddy = {
      enable = true;
      domain = "homelab.lan";
    };

    # Authelia SSO
    authelia = {
      enable = true;
      domain = "homelab.lan";
    };

    # Immich photo management
    immich = {
      enable = true;
      port = 2283;
      mediaLocation = "/pictures/immich";
    };

    # Paperless-ngx document management
    paperless = {
      enable = true;
      port = 28981;
    };

    # Nextcloud self-hosted cloud
    nextcloud = {
      enable = true;
      hostName = "nextcloud.homelab.lan";
      maxUploadSize = "16G";
    };

    # Vaultwarden password manager
    vaultwarden = {
      enable = true;
    };

    # Audiobookshelf audiobook & podcast server
    audiobookshelf = {
      enable = true;
      port = 8000;
    };

    # Actual Budget personal finance server
    actual = {
      enable = true;
      port = 5006;
    };

    # Gatus declarative service health dashboard
    gatus = {
      enable = true;
      port = 3001;
      subdomain = "status";
    };

    # Restic REST backup server (append-only, backed by SATA RAIDZ1 /backups)
    restic-server = {
      enable = true;
      port = 8002;
      subdomain = "backup";
      dataDir = "/backups/restic";
      appendOnly = true;
      privateRepos = true;
      htpasswdFile = config.sops.secrets."restic/htpasswd".path;
      pruneJobs.personal-laptop = {
        repository = "/backups/restic/personal-laptop";
        passwordFile = config.sops.secrets."restic/personal_laptop_password".path;
      };
    };

    # Self-hosted Dovecot 2.4 IMAPS email archive (NVMe /persist + daily SATA Restic backup)
    imap-archive = {
      enable = true;
      user = "johannes";
      tailscaleDomain = "homelab-1.taila115fc.ts.net";
      lanSubdomain = "imap";
      passwdFile = config.sops.secrets."dovecot/passwd".path;
      backup.passwordFile = config.sops.secrets."restic/homelab_mail_password".path;
    };

    # Pepper RSS feed relay to DealScout on Fly.io.
    # Reuses existing ADMIN_BACKUP_TOKEN at /persist/secrets/dealscout/backup-token;
    # switch tokenFile to config.sops.secrets."dealscout/admin_ingest_token".path when rotating.
    dealscout-relay = {
      enable = true;
      targetBaseUrl = "https://deal-scout.fly.dev";
      tokenFile = "/persist/secrets/dealscout/backup-token";
      userAgent = "DealScoutBot/1.0 (+https://deal-scout.fly.dev/bot)";
      interval = "5min";
      feeds = {
        mydealz = "https://www.mydealz.de/rss/alles";
        mydealz-hot = "https://www.mydealz.de/rss/trending";
        preisjaeger = "https://www.preisjaeger.at/rss/alle";
        pepper-nl = "https://nl.pepper.com/rss/nieuw";
      };
    };

    # Automatic HDD Spindown for SATA RAIDZ1 cold storage
    hdd-spindown = {
      enable = true;
      devices = config.zfs-root.sataDevices;
      spindownTimeout = 180; # 15 minutes
    };

    # GPU Power Management & Task Control
    gpu-power = {
      enable = true;
      user = "johannes";
    };

    # Self-hosted Hugging Face Spaces (Podman + RX 6700 XT mutex + gaming preemption)
    spaces = {
      enable = true;
      subdomain = "spaces";
      port = 7850;
      dataDir = "/apps/spaces";
      modelCacheDir = "/downloads/hf-cache";
      idleTimeout = "15m";
      rocmGfxOverride = "10.3.0";
      users = ["johannes"];
      gamingPriority = {
        enable = true;
        cooldown = "30s";
        hookGamemode = true;
      };
    };

    # Home Assistant home automation
    homeassistant = {
      enable = true;
      port = 8123;
      shellyPlugs = {
        homelab = {
          host = "192.168.178.75";
          displayName = "Homelab";
        };
        office_desk = {
          host = "192.168.178.76";
          displayName = "Office Desk";
        };
      };
    };

    # Grafana monitoring stack
    grafana = {
      enable = true;
      port = 3000;
      prometheus = {
        enable = true;
        port = 9090;
        retentionTime = "365d";
      };
      loki = {
        enable = true;
        port = 3100;
      };
      exporters = {
        node = true;
        systemd = true;
        zfs = true;
      };
    };

    # Gaming services and emulators
    gaming = {
      enable = true;
      sunshine = {
        enable = true;
        openFirewall = true;
      };
      emulators = {
        enable = true;
        retroarch = true;
        dolphin = true;
        pcsx2 = true;
        rpcs3 = false;
        duckstation = false;
        cemu = true;
        ryubing = true;
        ppsspp = true;
        pegasus = true;
      };
    };
  };

  # Lightweight DNS responder for Tailscale Split DNS (*.homelab.lan)
  services.dnsmasq = {
    enable = true;
    resolveLocalQueries = false;
    settings = {
      interface = "tailscale0";
      bind-dynamic = true;
      no-hosts = true;
      address = "/homelab.lan/100.98.72.36";
      server = [
        "1.1.1.1"
        "8.8.8.8"
      ];
    };
  };

  networking.nameservers = ["1.1.1.1" "8.8.8.8"];

  # Tailscale routing features for subnet routing and trusted firewall interface
  services.tailscale.useRoutingFeatures = "both";
  networking.firewall.trustedInterfaces = ["tailscale0"];

  # PostgreSQL 17 (matches existing production database in /persist/var/lib/postgresql/17)
  services.postgresql.package = pkgs.postgresql_17;

  # Shell history with Atuin
  programs.atuin = {
    enable = true;
    enableBashIntegration = true;
  };
  # Allow Atuin to read user config from ~/.config/atuin instead of forcing /etc/atuin
  environment.variables.ATUIN_CONFIG_DIR = lib.mkForce null;

  # Host packages
  environment.systemPackages = [
    (pkgs.btop.override {rocmSupport = true;})
    (pkgs.google-cloud-sdk.withExtraComponents [pkgs.google-cloud-sdk.components.gke-gcloud-auth-plugin])
    self.packages.${pkgs.stdenv.hostPlatform.system}.google-colab-cli
  ];

  # Authorized SSH keys for homelab
  users.users.johannes.openssh.authorizedKeys.keys = [
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPQqC5ARFNlBdg57mKQfe8K30sWVE2UO+ytPiyeL0DCi johannes@tab-s7"
  ];

  # --- Per-host SOPS Secrets ---
  sops = {
    defaultSopsFile = ../../secrets/homelab.yaml;
    age.sshKeyPaths = ["/persist/etc/ssh/ssh_host_ed25519_key"];
    secrets = {
      "agent_dispatcher/github_app_private_key" = {};
      "restic/htpasswd" = {
        owner = "restic";
        group = "restic";
        mode = "0400";
      };
      "restic/personal_laptop_password" = {
        owner = "restic";
        group = "restic";
        mode = "0400";
      };
      "dovecot/passwd" = {
        owner = "dovecot2";
        group = "dovecot2";
        mode = "0400";
      };
      "restic/homelab_mail_password" = {
        mode = "0400";
      };
      # "dealscout/admin_ingest_token" = {
      #   mode = "0400";
      # };
    };
  };

  # State version
  system.stateVersion = "24.11";
}
