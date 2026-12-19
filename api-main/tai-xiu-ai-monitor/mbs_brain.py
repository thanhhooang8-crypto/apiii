#!/usr/bin/env python3
"""mbs_brain.py — brain cluster for the TÀI XỈU MINI board (route MBS1).

This standalone module owns the Mini brain state and reads finished rounds
from a separate SQLite history file.

  mbs_history.db  one row per finished mini round (3 dice): round_no UNIQUE
  mbs_brain.db    strategies, predictions, evolution, metadata
  strategies   evolved rule programs (JSON DSL) + live hit statistics
  predictions  every forecast + honest ✔/✘ scoring
  evolution    generation log
  meta         cursors / counters

Mini-board specific signals used by the DSL:
  * result stream  tai = (sum of 3 dice) > 10
  * the 3 dice digits of each finished round  (total, faces)
  * sum-context rules built from the three Mini dice

CLI:
  python mbs_brain.py --db mbs_brain.db --history-db mbs_history.db --stats
  python mbs_brain.py --db mbs_brain.db --evolve --generations 20 --population 40
  python mbs_brain.py --db mbs_brain.db --predict
  python mbs_brain.py --db mbs_brain.db --resolve
"""
import argparse
import json
import os
import random
import sqlite3
import sys
import time

sys.path.insert(0, ".pypackages")

DEFAULT_DB = os.environ.get("MBS_BRAIN_DB", "mbs_brain.db")

SCHEMA = """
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

HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS history.rounds (
    round_no  INTEGER PRIMARY KEY,
    session   INTEGER,
    tai       INTEGER NOT NULL,
    dice      TEXT    DEFAULT '',
    total     INTEGER,
    seen_at   REAL    NOT NULL
);
"""


def history_path_for(brain_path=None, history_path=None):
    if history_path:
        return history_path
    configured = os.environ.get("MBS_HISTORY_DB")
    if configured:
        return configured
    brain_path = brain_path or DEFAULT_DB
    if brain_path == ":memory:":
        return ":memory:"
    if os.path.basename(brain_path) == "mbs_brain.db":
        return os.path.join(os.path.dirname(brain_path), "mbs_history.db")
    return os.path.splitext(brain_path)[0] + "_history.db"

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


# --------------------------------------------------------- the mini DSL -----
# A program is JSON:  {"kind": ..., "params": {...}}
# compile -> fn(feats) -> (guess: bool, conf: 0..1)
# feats is a list of dicts {"tai": bool, "total": int|None, "digits": [d0,d1,d2]|None}
# The function only ever sees PAST rounds (the caller slices up to i+1).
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
        win = int(p.get("window", 20))
        shrink = float(p.get("shrink", 2.0))

        def fn(f):
            tail = [x["tai"] for x in f[-win:]]
            if not tail:
                return True, 0.5
            pt = (sum(tail) + shrink * 0.5) / (len(tail) + shrink)
            return pt >= 0.5, max(pt, 1 - pt)
        return fn

    if kind == "gap":
        win = int(p.get("window", 30))
        dev = float(p.get("dev", 0.08))
        reversion = bool(p.get("reversion", True))

        def fn(f):
            tail = [x["tai"] for x in f[-win:]]
            if len(tail) < 5:
                return True, 0.5
            pt = sum(tail) / len(tail)
            diff = pt - 0.5
            if abs(diff) < dev:
                return pt >= 0.5, 0.52
            g = (diff < 0) if reversion else (diff > 0)
            return g, min(0.5 + abs(diff), 0.8)
        return fn

    # --- mini-board only: sum-context rule (needs the 3-dice total) ---------
    if kind == "sumctx":
        cut = int(p.get("cut", 10))
        below = p.get("below", "anti")   # after a LOW total  -> follow/anti
        above = p.get("above", "anti")   # after a HIGH total -> follow/anti
        boost = float(p.get("boost", 0.06))

        def fn(f):
            last = f[-1] if f else None
            if not last or last.get("total") is None:
                seq = [x["tai"] for x in f]
                return _markov_p(seq, 1, 2.0) >= 0.5, 0.5
            low = last["total"] <= cut
            mode = below if low else above
            g = last["tai"] if mode == "follow" else (not last["tai"])
            return g, min(0.5 + boost, 0.68)
        return fn

    # --- mini-board only: dice momentum (mean total vs 10.5) ---------------
    if kind == "momentum":
        win = int(p.get("window", 12))
        strength = float(p.get("strength", 0.08))

        def fn(f):
            tot = [x["total"] for x in f[-win:] if x.get("total") is not None]
            if len(tot) < 4:
                return True, 0.5
            mean = sum(tot) / len(tot)
            diff = mean - 10.5
            return diff >= 0, min(0.5 + abs(diff) * strength, 0.72)
        return fn

    # --- mini-board only: face pressure (how often a given face shows up) --
    if kind == "face":
        face = int(p.get("face", 1))
        win = int(p.get("window", 20))
        rev = bool(p.get("reversion", True))
        boost = float(p.get("boost", 0.06))

        def fn(f):
            rows = [x for x in f[-win:] if x.get("digits")]
            if len(rows) < 5:
                return True, 0.5
            hits = sum(1 for r in rows if face in r["digits"])
            rate = hits / len(rows)
            # a low face (1-3) showing up a lot drags the sum down
            bias_low = (rate - 1 / 3.0) * (1.0 if face <= 3 else -1.0)
            if abs(bias_low) < 0.03:
                return True, 0.51
            g = (bias_low < 0) if rev else (bias_low > 0)
            return g, min(0.5 + abs(bias_low) + boost, 0.72)
        return fn

    # --- mini-board only: bảng cầu riêng (mbs_bridge.py) -----------------
    # Bảng cầu được đúc từ chính lịch sử bàn này -> càng nhiều kỳ, bảng càng
    # dày, trạng thái càng ổn định.  `which`: fine (chi tiết) | coarse.
    if kind == "cau":
        which = p.get("which", "fine")
        min_n = int(p.get("min_n", 15))
        boost = float(p.get("boost", 0.06))
        invert = bool(p.get("invert", False))

        def fn(f):
            try:
                import mbs_bridge
                r = mbs_bridge.pick(f, which=which, min_n=min_n)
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

    raise ValueError("unknown mbs program kind: %r" % (kind,))


