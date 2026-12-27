#!/usr/bin/env bash
# Daily headless log review (started by the Overseer ops-log-review runbook): reads the Overseer digest,
# lets Claude Code fix up to three issues as PRs, tests open Dependabot upgrades, deploys what it merged,
# and sends one Telegram message with everything that needs the owner.
set -euo pipefail

REPO="${YEOMAN_REPO:-$HOME/Documents/yeoman}"
REVIEW_DIR="${REVIEW_DIR:-$HOME/.yeoman/data/ops/log-review}"
WORKTREE="${WORKTREE:-$HOME/.cache/yeoman-log-review/worktree}"
AUTONOMY="$(cat "$REVIEW_DIR/autonomy" 2>/dev/null || echo pr-only)"
# The advisory dsh review of drafts uses the owner's dsh account: off unless the
# owner writes "on" into this file.
DRAFT_ADVICE="$(cat "$REVIEW_DIR/draft-advice" 2>/dev/null || echo off)"
BUDGET_USD="${LOG_REVIEW_BUDGET_USD:-8}"
TODAY="$(date +%F)"
RUN_DIR="$REVIEW_DIR/runs/$TODAY-$(date +%H%M%S)"
REPORT="$RUN_DIR/report.md"
CANDIDATES="$RUN_DIR/merge-candidates.txt"
export PATH="$HOME/.local/bin:$PATH"

# Only the two Telegram values are read from ~/.yeoman/.env; nothing else from it
# reaches this process or the agent (an ANTHROPIC_API_KEY there would also
# override the Claude Code login).
env_value() { sed -n "s/^$1=//p" "$HOME/.yeoman/.env" 2>/dev/null | tail -1 | tr -d "\"'"; }

notify() {
  local TELEGRAM_BOT_TOKEN TELEGRAM_OWNER_CHAT_ID
  TELEGRAM_BOT_TOKEN="$(env_value TELEGRAM_BOT_TOKEN)"
  TELEGRAM_OWNER_CHAT_ID="$(env_value TELEGRAM_OWNER_CHAT_ID)"
  [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_OWNER_CHAT_ID:-}" ] || return 0
  curl --fail --silent --show-error --max-time 15 \
    -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    --data-urlencode chat_id="$TELEGRAM_OWNER_CHAT_ID" \
    --data-urlencode text="$1" >/dev/null || true
}

exec 9>"$HOME/.yeoman/run/log-review.lock"
flock -n 9 || { echo "log review already running"; exit 0; }

DIGEST="$(ls -1 "$REVIEW_DIR"/digests/"$TODAY"*.json 2>/dev/null | tail -1 || true)"
if [ -z "$DIGEST" ]; then
  notify "🔎 Log review skipped: no digest for $TODAY (is ops-log-digest running?)"
  exit 0
fi
mkdir -p "$RUN_DIR"
[ -f "$REVIEW_DIR/ledger.json" ] || echo '{}' > "$REVIEW_DIR/ledger.json"

# Fresh worktree on origin/main so the owner's checkout is never touched.
git -C "$REPO" fetch -q origin main
if [ -d "$WORKTREE" ]; then
  git -C "$WORKTREE" checkout -q --detach origin/main
  git -C "$WORKTREE" reset -q --hard origin/main
  git -C "$WORKTREE" clean -qfd
else
  mkdir -p "$(dirname "$WORKTREE")"
  git -C "$REPO" worktree add -q --detach "$WORKTREE" origin/main
fi
(cd "$WORKTREE" && uv sync -q)

PROMPT="$(sed -e "s|\$DIGEST|$DIGEST|g" -e "s|\$REVIEW_DIR|$REVIEW_DIR|g" \
  -e "s|\$AUTONOMY|$AUTONOMY|g" -e "s|\$REPORT|$REPORT|g" -e "s|\$CANDIDATES|$CANDIDATES|g" "$REPO/ops/log-review/prompt.md")"
BEFORE_MAIN="$(git -C "$REPO" rev-parse origin/main)"
START_ISO="$(date -u +%FT%TZ)"

set +e
(cd "$WORKTREE" && timeout 5400 claude -p "$PROMPT" \
    --permission-mode dontAsk \
    --max-budget-usd "$BUDGET_USD" \
    --add-dir "$REVIEW_DIR" \
    --allowedTools "Read" "Grep" "Glob" "Edit" "Write" \
      "Bash(git:*)" "Bash(gh pr:*)" "Bash(uv run:*)" "Bash(uv sync:*)" "Bash(ulimit:*)" \
      "Bash(timeout:*)" "Bash(yeoman history read:*)" "Bash(ls:*)" "Bash(cat:*)" \
      "Bash(jq:*)" "Bash(rg:*)" "Bash(sqlite3 -readonly:*)" \
      "Bash(head:*)" "Bash(tail:*)" "Bash(wc:*)" "Bash(zgrep:*)" \
    --disallowedTools "Read(~/.yeoman/.env)" "Read(~/.yeoman/secrets/**)" \
      "Read(~/.yeoman/policy.json)" "Read(**/.env)" "Bash(yeoman deploy:*)" \
      "Bash(git push --force:*)" "Bash(gh pr merge:*)" "Bash(gh pr ready:*)" \
    --output-format json > "$RUN_DIR/claude.json" 2> "$RUN_DIR/claude.err")
