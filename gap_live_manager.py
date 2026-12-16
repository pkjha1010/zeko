"""
GAPLIVE MANAGER  -  GAP LONG + GAP SHORT.  Self-contained (needs only gap_live_plan.py's plan file).  One trading day = two GitHub jobs (hand-over at JOB_END, GitHub stops a job after 6 hours).
The manager keeps no state of its own: it rebuilds everything from Kite (today's orders, positions, alerts) and the plan file, which it RE-READS whenever the file changes (the GAPS plan step adds its items at 09:30).

    GAPL GAP_LONG   LONG   SL 60 %, TP 40 % (built-in GTT)   entries 09:15-09:29:59 (entry end 09:30:00)   square off 15:25:00   at most 4 open at the same time
    GAPS GAP_SHORT  SHORT  SL 60 %, TP 40 % (built-in GTT)   entries 09:30-13:59:59 (entry end 14:00:00)   square off 15:25:00   at most 3 open; a 4th only while >= 2 of the open shorts are in profit
                                                                                                           or not worse than EXTRA_MIN_PCT (-5 %) of their entry premium
  ("SHORT" = the bearish trade: buy a PUT.  Every order is a BUY of an option; the manager never sells short.)

SAFETY RULES (all checked every POLL_S = 0.3 s)
  1. A BUY order still unfilled ENTRY_WAIT_S after we see it is chased from the LIVE best ask (CHASE_ROUNDS modifies, capped CHASE_CAP_PCT above its first limit price), then CANCELLED.
     After the entry end, while the fund limit / loss stop blocks or the slots are full a waiting BUY is cancelled at once.  A partly filled BUY: the rest is cancelled, the filled quantity is managed.
  2. A stop-loss / target SELL of the GTT that is still waiting STOP_WAIT_S / TP_WAIT_S after we see it is cancelled and the position is squared off at market (then aggressive limits until flat).
  3. MAX OPEN TRADES per strategy (4 long / 3 short, dynamic 4th short): while the slots are full the strategy's alerts are deleted and its waiting BUYs cancelled; a slot freed -> alerts re-created (only setups
     that have not traded and whose level was not crossed meanwhile).  Fills beyond the cap (two alerts at the same moment) -> the LATEST fill is sold at once (tag SHPCAP).
  4. FUND LIMIT: more than FUND_LIMIT_PCT (30) % of the total funds used -> all alerts deleted, waiting BUYs cancelled, re-armed when it is free again; a fill that itself pushes the account above the limit is sold at once (tag SHPFUND).
  5. LOSS STOP: today's loss (realised + open, all SHP positions) above LOSS_STOP_PCT (30) % of the total funds, OR of the premium invested today (the funds figure alone can hardly be reached with 30 % exposure and SL 60 %) -> no more new trades
     (alerts deleted, waiting BUYs cancelled, later fills sold, tag SHPLOSS).  Open trades keep their stop-loss / target / square-off.  LOSS_STOP_PCT=0 switches it off.
  6. ENTRY END of a strategy: its waiting alerts deleted, waiting BUYs cancelled; a BUY placed after that second which still fills is sold at once (SHPLATE).
  7. EXIT (15:25:00 to the second): waiting orders cancelled, positions squared off, THEN GTTs deleted (only for options confirmed flat); a sweep repeats until two clean passes in a row, and at VERIFY_AT 15:28 positions and GTTs are all checked once more.
  8. FINAL_END 15:45: anything left makes the job FAIL (GitHub failure mail).  The hand-over job (JOB_END before FINAL_END) ends quietly.
Scope: only the options of today's plan and orders tagged SHP* are touched (SWG alerts, swing positions are left alone).  SWEEP_ALL=1 also clears every NFO position of the account after the last strategy.
DRY_RUN=1 prints every action and sends nothing.
"""
import os, sys, json, time, threading, requests, pyotp
from datetime import datetime, time as dtime
from urllib.parse import urljoin, urlparse, parse_qs
from zoneinfo import ZoneInfo
from kiteconnect import KiteConnect

PFX = "SHP|"
PLAN = os.environ.get("PLAN_FILE") or "live_plan/plan.json"
DRY_RUN = (os.environ.get("DRY_RUN") or "0") == "1"
PRODUCT = os.environ.get("PRODUCT") or "NRML"


def hhmmss(s):
    h, m, *sec = [int(x) for x in str(s).split(":")]
    return dtime(h, m, sec[0] if sec else 0)


DEFAULT_STRATS = {   # used for anything the plan file does not say
    "GAPL": dict(name="GAP_LONG", entry_end="09:30:00", exit_at="15:25:00", sl_pct=60.0, tp_pct=40.0, max_open=4, chase_pct=5.0, chase_wait_s=0.5),
    "GAPS": dict(name="GAP_SHORT", entry_end="14:00:00", exit_at="15:25:00", sl_pct=60.0, tp_pct=40.0, max_open=3, max_open_extra=4, extra_need=2, extra_min_pct=-5.0, chase_pct=5.0, chase_wait_s=0.5)}
LOSS_STOP_PCT = float(os.environ.get("LOSS_STOP_PCT") or 30)       # stop NEW trades when today's loss is above this % of the base (0 = off)
FINAL_END = hhmmss(os.environ.get("FINAL_END") or "15:45:00")       # all strategies must be clean by now, otherwise the job fails
JOB_END = hhmmss(os.environ.get("JOB_END") or str(FINAL_END))       # this job stops here; if before FINAL_END it is a quiet hand-over to the next job
VERIFY_AT = hhmmss(os.environ.get("VERIFY_AT") or "15:28:00")       # second full check of positions / GTTs / orders after the exit
JOB_START = hhmmss(os.environ.get("JOB_START") or "08:00:00")        # the manager does nothing before this
HOLIDAY_CHECK = hhmmss(os.environ.get("HOLIDAY_CHECK") or "09:00:30")        # first holiday check: the exchange starts its pre-open at 09:00
HOLIDAY_CONFIRM = hhmmss(os.environ.get("HOLIDAY_CONFIRM") or "09:16:30")     # a "closed" answer before this time is only believed from here on (the index quote may not be updated in the pre-open)
POLL_S = float(os.environ.get("POLL_S") or 0.3)
FUNDS_POLL_S = float(os.environ.get("FUNDS_POLL_S") or 2.0)
SWEEP_GAP_S = float(os.environ.get("SWEEP_GAP_S") or 1.0)           # pause between two sweep passes
SWEEP_ALL = (os.environ.get("SWEEP_ALL") or "0") == "1"             # 1 = after the last strategy also sweep EVERY NFO position / waiting NFO order of the account
STOP_WAIT_S = float(os.environ.get("STOP_WAIT_S") or 0.5)           # a stop-loss SELL still unfilled after this many seconds is cancelled and sold at market
TP_WAIT_S = float(os.environ.get("TP_WAIT_S") or 3)                 # a target SELL still unfilled after this many seconds is cancelled and sold at market (-1 = leave it)
ENTRY_WAIT_S = float(os.environ.get("ENTRY_WAIT_S") or 0.5)         # a BUY order still unfilled after this many seconds is chased (BUY_CHASE_PCT > 0) and, if still unfilled ENTRY_WAIT_S later, cancelled
BUY_CHASE = (os.environ.get("BUY_CHASE") or "1") == "1"             # 0 = master switch OFF: a waiting BUY is cancelled after ENTRY_WAIT_S without any modify (the old behaviour)
# A pending BUY is MODIFIED once to a marketable LIMIT priced at most chase_pct % above its own pending limit price (it still fills at the market ask); after that it gets chase_wait_s
# seconds to fill (the price may come back into the limit), then it is cancelled.  Per strategy (DEFAULT_STRATS below: BPB 10 % / 1 s, WRU 5 % / 0.5 s); env override BPB_CHASE_PCT, BPB_CHASE_WAIT_S, WRU_...
BUY_CHASE_PCT = float(os.environ.get("BUY_CHASE_PCT") or 5)         # fallback for a strategy without its own chase_pct
BUY_CHASE_WAIT_S = float(os.environ.get("BUY_CHASE_WAIT_S") or 0.5) # fallback for a strategy without its own chase_wait_s
# --- NEW chase (needs Kite quote data): up to CHASE_ROUNDS modifies, each priced from the LIVE best ask + CHASE_TICKS x round ticks, capped at CHASE_CAP_PCT % above the first limit price.
CHASE_ROUNDS = int(os.environ.get("CHASE_ROUNDS") or 3)             # modifies per BUY order before it is cancelled
CHASE_TICKS = int(os.environ.get("CHASE_TICKS") or 2)               # buffer above the best ask, in ticks of 0.05; round n uses n x this
CHASE_ROUND_WAIT_S = float(os.environ.get("CHASE_ROUND_WAIT_S") or 1.5)   # seconds to let each modified order fill before the next round / cancel
CHASE_CAP_PCT = float(os.environ.get("CHASE_CAP_PCT") or 15)        # worst price we accept: this % above the order's first limit price (the strategy's chase_pct is used if it is higher)
PENDING_HOLD_S = float(os.environ.get("PENDING_HOLD_S") or 5)       # an order in a *PENDING state (modify not yet confirmed) is never touched for this long
QUOTE_GAP_S = float(os.environ.get("QUOTE_GAP_S") or 1.05)          # minimum gap between two /quote calls (Kite limit: 1 per second)
GTT_REBUILD = (os.environ.get("GTT_REBUILD") or "1") == "1"                # 0 = never rebuild the target GTT (only warn)
GTT_SLIP_PCT = float(os.environ.get("GTT_LIMIT_SLIP_PCT") or 2)     # rebuilt target GTT: its SELL limit price is this % below the trigger so it fills (a GTT can only send a LIMIT order)
FUND_LIMIT_PCT = float(os.environ.get("FUND_LIMIT_PCT") or 30)      # 30 = no new order while the account uses more than 30 % of the total funds; a fill that crosses it is sold.  0 = OFF
TOTAL_FUNDS = float(os.environ.get("TOTAL_FUNDS") or 0)             # total funds in Rs (0 = Kite net + utilised debits)
REARM = (os.environ.get("REARM") or "1") == "1"                     # re-create the waiting alerts when the funds are back under the limit
ORDER_PROXY = (os.environ.get("ORDER_PROXY") or "").strip()         # static-IP proxy, e.g. http://user:pass@host:port  (orders only)
PROXIES = {"http": ORDER_PROXY, "https": ORDER_PROXY} if ORDER_PROXY else None

