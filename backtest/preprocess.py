#!/usr/bin/env python3
"""preprocess.py — Merge per-strike CSVs into Parquet. Fully vectorized, memory-safe."""

import os, sys, re, glob, gc, argparse
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

IST = pd.Timedelta(hours=5, minutes=30)
BASE_VOL = 0.18


def spread_model(close, iv, moneyness, dte, ts_hour, is_expiry_day, base_vol=0.18):
    """Compute bid/ask from close price using the spread stress model."""
    if close <= 0:
        return 0.05, 0.05
    vf = 1.0 + abs(iv - base_vol) * 3.0
    of = 1.0 + abs(moneyness) * 1.5
    df_ = 1.0 + max(0.0, 0.3 / max(dte * 365, 1.0))
    sf = 1.0
    if 9.25 <= ts_hour <= 9.75:
        sf *= 1.8
    if 14.75 <= ts_hour <= 15.5:
        sf *= 1.5
    if iv > 0.25:
        sf *= 1.4
    if is_expiry_day:
        sf *= 1.3
    bsp = 0.008
    spread = close * bsp * vf * of * df_ * sf
    bid = round(round(max(close - spread, 0.05) * 20) / 20, 2)
    ask = round(round(max(close + spread, 0.05) * 20) / 20, 2)
    return bid, ask


def parse_filename(fname):
    m = re.match(r"(NIFTY|BANKNIFTY|SENSEX)_(\d+)(CE|PE)_(\d{4}-\d{2}-\d{2})\.csv", os.path.basename(fname))
    if not m: return None
    return m.group(1), int(m.group(2)), m.group(3), m.group(4)


def compute_bid_ask(close, iv, moneyness, dte, ts_hour, is_expiry_day):
    """Vectorized bid/ask computation."""
    if isinstance(close, (int, float)):
        close = np.array([close])
        iv = np.array([iv])
        moneyness = np.array([moneyness])
        dte = np.array([dte])
        ts_hour = np.array([ts_hour])
        is_expiry_day = np.array([is_expiry_day])

    valid = close > 0
    bid = np.zeros_like(close)
    ask = np.zeros_like(close)

    if not valid.any():
        return bid, ask

    vf = 1.0 + np.abs(iv - BASE_VOL) * 3.0
    of = 1.0 + np.abs(moneyness) * 1.5
    df_ = 1.0 + np.maximum(0.0, 0.3 / np.maximum(dte * 365, 1.0))
    sf = np.ones(close.shape, dtype=np.float64)
    sf[(ts_hour >= 9.25) & (ts_hour <= 9.75)] *= 1.8
    sf[(ts_hour >= 14.75) & (ts_hour <= 15.5)] *= 1.5
    sf[iv > 0.25] *= 1.4
    sf[is_expiry_day] *= 1.3

    spread = close * 0.008 * vf * of * df_ * sf
    spread = np.maximum(spread, 0.05)
    bid[valid] = np.maximum(np.round((close[valid] - spread[valid] / 2) * 20) / 20, 0.05)
    ask[valid] = np.maximum(np.round((close[valid] + spread[valid] / 2) * 20) / 20, bid[valid] + 0.05)
    return bid, ask


