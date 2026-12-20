# 🎲 Tài Xỉu Mini — AI Brain + Dashboard

A Mini-only prediction stack with its own brain module, long-term SQLite
memory, live data loop, and web dashboard.

## Architecture

```
wmapi.py          protocol client (WebSocket + msgpack + XOR)
mbs_brain.py      standalone Tài Xỉu Mini brain (prediction, evolution)
boards.py         writes the Mini history database
mbs_bridge.py     Mini pattern table, learned from the separate history file
run_brains.py     Mini live/offline brain runner
webapp.py         aiohttp JSON API + optional Mini live loop
static/           unused frontend assets (not served by the API)
```

The Mini brain is kept separate from the runner and web layer, so
`mbs_brain.py` can be imported and used on its own. Round history is stored
separately in `mbs_history.db`; the brain reads that file while strategies and
predictions are stored in `mbs_brain.db`.

## Quick start (local)

```bash
pip install -r requirements.txt

# API + dashboard only (without WM_USER / WM_PASS)
python webapp.py --db mbs_brain.db --history-db mbs_history.db --port 8080

# with the live loop running in the background
python webapp.py --db mbs_brain.db --history-db mbs_history.db --port 8080 --live
```

Open http://localhost:8080 — the dashboard shows rounds, predictions, the
strategy leaderboard and the evolution log.

Credentials for the automatic live loop come from env (never committed):

```bash
export WM_USER=your_username
export WM_PASS=your_password
```

When either live credential is configured, the live loop starts automatically;
`--live` remains available to explicitly require live mode and fail startup if
credentials are missing.

## Docker / VPS

```bash
docker compose up -d --build
# http://<server-ip>:8080
```

The Mini brain and history databases are persisted separately on the `brain_data`
volume. Set `WM_USER` / `WM_PASS` as environment variables to let it log in; do
not put real credentials in a committed compose file.

## Render deployment

The repository includes a Render Blueprint in `render.yaml` at the repository
root. In Render, create a new Blueprint and select this repository. The
Blueprint uses `api-main/tai-xiu-ai-monitor` as the service root and starts the
JSON API without requiring credentials. After deployment, check
`https://<service-name>.onrender.com/api/status`.

To enable the live collector, add `WM_USER` and `WM_PASS` as secret environment
variables in the Render dashboard. The service starts collecting automatically
when both are configured. Never commit credentials or send them through the
public API. GitHub history/strategy sync is optional; add `GH_STRATEGY_TOKEN`
with Contents read/write permission for this repository to enable it.

`/api/rounds` returns a pretty-printed JSON array of rounds with all three dice
available. Each entry has `session`, `round_no`, `ket_qua`, `tong`, `dice`, and
`update_at`. Each `round_no` is stored once, and its session is reported as
`round_no + 1`, so each result has a distinct round/session identifier. The
database retains outcome-only history for internal processing, but those
incomplete rounds are omitted from this endpoint.
When live collection first connects, it deletes the old round history and
starts at the current game session. It then records only rounds from that point
forward; the start marker is retained across process restarts. On Render Free,
temporary storage can still be cleared by a redeploy or restart.
`update_at` is Vietnam local time (UTC+07:00) when this service first observed
the round from the upstream poll; the game feed does not provide a per-round
event timestamp.
`/api/status` includes `live.last_tick_utc` for the latest poll time.

Round history is stored in SQLite without an automatic retention limit. Render
Free uses temporary storage and has finite capacity, so records may be lost
after a restart or deploy and storage is not unlimited. Use a persistent disk
or managed database for reliable long-term retention.

