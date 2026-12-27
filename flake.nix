{
  description = "NixOS server configuration";

  nixConfig = {
    extra-substituters = [
      "https://nixos-raspberrypi.cachix.org"
    ];
    extra-trusted-public-keys = [
      "nixos-raspberrypi.cachix.org-1:4iMO9LXa8BqhU+Rpg6LQKiGa2lsNh/j2oiYLNOQ5sPI="
    ];
  };

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-26.05";
    nixpkgs-unstable.url = "github:nixos/nixpkgs/nixos-unstable";
    nixos-raspberrypi.url = "github:nvmd/nixos-raspberrypi/main";

    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    impermanence = {
      url = "github:nix-community/impermanence";
    };

    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    home-manager = {
      url = "github:nix-community/home-manager/release-26.05";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    git-hooks = {
      url = "github:cachix/git-hooks.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    jetpack-nixos = {
      url = "github:anduril/jetpack-nixos";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    microvm = {
      url = "github:microvm-nix/microvm.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    edge-anonymizer = {
      url = "github:gasthuberj-arch/edge-anonymizer";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.jetpack-nixos.follows = "jetpack-nixos";
      inputs.git-hooks.follows = "git-hooks";
    };
  };

  outputs = {
    self,
    nixpkgs,
    nixpkgs-unstable,
    nixos-raspberrypi,
    disko,
    sops-nix,
    git-hooks,
    jetpack-nixos,
    edge-anonymizer,
    ...
  } @ inputs: let
    system = "x86_64-linux";
    rpiSystem = "aarch64-linux";

    pkgs = import nixpkgs {
      inherit system;
      config = {
        allowUnfree = true;
        allowUnfreePredicate = _: true;
      };
    };

    pkgs-unstable = import nixpkgs-unstable {
      inherit system;
      config = {
        allowUnfree = true;
        allowUnfreePredicate = _: true;
      };
    };

    pkgs-unstable-aarch64 = import nixpkgs-unstable {
      system = "aarch64-linux";
      config = {
        allowUnfree = true;
        allowUnfreePredicate = _: true;
      };
    };

    # Ephemeral agent microVM in interactive sandbox mode (no job share, no network)
    agentSandbox = nixpkgs.lib.nixosSystem {
      inherit system;
      specialArgs = {inherit inputs pkgs-unstable;};
      modules = [
        inputs.microvm.nixosModules.microvm
        ./modules/microvms/agent-worker.nix
      ];
    };
  in {
    # Pre-commit & CI quality checks
    checks.${system} = {
      pre-commit-check = git-hooks.lib.${system}.run {
        src = ./.;
        hooks = {
          alejandra.enable = true;
          deadnix.enable = true;
          statix.enable = true;
          shellcheck = {
            enable = true;
            excludes = ["^\\.agents/"];
            args = ["--severity=warning"];
          };
          gitleaks = {
            enable = true;
          };
          no-device-allow-globs = {
            enable = true;
            name = "no-device-allow-globs";
            description = "Disallow /dev/* globs in systemd DeviceAllow entries";
            files = "\\.nix$";
            entry = "${pkgs.writeShellScript "no-device-allow-globs" ''
              set -euo pipefail
              exec ${pkgs.gawk}/bin/awk '
                /DeviceAllow[[:space:]]*=/ { in_da = 1 }
                in_da && /\/dev\/[^"[:space:]]*\*/ {
                  print FILENAME ":" FNR ": invalid glob in DeviceAllow= (use char-* classes or exact paths): " $0 > "/dev/stderr"
                  bad = 1
                }
                in_da && /;/ { in_da = 0 }
                END { exit bad }
              ' "$@"
            ''}";
          };
          ruff = {
            enable = true;
            name = "ruff";
            description = "Lint Python scripts with ruff";
            files = "\\.py$";
            excludes = ["^\\.agents/"];
            entry = "${pkgs.ruff}/bin/ruff check";
          };
        };
      };
      edge-anonymizer = self.packages.${system}.edge-anonymizer;
      spaces-gateway = self.packages.${system}.spaces-gateway;
    };

    # Development shells
    devShells.${system} = {
      default = let
        preCommit = self.checks.${system}.pre-commit-check;
      in
        pkgs.mkShell {
          shellHook = ''
            ${preCommit.shellHook}
            # git-hooks.nix only GC-roots .pre-commit-config.yaml (the hook binaries), not prek itself.
            # Pin the prek runner too so periodic nix.gc cannot break .git/hooks/pre-commit.
            if git_common_dir=$(${preCommit.config.gitPackage}/bin/git rev-parse --path-format=absolute --git-common-dir 2>/dev/null); then
              prek_root="$git_common_dir/prek-gc-root"
              if [ ! -e "$prek_root" ] || [ "$(readlink "$prek_root" 2>/dev/null)" != "${preCommit.config.package}" ]; then
                [ -L "$prek_root" ] && rm -f "$prek_root"
                nix-store --add-root "$prek_root" --indirect --realise "${preCommit.config.package}" >/dev/null
              fi
            fi
          '';
          buildInputs = preCommit.enabledPackages;
        };

      edge-anonymizer = edge-anonymizer.devShells.${system}.default;
    };

    # NixOS configurations
    nixosConfigurations = {
      # Homelab server with two-tier ZFS storage
      homelab = nixpkgs.lib.nixosSystem {
        inherit system;
        specialArgs = {
          inherit inputs pkgs-unstable self;
        };
        modules = [
          # Disk configuration
          disko.nixosModules.disko

          # Secrets management
          sops-nix.nixosModules.sops

          # Host-specific configuration
          ./hosts/homelab/configuration.nix
        ];
      };

      # Installation ISO with homelab config
      homelab-installer = nixpkgs.lib.nixosSystem {
        inherit system;
        specialArgs = {
          inherit inputs pkgs-unstable;
        };
        modules = [
          "${nixpkgs}/nixos/modules/installer/cd-dvd/installation-cd-minimal.nix"

          # Include disko on the ISO
          disko.nixosModules.disko

          {
            boot.zfs.forceImportRoot = false;

            # Pre-configure the installer with your settings
            environment.systemPackages = with pkgs; [
              git
              vim
              tmux
              htop
            ];

            # Enable flakes
            nix.settings.experimental-features = ["nix-command" "flakes"];

            # Pre-load your config
            environment.etc."nixos-config".source = self;
          }
        ];
      };

      rpi5 = nixos-raspberrypi.lib.nixosSystem {
        system = rpiSystem;
        specialArgs = inputs // {inherit nixos-raspberrypi;};
        modules = [
          sops-nix.nixosModules.sops
          ./hosts/rpi5/configuration.nix
        ];
      };

      work-laptop = nixpkgs.lib.nixosSystem {
        inherit system;
        specialArgs = {
          inherit inputs pkgs-unstable self;
        };
        modules = [
          disko.nixosModules.disko
          sops-nix.nixosModules.sops
          ./hosts/work-laptop/configuration.nix
          inputs.home-manager.nixosModules.home-manager
          {
            home-manager.useGlobalPkgs = true;
            home-manager.useUserPackages = true;
            home-manager.backupFileExtension = "backup";
            home-manager.extraSpecialArgs = {
              inherit self inputs pkgs-unstable;
            };
            home-manager.users.johannes = import ./hosts/work-laptop/home.nix;
          }
        ];
      };

      personal-laptop = nixpkgs.lib.nixosSystem {
        inherit system;
        specialArgs = {
          inherit inputs pkgs-unstable self;
        };
        modules = [
          disko.nixosModules.disko
          sops-nix.nixosModules.sops
          ./hosts/personal-laptop/configuration.nix
          inputs.home-manager.nixosModules.home-manager
          {
            home-manager.useGlobalPkgs = true;
            home-manager.useUserPackages = true;
            home-manager.backupFileExtension = "backup";
            home-manager.extraSpecialArgs = {
              inherit self inputs pkgs-unstable;
            };
            home-manager.users.johannes = import ./hosts/personal-laptop/home.nix;
          }
        ];
      };

      orin-nx = nixpkgs.lib.nixosSystem {
        system = "aarch64-linux";
        specialArgs = {
          inherit inputs self;
          pkgs-unstable = pkgs-unstable-aarch64;
        };
        modules = [
          sops-nix.nixosModules.sops
          jetpack-nixos.nixosModules.default
          ./hosts/orin-nx/configuration.nix
        ];
      };
    };
    formatter.x86_64-linux = pkgs.writeShellScriptBin "alejandra" ''
      if [ "$#" -eq 0 ]; then
        exec ${pkgs.alejandra}/bin/alejandra .
      else
        exec ${pkgs.alejandra}/bin/alejandra "$@"
      fi
    '';
    # Package outputs
    packages.x86_64-linux = {
      iso = self.nixosConfigurations.homelab-installer.config.system.build.isoImage;
      rpi5-sd-image = self.nixosConfigurations.rpi5.config.system.build.sdImage;
      orin-nx-flash = self.nixosConfigurations.orin-nx.config.system.build.flashScript;
      antigravity = pkgs.callPackage ./pkgs/antigravity.nix {};
      agy = self.packages.x86_64-linux.antigravity;
      google-colab-cli = pkgs.callPackage ./pkgs/google-colab-cli.nix {};
      spaces-gateway = pkgs.callPackage ./pkgs/spaces-gateway {};
      edge-anonymizer = edge-anonymizer.packages.${system}.edge-anonymizer;
      edge-anonymizer-models = edge-anonymizer.packages.${system}.models;
      edge-anonymizer-dashboard = edge-anonymizer.packages.${system}.dashboard;
      agent-vm-sandbox = pkgs.callPackage ./pkgs/agent-vm-launcher.nix {
        name = "agent-vm-sandbox";
        vm = agentSandbox;
      };
    };

    packages.aarch64-linux = {
      edge-anonymizer = edge-anonymizer.packages.aarch64-linux.edge-anonymizer;
      edge-anonymizer-models = edge-anonymizer.packages.aarch64-linux.models;
    };
  };
}
