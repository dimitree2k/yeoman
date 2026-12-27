#!/usr/bin/env bash
# The one way merged code goes live, and the way back.
#
#   deploy.sh auto      Overseer, every 10 min: deploy origin/main when it is ahead of the
#                       live version and its CI checks passed. Quiet when nothing to do.
#   deploy.sh now       Owner /deploy on Telegram: deploy origin/main now (ignores the hold,
#                       the auto switch and pending CI).
#   deploy.sh restore   Owner /restore on Telegram: go back to the last version that passed
#                       the smoke check (one further back each time it is sent again).
#
# Every deploy is smoke-checked (gateway and bridge active, WhatsApp bridge connected,
# no traceback). A failed deploy is rolled back to the last good version automatically,
# and the failed commit is held: auto mode does not try it again, a newer merge is tried.
# The main checkout stays on main; a restore deploys from a separate known-good worktree.
#
# Exit: 0 live and healthy (or nothing to do), 1 deploy failed and was rolled back
# (or the target is held after an earlier failure), 2 not deployed (checkout not clean,
# CI red, ...), 3 rollback failed, 4 another deploy holds the lock, 5 waiting for CI,
# 6 auto-deploy is switched off.
set -uo pipefail

MODE="${1:-auto}"
REPO="${YEOMAN_DEPLOY_REPO:-$HOME/Documents/yeoman}"
YH="${YEOMAN_HOME:-$HOME/.yeoman}"
STATE_DIR="$YH/data/ops/deploy"
STATE="$STATE_DIR/state.json"
LAST_DEPLOY="$STATE_DIR/last-deploy.json"
GOOD_WT="${YEOMAN_GOOD_WORKTREE:-$HOME/.cache/yeoman-deploy/good}"
LOG="${YEOMAN_GATEWAY_LOG:-$YH/var/logs/gateway.log}"
SMOKE_S="${DEPLOY_SMOKE_S:-300}"
GH_REPO="${YEOMAN_GH_REPO:-dimitree2k/yeoman}"
YEOMAN_BIN="${YEOMAN_BIN:-yeoman}"
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$STATE_DIR" "$YH/run"
[ -s "$STATE" ] || echo '{}' > "$STATE"

case "$MODE" in auto|now|restore) ;; *) echo "usage: deploy.sh auto|now|restore"; exit 2 ;; esac

# Only the two Telegram values are read from .env.
env_value() { sed -n "s/^$1=//p" "$YH/.env" 2>/dev/null | tail -1 | tr -d "\"'"; }
notify() {
  echo "notify: $1"
  [ -n "${DEPLOY_NO_NOTIFY:-}" ] && return 0
  local token chat
  token="$(env_value TELEGRAM_BOT_TOKEN)"; chat="$(env_value TELEGRAM_OWNER_CHAT_ID)"
  [ -n "$token" ] && [ -n "$chat" ] || return 0
  curl --fail --silent --show-error --max-time 15 \
    -X POST "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode chat_id="$chat" --data-urlencode text="$1" >/dev/null || true
}

get() { jq -r --arg k "$1" '.[$k] // "" | if type == "array" then join(" ") else . end' "$STATE"; }
put() {  # put key value [key value ...]
  local args=() filter="." i=0
  while [ "$#" -ge 2 ]; do
    args+=(--arg "k$i" "$1" --arg "v$i" "$2"); filter="$filter | .[\$k$i] = \$v$i"
    shift 2; i=$((i + 1))
  done
  jq "${args[@]}" "$filter" "$STATE" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
}
now_iso() { date +%FT%T%z; }
short() { git -C "$REPO" log -1 --format='%h %s' "$1" 2>/dev/null | cut -c1-90; }
# A notice about the same commit and reason goes out once.
notify_once() {
  [ "$(get notified)" = "$1" ] && return 0
  put notified "$1"; notify "$2"
}
mark_good() {  # newest first, at most five, no duplicates
  jq --arg s "$1" '.good = $s | .goods = ([$s] + ((.goods // []) - [$s]))[:5]' "$STATE" \
    > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
}

exec 9>"$YH/run/deploy.lock"
if [ "$MODE" = auto ]; then
  flock -n 9 || { echo "another deploy is running"; exit 4; }
else
  flock -w 1800 9 || { notify "⚠️ $MODE: another deploy held the lock for 30 min; nothing done."; exit 4; }
fi
export YEOMAN_DEPLOY_LOCK_HELD=1

