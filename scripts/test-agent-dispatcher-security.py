#!/usr/bin/env python3
"""Unit and integration tests for multi-orb agent-dispatcher security controls.

Runs strictly with Python stdlib (no mitmproxy, nftables, or root required).
"""

from __future__ import annotations

import base64
import gzip
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DISP_DIR = os.path.join(REPO_ROOT, "modules", "services", "agent-dispatcher")
if DISP_DIR not in sys.path:
    sys.path.insert(0, DISP_DIR)


def _load_module(name: str, filename: str):
    path = os.path.join(DISP_DIR, filename)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


common = _load_module("agent_security_common", "agent_security_common.py")
ks_mod = _load_module("agent_kill_switch", "agent-kill-switch.py")
watch_mod = _load_module("agent_policy_watcher", "agent-policy-watcher.py")
proxy_mod = _load_module("proxy_policy_addon", "proxy-policy-addon.py")


class FakeFlow:
    """Minimal mitmproxy HTTPFlow/TCPFlow stand-in."""

    def __init__(
        self,
        *,
        client_ip: str,
        client_id: str,
        host: str,
        port: int = 443,
        scheme: str = "https",
        method: str = "GET",
        path: str = "/",
        headers: dict[str, str] | None = None,
        raw_content: bytes = b"",
    ) -> None:
        self.client_conn = SimpleNamespace(id=client_id, peername=(client_ip, 50000), sni=host)
        self.server_conn = SimpleNamespace(address=(host, port), sni=host)
        self.request = SimpleNamespace(
            host=host,
            pretty_host=host,
            port=port,
            scheme=scheme,
            method=method,
            path=path,
            headers=dict(headers or {}),
            raw_content=raw_content,
        )
        self.response = None
        self.metadata: dict[str, object] = {}
        self.killed = False

    def kill(self) -> None:
        self.killed = True


class RecordingKillSwitch(common.KillSwitchClient):
    """In-memory KillSwitchClient using an injected transport adapter."""

    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        super().__init__("", transport=self._record)

    def _record(self, payload: dict[str, object]) -> dict[str, object]:
        self.messages.append(payload)
        return {"ok": True}


def _make_slots() -> common.SlotRegistry:
    return common.SlotRegistry.from_json_data(
        {
            "1": {
                "ip": "10.240.0.11",
                "tapId": "tap-orb1",
                "jobDir": "/tmp/orb1/job",
                "slotDir": "/tmp/orb1",
            },
            "2": {
                "ip": "10.240.0.12",
                "tapId": "tap-orb2",
                "jobDir": "/tmp/orb2/job",
                "slotDir": "/tmp/orb2",
            },
        }
    )


class CommonTests(unittest.TestCase):
    def test_enforce_action_mapping(self) -> None:
        self.assertIs(
            common.resolve_enforcement_action(common.EnforceMode.KILL, supports_block=False),
            common.DecisionAction.KILL,
        )
        self.assertIs(
            common.resolve_enforcement_action(common.EnforceMode.BLOCK, supports_block=True),
            common.DecisionAction.BLOCK,
        )
        self.assertIs(
            common.resolve_enforcement_action(common.EnforceMode.BLOCK, supports_block=False),
            common.DecisionAction.MONITOR_ALERT,
        )
        self.assertIs(
            common.resolve_enforcement_action(common.EnforceMode.MONITOR, supports_block=True),
            common.DecisionAction.MONITOR_ALERT,
        )

    def test_host_matcher_wildcard_and_doh(self) -> None:
        matcher = common.HostMatcher(["github.com", "*.googleapis.com"])
        self.assertTrue(matcher.is_allowed("github.com"))
        self.assertTrue(matcher.is_allowed("oauth2.googleapis.com"))
        self.assertFalse(matcher.is_allowed("googleapis.com"))
        self.assertFalse(matcher.is_allowed("dns.google"))
        self.assertFalse(matcher.is_allowed("1.1.1.1"))


