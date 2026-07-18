use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyList, PyFloat, PyAny};
use std::collections::{HashMap, HashSet};
use pyo3::exceptions::PyValueError;
use arrow::array::{ArrayData, make_array, Array, Float64Array, Int64Array, StringArray};
use arrow::pyarrow::FromPyArrow;

// ---- Zero-copy option-chain materialization (ports OptionChainLoader._get_sym_map) ----

fn _import_f64(obj: &Bound<'_, PyAny>, name: &str) -> PyResult<Float64Array> {
    let arr = make_array(ArrayData::from_pyarrow_bound(obj)?);
    arr.as_any().downcast_ref::<Float64Array>().cloned()
        .ok_or_else(|| PyValueError::new_err(format!("column '{}' is not float64", name)))
}
fn _import_i64(obj: &Bound<'_, PyAny>, name: &str) -> PyResult<Int64Array> {
    let arr = make_array(ArrayData::from_pyarrow_bound(obj)?);
    arr.as_any().downcast_ref::<Int64Array>().cloned()
        .ok_or_else(|| PyValueError::new_err(format!("column '{}' is not int64", name)))
}
fn _import_str(obj: &Bound<'_, PyAny>, name: &str) -> PyResult<StringArray> {
    let arr = make_array(ArrayData::from_pyarrow_bound(obj)?);
    arr.as_any().downcast_ref::<StringArray>().cloned()
        .ok_or_else(|| PyValueError::new_err(format!("column '{}' is not utf8/string", name)))
}

/// Holds one data batch's option-chain columns as zero-copy arrow arrays (imported
/// from pyarrow via the C Data Interface) and materializes per-timestamp sym_map
/// dicts natively — replacing the 15 Arrow->pylist crossings + Python build loop
/// that dominated runtime. Built once per batch in OptionChainLoader.load_day.
#[pyclass]
struct RsChainData {
    trading_symbol: StringArray,
    option_type: StringArray,
    expiry: StringArray,
    strike: Float64Array,
    bid: Float64Array,
    ask: Float64Array,
    close: Float64Array,
    iv: Float64Array,
    delta: Float64Array,
    gamma: Float64Array,
    theta: Float64Array,
    vega: Float64Array,
    dte: Float64Array,
    volume: Int64Array,
    oi: Int64Array,
}

#[pymethods]
impl RsChainData {
    #[new]
    #[pyo3(signature = (trading_symbol, option_type, expiry, strike, bid, ask, close, iv, delta, gamma, theta, vega, dte, volume, oi))]
    fn new(
        trading_symbol: &Bound<'_, PyAny>,
        option_type: &Bound<'_, PyAny>,
        expiry: &Bound<'_, PyAny>,
        strike: &Bound<'_, PyAny>,
        bid: &Bound<'_, PyAny>,
        ask: &Bound<'_, PyAny>,
        close: &Bound<'_, PyAny>,
        iv: &Bound<'_, PyAny>,
        delta: &Bound<'_, PyAny>,
        gamma: &Bound<'_, PyAny>,
        theta: &Bound<'_, PyAny>,
        vega: &Bound<'_, PyAny>,
        dte: &Bound<'_, PyAny>,
        volume: &Bound<'_, PyAny>,
        oi: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        Ok(RsChainData {
            trading_symbol: _import_str(trading_symbol, "trading_symbol")?,
            option_type: _import_str(option_type, "option_type")?,
            expiry: _import_str(expiry, "expiry")?,
            strike: _import_f64(strike, "strike")?,
            bid: _import_f64(bid, "bid")?,
            ask: _import_f64(ask, "ask")?,
            close: _import_f64(close, "close")?,
            iv: _import_f64(iv, "iv")?,
            delta: _import_f64(delta, "delta")?,
            gamma: _import_f64(gamma, "gamma")?,
            theta: _import_f64(theta, "theta")?,
            vega: _import_f64(vega, "vega")?,
            dte: _import_f64(dte, "dte")?,
            volume: _import_i64(volume, "volume")?,
            oi: _import_i64(oi, "oi")?,
        })
    }