STATUS=$?
set -e

SUMMARY="$(head -c 3000 "$REPORT" 2>/dev/null || echo "No report written (exit $STATUS).")"
# Second layer: the fixer only proposes candidates; headless dsh reviews each diff
# and only an APPROVE (plus green CI, size and path limits) is merged.
review_candidate() {
  local pr="$1" diff files lines verdict
  files="$(cd "$REPO" && gh pr view "$pr" --json files -q '.files[].path')" || return 1
  if grep -qE '(^|/)(policy|knowledge|history|migrations?)(/|\.py$)|prompts?/|personas?/|\.yeoman/' <<<"$files"; then
    echo "#$pr: touches a protected path"; return 1
  fi
  lines="$(cd "$REPO" && gh pr view "$pr" --json additions,deletions -q '.additions + .deletions')"
  [ "${lines:-999}" -le 300 ] || { echo "#$pr: $lines changed lines"; return 1; }
  (cd "$REPO" && timeout 900 gh pr checks "$pr" --watch --interval 20 >/dev/null) \
    || { echo "#$pr: CI not green"; return 1; }
  diff="$(cd "$REPO" && gh pr view "$pr" --json title,body -q '.title + "\n\n" + .body'; \
    cd "$REPO" && gh pr diff "$pr")"
  # Two independent runs from different perspectives; both must approve.
  local perspective
  for perspective in security engineering; do
    verdict="$(cd "$WORKTREE" && git checkout -q --detach "origin/log-review/${2}" 2>/dev/null; \
      { cat "$REPO/ops/log-review/review-prompt.md" \
          "$REPO/ops/log-review/review-${perspective}.md"; \
        printf '\n--- PULL REQUEST ---\n%s\n' "$diff"; } \
      | timeout 900 dsh headless - 2>> "$RUN_DIR/dsh.err")"
    printf '#%s dsh %s review:\n%s\n\n' "$pr" "$perspective" "$verdict" \
      >> "$RUN_DIR/dsh-reviews.md"
    [ "$(printf '%s\n' "$verdict" | grep -E '^VERDICT: ' | tail -1)" = "VERDICT: APPROVE" ] \
      || { echo "#$pr: dsh $perspective review blocked"; return 1; }
  done
  (cd "$REPO" && gh pr ready "$pr" >/dev/null && gh pr merge "$pr" --squash --delete-branch) \
    && echo "#$pr: approved by dsh security and engineering reviews and merged" \
    && jq --arg pr "/pull/$pr" '(.[] | select((.pr // "") | endswith($pr))) |= (.state = "merged")' \
      "$REVIEW_DIR/ledger.json" > "$REVIEW_DIR/ledger.json.tmp" \
    && mv "$REVIEW_DIR/ledger.json.tmp" "$REVIEW_DIR/ledger.json"
}

