#!/usr/bin/env bash
# Copy the Nemo stack to the VM and (re)install the services. Safe to re-run.
#   HOST=nemo@1.2.3.4 ./push.sh            # code only
#   HOST=nemo@1.2.3.4 WITH_DATA=1 ./push.sh  # also copy Nemo's saved stream (var/ground.db)
set -euo pipefail
: "${HOST:?set HOST=user@ip}"
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)          # agent_swarm_orbit
NEMO=$(cd "$REPO/.." && pwd)             # Nemo (ground/, flight/, var/)

ssh "$HOST" 'sudo mkdir -p /opt/nemo && sudo chown "$USER" /opt/nemo'
rsync -az --delete --exclude .git --exclude data/ --exclude .env --exclude __pycache__ --exclude .venv \
  "$REPO/" "$HOST:/opt/nemo/agent_swarm_orbit/"
rsync -az --delete --exclude __pycache__ "$NEMO/ground" "$NEMO/flight" "$HOST:/opt/nemo/"
if [[ "${WITH_DATA:-}" == 1 ]]; then
  ssh "$HOST" 'mkdir -p /opt/nemo/var'
  sqlite3 "$NEMO/var/ground.db" ".backup '/tmp/nemo-ground.db'"
  rsync -az /tmp/nemo-ground.db "$HOST:/opt/nemo/var/ground.db" && rm -f /tmp/nemo-ground.db
fi
ssh "$HOST" 'sudo bash /opt/nemo/agent_swarm_orbit/deploy/azure/install.sh'
