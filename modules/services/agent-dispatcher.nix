# Agent orbs + batch issue dispatcher (host control plane, ADR-0005/0006).
#
# The interesting logic lives in plain files next to this module:
#   agent-dispatcher/isolation.nft             egress firewall for the VM bridge
#   agent-dispatcher/agent_security_common.py  shared policy types, matcher, IPC
#   agent-dispatcher/agent-kill-switch.py      per-slot containment & metrics
#   agent-dispatcher/agent-policy-watcher.py   DNS anomaly & quota watcher
#   agent-dispatcher/proxy-policy-addon.py     mitmdump L7/SSRF/secretless addon
#   agent-dispatcher/mint-github-app-token.sh  1-hour single-repo GitHub tokens
#   agent-dispatcher/orb.sh                    `orb`: spawn/pause/delete/attach
#   agent-dispatcher/agent-dispatch-once.sh    one issue -> batch orb -> PR
#   agent-dispatcher/agent-dispatch-poll.sh    timer: parallel, blocker-aware poller
#   agent-dispatcher/dispatch_helpers.py       spec rendering, blockers, slots
#
# With only `enable = true` you get the isolated network and `sudo orb`
# (no GitHub secrets needed; orbs then have no GitHub token). Set the GitHub
# App options to give orbs tokens, plus `repositories` for issue polling.
#
# Manual state under /persist/orbs (root, 0700):
#   ssh/id_ed25519   generated on first use; its .pub goes to every orb
#   agy-cred/        logged-in agy ~/.gemini contents (or HOME/.gemini),
#                    copied into orbs of `orbs.agyRepos` only
{
  config,
  lib,
  pkgs,
  pkgs-unstable,
  inputs,
  mkHardenedService,
  ...
}: let
  cfg = config.homelab.services.agentDispatcher;
  orbCfg = config.homelab.services.orbs;

  runDir = "/run/agent-dispatcher";
  orbStateRoot = "/persist/orbs";
  vmUser = "agent-vm";
  proxyUser = "agent-proxy";
  zfsParent = "rpool/orbs";
  zfsQuota = "20G";
  bridge = "br-agent";
  bridgeIp = "10.240.0.1";
  proxyCaDir = "${runDir}/proxy-ca";
  proxyCaCertFile = "${proxyCaDir}/mitmproxy-ca-cert.pem";
  githubApp = cfg.githubAppId != null && cfg.githubAppInstallationId != null && cfg.githubPrivateKeyFile != null;

  allAllowedHosts = lib.unique (cfg.proxy.allowedHosts ++ cfg.proxy.extraAllowedHosts);
  nftsetDomains = lib.unique (
    lib.filter (d: d != "") (
      map (h: lib.removePrefix "*." (lib.toLower h)) allAllowedHosts
    )
  );

  # One evaluated guest per slot: microvm.nix bakes TAP, MAC, CID and share
  # paths into the runner at eval time, so slots are separate systems.
  slots = lib.range 1 orbCfg.maxConcurrent;
  mkSlot = n: let
    vm = inputs.nixpkgs.lib.nixosSystem {
      inherit (pkgs.stdenv.hostPlatform) system;
      specialArgs = {inherit inputs pkgs-unstable;};
      modules = [
        inputs.microvm.nixosModules.microvm
        ../microvms/agent-worker.nix
        {
          agentWorker = {
            slot = n;
            network.dns =
              if cfg.monitoring.enable
              then [bridgeIp]
              else ["1.1.1.1" "9.9.9.9"];
            proxy = {
              enable = cfg.proxy.enable;
              url = "http://${bridgeIp}:${toString cfg.proxy.port}";
            };
            inherit (cfg.worker) vcpu memMb agentBackend agyModel agentPackages customAgentCommand;
          };
        }
      ];
    };
  in {
    inherit vm;
    inherit (vm.config.agentWorker) derived;
    launcher = pkgs.callPackage ../../pkgs/agent-vm-launcher.nix {
      name = "orb-slot${toString n}-vm";
      inherit vm;
    };
  };
  slotVms = lib.genAttrs (map toString slots) (n: mkSlot (lib.toInt n));
  slotList = lib.attrValues slotVms;
  taps = map (s: s.derived.tapId) slotList;
  # virtiofsd runs as agent-vm, so the guest sees every shared file as owned
  # by agent-vm's ids; they are taken from the guest's `user`.
  guestUsers = slotVms."1".vm.config.users;
  vmUid = guestUsers.users.user.uid;
  vmGid = guestUsers.groups.user.gid;

  # Everything orb.sh and the security daemons know about a slot comes from
  # the evaluated guest.
  slotsJson = pkgs.writeText "orb-slots.json" (builtins.toJSON (lib.mapAttrs (_: s: {
      launcher = lib.getExe s.launcher;
      inherit (s.derived) slotDir jobDir workspaceDir stateDir vsockSocket ip tapId;
    })
    slotVms));
  orbRunDir = dirOf slotVms."1".derived.slotDir;

  slotQuotaDefs =
    lib.concatMapStringsSep "\n  " (s: ''
      quota slot${toString s.derived.slot}_egress {
        over ${toString cfg.monitoring.egressQuotaMb} mbytes
      }
    '')
    slotList;

  slotQuotaRules =
    lib.concatMapStringsSep "\n    " (s: ''
      iifname "${bridge}" ip saddr ${s.derived.ip} quota name "slot${toString s.derived.slot}_egress" jump quota_drop_log
    '')
    slotList;

  isolationNft = pkgs.replaceVars ./agent-dispatcher/isolation.nft {
    SLOT_QUOTA_DEFS = slotQuotaDefs;
    SLOT_QUOTA_RULES = slotQuotaRules;
    MAX_CONN_RATE = toString cfg.monitoring.maxConnRatePerMin;
    QUOTA_VERDICT =
      if cfg.proxy.enforceMode == "monitor"
      then "counter"
      else "counter drop";
    DNS_REDIRECT_RULE =
      if cfg.monitoring.enable
      then ''iifname "${bridge}" ip daddr != ${bridgeIp} meta l4proto { tcp, udp } th dport 53 counter redirect to :${toString cfg.monitoring.dnsPort} comment "Redirect hardcoded DNS to host proxy"''
      else "";
    DNS_INPUT_RULE =
      if cfg.monitoring.enable
      then ''iifname "${bridge}" ip daddr ${bridgeIp} meta l4proto { tcp, udp } th dport ${toString cfg.monitoring.dnsPort} counter accept comment "VM -> host DNS proxy"''
      else "";
    DNS_FORWARD_RULE =
      if cfg.monitoring.enable
      then ""
      else ''iifname "${bridge}" ip daddr { 1.1.1.1, 9.9.9.9 } meta l4proto { tcp, udp } th dport 53 counter accept comment "VM -> public DNS"'';
    PROXY_INPUT_RULE =
      if cfg.proxy.enable
      then ''iifname "${bridge}" ip daddr ${bridgeIp} tcp dport ${toString cfg.proxy.port} counter accept comment "VM -> host inspection proxy"''
      else "";
    FORWARD_WEB_RULE =
      if cfg.proxy.enable
      then ""
      else if cfg.monitoring.enable && cfg.monitoring.strictDnsAllowlist
      then ''iifname "${bridge}" ip daddr @allowed_v4 tcp dport { 80, 443 } counter accept comment "VM -> allowlisted http(s) (no proxy)"''
      else ''iifname "${bridge}" tcp dport { 80, 443 } counter accept comment "VM -> http(s) (no proxy)"'';
    PROXY_OUTPUT_RULES =
      if cfg.proxy.enable
      then ''
        meta skuid "${proxyUser}" oifname "${bridge}" ip daddr 10.240.0.0/24 ct state established,related counter accept comment "Proxy -> orb responses only"
        meta skuid "${proxyUser}" ip daddr { 127.0.0.1, 127.0.0.53 } meta l4proto { tcp, udp } th dport 53 counter accept comment "Proxy -> local host DNS resolver only"
        meta skuid "${proxyUser}" meta nfproto ipv6 limit rate 10/second log prefix "agent-proxy-ssrf6: "
        meta skuid "${proxyUser}" meta nfproto ipv6 counter drop comment "Proxy -> IPv6 SSRF blocked"
        meta skuid "${proxyUser}" ip daddr @blocked_v4 limit rate 10/second log prefix "agent-proxy-ssrf4: "
        meta skuid "${proxyUser}" ip daddr @blocked_v4 counter drop comment "Proxy -> LAN / tailnet / loopback SSRF blocked"
      ''
      else "";
  };

  watcherConfig = pkgs.writeText "agent-watcher-config.json" (builtins.toJSON {
    run_dir = runDir;
    slots_json = "${slotsJson}";
    socket_path = "${runDir}/killswitch.sock";
    dns_unit = "agent-dispatcher-dns.service";
    nft_table = "inet agent-isolation";
    enforce_mode = cfg.proxy.enforceMode;
    strict_dns_allowlist = cfg.monitoring.strictDnsAllowlist;
    allowed_domains = allAllowedHosts;
    max_fqdn_length = cfg.monitoring.maxFqdnLength;
    max_label_length = cfg.monitoring.maxLabelLength;
    max_label_entropy = cfg.monitoring.maxLabelEntropy;
    max_queries_per_window = cfg.monitoring.maxQueriesPer10s;
    max_nxdomain_per_window = cfg.monitoring.maxNxdomainPer10s;
  });

  proxyConfig = pkgs.writeText "agent-proxy-config.json" (builtins.toJSON {
    socket_path = "${runDir}/killswitch.sock";
    secrets_dir = "${runDir}/proxy-secrets";
    slots_json = "${slotsJson}";
    enforce_mode = cfg.proxy.enforceMode;
    secretless_guest = cfg.proxy.secretlessGuest;
    kill_on_tls_pinning = cfg.proxy.killOnTlsPinning;
    allow_github_graphql = cfg.proxy.allowGithubGraphql;
    max_body_size_mb = cfg.proxy.maxBodySizeMb;
    llm_api_host = cfg.proxy.llmApiHost;
    llm_auth_header = cfg.proxy.llmAuthHeader;
    llm_auth_prefix = cfg.proxy.llmAuthPrefix;
    llm_max_upload_mb = cfg.proxy.llmMaxUploadMb;
    github_max_upload_mb = cfg.proxy.githubMaxUploadMb;
    external_single_upload_mb = cfg.proxy.externalSingleUploadMb;
    external_total_upload_mb = cfg.proxy.externalTotalUploadMb;
    allowed_hosts = allAllowedHosts;
  });

  securityUnits =
    lib.optionals cfg.monitoring.enable [
      "agent-dispatcher-dns.service"
      "agent-dispatcher-killswitch.service"
      "agent-dispatcher-watcher.service"
    ]
    ++ lib.optional cfg.proxy.enable "agent-dispatcher-proxy.service";

  networkScript =
    ''
      ip link show ${bridge} >/dev/null 2>&1 || ip link add ${bridge} type bridge
      ip addr replace ${bridgeIp}/24 dev ${bridge}
      ip link set ${bridge} up
    ''
    + lib.concatMapStrings (s: let
      inherit (s.derived) tapId;
    in ''
      ip link show ${tapId} >/dev/null 2>&1 || \
        ip tuntap add name ${tapId} mode tap user ${vmUser} \
          ${lib.optionalString s.vm.config.microvm.declaredRunner.passthru.tapMultiQueue "multi_queue"}
      ip link set ${tapId} master ${bridge} up
    '')
    slotList
    + ''
      saved_kill_src=""
      if nft list set inet agent-isolation kill_src >/dev/null 2>&1; then
        saved_kill_src=$(nft -j list set inet agent-isolation kill_src 2>/dev/null | \
          jq -r '.nftables[] | select(.set) | .set.elem // [] | map(if type == "string" then . else empty end) | join(", ")')
      fi
      nft -f ${isolationNft}
      if [ -n "$saved_kill_src" ]; then
        nft add element inet agent-isolation kill_src "{ $saved_kill_src }"
      fi
    '';

  mintToken = pkgs.writeShellApplication {
    name = "mint-github-app-token";
    runtimeInputs = with pkgs; [openssl curl jq coreutils];
    runtimeEnv = {
      GITHUB_APP_ID = toString cfg.githubAppId;
      GITHUB_APP_INSTALLATION_ID = toString cfg.githubAppInstallationId;
      GITHUB_APP_KEY_FILE = toString cfg.githubPrivateKeyFile;
    };
    text = builtins.readFile ./agent-dispatcher/mint-github-app-token.sh;
  };

  dispatchHelpers = ./agent-dispatcher/dispatch_helpers.py;

  orb = pkgs.writeShellApplication {
    name = "orb";
    runtimeInputs =
      lib.optional githubApp mintToken
      ++ [config.boot.zfs.package]
      ++ (with pkgs; [jq coreutils findutils gnused util-linux systemd nftables iproute2 openssl openssh python3]);
    runtimeEnv = {
      ORB_SLOTS_JSON = slotsJson;
      ORB_RUN_DIR = orbRunDir;
      ORB_STATE_ROOT = orbStateRoot;
      AGENT_RUN_DIR = runDir;
      DISPATCH_HELPERS = dispatchHelpers;
      PROXY_USER = proxyUser;
      MONITORING_ENABLED = lib.boolToString cfg.monitoring.enable;
      PROXY_ENABLED = lib.boolToString cfg.proxy.enable;
      SECRETLESS_GUEST = lib.boolToString cfg.proxy.secretlessGuest;
      PROXY_CA_CERT_FILE = proxyCaCertFile;
      ZFS_PARENT = zfsParent;
      ZFS_QUOTA = zfsQuota;
      VM_USER = vmUser;
      VM_UID = toString vmUid;
      VM_GID = toString vmGid;
      TIMEOUT_SECONDS = toString cfg.worker.timeoutSeconds;
      SSH_PROXY = "${config.systemd.package}/lib/systemd/systemd-ssh-proxy";
      MEMORY_MAX = "${toString (cfg.worker.memMb + 512)}M";
      CPU_QUOTA = "${toString (cfg.worker.vcpu * 100)}%";
      GITHUB_APP =
        if githubApp
        then "1"
        else "0";
      AGY_REPOS = lib.concatStringsSep " " orbCfg.agyRepos;
      LLM_API_KEY_FILE = toString cfg.llmApiKeyFile;
      LLM_API_KEY_ENV = cfg.llmApiKeyEnvVar;
    };
    # jq programs are single-quoted on purpose; their $vars are jq's.
    excludeShellChecks = ["SC2016"];
    text = builtins.readFile ./agent-dispatcher/orb.sh;
  };

  dispatchOnce = pkgs.writeShellApplication {
    name = "agent-dispatch-once";
    runtimeInputs = [mintToken orb] ++ (with pkgs; [gh jq coreutils python3]);
    runtimeEnv = {
      RUN_DIR = runDir;
      TRIGGER_LABEL = cfg.triggerLabel;
      DISPATCH_HELPERS = dispatchHelpers;
    };
    text = builtins.readFile ./agent-dispatcher/agent-dispatch-once.sh;
  };

  dispatchPoll = pkgs.writeShellApplication {
    name = "agent-dispatch-poll";
    runtimeInputs = [mintToken orb] ++ (with pkgs; [gh jq coreutils python3 systemd]);
    runtimeEnv = {
      REPOSITORIES = lib.concatStringsSep " " cfg.repositories;
      TRIGGER_LABEL = cfg.triggerLabel;
      ORB_SLOTS_JSON = slotsJson;
      DISPATCH_HELPERS = dispatchHelpers;
      DISPATCH_ONCE_BIN = lib.getExe dispatchOnce;
    };
    text = builtins.readFile ./agent-dispatcher/agent-dispatch-poll.sh;
  };

  # Secrets are runtime paths (sops-nix), never Nix paths: a Nix path literal
  # would copy the secret into the world-readable /nix/store.
  secretPath = lib.types.nullOr (lib.types.strMatching "/.*");
