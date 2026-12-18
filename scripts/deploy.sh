#!/usr/bin/env bash
# Deploy origin/main to the LeadGen VM in one command, or roll back.
#
#   bash scripts/deploy.sh             deploy HEAD (must be main = origin/main)
#   bash scripts/deploy.sh --yes       also apply new database migrations
#   bash scripts/deploy.sh --rollback  return to the previous version
#
# Settings, from the environment (never LEADGEN_*: the app refuses unknown
# LEADGEN_ variables): DEPLOY_VM (default leadgen-vm), DEPLOY_ZONE (default
# asia-south1-a), DEPLOY_USER (default: the part before "@" of the account
# in `gcloud config get-value account`).
#
# Only `git archive HEAD` is uploaded: never the working tree and never an env
# file. The server's .env, compose.env and ui.env are copied between versions
# on the server and are never overwritten, downloaded or printed.
# See docs/runbooks/gcp_vm.md.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REMOTE_SCRIPT="$SCRIPT_DIR/deploy_remote.sh"

log() { printf '[deploy %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() {
  log "ERROR: $*" >&2
  exit 1
}

usage() { sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

MODE=deploy
YES=no
for arg in "$@"; do
  case "$arg" in
    --yes) YES=yes ;;
    --rollback) MODE=rollback ;;
    -h | --help)
      usage
      exit 0
      ;;
    *) die "unknown argument: $arg (see --help)" ;;
  esac
done

VM="${DEPLOY_VM:-leadgen-vm}"
ZONE="${DEPLOY_ZONE:-asia-south1-a}"
USER_NAME="${DEPLOY_USER:-}"
if [[ -z "$USER_NAME" ]]; then
  account="$(gcloud config get-value account 2>/dev/null || true)"
  USER_NAME="${account%%@*}"
fi
[[ -n "$USER_NAME" ]] || die "set DEPLOY_USER, or log in with: gcloud auth login"
[[ "$USER_NAME" =~ ^[a-z_][a-z0-9._-]{0,31}$ ]] || die "DEPLOY_USER is not a valid user name"
[[ "$VM" =~ ^[a-z]([-a-z0-9]{0,61}[a-z0-9])?$ ]] || die "DEPLOY_VM is not a valid instance name"
[[ "$ZONE" =~ ^[a-z]+-[a-z]+[0-9]+-[a-z]$ ]] || die "DEPLOY_ZONE is not a valid zone"
[[ -f "$REMOTE_SCRIPT" ]] || die "missing $REMOTE_SCRIPT"

# Runs deploy_remote.sh on the VM. Arguments are fixed words, a commit id and
# a file name, all checked above or below, so they need no quoting.
remote() {
  gcloud compute ssh "$USER_NAME@$VM" --zone "$ZONE" --tunnel-through-iap \
    --command "bash -s -- $*" <"$REMOTE_SCRIPT"
}

if [[ "$MODE" == rollback ]]; then
  log "rolling back $VM ($ZONE) as $USER_NAME"
  remote rollback || die "rollback failed; see the server output above"
  log "rollback done"
  exit 0
fi

cd "$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel)"
# Untracked files are ignored: they are never part of `git archive`.
[[ -z "$(git status --porcelain --untracked-files=no)" ]] ||
  die "the working tree has uncommitted changes to tracked files"
branch="$(git symbolic-ref --quiet --short HEAD || true)"
[[ "$branch" == main ]] || die "on branch '${branch:-detached HEAD}', not main"
git fetch --quiet origin main || die "git fetch origin main failed"
head="$(git rev-parse HEAD)"
upstream="$(git rev-parse origin/main)"
[[ "$head" == "$upstream" ]] ||
  die "HEAD ${head:0:12} is not origin/main ${upstream:0:12}; push or pull first"

log "deploying $(git log -1 --format='%H %s' HEAD)"
log "target: $VM ($ZONE) as $USER_NAME"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT
archive="$workdir/lead_gen-$head.tar.gz"
git archive --format=tar.gz -o "$archive" HEAD
if grep -qE '(^|/)(\.env|\.env\.local|compose\.env|ui\.env)$' < <(tar -tzf "$archive"); then
  die "the archive holds an env file; refusing to upload it"
fi
gcloud compute scp --zone "$ZONE" --tunnel-through-iap \
  "$archive" "$USER_NAME@$VM:lead_gen-$head.tar.gz" || die "upload failed"

status=0
remote deploy "$head" "$YES" "lead_gen-$head.tar.gz" || status=$?
case "$status" in
  0) log "done: $VM runs $head" ;;
  3) die "new migrations need confirmation: bash scripts/deploy.sh --yes" ;;
  *) die "deploy failed (exit $status); see the server output above" ;;
esac