# ------------------------------------------------------------ scoring ------

def walk_forward_score(feats, fn, warmup=20):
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
            "params": {"window": random.choice([6, 10, 15, 20, 30, 50]),
                       "shrink": round(random.uniform(0.5, 6.0), 2)}}


def _rnd_gap():
    return {"kind": "gap",
            "params": {"window": random.choice([12, 20, 30, 50]),
                       "dev": round(random.uniform(0.04, 0.20), 3),
                       "reversion": random.choice([True, False])}}


def _rnd_sumctx():
    return {"kind": "sumctx",
            "params": {"cut": random.randint(8, 12),
                       "below": random.choice(["anti", "follow"]),
                       "above": random.choice(["anti", "follow"]),
                       "boost": round(random.uniform(0.04, 0.12), 3)}}


def _rnd_momentum():
    return {"kind": "momentum",
            "params": {"window": random.choice([6, 10, 12, 18, 25]),
                       "strength": round(random.uniform(0.04, 0.20), 3)}}


def _rnd_face():
    return {"kind": "face",
            "params": {"face": random.randint(1, 6),
                       "window": random.choice([10, 20, 30]),
                       "reversion": random.choice([True, False]),
                       "boost": round(random.uniform(0.03, 0.10), 3)}}


def _rnd_cau():
    return {"kind": "cau",
            "params": {"which": random.choice(["fine", "coarse"]),
                       "min_n": random.choice([10, 15, 20, 25]),
                       "boost": round(random.uniform(0.02, 0.09), 3),
                       "invert": random.choice([False, False, True])}}


FAMILIES = [_rnd_streak, _rnd_markov, _rnd_freq, _rnd_gap,
            _rnd_sumctx, _rnd_momentum, _rnd_face, _rnd_cau]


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
    return ("mbs_%s_%s" % (k, bits)).replace(" ", "")


# ---------------------------------------------------------------- the DB ----

