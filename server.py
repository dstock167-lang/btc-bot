"""
Grid bot server: runs the grid in PAPER or LIVE mode and serves the web app.

    pip install ccxt
    python server.py --demo          # fake prices, no internet/keys, to preview the app
    APP_PASSWORD=secret python server.py                   # paper trading, real prices
    MODE=live CONFIRM_LIVE=YES API_KEY=.. API_SECRET=.. APP_PASSWORD=secret python server.py

Env (defaults): EXCHANGE=binance SYMBOL=BTC/USDT CAPITAL=50 MAX_CAPITAL=100
  GRIDS=10 RANGE_PCT=3 STOP_PCT=2 INTERVAL=5 HOST=127.0.0.1 PORT=8080

Safety: live needs CONFIRM_LIVE=YES, CAPITAL <= MAX_CAPITAL, and an exchange API key
with WITHDRAWALS DISABLED. If price falls STOP_PCT below the grid, all orders are
cancelled and the coin is sold to USDT. Keys live only in env vars, never in the browser.
"""
import hmac, json, os, random, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

E = os.environ.get
DEMO = "--demo" in sys.argv
LIVE = E("MODE", "paper") == "live" and not DEMO
SYMBOL = E("SYMBOL", "BTC/USDT")
QUOTE = SYMBOL.split("/")[1]
CAPITAL, MAX_CAPITAL = float(E("CAPITAL", "50")), float(E("MAX_CAPITAL", "100"))
N, PCT, STOP = int(E("GRIDS", "10")), float(E("RANGE_PCT", "3")), float(E("STOP_PCT", "2"))
INTERVAL, FEE = float(E("INTERVAL", "5")), 0.001
PASSWORD = E("APP_PASSWORD", "demo" if DEMO else "")
STATE_FILE = os.path.join(E("STATE_DIR", "."), "grid_state_%s.json" % ("live" if LIVE else "paper"))
HERE = os.path.dirname(os.path.abspath(__file__))


class Bot:
    def __init__(s, ex=None):
        s.lock = threading.RLock()
        s.ex, s.status, s.note, s.errors = ex, "running", "", 0
        if ex is None and not DEMO:
            import ccxt
            kw = {"enableRateLimit": True}
            if LIVE:
                kw.update(apiKey=E("API_KEY"), secret=E("API_SECRET"))
            s.ex = getattr(ccxt, E("EXCHANGE", "binance"))(kw)
        s.price = 84000.0
        s.price = s.get_price()
        s.hist = [[time.time(), s.price]]
        if not s.load():
            s.init_grid()

    # ---------- prices ----------
    def get_price(s):
        if s.ex is None:
            return s.price * (1 + random.gauss(0, 0.0012))
        return float(s.ex.fetch_ticker(SYMBOL)["last"])

    # ---------- setup ----------
    def init_grid(s):
        p = s.price
        lo, hi = p * (1 - PCT / 100), p * (1 + PCT / 100)
        s.levels = [lo + (hi - lo) * i / N for i in range(N + 1)]
        s.alloc, s.start = CAPITAL / N, p
        s.realized, s.buys, s.sells, s.log = 0.0, 0, 0, []
        s.slots = [{"coin": 0.0, "oid": None} for _ in range(N)]
        above = [i for i in range(N) if s.levels[i] >= p]
        if LIVE:
            s.ex.load_markets()
            minc = (s.ex.market(SYMBOL)["limits"]["cost"]["min"] or 0)
            if s.alloc < minc * 1.05:
                raise SystemExit("Each grid needs >= %.2f %s: raise CAPITAL or lower GRIDS" % (minc * 1.05, QUOTE))
            if s.ex.fetch_balance()["free"].get(QUOTE, 0) < CAPITAL:
                raise SystemExit("Not enough free %s in the account" % QUOTE)
            if above:
                qty = float(s.ex.amount_to_precision(SYMBOL, len(above) * s.alloc / p))
                o = s.ex.create_market_buy_order(SYMBOL, qty)
                per = (o.get("filled") or qty) / len(above) * 0.999
                for i in above:
                    s.slots[i]["coin"] = per
            for i in range(N):
                s.place(i)
        else:
            for i in above:
                s.slots[i]["coin"] = s.alloc / p * (1 - FEE)
        s.status, s.note = "running", ""
        s.save()

    def place(s, i):
        sl, ex = s.slots[i], s.ex
        if sl["coin"] > 0:
            o = ex.create_limit_sell_order(SYMBOL, float(ex.amount_to_precision(SYMBOL, sl["coin"])),
                                           float(ex.price_to_precision(SYMBOL, s.levels[i + 1])))
        else:
            o = ex.create_limit_buy_order(SYMBOL, float(ex.amount_to_precision(SYMBOL, s.alloc / s.levels[i])),
                                          float(ex.price_to_precision(SYMBOL, s.levels[i])))
        sl["oid"] = o["id"]

    # ---------- fills ----------
    def bought(s, i, qty, px):
        s.slots[i]["coin"] = qty
        s.buys += 1
        s.log.append({"t": time.time(), "side": "B", "px": px})

    def sold(s, i, proceeds, px):
        s.slots[i]["coin"] = 0.0
        s.realized += proceeds - s.alloc
        s.sells += 1
        s.log.append({"t": time.time(), "side": "S", "px": px})

    def step(s):
        with s.lock:
            p = s.get_price()
            s.price = p
            s.hist = (s.hist + [[time.time(), p]])[-300:]
            s.log = s.log[-60:]
            if s.status != "running":
                return
            if p < s.levels[0] * (1 - STOP / 100):
                return s.halt("Stop-loss: price fell %.1f%% below the grid" % STOP)
            for i, sl in enumerate(s.slots):
                lo, hi = s.levels[i], s.levels[i + 1]
                if LIVE:
                    if not sl["oid"]:
                        continue
                    o = s.ex.fetch_order(sl["oid"], SYMBOL)
                    if o["status"] != "closed":
                        continue
                    if sl["coin"] == 0:
                        s.bought(i, o["filled"] * (1 - FEE), lo)
                    else:
                        s.sold(i, o["cost"] * (1 - FEE), hi)
                    s.place(i)
                elif sl["coin"] == 0 and p <= lo:
                    s.bought(i, s.alloc / lo * (1 - FEE), lo)
                elif sl["coin"] > 0 and p >= hi:
                    s.sold(i, sl["coin"] * hi * (1 - FEE), hi)
            s.save()

    def halt(s, reason):
        """Cancel all orders and sell everything to USDT."""
        with s.lock:
            total = sum(sl["coin"] for sl in s.slots)
            if LIVE:
                for sl in s.slots:
                    if sl["oid"]:
                        try:
                            s.ex.cancel_order(sl["oid"], SYMBOL)
                        except Exception:
                            pass  # already filled/cancelled
                base = SYMBOL.split("/")[0]
                have = s.ex.fetch_balance()["free"].get(base, 0)
                sell = min(have, sum(sl["coin"] for sl in s.slots))
                if sell > 0:
                    s.ex.create_market_sell_order(SYMBOL, float(s.ex.amount_to_precision(SYMBOL, sell)))
            for sl in s.slots:
                if sl["coin"] > 0:
                    s.realized += sl["coin"] * s.price * (1 - FEE) - s.alloc
                sl["coin"], sl["oid"] = 0.0, None
            s.status, s.note = "stopped", reason
            s.save()

    # ---------- persistence / api ----------
    def save(s):
        if DEMO:
            return
        keys = ["levels", "alloc", "start", "realized", "buys", "sells", "log", "slots", "status", "note"]
        with open(STATE_FILE, "w") as f:
            json.dump({k: getattr(s, k) for k in keys}, f)

    def load(s):
        if DEMO or not os.path.exists(STATE_FILE):
            return False
        d = json.load(open(STATE_FILE))
        if d["status"] == "stopped" or len(d["slots"]) != N:
            return False
        s.__dict__.update(d)
        return True

    def state(s):
        with s.lock:
            p = s.price
            held = sum(sl["coin"] for sl in s.slots)
            unreal = sum(sl["coin"] * p - s.alloc for sl in s.slots if sl["coin"] > 0)
            eq = CAPITAL + s.realized + unreal
            return {"mode": "live" if LIVE else ("demo" if DEMO else "paper"), "status": s.status,
                    "note": s.note, "symbol": SYMBOL, "price": p, "capital": CAPITAL, "equity": eq,
                    "realized": s.realized, "hold": CAPITAL / s.start * p, "held": held,
                    "buys": s.buys, "sells": s.sells, "levels": s.levels, "hist": s.hist,
                    "log": s.log[-8:][::-1], "grids": N}


