"""VAX DCA Screener — FastAPI application."""
import os
import sys
import logging
import threading
import time
from urllib.parse import quote
from collections import Counter
from pathlib import Path
from datetime import datetime
from typing import Optional

# Ensure the app directory is on sys.path and is the working directory
APP_DIR = Path(__file__).parent.resolve()
os.chdir(APP_DIR)
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from fastapi import FastAPI, Request, Form, HTTPException, Query, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from contextlib import asynccontextmanager

import auth
import database as db
import alerts
import insights
import fetcher
import analysis
import scheduler
import trade_import
from config import CALCULATORS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    scheduler.start_scheduler()
    logger.info("VAX Screener started")
    yield
    scheduler.stop_scheduler()


app = FastAPI(title="VAX DCA Screener", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


def _per_stock_gbp(account: dict) -> float:
    return account["total_fund_gbp"] / account["num_positions"]


def _refresh_if_sold(symbol: str):
    """Once a position is fully sold its high is released, so work out the current one."""
    if not db.get_positions(symbol):
        threading.Thread(target=scheduler.run_price_analysis_for, args=(symbol,), daemon=True).start()


def _get_occupied_industries() -> dict[str, list[str]]:
    """Return {industry: [symbols]} for all industries that have at least one active position."""
    invested = db.get_invested_symbols()
    occupied: dict[str, list[str]] = {}
    for sym in invested:
        stock = db.get_stock(sym)
        industry = (stock.get("industry") if stock else None) or "Unknown"
        occupied.setdefault(industry, []).append(sym)
    return occupied


def _fmt_pct(val, decimals=1):
    if val is None:
        return "N/A"
    return f"{val * 100:.{decimals}f}%"


def _fmt_usd(val):
    if val is None:
        return "N/A"
    return f"${val:,.2f}"


def _fmt_gbp(val):
    if val is None:
        return "N/A"
    return f"£{val:,.2f}"


templates.env.globals.update(
    fmt_pct=_fmt_pct,
    fmt_usd=_fmt_usd,
    fmt_gbp=_fmt_gbp,
    now=datetime.utcnow,
    auth_enabled=auth.enabled,
)


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

_OPEN_PATHS = ("/login", "/static/", "/api/status")   # /api/status is Railway's health check


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if (auth.enabled() and not path.startswith(_OPEN_PATHS)
            and not auth.valid_token(request.cookies.get(auth.COOKIE, ""))):
        if path.startswith("/api/") or request.method != "GET":
            return JSONResponse({"error": "Please log in"}, status_code=401)
        return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
    return await call_next(request)


def _safe_next(path: str) -> str:
    """Only ever send people back to a page on this site."""
    return path if path.startswith("/") and not path.startswith("//") and "\\" not in path else "/"


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if not auth.enabled():
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"next": _safe_next(next), "error": None})


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, password: str = Form(...), next: str = Form(default="/")):
    ip = auth.client_ip(request)
    error = "Too many attempts. Try again in 15 minutes."
    if not auth.locked_out(ip):
        if auth.check_password(ip, password):
            response = RedirectResponse(_safe_next(next), status_code=303)
            secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
            response.set_cookie(auth.COOKIE, auth.make_token(), max_age=auth.LIFETIME,
                                httponly=True, secure=secure, samesite="lax")
            return response
        time.sleep(1)
        error = "That password isn't right."
    return templates.TemplateResponse(request, "login.html", {"next": _safe_next(next), "error": error},
                                      status_code=401)


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.COOKIE)
    return response


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    watchlist = db.get_watchlist()
    accounts = db.get_accounts()
    fx = fetcher.get_gbp_usd()

    # Active positions across all accounts — enriched with stock sector + exit targets
    all_positions = []
    invested_symbols: set[str] = set()
    total_gbp_invested = 0.0
    for acc in accounts:
        for sym in db.get_invested_symbols(account_id=acc["id"]):
            invested_symbols.add(sym)
            pos = db.get_positions(sym, account_id=acc["id"])
            summary = analysis.compute_position_summary(pos)
            item = db.get_watchlist_item(sym) or {}
            stock = db.get_stock(sym) or {}
            total_gbp_invested += summary.get("total_gbp_invested", 0)
            all_positions.append({
                "symbol": sym,
                "name": item.get("name", sym),
                "sector": stock.get("sector"),
                "account_name": acc["name"],
                "account_id": acc["id"],
                "cached_price": item.get("current_price"),
                **summary,
            })

    # Signals: approaching/ready stocks not yet invested
    signals = [
        w for w in watchlist
        if w.get("signal_status") in ("ready", "approaching", "entry_zone")
        and w["symbol"] not in invested_symbols
    ]
    signals.sort(key=lambda w: (
        0 if w.get("signal_status") == "ready" else
        1 if w.get("signal_status") == "approaching" else 2
    ))

    closed = db.get_closed_trades(limit=100000)
    realised_gbp = sum(t["profit_gbp"] for t in closed)
    # Money put in = recorded deposits only (an account with none, like a hand-typed
    # placeholder fund, isn't counted until its deposits are recorded)
    capital_gbp = sum(d["amount_gbp"] for a in accounts for d in db.get_deposits(a["id"]))
    interest_gbp = sum(i["amount_gbp"] for a in accounts if db.get_deposits(a["id"])
                       for i in db.get_interest(a["id"]))

    return templates.TemplateResponse(request, "dashboard.html", {
        "realised_gbp": realised_gbp,
        "num_closed": len(closed),
        "num_wins": sum(1 for t in closed if t["profit_gbp"] > 0),
        "capital_gbp": capital_gbp,
        "deposit_list": [[d["deposit_date"][:10], d["amount_gbp"]] for a in accounts for d in db.get_deposits(a["id"])],
        "interest_gbp": interest_gbp,
        "pending_orders": [{"shares": o["shares"], "limit": o["limit_price_usd"]} for o in db.get_buy_orders()],
        "all_positions": all_positions,
        "signals": signals,
        "accounts": accounts,
        "fx_rate": fx,
        "total_gbp_invested": total_gbp_invested,
        "num_signals": len(signals),
    })


# ---------------------------------------------------------------------------
# Screener (fundamental passers)
# ---------------------------------------------------------------------------

