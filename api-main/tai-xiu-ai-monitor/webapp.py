#!/usr/bin/env python3
"""webapp.py — HTTP layer for the TÀI XỈU MINI brain.

A single aiohttp server that:

  * exposes the Mini SQLite brain over a small JSON API
  * optionally runs the live loop (login -> poll MBS -> sync history, with
    prediction and evolution controlled by configuration) in the background
  * returns JSON from the root and API routes; no UI is served

Environment
-----------
    WM_USER / WM_PASS    credentials for the live loop (optional)
    MBS_BRAIN_DB         path to Mini strategies/predictions DB
    MBS_HISTORY_DB       path to Mini round history DB (default: mbs_history.db)
    WM_POLL              seconds between Mini polls (default 4)
    WM_EVOLVE_EVERY      rounds between evolution runs (0 = off, default 50)
    WM_PREDICTIONS_ENABLED enable live prediction/evolution (default false)
    WM_GENERATIONS       generations per lab run (default 3)
    WM_POPULATION        candidates per generation (default 30)
    PORT                 http port (default 8080)

Run
---
    python webapp.py                 # API + dashboard only
    python webapp.py --live          # also start the live loop
    WM_USER=u WM_PASS=p python webapp.py --live
"""
import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, ".pypackages")

from aiohttp import web

from wmapi import Client, HOST

import mbs_brain
import mbs_bridge
import history_git_sync
import strategy_git_sync
from run_brains import Board

MBS_BRAIN_PATH = os.environ.get("MBS_BRAIN_DB", "mbs_brain.db")
VIETNAM_TIMEZONE = timezone(timedelta(hours=7))

_BOARD_MODS = {
    "mbs": (mbs_brain, mbs_bridge, "MBSBrain"),
}
LIVE_RESTART_DELAY = 5


def _bdump(d):
    return json.dumps(d, ensure_ascii=False, default=str, indent=2)


