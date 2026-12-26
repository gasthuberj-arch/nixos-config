#!/usr/bin/env python3
"""Periodic Pepper RSS feed relay to DealScout (stdlib only).

Fetches configured RSS/Atom XML feeds sequentially with conditional GET,
gzip decompression, XML validation, SHA-256 deduplication, and per-feed
403/429 backoff. POSTs changed XML payloads to DealScout and writes atomic
Prometheus textfile metrics plus single-line JSON logs to stderr.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import email.utils
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

FEED_DELAY_MIN_SEC = 5.0
FEED_DELAY_MAX_SEC = 15.0
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB (matches DealScout ingest limit)
READ_CHUNK_BYTES = 64 * 1024
FETCH_TIMEOUT_SEC = 20.0
INGEST_TIMEOUT_SEC = 30.0
INGEST_RETRY_DELAYS_SEC = (2.0, 5.0)
INGEST_RETRYABLE_STATUSES = frozenset({502, 503, 504})
BACKOFF_STATUSES = frozenset({403, 429})
BACKOFF_SCHEDULE_SEC = (900, 1800, 3600, 7200, 21600)
VALID_ROOT_TAGS = frozenset({"rss", "feed"})
ACCEPT_HEADER = "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.1"
CREDENTIAL_NAME = "admin_ingest_token"
DEFAULT_STATE_DIR = "/var/lib/dealscout-relay"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Authorization headers never follow cross-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


class PayloadTooLargeError(ValueError):
    """Raised when an upstream response exceeds max_body_bytes."""


@dataclass(frozen=True)
class RelayConfig:
    target_base_url: str
    user_agent: str
    feeds: dict[str, str]
    state_file: Path
    metrics_file: Path | None = None
    feed_delay_range: tuple[float, float] = (FEED_DELAY_MIN_SEC, FEED_DELAY_MAX_SEC)
    max_body_bytes: int = MAX_BODY_BYTES
    fetch_timeout_sec: float = FETCH_TIMEOUT_SEC
    ingest_timeout_sec: float = INGEST_TIMEOUT_SEC
    ingest_retry_delays: tuple[float, ...] = INGEST_RETRY_DELAYS_SEC
    backoff_schedule_sec: tuple[int, ...] = BACKOFF_SCHEDULE_SEC


@dataclass
class FeedState:
    etag: str | None = None
    last_modified: str | None = None
    body_sha256: str | None = None
    consecutive_failures: int = 0
    backoff_streak: int = 0
    backoff_until: float = 0.0
    last_status: int = 0
    last_success_ts: float = 0.0

    @classmethod
    def from_dict(cls, raw: object) -> FeedState:
        if not isinstance(raw, dict):
            return cls()
        return cls(
            etag=raw.get("etag") if isinstance(raw.get("etag"), str) else None,
            last_modified=(
                raw.get("last_modified") if isinstance(raw.get("last_modified"), str) else None
            ),
            body_sha256=(
                raw.get("body_sha256") if isinstance(raw.get("body_sha256"), str) else None
            ),
            consecutive_failures=_as_nonneg_int(raw.get("consecutive_failures")),
            backoff_streak=_as_nonneg_int(raw.get("backoff_streak")),
            backoff_until=_as_nonneg_float(raw.get("backoff_until")),
            last_status=_as_nonneg_int(raw.get("last_status")),
            last_success_ts=_as_nonneg_float(raw.get("last_success_ts")),
        )


@dataclass(frozen=True)
class FetchResult:
    status: int
    body: bytes | None = None
    etag: str | None = None
    last_modified: str | None = None
    retry_after: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class IngestResult:
    ok: bool
    status: int
    ingested: int | None = None
    error: str | None = None


def _as_nonneg_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _as_nonneg_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return max(0.0, float(value))


def _log(event: str, **fields: object) -> None:
    record: dict[str, object] = {
        "ts": datetime.now(tz=timezone.utc).isoformat(),
        "event": event,
    }
    record.update({k: v for k, v in fields.items() if v is not None})
    sys.stderr.write(json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n")
    sys.stderr.flush()


def _atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> None:
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _read_bounded(stream: io.BufferedIOBase | object, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        remaining = max_bytes + 1 - len(buf)
        chunk = stream.read(min(READ_CHUNK_BYTES, remaining))  # type: ignore[attr-defined]
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise PayloadTooLargeError(f"response exceeded {max_bytes} bytes")
    return bytes(buf)


def _decode_body(raw: bytes, content_encoding: str | None, max_bytes: int) -> bytes:
    encodings = [part.strip().lower() for part in (content_encoding or "").split(",") if part.strip()]
    if "gzip" in encodings:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            return _read_bounded(gz, max_bytes)
    return raw


def _is_valid_feed_xml(xml_bytes: bytes) -> bool:
    try:
        xml_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return False
    tag = root.tag
    local_tag = tag.rsplit("}", 1)[-1] if tag.startswith("{") else tag
    return local_tag in VALID_ROOT_TAGS


def parse_retry_after(header_value: str | None, now: float) -> float | None:
    if not header_value:
        return None
    stripped = header_value.strip()
    if not stripped:
        return None
    try:
        return max(0.0, float(int(stripped)))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(stripped)
    except (TypeError, ValueError, IndexError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
    return max(0.0, (dt - now_dt).total_seconds())


def _backoff_delay(
    consecutive_failures: int,
    schedule: tuple[int, ...],
    retry_after: str | None,
    now: float,
) -> float:
    parsed = parse_retry_after(retry_after, now)
    if parsed is not None:
        return parsed
    idx = min(max(0, consecutive_failures - 1), len(schedule) - 1)
    return float(schedule[idx])


def load_state(state_file: Path, active_slugs: set[str]) -> dict[str, FeedState]:
    if not state_file.exists():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _log("state_corrupt", path=str(state_file), error=str(exc))
        return {}
    if not isinstance(data, dict):
        _log("state_corrupt", path=str(state_file), error="top-level JSON is not an object")
        return {}
    return {
        slug: FeedState.from_dict(raw)
        for slug, raw in data.items()
        if isinstance(slug, str) and slug in active_slugs
    }


def save_state(state_file: Path, states: dict[str, FeedState], active_slugs: set[str]) -> None:
    payload = {slug: asdict(states[slug]) for slug in sorted(active_slugs) if slug in states}
    _atomic_write_text(
        state_file,
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
    )


def _escape_prom_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def write_metrics(
    metrics_file: Path,
    states: dict[str, FeedState],
    active_slugs: list[str],
    run_ts: float,
) -> None:
    lines = [
        "# HELP dealscout_relay_last_run_timestamp_seconds Unix timestamp of the last relay run.",
        "# TYPE dealscout_relay_last_run_timestamp_seconds gauge",
        f"dealscout_relay_last_run_timestamp_seconds {run_ts:.3f}",
    ]
    feed_metrics: tuple[tuple[str, str, Callable[[FeedState], str]], ...] = (
        (
            "dealscout_relay_feed_last_success_timestamp_seconds",
            "Unix timestamp of last successful check or ingest per feed.",
            lambda s: f"{s.last_success_ts:.3f}",
        ),
        (
            "dealscout_relay_feed_consecutive_failures",
            "Consecutive upstream or ingest failures per feed.",
            lambda s: str(s.consecutive_failures),
        ),
        (
            "dealscout_relay_feed_last_http_status",
            "Last upstream HTTP status code per feed (0 on network error).",
            lambda s: str(s.last_status),
        ),
        (
            "dealscout_relay_feed_backoff_until_timestamp_seconds",
            "Unix timestamp until which the feed is backed off (0 if active).",
            lambda s: f"{s.backoff_until:.3f}",
        ),
    )
    for name, help_text, fmt in feed_metrics:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        for slug in active_slugs:
            state = states.get(slug, FeedState())
            lines.append(f'{name}{{slug="{_escape_prom_label(slug)}"}} {fmt(state)}')

    # Explicit 0644 so node_exporter can read despite systemd UMask=0077.
    _atomic_write_text(metrics_file, "\n".join(lines) + "\n", mode=0o644)


def fetch_feed(
    url: str,
    state: FeedState,
    *,
    user_agent: str,
    max_body_bytes: int,
    timeout_sec: float,
) -> FetchResult:
    headers = {
        "User-Agent": user_agent,
        "Accept": ACCEPT_HEADER,
        "Accept-Encoding": "gzip",
    }
    if state.etag:
        headers["If-None-Match"] = state.etag
    if state.last_modified:
        headers["If-Modified-Since"] = state.last_modified

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            raw = _read_bounded(resp, max_body_bytes)
            body = _decode_body(raw, resp.headers.get("Content-Encoding"), max_body_bytes)
            return FetchResult(
                status=status,
                body=body,
                etag=resp.headers.get("ETag"),
                last_modified=resp.headers.get("Last-Modified"),
            )
    except urllib.error.HTTPError as exc:
        try:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            return FetchResult(status=int(exc.code), retry_after=retry_after, error=exc.reason)
        finally:
            exc.close()
    except (PayloadTooLargeError, gzip.BadGzipFile, EOFError, zlib.error) as exc:
        return FetchResult(status=0, error=str(exc))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return FetchResult(status=0, error=str(exc))


def post_ingest(
    target_base_url: str,
    slug: str,
    xml_bytes: bytes,
    *,
    token: str,
    user_agent: str,
    timeout_sec: float,
    retry_delays: tuple[float, ...],
    sleep_fn: Callable[[float], None],
) -> IngestResult:
    quoted_slug = urllib.parse.quote(slug, safe="")
    url = f"{target_base_url.rstrip('/')}/api/admin/feeds/{quoted_slug}/ingest"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/rss+xml",
        "Accept": "application/json",
        "User-Agent": user_agent,
    }

    last_status = 0
    last_error = "unknown error"
    attempts = 1 + len(retry_delays)

    for attempt in range(attempts):
        req = urllib.request.Request(url, data=xml_bytes, headers=headers, method="POST")
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout_sec) as resp:
                status = int(resp.status)
                resp_body = resp.read(READ_CHUNK_BYTES)
                if 200 <= status < 300:
                    ingested: int | None = None
                    try:
                        payload = json.loads(resp_body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        payload = None
                    if isinstance(payload, dict):
                        raw_ingested = payload.get("ingested")
                        if isinstance(raw_ingested, int) and not isinstance(raw_ingested, bool):
                            ingested = raw_ingested
                    return IngestResult(ok=True, status=status, ingested=ingested)
                last_status = status
                last_error = f"unexpected HTTP {status}"
                retryable = status in INGEST_RETRYABLE_STATUSES
        except urllib.error.HTTPError as exc:
            try:
                last_status = int(exc.code)
                last_error = f"HTTP {last_status}"
                retryable = last_status in INGEST_RETRYABLE_STATUSES
            finally:
                exc.close()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_status = 0
            last_error = str(exc)
            retryable = True

        if retryable and attempt < len(retry_delays):
            sleep_fn(retry_delays[attempt])
            continue
        break

    return IngestResult(ok=False, status=last_status, error=last_error)


def _process_feed(
    slug: str,
    url: str,
    state: FeedState,
    cfg: RelayConfig,
    *,
    token: str,
    now_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> None:
    result = fetch_feed(
        url,
        state,
        user_agent=cfg.user_agent,
        max_body_bytes=cfg.max_body_bytes,
        timeout_sec=cfg.fetch_timeout_sec,
    )
    now = now_fn()
    state.last_status = result.status

    if result.status == 304:
        state.consecutive_failures = 0
        state.backoff_streak = 0
        state.backoff_until = 0.0
        state.last_success_ts = now
        _log("feed_checked", slug=slug, outcome="not_modified", upstream_status=304)
        return

    if result.status in BACKOFF_STATUSES:
        state.consecutive_failures += 1
        state.backoff_streak += 1
        delay = _backoff_delay(
            state.backoff_streak,
            cfg.backoff_schedule_sec,
            result.retry_after,
            now,
        )
        state.backoff_until = now + delay
        _log(
            "feed_backoff",
            slug=slug,
            outcome="blocked",
            upstream_status=result.status,
            consecutive_failures=state.consecutive_failures,
            backoff_until=state.backoff_until,
            error=result.error,
        )
        return

    if result.status != 200 or result.body is None:
        state.consecutive_failures += 1
        _log(
            "feed_error",
            slug=slug,
            outcome="fetch_failed",
            upstream_status=result.status,
            consecutive_failures=state.consecutive_failures,
            error=result.error,
        )
        return

    if not _is_valid_feed_xml(result.body):
        state.consecutive_failures += 1
        state.backoff_streak += 1
        delay = _backoff_delay(
            state.backoff_streak,
            cfg.backoff_schedule_sec,
            None,
            now,
        )
        state.backoff_until = now + delay
        _log(
            "feed_backoff",
            slug=slug,
            outcome="invalid_xml",
            upstream_status=200,
            bytes=len(result.body),
            consecutive_failures=state.consecutive_failures,
            backoff_until=state.backoff_until,
        )
        return

    body_sha256 = hashlib.sha256(result.body).hexdigest()
    if body_sha256 == state.body_sha256:
        if result.etag is not None:
            state.etag = result.etag
        if result.last_modified is not None:
            state.last_modified = result.last_modified
        state.consecutive_failures = 0
        state.backoff_streak = 0
        state.backoff_until = 0.0
        state.last_success_ts = now
        _log(
            "feed_checked",
            slug=slug,
            outcome="unchanged_hash",
            upstream_status=200,
            bytes=len(result.body),
        )
        return

    ingest = post_ingest(
        cfg.target_base_url,
        slug,
        result.body,
        token=token,
        user_agent=cfg.user_agent,
        timeout_sec=cfg.ingest_timeout_sec,
        retry_delays=cfg.ingest_retry_delays,
        sleep_fn=sleep_fn,
    )
    if ingest.ok:
        state.etag = result.etag
        state.last_modified = result.last_modified
        state.body_sha256 = body_sha256
        state.consecutive_failures = 0
        state.backoff_streak = 0
        state.backoff_until = 0.0
        state.last_success_ts = now_fn()
        _log(
            "feed_ingested",
            slug=slug,
            outcome="ingested",
            upstream_status=200,
            downstream_status=ingest.status,
            ingested=ingest.ingested,
            bytes=len(result.body),
        )
        return

    # Downstream failure: keep prior validators and body_sha256 so the next run retries.
    state.consecutive_failures += 1
    _log(
        "feed_error",
        slug=slug,
        outcome="ingest_failed",
        upstream_status=200,
        downstream_status=ingest.status,
        bytes=len(result.body),
        consecutive_failures=state.consecutive_failures,
        error=ingest.error,
    )


def run_relay(
    cfg: RelayConfig,
    *,
    token: str,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> dict[str, FeedState]:
    """Run one relay pass over all configured feeds, persisting state and metrics."""
    random_gen = rng if rng is not None else random.Random()
    active_slugs = sorted(cfg.feeds.keys())
    active_set = set(active_slugs)
    states = load_state(cfg.state_file, active_set)
    attempted_upstream = False
    min_delay, max_delay = cfg.feed_delay_range

    for slug in active_slugs:
        state = states.setdefault(slug, FeedState())
        now = now_fn()
        if state.backoff_until > now:
            _log(
                "feed_skipped",
                slug=slug,
                outcome="backoff_skipped",
                backoff_until=state.backoff_until,
                consecutive_failures=state.consecutive_failures,
            )
            continue

        if attempted_upstream and max_delay > 0:
            sleep_fn(random_gen.uniform(min_delay, max_delay))
        attempted_upstream = True

        _process_feed(
            slug,
            cfg.feeds[slug],
            state,
            cfg,
            token=token,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
        )

    save_state(cfg.state_file, states, active_set)
    if cfg.metrics_file is not None:
        write_metrics(cfg.metrics_file, states, active_slugs, now_fn())
    return states


def _load_config(config_path: Path) -> RelayConfig:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config JSON must be an object")

    target_base_url = raw.get("target_base_url")
    user_agent = raw.get("user_agent")
    feeds = raw.get("feeds")
    if not isinstance(target_base_url, str) or not target_base_url.strip():
        raise ValueError("config.target_base_url must be a non-empty string")
    if not isinstance(user_agent, str) or not user_agent.strip():
        raise ValueError("config.user_agent must be a non-empty string")
    if not isinstance(feeds, dict) or not feeds:
        raise ValueError("config.feeds must be a non-empty object")
    for slug, url in feeds.items():
        if not isinstance(slug, str) or not isinstance(url, str):
            raise ValueError("config.feeds must map string slugs to string URLs")

    raw_state_file = raw.get("state_file")
    if isinstance(raw_state_file, str) and raw_state_file:
        state_file = Path(raw_state_file)
    else:
        state_dir = os.environ.get("STATE_DIRECTORY") or DEFAULT_STATE_DIR
        state_file = Path(state_dir) / "state.json"

    raw_metrics_file = raw.get("metrics_file")
    metrics_file = (
        Path(raw_metrics_file)
        if isinstance(raw_metrics_file, str) and raw_metrics_file
        else None
    )

    return RelayConfig(
        target_base_url=target_base_url,
        user_agent=user_agent,
        feeds=feeds,
        state_file=state_file,
        metrics_file=metrics_file,
    )


def _load_token(token_file_arg: str | None) -> str:
    if token_file_arg:
        token_path = Path(token_file_arg)
    else:
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
        if not cred_dir:
            raise ValueError("neither --token-file nor CREDENTIALS_DIRECTORY is set")
        token_path = Path(cred_dir) / CREDENTIAL_NAME
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"token file {token_path} is empty")
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Relay Pepper RSS feeds to DealScout.")
    parser.add_argument("--config", required=True, help="Path to JSON configuration file.")
    parser.add_argument(
        "--token-file",
        default=None,
        help="Path to bearer token file (defaults to $CREDENTIALS_DIRECTORY/admin_ingest_token).",
    )
    args = parser.parse_args(argv)

    try:
        cfg = _load_config(Path(args.config))
        token = _load_token(args.token_file)
        run_relay(cfg, token=token)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _log("fatal_error", error=str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
