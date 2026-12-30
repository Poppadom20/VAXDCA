import numpy as np
import pandas as pd
from typing import Optional, List, Tuple
from config import (
    CALCULATORS, RATIO, MRH_MIN_RISE_PCT, MRH_MIN_DROP_FOR_ENTRY,
    APPROACHING_BUFFER,
)


# ---------------------------------------------------------------------------
# Trough detection → calculator type
# ---------------------------------------------------------------------------

def find_local_peaks_and_troughs(prices: np.ndarray, window: int = 15) -> Tuple[np.ndarray, np.ndarray]:
    """Find local maxima and minima indices using a rolling window."""
    n = len(prices)
    peaks, troughs = [], []
    for i in range(window, n - window):
        segment = prices[i - window: i + window + 1]
        if prices[i] == segment.max():
            peaks.append(i)
        if prices[i] == segment.min():
            troughs.append(i)
    return np.array(peaks), np.array(troughs)


def find_historical_troughs(prices_or_df) -> List[dict]:
    """
    Identify all significant peak-to-trough declines (≥20%) in price history.

    Accepts a pd.Series of closes OR a pd.DataFrame with OHLCV columns.
    When a DataFrame is supplied, cycle positions are detected via closing prices
    but peak prices use the intraday High and trough prices use the intraday Low —
    matching the measurement convention used by find_most_recent_high.
    """
    if isinstance(prices_or_df, pd.DataFrame):
        prices = prices_or_df["Close"]
        highs  = prices_or_df["High"].values.astype(float)
        lows   = prices_or_df["Low"].values.astype(float)
    else:
        prices = prices_or_df
        highs  = prices.values.astype(float)
        lows   = prices.values.astype(float)

    if len(prices) < 60:
        return []

    arr = prices.values.astype(float)
    dates = prices.index
    peaks, troughs_idx = find_local_peaks_and_troughs(arr)

    results = []
    for peak_i in peaks:
        # Find the deepest trough that follows this peak before the next peak
        next_peaks = peaks[peaks > peak_i]
        end_i = next_peaks[0] if len(next_peaks) > 0 else len(arr) - 1

        candidate_troughs = troughs_idx[(troughs_idx > peak_i) & (troughs_idx <= end_i)]
        if len(candidate_troughs) == 0:
            continue

        trough_i = candidate_troughs[arr[candidate_troughs].argmin()]
        # Use intraday high at peak and intraday low at trough for accurate depth
        peak_price   = highs[peak_i]
        trough_price = lows[trough_i]
        drop_pct = (peak_price - trough_price) / peak_price

        if drop_pct >= 0.20:  # Only count meaningful drops
            results.append({
                "peak_price":   peak_price,
                "trough_price": trough_price,
                "drop_pct":     drop_pct,
                "peak_date":    dates[peak_i],
                "trough_date":  dates[trough_i],
            })

    return results


def find_rises_after_falls(df: pd.DataFrame, pullback: float = 0.20) -> List[dict]:
    """
    For each past fall, how far the price rose from its low before it next
    dropped `pullback` from a high. A rise still running is marked ongoing.
    """
    highs, lows = df["High"].values.astype(float), df["Low"].values.astype(float)
    out, seen = [], set()
    for t in find_historical_troughs(df):
        if t["trough_date"] in seen:
            continue
        seen.add(t["trough_date"])
        start = df.index.get_loc(t["trough_date"])
        top, ongoing = t["trough_price"], True
        for i in range(start + 1, len(df)):
            if lows[i] <= top * (1 - pullback):
                ongoing = False
                break
            top = max(top, highs[i])
        out.append({"date": t["trough_date"], "fall_pct": t["drop_pct"],
                    "rise_pct": top / t["trough_price"] - 1, "ongoing": ongoing})
    return out


# A fall is set aside as an outlier only if it is both old and far beyond the rest.
OUTLIER_MIN_AGE_YEARS = 3
OUTLIER_MIN_GAP = 0.15


def _bucket_drop_to_calculator(drop_pct: float) -> int:
    """
    Map a fall to the smallest calculator that reaches it: over 40% and up to
    50% is a 50% calculator, and so on.
    """
    if drop_pct <= 0.40:
        return 40
    elif drop_pct <= 0.50:
        return 50
    elif drop_pct <= 0.70:
        return 70
    elif drop_pct <= 0.80:
        return 80
    else:
        return 90


def _sizing_drop(troughs: list, latest_date) -> float:
    """
    The fall the calculator must cover: the deepest one, unless that is a clear
    one-off from long ago, in which case the next deepest.
    """
    ranked = sorted(troughs, key=lambda t: t["drop_pct"], reverse=True)
    if len(ranked) >= 4:
        worst, second = ranked[0], ranked[1]
        old = worst["trough_date"] < latest_date - pd.DateOffset(years=OUTLIER_MIN_AGE_YEARS)
        if old and worst["drop_pct"] - second["drop_pct"] >= OUTLIER_MIN_GAP:
            return float(second["drop_pct"])
    return float(ranked[0]["drop_pct"])


