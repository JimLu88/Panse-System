#!/usr/bin/env bash
# Shared production deployment guard.
#
# It prevents two workstations from changing the NAS release concurrently.
# The lock is held for the whole unified API + Web release. Standalone API or
# Web deployments also acquire the same lock, so the protection cannot be
# bypassed accidentally by using an older entry point.

PANSE_NAS_DEPLOY_LOCK_DIR="${PANSE_NAS_DEPLOY_LOCK_DIR:-$NAS_DIR/.panse-release-lock}"

panse_acquire_finance_release_guard() {
  local encoded reply source_input_fd source_output_fd
  encoded=$(base64 < scripts/lib/finance_release_lock.py | tr -d '\r\n')
  # The host process outlives API replacement. A probe-only check would race
  # with the next scheduled finance job between checking and restarting.
  coproc PANSE_FINANCE_LOCK_PROCESS { "${SSH[@]}" "sudo /usr/bin/python3 -u -c \"import base64; exec(base64.b64decode('$encoded'))\""; }
  # Capture together: Bash can unset coproc variables after an early SSH exit.
  PANSE_FINANCE_GUARD_PID=${PANSE_FINANCE_LOCK_PROCESS_PID:-} source_input_fd=${PANSE_FINANCE_LOCK_PROCESS[1]:-} source_output_fd=${PANSE_FINANCE_LOCK_PROCESS[0]:-}
  if [[ -z "$PANSE_FINANCE_GUARD_PID" || -z "$source_input_fd" || -z "$source_output_fd" ]] ||
     ! exec {PANSE_FINANCE_GUARD_INPUT_FD}>&"$source_input_fd" ||
     ! exec {PANSE_FINANCE_GUARD_OUTPUT_FD}<&"$source_output_fd"; then
    echo "FATAL: could not open finance release lock connection; refusing deployment." >&2
    return 1
  fi
  # Close the original coprocess endpoints so closing our ordinary FDs sends EOF.
  exec {source_input_fd}>&-
  exec {source_output_fd}<&-
  export PANSE_FINANCE_GUARD_PID PANSE_FINANCE_GUARD_INPUT_FD PANSE_FINANCE_GUARD_OUTPUT_FD
  if ! IFS= read -r -t 50 reply <&"$PANSE_FINANCE_GUARD_OUTPUT_FD" || [[ "${reply%$'\r'}" != "PANSE_FINANCE_LOCK_HELD" ]]; then
    echo "FATAL: 财务同步正在运行，或无法核实其写入锁；本次不构建、不重启。等待原任务结束后再发布。${reply:+ ($reply)}" >&2
    panse_release_finance_release_guard
    return 1
  fi
  echo "[guard] finance writer locks held on NAS host; in-flight work is protected"
}

panse_assert_finance_release_guard() {
  local reply
  if [[ -z "${PANSE_FINANCE_GUARD_PID:-}" ]] || ! kill -0 "$PANSE_FINANCE_GUARD_PID" 2>/dev/null; then
    echo "FATAL: finance release lock holder is unavailable; refusing service changes." >&2
    return 1
  fi
  if ! printf 'PING\n' >&"$PANSE_FINANCE_GUARD_INPUT_FD" ||
     ! IFS= read -r -t 10 reply <&"$PANSE_FINANCE_GUARD_OUTPUT_FD" || [[ "${reply%$'\r'}" != "PANSE_FINANCE_LOCK_HELD" ]]; then
    echo "FATAL: finance release lock connection was lost; refusing service changes." >&2
    return 1
  fi
}

panse_run_with_finance_guard() (
  # Git Bash closes coprocess-derived descriptors across exec, even dup'ed
  # numbered FDs. Source the entry in a forked shell instead: the connection
  # survives, script variables stay isolated, and only the parent releases it.
  trap - EXIT
  source "$@"
)

panse_release_finance_release_guard() {
  if [[ -n "${PANSE_FINANCE_GUARD_INPUT_FD:-}" ]]; then
    exec {PANSE_FINANCE_GUARD_INPUT_FD}>&-
    unset PANSE_FINANCE_GUARD_INPUT_FD
  fi
  if [[ -n "${PANSE_FINANCE_GUARD_OUTPUT_FD:-}" ]]; then
    exec {PANSE_FINANCE_GUARD_OUTPUT_FD}<&-
    unset PANSE_FINANCE_GUARD_OUTPUT_FD
  fi
  if [[ -n "${PANSE_FINANCE_GUARD_PID:-}" ]]; then
    wait "$PANSE_FINANCE_GUARD_PID" 2>/dev/null || true
    unset PANSE_FINANCE_GUARD_PID
  fi
}

