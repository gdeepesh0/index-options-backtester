"""NSE SPAN + Exposure option-margin model — the SINGLE source of truth.

Used by the live broker adapter (position sizing), the backtest pre-trade estimate
(engine.MockGL), and MIRRORED in the Rust matching gate (runner_rs/src/lib.rs). All three
MUST agree or the backtest lies about what live can deploy.

Margin is exchange/broker REALITY, not a strategy choice — params live in CFG['MARGIN'] and are
NEVER placed in the Optuna search space (tuning margin down would manufacture fake returns).

NSE/SEBI rules (2025-26, verified):
  Total margin = SPAN + Exposure, collected upfront.
  Exposure (index options) = 2% of contract value (spot * qty).            [SEBI/NSE]
  Hedged spread: SPAN bounded by the spread WIDTH (net scenario loss is capped by the long leg),
                 plus 2% exposure on the short leg.
  Naked short:   SPAN = max(strike*span_strike_pct, premium + spot*span_scan_pct), plus exposure.
  Iron condor / both-sided: SPAN = max(CE-side, PE-side) (a one-day move can't blow out both
                 wings at once), exposure on every short leg.
  Long option leg: full premium debit (paid upfront since SEBI Feb-2025).
A small uniform CFG['MARGIN']['buffer'] (default 1.0 = exact NSE) allows a conservative pad.
(ELM +2% on short options on expiry day — Nov-2024 — is a refinement handled by the caller.)
"""
import re

_DEFAULTS = {"exposure_pct": 0.02, "span_strike_pct": 0.10, "span_scan_pct": 0.05, "buffer": 1.0}


def _params(cfg):
    m = (cfg or {}).get("MARGIN", {}) or {}
    return tuple(float(m.get(k, v)) for k, v in _DEFAULTS.items())


def _parse_sym(sym):
    mo = re.search(r"(\d+)(CE|PE)$", str(sym or ""))
    return (float(mo.group(1)), mo.group(2)) if mo else (0.0, "")


def _is_sell_default(leg):
    return "SELL" in str(leg.get("side", "")).upper()


def compute_margin(legs, cfg, spot=0.0, is_sell=None):
    """Total margin (rupees) for one underlying's order legs under NSE SPAN+Exposure.

    legs: iterable of {symbol, qty, side, price, [strike], [otype]}.
    spot: underlying spot; if 0/unknown, the short strike is used as a proxy (strikes ~ spot).
    is_sell: optional fn(leg)->bool; default treats any side containing 'SELL' as a short.
    """
    exp_pct, ssp, scp, buf = _params(cfg)
    is_sell = is_sell or _is_sell_default
    spot = float(spot or 0.0)

    shorts, longs = [], []
    for l in legs:
        sk = float(l.get("strike", 0) or 0)
        ot = l.get("otype", "") or ""
        if not sk or ot not in ("CE", "PE"):
            sk2, ot2 = _parse_sym(l.get("symbol", ""))
            sk = sk or sk2
            ot = ot or ot2
        rec = {"qty": float(l.get("qty", 0) or 0), "price": float(l.get("price", 0) or 0),
               "strike": sk, "otype": ot}
        (shorts if is_sell(l) else longs).append(rec)

    loc_spot = spot if spot > 0 else (shorts[0]["strike"] if shorts else 0.0)
    used = [False] * len(longs)
    span_by_otype = {"CE": 0.0, "PE": 0.0, "": 0.0}
    short_qty = 0.0
    for s in shorts:
        q = s["qty"]
        short_qty += q
        hi = next((i for i, l in enumerate(longs)
                   if not used[i] and l["otype"] == s["otype"] and l["strike"] > 0), None)
        if hi is not None and s["strike"] > 0:
            used[hi] = True
            span = abs(s["strike"] - longs[hi]["strike"]) * q          # hedged: bounded by width
        else:
            span = max(s["strike"] * ssp, s["price"] + loc_spot * scp) * q   # naked SPAN
        span_by_otype[s["otype"]] = span_by_otype.get(s["otype"], 0.0) + span

    und_span = max(span_by_otype["CE"], span_by_otype["PE"], span_by_otype[""])
    exposure = exp_pct * loc_spot * short_qty                          # 2% on each short leg's notional
    total = und_span + exposure
    for i, l in enumerate(longs):
        if not used[i]:
            total += l["price"] * l["qty"]                             # unpaired long: premium debit
    return total * buf
