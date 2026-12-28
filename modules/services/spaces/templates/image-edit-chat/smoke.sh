#!/usr/bin/env bash
set -euo pipefail

SLUG="${1:-__SLUG__}"
if [ "$SLUG" = "__SLUG__" ]; then
  SLUG="$(basename "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)")"
fi

CONTAINER="homelab-space-${SLUG}"
PODMAN=(podman --remote --url unix:///run/podman/podman.sock)

echo "==> Waking Space '${SLUG}'..."
spaces up "$SLUG"

echo "==> Waiting for '${SLUG}' to reach state 'running' (up to 120s)..."
ready=0
for _ in $(seq 1 60); do
  status_json="$(spaces list --json)"
  if printf '%s\n' "$status_json" | awk -v slug="$SLUG" '
    /"slug"/ { found = ($0 ~ "\"" slug "\"") }
    found && /"state"/ { if ($0 ~ /"running"/) { ok = 1; exit 0 }; found = 0 }
    END { exit (ok ? 0 : 1) }
  '; then
    ready=1
    break
  fi
  if printf '%s\n' "$status_json" | awk -v slug="$SLUG" '
    /"slug"/ { found = ($0 ~ "\"" slug "\"") }
    found && /"state"/ { if ($0 ~ /"error"/) { ok = 1; exit 0 }; found = 0 }
    END { exit (ok ? 0 : 1) }
  '; then
    echo "ERROR: Space '${SLUG}' entered state 'error'." >&2
    printf '%s\n' "$status_json" >&2
    spaces logs --tail 80 "$SLUG" >&2 || true
    exit 1
  fi
  sleep 2
done

if [ "$ready" -ne 1 ]; then
  echo "ERROR: Space '${SLUG}' did not become running in time." >&2
  spaces logs --tail 80 "$SLUG" >&2 || true
  exit 1
fi

echo "==> Checking Vulkan GPU..."
"${PODMAN[@]}" exec "$CONTAINER" vulkaninfo --summary | head -n 40

echo "==> Checking sd-server binary..."
"${PODMAN[@]}" exec "$CONTAINER" sh -c 'sd-server --help | head -n 20'

echo "==> Checking sd-server capabilities on 127.0.0.1:8368..."
"${PODMAN[@]}" exec "$CONTAINER" curl -fsS http://127.0.0.1:8368/sdcpp/v1/capabilities

echo "==> Checking writable /cache/huggingface and /data..."
"${PODMAN[@]}" exec "$CONTAINER" test -w /cache/huggingface
"${PODMAN[@]}" exec "$CONTAINER" test -w /data

echo "==> Checking Phoenix /healthz on 127.0.0.1:4000..."
"${PODMAN[@]}" exec "$CONTAINER" curl -fsS http://127.0.0.1:4000/healthz

echo "==> Smoke test PASSED for '${SLUG}'."