class MBSBrain:
    def __init__(self, path=None, history_path=None):
        self.path = path or DEFAULT_DB
        self.history_path = history_path_for(self.path, history_path)
        if (self.path != ":memory:" and self.history_path != ":memory:"
                and os.path.abspath(self.path) == os.path.abspath(self.history_path)):
            raise ValueError("Mini brain and history must use separate database files")
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        if self.history_path != ":memory:":
            os.makedirs(
                os.path.dirname(os.path.abspath(self.history_path)), exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            "ATTACH DATABASE ? AS history", (self.history_path,))
        self.conn.executescript(SCHEMA)
        self.conn.executescript(HISTORY_SCHEMA)
        self._migrate_legacy_history()
        self._migrate_total_outcomes()
        self.conn.commit()

    def _migrate_legacy_history(self):
        legacy = self.conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='rounds'"
        ).fetchone()
        if legacy:
            self.conn.execute(
                "INSERT OR IGNORE INTO history.rounds"
                " (round_no, session, tai, dice, total, seen_at)"
                " SELECT round_no, session, tai, dice, total, seen_at FROM main.rounds")
            self.conn.execute("DROP TABLE main.rounds")

        old_recorder = self.conn.execute(
            "SELECT 1 FROM history.sqlite_master"
            " WHERE type='table' AND name='mbs_rounds'"
        ).fetchone()
        if old_recorder:
            self.conn.execute(
                "INSERT OR IGNORE INTO history.rounds"
                " (round_no, session, tai, dice, total, seen_at)"
                " SELECT round_no, session, tai, COALESCE(dice, ''), total, seen_at"
                " FROM history.mbs_rounds")
            self.conn.execute("DROP TABLE history.mbs_rounds")

    def _migrate_total_outcomes(self):
        version = self._meta("external_history_total_outcome_rule")
        if version == "1":
            return
        self.conn.execute(
            "UPDATE history.rounds SET tai=CASE WHEN total > 10 THEN 1 ELSE 0 END"
            " WHERE total IS NOT NULL"
            " AND tai != CASE WHEN total > 10 THEN 1 ELSE 0 END")
        self._set_meta("external_history_total_outcome_rule", "1")

    # ------------------------------------------------------------ ingest ----
    def ingest(self, round_no, tai, session=None, dice=None, total=None):
        round_no = int(round_no)
        if round_no <= 0:
            return 0
        if dice and total is None:
            try:
                total = sum(int(c) for c in str(dice))
            except ValueError:
                total = None
        if total is not None:
            total = int(total)
            tai = total > 10
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO history.rounds"
            "(round_no, session, tai, dice, total, seen_at)"
            " VALUES (?,?,?,?,?,?)",
            (round_no, session, 1 if tai else 0,
             str(dice) if dice else "", total, time.time()))
        if session is not None:
            self.conn.execute(
                "UPDATE history.rounds SET session=? WHERE round_no=?",
                (int(session), round_no))
        row = self.conn.execute(
            "SELECT dice FROM history.rounds WHERE round_no=?",
            (round_no,)).fetchone()
        if row is not None and dice:
            self.conn.execute(
                "UPDATE history.rounds SET dice=?, total=?, tai=? WHERE round_no=?",
                (str(dice), total, 1 if tai else 0, round_no))
        self.conn.commit()
        return cur.rowcount

    def ingest_history(self, session, hist_bytes, last_dice=None):
        """Mini board history: bytes oldest->newest, 1 = TÀI.
        last_dice (3 digits) belongs to the round just finished (session-1)."""
        if isinstance(hist_bytes, str):
            hist_bytes = hist_bytes.encode()
        if not isinstance(hist_bytes, (bytes, bytearray)) or not hist_bytes:
            return 0
        hist = bytes(hist_bytes)
        sess = int(session or 0)
        n = len(hist)
        if not sess or not n:
            return 0
        added = 0
        for i, b in enumerate(hist):
            round_no = sess - n + i
            added += self.ingest(
                round_no, bool(b), session=round_no + 1)
        dice = str(last_dice or "")
        if len(dice) == 3 and all(face in "123456" for face in dice):
            total = sum(int(face) for face in dice)
            self.conn.execute(
                "UPDATE history.rounds SET dice=?, total=?, tai=? WHERE round_no=?",
                (dice, total, int(total > 10), sess - 1))
            self.conn.commit()
        return added

    # ----------------------------------------------------------- snapshot ---
    def feats(self, limit=2000):
        rows = self.conn.execute(
            "SELECT round_no, tai, dice, total"
            " FROM history.rounds ORDER BY round_no ASC"
        ).fetchall()
        if limit and len(rows) > limit:
            rows = rows[-int(limit):]
        out = []
        for r in rows:
            d = r["dice"] or ""
            digs = [int(c) for c in d] if len(d) == 3 and d.isdigit() else None
            total = r["total"]
            if total is None and digs:
                total = sum(digs)
            out.append({"round_no": r["round_no"], "tai": bool(r["tai"]),
                        "total": total, "digits": digs})
        return out

    def stats(self):
        r = self.conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(tai),0) t, MIN(round_no) f,"
            " MAX(round_no) l FROM history.rounds").fetchone()
        n, t = r["n"], r["t"]
        return {"board": "mbs", "db": self.path,
                "history_db": self.history_path, "rounds": n, "tai": t,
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
                "UPDATE strategies SET active=1, family=?, wf_acc=?, code=?, params=?,"
                " weight=?, generation=MAX(generation, ?), parent=?, updated_at=?"
                " WHERE name=?",
                (family, round(wf_acc, 4), code, json.dumps(params), weight,
                 generation, parent, now, name))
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
                "board": "mbs",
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
        res = {"board": "mbs", "target_round": int(target_round),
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
        """Score every pending prediction whose round already landed."""
        rows = self.conn.execute(
            "SELECT p.*, r.tai AS actual_tai FROM predictions p"
            " JOIN history.rounds r"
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


def _live_parent_specs(brain, min_live_n=10, limit=8):
    scored = []
    seen = set()
    for row in brain.strategies(active_only=True):
        if int(row["live_n"] or 0) < min_live_n:
            continue
        try:
            spec = json.loads(row["code"])
            if not isinstance(spec, dict) or not callable(compile_program(spec)):
                continue
            live_acc = float(row["live_acc"] or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not 0 <= live_acc <= 1:
            continue
        key = json.dumps(spec, sort_keys=True, separators=(",", ":"))
        if key in seen:
            continue
        seen.add(key)
        scored.append((live_acc, int(row["live_n"]), spec))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:limit]]


def evolve(brain, generations=10, population=40, min_samples=30, verbose=True):
    feats = brain.feats()
    if len(feats) < min_samples + 25:
        if verbose:
            print("[mbs evolve] skip: need >= %d rounds, have %d"
                  % (min_samples + 25, len(feats)))
        return []
    incubated = []
    incumbent = best_known(brain, feats)
    mutation_sources = _live_parent_specs(brain)
    if incumbent:
        incumbent_key = json.dumps(
            incumbent["spec"], sort_keys=True, separators=(",", ":"))
        source_keys = {
            json.dumps(spec, sort_keys=True, separators=(",", ":"))
            for spec in mutation_sources
        }
        if incumbent_key not in source_keys:
            mutation_sources.append(incumbent["spec"])
    for _ in range(generations):
        cands = []
        for _ in range(population):
            if mutation_sources and random.random() < 0.45:
                sources = mutation_sources
                if incumbent and incumbent["spec"] not in sources:
                    sources = mutation_sources + [incumbent["spec"]]
                cands.append(mutate(random.choice(sources)))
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
                print("[mbs gen %d] promoted %-58s acc=%.3f (n=%d)"
                      % (gen_no, name[:58], acc, n))
        brain.log_evolution(gen_no, len(cands), promoted,
                            incumbent["acc"] if incumbent else 0.0,
                            incumbent["name"] if incumbent else "",
                            "population=%d live_parents=%d"
                            % (population, len(mutation_sources)))
        if verbose:
            print("[mbs gen %d] evaluated=%d promoted=%d best=%.3f"
                  % (gen_no, len(cands), promoted,
                     incumbent["acc"] if incumbent else 0.0))
    brain.prune(40)
    return incubated


# ------------------------------------------------------------------- CLI ----

def main():
    ap = argparse.ArgumentParser(description="Tài Xỉu Mini brain cluster")
    ap.add_argument("--db", default=None)
    ap.add_argument("--history-db", default=None)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--evolve", action="store_true")
    ap.add_argument("--predict", action="store_true")
    ap.add_argument("--resolve", action="store_true")
    ap.add_argument("--generations", type=int, default=10)
    ap.add_argument("--population", type=int, default=40)
    ap.add_argument("--top", type=int, default=10)
    a = ap.parse_args()

    b = MBSBrain(a.db, a.history_db)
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
