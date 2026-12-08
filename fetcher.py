"""
Data fetching: NASDAQ stock list, fundamental data, price history, FX rates.
"""
import re
import time
import logging
from typing import Optional, List, Tuple
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime

# Simple in-process caches keyed by symbol
_price_history_cache: dict = {}   # symbol -> (timestamp, Series)
_news_cache: dict = {}            # symbol -> (timestamp, list)
_PRICE_HISTORY_TTL = 3600        # 1 hour
_NEWS_TTL = 900                  # 15 minutes
from config import (
    FMP_API_KEY, VAX_MIN_MARKET_CAP, HISTORY_YEARS,
    VAX_MIN_ROE, VAX_MIN_ROI, VAX_MIN_ROA,
    VAX_MIN_EPS_THIS_YEAR, VAX_MIN_EPS_NEXT_YEAR, VAX_MIN_EPS_5YR,
    VAX_MAX_PEG, VAX_MAX_DEBT_EQUITY, VAX_MIN_QUICK_RATIO, VAX_MIN_CURRENT_RATIO,
    VAX_MIN_INSTITUTIONAL, VAX_MAX_INSTITUTIONAL
)

logger = logging.getLogger(__name__)

NASDAQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json"
}


# ---------------------------------------------------------------------------
# NASDAQ stock list
# ---------------------------------------------------------------------------

def fetch_symbols_fmp() -> List[str]:
    """Get NASDAQ + NYSE stocks >$1B market cap via FMP screener."""
    syms: List[str] = []
    for exchange in ("NASDAQ", "NYSE", "AMEX"):
        url = (
            f"https://financialmodelingprep.com/api/v3/stock-screener"
            f"?marketCapMoreThan=1000000000&exchange={exchange}&limit=3000&apikey={FMP_API_KEY}"
        )
        try:
            r = requests.get(url, timeout=15)
            r.raise_for_status()
            data = r.json()
            batch = [item["symbol"] for item in data if item.get("symbol")]
            logger.info(f"FMP {exchange}: {len(batch)} symbols")
            syms.extend(batch)
        except Exception as e:
            logger.warning(f"FMP {exchange} fetch failed: {e}")
    # deduplicate preserving order
    seen: set = set()
    result = []
    for s in syms:
        if s not in seen:
            seen.add(s)
            result.append(s)
    return result


def fetch_symbols_free() -> List[str]:
    """
    Get all NASDAQ + NYSE symbols from NASDAQ's public API, filter by market cap.
    Used when no FMP key is set.
    """
    symbols: List[str] = []
    for exchange in ("nasdaq", "nyse", "amex"):
        url = (
            f"https://api.nasdaq.com/api/screener/stocks"
            f"?tableonly=true&limit=5000&offset=0&exchange={exchange}"
        )
        try:
            r = requests.get(url, headers=NASDAQ_HEADERS, timeout=20)
            r.raise_for_status()
            rows = r.json().get("data", {}).get("table", {}).get("rows") or []
            batch = []
            for row in rows:
                sym = (row.get("symbol") or "").strip().upper()
                if not sym or "/" in sym or "^" in sym:
                    continue
                mc_str = (row.get("marketCap") or "").replace("$", "").replace(",", "").strip()
                mc_usd = _parse_market_cap_str(mc_str)
                if mc_usd and mc_usd >= VAX_MIN_MARKET_CAP:
                    batch.append(sym)
            logger.info(f"NASDAQ API {exchange.upper()}: {len(batch)} symbols with market cap >$1B")
            symbols.extend(batch)
        except Exception as e:
            logger.error(f"NASDAQ API {exchange} fetch failed: {e}")
    # deduplicate
    seen: set = set()
    result = []
    for s in symbols:
        if s not in seen:
            seen.add(s)
            result.append(s)
    return result


def _parse_market_cap_str(s: str) -> Optional[float]:
    """Parse '$1.5B', '300M', '2T' etc. into a float USD value."""
    if not s:
        return None
    s = s.replace("$", "").replace(",", "").strip()
    multipliers = {"T": 1e12, "B": 1e9, "M": 1e6, "K": 1e3}
    for suffix, mult in multipliers.items():
        if s.upper().endswith(suffix):
            try:
                return float(s[:-1]) * mult
            except ValueError:
                return None
    try:
        return float(s)
    except ValueError:
        return None


