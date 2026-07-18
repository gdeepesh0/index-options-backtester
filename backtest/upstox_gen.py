"""
Upstox Historical Data Fetcher -- Multi-Underlying (NIFTY, BANKNIFTY) + Greeks.

Usage:
  python backtest/upstox_gen.py --full                            # everything (spot+options, Jan 2022 to May 2026)
  python backtest/upstox_gen.py --spot-only                       # spot backfill only
  python backtest/upstox_gen.py --backtest --underlyings NIFTY BANKNIFTY --workers 4
"""
import requests, urllib.parse, pandas as pd, numpy as np, time, os, sys, argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from datetime import datetime
from dateutil.relativedelta import relativedelta
from vollib.black_scholes.implied_volatility import implied_volatility
from vollib.black_scholes.greeks.analytical import delta, gamma, theta, vega

API_KEY = os.environ.get("UPSTOX_API_KEY", "")
API_SECRET = os.environ.get("UPSTOX_API_SECRET", "")
REDIRECT_URI = 'https://127.0.0.1'
EXACT_RISK_FREE_RATE = 0.0685
BASE_DIR = "upstox_data"

# Underlying definitions
UNDERLYINGS = {
    "NIFTY": {
        "spot_key": "NSE_INDEX|Nifty 50",
        "step": 50,
        "prefix": "",
    },
    "BANKNIFTY": {
        "spot_key": "NSE_INDEX|Nifty Bank",
        "step": 100,
        "prefix": "BANKNIFTY",
    },
}

os.makedirs(BASE_DIR, exist_ok=True)


def _round_strike(price, step):
    return int(round(price / step) * step)


def _atm_strikes(spot, n, step):
    atm = _round_strike(spot, step)
    lo = atm - n * step
    hi = atm + n * step
    return list(range(lo, hi + step, step))


def safe_get(url, headers, retries=5):
    for a in range(retries):
        try:
            r = requests.get(url, headers=headers, timeout=30)
            if r.status_code in (429, 502, 503, 504):
                w = 2 ** a + 5
                print(f"   [NET] retry {w}s (HTTP {r.status_code})")
                time.sleep(w)
                continue
            r.raise_for_status()
            return r.json()
        except requests.exceptions.RequestException as e:
            w = 2 ** a
            print(f"   [NET] retry {w}s ({e})")
            time.sleep(w)
    raise ConnectionError(f"unreachable after {retries}")


def get_access_token():
    url = f"https://api.upstox.com/v2/login/authorization/dialog?response_type=code&client_id={API_KEY}&redirect_uri={REDIRECT_URI}"
    print(f"1. Authorize:\n{url}\n")
    ru = input("Paste broken 127.0.0.1 URL: ").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(ru).query).get('code')[0]
    r = requests.post('https://api.upstox.com/v2/login/authorization/token',
        headers={'accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded'},
        data={'code': code, 'client_id': API_KEY, 'client_secret': API_SECRET,
              'redirect_uri': REDIRECT_URI, 'grant_type': 'authorization_code'})
    return r.json()['access_token']


def get_all_archived_expiries(token, spot_key):
    u = f"https://api.upstox.com/v2/expired-instruments/expiries?instrument_key={urllib.parse.quote(spot_key)}"
    r = safe_get(u, {'Accept': 'application/json', 'Authorization': f'Bearer {token}'})
    if r.get('status') == 'success':
        return r.get('data', [])[::-1]
    raise Exception(f"expiries fail: {r}")


def get_all_contracts_for_expiry(token, expiry_date, spot_key):
    """Fetch ALL option contracts for an expiry in a single API call."""
    u = f"https://api.upstox.com/v2/expired-instruments/option/contract?instrument_key={urllib.parse.quote(spot_key)}&expiry_date={expiry_date}"
    r = safe_get(u, {'Accept': 'application/json', 'Authorization': f'Bearer {token}'})
    contracts = {}
    if r.get('status') == 'success':
        for c in r.get('data', []):
            try:
                s = int(float(c.get('strike_price', 0)))
                ot = c.get('instrument_type', '')
                ik = c.get('instrument_key', '')
                if s > 0 and ot and ik:
                    contracts[(s, ot)] = ik
            except (ValueError, TypeError):
                pass
    return contracts


