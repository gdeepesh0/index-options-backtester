"""Shared fixtures and helpers for E2E backtest tests."""
import os, sys, re, pytest

# Ensure project root on path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from backtest.runner.patcher import install_patches
install_patches()

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')
NIFTY_SPOT   = os.path.join(FIXTURES_DIR, 'nifty_spot.csv')
BNF_SPOT     = os.path.join(FIXTURES_DIR, 'bnf_spot.csv')
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
MASTER_LOG   = os.path.join(PROJECT_ROOT, 'backtest', 'upstox_data', 'e2e_master.log')


# ── Log parsing helpers ──────────────────────────────────────────────

def parse_master_log(path: str = MASTER_LOG) -> list[dict]:
    """Parse master.log into structured entries. Each line becomes a dict."""
    entries = []
    if not os.path.exists(path):
        return entries
    with open(path) as f:
        for lineno, line in enumerate(f, 1):
            stripped = line.rstrip()
            if not stripped.strip():
                continue
            entry = _parse_line(stripped, lineno)
            if entry:
                entries.append(entry)
    return entries


def _parse_line(line: str, lineno: int) -> dict | None:
    """Parse a single log line into a structured dict."""
    s = line.strip()

    # SIG: "  SIG IC IV=50 score=50 capital=13750 legs=4"
    m = re.match(r'SIG\s+(\w+)\s+(.*)', s)
    if m:
        d = {'type': 'SIG', 'strategy': m.group(1), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', m.group(2)):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # TRADE_OPEN: "  TRADE_OPEN  IC exp=2024-10-03 credit=2,567 capital=13,750 equity=750,000"
    m = re.match(r'TRADE_OPEN\s+(\w+)\s+(.*)', s)
    if m:
        d = {'type': 'TRADE_OPEN', 'strategy': m.group(1), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', m.group(2)):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # RJCT: "  RJCT Module3CalendarSpreads near_dte_low near_dte=2"
    m = re.match(r'RJCT\s+(\S+)\s+(\S+)\s*(.*)', s)
    if m:
        d = {'type': 'RJCT', 'module': m.group(1), 'reason': m.group(2), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', m.group(3)):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # CS TP hit: "  CS TP hit: PnL=699 >= 50% of credit=1386 pnl=699 credit=1386 at 2024-11-19 -- exiting"
    m = re.match(r'(IC|CS|C4|CL|TH)\s+TP hit:.*', s)
    if m:
        d = {'type': 'TP_EXIT', 'strategy': m.group(1), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', s):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # CS SL hit: "  CS SL hit: PnL=-1982 <= -2x credit=1027 ..."
    m = re.match(r'(IC|CS|C4|CL|TH)\s+SL hit:.*', s)
    if m:
        d = {'type': 'SL_EXIT', 'strategy': m.group(1), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', s):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # DTE exit: "  IC DTE exit: dte=2 <= 3, PnL=-1590 ..."
    m = re.match(r'(IC|CS|C4|CL|TH)\s+DTE exit:.*', s)
    if m:
        d = {'type': 'DTE_EXIT', 'strategy': m.group(1), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', s):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # Momentum reversal: "  CS momentum reversal: bullish pnl=-539 credit=614 at ..."
    m = re.match(r'(IC|CS|C4|CL|TH)\s+momentum reversal:.*', s)
    if m:
        d = {'type': 'MOMENTUM_EXIT', 'strategy': m.group(1), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', s):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # profit/stop target (runner exit format): "  profit_target|pnl=X|credit=Y"
    m = re.match(r'(profit_target|stop_target)\|(.*)', s)
    if m:
        d = {'type': m.group(1).upper(), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', m.group(2)):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # EXIT (generic): "  EXIT ... pnl=..."
    m = re.match(r'EXIT\s+(.*)', s)
    if m:
        d = {'type': 'EXIT', 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', m.group(1)):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # INCOMPLETE spread exit: "  IC INCOMPLETE at 2026-06-05 exp=2026-06-11: missing {'PE_SELL'} — emergency exit"
    m = re.match(r'(IC|CS|C4|CL|TH)\s+INCOMPLETE\s+(.*)', s)
    if m:
        d = {'type': 'INCOMPLETE_EXIT', 'strategy': m.group(1), 'line': lineno, 'raw': s}
        for kv in re.finditer(r'(\w+)=([\d,.-]+)', m.group(2)):
            d[kv.group(1)] = kv.group(2).replace(',', '')
        return d

    # Kill switch / circuit breaker
    if 'KILL_SWITCH' in s or 'kill_switch' in s.lower():
        return {'type': 'KILL_SWITCH', 'line': lineno, 'raw': s}
    if 'CIRCUIT_BREAKER' in s or 'circuit_breaker' in s.lower():
        return {'type': 'CIRCUIT_BREAKER', 'line': lineno, 'raw': s}

    # EOD flatten
    if 'EOD' in s and ('flatten' in s.lower() or 'FLATTEN' in s):
        return {'type': 'EOD_FLATTEN', 'line': lineno, 'raw': s}

    return None


# ── Filtered accessors ──────────────────────────────────────────────

def filter_entries(entries: list[dict], **kwargs) -> list[dict]:
    """Filter parsed log entries by any key=value pair."""
    result = []
    for e in entries:
        match = True
        for k, v in kwargs.items():
            val = e.get(k)
            if k == 'strategy' and isinstance(val, str) and isinstance(v, str):
                if not val.startswith(v):
                    match = False
                    break
            elif val != v:
                match = False
                break
        if match:
            result.append(e)
    return result


def get_signals(entries: list[dict], strategy: str = None) -> list[dict]:
    f = {'type': 'SIG'}
    if strategy: f['strategy'] = strategy
    return filter_entries(entries, **f)


def get_trade_opens(entries: list[dict], strategy: str = None) -> list[dict]:
    f = {'type': 'TRADE_OPEN'}
    if strategy: f['strategy'] = strategy
    return filter_entries(entries, **f)


def get_rejections(entries: list[dict], module: str = None, reason: str = None) -> list[dict]:
    f = {'type': 'RJCT'}
    if module: f['module'] = module
    if reason: f['reason'] = reason
    return filter_entries(entries, **f)


def get_tp_exits(entries: list[dict], strategy: str = None) -> list[dict]:
    f = {'type': 'TP_EXIT'}
    if strategy: f['strategy'] = strategy
    return filter_entries(entries, **f)


def get_sl_exits(entries: list[dict], strategy: str = None) -> list[dict]:
    f = {'type': 'SL_EXIT'}
    if strategy: f['strategy'] = strategy
    return filter_entries(entries, **f)


def get_dte_exits(entries: list[dict], strategy: str = None) -> list[dict]:
    f = {'type': 'DTE_EXIT'}
    if strategy: f['strategy'] = strategy
    return filter_entries(entries, **f)


def get_momentum_exits(entries: list[dict], strategy: str = None) -> list[dict]:
    f = {'type': 'MOMENTUM_EXIT'}
    if strategy: f['strategy'] = strategy
    return filter_entries(entries, **f)


def get_incomplete_exits(entries: list[dict], strategy: str = None) -> list[dict]:
    f = {'type': 'INCOMPLETE_EXIT'}
    if strategy: f['strategy'] = strategy
    return filter_entries(entries, **f)


# ── Fixtures ────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def synthetic_data():
    """Generate synthetic data fixtures once per session."""
    from tests.e2e.gen_data import generate
    generate(FIXTURES_DIR)
    return {
        'nifty_spot': NIFTY_SPOT,
        'bnf_spot': BNF_SPOT,
        'fixtures_dir': FIXTURES_DIR,
    }


@pytest.fixture(scope="session")
def backtest_result(synthetic_data):
    """Run backtest once per session, return (result_dict, parsed_log_entries)."""
    from backtest.runner import run_backtest
    result = run_backtest(
        data_file=synthetic_data['nifty_spot'],
        spot_files={"BANKNIFTY": synthetic_data['bnf_spot']},
        data_dir=synthetic_data['fixtures_dir'],
        start="2026-06-01",
        end="2026-08-28",
        # non-fast: fast_mode skips the log tee entirely, and the log-parsing e2e
        # tests (lot sizes, module activity, P&L-vs-credit) need the master log
        fast_mode=False,
        cfg_overrides={
            "TOTAL_CAPITAL": 1000000.0,
            "BACKTEST_LOG_FILENAME": "e2e_master.log",
            "MODULE_1": {"iv_pct_min": 0, "max_risk_pct": 0.06, "dte_weekly": [1, 7], "max_wing_strikes": 1},
            "MODULE_2": {"iv_pct_min": 0, "dte_min": 2, "momentum_slope_min": 0.0001},
            "MODULE_4": {"iv_pct_min": 0, "max_risk_pct": 0.05, "dte_min": 2, "cooldown_sec": 60, "total_cap_lock_max": 0.80, "max_concurrent": 4},
            "INDICES": {"NIFTY":{"modules":[1,3,4],"enabled":True,"lot":75,"expiry_rule":"WEEKLY","freeze_quantity":1800},"BANKNIFTY":{"modules":[2,4,5],"enabled":True,"lot":30,"expiry_rule":"MONTHLY","freeze_quantity":900}},
        },
    )
    entries = parse_master_log(MASTER_LOG)
    return result, entries


@pytest.fixture
def log_entries(backtest_result):
    """Parsed log entries from the backtest run."""
    _, entries = backtest_result
    return entries


@pytest.fixture
def metrics(backtest_result):
    """Backtest result metrics dict."""
    result, _ = backtest_result
    return result