def get_nasdaq_symbols() -> List[str]:
    """Return NASDAQ + NYSE + AMEX symbols above the market cap threshold."""
    if FMP_API_KEY:
        try:
            syms = fetch_symbols_fmp()
            if syms:
                logger.info(f"FMP returned {len(syms)} symbols total")
                return syms
        except Exception as e:
            logger.warning(f"FMP fetch failed ({e}), falling back to NASDAQ API")
    return fetch_symbols_free()


# ---------------------------------------------------------------------------
# Fundamental data (via yfinance)
# ---------------------------------------------------------------------------

def _fetch_fmp_key_metrics(symbol: str) -> dict:
    """Fetch key metrics from FMP as a fallback for fields yfinance misses.

    Returns a dict with keys: peg_ratio, roic, debt_equity.
    Any field that FMP also can't supply stays None.
    """
    if not FMP_API_KEY:
        return {}
    try:
        url = (f"https://financialmodelingprep.com/api/v3/key-metrics/{symbol}"
               f"?limit=1&apikey={FMP_API_KEY}")
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        data = r.json()
        if not data or not isinstance(data, list):
            return {}
        m = data[0]
        result = {}
        # PEG ratio
        result["peg_ratio"] = _safe(m.get("priceEarningsToGrowthRatio") or m.get("pegRatio"))
        # ROIC (Return on Invested Capital) — Finviz calls this "Return on Invested Capital"
        roic = _safe(m.get("roic"))
        result["roic"] = roic  # already a decimal (e.g. 0.15 = 15%)
        # Debt/Equity from FMP is already a plain ratio
        result["debt_equity"] = _safe(m.get("debtToEquity"))
        return result
    except Exception as e:
        logger.debug(f"{symbol}: FMP key-metrics fallback failed: {e}")
        return {}


def _parse_finviz_pct(val: Optional[str]) -> Optional[float]:
    """Convert Finviz percentage string like '20.37%' to decimal 0.2037."""
    if not val or val in ('-', 'N/A', ''):
        return None
    try:
        return float(val.replace('%', '').replace(',', '').strip()) / 100.0
    except (ValueError, AttributeError):
        return None


def _parse_finviz_num(val: Optional[str]) -> Optional[float]:
    """Convert Finviz number like '1.58' or '35.92B' to float."""
    if not val or val in ('-', 'N/A', ''):
        return None
    try:
        v = val.strip().replace(',', '')
        multipliers = {'T': 1e12, 'B': 1e9, 'M': 1e6, 'K': 1e3}
        if v[-1] in multipliers:
            return float(v[:-1]) * multipliers[v[-1]]
        return float(v)
    except (ValueError, AttributeError):
        return None


def _fetch_finviz(symbol: str) -> dict:
    """Fetch fundamental metrics from Finviz quote page. Returns {} on failure."""
    try:
        from finvizfinance.quote import finvizfinance
        stock = finvizfinance(symbol)
        table = stock.soup.find_all('table')[0]
        text = table.get_text(separator='|')
        pairs = re.findall(
            r'([A-Za-z][A-Za-z0-9 /.()\-]+)\|+(-?[\d,.]+%?[BTKM]?|-|Yes|No|[A-Za-z]+)\|',
            text
        )
        raw = {k.strip(): v.strip() for k, v in pairs if len(k.strip()) < 25}

        # Also grab company name and sector from fundament
        fundament = stock.ticker_fundament()

        result = {
            "name":             fundament.get("Company") or symbol,
            "sector":           fundament.get("Sector") or None,
            "market_cap_usd":   _parse_finviz_num(raw.get("Market Cap")),
            "roe":              _parse_finviz_pct(raw.get("ROE")),
            "roa":              _parse_finviz_pct(raw.get("ROA")),
            # Finviz quote page shows ROIC; screener 'ROI' maps to ROIC
            "roi":              _parse_finviz_pct(raw.get("ROIC")),
            "eps_growth_ttm":   _parse_finviz_pct(raw.get("EPS this Y")),
            "eps_next_yr_pct":  _parse_finviz_pct(raw.get("EPS next Y")),
            "eps_5yr_pct":      _parse_finviz_pct(raw.get("EPS next 5Y")),
            "peg_ratio":        _parse_finviz_num(raw.get("PEG")),
            "debt_equity":      _parse_finviz_num(raw.get("Debt/Eq")),
            "quick_ratio":      _parse_finviz_num(raw.get("Quick Ratio")),
            "current_ratio":    _parse_finviz_num(raw.get("Current Ratio")),
            "institutional_pct": _parse_finviz_pct(raw.get("Inst Own")),
        }
        logger.debug(f"{symbol}: Finviz fetch OK — ROE={result['roe']}, ROA={result['roa']}, PEG={result['peg_ratio']}")
        return result
    except Exception as e:
        logger.warning(f"{symbol}: Finviz fetch failed: {e}")
        return {}


