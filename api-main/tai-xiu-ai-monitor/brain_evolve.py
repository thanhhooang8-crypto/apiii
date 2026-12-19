#!/usr/bin/env python3
"""brain_evolve.py — the self-improving brain.

Runs a small genetic search over *rule programs* (a tiny JSON DSL, not
arbitrary Python) and promotes whichever program actually beats the current
pool on a walk-forward test.

Run it standalone:  python brain_evolve.py --generations 20
"""
import argparse
import json
import random
import sys
import time

sys.path.insert(0, ".pypackages")

from brain_db import BrainDB

# ---------------------------------------------------------------- DSL --------
# A rule program is:
#   {"kind": "streak"|"markov"|"freq"|"gap"|"vote",
#    "params": {...}}
# It is compiled into fn(seq) -> (guess_bool, confidence_0_1) with seq only
# containing PAST rounds (never the target).
# -----------------------------------------------------------------------------


def _ffeat(n):  # normalized frequency of True in the last n
    def f(seq):
        t = seq[-n:]
        return sum(t) / len(t) if t else 0.5
    return f


def _markov(seq, order=1):
    if len(seq) <= order:
        return 0.5
    ctx = tuple(seq[-order:])
    hits = []
    for i in range(len(seq) - order):
        if tuple(seq[i:i + order]) == ctx:
            hits.append(seq[i + order])
    if not hits:
        return 0.5
    return sum(hits) / len(hits)


def _streak_len(seq):
    if not seq:
        return 0, None
    run, last = 1, seq[-1]
    for i in range(len(seq) - 2, -1, -1):
        if seq[i] == last:
            run += 1
        else:
            break
    return run, last


def compile_program(spec):
    """JSON spec -> fn(seq) -> (guess, conf)."""
    kind = spec.get("kind")
    p = spec.get("params", {})

    if kind == "streak":
        th = int(p.get("threshold", 3))
        mode = p.get("mode", "anti")
        boost = float(p.get("boost", 0.08))

        def fn(seq):
            run, last = _streak_len(seq)
            if last is not None and run >= th:
                g = last if mode == "follow" else (not last)
                return g, min(0.5 + boost * (run - th + 1), 0.78)
            return _markov(seq, 1) >= 0.5, 0.5
        return fn

    if kind == "markov":
        order = int(p.get("order", 1))
        shrink = float(p.get("shrink", 2.0))

        def fn(seq):
            if len(seq) <= order:
                return True, 0.5
            ctx = tuple(seq[-order:])
            t = n = 0
            for i in range(len(seq) - order):
                if tuple(seq[i:i + order]) == ctx:
                    n += 1
                    if seq[i + order]:
                        t += 1
            if n == 0:
                return _markov(seq, 1) >= 0.5, 0.5
            p_t = (t + shrink * 0.5) / (n + shrink)
            return p_t >= 0.5, max(p_t, 1 - p_t)
        return fn

    if kind == "freq":
        win = int(p.get("window", 20))
        shrink = float(p.get("shrink", 2.0))

        def fn(seq):
            tail = seq[-win:]
            if not tail:
                return True, 0.5
            t = sum(tail)
            p_t = (t + shrink * 0.5) / (len(tail) + shrink)
            return p_t >= 0.5, max(p_t, 1 - p_t)
        return fn

    if kind == "gap":
        # "gap" = long-run bias detector: if the rate of Tài in a window
        # deviates from 50% by more than `dev`, bet on the *reversion*.
        win = int(p.get("window", 30))
        dev = float(p.get("dev", 0.08))
        against = bool(p.get("reversion", True))

        def fn(seq):
            tail = seq[-win:]
            if len(tail) < 5:
                return True, 0.5
            p_t = sum(tail) / len(tail)
            diff = p_t - 0.5
            if abs(diff) < dev:
                return p_t >= 0.5, 0.52
            g = (diff < 0) if against else (diff > 0)
            return g, min(0.5 + abs(diff), 0.8)
        return fn

    if kind == "vote":
        sub = [compile_program(s) for s in p.get("sub", [])]
        if not sub:
            return lambda seq: (True, 0.5)

        def fn(seq):
            t = x = 0.0
            for f in sub:
                g, c = f(seq)
                if g:
                    t += c
                else:
                    x += c
            tot = t + x
            if tot == 0:
                return True, 0.5
            p_t = t / tot
            return p_t >= 0.5, max(p_t, 1 - p_t)
        return fn

    raise ValueError("unknown program kind: %r" % (kind,))


# --------------------------------------------------------- evaluation -------

def walk_forward_score(seq, fn, warmup=20):
    """Out-of-sample accuracy: predict round i using only seq[:i+1]."""
    win = tot = 0
    for i in range(warmup, len(seq) - 1):
        g, _ = fn(seq[: i + 1])
        win += int(g == seq[i + 1])
        tot += 1
    return (win / tot if tot else 0.5), tot


def evaluate_program(seq, spec):
    try:
        fn = compile_program(spec)
        acc, n = walk_forward_score(seq, fn)
        return acc, n
    except Exception:
        return 0.0, 0


# ------------------------------------------------------------- mutation -----

def _rnd_streak():
    return {"kind": "streak",
            "params": {"threshold": random.randint(2, 6),
                       "mode": random.choice(["anti", "follow"]),
                       "boost": round(random.uniform(0.04, 0.14), 3)}}


