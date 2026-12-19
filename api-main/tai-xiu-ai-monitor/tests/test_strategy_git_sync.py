import base64
import json
import os
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
import mbs_brain
import strategy_git_sync
from strategy_git_sync import (
    StrategySyncError,
    build_snapshot,
    restore_snapshot,
)


class StrategyGitSyncTests(unittest.TestCase):
    def test_snapshot_restores_validated_mini_strategy_dsl(self):
        brain = mbs_brain.MBSBrain(":memory:")
        try:
            brain.prune(0)
            spec = {"kind": "freq", "params": {"window": 20, "shrink": 2.0}}
            brain.upsert_strategy(
                "mbs-saved", "freq", json.dumps(spec), spec["params"],
                wf_acc=0.61, generation=2, weight=0.61)

            snapshot = build_snapshot(brain)
            target = mbs_brain.MBSBrain(":memory:")
            try:
                restored = restore_snapshot(snapshot, target, mbs_brain)

                self.assertEqual(restored, 1)
                row = target.conn.execute(
                    "SELECT code, wf_acc, active FROM strategies WHERE name=?",
                    ("mbs-saved",),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(json.loads(row["code"])["kind"], "freq")
                self.assertEqual(row["wf_acc"], 0.61)
                self.assertEqual(row["active"], 1)
                self.assertEqual(list(snapshot["boards"]), ["mbs"])
            finally:
                target.close()
        finally:
            brain.close()

    def test_restore_rejects_non_dsl_python_before_import(self):
        brain = mbs_brain.MBSBrain(":memory:")
        try:
            snapshot = {
                "version": 1,
                "boards": {
                    "mbs": [{
                        "name": "unsafe",
                        "spec": {"kind": "python", "params": {}},
                        "wf_acc": 0.9,
                    }],
                    "txl": [],
                },
            }
            with self.assertRaises(StrategySyncError):
                restore_snapshot(snapshot, brain, mbs_brain)
            self.assertIsNone(brain.conn.execute(
                "SELECT 1 FROM strategies WHERE name='unsafe'").fetchone())
        finally:
            brain.close()

    def test_restore_ignores_saved_txl_strategies(self):
        brain = mbs_brain.MBSBrain(":memory:")
        try:
            snapshot = {
                "version": 1,
                "boards": {
                    "mbs": [],
                    "txl": [{
                        "name": "old-txl-strategy",
                        "spec": {"kind": "freq", "params": {"window": 20}},
                    }],
                },
            }

            self.assertEqual(restore_snapshot(snapshot, brain, mbs_brain), 0)
            self.assertEqual(brain.strategies(), [])
        finally:
            brain.close()

    def test_restore_applies_algorithm_edits_and_removals_as_exact_set(self):
        brain = mbs_brain.MBSBrain(":memory:")
        try:
            brain.upsert_strategy("removed", "freq", "{}", {}, 0.6)
            brain.upsert_strategy("edited", "freq", "{}", {}, 0.6)
            snapshot = {
                "version": 1,
                "boards": {
                    "mbs": [{
                        "name": "edited",
                        "spec": {
                            "kind": "freq",
                            "params": {"window": 30, "shrink": 2.0},
                        },
                        "wf_acc": 0.72,
                        "weight": 0.8,
                        "generation": 3,
                    }],
                },
            }

            self.assertEqual(restore_snapshot(snapshot, brain, mbs_brain), 1)

            edited = brain.conn.execute(
                "SELECT code, wf_acc, weight, active FROM strategies"
                " WHERE name='edited'"
            ).fetchone()
            removed = brain.conn.execute(
                "SELECT active FROM strategies WHERE name='removed'"
            ).fetchone()
            self.assertEqual(json.loads(edited["code"])["params"]["window"], 30)
            self.assertEqual(edited["wf_acc"], 0.72)
            self.assertEqual(edited["weight"], 0.8)
            self.assertEqual(edited["active"], 1)
            self.assertEqual(removed["active"], 0)
        finally:
            brain.close()


class StrategyGitHttpSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_and_restore_use_separate_github_branch(self):
        branches = {"main": "base-sha"}
        stored = {"content": None, "sha": None}

        async def branch(request):
            name = request.match_info["branch"]
            if name not in branches:
                return web.json_response({"message": "Not Found"}, status=404)
            return web.json_response({"commit": {"sha": branches[name]}})

        async def create_ref(request):
            payload = await request.json()
            name = payload["ref"].removeprefix("refs/heads/")
            branches[name] = payload["sha"]
            return web.json_response({}, status=201)

        async def content(request):
            if request.method == "GET":
                if stored["content"] is None:
                    return web.json_response({"message": "Not Found"}, status=404)
                return web.json_response({
                    "content": base64.b64encode(
                        stored["content"].encode()).decode(),
                    "sha": stored["sha"],
                })
            payload = await request.json()
            stored["content"] = base64.b64decode(payload["content"]).decode()
            stored["sha"] = "file-sha"
            return web.json_response({}, status=201)

        app = web.Application()
        app.router.add_get(
            "/repos/{owner}/{repo}/branches/{branch}", branch)
        app.router.add_post(
            "/repos/{owner}/{repo}/git/refs", create_ref)
        app.router.add_route(
            "*", "/repos/{owner}/{repo}/contents/{path:.*}", content)
        server = TestServer(app)
        await server.start_server()
        original_api_root = strategy_git_sync.API_ROOT
        strategy_git_sync.API_ROOT = str(server.make_url("/")).rstrip("/")
        brain = mbs_brain.MBSBrain(":memory:")
        target = mbs_brain.MBSBrain(":memory:")
        try:
            brain.prune(0)
            spec = {"kind": "freq", "params": {"window": 20}}
            brain.upsert_strategy(
                "mbs-saved", "freq", json.dumps(spec), spec["params"],
                wf_acc=0.6, generation=1, weight=0.6)

            with patch.dict(os.environ, {
                "GH_STRATEGY_TOKEN": "test-token",
                "GH_STRATEGY_REPO": "owner/repo",
                "GH_STRATEGY_BRANCH": "ai-strategy-state",
            }):
                self.assertTrue(await strategy_git_sync.publish_to_github(brain))
                self.assertFalse(await strategy_git_sync.publish_to_github(brain))
                restored = await strategy_git_sync.restore_from_github(
                    target, mbs_brain)

            self.assertEqual(restored, 1)
            self.assertIn("mbs-saved", stored["content"])
            self.assertNotIn("txl", json.loads(stored["content"])["boards"])
            self.assertIn("ai-strategy-state", branches)
            self.assertIsNotNone(target.conn.execute(
                "SELECT 1 FROM strategies WHERE name='mbs-saved'").fetchone())
        finally:
            strategy_git_sync.API_ROOT = original_api_root
            await server.close()
            for brain in (brain, target):
                brain.close()


if __name__ == "__main__":
    unittest.main()