def fetch_fundamentals(symbol: str) -> dict:
    """
    Fetch VAX fundamental metrics for a single ticker.
    Returns dict with all metrics (None where unavailable).
    Core fundamentals (ROE/ROA/ROIC/EPS/PEG/D-E/Inst) come from Finviz;
    company profile and analyst data come from yfinance.
    FMP fills gaps for PEG (when forward data unavailable) and ROIC.
    """
    # ── Primary: Finviz (ROE, ROA, ROIC, EPS, PEG, D/E, Inst Own, Market Cap) ─
    fvz = _fetch_finviz(symbol)

    roe  = fvz.get("roe")
    roa  = fvz.get("roa")
    roi  = fvz.get("roi")
    peg  = fvz.get("peg_ratio")
    debt_equity     = fvz.get("debt_equity")
    quick_ratio     = fvz.get("quick_ratio")
    current_ratio   = fvz.get("current_ratio")
    inst            = fvz.get("institutional_pct")
    mktcap          = fvz.get("market_cap_usd")
    eps_ttm         = fvz.get("eps_growth_ttm")
    eps_next_yr     = fvz.get("eps_next_yr_pct")
    eps_5yr         = fvz.get("eps_5yr_pct")
    name            = fvz.get("name") or symbol
    sector          = fvz.get("sector") or ""

    # ── yfinance: company profile + analyst data (not on Finviz quote page) ─
    try:
        t = yf.Ticker(symbol)
        info = t.info or {}
    except Exception as e:
        logger.warning(f"{symbol}: yfinance info failed: {e}")
        info = {}
        t = None

    # Fill in anything Finviz didn't return
    if roe is None:      roe  = _safe(info.get("returnOnEquity"))
    if roa is None:      roa  = _safe(info.get("returnOnAssets"))
    if inst is None:     inst = _safe(info.get("heldPercentInstitutions"))
    if mktcap is None:   mktcap = _safe(info.get("marketCap"))
    if not name or name == symbol:
        name = info.get("longName") or info.get("shortName") or symbol
    if not sector:
        sector = info.get("sector", "")
    if roi is None and t is not None:
        roi = _calc_roi(t)
    if debt_equity is None:
        de_raw = _safe(info.get("debtToEquity"))
        debt_equity = de_raw / 100.0 if de_raw is not None else None
    if eps_ttm is None or eps_next_yr is None:
        eps_current_yr_est = _safe(info.get("epsCurrentYear"))
        _ttm, _next, _5yr = _fetch_eps_growth(t, eps_current_yr_est) if t else (None, None, None)
        if eps_ttm is None:     eps_ttm     = _ttm
        if eps_next_yr is None: eps_next_yr = _next
        if eps_5yr is None:     eps_5yr     = _5yr
    if peg is None:
        peg = _safe(info.get("pegRatio"))

    # Company profile
    description = info.get("longBusinessSummary") or None
    industry    = info.get("industry") or None
    website     = info.get("website") or None
    employees   = info.get("fullTimeEmployees") or None

    first_trade_year = None
    ftd_ms = info.get("firstTradeDateMilliseconds")
    if ftd_ms:
        try:
            first_trade_year = datetime.utcfromtimestamp(int(ftd_ms) / 1000).year
        except Exception:
            pass

    # Analyst consensus
    analyst_consensus   = info.get("recommendationKey") or None
    analyst_mean_score  = _safe(info.get("recommendationMean"))
    analyst_count       = info.get("numberOfAnalystOpinions") or None
    analyst_target_mean = _safe(info.get("targetMeanPrice"))
    analyst_target_high = _safe(info.get("targetHighPrice"))
    analyst_target_low  = _safe(info.get("targetLowPrice"))

    analyst_strong_buy = analyst_buy = analyst_hold = analyst_sell = analyst_strong_sell = None
    try:
        if t is not None:
            recs = t.recommendations
            if recs is not None and not recs.empty:
                current = recs[recs["period"] == "0m"]
                if current.empty:
                    current = recs.iloc[[0]]
                row = current.iloc[0]
                analyst_strong_buy  = int(row.get("strongBuy",  0))
                analyst_buy         = int(row.get("buy",         0))
                analyst_hold        = int(row.get("hold",        0))
                analyst_sell        = int(row.get("sell",        0))
                analyst_strong_sell = int(row.get("strongSell",  0))
                breakdown_total = analyst_strong_buy + analyst_buy + analyst_hold + analyst_sell + analyst_strong_sell
                if breakdown_total > 0:
                    analyst_count = breakdown_total
    except Exception as e:
        logger.debug(f"Analyst recommendations fetch failed: {e}")

    return {
        "name": name,
        "sector": sector,
        "industry": industry,
        "description": description,
        "website": website,
        "employees": employees,
        "market_cap_usd": mktcap,
        "roe": roe,
        "roi": roi,
        "roa": roa,
        "eps_growth_ttm": eps_ttm,
        "eps_next_yr_pct": eps_next_yr,
        "eps_5yr_pct": eps_5yr,
        "peg_ratio": peg,
        "debt_equity": debt_equity,
        "quick_ratio": quick_ratio,
        "current_ratio": current_ratio,
        "institutional_pct": inst,
        "last_fundamental_check": datetime.utcnow().isoformat(),
        "analyst_consensus":   analyst_consensus,
        "analyst_mean_score":  analyst_mean_score,
        "analyst_count":       analyst_count,
        "analyst_target_mean": analyst_target_mean,
        "analyst_target_high": analyst_target_high,
        "analyst_target_low":  analyst_target_low,
        "analyst_strong_buy":  analyst_strong_buy,
        "analyst_buy":         analyst_buy,
        "analyst_hold":        analyst_hold,
        "analyst_sell":        analyst_sell,
        "analyst_strong_sell": analyst_strong_sell,
        "first_trade_year":    first_trade_year,
    }