    /// Row count held (lets Python sanity-check that indices are valid into it).
    fn num_rows(&self) -> usize { self.trading_symbol.len() }

    /// Build the sym_map for rows [start, end) of `underlying`, optionally filtered
    /// to `expiry_filter` (empty string = no filter). Same dict shape + key rule as
    /// OptionChainLoader._build_sym_map_py: key = symbol when filtering by expiry,
    /// else f"{symbol}_{expiry}".
    fn build_sym_map<'py>(
        &self,
        py: Python<'py>,
        start: usize,
        end: usize,
        underlying: &str,
        expiry_filter: &str,
    ) -> PyResult<Bound<'py, PyDict>> {
        let out = PyDict::new_bound(py);
        let hi = end.min(self.trading_symbol.len());
        let has_filter = !expiry_filter.is_empty();
        for i in start..hi {
            if self.trading_symbol.is_null(i) { continue; }
            let sym = self.trading_symbol.value(i);
            if !sym.starts_with(underlying) { continue; }
            let exp = if self.expiry.is_null(i) { "" } else { self.expiry.value(i) };
            if has_filter && exp != expiry_filter { continue; }

            let gf = |a: &Float64Array| -> f64 { if a.is_null(i) { 0.0 } else { a.value(i) } };
            let row = PyDict::new_bound(py);
            row.set_item("trading_symbol", sym)?;
            row.set_item("strike", gf(&self.strike) as i64)?;
            row.set_item("option_type", if self.option_type.is_null(i) { "" } else { self.option_type.value(i) })?;
            row.set_item("expiry", exp)?;
            row.set_item("bid", gf(&self.bid))?;
            row.set_item("ask", gf(&self.ask))?;
            row.set_item("ltp", gf(&self.close))?;
            row.set_item("close", gf(&self.close))?;
            row.set_item("volume", if self.volume.is_null(i) { 0i64 } else { self.volume.value(i) })?;
            row.set_item("oi", if self.oi.is_null(i) { 0i64 } else { self.oi.value(i) })?;
            row.set_item("iv", gf(&self.iv) * 100.0)?;
            row.set_item("delta", gf(&self.delta))?;
            row.set_item("gamma", gf(&self.gamma))?;
            row.set_item("theta", gf(&self.theta))?;
            row.set_item("vega", gf(&self.vega))?;
            row.set_item("dte", gf(&self.dte))?;

            let key = if has_filter { sym.to_string() } else { format!("{}_{}", sym, exp) };
            out.set_item(key, row)?;
        }
        Ok(out)
    }
}

/// Extract underlying, opt_type, strike from symbol
/// NIFTY26060224000CE -> "NIFTY", "CE", 24000.0
fn parse_symbol(sym: &str) -> (String, String, f64) {
    let und = if sym.starts_with("BANKNIFTY") {
        "BANKNIFTY".to_string()
    } else if sym.starts_with("NIFTY") {
        "NIFTY".to_string()
    } else {
        "".to_string()
    };

    let opt_type = if sym.ends_with("CE") {
        "CE".to_string()
    } else if sym.ends_with("PE") {
        "PE".to_string()
    } else {
        "".to_string()
    };

    let mut strike = 0.0;
    if !und.is_empty() && !opt_type.is_empty() {
        let middle = &sym[und.len()..sym.len() - 2];
        
        // Try 5-digit date (YYMDD)
        if middle.len() > 5 {
            let m_char = middle.chars().nth(2).unwrap();
            if "123456789OND".contains(m_char) {
                if let Ok(d) = middle[3..5].parse::<i32>() {
                    if d >= 1 && d <= 31 {
                        if let Ok(s) = middle[5..].parse::<f64>() {
                            if s >= 50.0 {
                                strike = s;
                            }
                        }
                    }
                }
            }
        }
        
        // Try 6-digit date (YYMMDD) if strike not found
        if strike == 0.0 && middle.len() > 6 {
            if let Ok(m) = middle[2..4].parse::<i32>() {
                if m >= 1 && m <= 12 {
                    if let Ok(d) = middle[4..6].parse::<i32>() {
                        if d >= 1 && d <= 31 {
                            if let Ok(s) = middle[6..].parse::<f64>() {
                                if s >= 50.0 {
                                    strike = s;
                                }
                            }
                        }
                    }
                }
            }
        }
        
        // Try 7-digit date (DDMMMYY fallback)
        if strike == 0.0 && middle.len() > 7 {
            if let Ok(s) = middle[7..].parse::<f64>() {
                if s >= 50.0 {
                    strike = s;
                }
            }
        }
    }
    (und, opt_type, strike)
}