units_active() {
  systemctl --user is-active --quiet yeoman-gateway.service \
    && systemctl --user is-active --quiet yeoman-bridge.service
}

smoke() {  # smoke <first new log line>
  local start_line="$1" deadline=$((SECONDS + SMOKE_S)) fresh
  while [ "$SECONDS" -lt "$deadline" ]; do
    sleep "${DEPLOY_SMOKE_POLL_S:-10}"
    units_active || continue
    fresh="$(tail -n +"$start_line" "$LOG" 2>/dev/null || true)"
    if grep -qE 'WhatsApp channel fatal error|ERR_SUBSCRIBE_REPLAY|Traceback' <<<"$fresh"; then
      echo "smoke: fatal channel error or traceback after deploy"; return 1
    fi
    if grep -q 'Connected to WhatsApp bridge' <<<"$fresh"; then
      echo "smoke: gateway and bridge active, WhatsApp bridge connected"; return 0
    fi
  done
  echo "smoke: no WhatsApp bridge connection within ${SMOKE_S} s"; return 1
}

log_line() { echo $(( $(wc -l < "$LOG" 2>/dev/null || echo 0) + 1 )); }

deploy_from() {  # deploy_from <source dir>; then smoke
  local start; start="$(log_line)"
  # A commit that broke the CLI itself cannot deploy its way back: bootstrap first.
  if ! timeout 60 "$YEOMAN_BIN" --help >/dev/null 2>&1; then
    timeout 1500 "$1/bin/deploy" || { echo "bootstrap from $1 failed"; return 1; }
  fi
  (cd "$1" && YEOMAN_SOURCE_DIR="$1" timeout 1500 "$YEOMAN_BIN" deploy) || { echo "deploy command failed"; return 1; }
  smoke "$start"
}

# The known-good worktree, checked out at <sha> with Bridge dependencies installed.
prepare_good() {
  local sha="$1" lockhash
  if [ ! -e "$GOOD_WT/.git" ]; then
    mkdir -p "$(dirname "$GOOD_WT")"
    git -C "$REPO" worktree add -q --detach "$GOOD_WT" "$sha" || return 1
  elif [ "$(git -C "$GOOD_WT" rev-parse HEAD)" != "$sha" ]; then
    git -C "$GOOD_WT" checkout -q --detach "$sha" || return 1
  fi
  lockhash="$(sha256sum "$GOOD_WT/packages/bridge/package-lock.json" 2>/dev/null | cut -c1-16)"
  if [ ! -x "$GOOD_WT/packages/bridge/node_modules/.bin/tsc" ] \
      || [ "$(cat "$GOOD_WT/.deploy-npm-lock" 2>/dev/null)" != "$lockhash" ]; then
    npm ci --prefix "$GOOD_WT/packages/bridge" --no-audit --no-fund >/dev/null || return 1
    echo "$lockhash" > "$GOOD_WT/.deploy-npm-lock"
  fi
}

# A deploy someone ran by hand (yeoman deploy) from the main checkout counts as live.
adopt_manual_deploy() {
  [ -s "$LAST_DEPLOY" ] || return 0
  local sha source at
  sha="$(jq -r '.sha // ""' "$LAST_DEPLOY")"; source="$(jq -r '.source // ""' "$LAST_DEPLOY")"
  at="$(jq -r '.at // ""' "$LAST_DEPLOY")"
  [ -n "$sha" ] && [ "$at" != "$(get manual_at)" ] || return 0
  put manual_at "$at"
  if [ "$(realpath -m "$source")" = "$(realpath -m "$REPO")" ]; then
    put live "$sha" live_kind manual live_at "$at"
    # Healthy now and not the held commit: a usable way back.
    if units_active && [ "$sha" != "$(get held)" ]; then mark_good "$sha"; fi
  fi
}

# Restore: the good version after the live one (one further back on each /restore).
restore_target() {
  local live="$1" found=""
  for sha in $(get goods); do
    if [ -n "$found" ]; then echo "$sha"; return; fi
    [ "$sha" = "$live" ] && found=1
  done
  [ -n "$found" ] || { for sha in $(get goods); do echo "$sha"; return; done; }
}