def _safe(val):
    if val is None:
        return None
    try:
        f = float(val)
        return None if (f != f) else f  # NaN check
    except (TypeError, ValueError):
        return None


def _calc_roi(ticker) -> Optional[float]:
    """ROI = Net Income / (Total Equity + Long Term Debt)"""
    try:
        inc = ticker.income_stmt
        bal = ticker.balance_sheet
        if inc is None or inc.empty or bal is None or bal.empty:
            return None

        net_income = None
        for label in ["Net Income", "NetIncome", "Net Income Common Stockholders"]:
            if label in inc.index:
                col = inc.columns[0]
                val = _safe(inc.loc[label, col])
                if val is not None:
                    net_income = val
                    break

        equity = None
        for label in ["Stockholders Equity", "Total Stockholders Equity", "Common Stock Equity"]:
            if label in bal.index:
                col = bal.columns[0]
                val = _safe(bal.loc[label, col])
                if val is not None:
                    equity = val
                    break

        lt_debt = 0.0
        for label in ["Long Term Debt", "LongTermDebt"]:
            if label in bal.index:
                col = bal.columns[0]
                val = _safe(bal.loc[label, col])
                if val is not None:
                    lt_debt = val
                    break

        if net_income is not None and equity is not None and (equity + lt_debt) != 0:
            return net_income / (equity + lt_debt)
    except Exception as e:
        logger.debug(f"ROI calculation failed: {e}")
    return None