#[derive(Clone)]
struct PosItem {
    strike: f64,
    qty: f64,
    avg_price: f64,
}

#[pyfunction]
#[pyo3(signature = (positions, orders, spot_map, margin_span_pct, margin_spot_pct, safety_mult))]
fn recalculate_total_margin_rs(
    py: Python,
    positions: &Bound<'_, PyDict>,
    orders: &Bound<'_, PyDict>,
    spot_map: &Bound<'_, PyDict>,
    margin_span_pct: f64,
    margin_spot_pct: f64,
    safety_mult: f64,
) -> PyResult<f64> {
    let mut unparseable_margin = 0.0;

    // (und, opt_type) -> (BUYs, SELLs)
    let mut groups: HashMap<(String, String), (Vec<PosItem>, Vec<PosItem>)> = HashMap::new();

    // Parse spots
    let mut spots: HashMap<String, f64> = HashMap::new();
    for (k, v) in spot_map.iter() {
        if let (Ok(k_str), Ok(v_f)) = (k.extract::<String>(), v.extract::<f64>()) {
            spots.insert(k_str, v_f);
        }
    }

    let get_spot = |und: &str| -> f64 {
        if let Some(&s) = spots.get(und) {
            if s > 0.0 { return s; }
        }
        if let Some(&s) = spots.get("NIFTY") {
            if s > 0.0 { return s; }
        }
        0.0
    };

    // Positions
    for (sym_key, pos_val) in positions.iter() {
        // Prefer the instrument from the VALUE dict's 'symbol' field; fall back to the
        // key ONLY when it is a plain string. This decouples the FFI from the Python key
        // shape: Python passes a composite (symbol, expiry) TUPLE key, which cannot
        // extract::<String>() -- the value-symbol read is what makes tuple keys work. The
        // key fallback keeps legacy/test fixtures (bare-string key, no 'symbol') working.
        // SPAN re-parses und/opt_type/strike from this string; expiry is irrelevant to SPAN.
        let pos_dict = pos_val.downcast::<PyDict>()?;
        let mut sym = pos_dict.get_item("symbol")?
            .map(|x| x.extract::<String>().unwrap_or_default())
            .unwrap_or_default();
        if sym.is_empty() {
            sym = sym_key.extract::<String>().unwrap_or_default();
        }

        let qty = pos_dict.get_item("quantity")?.map(|x| x.extract::<f64>().unwrap_or(0.0)).unwrap_or(0.0);
        if qty <= 0.0 { continue; }
        
        let side = pos_dict.get_item("side")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();
        let avg_price = pos_dict.get_item("avg_price")?.map(|x| x.extract::<f64>().unwrap_or(0.0)).unwrap_or(0.0);

        let (und, opt_type, strike) = parse_symbol(&sym);
        
        if strike <= 0.0 {
            if side == "SELL" {
                let local_spot = get_spot(&und);
                let per_unit_margin = (strike * margin_span_pct).max(avg_price + local_spot * margin_spot_pct);
                unparseable_margin += per_unit_margin * qty;
            }
            continue;
        }

        let key = (und, opt_type);
        let group = groups.entry(key).or_insert((Vec::new(), Vec::new()));
        
        let item = PosItem { strike, qty, avg_price };
        if side == "SELL" {
            group.1.push(item);
        } else {
            group.0.push(item);
        }
    }

    // Orders
    for (_oid, ord_val) in orders.iter() {
        let ord = ord_val.downcast::<PyDict>()?;
        
        let is_exit = ord.get_item("is_exit")?.map(|x| x.extract::<bool>().unwrap_or(false)).unwrap_or(false);
        let status = ord.get_item("order_status")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();
        
        if (status == "OPEN" || status == "PARTIALLY_FILLED") && !is_exit {
            let qty = ord.get_item("remaining_quantity")?.map(|x| x.extract::<f64>().unwrap_or(0.0)).unwrap_or(0.0);
            if qty <= 0.0 { continue; }
            
            let sym = ord.get_item("symbol")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();
            let side = ord.get_item("side")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();
            let avg_price = ord.get_item("price")?.map(|x| x.extract::<f64>().unwrap_or(0.0)).unwrap_or(0.0);

            let (und, opt_type, strike) = parse_symbol(&sym);
            if strike <= 0.0 { continue; }
            
            let key = (und, opt_type);
            let group = groups.entry(key).or_insert((Vec::new(), Vec::new()));
            
            let item = PosItem { strike, qty, avg_price };
            if side == "SELL" {
                group.1.push(item);
            } else {
                group.0.push(item);
            }
        }
    }

    let mut total_margin = unparseable_margin;
    let mut margin_by_und_opt: HashMap<(String, String), f64> = HashMap::new();

    for (key, (mut longs, mut shorts)) in groups {
        let und = key.0.clone();
        let opt_type = key.1.clone();
        
        let mut und_opt_margin = 0.0;
        let spot = get_spot(&und);
        
        // Sort shorts
        if opt_type == "CE" {
            shorts.sort_by(|a, b| a.strike.partial_cmp(&b.strike).unwrap());
            longs.sort_by(|a, b| a.strike.partial_cmp(&b.strike).unwrap());
        } else {
            shorts.sort_by(|a, b| b.strike.partial_cmp(&a.strike).unwrap());
            longs.sort_by(|a, b| b.strike.partial_cmp(&a.strike).unwrap());
        }

        for s in shorts.iter_mut() {
            let mut s_qty_rem = s.qty;
            let s_strike = s.strike;
            let s_px = s.avg_price;
            let local_spot = if spot > 0.0 { spot } else { s_strike };
            
            let mut eligible_longs: Vec<&mut PosItem> = longs.iter_mut().filter(|l| l.qty > 0.0).collect();
            
            if opt_type == "CE" {
                eligible_longs.sort_by(|a, b| {
                    let cost_a = if a.strike >= s_strike { a.strike - s_strike } else { (s_strike - a.strike) * 1000.0 };
                    let cost_b = if b.strike >= s_strike { b.strike - s_strike } else { (s_strike - b.strike) * 1000.0 };
                    cost_a.partial_cmp(&cost_b).unwrap()
                });
            } else {
                eligible_longs.sort_by(|a, b| {
                    let cost_a = if a.strike <= s_strike { s_strike - a.strike } else { (a.strike - s_strike) * 1000.0 };
                    let cost_b = if b.strike <= s_strike { s_strike - b.strike } else { (b.strike - s_strike) * 1000.0 };
                    cost_a.partial_cmp(&cost_b).unwrap()
                });
            }

            for l in eligible_longs {
                if s_qty_rem <= 0.0 { break; }
                let paired_qty = s_qty_rem.min(l.qty);
                let spread_width = if opt_type == "CE" {
                    (l.strike - s_strike).max(0.0)
                } else {
                    (s_strike - l.strike).max(0.0)
                };

                if spread_width > 0.0 {
                    let span_margin_of_short_leg = (s_strike * margin_span_pct).max(s_px + local_spot * margin_spot_pct) * paired_qty * 0.08;
                    let pair_margin = (spread_width * paired_qty).max(span_margin_of_short_leg);
                    und_opt_margin += pair_margin;
                } else {
                    if l.strike == s_strike {
                        und_opt_margin += local_spot * 0.05 * paired_qty * 0.08;
                    } else {
                        let net_premium = (l.avg_price - s_px).max(0.0);
                        let debit_margin = (net_premium * paired_qty).max(local_spot * 0.01 * paired_qty);
                        und_opt_margin += debit_margin;
                    }
                }

                s_qty_rem -= paired_qty;
                l.qty -= paired_qty;
            }

            if s_qty_rem > 0.0 {
                let per_unit_margin = (s_strike * margin_span_pct).max(s_px + local_spot * margin_spot_pct);
                und_opt_margin += per_unit_margin * s_qty_rem;
            }
        }
        margin_by_und_opt.insert(key, und_opt_margin);
    }

    // Combine margins for CE and PE max per underlying
    let mut unds: HashSet<String> = HashSet::new();
    for key in margin_by_und_opt.keys() {
        unds.insert(key.0.clone());
    }

    for und in unds {
        let margin_ce = margin_by_und_opt.get(&(und.clone(), "CE".to_string())).unwrap_or(&0.0);
        let margin_pe = margin_by_und_opt.get(&(und.clone(), "PE".to_string())).unwrap_or(&0.0);
        total_margin += margin_ce.max(*margin_pe);
    }

    // Add cash blocks for pending limit BUY orders.
    // Read instrument from value['symbol'] (NOT the key) so the FFI tolerates the Python
    // composite (symbol, expiry) tuple key. short_qty groups by bare symbol -- a pending
    // BUY of any expiry can net against a short of the same symbol here (coarse cash-block
    // offset, not SPAN, so expiry-agnostic is fine).
    let mut short_qty: HashMap<String, f64> = HashMap::new();
    for (sym_key, pos_val) in positions.iter() {
        let pos_dict = pos_val.downcast::<PyDict>()?;
        let mut sym = pos_dict.get_item("symbol")?
            .map(|x| x.extract::<String>().unwrap_or_default())
            .unwrap_or_default();
        if sym.is_empty() {
            sym = sym_key.extract::<String>().unwrap_or_default();
        }
        let side = pos_dict.get_item("side")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();
        if side == "SELL" {
            let qty = pos_dict.get_item("quantity")?.map(|x| x.extract::<f64>().unwrap_or(0.0)).unwrap_or(0.0);
            *short_qty.entry(sym).or_insert(0.0) += qty;
        }
    }

    for (_oid, ord_val) in orders.iter() {
        let ord = ord_val.downcast::<PyDict>()?;
        let status = ord.get_item("order_status")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();
        let side = ord.get_item("side")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();

        if (status == "OPEN" || status == "PARTIALLY_FILLED") && side == "BUY" {
            let sym = ord.get_item("symbol")?.map(|x| x.extract::<String>().unwrap_or_default()).unwrap_or_default();
            let mut qty = ord.get_item("remaining_quantity")?.map(|x| x.extract::<f64>().unwrap_or(0.0)).unwrap_or(0.0);
            
            let sq = short_qty.entry(sym.clone()).or_insert(0.0);
            if *sq >= qty {
                *sq -= qty;
            } else {
                qty -= *sq;
                *sq = 0.0;
                let mut ord_price = ord.get_item("price")?.map(|x| x.extract::<f64>().unwrap_or(0.0)).unwrap_or(0.0);
                if ord_price <= 0.0 {
                    // Try to get ask from spot_map (representing last_bid_ask)
                    if let Ok(Some(sym_dict)) = spot_map.get_item(&sym) {
                        if let Ok(sym_dict) = sym_dict.downcast::<PyDict>() {
                            if let Ok(Some(ask_val)) = sym_dict.get_item("ask") {
                                ord_price = ask_val.extract::<f64>().unwrap_or(0.0);
                            }
                        }
                    }
                }
                total_margin += qty * ord_price;
            }
        }
    }

    Ok(total_margin * safety_mult)
}

#[pymodule]
fn runner_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(recalculate_total_margin_rs, m)?)?;
    m.add_class::<RsChainData>()?;
    Ok(())
}
