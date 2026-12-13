#!/usr/bin/env bash
# Runs ON the VM (as root, via push.sh). Installs Python deps and the systemd units.
set -euo pipefail
APP=/opt/nemo
RUN_USER=${SUDO_USER:-nemo}
apt-get update -qq && apt-get install -y -qq python3-venv sqlite3 rsync >/dev/null
[[ -d $APP/.venv ]] || python3 -m venv $APP/.venv
$APP/.venv/bin/pip install -q -r $APP/agent_swarm_orbit/requirements.txt
mkdir -p $APP/agent_swarm_orbit/data $APP/backups /etc/nemo
chown -R "$RUN_USER" $APP
if [[ ! -f /etc/nemo/nemo.env ]]; then
  install -m 600 -o "$RUN_USER" /dev/null /etc/nemo/nemo.env
  cat > /etc/nemo/nemo.env <<ENV
# Fill in, then: sudo systemctl restart nemo-ingest
SPACERACE_API_TOKEN=
ANTHROPIC_API_KEY=
SWARM_MODEL=claude-opus-5-5
SWARM_MODEL_OVERRIDES=ceo=claude-fable-5-2
NEMO_LLM_ROUTE=direct
NEMO_ROOT=$APP
GROUNDSEG_DB=$APP/agent_swarm_orbit/data/groundseg.sqlite3
ENV
fi
for u in $APP/agent_swarm_orbit/deploy/azure/systemd/*; do
  sed "s/@USER@/$RUN_USER/" "$u" > /etc/systemd/system/$(basename "$u")
done
systemctl daemon-reload
systemctl enable --now nemo-backup.timer
# Import Nemo's saved history once (idempotent), if it was pushed.
if [[ -f $APP/var/ground.db ]]; then
  sudo -u "$RUN_USER" env NEMO_ROOT=$APP GROUNDSEG_DB=$APP/agent_swarm_orbit/data/groundseg.sqlite3 \
    bash -c "cd $APP/agent_swarm_orbit && $APP/.venv/bin/python -m groundseg.agent.nemo_bridge import-history"
fi
if grep -q '^SPACERACE_API_TOKEN=sr-' /etc/nemo/nemo.env; then
  systemctl enable --now nemo-ingest.service
  systemctl restart nemo-ingest.service
  echo "nemo-ingest running. The swarm stays off until: sudo systemctl enable --now nemo-swarm"
else
  echo "Edit /etc/nemo/nemo.env (token, key), then: sudo systemctl enable --now nemo-ingest"
fi