def determine_calculator_type(prices_or_df) -> dict:
    """
    Analyse historical troughs to determine the most appropriate calculator.

    Returns:
        calculator_pct: int (40, 50, 70, 80, or 90)
        confidence: str ('high', 'medium', 'low')
        num_troughs: int
        avg_drop: float
    """
    troughs = find_historical_troughs(prices_or_df)

    if len(troughs) == 0:
        # No significant drops found — cannot determine calculator; do not guess.
        return {"calculator_pct": None, "confidence": "none", "num_troughs": 0, "avg_drop": 0.0}

    drops = [t["drop_pct"] for t in troughs]
    avg_drop = float(np.mean(drops))
    max_drop = float(np.max(drops))

    most_common_calc = _bucket_drop_to_calculator(_sizing_drop(troughs, prices_or_df.index[-1]))

    if len(troughs) >= 4:
        confidence = "high"
    elif len(troughs) >= 2:
        confidence = "medium"
    else:
        confidence = "low"

    return {
        "calculator_pct": most_common_calc,
        "confidence": confidence,
        "num_troughs": len(troughs),
        "avg_drop": avg_drop,
        "max_drop": float(np.max(drops)),
    }


# ---------------------------------------------------------------------------
# Most Recent High (MRH) detection
# ---------------------------------------------------------------------------

def find_most_recent_high(prices) -> Tuple[Optional[float], Optional[object]]:
    """
    Find the most recently confirmed peak in the price history.

    Accepts either a pd.Series of closes or a pd.DataFrame with Close and High
    columns. Peak detection uses closing prices; the MRH price recorded is the
    intraday High of the confirmed peak day (or the close if High is unavailable).

    A peak is confirmed when:
      1. Close rises ≥MRH_MIN_RISE_PCT (20%) above the most recent trough close.
      2. Close then declines ≥0.5% from the candidate peak close.

    After each confirmation the trough resets so the search continues
    immediately — the MRH is always the LAST confirmed peak in the history.

    Returns (mrh_price, mrh_date) or (None, None) if no qualified high found.
    """
    if isinstance(prices, pd.DataFrame):
        closes = prices["Close"].values.astype(float)
        highs  = prices["High"].values.astype(float)
        lows   = prices["Low"].values.astype(float) if "Low" in prices.columns else prices["Close"].values.astype(float)
        dates  = prices.index
    else:
        closes = prices.values.astype(float)
        highs  = closes
        lows   = closes
        dates  = prices.index

    if len(closes) < 40:
        return None, None

    # Use intraday low for trough so we capture the true bottom of a downtrend
    trough = min(closes[0], lows[0])
    mrh_price = None
    mrh_date = None
    candidate_close = None
    candidate_date = None
    candidate_idx = None

    for i in range(1, len(closes)):
        c = closes[i]
        h = highs[i]
        l = lows[i]
        d = dates[i]

        if candidate_close is None:
            # Update trough using intraday low — the real bottom of the downtrend
            if l < trough:
                trough = l
            # Trigger candidate when intraday high exceeds 20% above trough
            if h >= trough * (1 + MRH_MIN_RISE_PCT):
                candidate_close = c
                candidate_date = d
                candidate_idx = i
        else:
            # Track whichever day has the highest intraday high as the peak
            if h > highs[candidate_idx]:
                candidate_close = c
                candidate_date = d
                candidate_idx = i
            elif l < highs[candidate_idx] * (1 - MRH_MIN_RISE_PCT):
                # 20% drop from the peak candidate — new trough created, cycle confirmed
                mrh_price = float(highs[candidate_idx])
                mrh_date = candidate_date
                trough = l  # reset trough to this new low
                candidate_close = None
                candidate_date = None
                candidate_idx = None

    # If a candidate is still active at the end of history (stock hasn't pulled
    # back yet), it IS the current MRH — no pullback confirmation required.
    if candidate_close is not None:
        return float(highs[candidate_idx]), candidate_date

    return mrh_price, mrh_date


# ---------------------------------------------------------------------------
# Signal status
# ---------------------------------------------------------------------------

def date_of_high(price_df, high: float):
    """The last day the price stood at a given high, or None if it is not in the history."""
    days = price_df.index[(price_df["High"] - high).abs() <= high * 0.002]
    return days[-1] if len(days) else None


