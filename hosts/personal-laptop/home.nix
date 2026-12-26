{
  lib,
  pkgs,
  self,
  ...
}: {
  imports = [
    ../../modules/home/common.nix
  ];

  home.username = "johannes";
  home.homeDirectory = "/home/johannes";
  home.stateVersion = "25.11";

  home.packages = with pkgs; [
    (google-cloud-sdk.withExtraComponents [google-cloud-sdk.components.gke-gcloud-auth-plugin])
    self.packages.${pkgs.stdenv.hostPlatform.system}.google-colab-cli
    moonlight-qt
    signal-desktop
  ];

  programs.zsh.shellAliases.rebuild = "sudo nixos-rebuild switch --flake /home/johannes/config/nixos-config#personal-laptop";

  programs.git = {
    enable = true;
    signing = {
      key = "~/.ssh/id_ed25519.pub";
      signByDefault = true;
    };
    settings = {
      user = {
        name = "Johannes Gasthuber";
        email = "gasthuber.j@gmail.com";
      };
      gpg = {
        format = "ssh";
        ssh.allowedSignersFile = "~/.ssh/allowed_signers";
      };
    };
  };

  home.activation.createGitAllowedSigners = lib.hm.dag.entryAfter ["writeBoundary"] ''
    if [ -f "$HOME/.ssh/id_ed25519.pub" ]; then
      echo "$(git config --global user.email) $(cat "$HOME/.ssh/id_ed25519.pub")" > "$HOME/.ssh/allowed_signers"
    fi
  '';
}