To persist evolved logic in Git, create a fine-grained GitHub token with
Contents read/write access for this repository and add it to Render as
`GH_STRATEGY_TOKEN`. After each evolution cycle, the app syncs its active Mini
strategies to `tai-xiu-ai-monitor/auto_strategies.json` on the
`ai-strategy-state` branch. That JSON is the exact active set: strategies can
be added, have validated parameters updated, or be removed (deactivated).
Render restores the set on startup. The separate branch avoids triggering a
Render redeploy for every strategy update. The app updates this constrained
JSON strategy file; it does not rewrite or execute Python source code. Only
algorithm families supported by the brain's DSL can be added to the file.
Manual edits to that branch are loaded on the next service start; later
evolution cycles may publish the updated active set again.

The same token also syncs collected history to `ai-history-state`, using one
JSON file per UTC day under `tai-xiu-ai-monitor/history/mbs/` and a manifest
index. Render restores those records at startup and updates the current history
files as new outcomes or dice become available. This separate branch also
avoids triggering a Render redeploy for each history update.

Prediction and automatic evolution are disabled by default for collection-only
operation. Set `WM_PREDICTIONS_ENABLED=true` to resume live predictions and
evolution. The live collector continues to store each round's TÀI/XỈU outcome;
dice faces are included when the game feed provides them.

The service is API-only; `/` returns JSON and no dashboard or static UI is
served. The data API has no authentication, so anyone with the public service
URL can view or change data. Live start/stop endpoints are not exposed; the live
loop starts when both live credentials are configured. Render's Free filesystem
is temporary, so SQLite data may be lost on restart or deploy. Free web services
also sleep when idle, so they cannot keep the live loop running continuously
while asleep; use an always-on paid service for uninterrupted live processing.

When predictions are enabled, the Mini brain evolves after 50 recorded rounds
and every 50 additional rounds by default (`WM_EVOLVE_EVERY`). It reads rounds
from `mbs_history.db`, uses resolved live prediction results to choose mutation
parents, and activates only candidates that beat the best walk-forward score.
The active set is then synced to the GitHub brain-state branch. This is
adaptive experimentation, not a guarantee of prediction accuracy or winnings.

## API

| Method | Path | Description |
|---|---|---|
| GET | `/api/status` | uptime, live-loop state, and Mini counts |
| GET | `/api/rounds?limit=100000` | JSON array of recent Mini results with outcome, total, dice and UTC time |
| GET | `/api/predictions?limit=50` | saved forecasts with their resolved outcome |
| GET | `/api/strategies` | every strategy: weight, hits/misses, generation |
| GET | `/api/evolution?limit=30` | evolution log (generation, promoted, best acc) |
| POST | `/api/predict` | run forecast when `WM_PREDICTIONS_ENABLED=true`; otherwise 409 |
| POST | `/api/evolve` | run lab when enabled; otherwise 409 |
| GET | `/` | API service information |

## Mini brain

The Mini brain uses the three-dice total as the source of truth:
totals 3–10 are XỈU and 11–18 are TÀI. History (`mbs_history.db`), brain state
(`mbs_brain.db`), and the bridge (`mbs_history_bridge.json`) are separate files.

```bash
python run_brains.py <user> <pass> --mbs-db mbs_brain.db \
                     --history-db mbs_history.db \
                     --poll 3 --evolve-every 50 --generations 3

# offline: rebuild the bridge + evolve from stored Mini history only
python mbs_bridge.py --db mbs_history.db --update
python run_brains.py --offline --evolve-every 1 --population 20
```

`MBS_HISTORY_DB` configures the history file path independently of
`MBS_BRAIN_DB`. Existing rounds in the old brain database are copied to the
history database on first startup.

The active app and dashboard only connect to Mini. The `/api/board/mbs/...`
routes expose Mini data; the old unqualified `/api/rounds`, `/api/predict`,
and related routes remain as Mini aliases. TXL modules and data files, if
present, are not loaded by the app.

## Honesty note

The server's results are close to random. Walk-forward accuracy on real data
sits around 50%: the brains are built to *adapt and learn*, not to invent an
edge that does not exist. This is a statistics/monitoring system, not a money
printer. Use at your own risk.
