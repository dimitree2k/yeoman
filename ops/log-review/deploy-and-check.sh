#!/usr/bin/env bash
# Deploy this log review's merges through ops/deploy/deploy.sh and revert them on main
# if the smoke check fails.
# Usage: deploy-and-check.sh <squash-merge sha>...   (the review's own merges only)
# Exit 0: deployed and healthy. 2: not deployed (nothing reverted; also when
# auto-deploy is off). 1: smoke check failed; deploy.sh rolled back to the last good
# version, those commits were reverted on main and the revert deployed.
# 3: smoke check failed and the rollback or the revert did not complete.
set -uo pipefail

REPO="${YEOMAN_REPO:-$HOME/Documents/yeoman}"
WORKTREE="${WORKTREE:-$HOME/.cache/yeoman-log-review/worktree}"
DEPLOY="$REPO/ops/deploy/deploy.sh"
export PATH="$HOME/.local/bin:$PATH"
[ "$#" -gt 0 ] || { echo "no commits given"; exit 2; }

deploy_auto() {  # waits while CI runs or another deploy holds the lock (at most 30 min)
  local rc tries=0
  while :; do
    "$DEPLOY" auto; rc=$?
    case "$rc" in
      4|5) tries=$((tries + 1)); [ "$tries" -lt 60 ] || return 2; sleep 30 ;;
      6) echo "auto-deploy is off"; return 2 ;;
      *) return "$rc" ;;
    esac
  done
}

deploy_auto; rc=$?
[ "$rc" = 1 ] || exit "$rc"

echo "reverting the review's commits: $*"
git -C "$REPO" fetch -q origin main
BRANCH="log-review/revert-$(date +%Y%m%d-%H%M%S)"
git -C "$WORKTREE" checkout -q -b "$BRANCH" origin/main || exit 3
for sha in "$@"; do  # newest first: gh lists newest merges first
  git -C "$WORKTREE" revert --no-edit "$sha" || { git -C "$WORKTREE" revert --abort; exit 3; }
done
git -C "$WORKTREE" push -q -u origin "$BRANCH" || exit 3
(cd "$WORKTREE" && gh pr create --head "$BRANCH" \
  --title "Revert log-review fixes that failed the deploy smoke check" \
  --body "The automatic log review merged $*; the deploy smoke check failed, so the last good version was restored and those commits are reverted." \
  && gh pr merge "$BRANCH" --squash --delete-branch) || exit 3
git -C "$WORKTREE" checkout -q --detach origin/main || true
deploy_auto; rc=$?
[ "$rc" = 0 ] && exit 1
echo "the revert did not deploy cleanly (deploy.sh exit $rc)"; exit 3
