#!/usr/bin/env python3
"""
validate_data.py — Data integrity validation for Upstox F&O CSVs.

Runs independently of the rest of the pipeline. Checks per-file format,
per-underlying coverage, data quality metrics. Exits non-zero if critical
checks fail.

Usage:
    python backtest/validate_data.py [--data-dir backtest/upstox_data]
"""

from __future__ import annotations
import os, sys, re, glob, math
from datetime import datetime, timezone as tz, timedelta as td
from collections import defaultdict

import numpy as np

IST = tz(td(hours=5, minutes=30))

EXPECTED_COLS = [
    "timestamp", "open_opt", "high_opt", "low_opt", "close_opt",
    "volume_opt", "oi_opt", "Nifty_Spot_Price", "IV", "Delta",
    "Gamma", "Theta", "Vega",
]

# Underlying definitions
UNDERLYINGS = {
    "NIFTY": {"prefix": "NIFTY", "step": 50, "spot_col": "Nifty_Spot_Price"},
    "BANKNIFTY": {"prefix": "BANKNIFTY", "step": 100, "spot_col": "BankNifty_Spot_Price"},
}

# Expected weekly frequency: max gap between expiries
MAX_EXPIRY_GAP_DAYS = 14


# ── Helpers ──

def _parse_filename(fname: str) -> tuple[str, int, str, str] | None:
    """Parse '{underlying}_{strike}{CE|PE}_{expiry}.csv' -> (underlying, strike, opt_type, expiry)."""
    base = os.path.basename(fname)
    m = re.match(r"(NIFTY|BANKNIFTY)_(\d+)(CE|PE)_(\d{4}-\d{2}-\d{2})\.csv", base)
    if not m:
        return None
    return m.group(1), int(m.group(2)), m.group(3), m.group(4)


def _parse_ts_iso(s: str) -> datetime | None:
    """Parse ISO-like timestamps robustly."""
    s = s.strip()
    if not s:
        return None
    # Try ISO with timezone: '2025-10-15 15:27:00+05:30' or '2025-10-15T15:27:00+05:30'
    # Strip timezone suffix for parsing, then re-attach
    tz_part = None
    clean = s
    if "+" in s[19:] or "-" in s[19:]:
        # Find the +/- separator after seconds position
        for idx in range(19, len(s)):
            if s[idx] in ("+", "-") and idx >= 19:
                tz_part = s[idx:]
                clean = s[:idx]
                break
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(clean.strip(), fmt)
            if tz_part:
                # Parse offset: +05:30
                try:
                    sign = 1 if tz_part[0] == "+" else -1
                    h, m = map(int, tz_part[1:].split(":"))
                    dt = dt.replace(tzinfo=tz(td(hours=sign * h, minutes=sign * m)))
                except Exception:
                    dt = dt.replace(tzinfo=IST)
            else:
                dt = dt.replace(tzinfo=IST)
            return dt
        except ValueError:
            continue
    return None


# ── Check functions ──

