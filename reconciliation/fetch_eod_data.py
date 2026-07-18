import os
import json
import csv
import urllib.request
import pandas as pd
from datetime import datetime, timedelta
import pyarrow as pa
import pyarrow.parquet as pq

def fetch_dhan_scrip_master():
    print("Fetching Dhan Scrip Master...")
    req = urllib.request.Request("https://images.dhan.co/api-data/api-scrip-master.csv", headers={'User-Agent': 'Mozilla/5.0'})
    lines = []
    with urllib.request.urlopen(req, timeout=30) as resp:
        lines = resp.read().decode('utf-8').splitlines()
    
    reader = csv.DictReader(lines)
    # Build maps
    opt_map = {} # (underlying, expiry_str, strike, type) -> security_id
    spot_map = {} # underlying -> security_id
    for row in reader:
        exch = row.get("SEM_EXM_EXCH_ID")
        sec_id = row.get("SEM_SMST_SECURITY_ID")
        sym = row.get("SEM_CUSTOM_SYMBOL")
        if exch == "NSE" and sym in ("NIFTY", "BANKNIFTY"):
            spot_map[sym] = sec_id
            continue
        
        if exch == "NFO" and row.get("SEM_INSTRUMENT_NAME") in ("OPTIDX", "OPTSTK"):
            underlying = row.get("SEM_TRADING_SYMBOL").split("-")[0]
            strike = float(row.get("SEM_STRIKE_PRICE", 0))
            otype = "CE" if "CE" in sym else "PE"
            expiry = row.get("SEM_EXPIRY_DATE") # Format: 2026-06-18 14:30:00
            if expiry:
                expiry_dt = datetime.strptime(expiry, "%Y-%m-%d %H:%M:%S").strftime("%y%m%d") # e.g. 260618
                opt_map[(underlying, expiry_dt, strike, otype)] = sec_id
    return spot_map, opt_map

def extract_symbols_from_log(log_path):
    symbols = set()
    try:
        with open(log_path, 'r') as f:
            for line in f:
                if 'SNAPSHOT' in line or 'MARGIN' in line:
                    continue
                try:
                    data = json.loads(line)
                    if "symbol" in data:
                        symbols.add(data["symbol"])
                    # Some logs might have legs
                    if "legs" in data:
                        for leg in data["legs"]:
                            if "symbol" in leg:
                                symbols.add(leg["symbol"])
                except:
                    pass
    except Exception as e:
        print(f"Warning: Failed to read {log_path}: {e}")
    return list(symbols)

def fetch_intraday_dhan(client_id, token, sec_id, exch="NSE"):
    import requests
    url = "https://api.dhan.co/charts/historical"
    headers = {
        "access-token": token,
        "client-id": client_id,
        "Content-Type": "application/json"
    }
    today = datetime.now().strftime("%Y-%m-%d")
    payload = {
        "securityId": str(sec_id),
        "exchangeSegment": "NSE_FNO" if exch == "NFO" else "NSE_EQ",
        "instrument": "OPTIDX" if exch == "NFO" else "INDEX",
        "expiryCode": 0,
        "fromDate": today,
        "toDate": today
    }
    resp = requests.post(url, json=payload, headers=headers)
    if resp.status_code == 200:
        data = resp.json()
        if data.get("status") == "success" and "data" in data:
            return data["data"]
    print(f"Failed to fetch {sec_id}: {resp.text}")
    return None