@app.get("/screener", response_class=HTMLResponse)
async def screener(request: Request):
    # Stocks we currently hold are hidden; they reappear once the position is sold
    held = set(db.get_invested_symbols())
    stocks = [s for s in db.get_passing_stocks() if s["symbol"] not in held]
    watchlist_items = db.get_watchlist()
    watchlist_map = {w["symbol"]: w for w in watchlist_items}

    for s in stocks:
        w = watchlist_map.get(s["symbol"])
        s["on_watchlist"] = w is not None
        s["signal_status"] = w.get("signal_status", "no_mrh") if w else None
        s["mrh_price"] = w.get("mrh_price") if w else None
        s["current_drop_pct"] = w.get("current_drop_pct") if w else None
        s["calculator_pct"] = w.get("calculator_pct") if w else None

    # Split into ready/approaching vs the rest
    hot = [s for s in stocks if s.get("signal_status") in ("ready", "approaching")]
    rest = [s for s in stocks if s.get("signal_status") not in ("ready", "approaching")]

    # Sort hot by how deep into the calculator they are (drop / calc_pct) — deepest first
    def _calc_depth(s):
        drop = s.get("current_drop_pct")
        calc = s.get("calculator_pct") or 40
        if drop is None:
            return 0.0
        return drop / (calc / 100.0)

    hot.sort(key=_calc_depth, reverse=True)

    # Sort by proximity to ready threshold — closest first
    def _drop_distance(s):
        drop = s.get("current_drop_pct")
        calc = s.get("calculator_pct") or 40
        ready_thresh = calc / 200.0
        if drop is None:
            return float("inf")
        return ready_thresh - drop  # negative = already past it; lower = closer

    rest.sort(key=_drop_distance)

    # Watch tier: pass QR/CR/D/E hard, PEG < 2.0, at most 2 growth criteria failing
    watch_candidates = db.get_watch_candidates()
    watch_stocks = []
    for s in watch_candidates:
        if s["symbol"] not in held and fetcher.passes_for_watch(s):
            w = watchlist_map.get(s["symbol"])
            s["on_watchlist"] = w is not None
            s["signal_status"] = w.get("signal_status", "no_mrh") if w else None
            s["mrh_price"] = w.get("mrh_price") if w else None
            s["current_drop_pct"] = w.get("current_drop_pct") if w else None
            s["calculator_pct"] = w.get("calculator_pct") if w else None
            watch_stocks.append(s)

    occupied_sectors = _get_occupied_industries()

    return templates.TemplateResponse(request, "screener.html", {
        "stocks": rest,
        "hot_stocks": hot,
        "watch_stocks": watch_stocks,
        "held_symbols": sorted(held),
        "occupied_sectors": occupied_sectors,
    })


@app.get("/screener/all", response_class=HTMLResponse)
def screener_all(request: Request):
    """Every scanned stock, including the ones that fail, with why they fail."""
    stocks = db.get_all_stocks()
    for s in stocks:
        raw = s.get("fail_reasons") or ""
        s["reasons"] = raw.strip("[]").replace("'", "")
    stocks.sort(key=lambda s: (not s.get("fundamental_pass"), s["symbol"]))
    return templates.TemplateResponse(request, "screener_all.html", {
        "stocks": stocks, "num_pass": sum(1 for s in stocks if s.get("fundamental_pass")),
    })


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------

@app.get("/watchlist", response_class=HTMLResponse)
async def watchlist_view(request: Request):
    items = db.get_watchlist()
    fx = fetcher.get_gbp_usd()

    for item in items:
        calc_pct = item.get("calculator_pct")
        mrh = item.get("mrh_price")
        if mrh and calc_pct:
            item["ready_price"] = round(mrh * (1 - calc_pct / 200.0), 2)
        else:
            item["ready_price"] = None
        stock = db.get_stock(item["symbol"])
        item["sector"] = stock.get("sector") if stock else None
        item["industry"] = stock.get("industry") if stock else None

    sector_counts = Counter(item.get("sector") or "Unknown" for item in items)
    occupied_sectors = _get_occupied_industries()

    return templates.TemplateResponse(request, "watchlist.html", {
        "items": items,
        "fx_rate": fx,
        "sector_counts": dict(sorted(sector_counts.items(), key=lambda x: -x[1])),
        "heat": insights.heatmap(items, set(db.get_invested_symbols())),
        "occupied_sectors": occupied_sectors,
    })


@app.post("/watchlist/add/{symbol}")
async def add_to_watchlist(symbol: str):
    symbol = symbol.upper()
    stock = db.get_stock(symbol)
    if not stock:
        raise HTTPException(status_code=404, detail=f"{symbol} not found in screener")
    if not stock.get("fundamental_pass"):
        raise HTTPException(status_code=400, detail=f"{symbol} does not pass fundamentals")

    if db.get_watchlist_item(symbol) is None:
        db.upsert_watchlist(symbol, {"name": stock.get("name", symbol), "signal_status": "no_mrh"})
        threading.Thread(target=scheduler.run_price_analysis_for, args=(symbol,), daemon=True).start()

    return RedirectResponse(url="/watchlist", status_code=303)


@app.post("/watchlist/add-manual")
async def add_to_watchlist_manual(symbol: str = Form(...)):
    """Add any ticker to the watchlist regardless of whether it passed the VAX scan."""
    symbol = symbol.upper().strip()
    if not symbol:
        return RedirectResponse(url="/watchlist", status_code=303)

    if db.get_watchlist_item(symbol) is not None:
        return RedirectResponse(url=f"/position/{symbol}", status_code=303)

    # Fetch fundamentals to get name, sector, industry — don't require VAX pass
    stock = db.get_stock(symbol)
    if not stock:
        try:
            data = fetcher.fetch_fundamentals(symbol)
            passes, fails = fetcher.apply_vax_filter(data)
            data["fundamental_pass"] = 1 if passes else 0
            data["fail_reasons"] = str(fails) if fails else None
            db.upsert_stock(symbol, data)
            stock = data
        except Exception as e:
            logger.warning(f"Manual add {symbol}: could not fetch fundamentals: {e}")
            stock = {"name": symbol}

    db.upsert_watchlist(symbol, {
        "name": stock.get("name", symbol),
        "signal_status": "no_mrh",
        "manually_added": 1,
    })
    threading.Thread(target=scheduler.run_price_analysis_for, args=(symbol,), daemon=True).start()
    return RedirectResponse(url=f"/position/{symbol}", status_code=303)


@app.post("/watchlist/remove/{symbol}")
async def remove_from_watchlist(symbol: str):
    if symbol.upper() not in set(db.get_invested_symbols()):
        db.remove_from_watchlist(symbol.upper())
    return RedirectResponse(url="/watchlist", status_code=303)


