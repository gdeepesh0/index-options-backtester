"""Synthetic parquet + spot CSV generator for E2E backtest testing.

Generates 60 trading days (Jan 6 – Mar 28, 2025) of realistic Indian F&O data
for NIFTY and BANKNIFTY. Designed to exercise all 5 strategy modules:

  M1 (IC):  Weekly expiry DTE [2,12], IV%>40, RV<IV
  M2 (CS):  BANKNIFTY weekly, momentum direction, IV%>30
  M3 (CL):  Calendar spreads with near/far expiries
  M4 (CSP): High IV% (>60) periods, both underlyings
  M5 (TH):  Friday rebalance, far-monthly DTE [40,50]

Usage:
    python3 -m tests.e2e.gen_data <output_dir>
    from tests.e2e.gen_data import generate; generate("path/to/dir")
"""
import os
import math
import random
from datetime import date as dtdate, datetime, timedelta
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq


# ── Constants ─────────────────────────────────────────────────────
NIFTY_INTERVAL = 100
BNF_INTERVAL = 100
N_STRIKES_WING = 10      # ATM ± 10 strikes (21 total — covers max_wing_strikes=5)
BARS_PER_DAY = 75        # 5-min bars: 09:15 to 15:25
MAX_ACTIVE_EXPIRIES = 5  # Per underlying per bar — nearest 5 (weekly + 4 monthlies for M5 DTE)
RISK_FREE = 0.065


# ── Vectorized Black-Scholes ─────────────────────────────────────
def _bs_vec(S, K, T, r, sigma, is_call):
    """Vectorized BS: S/T/sigma are scalars, K is array. Returns (price, delta, gamma, theta, vega)."""
    K = np.atleast_1d(np.asarray(K, dtype=np.float64))
    out_shape = K.shape
    price = np.zeros(out_shape)
    delta = np.zeros(out_shape)
    gamma = np.zeros(out_shape)
    theta = np.zeros(out_shape)
    vega = np.zeros(out_shape)

    # Mask for valid inputs
    valid = (T > 1e-8) & (sigma > 1e-8) & (S > 0) & (K > 0)
    if not np.any(valid):
        return price, delta, gamma, theta, vega

    Sv = np.float64(S)
    Tv = np.float64(T)
    sv = np.float64(sigma) if np.ndim(sigma) == 0 else sigma[valid]
    Kv = K[valid]
    sqrtT = np.sqrt(Tv)
    d1 = (np.log(Sv / Kv) + (r + 0.5 * sv * sv) * Tv) / (sv * sqrtT)
    d2 = d1 - sv * sqrtT
    disc = np.exp(-r * Tv)

    # CDF/PDF
    from scipy.stats import norm as sp_norm
    nd1 = sp_norm.cdf(d1)
    nd2 = sp_norm.cdf(d2)
    pdf_d1 = sp_norm.pdf(d1)
    cnd1 = sp_norm.cdf(-d1)
    cnd2 = sp_norm.cdf(-d2)

    # is_call is scalar bool for the whole batch
    call_v = bool(is_call)
    put_v = not call_v

    # Price
    if call_v:
        p = Sv * nd1 - Kv * disc * nd2
    else:
        p = Kv * disc * cnd2 - Sv * cnd1
    price[valid] = np.maximum(p, 0.01)

    # Delta
    delta[valid] = nd1 if call_v else (nd1 - 1.0)

    # Gamma
    gamma[valid] = pdf_d1 / (Sv * sv * sqrtT)

    # Theta (per day)
    if call_v:
        t = -(Sv * pdf_d1 * sv) / (2 * sqrtT) - r * Kv * disc * nd2
    else:
        t = -(Sv * pdf_d1 * sv) / (2 * sqrtT) + r * Kv * disc * cnd2
    theta[valid] = t / 365.0

    # Vega (per 1% IV move)
    vega[valid] = Sv * pdf_d1 * sqrtT / 100.0

    return price, delta, gamma, theta, vega


def compute_iv(base_iv, S, K):
    """IV smile: higher for OTM puts."""
    moneyness = (K - S) / S
    return base_iv * (1.0 + 0.10 * moneyness ** 2 + 0.05 * np.maximum(-moneyness, 0))