def compute_signal_status(mrh_price: Optional[float], current_price: float,
                           calculator_pct: int) -> dict:
    """
    Determine where in the VAX signal cycle the stock currently sits.

    Status values:
    - 'no_mrh'      : No qualified Most Recent High found yet
    - 'watching'    : MRH confirmed; price hasn't dropped 20% yet
    - 'entry_zone'  : Price dropped ≥20% from MRH (first entry points reachable)
                      but not yet past the "ready" threshold (>50% of calc %)
    - 'approaching' : Within APPROACHING_BUFFER of the ready threshold
    - 'ready'       : Price dropped >50% of calculator % from MRH
    """
    if mrh_price is None or mrh_price == 0:
        return {"status": "no_mrh", "drop_pct": None, "ready_threshold": None}

    drop_pct = (mrh_price - current_price) / mrh_price  # positive = dropped
    ready_threshold = (calculator_pct / 100.0) / 2.0    # half of calculator depth

    if drop_pct < MRH_MIN_DROP_FOR_ENTRY:
        status = "watching"
    elif drop_pct >= ready_threshold:
        status = "ready"
    elif drop_pct >= ready_threshold * (1 - APPROACHING_BUFFER):
        status = "approaching"
    else:
        status = "entry_zone"

    return {
        "status": status,
        "drop_pct": drop_pct,
        "ready_threshold": ready_threshold,
    }


# ---------------------------------------------------------------------------
# Calculator: entry points, allocations, exit targets
# ---------------------------------------------------------------------------

def step_reached(price: float, mrh_price: float, levels) -> Optional[float]:
    """
    The deepest entry level a price has fully passed, or None if it is above them all.

    Never the nearest: 26% below the high is past -20% but has not reached -30%.
    Compared in whole cents, so a fill at the displayed step price counts as reaching it.
    """
    passed = [lv for lv in levels if round(price, 2) <= round(mrh_price * (1 + lv), 2)]
    return min(passed, default=None)


def steps_bought(deepest_reached, levels) -> list:
    """
    Every level covered by buys that reached the given levels (None = reached none).

    A buy made below several levels takes the money of each one it has passed, so
    the shallower levels are done too.
    """
    reached = [lv for lv in deepest_reached if lv is not None]
    return [lv for lv in levels if reached and lv >= min(reached)]


def build_calculator(symbol: str, mrh_price: float, calculator_pct: int,
                     total_gbp: float, fx_rate: float,
                     filled_entries: List[float] = None) -> dict:
    """
    Build the full entry plan for a stock.

    Args:
        mrh_price: The Most Recent High price (USD)
        calculator_pct: 40, 50, 70, 80, or 90
        total_gbp: Total GBP allocation for this stock
        fx_rate: Current GBP/USD exchange rate
        filled_entries: List of entry_level values already executed (e.g. [-0.20, -0.30])

    Returns dict with:
        entries: list of entry dicts
        total_allocated: sum of GBP allocated
    """
    calc = CALCULATORS.get(calculator_pct)
    if calc is None:
        raise ValueError(f"Unknown calculator_pct {calculator_pct!r}; valid: {sorted(CALCULATORS)}")
    entries_pcts = calc["entries"]
    first_pct = calc["first_pct"]
    filled = set(filled_entries or [])

    entries = []
    alloc = first_pct
    for level in entries_pcts:
        entry_price_usd = mrh_price * (1 + level)  # level is negative e.g. -0.20
        alloc_gbp = total_gbp * alloc
        alloc_usd = alloc_gbp * fx_rate
        shares = alloc_usd / entry_price_usd if entry_price_usd > 0 else 0

        entries.append({
            "level": level,                   # e.g. -0.20
            "level_pct": f"{abs(level)*100:.0f}%",  # e.g. "20%"
            "entry_price_usd": round(entry_price_usd, 2),
            "alloc_pct": round(alloc * 100, 2),
            "alloc_gbp": round(alloc_gbp, 2),
            "alloc_usd": round(alloc_usd, 2),
            "shares": round(shares, 2),
            "filled": level in filled,
        })
        alloc *= RATIO

    return {
        "calculator_pct": calculator_pct,
        "mrh_price": mrh_price,
        "total_gbp": total_gbp,
        "fx_rate": fx_rate,
        "entries": entries,
        "ready_threshold_pct": calculator_pct / 2,
        "ready_price_usd": round(mrh_price * (1 - calculator_pct / 200.0), 2),
    }


def _dca_cost_basis_ratio(calculator_pct: int) -> float:
    """
    Compute the DCA cost basis as a fraction of MRH for a given calculator.
    Uses the full entry plan (all levels filled) with the standard 1.25× ratio.
    """
    calc = CALCULATORS.get(calculator_pct)
    if calc is None:
        raise ValueError(f"Unknown calculator_pct {calculator_pct!r}; valid: {sorted(CALCULATORS)}")
    alloc = calc["first_pct"]
    total_dollars = 0.0
    total_shares_per_mrh = 0.0
    for level in calc["entries"]:
        price_ratio = 1.0 + level  # e.g. 0.90 for -10%
        total_dollars += alloc
        total_shares_per_mrh += alloc / price_ratio
        alloc *= RATIO
    return total_dollars / total_shares_per_mrh  # fraction of MRH