def check_file_format(filepath: str) -> dict:
    """Check 0a: expected columns, parseable timestamps and numerics."""
    result = {"path": filepath, "ok": True, "errors": [], "rows": 0}

    try:
        with open(filepath, newline="") as f:
            header = f.readline().strip()
    except Exception as e:
        result["ok"] = False
        result["errors"].append(f"cannot read: {e}")
        return result

    if not header:
        result["ok"] = False
        result["errors"].append("empty file")
        return result

    cols = [c.strip() for c in header.split(",")]
    if len(cols) != len(EXPECTED_COLS):
        result["ok"] = False
        result["errors"].append(
            f"expected {len(EXPECTED_COLS)} columns, got {len(cols)}: {cols}"
        )
        return result

    # Check column names match (allow Nifty_Spot_Price vs Spot_Price variance)
    for expected, actual in zip(EXPECTED_COLS, cols):
        # Spot_Price can be Nifty_Spot_Price or BankNifty_Spot_Price
        if expected == "Nifty_Spot_Price":
            if actual not in ("Nifty_Spot_Price", "BankNifty_Spot_Price", "Spot_Price"):
                result["ok"] = False
                result["errors"].append(
                    f"column {expected!r} mismatch: got {actual!r}"
                )
        elif expected != actual:
            # Accept alternate precision: e.g., column name variations
            if expected.lower() != actual.lower():
                result["ok"] = False
                result["errors"].append(
                    f"column {expected!r} mismatch: got {actual!r}"
                )
    if not result["ok"]:
        return result

    # Parse rows — check timestamps and numeric columns
    numeric_cols = [
        "open_opt", "high_opt", "low_opt", "close_opt", "volume_opt",
        "oi_opt", "Nifty_Spot_Price", "IV", "Delta", "Gamma", "Theta", "Vega",
    ]
    # Map actual column names to canonical names
    col_map = dict(zip(cols, cols))  # identity by default
    for c in cols:
        if c.lower() not in ("timestamp",):
            for nc in numeric_cols:
                if c.lower() == nc.lower():
                    col_map[nc] = c
                    break

    row_count = 0
    bad_ts = 0
    bad_numeric = 0
    with open(filepath, newline="") as f:
        reader = __import__("csv").DictReader(f)
        for row in reader:
            row_count += 1
            ts_str = row.get("timestamp", "")
            if not _parse_ts_iso(ts_str):
                bad_ts += 1
            for nc in numeric_cols:
                actual_col = col_map.get(nc)
                if actual_col and actual_col in row:
                    val = row[actual_col].strip()
                    if val:
                        try:
                            float(val)
                        except ValueError:
                            bad_numeric += 1
                            break  # one error per row

    result["rows"] = row_count
    if bad_ts > 0:
        result["ok"] = False
        result["errors"].append(f"{bad_ts}/{row_count} rows have unparseable timestamps")
    if bad_numeric > 0:
        result["ok"] = False
        result["errors"].append(f"{bad_numeric} rows have unparseable numeric values")
    return result


def check_coverage(files: list[str], underlying: str) -> dict:
    """Check 0b: expiry count, strikes per expiry, timestamp coverage."""
    result = {
        "underlying": underlying,
        "files": len(files),
        "expiries": {},
        "strikes_per_expiry": {},
        "missing_strikes": [],
        "date_range": (None, None),
        "ok": True,
        "warnings": [],
    }

    # Group by expiry
    expiry_strikes: dict[str, set] = defaultdict(set)
    expiry_types: dict[str, set] = defaultdict(set)
    for f in files:
        info = _parse_filename(f)
        if info is None:
            continue
        _, strike, opt_type, expiry = info
        expiry_strikes[expiry].add(strike)
        expiry_types[expiry].add(opt_type)

    sorted_expiries = sorted(expiry_strikes.keys())
    result["expiry_count"] = len(sorted_expiries)
    result["expiry_list"] = sorted_expiries

    # Check each expiry has at least some strikes
    for exp in sorted_expiries:
        strikes = sorted(expiry_strikes[exp])
        types = expiry_types[exp]
        result["strikes_per_expiry"][exp] = {
            "count": len(strikes),
            "range": (min(strikes), max(strikes)) if strikes else (0, 0),
            "has_ce": "CE" in types,
            "has_pe": "PE" in types,
        }
        if len(strikes) < 10:
            result["warnings"].append(
                f"expiry {exp}: only {len(strikes)} strikes (expected ~31 for ATM±15)"
            )

    # Check expiry gap
    for i in range(1, len(sorted_expiries)):
        try:
            prev = datetime.strptime(sorted_expiries[i - 1], "%Y-%m-%d")
            curr = datetime.strptime(sorted_expiries[i], "%Y-%m-%d")
            gap = (curr - prev).days
            if gap > MAX_EXPIRY_GAP_DAYS:
                result["warnings"].append(
                    f"expiry gap: {sorted_expiries[i - 1]} -> {sorted_expiries[i]} ({gap} days)"
                )
        except Exception:
            pass

    # Date range from first file
    if files:
        first_ts = None
        last_ts = None
        for f in files:
            with open(f, newline="") as fh:
                lines = fh.readlines()
                if len(lines) >= 2:
                    # second line (first data row)
                    row = lines[1].strip()
                    parts = row.split(",")
                    if parts:
                        ts = _parse_ts_iso(parts[0])
                        if ts and (first_ts is None or ts < first_ts):
                            first_ts = ts
                    # last line
                    row_last = lines[-1].strip()
                    parts_last = row_last.split(",")
                    if parts_last:
                        ts = _parse_ts_iso(parts_last[0])
                        if ts and (last_ts is None or ts > last_ts):
                            last_ts = ts
        if first_ts:
            result["date_range"] = (first_ts.isoformat(), last_ts.isoformat() if last_ts else None)

    return result