# ---------------------------------------------------------------------------
# Position detail + calculator
# ---------------------------------------------------------------------------

@app.get("/position/{symbol}", response_class=HTMLResponse)
async def position_detail(request: Request, symbol: str, account: int = Query(default=1),
                          sale: str = Query(default="")):
    symbol = symbol.upper()
    item = db.get_watchlist_item(symbol)
    stock = db.get_stock(symbol)
    accounts = db.get_accounts()
    active_account = db.get_account(account) or accounts[0]

    if not item and not stock:
        raise HTTPException(status_code=404, detail=f"{symbol} not found")

    if not item:
        # Not on the watchlist (e.g. opened from the screener's Watch list): the template
        # still reads every watchlist field, so give each one an explicit empty value.
        item = dict.fromkeys(("mrh_price", "mrh_date", "current_price", "current_drop_pct", "calculator_pct",
                              "num_troughs_found", "avg_historical_drop", "trough_confidence"))
        item.update(symbol=symbol, name=stock.get("name", symbol), signal_status="no_mrh")

    fx = fetcher.get_gbp_usd()
    per_stock_gbp = _per_stock_gbp(active_account)
    locked_high = db.position_high(symbol, active_account["id"])
    if locked_high:
        item["mrh_price"] = locked_high
        if item.get("current_price"):
            item["current_drop_pct"] = (locked_high - item["current_price"]) / locked_high
    mrh_price = item.get("mrh_price") or 0
    calc_pct = item.get("calculator_pct")  # None when no historical troughs found
    current_price = item.get("current_price") or 0

    positions = db.get_positions(symbol, account_id=active_account["id"])
    # Show each buy on the deepest step its price passed; the saved label may predate that rule
    if calc_pct in CALCULATORS:
        for p in positions:
            if mrh_price:
                p["entry_level"] = analysis.step_reached(
                    p["entry_price_usd"], mrh_price, CALCULATORS[calc_pct]["entries"]) or p["entry_level"]
    filled_levels = [p["entry_level"] for p in positions]
    if calc_pct in CALCULATORS:
        filled_levels = analysis.steps_bought(filled_levels, CALCULATORS[calc_pct]["entries"])
    summary = analysis.compute_position_summary(positions)

    calc = None
    if mrh_price and calc_pct:
        calc = analysis.build_calculator(
            symbol=symbol,
            mrh_price=mrh_price,
            calculator_pct=calc_pct,
            total_gbp=per_stock_gbp,
            fx_rate=fx,
            filled_entries=filled_levels,
        )

    available_calcs = sorted(CALCULATORS.keys())

    # Fetch price history and news concurrently (both are network-bound)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        price_future = pool.submit(fetcher.fetch_price_history, symbol)
        news_future  = pool.submit(fetcher.fetch_news, symbol)
        price_df    = price_future.result()
        recent_news = news_future.result()

    # Cycle timing + 5yr price stats (best-effort — skip if price history unavailable)
    cycle_timing = None
    price_stats = None
    try:
        if price_df is not None and len(price_df) >= 60 and calc_pct is not None:
            closes = price_df["Close"]
            cycle_timing = analysis.compute_cycle_timing(closes, calc_pct)
            # 5yr high uses intraday High; 5yr low uses intraday Low
            hi_idx = price_df["High"].idxmax()
            lo_idx = price_df["Low"].idxmin()
            price_stats = {
                "high_5yr":      round(float(price_df["High"].max()), 2),
                "high_5yr_date": str(hi_idx.date()) if hasattr(hi_idx, "date") else str(hi_idx)[:10],
                "low_5yr":       round(float(price_df["Low"].min()), 2),
                "low_5yr_date":  str(lo_idx.date()) if hasattr(lo_idx, "date") else str(lo_idx)[:10],
            }
    except Exception as e:
        logger.debug(f"{symbol}: cycle timing / price stats failed: {e}")

    occupied_sectors = _get_occupied_industries()
    this_sector = (stock or {}).get("industry")
    # Industry is "occupied" if another stock (not this one) has a position there
    sector_conflict = (
        this_sector
        and this_sector in occupied_sectors
        and any(s != symbol for s in occupied_sectors[this_sector])
    )

    return templates.TemplateResponse(request, "position.html", {
        "item": item,
        "stock": stock or {},
        "calc": calc,
        "locked_high": locked_high,
        "positions": positions,
        "summary": summary,
        "fx_rate": fx,
        "per_stock_gbp": per_stock_gbp,
        "available_calcs": available_calcs,
        "current_price": current_price,
        "accounts": accounts,
        "active_account": active_account,
        "cycle_timing": cycle_timing,
        "price_stats": price_stats,
        "recent_news": recent_news,
        "sale_msg": sale,
        "closed_trades": [t for t in db.get_closed_trades() if t["symbol"] == symbol],
        "sector_conflict": sector_conflict,
        "sector_conflict_symbols": [s for s in occupied_sectors.get(this_sector or "", []) if s != symbol],
    })


