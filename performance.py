"""Portfolio performance over time, anchored to the date of the first deposit.

The app only stores trades, deposits and interest, not daily snapshots, so past
values are rebuilt: holdings on each day (from the trade log) x that day's
closing price and GBP/USD rate (from yfinance), plus cash. Identity used:

    portfolio = deposits + interest + realised + (open value - open cost)

so   P&L = realised + unrealised + interest  (deposits are not profit).
"""
from __future__ import annotations

import calendar
import logging
import time
from datetime import date, datetime, timedelta

import database as db

logger = logging.getLogger(__name__)
_cache: dict = {"at": 0.0, "data": None}
_TTL = 600


def _d(s: str) -> date:
    return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()


def add_months(anchor: date, k: int) -> date:
    """anchor + k months, always counted from the anchor day (clamped for short months)."""
    m = anchor.month - 1 + k
    y, m = anchor.year + m // 12, m % 12 + 1
    return date(y, m, min(anchor.day, calendar.monthrange(y, m)[1]))


def _history(symbols: list[str], start: date) -> dict:
    """symbol -> {date: close}, plus 'FX' -> {date: USD per GBP}. Forward-filled by the caller."""
    import yfinance as yf
    out: dict = {}
    for sym in symbols + ["GBPUSD=X"]:
        try:
            h = yf.Ticker(sym).history(start=(start - timedelta(days=10)).isoformat(), auto_adjust=False)
            out["FX" if sym == "GBPUSD=X" else sym] = {i.date(): float(c) for i, c in h["Close"].dropna().items()}
        except Exception as e:  # noqa: BLE001
            logger.warning("history failed for %s: %s", sym, e)
            out["FX" if sym == "GBPUSD=X" else sym] = {}
    return out


def _filled(series: dict, days: list[date]) -> dict:
    """Forward-fill a sparse date->value map over `days` (back-fill the very start)."""
    keys = sorted(series)
    out, last, i = {}, None, 0
    for d in days:
        while i < len(keys) and keys[i] <= d:
            last = series[keys[i]]
            i += 1
        out[d] = last
    first = next((v for v in out.values() if v is not None), None)
    return {d: (v if v is not None else first) for d, v in out.items()}


def _signature() -> tuple:
    """Changes whenever trades, deposits or interest do, so the cache is never stale after an edit."""
    with db.get_conn() as conn:
        return tuple(tuple(conn.execute(f"SELECT COUNT(*), COALESCE(SUM(id), 0) FROM {t}").fetchone())
                     for t in ("deposits", "interest", "positions", "closed_trades"))


