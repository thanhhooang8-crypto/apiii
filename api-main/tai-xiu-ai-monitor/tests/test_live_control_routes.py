import asyncio
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from boards import BoardsDB
import webapp
from webapp import (
    _live_supervisor,
    _history_from_round,
    _initialize_round_collection,
    _predictions_enabled,
    _should_autostart,
    build_app,
)


class LiveControlRouteTests(unittest.TestCase):
    def test_collection_preserves_history_when_starting(self):
        brain = webapp.mbs_brain.MBSBrain(":memory:")
        try:
            brain.ingest(90, True, session=91, dice="555", total=15)
            start_round = _initialize_round_collection(brain, 100)

            self.assertEqual(start_round, 100)
            self.assertEqual(
                brain.conn.execute(
                    "SELECT COUNT(*) FROM history.rounds").fetchone()[0],
                1,
            )
            self.assertEqual(
                _history_from_round(bytes((0, 1, 0, 1)), 102, start_round),
                bytes((0, 1, 0, 1)),
            )

            brain.ingest(100, False, session=101, dice="222", total=6)
            self.assertEqual(_initialize_round_collection(brain, 500), 100)
            round_numbers = [
                row[0] for row in brain.conn.execute(
                    "SELECT round_no FROM history.rounds ORDER BY round_no")
            ]
            self.assertEqual(round_numbers, [90, 100])
        finally:
            brain.close()

    def test_public_live_start_and_stop_routes_are_not_registered(self):
        app = build_app(":memory:")
        routes = {
            (route.method, route.resource.canonical)
            for route in app.router.routes()
        }

        self.assertNotIn(("POST", "/api/live/start"), routes)
        self.assertNotIn(("POST", "/api/live/stop"), routes)

    def test_round_api_defaults_to_more_than_100_rows(self):
        async def check_history():
            with tempfile.TemporaryDirectory() as temp_dir:
                history_path = f"{temp_dir}/history.db"
                history = sqlite3.connect(history_path)
                history.execute(
                    "CREATE TABLE rounds "
                    "(round_no INTEGER PRIMARY KEY, session INTEGER, tai INTEGER, "
                    "dice TEXT, total INTEGER, seen_at REAL)")
                history.executemany(
                    "INSERT INTO rounds "
                    "(round_no, session, tai, dice, total, seen_at) "
                    "VALUES (?, ?, ?, '555', 15, 1767000000)",
                    ((round_no, round_no + 1, 1) for round_no in range(1, 151)),
                )
                history.commit()
                history.close()

                brain = webapp.mbs_brain.MBSBrain(
                    f"{temp_dir}/brain.db", history_path)
                brain._set_meta("round_collection_start", "1")
                brain.close()

                client = TestClient(TestServer(build_app(
                    f"{temp_dir}/brain.db", history_path)))
                await client.start_server()
                try:
                    response = await client.get("/api/rounds")
                    data = await response.json()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(len(data), 150)
                    self.assertEqual(data[0]["round_no"], 150)
                finally:
                    await client.close()

        asyncio.run(check_history())

    def test_only_mini_board_is_available(self):
        async def check_routes():
            with tempfile.TemporaryDirectory() as temp_dir:
                client = TestClient(TestServer(build_app(f"{temp_dir}/mini.db")))
                await client.start_server()
                try:
                    mini = await client.get("/api/board/mbs/status")
                    txl = await client.get("/api/board/txl/status")
                    rounds_alias = await client.get("/api/rounds")
                    with patch.dict(os.environ, {"WM_PREDICTIONS_ENABLED": "false"}):
                        prediction = await client.post("/api/board/mbs/predict")
                    boards = await (await client.get("/api/boards")).json()
                    status = await (await client.get("/api/status")).json()
                    root_response = await client.get("/")
                    root = await root_response.json()
                    static_response = await client.get("/static/app.js")
                    self.assertEqual(mini.status, 200)
                    self.assertEqual(txl.status, 404)
                    self.assertEqual(rounds_alias.status, 200)
                    self.assertEqual(prediction.status, 409)
                    self.assertEqual(list(boards["boards"]), ["mbs"])
                    self.assertEqual(list(status["boards"]), ["mbs"])
                    self.assertEqual(root_response.status, 200)
                    self.assertEqual(root["service"], "tai-xiu-mini-api")
                    self.assertEqual(static_response.status, 404)
                finally:
                    await client.close()

        asyncio.run(check_routes())

    def test_round_api_reads_the_separate_history_database(self):
        async def check_history():
            with tempfile.TemporaryDirectory() as temp_dir:
                history_path = f"{temp_dir}/history.db"
                recorder = BoardsDB(history_path)
                recorder.sync_mbs({
                    24: 103,
                    16: bytes((0, 1, 1)),
                    17: 1,
                    18: 20,
                })
                recorder.close()
                seen_at = 1_767_000_000.125
                history = sqlite3.connect(history_path)
                history.execute(
                    "UPDATE rounds SET dice='555', total=15, tai=1, seen_at=?"
                    " WHERE round_no=102",
                    (seen_at,),
                )
                history.commit()
                history.close()
                brain = webapp.mbs_brain.MBSBrain(
                    f"{temp_dir}/brain.db", history_path)
                brain._set_meta("round_collection_start", "102")
                brain.close()

                client = TestClient(TestServer(build_app(
                    f"{temp_dir}/brain.db", history_path)))
                await client.start_server()
                try:
                    response = await client.get("/api/rounds?limit=10")
                    data = await response.json()
                    body = await response.text()
                    self.assertEqual(response.status, 200)
                    self.assertIn("\n  {", body)
                    self.assertIsInstance(data, list)
                    self.assertEqual(len(data), 1)
                    latest = data[0]
                    self.assertEqual(
                        set(latest),
                        {"session", "round_no", "ket_qua", "tong", "dice",
                         "update_at"},
                    )
                    self.assertEqual(latest["session"], 103)
                    self.assertEqual(latest["round_no"], 102)
                    self.assertEqual(latest["ket_qua"], "TAI")
                    self.assertEqual(latest["tong"], 15)
                    self.assertEqual(latest["dice"], [5, 5, 5])
                    self.assertEqual(latest["update_at"], "16:20:00")
                    self.assertEqual(latest["session"], 103)
                    self.assertEqual(latest["round_no"], 102)
                    self.assertIsNotNone(latest["tong"])
                finally:
                    await client.close()

        asyncio.run(check_history())

    def test_credentials_enable_live_autostart_without_flag(self):
        self.assertTrue(_should_autostart(False, {"WM_USER": "player"}))
        self.assertTrue(_should_autostart(False, {"WM_PASS": "configured"}))
        self.assertFalse(_should_autostart(False, {}))

    def test_predictions_are_disabled_by_default_and_can_be_enabled(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(_predictions_enabled())
        with patch.dict(os.environ, {"WM_PREDICTIONS_ENABLED": "true"}, clear=True):
            self.assertTrue(_predictions_enabled())

    def test_live_supervisor_restarts_after_startup_failure(self):
        async def check_supervisor():
            state = SimpleNamespace(
                stop_flag=False, logged_in=False, ws_connected=False,
                last_error=None,
            )
            retrying = asyncio.Event()
            calls = 0

            async def fail_once(*args):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("startup failure")
                retrying.set()
                await asyncio.Event().wait()

            with (
                patch.object(webapp, "live_loop", side_effect=fail_once),
                patch.object(webapp, "LIVE_RESTART_DELAY", 0.01),
            ):
                task = asyncio.create_task(
                    _live_supervisor(state, "user", "password", 4, 0, 3, 30))
                try:
                    await asyncio.wait_for(retrying.wait(), timeout=1)
                    self.assertEqual(calls, 2)
                    self.assertIn("Live loop crashed", state.last_error)
                    self.assertIn("startup failure", state.last_error)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

        asyncio.run(check_supervisor())


if __name__ == "__main__":
    unittest.main()
