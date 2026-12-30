"""
Background jobs: fundamental scan, price monitoring, alert triggering.
"""
import logging
import threading
import time
from datetime import datetime, timezone
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

import database as db
import fetcher
import analysis
import alerts
import insights
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")

_scheduler = None
_fundamental_scan_lock = threading.Lock()
_price_scan_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Fundamental scan (daily)
# ---------------------------------------------------------------------------

def run_fundamental_scan():
    if not _fundamental_scan_lock.acquire(blocking=False):
        logger.info("Fundamental scan already running — skipping duplicate")
        return
    try:
        _run_fundamental_scan()
    finally:
        _fundamental_scan_lock.release()


def _run_fundamental_scan():
    logger.info("Starting fundamental scan…")
    symbols = fetcher.get_nasdaq_symbols()
    logger.info(f"Scanning {len(symbols)} NASDAQ symbols")

    passing = []
    for i, sym in enumerate(symbols):
        try:
            data = fetcher.fetch_fundamentals(sym)
            passes, fails = fetcher.apply_vax_filter(data)
            data["fundamental_pass"] = 1 if passes else 0
            data["fail_reasons"] = str(fails) if fails else None
            db.upsert_stock(sym, data)
            if passes:
                passing.append(sym)
        except Exception as e:
            logger.warning(f"{sym}: fundamental scan error: {e}")

        # Rate limit: 1 request per second to stay within yfinance limits
        if i % 50 == 0 and i > 0:
            logger.info(f"  Scanned {i}/{len(symbols)}, {len(passing)} passing so far")
        time.sleep(1.0)

    logger.info(f"Fundamental scan complete: {len(passing)}/{len(symbols)} passing")

    # Remove from watchlist any stocks that no longer pass fundamentals
    # (unless actively invested or manually added by the user)
    invested = set(db.get_invested_symbols())
    watchlist = db.get_watchlist()
    for item in watchlist:
        sym = item["symbol"]
        if sym in invested:
            continue  # Keep invested stocks regardless
        if item.get("manually_added"):
            continue  # User explicitly added this — don't auto-remove
        stock = db.get_stock(sym)
        if stock and not stock.get("fundamental_pass"):
            db.remove_from_watchlist(sym)
            logger.info(f"{sym}: removed from watchlist (fundamentals failed)")

    # Add newly passing stocks to watchlist (trigger price analysis)
    for sym in passing:
        item = db.get_watchlist_item(sym)
        if item is None:
            stock = db.get_stock(sym)
            db.upsert_watchlist(sym, {
                "name": stock.get("name", sym),
                "signal_status": "no_mrh",
            })
            # Trigger initial price analysis
            try:
                run_price_analysis_for(sym)
            except Exception as e:
                logger.warning(f"{sym}: initial price analysis failed: {e}")


# ---------------------------------------------------------------------------
# Price analysis (runs frequently during market hours)
# ---------------------------------------------------------------------------

