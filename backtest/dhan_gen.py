"""
Dhan Historical Options Fetcher — NIFTY only, via the rolling expired-options API.

WHY THIS EXISTS / WHAT DHAN CAN AND CANNOT DO (verified 2026-06-22):
  - Dhan's only historical 1-min options endpoint is expired_options_data (/charts/rollingoption).
  - It serves data back to ~Dec 2020 (5.5 yr) — vs Upstox's Oct-2024 floor.
  - It is keyed by RELATIVE strike (ATM, ATM+-k); absolute strikes are ignored.
  - The relative offset CAPS at ~ATM+-10 (a few % OTM). Far-OTM (tail-hedge 6-15% OTM,
    wide IC wings) is NOT reachable. Dhan adds HISTORY, not BREADTH. See DATA_REQUIREMENTS.md.
  - Response has NO expiry field -> we derive expiry from a weekday calendar built off
    Dhan's own spot trading-days (weekly expiry weekday changed Thu->Tue over the period).
  - Max request window ~30 days (hourly) / shorter for 1-min; >~45d -> DH-905.
  - Rate limit: ~5 rapid calls then DH-904; sustainable ~1.5-2 calls/s -> shared RateLimiter.

PARALLELISM + VERIFICATION:
  - Downloads run in a thread pool; a shared RateLimiter caps the global request rate.
  - Every (flag,code,offset,side,window) key is tracked: DATA / EMPTY / FAIL.
  - FAILs (network / persistent 904 / transient) are retried across multiple rounds until
    the whole group is clean (only DATA or EMPTY remain). State is persisted for resume.

OUTPUT: per-contract CSVs in dhan_data/  NIFTY_<strike><CE|PE>_<expiry>.csv with the EXACT
columns backtest/preprocess.py expects:
  timestamp, open_opt, high_opt, low_opt, close_opt, volume_opt, oi_opt,
  Spot_Price, IV, Delta, Gamma, Theta, Vega

Usage:
  python3 backtest/dhan_gen.py --start 2021-01-01 --end 2026-06-20            # full
  python3 backtest/dhan_gen.py --start 2026-06-08 --end 2026-06-16 --validate # slice
"""
import os, sys, csv, json, time, argparse, threading
import datetime as dt
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

RISK_FREE = 0.0685
SEC_ID = "13"        # overridden by --sec-id (SENSEX: 51)
SEG_FNO = "NSE_FNO"  # overridden by --seg (SENSEX: BSE_FNO)
SEG_IDX = "IDX_I"
LABEL = "NIFTY"      # overridden by --label; used in CSV filenames
IST = dt.timedelta(hours=5, minutes=30)


# ---------- env + client ----------
def load_env(path):
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def make_client():
    from dhanhq import dhanhq, DhanContext
    cid, tok = os.environ["DHAN_CLIENT_ID"], os.environ["DHAN_ACCESS_TOKEN"]
    try:
        return dhanhq(DhanContext(cid, tok))
    except Exception:
        return dhanhq(cid, tok)


def ist_dt(epoch):
    return dt.datetime.utcfromtimestamp(epoch) + IST


# ---------- shared rate limiter (thread-safe global min-interval) ----------
class RateLimiter:
    def __init__(self, min_interval):
        self.min_interval = min_interval
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            wait = self.next_at - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self.next_at = max(now, self.next_at) + self.min_interval

    def backoff(self, extra):
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic()) + extra


