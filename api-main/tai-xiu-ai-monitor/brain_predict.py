#!/usr/bin/env python3
"""brain_predict.py — the prediction brain.

Loads every active strategy from the SQLite brain (plus a small seed set on
first boot), scores each with a walk-forward backtest on the round history,
averages them into one probability, and returns a prediction record.

Can be used as a library or from the CLI:

    python brain_predict.py                 # predict next round from DB
    python brain_predict.py --top 5         # show top 5 strategies
"""
import argparse
import json
import sys
import time

sys.path.insert(0, ".pypackages")

from brain_db import BrainDB
from brain_evolve import compile_program, evaluate_program, walk_forward_score

SEED_SPECS = [
    {"name": "seed_markov1", "spec": {"kind": "markov", "params": {"order": 1, "shrink": 2.0}}},
    {"name": "seed_markov2", "spec": {"kind": "markov", "params": {"order": 2, "shrink": 2.0}}},
    {"name": "seed_freq20", "spec": {"kind": "freq", "params": {"window": 20, "shrink": 2.0}}},
    {"name": "seed_freq10", "spec": {"kind": "freq", "params": {"window": 10, "shrink": 1.0}}},
    {"name": "seed_anti3", "spec": {"kind": "streak", "params": {"threshold": 3, "mode": "anti", "boost": 0.08}}},
    {"name": "seed_follow2", "spec": {"kind": "streak", "params": {"threshold": 2, "mode": "follow", "boost": 0.06}}},
    {"name": "seed_gap30", "spec": {"kind": "gap", "params": {"window": 30, "dev": 0.08, "reversion": True}}},
]


def ensure_seeds(db):
    names = set(db.strategy_names())
    for s in SEED_SPECS:
        if s["name"] in names:
            continue
        db.upsert_strategy(
            name=s["name"], family=s["spec"]["kind"],
            code=json.dumps(s["spec"]), params=s["spec"].get("params", {}),
            weight=1.0, generation=0)