# ── Helpers ───────────────────────────────────────────────────────
def _bar_timestamps(day: dtdate) -> list:
    base = datetime(day.year, day.month, day.day, 9, 15)
    return [base + timedelta(minutes=5 * i) for i in range(BARS_PER_DAY)]


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _compute_dte(ts: datetime, expiry_str: str) -> int:
    try:
        return max((datetime.strptime(expiry_str, "%Y-%m-%d").date() - ts.date()).days, 0)
    except Exception:
        return 0


# ── Expiry Calendar ───────────────────────────────────────────────
def _last_thursday(year, month):
    d = dtdate(year, month, 1)
    while d.weekday() != 3:
        d += timedelta(days=1)
    while d.month == month:
        d += timedelta(days=7)
    return d - timedelta(days=7)


def build_expiry_calendar(start, end):
    """Return {underlying: sorted_expiry_strings}."""
    # All Thursdays from start to end + 2 months
    all_thu = []
    d = start
    end_ext = end + timedelta(days=90)
    while d <= end_ext:
        if d.weekday() == 3:
            all_thu.append(d)
        d += timedelta(days=1)

    monthlies = []
    seen = set()
    for d in all_thu:
        ym = (d.year, d.month)
        if ym not in seen:
            monthlies.append(_last_thursday(d.year, d.month))
            seen.add(ym)

    weeklies = sorted(set(all_thu))
    monthlies.sort()

    # BNF gets an extra quarterly for M5 DTE [40,50]
    quarterlies = [dtdate(2026, 9, 24)]

    nifty_exp = sorted(set(weeklies + monthlies))
    bnf_exp = sorted(set(weeklies + monthlies + quarterlies))
    return {
        "NIFTY": [d.strftime("%Y-%m-%d") for d in nifty_exp],
        "BANKNIFTY": [d.strftime("%Y-%m-%d") for d in bnf_exp],
    }


# ── Spot Path ────────────────────────────────────────────────────
def _trading_days(start, n):
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _iv_path(n):
    """60-day IV path: calm → moderate → spike → decline → calm."""
    base = [
        0.18, 0.19, 0.18, 0.20, 0.19, 0.18, 0.20, 0.19, 0.18, 0.20,
        0.22, 0.23, 0.24, 0.25, 0.26, 0.24, 0.23, 0.25, 0.27, 0.28,
        0.40, 0.44, 0.48, 0.52, 0.50, 0.48, 0.46, 0.44, 0.42, 0.40,
        0.24, 0.22, 0.21, 0.20, 0.22, 0.23, 0.21, 0.20, 0.22, 0.23,
        0.24, 0.25, 0.26, 0.27, 0.28, 0.26, 0.25, 0.24, 0.26, 0.27,
        0.18, 0.17, 0.16, 0.15, 0.16, 0.17, 0.16, 0.15, 0.16, 0.17,
    ]
    rng = np.random.RandomState(42)
    return [b + rng.uniform(-0.005, 0.005) for b in base[:n]]


def _spot_closes(start_price, n, daily_range=0.008):
    rng = np.random.RandomState(42)
    prices = [start_price]
    for _ in range(n):
        move = 0.0003 + rng.normal(0, daily_range)
        prices.append(round(prices[-1] * (1 + move), 2))
    return prices[1:]


