import os
import sqlite3
import tempfile
import unittest

from mbs_brain import MBSBrain


class MBSResultClassificationTests(unittest.TestCase):
    def test_known_dice_total_overrides_history_flag(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            brain = MBSBrain(
                os.path.join(temp_dir, "mbs.db"),
                os.path.join(temp_dir, "history.db"),
            )
            try:
                brain.ingest(1, False, dice="555", total=15)
                brain.ingest(2, True, dice="226", total=10)
                brain.ingest(3, False, dice="245", total=11)

                rows = brain.conn.execute(
                    "SELECT round_no, tai FROM history.rounds ORDER BY round_no"
                ).fetchall()
                self.assertEqual(
                    [(row["round_no"], row["tai"]) for row in rows],
                    [(1, 1), (2, 0), (3, 1)],
                )
            finally:
                brain.close()

    def test_startup_migration_corrects_saved_result_when_total_is_known(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = os.path.join(temp_dir, "mbs.db")
            history_path = os.path.join(temp_dir, "history.db")
            legacy = sqlite3.connect(db_path)
            legacy.execute(
                "CREATE TABLE rounds (round_no INTEGER PRIMARY KEY, session INTEGER,"
                " tai INTEGER NOT NULL, dice TEXT DEFAULT '', total INTEGER,"
                " seen_at REAL NOT NULL)")
            legacy.execute(
                "INSERT INTO rounds(round_no, session, tai, dice, total, seen_at)"
                " VALUES (1, 2, 0, '555', 15, 0)")
            legacy.commit()
            legacy.close()

            migrated = MBSBrain(db_path, history_path)
            try:
                row = migrated.conn.execute(
                    "SELECT tai FROM history.rounds WHERE round_no=1").fetchone()
                self.assertEqual(row["tai"], 1)
                self.assertIsNone(migrated.conn.execute(
                    "SELECT 1 FROM main.sqlite_master"
                    " WHERE type='table' AND name='rounds'").fetchone())
            finally:
                migrated.close()


if __name__ == "__main__":
    unittest.main()
