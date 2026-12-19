#!/usr/bin/env python3
"""predict.py - WinMacao Tài Xỉu predictor built on top of wmapi.Client.

Pulls TXL state (history = "<3 dice digits><2 secondDice digits>"), backtests
several micro-strategies over that history and votes for the next round.

Usage:
  python predict.py <username> <password> [--rounds 5] [--interval 5]
                    [--no-live] [--min-conf 0.55]
"""
import argparse
import asyncio
import json
import sys
import time

sys.path.insert(0, ".pypackages")
import websockets
from wmapi import Client, HOST, j


def parse_history(hist):
    """['15626', ...] -> [{'dice': '156', 'sum': 12, 'tai': True, 'second': '26'}]"""
    out = []
    for e in hist or []:
        s = str(e)
        if len(s) < 5:
            continue
        d3, d2 = s[:3], s[3:5]
        t = sum(int(c) for c in d3)
        out.append({"raw": s, "dice": d3, "sum": t, "tai": t > 10, "second": d2})
    return out


# ---------- strategy bank ----------
# each strategy: fn(seq) -> {'T','X'} ; seq is list of bool (True = tài), oldest..newest
def st_markov1(seq):
    st = {s: [0, 0] for s in (True, False)}
    for a, b in zip(seq, seq[1:]):
        st[a][0 if b else 1] += 1
    a, x = st[seq[-1]]
    if a == x == 0:
        return True, 0.5
    guess = a >= x
    return guess, max(a, x) / (a + x)


def st_markov2(seq):
    if len(seq) < 6:
        return True, 0.5
    ctx = (seq[-2], seq[-1])
    hits = [b for a, b in zip(seq, seq[1:]) if (a[0], a[1]) == ctx] if False else []
    pairs = [(seq[i], seq[i + 1], seq[i + 2]) for i in range(len(seq) - 2)]
    hits = [c for a, b, c in pairs if (a, b) == ctx]
    if not hits:
        return st_markov1(seq)
    t = sum(hits)
    p = t / len(hits)
    return p >= 0.5, max(p, 1 - p)


def st_freq(seq, n=20):
    tail = seq[-n:]
    t = sum(tail)
    p = t / len(tail)
    smooth = (t + 1) / (len(tail) + 2)
    return smooth >= 0.5, max(smooth, 1 - smooth)


def st_anti_streak(seq):
    tail = seq[-6:]
    run = 1
    for i in range(len(tail) - 1, 0, -1):
        if tail[i] == tail[i - 1]:
            run += 1
        else:
            break
    if run >= 3:
        return not tail[-1], min(0.5 + 0.08 * (run - 2), 0.72)
    return st_markov1(seq)


def st_follow_streak(seq):
    tail = seq[-6:]
    run = 1
    for i in range(len(tail) - 1, 0, -1):
        if tail[i] == tail[i - 1]:
            run += 1
        else:
            break
    if run >= 2:
        return tail[-1], min(0.5 + 0.06 * (run - 1), 0.68)
    return tail[-1], 0.5


def st_parity_bias(seq):
    # sum parity: tài-chan/basically even-sum tends to follow... fallback markov
    return st_markov1(seq)


STRATS = [
    ("markov1", st_markov1, 1.0),
    ("markov2", st_markov2, 1.2),
    ("freq20", st_freq, 0.9),
    ("anti-streak", st_anti_streak, 1.1),
    ("follow-streak", st_follow_streak, 0.9),
]


def backtest(seq, fn, warmup=10):
    win = tot = 0
    for i in range(warmup, len(seq) - 1):
        hist = seq[: i + 1]
        g, _ = fn(hist)
        ok = g == seq[i + 1]
        win += ok
        tot += 1
    return (win / tot if tot else 0.5), tot


def ensemble_seq(hist):
    """Binary picks over history for walk-forward scoring."""
    seq = [h["tai"] for h in hist]
    return seq


def raw_votes(hist):
    """Vote tally without any walk-forward check (safe to call recursively)."""
    seq = [h["tai"] for h in hist]
    votes, table = [], []
    for name, fn, w in STRATS:
        g, conf = fn(seq)
        acc, n = backtest(seq, fn)
        ww = w * (0.5 + 0.5 * conf) * (0.5 + acc)
        votes.append((g, ww))
        table.append({"name": name, "pick": "TÀI" if g else "XỈU",
                      "conf": round(conf, 3), "backtest_acc": round(acc, 3),
                      "samples": n, "weight": round(ww, 3)})
    t_w = sum(w for g, w in votes if g)
    x_w = sum(w for g, w in votes if not g)
    total = t_w + x_w
    p_tai = t_w / total if total else 0.5
    return p_tai, table


def walk_forward(hist, warmup=20):
    """Score the *whole ensemble* out-of-sample: predict each round using only
    the rounds before it. Uses raw_votes -> no recursion."""
    win = tot = 0
    streak = cur = 0
    for i in range(warmup, len(hist) - 1):
        p, _ = raw_votes(hist[: i + 1])
        ok = (p >= 0.5) == hist[i + 1]["tai"]
        win += ok
        tot += 1
        cur = cur + 1 if ok else 0
        streak = max(streak, cur)
    return (win / tot if tot else 0.5), tot, streak