class Brain:
    """Ensemble predictor backed by the SQLite brain."""

    def __init__(self, db=None, warmup=20):
        self.db = db if db is not None else BrainDB()
        self.warmup = warmup
        ensure_seeds(self.db)
        self._cache = None

    # ------------------------------------------------------------ loading ---
    def _load_strategies(self):
        out = []
        for row in self.db.strategies():
            if not row["active"]:
                continue
            try:
                spec = json.loads(row["code"])
                fn = compile_program(spec)
            except Exception:
                continue
            out.append({
                "name": row["name"], "spec": spec, "fn": fn,
                "weight": float(row["weight"] or 1.0),
                "hits": row["hits"], "misses": row["misses"],
                "generation": row["generation"],
            })
        return out

    # ------------------------------------------------------------ scoring ----
    def _score(self, seq, strat):
        acc, n = walk_forward_score(seq, strat["fn"], warmup=self.warmup)
        live = (strat["hits"] + 1.0) / (strat["hits"] + strat["misses"] + 2.0)
        # blend offline backtest with live record (beta prior pulls toward 0.5)
        shr = n / (n + 25.0)
        blended = 0.5 + (acc - 0.5) * shr * 0.8 + (live - 0.5) * 0.2 * shr
        return max(0.01, min(0.99, blended)), n, acc

    # ------------------------------------------------------------ predict ----
    def predict(self, target_round=None, rounds_limit=500, detail=True):
        rows = self.db.load_rounds(rounds_limit)
        seq = [bool(r["tai"]) for r in rows]
        strats = self._load_strategies()
        if not strats or len(seq) < 10:
            return {
                "pick": True, "prob": 0.5, "p_tai": 0.5, "wf_acc": 0.5,
                "wf_n": len(seq), "edge": 0.0, "strategies": [],
                "target_round": target_round, "note": "not enough history",
            }

        votes_t = votes_x = 0.0
        table = []
        for s in strats:
            g, conf = s["fn"](seq)
            acc, n, raw_acc = self._score(seq, s)
            w = s["weight"] * (0.35 + acc) * (0.5 + 0.5 * conf)
            if g:
                votes_t += w
            else:
                votes_x += w
            if detail:
                table.append({
                    "name": s["name"], "pick": "TÀI" if g else "XỈU",
                    "conf": round(conf, 3), "wf_acc": round(raw_acc, 3),
                    "score": round(acc, 3), "samples": n, "weight": round(w, 4),
                })

        tot = votes_t + votes_x
        p_tai = votes_t / tot if tot else 0.5
        pick = p_tai >= 0.5

        # ensemble-level walk-forward: how did this *pool* do before?
        wf_acc, wf_n = self._ensemble_wf(seq, strats)
        edge = wf_acc - 0.5
        shr = wf_n / (wf_n + 30.0)
        conf = 0.5 + 0.20 * (max(p_tai, 1 - p_tai) - 0.5) * shr + max(0.0, edge) * shr
        conf = max(0.5, min(conf, 0.85))

        return {
            "pick": pick,
            "prob": round(conf, 3),
            "p_tai": round(p_tai, 3),
            "wf_acc": round(wf_acc, 3),
            "wf_n": wf_n,
            "edge": round(edge, 3),
            "strategies": table,
            "target_round": target_round,
            "rounds_available": len(seq),
        }

    def _ensemble_wf(self, seq, strats, cap=120):
        """Quick out-of-sample score of the current strategy pool."""
        n = len(seq)
        start = max(self.warmup, n - cap)
        win = tot = 0
        for i in range(start, n - 1):
            sub = seq[: i + 1]
            vt = vx = 0.0
            for s in strats:
                g, conf = s["fn"](sub)
                w = 1.0 + conf
                if g:
                    vt += w
                else:
                    vx += w
            pred = (vt / (vt + vx)) >= 0.5 if (vt + vx) else True
            win += int(pred == seq[i + 1])
            tot += 1
        return (win / tot if tot else 0.5), tot

    # ----------------------------------------------------- record a pred ----
    def make_and_store_prediction(self, target_round, session=None):
        res = self.predict(target_round=target_round)
        pid = self.db.add_prediction(
            session=session, target_round=target_round, pick=res["pick"],
            prob=res["prob"], p_tai=res["p_tai"], wf_acc=res["wf_acc"],
            detail=res)
        res["id"] = pid
        return res

    def resolve_pending(self):
        """Match unresolved predictions against rounds that are now known."""
        resolved = []
        for p in self.db.unresolved_predictions():
            r = self.db.get_round(p["target_round"])
            if not r:
                continue
            actual = bool(r["tai"])
            correct = (bool(p["pick"]) == actual)
            self.db.mark_resolved(p["id"], actual, correct)
            resolved.append({"id": p["id"], "target_round": p["target_round"],
                             "correct": correct})
            # update live stats on the strategies that voted — approximate:
            # the registry scores are re-derived from the full ensemble anyway.
        return resolved


def format_report(res):
    lines = []
    lines.append("  DỰ ĐOÁN: %s   (tin cậy %.0f%% | P(TÀI)=%.2f)"
                 % ("TÀI" if res["pick"] else "XỈU",
                    100 * res["prob"], res["p_tai"]))
    lines.append("  walk-forward ensemble: %.1f%% trên %d kỳ (%+.1f%%)"
                 % (100 * res["wf_acc"], res["wf_n"], 100 * res["edge"]))
    if res["strategies"]:
        lines.append("  %-34s %-5s %5s %6s %8s" %
                     ("strategy", "pick", "conf", "wf", "weight"))
        for s in res["strategies"][:12]:
            lines.append("  %-34s %-5s %5.2f %6.1f%% %8.3f"
                         % (s["name"][:34], s["pick"], s["conf"],
                            100 * s["wf_acc"], s["weight"]))
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--top", type=int, default=0, help="just list top strategies")
    a = ap.parse_args()
    db = BrainDB(a.db) if a.db else BrainDB()
    brain = Brain(db)

    if a.top:
        rows = db.strategies()
        rows.sort(key=lambda r: r["weight"], reverse=True)
        for r in rows[: a.top]:
            hit = r["hits"] + r["misses"]
            acc = (100.0 * r["hits"] / hit) if hit else 0.0
            print("%-40s gen=%-3d w=%.3f live=%.0f%% (%d)"
                  % (r["name"][:40], r["generation"], r["weight"], acc, hit))
        db.close()
        return

    res = brain.predict(target_round=None)
    print(format_report(res))
    print("rounds in brain:", db.round_stats())
    print("predictions:", db.prediction_stats())
    db.close()


if __name__ == "__main__":
    main()
