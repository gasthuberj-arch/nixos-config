{pkgs, ...}: {
  # Share moon task results between qualitatio worktrees, in the main
  # checkout's cache. Needs both: with only the first, nothing is reused.
  # Both are experimental in moon; `moon run --force` bypasses a bad hit.
  # https://github.com/Datagon-AI-GmbH/qualitatio/pull/5819
  home.sessionVariables = {
    MOON_CACHE_SHARED_WORKTREE_CACHE = "true";
    MOON_EXPERIMENT_CAS_OUTPUTS_CACHE = "true";
  };

  home.packages = with pkgs; [
    microsoft-edge
    lastpass-cli

    # crane/gcrane: registry work (copy, digest, config, layer inspect)
    # without a Docker daemon or a local image pull.
    go-containerregistry
  ];
}