def process_csv(fpath, spot_dict, edt, df=None, spot_ts=None):
    """Read one CSV file, return processed DataFrame (vectorized)."""
    if df is None:
        try:
            df = pd.read_csv(fpath)
        except Exception as e:
            return None, f"read_error: {e}"
        if df.empty:
            return None, "empty"

    # Rename
    renames = {}
    for c in df.columns:
        cl = c.lower()
        if cl == "close_opt": renames[c] = "close"
        elif cl == "volume_opt": renames[c] = "volume"
        elif cl == "oi_opt": renames[c] = "oi"
    spot_col = None
    for c in df.columns:
        if c.lower() in ("nifty_spot_price", "banknifty_spot_price", "spot_price", "close_spot"):
            spot_col = c; break
    if spot_col: renames[spot_col] = "_spot_csv"
    if renames: df = df.rename(columns=renames)

    for c in ["timestamp", "close", "IV"]:
        if c not in df.columns: df[c] = np.nan
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    # Normalize to NAIVE IST wall-clock: Upstox-era CSVs carry '+05:30' offsets,
    # Dhan-era CSVs are naive — a symbol spanning both eras otherwise concats
    # mixed aware/naive frames and sort_values() raises. All sources are IST
    # wall time, so dropping the offset preserves the actual bar time.
    if df["timestamp"].dtype == object:
        df["timestamp"] = df["timestamp"].map(
            lambda t: t.tz_localize(None) if getattr(t, "tzinfo", None) is not None else t)
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    elif getattr(df["timestamp"].dt, "tz", None) is not None:
        df["timestamp"] = df["timestamp"].dt.tz_localize(None)
    df = df.dropna(subset=["timestamp"])
    if df.empty: return None, "no_ts"

    # Spot
    if "_spot_csv" in df.columns:
        spots = df["_spot_csv"].where(df["_spot_csv"].notna(), np.nan)
    else:
        spots = pd.Series(np.nan, index=df.index)
    if spot_dict is not None and spot_ts is not None:
        ts_clean = df["timestamp"].copy()
        if hasattr(ts_clean.dt, 'tz') and ts_clean.dt.tz is not None:
            ts_clean = ts_clean.dt.tz_localize(None)
        ts_df = ts_clean.dt.strftime("%Y-%m-%d %H:%M:%S").to_frame("_ts_key")
        ts_df["_idx"] = range(len(ts_df))
        merged = ts_df.merge(spot_ts, on="_ts_key", how="left")
        spots = spots.fillna(merged.set_index("_idx")["spot_val"])
    spots = spots.fillna(0).values

    # DTE
    ts_loc = df["timestamp"]
    try:
        if hasattr(ts_loc.dt, 'tz') and ts_loc.dt.tz is None:
            ts_loc = ts_loc.dt.tz_localize("Asia/Kolkata", ambiguous="NaT")
    except: pass
    try:
        dte_arr = (edt - ts_loc).dt.total_seconds().clip(lower=1.0).values / (365 * 24 * 3600)
    except: dte_arr = np.full(len(df), 0.01)
    dte_arr = np.clip(dte_arr, 0.002, None)

    # Moneyness
    moneyness = np.zeros(spots.shape, dtype=np.float64)
    np.divide(
        np.array(df["strike"].iloc[0], dtype=np.float64) - spots,
        spots,
        out=moneyness,
        where=spots > 0,
    )

    # Bid/ask (vectorized)
    ts_hour = df["timestamp"].dt.hour + df["timestamp"].dt.minute / 60.0
    exp_day = df["timestamp"].dt.date == edt.date() if hasattr(edt, 'date') else np.zeros(len(df), dtype=bool)
    iv_vals = df["iv"].fillna(BASE_VOL).values
    close_vals = df["close"].values

    bid, ask = compute_bid_ask(close_vals, iv_vals, moneyness, dte_arr,
                                ts_hour.values, np.array(exp_day))

    df["spot"] = spots.round(2)
    df["bid"] = bid
    df["ask"] = ask
    df["ltp"] = df["close"]
    df["dte"] = dte_arr

    for on, nn in [("Delta", "delta"), ("Gamma", "gamma"), ("Theta", "theta"), ("Vega", "vega")]:
        if on in df.columns: df = df.rename(columns={on: nn})
        elif nn not in df.columns: df[nn] = np.nan

    keep = ["timestamp", "trading_symbol", "strike", "option_type", "expiry",
            "close", "bid", "ask", "ltp", "volume", "oi",
            "iv", "delta", "gamma", "theta", "vega", "dte", "spot"]
    return df[[c for c in keep if c in df.columns]], None