rollback() {  # rollback <why>; exit 1 when healthy again, 3 otherwise
  local live target
  live="$(get live)"; target="$(restore_target "$live")"
  if [ -z "$target" ]; then
    notify "🔴 $1. No earlier good version is recorded, so nothing was restored. Needs a look."
    return 3
  fi
  if ! prepare_good "$target"; then
    notify "🔴 $1. Preparing the known-good version $(short "$target") failed; nothing restored."
    return 3
  fi
  if deploy_from "$GOOD_WT"; then
    put live "$target" live_kind restore live_at "$(now_iso)"
    notify "⏪ $1. Restored $(short "$target"); smoke check passed. Auto-deploy skips the held commit; a newer merge is tried again, /deploy forces origin/main."
    return 1
  fi
  put live "$target" live_kind restore live_at "$(now_iso)"
  notify "🔴 $1. Restored $(short "$target"), but WhatsApp still does not connect, so the code is probably not the cause (WhatsApp session, network?). Send /restore again to go one version further back."
  return 3
}

# ── restore ──────────────────────────────────────────────────────────────────
if [ "$MODE" = restore ]; then
  adopt_manual_deploy
  live="$(get live)"
  [ -n "$live" ] && [ "$(get live_kind)" != restore ] && put held "$live"
  rollback "Restore requested from Telegram"
  rc=$?; [ "$rc" = 1 ] && exit 0; exit "$rc"
fi

# ── auto / now ───────────────────────────────────────────────────────────────
if [ "$MODE" = auto ] && [ "$(cat "$STATE_DIR/auto" 2>/dev/null || echo on)" = off ]; then
  echo "auto-deploy is off"; exit 6
fi
git -C "$REPO" fetch -q origin main || { notify_once "fetch" "⚠️ Auto-deploy: git fetch failed."; exit 2; }
target="$(git -C "$REPO" rev-parse origin/main)"
adopt_manual_deploy
live="$(get live)"
# First run: the version running now becomes the first way back.
if [ -z "$(get good)" ] && units_active; then
  head="$(git -C "$REPO" rev-parse HEAD)"; mark_good "${live:-$head}"
  [ -n "$live" ] || put live "$head" live_kind adopted live_at "$(now_iso)"
  live="$(get live)"
fi

if [ "$target" = "$live" ] && [ "$(get live_kind)" != restore ]; then
  [ "$MODE" = now ] && notify "✅ origin/main ($(short "$target")) is already live."
  exit 0
fi
if [ "$MODE" = auto ] && [ "$target" = "$(get held)" ]; then
  echo "origin/main $target is held after a failed deploy"; exit 1
fi

branch="$(git -C "$REPO" symbolic-ref --short -q HEAD || echo detached)"
if [ "$branch" != main ] || [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ] \
    || ! git -C "$REPO" merge-base --is-ancestor HEAD "$target"; then
  notify_once "dirty:$target" "⚠️ Deploy of $(short "$target") skipped: the main checkout is not a clean fast-forward of main (branch $branch). Nothing changed."
  exit 2
fi

if [ "$MODE" = auto ]; then
  checks="$(gh api "repos/$GH_REPO/commits/$target/check-runs" \
    -q '.check_runs[] | "\(.status) \(.conclusion)"' 2>/dev/null)" || { echo "CI state unknown"; exit 5; }
  # Check runs can take a moment to appear after a merge; a commit without any is not held up.
  if [ -z "$checks" ]; then
    age=$(( $(date +%s) - $(git -C "$REPO" log -1 --format=%ct "$target") ))
    [ "$age" -ge 600 ] || { echo "no CI checks yet"; exit 5; }
    checks="completed none"
  fi
  if grep -qvE '^completed ' <<<"$checks"; then echo "CI still running"; exit 5; fi
  if grep -qE ' (failure|cancelled|timed_out|action_required)$' <<<"$checks"; then
    notify_once "ci:$target" "⚠️ Not deploying $(short "$target"): its CI checks failed. Send /deploy to deploy it anyway."
    exit 2
  fi
fi

changes="$(git -C "$REPO" log --no-merges --format='• %s' "${live:+$live..}$target" 2>/dev/null | head -8 | cut -c1-110)"
git -C "$REPO" merge -q --ff-only "$target" || { notify "⚠️ Deploy: fast-forward of the main checkout failed."; exit 2; }
if deploy_from "$REPO"; then
  put live "$target" live_kind main live_at "$(now_iso)" held ""
  mark_good "$target"
  notify "✅ Deployed $(short "$target"); smoke check passed.${changes:+$'\n'$changes}"
  prepare_good "$target" >/dev/null 2>&1 || true   # warm the way back for the next restore
  exit 0
fi
put held "$target" live "$target" live_kind main live_at "$(now_iso)"
rollback "Deploy of $(short "$target") failed the smoke check"
exit $?