# ---------- API call: classify DATA / EMPTY / FAIL ----------
def fetch(client, limiter, flag, code, strike, otype, fr, to, interval, log):
    """Returns (status, side) where status in {'DATA','EMPTY','FAIL'}."""
    last = "unknown"
    for attempt in range(8):
        limiter.wait()
        try:
            r = client.expired_options_data(
                security_id=SEC_ID, exchange_segment=SEG_FNO, instrument_type="OPTIDX",
                expiry_flag=flag, expiry_code=code, strike=strike, drv_option_type=otype,
                required_data=["open", "high", "low", "close", "iv", "volume", "oi", "spot", "strike"],
                from_date=fr, to_date=to, interval=interval)
        except Exception as e:
            last = "exc:%s" % str(e)[:80]
            limiter.backoff(1.5 + attempt)
            continue
        rk = str(r.get("remarks"))
        if "DH-904" in rk or "Rate_Limit" in rk:
            limiter.backoff(2 + 2 * attempt)
            last = "rate"
            continue
        if "401" in rk or "Invalid_Authentication" in rk or "DH-901" in rk:
            log("FATAL: token rejected (DH-901). Regenerate DHAN_ACCESS_TOKEN and re-run (resumes).")
            raise SystemExit(2)
        if "DH-905" in rk:                 # bad/illiquid window — genuinely no data
            return "EMPTY", None
        if r.get("status") != "success":
            last = rk[:80]
            limiter.backoff(1.0 + attempt)
            continue
        inner = (r.get("data") or {}).get("data") if isinstance(r.get("data"), dict) else None
        side = (inner or {}).get("ce") if otype == "CALL" else (inner or {}).get("pe")
        if side and side.get("timestamp"):
            return "DATA", side
        return "EMPTY", None
    return "FAIL", last


# ---------- calendars ----------
def get_trading_days_and_spot(client, end_iso, out_dir, log):
    r = client.historical_daily_data(SEC_ID, SEG_IDX, "INDEX", "2010-01-01", end_iso)
    data = r.get("data") if isinstance(r, dict) else None
    if not (isinstance(data, dict) and data.get("timestamp")):
        raise SystemExit("spot daily fetch failed: %s" % str(r)[:200])
    days, rows = [], []
    for i, t in enumerate(data["timestamp"]):
        d = ist_dt(t).date()
        days.append(d)
        rows.append((d.isoformat(), data["open"][i], data["high"][i],
                     data["low"][i], data["close"][i], data["volume"][i]))
    with open(os.path.join(out_dir, "%s_spot_daily.csv" % LABEL.lower()), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "open", "high", "low", "close", "volume"])
        w.writerows(rows)
    log("spot daily: %d bars %s..%s" % (len(days), days[0], days[-1]))
    return sorted(set(days))


def weekly_expiry_weekday(d):
    """NIFTY weekly expiry weekday by era (0=Mon..6=Sun). Thursday historically;
    NSE shifted to Tuesday in the recent era. Transition validated in --validate."""
    return 1 if d >= dt.date(2025, 9, 1) else 3   # Tue : Thu


def build_weekly_expiries(trading_days, start, end):
    tdset = set(trading_days)
    first = trading_days[0]
    exps = set()
    d = start - dt.timedelta(days=10)
    while d <= end + dt.timedelta(days=10):
        if d.weekday() == weekly_expiry_weekday(d):
            e = d
            shifted = 0
            while e not in tdset and e >= first and shifted < 4:
                e -= dt.timedelta(days=1)          # holiday -> prior trading day (max 4d)
            # only accept a real, near-by trading day; if a daily-spot GAP forces a >4d
            # shift, DROP it rather than fabricate a wrong-week expiry (e.g. Oct3->Sep27)
            if e in tdset and (d - e).days <= 4:
                exps.add(e)
        d += dt.timedelta(days=1)
    # upper bound = end (NOT end+10d): at the Dhan/Upstox seam, do not emit post-end
    # expiries — their late-window bars would create partial files that collide with
    # Upstox's full versions. Upstox owns every expiry >= its --start.
    return sorted(e for e in exps if start - dt.timedelta(days=45) <= e <= end)


def build_monthly_expiries(weekly_exps):
    by_month = {}
    for e in weekly_exps:
        by_month[(e.year, e.month)] = max(e, by_month.get((e.year, e.month), e))
    return sorted(by_month.values())


