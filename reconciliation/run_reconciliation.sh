#!/bin/bash
cd "$(dirname "$0")/.."

echo "Starting Reconciliation Pipeline for $(date)"

# 1. Fetch EOD Data
.venv/bin/python reconciliation/fetch_eod_data.py
if [ $? -ne 0 ]; then
    echo "Error fetching EOD data!"
    exit 1
fi

# 2. Run Reconciliation (which runs the backtest and compares logs)
.venv/bin/python reconciliation/reconcile.py
if [ $? -ne 0 ]; then
    echo "Error running reconciliation!"
    exit 1
fi

echo "Pipeline complete. Check reconciliation_report.md"
