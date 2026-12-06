#!/usr/bin/env bash
set -euo pipefail

ORIN_SSH=""
RTSP_URL=""
RTSP_PORT="8554"
WEBRTC_PORT="8889"
HLS_PORT="8888"
OPEN_BROWSER=true

usage() {
  cat <<EOF
Usage: $0 [OPTIONS]

Bridge an edge-anonymizer RTSP stream into Firefox via MediaMTX WebRTC/HLS.

Options:
  --orin [USER@HOST]   Open an SSH tunnel to Orin NX (default: johannes@192.168.178.72)
  --rtsp-url URL       Source RTSP URL (default: rtsp://127.0.0.1:<rtsp-port>/anonymized)
  --rtsp-port PORT     Local RTSP tunnel port when --orin is set (default: 8554)
  --port PORT          Local MediaMTX WebRTC HTTP port (default: 8889)
  --hls-port PORT      Local MediaMTX HLS HTTP port (default: 8888)
  --no-open            Do not automatically open Firefox
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --orin)
      if [[ $# -gt 1 && "$2" != -* ]]; then
        ORIN_SSH="$2"
        shift 2
      else
        ORIN_SSH="johannes@192.168.178.72"
        shift
      fi
      ;;
    --rtsp-url)
      RTSP_URL="$2"
      shift 2
      ;;
    --rtsp-port)
      RTSP_PORT="$2"
      shift 2
      ;;
    --port)
      WEBRTC_PORT="$2"
      shift 2
      ;;
    --hls-port)
      HLS_PORT="$2"
      shift 2
      ;;
    --no-open)
      OPEN_BROWSER=false
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
done

if [[ -z "$RTSP_URL" ]]; then
  RTSP_URL="rtsp://127.0.0.1:${RTSP_PORT}/anonymized"
fi

TMP_DIR="$(mktemp -d -t edge-anon-preview.XXXXXX)"
SSH_PID=""
MTX_PID=""

cleanup() {
  if [[ -n "$MTX_PID" ]]; then
    kill "$MTX_PID" 2>/dev/null || true
    wait "$MTX_PID" 2>/dev/null || true
  fi
  if [[ -n "$SSH_PID" ]]; then
    kill "$SSH_PID" 2>/dev/null || true
    wait "$SSH_PID" 2>/dev/null || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

if [[ -n "$ORIN_SSH" ]]; then
  echo "Opening SSH tunnel 127.0.0.1:${RTSP_PORT} -> ${ORIN_SSH}:127.0.0.1:8554..."
  ssh -o BatchMode=yes -o ExitOnForwardFailure=yes -N \
    -L "127.0.0.1:${RTSP_PORT}:127.0.0.1:8554" "$ORIN_SSH" &
  SSH_PID=$!

  for _ in $(seq 50); do
    if ! kill -0 "$SSH_PID" 2>/dev/null; then
      echo "SSH tunnel exited unexpectedly." >&2
      exit 1
    fi
    if bash -c "exec 3<>/dev/tcp/127.0.0.1/${RTSP_PORT}" 2>/dev/null; then
      break
    fi
    sleep 0.1
  done
fi

cat > "$TMP_DIR/mediamtx.yml" <<EOF
rtsp: no
rtmp: no
srt: no
hls: yes
hlsAddress: 127.0.0.1:${HLS_PORT}
webrtc: yes
webrtcAddress: 127.0.0.1:${WEBRTC_PORT}
paths:
  anonymized:
    source: ${RTSP_URL}
    sourceOnDemand: yes
    rtspTransport: tcp
EOF

if command -v mediamtx >/dev/null 2>&1; then
  mediamtx "$TMP_DIR/mediamtx.yml" >"$TMP_DIR/mediamtx.log" 2>&1 &
  MTX_PID=$!
else
  nix run nixpkgs#mediamtx -- "$TMP_DIR/mediamtx.yml" >"$TMP_DIR/mediamtx.log" 2>&1 &
  MTX_PID=$!
fi

for _ in $(seq 80); do
  if ! kill -0 "$MTX_PID" 2>/dev/null; then
    echo "MediaMTX failed to start:" >&2
    cat "$TMP_DIR/mediamtx.log" >&2
    exit 1
  fi
  if bash -c "exec 3<>/dev/tcp/127.0.0.1/${WEBRTC_PORT}" 2>/dev/null; then
    break
  fi
  sleep 0.15
done

WEBRTC_URL="http://127.0.0.1:${WEBRTC_PORT}/anonymized"
HLS_URL="http://127.0.0.1:${HLS_PORT}/anonymized"
echo "Firefox WebRTC preview: ${WEBRTC_URL}"
echo "Fallback HLS preview:   ${HLS_URL}"

if [[ "$OPEN_BROWSER" == "true" ]]; then
  if command -v firefox >/dev/null 2>&1; then
    nohup firefox "$WEBRTC_URL" >/dev/null 2>&1 &
  elif command -v xdg-open >/dev/null 2>&1; then
    nohup xdg-open "$WEBRTC_URL" >/dev/null 2>&1 &
  else
    echo "Neither firefox nor xdg-open found; open ${WEBRTC_URL} manually."
  fi
fi

echo "Preview proxy running (press Ctrl-C to stop)..."
wait "$MTX_PID"