def _monthly_chunks(start, end):
    cs = []
    c = datetime.strptime(start, '%Y-%m-%d')
    e = datetime.strptime(end, '%Y-%m-%d')
    # FIX (0-DTE gap): inclusive of the end/expiry day. With `< e` the last chunk's to-date
    # lands on expiry-1 whenever the window's start month is 30 days long, so the EXPIRY-DAY
    # (0-DTE) candle was never requested -> whole-month gaps (Oct'24, Dec'24, May'25, Jul'25,
    # Oct'25, Dec'25, May'26). `<= e` emits a final {expiry, expiry} chunk. Mirrors dhan_gen.py
    # windows() (`while d <= end`), which is why the Dhan deep-history 0-DTE data is intact.
    while c <= e:
        ce = min(c + relativedelta(months=1) - relativedelta(days=1), e)
        cs.append({'from': c.strftime('%Y-%m-%d'), 'to': ce.strftime('%Y-%m-%d')})
        c = ce + relativedelta(days=1)
    return cs


def fetch_stitched_data(token, instrument_key, start_date, end_date, is_expired=False):
    chunks = _monthly_chunks(start_date, end_date)
    # belt-and-suspenders: the request window must always reach the requested end (expiry) day
    if chunks and chunks[-1]['to'] != end_date:
        chunks.append({'from': end_date, 'to': end_date})
    all_c = []
    ek = urllib.parse.quote(instrument_key)
    hd = {'Accept': 'application/json', 'Authorization': f'Bearer {token}'}
    bp = "expired-instruments/historical-candle" if is_expired else "historical-candle"
    for ch in chunks:
        u = f"https://api.upstox.com/v2/{bp}/{ek}/1minute/{ch['to']}/{ch['from']}"
        r = safe_get(u, hd)
        if 'data' in r and 'candles' in r['data'] and r['data']['candles']:
            all_c.extend(r['data']['candles'])
        time.sleep(0.4)
    if not all_c:
        return pd.DataFrame()
    df = pd.DataFrame(all_c, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume', 'oi'])
    df['timestamp'] = pd.to_datetime(df['timestamp'], format='ISO8601')
    return df.sort_values('timestamp').reset_index(drop=True)


def fetch_spot_continuous(token, spot_key, start_date, end_date, output_path):
    """Download one continuous spot OHLCV CSV. Resumable."""
    chunks = _monthly_chunks(start_date, end_date)
    ek = urllib.parse.quote(spot_key)
    hd = {'Accept': 'application/json', 'Authorization': f'Bearer {token}'}
    existing_ts = set()
    all_rows = []
    if os.path.exists(output_path):
        edf = pd.read_csv(output_path)
        if 'timestamp' in edf.columns:
            existing_ts = set(pd.to_datetime(edf['timestamp'], format='ISO8601').apply(
                lambda t: t.strftime('%Y-%m-%dT%H:%M:%S')))
            all_rows = edf.to_dict('records')
            print(f"  Resuming: {len(all_rows)} bars loaded")
    for ci, ch in enumerate(chunks):
        u = f"https://api.upstox.com/v2/historical-candle/{ek}/1minute/{ch['to']}/{ch['from']}"
        sys.stdout.write(f"  [{ci+1:3d}/{len(chunks)}] {ch['from']} -> {ch['to']} ")
        sys.stdout.flush()
        r = safe_get(u, hd)
        nc = 0
        if 'data' in r and 'candles' in r['data'] and r['data']['candles']:
            for c in r['data']['candles']:
                ts = pd.to_datetime(c[0]).strftime('%Y-%m-%dT%H:%M:%S')
                if ts not in existing_ts:
                    all_rows.append({
                        'timestamp': ts, 'open': c[1], 'high': c[2],
                        'low': c[3], 'close': c[4], 'volume': c[5],
                    })
                    existing_ts.add(ts)
                    nc += 1
        print(f"+{nc}")
        if (ci + 1) % 6 == 0 and all_rows:
            df = pd.DataFrame(all_rows)
            df['timestamp'] = pd.to_datetime(df['timestamp'], format='ISO8601')
            df.drop_duplicates('timestamp').sort_values('timestamp').to_csv(output_path, index=False)
            print(f"     [checkpoint] {len(df)} bars")
        time.sleep(0.4)
    if not all_rows:
        print("  No data.")
        return None
    df = pd.DataFrame(all_rows)
    df['timestamp'] = pd.to_datetime(df['timestamp'], format='ISO8601')
    df = df.drop_duplicates('timestamp').sort_values('timestamp')
    df.to_csv(output_path, index=False)
    print(f"\n  Done: {len(df)} bars -> {output_path}")
    return df


def calc_greeks(mdf, strike, expiry, otype):
    ivs, ds, gs, ts, vs = [], [], [], [], []
    edt = pd.to_datetime(expiry).tz_localize('Asia/Kolkata')
    flag = 'c' if otype.upper() == 'CE' else 'p'
    for _, row in mdf.iterrows():
        T = max((edt - row['timestamp']).total_seconds() / 31536000, 0.0001)
        op, sp = row['close_opt'], row['close_spot']
        try:
            iv = implied_volatility(op, sp, strike, T, EXACT_RISK_FREE_RATE, flag)
            ivs.append(iv)
            ds.append(delta(flag, sp, strike, T, EXACT_RISK_FREE_RATE, iv))
            gs.append(gamma(flag, sp, strike, T, EXACT_RISK_FREE_RATE, iv))
            ts.append(theta(flag, sp, strike, T, EXACT_RISK_FREE_RATE, iv))
            vs.append(vega(flag, sp, strike, T, EXACT_RISK_FREE_RATE, iv) / 100.0)
        except Exception:
            ivs.append(np.nan); ds.append(np.nan); gs.append(np.nan)
            ts.append(np.nan); vs.append(np.nan)
    mdf['IV'] = ivs; mdf['Delta'] = ds; mdf['Gamma'] = gs
    mdf['Theta'] = ts; mdf['Vega'] = vs
    return mdf


def _download_strike(token, sdf, fs, expiry, strike, ot, inst_key, fn):
    """Download and process one strike+type for an expiry."""
    try:
        odf = fetch_stitched_data(token, inst_key, fs, expiry, is_expired=True)
        if odf.empty:
            return "empty_odf"
        if sdf is None or sdf.empty:
            return "empty_sdf"
        md = calc_greeks(
            pd.merge(odf, sdf, on='timestamp', suffixes=('_opt', '_spot')),
            strike, expiry, ot)
        md = md[[
            'timestamp', 'open_opt', 'high_opt', 'low_opt', 'close_opt',
            'volume_opt', 'oi_opt', 'close_spot',
            'IV', 'Delta', 'Gamma', 'Theta', 'Vega'
        ]].copy()
        md.rename(columns={'close_spot': 'Spot_Price'}, inplace=True)
        md.to_csv(fn + ".tmp", index=False)   # atomic: full file or nothing
        os.replace(fn + ".tmp", fn)           # a kill mid-write can't leave a partial CSV
        return str(len(md))
    except Exception as e:
        return f"exc:{e}"


def run_bulk_for_underlying(token, underlying_cfg, underlying_name, n_atm=None,
                             strikes_override=None, start_date=None, end_date=None,
                             all_strikes=False, no_spot=False):
    """Run bulk download for one underlying (NIFTY or BANKNIFTY)."""
    spot_key = underlying_cfg["spot_key"]
    step = underlying_cfg["step"]
    label = underlying_name or "NIFTY"
    save_dir = BASE_DIR
    os.makedirs(save_dir, exist_ok=True)

    print(f"\n{'='*60}")
    print(f"  UNDERLYING: {label}  (key={spot_key}, step={step})")
    print(f"{'='*60}")

    all_raw = get_all_archived_expiries(token, spot_key)
    if start_date:
        sd = pd.to_datetime(start_date)
        all_exp = [e for e in all_raw if pd.to_datetime(e) >= sd]
    else:
        all_exp = list(all_raw)
    if end_date:
        ed = pd.to_datetime(end_date)
        all_exp = [e for e in all_exp if pd.to_datetime(e) <= ed]
    if all_raw and all_raw[0] != (all_exp[0] if all_exp else ''):
        _first_raw = pd.to_datetime(all_raw[0]).strftime('%Y-%m-%d')
        _first_fil = pd.to_datetime(all_exp[0]).strftime('%Y-%m-%d') if all_exp else 'none'
        print(f"  Note: options data starts at {_first_raw} (Upstox retention); requested from {start_date}")
    print(f"  Target: {len(all_exp)} expiries")
    sc = {}
    td = 0

    for ei, expiry in enumerate(all_exp):
        print(f"\n[{ei+1}/{len(all_exp)}] {label} expiry={expiry}")
        fs = (pd.to_datetime(expiry) - pd.Timedelta(days=30)).strftime('%Y-%m-%d')
        k = fs + "_" + expiry
        if k not in sc:
            sc[k] = fetch_stitched_data(token, spot_key, fs, expiry, is_expired=False)
        sdf = sc[k]
        if sdf.empty:
            print("  no spot data")
            continue

        print(f"  fetching contracts...")
        contracts = get_all_contracts_for_expiry(token, expiry, spot_key)
        print(f"  {len(contracts)} contracts available")

        if all_strikes:
            # MAX BREADTH: every strike NSE listed for this expiry (deep ITM -> deep OTM).
            sl = sorted({s for (s, ot) in contracts})
            if sl:
                ms = sdf['close'].median()
                print(f"  ALL strikes = {len(sl)} [{sl[0]}..{sl[-1]}]  (spot~{ms:.0f}, "
                      f"+-{max(sl[-1]-ms, ms-sl[0])/ms*100:.0f}% OTM)")
            else:
                print("  no contracts; skipping")
                continue
        elif strikes_override:
            sl = strikes_override
        elif n_atm is not None:
            ms = sdf['close'].median()
            sl = _atm_strikes(ms, n_atm, step)
            print(f"  spot ~{ms:.0f}  ATM +/-{n_atm} = {len(sl)} strikes [{sl[0]}..{sl[-1]}]")
        else:
            sl = [24400, 24500, 24600]

        work_items = []
        for ot in ('CE', 'PE'):
            for strike in sl:
                fn = os.path.join(save_dir, f"{label}_{strike}{ot}_{expiry}.csv")
                if os.path.exists(fn):
                    continue
                ok = contracts.get((strike, ot))
                if ok:
                    work_items.append((strike, ot, ok, fn))

        if not work_items:
            print(f"  0 instruments to download")
            continue

        n_workers = min(getattr(args, 'workers', 3), len(work_items))
        print(f"  downloading {len(work_items)} instruments with {n_workers} workers...")

        done_count = [0]
        lock = Lock()
        total = len(work_items)

        def download_one(item):
            s, o, ik, fn = item
            result = _download_strike(token, sdf, fs, expiry, s, o, ik, fn)
            with lock:
                done_count[0] += 1
                if result is not None and result.isdigit():
                    status = f"({result} bars)"
                else:
                    status = f"FAILED:{result}"
                print(f"  [{done_count[0]}/{total}] {label}_{s}{o} {status}", flush=True)
            return result

        with ThreadPoolExecutor(max_workers=n_workers) as ex:
            results = list(ex.map(download_one, work_items))

        n_done = sum(1 for r in results if r is not None and r.isdigit())
        td += n_done
        print(f"  expiry complete: {n_done}/{len(work_items)} downloaded")

    # Write spot CSV
    spot_file = os.path.join(save_dir, f"{label.lower()}_spot.csv")
    if start_date and end_date and not no_spot:
        print(f"\n--- Also fetching {label} spot CSV ---")
        fetch_spot_continuous(token, spot_key, start_date, end_date, spot_file)

    print(f"\nDone: {td} CSVs -> {save_dir}/ for {label}")
    return td


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Upstox Historical Data Fetcher")
    ap.add_argument("--spot-only", action="store_true",
                    help="Download continuous spot OHLCV CSV only")
    ap.add_argument("--start", default=None, help="Start date YYYY-MM-DD")
    ap.add_argument("--end", default=None, help="End date YYYY-MM-DD")
    ap.add_argument("--output", default=None, help="Output CSV path")
    ap.add_argument("--atm-strikes", type=int, default=None,
                    help="ATM +/- N strikes per expiry (e.g. 6 -> 13 strikes)")
    ap.add_argument("--strikes", type=int, nargs="+", default=None,
                    help="Specific strikes to fetch")
    ap.add_argument("--full", action="store_true",
                    help="Jan 2022 to May 2026: all underlyings, all strikes, spot+options")
    ap.add_argument("--backtest", action="store_true",
                    help="ATM +/-15 strikes across all expiries")
    ap.add_argument("--underlyings", nargs="+", default=list(UNDERLYINGS.keys()),
                    choices=list(UNDERLYINGS.keys()),
                    help="Underlyings to download (default: NIFTY)")
    ap.add_argument("--workers", type=int, default=3,
                    help="Parallel download workers (default: 3)")
    ap.add_argument("--all-strikes", action="store_true",
                    help="MAX BREADTH: fetch EVERY listed strike per expiry (deep ITM->deep OTM)")
    ap.add_argument("--out", default=None, help="Output directory (default: upstox_data)")
    ap.add_argument("--access-token", default=None,
                    help="Pre-obtained Upstox access token (skips interactive login)")
    ap.add_argument("--no-spot", action="store_true",
                    help="skip the spot CSV fetch (use when running parallel option chunks)")
    args = ap.parse_args()
    if args.out:
        BASE_DIR = args.out
        os.makedirs(BASE_DIR, exist_ok=True)
    if args.full:
        print("Upstox retains expired options data from Oct 2024 onwards only.")
        print("Spot data will be backfilled from Jan 2022 (resumable).")
        print("Options data will be fetched from Oct 2024 (all available expiries).")
        print()
        args.spot_only = False
        args.start = "2022-01-01"
        args.end = "2026-05-30"
        args.atm_strikes = 15
        args.backtest = True

    token = args.access_token or os.environ.get("UPSTOX_ACCESS_TOKEN") or get_access_token()

    for und_name in args.underlyings:
        cfg = UNDERLYINGS[und_name]

        if args.spot_only:
            if not args.start or not args.end:
                print("ERROR: --start/--end required"); sys.exit(1)
            spot_fn = f"{und_name.lower()}_spot.csv"
            out = args.output or os.path.join(BASE_DIR, spot_fn)
            print(f"--- SPOT-ONLY: {und_name} {args.start} -> {args.end} -> {out} ---")
            fetch_spot_continuous(token, cfg["spot_key"], args.start, args.end, out)
        else:
            if args.backtest:
                args.atm_strikes = 15
            so = args.strikes if args.strikes else None
            na = args.atm_strikes
            lbl = "ALL listed strikes" if args.all_strikes else (f"ATM +/-{na}" if na else f"strikes={so or '[default]'}")
            print(f"--- BULK: {und_name} {lbl}, {args.start or 'all'} -> {args.end or 'now'} ---")
            run_bulk_for_underlying(token, cfg, und_name, n_atm=na, strikes_override=so,
                                     start_date=args.start, end_date=args.end,
                                     all_strikes=args.all_strikes, no_spot=args.no_spot)
