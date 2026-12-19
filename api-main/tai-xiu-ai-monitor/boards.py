#!/usr/bin/env python3
"""boards.py — standalone Tài Xỉu Mini history recorder.

Boards
------
  mbs   Tài Xỉu Mini   route MBS1, push UPDATE_TAI_XIU_MINI
        fields: 24=GameSession, 17=GameState, 18=RemainTime,
                19=Dices(bytes[3]), 16=Histories(bytes, oldest->newest, 1=TÀI)
Mini history is stored in the `rounds` table read by `MBSBrain`, plus a
`board_state` row for live board status.
The recorder keeps a complete, deduplicated Mini history whether or not a
prediction was made.

Tables
------
rounds      (session, round_no unique)
board_state (board PRIMARY KEY, session, last_round, updated_at, note)

CLI — standalone recorder (no brain needed):

    python boards.py <user> <pass> --db brain.db --poll 3 --stop-after 600
"""
import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, ".pypackages")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    round_no  INTEGER PRIMARY KEY,
    session   INTEGER NOT NULL,
    tai       INTEGER NOT NULL,
    dice      TEXT DEFAULT '',
    total     INTEGER,
    seen_at   REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mbs_session ON rounds(session);

CREATE TABLE IF NOT EXISTS board_state (
    board       TEXT PRIMARY KEY,
    session     INTEGER,
    last_round  INTEGER,
    players     INTEGER,
    remain      INTEGER,
    game_state  INTEGER,
    jackpot     INTEGER,
    updated_at  REAL
);
"""


class BoardsDB:
    def __init__(self, path):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------- low level
    def _add(self, table, row):
        cols = ",".join(row.keys())
        ph = ",".join("?" * len(row))
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO %s (%s) VALUES (%s)" % (table, cols, ph),
            tuple(row.values()),
        )
        return cur.rowcount

    def _set_state(self, board, **kv):
        kv.update({"board": board, "updated_at": time.time()})
        old = self.conn.execute(
            "SELECT * FROM board_state WHERE board=?", (board,)
        ).fetchone()
        merged = dict(old) if old else {"board": board}
        merged.update(kv)
        cols = ",".join(merged.keys())
        ph = ",".join("?" * len(merged))
        self.conn.execute(
            "INSERT OR REPLACE INTO board_state (%s) VALUES (%s)" % (cols, ph),
            tuple(merged.values()),
        )
        self.conn.commit()

    # ------------------------------------------------------------------ MBS
    @staticmethod
    def decode_mbs(m):
        """Decode a flat MBS1 / UPDATE_TAI_XIU_MINI frame.  Field numbers are
        strings (from msgpack) or ints; we normalise them to ints."""
        f = {(int(k) if str(k).lstrip("-").isdigit() else k): v for k, v in m.items()}

        def g(n, d=None):
            return f.get(n, f.get(str(n), d))

        return {
            "session": int(g(24, 0) or 0),
            "game_state": int(g(17, 0) or 0),
            "remain": int(g(18)) if g(18) is not None else None,
            "dices": g(19),
            "history": g(16),
            "jackpot": int(g(30, 0) or 0),
            "players": None,
        }

    def sync_mbs(self, m):
        """Persist the MBS history bytes.  Returns number of new rounds."""
        d = self.decode_mbs(m)
        hist = d["history"]
        if isinstance(hist, str):
            hist = hist.encode()
        if not isinstance(hist, (bytes, bytearray)) or not hist:
            self._set_state("mbs", session=d["session"], remain=d["remain"],
                            game_state=d["game_state"], jackpot=d["jackpot"])
            return 0
        hist = bytes(hist)
        sess = d["session"]
        n = len(hist)
        added = 0
        # bytes are oldest -> newest; newest entry = the round just finished
        for i, b in enumerate(hist):
            round_no = sess - n + i
            if round_no <= 0:
                continue
            added += self._add("rounds", {
                "session": round_no + 1,
                "round_no": round_no,
                "tai": 1 if b else 0,
                "dice": "",
                "total": None,
                "seen_at": time.time(),
            })
        self._set_state("mbs", session=sess, last_round=sess - 1,
                        remain=d["remain"], game_state=d["game_state"],
                        jackpot=d["jackpot"])
        return added

    def sync_mbs_dice(self, m, round_no):
        """When MBS shows the finished dice (field 19) for a round we already
        have from history, attach the 3 dice digits to that row."""
        d = self.decode_mbs(m)
        dz = d["dices"]
        if not isinstance(dz, (bytes, bytearray)) or len(dz) != 3:
            return 0
        if any(int(x) == 0 for x in dz):
            return 0
        dice = "".join(str(int(x)) for x in dz)
        total = sum(int(x) for x in dz)
        cur = self.conn.execute(
            "UPDATE rounds SET dice=?, total=?, tai=?"
            " WHERE round_no=? AND (dice IS NULL OR dice='')",
            (dice, total, int(total > 10), int(round_no)),
        )
        self.conn.commit()
        return cur.rowcount

    # ---------------------------------------------------------------- queries
    def stats(self):
        r = self.conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(tai),0) tai,"
            " MAX(round_no) last, MIN(round_no) first FROM rounds"
        ).fetchone()
        n, t = r["n"], r["tai"]
        st = self.conn.execute(
            "SELECT * FROM board_state WHERE board='mbs'"
        ).fetchone()
        return {
            "board": "mbs",
            "rounds": n,
            "tai": t,
            "xiu": n - t,
            "tai_pct": round(100.0 * t / n, 2) if n else 0.0,
            "first_round": r["first"],
            "last_round": r["last"],
            "session": st["session"] if st else None,
            "players": st["players"] if st else None,
            "remain": st["remain"] if st else None,
            "game_state": st["game_state"] if st else None,
            "jackpot": st["jackpot"] if st else None,
            "updated_at": st["updated_at"] if st else None,
        }

    def load(self, limit=100):
        rows = self.conn.execute(
            "SELECT * FROM rounds ORDER BY round_no DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


# ------------------------------------------------------------------ live poller
async def poll_boards(db_path, user, pwd, poll=3.0, stop_after=0.0, verbose=True):
    """Log in and keep Mini history in sync until stop_after seconds."""
    import websockets
    from wmapi import Client, HOST

    bdb = BoardsDB(db_path)
    t0 = time.time()
    try:
        async with websockets.connect(HOST, max_size=80 << 20, ping_interval=None,
                                      open_timeout=20) as ws:
            c = Client(ws)
            rd = asyncio.create_task(c.reader())
            await asyncio.sleep(0.8)
            ok, res = await c.login(user, pwd)
            if verbose:
                print("[login]", "ok" if ok else res, flush=True)
            if not ok:
                return 1

            while True:
                mbs, error = await c.mbs1()
                n_mbs = bdb.sync_mbs(mbs) if mbs and not error else 0

                if verbose and n_mbs:
                    stats = bdb.stats()
                    print("t=%5.1f  MBS +%d (sess=%s last=%s %d kỳ %.1f%% TÀI)"
                          % (time.time() - t0, n_mbs, stats["session"],
                             stats["last_round"], stats["rounds"],
                             stats["tai_pct"]), flush=True)

                if stop_after and time.time() - t0 >= stop_after:
                    break
                await asyncio.sleep(poll)
            rd.cancel()
    finally:
        bdb.close()
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("password")
    ap.add_argument("--db", default=os.environ.get("MBS_HISTORY_DB", "mbs_history.db"))
    ap.add_argument("--poll", type=float, default=3.0)
    ap.add_argument("--stop-after", type=float, default=0.0)
    ap.add_argument("--stats", action="store_true", help="print stats only, no login")
    a = ap.parse_args()

    if a.stats:
        b = BoardsDB(a.db)
        print(json.dumps(b.stats(), ensure_ascii=False, indent=2))
        b.close()
        return
    try:
        sys.exit(asyncio.run(poll_boards(a.db, a.username, a.password,
                                         poll=a.poll, stop_after=a.stop_after)))
    except KeyboardInterrupt:
        print("\n[stop] bye")


if __name__ == "__main__":
    main()