panse_acquire_nas_deploy_lock() {
  if [[ "${PANSE_NAS_DEPLOY_LOCK_HELD:-0}" == "1" ]]; then
    return 0
  fi

  PANSE_NAS_DEPLOY_LOCK_TOKEN="${PANSE_NAS_DEPLOY_LOCK_TOKEN:-$(date -u +%Y%m%dT%H%M%SZ)-$$-${RANDOM}}"
  export PANSE_NAS_DEPLOY_LOCK_TOKEN

  local owner="${PANSE_NAS_DEPLOY_LOCK_TOKEN}|$(hostname)|$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
  if ! "${SSH[@]}" "set -eu; if mkdir '$PANSE_NAS_DEPLOY_LOCK_DIR' 2>/dev/null; then printf '%s\\n' '$owner' > '$PANSE_NAS_DEPLOY_LOCK_DIR/owner'; else echo 'LOCKED_BY='\$(cat '$PANSE_NAS_DEPLOY_LOCK_DIR/owner' 2>/dev/null || echo unknown); exit 23; fi"; then
    echo "FATAL: another Panse ERP deployment is active on the NAS. Wait for it to finish; do not remove the lock without checking the other workstation." >&2
    return 1
  fi

  PANSE_NAS_DEPLOY_LOCK_HELD=1
  export PANSE_NAS_DEPLOY_LOCK_HELD
  if ! panse_acquire_finance_release_guard; then
    panse_release_nas_deploy_lock
    return 1
  fi
  echo "[guard] acquired NAS deployment lock: $PANSE_NAS_DEPLOY_LOCK_TOKEN"
}

panse_release_nas_deploy_lock() {
  if [[ "${PANSE_NAS_DEPLOY_LOCK_HELD:-0}" != "1" || -z "${PANSE_NAS_DEPLOY_LOCK_TOKEN:-}" ]]; then
    return 0
  fi

  panse_release_finance_release_guard
  "${SSH[@]}" "set -eu; if [ -f '$PANSE_NAS_DEPLOY_LOCK_DIR/owner' ] && grep -q '^${PANSE_NAS_DEPLOY_LOCK_TOKEN}|' '$PANSE_NAS_DEPLOY_LOCK_DIR/owner'; then rm -f '$PANSE_NAS_DEPLOY_LOCK_DIR/owner'; rmdir '$PANSE_NAS_DEPLOY_LOCK_DIR'; fi" || {
    echo "WARN: failed to release NAS deployment lock $PANSE_NAS_DEPLOY_LOCK_TOKEN; inspect it before the next release." >&2
    return 1
  }
  PANSE_NAS_DEPLOY_LOCK_HELD=0
  export PANSE_NAS_DEPLOY_LOCK_HELD
  echo "[guard] released NAS deployment lock: $PANSE_NAS_DEPLOY_LOCK_TOKEN"
}

panse_require_candidate_supports_database_revision() {
  local revisions revision
  revisions=$("${SSH[@]}" "$NAS_DOCKER exec panse-system-db-1 psql -U panse -d panse_erp -Atc 'select version_num from alembic_version order by version_num'")
  if [[ -z "$revisions" ]]; then
    echo "FATAL: could not read the production Alembic revision; refusing to deploy." >&2
    return 1
  fi

  while IFS= read -r revision; do
    [[ -n "$revision" ]] || continue
    if ! grep -RqsE "^revision[[:space:]]*=[[:space:]]*['\"]${revision}['\"]" backend/alembic/versions; then
      echo "FATAL: production database is at revision '$revision', but the candidate code does not contain that revision." >&2
      echo "       Refusing to replace the running API. Merge the newer migration/code first; never downgrade the database." >&2
      return 1
    fi
  done <<< "$revisions"

  echo "[guard] candidate code contains production DB revision(s): $(tr '\n' ' ' <<< "$revisions" | xargs)"
}
