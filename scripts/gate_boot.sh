#!/usr/bin/env bash
# G9 live boot gate (LG-013, R15).
#
# Brings the whole stack up with local infrastructure and fake provider keys,
# waits for every service, checks that nothing restarted, then proves the worker
# turns unhealthy while Redis is down and recovers when Redis returns.
# Run from anywhere: bash scripts/gate_boot.sh
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

P=leadgen-gate
DC="docker compose -p $P --env-file tests/gate/compose.vars --profile local-infra"

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }

fail() {
  log "G9 FAIL: $*"
  $DC ps -a || true
  $DC logs --no-color --timestamps --tail=400 || true
  exit 1
}

trap '$DC down -v --remove-orphans >/dev/null 2>&1 || true' EXIT

cid() { $DC ps -a -q "$1" | head -n 1; }
health() {
  docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$(cid "$1")"
}
is_healthy() { [[ "$(health "$1" 2>/dev/null)" == healthy ]]; }
is_running() { [[ "$(docker inspect -f '{{.State.Running}}' "$(cid "$1")" 2>/dev/null)" == true ]]; }
restart_count() { docker inspect -f '{{.RestartCount}}' "$(cid "$1")"; }
migrate_done() {
  [[ "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$(cid migrate)" 2>/dev/null)" == "exited 0" ]]
}
port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
readyz_ok() {
  [[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/readyz || true)" == 200 ]]
}

# wait_for TIMEOUT_S LABEL COMMAND...  (polls every 3 s)
wait_for() {
  local timeout=$1 label=$2
  shift 2
  local deadline=$((SECONDS + timeout))
  until "$@"; do
    ((SECONDS < deadline)) || fail "timed out after ${timeout}s waiting for: $label"
    sleep 3
  done
  log "ok: $label"
}

all_up() {
  local svc
  for svc in postgres redis qdrant api worker ui; do
    is_healthy "$svc" || return 1
  done
  is_running scheduler && migrate_done
}

for port in 8000 3000; do
  port_free "$port" || { log "G9 FAIL: 127.0.0.1:$port is already in use; stop what is using it first"; exit 1; }
done

log "step 1: docker compose up -d --build"
$DC up -d --build

log "step 2: every service healthy (240 s)"
wait_for 240 "postgres, redis, qdrant, api, worker, ui healthy; scheduler running; migrate exited 0" all_up

log "step 3: /readyz returns 200"
wait_for 60 "GET /readyz == 200" readyz_ok

log "step 4: stays up for 60 s with no restarts"
sleep 60
for svc in api worker scheduler; do
  [[ "$(restart_count "$svc")" == 0 ]] || fail "$svc restarted (RestartCount=$(restart_count "$svc"))"
done
reloads=$($DC logs worker 2>&1 | grep -c "is dead. Scheduling reload" || true)
[[ "$reloads" == 0 ]] || fail "worker child reloaded $reloads times with redis up"
is_healthy api && is_healthy worker && is_running scheduler || fail "a service is not healthy after 60 s"
log "ok: api, worker, scheduler healthy, RestartCount == 0, reloads == 0"

log "step 5: stop redis; the worker must turn unhealthy (180 s)"
$DC stop redis
worker_unhealthy() { [[ "$(health worker 2>/dev/null)" == unhealthy ]]; }
wait_for 180 "worker health == unhealthy while redis is down" worker_unhealthy
log "worker RestartCount=$(restart_count worker)"
log "worker health log: $(docker inspect -f '{{json .State.Health.Log}}' "$(cid worker)")"
hb_fails=$($DC logs worker 2>&1 | grep -c "worker heartbeat failed" || true)
log "worker heartbeat failed count=$hb_fails"
reloads=$($DC logs worker 2>&1 | grep -c "is dead. Scheduling reload" || true)
log "worker child reloads=$reloads"
(( reloads <= 8 )) || fail "worker child reloaded $reloads times with redis down (reload storm)"

log "step 6: start redis; the worker must recover (240 s)"
$DC start redis
wait_for 240 "worker health == healthy after redis returns" is_healthy worker

log "G9 PASS"