def run_price_analysis_for(symbol: str):
    """Full price analysis for a single symbol: MRH, calculator, signal status."""
    item = db.get_watchlist_item(symbol)
    if item is None:
        return

    price_df = fetcher.fetch_price_history(symbol)
    if price_df is None or len(price_df) < 40:
        # Still stamp last_price_check so scan-progress counts this symbol as done
        db.upsert_watchlist(symbol, {"last_price_check": datetime.utcnow().isoformat()})
        return
    closes = price_df["Close"]

    current_price = fetcher.fetch_current_price(symbol)
    if current_price is None:
        # Fall back to last known close
        current_price = float(closes.iloc[-1])

    # Determine calculator type from historical troughs (uses full OHLCV for intraday accuracy)
    calc_result = analysis.determine_calculator_type(price_df)
    calc_pct = calc_result["calculator_pct"]

    # Find MRH (uses full DataFrame so it can record intraday highs)
    # A stock you hold keeps the high you entered on until it is fully sold
    db.lock_position_highs(symbol, item.get("mrh_price"))
    held_high = db.position_high(symbol)
    if held_high:
        mrh_price, mrh_date = held_high, analysis.date_of_high(price_df, held_high)
    else:
        mrh_price, mrh_date = analysis.find_most_recent_high(price_df)
    mrh_date_str = str(mrh_date.date()) if mrh_date is not None else None

    if calc_pct is None:
        # No historical troughs — cannot size the calculator; record what we know
        logger.info(f"{symbol}: no historical troughs found, skipping signal status")
        db.upsert_watchlist(symbol, {
            "trough_confidence": calc_result["confidence"],
            "num_troughs_found": calc_result["num_troughs"],
            "mrh_price": mrh_price,
            "mrh_date": mrh_date_str,
            "current_price": current_price,
            "signal_status": "no_mrh",
            "last_price_check": datetime.utcnow().isoformat(),
        })
        return

    # Compute signal status
    signal = analysis.compute_signal_status(mrh_price, current_price, calc_pct)

    db.upsert_watchlist(symbol, {
        "calculator_pct": calc_pct,
        "trough_confidence": calc_result["confidence"],
        "num_troughs_found": calc_result["num_troughs"],
        "avg_historical_drop": calc_result["avg_drop"],
        "mrh_price": mrh_price,
        "mrh_date": mrh_date_str,
        "current_price": current_price,
        "current_drop_pct": signal["drop_pct"],
        "signal_status": signal["status"],
        "last_price_check": datetime.utcnow().isoformat(),
    })

    # Trigger alerts if needed
    _check_and_send_alerts(symbol, item.get("name", symbol), signal, item.get("signal_status"),
                           mrh_price, current_price, calc_pct)


def _log_if_done(symbol, alert_type, message, sent):
    # A failed send is left unlogged so the next check tries again
    if sent or not alerts.email_method():
        db.log_alert(symbol, alert_type, message, email_sent=sent)


def _check_and_send_alerts(symbol, name, signal, previous, mrh_price, current_price, calc_pct):
    """Buy signals: only when a stock you don't hold first becomes approaching or ready."""
    status = signal["status"]
    if status not in ("approaching", "ready") or status == previous:
        return
    if symbol in db.get_invested_symbols():
        return  # further buys on a holding are covered by your limit orders
    stock = db.get_stock(symbol)
    if stock and not stock.get("fundamental_pass") and not (db.get_watchlist_item(symbol) or {}).get("manually_added"):
        return  # no longer passes the screener
    # The cooldown stops a price hovering on the line from sending repeats
    if db.alert_already_sent(symbol, status, hours_window=24 * 5):
        return
    drop_pct = signal.get("drop_pct") or 0
    ready_threshold = signal.get("ready_threshold") or 0
    if status == "approaching":
        sent = alerts.send_approaching_alert(
            symbol, name, drop_pct, ready_threshold, mrh_price, current_price)
        message = f"Drop {drop_pct*100:.1f}% approaching {ready_threshold*100:.1f}% threshold"
    else:
        sent = alerts.send_ready_alert(
            symbol, name, drop_pct, ready_threshold, mrh_price, current_price, calc_pct)
        message = f"Drop {drop_pct*100:.1f}% — READY ({calc_pct}% calculator)"
    _log_if_done(symbol, status, message, sent)


def run_exit_alert_check():
    """After a daily close: say when a holding's stop should be set or raised. Once per step."""
    for h in insights.holdings():
        stop, old = h["stop_suggested"], h["stop_order"]
        if not stop or (old and stop <= old * 1.005):
            continue
        sym = h["symbol"]
        alert_type = f"stop_{h['account_id']}_{stop:.2f}"
        if db.alert_already_sent(sym, alert_type, hours_window=24 * 365):
            continue
        name = (db.get_watchlist_item(sym) or {}).get("name", sym)
        sent = alerts.send_stop_alert(sym, name, stop, old, h["price"], h["avg"])
        _log_if_done(sym, alert_type, f"{'Raise' if old else 'Set'} stop to ${stop:.2f}", sent)