@app.get("/position/{symbol}/plan", response_class=HTMLResponse)
async def position_plan(request: Request, symbol: str, account: int = Query(default=1)):
    """My personal DCA plan — shows calculator tables per MRH the user traded off."""
    symbol = symbol.upper()
    item = db.get_watchlist_item(symbol)
    stock = db.get_stock(symbol)
    accounts = db.get_accounts()
    active_account = db.get_account(account) or accounts[0]

    if not item and not stock:
        raise HTTPException(status_code=404, detail=f"{symbol} not found")
    if not item:
        item = {"symbol": symbol, "name": (stock or {}).get("name", symbol), "signal_status": "no_mrh"}

    fx = fetcher.get_gbp_usd()
    per_stock_gbp = _per_stock_gbp(active_account)
    calc_pct = item.get("calculator_pct") or 40
    locked_high = db.position_high(symbol, active_account["id"])
    current_mrh = locked_high or item.get("mrh_price") or 0
    current_price = item.get("current_price") or 0

    positions = db.get_positions(symbol, account_id=active_account["id"])

    # Group entries by the MRH they were traded off.
    # Entries with no mrh_used recorded fall back to the current stock MRH so the
    # plan page is immediately useful — the template flags these as "estimated".
    mrh_map: dict = {}  # {mrh_price: ([entry, ...], is_estimated)}
    for p in positions:
        mrh = locked_high
        estimated = False
        if mrh:
            mrh = round(float(mrh), 2)
        elif current_mrh:
            mrh = round(float(current_mrh), 2)
            estimated = True
        key = mrh
        if key not in mrh_map:
            mrh_map[key] = {"entries": [], "estimated": estimated}
        mrh_map[key]["entries"].append(p)

    # Build a plan for each unique MRH, sorted descending (highest MRH first)
    mrh_plans = []
    for mrh_key in sorted(mrh_map.keys(), key=lambda x: (x is None, -(x or 0))):
        group = mrh_map[mrh_key]
        entries = group["entries"]
        estimated = group["estimated"]
        calc = None
        if mrh_key:
            try:
                calc = analysis.build_calculator(
                    symbol=symbol,
                    mrh_price=mrh_key,
                    calculator_pct=calc_pct,
                    total_gbp=per_stock_gbp,
                    fx_rate=fx,
                )
                # Match each logged entry to its nearest calc level (no tolerance limit).
                for ce in calc["entries"]:
                    ce["logged"] = None

                for e in entries:
                    best_ce = None
                    best_dist = 999
                    for ce in calc["entries"]:
                        dist = abs(e["entry_level"] - ce["level"])
                        if dist < best_dist:
                            best_dist = dist
                            best_ce = ce
                    if best_ce is not None:
                        existing = best_ce.get("logged")
                        existing_dist = (
                            abs(existing["entry_level"] - best_ce["level"]) if existing else 999
                        )
                        if best_dist <= existing_dist:
                            best_ce["logged"] = e

                for ce in calc["entries"]:
                    if ce["logged"] and mrh_key:
                        ce["logged"]["actual_drop_pct"] = round(
                            (ce["logged"]["entry_price_usd"] / mrh_key - 1) * 100, 1
                        )
            except Exception:
                pass

        mrh_plans.append({
            "mrh_price": mrh_key,
            "calc": calc,
            "entries": entries,
            "estimated": estimated,
        })

    summary = analysis.compute_position_summary(positions)

    return templates.TemplateResponse(request, "plan.html", {
        "symbol": symbol,
        "item": item,
        "stock": stock or {},
        "accounts": accounts,
        "active_account": active_account,
        "fx_rate": fx,
        "per_stock_gbp": per_stock_gbp,
        "calc_pct": calc_pct,
        "current_mrh": current_mrh,
        "current_price": current_price,
        "mrh_plans": mrh_plans,
        "summary": summary,
        "positions": positions,
    })


@app.post("/position/{symbol}/set-calculator")
async def set_calculator(
    symbol: str,
    calculator_pct: int = Form(...),
    account: int = Form(default=1),
    redirect_to: str = Form(default="position"),
):
    symbol = symbol.upper()
    if calculator_pct not in CALCULATORS:
        raise HTTPException(status_code=400, detail="Invalid calculator")
    db.upsert_watchlist(symbol, {"calculator_pct": calculator_pct})
    if redirect_to == "plan":
        return RedirectResponse(url=f"/position/{symbol}/plan?account={account}", status_code=303)
    return RedirectResponse(url=f"/position/{symbol}?account={account}", status_code=303)


@app.post("/position/{symbol}/set-mrh")
async def set_mrh(symbol: str, mrh_price: float = Form(...), mrh_date: str = Form(default=""),
                  account: int = Form(default=1)):
    symbol = symbol.upper()
    if db.get_positions(symbol, account_id=account):
        db.set_position_high(symbol, account, mrh_price)
        if mrh_date:
            db.upsert_watchlist(symbol, {"mrh_date": mrh_date})
        return RedirectResponse(url=f"/position/{symbol}?account={account}", status_code=303)
    db.upsert_watchlist(symbol, {
        "mrh_price": mrh_price,
        "mrh_date": mrh_date if mrh_date else datetime.utcnow().strftime("%Y-%m-%d"),
    })
    return RedirectResponse(url=f"/position/{symbol}", status_code=303)


@app.post("/position/{symbol}/add-entry")
async def add_position_entry(
    symbol: str,
    account_id: int = Form(default=1),
    entry_level: float = Form(...),
    entry_price_usd: float = Form(...),
    shares_bought: float = Form(...),
    amount_gbp: float = Form(...),
    fx_rate: float = Form(...),
    entry_date: str = Form(...),
    notes: str = Form(""),
    mrh_used: Optional[float] = Form(default=None),
):
    symbol = symbol.upper()
    amount_usd = amount_gbp * fx_rate
    db.add_position(
        symbol=symbol,
        entry_level=entry_level,
        entry_price_usd=entry_price_usd,
        shares_bought=shares_bought,
        amount_gbp=amount_gbp,
        amount_usd=amount_usd,
        fx_rate=fx_rate,
        entry_date=entry_date,
        notes=notes,
        account_id=account_id,
        mrh_used=mrh_used,
    )
    return RedirectResponse(url=f"/position/{symbol}?account={account_id}", status_code=303)


# ---------------------------------------------------------------------------
# Account settings
# ---------------------------------------------------------------------------

@app.get("/accounts", response_class=HTMLResponse)
async def accounts_page(request: Request):
    accounts = db.get_accounts()
    for a in accounts:
        a["deposits"] = db.get_deposits(a["id"])
        a["deposits_total"] = sum(d["amount_gbp"] for d in a["deposits"])
        a["interest"] = db.get_interest(a["id"])
        a["interest_total"] = sum(i["amount_gbp"] for i in a["interest"])
        a["realised_total"] = sum(t["profit_gbp"] for t in db.get_closed_trades(limit=100000)
                                  if t["account_id"] == a["id"])
    return templates.TemplateResponse(request, "accounts.html", {
        "accounts": accounts,
        "fx_rate": fetcher.get_gbp_usd(),
    })


@app.post("/accounts/{account_id}/deposit")
async def add_account_deposit(account_id: int, amount_gbp: float = Form(...), deposit_date: str = Form(...)):
    if not db.deposit_exists(account_id, deposit_date, amount_gbp):
        db.add_deposit(account_id, amount_gbp, deposit_date, "Added manually")
    return RedirectResponse(url="/accounts", status_code=303)


@app.post("/accounts/{account_id}/interest")
async def add_account_interest(account_id: int, amount_gbp: float = Form(...), interest_date: str = Form(...)):
    if not db.interest_exists(account_id, interest_date, amount_gbp):
        db.add_interest(account_id, amount_gbp, interest_date, "Added manually")
    return RedirectResponse(url="/accounts", status_code=303)


@app.post("/accounts/interest/{interest_id}/delete")
async def delete_account_interest(interest_id: int):
    db.delete_interest(interest_id)
    return RedirectResponse(url="/accounts", status_code=303)


