#!/usr/bin/env python3
"""mbs_bridge.py — "file cầu" riêng của bàn TÀI XỈU MINI.

File cầu được xây dựng từ kho lịch sử Mini riêng (`mbs_history.db`).

Nội dung file cầu:
  cond_fine    bảng đếm P(kỳ sau = TÀI | trạng thái cầu)  — state key chi tiết
  cond_coarse  bảng đếm phóng to (ít trạng thái hơn, nhiều mẫu hơn)
  patterns     danh mục cầu: bệt / chuyền / 2-2 / nghiêng — tỷ lệ thực nghiệm

Trạng thái cầu (state key) lấy từ phần lịch sử đã có TRƯỚC kỳ cần đoán:
  fine   = r{độ dài bệt 1..5}{same/diff}{bias}
  coarse = {bias}{run>=3 ? 'b' : alt>=3 ? 'a' : 'n'}

Bộ não (mbs_brain.py) đọc bảng này qua họ thuật toán `cau`, nên càng nhiều
kỳ tích luỹ thì bảng cầu càng dày -> dự đoán càng có cơ sở.

CLI:
  python mbs_bridge.py --db mbs_history.db --update --stats
  python mbs_bridge.py --db mbs_history.db --look       # xem cầu hiện tại
"""
import argparse
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, ".pypackages")

DEFAULT_DB = os.environ.get("MBS_HISTORY_DB", "mbs_history.db")
DEFAULT_STATE = os.environ.get("MBS_BRIDGE") or (
    os.path.splitext(DEFAULT_DB)[0] + "_bridge.json")

BOARD = "mbs"
WARMUP = 25
SHRINK = 8.0
TAIL = 12
TTL = 3.0

_state = {"db": DEFAULT_DB, "state": DEFAULT_STATE}
_cache = {"mtime": 0.0, "t": 0.0, "data": None}


# ------------------------------------------------------------------ helpers --

def configure(db_path=None, state_path=None):
    """Cho run_brains/CLI đổi đường dẫn DB và file cầu."""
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


def state_key(hist, tail=TAIL):
    seq = [h["tai"] for h in (hist or [])]
    if len(seq) < tail:
        return None, None
    r, _ = run_len(seq)
    alt = alt_len(seq)
    frac = sum(seq[-tail:]) / float(tail)
    sd = "s" if seq[-1] == seq[-2] else "d"
    fine = "r%d%s%s" % (min(r, 5), sd, bias_bucket(frac))
    kind = "b" if r >= 3 else ("a" if alt >= 3 else "n")
    coarse = "%s%s" % (bias_bucket(frac), kind)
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
            "SELECT round_no, tai, dice, total FROM rounds ORDER BY round_no ASC"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = (r["dice"] or "").strip()
        digs = [int(c) for c in d] if len(d) == 3 and d.isdigit() else None
        total = r["total"]
        if total is None and digs:
            total = sum(digs)
        out.append({"round_no": r["round_no"], "tai": bool(r["tai"]),
                    "total": total, "digits": digs})
    return out


def build(rounds):
    fine, coarse = {}, {}
    pat = {"bet": {}, "alt": {}, "chain22": {}, "bias": {}, "total": {}}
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
            _bump(pat["bet"], str(min(r, 6)), nxt == last)      # bệt tiếp?
        alt = alt_len(seq)
        if alt >= 2:
            _bump(pat["alt"], str(min(alt, 6)), nxt != seq[-1])  # chuyền tiếp?
        if (len(seq) >= 4 and seq[-1] == seq[-2] != seq[-3]
                and seq[-3] == seq[-4]):
            _bump(pat["chain22"], "cont", nxt == seq[-1])        # 2-2 tiếp?
        if len(seq) >= TAIL:
            _bump(pat["bias"], bias_bucket(sum(seq[-TAIL:]) / float(TAIL)), nxt)
        tot = hist[-1].get("total")
        if tot is not None:
            _bump(pat["total"], "low" if tot <= 9 else ("mid" if tot <= 11 else "high"),
                  nxt)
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
    """Cập nhật bổ sung file cầu: chỉ ghi lại khi lịch sử có kỳ mới.

    Dùng trong vòng live (run_brains.py) — nếu số kỳ không đổi so với file
    cầu hiện có thì thôi, không ghi ra đĩa."""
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
    """Dự đoán kỳ tới từ bảng cầu. -> dict|None"""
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
    ap = argparse.ArgumentParser(description="File cầu riêng cho bàn TÀI XỈU MINI")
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
        print("[mbs bridge] %d kỳ -> %s (ổn định tới kỳ %s)"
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