def run_order_alert_check():
    """Email as soon as the price reaches one of your buy limit or stop orders. Once per order."""
    prices = {}
    for o in db.get_pending_orders():
        sym, kind, level = o["symbol"], o["order_type"], o["limit_price_usd"]
        if kind not in ("buy", "stop"):
            continue
        if sym not in prices:
            prices[sym] = fetcher.fetch_current_price(sym)
        price = prices[sym]
        if price is None or price > level:
            continue
        alert_type = f"{kind}_order_{o['id']}_{level:.2f}"
        if db.alert_already_sent(sym, alert_type, hours_window=24 * 365):
            continue
        sent = alerts.send_order_alert(sym, kind, o["shares"], level, price)
        label = "Buy limit" if kind == "buy" else "Stop"
        _log_if_done(sym, alert_type, f"{label} ${level:.2f} reached at ${price:.2f}", sent)


def run_fast_price_poll():
    """
    Lightweight poll: fetch current price only and update signal status using
    the MRH already stored in the DB. No price history fetch — runs in seconds.
    Only fires during market hours.
    """
    if not _is_market_hours():
        return
    items = db.get_watchlist()
    for item in items:
        sym = item["symbol"]
        try:
            current_price = fetcher.fetch_current_price(sym)
            if current_price is None:
                continue
            mrh_price = item.get("mrh_price")
            calc_pct  = item.get("calculator_pct")
            if mrh_price and calc_pct:
                signal = analysis.compute_signal_status(mrh_price, current_price, calc_pct)
                db.upsert_watchlist(sym, {
                    "current_price":    current_price,
                    "current_drop_pct": signal["drop_pct"],
                    "signal_status":    signal["status"],
                    "last_price_check": datetime.utcnow().isoformat(),
                })
                _check_and_send_alerts(sym, item.get("name", sym), signal, item.get("signal_status"),
                                       mrh_price, current_price, calc_pct)
            else:
                db.upsert_watchlist(sym, {
                    "current_price":    current_price,
                    "last_price_check": datetime.utcnow().isoformat(),
                })
        except Exception as e:
            logger.debug(f"{sym}: fast price poll error: {e}")
    run_order_alert_check()


def run_watchlist_price_scan():
    """
    Full analysis for all watchlist items: fetches 5yr price history,
    recalculates MRH (intraday high), troughs, calculator type and signal status.
    Runs once daily at market close — expensive but thorough.
    """
    if not _price_scan_lock.acquire(blocking=False):
        logger.info("Price scan already running — skipping duplicate")
        return
    try:
        logger.info("Running full price analysis scan…")
        items = db.get_watchlist()
        for item in items:
            try:
                run_price_analysis_for(item["symbol"])
            except Exception as e:
                logger.warning(f"{item['symbol']}: price scan error: {e}")
        run_exit_alert_check()
        logger.info(f"Full price scan complete ({len(items)} symbols)")
    finally:
        _price_scan_lock.release()


def sync_watchlist_with_db_passes():
    """Add all currently-passing fundamental stocks to watchlist and run price analysis.

    Safe to call any time — skips symbols already on the watchlist.
    """
    passing_stocks = db.get_passing_stocks()
    invested = set(db.get_invested_symbols())
    added = 0
    for stock in passing_stocks:
        sym = stock["symbol"]
        if db.get_watchlist_item(sym) is None:
            db.upsert_watchlist(sym, {
                "name": stock.get("name", sym),
                "signal_status": "no_mrh",
            })
            try:
                run_price_analysis_for(sym)
                added += 1
                logger.info(f"{sym}: added to watchlist and price analysis run")
            except Exception as e:
                logger.warning(f"{sym}: price analysis failed after auto-add: {e}")
    logger.info(f"sync_watchlist_with_db_passes: added {added} stocks to watchlist")


# ---------------------------------------------------------------------------
# Scheduler lifecycle
# ---------------------------------------------------------------------------

def _is_market_hours() -> bool:
    """US market hours, in New York time so summer and winter clocks both work."""
    now = datetime.now(NEW_YORK)
    if now.weekday() >= 5:
        return False
    return (9, 30) <= (now.hour, now.minute) < (16, 0)