def _rnd_markov():
    return {"kind": "markov",
            "params": {"order": random.randint(1, 3),
                       "shrink": round(random.uniform(0.5, 6.0), 2)}}


def _rnd_freq():
    return {"kind": "freq",
            "params": {"window": random.choice([5, 8, 10, 15, 20, 30, 50]),
                       "shrink": round(random.uniform(0.5, 6.0), 2)}}


def _rnd_gap():
    return {"kind": "gap",
            "params": {"window": random.choice([10, 20, 30, 50]),
                       "dev": round(random.uniform(0.04, 0.20), 3),
                       "reversion": random.choice([True, False])}}


FAMILIES = [_rnd_streak, _rnd_markov, _rnd_freq, _rnd_gap]


def random_program(depth=0):
    if depth < 2 and random.random() < 0.22:
        subs = [random.choice(FAMILIES)() for _ in range(random.randint(2, 3))]
        return {"kind": "vote", "params": {"sub": subs}}
    return random.choice(FAMILIES)()


def mutate(spec):
    """Small structural mutation of an existing program spec."""
    s = json.loads(json.dumps(spec))
    if s.get("kind") == "vote":
        subs = s["params"]["sub"]
        if subs and random.random() < 0.7:
            i = random.randrange(len(subs))
            subs[i] = mutate(subs[i])
        else:
            subs.append(random_program(depth=1))
        return s
    p = s.get("params", {})
    for k, v in list(p.items()):
        if isinstance(v, bool):
            if random.random() < 0.5:
                p[k] = not v
        elif isinstance(v, int):
            if random.random() < 0.6:
                p[k] = max(1, v + random.choice([-2, -1, 1, 2]))
        elif isinstance(v, float):
            if random.random() < 0.6:
                p[k] = round(max(0.01, v * random.uniform(0.75, 1.30)), 3)
    return s


def spec_name(spec):
    k = spec.get("kind")
    p = spec.get("params", {})
    if k == "vote":
        return "vote[" + "+".join(spec_name(x) for x in p.get("sub", [])) + "]"
    bits = "_".join("%s%s" % (a, p[a]) for a in sorted(p))
    return ("%s_%s" % (k, bits)).replace(" ", "")


# ------------------------------------------------------------ main evolve ----

def make_seq(rows):
    return [bool(r["tai"]) for r in rows]


def evolve(db, generations=10, population=40, min_samples=25, verbose=True):
    rows = db.load_rounds(500)
    seq = make_seq(rows)
    if len(seq) < min_samples + 25:
        msg = "need >= %d rounds, have %d" % (min_samples + 25, len(seq))
        if verbose:
            print("[evolve] skip:", msg)
        return []

    incubated = []
    incumbent = best_known(db, seq)

    for gen in range(generations):
        cands = []
        for _ in range(population):
            if incumbent and random.random() < 0.45:
                cands.append(mutate(incumbent["spec"]))
            else:
                cands.append(random_program())
        scored = []
        for c in cands:
            acc, n = evaluate_program(seq, c)
            scored.append((acc, n, c))
        scored.sort(key=lambda t: t[0], reverse=True)
        top = scored[:8]

        promoted = 0
        gen_no = db.bump_generation()
        for acc, n, spec in top:
            if n < min_samples:
                continue
            base = incumbent["acc"] if incumbent else 0.5
            if acc <= base + 0.005:
                continue
            name = spec_name(spec)
            # keep names bounded so the DB stays readable
            name = name[:90] + ("#" + str(gen_no) if len(name) > 90 else "")
            db.upsert_strategy(
                name=name, family=spec.get("kind", "?"),
                code=json.dumps(spec, ensure_ascii=False),
                params=spec.get("params", {}),
                weight=round(acc, 4), generation=gen_no,
                parent=incumbent["name"] if incumbent else None)
            if acc > base:
                incumbent = {"name": name, "acc": acc, "spec": spec}
                promoted += 1
            incubating_spec = spec
            incubated.append({"name": name, "acc": acc, "spec": spec})
            if verbose:
                print("[gen %d] promoted %-60s acc=%.3f (n=%d)"
                      % (gen_no, name[:60], acc, n))

        db.log_evolution(gen_no, len(cands), promoted,
                         round(incumbent["acc"], 4) if incumbent else 0.0,
                         incumbent["name"] if incumbent else "",
                         "population=%d" % population)
        if verbose:
            print("[gen %d] evaluated=%d promoted=%d best=%.3f"
                  % (gen_no, len(cands), promoted,
                     incumbent["acc"] if incumbent else 0.0))
    return incubated


def best_known(db, seq):
    """Best *active* strategy already stored in the DB (re-scored fresh)."""
    best = None
    for row in db.strategies():
        if not row["active"]:
            continue
        try:
            spec = json.loads(row["code"])
        except Exception:
            continue
        acc, n = evaluate_program(seq, spec)
        if n and (best is None or acc > best["acc"]):
            best = {"name": row["name"], "acc": acc, "spec": spec}
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--generations", type=int, default=10)
    ap.add_argument("--population", type=int, default=40)
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    db = BrainDB(a.db) if a.db else BrainDB()
    print("db:", db.path, "rounds:", db.round_stats())
    evolve(db, a.generations, a.population)
    print("generation:", db.get_generation(),
          "strategies:", len(db.strategies()))
    db.close()


if __name__ == "__main__":
    main()