GATE=""
if [ "$AUTONOMY" = "auto-merge" ] && [ -s "$CANDIDATES" ]; then
  git -C "$REPO" fetch -q origin
  for pr in $(grep -oE '[0-9]+' "$CANDIDATES" | sort -u); do
    branch="$(cd "$REPO" && gh pr view "$pr" --json headRefName,state -q 'select(.state == "OPEN") | .headRefName')"
    case "$branch" in log-review/*) ;; *) GATE="$GATE"$'\n'"#$pr: not an open log-review PR"; continue ;; esac
    GATE="$GATE"$'\n'"$(review_candidate "$pr" "${branch#log-review/}" 2>&1 | tail -1)"
  done
  git -C "$WORKTREE" checkout -q --detach origin/main || true
  SUMMARY="$SUMMARY"$'\n\n'"Second review (dsh):$GATE"
fi

# Owner decisions collected for the one closing message: "#<pr>|<line>" per entry.
DECISIONS=""
decide() { DECISIONS="$DECISIONS"$'\n'"$1"; }

# Dependabot leaves major upgrades open (the CI auto-merge only takes minor and patch,
# and CI does not run the unit tests). Test each one here, in its own worktree and
# environment, with the full default test suite. In auto-merge mode a green one is
# merged and goes through the same deploy, smoke check and revert as the fixes.
DEP_MERGED=""
test_dependabot() {  # test_dependabot <pr> <branch>: prints one result line
  local pr="$1" branch="$2" dir="$HOME/.cache/yeoman-log-review/dependabot-$1" out summary
  if [[ "$branch" == dependabot/github_actions/* ]]; then
    (cd "$REPO" && timeout 900 gh pr checks "$pr" --watch --interval 20 >/dev/null) \
      && echo "green: workflow-only change, CI passed" || echo "red: CI not green"
    return
  fi
  git -C "$REPO" fetch -q origin "$branch" || { echo "red: branch not fetchable"; return; }
  git -C "$REPO" worktree remove -f "$dir" 2>/dev/null || rm -rf "$dir"
  git -C "$REPO" worktree add -q --detach "$dir" FETCH_HEAD || { echo "red: worktree failed"; return; }
  out="$RUN_DIR/dependabot-$pr.log"
  if ! (cd "$dir" && uv sync -q --frozen --all-packages) > "$out" 2>&1; then
    echo "red: dependencies do not install (see $out)"
  elif (cd "$dir" && ulimit -Sn 1024 && timeout 2400 uv run python -m pytest -q -n 4 \
        --dist worksteal -p no:cacheprovider) >> "$out" 2>&1; then
    echo "green: $(grep -E '[0-9]+ passed' "$out" | tail -1)"
  else
    summary="$(grep -E '[0-9]+ (passed|failed)|^FAILED ' "$out" | tail -4 | tr '\n' ' ')"
    echo "red: tests fail: ${summary:-no test summary, see $out}"
  fi
  git -C "$REPO" worktree remove -f "$dir" 2>/dev/null || rm -rf "$dir"
}
DEPS="$(cd "$REPO" && gh pr list --state open --author app/dependabot --limit 20 \
  --json number,headRefName,title,headRefOid -q '.[] | "\(.number) \(.headRefName) \(.headRefOid) \(.title)"' || true)"
while read -r pr branch sha title; do
  [ -n "${pr:-}" ] || continue
  result="$(test_dependabot "$pr" "$branch" </dev/null 2>&1 | tail -1)"
  if [[ "$result" == green:* ]] && [ "$AUTONOMY" = "auto-merge" ] \
      && (cd "$REPO" && gh pr merge "$pr" --squash --delete-branch --match-head-commit "$sha" </dev/null >/dev/null); then
    DEP_MERGED="$DEP_MERGED $pr"
    SUMMARY="$SUMMARY"$'\n'"Dependency #$pr merged (${result#green: }): $title"
  elif [[ "$result" == green:* ]]; then
    decide "#$pr|$title. Tests pass (${result#green: }). Recommend: merge. Not merged because auto-merge is off ($AUTONOMY)."
  else
    decide "#$pr|$title. ${result#red: }. Recommend: hold until a fix or a newer release; close it if it stays red."
  fi
done <<<"$DEPS"

# Only this run's own squash merges are deployed-and-maybe-reverted; other
# threads' merges that landed meanwhile are never touched.
MERGED="$(cd "$REPO" && gh pr list --state merged --limit 20 \
  --search "head:log-review/ merged:>=$START_ISO" --json mergeCommit,headRefName \
  -q '.[] | select(.headRefName | startswith("log-review/revert-") | not) | .mergeCommit.oid' || true)"
# Dependency merges came after the fixes; deploy-and-check reverts newest first.
for pr in $DEP_MERGED; do
  MERGED="$(cd "$REPO" && gh pr view "$pr" --json mergeCommit -q .mergeCommit.oid </dev/null || true)"$'\n'"$MERGED"
done

if [ "$AUTONOMY" = "auto-merge" ] && [ -n "$MERGED" ]; then
  # shellcheck disable=SC2086
  "$REPO/ops/log-review/deploy-and-check.sh" $MERGED >> "$RUN_DIR/deploy.log" 2>&1
  case $? in
    0) SUMMARY="$SUMMARY"$'\n\n'"Deployed; smoke check passed." ;;
    2) SUMMARY="$SUMMARY"$'\n\n'"⚠️ Not deployed (auto-deploy off, CI red or the main checkout not clean); the merged changes are not live yet. See $RUN_DIR/deploy.log" ;;
    1) SUMMARY="$SUMMARY"$'\n\n'"⚠️ Smoke check failed; the last good version was restored, this run's merges were reverted and the revert deployed. See $RUN_DIR/deploy.log" ;;
    *) SUMMARY="$SUMMARY"$'\n\n'"🔴 Smoke check failed and the revert did not complete. Needs a look: $RUN_DIR/deploy.log" ;;
  esac
fi

# A draft fix gets an advisory review too, so the decision arrives with a recommendation.
section() {  # section <heading> <body>: text after **<heading>:** up to the next heading
  awk -v h="**$1:**" -v t="$1" '
    !p && index($0, h) == 1 { p = 1; $0 = substr($0, length(h) + 1); sub(/^ +/, "")
                              if (NF) { print; n++ }; next }
    !p && /^#+ / { x = $0; sub(/^#+ +/, "", x); sub(/ +$/, "", x)
                   if (tolower(x) == tolower(t)) { p = 1; next } }
    p && (/^\*\*[^*]+:\*\*/ || /^#/) { exit }
    p && !NF && n { exit }
    p && NF { print; n++ }' <<<"$2" | head -c 400 || true
}
advise() {  # advise <pr> <branch suffix>: prints "<RECOMMEND line>|<WHY line>"
  local pr="$1" diff advice
  diff="$(cd "$REPO" && gh pr view "$pr" --json title,body -q '.title + "\n\n" + .body'; \
    cd "$REPO" && gh pr diff "$pr")" || return 0
  advice="$(cd "$WORKTREE" && git checkout -q --detach "origin/log-review/$2" 2>/dev/null; \
    { cat "$REPO/ops/log-review/review-advice.md"; \
      printf '\n--- PULL REQUEST ---\n%s\n' "$diff"; } \
    | timeout 900 dsh headless - 2>> "$RUN_DIR/dsh.err")"
  printf '#%s advisory review:\n%s\n\n' "$pr" "$advice" >> "$RUN_DIR/dsh-reviews.md"
  printf '%s|%s' "$(grep -E '^RECOMMEND: ' <<<"$advice" | tail -1 | sed 's/^RECOMMEND: //')" \
    "$(grep -E '^WHY: ' <<<"$advice" | tail -1 | sed 's/^WHY: //')"
}
git -C "$REPO" fetch -q origin
NEW_DRAFTS="$(cd "$REPO" && gh pr list --state open --limit 20 \
  --search "head:log-review/ created:>=$START_ISO" --json number,headRefName \
  -q '.[] | "\(.number) \(.headRefName)"' || true)"