# ---------------------------------------------------------------- shared: Kite login + thin REST client
IST = ZoneInfo("Asia/Kolkata")
BASE = "https://api.kite.trade"


def now_ist():
    return datetime.now(IST).replace(tzinfo=None)          # naive IST wall clock


def log(m):
    print(f"[{now_ist():%H:%M:%S.%f}"[:-3] + f"] {m}", flush=True)


def get_request_token(key, uid, pwd, totp_key):
    s = requests.Session(); s.headers["User-Agent"] = "Mozilla/5.0"
    lu, params = "https://kite.zerodha.com/connect/login", {"v": "3", "api_key": key}
    s.get(lu, params=params, timeout=30)
    r = s.post("https://kite.zerodha.com/api/login", data={"user_id": uid, "password": pwd}, timeout=30)
    r.raise_for_status(); rid = r.json()["data"]["request_id"]
    r = s.post("https://kite.zerodha.com/api/twofa", timeout=30, data={
        "user_id": uid, "request_id": rid, "twofa_value": pyotp.TOTP(totp_key).now(), "twofa_type": "totp", "skip_session": "true"})
    r.raise_for_status()
    url, first = lu, True
    for _ in range(8):
        r = s.get(url, params=params if first else None, allow_redirects=False, timeout=30); first = False
        loc = r.headers.get("Location")
        if not loc: break
        url = urljoin(r.url, loc)
        qs = parse_qs(urlparse(url).query)
        if "request_token" in qs: return qs["request_token"][0]
    raise RuntimeError("request_token not found (open the Kite app login URL once in a browser and check the redirect URL)")


def login(tries=3):
    key, sec = os.environ["KITE_API_KEY"].strip(), os.environ["KITE_API_SECRET"].strip()
    uid, pwd = os.environ["ZERODHA_USER_ID"].strip(), os.environ["ZERODHA_PASSWORD"].strip()
    tk = os.environ["ZERODHA_TOTP_KEY"].strip().replace(" ", "")
    last = None
    for i in range(1, tries + 1):
        try:
            kite = KiteConnect(api_key=key)
            d = kite.generate_session(get_request_token(key, uid, pwd, tk), api_secret=sec)
            kite.set_access_token(d["access_token"])
            log("Kite login OK"); return kite, key, d["access_token"]
        except Exception as e:
            last = e; log(f"login attempt {i}/{tries} failed: {e}"); time.sleep(5)
    raise last


class K:
    """Kite REST with one persistent connection (keep-alive = no new TLS handshake per order)."""
    def __init__(self, key, token):
        self.s = requests.Session()
        self.s.headers.update({"X-Kite-Version": "3", "Authorization": f"token {key}:{token}"})
        self.s.mount("https://", requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=16))
        self.qlock, self.qlast = threading.Lock(), 0.0          # Kite allows about 1 /quote request per second: all quote calls share one throttle

    def call(self, method, path, tries=1, **kw):
        last = None
        for i in range(tries):
            try:
                if path.startswith("/quote"):
                    with self.qlock:
                        gap = QUOTE_GAP_S - (time.time() - self.qlast)
                        if gap > 0: time.sleep(gap)
                        self.qlast = time.time()
                if PROXIES and method != "GET" and path.startswith("/orders"): kw["proxies"] = PROXIES     # only order calls need the whitelisted IP
                r = self.s.request(method, BASE + path, timeout=10, **kw)
                try: j = r.json()
                except Exception: j = {"status": "error", "message": r.text[:200]}
                if r.status_code == 200 and j.get("status") == "success": return True, j.get("data")
                last = j.get("message") or str(j)[:200]
                if r.status_code in (400, 403): break          # rejected - retrying will not help
            except Exception as e:
                last = str(e)
            time.sleep(0.15)
        return False, last


def tick(x):
    return round(round(x / 0.05) * 0.05, 2)


def as_dt(v):
    if v is None or v == "": return None
    if isinstance(v, datetime): return v.replace(tzinfo=None)
    try: return datetime.strptime(str(v)[:19], "%Y-%m-%d %H:%M:%S")
    except Exception: return None