in {
  options.homelab.services.agentDispatcher = {
    enable = lib.mkEnableOption "ephemeral microVM GitHub issue agent dispatcher";

    pollInterval = lib.mkOption {
      type = lib.types.str;
      default = "60s";
      description = "How often to poll `repositories` for issues labelled `triggerLabel`.";
    };
    triggerLabel = lib.mkOption {
      type = lib.types.str;
      default = "ready-for-agent";
    };
    repositories = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      example = ["gasthuberj-arch/nixos-config"];
      description = "OWNER/REPO list to poll. Empty disables the timer.";
    };

    githubAppId = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
    };
    githubAppInstallationId = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
    };
    githubPrivateKeyFile = lib.mkOption {
      type = secretPath;
      default = null;
      description = "Runtime path of the GitHub App PEM key (e.g. a sops-nix secret).";
    };
    llmApiKeyFile = lib.mkOption {
      type = secretPath;
      default = null;
      description = "Runtime path of the API key for the agent CLI.";
    };
    llmApiKeyEnvVar = lib.mkOption {
      type = lib.types.str;
      default = "ANTHROPIC_API_KEY";
    };

    worker = {
      vcpu = lib.mkOption {
        type = lib.types.int;
        default = 4;
      };
      memMb = lib.mkOption {
        type = lib.types.int;
        default = 4096;
      };
      timeoutSeconds = lib.mkOption {
        type = lib.types.int;
        default = 1800;
        description = "Wall-clock limit for batch orbs. Interactive orbs have none.";
      };
      agentBackend = lib.mkOption {
        type = lib.types.enum ["antigravity" "claude-code" "opencode" "aider" "custom"];
        default = "antigravity";
      };
      agyModel = lib.mkOption {
        type = lib.types.str;
        default = "Orchestrator (Neon)";
        description = "Default model for agy inside worker orbs (interactive and batch).";
      };
      agentPackages = lib.mkOption {
        type = lib.types.listOf lib.types.package;
        default = [];
        example = lib.literalExpression "[ pkgs.claude-code ]";
      };
      customAgentCommand = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
      };
    };

    monitoring = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable dedicated host DNS proxy, nftables per-slot quotas/conntrack accounting, anomaly watcher, and automated kill-switch.";
      };
      egressQuotaMb = lib.mkOption {
        type = lib.types.int;
        default = 500;
        description = "Hard per-slot egress byte quota enforced by nftables.";
      };
      maxConnRatePerMin = lib.mkOption {
        type = lib.types.int;
        default = 120;
        description = "New outbound connection rate threshold logged by nftables.";
      };
      dnsPort = lib.mkOption {
        type = lib.types.port;
        default = 53;
      };
      metricsPort = lib.mkOption {
        type = lib.types.port;
        default = 9815;
        description = "Localhost Prometheus /metrics port exposed by agent-dispatcher-killswitch.";
      };
      incidentLogDir = lib.mkOption {
        type = lib.types.str;
        default = "${runDir}/incidents";
        description = "Host-only directory for sanitized kill-switch incident bundles (tmpfs by default per ADR-0005).";
      };
      persistIncidents = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Opt in to registering incidentLogDir in homelab.persistence.directories.";
      };
      strictDnsAllowlist = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Trigger policy violation on DNS queries outside allowedHosts.";
      };
      maxFqdnLength = lib.mkOption {
        type = lib.types.int;
        default = 100;
      };
      maxLabelLength = lib.mkOption {
        type = lib.types.int;
        default = 45;
      };
      maxLabelEntropy = lib.mkOption {
        type = lib.types.float;
        default = 3.8;
      };
      maxQueriesPer10s = lib.mkOption {
        type = lib.types.int;
        default = 200;
      };
      maxNxdomainPer10s = lib.mkOption {
        type = lib.types.int;
        default = 20;
      };
      dnsUpstreams = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = ["1.1.1.1" "9.9.9.9"];
      };
    };

    proxy = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable mitmdump L7 inspection proxy and SSRF confinement for agent orbs.";
      };
      port = lib.mkOption {
        type = lib.types.port;
        default = 8080;
      };
      enforceMode = lib.mkOption {
        type = lib.types.enum ["kill" "block" "monitor"];
        default = "monitor";
        description = "Action taken when proxy or watcher detects a policy violation.";
      };
      secretlessGuest = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Keep real GitHub/LLM tokens on the host proxy and pass canary placeholders to the guest. Note: agy OAuth remains in guest tmpfs ~/.gemini.";
      };
      killOnTlsPinning = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Trigger the kill-switch immediately if a guest client fails TLS handshake against the proxy CA.";
      };
      allowGithubGraphql = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Allow pinned GitHub token injection on api.github.com/graphql (needed by gh pr create).";
      };
      maxBodySizeMb = lib.mkOption {
        type = lib.types.int;
        default = 512;
        description = "Max HTTP body size in MB for mitmdump (also caps streamed responses such as large cache.nixos.org NARs like gcc).";
      };
      llmApiHost = lib.mkOption {
        type = lib.types.str;
        default = "api.anthropic.com";
      };
      llmAuthHeader = lib.mkOption {
        type = lib.types.str;
        default = "x-api-key";
      };
      llmAuthPrefix = lib.mkOption {
        type = lib.types.str;
        default = "";
      };
      llmMaxUploadMb = lib.mkOption {
        type = lib.types.int;
        default = 50;
      };
      githubMaxUploadMb = lib.mkOption {
        type = lib.types.int;
        default = 100;
      };
      externalSingleUploadMb = lib.mkOption {
        type = lib.types.int;
        default = 1;
      };
      externalTotalUploadMb = lib.mkOption {
        type = lib.types.int;
        default = 10;
      };
      allowedHosts = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          "github.com"
          "api.github.com"
          "codeload.github.com"
          "objects.githubusercontent.com"
          "raw.githubusercontent.com"
          "release-assets.githubusercontent.com"
          "api.anthropic.com"
          "claude.ai"
          "claude.com"
          "platform.claude.com"
          "downloads.claude.ai"
          "*.googleapis.com"
          "accounts.google.com"
          "cache.nixos.org"
          "tarballs.nixos.org"
          "releases.nixos.org"
          "channels.nixos.org"
          "*.cachix.org"
          "registry.npmjs.org"
          "crates.io"
          "static.crates.io"
          "index.crates.io"
          "pypi.org"
          "files.pythonhosted.org"
          "proxy.golang.org"
          "sum.golang.org"
        ];
      };
      extraAllowedHosts = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [];
      };
    };
  };

  # Orbs are the VM layer under the dispatcher; enabled with it.
  options.homelab.services.orbs = {
    maxConcurrent = lib.mkOption {
      type = lib.types.ints.between 1 99;
      default = 4;
      description = "Slots = orbs running at once (interactive and batch share them).";
    };
    agyRepos = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = cfg.repositories;
      defaultText = lib.literalExpression "config.homelab.services.agentDispatcher.repositories";
      description = "OWNER/REPO or OWNER/* entries whose orbs get a copy of the agy credential (a Google refresh token).";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion =
          cfg.repositories
          == []
          || (cfg.githubAppId != null && cfg.githubAppInstallationId != null && cfg.githubPrivateKeyFile != null);
        message = "homelab.services.agentDispatcher: repositories needs githubAppId, githubAppInstallationId and githubPrivateKeyFile";
      }
    ];

    users.users.${vmUser} = {
      isSystemUser = true;
      uid = vmUid;
      group = vmUser;
    };
    users.groups.${vmUser}.gid = vmGid;

    users.users.${proxyUser} = {
      isSystemUser = true;
      group = proxyUser;
    };
    users.groups.${proxyUser} = {};

    homelab.persistence.directories = lib.optional cfg.monitoring.persistIncidents cfg.monitoring.incidentLogDir;

    environment.systemPackages = [
      orb
      dispatchOnce
      mintToken
      pkgs.nftables
      (pkgs.callPackage ../../pkgs/antigravity.nix {})
    ];

    systemd.tmpfiles.rules =
      [
        "d ${orbStateRoot} 0700 root root -"
        "d ${orbStateRoot}/agy-cred 0700 root root -"
        "d ${runDir} 0755 root root -"
        "d ${runDir}/slots 0750 root ${proxyUser} -"
        "d ${runDir}/proxy-secrets 0750 root ${proxyUser} -"
        "d ${runDir}/kill-reasons 0700 root root -"
        "d ${proxyCaDir} 0750 ${proxyUser} ${proxyUser} -"
      ]
      ++ lib.optional cfg.monitoring.enable "d ${cfg.monitoring.incidentLogDir} 0700 root root -";

    # --- Isolated network: bridge + one TAP per slot + firewall table -----
    boot.kernel.sysctl = {
      "net.ipv4.conf.all.forwarding" = lib.mkDefault true;
      "net.netfilter.nf_conntrack_acct" = lib.mkIf cfg.monitoring.enable (lib.mkDefault 1);
      "net.netfilter.nf_conntrack_timestamp" = lib.mkIf cfg.monitoring.enable (lib.mkDefault 1);
    };
    networking.networkmanager.unmanaged = [bridge] ++ taps;
    networking.firewall.interfaces.${bridge} = {
      allowedTCPPorts =
        lib.optional cfg.monitoring.enable cfg.monitoring.dnsPort
        ++ lib.optional cfg.proxy.enable cfg.proxy.port;
      allowedUDPPorts = lib.optional cfg.monitoring.enable cfg.monitoring.dnsPort;
    };

    systemd.services.agent-dispatcher-network = {
      description = "Isolated bridge, TAP and egress firewall for agent microVMs";
      wantedBy = ["multi-user.target"];
      after = ["network-pre.target"];
      path = with pkgs; [iproute2 nftables jq];
      # A restart on `switch` would run preStop and delete the TAPs under
      # running orbs. The script is idempotent, so a reload re-applies it and
      # preserves active kill_src entries.
      reloadIfChanged = true;
      reload = networkScript;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = networkScript;
      preStop = ''
        nft delete table inet agent-isolation || true
        ${lib.concatMapStrings (t: "ip link del ${t} || true\n") taps}
        ip link del ${bridge} || true
      '';
    };

    # --- Dedicated DNS proxy on br-agent (isolated from homelab split-DNS) -
    systemd.services.agent-dispatcher-dns = lib.mkIf cfg.monitoring.enable {
      description = "Dedicated logging DNS forwarder for agent orbs";
      wantedBy = ["multi-user.target"];
      requires = ["agent-dispatcher-network.service"];
      after = ["agent-dispatcher-network.service"];
      serviceConfig = mkHardenedService {
        extraConfig = {
          User = "nobody";
          Group = "nogroup";
          AmbientCapabilities = ["CAP_NET_BIND_SERVICE" "CAP_NET_ADMIN"];
          CapabilityBoundingSet = ["CAP_NET_BIND_SERVICE" "CAP_NET_ADMIN"];
          Restart = "on-failure";
          RestartSec = "2s";
          ExecStart = lib.concatStringsSep " " (
            [
              "${pkgs.dnsmasq}/bin/dnsmasq"
              "--keep-in-foreground"
              "--interface=${bridge}"
              "--except-interface=lo"
              "--bind-interfaces"
              "--listen-address=${bridgeIp}"
              "--port=${toString cfg.monitoring.dnsPort}"
              "--no-hosts"
              "--no-resolv"
              "--no-poll"
              "--cache-size=1000"
              "--log-facility=-"
              "--log-queries=extra"
            ]
            ++ map (u: "--server=${u}") cfg.monitoring.dnsUpstreams
            ++ map (d: "--nftset=/${d}/4#inet#agent-isolation#allowed_v4") nftsetDomains
          );
        };
      };
    };

    # --- Automated kill-switch daemon & Prometheus metrics exporter -------
    systemd.services.agent-dispatcher-killswitch = lib.mkIf cfg.monitoring.enable {
      description = "Automated multi-orb kill-switch and Prometheus metrics";
      wantedBy = ["multi-user.target"];
      requires = ["agent-dispatcher-network.service"];
      after = ["agent-dispatcher-network.service"];
      path = with pkgs; [nftables conntrack-tools iproute2 systemd];
      environment = {
        RUN_DIR = runDir;
        SOCKET_PATH = "${runDir}/killswitch.sock";
        SOCKET_GROUP = proxyUser;
        INCIDENT_LOG_DIR = cfg.monitoring.incidentLogDir;
        METRICS_PORT = toString cfg.monitoring.metricsPort;
        ORB_SLOTS_JSON = "${slotsJson}";
        PYTHONPATH = "${./agent-dispatcher}";
      };
      serviceConfig = mkHardenedService {
        readWritePaths = [runDir cfg.monitoring.incidentLogDir];
        extraConfig = {
          CapabilityBoundingSet = ["CAP_NET_ADMIN" "CAP_CHOWN" "CAP_FOWNER" "CAP_DAC_OVERRIDE" "CAP_KILL"];
          Restart = "on-failure";
          RestartSec = "2s";
          ExecStart = "${pkgs.python3}/bin/python3 ${./agent-dispatcher/agent-kill-switch.py}";
        };
      };
    };

    # --- DNS anomaly & per-slot nftables quota watcher --------------------
    systemd.services.agent-dispatcher-watcher = lib.mkIf cfg.monitoring.enable {
      description = "DNS anomaly and per-slot nftables quota watcher for agent orbs";
      wantedBy = ["multi-user.target"];
      requires = ["agent-dispatcher-killswitch.service" "agent-dispatcher-dns.service"];
      after = ["agent-dispatcher-killswitch.service" "agent-dispatcher-dns.service"];
      path = with pkgs; [nftables systemd];
      environment = {
        AGENT_WATCHER_CONFIG = watcherConfig;
        PYTHONPATH = "${./agent-dispatcher}";
      };
      serviceConfig = mkHardenedService {
        readWritePaths = [runDir];
        extraConfig = {
          DynamicUser = true;
          SupplementaryGroups = ["systemd-journal" proxyUser];
          AmbientCapabilities = ["CAP_NET_ADMIN"];
          CapabilityBoundingSet = ["CAP_NET_ADMIN"];
          Restart = "on-failure";
          RestartSec = "2s";
          ExecStart = "${pkgs.python3}/bin/python3 ${./agent-dispatcher/agent-policy-watcher.py}";
        };
      };
    };

    # --- MITM inspection & Secretless Guest proxy -------------------------
    systemd.services.agent-dispatcher-proxy = lib.mkIf cfg.proxy.enable {
      description = "MITM inspection and credential-injection proxy for agent orbs";
      wantedBy = ["multi-user.target"];
      requires =
        ["agent-dispatcher-network.service"]
        ++ lib.optional cfg.monitoring.enable "agent-dispatcher-killswitch.service";
      after =
        ["agent-dispatcher-network.service"]
        ++ lib.optional cfg.monitoring.enable "agent-dispatcher-killswitch.service";
      path = with pkgs; [openssl coreutils];
      environment = {
        AGENT_PROXY_CONFIG = proxyConfig;
        HOME = proxyCaDir;
        PYTHONPATH = "${./agent-dispatcher}";
      };
      preStart = ''
        mkdir -p ${proxyCaDir}
        chmod 0750 ${proxyCaDir}
        if [ ! -s ${proxyCaDir}/mitmproxy-ca.pem ] || [ ! -s ${proxyCaCertFile} ]; then
          tmp=$(mktemp -d)
          trap 'rm -rf "$tmp"' EXIT
          openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 3650 \
            -subj "/CN=agent-dispatcher-proxy CA" \
            -addext "basicConstraints=critical,CA:TRUE" \
            -addext "keyUsage=critical,keyCertSign,cRLSign" \
            -keyout "$tmp/key.pem" \
            -out "$tmp/cert.pem"
          cat "$tmp/key.pem" "$tmp/cert.pem" > ${proxyCaDir}/mitmproxy-ca.pem
          cp "$tmp/cert.pem" ${proxyCaCertFile}
          chmod 0600 ${proxyCaDir}/mitmproxy-ca.pem
          chmod 0644 ${proxyCaCertFile}
        fi
      '';
      serviceConfig = mkHardenedService {
        allowJit = true;
        readWritePaths = [runDir];
        extraConfig = {
          User = proxyUser;
          Group = proxyUser;
          RuntimeDirectory = "agent-dispatcher/proxy-ca";
          RuntimeDirectoryMode = "0750";
          RuntimeDirectoryPreserve = "yes";
          Restart = "on-failure";
          RestartSec = "2s";
          ExecStart = lib.concatStringsSep " " [
            "${pkgs.mitmproxy}/bin/mitmdump"
            "--mode regular@${bridgeIp}:${toString cfg.proxy.port}"
            "--set confdir=${proxyCaDir}"
            "--set connection_strategy=eager"
            "--set body_size_limit=${toString cfg.proxy.maxBodySizeMb}m"
            "--set block_global=false"
            "-s ${./agent-dispatcher/proxy-policy-addon.py}"
          ];
        };
      };
    };

    # --- Orbs: parent dataset, ssh key, reboot recovery -------------------
    # After a reboot /run is empty, so every "running" entry is stale: it is
    # marked paused (orbs never auto-start, ADR-0006).
    systemd.services.orbs-init = {
      description = "Prepare agent orb storage and mark orbs from before the boot paused";
      wantedBy = ["multi-user.target"];
      after = ["zfs-import.target" "local-fs.target"];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${lib.getExe orb} _boot";
      };
    };

    # Expire idle orbs, purge trash, reap orphans (ADR-0006). Named orbs-*
    # because orb-<id> is the namespace of the orbs' own units.
    systemd.services.orbs-gc = {
      description = "Garbage-collect agent orbs";
      requires = ["orbs-init.service"];
      after = ["orbs-init.service"];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${lib.getExe orb} gc";
      };
    };
    systemd.timers.orbs-gc = {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnCalendar = "daily";
        Persistent = true;
      };
    };

    # Tokens live 1 hour; re-mint every 30 min into each running orb.
    systemd.services.orbs-token-refresh = lib.mkIf githubApp {
      description = "Re-mint GitHub tokens of running agent orbs";
      after = ["network-online.target"];
      wants = ["network-online.target"];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${lib.getExe orb} refresh-tokens";
      };
    };
    systemd.timers.orbs-token-refresh = lib.mkIf githubApp {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnBootSec = "30min";
        OnUnitActiveSec = "30min";
      };
    };

    # --- Polling (only once repositories are configured) -----------------
    systemd.services.agent-dispatcher = {
      description = "Run agent microVM jobs for labelled GitHub issues";
      requires = ["agent-dispatcher-network.service" "orbs-init.service"] ++ securityUnits;
      after = ["agent-dispatcher-network.service" "orbs-init.service" "network-online.target"] ++ securityUnits;
      wants = ["network-online.target"];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe dispatchPoll;
      };
    };

    systemd.timers.agent-dispatcher = lib.mkIf (cfg.repositories != []) {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnBootSec = "5min";
        OnUnitInactiveSec = cfg.pollInterval;
      };
    };

    # --- Observability self-registration ---------------------------------
    homelab.services.grafana = lib.mkIf cfg.monitoring.enable {
      prometheus.extraScrapeConfigs = [
        {
          job_name = "agent-dispatcher";
          static_configs = [
            {
              targets = ["127.0.0.1:${toString cfg.monitoring.metricsPort}"];
            }
          ];
        }
      ];
      alertGroups = [
        {
          name = "agent-dispatcher-security";
          folder = "Security";
          interval = "1m";
          thresholdAlerts = [
            {
              uid = "agent-vm-kill-switch-triggered";
              title = "Agent orb kill-switch triggered";
              summary = "Automated agent orb kill-switch fired";
              description = "One or more agent orbs triggered host security containment (increase(agent_vm_kill_switch_triggers_total[5m]) > 0). Inspect kill-reasons and incident logs on homelab.";
              expr = "sum(increase(agent_vm_kill_switch_triggers_total[5m]))";
              threshold = 0;
              forDuration = "0s";
              severity = "critical";
              service = "agent-dispatcher";
            }
          ];
        }
      ];
    };
  };
}
