#!/usr/bin/env python3
"""Unit and integration tests for modules/services/dealscout-relay/relay.py.

Runs strictly with Python stdlib and a local ThreadingHTTPServer mock.
"""

from __future__ import annotations

import contextlib
from email.utils import formatdate
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import stat
import sys
import tempfile
import threading
from typing import Any
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
RELAY_PATH = REPO_ROOT / "modules" / "services" / "dealscout-relay" / "relay.py"


def _load_relay_module():
    spec = importlib.util.spec_from_file_location("dealscout_relay", RELAY_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dealscout_relay"] = mod
    spec.loader.exec_module(mod)
    return mod


relay = _load_relay_module()

SAMPLE_RSS = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<rss version="2.0"><channel><title>MyDealz</title>'
    b"<item><title>Deal 1</title></item></channel></rss>"
)
SAMPLE_RSS_V2 = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<rss version="2.0"><channel><title>MyDealz</title>'
    b"<item><title>Deal 2</title></item></channel></rss>"
)
SAMPLE_ATOM = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Pepper</title></feed>'
)
CLOUDFLARE_HTML = b"<html><head><title>Just a moment...</title></head><body>cf</body></html>"
TEST_TOKEN = "super-secret-ingest-token-12345"
USER_AGENT = "DealScoutBot/1.0 (+https://deal-scout.fly.dev/bot)"


class _MockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.upstream_requests: list[tuple[str, dict[str, str]]] = []
        self.downstream_requests: list[tuple[str, dict[str, str], bytes]] = []
        self.upstream_handlers: dict[str, list[tuple[int, dict[str, str], bytes]]] = {}
        self.downstream_handlers: dict[str, list[tuple[int, dict[str, str], bytes]]] = {}

    def queue_upstream(
        self, path: str, status: int, body: bytes = b"", headers: dict[str, str] | None = None
    ) -> None:
        with self.lock:
            self.upstream_handlers.setdefault(path, []).append((status, headers or {}, body))

    def queue_downstream(
        self, path: str, status: int, body: bytes = b"", headers: dict[str, str] | None = None
    ) -> None:
        with self.lock:
            self.downstream_handlers.setdefault(path, []).append((status, headers or {}, body))


