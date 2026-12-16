"""gap_live_backtest_kite.py - backtest of the LIVE zeko strategy (GAPL = GAP LONG + GAPS = GAP SHORT, gap_live_plan.py / gap_live_manager.py) for the LAST ONE MONTH.
Data = KITE CONNECT only (historical API: daily + 1-minute candles of the stocks and of the option contracts, option candles WITH open interest).  No Angel, no Dhan, no Yahoo.
Put this file in the zeko repo (next to gap_live_plan.py).  Needs the Kite Connect historical-data plan.

  export KITE_API_KEY=... KITE_API_SECRET=... ZERODHA_USER_ID=... ZERODHA_PASSWORD=... ZERODHA_TOTP_KEY=...     (same secrets as the live workflows; or just KITE_API_KEY + KITE_ACCESS_TOKEN)
  python gap_live_backtest_kite.py                       # last month: yesterday back to one month before
  LB_MONTHS=3 python gap_live_backtest_kite.py          # last three months (the report lists the days Kite has no 1-minute candles for)
  LB_START=2026-11-17 LB_END=2026-12-14 python gap_live_backtest_kite.py
  LB_FUNDS=500000 LB_COMPOUND=0 python gap_live_backtest_kite.py

Output: a NEW folder gap_bt_runs/run_<date_time>/ for every run (old results are never overwritten) with REPORT.md, trades.csv, all_setups.csv (every setup, traded or skipped + reason),
trade_minute_prices.csv (option price of every trade minute by minute), skipped.csv, daily.csv, settings.txt.  Kite answers are cached in gap_bt_cache/ (a second run is quick).

LIVE RULES REPLAYED
  Setup   LONG : day i opens > 1 % above the previous close and day i+1 closes below day i close; level = High of day i; entry days i+2..i+4 (used up on first touch).
          SHORT: mirror (gap down, next close higher, level = Low).  One setup per stock per direction (the level price reaches first).
  GAPL    buy CALL, entry 09:15-09:29.            GAPS  buy PUT, entry 09:30-13:59, only if the level was NOT touched 09:15-09:29.
  Option  first OTM strike (call >= level, put < level), up to 2 further OTM if it fails the price test; nearest monthly expiry, next month when <= 5 trading days to expiry.
  Size    7 % of funds // (planning price x lot).  Planning price: GAPL = option close of the PREVIOUS session (live plans before the open), GAPS = last close before 09:30.  GAPS sizes on the funds left after open GAPL premium.
  Exit    SL 60 % / TP 40 % of the premium, else 15:30.
  Limits  GAPL max 4 open; GAPS max 3 (4th if >= 2 open shorts are at -5 % or better); premium in use <= 30 % of funds; no new trades after day loss > 30 % of funds or of premium invested today.

WHAT A BACKTEST CANNOT COPY (differences from live)
  * Open interest comes with the Kite option candles (oi=1) and is used for the live OI test (OI >= 10 x quantity, 1000 lots for options up to Rs 5).  No OI value = test skipped; LB_USE_OI=0 switches it off.
  * Illiquid options: Kite has a candle only for minutes with a trade.  The minutes are forward-filled (live buys at the ask in any case), so an option with few trades is still tradable.
  * Live vs backtest: put your Kite tradebook BUYs in live_trades.csv (symbol,date,time,side) - the report then shows every live trade as MATCH / SAME DAY OTHER STRIKE / NOT TRADED + the reason (compare_live.csv).
  * Contracts that have already EXPIRED are no longer in Kite's instrument list, so a day that needs an expired contract is skipped ("expired contract") - start the test after the last expiry roll (the report says how many).
  * Live picks a DEEPER strike (or skips) when the first strike fails the OI / spread / depth test, and skips the F&O ban list (ban_list.txt): the backtest always takes the first OTM strike.
  * Fill = close of the entry-minute option candle (live: market order / chase at the ask).  No bid-ask spread / depth test, BUY chase, margin check or F&O ban list.
  * Today's F&O list and lot sizes.  Stop and target in the same minute = STOP.  Costs are a rough estimate (LB_COST_PCT, LB_BROKERAGE) - set them to your contract-note figures.
"""
import os, sys, time, math, bisect
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import numpy as np, pandas as pd, requests

IST = ZoneInfo("Asia/Kolkata")


def env(name, default):
    return type(default)(os.environ.get(name) or default)


