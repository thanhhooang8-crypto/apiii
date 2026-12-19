import random
import unittest
from types import SimpleNamespace

import mbs_brain
from webapp import _evolve_board_if_due


class FakeBrain:
    def __init__(self, rounds):
        self.rounds = rounds
        self.meta = {}

    def stats(self):
        return {"rounds": self.rounds}

    def _meta(self, key, default=None):
        return self.meta.get(key, default)

    def _set_meta(self, key, value):
        self.meta[key] = value


class FakeEvolution:
    def __init__(self):
        self.calls = []

    def evolve(self, brain, generations, population, min_samples, verbose):
        self.calls.append((brain, generations, population, min_samples, verbose))
        return [{"name": "best", "acc": 0.6}]


class AutoEvolutionTests(unittest.TestCase):
    def test_mini_brain_predicts_before_first_evolution(self):
        brain = mbs_brain.MBSBrain(":memory:")
        try:
            brain.ingest(1, False, session=1, dice="333", total=9)

            prediction = brain.make_prediction(target_round=2)

            self.assertIsNotNone(prediction)
            self.assertEqual(prediction["method"], "historical-frequency")
            self.assertTrue(prediction["stored"])
            self.assertEqual(brain.prediction_stats()["scored"], 0)
            self.assertEqual(
                brain.conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0],
                1,
            )
        finally:
            brain.close()

    def test_runs_at_50_and_again_after_50_more_rounds(self):
        brain = FakeBrain(49)
        board = SimpleNamespace(brain=brain)
        module = FakeEvolution()

        self.assertIsNone(_evolve_board_if_due(board, module, 50, 3, 30))
        self.assertEqual(module.calls, [])

        brain.rounds = 50
        result = _evolve_board_if_due(board, module, 50, 3, 30)
        self.assertEqual(result[0]["name"], "best")
        self.assertEqual(module.calls[0], (brain, 3, 30, 24, False))
        self.assertEqual(brain._meta("auto_evolve_round"), "50")
        self.assertIsNone(_evolve_board_if_due(board, module, 50, 3, 30))

        brain.rounds = 100
        self.assertIsNotNone(_evolve_board_if_due(board, module, 50, 3, 30))
        self.assertEqual(len(module.calls), 2)

    def test_promoted_strategy_is_reactivated(self):
        brain = mbs_brain.MBSBrain(":memory:")
        try:
            brain.upsert_strategy("candidate", "test", "{}", {}, 0.6)
            brain.conn.execute(
                "UPDATE strategies SET active=0 WHERE name=?", ("candidate",))
            brain.conn.commit()

            brain.upsert_strategy("candidate", "test", "{}", {}, 0.7)

            row = brain.conn.execute(
                "SELECT active FROM strategies WHERE name=?", ("candidate",)
            ).fetchone()
            self.assertEqual(row["active"], 1)
        finally:
            brain.close()

    def test_live_performance_selects_valid_mutation_parents(self):
        brain = mbs_brain.MBSBrain(":memory:")
        try:
            specs = {
                "top-live": {"kind": "freq", "params": {"window": 10}},
                "second-live": {"kind": "freq", "params": {"window": 20}},
                "too-few-live": {"kind": "freq", "params": {"window": 30}},
                "inactive-live": {"kind": "freq", "params": {"window": 50}},
            }
            for name, spec in specs.items():
                brain.upsert_strategy(
                    name, "freq", mbs_brain.json.dumps(spec),
                    spec["params"], wf_acc=0.6)
            brain.conn.executemany(
                "UPDATE strategies SET live_acc=?, live_n=? WHERE name=?",
                [
                    (0.75, 12, "top-live"),
                    (0.65, 20, "second-live"),
                    (0.99, 9, "too-few-live"),
                    (1.0, 20, "inactive-live"),
                ],
            )
            brain.conn.execute(
                "UPDATE strategies SET active=0 WHERE name='inactive-live'")
            brain.conn.commit()

            parents = mbs_brain._live_parent_specs(brain)

            self.assertEqual(
                [spec["params"]["window"] for spec in parents], [10, 20])
        finally:
            brain.close()

    def test_mini_brain_evolves_and_predicts_with_50_rounds(self):
        random_state = random.getstate()
        random.seed(7)
        try:
            brain = mbs_brain.MBSBrain(":memory:")
            try:
                for round_no in range(1, 51):
                    is_tai = round_no % 2 == 1
                    dice = "444" if is_tai else "333"
                    brain.ingest(
                        round_no, is_tai, session=round_no, dice=dice,
                        total=sum(map(int, dice)))

                promoted = _evolve_board_if_due(
                    SimpleNamespace(brain=brain), mbs_brain, 50, 3, 30)

                self.assertTrue(promoted)
                self.assertTrue(brain.strategies(active_only=True))
                self.assertIsNotNone(brain.make_prediction(target_round=51))
            finally:
                brain.close()
        finally:
            random.setstate(random_state)


if __name__ == "__main__":
    unittest.main()
