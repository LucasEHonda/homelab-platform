#!/bin/sh
# Upgrades OpenObserve on the NAS and touches no other container. Run as root, through
# `make observe-upgrade`.
#   nas-observe-upgrade.sh <platform dir> <version, e.g. v1.2.0>
#
# A newer version migrates the database and an older one then refuses to start, so the data is
# copied first. If the new version does not answer, the copy and the old version come back.
# Nothing is ever deleted: the copy and any failed data stay on disk.
set -eu

P=$1
new=$2
env_file=$P/deploy/.env
data=$P/data/openobserve
wait_seconds=${WAIT_SECONDS:-600}

log() { echo "==> $*"; }
die() { echo "!!! $*" >&2; exit 1; }
compose() { docker compose -p platform -f "$P/deploy/compose.yml" --env-file "$env_file" --project-directory "$P/deploy" "$@"; }
container() { compose ps -aq openobserve; }
running_version() { docker inspect -f '{{.Config.Image}}' "$(container)" | sed 's/.*://'; }

set_version() {
  if grep -q '^OPENOBSERVE_VERSION=' "$env_file"; then
    sed -i "s/^OPENOBSERVE_VERSION=.*/OPENOBSERVE_VERSION=$1/" "$env_file"
  else
    echo "OPENOBSERVE_VERSION=$1" >> "$env_file"
  fi
}

# --no-deps: no other service is created or restarted.
start() { compose up -d --no-deps openobserve; }

# The image has no shell, so a throwaway container asks from inside its network. A container that
# keeps restarting fails the question, which counts as not ready.
ready() {
  deadline=$(($(date +%s) + wait_seconds))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if docker run --rm --network "container:$(container)" busybox:1.37.0 \
      wget -q -T 3 -O /dev/null http://127.0.0.1:5080/healthz 2>/dev/null; then
      return 0
    fi
    sleep 5
  done
  return 1
}

[ ! -e "$P/LOCKDOWN" ] || die "the platform is in lockdown; run make unlock first"
[ -d "$data" ] || die "$data does not exist"
[ -n "$(container)" ] || die "OpenObserve is not installed"
case $new in v[0-9]*.[0-9]*.[0-9]*) ;; *) die "bad version: $new" ;; esac

old=$(running_version)
[ "$old" != "$new" ] || { log "OpenObserve is already on $new"; exit 0; }

needed=$(du -sk "$data" | cut -f1)
free=$(df -Pk "$P/data" | awk 'NR==2 {print $4}')
# Twice: one copy for the backup, one more if the data has to come back.
[ "$free" -gt $((needed * 2)) ] || die "not enough disk: the data takes ${needed}K and only ${free}K is free"

log "OpenObserve $old to $new; the data takes $((needed / 1024)) MB"
# Pulled while the old version still runs, so a failed download stops nothing.
docker pull -q "public.ecr.aws/zinclabs/openobserve:$new"
docker pull -q busybox:1.37.0

backup=$P/data/openobserve-backup-$old-$(date +%Y%m%d-%H%M%S)
log "stopping OpenObserve (a clean stop writes the newest records to disk)"
compose stop -t 120 openobserve
log "copying the data to $backup"
if ! cp -a "$data" "$backup"; then
  start
  die "the copy failed; OpenObserve $old is running again and nothing changed"
fi

log "starting $new"
set_version "$new"
if start && ready; then
  log "OpenObserve $new is running"
  log "backup kept in $backup; delete it once everything looks right"
  exit 0
fi

log "$new did not answer; going back to $old"
compose logs --tail 20 openobserve || true
compose stop -t 120 openobserve || true
mv "$data" "$data-failed-$new-$(date +%Y%m%d-%H%M%S)"
cp -a "$backup" "$data"
set_version "$old"
start
ready || die "$old does not answer either; the data is safe in $backup"
die "the upgrade failed; $old is running again with its data"