# ── Main Generator ───────────────────────────────────────────────
def generate(output_dir: str) -> None:
    os.makedirs(output_dir, exist_ok=True)
    np.random.seed(42)
    random.seed(42)

    n_days = 60
    start = dtdate(2026, 6, 1)
    days = _trading_days(start, n_days)
    expiry_cal = build_expiry_calendar(days[0], days[-1])
    iv_daily = _iv_path(n_days)
    nifty_closes = _spot_closes(24500, n_days, 0.008)
    bnf_closes = _spot_closes(51000, n_days, 0.010)

    # Accumulate all rows as column lists
    col_names = ["timestamp", "trading_symbol", "strike", "option_type",
                 "expiry", "bid", "ask", "close", "volume", "oi",
                 "iv", "delta", "gamma", "theta", "vega", "dte"]
    all_cols = {c: [] for c in col_names}

    for day_idx, day in enumerate(days):
        base_iv = iv_daily[day_idx]
        nifty_close = nifty_closes[day_idx]
        bnf_close = bnf_closes[day_idx]
        nifty_open = nifty_closes[day_idx - 1] if day_idx > 0 else 24500.0
        bnf_open = bnf_closes[day_idx - 1] if day_idx > 0 else 51000.0

        bars = _bar_timestamps(day)
        n_bars = len(bars)

        # Pre-generate intraday noise for spot
        rng_day = np.random.RandomState(42 + day_idx)
        noise_n = rng_day.normal(0, 0.003, n_bars)
        noise_b = rng_day.normal(0, 0.003, n_bars)
        intraday_mult = 1.0 + 0.02 * np.sin(np.arange(n_bars) * 0.1)

        for bar_idx, ts in enumerate(bars):
            frac = bar_idx / max(n_bars - 1, 1)
            nifty_spot = (nifty_open + (nifty_close - nifty_open) * frac) * (1 + noise_n[bar_idx])
            bnf_spot = (bnf_open + (bnf_close - bnf_open) * frac) * (1 + noise_b[bar_idx])
            ts_str = _ts(ts)

            # Spot CSV rows
            for spot_rows, spot, open_p, close_p in [
                (None, nifty_spot, nifty_open, nifty_close),  # handled below
                (None, bnf_spot, bnf_open, bnf_close),
            ]:
                pass  # We'll build spot CSV separately

            # Build option chains
            for und, spot, interval, expiries in [
                ("NIFTY", nifty_spot, NIFTY_INTERVAL, expiry_cal["NIFTY"]),
                ("BANKNIFTY", bnf_spot, BNF_INTERVAL, expiry_cal["BANKNIFTY"]),
            ]:
                atm = round(spot / interval) * interval
                strikes = atm + np.arange(-N_STRIKES_WING, N_STRIKES_WING + 1) * interval
                strikes = strikes[strikes > 0]
                n_strikes = len(strikes)

                # Filter to active expiries with DTE > 0, limit to MAX_ACTIVE_EXPIRIES
                active_exp = [(e, _compute_dte(ts, e)) for e in expiries
                              if _compute_dte(ts, e) > 0]
                active_exp.sort(key=lambda x: x[1])  # nearest first
                active_exp = active_exp[:MAX_ACTIVE_EXPIRIES]

                for expiry_str, dte in active_exp:
                    T = dte / 365.0
                    term_mult = 1.0 + 0.002 * dte
                    eff_iv = base_iv * term_mult * intraday_mult[bar_idx]

                    # Vectorized IV for all strikes, both types
                    ivs = compute_iv(eff_iv, spot, strikes)
                    ivs = np.maximum(ivs, 0.05)

                    for otype_idx, otype in enumerate(("CE", "PE")):
                        is_call = np.bool_(otype_idx == 0)
                        prices, deltas, gammas, thetas, vegas = _bs_vec(
                            np.float64(spot), strikes.astype(np.float64),
                            np.float64(T), RISK_FREE, ivs,
                            np.bool_(is_call))

                        # Bid/ask from mid (rounded to exact 0.05 tick size)
                        spreads = np.maximum(0.10, prices * 0.01)
                        bids = np.maximum(np.round(np.round((prices - spreads) / 0.05) * 0.05, 2), 0.05)
                        asks = np.round(np.round((prices + spreads) / 0.05) * 0.05, 2)
                        closes = np.round(np.round(np.maximum(prices, 0.05) / 0.05) * 0.05, 2)
                        volumes = rng_day.randint(100, 5000, size=n_strikes)
                        ois = rng_day.randint(10000, 100000, size=n_strikes)

                        # Append to columns
                        sym_prefix = f"{und}"
                        for i in range(n_strikes):
                            k = int(strikes[i])
                            all_cols["timestamp"].append(ts_str)
                            all_cols["trading_symbol"].append(f"{sym_prefix}{k}{otype}")
                            all_cols["strike"].append(float(k))
                            all_cols["option_type"].append(otype)
                            all_cols["expiry"].append(expiry_str)
                            all_cols["bid"].append(float(bids[i]))
                            all_cols["ask"].append(float(asks[i]))
                            all_cols["close"].append(float(closes[i]))
                            all_cols["volume"].append(int(volumes[i]))
                            all_cols["oi"].append(int(ois[i]))
                            all_cols["iv"].append(float(ivs[i]))
                            all_cols["delta"].append(float(deltas[i]))
                            all_cols["gamma"].append(float(gammas[i]))
                            all_cols["theta"].append(float(thetas[i]))
                            all_cols["vega"].append(float(vegas[i]))
                            all_cols["dte"].append(dte)

        if (day_idx + 1) % 10 == 0 or day_idx == n_days - 1:
            print(f"  Day {day_idx + 1}/{n_days} ({day}): {len(all_cols['timestamp']):,} rows",
                  flush=True)

    # Build Arrow table
    schema = pa.schema([
        ("timestamp", pa.string()), ("trading_symbol", pa.string()),
        ("strike", pa.float64()), ("option_type", pa.string()),
        ("expiry", pa.string()), ("bid", pa.float64()), ("ask", pa.float64()),
        ("close", pa.float64()), ("volume", pa.int64()), ("oi", pa.int64()),
        ("iv", pa.float64()), ("delta", pa.float64()), ("gamma", pa.float64()),
        ("theta", pa.float64()), ("vega", pa.float64()), ("dte", pa.int64()),
    ])
    arrays = [pa.array(all_cols[f.name], type=f.type) for f in schema]
    table = pa.table(arrays, schema=schema)
    table = table.sort_by([("timestamp", "ascending"), ("trading_symbol", "ascending")])

    pq_path = os.path.join(output_dir, "merged.parquet")
    pq.write_table(table, pq_path, compression="snappy")
    print(f"  Wrote {table.num_rows:,} rows -> {pq_path}")

    # Write spot CSVs
    def _write_spot(path, closes, open_prices, label):
        rows_out = []
        for day_idx, day in enumerate(days):
            open_p = open_prices[day_idx]
            close_p = closes[day_idx]
            bar_ts = _bar_timestamps(day)
            n_b = len(bar_ts)
            rng = np.random.RandomState(100 + day_idx)
            noise = rng.normal(0, 0.003, n_b)
            for bi, ts in enumerate(bar_ts):
                frac = bi / max(n_b - 1, 1)
                sp = (open_p + (close_p - open_p) * frac) * (1 + noise[bi])
                rows_out.append(f"{_ts(ts)},{round(open_p + (close_p-open_p)*max(frac-0.01,0),2)},"
                                f"{round(sp*1.001,2)},{round(sp*0.999,2)},{round(sp,2)},"
                                f"{int(1000000*rng.uniform(0.8,1.2))}")
        with open(path, "w") as f:
            f.write("timestamp,open,high,low,close,volume\n")
            f.write("\n".join(rows_out) + "\n")
        print(f"  Wrote {len(rows_out):,} {label} spot rows -> {path}")

    nifty_opens = [24500.0] + nifty_closes[:-1]
    bnf_opens = [51000.0] + bnf_closes[:-1]
    _write_spot(os.path.join(output_dir, "nifty_spot.csv"), nifty_closes, nifty_opens, "NIFTY")
    _write_spot(os.path.join(output_dir, "bnf_spot.csv"), bnf_closes, bnf_opens, "BNF")

    print(f"\n  Days: {n_days} ({days[0]} -> {days[-1]})")
    print(f"  NIFTY: {nifty_closes[0]:.0f} -> {nifty_closes[-1]:.0f}")
    print(f"  BNF:   {bnf_closes[0]:.0f} -> {bnf_closes[-1]:.0f}")
    print(f"  IV:    {min(iv_daily):.1%} -> {max(iv_daily):.1%}")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        generate(sys.argv[1])
    else:
        print("Usage: python gen_data.py <output_dir>")