def run(bot):
    while True:
        try:
            bot.step()
            bot.errors = 0
        except Exception as e:
            bot.errors += 1
            bot.note = "Feed/exchange error: %s" % str(e)[:120]
            if bot.errors >= 10 and bot.status == "running":
                bot.status = "paused"
        time.sleep(INTERVAL)


def make_handler(bot):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def authed(self):
            return hmac.compare_digest(self.headers.get("X-Pass", ""), PASSWORD)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self.send(200, open(os.path.join(HERE, "grid-bot-app.html"), "rb").read(), "text/html")
            if self.path == "/api/state":
                return self.send(200, bot.state()) if self.authed() else self.send(401, {"error": "auth"})
            self.send(404, {})

        def do_POST(self):
            if not self.authed():
                return self.send(401, {"error": "auth"})
            a = self.path.replace("/api/", "")
            try:
                if a == "pause" and bot.status == "running":
                    bot.status = "paused"
                elif a == "resume" and bot.status == "paused":
                    bot.status, bot.note = "running", ""
                elif a == "stop" and bot.status != "stopped":
                    bot.halt("Stopped by you")
                elif a == "restart" and bot.status == "stopped":
                    bot.init_grid()
                bot.save()
            except Exception as e:
                bot.note = "Action failed: %s" % str(e)[:120]
            self.send(200, bot.state())
    return H


def main():
    if not PASSWORD:
        sys.exit("Set APP_PASSWORD (it protects the controls).")
    if LIVE:
        if E("CONFIRM_LIVE") != "YES":
            sys.exit("LIVE mode trades real money. Set CONFIRM_LIVE=YES to continue.")
        if CAPITAL > MAX_CAPITAL:
            sys.exit("CAPITAL %.0f exceeds MAX_CAPITAL %.0f (raise MAX_CAPITAL on purpose)." % (CAPITAL, MAX_CAPITAL))
        if not (E("API_KEY") and E("API_SECRET")):
            sys.exit("Set API_KEY and API_SECRET (withdrawals disabled!).")
    bot = Bot()
    threading.Thread(target=run, args=(bot,), daemon=True).start()
    host, port = E("HOST", "127.0.0.1"), int(E("PORT", "8080"))
    print("%s mode. Open http://%s:%d" % ("LIVE" if LIVE else "PAPER", host, port))
    ThreadingHTTPServer((host, port), make_handler(bot)).serve_forever()


if __name__ == "__main__":
    main()
