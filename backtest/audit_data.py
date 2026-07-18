#!/usr/bin/env python3
"""DATA-INTEGRITY AUDIT (the pre-flight gate).

Run before ANY backtest / tune / rebuild, and at the end of preprocess.py.
Scans the parquet (streaming, vectorized) for every garbage class we've been burned by
+ the obvious sanity checks. Exits NON-ZERO and names the problem if anything is off, so
bad data is REFUSED at the door instead of silently producing wrong P&L weeks later.

Usage:  python -m backtest.audit_data [path/to/merged_sorted.parquet]
        (default: historical_data/merged_sorted.parquet)
Exit 0 = clean bill; exit 1 = FLAGS found (printed).
"""
import sys, math
import pyarrow.parquet as pq, pyarrow.compute as pc

# NIFTY-only sanity bounds (regulatory-stable; widen only with cause).
SPOT_MIN, SPOT_MAX = 5000, 30000          # NIFTY range over the dataset era; >30k => BANKNIFTY contamination
STRIKE_SPOT_RATIO_MAX = 2.0               # a strike > 2x spot is absurd => mislabeled BANKNIFTY contract
IV_MAX_SANE = 10.0                         # decimal IV; >10 (1000%) is garbage even for 0-DTE
SPOT_DAY_RATIO_MAX = 1.3                    # intraday NIFTY range is <~3%; >1.3 => a 2nd underlying leaked in

def audit(path):
    pf = pq.ParquetFile(path)
    n = pf.metadata.num_rows
    s = dict(spot_min=math.inf, spot_max=-math.inf, spot_zero=0, spot_null=0,
             stk_max=0, stk_over=0, cl_zero=0, cl_neg=0, bga=0, dlt_bad=0, iv_neg=0, iv_max=0, iv_huge=0)
    cols = ['spot', 'strike', 'close', 'bid', 'ask', 'delta', 'iv']
    for b in pf.iter_batches(columns=cols, batch_size=8_000_000):
        sp, stk, cl, bd, ak, dl, iv = (b.column(c) for c in cols)
        s['spot_min'] = min(s['spot_min'], pc.min(sp).as_py()); s['spot_max'] = max(s['spot_max'], pc.max(sp).as_py())
        s['spot_zero'] += pc.sum(pc.equal(sp, 0)).as_py() or 0; s['spot_null'] += sp.null_count
        s['stk_max'] = max(s['stk_max'], pc.max(stk).as_py() or 0)
        s['stk_over'] += pc.sum(pc.greater(stk, pc.multiply(sp, STRIKE_SPOT_RATIO_MAX))).as_py() or 0
        s['cl_zero'] += pc.sum(pc.equal(cl, 0)).as_py() or 0; s['cl_neg'] += pc.sum(pc.less(cl, 0)).as_py() or 0
        s['bga'] += pc.sum(pc.greater(bd, ak)).as_py() or 0
        s['dlt_bad'] += pc.sum(pc.or_(pc.less(dl, -1.01), pc.greater(dl, 1.01))).as_py() or 0
        s['iv_neg'] += pc.sum(pc.less(iv, 0)).as_py() or 0; s['iv_max'] = max(s['iv_max'], pc.max(iv).as_py() or 0)
        s['iv_huge'] += pc.sum(pc.greater(iv, IV_MAX_SANE)).as_py() or 0
    # per-date spot consistency: a single underlying => spot ~constant within a day. A foreign index
    # mislabeled NIFTY (BANKNIFTY ~2.2x or MIDCPNIFTY ~0.45x) shows as a SECOND spot cluster, which the
    # global range + strike-ratio checks miss (self-consistent low-spot+low-strike blocks pass both).
    # Flag any date whose intraday spot max/min exceeds SPOT_DAY_RATIO_MAX.
    import duckdb
    _con = duckdb.connect(); _con.execute("PRAGMA memory_limit='2GB'"); _con.execute("PRAGMA preserve_insertion_order=false")
    s['bad_spot_dates'] = _con.execute(
        f"with dd as (select CAST(timestamp AS DATE) d, min(spot) lo, max(spot) hi from '{path}' group by 1) "
        f"select count(*) from dd where hi/nullif(lo,0) > {SPOT_DAY_RATIO_MAX}").fetchone()[0] or 0
    flags = []
    if s['bad_spot_dates']: flags.append(f"{s['bad_spot_dates']} dates with intraday spot max/min > {SPOT_DAY_RATIO_MAX} (foreign-underlying contamination: BANKNIFTY/MIDCPNIFTY mislabeled NIFTY)")
    if s['spot_max'] > SPOT_MAX: flags.append(f"spot max {s['spot_max']:.0f} > {SPOT_MAX} (BANKNIFTY contamination)")
    if s['spot_min'] < SPOT_MIN: flags.append(f"spot min {s['spot_min']:.0f} < {SPOT_MIN}")
    if s['spot_zero']: flags.append(f"{s['spot_zero']} zero-spot rows")
    if s['stk_over']: flags.append(f"{s['stk_over']} rows with strike > {STRIKE_SPOT_RATIO_MAX}x spot (mislabeled BANKNIFTY contracts)")
    if s['cl_neg']: flags.append(f"{s['cl_neg']} negative-close rows")
    if s['bga']: flags.append(f"{s['bga']} rows with bid > ask")
    if s['dlt_bad']: flags.append(f"{s['dlt_bad']} rows with delta outside [-1,1]")
    if s['iv_neg']: flags.append(f"{s['iv_neg']} negative-IV rows")
    if s['iv_huge']: flags.append(f"{s['iv_huge']} rows with IV > {IV_MAX_SANE} (garbage)")
    print(f"=== DATA AUDIT: {path} ===\n  rows: {n:,}")
    print(f"  spot [{s['spot_min']:.0f}..{s['spot_max']:.0f}] zeros={s['spot_zero']} nulls={s['spot_null']}")
    print(f"  strike max {s['stk_max']:.0f} | >2x spot: {s['stk_over']}")
    print(f"  close zeros={s['cl_zero']} neg={s['cl_neg']} | bid>ask={s['bga']} | delta_bad={s['dlt_bad']} | iv_neg={s['iv_neg']} iv_max={s['iv_max']:.2f}")
    print(f"  per-date spot inconsistency (>{SPOT_DAY_RATIO_MAX}x): {s['bad_spot_dates']} dates")
    if flags:
        print("\n  RESULT: *** FAIL *** -- refusing this parquet:")
        for f in flags: print(f"    - {f}")
        return 1
    print("\n  RESULT: CLEAN BILL (all integrity checks pass)")
    return 0

if __name__ == "__main__":
    p = sys.argv[1] if len(sys.argv) > 1 else "historical_data/merged_sorted.parquet"
    sys.exit(audit(p))