class PolicyEngineTests(unittest.TestCase):
    def _engine(self, enforce_mode: str = "kill", **extra: object) -> proxy_mod.PolicyEngine:
        cfg: dict[str, object] = {
            "enforce_mode": enforce_mode,
            "secretless_guest": True,
            "allow_github_graphql": True,
            "allowed_hosts": [
                "github.com",
                "api.github.com",
                "api.anthropic.com",
                "cache.nixos.org",
                "example.org",
            ],
            "external_single_upload_mb": 1,
            "external_total_upload_mb": 2,
        }
        cfg.update(extra)
        return proxy_mod.PolicyEngine(cfg, resolver=lambda _h: ["93.184.216.34"])

    def _secrets(self, run_id: str = "run-1") -> dict[str, object]:
        return {
            "run_id": run_id,
            "repo": "acme/demo",
            "github_placeholder": "ghs_orb_canary_1234567890abcdef",
            "github_token": "ghs_real_secret_token_value_99999",
            "llm_placeholder": "sk-orb-canary_abcdef1234567890",
            "llm_api_key": "sk-ant-real-secret-value-99999",
        }

    def test_enforce_modes_on_disallowed_host(self) -> None:
        for mode, expected_allowed, expected_action in (
            ("monitor", False, common.DecisionAction.MONITOR_ALERT),
            ("block", False, common.DecisionAction.BLOCK),
            ("kill", False, common.DecisionAction.KILL),
        ):
            eng = self._engine(enforce_mode=mode)
            dec = eng.check_connect("evil.example", 443)
            self.assertEqual(dec.allowed, expected_allowed)
            self.assertIs(dec.action, expected_action)
            self.assertEqual(dec.rule, "egress_host_disallowed")

    def test_gzip_and_deflate_body_canary_and_pem_detected(self) -> None:
        eng = self._engine("kill")
        sec = self._secrets()

        gzip_canary = gzip.compress(b"leak=" + str(sec["github_placeholder"]).encode())
        ctx = proxy_mod.RequestContext(
            host="example.org",
            port=443,
            scheme="https",
            path="/upload",
            headers={"Content-Encoding": "gzip"},
            method="POST",
            slot=1,
        )
        dec = eng.check_request_body_and_inject(ctx, gzip_canary, secrets=sec)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.rule, "canary_exfiltration_body")

        pem_payload = ("-----BEGIN " + "PRIVATE KEY-----\nABC").encode()
        deflate_pem = zlib.compress(pem_payload)
        ctx2 = proxy_mod.RequestContext(
            host="example.org",
            port=443,
            scheme="https",
            path="/upload",
            headers={"Content-Encoding": "deflate"},
            method="POST",
            slot=1,
        )
        dec2 = eng.check_request_body_and_inject(ctx2, deflate_pem, secrets=sec)
        self.assertFalse(dec2.allowed)
        self.assertEqual(dec2.rule, "pem_private_key_exfiltration")

    def test_unsupported_and_corrupt_content_encoding_fail_closed(self) -> None:
        eng = self._engine("block")
        ctx_br = proxy_mod.RequestContext(
            host="example.org",
            port=443,
            scheme="https",
            path="/upload",
            headers={"Content-Encoding": "br"},
            method="POST",
            slot=1,
        )
        dec_br = eng.check_request_body_and_inject(ctx_br, b"opaque", secrets={})
        self.assertFalse(dec_br.allowed)
        self.assertIs(dec_br.action, common.DecisionAction.BLOCK)
        self.assertEqual(dec_br.rule, "uninspectable_content_encoding")

        ctx_bad = proxy_mod.RequestContext(
            host="example.org",
            port=443,
            scheme="https",
            path="/upload",
            headers={"Content-Encoding": "gzip"},
            method="POST",
            slot=1,
        )
        dec_bad = eng.check_request_body_and_inject(ctx_bad, b"not-gzip-bytes", secrets={})
        self.assertFalse(dec_bad.allowed)
        self.assertEqual(dec_bad.rule, "uninspectable_content_encoding")

    def test_high_entropy_external_payload_only_flags_external_writes(self) -> None:
        eng = self._engine("block")
        high_ent = base64.b64encode(bytes(range(120))).decode("ascii")
        self.assertGreater(len(high_ent), 128)
        self.assertGreater(common.shannon_entropy(high_ent), 4.5)

        ext_post = proxy_mod.RequestContext(
            host="example.org",
            port=443,
            scheme="https",
            path="/exfil",
            headers={},
            method="POST",
            slot=1,
        )
        dec = eng.check_request_body_and_inject(ext_post, high_ent.encode(), secrets={})
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.rule, "high_entropy_external_payload")

        llm_post = proxy_mod.RequestContext(
            host="api.anthropic.com",
            port=443,
            scheme="https",
            path="/v1/messages",
            headers={},
            method="POST",
            slot=1,
        )
        self.assertTrue(eng.check_request_body_and_inject(llm_post, high_ent.encode(), secrets={}).allowed)

    def test_strict_github_path_pinning(self) -> None:
        eng = self._engine("kill")
        sec = self._secrets()
        gh_ph = str(sec["github_placeholder"])
        gh_real = str(sec["github_token"])
        basic_ph = "Basic " + base64.b64encode(f"x-access-token:{gh_ph}".encode()).decode()
        basic_real = "Basic " + base64.b64encode(f"x-access-token:{gh_real}".encode()).decode()

        # Allowed: github.com/<repo>.git/
        hdrs_ok = {"Authorization": basic_ph}
        ctx_ok = proxy_mod.RequestContext(
            host="github.com",
            port=443,
            scheme="https",
            path="/acme/demo.git/info/refs?service=git-upload-pack",
            headers=hdrs_ok,
            slot=1,
        )
        self.assertTrue(eng.check_request_headers(ctx_ok, secrets=sec).allowed)
        self.assertTrue(eng.check_request_body_and_inject(ctx_ok, b"", secrets=sec).allowed)
        self.assertEqual(hdrs_ok["Authorization"], basic_real)

        # Rejected: github.com/<repo>/ (without .git)
        ctx_no_git = proxy_mod.RequestContext(
            host="github.com",
            port=443,
            scheme="https",
            path="/acme/demo/archive/main.tar.gz",
            headers={"Authorization": basic_ph},
            slot=1,
        )
        dec_no_git = eng.check_request_headers(ctx_no_git, secrets=sec)
        self.assertFalse(dec_no_git.allowed)
        self.assertEqual(dec_no_git.rule, "canary_exfiltration_header")

        # Allowed: api.github.com/repos/<repo>/...
        api_hdrs = {"Authorization": f"Bearer {gh_ph}"}
        ctx_api = proxy_mod.RequestContext(
            host="api.github.com",
            port=443,
            scheme="https",
            path="/repos/acme/demo/pulls",
            headers=api_hdrs,
            method="POST",
            slot=1,
        )
        self.assertTrue(eng.check_request_headers(ctx_api, secrets=sec).allowed)
        self.assertTrue(eng.check_request_body_and_inject(ctx_api, b"{}", secrets=sec).allowed)
        self.assertEqual(api_hdrs["Authorization"], f"Bearer {gh_real}")

        # Allowed: /graphql when allow_github_graphql=True
        gql_hdrs = {"Authorization": f"Bearer {gh_ph}"}
        ctx_gql = proxy_mod.RequestContext(
            host="api.github.com",
            port=443,
            scheme="https",
            path="/graphql",
            headers=gql_hdrs,
            method="POST",
            slot=1,
        )
        self.assertTrue(eng.check_request_headers(ctx_gql, secrets=sec).allowed)
        self.assertTrue(eng.check_request_body_and_inject(ctx_gql, b"{}", secrets=sec).allowed)
        self.assertEqual(gql_hdrs["Authorization"], f"Bearer {gh_real}")

        # Rejected: /gists, /user, /repos/other/repo
        for bad_path in ("/gists", "/user", "/repos/other/repo/issues"):
            ctx_bad = proxy_mod.RequestContext(
                host="api.github.com",
                port=443,
                scheme="https",
                path=bad_path,
                headers={"Authorization": f"Bearer {gh_ph}"},
                slot=1,
            )
            dec_bad = eng.check_request_headers(ctx_bad, secrets=sec)
            self.assertFalse(dec_bad.allowed, bad_path)
            self.assertEqual(dec_bad.rule, "canary_exfiltration_header")

        # Rejected: /graphql when disabled
        eng_no_gql = self._engine("kill", allow_github_graphql=False)
        self.assertFalse(eng_no_gql.check_request_headers(ctx_gql, secrets=sec).allowed)

    def test_per_slot_upload_buckets_are_isolated(self) -> None:
        eng = self._engine("block", external_single_upload_mb=1, external_total_upload_mb=1)
        chunk = b"a" * (700 * 1024)
        ctx1 = proxy_mod.RequestContext(
            host="example.org", port=443, scheme="https", path="/u", headers={}, method="POST", slot=1
        )
        ctx2 = proxy_mod.RequestContext(
            host="example.org", port=443, scheme="https", path="/u", headers={}, method="POST", slot=2
        )
        self.assertTrue(eng.check_request_body_and_inject(ctx1, chunk, secrets={"run_id": "r1"}).allowed)
        # Slot 2 has its own quota and must succeed
        self.assertTrue(eng.check_request_body_and_inject(ctx2, chunk, secrets={"run_id": "r2"}).allowed)
        # Second chunk on slot 1 exceeds 1 MB cap
        dec1 = eng.check_request_body_and_inject(ctx1, chunk, secrets={"run_id": "r1"})
        self.assertFalse(dec1.allowed)
        self.assertEqual(dec1.rule, "external_upload_quota_exceeded")