def compute_cycle_timing(prices: pd.Series, calculator_pct: int) -> dict:
    """
    Analyse completed historical peak→trough→recovery cycles to estimate:
      - days_to_trough:    days from MRH-equivalent peak to the cycle low
      - days_to_breakeven: days from trough back to DCA cost basis
      - days_to_profit20:  days from trough to DCA cost basis × 1.20

    Uses the same peak/trough detection as find_historical_troughs (≥20% drops).
    For each cycle, the DCA cost basis assumes ALL entries get filled.
    Cycles where recovery hasn't happened yet are excluded from the average.
    """
    troughs = find_historical_troughs(prices)
    if not troughs:
        return {"cycles": [], "num_cycles": 0, "cost_basis_pct": None,
                "avg_days_to_trough": None, "avg_days_to_breakeven": None,
                "avg_days_to_profit20": None}

    cost_ratio = _dca_cost_basis_ratio(calculator_pct)
    profit20_ratio = cost_ratio * 1.20

    completed_cycles = []
    for t in troughs:
        mrh_price   = t["peak_price"]
        mrh_date    = t["peak_date"]
        trough_price = t["trough_price"]
        trough_date  = t["trough_date"]

        days_to_trough = (trough_date - mrh_date).days

        breakeven_price = mrh_price * cost_ratio
        profit20_price  = mrh_price * profit20_ratio

        # Scan prices after the trough for recovery milestones
        after_trough = prices[prices.index > trough_date]
        days_to_breakeven = None
        days_to_profit20  = None
        for date, price in after_trough.items():
            if days_to_breakeven is None and price >= breakeven_price:
                days_to_breakeven = (date - trough_date).days
            if days_to_profit20 is None and price >= profit20_price:
                days_to_profit20 = (date - trough_date).days
                break

        completed_cycles.append({
            "mrh_price":          round(float(mrh_price), 2),
            "mrh_date":           mrh_date,
            "trough_price":       round(float(trough_price), 2),
            "trough_date":        trough_date,
            "drop_pct":           round(float(t["drop_pct"]) * 100, 1),
            "days_to_trough":     days_to_trough,
            "breakeven_price":    round(float(breakeven_price), 2),
            "profit20_price":     round(float(profit20_price), 2),
            "days_to_breakeven":  days_to_breakeven,
            "days_to_profit20":   days_to_profit20,
        })

    to_trough = [c["days_to_trough"] for c in completed_cycles if c["days_to_trough"] is not None]
    to_be     = [c["days_to_breakeven"] for c in completed_cycles if c["days_to_breakeven"] is not None]
    to_p20    = [c["days_to_profit20"] for c in completed_cycles if c["days_to_profit20"] is not None]

    return {
        "cycles":               completed_cycles,
        "num_cycles":           len(completed_cycles),
        "cost_basis_pct":       round(cost_ratio * 100, 1),
        "profit20_pct":         round(profit20_ratio * 100, 1),
        "avg_days_to_trough":   int(np.mean(to_trough)) if to_trough else None,
        "avg_days_to_breakeven": int(np.mean(to_be))    if to_be     else None,
        "avg_days_to_profit20":  int(np.mean(to_p20))   if to_p20    else None,
    }


def compute_position_summary(positions: List[dict]) -> dict:
    """
    Given a list of filled position entries, compute:
    - Average share price
    - Total shares, invested GBP/USD
    - Exit targets (+2%, +5%, +10%, +15%, +20% from avg)
    """
    if not positions:
        return {}

    total_shares = sum(p["shares_bought"] for p in positions)
    total_gbp = sum(p["amount_gbp"] for p in positions)
    total_usd = sum(p["amount_usd"] for p in positions)
    avg_price_usd = total_usd / total_shares if total_shares > 0 else 0

    exit_targets = []
    for pct in [0.02, 0.05, 0.10, 0.15, 0.20]:
        exit_targets.append({
            "pct": pct,
            "label": f"+{int(pct*100)}%",
            "price_usd": round(avg_price_usd * (1 + pct), 2),
        })

    return {
        "total_shares": round(total_shares, 4),
        "total_gbp_invested": round(total_gbp, 2),
        "total_usd_invested": round(total_usd, 2),
        "avg_price_usd": round(avg_price_usd, 4),
        "exit_targets": exit_targets,
        "num_entries_filled": len(positions),
    }