class Manager:
    # an order in one of these states is still waiting at Zerodha / the exchange
    OPEN_STATES = ("OPEN", "TRIGGER PENDING", "PUT ORDER REQ RECEIVED", "VALIDATION PENDING", "MODIFY VALIDATION PENDING", "MODIFY PENDING", "OPEN PENDING", "AMO REQ RECEIVED")
    WAIT_SELL_STATES = tuple(x for x in OPEN_STATES if x != "TRIGGER PENDING")      # a trigger-pending order is waiting for its trigger on purpose

    def __init__(self, k, plan):
        self.k, self.lock = k, threading.RLock()
        self.strats = {c: dict(r) for c, r in DEFAULT_STRATS.items()}            # both strategies always (the GAPS plan step may come later)
        for c, r in (plan.get("strategies") or {}).items(): self.strats[c] = dict(DEFAULT_STRATS.get(c, {}), **r)
        for c, r in self.strats.items(): r["_entry_end"], r["_exit_at"] = hhmmss(r["entry_end"]), hhmmss(r["exit_at"])
        self.items = {}
        for i in plan["items"]:                         # one option = one strategy (the plan guarantees it)
            if i["option"] in self.items: continue
            self.items[i["option"]] = dict(i, strategy=i.get("strategy") or "GAPL")
        self.gtt_busy = set()                           # options whose target GTT is being checked / rebuilt right now
        self.seen, self.trades = set(), {}              # order ids handled; option -> trade dict
        self.bought = set()                             # options whose entry order was seen (the alert has fired - it must not be re-created)
        self.armed = {s for s, i in self.items.items() if i.get("alert")}     # options whose alert is believed to be waiting (corrected from Kite in bootstrap)
        self.entry_done, self.clean, self.holiday_checked, self.stop = set(), {}, False, False
        self.open_seen, self.cancel_tries, self.stop_handled = {}, {}, set()
        self.chased = {}                                # BUY order id -> time of its LAST price modify
        self.chase_n, self.chase_base, self.chase_queue = {}, {}, {}     # order id -> rounds done / first limit price seen; orders waiting for the next batched quote
        self.busy = set()
        self.blocked, self.used, self.total, self.limit, self.last_funds = False, 0.0, 0.0, 0.0, 0.0
        self.final = False                              # True after the last strategy is finished (only then SWEEP_ALL applies)
        self.caps = {c: int(r.get("max_open") or 0) for c, r in self.strats.items() if int(r.get("max_open") or 0) > 0}     # strategy -> max positions open at the same time
        self.kept = {c: set() for c in self.caps}       # options that hold one of the allowed slots
        self.loss_stopped, self.loss_now, self.invested, self.last_pos = False, 0.0, 0.0, {}
        self.plan_mtime = os.path.getmtime(PLAN) if os.path.exists(PLAN) else 0
        self.slot_block, self.missed = {}, set()        # strategy -> True while its slots are full; options whose entry level was already crossed when we wanted to re-arm

    # ------------------------------------------------------------ plan file re-read (the GAPS plan step writes its items at 09:30)
    def reload_plan(self):
        if not os.path.exists(PLAN): return
        try:
            mt = os.path.getmtime(PLAN)
            if mt == self.plan_mtime: return
            plan = json.load(open(PLAN)); self.plan_mtime = mt
        except Exception as e:
            log(f"plan reload skipped: {e!r}"); return
        if plan.get("trade_day") and plan["trade_day"] != str(now_ist().date()): return
        new = []
        with self.lock:
            for c, r in (plan.get("strategies") or {}).items():
                if c not in self.strats or c not in plan.get("strategies", {}): self.strats[c] = dict(DEFAULT_STRATS.get(c, {}), **r)
                self.strats[c]["_entry_end"], self.strats[c]["_exit_at"] = hhmmss(self.strats[c]["entry_end"]), hhmmss(self.strats[c]["exit_at"])
                if c not in self.caps and int(self.strats[c].get("max_open") or 0) > 0: self.caps[c] = int(self.strats[c]["max_open"]); self.kept[c] = set()
            for i in plan.get("items") or []:
                o = i["option"]
                if o in self.items and (o in self.bought or o in self.trades): continue
                self.items[o] = dict(i, strategy=i.get("strategy") or "GAPL")
                if i.get("alert"): self.armed.add(o)
                new.append(o)
        if new: log(f"plan reloaded: {len(new)} new / updated options: " + ", ".join(f"{self.items[o]['strategy']} {self.items[o]['stock']} {o}" for o in new))

    # ------------------------------------------------------------ small helpers
    def cfg(self, sym): return self.strats.get((self.items.get(sym) or {}).get("strategy") or "", {})
    def strategy_of(self, sym): return (self.items.get(sym) or {}).get("strategy")
    def entry_end(self, sym): return self.cfg(sym).get("_entry_end", dtime(9, 30)) if sym in self.items else dtime(23, 59)
    def exit_at(self, sym): return self.cfg(sym).get("_exit_at", dtime(15, 25))

    def in_scope(self, row):
        """An order / position row of today's plan options or tagged SHP*.  After the last strategy: SWEEP_ALL=1 -> every NFO row."""
        if SWEEP_ALL and self.final and row.get("exchange") == "NFO": return True
        return row.get("tradingsymbol") in self.items or str(row.get("tag") or "").startswith("SHP")

    def claim(self, sym):
        with self.lock:
            if sym in self.busy: return False
            self.busy.add(sym); return True

    def release(self, sym):
        with self.lock: self.busy.discard(sym)

    # ------------------------------------------------------------ orders (REST)
    def place(self, **p):
        if DRY_RUN: log(f"DRY order {p}"); return "DRY"
        t0 = time.time()
        ok, d = self.k.call("POST", "/orders/regular", tries=3, data=p)
        log(f"order {p['transaction_type']} {p['order_type']} {p['tradingsymbol']} -> {'OK ' + str(d.get('order_id')) if ok else 'FAILED ' + str(d)} ({(time.time() - t0) * 1000:.0f} ms)")
        return d["order_id"] if ok else None

    # ------------------------------------------------------------ a BUY fill is noticed
    def on_order(self, o):
        try:
            sym = o.get("tradingsymbol")
            if sym not in self.items or o.get("transaction_type") != "BUY": return
            self.bought.add(sym); self.armed.discard(sym)          # the alert has fired (a rejected BUY stays "bought" on purpose: re-creating the alert would fire it again at once and be rejected again)
            st = o.get("status")
            if st == "REJECTED":
                with self.lock:
                    rk = "rej:" + str(o.get("order_id"))
                    first = rk not in self.seen; self.seen.add(rk)
                if first: log(f"{sym}: !!! BUY {o.get('order_id')} REJECTED by Zerodha (qty {o.get('quantity')}, price {o.get('price')}): {o.get('status_message') or o.get('status_message_raw') or 'no reason given'}")
                return
            if not (st == "COMPLETE" or (st == "CANCELLED" and int(o.get("filled_quantity") or 0) > 0)): return
            oid = str(o.get("order_id"))
            with self.lock:
                if oid in self.seen: return
                self.seen.add(oid)
            self.entered(sym, o)
        except Exception as e:
            log(f"on_order error: {e!r}")

    def entered(self, sym, o):
        qty = int(o.get("filled_quantity") or self.items[sym]["qty"])
        px = float(o.get("average_price") or 0)
        ft = as_dt(o.get("order_timestamp")) or as_dt(o.get("exchange_timestamp")) or now_ist()      # PLACED time decides
        if px <= 0: px = float(self.items[sym]["close_price"]); log(f"{sym}: fill price missing, using close {px}")
        late = ft.time() >= self.entry_end(sym)
        with self.lock:
            tr = self.trades.get(sym)
            if tr and not tr["closed"]:                 # a second fill of the same option (partial fills): average in
                tot = tr["qty"] + qty; tr["entry"] = (tr["entry"] * tr["qty"] + px * qty) / tot; tr["qty"] = tot
                log(f"{sym}: another fill {qty} @ {px} -> total {tot} @ {tr['entry']:.2f}")
                c0 = self.cfg(sym)
                if GTT_REBUILD and c0.get("tp_pct") and not c0.get("sl_pct"): threading.Thread(target=self.ensure_gtt, args=(sym,), daemon=True).start()      # the quantity changed: the target GTT must follow
                return
            tr = dict(sym=sym, qty=qty, entry=px, fill=ft, closed=False, strat=self.strategy_of(sym), exit_at=self.exit_at(sym))
            self.trades[sym] = tr
        c = self.cfg(sym)
        if late:
            log(f"{sym}: [{tr['strat']}] entry placed {ft:%H:%M:%S} is after {c.get('entry_end')} -> selling at once")
            self.close_now(tr, "SHPLATE"); return
        if not self.take_slot(tr["strat"], sym):
            log(f"{sym}: [{tr['strat']}] more than {self.caps.get(tr['strat'])} trades open at the same time -> this later fill is sold at once")
            self.close_now(tr, "SHPCAP"); return
        if self.loss_stopped:
            log(f"{sym}: [{tr['strat']}] loss stop is active -> this fill is sold at once"); self.close_now(tr, "SHPLOSS"); return
        if FUND_LIMIT_PCT > 0 and not DRY_RUN:
            r = self.read_funds()
            if r and r[1] > 0 and r[0] > r[1] * FUND_LIMIT_PCT / 100:
                log(f"{sym}: [{tr['strat']}] used Rs {r[0]:,.0f} is above {FUND_LIMIT_PCT:g}% of Rs {r[1]:,.0f} after this fill -> sold at once"); self.close_now(tr, "SHPFUND"); return
        log(f"{sym}: [{tr['strat']}] ENTRY {qty} @ {px} placed {ft:%H:%M:%S} -> "
            + (f"target {px * (1 + c.get('tp_pct', 60) / 100):.2f}" if c.get("tp_pct") else "no target")
            + (f", stop-loss {px * (1 - c.get('sl_pct', 0) / 100):.2f}" if c.get("sl_pct") else ", no stop-loss") + f", square off {tr['exit_at']}")
        if GTT_REBUILD and c.get("tp_pct") and not c.get("sl_pct"):      # target-only strategy (BPB): after EVERY entry make sure the GTT exists, has the quantity really held and a target from the real fill price - else rebuild it
            threading.Thread(target=self.ensure_gtt, args=(sym,), daemon=True).start()
        elif self.chased.get(str(o.get("order_id")), -1) > 0 and (c.get("tp_pct") or c.get("sl_pct")):      # other layouts: only the old warning
            threading.Thread(target=self.check_gtt, args=(sym,), daemon=True).start()

    def cap_now(self, code, held):
        """Slots allowed now.  Base max_open; the strategy's max_open_extra while the base is full AND at least extra_need of the open trades are in profit or not worse than extra_min_pct % of the entry premium."""
        cap = self.caps.get(code) or 0
        r = self.strats.get(code, {}); extra = int(r.get("max_open_extra") or 0)
        if not cap or extra <= cap or len(held) < cap: return cap
        need, lim = int(r.get("extra_need") or 2), float(r.get("extra_min_pct", -5.0))
        good = 0
        for s in held:
            tr = self.trades.get(s)
            if not tr or tr["closed"] or not tr.get("entry"): continue
            ltp = float(self.quote(s).get("last_price") or 0)
            if ltp > 0 and (ltp / tr["entry"] - 1) * 100 >= lim: good += 1
        ok = good >= need
        if ok != getattr(self, "_extra_" + code, None):
            setattr(self, "_extra_" + code, ok); log(f"[{code}] {good} of {len(held)} open trades are in profit or within {lim:g}% -> " + (f"{extra}th trade ALLOWED" if ok else f"cap stays {cap}"))
        return extra if ok else cap

    def take_slot(self, code, sym):
        """True when this option may be a trade of `code` (max_open not exceeded).  Slots are counted from the REAL positions (a target hit by the GTT frees its slot)."""
        cap0 = self.caps.get(code)
        if not cap0: return True
        pos = self.positions()
        held = {s for s, legs in (pos or {}).items() if sum(l["qty"] for l in legs) != 0 and s != sym and s in self.strategy_syms(code)} if pos is not None else None
        cap = self.cap_now(code, held if held is not None else set(self.kept[code]) - {sym})
        with self.lock:
            kept = self.kept[code]
            if held is not None: kept &= held
            if len(kept) >= cap: return False
            kept.add(sym); snap = set(kept)
        cap2 = self.cap_now(code, snap)                              # the dynamic cap with THIS trade counted (a 3rd short with 2 others in profit leaves room for a 4th)
        full = len(snap) >= cap2
        if full and not DRY_RUN: threading.Thread(target=self.block_slots, args=(code,), daemon=True).start()     # the slots are full: stop the other alerts at once
        return True

    def block_slots(self, code):
        with self.lock:
            if self.slot_block.get(code): return
            self.slot_block[code] = True
        log(f"[{code}] {self.caps[code]} trades open (the maximum) -> waiting alerts deleted, waiting BUY orders cancelled until a position closes")
        self.delete_alerts(code); self.cancel_waiting(side="BUY", syms=self.strategy_syms(code))

    # ------------------------------------------------------------ positions, GTT, waiting orders
    def positions(self):
        """{option: [open legs]} of every non-zero net position, or None if Kite could not be read."""
        ok, d = self.k.call("GET", "/portfolio/positions", tries=3)
        if not ok or not isinstance(d, dict): return None
        out = {}
        for p in d.get("net", []) or []:
            q = int(p.get("quantity") or 0)
            if q: out.setdefault(p["tradingsymbol"], []).append(dict(tradingsymbol=p["tradingsymbol"], qty=q, product=p.get("product") or PRODUCT, exchange=p.get("exchange") or "NFO",
                                                                      average_price=float(p.get("average_price") or 0)))
        return out

    def drop_gtt(self, sym):
        """Delete the ATO's built-in GTT (target / stop-loss) for this option so it cannot trigger after we square off."""
        if DRY_RUN: log(f"DRY delete active GTTs of {sym}"); return 0
        ok, rows = self.k.call("GET", "/gtt/triggers", tries=2)
        if not ok: log(f"{sym}: cannot list GTTs: {rows}"); return 0
        n = 0
        for g in rows or []:
            if g.get("status") == "active" and (g.get("condition") or {}).get("tradingsymbol") == sym:
                ok2, d = self.k.call("DELETE", f"/gtt/triggers/{g['id']}", tries=2); n += ok2
                if not ok2: log(f"{sym}: GTT {g['id']} delete failed: {d}")
        if n: log(f"{sym}: GTT removed: {n}")
        return n

    def cancel_waiting(self, sym=None, side=None, syms=None):
        """Cancel waiting orders.  sym: every waiting order of that option (a waiting stop-loss limit order RESERVES the quantity, so a new sell is refused until it is cancelled).
        syms: every waiting order of those options.  none given: every waiting order in scope.  side limits it to BUY or SELL."""
        ok, rows = self.k.call("GET", "/orders", tries=2)
        if not ok: log(f"cannot read the order book: {rows}"); return 0
        n = 0
        for o in rows or []:
            if str(o.get("status", "")).upper() not in self.OPEN_STATES: continue
            if sym and o.get("tradingsymbol") != sym: continue
            if syms is not None and o.get("tradingsymbol") not in syms: continue
            if side and o.get("transaction_type") != side: continue
            if not sym and syms is None and not self.in_scope(o): continue
            if DRY_RUN: log(f"DRY cancel waiting {o.get('transaction_type')} {o.get('tradingsymbol')} {o.get('order_id')}"); continue
            ok2, d = self.k.call("DELETE", f"/orders/{o.get('variety') or 'regular'}/{o['order_id']}", tries=2); n += int(ok2)
            log(f"{o.get('tradingsymbol')}: waiting {o.get('transaction_type')} {o['order_id']} ({o.get('order_type')} {o.get('price')}) -> cancel " + ("OK" if ok2 else f"failed: {d}"))
        if n: time.sleep(0.15)
        return n

    def quote(self, sym):
        ok, d = self.k.call("GET", "/quote", tries=2, params=[("i", f"NFO:{sym}")])
        return ((d or {}).get(f"NFO:{sym}") or {}) if ok else {}

    def close_order(self, leg, tag, attempt):
        """One order that closes one open leg (qty > 0 -> SELL, qty < 0 -> BUY).  Attempts 1-2: MARKET with automatic market protection.
        From attempt 3: a LIMIT priced THROUGH the best bid (SELL) / ask (BUY) by 3 % x (attempt - 2), so it fills even when the market order keeps turning into a waiting limit order."""
        sym, q = leg["tradingsymbol"], abs(int(leg["qty"])); side = "SELL" if leg["qty"] > 0 else "BUY"
        common = dict(variety="regular", exchange=leg["exchange"], tradingsymbol=sym, transaction_type=side, quantity=q, product=leg["product"], validity="DAY", tag=tag)
        if attempt > 2 and not DRY_RUN:
            qt = self.quote(sym); depth = qt.get("depth") or {}
            best = float((((depth.get("buy" if side == "SELL" else "sell")) or [{}])[0]).get("price") or 0) or float(qt.get("last_price") or 0)
            if best > 0:
                slip = 0.03 * (attempt - 2)
                price = tick(max(0.05, best * (1 - slip))) if side == "SELL" else tick(best * (1 + slip))
                return self.place(order_type="LIMIT", price=price, **common)
            log(f"{sym}: no quote for an aggressive limit price - market order again")
        return self.place(order_type="MARKET", market_protection=-1, **common)

    def flatten(self, sym, fallback_qty, tag, tries=6):
        """Make the position zero: cancel every waiting order of the option, close what is open, check it really went flat, repeat if not."""
        for attempt in range(1, tries + 1):
            if not DRY_RUN: self.cancel_waiting(sym)
            if DRY_RUN: legs = [dict(tradingsymbol=sym, qty=fallback_qty, product=PRODUCT, exchange="NFO")] if fallback_qty else []
            else:
                pos = self.positions()
                if pos is None and not fallback_qty:          # unknown is NOT flat: the GTT must not be removed on a guess
                    log(f"{sym}: positions unavailable - trying again"); time.sleep(0.3); continue
                if pos is None: legs = [dict(tradingsymbol=sym, qty=fallback_qty, product=PRODUCT, exchange="NFO")] if fallback_qty else []; log(f"{sym}: positions unavailable, using stored qty {fallback_qty}")
                else: legs = pos.get(sym, [])
            if not legs: log(f"{sym}: nothing open" + (" (already closed)" if attempt == 1 else " - flat")); return True
            sent = [self.close_order(l, tag, attempt) for l in legs]
            if "DRY" in sent: return True
            if not all(sent): time.sleep(0.3); continue
            t0 = time.time()
            while time.time() - t0 < 2.0:                               # wait for the fill; a market order can turn into a waiting limit order
                time.sleep(0.3)
                pos = self.positions()
                if pos is not None and not pos.get(sym): log(f"{sym}: position closed (attempt {attempt})"); return True
            log(f"{sym}: still open after close attempt {attempt}/{tries} - cancelling the waiting order and closing again, more aggressively")
        log(f"{sym}: !!! COULD NOT CLOSE the position - close it by hand in Kite"); return False

    def close_then_drop(self, sym, qty, tag):
        """Close the position FIRST.  The GTT is removed only after the option is confirmed flat; if the close fails it stays as protection."""
        if self.flatten(sym, qty, tag): self.drop_gtt(sym); return True
        log(f"{sym}: position not confirmed closed -> GTT NOT removed")
        return False

    def close_now(self, tr, tag):
        with self.lock:
            if tr["closed"]: return
            tr["closed"] = True
        if not self.claim(tr["sym"]): return                           # a sweep is already closing this option
        try:
            t0 = time.time()
            self.close_then_drop(tr["sym"], tr["qty"], tag)
            log(f"{tr['sym']}: [{tr.get('strat')}] exit sequence ({tag}) done in {(time.time() - t0) * 1000:.0f} ms")
        finally:
            self.release(tr["sym"])

    def close_untracked(self, sym, tag):
        """A position / waiting stop-loss of a plan option whose BUY we never noticed: same exit sequence."""
        if not self.claim(sym): return
        try:
            self.close_then_drop(sym, 0, tag)
        finally:
            self.release(sym)

    def due_exits(self):
        t = now_ist().time()
        with self.lock:
            due = [tr for tr in self.trades.values() if not tr["closed"] and t >= tr["exit_at"]]
        for tr in due: threading.Thread(target=self.close_now, args=(tr, "SHPEXIT"), daemon=True).start()

    # ------------------------------------------------------------ alerts
    def my_alerts(self):
        ok, rows = self.k.call("GET", "/alerts", tries=3, params={"status": "enabled", "page_size": 100})
        if not ok: return None
        return [a for a in (rows or []) if str(a.get("name", "")).startswith(PFX) and a.get("status") == "enabled"]

    def delete_alerts(self, strat=None):
        """Delete every waiting SHP| alert (of one strategy when strat is given: SHP|WRL|...).  Returns how many were found."""
        rows = self.my_alerts()
        pre = f"{PFX}{strat}|" if strat else PFX
        ids = [a["uuid"] for a in (rows or []) if str(a.get("name", "")).startswith(pre)]
        names = {a["uuid"]: a["name"] for a in (rows or [])}
        if DRY_RUN: log(f"DRY delete {len(ids)} waiting alerts ({strat or 'all'})"); return 0
        for i in range(0, len(ids), 50): self.k.call("DELETE", "/alerts", tries=3, params=[("uuid", u) for u in ids[i:i + 50]])
        if ids:
            gone = {n for n in (names[u] for u in ids)}
            with self.lock: self.armed -= {s for s, it in self.items.items() if it.get("alert") in gone}
            log(f"deleted {len(ids)} waiting {PFX}{strat or ''} alerts")
        return len(ids)

    def delete_alert(self, sym):
        it = self.items.get(sym) or {}
        rows = self.my_alerts()
        ids = [a["uuid"] for a in (rows or []) if a.get("name") == it.get("alert")]
        if not ids: self.armed.discard(sym); return False
        if DRY_RUN: log(f"DRY delete alert {it.get('alert')}"); return False
        ok, d = self.k.call("DELETE", "/alerts", tries=3, params=[("uuid", u) for u in ids])
        if ok: self.armed.discard(sym)
        return ok

    def arm(self, sym):
        it = self.items[sym]
        if not it.get("alert_data"): return False
        if DRY_RUN: log(f"DRY re-create alert {it['alert']}"); return True
        ok, d = self.k.call("POST", "/alerts", tries=2, data=it["alert_data"])
        log(f"re-created alert {it['alert']}: " + ("OK" if ok else f"FAILED {d}"))
        if ok: self.armed.add(sym)
        return ok

    def strategy_syms(self, code): return {s for s, i in self.items.items() if i["strategy"] == code}

    def close_entries(self, code):
        """ENTRY END of a strategy: its waiting alerts deleted, its waiting BUY orders cancelled."""
        self.delete_alerts(code)
        n = self.cancel_waiting(side="BUY", syms=self.strategy_syms(code))
        self.armed -= self.strategy_syms(code)
        log(f"[{code}] entry time over ({self.strats[code]['entry_end']}): alerts deleted, waiting BUY orders cancelled: {n}")

    # ------------------------------------------------------------ fund limit
    def read_funds(self):
        ok, d = self.k.call("GET", "/user/margins/equity", tries=2)
        if not ok or not isinstance(d, dict): return None
        used = float((d.get("utilised") or {}).get("debits") or 0)
        net = float(d.get("net") or (d.get("available") or {}).get("live_balance") or 0)
        total = TOTAL_FUNDS if TOTAL_FUNDS > 0 else net + used
        return used, total

    def check_funds(self):
        """Fund limit: above FUND_LIMIT_PCT % of the total funds no new order may be placed - waiting alerts are deleted, waiting BUYs cancelled; re-armed when funds are free again."""
        if FUND_LIMIT_PCT <= 0: return                                          # fund limit switched off
        r = self.read_funds()
        if r is None: log("funds could not be read - keeping the last state"); return
        used, total = r; limit = total * FUND_LIMIT_PCT / 100
        self.used, self.total, self.limit = used, total, limit
        over = total > 0 and used > limit
        if over and not self.blocked:
            self.blocked = True
            log(f"FUND LIMIT: used Rs {used:,.0f} is above {FUND_LIMIT_PCT:g}% of Rs {total:,.0f} (= Rs {limit:,.0f}) -> NEW ORDERS STOPPED: deleting waiting alerts and cancelling waiting BUY orders")
            self.delete_alerts(); self.cancel_waiting(side="BUY")
        elif not over and self.blocked:
            self.blocked = False; log(f"FUND LIMIT: used Rs {used:,.0f} is back within {FUND_LIMIT_PCT:g}% (Rs {limit:,.0f}) -> new orders allowed again")
        if not over and total > 0:                                              # HEADROOM: a waiting alert whose trade would push the account above the limit is deleted BEFORE it can fire
            for sym in sorted(self.armed):
                it = self.items.get(sym)
                if it and used + it["cost"] > limit and self.delete_alert(sym): log(f"FUND LIMIT: used Rs {used:,.0f} + {sym} Rs {it['cost']:,.0f} would be above Rs {limit:,.0f} -> its alert is deleted (re-created when there is room)")
        if not over and REARM and total > 0 and not self.loss_stopped:
            t = now_ist().time()
            for sym, it in sorted(self.items.items(), key=lambda x: x[1]["cost"]):
                if sym in self.bought or sym in self.armed or it["strategy"] in self.entry_done or t >= self.entry_end(sym) or not it.get("alert_data"): continue
                if used + it["cost"] <= limit: self.arm(sym)          # this trade, if it fired now, would still keep the account within the limit

    # ------------------------------------------------------------ loss stop
    def check_loss(self):
        """Today's loss of the SHP positions (Kite 'pnl' = realised + open) above LOSS_STOP_PCT % of the base -> no more new trades.  Open trades keep their exits."""
        if LOSS_STOP_PCT <= 0 or self.loss_stopped: return
        ok, d = self.k.call("GET", "/portfolio/positions", tries=2)
        if not ok or not isinstance(d, dict): return
        pnl = sum(float(p.get("pnl") or 0) for p in d.get("net", []) or [] if self.in_scope(p))
        with self.lock: self.invested = max(self.invested, sum(float(t["entry"]) * t["qty"] for t in self.trades.values()))
        self.loss_now = -pnl if pnl < 0 else 0.0
        hit = None
        if self.total > 0 and self.loss_now > self.total * LOSS_STOP_PCT / 100: hit = f"{LOSS_STOP_PCT:g}% of the total funds Rs {self.total:,.0f}"        # your rule: loss above 30 % of the fund
        elif self.invested > 0 and self.loss_now > self.invested * LOSS_STOP_PCT / 100: hit = f"{LOSS_STOP_PCT:g}% of the premium invested today Rs {self.invested:,.0f}"   # the same % of the money really at work (reachable)
        if hit:
            self.loss_stopped = True
            log(f"LOSS STOP: today's loss Rs {self.loss_now:,.0f} is above {hit} -> NO MORE NEW TRADES: deleting waiting alerts, cancelling waiting BUY orders")
            self.delete_alerts(); self.cancel_waiting(side="BUY")

    # ------------------------------------------------------------ max open trades
    def crossed(self, it):
        """True when the entry level was already touched today (price now OR the day's low/high since 09:15).  A re-created alert would then fire at once / on a setup that is no longer untouched."""
        ok, d = self.k.call("GET", "/quote", tries=2, params=[("i", f"NSE:{it['stock']}")])
        q = ((d or {}).get(f"NSE:{it['stock']}") or {}) if ok else {}
        px = float(q.get("last_price") or 0); o = q.get("ohlc") or {}
        lo, hi = float(o.get("low") or 0), float(o.get("high") or 0)
        if px <= 0: return True                                                  # no price: do not risk a late entry
        if it["direction"] == "SHORT": return px <= it["ref"] or (lo > 0 and lo <= it["ref"])
        return px >= it["ref"] or (hi > 0 and hi >= it["ref"])

    def check_slots(self):
        """Every FUNDS_POLL_S: count the open positions of each capped strategy; slots full -> block its alerts, a slot free -> re-create the waiting alerts."""
        if not self.caps: return
        pos = self.positions()
        if pos is None: log("slots: positions could not be read - keeping the last state"); return
        self.last_pos = pos; self.check_loss()
        t = now_ist().time()
        for code, cap in self.caps.items():
            held = {s for s in self.strategy_syms(code) if sum(l["qty"] for l in pos.get(s, [])) != 0}
            with self.lock: self.kept[code] = (self.kept[code] & held) | held
            if code in self.entry_done or t < dtime(9, 14, 30): continue
            cap = self.cap_now(code, held)
            if len(held) >= cap:
                self.block_slots(code); continue
            if self.slot_block.get(code):
                self.slot_block[code] = False
                log(f"[{code}] only {len(held)} of {cap} slots used -> new entries allowed again")
            if not REARM or self.blocked or self.loss_stopped: continue                               # (while the optional fund limit blocks, the fund check owns the alerts)
            for sym in sorted(self.strategy_syms(code)):
                it = self.items[sym]
                if sym in self.bought or sym in self.armed or sym in self.missed or not it.get("alert_data") or t >= self.entry_end(sym): continue
                if FUND_LIMIT_PCT > 0 and self.total > 0 and self.used + it["cost"] > self.limit: continue         # no room under the fund limit now (the fund check re-arms it when there is)
                if self.crossed(it): self.missed.add(sym); log(f"{sym}: [{code}] entry level {it['ref']} already crossed while the slots were full -> setup skipped"); continue
                self.arm(sym)

    # ------------------------------------------------------------ market checks
    def market_open_today(self):
        """True unless the NIFTY 50 quote CLEARLY shows no trade today (unknown / unreadable date = open, keep managing)."""
        ok, d = self.k.call("GET", "/quote", tries=3, params=[("i", "NSE:NIFTY 50")])
        if not ok or not d: return True
        q = d.get("NSE:NIFTY 50") or {}
        days = set()
        for key in ("timestamp", "last_trade_time"):
            dt = as_dt(q.get(key))
            if dt and dt.year > 2000: days.add(dt.date())
        log(f"holiday check: NIFTY quote timestamp={q.get('timestamp')!r} last_trade_time={q.get('last_trade_time')!r} last_price={q.get('last_price')!r}")
        if not days: return True
        return now_ist().date() in days

    def chase_cfg(self, sym):
        """(max % above the pending limit price, seconds to wait after the modify) of the strategy of this option.  Env BPB_CHASE_PCT / BPB_CHASE_WAIT_S ... win over the built-in values."""
        code, c = self.strategy_of(sym) or "", self.cfg(sym)
        return (float(os.environ.get(f"{code}_CHASE_PCT") or c.get("chase_pct", BUY_CHASE_PCT)), float(os.environ.get(f"{code}_CHASE_WAIT_S") or c.get("chase_wait_s", BUY_CHASE_WAIT_S)))

    def process_chase(self):
        """ONE /quote call for every BUY waiting to be chased (keeps within Kite's 1 request/second), then each order is modified from the live depth."""
        if not self.chase_queue: return
        batch, self.chase_queue = self.chase_queue, {}
        syms = sorted({s for _, s in batch.values()})
        ok, d = self.k.call("GET", "/quote", tries=1, params=[("i", f"NFO:{s}") for s in syms])
        qs = d if ok and isinstance(d, dict) else {}
        if not ok: log(f"chase: quote failed ({d}) - the orders are chased from their own price")
        for oid, (o, sym) in batch.items():
            try: self.chase_one(o, sym, oid, qs.get(f"NFO:{sym}") or {})
            except Exception as e: log(f"{sym}: chase error {e!r}")

    def chase_one(self, o, sym, oid, q):
        """Round n (1..CHASE_ROUNDS): modify the unfilled BUY to LIMIT = live best ask + CHASE_TICKS x n ticks, never above CHASE_CAP_PCT % over its first limit price.
        Ask above that cap = the option ran away: cancel (no chasing at any price)."""
        cur = float(o.get("price") or 0)
        depth = q.get("depth") or {}
        bid = float((((depth.get("buy")) or [{}])[0]).get("price") or 0)
        ask = float((((depth.get("sell")) or [{}])[0]).get("price") or 0)
        ltp = float(q.get("last_price") or 0)
        ref = ask or ltp or cur                                         # live ask first; then last price; last resort the order's own price
        n = self.chase_n.get(oid, 0) + 1
        base = self.chase_base.setdefault(oid, cur if cur > 0 else ref)
        cap = tick(base * (1 + max(CHASE_CAP_PCT, self.chase_cfg(sym)[0]) / 100)) if base > 0 else 0
        if ref <= 0:
            log(f"{sym}: BUY {oid} unfilled and no price at all -> cancel"); self.cancel_buy(o, sym, oid); return
        if cap > 0 and ask > cap:
            log(f"{sym}: BUY {oid} first limit {base} | bid {bid} ask {ask} ltp {ltp}: ask is above the cap {cap} (+{max(CHASE_CAP_PCT, self.chase_cfg(sym)[0]):g} %) -> option ran away, cancel"); self.cancel_buy(o, sym, oid); return
        new = tick(ref + 0.05 * CHASE_TICKS * n)
        if cap > 0: new = min(new, cap)
        self.chase_n[oid] = n; self.chased[oid] = time.time()
        if new <= cur:
            log(f"{sym}: BUY {oid} round {n}/{CHASE_ROUNDS}: limit {cur} already at / above ask {ask} (bid {bid} ltp {ltp}) -> waiting in the queue, no modify"); return
        if DRY_RUN: log(f"DRY modify unfilled BUY {sym} {oid} -> LIMIT {new}"); return
        ok, d = self.k.call("PUT", f"/orders/{o.get('variety') or 'regular'}/{oid}", tries=1, data=dict(order_type="LIMIT", price=new))
        log(f"{sym}: BUY {oid} round {n}/{CHASE_ROUNDS} ({o.get('status')}): limit {cur} | bid {bid} ask {ask} ltp {ltp} -> modify to LIMIT {new} (cap {cap}) " + ("OK" if ok else f"not done ({d})"))

    def cancel_buy(self, o, sym, oid):
        self.cancel_tries[oid] = self.cancel_tries.get(oid, 0) + 1
        if DRY_RUN: log(f"DRY cancel unfilled BUY {sym} {oid}"); self.cancel_tries[oid] = 99; return
        ok, d = self.k.call("DELETE", f"/orders/{o.get('variety') or 'regular'}/{oid}", tries=1)
        log(f"{sym}: BUY {oid} cancel " + ("OK" if ok else f"not done ({d}) - may have filled just now"))

    def chase(self, o, sym, oid):          # OLD one-shot chase (+pct on its own price) - no longer called, kept for reference
        """The BUY waits (market order turned into a limit order that the price ran away from): MODIFY it to a marketable LIMIT at most BUY_CHASE_PCT % above its own pending limit price
        (no Kite quote permission needed; if the order shows no price the quote is tried).  A limit BUY fills at the market ask, so the cap is only the worst price we accept.
        True = modify sent (the order gets BUY_CHASE_WAIT_S more); False = nothing sent (price unknown / modify refused) -> the caller cancels."""
        ref, src = float(o.get("price") or 0), "its pending limit price"
        if ref <= 0:
            q = self.quote(sym); depth = q.get("depth") or {}
            ref = float((((depth.get("sell")) or [{}])[0]).get("price") or 0) or float(q.get("last_price") or 0); src = "the quote"
        if ref <= 0:
            self.chased[oid] = -1e9
            log(f"{sym}: BUY {oid} ({o.get('order_type')} price {o.get('price')}) unfilled and no price to chase from -> cancel"); return False
        pct = self.chase_cfg(sym)[0]
        new = tick(ref * (1 + pct / 100))
        self.chased[oid] = time.time()
        if DRY_RUN: log(f"DRY modify unfilled BUY {sym} {oid} -> LIMIT {new}"); return True
        ok, d = self.k.call("PUT", f"/orders/{o.get('variety') or 'regular'}/{oid}", tries=1, data=dict(order_type="LIMIT", price=new))
        log(f"{sym}: BUY {oid} ({o.get('order_type')} {o.get('price')}, {o.get('status')}) still unfilled -> modify to LIMIT {new} ({src} + {pct:g} %, then {self.chase_cfg(sym)[1]:g}s to fill) " + ("OK" if ok else f"not done ({d})"))
        return ok

    def tp_gtts(self, sym):
        """Active GTTs of this option: [{id, qty (sum of the SELL legs), trig [trigger values]}], or None if Kite could not be read."""
        ok, rows = self.k.call("GET", "/gtt/triggers", tries=2)
        if not ok: return None
        out = []
        for g in rows or []:
            cond = g.get("condition") or {}
            if g.get("status") == "active" and cond.get("tradingsymbol") == sym:
                out.append(dict(id=g["id"], qty=sum(int(o.get("quantity") or 0) for o in (g.get("orders") or [])), trig=[float(x) for x in (cond.get("trigger_values") or [])]))
        return out

    def ensure_gtt(self, sym):
        """Target-only strategy (BPB).  After an entry (also after a chased / partial fill) the target GTT must (1) exist, (2) sell exactly the quantity HELD, (3) trigger at +tp % of the REAL average fill price.
        Zerodha's own GTT is given ~10 s to appear; if it is missing or wrong it is deleted and rebuilt here.  A GTT selling MORE than is held would open a short, so the quantity is always the held one."""
        with self.lock:
            if sym in self.gtt_busy: return
            self.gtt_busy.add(sym)
        try: self._ensure_gtt(sym)
        except Exception as e: log(f"{sym}: GTT check error {e!r}")
        finally:
            with self.lock: self.gtt_busy.discard(sym)

    def _ensure_gtt(self, sym):
        tp = float(self.cfg(sym).get("tp_pct") or 0)
        if not tp or DRY_RUN: return
        for attempt in (1, 2):
            time.sleep(5)
            with self.lock: tr = self.trades.get(sym)
            if not tr or tr["closed"]: return
            pos = self.positions(); gl = self.tp_gtts(sym)
            if pos is None or gl is None: continue
            legs = pos.get(sym) or []; held = sum(l["qty"] for l in legs)
            if held <= 0: return
            px = next((l["average_price"] for l in legs if l["average_price"] > 0), 0) or tr["entry"]
            want = tick(px * (1 + tp / 100))
            if len(gl) == 1 and gl[0]["qty"] == held and gl[0]["trig"] and abs(gl[0]["trig"][0] - want) <= 0.03 * want:
                log(f"{sym}: target GTT OK ({held} @ trigger {gl[0]['trig'][0]:.2f}, want {want:.2f} = +{tp:g} % of {px:.2f})"); return
            if not gl and attempt == 1: continue                          # Zerodha may still be creating its own GTT: look once more
            break
        else: return
        why = "no GTT" if not gl else "GTT " + "; ".join(f"qty {g['qty']} trigger {g['trig']}" for g in gl) + f" does not match held {held} / want trigger {want:.2f}"
        log(f"{sym}: {why} -> rebuilding the target GTT from the real fill price {px:.2f}")
        ok, q = self.k.call("GET", "/quote", tries=2, params=[("i", f"NFO:{sym}")])
        ltp = float(((q or {}).get(f"NFO:{sym}") or {}).get("last_price") or 0) if ok and isinstance(q, dict) else 0
        if ltp <= 0: log(f"{sym}: !!! cannot read the price - the target GTT was NOT rebuilt (the 15:25 square-off still works)"); return
        if ltp >= want:
            log(f"{sym}: price {ltp} is already at / above the target {want} -> selling now"); self.close_now(tr, "SHPTP"); return
        self.drop_gtt(sym)
        lim = tick(want * (1 - GTT_SLIP_PCT / 100)); prod = legs[0].get("product") or PRODUCT
        cond = dict(exchange="NFO", tradingsymbol=sym, trigger_values=[want], last_price=ltp)
        orders = [dict(exchange="NFO", tradingsymbol=sym, transaction_type="SELL", quantity=held, order_type="LIMIT", product=prod, price=lim)]
        ok, d = self.k.call("POST", "/gtt/triggers", tries=2, data=dict(type="single", condition=json.dumps(cond), orders=json.dumps(orders)))
        if not ok: log(f"{sym}: !!! target GTT could not be created: {d} (the 15:25 square-off still works)"); return
        mine = (d or {}).get("trigger_id")
        log(f"{sym}: target GTT created: SELL {held} when price >= {want:.2f} (limit {lim:.2f}, id {mine})")
        time.sleep(4)
        gl = self.tp_gtts(sym) or []
        extra = [g for g in gl if g["id"] != mine]
        if extra and mine is not None:                                   # Zerodha's own GTT arrived late: two GTTs could sell twice the held quantity -> keep ours only
            for g in extra: self.k.call("DELETE", f"/gtt/triggers/{g['id']}", tries=2)
            log(f"{sym}: {len(extra)} duplicate GTT(s) deleted - only the rebuilt one stays")

    def check_gtt(self, sym):
        """After a chased (modified) entry filled: make sure Zerodha still attached the built-in GTT (target / stop-loss).  Only a warning - the 15:25 / 09:30 square-off works without it."""
        for wait in (3, 5):
            time.sleep(wait)
            ok, rows = self.k.call("GET", "/gtt/triggers", tries=2)
            if not ok: continue
            if any(g.get("status") == "active" and (g.get("condition") or {}).get("tradingsymbol") == sym for g in rows or []):
                log(f"{sym}: GTT is active after the modified entry"); return
        log(f"{sym}: !!! no active GTT found after the modified entry - the target / stop-loss will NOT fire, only the time exit will close it (check Kite)")

    def watch_open(self, o):
        """A BUY order that is still unfilled ENTRY_WAIT_S after we first see it is MODIFIED to a marketable limit price (BUY_CHASE_PCT > 0, once per order); if it is still unfilled
        ENTRY_WAIT_S later it is cancelled.  After the strategy's entry end, while the fund limit blocks or the open-trade slots are full it is cancelled at once (never chased)."""
        if o.get("transaction_type") != "BUY" or str(o.get("status", "")).upper() not in self.OPEN_STATES or not self.in_scope(o): return
        oid = str(o.get("order_id")); sym = o.get("tradingsymbol")
        first = self.open_seen.setdefault(oid, time.time())
        urgent = now_ist().time() >= self.entry_end(sym) or self.blocked or bool(self.slot_block.get(self.strategy_of(sym)))
        if self.cancel_tries.get(oid, 0) >= 8: return
        if not urgent:
            if time.time() - first < ENTRY_WAIT_S: return
            st = str(o.get("status", "")).upper()
            if ("PENDING" in st or st in ("PUT ORDER REQ RECEIVED", "AMO REQ RECEIVED")) and time.time() - self.chased.get(oid, first) < PENDING_HOLD_S: return    # exchange has not confirmed the order / modify yet: do not touch it
            if BUY_CHASE and CHASE_ROUNDS > 0:
                last = self.chased.get(oid)
                if last is not None and time.time() - last < CHASE_ROUND_WAIT_S: return      # modified: give it time to fill
                if self.chase_n.get(oid, 0) < CHASE_ROUNDS:
                    self.chase_queue[oid] = (o, sym); return                  # next round is done in process_chase() with ONE batched quote
                # all rounds used and the time is up -> cancel below
        self.cancel_tries[oid] = self.cancel_tries.get(oid, 0) + 1
        if DRY_RUN: log(f"DRY cancel unfilled BUY {sym} {oid}"); self.cancel_tries[oid] = 99; return
        ok, d = self.k.call("DELETE", f"/orders/{o.get('variety') or 'regular'}/{oid}", tries=1)
        log(f"{sym}: BUY {oid} ({o.get('order_type')} {o.get('price')}) still unfilled" + (" (fund limit)" if self.blocked else "") + " -> cancel " + ("OK" if ok else f"not done ({d}) - may have filled just now"))

    def watch_sell(self, o):
        """The GTT sells with a LIMIT order.  Below the entry price it is the STOP-LOSS: if it waits, price ran past it -> cancel and sell at market.
        Above the entry price it is the TARGET: if it waits more than TP_WAIT_S, cancel and sell at market (lock the profit).  Our own SHP* close orders are handled inside flatten()."""
        sym = o.get("tradingsymbol")
        if o.get("transaction_type") != "SELL" or str(o.get("status", "")).upper() not in self.WAIT_SELL_STATES or not self.in_scope(o): return
        if str(o.get("tag") or "").startswith("SHP") and str(o.get("tag")) in ("SHPEXIT", "SHPSTOP", "SHPTP", "SHPLATE", "SHPSWEEP"): return
        tr = self.trades.get(sym)
        if tr and tr["closed"]: return
        price = float(o.get("price") or 0)
        kind = "TP" if (tr and price > 0 and price >= tr["entry"]) else "SL"
        wait = STOP_WAIT_S if kind == "SL" else TP_WAIT_S
        if wait < 0: return
        oid = str(o.get("order_id")); first = self.open_seen.setdefault(oid, time.time())
        if time.time() - first < wait or oid in self.stop_handled: return
        self.stop_handled.add(oid)
        what = "stop-loss" if kind == "SL" else "target"
        log(f"{sym}: {what} SELL {oid} still waiting after {wait}s -> cancel it and sell the position at market")
        tag = "SHPSTOP" if kind == "SL" else "SHPTP"
        if tr: threading.Thread(target=self.close_now, args=(tr, tag), daemon=True).start()
        else: threading.Thread(target=self.close_untracked, args=(sym, tag), daemon=True).start()

    def poll(self):
        ok, rows = self.k.call("GET", "/orders", tries=1)
        if ok:
            for o in rows or []:
                self.on_order(o); self.watch_open(o); self.watch_sell(o)
            self.process_chase()

    # ------------------------------------------------------------ restart: rebuild the state from Kite
    def bootstrap(self):
        ok, rows = self.k.call("GET", "/orders", tries=3)
        for o in (rows or []) if ok else []:
            if o.get("transaction_type") == "BUY" and o.get("tradingsymbol") in self.items and str(o.get("order_timestamp", ""))[:10] == str(now_ist().date()): self.on_order(o)
        pos = self.positions() or {}
        for sym, legs in pos.items():                                 # an open position of a plan option whose BUY order we did not see
            if sym in self.items and sym not in self.trades and sum(l["qty"] for l in legs) > 0:
                q = sum(l["qty"] for l in legs); px = legs[0].get("average_price") or float(self.items[sym]["close_price"])
                self.trades[sym] = dict(sym=sym, qty=q, entry=px, fill=now_ist(), closed=False, strat=self.strategy_of(sym), exit_at=self.exit_at(sym)); self.bought.add(sym)
                log(f"{sym}: open position {q} @ {px:.2f} found at start -> managed by [{self.strategy_of(sym)}]")
        rows = self.my_alerts()
        if rows is not None:
            orphan = [a for a in rows if (str(a["name"]).split("|") + ["", ""])[1] not in self.strats]     # a waiting alert of a strategy that is not in today's plan: nobody would look after its trade
            if orphan and not DRY_RUN:
                for i in range(0, len(orphan), 50): self.k.call("DELETE", "/alerts", tries=3, params=[("uuid", a["uuid"]) for a in orphan[i:i + 50]])
                log(f"deleted {len(orphan)} waiting alerts of strategies that are not in today's plan: " + ", ".join(a["name"] for a in orphan[:8]))
            rows = [a for a in rows if a not in orphan]
            names = {a["name"] for a in rows}
            self.armed = {s for s, i in self.items.items() if i.get("alert") in names}
        t = now_ist().time()
        for c in self.strats:                                         # strategies whose entry time is over already
            if t >= self.strats[c]["_entry_end"]:
                self.entry_done.add(c)
                if not DRY_RUN and t < self.strats[c]["_exit_at"]: self.close_entries(c)       # started after the entry end (job 2 / restart): its alerts and waiting BUYs must not survive
        log(f"start: {len(self.items)} planned options, {len(self.trades)} open trades, {len(self.armed)} waiting alerts; strategies: "
            + ", ".join(f"{c} entries to {r['entry_end']} exit {r['exit_at']}" for c, r in self.strats.items()))

    # ------------------------------------------------------------ the per-strategy sweep after its exit time
    def sweep(self, code=None):
        """One clean-up pass for one strategy (or, after the last one with SWEEP_ALL=1, the whole account).  True = nothing was left."""
        if self.busy: return False                                      # an exit is still running - judge again next pass
        dirty = False
        syms = self.strategy_syms(code) if code else set(self.items)
        if code:
            if self.delete_alerts(code): dirty = True                  # 1. pending ATO alerts of the strategy
            if self.cancel_waiting(syms=syms): dirty = True            # 2. waiting orders of its options, BUY and SELL
        else:
            if self.delete_alerts(): dirty = True
            if self.cancel_waiting(): dirty = True
        pos = self.positions()
        if pos is None: log("sweep: positions could not be read - will check again"); return False
        if not code: syms = syms | {s for s, legs in pos.items() if any(self.in_scope(l) for l in legs)}
        for sym, legs in pos.items():                                  # 3. open positions first
            if sym not in syms or not self.claim(sym): continue
            dirty = True
            try:
                log(f"sweep: OPEN POSITION {sym} {sum(l['qty'] for l in legs):+d} found after the exit time -> closing")
                self.close_then_drop(sym, sum(l["qty"] for l in legs), "SHPSWEEP")
            finally:
                self.release(sym)
        if not DRY_RUN:                                                # 4. leftover GTTs, only of options that are flat now
            pos = self.positions()
            if pos is None: return False
            ok, rows = self.k.call("GET", "/gtt/triggers", tries=2)
            if not ok: log(f"sweep: GTTs could not be read ({rows}) - will check again"); return False
            for g in rows or []:
                gs = (g.get("condition") or {}).get("tradingsymbol")
                if g.get("status") == "active" and gs in syms and not pos.get(gs):
                    ok2, d = self.k.call("DELETE", f"/gtt/triggers/{g['id']}", tries=2); dirty = True
                    log(f"sweep: GTT {g['id']} of {gs} -> delete " + ("OK" if ok2 else f"failed: {d}"))
        return not dirty

    def run(self):
        """Returns True when the job ended clean (or handed over)."""
        self.bootstrap(); self.check_funds(); self.check_slots()
        last_poll = last_funds = last_sweep = last_reload = 0.0
        verified = False
        while not self.stop:
            now = now_ist(); t = now.time()
            if t >= JOB_END: break
            if not self.holiday_checked and t >= HOLIDAY_CHECK and time.time() >= getattr(self, "_hol_next", 0):
                if self.market_open_today(): self.holiday_checked = True
                elif t >= HOLIDAY_CONFIRM:
                    self.holiday_checked = True
                    log("No trading today (NIFTY has no trade today) - deleting the waiting SHP| alerts and stopping"); self.delete_alerts(); return True
                else:
                    self._hol_next = time.time() + 30
                    log(f"holiday check at {t:%H:%M:%S}: NIFTY shows no trade today yet (pre-open) - checking again every 30 s, final answer from {HOLIDAY_CONFIRM:%H:%M:%S}")
            for c, r in self.strats.items():                                   # entry end of each strategy
                if c not in self.entry_done and t >= r["_entry_end"]:
                    self.entry_done.add(c); threading.Thread(target=self.close_entries, args=(c,), daemon=True).start()
            self.due_exits()
            if time.time() - last_reload >= 2: last_reload = time.time(); self.reload_plan()
            if time.time() - last_poll >= POLL_S and t >= dtime(9, 14, 30):
                last_poll = time.time(); self.poll()
            if time.time() - last_funds >= FUNDS_POLL_S and dtime(8, 55) <= t < FINAL_END:
                last_funds = time.time(); self.check_funds(); self.check_slots()
            if time.time() - last_sweep >= SWEEP_GAP_S:                         # sweep each strategy after its own exit time
                last_sweep = time.time()
                for c, r in self.strats.items():
                    if t >= r["_exit_at"] and self.clean.get(c, 0) < 2:
                        self.clean[c] = self.clean.get(c, 0) + 1 if self.sweep(c) else 0
                        if self.clean[c] >= 2: log(f"[{c}] SWEEP CLEAN at {now_ist():%H:%M:%S}: no waiting alert, order, GTT or open position of this strategy")
                if all(self.clean.get(c, 0) >= 2 for c in self.strats) and t >= VERIFY_AT:
                    if not verified:                                           # check everything once more, from Kite
                        verified = True; self.clean = {c: 0 for c in self.strats}
                        log(f"FINAL VERIFY at {t:%H:%M:%S}: checking open positions, GTTs, orders and alerts again"); continue
                    if SWEEP_ALL and not self.final:
                        self.final = True; log("all strategies finished - SWEEP_ALL: clearing every NFO position and waiting NFO order of the account")
                    if not SWEEP_ALL or self.sweep(): break
            near = any((not tr["closed"]) and 0 <= (datetime.combine(now.date(), tr["exit_at"]) - now).total_seconds() < 2 for tr in list(self.trades.values()))
            sleep(0.005 if near else 0.1)
        if JOB_END < FINAL_END and now_ist().time() >= JOB_END:
            log(f"hand-over at {JOB_END}: next job continues (open trades {sum(1 for t in self.trades.values() if not t['closed'])}, waiting alerts {len(self.armed)})"); return True
        ok = all(self.clean.get(c, 0) >= 2 for c in self.strats)
        if not ok:                                                      # job end reached with something left: one last try, then fail loudly
            ok = all(self.sweep(c) and self.sweep(c) for c in self.strats)
            if not ok: log("!!! NOT CLEAN at the end of the job - check Kite for open positions, waiting orders and SHP| alerts NOW")
        log(f"done. entries seen: {len(self.trades)}")
        return ok