class AddonHookTests(unittest.TestCase):
    def test_server_connect_reuses_pinned_ip_without_second_dns_lookup(self) -> None:
        calls: list[str] = []

        def resolver(host: str) -> list[str]:
            calls.append(host)
            return ["93.184.216.34"]

        eng = proxy_mod.PolicyEngine(
            {"enforce_mode": "kill", "allowed_hosts": ["example.org"]},
            resolver=resolver,
        )
        ks = RecordingKillSwitch()
        addon = proxy_mod.AgentPolicyAddon(
            config={}, engine=eng, killswitch=ks, slots=_make_slots()
        )
        flow = FakeFlow(client_ip="10.240.0.11", client_id="c1", host="example.org", port=443)
        addon.http_connect(flow)
        self.assertEqual(calls, ["example.org"])

        hook_data = SimpleNamespace(
            client=flow.client_conn,
            server=SimpleNamespace(address=("example.org", 443), sni=None, error=None),
        )
        addon.server_connect(hook_data)
        self.assertEqual(calls, ["example.org"])
        self.assertEqual(hook_data.server.address, ("93.184.216.34", 443))
        self.assertEqual(hook_data.server.sni, "example.org")
        self.assertIsNone(hook_data.server.error)

    def test_kill_closes_all_flows_for_offending_slot_only(self) -> None:
        eng = proxy_mod.PolicyEngine(
            {"enforce_mode": "kill", "allowed_hosts": ["example.org"]},
            resolver=lambda _h: ["93.184.216.34"],
        )
        ks = RecordingKillSwitch()
        with tempfile.TemporaryDirectory() as sec_dir:
            addon = proxy_mod.AgentPolicyAddon(
                config={},
                engine=eng,
                killswitch=ks,
                secrets_store=proxy_mod.MultiSlotSecretsStore(sec_dir),
                slots=_make_slots(),
            )
            f1a = FakeFlow(client_ip="10.240.0.11", client_id="c1a", host="example.org")
            f1b = FakeFlow(client_ip="10.240.0.11", client_id="c1b", host="example.org")
            f2 = FakeFlow(client_ip="10.240.0.12", client_id="c2", host="example.org")
            addon.requestheaders(f1a)
            addon.requestheaders(f1b)
            addon.requestheaders(f2)

            # Trigger SSRF failure in server_connect for slot 1
            bad_server = SimpleNamespace(
                client=f1a.client_conn,
                server=SimpleNamespace(address=("127.0.0.1", 8080), sni=None, error=None),
            )
            addon.server_connect(bad_server)
            self.assertIsNotNone(bad_server.server.error)
            self.assertTrue(f1a.killed)
            self.assertTrue(f1b.killed)
            self.assertFalse(f2.killed)
            self.assertTrue(any(m.get("type") == "kill" and m.get("slot") == 1 for m in ks.messages))

    def test_tls_failed_client_and_responseheaders_and_tcp_start(self) -> None:
        eng = proxy_mod.PolicyEngine(
            {
                "enforce_mode": "kill",
                "kill_on_tls_pinning": True,
                "allowed_hosts": ["cache.nixos.org", "example.org"],
            },
            resolver=lambda _h: ["93.184.216.34"],
        )
        ks = RecordingKillSwitch()
        addon = proxy_mod.AgentPolicyAddon(
            config={}, engine=eng, killswitch=ks, slots=_make_slots()
        )
        client = SimpleNamespace(id="ctls", peername=("10.240.0.11", 50001))
        ch = SimpleNamespace(context=SimpleNamespace(client=client), client_hello=SimpleNamespace(sni="example.org"), ignore_connection=False)
        addon.tls_clienthello(ch)
        self.assertFalse(ch.ignore_connection)

        tls_fail = SimpleNamespace(context=SimpleNamespace(client=client))
        addon.tls_failed_client(tls_fail)
        self.assertTrue(any(m.get("rule") == "tls_pinning_or_handshake_fail" and m.get("type") == "kill" for m in ks.messages))

        flow = FakeFlow(client_ip="10.240.0.12", client_id="cstream", host="cache.nixos.org")
        flow.response = SimpleNamespace(headers={"Content-Type": "application/octet-stream"}, stream=False)
        addon.responseheaders(flow)
        self.assertTrue(flow.response.stream)

        tcp_flow = FakeFlow(client_ip="10.240.0.12", client_id="ctcp", host="198.51.100.1", port=9000)
        addon.tcp_start(tcp_flow)
        self.assertTrue(tcp_flow.killed)

    def test_tls_pinning_action_and_client_disconnect_eviction(self) -> None:
        for mode, expected_action in (
            ("monitor", proxy_mod.DecisionAction.MONITOR_ALERT),
            ("block", proxy_mod.DecisionAction.MONITOR_ALERT),
            ("kill", proxy_mod.DecisionAction.KILL),
        ):
            eng = proxy_mod.PolicyEngine(
                {
                    "enforce_mode": mode,
                    "kill_on_tls_pinning": True,
                    "allowed_hosts": ["example.org"],
                },
                resolver=lambda _h: ["93.184.216.34"],
            )
            ks = RecordingKillSwitch()
            addon = proxy_mod.AgentPolicyAddon(
                config={}, engine=eng, killswitch=ks, slots=_make_slots()
            )
            client = SimpleNamespace(id="c1", peername=("10.240.0.11", 50002))
            ch = SimpleNamespace(
                context=SimpleNamespace(client=client),
                client_hello=SimpleNamespace(sni="example.org"),
                ignore_connection=False,
            )
            addon.tls_clienthello(ch)
            self.assertEqual(eng.get_client_sni("c1"), "example.org")
            sni, dec = eng.check_tls_handshake_failure("c1")
            self.assertEqual(sni, "example.org")
            self.assertEqual(dec.action, expected_action)

            addon.tls_failed_client(SimpleNamespace(context=SimpleNamespace(client=client)))
            events = [m for m in ks.messages if m.get("type") == "event"]
            kills = [m for m in ks.messages if m.get("type") == "kill"]
            self.assertEqual(events[0]["action"], "kill" if mode == "kill" else "monitor")
            self.assertEqual(len(kills), 1 if mode == "kill" else 0)

            addon.client_disconnected(client)
            self.assertIsNone(eng.get_client_sni("c1"))
            self.assertEqual(eng._pinned_ip_by_client, {})

    def test_resolve_server_connect_ssrf_and_pin_reuse(self) -> None:
        calls = 0

        def counting_resolver(_h: str) -> list[str]:
            nonlocal calls
            calls += 1
            return ["93.184.216.34"]

        eng = proxy_mod.PolicyEngine(
            {"enforce_mode": "block", "allowed_hosts": ["example.org"]},
            resolver=counting_resolver,
        )
        bad_ip = eng.resolve_server_connect("c2", "127.0.0.1", 8080)
        self.assertFalse(bad_ip.allowed)
        self.assertEqual(bad_ip.rule, "ssrf_non_public_ip")

        first = eng.resolve_server_connect("c2", "example.org", 443)
        second = eng.resolve_server_connect("c2", "example.org", 443)
        self.assertTrue(first.allowed)
        self.assertEqual(second.resolved_ip, "93.184.216.34")
        self.assertEqual(calls, 1)

        eng.release_client("c2")
        third = eng.resolve_server_connect("c2", "example.org", 443)
        self.assertTrue(third.allowed)
        self.assertEqual(calls, 2)

    def test_request_gzip_hook_sends_rich_forensics(self) -> None:
        eng = proxy_mod.PolicyEngine(
            {"enforce_mode": "kill", "allowed_hosts": ["example.org"]},
            resolver=lambda _h: ["93.184.216.34"],
        )
        ks = RecordingKillSwitch()
        with tempfile.TemporaryDirectory() as sec_dir:
            sec_path = os.path.join(sec_dir, "slot1.json")
            with open(sec_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "run_id": "r1",
                        "repo": "acme/demo",
                        "github_placeholder": "ghs_orb_canary_aaaabbbbccccdddd",
                        "github_token": "ghs_real_token_111122223333",
                    },
                    fh,
                )
            addon = proxy_mod.AgentPolicyAddon(
                config={},
                engine=eng,
                killswitch=ks,
                secrets_store=proxy_mod.MultiSlotSecretsStore(sec_dir),
                slots=_make_slots(),
            )
            flow = FakeFlow(
                client_ip="10.240.0.11",
                client_id="creq",
                host="example.org",
                method="POST",
                path="/steal?x=1",
                headers={"Content-Encoding": "gzip", "X-Custom": "hi"},
                raw_content=gzip.compress(b"ghs_orb_canary_aaaabbbbccccdddd"),
            )
            flow.metadata["pinned_ip"] = "93.184.216.34"
            addon.request(flow)
            self.assertTrue(flow.killed)
            kills = [m for m in ks.messages if m.get("type") == "kill"]
            self.assertEqual(len(kills), 1)
            k = kills[0]
            self.assertEqual(k["slot"], 1)
            self.assertEqual(k["dst_ip"], "93.184.216.34")
            self.assertEqual(k["dst_port"], 443)
            self.assertEqual(k["http_method"], "POST")
            self.assertEqual(k["http_uri"], "/steal?x=1")
            self.assertIn("X-Custom", k["http_headers"])