def start_scheduler():
    global _scheduler
    if _scheduler and _scheduler.running:
        return

    _scheduler = BackgroundScheduler(timezone="UTC")

    # Fast price poll: every 2 minutes during market hours (Mon-Fri 14:30-21:00 UTC)
    # Only fetches current price + recalculates signal using stored MRH — very fast.
    _scheduler.add_job(
        run_fast_price_poll,
        IntervalTrigger(minutes=2),
        id="fast_price_poll",
        replace_existing=True,
    )

    # Full price analysis: once daily at 21:30 UTC (after US market close)
    # Fetches 5yr history, recalculates MRH (intraday high), troughs, calculator.
    _scheduler.add_job(
        run_watchlist_price_scan,
        CronTrigger(hour=21, minute=30),
        id="price_scan",
        replace_existing=True,
    )

    # Stop alerts: just after the US close, when the day's closing price is known
    _scheduler.add_job(
        run_exit_alert_check,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=20, timezone=NEW_YORK),
        id="stop_alerts",
        replace_existing=True,
    )

    # Fundamental scan: daily at 01:00 UTC (overnight, low traffic)
    _scheduler.add_job(
        run_fundamental_scan,
        CronTrigger(hour=1, minute=0),
        id="fundamental_scan",
        replace_existing=True,
    )

    _scheduler.start()
    logger.info("Scheduler started (fast poll: 2min market hours | full analysis: daily 21:30 UTC | fundamentals: daily 01:00 UTC)")


def stop_scheduler():
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown()


def trigger_fundamental_scan():
    """Manually trigger a fundamental scan (runs in background thread)."""
    t = threading.Thread(target=run_fundamental_scan, daemon=True)
    t.start()
    return t


_watchlist_fundamental_scan_lock = threading.Lock()


def run_watchlist_fundamental_scan():
    """Refresh fundamentals for watchlist symbols only (~57 stocks, ~1 minute)."""
    if not _watchlist_fundamental_scan_lock.acquire(blocking=False):
        logger.info("Watchlist fundamentals scan already running — skipping duplicate")
        return
    try:
        watchlist = db.get_watchlist()
        symbols = [w["symbol"] for w in watchlist]
        logger.info(f"Starting watchlist fundamentals scan for {len(symbols)} symbols…")
        invested = set(db.get_invested_symbols())
        for i, sym in enumerate(symbols):
            try:
                data = fetcher.fetch_fundamentals(sym)
                passes, fails = fetcher.apply_vax_filter(data)
                data["fundamental_pass"] = 1 if passes else 0
                data["fail_reasons"] = str(fails) if fails else None
                db.upsert_stock(sym, data)
                # Update last_price_check on the watchlist row so scan-progress can track this
                now_iso = datetime.utcnow().isoformat()
                watchlist_update: dict = {"last_price_check": now_iso}
                # Flag stocks that newly fail fundamentals (but don't auto-remove)
                item = next((w for w in watchlist if w["symbol"] == sym), {})
                if not passes and not item.get("manually_added") and sym not in invested:
                    watchlist_update["signal_status"] = "fundamentals_failed"
                db.upsert_watchlist(sym, watchlist_update)
                logger.info(f"  [{i+1}/{len(symbols)}] {sym}: pass={passes}")
            except Exception as e:
                logger.warning(f"{sym}: watchlist fundamentals error: {e}")
                # Still stamp progress so the UI poll doesn't stall
                db.upsert_watchlist(sym, {"last_price_check": datetime.utcnow().isoformat()})
            time.sleep(1.0)
        logger.info(f"Watchlist fundamentals scan complete ({len(symbols)} symbols)")
    finally:
        _watchlist_fundamental_scan_lock.release()


def trigger_watchlist_fundamental_scan():
    """Trigger a fast fundamentals refresh for watchlist symbols only."""
    t = threading.Thread(target=run_watchlist_fundamental_scan, daemon=True)
    t.start()
    return t


def trigger_price_scan():
    """Manually trigger a price scan."""
    t = threading.Thread(target=run_watchlist_price_scan, daemon=True)
    t.start()
    return t
