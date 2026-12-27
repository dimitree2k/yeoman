---
name: ops-auto-deploy
domain: ops
enabled: true
version: 1
auto_install: true
trigger:
  kind: cron
  expr: "*/10 * * * *"
escalate_to_llm: false
safety:
  max_actions_per_hour: 6
  rollback: false
  cooldown_s: 300
---
# Auto-Deploy

## Context
Every 10 minutes, start `ops/deploy/deploy.sh auto` as a transient systemd unit. It
deploys origin/main when it is ahead of the live version and its CI checks passed,
smoke-checks the Gateway and the WhatsApp connection, and rolls back to the last good
version on failure (the failed commit is then held until a newer merge or `/deploy`).
It is quiet when there is nothing to deploy and sends its own Telegram message
otherwise. `~/.yeoman/data/ops/deploy/auto` containing `off` switches it off; the
owner's `/deploy` and `/restore` on Telegram still work.

## Actions
- action: auto_deploy
  target: ~/Documents/yeoman/ops/deploy/deploy.sh