def main():
    import dotenv
    dotenv.load_dotenv()
    client_id = os.environ.get("DHAN_CLIENT_ID")
    token = os.environ.get("DHAN_ACCESS_TOKEN")
    if not client_id or not token:
        print("Missing Dhan credentials.")
        return

    spot_map, opt_map = fetch_dhan_scrip_master()
    
    os.makedirs("backtest/upstox_data", exist_ok=True)
    spot_csv_path = "backtest/upstox_data/spot_ohlcv.csv"
    
    # 1. Fetch Spot Data
    print("Fetching Spot Data...")
    all_spot_bars = []
    for sym in ["NIFTY", "BANKNIFTY"]:
        if sym in spot_map:
            data = fetch_intraday_dhan(client_id, token, spot_map[sym], "NSE")
            if data and "start_Time" in data:
                # Dhan returns lists of ints/floats
                for i in range(len(data["start_Time"])):
                    ts = datetime.fromtimestamp(data["start_Time"][i])
                    # dhan uses epoch offset but usually it's correct. Wait, dhan returns epoch in seconds
                    all_spot_bars.append({
                        "timestamp": ts.isoformat() + "+05:30",
                        "open": data["open"][i],
                        "high": data["high"][i],
                        "low": data["low"][i],
                        "close": data["close"][i],
                        "volume": data["volume"][i],
                        "symbol": sym
                    })
    
    if all_spot_bars:
        with open(spot_csv_path, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=["timestamp", "open", "high", "low", "close", "volume", "symbol"])
            writer.writeheader()
            writer.writerows(all_spot_bars)
        print(f"Saved {len(all_spot_bars)} spot bars to {spot_csv_path}")

    # 2. Fetch Options Data
    print("Extracting options traded today...")
    log_symbols = extract_symbols_from_log("dry_run.log")
    print(f"Found {len(log_symbols)} unique symbols in log.")
    
    # Parse standard symbols (e.g. NIFTY2661524000CE)
    import re
    all_opt_bars = []
    
    month_map = {'1': '01', '2': '02', '3': '03', '4': '04', '5': '05', '6': '06', 
                 '7': '07', '8': '08', '9': '09', 'O': '10', 'N': '11', 'D': '12'}
                 
    for sym in log_symbols:
        m = re.match(r'^([A-Z]+)(\d{2})([1-9OND])(\d{2})(\d+)(CE|PE)$', sym)
        if not m: continue
        und, yy, mstr, dd, strk, otype = m.groups()
        mm = month_map.get(mstr)
        expiry_str = f"{yy}{mm}{dd}"
        
        # lookup in opt_map
        sec_id = opt_map.get((und, expiry_str, float(strk), otype))
        if not sec_id:
            print(f"Could not find security ID for {sym}")
            continue
            
        print(f"Fetching 1-min data for {sym} (sec_id: {sec_id})")
        data = fetch_intraday_dhan(client_id, token, sec_id, "NFO")
        if data and "start_Time" in data:
            for i in range(len(data["start_Time"])):
                ts = datetime.fromtimestamp(data["start_Time"][i])
                all_opt_bars.append({
                    "timestamp": ts.isoformat() + "+05:30",
                    "trading_symbol": sym,
                    "strike": float(strk),
                    "option_type": otype,
                    "expiry": f"20{yy}-{mm}-{dd} 15:30:00+05:30",
                    "bid": data["close"][i],
                    "ask": data["close"][i],
                    "close": data["close"][i],
                    "volume": data["volume"][i],
                    "oi": 0, "iv": 0, "delta": 0, "gamma": 0, "theta": 0, "vega": 0, "dte": 0
                })
                
    if all_opt_bars:
        df = pd.DataFrame(all_opt_bars)
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df = df.sort_values("timestamp")
        
        merged_path = "backtest/upstox_data/merged.parquet"
        
        # Append if exists
        if os.path.exists(merged_path):
            existing_df = pd.read_parquet(merged_path)
            df = pd.concat([existing_df, df]).drop_duplicates(subset=["timestamp", "trading_symbol"]).sort_values("timestamp")
            
        table = pa.Table.from_pandas(df)
        pq.write_table(table, merged_path)
        print(f"Saved {len(all_opt_bars)} option bars to {merged_path}")
        
    print("Reconciliation EOD data fetch complete.")

if __name__ == "__main__":
    main()
