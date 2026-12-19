import os
import tempfile
import unittest

from boards import BoardsDB
from mbs_brain import MBSBrain


class MBSHistoryRecorderTests(unittest.TestCase):
    def test_records_only_mini_history(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            history_path = os.path.join(temp_dir, "history.db")
            recorder = BoardsDB(history_path)
            brain = MBSBrain(
                os.path.join(temp_dir, "brain.db"), history_path)
            try:
                added = recorder.sync_mbs({
                    24: 103,
                    16: bytes((0, 1, 1)),
                    17: 1,
                    18: 20,
                })

                self.assertEqual(added, 3)
                self.assertEqual(brain.stats()["rounds"], 3)
                self.assertEqual(brain.stats()["tai"], 2)
                history_table = recorder.conn.execute(
                    "SELECT name FROM sqlite_master WHERE name='rounds'"
                ).fetchone()
                brain_history_table = brain.conn.execute(
                    "SELECT name FROM main.sqlite_master WHERE name='rounds'"
                ).fetchone()
                self.assertIsNotNone(history_table)
                self.assertIsNone(brain_history_table)
            finally:
                recorder.close()
                brain.close()


if __name__ == "__main__":
    unittest.main()