@app.post("/accounts/deposit/{deposit_id}/delete")
async def delete_account_deposit(deposit_id: int):
    db.delete_deposit(deposit_id)
    return RedirectResponse(url="/accounts", status_code=303)


@app.post("/accounts/{account_id}/update")
async def update_account(
    account_id: int,
    total_fund_gbp: float = Form(...),
    num_positions: int = Form(...),
    notes: str = Form(""),
):
    db.upsert_account(account_id, {
        "total_fund_gbp": total_fund_gbp,
        "num_positions": num_positions,
        "notes": notes,
    })
    return RedirectResponse(url="/accounts", status_code=303)


@app.post("/position/{symbol}/sell")
async def log_position_sale(
    symbol: str,
    account_id: int = Form(default=1),
    shares_sold: Optional[float] = Form(default=None),
    sell_price_usd: float = Form(...),
    proceeds_gbp: float = Form(...),
    fx_rate: float = Form(...),
    sell_date: str = Form(...),
    cost_gbp: Optional[float] = Form(default=None),
):
    symbol = symbol.upper()
    held = sum(p["shares_bought"] for p in db.get_positions(symbol, account_id=account_id))
    shares = shares_sold if shares_sold else held
    if not shares:
        return RedirectResponse(url=f"/position/{symbol}?account={account_id}&sale=error:Enter+the+number+of+shares+sold",
                                status_code=303)
    if db.closed_trade_exists(symbol, account_id, sell_date, shares):
        return RedirectResponse(url=f"/position/{symbol}?account={account_id}&sale=error:That+sale+is+already+recorded",
                                status_code=303)
    try:
        t = db.record_sell(symbol, account_id, shares, sell_price_usd, proceeds_gbp, fx_rate,
                           sell_date, "Logged manually", cost_override=cost_gbp)
    except ValueError as e:
        from urllib.parse import quote_plus
        return RedirectResponse(url=f"/position/{symbol}?account={account_id}&sale=error:{quote_plus(str(e))}",
                                status_code=303)
    _refresh_if_sold(symbol)
    from urllib.parse import quote_plus
    sign = "+" if t["profit_gbp"] >= 0 else "-"
    msg = f"Sale logged: {sign}£{abs(t['profit_gbp']):,.2f}. {t['account_name']} fund now £{t['fund_after']:,.2f}"
    return RedirectResponse(url=f"/position/{symbol}?account={account_id}&sale=ok:{quote_plus(msg)}", status_code=303)


@app.post("/position/{symbol}/delete-entry/{entry_id}")
async def delete_position_entry(symbol: str, entry_id: int):
    db.delete_position(entry_id, symbol=symbol.upper())
    return RedirectResponse(url=f"/position/{symbol.upper()}", status_code=303)


@app.post("/position/{symbol}/edit-entry/{entry_id}")
async def edit_position_entry(
    symbol: str,
    entry_id: int,
    entry_level: float = Form(...),
    entry_price_usd: float = Form(...),
    shares_bought: float = Form(...),
    amount_gbp: float = Form(...),
    fx_rate: float = Form(...),
    entry_date: str = Form(...),
    notes: str = Form(""),
    account_id: int = Form(default=1),
    mrh_used: Optional[float] = Form(default=None),
):
    symbol = symbol.upper()
    amount_usd = amount_gbp * fx_rate
    db.update_position(
        position_id=entry_id,
        symbol=symbol,
        entry_level=entry_level / 100.0,
        entry_price_usd=entry_price_usd,
        shares_bought=shares_bought,
        amount_gbp=amount_gbp,
        amount_usd=amount_usd,
        fx_rate=fx_rate,
        entry_date=entry_date,
        notes=notes,
        mrh_used=mrh_used,
    )
    return RedirectResponse(url=f"/position/{symbol}?account={account_id}", status_code=303)


# ---------------------------------------------------------------------------
# Trade import from Trading 212 screenshots
# ---------------------------------------------------------------------------

def _import_ctx(**extra):
    return {
        "accounts": db.get_accounts(),
        "closed_trades": db.get_closed_trades(),
        "history": db.get_trade_history(),
        "pending": db.get_pending_orders(),
        "fx_rate": fetcher.get_gbp_usd(),
        "api_key_set": bool(os.getenv("ANTHROPIC_API_KEY", "").strip()),
        "rows": None, "results": None, "error": None,
        **extra,
    }


@app.get("/import", response_class=HTMLResponse)
async def import_page(request: Request):
    return templates.TemplateResponse(request, "import.html", _import_ctx())


@app.get("/import/manual", response_class=HTMLResponse)
async def import_manual(request: Request):
    return templates.TemplateResponse(request, "import.html",
                                      _import_ctx(rows=[trade_import.blank_row()], manual=True))


@app.post("/import/pending/{order_id}/type")
async def import_pending_type(order_id: int, order_type: str = Form(...)):
    if order_type not in ("buy", "stop", "sell"):
        raise HTTPException(status_code=400, detail="Unknown order type")
    db.set_pending_type(order_id, order_type)
    return RedirectResponse("/import", status_code=303)


@app.post("/import/pending/{order_id}/delete")
async def import_pending_delete(order_id: int):
    db.delete_pending_order(order_id)
    return RedirectResponse("/import", status_code=303)


@app.post("/import/reset", response_class=HTMLResponse)
async def import_reset(request: Request, confirm: str = Form(default="")):
    if confirm.strip() != "RESET":
        return templates.TemplateResponse(request, "import.html",
                                          _import_ctx(error='Type RESET exactly to confirm. Nothing was deleted.'))
    c = db.reset_trade_data()
    msg = (f"Reset done: removed {c['positions']} entries, {c['closed_trades']} closed trades, "
           f"{c['deposits']} deposits and {c['interest']} interest payments. Backup saved as {c['backup']}.")
    return templates.TemplateResponse(request, "import.html", _import_ctx(results=[{"ok": True, "text": msg}]))


@app.post("/import/parse", response_class=HTMLResponse)
async def import_parse(request: Request, screenshots: list[UploadFile] = File(...),
                       account_id: Optional[int] = Form(default=None)):
    images = [(f.filename, await f.read()) for f in screenshots if f.filename]
    try:
        if not images:
            raise trade_import.ImportError_("Choose at least one screenshot.")
        rows = trade_import.build_rows(trade_import.extract_trades(images), account_id)
        if not rows:
            raise trade_import.ImportError_("No filled buy or sell trades found in those screenshots.")
    except trade_import.ImportError_ as e:
        return templates.TemplateResponse(request, "import.html", _import_ctx(error=str(e)))
    return templates.TemplateResponse(request, "import.html", _import_ctx(rows=rows))