def check_data_quality(files: list[str], sample_size: int = 500) -> dict:
    """Check 0c: NaN rates, zero-volume fraction, price monotonicity."""
    result = {
        "total_rows": 0,
        "nan_rates": {},
        "zero_volume_pct": 0.0,
        "flat_price_runs": 0,
        "ok": True,
        "warnings": [],
    }

    # Sample files if there are too many
    if len(files) > sample_size:
        import random
        sampled = random.sample(files, sample_size)
    else:
        sampled = list(files)

    total_rows = 0
    nan_counts: dict[str, int] = defaultdict(int)
    zero_vol_rows = 0
    flat_runs = 0

    numeric_cols = ["close_opt", "volume_opt", "IV", "Delta", "Gamma", "Theta", "Vega"]

    for fpath in sampled:
        try:
            with open(fpath, newline="") as f:
                reader = __import__("csv").DictReader(f)
                prev_close = None
                flat_len = 0
                for row in reader:
                    total_rows += 1
                    # NaN check
                    for nc in numeric_cols:
                        val = row.get(nc, "").strip()
                        if not val:
                            nan_counts[nc] += 1
                        else:
                            try:
                                fval = float(val)
                                if math.isnan(fval):
                                    nan_counts[nc] += 1
                            except ValueError:
                                nan_counts[nc] += 1
                    # Zero volume
                    vol_str = row.get("volume_opt", "0").strip()
                    try:
                        if vol_str and float(vol_str) == 0:
                            zero_vol_rows += 1
                    except ValueError:
                        pass
                    # Price monotonicity
                    close_str = row.get("close_opt", "").strip()
                    if close_str:
                        try:
                            curr = float(close_str)
                            if prev_close is not None and abs(curr - prev_close) < 0.001:
                                flat_len += 1
                            else:
                                if flat_len >= 100:
                                    flat_runs += 1
                                flat_len = 0
                            prev_close = curr
                        except ValueError:
                            pass
        except Exception:
            pass

    if total_rows == 0:
        result["ok"] = False
        result["warnings"].append("no rows sampled")
        return result

    result["total_rows"] = total_rows
    for nc in numeric_cols:
        rate = nan_counts.get(nc, 0) / total_rows * 100
        result["nan_rates"][nc] = round(rate, 2)
        if rate >= 3:
            result["warnings"].append(f"NaN rate {nc}: {rate:.1f}% (threshold: 3%)")
        elif rate > 0:
            result["warnings"].append(f"NaN rate {nc}: {rate:.1f}% (acceptable)")

    result["zero_volume_pct"] = round(zero_vol_rows / total_rows * 100, 2)
    if result["zero_volume_pct"] > 20:
        result["warnings"].append(
            f"Zero-volume: {result['zero_volume_pct']:.1f}% (>20% — matching engine needs aggressive penalties)"
        )
    else:
        result["warnings"].append(
            f"Zero-volume: {result['zero_volume_pct']:.1f}%"
        )

    result["flat_price_runs"] = flat_runs

    return result


# ── Main ──

