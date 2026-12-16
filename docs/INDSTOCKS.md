# INDstocks data integration

The INDstocks downloader creates the exact per-contract CSV layout consumed by
\`backtest/preprocess.py\`, then invokes the existing preprocessing pipeline to
produce \`merged_sorted.parquet\` and \`nifty_spot.csv\`.

## Credentials

Set the token in your shell. Do not put it in source control:

\`\`\`bash
export INDSTOCKS_TOKEN="your_access_token"
\`\`\`

INDstocks access tokens expire at 07:00 IST the following day. Generate a fresh
token when required.

## Find the NIFTY spot instrument code

Do not assume \`NSE_40000001\` is the correct historical identifier. Use the
INDstocks instrument master with \`source=index\`, locate the NIFTY 50 row, and
use its historical index prefix/code (commonly formatted as \`NIDX_<id>\`).
Supply the exact value explicitly.

## Download and preprocess

Example for a short validation window:

\`\`\`bash
python -m backtest.indstocks_gen \\
  --start 2026-11-02 \\
  --end 2026-11-05 \\
  --spot-scrip-code NIDX_40000001 \\
  --data-dir historical_data/indstocks_nifty
\`\`\`

Use the spot code confirmed from your current instrument master; \`NIDX_13\` is
only an example. The downloader uses 1-minute candles by default. INDstocks
limits intraday historical requests to seven days per call, so the downloader
pages in six-day windows and batches expired option contracts in groups of 50.

To limit the downloaded universe, pass \`--strike-from\` and \`--strike-to\`.
For example, a narrow ATM band materially reduces API calls and disk usage.

## Run the backtest

After a successful download, run the engine against the generated data:

\`\`\`bash
python - <<'PY'
from backtest.runner.oneshot import run_backtest_isolated

result = run_backtest_isolated(
    data_file="historical_data/indstocks_nifty/nifty_spot.csv",
    data_dir="historical_data/indstocks_nifty",
    start="2026-11-02",
    end="2026-11-05",
    cfg_overrides={"TOTAL_CAPITAL": 200000.0},
)
print(result)
PY
\`\`\`

The engine's bundled modules are not the user's custom NIFTY ITM1 setup; that
strategy must be integrated as its own module before claiming a backtest of the
user's rules.

## Data limitations

The documented historical candle endpoints return OHLCV (\`ts,o,h,l,c,v\`) only.
They do not return historical bid/ask, OI, IV, or Greeks. The existing
preprocessor estimates bid/ask from close and a spread model, applies a default
IV fallback where needed, and leaves unavailable OI/Greeks blank. These are
estimates/placeholders, not exchange-observed historical quotes. Results should
therefore be treated as an OHLCV-based research approximation, not quote-level
execution validation.
