#!/usr/bin/env bash
# CI-only: destroys the data volume of the isolated Compose stack.
set -Eeuo pipefail
[[ "${M1_COMPOSE_TEST:-}" == "1" ]] || { echo "isolated CI stack only" >&2; exit 1; }
dc() { docker compose -f compose.yaml -f compose.backup.yaml "$@"; }
py() { dc exec -T backend python -c "$1"; }

py "from app.testnet_settings import save_credentials; save_credentials(api_key='ci-fake-key', api_secret='ci-fake-secret', actor='ci')"
py "from app.operations import set_kill_switch; set_kill_switch(False,'ci')"
dc up -d --wait backup
dc exec -T backup python -m app.backup create
latest="$(dc exec -T backup python -m app.backup list | tail -n 1 | tr -d '\r')"

# Simulate losing the server's data while the off-volume backup survives.
dc rm -sf backend web backup
volume="$(docker volume ls -q --filter label=com.docker.compose.volume=m1-data)"
docker volume rm "$volume"

dc run --rm --no-deps backup python -m app.backup restore "$latest"
dc up -d --wait
py "
from app.testnet_settings import load_credentials_for_testnet
from app.operations import kill_switch_active, get_user
assert load_credentials_for_testnet() == ('ci-fake-key','ci-fake-secret')
assert kill_switch_active() and get_user('ci-admin')
print('restore verified: users, encrypted credentials, kill switch on')
"
dc rm -sf backup
