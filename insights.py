"""Today's actions, price ladders, what-if figures, trade scorecard and risk checks."""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import analysis
import database as db
import fetcher
from config import CALCULATORS, FULLY_INVESTED

logger = logging.getLogger(__name__)

_memo: dict = {}


def _cached(key, ttl, fn):
    hit = _memo.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = fn()
    _memo[key] = (time.time(), value)
    return value


def _d(s) -> date:
    return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()


def _history(symbol: str, start: date) -> dict:
    """{date: close} from `start` to now."""
    def load():
        import yfinance as yf
        try:
            h = yf.Ticker(symbol).history(start=start.isoformat(), auto_adjust=False)
            return {i.date(): float(c) for i, c in h["Close"].dropna().items()}
        except Exception as e:  # noqa: BLE001
            logger.warning("history failed for %s: %s", symbol, e)
            return {}
    # Keyed on the last close too, so a part-day price is never reused as a close
    return _cached(("hist", symbol, start, _closed_days()), 1800, load)


def _results_date(symbol: str):
    def load():
        import yfinance as yf
        try:
            dates = (yf.Ticker(symbol).calendar or {}).get("Earnings Date") or []
            upcoming = [x for x in dates if x >= date.today()]
            return min(upcoming) if upcoming else None
        except Exception:  # noqa: BLE001
            return None
    return _cached(("results", symbol), 12 * 3600, load)


def _price(symbol: str, fallback=None):
    def load():
        return fetcher.fetch_current_price(symbol)
    return _cached(("price", symbol), 60, load) or fallback


def _closed_days():
    """Latest date whose daily close is final (the US market shuts at 16:00 New York)."""
    now = datetime.now(ZoneInfo("America/New_York"))
    return now.date() if now.hour >= 16 else now.date() - timedelta(days=1)


def stop_at(avg: float, pct: int) -> float:
    """Stop to hold once a day has closed pct% above the average: 2% above
    the average at +10%, then 7.5 points under each further 5% milestone."""
    return avg * (1.02 if pct == 10 else 1 + (pct - 7.5) / 100)


