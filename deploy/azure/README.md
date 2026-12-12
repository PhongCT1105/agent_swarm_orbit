# Run Nemo on Azure

One small Ubuntu VM keeps the stream ingestor (and, when you switch it on, the agent swarm) running after
laptops close.

| Piece | What it does | Cost |
|---|---|---|
| `nemo-ingest` | Saves every stream packet before the server's 32-tick window drops it | $0 game spend |
| `nemo-swarm` | 8 departments + CEO on Claude (`SWARM_MODEL`, default here `claude-fable-5-2`), **dry-run**: proposals go to the outbox, nothing is sent | Claude API tokens, capped by `TOTAL_LLM_CAP_USD` in `org.py` |
| `nemo-backup.timer` | Hourly SQLite snapshot, keeps 48 | $0 |
| VM `Standard_B2als_v2` (Sweden Central) | 2 vCPU, 4 GB, 64 GB disk, SSH open only to your IP | about $35-40/month of Azure credit |

## Steps

```bash
brew install azure-cli && az login          # once, on your laptop
./provision.sh                               # creates resource group nemo-rg + VM nemo-ground
HOST=nemo@<ip> WITH_DATA=1 ./push.sh         # copies code + saved stream, installs services
ssh nemo@<ip> sudo nano /etc/nemo/nemo.env   # paste SPACERACE_API_TOKEN and ANTHROPIC_API_KEY
ssh nemo@<ip> sudo systemctl enable --now nemo-ingest
```

Switch on the swarm (dry-run) only when you are ready to spend Claude credit:

```bash
ssh nemo@<ip> sudo systemctl enable --now nemo-swarm
ssh nemo@<ip> 'cd /opt/nemo/agent_swarm_orbit && set -a && . /etc/nemo/nemo.env && /opt/nemo/.venv/bin/python -m groundseg agent status'
```

Stop everything: `ssh nemo@<ip> touch /opt/nemo/agent_swarm_orbit/data/STOP` (swarm kill switch) or
`az vm deallocate -g nemo-rg -n nemo-ground` (stops Azure billing for compute).

Going `--live` is a separate, deliberate change to `nemo-swarm.service`; do it only once you know no other
controller is acting on the company token.