def _make_handler(mock_state: _MockState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            headers = {k.lower(): v for k, v in self.headers.items()}
            with mock_state.lock:
                mock_state.upstream_requests.append((self.path, headers))
                queue = mock_state.upstream_handlers.get(self.path, [])
                if queue:
                    status, resp_headers, body = queue.pop(0)
                else:
                    status, resp_headers, body = 404, {}, b"not configured"
            self.send_response(status)
            for k, v in resp_headers.items():
                self.send_header(k, v)
            if status != 304:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if status != 304 and body:
                self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b""
            headers = {k.lower(): v for k, v in self.headers.items()}
            with mock_state.lock:
                mock_state.downstream_requests.append((self.path, headers, body))
                queue = mock_state.downstream_handlers.get(self.path, [])
                if queue:
                    status, resp_headers, resp_body = queue.pop(0)
                else:
                    status, resp_headers, resp_body = (
                        200,
                        {"Content-Type": "application/json"},
                        b'{"status":"ok","feed":"test","ingested":3}',
                    )
            self.send_response(status)
            for k, v in resp_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            if resp_body:
                self.wfile.write(resp_body)

    return Handler


class DealScoutRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.state_file = self.tmp / "state.json"
        self.metrics_file = self.tmp / "dealscout-relay.prom"
        self.mock = _MockState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.mock))
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.now = 1_700_000_000.0
        self.sleeps: list[float] = []

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def _cfg(self, feeds: dict[str, str], **kwargs: Any):
        return relay.RelayConfig(
            target_base_url=self.base_url,
            user_agent=USER_AGENT,
            feeds=feeds,
            state_file=self.state_file,
            metrics_file=self.metrics_file,
            **kwargs,
        )

    def _run(self, cfg, token: str = TEST_TOKEN, stderr_buf: io.StringIO | None = None):
        buf = stderr_buf if stderr_buf is not None else io.StringIO()
        with contextlib.redirect_stderr(buf):
            states = relay.run_relay(
                cfg,
                token=token,
                now_fn=lambda: self.now,
                sleep_fn=self.sleeps.append,
                rng=random.Random(42),
            )
        return states, buf.getvalue()

    def test_gzip_rss_fetch_validates_and_posts_raw_xml(self) -> None:
        gz_body = gzip.compress(SAMPLE_RSS)
        self.mock.queue_upstream(
            "/rss/mydealz",
            200,
            gz_body,
            {
                "Content-Encoding": "gzip",
                "ETag": '"abc123"',
                "Last-Modified": "Fri, 25 Dec 2026 12:00:00 GMT",
            },
        )
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})
        states, logs = self._run(cfg)

        self.assertEqual(len(self.mock.downstream_requests), 1)
        path, headers, body = self.mock.downstream_requests[0]
        self.assertEqual(path, "/api/admin/feeds/mydealz/ingest")
        self.assertEqual(headers["authorization"], f"Bearer {TEST_TOKEN}")
        self.assertEqual(headers["content-type"], "application/rss+xml")
        self.assertEqual(headers["accept"], "application/json")
        self.assertNotIn("content-encoding", headers)
        self.assertEqual(headers["user-agent"], USER_AGENT)
        self.assertEqual(body, SAMPLE_RSS)
        self.assertIn('"ingested":3', logs)
        self.assertEqual(relay.MAX_BODY_BYTES, 2 * 1024 * 1024)

        self.assertEqual(states["mydealz"].etag, '"abc123"')
        self.assertEqual(states["mydealz"].last_modified, "Fri, 25 Dec 2026 12:00:00 GMT")
        self.assertEqual(states["mydealz"].body_sha256, hashlib.sha256(SAMPLE_RSS).hexdigest())
        self.assertEqual(states["mydealz"].consecutive_failures, 0)
        self.assertEqual(states["mydealz"].last_status, 200)
        self.assertEqual(states["mydealz"].last_success_ts, self.now)
        self.assertNotIn(TEST_TOKEN, logs)

        # Ensure upstream requested gzip
        _, up_headers = self.mock.upstream_requests[0]
        self.assertEqual(up_headers["user-agent"], USER_AGENT)
        self.assertEqual(up_headers["accept-encoding"], "gzip")

    def test_conditional_get_304_skips_post_and_resets_failures(self) -> None:
        self.state_file.write_text(
            json.dumps(
                {
                    "mydealz": {
                        "etag": '"etag-v1"',
                        "last_modified": "Fri, 25 Dec 2026 10:00:00 GMT",
                        "body_sha256": hashlib.sha256(SAMPLE_RSS).hexdigest(),
                        "consecutive_failures": 2,
                        "backoff_until": 0.0,
                        "last_status": 429,
                        "last_success_ts": 1_699_999_000.0,
                    }
                }
            ),
            encoding="utf-8",
        )
        self.mock.queue_upstream("/rss/mydealz", 304)
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})
        states, _ = self._run(cfg)

        _, up_headers = self.mock.upstream_requests[0]
        self.assertEqual(up_headers["if-none-match"], '"etag-v1"')
        self.assertEqual(up_headers["if-modified-since"], "Fri, 25 Dec 2026 10:00:00 GMT")
        self.assertEqual(self.mock.downstream_requests, [])
        self.assertEqual(states["mydealz"].consecutive_failures, 0)
        self.assertEqual(states["mydealz"].backoff_until, 0.0)
        self.assertEqual(states["mydealz"].last_status, 304)
        self.assertEqual(states["mydealz"].last_success_ts, self.now)

    def test_sha256_dedup_skips_post_for_identical_200_atom(self) -> None:
        cfg = self._cfg({"pepper-nl": f"{self.base_url}/rss/pepper"})
        self.mock.queue_upstream("/rss/pepper", 200, SAMPLE_ATOM, {"ETag": '"v1"'})
        self._run(cfg)
        self.assertEqual(len(self.mock.downstream_requests), 1)

        self.now += 300
        self.mock.queue_upstream("/rss/pepper", 200, SAMPLE_ATOM, {"ETag": '"v2"'})
        states, logs = self._run(cfg)
        self.assertEqual(len(self.mock.downstream_requests), 1)
        self.assertEqual(states["pepper-nl"].etag, '"v2"')
        self.assertEqual(states["pepper-nl"].last_success_ts, self.now)
        self.assertIn("unchanged_hash", logs)

    def test_cloudflare_html_200_rejected_and_backed_off(self) -> None:
        orig_hash = hashlib.sha256(SAMPLE_RSS).hexdigest()
        self.state_file.write_text(
            json.dumps(
                {
                    "mydealz": {
                        "etag": '"orig"',
                        "last_modified": "Wed, 23 Dec 2026 00:00:00 GMT",
                        "body_sha256": orig_hash,
                        "consecutive_failures": 0,
                        "backoff_until": 0.0,
                        "last_status": 200,
                        "last_success_ts": self.now - 300,
                    }
                }
            ),
            encoding="utf-8",
        )
        self.mock.queue_upstream("/rss/mydealz", 200, CLOUDFLARE_HTML, {"ETag": '"bad"'})
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})
        states, logs = self._run(cfg)

        self.assertEqual(self.mock.downstream_requests, [])
        self.assertEqual(states["mydealz"].etag, '"orig"')
        self.assertEqual(states["mydealz"].body_sha256, orig_hash)
        self.assertEqual(states["mydealz"].consecutive_failures, 1)
        self.assertEqual(states["mydealz"].backoff_until, self.now + 900)
        self.assertEqual(states["mydealz"].last_status, 200)
        self.assertIn("invalid_xml", logs)

    def test_oversized_raw_and_gzip_bomb_rejected(self) -> None:
        big_xml = b"<rss>" + (b"a" * 2048) + b"</rss>"
        cfg = self._cfg(
            {"mydealz": f"{self.base_url}/rss/mydealz"},
            max_body_bytes=512,
        )
        # Raw oversized
        self.mock.queue_upstream("/rss/mydealz", 200, big_xml)
        states, _ = self._run(cfg)
        self.assertEqual(self.mock.downstream_requests, [])
        self.assertEqual(states["mydealz"].consecutive_failures, 1)
        self.assertEqual(states["mydealz"].last_status, 0)

        # Small compressed payload that expands beyond max_body_bytes
        gz_bomb = gzip.compress(big_xml)
        self.assertLess(len(gz_bomb), 512)
        self.mock.queue_upstream("/rss/mydealz", 200, gz_bomb, {"Content-Encoding": "gzip"})
        states, _ = self._run(cfg)
        self.assertEqual(self.mock.downstream_requests, [])
        self.assertEqual(states["mydealz"].consecutive_failures, 2)
        self.assertEqual(states["mydealz"].last_status, 0)

    def test_exponential_backoff_schedule_skip_and_reset(self) -> None:
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})
        expected_delays = [900, 1800, 3600, 7200, 21600, 21600]

        for idx, delay in enumerate(expected_delays, start=1):
            self.mock.queue_upstream("/rss/mydealz", 403 if idx % 2 else 429)
            states, _ = self._run(cfg)
            self.assertEqual(states["mydealz"].consecutive_failures, idx)
            self.assertEqual(states["mydealz"].backoff_until, self.now + delay)

            # During backoff window, upstream MUST NOT be hit.
            before_count = len(self.mock.upstream_requests)
            self.now += delay - 1
            states, logs = self._run(cfg)
            self.assertEqual(len(self.mock.upstream_requests), before_count)
            self.assertEqual(states["mydealz"].consecutive_failures, idx)
            self.assertIn("backoff_skipped", logs)

            # Advance past backoff_until for next attempt.
            self.now += 1

        # Recovery resets backoff and consecutive_failures
        self.mock.queue_upstream("/rss/mydealz", 200, SAMPLE_RSS)
        states, _ = self._run(cfg)
        self.assertEqual(states["mydealz"].consecutive_failures, 0)
        self.assertEqual(states["mydealz"].backoff_until, 0.0)
        self.assertEqual(states["mydealz"].last_status, 200)

    def test_retry_after_seconds_and_http_date(self) -> None:
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})

        self.mock.queue_upstream("/rss/mydealz", 429, b"", {"Retry-After": "123"})
        states, _ = self._run(cfg)
        self.assertEqual(states["mydealz"].backoff_until, self.now + 123)

        self.now += 124
        target_ts = self.now + 600
        http_date = formatdate(target_ts, usegmt=True)
        self.mock.queue_upstream("/rss/mydealz", 403, b"", {"Retry-After": http_date})
        states, _ = self._run(cfg)
        self.assertAlmostEqual(states["mydealz"].backoff_until, target_ts, delta=1.0)

    def test_dealscout_503_retries_and_500_does_not_commit_validators(self) -> None:
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})

        # First POST returns 503, second returns 503, third returns 200
        self.mock.queue_upstream("/rss/mydealz", 200, SAMPLE_RSS, {"ETag": '"v1"'})
        self.mock.queue_downstream("/api/admin/feeds/mydealz/ingest", 503, b"cold")
        self.mock.queue_downstream("/api/admin/feeds/mydealz/ingest", 503, b"warming")
        self.mock.queue_downstream("/api/admin/feeds/mydealz/ingest", 200, b"ok")
        states, _ = self._run(cfg)
        self.assertEqual(len(self.mock.downstream_requests), 3)
        self.assertEqual(self.sleeps, [2.0, 5.0])
        self.assertEqual(states["mydealz"].etag, '"v1"')
        self.assertEqual(states["mydealz"].body_sha256, hashlib.sha256(SAMPLE_RSS).hexdigest())

        # Next run: DealScout returns persistent 500 -> validators and hash MUST NOT advance
        self.sleeps.clear()
        self.now += 300
        self.mock.queue_upstream(
            "/rss/mydealz",
            200,
            SAMPLE_RSS_V2,
            {"ETag": '"v2"', "Last-Modified": "Fri, 25 Dec 2026 13:00:00 GMT"},
        )
        self.mock.queue_downstream("/api/admin/feeds/mydealz/ingest", 500, b"boom")
        states, logs = self._run(cfg)
        self.assertEqual(states["mydealz"].etag, '"v1"')
        self.assertIsNone(states["mydealz"].last_modified)
        self.assertEqual(states["mydealz"].body_sha256, hashlib.sha256(SAMPLE_RSS).hexdigest())
        self.assertEqual(states["mydealz"].consecutive_failures, 1)
        self.assertEqual(states["mydealz"].backoff_until, 0.0)
        self.assertIn("ingest_failed", logs)

    def test_inter_feed_jitter_skips_backed_off_feeds(self) -> None:
        self.state_file.write_text(
            json.dumps(
                {
                    "b-blocked": {
                        "backoff_until": self.now + 3600,
                        "consecutive_failures": 2,
                    }
                }
            ),
            encoding="utf-8",
        )
        self.mock.queue_upstream("/rss/a", 200, SAMPLE_RSS)
        self.mock.queue_upstream("/rss/c", 200, SAMPLE_RSS)
        cfg = self._cfg(
            {
                "a-first": f"{self.base_url}/rss/a",
                "b-blocked": f"{self.base_url}/rss/b",
                "c-third": f"{self.base_url}/rss/c",
            }
        )
        self._run(cfg)
        self.assertEqual(len(self.sleeps), 1)
        self.assertGreaterEqual(self.sleeps[0], 5.0)
        self.assertLessEqual(self.sleeps[0], 15.0)
        self.assertEqual(
            [path for path, _ in self.mock.upstream_requests],
            ["/rss/a", "/rss/c"],
        )

    def test_corrupt_state_recovery_and_pruning(self) -> None:
        self.state_file.write_text("{not valid json", encoding="utf-8")
        self.mock.queue_upstream("/rss/a", 200, SAMPLE_RSS)
        cfg = self._cfg({"a": f"{self.base_url}/rss/a"})
        states, logs = self._run(cfg)
        self.assertIn("state_corrupt", logs)
        self.assertIn("a", states)

        # Save should prune removed slugs
        cfg2 = self._cfg({"b": f"{self.base_url}/rss/b"})
        self.mock.queue_upstream("/rss/b", 200, SAMPLE_RSS)
        self._run(cfg2)
        saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(list(saved.keys()), ["b"])

    def test_metrics_file_content_and_0644_mode_under_restrictive_umask(self) -> None:
        old_umask = os.umask(0o077)
        try:
            self.mock.queue_upstream("/rss/mydealz", 200, SAMPLE_RSS)
            self.mock.queue_upstream("/rss/preisjaeger", 403)
            cfg = self._cfg(
                {
                    "mydealz": f"{self.base_url}/rss/mydealz",
                    "preisjaeger": f"{self.base_url}/rss/preisjaeger",
                },
                feed_delay_range=(0.0, 0.0),
            )
            self._run(cfg)
        finally:
            os.umask(old_umask)

        mode = stat.S_IMODE(self.metrics_file.stat().st_mode)
        self.assertEqual(mode, 0o644)
        text = self.metrics_file.read_text(encoding="utf-8")
        self.assertIn(f"dealscout_relay_last_run_timestamp_seconds {self.now:.3f}", text)
        self.assertIn('dealscout_relay_feed_consecutive_failures{slug="mydealz"} 0', text)
        self.assertIn('dealscout_relay_feed_consecutive_failures{slug="preisjaeger"} 1', text)
        self.assertIn('dealscout_relay_feed_last_http_status{slug="mydealz"} 200', text)
        self.assertIn('dealscout_relay_feed_last_http_status{slug="preisjaeger"} 403', text)
        self.assertIn(
            f'dealscout_relay_feed_backoff_until_timestamp_seconds{{slug="preisjaeger"}} {self.now + 900:.3f}',
            text,
        )
        self.assertIn(
            f'dealscout_relay_feed_last_success_timestamp_seconds{{slug="mydealz"}} {self.now:.3f}',
            text,
        )

    def test_cli_exit_codes_and_token_redaction(self) -> None:
        config_path = self.tmp / "config.json"
        token_path = self.tmp / "token"
        token_path.write_text(f"{TEST_TOKEN}\n", encoding="utf-8")
        config_path.write_text(
            json.dumps(
                {
                    "target_base_url": self.base_url,
                    "user_agent": USER_AGENT,
                    "feeds": {"mydealz": f"{self.base_url}/rss/mydealz"},
                    "state_file": str(self.state_file),
                    "metrics_file": str(self.metrics_file),
                }
            ),
            encoding="utf-8",
        )

        # Per-feed failure still exits 0
        self.mock.queue_upstream("/rss/mydealz", 403)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = relay.main(["--config", str(config_path), "--token-file", str(token_path)])
        self.assertEqual(rc, 0)
        self.assertNotIn(TEST_TOKEN, buf.getvalue())

        # Empty token exits non-zero
        token_path.write_text("  \n", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = relay.main(["--config", str(config_path), "--token-file", str(token_path)])
        self.assertEqual(rc, 1)

        # Missing config exits non-zero
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = relay.main(["--config", str(self.tmp / "missing.json"), "--token-file", str(token_path)])
        self.assertEqual(rc, 1)

    def test_post_ingest_refuses_redirect_and_does_not_leak_token(self) -> None:
        self.mock.queue_upstream("/rss/mydealz", 200, SAMPLE_RSS, {"ETag": '"v1"'})
        self.mock.queue_downstream(
            "/api/admin/feeds/mydealz/ingest",
            302,
            b"",
            {"Location": f"{self.base_url}/redirect-target"},
        )
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})
        states, logs = self._run(cfg)

        self.assertEqual(len(self.mock.upstream_requests), 1)  # redirect target was NOT hit
        self.assertEqual(states["mydealz"].consecutive_failures, 1)
        self.assertIsNone(states["mydealz"].etag)
        self.assertIsNone(states["mydealz"].body_sha256)
        self.assertIn("ingest_failed", logs)
        self.assertNotIn(TEST_TOKEN, logs)

    def test_corrupt_gzip_stream_is_isolated_per_feed(self) -> None:
        # Valid gzip header followed by garbage deflate payload raises zlib.error.
        corrupt_gz = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03\xff\xff\xff\xff\x00\x00\x00\x00\x00\x00"
        self.mock.queue_upstream("/rss/bad", 200, corrupt_gz, {"Content-Encoding": "gzip"})
        self.mock.queue_upstream("/rss/good", 200, SAMPLE_RSS)
        cfg = self._cfg(
            {
                "a-bad": f"{self.base_url}/rss/bad",
                "b-good": f"{self.base_url}/rss/good",
            },
            feed_delay_range=(0.0, 0.0),
        )
        states, logs = self._run(cfg)
        self.assertEqual(states["a-bad"].consecutive_failures, 1)
        self.assertEqual(states["a-bad"].last_status, 0)
        self.assertEqual(states["b-good"].consecutive_failures, 0)
        self.assertEqual(len(self.mock.downstream_requests), 1)
        self.assertIn("fetch_failed", logs)

    def test_unrelated_errors_do_not_skew_403_backoff_schedule(self) -> None:
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})
        for _ in range(3):
            self.mock.queue_upstream("/rss/mydealz", 500)
            self._run(cfg)

        self.mock.queue_upstream("/rss/mydealz", 403)
        states, _ = self._run(cfg)
        self.assertEqual(states["mydealz"].consecutive_failures, 4)
        self.assertEqual(states["mydealz"].backoff_streak, 1)
        # First 403 MUST start at 15m (900s), not jump ahead due to prior 500s.
        self.assertEqual(states["mydealz"].backoff_until, self.now + 900)

    def test_invalid_utf8_xml_rejected_before_post(self) -> None:
        bad_utf8_xml = b'<?xml version="1.0" encoding="ISO-8859-1"?><rss><channel><title>\xff</title></channel></rss>'
        self.mock.queue_upstream("/rss/mydealz", 200, bad_utf8_xml)
        cfg = self._cfg({"mydealz": f"{self.base_url}/rss/mydealz"})
        states, logs = self._run(cfg)
        self.assertEqual(self.mock.downstream_requests, [])
        self.assertEqual(states["mydealz"].consecutive_failures, 1)
        self.assertEqual(states["mydealz"].backoff_streak, 1)
        self.assertIn("invalid_xml", logs)


if __name__ == "__main__":
    unittest.main()