while read -r pr branch; do
  [ -n "${pr:-}" ] || continue
  json="$(cd "$REPO" && gh pr view "$pr" --json title,body </dev/null)" || continue
  body="$(jq -r .body <<<"$json")"
  reason="$(printf '%s\n' "$GATE" | grep -E "^#$pr: " | tail -1 | sed "s/^#$pr: //" || true)"
  [ -n "$reason" ] || reason="$(section 'Needs you because' "$body")"
  [ "${reason:-merge candidate}" != "merge candidate" ] || reason="auto-merge is off ($AUTONOMY)"
  rec=""; why=""
  if [ "$DRAFT_ADVICE" = "on" ]; then
    advice="$(advise "$pr" "${branch#log-review/}" </dev/null)"
    rec="${advice%%|*}"; why="${advice#*|}"
    rec="Recommend: ${rec:-no recommendation (review failed)}${why:+ ($why)}."
  fi
  decide "#$pr|$(jq -r .title <<<"$json"). $(section Problem "$body") Needs you: ${reason%.}.${rec:+ $rec}"
done <<<"$NEW_DRAFTS"
git -C "$WORKTREE" checkout -q --detach origin/main || true

# Fixes from earlier runs that are still open, so none is forgotten.
OLD_DRAFTS="$(cd "$REPO" && gh pr list --state open --limit 20 \
  --search "head:log-review/ created:<$START_ISO" --json number,title,createdAt \
  -q '.[] | "#\(.number) \(.title) (open since \(.createdAt[:10]))"' || true)"

# One message: the summary, then every decision with its options.
MESSAGE="🔎 Log review $TODAY ($AUTONOMY)"$'\n'"$SUMMARY"
if [ -n "$DECISIONS" ]; then
  MESSAGE="$MESSAGE"$'\n\n'"🟡 Your decision ($(grep -c . <<<"$DECISIONS")). Reply in the project with \"merge #N\", \"hold #N\" or \"close #N\":"
  while IFS='|' read -r pr text; do
    [ -n "$pr" ] || continue
    MESSAGE="$MESSAGE"$'\n'"• $pr $text https://github.com/dimitree2k/yeoman/pull/${pr#\#}"
  done <<<"$DECISIONS"
fi
[ -z "$OLD_DRAFTS" ] || MESSAGE="$MESSAGE"$'\n\n'"Still open from earlier runs:"$'\n'"$OLD_DRAFTS"
# Telegram takes 4096 characters a message; split only when needed.
while [ -n "$MESSAGE" ]; do
  notify "${MESSAGE:0:4000}"
  MESSAGE="${MESSAGE:4000}"
done
exit "$STATUS"