def predict(hist, n_vote=None):
    p_tai, table = raw_votes(hist)
    pick = p_tai >= 0.5
    # Honest confidence: how often this exact pick logic actually hit in the past.
    acc, n, _ = walk_forward(hist)
    base = max(p_tai, 1 - p_tai)
    edge = acc - 0.5
    shr = n / (n + 30.0)          # trust grows with sample size
    # Never claim more than the walk-forward result supports.
    conf = 0.5 + 0.20 * (base - 0.5) * shr + max(0.0, edge) * shr
    conf = max(0.5, min(conf, 0.85))
    return {
        "pick": "TÀI" if pick else "XỈU",
        "prob": round(conf, 3),
        "p_tai": round(p_tai, 3),
        "wf_acc": round(acc, 3),
        "wf_n": n,
        "edge": round(edge, 3),
        "strategies": table,
    }


def stats(hist):
    seq = [h["tai"] for h in hist]
    n = len(seq)
    tail = seq[-30:]
    runs, c = [], 1
    for i in range(1, len(seq)):
        if seq[i] == seq[i - 1]:
            c += 1
        else:
            runs.append(c)
            c = 1
    runs.append(c)
    cur_run = 1
    for i in range(len(seq) - 1, 0, -1):
        if seq[i] == seq[i - 1]:
            cur_run += 1
        else:
            break
    tr = {"TT": 0, "TX": 0, "XT": 0, "XX": 0}
    for a, b in zip(seq, seq[1:]):
        tr[("T" if a else "X") + ("T" if b else "X")] += 1
    return {
        "n": n,
        "tai": sum(seq), "xiu": n - sum(seq),
        "tai_pct": round(100 * sum(seq) / n, 1) if n else 0,
        "last30_tai_pct": round(100 * sum(tail) / len(tail), 1) if tail else 0,
        "max_streak": max(runs) if runs else 0,
        "current_streak": ("TÀI " if seq[-1] else "XỈU ") + str(cur_run) if seq else "-",
        "transitions": tr,
        "last8": "".join("T" if b else "X" for b in seq[-8:]),
    }


def fmt_block(st, res):
    lines = []
    lines.append("  Lịch sử: %s  (TÀI %d / XỈU %d = %.1f%% TÀI, 30 kỳ gần: %.1f%%)"
                 % (st["last8"], st["tai"], st["xiu"], st["tai_pct"], st["last30_tai_pct"]))
    lines.append("  Chuỗi hiện tại: %s | chuỗi dài nhất: %d"
                 % (st["current_streak"], st["max_streak"]))
    lines.append("  Chuyển tiếp: %s" % json.dumps(st["transitions"]))
    lines.append("  >>> DỰ ĐOÁN: %s  (tin cậy %.0f%% | P(TÀI)=%.2f)"
                 % (res["pick"], 100 * res["prob"], res["p_tai"]))
    lines.append("  Kiểm chứng walk-forward: %.1f%% trên %d kỳ (%+.1f%% so với đoán bừa)"
                 % (100 * res["wf_acc"], res["wf_n"], 100 * res["edge"]))
    if res["wf_acc"] <= 0.53:
        lines.append("  !!! Cảnh báo: chưa tìm thấy lợi thế thống kê — đây là công cụ thống kê, không phải máy in tiền.")
    for s in res["strategies"]:
        lines.append("     - %-13s %-5s conf=%.2f  backtest=%.1f%% (%d kỳ) w=%.2f"
                     % (s["name"], s["pick"], s["conf"], 100 * s["backtest_acc"],
                        s["samples"], s["weight"]))
    return "\n".join(lines)


async def run(a):
    async with websockets.connect(HOST, max_size=80 << 20, ping_interval=None,
                                  open_timeout=20) as ws:
        c = Client(ws)
        rd = asyncio.create_task(c.reader())
        await asyncio.sleep(0.8)
        ok, res = await c.login(a.username, a.password)
        if not ok:
            print("[!] login:", res)
            rd.cancel()
            return 1

        for rnd in range(a.rounds):
            st, err = await c.txl(0)
            if err:
                print("TXL err:", err)
                break
            data = st.get("data") or {}
            hist = parse_history(st.get("history"))
            if not hist:
                print("no history")
                break
            print("=" * 62)
            print("#%d  session=%s  players=%s  gameState=%s  dice=%s+%s"
                  % (rnd + 1, st.get("session"), st.get("numberOfPlayer"),
                     data.get("gameState"), data.get("dice"), data.get("secondDice")))
            print(fmt_block(stats(hist), predict(hist)))
            if a.no_live or rnd == a.rounds - 1:
                break
            # wait for next round push / poll faster than interval
            t0 = time.time()
            while time.time() - t0 < a.interval:
                await asyncio.sleep(0.25)
        rd.cancel()
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("password")
    ap.add_argument("--rounds", type=int, default=1, help="number of predictions to take")
    ap.add_argument("--interval", type=float, default=5, help="seconds between predictions")
    ap.add_argument("--no-live", action="store_true", help="single shot")
    a = ap.parse_args()
    try:
        sys.exit(asyncio.run(run(a)))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
