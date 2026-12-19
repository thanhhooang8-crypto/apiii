#!/usr/bin/env python3
"""brain_db.py — long-term SQLite memory for the prediction system.

Tables
------
rounds      every Tài Xỉu result ever seen (deduped by round_no)
predictions every forecast + its outcome (resolved later)
strategies  the strategy registry (code, params, weight, hits/misses, generation)
evolution   log of every lab generation
meta        kv scratch space

The file is plain SQLite: copy it, back it up, ship it.  Set WM_DB to override.
"""
import json
import os
import sqlite3
import time

DB_PATH = os.environ.get(
    "WM_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "brain.db")
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    session   INTEGER NOT NULL,
    round_no  INTEGER NOT NULL UNIQUE,
    raw       TEXT    NOT NULL,
    dice      TEXT,
    second    TEXT,
    total     INTEGER,
    tai       INTEGER NOT NULL,
    seen_at   REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rounds_no ON rounds(round_no);

CREATE TABLE IF NOT EXISTS predictions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    made_at      REAL NOT NULL,
    session      INTEGER,
    target_round INTEGER NOT NULL,
    pick         INTEGER NOT NULL,
    prob         REAL    NOT NULL,
    p_tai        REAL    NOT NULL,
    wf_acc       REAL,
    detail       TEXT,
    resolved     INTEGER DEFAULT 0,
    actual       INTEGER,
    correct      INTEGER,
    resolved_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_pred_target ON predictions(target_round);

CREATE TABLE IF NOT EXISTS strategies (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT UNIQUE NOT NULL,
    family     TEXT,
    code       TEXT    NOT NULL,
    params     TEXT    NOT NULL DEFAULT '{}',
    weight     REAL    NOT NULL DEFAULT 1.0,
    hits       INTEGER NOT NULL DEFAULT 0,
    misses     INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0,
    parent     TEXT,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS evolution (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    generation   INTEGER NOT NULL,
    evaluated    INTEGER NOT NULL,
    promoted     INTEGER NOT NULL,
    best_acc     REAL,
    best_name    TEXT,
    note         TEXT,
    ts           REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class BrainDB:
    def __init__(self, path=DB_PATH):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------------ rounds
    def add_round(self, session, round_no, raw, dice, second, total, tai):
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO rounds"
            " (session, round_no, raw, dice, second, total, tai, seen_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (int(session), int(round_no), str(raw), dice, second, int(total),
             int(bool(tai)), time.time()),
        )
        self.conn.commit()
        return cur.rowcount

    def get_round(self, round_no):
        r = self.conn.execute(
            "SELECT * FROM rounds WHERE round_no=?", (int(round_no),)
        ).fetchone()
        return dict(r) if r else None

    def load_rounds(self, limit=500):
        rows = self.conn.execute(
            "SELECT * FROM rounds ORDER BY round_no DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def round_stats(self):
        r = self.conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(tai),0) tai FROM rounds"
        ).fetchone()
        n, t = r["n"], r["tai"]
        return {"rounds": n, "tai": t, "xiu": n - t,
                "tai_pct": round(100.0 * t / n, 2) if n else 0.0}

    # ------------------------------------------------------------- predictions
    def add_prediction(self, session, target_round, pick, prob, p_tai, wf_acc, detail):
        cur = self.conn.execute(
            "INSERT INTO predictions"
            " (made_at, session, target_round, pick, prob, p_tai, wf_acc, detail)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), session, int(target_round), int(bool(pick)), float(prob),
             float(p_tai), wf_acc,
             json.dumps(detail, ensure_ascii=False, default=str)),
        )
        self.conn.commit()
        return cur.lastrowid

    def has_prediction(self, target_round):
        r = self.conn.execute(
            "SELECT 1 FROM predictions WHERE target_round=?", (int(target_round),)
        ).fetchone()
        return bool(r)

    def unresolved_predictions(self):
        rows = self.conn.execute(
            "SELECT * FROM predictions WHERE resolved=0 ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_resolved(self, pid, actual, correct):
        self.conn.execute(
            "UPDATE predictions SET resolved=1, actual=?, correct=?, resolved_at=?"
            " WHERE id=?",
            (int(bool(actual)), int(bool(correct)), time.time(), int(pid)),
        )
        self.conn.commit()

    def prediction_stats(self, recent=200):
        rows = self.conn.execute(
            "SELECT correct FROM predictions WHERE resolved=1 ORDER BY id DESC LIMIT ?",
            (int(recent),),
        ).fetchall()
        if not rows:
            return {"n": 0, "hit": 0, "acc": 0.0}
        hit = sum(r["correct"] for r in rows)
        return {"n": len(rows), "hit": hit, "acc": round(100.0 * hit / len(rows), 2)}

    # -------------------------------------------------------------- strategies
    def strategies(self):
        rows = self.conn.execute("SELECT * FROM strategies ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def upsert_strategy(self, name, family, code, params, weight=1.0,
                        generation=0, parent=None, active=1):
        now = time.time()
        row = self.conn.execute(
            "SELECT id FROM strategies WHERE name=?", (name,)
        ).fetchone()
        if row:
            self.conn.execute(
                "UPDATE strategies SET family=?, code=?, params=?, weight=?,"
                " generation=?, parent=?, active=?, updated_at=? WHERE id=?",
                (family, code, json.dumps(params), float(weight), int(generation),
                 parent, int(active), now, row["id"]),
            )
        else:
            self.conn.execute(
                "INSERT INTO strategies"
                " (name, family, code, params, weight, generation, parent, active,"
                "  created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (name, family, code, json.dumps(params), float(weight), int(generation),
                 parent, int(active), now, now),
            )
        self.conn.commit()

    def update_strategy_stats(self, name, hit):
        self.conn.execute(
            "UPDATE strategies SET hits=hits+?, misses=misses+?, updated_at=?"
            " WHERE name=?",
            (1 if hit else 0, 0 if hit else 1, time.time(), name),
        )
        self.conn.commit()

    def set_strategy_active(self, name, active):
        self.conn.execute(
            "UPDATE strategies SET active=?, updated_at=? WHERE name=?",
            (int(bool(active)), time.time(), name),
        )
        self.conn.commit()

    def set_strategy_weight(self, name, weight):
        self.conn.execute(
            "UPDATE strategies SET weight=?, updated_at=? WHERE name=?",
            (float(weight), time.time(), name),
        )
        self.conn.commit()

    def strategy_names(self):
        return [r["name"] for r in self.conn.execute("SELECT name FROM strategies")]

    # --------------------------------------------------------------- evolution
    def log_evolution(self, generation, evaluated, promoted, best_acc, best_name, note=""):
        self.conn.execute(
            "INSERT INTO evolution (generation, evaluated, promoted, best_acc, best_name,"
            " note, ts) VALUES (?,?,?,?,?,?,?)",
            (int(generation), int(evaluated), int(promoted), best_acc, best_name,
             note, time.time()),
        )
        self.conn.commit()

    def evolution_log(self, limit=20):
        rows = self.conn.execute(
            "SELECT * FROM evolution ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    def bump_generation(self):
        r = self.conn.execute("SELECT value FROM meta WHERE key='generation'").fetchone()
        gen = int(r["value"]) + 1 if r else 1
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('generation', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(gen),)
        )
        self.conn.commit()
        return gen

    def get_generation(self):
        r = self.conn.execute("SELECT value FROM meta WHERE key='generation'").fetchone()
        return int(r["value"]) if r else 0

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    db = BrainDB()
    print("db:", db.path)
    print("rounds:", db.round_stats())
    print("predictions:", db.prediction_stats())
    print("strategies:", len(db.strategies()), "generation:", db.get_generation())
    db.close()
