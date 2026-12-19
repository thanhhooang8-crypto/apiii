#!/usr/bin/env python3
"""bot.py — the live loop that ties everything together.

    UDT1/ATH1/ATH2 login -> TXL state poll
      -> sync every new round into SQLite (brain_db)
      -> resolve old predictions
      -> predict the next round (brain_predict)
      -> every N rounds run the evolution lab (brain_evolve)

Usage:
  python bot.py <username> <password> [--poll 4] [--evolve-every 50]
                [--max-rounds 0] [--db brain.db] [--quiet]
"""
import argparse
import asyncio
import json
import sys
import time

sys.path.insert(0, ".pypackages")

import websockets

from wmapi import Client, HOST
from brain_db import BrainDB
from brain_predict import Brain, format_report
from brain_evolve import evolve


def parse_history(entries):
    """TXL history: list of "<3 dice><2 secondDice>" strings or ints."""
    out = []
    for e in entries or []:
        s = str(e)
        if len(s) < 5:
            continue
        d3, d2 = s[:3], s[3:5]
        try:
            total = sum(int(c) for c in d3)
        except ValueError:
            continue
        out.append({"raw": s, "dice": d3, "second": d2,
                    "total": total, "tai": total > 10})
    return out


def round_numbers(st):
    """Derive ordered round numbers for the TXL history.

    TXL gives `session` (current) and `history` (oldest..newest, length N).
    We assume the newest entry is the round just finished (session-1).
    """
    hist = st.get("history") or []
    session = int(st.get("session") or 0)
    n = len(hist)
    return list(range(session - n, session))


async def sync_rounds(db, st, verbose=True):
    """Insert any new rounds from a TXL state snapshot. Returns count added."""
    hist = parse_history(st.get("history"))
    nums = round_numbers(st)
    if len(hist) != len(nums) or not hist:
        return 0
    added = 0
    for num, h in zip(nums, hist):
        added += db.add_round(
            session=int(st.get("session") or 0), round_no=num,
            raw=h["raw"], dice=h["dice"], second=h["second"],
            total=h["total"], tai=h["tai"])
    if added and verbose:
        print("[sync] +%d rounds  total=%d" % (added, db.round_stats()["rounds"]))
    return added


async def run(a):
    db = BrainDB(a.db) if a.db else BrainDB()
    brain = Brain(db)
    print("brain db:", db.path)
    print("rounds known:", db.round_stats())

    async with websockets.connect(HOST, max_size=80 << 20, ping_interval=None,
                                  open_timeout=20) as ws:
        c = Client(ws)
        rd = asyncio.create_task(c.reader())
        await asyncio.sleep(0.8)

        ok, res = await c.login(a.username, a.password)
        if not ok:
            print("[!] login:", res)
            rd.cancel()
            db.close()
            return 1
        print("[ok] logged in, session:", str(res)[:120])

        st, err = await c.txl(0)
        if err:
            print("[!] TXL:", err)
            rd.cancel()
            db.close()
            return 1

        await sync_rounds(db, st)
        # Resolve any predictions whose round is now known.
        for r in brain.resolve_pending():
            print("[resolve] round %s: %s" % (r["target_round"],
                                              "✔" if r["correct"] else "✘"))

        last_session = st.get("session")
        print("[state] session=%s  remain=%sms  players=%s  state=%s" % (
            last_session, (st.get("data") or {}).get("remain"),
            st.get("numberOfPlayer"), (st.get("data") or {}).get("gameState")))
        rounds_seen = 0
        rounds_new_total = 0
        pred_for = None
        t0 = time.time()

        while True:
            await asyncio.sleep(a.poll)
            st, err = await c.txl(0)
            if err:
                if not a.quiet:
                    print("[warn] TXL:", err)
                continue

            added = await sync_rounds(db, st, verbose=False)
            if added:
                rounds_seen += added
                rounds_new_total += added
                print("[round] +%d  session=%s  last=%s  rounds_in_db=%d"
                      % (added, st.get("session"),
                         (st.get("history") or ["?"])[-1],
                         db.round_stats()["rounds"]))

            # Resolve predictions that just became known.
            for r in brain.resolve_pending():
                print("[resolve] round %s -> %s"
                      % (r["target_round"], "✔ đúng" if r["correct"] else "✘ sai"))

            # Predict the *next* round once per session.
            cur_session = int(st.get("session") or 0)
            if cur_session and (cur_session != last_session or pred_for is None):
                last_session = cur_session
                target = cur_session + 1 if db.get_round(cur_session) else cur_session
                if not db.has_prediction(target):
                    res = brain.make_and_store_prediction(
                        target_round=target, session=target)
                    pred_for = target
                    data = st.get("data") or {}
                    print("=" * 62)
                    print("kỳ #%s | dice=%s+%s | players=%s | state=%s"
                          % (target, data.get("dice"),
                             data.get("secondDice"), st.get("numberOfPlayer"),
                             data.get("gameState")))
                    print(format_report(res))

            # Every N new rounds, let the lab try to improve the pool.
            if a.evolve_every and rounds_seen >= a.evolve_every:
                rounds_seen = 0
                print("[lab] running %d generations..." % a.generations)
                evolve(db, generations=a.generations, population=a.population,
                       verbose=not a.quiet)
                brain._cache = None

            if not a.quiet:
                d = st.get("data") or {}
                print("[tick] session=%s remain=%sms state=%s rounds=%d"
                      % (cur_session, d.get("remain"), d.get("gameState"),
                         db.round_stats()["rounds"]))

            if a.max_rounds and rounds_new_total >= a.max_rounds:
                print("[stop] max-rounds reached (%d new rounds)" % rounds_new_total)
                break
            if a.stop_after and time.time() - t0 > a.stop_after:
                break

        rd.cancel()
        db.close()
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("password")
    ap.add_argument("--poll", type=float, default=4.0)
    ap.add_argument("--evolve-every", type=int, default=50,
                    help="new rounds between evolution runs (0 = off)")
    ap.add_argument("--generations", type=int, default=3)
    ap.add_argument("--population", type=int, default=30)
    ap.add_argument("--max-rounds", type=int, default=0)
    ap.add_argument("--stop-after", type=float, default=0, help="seconds")
    ap.add_argument("--db", default=None)
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    try:
        sys.exit(asyncio.run(run(a)))
    except KeyboardInterrupt:
        print("\n[stop] bye")


if __name__ == "__main__":
    main()