def _fetch_eps_growth(ticker, eps_current_yr_est: Optional[float] = None) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """Return (eps_this_yr, eps_next_yr, eps_5yr).

    EPS This Year: current-FY consensus EPS estimate vs most recent completed
    FY actual EPS (Net Income / shares). Matches Finviz 'EPS This Y'.
    Falls back to growth_estimates['0y'] if data is unavailable.

    EPS Next Year / 5yr: analyst consensus from growth_estimates.
    """
    eps_this, eps_next, eps_5yr = None, None, None

    # ── EPS This Year: epsCurrentYear estimate vs prior actual EPS ──────────
    if eps_current_yr_est is not None:
        try:
            inc = ticker.income_stmt
            bal = ticker.balance_sheet
            if inc is not None and not inc.empty:
                prior_eps = None

                # Try direct per-share EPS row
                for label in ["Diluted EPS", "Basic EPS", "EPS"]:
                    if label in inc.index:
                        prior_eps = _safe(inc.loc[label].iloc[0])
                        break

                # Fallback: Net Income ÷ shares outstanding
                if prior_eps is None and bal is not None and not bal.empty:
                    ni = None
                    for label in ["Net Income", "Net Income Common Stockholders",
                                   "Diluted NI Availto Com Stockholders"]:
                        if label in inc.index:
                            ni = _safe(inc.loc[label].iloc[0])
                            break
                    shares = None
                    for label in ["Ordinary Shares Number", "Share Issued"]:
                        if label in bal.index:
                            shares = _safe(bal.loc[label].iloc[0])
                            break
                    if ni and shares:
                        prior_eps = ni / shares

                if prior_eps and prior_eps != 0:
                    eps_this = (eps_current_yr_est - prior_eps) / abs(prior_eps)
                    logger.debug(
                        f"EPS YR (est vs actual): {eps_current_yr_est:.2f} vs {prior_eps:.2f} = {eps_this:.2%}"
                    )
        except Exception as e:
            logger.debug(f"EPS YR est-vs-actual calc failed: {e}")

    # ── EPS Next Year, 5yr, and fallback EPS This Year from growth estimates ─
    try:
        ge = ticker.growth_estimates
        if ge is not None and not ge.empty:
            def _row_val(key: str) -> Optional[float]:
                if key not in ge.index:
                    return None
                row = ge.loc[key]
                if hasattr(row, "get"):
                    val = row.get("stockTrend")
                elif hasattr(row, "iloc"):
                    val = row.iloc[0]
                else:
                    val = row
                return _safe(val)

            if eps_this is None:
                eps_this = _row_val("0y")
            eps_next = _row_val("+1y")
            for ltg_key in ["LTG", "+5y", "5y"]:
                eps_5yr = _row_val(ltg_key)
                if eps_5yr is not None:
                    break
    except Exception as e:
        logger.debug(f"EPS growth estimates fetch failed: {e}")

    return eps_this, eps_next, eps_5yr


def _empty_fundamentals(symbol: str) -> dict:
    return {
        "name": symbol, "sector": None, "market_cap_usd": None,
        "roe": None, "roi": None, "roa": None,
        "eps_growth_ttm": None, "eps_next_yr_pct": None, "eps_5yr_pct": None,
        "peg_ratio": None, "debt_equity": None, "quick_ratio": None, "current_ratio": None, "institutional_pct": None,
        "last_fundamental_check": datetime.utcnow().isoformat(),
    }


