#!/usr/bin/env python3
"""Download NIFTY expired option candles and spot candles from INDstocks.

The API returns OHLCV only for historical candles. IV/Greeks/OI are not supplied
by this endpoint; the repository preprocessing stage derives conservative bid/ask
estimates and leaves unavailable fields null/defaulted. Do not treat those as
exchange-observed quotes or Greeks.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BASE_URL = "https://api.indstocks.com"
IST = ZoneInfo("Asia/Kolkata")
MAX_WINDOW_DAYS = 6  # deliberately below INDstocks' 7-day intraday ceiling
CONTRACT_PAGE_SIZE = 100
CANDLE_BATCH_SIZE = 50


class IndstocksError(RuntimeError):
    pass


class IndstocksClient:
    def __init__(self, token: str, timeout: int = 45, pause: float = 0.15):
        if not token:
            raise IndstocksError("INDSTOCKS_TOKEN is not set.")
        self.session = requests.Session()
        self.session.headers.update({"Authorization": token, "Accept": "application/json"})
        self.timeout = timeout
        self.pause = pause

    def get(self, path: str, params: dict) -> dict:
        url = BASE_URL + path
        last_error = None
        for attempt in range(5):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout)
                if response.status_code >= 500 or response.status_code == 429:
                    last_error = f"HTTP {response.status_code}: {response.text[:300]}"
                    time.sleep(min(2 ** attempt, 15))
                    continue
                response.raise_for_status()
                payload = response.json()
                if payload.get("success") is False or payload.get("status") == "error":
                    raise IndstocksError(f"{path}: {payload}")
                time.sleep(self.pause)
                return payload
            except requests.RequestException as exc:
                last_error = str(exc)
                time.sleep(min(2 ** attempt, 15))
        raise IndstocksError(f"Request failed after retries: {url}: {last_error}")

    def expired_contracts(self, start: date, end: date, underlying: str,
                          strike_from: float | None = None,
                          strike_to: float | None = None) -> list[dict]:
        if (end - start).days > 365 * 5:
            raise IndstocksError("Expired-contract search supports at most a 5-year expiry window.")
        params = {
            "underlying": underlying, "segment": "DERIVATIVE",
            "instrument_type": "OPTIDX",
            "expiry_from": start.isoformat(), "expiry_to": end.isoformat(),
            "page": 1, "page_size": CONTRACT_PAGE_SIZE,
        }
        if strike_from is not None:
            params["strike_from"] = strike_from
        if strike_to is not None:
            params["strike_to"] = strike_to
        result: list[dict] = []
        while True:
            payload = self.get("/market/instruments/expired/search", params)
            data = payload.get("data") or {}
            page_rows = data.get("instruments") or []
            result.extend(page_rows)
            count = int(data.get("count") or len(result))
            if len(result) >= count or not page_rows:
                break
            params["page"] += 1
        return result

    def expired_candles(self, symbols: list[str], start_ms: int, end_ms: int,
                        interval: str = "1minute") -> dict:
        payload = self.get(
            f"/market/historical/expired/{interval}",
            {"trading-symbols": ",".join(symbols),
             "start_time": start_ms, "end_time": end_ms, "segment": "NFO"},
        )
        return payload.get("data") or {}

    def spot_candles(self, scrip_code: str, start_ms: int, end_ms: int,
                     interval: str = "1minute") -> list[dict]:
        payload = self.get(
            f"/market/historical/{interval}",
            {"scrip-codes": scrip_code, "start_time": start_ms, "end_time": end_ms},
        )
        data = payload.get("data") or {}
        item = data.get(scrip_code) or {}
        return item.get("candles") or []


def windows(start: datetime, end: datetime):
    cursor = start
    span = timedelta(days=MAX_WINDOW_DAYS)
    while cursor < end:
        nxt = min(cursor + span, end)
        yield cursor, nxt
        cursor = nxt


def epoch_ms(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return int(value.timestamp() * 1000)


def candle_timestamp(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), IST).strftime("%Y-%m-%d %H:%M:%S")


def write_spot(client: IndstocksClient, scrip_code: str, start: date, end: date,
               output: Path, interval: str):
    rows: dict[int, dict] = {}
    start_dt = datetime.combine(start, dtime(0, 0), IST)
    end_dt = datetime.combine(end + timedelta(days=1), dtime(0, 0), IST)
    for left, right in windows(start_dt, end_dt):
        for row in client.spot_candles(scrip_code, epoch_ms(left), epoch_ms(right), interval):
            rows[int(row["ts"])] = row
    if not rows:
        raise IndstocksError(
            f"No spot candles returned for {scrip_code}. Verify the index scrip-code "
            "from the INDstocks instrument master (source=index)."
        )
    with output.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for ts, row in sorted(rows.items()):
            writer.writerow([candle_timestamp(ts), row["o"], row["h"], row["l"],
                             row["c"], row.get("v", 0)])
    return len(rows)


def write_option_data(client: IndstocksClient, contracts: list[dict], start: date,
                      end: date, data_dir: Path, interval: str):
    by_expiry: dict[date, list[dict]] = defaultdict(list)
    for contract in contracts:
        expiry = date.fromisoformat(contract["expiry"])
        # Include expiries after the backtest end: those contracts can be traded
        # during the requested window and are still returned by expired search.
        if expiry >= start:
            by_expiry[expiry].append(contract)

    total_rows = 0
    written_contracts = set()
    for expiry, expiry_contracts in sorted(by_expiry.items()):
        # The API returns candles for the life of the contract, but never ask
        # outside the selected backtest period / expiry date.
        left_date = start
        right_date = min(end, expiry)
        left = datetime.combine(left_date, dtime(0, 0), IST)
        right = datetime.combine(right_date + timedelta(days=1), dtime(0, 0), IST)
        for win_left, win_right in windows(left, right):
            for offset in range(0, len(expiry_contracts), CANDLE_BATCH_SIZE):
                batch = expiry_contracts[offset:offset + CANDLE_BATCH_SIZE]
                symbols = [c["trading_symbol"] for c in batch]
                payload = client.expired_candles(
                    symbols, epoch_ms(win_left), epoch_ms(win_right), interval
                )
                for contract in batch:
                    symbol = contract["trading_symbol"]
                    candles = (payload.get(symbol) or {}).get("candles") or []
                    if not candles:
                        continue
                    strike = contract.get("strike_price")
                    option_type = contract.get("option_type")
                    if strike is None or option_type not in ("CE", "PE"):
                        continue
                    filename = f"NIFTY_{float(strike):g}{option_type}_{expiry.isoformat()}.csv"
                    path = data_dir / filename
                    new_file = not path.exists()
                    with path.open("a", newline="") as handle:
                        writer = csv.writer(handle)
                        if new_file:
                            writer.writerow([
                                "timestamp", "open_opt", "high_opt", "low_opt",
                                "close_opt", "volume_opt", "oi_opt",
                                "Nifty_Spot_Price", "IV", "Delta", "Gamma", "Theta", "Vega",
                            ])
                        for row in candles:
                            writer.writerow([
                                candle_timestamp(row["ts"]), row["o"], row["h"],
                                row["l"], row["c"], row.get("v", 0),
                                "", "", "", "", "", "",
                            ])
                            total_rows += 1
                    written_contracts.add(symbol)
    # Sort and deduplicate each CSV: window boundaries can overlap on provider edges.
    for path in data_dir.glob("NIFTY_*_????-??-??.csv"):
        with path.open(newline="") as handle:
            reader = csv.DictReader(handle)
            records = {r["timestamp"]: r for r in reader}
        if records:
            fields = ["timestamp", "open_opt", "high_opt", "low_opt", "close_opt",
                      "volume_opt", "oi_opt", "Nifty_Spot_Price", "IV", "Delta",
                      "Gamma", "Theta", "Vega"]
            with path.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                writer.writerows(records[k] for k in sorted(records))
    return len(written_contracts), total_rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, help="Backtest start date YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="Backtest end date YYYY-MM-DD")
    parser.add_argument("--data-dir", default="historical_data/indstocks_nifty")
    parser.add_argument("--underlying", default="NIFTY")
    parser.add_argument("--spot-scrip-code", default=os.getenv("INDSTOCKS_NIFTY_SPOT_CODE", "NIDX_40000001"),
                        help="Index code from instrument master; NIFTY 50 is NIDX_40000001")
    parser.add_argument("--interval", default="1minute", choices=["1minute", "5minute"])
    parser.add_argument("--expiry-lookahead-days", type=int, default=45,
                        help="Include contracts expiring after --end (default: 45 days).")
    parser.add_argument("--strike-from", type=float)
    parser.add_argument("--strike-to", type=float)
    parser.add_argument("--skip-preprocess", action="store_true")
    args = parser.parse_args()

    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    if end < start:
        parser.error("--end must be on or after --start")
    if (end - start).days > 365 * 5:
        parser.error("Maximum supported request span is 5 years.")
    if not args.spot_scrip_code:
        parser.error(
            "Pass --spot-scrip-code from INDstocks instrument master (source=index), "
            "or set INDSTOCKS_NIFTY_SPOT_CODE. Do not assume NSE_40000001 is valid."
        )

    token = os.getenv("INDSTOCKS_TOKEN")
    if not token:
        parser.error("Set INDSTOCKS_TOKEN in your shell before running.")
    data_dir = Path(args.data_dir).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    spot_csv = data_dir / "nifty_spot.csv"

    client = IndstocksClient(token)
    print(f"Searching expired {args.underlying} index-option contracts: {start} to {end}")
    # Trades during the backtest window may use contracts expiring after --end.
    # The expired-contract catalogue only lists contracts whose expiry has passed.
    search_end = min(end + timedelta(days=max(args.expiry_lookahead_days, 0)),
                     datetime.now(IST).date() - timedelta(days=1))
    if search_end < start:
        raise IndstocksError("The requested date range is not yet covered by expired contracts.")
    contracts = client.expired_contracts(
        start, search_end, args.underlying, args.strike_from, args.strike_to
    )
    if not contracts:
        raise IndstocksError("No expired contracts found for this date range.")
    print(f"Contracts found: {len(contracts):,}")

    spot_count = write_spot(client, args.spot_scrip_code, start, end, spot_csv, args.interval)
    print(f"Spot candles written: {spot_count:,} -> {spot_csv}")

    contract_count, option_rows = write_option_data(
        client, contracts, start, end, data_dir, args.interval
    )
    print(f"Option contracts with candles: {contract_count:,}")
    print(f"Option candles downloaded (before dedup): {option_rows:,}")
    if contract_count == 0:
        raise IndstocksError("No option candles returned. Check date range and API data coverage.")

    if not args.skip_preprocess:
        print("Converting INDstocks CSVs to the backtester's Parquet schema...")
        from backtest.preprocess import preprocess
        preprocess(str(data_dir), str(spot_csv), labels=(args.underlying,))
        print(f"Ready: {data_dir / 'merged_sorted.parquet'}")
    print("Done.")


if __name__ == "__main__":
    try:
        main()
    except (IndstocksError, requests.RequestException) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
