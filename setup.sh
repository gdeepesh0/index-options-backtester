#!/usr/bin/env bash
# setup.sh — bootstrap from a fresh clone (Linux / WSL / macOS).
# On Windows: use WSL (native Windows + Rust + pyarrow is painful; WSL == Linux here).
#
#   git clone <repo> && cd nifty-options-backtester && ./setup.sh
#
# Idempotent. Creates .venv, installs Python deps, installs Rust, builds the runner_rs
# extension into the venv, optionally fetches a dataset parquet from Hugging Face
# (if HF_TOKEN+HF_REPO set), and runs a smoke check. No dataset is required to run
# the test suite — it generates synthetic chains/fixtures.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
say(){ printf "\n\033[1;36m== %s\033[0m\n" "$*"; }

# 1) Python venv + deps
say "Python venv + deps"
PY="${PYTHON:-python3}"
[ -d .venv ] || "$PY" -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install -U pip wheel >/dev/null
python -m pip install -r requirements.txt

# 2) Rust toolchain
say "Rust toolchain"
if ! command -v cargo >/dev/null 2>&1; then
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
fi
[ -f "$HOME/.cargo/env" ] && source "$HOME/.cargo/env"

# 3) Build runner_rs into the active venv (cargo build + copy the .so as a package)
say "Build runner_rs (Rust extension)"
( cd runner_rs && cargo build --release )
ABI=$(python -c 'import sysconfig;print(sysconfig.get_config_var("EXT_SUFFIX"))')
SITE=$(python -c 'import site;print(site.getsitepackages()[0])')
mkdir -p "$SITE/runner_rs"
cp runner_rs/target/release/librunner_rs.so "$SITE/runner_rs/runner_rs$ABI"
printf 'from .runner_rs import *\n' > "$SITE/runner_rs/__init__.py"
python -c "import runner_rs; print('  runner_rs import OK')"

# 4) Fetch the parquet (Hugging Face Hub — free large-file storage)
say "Dataset (parquet)"
mkdir -p historical_data
if [ -f historical_data/merged_sorted.parquet ]; then
  echo "  parquet already present"
elif [ -n "${HF_TOKEN:-}" ] && [ -n "${HF_REPO:-}" ]; then
  python - <<PY
from huggingface_hub import hf_hub_download
import os
p = hf_hub_download(repo_id=os.environ["HF_REPO"], repo_type="dataset",
                    filename="merged_sorted.parquet", local_dir="historical_data",
                    token=os.environ["HF_TOKEN"])
print("  fetched", p)
PY
  # optional spot CSV
  python - <<PY || true
from huggingface_hub import hf_hub_download
import os
hf_hub_download(repo_id=os.environ["HF_REPO"], repo_type="dataset",
               filename="nifty_spot.csv", local_dir="historical_data", token=os.environ["HF_TOKEN"])
PY
else
  echo "  Set HF_TOKEN + HF_REPO to auto-fetch, OR drop merged_sorted.parquet into historical_data/."
fi

# 5) Smoke check (synthetic spec)
say "Smoke check"
python -m pytest tests/test_composite_expiry_key.py -q || echo "  (composite-key spec failed — investigate)"

# 6) REAL-DATA smoke (only if a dataset is present) — a 1-month backtest must produce
# trades>0. Catches a chains-not-loading data problem (e.g. a loader gate) LOUDLY here,
# instead of silently wasting a whole tune run on 0-trade trials.
if [ -f historical_data/merged_sorted.parquet ] || [ -f historical_data/merged.parquet ]; then
  say "Real-data smoke (chains load + trades>0)"
  python - <<'PY'
import os, sys
sys.path.insert(0, ".")
os.environ["BACKTEST_EXPIRY_SETTLE"] = "1"
from backtest.runner.oneshot import run_backtest_isolated
root = os.path.abspath(".")
r = run_backtest_isolated(data_file=os.path.join(root, "historical_data", "nifty_spot.csv"),
                          start="2025-01-01", end="2025-02-15",
                          data_dir=os.path.join(root, "historical_data"),
                          cfg_overrides={"TOTAL_CAPITAL": 1000000.0}, fast_mode=True)
tc = r.get("trade_count") or 0
print(f"  real-data smoke: 1-month trade_count = {tc}")
assert tc > 0, "REAL-DATA SMOKE FAILED: 0 trades -> option chains not loading (check the parquet + loader gate)"
print("  real-data smoke OK")
PY
fi
echo
echo "Done. Activate with:  source .venv/bin/activate"
