import os
import math
from datetime import date, datetime, timedelta
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

RISK_FREE = 0.065

def _bs_price(S, K, T, r, sigma, is_call):
    if T <= 0 or sigma <= 0:
        return max(S - K, 0.05) if is_call else max(K - S, 0.05)
    import scipy.stats as sp_stats
    d1 = (math.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if is_call:
        p = S * sp_stats.norm.cdf(d1) - K * math.exp(-r * T) * sp_stats.norm.cdf(d2)
    else:
        p = K * math.exp(-r * T) * sp_stats.norm.cdf(-d2) - S * sp_stats.norm.cdf(-d1)
    return max(p, 0.05)

def generate_master_data(output_dir):
    os.makedirs(output_dir, exist_ok=True)
    
    days = [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3), date(2026, 6, 4), date(2026, 6, 5)]
    expiries = ["2026-06-04", "2026-06-11", "2026-07-30"]
    
    col_names = ["timestamp", "trading_symbol", "strike", "option_type", "expiry", "bid", "ask", "close", "volume", "oi", "iv", "delta", "gamma", "theta", "vega", "dte"]
    cols = {c: [] for c in col_names}
    
    nifty_spot_rows = ["timestamp,open,high,low,close,volume"]
    bnf_spot_rows = ["timestamp,open,high,low,close,volume"]
    
    n_spot = 25000.0
    b_spot = 50000.0
    
    for day_idx, d in enumerate(days):
        bars = [datetime(d.year, d.month, d.day, 9, 15) + timedelta(minutes=5*i) for i in range(75)]
        
        for bar_idx, ts in enumerate(bars):
            ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
            
            # Scenarios
            if day_idx == 1: # Trend day
                n_spot += 10.0
                b_spot += 20.0
            elif day_idx == 2: # High IV spike
                iv_base = 0.50
            elif day_idx == 4 and bar_idx > 30: # Circuit breaker / crash
                n_spot -= 100.0
                b_spot -= 200.0
            else:
                n_spot += np.random.normal(0, 5.0)
                b_spot += np.random.normal(0, 10.0)
                iv_base = 0.15
                
            nifty_spot_rows.append(f"{ts_str},{n_spot},{n_spot+5},{n_spot-5},{n_spot},10000")
            bnf_spot_rows.append(f"{ts_str},{b_spot},{b_spot+10},{b_spot-10},{b_spot},10000")
            
            for und, spot, interval in [("NIFTY", n_spot, 50), ("BANKNIFTY", b_spot, 100)]:
                atm = round(spot / interval) * interval
                strikes = [atm + i*interval for i in range(-15, 16)]
                
                for exp_str in expiries:
                    exp_d = datetime.strptime(exp_str, "%Y-%m-%d").date()
                    dte = (exp_d - ts.date()).days
                    if dte < 0: continue
                    T = max(dte / 365.0, 0.001)
                    
                    for k in strikes:
                        for otype in ["CE", "PE"]:
                            is_call = (otype == "CE")
                            price = _bs_price(spot, k, T, RISK_FREE, iv_base, is_call)
                            
                            cols["timestamp"].append(ts_str)
                            cols["trading_symbol"].append(f"{und}{k}{otype}")
                            cols["strike"].append(float(k))
                            cols["option_type"].append(otype)
                            cols["expiry"].append(exp_str)
                            cols["bid"].append(round(price*0.95, 2))
                            cols["ask"].append(round(price*1.05, 2))
                            cols["close"].append(round(price, 2))
                            cols["volume"].append(1000)
                            cols["oi"].append(5000)
                            cols["iv"].append(iv_base)
                            cols["delta"].append(0.5 if is_call else -0.5)
                            cols["gamma"].append(0.01)
                            cols["theta"].append(-1.0)
                            cols["vega"].append(10.0)
                            cols["dte"].append(dte)

    import pyarrow as pa
    import pyarrow.parquet as pq
    schema = pa.schema([
        ("timestamp", pa.string()), ("trading_symbol", pa.string()),
        ("strike", pa.float64()), ("option_type", pa.string()),
        ("expiry", pa.string()), ("bid", pa.float64()), ("ask", pa.float64()),
        ("close", pa.float64()), ("volume", pa.int64()), ("oi", pa.int64()),
        ("iv", pa.float64()), ("delta", pa.float64()), ("gamma", pa.float64()),
        ("theta", pa.float64()), ("vega", pa.float64()), ("dte", pa.int64()),
    ])
    arrays = [pa.array(cols[f.name], type=f.type) for f in schema]
    table = pa.table(arrays, schema=schema)
    table = table.sort_by([("timestamp", "ascending"), ("trading_symbol", "ascending")])
    pq.write_table(table, os.path.join(output_dir, "merged.parquet"), compression="snappy")
    
    with open(os.path.join(output_dir, "nifty_spot.csv"), "w") as f: f.write("\n".join(nifty_spot_rows))
    with open(os.path.join(output_dir, "bnf_spot.csv"), "w") as f: f.write("\n".join(bnf_spot_rows))

if __name__ == "__main__":
    generate_master_data("master_data")