def preprocess(data_dir, spot_csv=None, labels=("NIFTY", "BANKNIFTY")):
    all_files = sorted(f for lab in labels
                       for f in glob.glob(os.path.join(data_dir, f"{lab}_*.csv")))
    if not all_files:
        print("ERROR: No CSV files found"); sys.exit(1)
    print(f"Found {len(all_files)} option CSV files ({'/'.join(labels)})")

    spot_dict = {}
    spot_ts = None
    if spot_csv and os.path.exists(spot_csv):
        sdf = pd.read_csv(spot_csv)
        records = []
        for _, r in sdf.iterrows():
            ts_key = str(r.timestamp)[:19].replace("T", " ")
            records.append({"_ts_key": ts_key, "spot_val": float(r.close)})
        spot_ts = pd.DataFrame(records)
        del sdf, records
        spot_dict = {}  # keep dict for backward compat in other usage, but it's unused now
        print(f"Loaded spot: {len(spot_ts)} rows")

    sym_files = {}
    for f in all_files:
        info = parse_filename(f)
        if info is None: continue
        sym = f"{info[0]}{info[1]}{info[2]}"
        sym_files.setdefault(sym, []).append((f, info[0], info[1], info[2], info[3]))
    print(f"Processing {len(sym_files)} symbols")

    tmp_dir = os.path.join(data_dir, ".tmp_syms")
    # Rebuild older cached symbol files once: earlier versions could contain
    # mixed integer/float price schemas that cannot be combined safely.
    schema_marker = os.path.join(tmp_dir, ".schema_v3")
    if os.path.isdir(tmp_dir) and not os.path.exists(schema_marker):
        import shutil
        shutil.rmtree(tmp_dir)
    os.makedirs(tmp_dir, exist_ok=True)
    with open(schema_marker, "w", encoding="utf-8") as marker:
        marker.write("stable-float-price-schema-v3\n")
    expiry_cache = {}

    for idx, (sym, file_list) in enumerate(sorted(sym_files.items())):
        out_path = os.path.join(tmp_dir, f"{sym}.parquet")
        if os.path.exists(out_path):
            if (idx + 1) % 100 == 0:
                print(f"  {idx+1}/{len(sym_files)} ({(idx+1)*100//len(sym_files)}%) [cached]")
            continue

        sym_frames = []
        _csv_parts = []
        for fpath, up, strike, ot, exp_str in file_list:
            if exp_str not in expiry_cache:
                try: expiry_cache[exp_str] = pd.Timestamp(exp_str).tz_localize("Asia/Kolkata")
                except: expiry_cache[exp_str] = pd.Timestamp(exp_str)

            try:
                df_raw = pd.read_csv(fpath)
            except Exception:
                continue  # skip empty/corrupt CSV (e.g. truncated download) instead of crashing
            if df_raw.empty or "timestamp" not in df_raw.columns:
                continue
            df_raw["strike"] = strike
            df_raw["option_type"] = ot
            df_raw["expiry"] = exp_str
            df_raw["trading_symbol"] = sym
            for c in ["Delta", "Gamma", "Theta", "Vega"]:
                if c not in df_raw.columns: df_raw[c] = np.nan
            if "IV" in df_raw.columns: df_raw["iv"] = df_raw["IV"]
            else: df_raw["iv"] = np.nan

            df_proc, err = process_csv(fpath, spot_dict, expiry_cache[exp_str], df=df_raw, spot_ts=spot_ts)
            if df_proc is not None:
                sym_frames.append(df_proc)
                _csv_tmp = os.path.join(tmp_dir, f"_{sym}_{exp_str}.parquet")
                if not df_proc.empty:
                    df_proc.to_parquet(_csv_tmp, index=False, compression="zstd")
                    _csv_parts.append(_csv_tmp)
                del df_proc

        if not sym_frames:
            if (idx + 1) % 100 == 0:
                print(f"  {idx+1}/{len(sym_files)} ({(idx+1)*100//len(sym_files)}%) [skip]")
            continue

        sym_df = pd.concat(sym_frames, ignore_index=True)
        sym_df = sym_df.sort_values("timestamp").set_index("timestamp")
        for fc in ["close", "volume", "oi", "iv", "delta", "gamma", "theta", "vega"]:
            if fc in sym_df.columns:
                sym_df[fc] = sym_df[fc].ffill()
        sym_df = sym_df.dropna(subset=["close"]).reset_index()
        sym_df["timestamp"] = sym_df["timestamp"].astype(str)

        # Enforce one stable schema for every symbol parquet. INDstocks may
        # return whole-number option prices for some contracts and fractional
        # prices for others; mixing int64/float64 breaks the final Parquet merge.
        numeric_defaults = {
            "close": 0.0, "bid": 0.0, "ask": 0.0, "ltp": 0.0,
            "volume": 0, "oi": 0.0, "iv": BASE_VOL,
            "delta": np.nan, "gamma": np.nan, "theta": np.nan,
            "vega": np.nan, "dte": 0.0, "spot": 0.0,
        }
        for col, default in numeric_defaults.items():
            if col not in sym_df.columns:
                sym_df[col] = default
            sym_df[col] = pd.to_numeric(sym_df[col], errors="coerce")
        for col in ("close", "bid", "ask", "ltp", "oi", "iv",
                    "delta", "gamma", "theta", "vega", "dte", "spot"):
            sym_df[col] = sym_df[col].astype("float64")
        sym_df["volume"] = sym_df["volume"].fillna(0).astype("int64")
        sym_df["strike"] = pd.to_numeric(sym_df["strike"], errors="coerce").fillna(0).astype("int64")
        for col in ("timestamp", "trading_symbol", "option_type", "expiry"):
            if col in sym_df.columns:
                sym_df[col] = sym_df[col].astype(str)

        if not sym_df.empty:
            sym_df.to_parquet(out_path, index=False, compression="zstd")
        del sym_df, sym_frames
        gc.collect()

        if (idx + 1) % 100 == 0:
            # macOS does not ship the Linux `free` command. Use ps RSS
            # (reported in KB on macOS/Linux) for a portable progress estimate.
            rss_kb = os.popen(f"ps -o rss= -p {os.getpid()}").read().strip()
            mem = f"{int(rss_kb) // 1024}" if rss_kb.isdigit() else "n/a"
            print(f"  {idx+1}/{len(sym_files)} ({(idx+1)*100//len(sym_files)}%) mem={mem}MB")

    # Combine symbol parquets into merged.parquet
    print(f"\nCombining...")
    sym_parquets = sorted([f for f in glob.glob(os.path.join(tmp_dir, "*.parquet")) if not os.path.basename(f).startswith("_")])
    merged_path = os.path.join(data_dir, "merged.parquet")
    writer = None
    total = 0
    for i, p in enumerate(sym_parquets):
        try:
            t = pq.read_table(p)
            total += t.num_rows
            if writer is None:
                writer = pq.ParquetWriter(merged_path, t.schema, compression="zstd")
            writer.write_table(t)
        except Exception as e:
            print(f"  SKIP {os.path.basename(p)}: {e}")

    if writer is None:
        print("ERROR: No data"); sys.exit(1)
    writer.close()

    pf = pq.ParquetFile(merged_path)
    print(f"\nWrote {total:,} rows to {merged_path}")
    print(f"  Row groups: {pf.metadata.num_row_groups}")

    print("Sorting merged parquet by timestamp for O(1) pushdown pruning...")
    try:
        import duckdb
        merged_sorted_path = os.path.join(data_dir, "merged_sorted.parquet")
        duckdb.query(f"COPY (SELECT * FROM '{merged_path}' ORDER BY timestamp ASC) TO '{merged_sorted_path}' (FORMAT 'parquet', COMPRESSION 'zstd')")
        print(f"Sorted successfully: {merged_sorted_path}")
    except Exception as e:
        print(f"Warning: Failed to sort merged parquet via duckdb: {e}")

    if spot_csv and os.path.exists(spot_csv):
        spot_out = os.path.join(data_dir, "spot.parquet")
        pd.read_csv(spot_csv).to_parquet(spot_out, index=False, compression="zstd")
        print(f"Wrote spot to {spot_out}")
    print("Done.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="upstox_data")
    ap.add_argument("--spot-csv", default=None)
    ap.add_argument("--labels", nargs="+", default=["NIFTY", "BANKNIFTY"],
                    help="symbol prefixes to include (e.g. --labels SENSEX for the BSE arm)")
    args = ap.parse_args()
    data_dir = args.data_dir
    if not os.path.isabs(data_dir):
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), data_dir)
    spot_csv = args.spot_csv or os.path.join(data_dir, f"{args.labels[0].lower()}_spot.csv")
    preprocess(data_dir, spot_csv, labels=tuple(args.labels))
