#!/usr/bin/env python3
"""txl_brain.py — brain cluster for the TX SHA board (route TXL action 0).

Independent from the Mini-board cluster (mbs_brain.py): its own long-term
SQLite file (default: txl_brain.db), its own features, its own rule DSL,
its own strategy pool, its own predictions.

What is different about SHA?
  * each round is a 5-digit code:  3 dice digits + 2 SECOND-DICE digits
  * result: tai = sum(3 dice) > 10
  * the second-dice string gives an extra signal stream that the mini board
    simply does not have -> the DSL below contains SHA-only rule families
    (`second`, `alt` = cầu chuyền 1-2, `double` = bệt 3 mặt giống nhau, `band`)

Tables: rounds, strategies, predictions, evolution, meta.

CLI:
  python txl_brain.py --db txl_brain.db --stats
  python txl_brain.py --db txl_brain.db --evolve --generations 20 --population 40
  python txl_brain.py --db txl_brain.db --predict
  python txl_brain.py --db txl_brain.db --resolve
"""
import argparse
import json
import os
import random
import sqlite3
import sys
import time

sys.path.insert(0, ".pypackages")

DEFAULT_DB = os.environ.get("TXL_BRAIN_DB", "txl_brain.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    round_no  INTEGER PRIMARY KEY,
    session   INTEGER,
    raw       TEXT NOT NULL,
    dice      TEXT,
    second    TEXT,
    total     INTEGER,
    tai       INTEGER NOT NULL,
    seen_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS strategies (
    name      TEXT PRIMARY KEY,
    family    TEXT,
    code      TEXT NOT NULL,
    params    TEXT,
    weight    REAL DEFAULT 1.0,
    generation INTEGER DEFAULT 0,
    parent    TEXT,
    active    INTEGER DEFAULT 1,
    wf_acc    REAL DEFAULT 0.5,
    live_n    INTEGER DEFAULT 0,
    live_hits INTEGER DEFAULT 0,
    live_acc  REAL DEFAULT 0.0,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS predictions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    target_round INTEGER UNIQUE,
    pick         INTEGER,
    prob         REAL,
    wf_acc       REAL,
    detail       TEXT,
    created_at   REAL,
    resolved     INTEGER DEFAULT 0,
    actual       INTEGER,
    correct      INTEGER
);
CREATE TABLE IF NOT EXISTS evolution (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    generation INTEGER,
    evaluated  INTEGER,
    promoted   INTEGER,
    best_acc   REAL,
    best_name  TEXT,
    note       TEXT,
    ts         REAL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

# ------------------------------------------------------------------ helpers --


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


def _markov_p(seq, order, shrink):
    if len(seq) <= order:
        return 0.5
    ctx = tuple(seq[-order:])
    t = n = 0
    for i in range(len(seq) - order):
        if tuple(seq[i:i + order]) == ctx:
            n += 1
            if seq[i + order]:
                t += 1
    if n == 0:
        return 0.5
    return (t + shrink * 0.5) / (n + shrink)


# ------------------------------------------------------------ the SHA DSL ---
# feats item: {"tai": bool, "total": int|None, "dice": "156"|None,
#              "second": "26"|None}
# compile -> fn(feats) -> (guess, conf)
# ---------------------------------------------------------------------------


def compile_program(spec):
    kind = spec.get("kind")
    p = spec.get("params", {})

    if kind == "streak":
        th = int(p.get("threshold", 3))
        mode = p.get("mode", "anti")
        boost = float(p.get("boost", 0.08))

        def fn(f):
            seq = [x["tai"] for x in f]
            run, last = _streak_len(seq)
            if last is not None and run >= th:
                g = last if mode == "follow" else (not last)
                return g, min(0.5 + boost * (run - th + 1), 0.78)
            return _markov_p(seq, 1, 2.0) >= 0.5, 0.5
        return fn

    if kind == "markov":
        order = int(p.get("order", 1))
        shrink = float(p.get("shrink", 2.0))

        def fn(f):
            seq = [x["tai"] for x in f]
            pt = _markov_p(seq, order, shrink)
            return pt >= 0.5, max(pt, 1 - pt)
        return fn

    if kind == "freq":
        win = int(p.get("window", 30))
        shrink = float(p.get("shrink", 2.0))

        def fn(f):
            tail = [x["tai"] for x in f[-win:]]
            if not tail:
                return True, 0.5
            pt = (sum(tail) + shrink * 0.5) / (len(tail) + shrink)
            return pt >= 0.5, max(pt, 1 - pt)
        return fn

    if kind == "gap":
        win = int(p.get("window", 40))
        dev = float(p.get("dev", 0.07))
        reversion = bool(p.get("reversion", True))

        def fn(f):
            tail = [x["tai"] for x in f[-win:]]
            if len(tail) < 6:
                return True, 0.5
            pt = sum(tail) / len(tail)
            diff = pt - 0.5
            if abs(diff) < dev:
                return pt >= 0.5, 0.52
            g = (diff < 0) if reversion else (diff > 0)
            return g, min(0.5 + abs(diff), 0.8)
        return fn

    # --- SHA only: cầu chuyền (alternating 1-2-1-2 ...) --------------------
    if kind == "alt":
        need = int(p.get("need", 3))
        boost = float(p.get("boost", 0.07))
        follow = bool(p.get("follow", True))

        def fn(f):
            seq = [x["tai"] for x in f]
            if len(seq) < need + 1:
                return True, 0.5
            tail = seq[-(need + 1):]
            alternating = all(tail[i] != tail[i + 1] for i in range(len(tail) - 1))
            if alternating:
                g = (not seq[-1]) if follow else seq[-1]
                return g, min(0.5 + boost * need * 0.5, 0.74)
            return _markov_p(seq, 2, 2.0) >= 0.5, 0.5
        return fn

    # --- SHA only: second-dice stream --------------------------------------
    if kind == "second":
        win = int(p.get("window", 20))
        mode = p.get("mode", "follow")   # follow/anti the second-dice lean
        boost = float(p.get("boost", 0.06))
        thresh = float(p.get("thresh", 0.55))

        def fn(f):
            rows = [x for x in f[-win:] if x.get("second")]
            if len(rows) < 6:
                return True, 0.5
            hi = 0
            for r in rows:
                s = sum(int(c) for c in r["second"] if c.isdigit())
                hi += 1 if s >= 6 else 0        # 2 second dice: max 12
            rate = hi / len(rows)
            if abs(rate - 0.5) < (thresh - 0.5):
                return True, 0.51
            g = (rate > 0.5) if mode == "follow" else (rate < 0.5)
            return g, min(0.5 + abs(rate - 0.5) + boost, 0.72)
        return fn

    # --- SHA only: bệt mặt (previous round had 3 identical dice) ----------
    if kind == "double":
        mode = p.get("mode", "anti")
        boost = float(p.get("boost", 0.06))

        def fn(f):
            last = f[-1] if f else None
            d = (last or {}).get("dice") or ""
            if len(d) == 3 and d[0] == d[1] == d[2]:
                g = last["tai"] if mode == "follow" else (not last["tai"])
                return g, min(0.5 + boost, 0.68)
            seq = [x["tai"] for x in f]
            return _markov_p(seq, 1, 2.0) >= 0.5, 0.5
        return fn

    # --- SHA only: sum band context ---------------------------------------
    if kind == "band":
        lo = int(p.get("lo", 11))
        hi = int(p.get("hi", 15))
        mode = p.get("mode", "anti")
        boost = float(p.get("boost", 0.06))

        def fn(f):
            last = f[-1] if f else None
            t = (last or {}).get("total")
            if t is None or not (lo <= t <= hi):
                seq = [x["tai"] for x in f]
                return _markov_p(seq, 1, 2.0) >= 0.5, 0.5
            g = last["tai"] if mode == "follow" else (not last["tai"])
            return g, min(0.5 + boost, 0.68)
        return fn

    # --- SHA-only: bảng cầu riêng (txl_bridge.py) ------------------------
    # Dùng state_key có thêm second-dice (2 mặt phụ) và band (dải tổng).
    if kind == "cau":
        which = p.get("which", "fine")
        min_n = int(p.get("min_n", 15))
        boost = float(p.get("boost", 0.06))
        invert = bool(p.get("invert", False))

        def fn(f):
            try:
                import txl_bridge
                r = txl_bridge.pick(f, which=which, min_n=min_n)
            except Exception:
                r = None
            if not r:
                seq = [x["tai"] for x in f]
                return _markov_p(seq, 1, 2.0) >= 0.5, 0.5
            g = bool(r["guess"]) ^ invert
            c = 0.5 + (r["conf"] - 0.5) * 0.6 + boost * min(r["n"], 60) / 60.0
            return g, min(c, 0.74)
        return fn

    if kind == "vote":
        sub = [compile_program(s) for s in p.get("sub", [])]
        if not sub:
            return lambda f: (True, 0.5)

        def fn(f):
            t = x = 0.0
            for s in sub:
                g, c = s(f)
                if g:
                    t += c
                else:
                    x += c
            tot = t + x
            if tot == 0:
                return True, 0.5
            pt = t / tot
            return pt >= 0.5, max(pt, 1 - pt)
        return fn

    raise ValueError("unknown txl program kind: %r" % (kind,))


# ------------------------------------------------------------ scoring ------

def walk_forward_score(feats, fn, warmup=25):
    win = tot = 0
    for i in range(warmup, len(feats) - 1):
        try:
            g, _ = fn(feats[: i + 1])
        except Exception:
            continue
        win += int(bool(g) == feats[i + 1]["tai"])
        tot += 1
    return (win / tot if tot else 0.5), tot


def evaluate_program(feats, spec):
    try:
        acc, n = walk_forward_score(feats, compile_program(spec))
        return acc, n
    except Exception:
        return 0.0, 0


# ------------------------------------------------------------ mutation -----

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
            "params": {"window": random.choice([10, 20, 30, 50, 80]),
                       "shrink": round(random.uniform(0.5, 6.0), 2)}}


def _rnd_gap():
    return {"kind": "gap",
            "params": {"window": random.choice([20, 30, 40, 60]),
                       "dev": round(random.uniform(0.04, 0.18), 3),
                       "reversion": random.choice([True, False])}}


def _rnd_alt():
    return {"kind": "alt",
            "params": {"need": random.randint(2, 5),
                       "boost": round(random.uniform(0.04, 0.12), 3),
                       "follow": random.choice([True, False])}}


def _rnd_second():
    return {"kind": "second",
            "params": {"window": random.choice([10, 20, 30, 50]),
                       "mode": random.choice(["follow", "anti"]),
                       "thresh": round(random.uniform(0.52, 0.60), 3),
                       "boost": round(random.uniform(0.03, 0.10), 3)}}


def _rnd_double():
    return {"kind": "double",
            "params": {"mode": random.choice(["anti", "follow"]),
                       "boost": round(random.uniform(0.04, 0.10), 3)}}


def _rnd_band():
    lo = random.randint(9, 13)
    hi = lo + random.randint(1, 4)
    return {"kind": "band",
            "params": {"lo": lo, "hi": hi,
                       "mode": random.choice(["anti", "follow"]),
                       "boost": round(random.uniform(0.04, 0.10), 3)}}


def _rnd_cau():
    return {"kind": "cau",
            "params": {"which": random.choice(["fine", "coarse"]),
                       "min_n": random.choice([10, 15, 20, 25]),
                       "boost": round(random.uniform(0.02, 0.09), 3),
                       "invert": random.choice([False, False, True])}}


FAMILIES = [_rnd_streak, _rnd_markov, _rnd_freq, _rnd_gap,
            _rnd_alt, _rnd_second, _rnd_double, _rnd_band, _rnd_cau]


def random_program(depth=0):
    if depth < 2 and random.random() < 0.25:
        subs = [random.choice(FAMILIES)() for _ in range(random.randint(2, 3))]
        return {"kind": "vote", "params": {"sub": subs}}
    return random.choice(FAMILIES)()


def mutate(spec):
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
    return ("txl_%s_%s" % (k, bits)).replace(" ", "")


# ---------------------------------------------------------------- the DB ----

class TXLBrain:
    def __init__(self, path=None):
        self.path = path or DEFAULT_DB
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------ ingest ----
    @staticmethod
    def parse_entry(s):
        s = str(s)
        if len(s) < 5:
            return None
        d3, d2 = s[:3], s[3:5]
        try:
            total = sum(int(c) for c in d3)
        except ValueError:
            return None
        return {"raw": s, "dice": d3, "second": d2,
                "total": total, "tai": total > 10}

    def ingest(self, round_no, entry, session=None):
        """entry: raw string '15626' or dict with raw/dice/second/total/tai."""
        if isinstance(entry, str):
            entry = self.parse_entry(entry)
        if not entry:
            return 0
        round_no = int(round_no)
        if round_no <= 0:
            return 0
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO rounds(round_no, session, raw, dice, second,"
            " total, tai, seen_at) VALUES (?,?,?,?,?,?,?,?)",
            (round_no, session, entry["raw"], entry["dice"], entry["second"],
             entry["total"], 1 if entry["tai"] else 0, time.time()))
        self.conn.commit()
        return cur.rowcount

    def ingest_history(self, session, entries):
        sess = int(session or 0)
        parsed = [self.parse_entry(e) for e in (entries or [])]
        parsed = [p for p in parsed if p]
        n = len(parsed)
        if not sess or not n:
            return 0
        added = 0
        for i, p in enumerate(parsed):
            added += self.ingest(sess - n + i, p, session=sess)
        return added

    # ----------------------------------------------------------- snapshot ---
    def feats(self, limit=3000):
        rows = self.conn.execute(
            "SELECT round_no, tai, dice, second, total FROM rounds"
            " ORDER BY round_no ASC").fetchall()
        if limit and len(rows) > limit:
            rows = rows[-int(limit):]
        return [{"round_no": r["round_no"], "tai": bool(r["tai"]),
                 "dice": r["dice"], "second": r["second"], "total": r["total"]}
                for r in rows]

    def stats(self):
        r = self.conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(tai),0) t, MIN(round_no) f,"
            " MAX(round_no) l FROM rounds").fetchone()
        n, t = r["n"], r["t"]
        return {"board": "txl", "db": self.path, "rounds": n, "tai": t,
                "xiu": n - t, "tai_pct": round(100.0 * t / n, 2) if n else 0.0,
                "first_round": r["f"], "last_round": r["l"],
                "strategies": len(self.strategies()),
                "generation": self.get_generation(),
                "predictions": self.conn.execute(
                    "SELECT COUNT(*) FROM predictions WHERE resolved=1"
                ).fetchone()[0]}

    # ---------------------------------------------------------- strategies --
    def strategies(self, active_only=False):
        q = "SELECT * FROM strategies"
        if active_only:
            q += " WHERE active=1"
        q += " ORDER BY active DESC, wf_acc DESC"
        return self.conn.execute(q).fetchall()

    def upsert_strategy(self, name, family, code, params, wf_acc, generation=0,
                        parent=None, weight=1.0):
        now = time.time()
        old = self.conn.execute(
            "SELECT name FROM strategies WHERE name=?", (name,)).fetchone()
        if old:
            self.conn.execute(
                "UPDATE strategies SET active=1, wf_acc=?, code=?, params=?, updated_at=?,"
                " generation=MAX(generation, ?) WHERE name=?",
                (round(wf_acc, 4), code, json.dumps(params), now, generation, name))
        else:
            self.conn.execute(
                "INSERT INTO strategies(name, family, code, params, weight,"
                " generation, parent, active, wf_acc, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,1,?,?,?)",
                (name, family, code, json.dumps(params), weight, generation,
                 parent, round(wf_acc, 4), now, now))
        self.conn.commit()

    def bump_live(self, name, hit):
        self.conn.execute(
            "UPDATE strategies SET live_n=live_n+1, live_hits=live_hits+?,"
            " live_acc=CAST(live_hits+? AS REAL)/(live_n+1), updated_at=? WHERE name=?",
            (1 if hit else 0, 1 if hit else 0, time.time(), name))
        self.conn.commit()

    def prune(self, keep=40):
        rows = self.conn.execute(
            "SELECT name FROM strategies WHERE active=1 ORDER BY wf_acc DESC"
        ).fetchall()
        dead = [r["name"] for r in rows[keep:]]
        for nm in dead:
            self.conn.execute("UPDATE strategies SET active=0 WHERE name=?", (nm,))
        self.conn.commit()
        return len(dead)

    # ---------------------------------------------------------- evolution ---
    def log_evolution(self, generation, evaluated, promoted, best_acc, best_name, note=""):
        self.conn.execute(
            "INSERT INTO evolution(generation, evaluated, promoted, best_acc,"
            " best_name, note, ts) VALUES (?,?,?,?,?,?,?)",
            (generation, evaluated, promoted, round(best_acc, 4), best_name, note, time.time()))
        self.conn.commit()

    def evolution_log(self, limit=50):
        return self.conn.execute(
            "SELECT * FROM evolution ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()

    def bump_generation(self):
        g = self.get_generation() + 1
        self._set_meta("generation", str(g))
        return g

    def _set_meta(self, k, v):
        self.conn.execute(
            "INSERT INTO meta(k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, str(v)))
        self.conn.commit()

    def get_generation(self):
        return int(self._meta("generation", "0"))

    def _meta(self, k, d=None):
        r = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r["v"] if r else d

    # -------------------------------------------------------- predictions ---
    def make_prediction(self, target_round=None, store=True, detail=True):
        feats = self.feats()
        rows = self.strategies(active_only=True)
        if not feats:
            return None
        if target_round is None:
            target_round = feats[-1]["round_no"] + 1
        t = x = 0.0
        picks = {}
        for r in rows:
            try:
                spec = json.loads(r["code"])
                fn = compile_program(spec)
                g, c = fn(feats)
            except Exception:
                continue
            acc, n = evaluate_program(feats, spec)
            if n < 15:
                continue
            base = max(acc - 0.45, 0.01)
            w = base * (0.4 + c * 1.6) * (0.5 + float(r["live_acc"] or 0.0))
            picks[r["name"]] = [bool(g), round(c, 4), round(acc, 4)]
            if g:
                t += w
            else:
                x += w
        tot = t + x
        if tot <= 0:
            recent = feats[-50:]
            tai_count = sum(bool(row["tai"]) for row in recent)
            p_tai = (tai_count + 1) / (len(recent) + 2)
            pick = p_tai >= 0.5
            res = {
                "board": "txl",
                "target_round": int(target_round),
                "pick": "TÀI" if pick else "XỈU",
                "p_tai": round(p_tai, 4),
                "conf": round(max(p_tai, 1 - p_tai), 4),
                "strategies": 0,
                "method": "historical-frequency",
                "db": self.path,
            }
            if store:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO predictions(target_round, pick, prob, wf_acc,"
                    " detail, created_at) VALUES (?,?,?,?,?,?)",
                    (int(target_round), 1 if pick else 0, res["conf"], res["conf"],
                     json.dumps({"method": res["method"], "samples": len(recent)})
                     if detail else "{}", time.time()))
                self.conn.commit()
                res["stored"] = bool(cur.rowcount)
            return res
        p_tai = (t + 0.35 * tot) / (2.0 * tot)   # shrink towards 0.5
        pick = p_tai >= 0.5
        res = {"board": "txl", "target_round": int(target_round),
               "pick": "TÀI" if pick else "XỈU", "p_tai": round(p_tai, 4),
               "conf": round(max(p_tai, 1 - p_tai), 4),
               "strategies": len(picks), "db": self.path}
        if store:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO predictions(target_round, pick, prob, wf_acc,"
                " detail, created_at) VALUES (?,?,?,?,?,?)",
                (int(target_round), 1 if pick else 0, res["conf"], res["conf"],
                 json.dumps(picks) if detail else "{}", time.time()))
            self.conn.commit()
            res["stored"] = bool(cur.rowcount)
        return res

    def resolve(self):
        rows = self.conn.execute(
            "SELECT p.*, r.tai AS actual_tai FROM predictions p JOIN rounds r"
            " ON r.round_no = p.target_round WHERE p.resolved=0").fetchall()
        done = 0
        for r in rows:
            ok = int(r["pick"]) == int(r["actual_tai"])
            self.conn.execute(
                "UPDATE predictions SET resolved=1, actual=?, correct=? WHERE id=?",
                (int(r["actual_tai"]), 1 if ok else 0, r["id"]))
            try:
                picks = json.loads(r["detail"] or "{}")
            except Exception:
                picks = {}
            for name, v in picks.items():
                if isinstance(v, list) and v:
                    self.bump_live(name, bool(v[0]) == bool(int(r["actual_tai"])))
            done += 1
        self.conn.commit()
        return done

    def prediction_stats(self, recent=200):
        rows = self.conn.execute(
            "SELECT resolved, correct FROM predictions WHERE resolved=1"
            " ORDER BY id DESC LIMIT ?", (int(recent),)).fetchall()
        n = len(rows)
        hit = sum(1 for r in rows if r["correct"])
        return {"scored": n, "hits": hit,
                "acc": round(100.0 * hit / n, 2) if n else 0.0}

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


# ------------------------------------------------------------ evolve loop ---

def best_known(brain, feats):
    best = None
    for row in brain.strategies(active_only=True):
        try:
            spec = json.loads(row["code"])
        except Exception:
            continue
        acc, n = evaluate_program(feats, spec)
        if n and (best is None or acc > best["acc"]):
            best = {"name": row["name"], "acc": acc, "spec": spec}
    return best


def evolve(brain, generations=10, population=40, min_samples=30, verbose=True):
    feats = brain.feats()
    if len(feats) < min_samples + 25:
        if verbose:
            print("[txl evolve] skip: need >= %d rounds, have %d"
                  % (min_samples + 25, len(feats)))
        return []
    incubated = []
    incumbent = best_known(brain, feats)
    for _ in range(generations):
        cands = []
        for _ in range(population):
            if incumbent and random.random() < 0.45:
                cands.append(mutate(incumbent["spec"]))
            else:
                cands.append(random_program())
        scored = []
        for c in cands:
            acc, n = evaluate_program(feats, c)
            scored.append((acc, n, c))
        scored.sort(key=lambda t: t[0], reverse=True)
        top = scored[:8]
        promoted = 0
        gen_no = brain.bump_generation()
        for acc, n, spec in top:
            if n < min_samples:
                continue
            base = incumbent["acc"] if incumbent else 0.5
            if acc <= base + 0.005:
                continue
            name = spec_name(spec)[:110]
            brain.upsert_strategy(
                name=name, family=spec.get("kind", "?"),
                code=json.dumps(spec, ensure_ascii=False),
                params=spec.get("params", {}),
                wf_acc=acc, generation=gen_no,
                parent=incumbent["name"] if incumbent else None)
            incumbent = {"name": name, "acc": acc, "spec": spec}
            promoted += 1
            incubated.append({"name": name, "acc": acc})
            if verbose:
                print("[txl gen %d] promoted %-58s acc=%.3f (n=%d)"
                      % (gen_no, name[:58], acc, n))
        brain.log_evolution(gen_no, len(cands), promoted,
                            incumbent["acc"] if incumbent else 0.0,
                            incumbent["name"] if incumbent else "",
                            "population=%d" % population)
        if verbose:
            print("[txl gen %d] evaluated=%d promoted=%d best=%.3f"
                  % (gen_no, len(cands), promoted,
                     incumbent["acc"] if incumbent else 0.0))
    brain.prune(40)
    return incubated


# ------------------------------------------------------------------- CLI ----

def main():
    ap = argparse.ArgumentParser(description="TX SHA brain cluster")
    ap.add_argument("--db", default=None)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--evolve", action="store_true")
    ap.add_argument("--predict", action="store_true")
    ap.add_argument("--resolve", action="store_true")
    ap.add_argument("--generations", type=int, default=10)
    ap.add_argument("--population", type=int, default=40)
    ap.add_argument("--top", type=int, default=10)
    a = ap.parse_args()

    b = TXLBrain(a.db)
    if a.evolve:
        evolve(b, a.generations, a.population)
    if a.resolve:
        print("resolved:", b.resolve())
    if a.predict:
        print(json.dumps(b.make_prediction(), ensure_ascii=False, indent=2))
    if a.stats or not (a.evolve or a.predict or a.resolve):
        print(json.dumps(b.stats(), ensure_ascii=False, indent=2))
        print(json.dumps(b.prediction_stats(), ensure_ascii=False, indent=2))
        for r in b.strategies()[:a.top]:
            print("  %-58s wf=%.3f live=%d/%d %s"
                  % (r["name"][:58], r["wf_acc"], r["live_hits"], r["live_n"],
                     "on" if r["active"] else "off"))
    b.close()


if __name__ == "__main__":
    main()