TODAY = datetime.now(IST).date()
END = env("LB_END", str(TODAY - timedelta(days=1)))
MONTHS = env("LB_MONTHS", 1)                    # length of the test when LB_START is not given (1 = last month, 3 = last three months)
START = env("LB_START", str((pd.Timestamp(END) - pd.DateOffset(months=MONTHS) + pd.Timedelta(days=1)).date()))
FUNDS = env("LB_FUNDS", 1000000.0)             # starting funds, Rs
COMPOUND = env("LB_COMPOUND", 1)               # 1 = funds grow / shrink with net PnL, 0 = same funds every day
CAP_PCT = env("LB_CAP_PCT", 7.0)
FUND_LIMIT_PCT = env("LB_FUND_LIMIT_PCT", 30.0)   # 0 = off
LOSS_STOP_PCT = env("LB_LOSS_STOP_PCT", 30.0)     # 0 = off
COST_PCT = env("LB_COST_PCT", 0.5)             # estimate: taxes + exchange fees + slippage, % of (buy value + sell value) / 2
BROKERAGE = env("LB_BROKERAGE", 47.0)          # estimate: Rs per round trip (brokerage incl. GST)
OUT = env("LB_OUT", f"gap_bt_runs/kite_run_{datetime.now(IST):%Y%m%d_%H%M%S}")   # a NEW folder for every run, nothing old is overwritten
CACHE = env("LB_CACHE", "gap_bt_cache")
USE_OI = env("LB_USE_OI", 1)                    # 1 = apply the live open-interest test (OI from the Kite option candles); 0 = off.  Missing OI data = the test is skipped for that contract
CALL_GAP_S = env("LB_CALL_GAP", 0.36)          # Kite historical limit = 3 requests / second
UNIVERSE = """
    360ONE ABCAPITAL ADANIENSOL ABB ADANIPORTS AMBER ASIANPAINT AMBUJACEM
    ADANIENT BAJAJ-AUTO BAJAJHLDNG APLAPOLLO ADANIGREEN AUROPHARMA AXISBANK
    BOSCHLTD BRITANNIA CDSL BANDHANBNK BANKBARODA BDL BHARATFORG COALINDIA
    BHARTIARTL BLUESTARCO BPCL ALKEM CAMS CHOLAFIN CIPLA COCHINSHIP COLPAL
    COFORGE CROMPTON CONCOR DABUR ANGELONE APOLLOHOSP DELHIVERY DIVISLAB DLF
    DMART DRREDDY DIXON ETERNAL FORCEMOT FORTIS GLENMARK GODFRYPHLP BANKINDIA
    GODREJPROP GODREJCP HCLTECH HDFCBANK GRASIM GVT&D HAVELLS HDFCLIFE BEL
    BHEL HINDALCO BIOCON HINDUNILVR HINDZINC IDFCFIRSTB INDUSINDBK ICICIGI
    CGPOWER IRFC JINDALSTEL JIOFIN IEX INDHOTEL INDIANB JSWENERGY JSWSTEEL
    KAYNES KEI INFY INOXWIND ITC KPITTECH JUBLFOOD LT M&M KALYANKJIL MANKIND
    MARICO ADANIPOWER MCX NAM-INDIA KFINTECH NESTLEIND EICHERMOT LODHA
    FEDERALBNK OBEROIRLTY LTM LUPIN PAGEIND MANAPPURAM PAYTM PFC PGEL MARUTI
    MAXHEALTH PHOENIXLTD PNB MOTHERSON POLYCAB POWERINDIA NMDC OFSS PRESTIGE
    OIL ONGC PATANJALI RECLTD SBILIFE GMRAIRPORT SBIN SHREECEM TATACONSUM
    PETRONET TATAELXSI TATASTEEL TMPV UPL PIDILITIND WAAREEENER PIIND
    BAJAJFINSV POLICYBZR PREMIERENE RADICO RBLBANK SAIL SOLARINDS SUNPHARMA
    SUPREMEIND SUZLON SWIGGY TATAPOWER TCS TIINDIA TITAN TVSMOTOR UNIONBANK
    VBL VEDL ZYDUSLIFE HEROMOTOCO HYUNDAI ICICIBANK INDIGO BSE LICHSGFIN LTF
    HDFCAMC MOTILALOFS MPHASIS NATIONALUM NBCC NYKAA ICICIPRULI PERSISTENT
    PNBHOUSING POWERGRID LAURUSLABS RELIANCE MAZDOCK SONACOMS NAUKRI SRF TECHM
    ULTRACEMCO UNOMINDA VMM WIPRO ASTRAL BAJFINANCE UNITDSPR ASHOKLEY
    MUTHOOTFIN CUMMINSIND GAIL SIEMENS MFSL NHPC NTPC TORNTPHARM RVNL
    KOTAKBANK LICI AUBANK HAL IDEA INDUSTOWER IOC IREDA TRENT SBICARD
    SHRIRAMFIN CANBK YESBANK VOLTAS HINDPETRO ATHERENERG MAHABANK SAGILITY
""".split()
SYMBOLS = [s.upper() for s in env("LB_SYMBOLS", "").replace(",", " ").split()] or UNIVERSE

STRICT_PRICE, STRICT_OI_LOTS, OI_X_QTY = 5.0, 1000, 10          # live: option up to Rs 5 needs OI >= 1000 lots; every option needs OI >= 10 x order quantity
OI_STATE = dict(ok=0, fail=0, off=False)       # ok = option contract-days with OI values
SL_PCT, TP_PCT = 60.0, 40.0
GAP_MIN, GAP_FIRST, GAP_LAST = 0.01, 2, 4
LOW_MIN_PRICE, OTM_STEPS, ROLL_DAYS, COV_MIN = 1.0, 2, 5, 0.9
K_BASE = "https://api.kite.trade"


class Fatal(Exception): pass


KITE = None


def mm(h, m): return h * 60 + m


STRATS = {"GAPL": dict(long=True, first=mm(9, 15), last=mm(9, 29), max_open=4),
          "GAPS": dict(long=False, first=mm(9, 30), last=mm(13, 59), max_open=3)}
EXIT_MIN = mm(15, 29)                          # last candle of the day = the 15:30 square-off


def minutes(ix): return ix.hour.values * 60 + ix.minute.values


def hhmm(m): return f"{m // 60:02d}:{m % 60:02d}"


