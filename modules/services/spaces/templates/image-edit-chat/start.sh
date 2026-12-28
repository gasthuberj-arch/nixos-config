#!/usr/bin/env bash
set -euo pipefail

mkdir -p \
  /data/threads \
  /data/uploads \
  /data/outputs \
  /data/sd-models/diffusion_models \
  /data/sd-models/text_encoders \
  /data/sd-models/vae \
  /data/sd-models/loras \
  /data/sd-models/recipes

SECRET_FILE="/data/.secret_key_base"
if [ ! -s "$SECRET_FILE" ]; then
  (
    umask 077
    python3 -c 'import secrets; print(secrets.token_hex(64), end="")' > "${SECRET_FILE}.tmp"
    mv "${SECRET_FILE}.tmp" "$SECRET_FILE"
  )
fi
chmod 0600 "$SECRET_FILE"
SECRET_KEY_BASE="$(cat "$SECRET_FILE")"
export SECRET_KEY_BASE

export PHX_SERVER=true
export PORT=4000
export DATA_DIR=/data
export SCRIPTS_DIR=/app/scripts
export SD_SERVER_BIN=/usr/local/bin/sd-server
export SD_MODEL_DIR=/data/sd-models
export SD_SERVER_PORT=8368
export ERL_FLAGS="+S 4:4 +A 8"

exec /app/bin/studio start
