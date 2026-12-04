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

logger = logging.getLogger(__name__)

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
    _check_and_send_alerts(symbol, item.get("name", symbol), signal,
                           mrh_price, current_price, calc_pct)


def _check_and_send_alerts(symbol, name, signal, mrh_price, current_price, calc_pct):
    status = signal["status"]
    drop_pct = signal.get("drop_pct") or 0
    ready_threshold = signal.get("ready_threshold") or 0

    if status == "approaching":
        if not db.alert_already_sent(symbol, "approaching", hours_window=12):
            sent = alerts.send_approaching_alert(
                symbol, name, drop_pct, ready_threshold, mrh_price, current_price
            )
            db.log_alert(symbol, "approaching",
                         f"Drop {drop_pct*100:.1f}% approaching {ready_threshold*100:.1f}% threshold",
                         email_sent=sent)

    elif status == "ready":
        if not db.alert_already_sent(symbol, "ready", hours_window=24):
            sent = alerts.send_ready_alert(
                symbol, name, drop_pct, ready_threshold, mrh_price, current_price, calc_pct
            )
            db.log_alert(symbol, "ready",
                         f"Drop {drop_pct*100:.1f}% — READY ({calc_pct}% calculator)",
                         email_sent=sent)


def run_exit_alert_check():
    """Check active positions for exit target crossings."""
    invested_syms = db.get_invested_symbols()
    if not invested_syms:
        return

    fx = fetcher.get_gbp_usd()

    for symbol in invested_syms:
        positions = db.get_positions(symbol)
        if not positions:
            continue

        summary = analysis.compute_position_summary(positions)
        avg_price = summary.get("avg_price_usd", 0)
        if not avg_price:
            continue

        current = fetcher.fetch_current_price(symbol)
        if current is None:
            continue

        item = db.get_watchlist_item(symbol) or {}
        name = item.get("name", symbol)

        for target in summary.get("exit_targets", []):
            tprice = target["price_usd"]
            label = target["label"]
            alert_type = f"exit_{label}"
            if current >= tprice and not db.alert_already_sent(symbol, alert_type, hours_window=48):
                sent = alerts.send_exit_alert(symbol, name, label, tprice, current, avg_price)
                db.log_alert(symbol, alert_type,
                             f"Price ${current:.2f} hit {label} target ${tprice:.2f}",
                             email_sent=sent)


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
            else:
                db.upsert_watchlist(sym, {
                    "current_price":    current_price,
                    "last_price_check": datetime.utcnow().isoformat(),
                })
        except Exception as e:
            logger.debug(f"{sym}: fast price poll error: {e}")
    run_exit_alert_check()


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
    """Check if US markets are currently open (approximate)."""
    now = datetime.now(timezone.utc)
    # US markets open 14:30 - 21:00 UTC (Mon-Fri)
    if now.weekday() >= 5:
        return False
    if now.hour == 14:
        return now.minute >= 30
    return 14 < now.hour < 21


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