# ------------------------------------------------------------------ Kite Connect
class Kite:
    def __init__(self):
        from urllib.parse import urljoin, urlparse, parse_qs                  # noqa (used in login)
        self.key = os.environ["KITE_API_KEY"].strip()
        self.s = requests.Session(); self.s.headers.update({"X-Kite-Version": "3", "User-Agent": "Mozilla/5.0"})
        self.n, self.next_t, self.errs = 0, 0.0, 0
        tok = (os.environ.get("KITE_ACCESS_TOKEN") or "").strip()
        if tok: self.s.headers["Authorization"] = f"token {self.key}:{tok}"; print("Kite: using KITE_ACCESS_TOKEN", flush=True)
        else: self.login()

    def request_token(self):
        import pyotp
        from urllib.parse import urljoin, urlparse, parse_qs
        uid, pwd = os.environ["ZERODHA_USER_ID"].strip(), os.environ["ZERODHA_PASSWORD"].strip()
        s = requests.Session(); s.headers["User-Agent"] = "Mozilla/5.0"
        lu, params = "https://kite.zerodha.com/connect/login", {"v": "3", "api_key": self.key}
        s.get(lu, params=params, timeout=30)
        r = s.post("https://kite.zerodha.com/api/login", data={"user_id": uid, "password": pwd}, timeout=30)
        r.raise_for_status(); rid = r.json()["data"]["request_id"]
        r = s.post("https://kite.zerodha.com/api/twofa", timeout=30, data={"user_id": uid, "request_id": rid, "skip_session": "true", "twofa_type": "totp",
                                                                          "twofa_value": pyotp.TOTP(os.environ["ZERODHA_TOTP_KEY"].strip().replace(" ", "")).now()})
        r.raise_for_status()
        url, first = lu, True
        for _ in range(8):
            r = s.get(url, params=params if first else None, allow_redirects=False, timeout=30); first = False
            loc = r.headers.get("Location")
            if not loc: break
            url = urljoin(r.url, loc)
            qs = parse_qs(urlparse(url).query)
            if "request_token" in qs: return qs["request_token"][0]
        raise RuntimeError("request_token not found")

    def login(self):
        import hashlib
        last = None
        for _ in range(3):
            try:
                rt = self.request_token(); sec = os.environ["KITE_API_SECRET"].strip()
                r = requests.post(K_BASE + "/session/token", headers={"X-Kite-Version": "3"}, timeout=30,
                                  data={"api_key": self.key, "request_token": rt, "checksum": hashlib.sha256((self.key + rt + sec).encode()).hexdigest()})
                j = r.json()
                if j.get("status") == "success": self.s.headers["Authorization"] = f"token {self.key}:{j['data']['access_token']}"; print("Kite login OK", flush=True); return
                last = j.get("message")
            except Exception as e: last = repr(e)[:200]
            time.sleep(5)
        raise Fatal(f"Kite login failed: {last}")

    def get(self, path, params=None, tries=6):
        """data of the answer ([] = no data), or None when the call failed after all retries (rate limit -> waits, expired token -> new login)."""
        last = ""
        for i in range(tries):
            wait = self.next_t - time.time()
            if wait > 0: time.sleep(wait)
            self.next_t = time.time() + CALL_GAP_S
            try:
                self.n += 1
                r = self.s.get(K_BASE + path, params=params, timeout=60)
                if r.status_code == 429 or "too many requests" in r.text[:200].lower(): last = "rate limit"; time.sleep(min(20, 2 * (i + 1))); continue
                j = r.json()
                if j.get("status") == "success": return j.get("data") or []
                last = f"{j.get('error_type')}: {j.get('message')}"
                if r.status_code == 403 and "TokenException" in str(j.get("error_type")):
                    if os.environ.get("ZERODHA_USER_ID") and not os.environ.get("KITE_ACCESS_TOKEN"): self.login(); continue
                    break
                if r.status_code in (400, 403): break                       # rejected, retrying will not help
                time.sleep(min(6, 1 + i))
            except Fatal: return None
            except Exception as e: last = repr(e)[:120]; time.sleep(min(6, 1 + i))
        if self.errs < 8:
            self.errs += 1; print(f"Kite call failed: {path} {params} -> {last}", flush=True)
            if "ip" in last.lower() and "address" in last.lower(): print("   (the Kite Connect app only accepts calls from the registered IP - run from that IP)", flush=True)
        return None

    def candles(self, exch, token, interval, frm, to):
        """Historical candles, rows [time, o, h, l, c, volume(, oi)].  Option contracts (exch NFO) come with open interest."""
        d = self.get(f"/instruments/historical/{token}/{'day' if interval == 'ONE_DAY' else 'minute'}",
                     {"from": f"{frm[:10]} {frm[11:16] or '09:15'}:00", "to": f"{to[:10]} {to[11:16] or '15:30'}:00", "oi": 1 if exch == "NFO" else 0})
        return None if d is None else d.get("candles", []) if isinstance(d, dict) else []


