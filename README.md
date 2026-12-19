# apiii

## Deploy the JSON API on Render

Create a new Render Blueprint and connect this repository. Render reads the
root-level [`render.yaml`](./render.yaml), which points to
`api-main/tai-xiu-ai-monitor` and starts the API without requiring credentials.

The service returns JSON only; no UI is served:

- `GET /` — service info
- `GET /api/status` — health and current state
- `GET /api/rounds?limit=50` — recent rounds with complete dice as a JSON
  array with `session`, `round_no`, `ket_qua`, `tong`, `dice`, and `update_at`
- `GET /api/predictions?limit=50` — predictions
- `GET /api/strategies` — strategies

Add `WM_USER` and `WM_PASS` as Render secret environment variables only if you
want to enable the live collector. The public API has no authentication.