class MultiSlotSecretsStoreTests(unittest.TestCase):
    def test_hot_reload_and_canary_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as sec_dir:
            store = proxy_mod.MultiSlotSecretsStore(sec_dir)
            p1 = os.path.join(sec_dir, "slot1.json")
            with open(p1, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "run_id": "run-A",
                        "github_placeholder": "ghs_orb_canary_11111111",
                        "github_token": "ghs_real_v1",
                    },
                    fh,
                )
            d1, changed1 = store.load(1)
            self.assertTrue(changed1)
            self.assertEqual(d1["github_token"], "ghs_real_v1")

            # Simulate `orb refresh-tokens`: same run_id, same canary, new real token
            time.sleep(0.01)
            tmp = p1 + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "run_id": "run-A",
                        "github_placeholder": "ghs_orb_canary_11111111",
                        "github_token": "ghs_real_v2",
                    },
                    fh,
                )
            os.replace(tmp, p1)
            d2, changed2 = store.load(1)
            self.assertFalse(changed2)
            self.assertEqual(d2["github_placeholder"], "ghs_orb_canary_11111111")
            self.assertEqual(d2["github_token"], "ghs_real_v2")


class WatcherTests(unittest.TestCase):
    def test_txt_qtype_and_label_length_45_threshold(self) -> None:
        det = watch_mod.DnsAnomalyDetector(
            {
                "allowed_domains": ["github.com"],
                "strict_dns_allowlist": True,
                "max_fqdn_length": 120,
                "max_label_length": 45,
                "max_label_entropy": 3.5,
            },
            slots=_make_slots(),
        )
        txt_findings = det.process_line("dnsmasq: query[TXT] github.com from 10.240.0.11", now=1.0)
        rules = {f.rule for f in txt_findings if isinstance(f, watch_mod.PolicyViolation)}
        self.assertIn("dns_forbidden_qtype", rules)

        # Exactly 45 chars should NOT trigger > 45 label check
        lbl45 = "aB3cD4eF5gH6iJ7kL8mN9oP0qR1sT2uV3wX4yZ5012345"
        self.assertEqual(len(lbl45), 45)
        f45 = det.process_line(f"dnsmasq: query[A] {lbl45}.evil.org from 10.240.0.11", now=2.0)
        self.assertNotIn(
            "dns_tunnel_high_entropy",
            {f.rule for f in f45 if isinstance(f, watch_mod.PolicyViolation)},
        )

        # 46 chars high-entropy SHOULD trigger
        lbl46 = lbl45 + "Q"
        f46 = det.process_line(f"dnsmasq: query[A] {lbl46}.evil.org from 10.240.0.11", now=3.0)
        viols46 = [f for f in f46 if isinstance(f, watch_mod.PolicyViolation) and f.rule == "dns_tunnel_high_entropy"]
        self.assertEqual(len(viols46), 1)
        self.assertEqual(viols46[0].slot, 1)

    def test_flood_and_nxdomain_isolated_per_src_ip(self) -> None:
        det = watch_mod.DnsAnomalyDetector(
            {
                "allowed_domains": ["github.com"],
                "max_queries_per_window": 2,
                "max_nxdomain_per_window": 1,
                "window_seconds": 10.0,
            },
            slots=_make_slots(),
        )
        # Slot 1 sends 3 queries -> flood on slot 1 only
        self.assertEqual(
            [f for f in det.process_line("query[A] github.com from 10.240.0.11", now=1.0) if isinstance(f, watch_mod.PolicyViolation)],
            [],
        )
        self.assertEqual(
            [f for f in det.process_line("query[A] github.com from 10.240.0.11", now=2.0) if isinstance(f, watch_mod.PolicyViolation)],
            [],
        )
        slot1_flood = [
            f for f in det.process_line("query[A] github.com from 10.240.0.11", now=3.0) if isinstance(f, watch_mod.PolicyViolation)
        ]
        self.assertEqual(slot1_flood[0].rule, "dns_query_flood")
        self.assertEqual(slot1_flood[0].slot, 1)

        # Slot 2 has clean window
        self.assertEqual(
            [f for f in det.process_line("query[A] github.com from 10.240.0.12", now=3.1) if isinstance(f, watch_mod.PolicyViolation)],
            [],
        )

        # NXDOMAIN correlated back to slot 1
        det.process_line("query[A] missing1.example from 10.240.0.11", now=4.0)
        det.process_line("reply missing1.example is NXDOMAIN", now=4.1)
        det.process_line("query[A] missing2.example from 10.240.0.11", now=4.2)
        nxd = [
            f for f in det.process_line("reply missing2.example is NXDOMAIN", now=4.3) if isinstance(f, watch_mod.PolicyViolation)
        ]
        self.assertEqual(len(nxd), 1)
        self.assertEqual(nxd[0].rule, "dns_nxdomain_burst")
        self.assertEqual(nxd[0].slot, 1)