def to_frame(rows, daily=False):
    """Kite rows [time, o, h, l, c, volume(, oi)] -> DataFrame o,h,l,c,v(,oi) indexed by naive IST time."""
    if not rows: return pd.DataFrame(columns=["o", "h", "l", "c", "v"], index=pd.DatetimeIndex([]), dtype=float)
    df = pd.DataFrame(rows)
    names = ["t", "o", "h", "l", "c", "v"] + (["oi"] if df.shape[1] > 6 else [])
    df = df.iloc[:, :len(names)]; df.columns = names
    tt = pd.to_datetime(df.t.astype(str), utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    df.index = pd.DatetimeIndex(tt.dt.normalize() if daily else tt)
    return df[names[1:]].astype(float).sort_index()


def load_master(ang=None):
    """eq {symbol: token};  opt {underlying: {expiry date: {'CE'|'PE': {strike: (token, lot)}}}} from the Kite instrument lists (NSE + NFO)."""
    import io
    ang = ang or KITE
    def dump(seg):
        last = None
        for i in range(1, 6):
            try:
                r = ang.s.get(f"{K_BASE}/instruments/{seg}", timeout=120); r.raise_for_status()
                return pd.read_csv(io.StringIO(r.text), low_memory=False)
            except Exception as e: last = repr(e)[:160]; print(f"{seg} instrument list attempt {i}/5 failed: {last}", flush=True); time.sleep(4 * i)
        raise Fatal(f"Kite {seg} instrument list could not be downloaded: {last}")
    n, f = dump("NSE"), dump("NFO")
    n = n[(n.segment == "NSE") & (n.instrument_type == "EQ")]
    eq = {str(a): int(b) for a, b in zip(n.tradingsymbol, n.instrument_token)}
    f = f[f.instrument_type.isin(["CE", "PE"])]
    opt = {}
    for nm, ex, ty, k, tok, lot in zip(f["name"], pd.to_datetime(f.expiry).dt.date, f.instrument_type, f.strike, f.instrument_token, f.lot_size):
        opt.setdefault(str(nm), {}).setdefault(ex, {}).setdefault(ty, {})[round(float(k), 2)] = (int(tok), int(lot))
    print(f"instrument lists OK: {len(eq)} stocks, {len(opt)} option underlyings", flush=True)
    return eq, opt


def cached(name, fetch):
    """DataFrame from the cache, else fetch() and store it.  A failed call (None) is never stored, so the next run retries it."""
    p = f"{CACHE}/{name}.pkl"
    if os.path.exists(p): return pd.read_pickle(p)
    df = fetch()
    if df is not None and TODAY > date.fromisoformat(END): df.to_pickle(p)
    return df


def daily_candles(ang, eq):
    out, frm, to = {}, pd.Timestamp(START) - pd.Timedelta(days=60), pd.Timestamp(END)
    for k, s in enumerate(SYMBOLS, 1):
        tok = eq.get(s)
        if not tok: print(f"{s}: not in the Kite instrument list", flush=True); continue
        rows = cached(f"D_{tok}_{frm.date()}_{to.date()}", lambda: (lambda r: None if r is None else to_frame(r, daily=True))(
            ang.candles("NSE", tok, "ONE_DAY", f"{frm:%Y-%m-%d} 09:15", f"{to:%Y-%m-%d} 15:30")))
        if rows is None or len(rows) < 15: continue
        d = rows[["o", "h", "l", "c"]].rename(columns=dict(o="Open", h="High", l="Low", c="Close")).dropna()
        out[s] = d[d.index <= to]
        if k % 25 == 0: print(f"daily candles {k}/{len(SYMBOLS)}", flush=True)
    if not out: raise Fatal("Kite gave no daily candles - check the login, the historical-data plan and the registered IP")
    return out


# ------------------------------------------------------------------ setups: same logic as gap_live_plan.py
def gap_armed(O, H, L, C, long, gap=GAP_MIN, first=GAP_FIRST, last=GAP_LAST):
    O, H, L, C = (np.asarray(x, float) for x in (O, H, L, C))
    n = len(C); out = []
    for i in range(max(1, n - last), n - 1):
        if i + first > n: continue
        g = (O[i] - C[i - 1]) / C[i - 1]
        if long:
            if not (g > gap and C[i + 1] < C[i]): continue
            lvl = H[i]
            if any(H[j] >= lvl for j in range(i + first, n)): continue
        else:
            if not (g < -gap and C[i + 1] > C[i]): continue
            lvl = L[i]
            if any(L[j] <= lvl for j in range(i + first, n)): continue
        out.append(dict(signal=i, level=float(lvl), day=n - i))
    return out


def gap_pick(arm, long):
    if not arm: return None
    return min(arm, key=lambda x: x["level"]) if long else max(arm, key=lambda x: x["level"])


def candidates(daily, t0, t1):
    """One row per stock-day whose daily High / Low reaches the armed level (0.5 % tolerance; the minute candles decide)."""
    rows = []
    for s, d in daily.items():
        O, H, L, C = (d[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
        for n in range(10, len(d)):
            day = d.index[n]
            if not (t0 <= day <= t1): continue
            for code, r in STRATS.items():
                x = gap_pick(gap_armed(O[:n], H[:n], L[:n], C[:n], r["long"]), r["long"])
                if not x: continue
                lvl = x["level"]
                if (H[n] >= lvl * 0.995) if r["long"] else (L[n] <= lvl * 1.005):
                    rows.append(dict(stock=s, strategy=code, date=day.date(), prev_date=d.index[n - 1].date(), level=lvl, signal_date=d.index[x["signal"]].date(), entry_day=x["day"]))
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ contract choice
def last_tuesday(y, m):
    d = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    while d.weekday() != 1: d -= timedelta(days=1)
    return d


def pick_expiry(exps, d):
    """Monthly expiry the live code would use on day d.  -> (expiry, None) or (None, reason).  Expired contracts are not in Kite's list."""
    monthly = {}
    for e in exps: monthly[(e.year, e.month)] = max(monthly.get((e.year, e.month), e), e)
    y, m = d.year, d.month
    base = monthly.get((y, m)) or last_tuesday(y, m)
    if base <= d: y, m = y + (m == 12), m % 12 + 1; base = monthly.get((y, m)) or last_tuesday(y, m)
    n = int(np.busday_count(d + timedelta(days=1), base + timedelta(days=1)))
    if n <= ROLL_DAYS: y, m = y + (m == 12), m % 12 + 1
    e = monthly.get((y, m))
    return (e, None) if e else (None, "expired contract (not in Kite list)")


def exit_walk(w, entry):
    sl, tp = entry * (1 - SL_PCT / 100), entry * (1 + TP_PCT / 100)
    for t, o, h, l in zip(w.index, w.o.values, w.h.values, w.l.values):
        if l <= sl: return t, float(min(o, sl)), "STOP"
        if h >= tp: return t, float(max(o, tp)), "TARGET"
    return w.index[-1], float(w.c.iloc[-1]), "TIME"


def find_entry(u, level, code):
    """u = stock 1-minute candles of the day.  -> (timestamp, None) or (None, reason)."""
    r = STRATS[code]; m = minutes(u.index)
    touch = (u.h.values >= level) if r["long"] else (u.l.values <= level)
    if code == "GAPS":
        early = m < r["first"]
        if not early.any(): return None, "no candles before 09:30"
        if (touch & early).any(): return None, "touched before 09:30"
    ok = touch & (m >= r["first"]) & (m <= r["last"])
    if not ok.any(): return None, "level not touched in the entry window"
    return u.index[int(np.argmax(ok))], None


def minute_day(ang, exch, tok, d):
    def fetch():
        rows = ang.candles(exch, tok, "ONE_MINUTE", f"{d} 09:15", f"{d} 15:30")
        if rows is None: return None
        f = to_frame(rows)
        return f[f.index.date == d]
    return cached(f"M_{exch}_{tok}_{d}", fetch)


def option_grid(ang, tok, d, prev):
    """Every minute 09:15..15:29 of the day, forward-filled: Kite only has a candle for a minute WITH a trade, illiquid options have many gaps (live fills them at the ask anyway).
    Before the first trade of the day the previous session's close is the price.  -> ((grid o h l c, real-candle flags, previous close), None) or (None, reason)."""
    P = minute_day(ang, "NFO", tok, d)
    if P is None: return None, "Kite request failed"
    P = P[~P.index.duplicated()]
    P = P[(minutes(P.index) >= mm(9, 15)) & (minutes(P.index) <= EXIT_MIN)]
    if P.empty: return None, "no option trades that day"
    pc = pc_oi = None
    if prev is not None:
        Pv = minute_day(ang, "NFO", tok, prev)
        if Pv is not None and len(Pv):
            Pv = Pv.sort_index(); pc = float(Pv.c.iloc[-1]); pc_oi = float(Pv.oi.dropna().iloc[-1]) if "oi" in Pv and Pv.oi.notna().any() else 0.0
    idx = pd.date_range(pd.Timestamp(d) + pd.Timedelta(hours=9, minutes=15), periods=EXIT_MIN - mm(9, 15) + 1, freq="min")
    G = P[["o", "h", "l", "c"] + (["oi"] if "oi" in P else [])].reindex(idx)
    real = G.c.notna()
    c = G.c.ffill()
    if pc is not None: c = c.fillna(pc)
    for k in ("o", "h", "l"): G[k] = G[k].fillna(c)
    G["c"] = c
    if "oi" in G: G["oi"] = G.oi.ffill()
    keep = G.c.notna()
    if "oi" in G and G.oi.notna().any(): OI_STATE["ok"] += 1
    return (G[keep], real[keep], pc, pc_oi), None


def contracts(ang, opt, stock, d, level, code, te, prev=None):
    """The live strike choice: [first OTM, OTM+1, OTM+2] with planning price, planning OI, entry and exit.  -> (list, reason)."""
    long = STRATS[code]["long"]; side = "CE" if long else "PE"
    chain = opt.get(stock)
    if not chain: return [], "no option contracts in the Kite list"
    exp, why = pick_expiry(list(chain), d)
    if exp is None: return [], why
    strikes = chain[exp].get(side) or {}
    S = sorted(strikes)
    if not S: return [], "no strikes for this expiry"
    i0 = bisect.bisect_left(S, level - 1e-9)                    # first strike at or above the level
    idx = [i0 + i for i in range(OTM_STEPS + 1)] if long else [i0 - 1 - i for i in range(OTM_STEPS + 1)]    # calls: >= level, puts: strictly below
    out, failed, nodata = [], False, False
    for i, j in enumerate(idx):
        if not 0 <= j < len(S): continue
        K = S[j]; tok, lot = strikes[K]
        g, why = option_grid(ang, tok, d, prev)
        if g is None:
            failed |= why == "Kite request failed"; nodata |= why == "no option trades that day"; continue
        G, real, pc, pc_oi = g
        if code == "GAPL":
            plan_px = pc if pc else float(G.o.iloc[0])           # live: planned ~08:45, the price is the option's last price = previous close
            plan_oi = pc_oi or (float(G.oi.dropna().iloc[0]) if "oi" in G and G.oi.notna().any() else 0.0)
        else:
            Q = G[minutes(G.index) < STRATS[code]["first"]]      # live: the price at 09:30 = last traded price before 09:30 (else the previous close)
            plan_px = float(Q.c.iloc[-1]) if len(Q) else pc
            if not plan_px: continue
            plan_oi = (float(Q.oi.dropna().iloc[-1]) if "oi" in Q and Q.oi.notna().any() else 0.0) or (pc_oi or 0.0)
        near = G[G.index <= te]
        if len(near): t_in, entry = near.index[-1], float(near.c.iloc[-1])      # price known at the touch minute (last trade, or the close of the touch-minute candle)
        else:
            a = G[(G.index > te) & (G.index <= te + pd.Timedelta(minutes=15))]
            if a.empty: continue
            t_in, entry = a.index[0], float(a.c.iloc[0])
        w = G[G.index > t_in]
        if w.empty or not entry > 0: continue
        cov = float(real.reindex(w.index).mean()) if len(w) else 0.0
        t_out, px_out, why = exit_walk(w, entry)
        marks = w[w.index <= t_out]
        out.append(dict(otm_step=i, strike=K, expiry=str(exp), lot=lot, plan_price=plan_px, plan_oi=plan_oi, entry_min=int(minutes(pd.DatetimeIndex([t_in]))[0]), entry_price=entry,
                        exit_min=int(minutes(pd.DatetimeIndex([t_out]))[0]), exit_price=px_out, reason=why, coverage=round(cov, 3),
                        marks=dict(zip(minutes(marks.index).tolist(), marks.c.values.tolist()))))
    if out: return out, None
    return [], "Kite request failed" if failed else "no option trades that day" if nodata else "no usable option candles for the OTM strikes"


def process(ang, eq, opt, row):
    """One candidate stock-day -> (event, None) or (None, skip reason)."""
    tok = eq.get(row.stock)
    u = minute_day(ang, "NSE", tok, row.date) if tok else None
    if u is None: return None, ("Kite request failed" if tok else "not in the Kite stock list")
    if u.empty: return None, "no stock minute candles"
    te, why = find_entry(u, row.level, row.strategy)
    if te is None: return None, why
    cs, why = contracts(ang, opt, row.stock, row.date, row.level, row.strategy, te, row.prev_date)
    if not cs: return None, why
    return dict(stock=row.stock, strategy=row.strategy, date=row.date, level=round(row.level, 2), signal_date=row.signal_date, entry_day=int(row.entry_day),
                lot=cs[0]["lot"], touch_min=int(te.hour * 60 + te.minute), contracts=cs), None


def build_events(ang, cand, eq, opt):
    events, skips = [], []
    rows = list(cand.sort_values(["date", "stock"]).itertuples())
    for rnd in range(3):                                                  # round 0 = all, rounds 1-2 = only the ones whose Kite request failed (after a pause)
        failed = []
        for k, row in enumerate(rows, 1):
            ev, why = process(ang, eq, opt, row)
            if ev: events.append(ev)
            elif why == "Kite request failed" and rnd < 2: failed.append(row)
            else: skips.append(dict(stock=row.stock, strategy=row.strategy, date=row.date, level=round(row.level, 2), reason=why))
            if k % 10 == 0 or k == len(rows): print(f"[round {rnd + 1}: {k}/{len(rows)}] Kite calls so far {getattr(ang, 'n', 0)}", flush=True)
        if not failed: break
        print(f"{len(failed)} setups had a failed Kite request - waiting 30 s and trying them again", flush=True)
        time.sleep(30); rows = failed
    return events, skips


# ------------------------------------------------------------------ portfolio replay
def size(ev, cap):
    """The live strike / lot choice for a given per-trade cap, with the live price floor and OI test (OI unknown = test skipped).  -> (contract, lots, None) or (None, 0, reason)."""
    why = []
    for c in ev["contracts"]:
        p, lot, oi = c["plan_price"], c["lot"], c.get("plan_oi", 0.0)
        if p <= LOW_MIN_PRICE: why.append("price at or below Rs 1"); continue
        lots = int(cap // (p * lot))
        if lots < 1: why.append("1 lot costs more than the cap"); continue
        if USE_OI and oi > 0:
            if p <= STRICT_PRICE and oi / lot < STRICT_OI_LOTS: why.append("cheap option, OI below 1000 lots"); continue
            if oi < OI_X_QTY * lots * lot: why.append("OI below 10 x quantity"); continue
        return c, lots, None
    return None, 0, "; ".join(sorted(set(why))) or "no option"


def mark(t, m):
    ks = [k for k in t["marks"] if k <= m]
    return t["marks"][max(ks)] if ks else t["entry_price"]


def trade_cost(t):
    return (t["entry_price"] + t["exit_price"]) * t["qty"] / 2 * COST_PCT / 100 + BROKERAGE


def replay_day(day_events, equity):
    """Minute by minute, like the manager.  -> (trades, skips)."""
    trades, skips = [], []
    evs = sorted(day_events, key=lambda e: (e["touch_min"], e["strategy"] != "GAPL", e["stock"]))
    stopped = False
    for m in range(mm(9, 15), EXIT_MIN + 1):
        if LOSS_STOP_PCT and trades and not stopped:
            pnl = sum(((t["exit_price"] if t["exit_min"] <= m else mark(t, m)) - t["entry_price"]) * t["qty"] for t in trades)
            invested = sum(t["cost"] for t in trades)
            stopped = -pnl > equity * LOSS_STOP_PCT / 100 or -pnl > invested * LOSS_STOP_PCT / 100
        for e in (x for x in evs if x["touch_min"] == m):
            code = e["strategy"]
            def no(why): skips.append(dict(stock=e["stock"], strategy=code, date=e["date"], level=e["level"], reason=why))
            funds = equity
            if code == "GAPS": funds = equity - sum(t["cost"] for t in trades if t["strategy"] == "GAPL" and t["entry_min"] < mm(9, 30) <= t["exit_min"])
            c, lots, why = size(e, funds * CAP_PCT / 100)
            if c is None: no(why); continue
            if stopped: no("day loss stop"); continue
            open_ = [t for t in trades if t["entry_min"] <= m <= t["exit_min"]]
            held = [t for t in open_ if t["strategy"] == code]
            limit = STRATS[code]["max_open"]
            if code == "GAPS" and len(held) >= limit and sum(mark(t, m) >= t["entry_price"] * 0.95 for t in held) >= 2: limit = 4
            if len(held) >= limit: no("max open trades"); continue
            qty = lots * e["lot"]; cost = qty * c["entry_price"]
            if FUND_LIMIT_PCT and sum(t["cost"] for t in open_) + cost > equity * FUND_LIMIT_PCT / 100: no("30% fund limit"); continue
            t = dict({k: v for k, v in e.items() if k not in ("contracts", "lot")}, **{k: v for k, v in c.items() if k != "lot"}, lots=lots, qty=qty, cost=cost)
            t["gross_pnl"] = (t["exit_price"] - t["entry_price"]) * qty
            t["costs"] = trade_cost(t); t["net_pnl"] = t["gross_pnl"] - t["costs"]
            t["ret_pct"] = (t["exit_price"] / t["entry_price"] - 1) * 100
            trades.append(t)
    return trades, skips


def replay(events, trade_days):
    equity, trades, skips, daily = FUNDS, [], [], []
    for d in trade_days:
        base = equity if COMPOUND else FUNDS
        t, s = replay_day([e for e in events if e["date"] == d], base)
        pnl = sum(x["net_pnl"] for x in t); equity += pnl
        trades += t; skips += s; daily.append(dict(date=d, trades=len(t), net_pnl=round(pnl, 2), equity=round(equity, 2)))
    return pd.DataFrame(trades), skips, pd.DataFrame(daily)


# ------------------------------------------------------------------ report
def stats(g):
    w, l = g.net_pnl[g.net_pnl > 0].sum(), -g.net_pnl[g.net_pnl < 0].sum()
    return dict(trades=len(g), win_pct=round((g.net_pnl > 0).mean() * 100, 1), gross_pnl=round(g.gross_pnl.sum()), costs=round(g.costs.sum()), net_pnl=round(g.net_pnl.sum()),
                avg_ret_pct=round(g.ret_pct.mean(), 2), profit_factor=round(w / l, 2) if l else float("inf"))


def table(rows):
    if not rows: return "(none)"
    k = list(rows[0])
    return "\n".join(["| " + " | ".join(k) + " |", "|" + "---|" * len(k)] + ["| " + " | ".join(str(r[c]) for c in k) + " |" for r in rows])


def report(T, skips, D):
    S = pd.DataFrame(skips)
    L = [f"# Live GAP strategy backtest (Kite Connect data): {START} to {END}", "",
         f"Funds Rs {FUNDS:,.0f} ({'compounding' if COMPOUND else 'fixed'}), {CAP_PCT:g}% per trade, costs {COST_PCT:g}% + Rs {BROKERAGE:g} per trade (estimate). OI test: {'on' if USE_OI else 'OFF'} (OI values found for {OI_STATE['ok']} option contract-days).", ""]
    if T.empty:
        L.append("No trades.")
    else:
        eq = np.r_[FUNDS, D.equity.values]; peak = np.maximum.accumulate(eq); dd = (eq - peak)
        L += [f"**Net PnL Rs {T.net_pnl.sum():,.0f} ({T.net_pnl.sum() / FUNDS * 100:.1f}% on funds)**, max drawdown Rs {dd.min():,.0f} ({(dd / peak).min() * 100:.1f}%, day-end), "
              f"winning days {int((D.net_pnl > 0).sum())} / {int((D.trades > 0).sum())}", ""]
        L += ["## By strategy", "", table([dict(strategy="ALL", **stats(T))] + [dict(strategy=k, **stats(g)) for k, g in T.groupby("strategy")]), ""]
        L += ["## Exit reasons", "", table([dict(strategy=a, reason=b, **stats(g)) for (a, b), g in T.groupby(["strategy", "reason"])]), ""]
    if len(S) and (S.reason == "no stock minute candles").any():
        nd = S[S.reason == "no stock minute candles"]
        L += [f"**Note: Kite returned no 1-minute candles for {len(nd)} setups (dates {min(nd.date)} to {max(nd.date)}).**  Kite has no 1-minute candles for these days (expired contracts are not listed) - those days are NOT tested; a longer test needs another 1-minute source.", ""]
    if len(S):
        L += ["## Setups not traded", "", table([dict(strategy=a, reason=b, count=int(n)) for (a, b), n in S.groupby(["strategy", "reason"]).size().items()]), ""]
    return "\n".join(L)


def save_trades(T):
    """trades.csv = exactly the trades of the report (one row per trade).  Always written, with a header, and read back to check the row count."""
    p = f"{OUT}/trades.csv"
    out = T.drop(columns=["marks"], errors="ignore").copy()
    for c in ("touch_min", "entry_min", "exit_min"):
        if c in out: out[c.replace("_min", "_time")] = out.pop(c).map(lambda v: hhmm(int(v)))
    if out.empty:                                                  # no trades: header only, so the file is never empty
        open(p, "w").write("stock,strategy,date,level,status,reason\n"); print("trades.csv: 0 trades", flush=True); return
    out.round(2).to_csv(p, index=False)
    n = len(pd.read_csv(p))
    print(f"trades.csv: {n} rows written ({os.path.getsize(p)} bytes); report trades: {len(T)}", flush=True)
    if n != len(T): raise Fatal(f"trades.csv has {n} rows but the report has {len(T)} trades")


def save_extras(T, skips):
    tr = [dict(stock=r.stock, strategy=r.strategy, date=r.date, level=r.level, status="TRADED", reason=r.reason) for r in T.itertuples()] if len(T) else []
    sk = [dict(s, status="SKIPPED") for s in skips]
    pd.DataFrame(tr + sk, columns=["stock", "strategy", "date", "level", "status", "reason"]).sort_values(["date", "stock"]).to_csv(f"{OUT}/all_setups.csv", index=False)
    rows = [dict(stock=r.stock, strategy=r.strategy, date=r.date, time=hhmm(k), option_close=v) for r in T.itertuples() for k, v in r.marks.items()] if len(T) else []
    pd.DataFrame(rows, columns=["stock", "strategy", "date", "time", "option_close"]).to_csv(f"{OUT}/trade_minute_prices.csv", index=False)
    with open(f"{OUT}/settings.txt", "w") as f:
        f.write("\n".join(f"{k}={globals()[k]}" for k in ("START", "END", "USE_OI", "FUNDS", "COMPOUND", "CAP_PCT", "FUND_LIMIT_PCT", "LOSS_STOP_PCT", "COST_PCT", "BROKERAGE", "SL_PCT", "TP_PCT")) + "\n")


def compare_live(path, T, skips):
    """Checks every BUY of your Kite tradebook (csv with symbol, date, side, time) against the backtest.  -> report text; also writes compare_live.csv."""
    import re
    L = pd.read_csv(path); L.columns = [c.strip().lower() for c in L.columns]
    sc = next((c for c in ("symbol", "tradingsymbol") if c in L), None)
    dc = next((c for c in ("date", "trade_date", "order_execution_time") if c in L), None)
    if not sc or not dc: return "Live trades file needs the columns symbol and date (and side / trade_type, time)."
    side = next((c for c in ("side", "trade_type", "type") if c in L), None)
    tcol = next((c for c in ("time", "order_execution_time", "trade_time") if c in L), None)
    if side: L = L[L[side].astype(str).str.upper().str.startswith("B")]
    rows, seen = [], set()
    for r in L.to_dict("records"):
        m = re.match(r"^(.+?)(\d{2}[A-Z]{3})(\d+(?:\.\d+)?)(CE|PE)$", str(r[sc]).strip().upper())
        if not m: continue
        stock, strike, typ = m.group(1), float(m.group(3)), m.group(4)
        d = pd.to_datetime(str(r[dc])).date()
        key = (stock, d, strike, typ)
        if key in seen: continue
        seen.add(key)
        hit = T[(T.stock == stock) & (T.date == d)] if len(T) else T
        why = "; ".join(sorted({s["reason"] for s in skips if s["stock"] == stock and s["date"] == d})) or "setup not found (not in the backtest candidates)"
        if len(hit):
            h = hit.iloc[0]
            st = "MATCH" if abs(float(h.strike) - strike) < 1e-6 else "SAME DAY, OTHER STRIKE"
            rows.append(dict(live_option=f"{stock} {strike:g}{typ}", date=d, live_time=str(r[tcol])[-8:] if tcol else "", status=st, bt_strategy=h.strategy, bt_strike=h.strike,
                             bt_entry_time=hhmm(int(h.entry_min)), bt_entry_price=round(float(h.entry_price), 2), bt_exit=h.reason, note=""))
        else:
            rows.append(dict(live_option=f"{stock} {strike:g}{typ}", date=d, live_time=str(r[tcol])[-8:] if tcol else "", status="NOT TRADED", bt_strategy="", bt_strike="",
                             bt_entry_time="", bt_entry_price="", bt_exit="", note=why))
    C = pd.DataFrame(rows)
    if C.empty: return "No option BUY rows found in the live trades file."
    C.to_csv(f"{OUT}/compare_live.csv", index=False)
    n, same, any_ = len(C), int((C.status == "MATCH").sum()), int((C.status != "NOT TRADED").sum())
    lines = ["## Comparison with your live trades", "", f"Live buys {n}: traded in the backtest on the same day {any_}, with the same strike {same}.", "", table(C.drop(columns=["bt_exit"]).astype(str).to_dict("records")), ""]
    d0 = min(C.date)
    extra = T[(T.date >= d0) & ~T.set_index(["stock", "date"]).index.isin(list(zip(C.live_option.str.split(" ").str[0], C.date)))] if len(T) else T
    if len(extra): lines += ["Backtest trades on or after the first live day that are NOT in your live trades:", "", table(extra[["stock", "strategy", "date", "strike", "entry_price", "reason"]].astype(str).to_dict("records")), ""]
    return "\n".join(lines)


def main():
    os.makedirs(OUT, exist_ok=True); os.makedirs(CACHE, exist_ok=True)
    print(f"Backtest {START} .. {END}, {len(SYMBOLS)} stocks, funds Rs {FUNDS:,.0f}", flush=True)
    global KITE
    ang = KITE = Kite(); eq, opt = load_master(ang)
    daily = daily_candles(ang, eq)
    cand = candidates(daily, pd.Timestamp(START), pd.Timestamp(END))
    if cand.empty: sys.exit("No setups in this period")
    print(f"{len(cand)} candidate stock-days", flush=True)
    events, skips = build_events(ang, cand, eq, opt)
    days = sorted({x.date() for d in daily.values() for x in d.index if pd.Timestamp(START) <= x <= pd.Timestamp(END)})
    T, s2, D = replay(events, days)
    skips += s2
    save_trades(T)
    pd.DataFrame(skips).to_csv(f"{OUT}/skipped.csv", index=False)
    save_extras(T, skips)
    D.to_csv(f"{OUT}/daily.csv", index=False)
    text = report(T, skips, D)
    lp = os.environ.get("LB_LIVE_TRADES") or ("live_trades.csv" if os.path.exists("live_trades.csv") else "")
    if lp and os.path.exists(lp):
        try: text += "\n\n" + compare_live(lp, T, skips)
        except Exception as e: text += f"\n\nLive trades comparison failed: {e!r}"
    open(f"{OUT}/REPORT.md", "w").write(text)
    print(text, flush=True)
    failed = sum(1 for s in skips if s["reason"] == "Kite request failed")
    if failed: print(f"WARNING: {failed} setups skipped because an Kite request failed - run again to retry them (done requests are cached)", flush=True)


if __name__ == "__main__":
    try: main()
    except Fatal as e: sys.exit(f"STOP: {e}")
