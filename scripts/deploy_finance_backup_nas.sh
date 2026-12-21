#!/usr/bin/env bash
# Called only by the unified release while its NAS lock is held.
set -euo pipefail
[[ "${PANSE_NAS_DEPLOY_LOCK_HELD:-0}" == "1" ]] || { echo 'FATAL: unified release lock required' >&2; exit 1; }
SSH_KEY="${SSH_KEY:-$HOME/.ssh/panse_nas}"
SSH_HOST="${SSH_HOST:-15068803006@DS923plus}"
SSH_PORT="${SSH_PORT:-2222}"
NAS_DOCKER="${NAS_DOCKER:-sudo /usr/local/bin/docker}"
NAS_COMPOSE="${NAS_COMPOSE:-$NAS_DOCKER compose}"
NAS_DIR="${NAS_DIR:-/volume1/docker/panse}"
[[ "$NAS_DIR" == '/volume1/docker/panse' ]] || { echo 'FATAL: Panse production directory required' >&2; exit 1; }
SSH=(ssh -i "$SSH_KEY" -o BatchMode=yes -o ConnectTimeout=20 -p "$SSH_PORT" "$SSH_HOST")
expected=$(git rev-parse HEAD)
revision=$("${SSH[@]}" "$NAS_DOCKER exec panse-system-api-1 python -c 'import os; print(os.environ.get(\"GIT_COMMIT\", \"\"))'")
[[ "$revision" == "$expected" ]] || { echo 'FATAL: API image revision does not match backup candidate' >&2; exit 1; }
local_sha=$(sha256sum deploy/finance-backup.nas.yml | cut -d' ' -f1)
target="$NAS_DIR/finance-backup.nas.yml"
"${SSH[@]}" "cat > '$target.pending'" < deploy/finance-backup.nas.yml
remote_sha=$("${SSH[@]}" "sha256sum '$target.pending'" | cut -d' ' -f1)
[[ "$remote_sha" == "$local_sha" ]] || { echo 'FATAL: backup compose transfer mismatch' >&2; exit 1; }
"${SSH[@]}" "set -eu; if [ -f '$target' ] && ! cmp -s '$target' '$target.pending'; then cp -p '$target' '$target.previous.tmp'; mv -f '$target.previous.tmp' '$target.previous'; fi; mv '$target.pending' '$target'; cd '$NAS_DIR'; $NAS_COMPOSE -p panse-system -f finance-backup.nas.yml up -d --no-build --no-deps finance-backup"
api_image=$("${SSH[@]}" "$NAS_DOCKER inspect --format '{{.Image}}' panse-system-api-1")
backup_image=$("${SSH[@]}" "$NAS_DOCKER inspect --format '{{.Image}}' panse-system-finance-backup-1")
[[ "$api_image" == "$backup_image" ]] || { echo 'FATAL: finance backup is not running the current API image' >&2; exit 1; }
for attempt in 1 2 3; do
  if "${SSH[@]}" "$NAS_DOCKER exec panse-system-finance-backup-1 python -m app.cli.unified_finance_backup health --expected-commit '$expected'"; then
    echo '[finance-backup] same-commit service running; scheduled 03:30 Asia/Shanghai'
    exit 0
  fi
  sleep 5
done
echo 'FATAL: finance backup service health failed' >&2
exit 1