@app.post("/import/apply", response_class=HTMLResponse)
async def import_apply(
    request: Request,
    include: list[int] = Form(default=[]),
    side: list[str] = Form(...),
    symbol: list[str] = Form(...),
    account_id: list[int] = Form(...),
    shares: list[float] = Form(...),
    price_usd: list[float] = Form(...),
    amount_gbp: list[float] = Form(...),
    fx_rate: list[float] = Form(...),
    date: list[str] = Form(...),
    mrh: list[str] = Form(...),
):
    results = []
    # Apply in date order, buys before sells on the same day, so a sell never precedes its buy
    order = sorted(include, key=lambda i: (date[i], side[i] == "sell"))
    for i in order:
        row = {
            "side": side[i], "symbol": symbol[i], "account_id": account_id[i],
            "shares": shares[i], "price_usd": price_usd[i], "amount_gbp": amount_gbp[i],
            "fx_rate": fx_rate[i], "date": date[i],
            "mrh": (float(mrh[i]) if mrh[i] else None),
        }
        try:
            results.append({"ok": True, "text": trade_import.apply_row(row)})
            if row["side"] == "sell":
                _refresh_if_sold(row["symbol"].upper())
        except Exception as e:
            logger.exception("Trade import failed for %s", symbol[i])
            results.append({"ok": False, "text": f"{symbol[i]} {side[i]}: {e}"})
    return templates.TemplateResponse(request, "import.html", _import_ctx(results=results))


# ---------------------------------------------------------------------------
# Manual scan triggers
# ---------------------------------------------------------------------------

@app.post("/scan/fundamentals")
async def trigger_fundamental_scan():
    scheduler.trigger_fundamental_scan()
    return JSONResponse({"status": "started", "message": "Fundamental scan running in background"})


@app.post("/scan/watchlist-fundamentals")
async def trigger_watchlist_fundamental_scan():
    scheduler.trigger_watchlist_fundamental_scan()
    total = len(db.get_watchlist())
    return JSONResponse({"status": "started", "message": "Watchlist fundamentals scan running", "total": total})


@app.post("/scan/prices")
async def trigger_price_scan():
    scheduler.trigger_price_scan()
    return JSONResponse({"status": "started", "message": "Price scan running in background",
                         "total": len(db.get_watchlist())})


@app.get("/api/scan-progress")
async def scan_progress(since: str = Query(default="")):
    """Return how many watchlist symbols have been updated since `since` (ISO timestamp)."""
    watchlist = db.get_watchlist()
    total = len(watchlist)
    if not since:
        return JSONResponse({"total": total, "updated": 0, "done": False})
    updated = sum(
        1 for w in watchlist
        if w.get("last_price_check") and w["last_price_check"] >= since
    )
    return JSONResponse({"total": total, "updated": updated, "done": updated >= total})


@app.post("/scan/stock/{symbol}")
async def trigger_single_scan(symbol: str):
    import threading
    sym = symbol.upper()

    def _run():
        scheduler.run_price_analysis_for(sym)

    threading.Thread(target=_run, daemon=True).start()
    return JSONResponse({"status": "started", "symbol": sym})


@app.post("/scan/sync-watchlist")
async def trigger_sync_watchlist():
    """Add all fundamental passes to watchlist and run price analysis (background)."""
    import threading

    def _run():
        scheduler.sync_watchlist_with_db_passes()

    threading.Thread(target=_run, daemon=True).start()
    return JSONResponse({"status": "started",
                         "message": "Syncing watchlist with fundamental passes…"})


# ---------------------------------------------------------------------------
# Chart analysis helpers
# ---------------------------------------------------------------------------

