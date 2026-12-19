import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import history_git_sync
import mbs_brain


class HistoryGitSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.brain = mbs_brain.MBSBrain(":memory:")
        self.day = "2026-12-19"
        self.seen_at = datetime(
            2026, 12, 19, 10, 0, tzinfo=timezone.utc).timestamp()

    def tearDown(self):
        self.brain.close()

    def test_history_sync_uses_configured_github_token(self):
        with patch.object(
            history_git_sync.strategy_git_sync, "is_enabled", return_value=True
        ):
            self.assertTrue(history_git_sync.is_enabled())

    def add_round(self, round_no, session, tai, dice, total):
        self.brain.conn.execute(
            "INSERT INTO history.rounds"
            " (round_no, session, tai, dice, total, seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (round_no, session, tai, dice, total, self.seen_at),
        )
        self.brain.conn.commit()

    def test_daily_snapshot_uses_compact_result_array(self):
        self.add_round(12, 12, 1, "555", 15)

        snapshot = history_git_sync.build_day_snapshot(self.brain, self.day)

        self.assertEqual(snapshot[0], {
            "round_no": 12,
            "ket_qua": "TAI",
            "tong": 15,
            "dice": [5, 5, 5],
            "update_at": "10:00:00",
        })

    async def test_sync_merges_existing_github_rounds(self):
        self.add_round(1, 1, 1, "", 15)
        self.add_round(2, 2, 1, "", 15)
        self.brain.conn.execute(
            "UPDATE history.rounds SET dice='555' WHERE round_no=2")
        self.brain.conn.commit()
        path = history_git_sync._day_path(self.day)
        remote_snapshot = [{
                "round_no": 1,
                "ket_qua": "TAI",
                "tong": 15,
                "dice": [5, 5, 5],
                "update_at": "09:00:00",
            }]
        remote_files = {
            history_git_sync.MANIFEST_PATH: json.dumps({
                "version": 1, "board": "mbs", "days": [self.day],
            }),
            path: json.dumps(remote_snapshot),
        }
        published = {}

        async def read_file(file_path, branch, *args):
            return remote_files.get(file_path)

        async def publish_file(file_path, content, branch, message, *args):
            published[file_path] = json.loads(content)
            return True

        with (
            patch.object(history_git_sync.strategy_git_sync,
                         "is_enabled", return_value=True),
            patch.object(history_git_sync.strategy_git_sync,
                         "read_text_from_github", side_effect=read_file),
            patch.object(history_git_sync.strategy_git_sync,
                         "publish_text_to_github", side_effect=publish_file),
        ):
            updated = await history_git_sync.sync_history_to_github(
                self.brain, {self.day})

        merged = published[path]
        self.assertEqual(updated, 2)
        self.assertEqual([row["round_no"] for row in merged], [1, 2])
        self.assertEqual(merged[0]["dice"], [5, 5, 5])
        self.assertEqual(merged[1]["dice"], [5, 5, 5])
        self.assertEqual(merged[1]["ket_qua"], "TAI")

    async def test_restore_downloads_history_into_brain_database(self):
        snapshot = [{
                "round_no": 42,
                "ket_qua": "XIU",
                "tong": 6,
                "dice": [2, 2, 2],
                "update_at": "10:00:00",
            }]
        files = {
            history_git_sync.MANIFEST_PATH: json.dumps({
                "version": 1, "board": "mbs", "days": [self.day],
            }),
            history_git_sync._day_path(self.day): json.dumps(snapshot),
        }

        async def read_file(path, branch, *args):
            return files.get(path)

        with (
            patch.object(history_git_sync.strategy_git_sync,
                         "is_enabled", return_value=True),
            patch.object(history_git_sync.strategy_git_sync,
                         "read_text_from_github", side_effect=read_file),
        ):
            restored = await history_git_sync.restore_history_from_github(
                self.brain)

        row = self.brain.conn.execute(
            "SELECT round_no, dice, total, tai FROM history.rounds"
        ).fetchone()
        self.assertEqual(restored, 1)
        self.assertEqual(tuple(row), (42, "222", 6, 0))


if __name__ == "__main__":
    unittest.main()
