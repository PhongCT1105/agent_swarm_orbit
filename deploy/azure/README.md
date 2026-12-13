# Run Nemo on Azure

One small Ubuntu VM keeps the stream ingestor, the agent swarm, a read-only status page and the landing page
running after laptops close. Nemo's VM: `nemo-ground` in `nemo-rg`, public IP `20.240.252.148`.

| Piece | What it does | Cost |
|---|---|---|
| `nemo-ingest` | Saves every stream packet before the server's 32-tick window drops it | $0 game spend |
| `nemo-swarm` | 8 departments + CEO on Claude. Dry-run by the unit file; `--live` through a drop-in (below) | Claude API tokens, capped by `TOTAL_LLM_CAP_USD` in `org.py` |
| `nemo-status` | Read-only page on port 8080: `/` dashboard, `/status` JSON, `/logs`. Opens the store read-only, never calls the game or reads secrets | $0 |
| nginx | The landing page (`Nemo/landing`, published with its `deploy.sh`) on port 80 | $0 |
| `nemo-backup.timer` | Hourly SQLite snapshot, keeps 48 | $0 |
| VM `Standard_B2als_v2` (Sweden Central) | 2 vCPU, 4 GB, 64 GB disk. SSH open only to your IP; 80 and 8080 open to the internet | about $35-40/month of Azure credit |

## Steps

```bash
brew install azure-cli && az login          # once, on your laptop
./provision.sh                               # creates resource group nemo-rg + VM nemo-ground
HOST=nemo@<ip> WITH_DATA=1 ./push.sh         # copies code + saved stream, installs services
ssh nemo@<ip> sudo nano /etc/nemo/nemo.env   # paste your keys; every line is in nemo.env.example
ssh nemo@<ip> sudo systemctl enable --now nemo-ingest
```

Switch on the swarm (dry-run) only when you are ready to spend Claude credit:

```bash
ssh nemo@<ip> sudo systemctl enable --now nemo-swarm
ssh nemo@<ip> 'cd /opt/nemo/agent_swarm_orbit && set -a && . /etc/nemo/nemo.env && /opt/nemo/.venv/bin/python -m groundseg agent status'
```

Stop everything: `ssh nemo@<ip> touch /opt/nemo/agent_swarm_orbit/data/STOP` (swarm kill switch) or
`az vm deallocate -g nemo-rg -n nemo-ground` (stops Azure billing for compute).

## Settings in `/etc/nemo/nemo.env`

| Variable | Nemo's value | Effect |
|---|---|---|
| `SWARM_MODEL` | `claude-opus-5-5` | Model for every agent without an override |
| `SWARM_MODEL_OVERRIDES` | `ceo=claude-fable-5-2` | Per-agent models (`sup:*` covers all site supervisors). Each call is priced at the model that answered |
| `SWARM_CADENCE_MULT` | `1` | Stretches every department's meeting interval (`3` cut spend about 5x in dry-run). Alerts still wake Ops |
| `NEMO_LLM_ROUTE` | `direct` | `durable` sends Claude calls through the Durable Intelligence proxy (code not merged yet) |

Restart after a change: `sudo systemctl restart nemo-swarm`.

## Going live

Live means approved, gate-passed actions are sent to the game with the company token. Do it only once you know
no other controller is acting on that token. It is a drop-in, so redeploys keep it:

```bash
sudo mkdir -p /etc/systemd/system/nemo-swarm.service.d
printf '[Service]\nExecStart=\nExecStart=/opt/nemo/.venv/bin/python -m groundseg agent run --live\n' \
  | sudo tee /etc/systemd/system/nemo-swarm.service.d/live.conf
sudo systemctl daemon-reload && sudo systemctl restart nemo-swarm
```

Back to dry-run: delete `live.conf`, `daemon-reload`, restart. The status page shows LIVE or DRY-RUN from the
unit's real command line. After switching, check the agents' lessons (`agent_lessons`): lessons learned in
dry-run ("nothing we approve is sent") make them hold back.

Nemo went live at tick 5623 on 12 December 2026. Within minutes it uploaded and bound the team's flight code,
reached orbit at t5792 with the booster recovered, and flew again at t6161 on the same booster.