def _reached(avg: float, closes: list) -> int:
    """Highest 5% milestone (10 or more) any daily close has passed, else 0."""
    best = max(closes) / avg - 1 if avg and closes else 0
    pct = 5 * int((best + 1e-9) // 0.05)
    return pct if pct >= 10 else 0


def suggested_stop(avg: float, closes: list):
    pct = _reached(avg, closes)
    return stop_at(avg, pct) if pct else None


def next_milestone(avg: float, closes: list, stop_order=None):
    """(pct, price, new stop) for the next close that would raise your stop."""
    pct = max(_reached(avg, closes) + 5, 10)
    while stop_order and stop_at(avg, pct) <= stop_order * 1.005:
        pct += 5
    return pct, avg * (1 + pct / 100), stop_at(avg, pct)


def rebound(symbol: str, mrh, avg: float):
    """What the last five years' recoveries suggest for the current fall."""
    df = fetcher.fetch_price_history(symbol)
    if df is None or len(df) < 60:
        return None
    done = sorted(r["rise_pct"] for r in analysis.find_rises_after_falls(df) if not r["ongoing"])
    if not done:
        return None
    mid = len(done) // 2
    typical = done[mid] if len(done) % 2 else (done[mid - 1] + done[mid]) / 2
    out = {"count": len(done), "low_rise": done[0], "typical": typical, "high_rise": done[-1]}
    # This fall's low: the lowest price since the high the plan is built on
    at_high = df.index[df["High"] >= mrh * 0.998] if mrh else []
    if len(at_high):
        low = float(df.loc[at_high[-1]:, "Low"].min())
        out.update(low=low, reach=low * (1 + typical), reach_on_avg=low * (1 + typical) / avg - 1)
    return out


def money() -> dict:
    accounts = db.get_accounts()
    with_dep = [a for a in accounts if db.get_deposits(a["id"])]
    deposits = [(_d(x["deposit_date"]), x["amount_gbp"]) for a in with_dep for x in db.get_deposits(a["id"])]
    interest = sum(i["amount_gbp"] for a in with_dep for i in db.get_interest(a["id"]))
    closed = db.get_closed_trades(limit=100000)
    return {
        "accounts": accounts, "deposits": deposits, "closed": closed,
        "deposited": sum(a for _, a in deposits), "interest": interest,
        "realised": sum(t["profit_gbp"] for t in closed),
        "slots": sum(a["num_positions"] for a in (with_dep or accounts)),
    }


def holdings() -> list:
    """One record per open position, with its plan, orders and price ladder."""
    orders = db.get_pending_orders()
    out = []
    for acc in db.get_accounts():
        for sym in db.get_invested_symbols(account_id=acc["id"]):
            entries = db.get_positions(sym, account_id=acc["id"])
            shares = sum(p["shares_bought"] for p in entries)
            if not shares:
                continue
            avg = sum(p["amount_usd"] for p in entries) / shares
            cost = sum(p["amount_gbp"] for p in entries)
            w = db.get_watchlist_item(sym) or {}
            stock = db.get_stock(sym) or {}
            price = _price(sym, w.get("current_price")) or avg
            # The plan stays anchored to the high used when you first bought
            first = min(entries, key=lambda p: p["entry_date"])
            mrh = first.get("mrh_used") or w.get("mrh_price")
            calc = w.get("calculator_pct")
            last_buy = max(_d(p["entry_date"]) for p in entries)
            closes = [c for d, c in _history(sym, last_buy).items() if last_buy <= d <= _closed_days()]
            mine = [o for o in orders if o["symbol"] == sym and o["account_id"] == acc["id"]]
            levels = []
            if mrh and calc in CALCULATORS:
                plan = CALCULATORS[calc]["entries"]
                # Place each buy on the deepest level the price paid had passed: the level
                # label saved with it can date from an older high or calculator
                bought = {analysis.step_reached(p["entry_price_usd"], mrh, plan) for p in entries}
                # Once the whole budget is in there is nothing left to buy, so every level is done
                if cost >= FULLY_INVESTED * acc["total_fund_gbp"] / acc["num_positions"]:
                    bought = set(plan)
                for lv in plan:
                    px = mrh * (1 + lv)
                    filled = lv in bought
                    pending = any(o["order_type"] == "buy" and abs(o["limit_price_usd"] / px - 1) < 0.015 for o in mine)
                    levels.append({"level": int(round(-lv * 100)), "price": round(px, 2),
                                   "state": "filled" if filled else "order" if pending else "open"})
            stop_order = max((o["limit_price_usd"] for o in mine if o["order_type"] == "stop"), default=None)
            stop = suggested_stop(avg, closes)
            pct, milestone, new_stop = next_milestone(avg, closes, stop_order)
            out.append({
                "symbol": sym, "account_id": acc["id"], "account": acc["name"],
                "sector": stock.get("sector"), "industry": stock.get("industry"),
                "shares": shares, "cost_gbp": cost, "avg": round(avg, 2), "price": round(price, 2),
                "gain": price / avg - 1, "mrh": mrh, "calc": calc, "levels": levels,
                "target": round(milestone, 2), "target_pct": pct, "next_stop": round(new_stop, 2),
                "stop_order": stop_order, "stop_suggested": round(stop, 2) if stop else None,
                "buy_orders": [o for o in mine if o["order_type"] == "buy"],
                "rebound": rebound(sym, mrh, avg),
            })
    return out


def ready_list(held: list) -> list:
    held_syms = {h["symbol"] for h in held}
    industries = {h["industry"]: h["symbol"] for h in held if h["industry"]}
    out = []
    for w in db.get_watchlist():
        if w.get("signal_status") != "ready" or w["symbol"] in held_syms:
            continue
        stock = db.get_stock(w["symbol"]) or {}
        out.append({"symbol": w["symbol"], "sector": stock.get("sector"),
                    "drop": w.get("current_drop_pct"), "calc": w.get("calculator_pct"),
                    "clash": industries.get(stock.get("industry")),
                    "passes": bool(stock.get("fundamental_pass"))})
    return out


def today() -> dict:
    """Everything the dashboard's Today panel and price ladders need."""
    held = holdings()
    m = money()
    free = m["slots"] - len(held)
    ready = ready_list(held)
    buys = [o for o in db.get_pending_orders() if o["order_type"] == "buy"]
    fx = fetcher.get_gbp_usd()
    cash = m["deposited"] + m["realised"] + m["interest"] - sum(h["cost_gbp"] for h in held)
    available = cash - sum(o["shares"] * o["limit_price_usd"] / fx for o in buys)
    actions = []

    def add(kind, symbol, title, detail):
        actions.append({"kind": kind, "symbol": symbol, "title": title, "detail": detail})

    for h in held:
        s, sym = h["stop_suggested"], h["symbol"]
        if h["stop_order"] and h["price"] <= h["stop_order"]:
            add("stop", sym, f"{sym} is at or below your ${h['stop_order']:,.2f} stop",
                "Check in Trading 212 whether it sold, then record the sale.")
        elif s and (not h["stop_order"] or s > h["stop_order"] * 1.005):
            if s < h["price"]:
                add("stop", sym, f"{'Raise' if h['stop_order'] else 'Set'} the {sym} stop to ${s:,.2f}",
                    "It has closed at least 10% above your average since your last buy.")
            else:
                add("stop", sym, f"{sym} closed 10% up, then fell back below ${s:,.2f}",
                    "A stop can't be placed above the current price. Decide whether to sell or hold.")
        if h["gain"] >= 0.10:
            add("sell", sym, f"{sym} is up {h['gain'] * 100:.1f}%: at or past your +10% price",
                "Sell if you need the slot or cash for a ready stock. Otherwise let it ride with a stop.")
    for r in ready:
        notes = [f"{r['drop'] * 100:.1f}% below its high" if r["drop"] is not None else ""]
        notes.append(f"same industry as {r['clash']}" if r["clash"] else
                     "you have a free slot" if free > 0 else "no free slot")
        if not r["passes"]:
            notes.append("does not pass every fundamental")
        add("ready", r["symbol"], f"{r['symbol']} is ready ({r['calc']}% calculator)", " · ".join(x for x in notes if x))

    held_keys = {(h["symbol"], h["account_id"]) for h in held}
    for o in db.get_pending_orders():
        key, sym = (o["symbol"], o["account_id"]), o["symbol"]
        if o["order_type"] != "buy" and key not in held_keys:
            add("cancel", sym, f"Cancel the {sym} sell order at ${o['limit_price_usd']:,.2f}", "You no longer hold it.")
        elif o["order_type"] == "buy":
            h = next((x for x in held if (x["symbol"], x["account_id"]) == key), None)
            if h and h["levels"] and not any(abs(o["limit_price_usd"] / l["price"] - 1) < 0.015 for l in h["levels"]):
                add("cancel", sym, f"Check the {sym} buy order at ${o['limit_price_usd']:,.2f}",
                    f"It doesn't match a level on the {h['calc']}% plan.")
            elif not h and any(t["symbol"] == sym for t in m["closed"]):
                add("cancel", sym, f"Cancel the {sym} buy order at ${o['limit_price_usd']:,.2f}",
                    "You've closed that trade.")
    for sym in sorted({h["symbol"] for h in held} | {r["symbol"] for r in ready}):
        when = _results_date(sym)
        if when and (when - date.today()).days <= 14:
            add("results", sym, f"{sym} reports results on {when.day} {when:%b}", "Prices can jump either way.")
    if available < 0:
        add("cancel", "", f"Your buy orders need £{-available:,.0f} more than your cash",
            "Cancel an order or check the list on Import Trades.")

    order = {"stop": 0, "sell": 1, "cancel": 2, "ready": 3, "results": 4}
    actions.sort(key=lambda a: order[a["kind"]])
    return {"actions": actions, "holdings": held, "cash": cash, "available": available, "free_slots": max(free, 0)}


def scorecard(m: dict, held: list) -> dict:
    closed = m["closed"]
    days = [max((_d(t["sell_date"]) - _d(t["first_entry_date"])).days, 1) for t in closed if t.get("first_entry_date")]
    pcts = [t["profit_pct"] for t in closed if t.get("profit_pct") is not None]
    timed = [t for t in closed if t.get("first_entry_date") and t.get("profit_pct") is not None]
    held_days = sum(max((_d(t["sell_date"]) - _d(t["first_entry_date"])).days, 1) for t in timed)
    out = {
        "trades": len(closed), "wins": sum(1 for t in closed if t["profit_gbp"] > 0),
        "profit": m["realised"], "avg_pct": sum(pcts) / len(pcts) if pcts else None,
        "avg_days": sum(days) / len(days) if days else None,
        "per_100": sum(t["profit_pct"] for t in timed) / held_days * 100 if held_days else None,
        "you": None, "market": None,
    }
    if not m["deposits"]:
        return out
    # Same deposits, same days, put into an S&P 500 tracker instead (in pounds)
    start = min(d for d, _ in m["deposits"]) - timedelta(days=10)
    spx, fx_hist = _history("^GSPC", start), _history("GBPUSD=X", start)

    def on(series, d):
        keys = [k for k in series if k <= d]
        return series[max(keys)] if keys else None

    fx = fetcher.get_gbp_usd()
    now_spx = on(spx, date.today())
    total = 0.0
    for d, amount in m["deposits"]:
        p, r = on(spx, d), on(fx_hist, d)
        if not (p and r and now_spx and fx):
            return out
        total += amount * r / p * now_spx / fx
    value = (m["deposited"] + m["realised"] + m["interest"]
             + sum(h["shares"] * h["price"] / fx - h["cost_gbp"] for h in held))
    out["you"] = value - m["deposited"]
    out["market"] = total - m["deposited"]
    out["deposited"] = m["deposited"]
    return out


def risks(held: list, ready: list) -> dict:
    total = sum(h["cost_gbp"] for h in held) or 1
    sectors: dict = {}
    for h in held:
        s = sectors.setdefault(h["sector"] or "Unknown", {"cost": 0.0, "symbols": []})
        s["cost"] += h["cost_gbp"]
        s["symbols"].append(h["symbol"])
    rows = [{"sector": k, "share": v["cost"] / total, "symbols": v["symbols"]} for k, v in sectors.items()]
    rows.sort(key=lambda r: -r["share"])
    notes = []
    for r in rows:
        if len(r["symbols"]) >= 3 or (len(held) > 2 and r["share"] > 0.6):
            notes.append(f"{r['share'] * 100:.0f}% of your invested money is in {r['sector']} "
                         f"({', '.join(r['symbols'])}), so one bad week for the sector hits them together.")
    industries: dict = {}
    for h in held:
        industries.setdefault(h["industry"], []).append(h["symbol"])
    for ind, syms in industries.items():
        if ind and len(set(syms)) > 1:
            notes.append(f"{' and '.join(syms)} are both in {ind}: your rule is one per industry.")
    results = []
    for sym in sorted({h["symbol"] for h in held} | {r["symbol"] for r in ready}):
        when = _results_date(sym)
        if when:
            results.append({"symbol": sym, "date": when, "days": (when - date.today()).days,
                            "held": any(h["symbol"] == sym for h in held)})
    results.sort(key=lambda x: x["date"])
    return {"sectors": rows, "notes": notes, "results": results}


def what_if(held: list) -> dict:
    """Inputs for the price-drop slider (the sums are done in the browser)."""
    m = money()
    stocks: dict = {}
    for h in held:
        s = stocks.setdefault(h["symbol"], {"symbol": h["symbol"], "price": h["price"], "shares": 0.0,
                                            "stop": None, "buys": []})
        s["shares"] += h["shares"]
        if h["stop_order"]:
            s["stop"] = h["stop_order"]
    for o in db.get_buy_orders():
        s = stocks.get(o["symbol"])
        if not s:
            price = _price(o["symbol"]) or o["limit_price_usd"]
            s = stocks[o["symbol"]] = {"symbol": o["symbol"], "price": price, "shares": 0.0, "stop": None, "buys": []}
        s["buys"].append({"shares": o["shares"], "limit": o["limit_price_usd"]})
    cash = m["deposited"] + m["realised"] + m["interest"] - sum(h["cost_gbp"] for h in held)
    return {"cash": cash, "fx": fetcher.get_gbp_usd(), "stocks": list(stocks.values())}


def page() -> dict:
    held = holdings()
    m = money()
    ready = ready_list(held)
    return {"score": scorecard(m, held), "risk": risks(held, ready), "whatif": what_if(held)}


def heatmap(items: list, held: set) -> list:
    """Watchlist tiles ordered by how close each stock is to ready."""
    out = []
    for w in items:
        drop, calc = w.get("current_drop_pct"), w.get("calculator_pct")
        if drop is None or not calc:
            continue
        gap = calc / 200.0 - drop       # further fall needed; zero or below means ready
        band = "ready" if gap <= 0 else "near" if gap <= 0.05 else "mid" if gap <= 0.10 else "far"
        out.append({"symbol": w["symbol"], "gap": gap, "drop": drop, "band": band, "held": w["symbol"] in held})
    out.sort(key=lambda x: x["gap"])
    return out