def sleep(s): time.sleep(s)


def start_ticker(mgr, key, tok):
    try:
        from kiteconnect import KiteTicker
        kws = KiteTicker(key, tok)
        kws.on_order_update = lambda ws, data: mgr.on_order(data)
        kws.on_connect = lambda ws, r: log("order WebSocket connected")
        kws.on_error = lambda ws, c, r: log(f"WebSocket error {c} {r}")
        kws.connect(threaded=True)
        return kws
    except Exception as e:
        log(f"WebSocket not started ({e!r}) - using polling only"); return None


def cleanup_now():
    """Delete every waiting SHP| alert right now (manual clean-up / test of the delete step)."""
    kite, key, tok = login(); k = K(key, tok)
    Manager(k, {"items": []}).delete_alerts()


def iptest():
    """Safe check of the static IP: sends a deliberately invalid order. 'No IPs configured' = IP not accepted;
    any other (validation) error = the IP passed Zerodha's check and nothing was placed."""
    log(f"order proxy: {'ON' if PROXIES else 'OFF (direct)'}")
    try:
        r = requests.get("https://api.ipify.org", timeout=15, proxies=PROXIES); log(f"orders leave from IP: {r.text.strip()}")
    except Exception as e: log(f"could not read the proxy IP: {e!r}")
    kite, key, tok = login(); k = K(key, tok)
    ok, d = k.call("POST", "/orders/regular", tries=1, data=dict(variety="regular", exchange="NFO", tradingsymbol="IPTEST00INVALID", transaction_type="BUY",
                   quantity=1, product=PRODUCT, order_type="MARKET", validity="DAY", market_protection=-1))
    msg = str(d)
    if ok: log(f"UNEXPECTED: order accepted {d} - cancel it in Kite!")
    elif "ip" in msg.lower() and ("no ips" in msg.lower() or "allowed" in msg.lower() or "whitelist" in msg.lower()): log(f"IP REJECTED: {msg}")
    else: log(f"IP OK (Zerodha reached order validation, nothing placed): {msg}")