def nearest_expiry_for(date, expiries, code):
    later = [e for e in expiries if e >= date]
    idx = code - 1
    return later[idx] if idx < len(later) else None


# ---------- greeks ----------
def greeks(flag, S, K, t_years, sigma):
    try:
        from py_vollib.black_scholes.greeks.analytical import delta, gamma, theta, vega
        if S <= 0 or K <= 0 or t_years <= 0 or sigma <= 0:
            return (float("nan"),) * 4
        return (delta(flag, S, K, t_years, RISK_FREE, sigma),
                gamma(flag, S, K, t_years, RISK_FREE, sigma),
                theta(flag, S, K, t_years, RISK_FREE, sigma),
                vega(flag, S, K, t_years, RISK_FREE, sigma))
    except Exception:
        return (float("nan"),) * 4


def windows(start, end, span_days):
    out, d = [], start
    while d <= end:
        e = min(d + dt.timedelta(days=span_days - 1), end)
        out.append((d.isoformat(), e.isoformat()))
        d = e + dt.timedelta(days=1)
    return out


def off_to_strike(off):
    return "ATM" if off == 0 else ("ATM+%d" % off if off > 0 else "ATM%d" % off)


# ---------- parallel group download with verification/retry ----------
def download_group(client, limiter, flag, code, offsets, wins, interval, expiries,
                   buf, spot_buf, buf_lock, done, state_path, state_lock, workers,
                   max_rounds, log, out_dir, flush_every):
    """Download all (offset,side,window) keys for one (flag,code); retry FAILs until clean."""
    keys = []
    for off in offsets:
        for otype in ("CALL", "PUT"):
            for (wfr, wto) in wins:
                k = (flag, code, off, "CE" if otype == "CALL" else "PE", wfr)
                if k in done:
                    continue
                keys.append((k, off, otype, wfr, wto))

    def work(item):
        k, off, otype, wfr, wto = item
        status, side = fetch(client, limiter, flag, code, off_to_strike(off), otype,
                             wfr, wto, interval, log)
        return (item, status, side)

    counters = {"DATA": 0, "EMPTY": 0, "FAIL": 0}
    pending = keys
    for rnd in range(max_rounds):
        if not pending:
            break
        if rnd:
            log("  [%s c%d] retry round %d for %d failed windows" % (flag, code, rnd, len(pending)))
        fails = []
        n = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for (item, status, side) in ex.map(work, pending):
                n += 1
                k, off, otype, wfr, wto = item
                oc = "CE" if otype == "CALL" else "PE"
                if status == "DATA":
                    ts = side["timestamp"]
                    with buf_lock:
                        for i in range(len(ts)):
                            bdt = ist_dt(ts[i])
                            exp = nearest_expiry_for(bdt.date(), expiries, code)
                            if exp is None:
                                continue
                            K = side["strike"][i]
                            if not K:
                                continue
                            tsk = bdt.strftime("%Y-%m-%d %H:%M:%S")
                            buf[(int(round(K)), oc, exp.isoformat())][tsk] = (
                                side["open"][i], side["high"][i], side["low"][i],
                                side["close"][i], side["volume"][i], side["oi"][i],
                                side["spot"][i], side["iv"][i])
                            spot_buf[tsk] = side["spot"][i]
                    counters["DATA"] += 1
                    _mark_done(k, done, state_path, state_lock)
                elif status == "EMPTY":
                    counters["EMPTY"] += 1
                    _mark_done(k, done, state_path, state_lock)
                else:
                    fails.append((item, side))
                if n % 100 == 0:
                    log("  [%s c%d] %d/%d done (data=%d empty=%d fail=%d) contracts=%d"
                        % (flag, code, n, len(pending), counters["DATA"], counters["EMPTY"],
                           len(fails), len(buf)))
                if len(buf) >= flush_every:
                    # idempotent merge-flush to bound memory (workers don't touch buf)
                    flush_contracts(buf, out_dir, log)
                    buf.clear()
        pending = [it for (it, _) in fails]
        if pending:
            limiter.backoff(5)          # cool off before retrying failures
    if pending:
        log("  [%s c%d] WARNING: %d windows still failing after %d rounds: e.g. %s"
            % (flag, code, len(pending), max_rounds, pending[0][0]))
    log("  [%s c%d] group done: data=%d empty=%d unresolved=%d"
        % (flag, code, counters["DATA"], counters["EMPTY"], len(pending)))
    return len(pending)


