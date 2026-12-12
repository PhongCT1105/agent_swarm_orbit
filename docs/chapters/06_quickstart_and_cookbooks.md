# 6. Official quickstart and reference implementations

## Set up development access

Install the required CLI tools, join the event Discord and obtain the match URL and authorized team token. If no token is supplied, one teammate registers using the official enrollment process. Never include credentials in Git, screenshots or logs.

The following uses placeholders and performs a read-only identity check after environment variables have been configured securely:

```bash
export SPACERACE_API_URL="https://YOUR_AUTHORIZED_MATCH_SERVER"
read -rs -p 'Team token: ' SPACERACE_API_TOKEN; echo
export SPACERACE_API_TOKEN
curl -fsS -H "Authorization: Bearer $SPACERACE_API_TOKEN" \
  "$SPACERACE_API_URL/v1/company/whoami" | jq .
```

For Claude Code development MCP, the official quickstart documents `claude mcp add --transport http spacerace` with the authorized `/mcp` URL and bearer header. Use `claude mcp list` to inspect the connection. Keep resulting local configuration private. Do not use the hosted MCP as the continuous live operations loop.

The official quickstart provides an SDK shell script at `/sdk/quickstart.sh` on the match server. Download and review the script before executing it according to organizer instructions. It is expected to produce the following official bundle:

```text
spacerace-docs/
  SKILL.md
  PROTOCOL_ICD.md
  ACTIONS_REF.md
  PHYSICS_SPEC.md
  FLIGHT_VM_SPEC.md
  openapi.json
  schema.json
```

These seven original files are not included here. This ZIP contains the independent guide and links, not the organizer's SDK or private documentation bundle.

## Six official cookbooks

| Cookbook | Contents | Organizer's approximate guide time |
|---|---|---:|
| [Stream ingestor](https://mntnview-hack.durableintel.com/cookbooks/stream-ingestor) | WebSocket, SQLite, authentication, recovery | 20 min |
| [Astrodynamics workbench](https://mntnview-hack.durableintel.com/cookbooks/astrodynamics-workbench) | Orbital models and navigation tools | 30 min |
| [Local RK4 testing](https://mntnview-hack.durableintel.com/cookbooks/local-rk4-hitl-pipeline) | Local physics, VM validation, qualification | 35 min |
| [Hybrid swarm architecture](https://mntnview-hack.durableintel.com/cookbooks/hybrid-swarm-architecture) | Durable orchestration and action dispatch | 30 min |
| [Site autonomy & FDIR](https://mntnview-hack.durableintel.com/cookbooks/site-autonomy-fdir) | Fault detection, isolation and recovery | 25 min |
| [Azure deployment](https://mntnview-hack.durableintel.com/cookbooks/azure-deployment-runbook) | Container deployment and persistent services | 20 min |

Reference guide times are not guaranteed implementation times. Read the official current code, adapt it to the live catalog, and test before use. No code from these cookbooks is copied into this guide.

Source: [First Orbit Quickstart](https://mntnview-hack.durableintel.com/quickstart), [Cookbook index](https://mntnview-hack.durableintel.com/cookbooks), [Resources](https://mntnview-hack.durableintel.com/resources).