def _utc_timestamp(timestamp):
    if timestamp is None:
        return None
    return (datetime.fromtimestamp(float(timestamp), timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def _board(request):
    name = (request.match_info.get("board") or "mbs").lower()
    if name not in _BOARD_MODS:
        return None, None, None, None
    mod, bridge, cls = _BOARD_MODS[name]
    return name, getattr(mod, cls)(STATE.db_path, STATE.history_path), mod, bridge

try:
    import websockets
except Exception:  # pragma: no cover
    websockets = None


# --------------------------------------------------------------------------- state
class AppState:
    def __init__(self, db_path, history_path=None):
        self.db_path = db_path
        self.history_path = mbs_brain.history_path_for(db_path, history_path)
        self.started_at = time.time()
        self.logged_in = False
        self.user = None
        self.session_id = None
        self.ws_connected = False
        self.last_tick = None
        self.last_error = None
        self.last_state = {}
        self.board_states = {
            "mbs": {"session": None, "remain": None, "game_state": None},
        }
        self.live_task = None
        self.stop_flag = False
        self.predictions_made = 0
        self.rounds_new = 0
        self.last_prediction = None

    def as_dict(self):
        brain = mbs_brain.MBSBrain(self.db_path, self.history_path)
        try:
            st = brain.stats()
            pr = brain.prediction_stats()
            strategies = brain.strategies()
            n_active = len(brain.strategies(active_only=True))
            generation = brain._meta("generation", "0")
        finally:
            brain.close()
        return {
            "ok": True,
            "time": time.time(),
            "uptime": round(time.time() - self.started_at, 1),
            "db": os.path.basename(self.db_path),
            "live": {
                "running": bool(self.live_task and not self.live_task.done()),
                "logged_in": self.logged_in,
                "user": self.user,
                "session_id": self.session_id,
                "ws_connected": self.ws_connected,
                "last_tick": self.last_tick,
                "last_tick_utc": _utc_timestamp(self.last_tick),
                "last_error": self.last_error,
                "predictions_made": self.predictions_made,
                "rounds_new": self.rounds_new,
                "last_prediction": self.last_prediction,
            },
            "rounds": st,
            "predictions": pr,
            "generation": generation,
            "strategies": {"total": len(strategies), "active": n_active},
            "current": self.last_state,
            "boards": self.board_states,
        }


STATE = None  # set in build_app()


# --------------------------------------------------------------------------- live loop
def _evolve_board_if_due(board, module, evolve_every, generations, population):
    if evolve_every <= 0:
        return None

    total_rounds = int(board.brain.stats().get("rounds") or 0)
    last_evolved_round = lib_int(
        board.brain._meta("auto_evolve_round", "0"), 0)
    if total_rounds < evolve_every or total_rounds - last_evolved_round < evolve_every:
        return None

    promoted = module.evolve(
        board.brain, generations, population, min_samples=24, verbose=False)
    board.brain._set_meta("auto_evolve_round", str(total_rounds))
    return promoted


def _predictions_enabled():
    return os.environ.get("WM_PREDICTIONS_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


async def _sync_history(brain, full=False):
    if full:
        restored = await history_git_sync.restore_history_from_github(brain)
        updated = await history_git_sync.sync_history_to_github(brain)
        return restored, updated
    updated = await history_git_sync.sync_history_to_github(
        brain, history_git_sync.recent_history_days())
    return 0, updated


def _initialize_round_collection(brain, session):
    start_round = brain._meta("round_collection_start")
    if start_round is not None:
        return int(start_round)
    start_round = int(session or 0)
    if start_round <= 0:
        return None
    brain.conn.execute("DELETE FROM history.rounds")
    brain._set_meta("round_collection_start", str(start_round))
    return start_round


def _history_from_round(history, session, start_round):
    if isinstance(history, str):
        history = history.encode()
    if not isinstance(history, (bytes, bytearray)) or start_round is None:
        return history
    first_round = int(session) - len(history)
    offset = max(0, int(start_round) - first_round)
    return history[offset:]


async def live_loop(state, user, pwd, poll, evolve_every, generations, population):
    state.user = user
    mbs_db = mbs_brain.MBSBrain(state.db_path, state.history_path)
    mbs_board = Board("MBS", mbs_db, "TÀI XỈU MINI")
    from boards import BoardsDB

    predictions_enabled = _predictions_enabled()
    if not predictions_enabled:
        evolve_every = 0
        print("[MBS] collection-only mode; predictions and evolution are disabled",
              flush=True)

    history_dirty = False
    history_full_sync_pending = False
    history_retry_delay = 5
    history_retry_at = 0.0
    if history_git_sync.is_enabled():
        history_full_sync_pending = True
        try:
            restored, updated = await _sync_history(mbs_db, full=True)
            history_full_sync_pending = False
            print(
                f"[git history sync] restored {restored} rounds; "
                f"updated {updated} files",
                flush=True,
            )
        except Exception as e:
            history_dirty = True
            history_retry_at = time.monotonic() + history_retry_delay
            print(f"[git history sync] startup sync failed: {e}", flush=True)
    else:
        print("[git history sync] disabled: GH_STRATEGY_TOKEN is not set", flush=True)

    if predictions_enabled and strategy_git_sync.is_enabled():
        try:
            restored = await strategy_git_sync.restore_from_github(
                mbs_db, mbs_brain)
            print(f"[git strategy sync] restored {restored} strategies", flush=True)
        except Exception as e:
            print(f"[git strategy sync] restore failed: {e}", flush=True)

    try:
        while not state.stop_flag:
            state.logged_in = False
            state.ws_connected = False
            try:
                async with websockets.connect(
                    HOST, max_size=80 << 20, ping_interval=20,
                    ping_timeout=20, open_timeout=20
                ) as ws:
                    state.ws_connected = True
                    c = Client(ws)
                    rd = asyncio.create_task(c.reader())
                    await asyncio.sleep(0.8)

                    ok, res = await c.login(user, pwd)
                    if not ok:
                        state.last_error = f"login: {res}"
                        state.logged_in = False
                        state.ws_connected = False
                        rd.cancel()
                        await asyncio.sleep(15)
                        continue

                    state.logged_in = True
                    state.last_error = None
                    state.session_id = str((res or {}).get(10, ""))[:120] or None

                    first_poll = True
                    while not state.stop_flag:
                        if not first_poll:
                            await asyncio.sleep(poll)
                        first_poll = False
                        mbs_state, mbs_err = await c.mbs1()
                        state.last_tick = time.time()
                        if mbs_state and not mbs_err:
                            state.last_error = None
                            mbs_live = BoardsDB.decode_mbs(mbs_state)
                            start_round = _initialize_round_collection(
                                mbs_db, mbs_live["session"])
                            mbs_live["history"] = _history_from_round(
                                mbs_live["history"], mbs_live["session"],
                                start_round)
                            state.last_state = {
                                "session": mbs_live["session"],
                                "remain": mbs_live["remain"],
                                "gameState": mbs_live["game_state"],
                            }
                            state.board_states["mbs"] = {
                                "session": mbs_live["session"],
                                "remain": mbs_live["remain"],
                                "game_state": mbs_live["game_state"],
                            }
                            dice_text = None
                            dices = mbs_live.get("dices")
                            if (isinstance(dices, (bytes, bytearray))
                                    and len(dices) == 3
                                    and all(1 <= int(face) <= 6 for face in dices)):
                                dice_text = "".join(str(int(face)) for face in dices)
                            last_round_no = int(mbs_live.get("session") or 0) - 1
                            previous_dice = None
                            if last_round_no > 0:
                                previous = mbs_db.conn.execute(
                                    "SELECT dice FROM history.rounds WHERE round_no=?",
                                    (last_round_no,),
                                ).fetchone()
                                previous_dice = previous["dice"] if previous else None
                            added = mbs_board.sync_mbs(mbs_live)
                            state.rounds_new += added
                            dice_changed = False
                            if dice_text and last_round_no > 0:
                                current = mbs_db.conn.execute(
                                    "SELECT dice FROM history.rounds WHERE round_no=?",
                                    (last_round_no,),
                                ).fetchone()
                                dice_changed = bool(
                                    current and current["dice"] != previous_dice)
                            history_dirty = history_dirty or bool(added or dice_changed)
                            if ((history_dirty or history_full_sync_pending)
                                    and history_git_sync.is_enabled()
                                    and time.monotonic() >= history_retry_at):
                                try:
                                    restored, updated = await _sync_history(
                                        mbs_db, full=history_full_sync_pending)
                                    history_full_sync_pending = False
                                    history_dirty = False
                                    history_retry_delay = 5
                                    history_retry_at = 0.0
                                    if restored or updated:
                                        print(
                                            f"[git history sync] restored {restored} rounds; "
                                            f"updated {updated} files",
                                            flush=True,
                                        )
                                except Exception as e:
                                    print(
                                        f"[git history sync] update failed: {e}",
                                        flush=True,
                                    )
                                    state.last_error = f"GitHub history sync: {e}"
                                    history_dirty = True
                                    history_retry_at = time.monotonic() + history_retry_delay
                                    history_retry_delay = min(
                                        history_retry_delay * 2, 300)
                            try:
                                promoted = _evolve_board_if_due(
                                    mbs_board, mbs_brain, evolve_every,
                                    generations, population,
                                )
                                if promoted is not None:
                                    names = ", ".join(
                                        f"{item['name']} ({item['acc']:.1%})"
                                        for item in promoted[:3]
                                    )
                                    result = (
                                        f"best promoted: {names}" if names
                                        else "no candidate beat the current best"
                                    )
                                    print(
                                        f"[MBS] auto-evolution at "
                                        f"{mbs_board.brain.stats()['rounds']} rounds; "
                                        f"{result}",
                                        flush=True,
                                    )
                                    try:
                                        changed = await strategy_git_sync.publish_to_github(
                                            mbs_db)
                                        if changed:
                                            print(
                                                "[git strategy sync] strategy file updated",
                                                flush=True,
                                            )
                                    except Exception as e:
                                        print(
                                            f"[git strategy sync] publish failed: {e}",
                                            flush=True,
                                        )
                            except Exception as e:
                                state.last_error = f"MBS evolve: {e}"

                            stats = mbs_board.brain.stats()
                            last_round = stats.get("last_round")
                            if (last_round and predictions_enabled
                                    and (added or mbs_board.last_pred_round is None)):
                                prediction = mbs_board.tick(
                                    int(last_round) + 1, verbose=False)
                                if prediction:
                                    state.predictions_made += 1
                                    state.last_prediction = {
                                        "target_round": prediction["target_round"],
                                        "at": time.time(),
                                    }
                            elif added or dice_changed:
                                mbs_board.brain.resolve()
                        elif mbs_err:
                            state.last_error = f"MBS: {mbs_err}"
                            if mbs_err == "timeout":
                                raise ConnectionError(
                                    "MBS response timed out; reconnecting")

                    rd.cancel()
                    state.logged_in = False
                    state.ws_connected = False
            except asyncio.CancelledError:
                raise
            except Exception as e:
                state.last_error = f"{type(e).__name__}: {e}"
                state.logged_in = False
                state.ws_connected = False
                await asyncio.sleep(5)
    finally:
        state.logged_in = False
        state.ws_connected = False
        mbs_db.close()


async def _live_supervisor(state, user, pwd, poll, evolve_every,
                           generations, population):
    while not state.stop_flag:
        try:
            await live_loop(
                state, user, pwd, poll, evolve_every, generations, population)
            if not state.stop_flag:
                state.last_error = "Live loop exited unexpectedly; restarting"
                print(f"[MBS] {state.last_error}", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            state.logged_in = False
            state.ws_connected = False
            state.last_error = f"Live loop crashed: {type(e).__name__}: {e}"
            print(
                f"[MBS] {state.last_error}; restarting in "
                f"{LIVE_RESTART_DELAY}s",
                flush=True,
            )
        if not state.stop_flag:
            await asyncio.sleep(LIVE_RESTART_DELAY)


def lib_int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


# --------------------------------------------------------------------------- handlers
async def api_root(request):
    return web.json_response({
        "ok": True,
        "service": "tai-xiu-mini-api",
        "status": "/api/status",
        "rounds": "/api/rounds",
    })


async def api_status(request):
    return web.json_response(STATE.as_dict())


# --------------------------------------------------------------- Mini API ---
async def api_boards(request):
    name, br, mod, bridge = _board(request)
    try:
        st = br.stats()
        st["predictions"] = br.prediction_stats()
        st["active_strategies"] = len(br.strategies(active_only=True))
        prediction = br.conn.execute(
            "SELECT target_round, pick, prob, created_at FROM predictions"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        st["last_prediction"] = dict(prediction) if prediction else None
    finally:
        br.close()
    return web.json_response(
        {"ok": True, "boards": {name: st}}, dumps=_bdump)


async def api_board_status(request):
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    try:
        st = br.stats()
        st["ok"] = True
        st["predictions"] = br.prediction_stats()
        st["top"] = [dict(r) for r in br.strategies(active_only=True)[:5]]
        bs = bridge.load_state(force=False) or {}
        st["bridge"] = {
            "rounds": bs.get("rounds"), "last_round": bs.get("last_round"),
            "keys_fine": len(bs.get("cond_fine") or {}),
            "keys_coarse": len(bs.get("cond_coarse") or {}),
            "updated_at": bs.get("updated_at"),
        }
    finally:
        br.close()
    return web.json_response(st, dumps=_bdump)


async def api_board_rounds(request):
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    limit = max(1, min(lib_int(request.query.get("limit"), 100000), 100000))
    try:
        start_round = br._meta("round_collection_start")
        if start_round is None:
            return web.json_response([], dumps=_bdump)
        rows = br.conn.execute(
            "SELECT * FROM history.rounds"
            " WHERE round_no>=? AND length(dice)=3"
            " AND dice NOT GLOB '*[^1-6]*'"
            " ORDER BY round_no DESC LIMIT ?",
            (int(start_round), limit)).fetchall()
        rounds = []
        for row in rows:
            dice_text = row["dice"] or ""
            dice = (
                [int(face) for face in dice_text]
                if len(dice_text) == 3
                and all(face in "123456" for face in dice_text)
                else None
            )
            total = row["total"]
            result = "TAI" if row["tai"] else "XIU"
            if total is not None:
                result = "TAI" if int(total) > 10 else "XIU"
            rounds.append({
                "session": int(row["round_no"]) + 1,
                "round_no": row["round_no"],
                "ket_qua": result,
                "tong": int(total) if total is not None else None,
                "dice": dice,
                "update_at": datetime.fromtimestamp(
                    float(row["seen_at"]), VIETNAM_TIMEZONE
                ).strftime("%H:%M:%S"),
            })
    finally:
        br.close()
    return web.json_response(rounds, dumps=_bdump)


async def api_board_predictions(request):
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    limit = max(1, min(lib_int(request.query.get("limit"), 30), 300))
    try:
        rows = [dict(r) for r in br.conn.execute(
            "SELECT * FROM predictions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    finally:
        br.close()
    return web.json_response({"ok": True, "board": name, "predictions": rows}, dumps=_bdump)


async def api_board_strategies(request):
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    try:
        rows = [dict(r) for r in br.strategies()]
    finally:
        br.close()
    return web.json_response({"ok": True, "board": name, "strategies": rows}, dumps=_bdump)


async def api_board_evolution(request):
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    limit = max(1, min(lib_int(request.query.get("limit"), 30), 300))
    try:
        rows = [dict(r) for r in br.evolution_log(limit)]
    finally:
        br.close()
    return web.json_response({"ok": True, "board": name, "evolution": rows}, dumps=_bdump)


async def api_board_bridge(request):
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    br.close()
    st = bridge.load_state(force=True)
    return web.json_response({"ok": True, "board": name, "bridge": st or {}}, dumps=_bdump)


async def api_board_predict(request):
    if not _predictions_enabled():
        return web.json_response(
            {"ok": False, "error": "predictions are disabled"},
            status=409,
        )
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    try:
        body = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except Exception:
                body = {}
        target = body.get("target_round")
        if target is None:
            last = br.stats().get("last_round") or 0
            target = int(last) + 1
        res = br.make_prediction(target_round=int(target), store=True)
    finally:
        br.close()
    return web.json_response({"ok": True, "board": name, "prediction": res}, dumps=_bdump)


async def api_board_evolve(request):
    if not _predictions_enabled():
        return web.json_response(
            {"ok": False, "error": "evolution is disabled"},
            status=409,
        )
    name, br, mod, bridge = _board(request)
    if br is None:
        return web.json_response({"ok": False, "error": "unknown board"}, status=404)
    gens = max(1, min(lib_int(request.query.get("generations"), 2), 20))
    pop = max(5, min(lib_int(request.query.get("population"), 30), 200))
    try:
        res = mod.evolve(br, gens, pop, min_samples=24, verbose=False)
    finally:
        br.close()
    return web.json_response({"ok": True, "board": name, "promoted": len(res or [])}, dumps=_bdump)


# --------------------------------------------------------------------------- app
def build_app(db_path, history_path=None):
    global STATE
    history_path = mbs_brain.history_path_for(db_path, history_path)
    STATE = AppState(db_path, history_path)
    mbs_bridge.configure(
        history_path, os.path.splitext(history_path)[0] + "_bridge.json")
    app = web.Application()
    app.add_routes([
        web.get("/api/boards", api_boards),
        web.get("/api/board/{board}/status", api_board_status),
        web.get("/api/board/{board}/rounds", api_board_rounds),
        web.get("/api/board/{board}/predictions", api_board_predictions),
        web.get("/api/board/{board}/strategies", api_board_strategies),
        web.get("/api/board/{board}/evolution", api_board_evolution),
        web.get("/api/board/{board}/bridge", api_board_bridge),
        web.post("/api/board/{board}/predict", api_board_predict),
        web.post("/api/board/{board}/evolve", api_board_evolve),
        web.get("/", api_root),
        web.get("/api/status", api_status),
        web.get("/api/rounds", api_board_rounds),
        web.get("/api/predictions", api_board_predictions),
        web.get("/api/strategies", api_board_strategies),
        web.get("/api/evolution", api_board_evolution),
        web.post("/api/predict", api_board_predict),
        web.post("/api/evolve", api_board_evolve),
    ])
    return app


def _should_autostart(live_flag, env):
    return bool(live_flag or env.get("WM_USER") or env.get("WM_PASS"))


async def _on_startup(app):
    if app["autostart"]:
        user, pwd = os.environ.get("WM_USER"), os.environ.get("WM_PASS")
        if not user or not pwd:
            raise RuntimeError("--live requires WM_USER and WM_PASS environment variables")
        if websockets is None:
            raise RuntimeError("--live requires the websockets package")
        state = app["state"]
        state.stop_flag = False
        state.user = user
        state.last_error = None
        state.live_task = asyncio.create_task(_live_supervisor(
            state, user, pwd,
            poll=float(os.environ.get("WM_POLL", 4)),
            evolve_every=int(os.environ.get("WM_EVOLVE_EVERY", 50)),
            generations=int(os.environ.get("WM_GENERATIONS", 3)),
            population=int(os.environ.get("WM_POPULATION", 30)),
        ), name="mini-live-supervisor")
        print("[MBS] live supervisor started", flush=True)
    else:
        app["state"].last_error = (
            "Live collector not started: run with --live and configure WM_USER/WM_PASS")
        print(f"[MBS] {app['state'].last_error}", flush=True)


async def _on_cleanup(app):
    state = app["state"]
    state.stop_flag = True
    task = state.live_task
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=MBS_BRAIN_PATH)
    ap.add_argument("--history-db", default=os.environ.get("MBS_HISTORY_DB"))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args()

    app = build_app(a.db, a.history_db)
    app["autostart"] = _should_autostart(a.live, os.environ)
    app["state"] = STATE
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    print(f"[web] db={a.db}  http://{a.host}:{a.port}/  live={a.live}")
    web.run_app(app, host=a.host, port=a.port, print=None)


if __name__ == "__main__":
    main()
