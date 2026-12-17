#!/usr/bin/env python3
"""
Kalshi BTC 15-minute recorder  (read-only — never places trades)

Every POLL seconds it:
  * averages the BTC spot price from 3 public feeds (Coinbase, Kraken, Bitstamp)  -> "stand-in"
  * reads the open Kalshi KXBTC15M market (Yes/"Up" bid/ask, target, time left)
  * appends a tick to data/ticks.jsonl and prints a log line
When a window settles it fetches the official result, writes a markdown note
(notes/YYYY-MM-DD HHMM.md — point an Obsidian vault at notes/ if you like),
and updates the scoreboard. A dashboard is served at http://localhost:8765

Usage:
  python3 recorder.py            # live, public data only, no API key needed
  python3 recorder.py --demo     # simulated data (fast) to preview the dashboard
Standard library only. Python 3.9+.
"""
import argparse, json, math, os, random, statistics, sys, threading, time, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA, NOTES = os.path.join(ROOT, "data"), os.path.join(ROOT, "notes")
ET = ZoneInfo("America/New_York")
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"
GOAL_DAYS = 7
UA = {"User-Agent": "kalshi-btc-recorder/1.0", "Accept": "application/json"}


def _ssl_context():
    """python.org's macOS Python ships without CA certs; fall back to certifi or the system bundle."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for p in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem"):
        if os.path.exists(p):
            return ssl.create_default_context(cafile=p)
    return ssl.create_default_context()

SSL_CTX = _ssl_context()


def get_json(url, timeout=6):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout, context=SSL_CTX) as r:
        return json.load(r)


# ---------------------------------------------------------------- price feeds
def feed_coinbase():
    return float(get_json("https://api.coinbase.com/v2/prices/BTC-USD/spot")["data"]["amount"])

def feed_kraken():
    res = get_json("https://api.kraken.com/0/public/Ticker?pair=XBTUSD")["result"]
    return float(next(iter(res.values()))["c"][0])

def feed_bitstamp():
    return float(get_json("https://www.bitstamp.net/api/v2/ticker/btcusd/")["last"])

FEEDS = [feed_coinbase, feed_kraken, feed_bitstamp]

def stand_in_price():
    vals = []
    for f in FEEDS:
        try:
            vals.append(f())
        except Exception:
            pass
    if not vals:
        return None, 0
    # median-of-feeds guards against one bad print
    return (statistics.median(vals) if len(vals) >= 3 else statistics.mean(vals)), len(vals)


# ---------------------------------------------------------------- kalshi
def cents(m, key):
    """Kalshi returns either integer cents (yes_bid) or dollar strings (yes_bid_dollars)."""
    if m.get(key) is not None:
        return float(m[key])
    d = m.get(key + "_dollars")
    return float(d) * 100 if d not in (None, "") else None

def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))

def open_market():
    ms = get_json(f"{KALSHI}/markets?series_ticker={SERIES}&status=open&limit=20").get("markets", [])
    now = datetime.now(timezone.utc)
    ms = [m for m in ms if parse_ts(m["close_time"]) > now]
    if not ms:
        return None
    m = min(ms, key=lambda m: parse_ts(m["close_time"]))
    return {
        "ticker": m["ticker"],
        "open": m.get("open_time"),
        "close": m["close_time"],
        "target": m.get("floor_strike") or m.get("cap_strike"),
        "yes_bid": cents(m, "yes_bid"),
        "yes_ask": cents(m, "yes_ask"),
    }

def settled_result(ticker):
    m = get_json(f"{KALSHI}/markets/{ticker}")["market"]
    r = (m.get("result") or "").lower()
    if r not in ("yes", "no"):
        return None, None
    return ("Up" if r == "yes" else "Down"), m.get("expiration_value")


# ---------------------------------------------------------------- demo source
class Demo:
    """Simulated feeds so you can see the dashboard without network access.
    Time runs 30x faster (a 15-minute window takes 30 seconds)."""
    SPEED = 30

    def __init__(self):
        self.t0, self.p = time.time(), 64900.0
        self.results = {}

    def now(self):
        return datetime.now(timezone.utc) + timedelta(seconds=(time.time() - self.t0) * (self.SPEED - 1))

    def price(self):
        self.p *= math.exp(random.gauss(0, 0.0009))
        return self.p, 3

    def market(self):
        n = self.now()
        start = n.replace(minute=n.minute - n.minute % 15, second=0, microsecond=0)
        close = start + timedelta(minutes=15)
        tk = f"{SERIES}-{close.astimezone(ET):%y%b%d%H%M}-{close.minute:02d}".upper()
        if tk not in self.results:
            self.results[tk] = {"target": round(self.p + random.gauss(0, 2), 2)}
        tgt = self.results[tk]["target"]
        left = (close - n).total_seconds()
        z = (self.p - tgt) / max(15.0, 60 * math.sqrt(max(left, 1) / 900))
        fair = 100 / (1 + math.exp(-1.7 * z))
        return {"ticker": tk, "open": start.isoformat(), "close": close.isoformat(), "target": tgt,
                "yes_bid": max(1, round(fair - 1)), "yes_ask": min(99, round(fair + 1))}

    def settle(self, tk, final_stand_in):
        tgt = self.results[tk]["target"]
        official = final_stand_in + random.gauss(0, 1.5)  # BRTI differs slightly from our stand-in
        return ("Up" if official >= tgt else "Down"), round(official, 2)


# ---------------------------------------------------------------- recorder
class Recorder:
    def __init__(self, demo=False, poll=30):
        self.demo = Demo() if demo else None
        self.poll = 2 if demo else poll
        os.makedirs(DATA, exist_ok=True)
        os.makedirs(NOTES, exist_ok=True)
        self.lock = threading.Lock()
        self.windows = self._load_jsonl("windows.jsonl")
        self.ticks = self._load_jsonl("ticks.jsonl")[-3000:]
        self.cur = None          # current window being recorded
        self.pending = []        # closed windows waiting on an official result
        if demo and not self.windows:
            self._seed_demo_history()
        self.started = self.windows[0]["close"] if self.windows else None
        self.log = []

    def _seed_demo_history(self, days=GOAL_DAYS):
        """Fill demo mode with a fake week of settled windows so the dashboard isn't empty."""
        now = self.demo.now()
        end = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        for i in range(days * 96, 0, -1):
            close = end - timedelta(minutes=15 * (i - 1))
            yes = random.randint(25, 75)
            up = random.random() < 0.47
            gap = round(random.gauss(0, 1.5), 2)
            rec = {"ticker": f"DEMO-{close:%y%m%d%H%M}", "open": (close - timedelta(minutes=15)).isoformat(),
                   "close": close.isoformat(), "target": None, "result": "Up" if up else "Down",
                   "official": None, "stand_in_close": None, "stand_in_call": None,
                   "stand_in_agrees": random.random() > 0.004, "gap_at_open": gap,
                   "yes_at_open": yes, "n_ticks": 30}
            self.windows.append(rec)
            self._append("windows.jsonl", rec)

    def _load_jsonl(self, name):
        p = os.path.join(DATA, name)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(l) for l in f if l.strip()]

    def _append(self, name, obj):
        with open(os.path.join(DATA, name), "a") as f:
            f.write(json.dumps(obj) + "\n")

    def now(self):
        return self.demo.now() if self.demo else datetime.now(timezone.utc)

    def say(self, line):
        print(line, flush=True)
        self.log = (self.log + [line])[-60:]

    # one poll cycle
    def tick(self):
        price, nfeeds = self.demo.price() if self.demo else stand_in_price()
        try:
            mk = self.demo.market() if self.demo else open_market()
        except Exception as e:
            mk = None
            self.say(f"kalshi error: {e}")
        now = self.now()

        # roll over to a new window
        if mk and (not self.cur or self.cur["ticker"] != mk["ticker"]):
            if self.cur:
                self.pending.append(self.cur)
            self.cur = {"ticker": mk["ticker"], "open": mk["open"], "close": mk["close"],
                        "target": mk["target"], "open_price": price, "ticks": []}
            self.started = self.started or mk["close"]

        if price is not None and mk:
            left = (parse_ts(mk["close"]) - now).total_seconds()
            t = {"ts": now.isoformat(), "btc": round(price, 2), "feeds": nfeeds, "ticker": mk["ticker"],
                 "yes_bid": mk["yes_bid"], "yes_ask": mk["yes_ask"], "target": mk["target"],
                 "left": max(0, int(left))}
            with self.lock:
                self.cur["ticks"].append(t)
                self.ticks = (self.ticks + [t])[-3000:]
            self._append("ticks.jsonl", t)
            yb = "--" if t["yes_bid"] is None else f"{t['yes_bid']:.0f}"
            ya = "--" if t["yes_ask"] is None else f"{t['yes_ask']:.0f}"
            tg = f"${t['target']:,.2f}" if t["target"] else "?"
            self.say(f"{now.astimezone(ET):%H:%M:%S}  BTC ${price:,.2f} ({nfeeds}/3 feeds) | {mk['ticker']} "
                     f"Yes {yb}c/{ya}c  target {tg}  {t['left']//60}:{t['left']%60:02d} left")
        elif price is None:
            self.say("no price feeds responded")

        self.settle_pending()

    def settle_pending(self):
        still = []
        for w in self.pending:
            try:
                if self.demo:
                    last = [t["btc"] for t in w["ticks"]] or [w["open_price"]]
                    res, official = self.demo.settle(w["ticker"], last[-1])
                else:
                    res, official = settled_result(w["ticker"])
            except Exception:
                res, official = None, None
            if res is None:
                # Kalshi usually settles within a few minutes; give up after 2h
                if (self.now() - parse_ts(w["close"])).total_seconds() < 7200:
                    still.append(w)
                continue
            self.finish(w, res, official)
        self.pending = still

    def finish(self, w, res, official):
        ticks = w["ticks"]
        tgt = w["target"]
        last_min = [t["btc"] for t in ticks if t["left"] <= 60] or [t["btc"] for t in ticks[-2:]]
        si_close = statistics.mean(last_min) if last_min else None
        si_call = None if (si_close is None or tgt is None) else ("Up" if si_close >= tgt else "Down")
        open_yes = ticks[0]["yes_ask"] if ticks else None
        rec = {"ticker": w["ticker"], "open": w["open"], "close": w["close"], "target": tgt,
               "result": res, "official": official, "stand_in_close": si_close and round(si_close, 2),
               "stand_in_call": si_call, "stand_in_agrees": (si_call == res) if si_call else None,
               "gap_at_open": round(w["open_price"] - tgt, 2) if (w["open_price"] and tgt) else None,
               "yes_at_open": open_yes, "n_ticks": len(ticks)}
        with self.lock:
            self.windows.append(rec)
        self._append("windows.jsonl", rec)
        self.write_note(rec, ticks)
        self.say(f"saved note: {rec['ticker']}  (result: {res})  stand-in {'agrees' if rec['stand_in_agrees'] else 'MISSED'}")

    def write_note(self, r, ticks):
        close_et = parse_ts(r["close"]).astimezone(ET)
        path = os.path.join(NOTES, f"{close_et:%Y-%m-%d %H%M}.md")
        lines = ["---", f"ticker: {r['ticker']}", f"result: {r['result']}", f"target: {r['target']}",
                 f"official: {r['official']}", f"stand_in_close: {r['stand_in_close']}",
                 f"stand_in_agrees: {r['stand_in_agrees']}", f"yes_at_open: {r['yes_at_open']}",
                 "tags: [kalshi, btc15m]", "---", "",
                 f"# {r['ticker']} — {r['result']}", "",
                 f"Window closed {close_et:%a %b %d, %I:%M %p} ET.", "",
                 "| time ET | BTC | Yes bid | Yes ask | left |", "|---|---|---|---|---|"]
        for t in ticks:
            lines.append(f"| {parse_ts(t['ts']).astimezone(ET):%H:%M:%S} | {t['btc']:,.2f} | "
                         f"{t['yes_bid']} | {t['yes_ask']} | {t['left']}s |")
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")

    # snapshot for dashboard
    def state(self):
        with self.lock:
            W = list(self.windows)
            ticks = self.ticks[-600:]
            cur = dict(self.cur) if self.cur else None
        now = self.now()
        agree = [w for w in W if w["stand_in_agrees"] is not None]
        gaps = [w["gap_at_open"] for w in W if w["gap_at_open"] is not None]
        days = 0.0
        if self.started:
            first_open = parse_ts(self.started) - timedelta(minutes=15)
            days = max(0.0, (now - first_open).total_seconds() / 86400)
        last = ticks[-1] if ticks else None
        return {
            "now": now.isoformat(), "demo": bool(self.demo),
            "current": None if not cur else {k: cur[k] for k in ("ticker", "open", "close", "target", "open_price")},
            "last": last,
            "ticks": [t for t in ticks if cur and t["ticker"] == cur["ticker"]] or ticks[-30:],
            "score": {
                "windows": len(W),
                "up": sum(w["result"] == "Up" for w in W),
                "down": sum(w["result"] == "Down" for w in W),
                "agree": sum(w["stand_in_agrees"] for w in agree), "agree_n": len(agree),
                "gap_avg": round(statistics.mean(gaps), 2) if gaps else None,
                "days": round(min(days, GOAL_DAYS), 1), "goal": GOAL_DAYS,
            },
            "windows": [{k: w[k] for k in ("close", "result", "yes_at_open", "stand_in_agrees", "gap_at_open")}
                        for w in W[-2000:]],
            "log": self.log[-25:],
        }

    def run(self):
        self.say(f"Kalshi BTC recorder {'(DEMO)' if self.demo else ''} — Ctrl+C to stop. Read-only: no orders are ever sent.")
        while True:
            t0 = time.time()
            try:
                self.tick()
            except Exception as e:
                self.say(f"error: {e}")
            time.sleep(max(0.2, self.poll - (time.time() - t0)))


# ---------------------------------------------------------------- dashboard server
def serve(rec, port):
    html = os.path.join(ROOT, "dashboard.html")

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/api/state"):
                body, ctype = json.dumps(rec.state()).encode(), "application/json"
            else:
                with open(html, "rb") as f:
                    body, ctype = f.read(), "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demo", action="store_true", help="simulated data, 30x speed")
    ap.add_argument("--poll", type=int, default=30, help="seconds between polls (live)")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    if a.demo:
        DATA, NOTES = os.path.join(ROOT, "demo_data"), os.path.join(ROOT, "demo_notes")
    r = Recorder(demo=a.demo, poll=a.poll)
    serve(r, a.port)
    print(f"Dashboard: http://localhost:{a.port}", flush=True)
    try:
        r.run()
    except KeyboardInterrupt:
        print("\nstopped.")