def recover_plan(k, plan):
    """POSITION RECOVERY.  Every order of this system carries the tag SHP<strategy> (SHPGAPL, SHPGAPS).  A BUY of TODAY with such a tag whose option is NOT in the plan (the plan file was lost on the
    way from the morning job to the day job, or the planner crashed before saving it) is added to the plan with the built-in rules of its strategy, so its stop-loss / target waiting orders, its
    exit time and the clean-up are looked after like any other trade.  -> (plan, [recovered options]).  Nothing is changed when the order book cannot be read."""
    ok, rows = k.call("GET", "/orders", tries=3)
    if not ok: log(f"recovery: the order book could not be read ({rows}) - plan used as it is"); return plan, []
    today = str(now_ist().date())
    items, rules, known, got = list(plan.get("items") or []), dict(plan.get("strategies") or {}), {i["option"] for i in plan.get("items") or []}, []
    for o in rows or []:
        tag = str(o.get("tag") or ""); code, sym = tag[3:] if tag.startswith("SHP") else "", o.get("tradingsymbol")
        if o.get("transaction_type") != "BUY" or code not in DEFAULT_STRATS or not sym or sym in known: continue
        if str(o.get("order_timestamp") or "")[:10] != today: continue
        px = float(o.get("average_price") or o.get("price") or 0) or 1.0; qty = int(o.get("quantity") or 0)
        items.append(dict(option=sym, strategy=code, stock="", direction="LONG" if code == "GAPL" else "SHORT", ref=0.0, line=0.0, qty=qty, lots=0, lot_size=0,
                          close_price=px, cost=round(px * qty, 2), alert=None, alert_data=None))
        rules.setdefault(code, dict(DEFAULT_STRATS[code])); known.add(sym); got.append(sym)
        log(f"RECOVERY: {sym} [{code}] was bought today (order {o.get('order_id')}, {o.get('status')}) but is not in the plan -> managed with the built-in {code} rules")
    return (dict(plan, strategies=rules, items=items), got) if got else (plan, [])


