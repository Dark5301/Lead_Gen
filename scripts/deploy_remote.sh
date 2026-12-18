#!/usr/bin/env bash
# Server half of scripts/deploy.sh. Not run by hand: deploy.sh sends this file
# over `gcloud compute ssh ... bash -s` and passes:
#
#   deploy <commit sha> <yes|no> <uploaded archive name>
#   rollback
#
# Everything is inside main(), so bash has read the whole script before any
# command runs, and stdin is closed so no command can read the script itself.
set -euo pipefail

main() {
  exec </dev/null

  local mode="${1:-}"
  SHA="${2:-}"
  YES="${3:-no}"
  TARBALL="${4:-}"

  APP="$HOME/Lead_Gen"
  NEXT="$HOME/Lead_Gen.next"
  PREV="$HOME/Lead_Gen.prev"
  SWAP="$HOME/Lead_Gen.swap"
  # Always this project name: Redis keeps its data in lead_gen_redis_data.
  PROJECT=lead_gen
  ENV_FILES=(.env compose.env ui.env)
  IMAGES=(leadgen-app leadgen-ui)
  SERVICES=(api worker scheduler ui)
  HEALTH_TIMEOUT_S=300

  exec 9>"$HOME/.lead_gen_deploy.lock"
  flock -n 9 || die "another deploy or rollback is running"

  case "$mode" in
    deploy) deploy ;;
    rollback) rollback ;;
    *) die "unknown mode '$mode'" ;;
  esac
}

log() { printf '[server %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() {
  log "ERROR: $*" >&2
  exit 1
}

# Never `down -v` and never `--profile local-infra`: Redis is started by name.
dc() { docker compose -p "$PROJECT" "$@"; }

migration_files() {
  if [[ -d "$1/migrations/versions" ]]; then
    find "$1/migrations/versions" -maxdepth 1 -name '*.py' -printf '%f\n' | sort
  fi
}