def build(force: bool = False) -> dict:
    sig = _signature()
    if not force and _cache["data"] and _cache.get("sig") == sig and time.time() - _cache["at"] < _TTL:
        return _cache["data"]

    accounts = db.get_accounts()
    deposits = [(_d(x["deposit_date"]), x["amount_gbp"]) for a in accounts for x in db.get_deposits(a["id"])]
    if not deposits:
        return {"anchor": None}
    interest = [(_d(x["interest_date"]), x["amount_gbp"]) for a in accounts
                if db.get_deposits(a["id"]) for x in db.get_interest(a["id"])]
    anchor = min(d for d, _ in deposits)
    today = datetime.utcnow().date()

    buys = [(_d(p["entry_date"]), p["symbol"], p["shares_bought"], p["amount_gbp"]) for p in db.get_positions()]
    with db.get_conn() as conn:
        buys += [(_d(r["entry_date"]), r["symbol"], r["shares_bought"], r["amount_gbp"])
                 for r in conn.execute("SELECT * FROM closed_entries").fetchall() if r["entry_date"]]
    sells = [(_d(t["sell_date"]), t["symbol"], t["shares_sold"], t["cost_gbp"], t["profit_gbp"])
             for t in db.get_closed_trades(limit=100000)]

    symbols = sorted({b[1] for b in buys})
    days = [anchor + timedelta(days=i) for i in range((today - anchor).days + 1)]
    hist = _history(symbols, anchor)
    px = {s: _filled(hist.get(s, {}), days) for s in symbols}
    fx = _filled(hist.get("FX", {}), days)

    state = {}
    for d in days:
        dep = sum(a for x, a in deposits if x <= d)
        intr = sum(a for x, a in interest if x <= d)
        real = sum(s[4] for s in sells if s[0] <= d)
        cost = sum(b[3] for b in buys if b[0] <= d) - sum(s[3] for s in sells if s[0] <= d)
        value = 0.0
        for sym in symbols:
            sh = sum(b[2] for b in buys if b[1] == sym and b[0] <= d) - sum(s[2] for s in sells if s[1] == sym and s[0] <= d)
            if sh > 1e-6:
                p, r = px[sym][d], fx[d]
                value += sh * p / r if p and r else 0.0
        unreal = value - cost
        state[d] = {"dep": dep, "int": intr, "real": real, "cost": cost, "value": value, "unreal": unreal,
                    "portfolio": dep + intr + real + unreal, "profit": intr + real + unreal}

    zero = {k: 0.0 for k in ("dep", "int", "real", "cost", "value", "unreal", "portfolio", "profit")}

    def at(d):
        return zero if d < anchor else state[min(d, today)]

    def periods(kind: str):
        starts, k = [], 0
        while True:
            s = {"day": anchor + timedelta(days=k), "week": anchor + timedelta(days=7 * k),
                 "month": add_months(anchor, k), "quarter": add_months(anchor, 3 * k),
                 "year": add_months(anchor, 12 * k)}[kind]
            if s > today:
                break
            starts.append(s)
            k += 1
        rows = []
        for i, s in enumerate(starts):
            nxt = {"day": s + timedelta(days=1), "week": s + timedelta(days=7),
                   "month": add_months(anchor, i + 1), "quarter": add_months(anchor, 3 * (i + 1)),
                   "year": add_months(anchor, 12 * (i + 1))}[kind]
            end = nxt - timedelta(days=1)
            a, b = at(s - timedelta(days=1)), at(min(end, today))
            deps = b["dep"] - a["dep"]
            pnl = b["profit"] - a["profit"]
            base = a["portfolio"] + deps
            rows.append({
                "start": s, "end": end, "current": end >= today, "days": (min(end, today) - s).days + 1,
                "start_value": a["portfolio"], "deposits": deps, "end_value": b["portfolio"],
                "end_dep": b["dep"], "end_date": min(end, today),
                "realised": b["real"] - a["real"], "unrealised": b["unreal"] - a["unreal"],
                "interest": b["int"] - a["int"], "pnl": pnl, "pct": (pnl / base * 100) if base > 0 else None,
            })
        return rows[::-1]

    tables = {k: periods(k) for k in ("day", "week", "month", "quarter", "year")}
    series = {}
    for k, rows in tables.items():
        chrono = rows[::-1]
        series[k] = {"labels": [r["end_date"].isoformat() for r in chrono],
                     "value": [round(r["end_value"], 2) for r in chrono],
                     "deposited": [round(r["end_dep"], 2) for r in chrono]}
    # A "stage" runs from one deposit date to the day before the next, so growth is
    # only ever measured on the money that was actually in the account at the time.
    dep_dates = sorted({d for d, _ in deposits if d <= today})
    stages = []
    for i, s in enumerate(dep_dates):
        current = i == len(dep_dates) - 1
        end = today if current else dep_dates[i + 1] - timedelta(days=1)
        a, b = at(s - timedelta(days=1)), at(end)
        amount = sum(x for d, x in deposits if d == s)
        base = a["portfolio"] + amount
        pnl = b["profit"] - a["profit"]
        stages.append({
            "date": s.isoformat(), "amount": round(amount, 2), "current": current,
            "days_in": (today - s).days, "stage_days": ((today if current else dep_dates[i + 1]) - s).days,
            "money_at_work": round(b["dep"], 2), "start_value": round(a["portfolio"], 2),
            "start_profit": round(a["profit"], 2), "pnl": round(pnl, 2),
            "pct": (pnl / base * 100) if base > 0 else None,
        })

    data = {
        "stages": stages,
        "anchor": anchor, "today": today, "days_running": (today - anchor).days + 1,
        "now": state[today], "total_pct": (state[today]["profit"] / state[today]["dep"] * 100) if state[today]["dep"] else 0,
        "tables": tables, "series": series,
        "chart": {"labels": [d.isoformat() for d in days],
                  "value": [round(state[d]["portfolio"], 2) for d in days],
                  "deposited": [round(state[d]["dep"], 2) for d in days]},
        "built_at": datetime.utcnow().strftime("%H:%M UTC"),
    }
    _cache.update(at=time.time(), data=data, sig=sig)
    return data
