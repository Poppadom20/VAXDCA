"""Read Trading 212 history / order screenshots and turn them into trade rows.

Extraction uses Claude vision via the Anthropic Messages API (plain `requests`,
no extra dependency). Needs ANTHROPIC_API_KEY in the environment / .env.
Nothing is written to the database here — the caller shows a preview first.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re

import requests
from datetime import datetime

import analysis
import database as db
import fetcher

logger = logging.getLogger(__name__)

API_URL = "https://api.anthropic.com/v1/messages"
MODEL = os.getenv("TRADE_IMPORT_MODEL", "claude-sonnet-5-5")

PROMPT = """These are screenshots from the Trading 212 web app (History list and/or a single order's detail panel).
Extract every FILLED share trade you can see. Also extract deposits (e.g. "Inbound SIPP Transfer", "Deposit") as side "deposit". Also extract each "Interest on cash" row as side "interest" (amount_gbp = the positive amount; date from the day heading it sits under; "Today" and "Yesterday" headings mean {today} and the day before). Also extract each row of a "Pending orders" list (e.g. "Buy Mueller Industries · 224.23 · LIMIT @ $42.67") as side "pending" for a Buy order, "pending_stop" for a Sell order marked STOP, or "pending_sell" for a Sell order marked LIMIT (read the Buy/Sell word and the STOP/LIMIT word carefully: a sell order must never be returned as "pending"): ticker, shares = the quantity, price_usd = the order price, amount_gbp = 0, date = {today}. Ignore dividends and anything Cancelled.

Return ONLY a JSON array, no prose. One object per trade:
{
  "side": "buy" | "sell" | "deposit" | "interest" | "pending" | "pending_stop" | "pending_sell",
  "ticker": for a deposit or interest use null; otherwise US ticker symbol (e.g. "RDDT" for Reddit, "NVDA" for Nvidia, "FSLR" for First Solar),
  "company": name as shown,
  "shares": number of shares (full precision as shown),
  "price_usd": fill price per share in USD if shown, else null,
  "amount_gbp": GBP total. For a buy use the positive amount spent; for a sell the amount received,
  "fx_rate": USD per £1 if shown (e.g. "£1 = $1.27710986" -> 1.27710986), else null,
  "date": "YYYY-MM-DD" (the fill/transaction date),
  "result_gbp": the green/red "Result" figure on a sell if shown, else null,
  "account": account label from the top-left (e.g. "SIPP") if visible, else null
}
A history list row shows only the company, GBP amount and share count; leave price_usd and fx_rate null there.
If the same trade appears in both a list row and a detail panel, return it once, using the detail panel's values.
"""


class ImportError_(Exception):
    pass


def _media_type(filename: str, data: bytes) -> str:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"GIF8":
        return "image/gif"
    raise ImportError_(f"{filename or 'file'} isn't a PNG, JPEG, WEBP or GIF image")


def extract_trades(images: list[tuple[str, bytes]]) -> list[dict]:
    """images: [(filename, bytes)] -> raw trade dicts from the model."""
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise ImportError_("ANTHROPIC_API_KEY is not set on the server, so screenshots can't be read yet.")
    content = []
    for name, data in images:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": _media_type(name, data),
            "data": base64.b64encode(data).decode(),
        }})
    content.append({"type": "text", "text": PROMPT.replace("{today}", datetime.utcnow().strftime("%Y-%m-%d"))})
    try:
        r = requests.post(
            API_URL,
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": content}]},
            timeout=120,
        )
    except requests.RequestException as e:
        raise ImportError_(f"Couldn't reach the Anthropic API: {e}")
    if r.status_code != 200:
        raise ImportError_(f"Anthropic API error {r.status_code}: {r.text[:200]}")
    body = r.json()
    text = "".join(b.get("text", "") for b in body.get("content", []))
    logger.info("Trade import model reply (stop=%s): %s", body.get("stop_reason"), text[:1500])
    data = _parse_json(text)
    if data is None:
        snippet = " ".join(text.split())[:240] or "(empty reply)"
        raise ImportError_(f"Couldn't read trades from the model's reply. It said: {snippet}")
    return data


def _parse_json(text: str):
    """Pull a list of trade dicts out of the model's reply, tolerating fences, prose and wrappers."""
    cleaned = re.sub(r"```(?:json)?", "", text)
    for opener, closer in (("[", "]"), ("{", "}")):
        start, end = cleaned.find(opener), cleaned.rfind(closer)
        if start == -1 or end <= start:
            continue
        try:
            val = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError:
            continue
        if isinstance(val, dict):
            for v in val.values():
                if isinstance(v, list):
                    return v
            return [val] if "side" in val else None
        if isinstance(val, list):
            return val
    return None


def _snap_level(price: float, mrh: float | None) -> float:
    """Deepest 10% level (-0.1 … -0.9) the price has passed; -0.1 if it is above them all."""
    if not mrh:
        return -0.2
    return analysis.step_reached(price, mrh, [-n / 10 for n in range(1, 10)]) or -0.1


def build_rows(raw: list[dict], default_account_id: int | None = None) -> list[dict]:
    """Normalise model output into editable preview rows, filling gaps and flagging problems."""
    accounts = db.get_accounts()
    if default_account_id:
        accounts = sorted(accounts, key=lambda a: a["id"] != default_account_id)
    live_fx = fetcher.get_gbp_usd()
    rows = []
    for t in raw:
        try:
            side = str(t.get("side", "")).lower()
            if side not in ("buy", "sell", "deposit", "interest", "pending", "pending_stop", "pending_sell"):
                continue
            symbol = str(t.get("ticker") or "").upper().strip()
            shares = float(t.get("shares") or 0) if side not in ("deposit", "interest") else 0.0
            amount_gbp = abs(float(t.get("amount_gbp") or 0)) if side.startswith("pending") else abs(float(t["amount_gbp"]))
        except (KeyError, TypeError, ValueError):
            continue
        notes = []
        if side in ("deposit", "interest"):
            acct = accounts[0]
            label = (t.get("account") or "").lower()
            for a in accounts:
                if label and a["name"].lower() in label:
                    acct = a
            date = str(t.get("date") or "")[:10]
            dup = (db.deposit_exists if side == "deposit" else db.interest_exists)(acct["id"], date, amount_gbp)
            rows.append({
                "side": side, "symbol": "", "account_id": acct["id"], "shares": 0.0,
                "price_usd": 0.0, "amount_gbp": amount_gbp, "fx_rate": 0.0, "date": date,
                "result_gbp": None, "include": not dup,
                "notes": "Already recorded, left unticked" if dup else "",
            })
            continue
        if side.startswith("pending"):
            acct = accounts[0]
            label = (t.get("account") or "").lower()
            for a in accounts:
                if label and a["name"].lower() in label:
                    acct = a
            price = float(t.get("price_usd") or 0)
            dup = db.pending_exists(acct["id"], symbol, shares, price)
            note = "Reserves cash until it fills or you remove it" if side == "pending" else "Sell order: no cash set aside"
            # A "buy" for exactly the number of shares already held is almost always a sell order
            held = sum(p["shares_bought"] for p in db.get_positions(symbol, acct["id"]))
            if side == "pending" and held and abs(held - shares) <= held * 0.001:
                side = "pending_stop"
                note = "Matches your whole holding, so read as a sell stop. Change it if that is wrong"
            rows.append({
                "side": side, "symbol": symbol, "account_id": acct["id"], "shares": shares,
                "price_usd": price, "amount_gbp": round(shares * price / live_fx, 2), "fx_rate": round(live_fx, 6),
                "date": datetime.utcnow().strftime("%Y-%m-%d"), "result_gbp": None,
                "include": not dup,
                "notes": "Already recorded, left unticked" if dup else note,
            })
            continue
        fx = t.get("fx_rate")
        fx = float(fx) if fx else None
        price = t.get("price_usd")
        price = float(price) if price else None
        if price and not fx:
            fx = round(price * shares / amount_gbp, 8)
            notes.append("FX worked out from price")
        if not price:
            fx = fx or live_fx
            price = round(amount_gbp * fx / shares, 4)
            notes.append("Price worked out from £ amount and today's FX, so it is approximate")
        elif not fx:
            fx = live_fx

        acct = accounts[0]
        label = (t.get("account") or "").lower()
        for a in accounts:
            if label and a["name"].lower() in label:
                acct = a
        date = str(t.get("date") or "")[:10]

        w = db.get_watchlist_item(symbol) or {}
        locked = db.position_high(symbol, acct["id"]) if side == "buy" else None
        high = (locked or w.get("mrh_price")) if side == "buy" else None
        if locked:
            notes.append(f"Keeps this position's high of ${locked:,.2f}")
        elif side == "buy":
            notes.append("New position: check the high you traded from, it stays until you sell" if high
                         else "No high on file: enter the one you traded from")
        if not symbol or (not w and not db.get_stock(symbol)):
            notes.append("Symbol not in the app, check the ticker")

        if side == "buy":
            dup = db.position_exists(symbol, acct["id"], date, shares)
        else:
            dup = db.closed_trade_exists(symbol, acct["id"], date, shares)
            held = sum(p["shares_bought"] for p in db.get_positions(symbol, acct["id"]))
            if not held and not dup:
                notes.append("No open position to close in this account")
            elif held and shares > held * 1.005:
                notes.append(f"Selling more than the {held:.4f} shares held")
        if dup:
            notes.append("Already recorded, left unticked")
        rows.append({
            "side": side, "symbol": symbol, "account_id": acct["id"], "shares": shares,
            "price_usd": price, "amount_gbp": amount_gbp, "fx_rate": fx, "date": date,
            "mrh": round(high, 2) if high else None, "mrh_locked": bool(locked), "result_gbp": t.get("result_gbp"),
            "include": not dup, "notes": "; ".join(notes),
        })
    return rows


def apply_row(r: dict) -> str:
    """Write one confirmed row to the database. Returns a human summary."""
    sym = r["symbol"].upper()
    # Re-check at save time: the preview may have been opened before the same rows were saved elsewhere
    dup = {
        "deposit": lambda: db.deposit_exists(r["account_id"], r["date"], r["amount_gbp"]),
        "interest": lambda: db.interest_exists(r["account_id"], r["date"], r["amount_gbp"]),
        "buy": lambda: db.position_exists(sym, r["account_id"], r["date"], r["shares"]),
        "sell": lambda: db.closed_trade_exists(sym, r["account_id"], r["date"], r["shares"]),
        "pending": lambda: db.pending_exists(r["account_id"], sym, r["shares"], r["price_usd"]),
    }["pending" if r["side"].startswith("pending") else r["side"]]
    if dup():
        return f"Skipped {r['side']} {sym or ''} {r['date']} £{r['amount_gbp']:,.2f}: already recorded".replace("  ", " ")
    if r["side"].startswith("pending"):
        kind = {"pending": "buy", "pending_stop": "stop", "pending_sell": "sell"}[r["side"]]
        db.add_pending_order(r["account_id"], sym, r["shares"], r["price_usd"], kind)
        label = {"buy": "Pending buy", "stop": "Sell stop", "sell": "Sell limit"}[kind]
        return f"{label}: {r['shares']:g} {sym} at ${r['price_usd']:,.2f}" + (" (cash reserved)" if kind == "buy" else "")
    if r["side"] == "deposit":
        d = db.add_deposit(r["account_id"], r["amount_gbp"], r["date"], "Imported from screenshot")
        return (f"Deposited £{r['amount_gbp']:,.2f} into {d['account_name']}. "
                f"Fund £{d['fund_before']:,.2f} → £{d['fund_after']:,.2f}")
    if r["side"] == "interest":
        d = db.add_interest(r["account_id"], r["amount_gbp"], r["date"], "Imported from screenshot")
        return f"Interest £{r['amount_gbp']:,.2f} on {r['date']} added to {d['account_name']}"
    if r["side"] == "buy":
        w = db.get_watchlist_item(sym) or {}
        high = db.position_high(sym, r["account_id"]) or r.get("mrh") or w.get("mrh_price")
        level = _snap_level(r["price_usd"], high)
        db.add_position(
            symbol=sym, entry_level=level, entry_price_usd=r["price_usd"],
            shares_bought=r["shares"], amount_gbp=r["amount_gbp"],
            amount_usd=r["amount_gbp"] * r["fx_rate"], fx_rate=r["fx_rate"],
            entry_date=r["date"], notes="Imported from screenshot", account_id=r["account_id"],
            mrh_used=high,
        )
        return f"Bought {r['shares']:g} {sym} at ${r['price_usd']:,.2f} (£{r['amount_gbp']:,.2f}, {level*100:.0f}% entry" + (f", high ${high:,.2f})" if high else ")")
    t = db.record_sell(
        symbol=sym, account_id=r["account_id"], shares_sold=r["shares"],
        sell_price_usd=r["price_usd"], proceeds_gbp=r["amount_gbp"],
        fx_rate=r["fx_rate"], sell_date=r["date"], notes="Imported from screenshot",
    )
    sign = "+" if t["profit_gbp"] >= 0 else "-"
    text = (f"Sold {r['shares']:g} {sym} at ${r['price_usd']:,.2f} for £{r['amount_gbp']:,.2f}: "
            f"{sign}£{abs(t['profit_gbp']):,.2f} ({(t['profit_pct'] or 0)*100:+.1f}%)")
    if t.get("fund_after") is not None:
        text += f". {t['account_name']} fund £{t['fund_before']:,.2f} → £{t['fund_after']:,.2f}"
    return text


def blank_row() -> dict:
    """An empty row for manual entry."""
    from datetime import datetime
    acct = db.get_accounts()[0]
    return {
        "side": "buy", "symbol": "", "account_id": acct["id"], "shares": "", "price_usd": "",
        "amount_gbp": "", "fx_rate": round(fetcher.get_gbp_usd(), 6),
        "date": datetime.utcnow().strftime("%Y-%m-%d"), "mrh": None,
        "result_gbp": None, "include": True, "notes": "",
    }