retag() {
  local from="$1" to="$2" image
  for image in "${IMAGES[@]}"; do
    if docker image inspect "$image:$from" >/dev/null 2>&1; then
      docker tag "$image:$from" "$image:$to"
    fi
  done
}

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT_S)) cid state service
  local -a pending
  while :; do
    pending=()
    cid="$(dc ps -a -q migrate | head -n 1)"
    if [[ -z "$cid" ]]; then
      pending+=(migrate)
    else
      state="$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$cid")"
      case "$state" in
        "exited 0") ;;
        exited*) die "migrate failed ($state); see: docker compose -p $PROJECT logs migrate" ;;
        *) pending+=(migrate) ;;
      esac
    fi
    for service in "${SERVICES[@]}"; do
      cid="$(dc ps -q "$service" | head -n 1)"
      if [[ -z "$cid" ]]; then
        pending+=("$service:missing")
        continue
      fi
      state="$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid")"
      case "$state" in
        "running healthy" | "running none") ;;
        *) pending+=("$service:${state// /,}") ;;
      esac
    done
    if ((${#pending[@]} == 0)); then
      return 0
    fi
    ((SECONDS < deadline)) || die "not healthy after ${HEALTH_TIMEOUT_S}s: ${pending[*]}"
    sleep 5
  done
}

start_and_check() {
  cd "$APP"
  log "starting redis, then everything (migrate runs first)"
  dc up -d redis || die "redis did not start"
  dc up -d || die "the stack did not start; see: docker compose -p $PROJECT ps -a"
  wait_healthy
  log "running preflight"
  dc run --rm --no-deps -T api leadgen preflight ||
    die "preflight failed; to go back: bash scripts/deploy.sh --rollback"
  dc ps
}

deploy() {
  local file new_migrations missing_migrations
  [[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || die "bad commit id"
  [[ "$YES" == yes || "$YES" == no ]] || die "bad confirmation flag"
  [[ "$TARBALL" =~ ^lead_gen-[0-9a-f]{40}\.tar\.gz$ ]] || die "bad archive name"
  trap 'rm -f "$HOME/$TARBALL"' EXIT
  [[ -f "$HOME/$TARBALL" ]] || die "uploaded archive not found"
  [[ -d "$APP" ]] || die "$APP does not exist; see docs/runbooks/gcp_vm.md (first deploy)"
  for file in "${ENV_FILES[@]}"; do
    [[ -f "$APP/$file" ]] || die "$APP/$file is missing"
  done

  log "unpacking ${SHA:0:12} into $NEXT"
  rm -rf "$NEXT"
  mkdir -p "$NEXT"
  tar -xzf "$HOME/$TARBALL" -C "$NEXT"
  # Copied on the server only; cp -p keeps their mode 600. Never printed.
  for file in "${ENV_FILES[@]}"; do
    cp -p "$APP/$file" "$NEXT/$file"
  done

  missing_migrations="$(comm -23 <(migration_files "$APP") <(migration_files "$NEXT"))"
  if [[ -n "$missing_migrations" ]]; then
    rm -rf "$NEXT"
    die "this commit lacks migrations the server has: ${missing_migrations//$'\n'/ }"
  fi
  new_migrations="$(comm -13 <(migration_files "$APP") <(migration_files "$NEXT"))"
  if [[ -n "$new_migrations" ]]; then
    log "this commit adds database migrations:"
    while IFS= read -r file; do
      log "  $file"
    done <<<"$new_migrations"
    if [[ "$YES" != yes ]]; then
      rm -rf "$NEXT"
      log "nothing was changed; re-run with --yes to apply them"
      exit 3
    fi
  fi

  log "building images while the current version keeps running"
  retag local prev
  if ! (cd "$NEXT" && dc build); then
    retag prev local
    rm -rf "$NEXT"
    die "build failed; the running version is untouched"
  fi

  log "switching directories ($APP -> $PREV)"
  rm -rf "$PREV"
  mv "$APP" "$PREV"
  mv "$NEXT" "$APP"

  start_and_check
  printf '%s\n' "$SHA" >"$APP/DEPLOYED_COMMIT"
  log "deployed $SHA"

  # Dangling images only: never -a and never volumes. The :prev tags keep the
  # previous version's images for a rollback.
  log "removing dangling images"
  docker image prune -f
  df -h /
}

rollback() {
  local revision file image
  [[ -d "$PREV" && -f "$PREV/docker-compose.yml" ]] || die "no previous version at $PREV"
  for file in "${ENV_FILES[@]}"; do
    [[ -f "$PREV/$file" ]] || die "$PREV/$file is missing"
  done

  cd "$APP"
  revision="$(dc run --rm --no-deps -T migrate alembic current 2>/dev/null |
    awk 'NF {print $1}' | tail -n 1 || true)"
  [[ "$revision" =~ ^[A-Za-z0-9_]+$ ]] ||
    die "could not read the database migration; not rolling back"
  if ! grep -lqE "^revision(: str)? = [\"']${revision}[\"']\$" \
    "$PREV"/migrations/versions/*.py 2>/dev/null; then
    die "the database is at migration $revision, which the previous version does not know; not rolling back"
  fi

  log "switching back to $PREV (database at $revision)"
  rm -rf "$SWAP"
  mv "$APP" "$SWAP"
  mv "$PREV" "$APP"
  mv "$SWAP" "$PREV"

  retag local swap
  retag prev local
  retag swap prev
  for image in "${IMAGES[@]}"; do
    docker image rm "$image:swap" >/dev/null 2>&1 || true
  done
  if ! docker image inspect leadgen-app:local >/dev/null 2>&1 ||
    ! docker image inspect leadgen-ui:local >/dev/null 2>&1; then
    log "previous images are gone; building them"
    (cd "$APP" && dc build) || die "build of the previous version failed"
  fi

  start_and_check
  log "rolled back to $(cat "$APP/DEPLOYED_COMMIT" 2>/dev/null || echo 'an unrecorded commit')"
}

main "$@"
