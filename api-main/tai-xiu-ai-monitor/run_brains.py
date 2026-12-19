#!/usr/bin/env python3
"""run_brains.py — live loop for the TÀI XỈU MINI board.

The Mini brain and its history live in one SQLite file.

Usage:
  python run_brains.py <user> <pass> [--poll 4] [--evolve-every 50]
                       [--generations 3] [--population 30] [--stop-after 0]
                       [--mbs-db mbs_brain.db] [--history-db mbs_history.db]
  python run_brains.py --offline            # no network, just resolve+evolve+report
"""
import argparse
import asyncio
import os
import sys
import time

sys.path.insert(0, ".pypackages")

import mbs_brain


# --------------------------------------------------------------- board glue ---

class Board:
    """One board = one db file + one brain instance."""

    def __init__(self, name, brain, label):
        self.name = name
        self.brain = brain
        self.label = label
        self.seen_session = None
        self.rounds_since_evolve = 0
        self.last_pred_round = None

    # -- Mini bridge --------------------------------------------------------
    def refresh_bridge(self):
        """Cập nhật file cầu từ lịch sử Mini."""
        try:
            import mbs_bridge
            return mbs_bridge.refresh(self.brain.history_path)
        except Exception as e:  # cầu là lớp phụ trợ, không được làm chết vòng live
            print("[%s] bridge warn: %s" % (self.name, e), flush=True)
            return None

    # -- Mini history -------------------------------------------------------
    def sync_mbs(self, st):
        sess = int(st.get("session") or 0)
        hist = st.get("history")
        dice = st.get("dices")
        last_dice = None
        if isinstance(dice, (bytes, bytearray)) and len(dice) == 3:
            if all(int(x) for x in dice):
                last_dice = "".join(str(int(x)) for x in dice)
        added = self.brain.ingest_history(sess, hist, last_dice=last_dice)
        self.seen_session = sess
        return added

    # -- per-round cycle ----------------------------------------------------
    def tick(self, target_round, verbose=True):
        resolved = self.brain.resolve()
        self.refresh_bridge()
        res = None
        if target_round and target_round != self.last_pred_round:
            res = self.brain.make_prediction(target_round=target_round)
            if res:
                self.last_pred_round = target_round
        if verbose:
            st = self.brain.stats()
            ps = self.brain.prediction_stats()
            line = "[%s] %d kỳ (%.1f%% TÀI) | dự đoán %d/%d=%.1f%%" % (
                self.name, st.get("rounds", 0), st.get("tai_pct", 0.0),
                ps.get("hits", 0), ps.get("scored", 0), ps.get("acc", 0.0))
            if resolved:
                line += " | vừa chấm %d" % resolved
            if res:
                line += " | -> kỳ %s: %s (tin cậy %s)" % (
                    res["target_round"], res["pick"], res["conf"])
            print(line, flush=True)
        return res


# ------------------------------------------------------------------- offline ---

def offline(args):
    mb = mbs_brain.MBSBrain(args.mbs_db, args.history_db)
    m = Board("MBS", mb, "TÀI XỈU MINI")
    try:
        st = m.brain.stats()
        target = st.get("last_round")
        if target:
            target = int(target) + 1
        m.refresh_bridge()
        m.tick(target)
        if args.evolve_every:
            mbs_brain.evolve(m.brain, 1, args.population,
                             min_samples=24, verbose=True)
            m.tick(target)
    finally:
        mb.close()
    return 0


# ---------------------------------------------------------------------- live ---

async def live(args):
    import websockets
    from wmapi import Client, HOST
    from boards import BoardsDB  # only for decode_mbs(), no db needed

    mb = mbs_brain.MBSBrain(args.mbs_db, args.history_db)
    m = Board("MBS", mb, "TÀI XỈU MINI")

    dec = BoardsDB.decode_mbs

    t0 = time.time()
    try:
        async with websockets.connect(HOST, max_size=80 << 20, ping_interval=None,
                                      open_timeout=20) as ws:
            c = Client(ws)
            rd = asyncio.create_task(c.reader())
            await asyncio.sleep(0.8)
            ok, res = await c.login(args.user, args.password)
            print("[login]", "ok" if ok else res, flush=True)
            if not ok:
                rd.cancel()
                return 1

            while True:
                mbs, error = await c.mbs1()
                if mbs and not error:
                    added = m.sync_mbs(dec(mbs))
                    if added:
                        print("t=%5.1f  MBS +%d" % (time.time() - t0, added),
                              flush=True)
                        st = m.brain.stats()
                        last = st.get("last_round")
                        if last:
                            m.tick(int(last) + 1)
                        m.rounds_since_evolve += added
                        if (args.evolve_every
                                and m.rounds_since_evolve >= args.evolve_every):
                            m.rounds_since_evolve = 0
                            print("[MBS] tiến hoá trên lịch sử Mini...", flush=True)
                            mbs_brain.evolve(mb, args.generations, args.population,
                                             min_samples=24)
                elif error:
                    print("[MBS] poll warn: %s" % error, flush=True)
                    if error == "timeout":
                        raise ConnectionError("MBS response timed out; reconnecting")

                if args.stop_after and time.time() - t0 >= args.stop_after:
                    break
                await asyncio.sleep(args.poll)
            rd.cancel()
    finally:
        mb.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description="Tài Xỉu Mini brain runner")
    ap.add_argument("user", nargs="?", default=os.environ.get("WM_USER"))
    ap.add_argument("password", nargs="?", default=os.environ.get("WM_PASS"))
    ap.add_argument("--mbs-db", default=os.environ.get("MBS_BRAIN_DB", "mbs_brain.db"))
    ap.add_argument("--history-db", default=os.environ.get("MBS_HISTORY_DB"))
    ap.add_argument("--poll", type=float, default=4.0)
    ap.add_argument("--stop-after", type=float, default=0.0)
    ap.add_argument("--evolve-every", type=int, default=50)
    ap.add_argument("--generations", type=int, default=3)
    ap.add_argument("--population", type=int, default=30)
    ap.add_argument("--offline", action="store_true")
    a = ap.parse_args()

    if a.offline:
        return offline(a)
    if not a.user or not a.password:
        ap.error("need username password (or --offline)")
    return asyncio.run(live(a))


if __name__ == "__main__":
    sys.exit(main() or 0)