def main():
    global JOB_END
    if len(sys.argv) > 1 and sys.argv[1] == "cleanup": return cleanup_now()
    if len(sys.argv) > 1 and sys.argv[1] == "iptest": return iptest()
    t = now_ist().time()
    if t >= FINAL_END or t < JOB_START or t >= JOB_END:
        log(f"It is {t:%H:%M:%S}. The manager only works between {JOB_START} and {JOB_END} IST. Outside that window it does nothing. To delete waiting alerts right now use mode=cleanup.")
        return
    today = str(now_ist().date())
    plan = json.load(open(PLAN)) if os.path.exists(PLAN) else None
    stale = plan is None or bool(plan.get("trade_day") and plan["trade_day"] < today)
    why = f"No plan file {PLAN}" if plan is None else f"Plan is for {plan['trade_day']} (older than today {today}) - the morning planner did not run." if stale else ""
    kite, key, tok = login(); k = K(key, tok)
    if stale:
        log("!!! " + why + "  Deleting any waiting SHP| alerts (nobody would manage a trade they start), then looking for open trades of today in the order book.")
        try: Manager(k, {"items": []}).delete_alerts()
        except Exception as e: log(f"!!! alert clean-up failed ({e!r}) - check Kite for SHP| alerts NOW")
        plan = dict(trade_day=today, strategies={}, items=[])
    plan, recovered = recover_plan(k, plan)
    if stale and not recovered: sys.exit(why + " Nothing to manage.")
    if not plan["items"] and t >= dtime(9, 40): log("plan has no orders today - nothing to manage"); return
    if not plan["items"]: log("plan has no items yet - waiting (the 09:30 GAPS plan step may still add some)")
    log(f"plan {plan['trade_day']}: " + ", ".join(f"{i.get('strategy', '')} {i['stock']} {i['direction']} {i['qty']}x{i['option']}" for i in plan["items"]))
    m = Manager(k, plan)
    if (os.environ.get("RUN_GAPS_PLAN") or "0") == "1" and t < dtime(9, 28) and not DRY_RUN:      # job 1: the GAP SHORT plan step runs next to the manager (scans now, waits for 09:30:00, creates the alerts, merges into plan.json)
        import subprocess
        env = dict(os.environ, STRATEGIES="GAPS", PLAN_MERGE="1", ALERT_AT=os.environ.get("ALERT_AT") or "09:30:00")
        subprocess.Popen(["sh", "-c", "python -u gap_live_plan.py plan || (sleep 5 && python -u gap_live_plan.py plan)"], env=env)
        log("GAPS plan step started in the background")
    if os.environ.get("USE_WS") == "1": start_ticker(m, key, tok)   # free plan: the order WebSocket answers 403, polling is used instead
    if not m.run(): sys.exit(1)                                      # not clean at the end -> the GitHub run fails and mails you

if __name__ == "__main__":
    main()