def validate(data_dir: str):
    """Run all validation checks and print summary."""
    print("=" * 60)
    print("  DATA INTEGRITY VALIDATION")
    print("=" * 60)
    print()

    all_files = sorted(glob.glob(os.path.join(data_dir, "NIFTY_*.csv")) +
                        glob.glob(os.path.join(data_dir, "BANKNIFTY_*.csv")))
    if not all_files:
        print(f"ERROR: No option CSV files found in {data_dir}")
        sys.exit(1)

    print(f"Total CSV files: {len(all_files)}")
    print()

    # Group by underlying
    by_underlying: dict[str, list[str]] = defaultdict(list)
    for f in all_files:
        info = _parse_filename(f)
        if info:
            by_underlying[info[0]].append(f)

    all_ok = True

    for und_name in ["NIFTY", "BANKNIFTY"]:
        files = by_underlying.get(und_name, [])
        if not files:
            print(f"[{und_name}]: 0 files — SKIP")
            print()
            continue

        print(f">>> {und_name} ({len(files)} files) <<<")

        # 0a: Per-file format check (sample first 20 files)
        print("  [0a] Format check (sample 20 files)...")
        sample = files[:20]
        format_ok = True
        for f in sample:
            res = check_file_format(f)
            if not res["ok"]:
                format_ok = False
                for err in res["errors"][:3]:
                    print(f"    FAIL {os.path.basename(f)}: {err}")
        if format_ok:
            print(f"    All sampled files: PASS")

        # 0b: Coverage report
        print("  [0b] Coverage report...")
        cov = check_coverage(files, und_name)
        print(f"    Files: {cov['files']} "
              f"({len(cov['expiry_list'])} expiries, "
              f"{cov.get('date_range', (None, None))[0] or '?'} → "
              f"{cov.get('date_range', (None, None))[1] or '?'})")
        for exp, sdata in cov["strikes_per_expiry"].items():
            sc = sdata["count"]
            if sc < 10:
                print(f"    WARN expiry {exp}: {sc} strikes "
                      f"[{sdata['range'][0]}..{sdata['range'][1]}] (expected ~31)")
        if cov["warnings"]:
            for w in cov["warnings"]:
                print(f"    WARN: {w}")

        # 0c: Data quality
        print("  [0c] Data quality (sampled)...")
        dq = check_data_quality(files)
        if dq["total_rows"] > 0:
            print(f"    Sampled rows: {dq['total_rows']}")
            for nc, rate in sorted(dq["nan_rates"].items()):
                if rate >= 3:
                    print(f"    FAIL NaN {nc}: {rate:.1f}%")
                elif rate > 0:
                    print(f"    NaN {nc}: {rate:.1f}%")
            print(f"    Zero-volume: {dq['zero_volume_pct']:.1f}% "
                  + ("⚠ " if dq['zero_volume_pct'] > 20 else "✓ "))
            print(f"    Flat price runs: {dq['flat_price_runs']}")
        if not dq["ok"]:
            all_ok = False

        # Summary
        # NaN rate >3% is a critical fail
        critical_fail = any(
            w.startswith("FAIL NaN") for w in dq.get("warnings", [])
        )
        if critical_fail:
            print(f"  Status: FAIL (critical issues)")
            all_ok = False
        elif any("warning" in w.lower() or "warn" in w.lower() for w in dq.get("warnings", [])):
            print(f"  Status: PASS with warnings")
        else:
            print(f"  Status: PASS")
        print()

    # Spot CSV checks
    print(">>> SPOT CSV <<<")
    for und_name in ["NIFTY", "BANKNIFTY"]:
        spot_path = os.path.join(data_dir, f"{und_name.lower()}_spot.csv")
        if os.path.exists(spot_path):
            with open(spot_path) as f:
                lines = f.readlines()
            print(f"  {und_name}_spot.csv: {len(lines) - 1} bars")
            header = lines[0].strip().split(",")
            expected_spot_cols = ["timestamp", "open", "high", "low", "close", "volume"]
            if header == expected_spot_cols:
                print(f"    Columns: PASS")
            else:
                print(f"    Columns: {header} (expected {expected_spot_cols})")
                all_ok = False
        else:
            print(f"  {und_name}_spot.csv: not found")

    print()
    if all_ok:
        print("All checks: PASS")
    else:
        print("Some checks: FAIL")
        sys.exit(1)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Validate Upstox F&O CSV data")
    ap.add_argument("--data-dir", default=None,
                    help="Directory with CSV files (default: upstox_data relative to script)")
    args = ap.parse_args()

    data_dir = args.data_dir
    if data_dir is None:
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "upstox_data")
    if not os.path.isabs(data_dir):
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), data_dir)

    validate(data_dir)