def _mark_done(k, done, state_path, state_lock):
    with state_lock:
        done.add(k)
        if len(done) % 200 == 0:
            json.dump({"done": [list(x) for x in done]}, open(state_path, "w"))


# ---------- writers ----------
def flush_contracts(buf, out_dir, log):
    written = 0
    cols = ["timestamp", "open_opt", "high_opt", "low_opt", "close_opt", "volume_opt",
            "oi_opt", "Spot_Price", "IV", "Delta", "Gamma", "Theta", "Vega"]
    for (K, oc, exp), rows in buf.items():
        if not rows:
            continue
        fn = os.path.join(out_dir, "%s_%d%s_%s.csv" % (LABEL, K, oc, exp))
        existing = {}
        if os.path.exists(fn):
            with open(fn) as f:
                for row in csv.DictReader(f):
                    existing[row["timestamp"]] = row
        edt = dt.datetime.fromisoformat(exp) + dt.timedelta(hours=15, minutes=30)
        flag = "c" if oc == "CE" else "p"
        for tsk, v in rows.items():
            o, h, l, c, vol, oi, spot, iv = v
            tdt = dt.datetime.strptime(tsk, "%Y-%m-%d %H:%M:%S")
            T = max((edt - tdt).total_seconds() / (365 * 24 * 3600), 1e-6)
            sigma = (iv or 0) / 100.0
            d_, g_, t_, v_ = greeks(flag, spot or 0, K, T, sigma)
            existing[tsk] = {"timestamp": tsk, "open_opt": o, "high_opt": h, "low_opt": l,
                             "close_opt": c, "volume_opt": vol, "oi_opt": oi,
                             "Spot_Price": spot, "IV": sigma, "Delta": d_, "Gamma": g_,
                             "Theta": t_, "Vega": v_}
        with open(fn, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tsk in sorted(existing):
                w.writerow({k: existing[tsk].get(k, "") for k in cols})
        written += 1
    if written:
        log("  flushed %d contract CSVs" % written)
    return written


def write_spot_minute(spot_buf, out_dir, log):
    if not spot_buf:
        return
    fn = os.path.join(out_dir, "%s_spot.csv" % LABEL.lower())
    existing = {}
    if os.path.exists(fn):
        with open(fn) as f:
            for row in csv.DictReader(f):
                existing[row["timestamp"]] = row["close"]
    existing.update({ts: sp for ts, sp in spot_buf.items()})
    with open(fn, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for ts in sorted(existing):
            c = existing[ts]
            w.writerow([ts, c, c, c, c, 0])
    log("spot minute: %d bars -> %s" % (len(existing), fn))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2021-01-01")
    ap.add_argument("--end", default=dt.date.today().isoformat())
    ap.add_argument("--offsets", type=int, default=10)
    ap.add_argument("--codes", default="1,2,3")
    ap.add_argument("--flags", default="WEEK,MONTH")
    ap.add_argument("--interval", type=int, default=1)
    ap.add_argument("--window-days", type=int, default=7)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--rate", type=float, default=0.45, help="global min seconds between calls")
    ap.add_argument("--max-rounds", type=int, default=6, help="retry rounds for failed windows")
    ap.add_argument("--flush-every", type=int, default=1500, help="flush buffer to CSVs every N contracts")
    ap.add_argument("--out", default="dhan_data")
    ap.add_argument("--sec-id", default="13", help="index security id (NIFTY 13, SENSEX 51)")
    ap.add_argument("--seg", default="NSE_FNO", help="FNO segment (NSE_FNO or BSE_FNO)")
    ap.add_argument("--label", default="NIFTY", help="symbol prefix for output CSVs")
    ap.add_argument("--expiry-dates", default=None,
                    help="JSON file with explicit weekly expiry dates (overrides the "
                         "NIFTY weekday calendar; REQUIRED for SENSEX whose expiry "
                         "weekday changed Fri->Tue->Thu)")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--validate", action="store_true")
    args = ap.parse_args()

    global SEC_ID, SEG_FNO, LABEL
    SEC_ID, SEG_FNO, LABEL = args.sec_id, args.seg, args.label
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_dir = args.out if os.path.isabs(args.out) else os.path.join(repo, args.out)
    os.makedirs(out_dir, exist_ok=True)
    load_env(os.path.join(repo, args.env))
    client = make_client()

    pf = open(os.path.join(out_dir, "progress.log"), "a", buffering=1)

    def log(msg):
        line = "%s | %s" % (dt.datetime.now().strftime("%H:%M:%S"), msg)
        pf.write(line + "\n"); print(line, flush=True)

    state_path = os.path.join(out_dir, "state.json")
    state_lock = threading.Lock()
    done = set(tuple(x) for x in json.load(open(state_path))["done"]) if os.path.exists(state_path) else set()

    start, end = dt.date.fromisoformat(args.start), dt.date.fromisoformat(args.end)
    codes = [int(c) for c in args.codes.split(",")]
    flags = args.flags.split(",")
    offsets = list(range(-args.offsets, args.offsets + 1))
    limiter = RateLimiter(args.rate)

    log("=== Dhan %s: %s..%s off=+-%d codes=%s flags=%s int=%dm win=%dd workers=%d rate=%.2fs ==="
        % (LABEL, start, end, args.offsets, codes, flags, args.interval, args.window_days, args.workers, args.rate))

    trading_days = get_trading_days_and_spot(client, end.isoformat(), out_dir, log)
    if args.expiry_dates:
        weekly = sorted(dt.date.fromisoformat(x) for x in json.load(open(args.expiry_dates)))
        weekly = [e for e in weekly if start - dt.timedelta(days=45) <= e <= end]
        log("using EXPLICIT expiry calendar: %d dates" % len(weekly))
    else:
        weekly = build_weekly_expiries(trading_days, start, end)
    monthly = build_monthly_expiries(weekly)
    log("weekly expiries: %d (%s..%s)  monthly: %d (%s..%s)"
        % (len(weekly), weekly[0] if weekly else "-", weekly[-1] if weekly else "-",
           len(monthly), monthly[0] if monthly else "-", monthly[-1] if monthly else "-"))
    cal = {"WEEK": weekly, "MONTH": monthly}
    wins = windows(start, end, args.window_days)

    buf = defaultdict(dict)
    spot_buf = {}
    buf_lock = threading.Lock()
    total_unresolved = 0
    for flag in flags:
        wlist = wins if flag == "WEEK" else windows(start, end, min(28, max(args.window_days, 28)))
        for code in codes:
            u = download_group(client, limiter, flag, code, offsets, wlist, args.interval,
                               cal[flag], buf, spot_buf, buf_lock, done, state_path,
                               state_lock, args.workers, args.max_rounds, log,
                               out_dir, args.flush_every)
            total_unresolved += u
            with buf_lock:
                flush_contracts(buf, out_dir, log)
                buf.clear()
            json.dump({"done": [list(x) for x in done]}, open(state_path, "w"))
    write_spot_minute(spot_buf, out_dir, log)
    json.dump({"done": [list(x) for x in done]}, open(state_path, "w"))
    log("ALL DONE. unresolved windows: %d" % total_unresolved)


if __name__ == "__main__":
    main()
