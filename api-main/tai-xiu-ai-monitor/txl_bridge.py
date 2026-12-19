#!/usr/bin/env python3
"""txl_bridge.py — "file cầu" riêng của bàn TX SHA.

Độc lập hoàn toàn với file cầu của TÀI XỈU MINI (mbs_bridge.py): dữ liệu lấy từ
txl_brain.db và các trạng thái cầu dùng riêng những thứ chỉ SHA mới có:

  * second   : 2 mặt xúc xắc phụ (2 chữ số cuối của mã 5 số) -> dòng tín hiệu riêng
  * band     : tổng 3 mặt rơi vào dải nào (thấp / giữa / cao)
  * double   : kỳ trước ra 3 mặt giống nhau (bệt mặt)  -> xu hướng kỳ sau
  * alt      : cầu chuyền 1-2-1-2
  * bet      : bệt TÀI/XỈU

Trạng thái cầu:
  fine   = r{độ dài bệt 1..5}{s/d}{sec}{band}
  coarse = {bias}{b/a/n}{sec}

Bộ não (txl_brain.py) đọc bảng này qua họ thuật toán `cau`.

CLI:
  python txl_bridge.py --db txl_brain.db --update --stats
  python txl_bridge.py --db txl_brain.db --look
"""
import argparse
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, ".pypackages")

DEFAULT_DB = os.environ.get("TXL_BRAIN_DB", "txl_brain.db")
DEFAULT_STATE = os.environ.get("TXL_BRIDGE") or (
    os.path.splitext(DEFAULT_DB)[0] + "_bridge.json")

BOARD = "txl"
WARMUP = 25
SHRINK = 8.0
TAIL = 12
SECWIN = 8
TTL = 3.0

_state = {"db": DEFAULT_DB, "state": DEFAULT_STATE}
_cache = {"mtime": 0.0, "t": 0.0, "data": None}


# ------------------------------------------------------------------ helpers --

def configure(db_path=None, state_path=None):
    if db_path:
        _state["db"] = db_path
    if state_path:
        _state["state"] = state_path
    _cache["mtime"] = 0.0
    _cache["data"] = None
    return _state


def run_len(seq):
    if not seq:
        return 0, None
    r, last = 1, seq[-1]
    for i in range(len(seq) - 2, -1, -1):
        if seq[i] == last:
            r += 1
        else:
            break
    return r, last


def alt_len(seq):
    if len(seq) < 2:
        return 0
    r = 1
    for i in range(len(seq) - 1, 0, -1):
        if seq[i] != seq[i - 1]:
            r += 1
        else:
            break
    return r


def bias_bucket(frac):
    if frac < 0.40:
        return "L"
    if frac > 0.60:
        return "H"
    return "M"


def band_of(total):
    if total is None:
        return "?"
    if total <= 9:
        return "L"
    if total <= 11:
        return "M"
    return "H"


def sec_sum(row):
    s = row.get("second")
    if not s:
        return None
    try:
        return sum(int(c) for c in str(s))
    except ValueError:
        return None


def sec_bucket(hist, win=SECWIN):
    """Xu hướng 2 mặt xúc xắc phụ: tỷ lệ kỳ phụ 'cao' (tổng >= 6)."""
    vals = [sec_sum(h) for h in hist[-win:]]
    vals = [v for v in vals if v is not None]
    if len(vals) < 4:
        return "?"
    rate_hi = sum(1 for v in vals if v >= 6) / float(len(vals))
    if rate_hi >= 0.60:
        return "H"
    if rate_hi <= 0.40:
        return "L"
    return "M"


def state_key(hist, tail=TAIL):
    seq = [h["tai"] for h in hist or []]
    if len(seq) < tail:
        return None, None
    r, _ = run_len(seq)
    alt = alt_len(seq)
    frac = sum(seq[-tail:]) / float(tail)
    sd = "s" if seq[-1] == seq[-2] else "d"
    sb = sec_bucket(hist)
    bd = band_of(hist[-1].get("total"))
    fine = "r%d%s%s%s" % (min(r, 5), sd, sb, bd)
    kind = "b" if r >= 3 else ("a" if alt >= 3 else "n")
    coarse = "%s%s%s" % (bias_bucket(frac), kind, sb)
    return fine, coarse


def _bump(d, k, tai):
    c = d.get(k)
    if c is None:
        c = [0, 0]
        d[k] = c
    c[0] += 1
    c[1] += 1 if tai else 0


def rate(counts, shrink=SHRINK):
    n, t = counts
    return (t + shrink * 0.5) / (n + shrink)


# --------------------------------------------------------------- build state --

def load_rounds(db_path=None):
    path = db_path or _state["db"]
    if not os.path.exists(path):
        return []
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT round_no, tai, dice, second, total FROM rounds"
            " ORDER BY round_no ASC").fetchall()
    finally:
        conn.close()
    return [{"round_no": r["round_no"], "tai": bool(r["tai"]),
             "dice": r["dice"], "second": r["second"],
             "total": r["total"]} for r in rows]