def _pivot_points(ohlcv: list, n: int = 0):
    """Return (high_idxs, low_idxs) using n-bar pivot rule."""
    if not n:
        n = min(15, max(3, len(ohlcv) // 20))
    closes = [c["close"] for c in ohlcv]
    highs, lows = [], []
    for i in range(n, len(closes) - n):
        window = closes[i - n: i + n + 1]
        if closes[i] >= max(window):
            highs.append(i)
        if closes[i] <= min(window):
            lows.append(i)
    return highs, lows


def _sr_levels(ohlcv: list, high_idxs: list, low_idxs: list,
               pct: float = 0.015, max_lvl: int = 6) -> list:
    """Cluster pivot prices into horizontal S/R levels."""
    closes = [c["close"] for c in ohlcv]
    prices = sorted(closes[i] for i in high_idxs + low_idxs)
    clusters: list = []
    for p in prices:
        for cl in clusters:
            if abs(p - cl["ctr"]) / cl["ctr"] < pct:
                cl["pts"].append(p)
                cl["ctr"] = sum(cl["pts"]) / len(cl["pts"])
                break
        else:
            clusters.append({"ctr": p, "pts": [p]})
    clusters.sort(key=lambda c: -len(c["pts"]))
    return [round(c["ctr"], 2) for c in clusters[:max_lvl]]


def _trend_lines(ohlcv: list, high_idxs: list, low_idxs: list) -> list:
    """Return diagonal trend-line dicts: last 2 swing lows (support) and highs (resistance)."""
    closes = [c["close"] for c in ohlcv]
    times  = [c["time"]  for c in ohlcv]
    result = []
    last_t = times[-1]

    for idxs, color, label in [
        (low_idxs,  "#ff9100", "Support"),
        (high_idxs, "#8b5cf6", "Resistance"),
    ]:
        if len(idxs) < 2:
            continue
        i1, i2 = idxs[-2], idxs[-1]
        t1, p1 = times[i1], closes[i1]
        t2, p2 = times[i2], closes[i2]
        if t2 == t1:
            continue
        slope = (p2 - p1) / (t2 - t1)
        p_end = round(p2 + slope * (last_t - t2), 2)
        result.append({
            "points": [{"time": t1, "value": p1}, {"time": last_t, "value": p_end}],
            "color": color, "width": 1, "label": label,
        })
    return result


# ---------------------------------------------------------------------------
# API endpoints (JSON)
# ---------------------------------------------------------------------------

@app.get("/api/status")
async def api_status(request: Request):
    if auth.enabled() and not auth.valid_token(request.cookies.get(auth.COOKIE, "")):
        return {"ok": True}
    watchlist = db.get_watchlist()
    stocks = db.get_all_stocks()
    accounts = db.get_accounts()
    fx = fetcher.get_gbp_usd()
    return {
        "total_scanned": len(stocks),
        "total_qualified": sum(1 for s in stocks if s.get("fundamental_pass")),
        "watchlist_count": len(watchlist),
        "ready": sum(1 for w in watchlist if w.get("signal_status") == "ready"),
        "approaching": sum(1 for w in watchlist if w.get("signal_status") == "approaching"),
        "invested": len(db.get_invested_symbols()),
        "fx_gbp_usd": fx,
        "accounts": [{"id": a["id"], "name": a["name"],
                      "per_stock_gbp": _per_stock_gbp(a)} for a in accounts],
    }


@app.get("/api/chart/{symbol}")
async def api_chart(symbol: str, period: str = Query(default="1y")):
    """Return OHLCV + overlay lines (MRH, trough, drop levels, profit targets)."""
    sym = symbol.upper()
    # Choose yfinance period + interval based on requested period
    yf_map = {
        "1m":  ("1mo",  "1h"),
        "3m":  ("3mo",  "1d"),   # daily candles so 3M matches Finviz view
        "6m":  ("6mo",  "1d"),
        "1y":  ("1y",   "1d"),
        "3y":  ("3y",   "1wk"),
        "5y":  ("5y",   "1wk"),
    }
    yf_period, yf_interval = yf_map.get(period, ("1y", "1d"))
    try:
        import yfinance as yf
        ticker = yf.Ticker(sym)
        hist = ticker.history(period=yf_period, interval=yf_interval, auto_adjust=False)
        if hist.empty:
            return JSONResponse({"ohlcv": [], "lines": [], "symbol": sym})

        # Build OHLCV list (Lightweight Charts expects Unix seconds as "time")
        ohlcv = []
        for ts, row in hist.iterrows():
            # Normalise timezone: use UTC timestamp
            try:
                t = int(ts.timestamp())
            except Exception:
                import calendar
                t = calendar.timegm(ts.timetuple())
            ohlcv.append({
                "time":  t,
                "open":  round(float(row["Open"]),  2),
                "high":  round(float(row["High"]),  2),
                "low":   round(float(row["Low"]),   2),
                "close": round(float(row["Close"]), 2),
                "volume": int(row["Volume"]),
            })

        # --- Overlay lines ---
        lines = []
        watchlist_item = db.get_watchlist_item(sym)
        mrh_price = watchlist_item.get("mrh_price") if watchlist_item else None
        calc_pct  = (watchlist_item.get("calculator_pct") or 50) if watchlist_item else 50

        # Auto-detect MRH from OHLCV if not set via watchlist
        mrh_idx = None
        if not mrh_price and ohlcv:
            closes = [c["close"] for c in ohlcv]
            # Use the highest close in the first 90% of bars so there's room for a trough
            search_end = max(1, int(len(closes) * 0.90))
            peak_val = max(closes[:search_end])
            peak_idx_candidate = closes.index(peak_val)
            # Only use it if price has since dropped at least 3% (confirms it's a real peak)
            post = closes[peak_idx_candidate:]
            if post and min(post) < peak_val * 0.97:
                mrh_price = peak_val
                mrh_idx   = peak_idx_candidate

        if mrh_price:
            lines.append({"price": round(mrh_price, 2), "color": "#00e676", "width": 2,
                          "style": "solid", "label": f"MRH ${mrh_price:.2f}"})
            # Drop % lines from MRH (-10%, -20% … up to calculator depth)
            depth = calc_pct / 100.0
            d = 0.10
            while d <= depth + 0.005:
                pct_int   = int(round(d * 100))
                is_ready  = abs(d - depth / 2) < 0.015
                is_target = abs(d - depth)      < 0.015
                if is_target:
                    color, lw = "#00e676", 2        # bright green = final entry target
                elif is_ready:
                    color, lw = "#ff9100", 2        # orange = approaching / ready threshold
                else:
                    color, lw = "rgba(255,145,0,0.4)", 1
                lines.append({"price": round(mrh_price * (1 - d), 2),
                               "color": color, "width": lw,
                               "style": "dashed", "label": f"-{pct_int}%"})
                d = round(d + 0.10, 2)

        # Trough: lowest close AFTER the MRH (chronologically)
        trough_price = None
        if ohlcv and mrh_price:
            # Determine the index of the MRH bar
            if mrh_idx is None and watchlist_item and watchlist_item.get("mrh_date"):
                try:
                    import datetime as dt
                    mrh_ts = int(dt.datetime.strptime(
                        watchlist_item["mrh_date"], "%Y-%m-%d").timestamp())
                    mrh_idx = next(
                        (i for i, c in enumerate(ohlcv) if c["time"] >= mrh_ts), None)
                except Exception:
                    pass
            if mrh_idx is None:
                closes = [c["close"] for c in ohlcv]
                try:
                    mrh_idx = closes.index(mrh_price)
                except ValueError:
                    mrh_idx = max(range(len(closes)), key=lambda i: closes[i])
            post_mrh = [c["close"] for c in ohlcv[mrh_idx + 1:]]
            if post_mrh:
                trough_price = min(post_mrh)

        if trough_price:
            lines.append({"price": round(trough_price, 2), "color": "#ff9100", "width": 2,
                          "style": "dotted", "label": f"Trough ${trough_price:.2f}"})

        # S/R horizontal levels (pivot clustering)
        high_idxs, low_idxs = _pivot_points(ohlcv)
        sr_prices = _sr_levels(ohlcv, high_idxs, low_idxs)
        # Exclude levels too close to MRH or trough (already shown)
        def _near(a, b, pct=0.012):
            return a and b and abs(a - b) / b < pct
        sr_lines = [
            {"price": p, "color": "rgba(139,92,246,0.45)", "width": 1,
             "style": "solid", "label": ""}
            for p in sr_prices
            if not _near(p, mrh_price) and not _near(p, trough_price)
        ]

        # Diagonal trend lines from swing highs / lows
        trendlines = _trend_lines(ohlcv, high_idxs, low_idxs)

        # Profit target lines if user holds a position
        all_positions = db.get_positions(sym)
        avg_price = None
        if all_positions:
            total_cost   = sum(p["amount_usd"]    for p in all_positions if p.get("amount_usd"))
            total_shares = sum(p["shares_bought"] for p in all_positions if p.get("shares_bought"))
            if total_shares and total_cost:
                avg_price = total_cost / total_shares

        if avg_price:
            lines.append({"price": round(avg_price, 2), "color": "#00e5ff", "width": 2,
                          "style": "solid", "label": f"Avg entry ${avg_price:.2f}"})
            for pct, label in [(0.02, "+2%"), (0.05, "+5%"), (0.10, "+10%"),
                               (0.15, "+15%"), (0.20, "+20%")]:
                lines.append({"price": round(avg_price * (1 + pct), 2),
                               "color": "rgba(0,229,255,0.5)", "width": 1,
                               "style": "dashed", "label": label})

        # Append today's live bar if the last bar is not from today
        try:
            import datetime as _dt
            today_date = _dt.datetime.now(_dt.timezone.utc).date()
            fi = ticker.fast_info
            live_price = fi.last_price
            if live_price and live_price > 0 and ohlcv:
                last_bar_date = _dt.date.fromtimestamp(ohlcv[-1]["time"])
                if last_bar_date < today_date:
                    today_ts = int(_dt.datetime(today_date.year, today_date.month, today_date.day,
                                                14, 30, tzinfo=_dt.timezone.utc).timestamp())
                    ohlcv.append({
                        "time":   today_ts,
                        "open":   round(float(fi.open or live_price), 2),
                        "high":   round(float(fi.day_high or live_price), 2),
                        "low":    round(float(fi.day_low  or live_price), 2),
                        "close":  round(float(live_price), 2),
                        "volume": int(fi.last_volume or 0),
                    })
        except Exception:
            pass

        return JSONResponse({"ohlcv": ohlcv, "lines": lines, "sr_lines": sr_lines,
                             "trendlines": trendlines, "symbol": sym,
                             "mrh_price": mrh_price, "avg_price": avg_price})
    except Exception as e:
        logger.warning(f"Chart data error for {sym}: {e}")
        return JSONResponse({"ohlcv": [], "lines": [], "symbol": sym})


@app.get("/performance", response_class=HTMLResponse)
def performance_page(request: Request, refresh: int = 0):
    import performance
    return templates.TemplateResponse(request, "performance.html", {"perf": performance.build(force=bool(refresh))})


@app.get("/api/today")
def api_today():
    """Actions and price ladders for the dashboard (sync: looks up prices)."""
    return insights.today()


@app.get("/insights", response_class=HTMLResponse)
def insights_page(request: Request, test: str = ""):
    return templates.TemplateResponse(request, "insights.html", {
        **insights.page(),
        "email_method": alerts.email_method(), "email_to": alerts.ALERT_EMAIL,
        "recent_alerts": db.get_recent_alerts(10), "test_result": test,
    })


@app.post("/alerts/test")
def alerts_test():
    sent, error = alerts.deliver("VAX DCA test email",
                                 f'<p>Alerts are working. <a href="{alerts.app_url()}">Open the app</a></p>')
    return RedirectResponse("/insights?test=" + ("ok" if sent else quote(error)) + "#alerts", status_code=303)


@app.get("/api/portfolio")
async def api_portfolio():
    """Figures for the compact portfolio strip shown on every page (prices are applied client-side)."""
    accounts = db.get_accounts()
    holdings = []
    held = set()
    for acc in accounts:
        for sym in db.get_invested_symbols(account_id=acc["id"]):
            held.add(sym)
            summ = analysis.compute_position_summary(db.get_positions(sym, account_id=acc["id"]))
            holdings.append({"symbol": sym, "shares": summ.get("total_shares", 0) or 0,
                             "cost_gbp": summ.get("total_gbp_invested", 0) or 0})
    closed = db.get_closed_trades(limit=100000)
    with_dep = [a for a in accounts if db.get_deposits(a["id"])]
    signals = [w for w in db.get_watchlist()
               if w.get("signal_status") in ("ready", "approaching", "entry_zone") and w["symbol"] not in held]
    return JSONResponse({
        "deposited": sum(d["amount_gbp"] for a in with_dep for d in db.get_deposits(a["id"])),
        "deposit_list": [[d["deposit_date"][:10], d["amount_gbp"]] for a in with_dep for d in db.get_deposits(a["id"])],
        "interest": sum(i["amount_gbp"] for a in with_dep for i in db.get_interest(a["id"])),
        "realised": sum(t["profit_gbp"] for t in closed),
        "num_closed": len(closed),
        "num_wins": sum(1 for t in closed if t["profit_gbp"] > 0),
        "slots": sum(a["num_positions"] for a in (with_dep or accounts)),
        "signals": len(signals),
        "fx": fetcher.get_gbp_usd(),
        "holdings": holdings,
        "pending": [{"symbol": o["symbol"], "shares": o["shares"], "limit": o["limit_price_usd"]}
                    for o in db.get_buy_orders()],
    })


_price_cache: dict = {}  # symbol -> (fetched_at, data)
_PRICE_TTL = 30


def _fetch_price(sym: str) -> dict:
    import time
    import yfinance as yf
    hit = _price_cache.get(sym)
    if hit and time.time() - hit[0] < _PRICE_TTL:
        return hit[1]
    try:
        fi = yf.Ticker(sym).fast_info
        price = fi.last_price
        prev = fi.previous_close
        change_pct = ((price - prev) / prev * 100) if prev and price else None
        data = {
            "price":      round(float(price), 2) if price else None,
            "prev_close": round(float(prev),  2) if prev  else None,
            "change_pct": round(change_pct,   2) if change_pct is not None else None,
            "day_high":   round(float(fi.day_high), 2) if fi.day_high else None,
            "day_low":    round(float(fi.day_low),  2) if fi.day_low  else None,
        }
        _price_cache[sym] = (time.time(), data)
        return data
    except Exception as e:
        return {"price": None, "error": str(e)}


@app.get("/api/prices")
def api_prices(symbols: str = Query(...)):
    """Current price + day change for comma-separated symbols.

    A plain `def` so FastAPI runs it in a worker thread: the slow yfinance calls
    no longer freeze every other page load. Symbols are fetched in parallel and
    cached for 30s so the dashboard and the portfolio strip share the lookups.
    """
    from concurrent.futures import ThreadPoolExecutor
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(syms)))) as ex:
        return JSONResponse(dict(zip(syms, ex.map(_fetch_price, syms))))


@app.get("/api/stock/{symbol}")
async def api_stock(symbol: str):
    sym = symbol.upper()
    stock = db.get_stock(sym)
    item = db.get_watchlist_item(sym)
    positions = db.get_positions(sym)
    return {
        "stock": stock,
        "watchlist": item,
        "positions": positions,
        "summary": analysis.compute_position_summary(positions),
    }