def apply_vax_filter(data: dict) -> Tuple[bool, List[str]]:
    """
    Apply VAX fundamental criteria. Returns (passes, list_of_fail_reasons).

    Hard-fail rules (N/A = fail):
      ROE, ROI, ROA, EPS This Year, EPS Next Year, D/E, Institutional %

    Soft-fail rules (N/A = skip, don't penalise):
      PEG  — tried yfinance then FMP; if both return nothing, we skip rather
             than reject a stock purely on a data gap.
      EPS 5yr — forward analyst estimates are often missing; skip when absent.
    """
    fails = []

    def check(val, label, threshold, direction="min", is_ratio=False, skip_if_none=False):
        if val is None:
            if not skip_if_none:
                fails.append(f"{label}: N/A")
            return
        if is_ratio:
            display = f"{val:.2f}"
            thr_display = f"{threshold:.2f}"
            if direction == "min" and val < threshold:
                fails.append(f"{label}: {display} (need >{thr_display})")
            elif direction == "max" and val > threshold:
                fails.append(f"{label}: {display} (need <{thr_display})")
        else:
            pct = round(val * 100, 1)
            if direction == "min" and val < threshold:
                fails.append(f"{label}: {pct:.1f}% (need >{threshold*100:.0f}%)")
            elif direction == "max" and val > threshold:
                fails.append(f"{label}: {pct:.1f}% (need <{threshold*100:.0f}%)")

    def check_range(val, label, lo, hi):
        if val is None:
            fails.append(f"{label}: N/A")
            return
        pct = round(val * 100, 1)
        if val < lo or val > hi:
            fails.append(f"{label}: {pct:.1f}% (need {lo*100:.0f}%-{hi*100:.0f}%)")

    mc = data.get("market_cap_usd")
    if mc is None or mc < VAX_MIN_MARKET_CAP:
        fails.append(f"Market Cap: {mc} (need >$1B)")

    check(data.get("roe"), "ROE", VAX_MIN_ROE)
    check(data.get("roi"), "ROI", VAX_MIN_ROI)
    check(data.get("roa"), "ROA", VAX_MIN_ROA)
    check(data.get("eps_growth_ttm"), "EPS This Year", VAX_MIN_EPS_THIS_YEAR)
    # EPS Next Year, 5yr, and PEG: skip when no data — forward estimates are often
    # missing or unreliable; Finviz itself doesn't filter on EPS Next Year.
    check(data.get("eps_next_yr_pct"), "EPS Next Year", VAX_MIN_EPS_NEXT_YEAR, skip_if_none=True)
    check(data.get("eps_5yr_pct"), "EPS 5yr", VAX_MIN_EPS_5YR, skip_if_none=True)
    check(data.get("peg_ratio"), "PEG", VAX_MAX_PEG, direction="max",
          is_ratio=True, skip_if_none=True)
    check(data.get("debt_equity"), "D/E", VAX_MAX_DEBT_EQUITY, direction="max", is_ratio=True)
    check(data.get("quick_ratio"), "Quick Ratio", VAX_MIN_QUICK_RATIO, is_ratio=True)
    check(data.get("current_ratio"), "Current Ratio", VAX_MIN_CURRENT_RATIO, is_ratio=True)
    check_range(data.get("institutional_pct"), "Institutional %",
                VAX_MIN_INSTITUTIONAL, VAX_MAX_INSTITUTIONAL)

    return len(fails) == 0, fails


def passes_for_watch(data: dict) -> bool:
    """
    Returns True if stock belongs in the Watch table:
    - Hard requirements pass: market cap, D/E, QR, CR, Institutional %
    - PEG < 2.0 (skipped if None)
    - At most 2 of the 6 growth criteria fail (ROE/ROI/ROA/EPS This Y/EPS Next Y/EPS 5yr)
    - Has at least 1 failure (not already in the main passing table)
    """
    mc = data.get("market_cap_usd")
    if mc is None or mc < VAX_MIN_MARKET_CAP:
        return False

    qr = data.get("quick_ratio")
    cr = data.get("current_ratio")
    de = data.get("debt_equity")
    inst = data.get("institutional_pct")

    if qr is not None and qr < VAX_MIN_QUICK_RATIO:
        return False
    if cr is not None and cr < VAX_MIN_CURRENT_RATIO:
        return False
    if de is not None and de > VAX_MAX_DEBT_EQUITY:
        return False
    if inst is not None and (inst < VAX_MIN_INSTITUTIONAL or inst > VAX_MAX_INSTITUTIONAL):
        return False

    peg = data.get("peg_ratio")
    if peg is not None and peg >= 2.0:
        return False

    growth_checks = [
        (data.get("roe"),           VAX_MIN_ROE),
        (data.get("roi"),           VAX_MIN_ROI),
        (data.get("roa"),           VAX_MIN_ROA),
        (data.get("eps_growth_ttm"),  VAX_MIN_EPS_THIS_YEAR),
        (data.get("eps_next_yr_pct"), VAX_MIN_EPS_NEXT_YEAR),
        (data.get("eps_5yr_pct"),     VAX_MIN_EPS_5YR),
    ]
    failures = sum(1 for val, thr in growth_checks if val is not None and val < thr)

    if failures > 2:
        return False

    # Must have at least 1 failure — otherwise the stock passes everything
    # and would already appear in the main table
    peg_failing = peg is not None and peg >= VAX_MAX_PEG
    return failures > 0 or peg_failing


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------

