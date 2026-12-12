# Space Race v18.4 ground segment

Run the [read-only capital desk](intelligence/README.md) with `python3 -m intelligence --live` and open http://127.0.0.1:8787.

See the [investment strategy and offline scenario evaluator](strategy/README.md) before committing capital.

From the repository root with Python 3.10+ and Bash, run

```bash
bash start-ground.sh watch
```

Paste the team token at the hidden prompt. Leave this terminal open. Use one recorder per company database. Ctrl+C stops recording. The helper creates a virtual environment, installs websockets and uses the token only for this process and its children. A pre-exported SPACERACE_API_TOKEN also works. Never commit the token or paste it into a URL.

- `bash start-ground.sh check` verifies team identity and downloads the catalog.
- `bash start-ground.sh claude` starts an installed Claude Code with the project MCP config. Approve the project server if prompted and check /mcp. Use it for development only. Avoid duplicate local registrations.
- `.venv/bin/python -m unittest -v test_ground` runs offline checks.
- `.venv/bin/python -m ground.orbits` ranks sample low Earth to geostationary transfer windows using the cached catalog. Results are estimates, never sent.

## Recorder and control

The watch process mints a temporary ticket, replays recent frames and runs on the simulator's tick cadence. Inspect .spacerace/<company_id>.sqlite with SQLite. All packet types are retained as JSON. For example

```sql
SELECT tick, json_extract(packet,'$.data.summary') FROM packets
WHERE kind='action_receipt' ORDER BY rowid DESC LIMIT 20;
SELECT * FROM gaps;
```

Reconnects use the last committed sequence. A new epoch starts a fresh cursor. A same-epoch rewind stops the recorder to prevent collisions. Archive the old database before restarting in that case. Evicted history cannot be recovered. No metered snapshots or qualification calls are made. Reconcile missing state externally before trading. Keep storage local and private.

Watch only observes. For deliberate execution with the environment variable already set, use
`.venv/bin/python -m ground submit --plan .spacerace/plan.json`.
This sends live actions. Supply a JSON object with company_id, a unique intent string and an actions array matching the official action reference. Reusing identical content reproduces the same idempotency key. Changing the intent creates a new order. Queue acceptance is not execution. Reconcile receipts in the recording process. There is no automatic spending policy.

## Scope and validation

- ground/orbits.py handles shared-parent Kepler states, launch bearings, zero-revolution Lambert candidates and optional parking orbit corrections. Cross-parent frame composition and selection of the server's transfer branch remain unverified.
- ground/twin.py models Earth ascent in half-second RK4 steps using a fixed 4 m fairing, simplified staging and optional weather inputs. The site helpers estimate thermal balance and cooling demand. They omit full failure checks, battery and inventory evolution.
- ground/flight.py and ground/site.py are experimental onboard sources. The ascent cutoff targets Earth. Other phases are preliminary. Offline checks cover selected syntax restrictions and synthetic vehicles only. Validate against actual hardware parameters and the official qualification stands before binding. No server qualification or upload is performed by startup.
- Run the recorder on a persistent machine. The shared server retains just 16 ticks.

Official specifications [protocol](https://space-race.durableintel.com/docs/protocol), [physics](https://space-race.durableintel.com/docs/physics), [VM](https://space-race.durableintel.com/docs/flight-vm), [actions](https://space-race.durableintel.com/docs/actions).
