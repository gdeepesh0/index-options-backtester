import os
import json
import pandas as pd
from datetime import datetime

def get_live_trades(log_path):
    orders = {}
    fills = []
    
    if not os.path.exists(log_path):
        print(f"Warning: {log_path} not found.")
        return fills
        
    with open(log_path, "r") as f:
        for line in f:
            if "SNAPSHOT" in line or "MARGIN" in line:
                continue
            try:
                data = json.loads(line)
                event = data.get("event")
                if event == "ORDER":
                    orders[data.get("ref")] = {
                        "sym": data.get("sym"),
                        "side": data.get("side"),
                        "qty": data.get("qty")
                    }
                elif event == "FILL":
                    ref = data.get("ref")
                    if ref in orders:
                        fills.append({
                            # extract timestamp from the json string prefix or if it's there
                            # Wait, dry_run.log has `ts`? Let's assume strategy logs it or we can just use the order's sym/side.
                            # Usually broker_adapters doesn't log ts natively in the dict unless we add it, but it's prepended in standard log
                            # Let's just use sym and side for now.
                            "symbol": orders[ref]["sym"],
                            "side": orders[ref]["side"],
                            "qty": orders[ref]["qty"],
                            "fill_px": data.get("fill_px")
                        })
            except:
                pass
    return fills

def reconcile():
    print("Running Backtest on today's EOD data...")
    try:
        from backtest.runner import run_backtest
        # We need to run it for today
        today = datetime.now().strftime("%Y-%m-%d")
        metrics = run_backtest(
            data_file="backtest/upstox_data/spot_ohlcv.csv",
            start=today,
            end=today,
            cfg_overrides={"DRY_RUN": False} # ensure it uses standard config
        )
        sim_trades = metrics.get("trades", [])
    except Exception as e:
        print(f"Failed to run backtest: {e}")
        sim_trades = []

    print(f"Simulated Trades: {len(sim_trades)}")
    
    live_trades = get_live_trades("dry_run.log")
    print(f"Live Fills: {len(live_trades)}")
    
    # Matching
    print("\n--- RECONCILIATION REPORT ---")
    
    # Group by symbol and side
    sim_grouped = {}
    for t in sim_trades:
        key = (t.get("symbol"), t.get("side"))
        sim_grouped.setdefault(key, []).append(t.get("price"))
        
    live_grouped = {}
    for t in live_trades:
        key = (t.get("symbol"), t.get("side"))
        live_grouped.setdefault(key, []).append(t.get("fill_px"))
        
    all_keys = set(sim_grouped.keys()).union(set(live_grouped.keys()))
    
    markdown_lines = ["| Symbol | Side | Sim Avg Px | Live Avg Px | Slippage (pts) | Status |", "|---|---|---|---|---|---|"]
    
    for key in all_keys:
        sym, side = key
        s_prices = sim_grouped.get(key, [])
        l_prices = live_grouped.get(key, [])
        
        s_avg = sum(s_prices)/len(s_prices) if s_prices else 0
        l_avg = sum(l_prices)/len(l_prices) if l_prices else 0
        
        status = "MATCH"
        if len(s_prices) > len(l_prices):
            status = f"MISSED {len(s_prices)-len(l_prices)} LIVE"
        elif len(l_prices) > len(s_prices):
            status = f"GHOST {len(l_prices)-len(s_prices)} LIVE"
            
        slip = round(l_avg - s_avg, 2) if (s_prices and l_prices) else "-"
        
        markdown_lines.append(f"| {sym} | {side} | {round(s_avg,2) if s_avg else '-'} | {round(l_avg,2) if l_avg else '-'} | {slip} | {status} |")
        
    report = "\n".join(markdown_lines)
    print(report)
    
    with open("reconciliation_report.md", "w") as f:
        f.write(report)
        
    print("\nReconciliation complete.")

if __name__ == "__main__":
    reconcile()