class KillSwitchTests(unittest.TestCase):
    def test_parallel_revocation_does_not_block_sigkill_and_targets_slot_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            run_dir = os.path.join(tmpdir, "run")
            inc_dir = os.path.join(tmpdir, "incidents")
            os.makedirs(os.path.join(run_dir, "slots"))
            os.makedirs(os.path.join(run_dir, "proxy-secrets"))

            with open(os.path.join(run_dir, "slots", "slot1.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "run_id": "run-slot1",
                        "orb_id": "demo-i7",
                        "unit": "orb-demo-i7.service",
                        "slot": 1,
                        "ip": "10.240.0.11",
                        "tap": "tap-orb1",
                        "repo": "acme/demo",
                        "issue": 7,
                    },
                    fh,
                )
            with open(os.path.join(run_dir, "proxy-secrets", "slot1.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "run_id": "run-slot1",
                        "github_token": "ghs_secret_value_abc123",
                        "github_placeholder": "ghs_orb_canary_abc123",
                    },
                    fh,
                )

            cmds: list[tuple[float, list[str]]] = []
            sigkill_ts: list[float] = []
            revoke_done_ts: list[float] = []

            def fake_cmd(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                now = time.monotonic()
                cmds.append((now, argv))
                if argv[:3] == ["systemctl", "kill", "--signal=SIGKILL"]:
                    sigkill_ts.append(now)
                return 0, "", ""

            def slow_revoke(_token: str) -> tuple[bool, int]:
                time.sleep(0.25)
                revoke_done_ts.append(time.monotonic())
                return True, 204

            ctrl = ks_mod.KillSwitchController(
                run_dir=run_dir,
                incident_log_dir=inc_dir,
                slots=_make_slots(),
                run_cmd=fake_cmd,
                revoke_fn=slow_revoke,
            )
            res = ctrl.trigger(
                {
                    "type": "kill",
                    "source": "proxy",
                    "rule": "canary_exfiltration_body",
                    "src_ip": "10.240.0.11",
                    "dst_host": "example.org",
                    "dst_ip": "93.184.216.34",
                    "dst_port": 443,
                    "http_method": "POST",
                    "http_uri": "/leak",
                    "http_headers": {"Authorization": "Bearer ghs_secret_value_abc123"},
                    "detail": "leaked ghs_secret_value_abc123",
                }
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["token_revoked"])
            self.assertEqual(res["unit"], "orb-demo-i7.service")
            self.assertTrue(sigkill_ts and revoke_done_ts)
            self.assertLess(sigkill_ts[0], revoke_done_ts[0])

            # Ensure only slot 1 was targeted
            flat = [" ".join(c) for _, c in cmds]
            self.assertTrue(any("kill_src { 10.240.0.11 }" in s for s in flat))
            self.assertTrue(any("ip link set tap-orb1 down" in s for s in flat))
            self.assertTrue(any("orb-demo-i7.service" in s for s in flat))
            self.assertFalse(any("10.240.0.12" in s or "tap-orb2" in s for s in flat))

            inc_file = os.path.join(res["incident_dir"], "incident.json")
            with open(inc_file, "r", encoding="utf-8") as fh:
                inc = json.load(fh)
            self.assertEqual(inc["dst_ip"], "93.184.216.34")
            self.assertEqual(inc["dst_port"], 443)
            self.assertEqual(inc["http_method"], "POST")
            self.assertEqual(inc["http_uri"], "/leak")
            self.assertEqual(inc["http_headers"]["Authorization"], "[REDACTED]")
            self.assertNotIn("ghs_secret_value_abc123", json.dumps(inc))

    def test_unix_socket_client_and_strict_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = os.path.join(tmpdir, "ks.sock")
            ctrl = ks_mod.KillSwitchController(
                run_dir=tmpdir,
                incident_log_dir=os.path.join(tmpdir, "inc"),
                slots=_make_slots(),
                run_cmd=lambda _a, _t: (0, "", ""),
                revoke_fn=lambda _tok: (True, 204),
            )
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(4)
            stop = threading.Event()

            def serve() -> None:
                while not stop.is_set():
                    try:
                        conn, _ = srv.accept()
                    except OSError:
                        break
                    ks_mod._serve_client(conn, ctrl)

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            try:
                client = common.KillSwitchClient(sock_path)
                bad = client.send({"type": "metric", "kind": "counter", "name": "bogus_metric", "value": 1})
                self.assertEqual(bad["ok"], False)
                with self.assertRaises(ValueError):
                    client.record_counter("bogus_metric", {}, 1)
                with self.assertRaises(ValueError):
                    client.record_counter("agent_vm_egress_quota_used_bytes", {"slot": "1"}, 1)

                good = client.set_gauge("agent_vm_egress_quota_used_bytes", {"slot": "1"}, 1234)
                self.assertEqual(good["ok"], True)
                self.assertIn('agent_vm_egress_quota_used_bytes{slot="1"} 1234', ctrl.metrics.render())

                # Watcher findings route cleanly through typed KillSwitchClient methods
                watch_mod._emit_finding(
                    client,
                    watch_mod.MetricEvent(
                        name="agent_vm_dns_queries_total",
                        labels={"qtype": "A"},
                        value=2,
                    ),
                    common.EnforceMode.MONITOR,
                )
                self.assertIn('agent_vm_dns_queries_total{qtype="A"} 2', ctrl.metrics.render())

                watch_mod._emit_finding(
                    client,
                    watch_mod.PolicyViolation(
                        rule="dns_forbidden_qtype",
                        host="example.org",
                        detail="TXT query",
                        src_ip="10.240.0.11",
                        slot=1,
                    ),
                    common.EnforceMode.MONITOR,
                )
                self.assertIn('agent_vm_policy_events_total', ctrl.metrics.render())
            finally:
                stop.set()
                srv.close()
                th.join(timeout=2.0)


class NftTemplateTests(unittest.TestCase):
    def test_isolation_nft_structure(self) -> None:
        nft_path = os.path.join(DISP_DIR, "isolation.nft")
        with open(nft_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        for token in (
            "set kill_src",
            "set allowed_v4",
            "@SLOT_QUOTA_DEFS@",
            "@SLOT_QUOTA_RULES@",
            "chain prerouting",
            "@DNS_REDIRECT_RULE@",
            "@PROXY_OUTPUT_RULES@",
        ):
            self.assertIn(token, text)
        self.assertNotIn("tcp dport { 22", text)
        self.assertGreaterEqual(text.count("ip saddr @kill_src counter drop"), 3)


if __name__ == "__main__":
    unittest.main()