def fetch_news(symbol: str, limit: int = 6) -> list:
    """
    Fetch recent news articles via Yahoo Finance RSS feed (cached 15 min).
    Returns list of dicts: {title, url, source, published_date}.
    Falls back to empty list on any error.
    """
    cached = _news_cache.get(symbol)
    if cached and (time.time() - cached[0]) < _NEWS_TTL:
        return cached[1]
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    try:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={symbol}&region=US&lang=en-US"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        if r.status_code != 200:
            return []
        root = ET.fromstring(r.text)
        articles = []
        for item in root.findall(".//item")[:limit]:
            title   = item.findtext("title", "").strip()
            link    = item.findtext("link", "").strip()
            pubdate = item.findtext("pubDate", "").strip()
            source  = item.findtext("source", "").strip()
            if not title or not link:
                continue
            try:
                pub_dt = parsedate_to_datetime(pubdate)
                pub_str = pub_dt.strftime("%b %d, %Y")
            except Exception:
                pub_str = pubdate[:16]
            articles.append({"title": title, "url": link,
                              "source": source, "published": pub_str})
        _news_cache[symbol] = (time.time(), articles)
        return articles
    except Exception as e:
        logger.debug(f"{symbol}: news fetch failed: {e}")
        return []


# ---------------------------------------------------------------------------
# Price history
# ---------------------------------------------------------------------------

def fetch_price_history(symbol: str, years: int = HISTORY_YEARS) -> Optional[pd.DataFrame]:
    """
    Return daily OHLCV history as a DataFrame with at least Close and High columns,
    indexed by date. Cached for 1 hour.

    Callers that only need closes should use df["Close"]; callers that need
    the intraday high for MRH detection should use df["High"].
    """
    cached = _price_history_cache.get(symbol)
    if cached and (time.time() - cached[0]) < _PRICE_HISTORY_TTL:
        return cached[1]
    try:
        t = yf.Ticker(symbol)
        # auto_adjust=False returns actual market prices matching TradingView/broker quotes
        hist = t.history(period=f"{years}y", auto_adjust=False)
        if hist is None or hist.empty:
            return None
        df = hist[["Close", "High", "Low", "Volume"]].dropna(subset=["Close"])
        _price_history_cache[symbol] = (time.time(), df)
        return df
    except Exception as e:
        logger.warning(f"{symbol}: price history failed: {e}")
        return None


def fetch_current_price(symbol: str) -> Optional[float]:
    try:
        t = yf.Ticker(symbol)
        info = t.info or {}
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        return _safe(price)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# FX rate GBP/USD
# ---------------------------------------------------------------------------

_fx_cache: dict = {}

def get_gbp_usd() -> float:
    """Return current GBP/USD exchange rate (cached for 1 hour)."""
    cache_key = datetime.utcnow().strftime("%Y-%m-%d-%H")
    if cache_key in _fx_cache:
        return _fx_cache[cache_key]
    try:
        r = requests.get("https://open.er-api.com/v6/latest/GBP", timeout=10)
        rate = r.json()["rates"]["USD"]
        _fx_cache.clear()
        _fx_cache[cache_key] = rate
        _fx_cache["last"] = rate  # update last-known for fallback
        return rate
    except Exception as e:
        fallback = _fx_cache.get("last", 1.27)
        logger.warning(
            f"FX rate fetch failed ({e}); using {'last cached' if 'last' in _fx_cache else 'hardcoded'} "
            f"fallback GBP/USD={fallback:.4f} — share counts and GBP amounts may be wrong"
        )
        return fallback
