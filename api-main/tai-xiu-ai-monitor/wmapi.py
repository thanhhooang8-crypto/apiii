#!/usr/bin/env python3
"""WinMacao web build — protocol client (msgpack + XOR over WebSocket).

Flow:  UDT1 (handshake)  ->  ATH1 (login)  ->  ATH2 (open game session)
       ->  MBS1 (mini taixiu state) / TXL action:0 (taixiu SHA state)
       ->  listen pushes (or --watch to save a wire log)

Usage:
  python wmapi.py <username> <password> [--watch SECONDS] [--log ws.log]
"""
import argparse, asyncio, json, sys, time, uuid

sys.path.insert(0, ".pypackages")
import msgpack, websockets

HOST = "wss://embietanhgioiroiexina.info:2083/"
KEY = b"codolar-loc777"
VERSION = "1.0.402"
PACKAGE = "winmacao"
PLATFORM = "web"


def xor(b: bytes) -> bytes:
    k = KEY
    return bytes(c ^ k[i % len(k)] for i, c in enumerate(b))


def j(v) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def kv(pairs):
    """flat list -> dict"""
    if isinstance(pairs, dict):
        return pairs
    out = {}
    for i in range(0, len(pairs) - 1, 2):
        out[pairs[i]] = pairs[i + 1]
    return out


class Client:
    def __init__(self, ws, logfile=None):
        self.ws = ws
        self.mid = 0
        self.frames = []
        self.logfile = logfile
        self.push = []

    def _log(self, line):
        if self.logfile:
            self.logfile.write(line + "\n")
            self.logfile.flush()

    async def reader(self):
        while True:
            try:
                raw = await self.ws.recv()
            except Exception:
                return
            try:
                m = msgpack.unpackb(xor(raw), raw=False, strict_map_key=False)
            except Exception as e:
                self._log(f"[undecodable] {e}")
                continue
            self._log("[recv] " + j(m)[:6000])
            if isinstance(m, list) and len(m) >= 3 and m[0] == 0:
                self.push.append((m[2], m[1]))
            self.frames.append(m)

    async def req(self, route, payload, wait=5.0):
        self.mid += 1
        mid = self.mid
        self.frames.clear()
        frame = [mid, payload, route]
        self._log("[send] " + j(frame)[:6000])
        await self.ws.send(xor(msgpack.packb(frame, use_bin_type=True)))
        t0 = time.time()
        while time.time() - t0 < wait:
            await asyncio.sleep(0.05)
            for m in self.frames:
                if isinstance(m, list) and len(m) >= 2 and m[0] == mid:
                    body = m[1]
                    # error frame: [0, 1, 1, "msg", ...]  (field[1] != 0 means failure)
                    if isinstance(body, list) and len(body) > 3 and body[1] not in (0,) and body[3]:
                        return None, str(body[3]).strip()
                    return body, None
        return None, "timeout"

    async def login(self, user, pwd):
        p, err = await self.req("UDT1", [10, VERSION, 11, PACKAGE, 13, PLATFORM,
                                        15, 1, 16, str(uuid.uuid4())], 4)
        if err:
            return False, f"UDT1 failed: {err}"

        p, err = await self.req("ATH1", [10, user, 11, pwd], 6)
        if err:
            return False, f"ATH1 failed: {err}"
        self.auth = kv(p)

        p, err = await self.req("ATH2", [], 6)
        if err:
            return False, f"ATH2 failed: {err}"
        self.session = kv(p)
        return True, self.session

    async def mbs1(self):
        p, err = await self.req("MBS1", [], 5)
        return (kv(p), None) if not err else (None, err)

    async def txl(self, action=0):
        p, err = await self.req("TXL", {"action": action}, 6)
        return (p, None) if not err else (None, err)

    async def drain(self, seconds):
        t0 = time.time()
        while time.time() - t0 < seconds:
            await asyncio.sleep(0.2)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("username")
    ap.add_argument("password")
    ap.add_argument("--watch", type=float, default=0, help="seconds to listen and log pushes")
    ap.add_argument("--log", default=None, help="write raw websocket log to this file")
    a = ap.parse_args()

    lf = open(a.log, "w", encoding="utf-8") if a.log else None
    async with websockets.connect(HOST, max_size=80 << 20, ping_interval=None,
                                  open_timeout=20) as ws:
        c = Client(ws, lf)
        r = asyncio.create_task(c.reader())
        await asyncio.sleep(0.8)

        ok, res = await c.login(a.username, a.password)
        if not ok:
            print("[!] login:", res)
            r.cancel()
            return
        print("== ATH1 profile ==")
        print(j(c.auth)[:1200])
        print("== session ==")
        print(j(c.session)[:400])

        st, err = await c.mbs1()
        print("\n== MBS1 (Tài Xỉu Mini) ==")
        print(j(st)[:1200] if st else f"err: {err}")

        st, err = await c.txl(0)
        print("\n== TXL state (Tài Xỉu SHA) ==")
        if st:
            slim = dict(st)
            if "history" in slim:
                slim["history"] = f"<{len(slim['history'])} entries> last={slim['history'][-5:]}"
            print(j(slim)[:1500])
        else:
            print("err:", err)

        st, err = await c.txl(4)
        print("\n== TXL action 4 ==", j(st) if st else err)

        if a.watch:
            print(f"\n== listening {a.watch}s ==")
            await c.drain(a.watch)
            agg = {}
            for name, body in c.push:
                agg.setdefault(name, body)
            for k, v in agg.items():
                print(f"push {k}: {j(v)[:300]}")

        r.cancel()
        if lf:
            lf.close()


if __name__ == "__main__":
    asyncio.run(main())