def build(rounds):
    fine, coarse = {}, {}
    pat = {"bet": {}, "alt": {}, "second": {}, "double": {},
           "band": {}, "total": {}}
    n = len(rounds)
    for i in range(WARMUP, n):
        hist = rounds[:i]
        nxt = rounds[i]["tai"]
        f, c = state_key(hist)
        if f:
            _bump(fine, f, nxt)
            _bump(coarse, c, nxt)
        seq = [h["tai"] for h in hist]
        r, last = run_len(seq)
        if r >= 2:
            _bump(pat["bet"], str(min(r, 6)), nxt == last)
        alt = alt_len(seq)
        if alt >= 2:
            _bump(pat["alt"], str(min(alt, 6)), nxt != seq[-1])
        # dòng second-dice: xu hướng phụ -> kỳ sau TÀI hay XỈU
        sb = sec_bucket(hist)
        if sb in ("H", "L"):
            _bump(pat["second"], sb, nxt)
        # bệt mặt: kỳ trước 3 mặt giống nhau
        pd = (hist[-1].get("dice") or "")
        if len(pd) == 3 and pd[0] == pd[1] == pd[2]:
            _bump(pat["double"], "yes", nxt)
        bd = band_of(hist[-1].get("total"))
        if bd != "?":
            _bump(pat["band"], bd, nxt)
        if len(seq) >= TAIL:
            _bump(pat["total"], bias_bucket(sum(seq[-TAIL:]) / float(TAIL)), nxt)
    return {"cond_fine": fine, "cond_coarse": coarse, "patterns": pat}


def summarise(state):
    rows = []
    for name, tbl in state.get("patterns", {}).items():
        for k, c in sorted(tbl.items()):
            rows.append((name, k, c[0], rate(c)))
    return rows


def update(db_path=None, state_path=None, rounds=None, write=True):
    db = db_path or _state["db"]
    sp = state_path or _state["state"]
    if rounds is None:
        rounds = load_rounds(db)
    built = build(rounds)
    state = {
        "board": BOARD,
        "schema": 1,
        "db": db,
        "rounds": len(rounds),
        "first_round": rounds[0]["round_no"] if rounds else None,
        "last_round": rounds[-1]["round_no"] if rounds else None,
        "updated_at": time.time(),
        "cond_fine": built["cond_fine"],
        "cond_coarse": built["cond_coarse"],
        "patterns": built["patterns"],
    }
    if write:
        tmp = sp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, sp)
        _cache["mtime"] = 0.0
        _cache["data"] = None
    return state


# ---------------------------------------------------------------- read state --

def load_state(state_path=None, force=False):
    sp = state_path or _state["state"]
    now = time.time()
    if not force and _cache["data"] is not None and now - _cache["t"] < TTL:
        return _cache["data"]
    if not os.path.exists(sp):
        return None
    mt = os.path.getmtime(sp)
    if not force and _cache["data"] is not None and mt == _cache["mtime"]:
        _cache["t"] = now
        return _cache["data"]
    try:
        with open(sp, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    _cache.update({"mtime": mt, "t": now, "data": data})
    return data


def refresh(db_path=None, state_path=None, rounds=None):
    """Cập nhật bổ sung file cầu SHA khi lịch sử có kỳ mới (không ghi thừa)."""
    db = db_path or _state["db"]
    sp = state_path or (os.path.splitext(db)[0] + "_bridge.json")
    configure(db, sp)
    if rounds is None:
        rounds = load_rounds(db)
    cur = load_state(sp, force=True)
    if cur and cur.get("rounds") == len(rounds) and rounds and \
            cur.get("last_round") == rounds[-1]["round_no"]:
        return cur
    return update(db, sp, rounds=rounds, write=True)


def pick(hist, which="fine", min_n=15, state=None):
    st = state if state is not None else load_state()
    if not st:
        return None
    f, c = state_key(hist)
    if not f:
        return None
    order = [("fine", f), ("coarse", c)] if which == "fine" else [("coarse", c)]
    for lvl, key in order:
        tbl = st.get("cond_%s" % lvl) or {}
        cnt = tbl.get(key)
        if not cnt or cnt[0] < min_n:
            continue
        p = rate(cnt)
        return {"key": key, "level": lvl, "n": cnt[0], "tai": cnt[1],
                "p": round(p, 4), "guess": p >= 0.5,
                "conf": round(max(p, 1 - p), 4)}
    return None


# ---------------------------------------------------------------------- CLI --

def main():
    ap = argparse.ArgumentParser(description="File cầu riêng cho bàn TX SHA")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--state", default=None)
    ap.add_argument("--update", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--look", action="store_true")
    a = ap.parse_args()

    sp = a.state or (os.path.splitext(a.db)[0] + "_bridge.json")
    configure(a.db, sp)

    if a.update:
        st = update()
        print("[txl bridge] %d kỳ -> %s (ổn định tới kỳ %s)"
              % (st["rounds"], sp, st["last_round"]))
        st = None
    if a.stats:
        st = load_state(force=True)
        if not st:
            print("chưa có file cầu, chạy --update trước")
            return 1
        print(json.dumps({"board": st["board"], "rounds": st["rounds"],
                          "last_round": st["last_round"],
                          "cond_fine_keys": len(st["cond_fine"]),
                          "cond_coarse_keys": len(st["cond_coarse"])},
                         ensure_ascii=False, indent=2))
        for name, k, n, p in summarise(st):
            print("  %-8s %-6s n=%-5d P(TÀI|trạng thái)=%.3f" % (name, k, n, p))
    if a.look:
        st = load_state(force=True)
        rounds = load_rounds()
        r = pick(rounds, state=st) if rounds else None
        print(json.dumps(r or {"note": "chưa đủ dữ liệu cầu"},
                         ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
