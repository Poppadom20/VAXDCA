import os
import sqlite3
import json
from datetime import datetime
from pathlib import Path

# VAX_DB_PATH env var lets Railway (or any host) point to a persistent volume.
# Falls back to the local vax.db in the project directory.
DB_PATH = Path(os.environ.get("VAX_DB_PATH", Path(__file__).parent / "vax.db"))


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _migrate(conn):
    """Add columns introduced after initial schema without dropping existing data."""
    new_cols = [
        ("watchlist", "manually_added",    "INTEGER DEFAULT 0"),
        ("stocks", "description",          "TEXT"),
        ("stocks", "industry",             "TEXT"),
        ("stocks", "website",              "TEXT"),
        ("stocks", "employees",            "INTEGER"),
        ("stocks", "analyst_consensus",    "TEXT"),
        ("stocks", "analyst_mean_score",   "REAL"),
        ("stocks", "analyst_count",        "INTEGER"),
        ("stocks", "analyst_target_mean",  "REAL"),
        ("stocks", "analyst_target_high",  "REAL"),
        ("stocks", "analyst_target_low",   "REAL"),
        ("stocks", "analyst_strong_buy",   "INTEGER"),
        ("stocks", "analyst_buy",          "INTEGER"),
        ("stocks", "analyst_hold",         "INTEGER"),
        ("stocks", "analyst_sell",         "INTEGER"),
        ("stocks", "analyst_strong_sell",  "INTEGER"),
        ("stocks", "first_trade_year",      "INTEGER"),
        ("stocks", "quick_ratio",           "REAL"),
        ("stocks", "current_ratio",         "REAL"),
    ]
    for table, col, col_type in new_cols:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
        except Exception:
            pass  # column already exists


def init_db():
    with get_conn() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            total_fund_gbp REAL NOT NULL,
            num_positions  INTEGER NOT NULL DEFAULT 4,
            color TEXT NOT NULL DEFAULT 'cyan',
            notes TEXT
        );

        CREATE TABLE IF NOT EXISTS stocks (
            symbol TEXT PRIMARY KEY,
            name TEXT,
            sector TEXT,
            market_cap_usd REAL,
            last_fundamental_check TEXT,
            roe REAL,
            roi REAL,
            roa REAL,
            eps_growth_ttm REAL,
            eps_next_yr_pct REAL,
            eps_5yr_pct REAL,
            peg_ratio REAL,
            debt_equity REAL,
            institutional_pct REAL,
            fundamental_pass INTEGER DEFAULT 0,
            fail_reasons TEXT
        );

        CREATE TABLE IF NOT EXISTS watchlist (
            symbol TEXT PRIMARY KEY,
            name TEXT,
            calculator_pct INTEGER,
            trough_confidence TEXT,
            num_troughs_found INTEGER,
            avg_historical_drop REAL,
            mrh_price REAL,
            mrh_date TEXT,
            current_price REAL,
            current_drop_pct REAL,
            signal_status TEXT DEFAULT 'no_mrh',
            last_price_check TEXT,
            added_at TEXT DEFAULT (datetime('now')),
            invested INTEGER DEFAULT 0,
            manually_added INTEGER DEFAULT 0,
            notes TEXT
        );

        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            account_id INTEGER NOT NULL DEFAULT 1,
            entry_level REAL NOT NULL,
            entry_price_usd REAL NOT NULL,
            shares_bought REAL NOT NULL,
            amount_gbp REAL NOT NULL,
            amount_usd REAL NOT NULL,
            fx_rate REAL NOT NULL,
            entry_date TEXT NOT NULL,
            notes TEXT,
            mrh_used REAL
        );

        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            alert_type TEXT NOT NULL,
            message TEXT,
            sent_at TEXT DEFAULT (datetime('now')),
            email_sent INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL DEFAULT 1,
            amount_gbp REAL NOT NULL,
            deposit_date TEXT NOT NULL,
            notes TEXT
        );

        CREATE TABLE IF NOT EXISTS interest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL DEFAULT 1,
            amount_gbp REAL NOT NULL,
            interest_date TEXT NOT NULL,
            notes TEXT
        );

        CREATE TABLE IF NOT EXISTS pending_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL DEFAULT 1,
            symbol TEXT NOT NULL,
            shares REAL NOT NULL,
            limit_price_usd REAL NOT NULL,
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS closed_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            closed_trade_id INTEGER,
            symbol TEXT NOT NULL,
            account_id INTEGER NOT NULL DEFAULT 1,
            entry_level REAL,
            entry_price_usd REAL,
            shares_bought REAL,
            amount_gbp REAL,
            fx_rate REAL,
            entry_date TEXT
        );

        CREATE TABLE IF NOT EXISTS closed_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            account_id INTEGER NOT NULL DEFAULT 1,
            shares_sold REAL NOT NULL,
            sell_price_usd REAL NOT NULL,
            proceeds_gbp REAL NOT NULL,
            cost_gbp REAL NOT NULL,
            profit_gbp REAL NOT NULL,
            profit_pct REAL,
            fx_rate REAL,
            sell_date TEXT NOT NULL,
            first_entry_date TEXT,
            notes TEXT
        );
        """)
        conn.commit()

    # Migrate existing positions table if columns are missing
    with get_conn() as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()]
        if "account_id" not in cols:
            conn.execute("ALTER TABLE positions ADD COLUMN account_id INTEGER NOT NULL DEFAULT 1")
        order_cols = [r[1] for r in conn.execute("PRAGMA table_info(pending_orders)").fetchall()]
        if "order_type" not in order_cols:     # 'buy' | 'stop' | 'sell'
            conn.execute("ALTER TABLE pending_orders ADD COLUMN order_type TEXT NOT NULL DEFAULT 'buy'")
        if "mrh_used" not in cols:
            conn.execute("ALTER TABLE positions ADD COLUMN mrh_used REAL")
        conn.commit()

    # Migrate stocks table with new company/analyst columns
    with get_conn() as conn:
        _migrate(conn)
        conn.commit()

    # Seed default accounts if none exist
    with get_conn() as conn:
        count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        if count == 0:
            conn.executemany(
                "INSERT INTO accounts (name, total_fund_gbp, num_positions, color, notes) VALUES (?,?,?,?,?)",
                [
                    ("SIPP",    85000.0, 4, "cyan",   "Self-Invested Personal Pension"),
                    ("Private", 5000.0,  4, "orange", "Private cash account"),
                ]
            )
            conn.commit()


# --- Accounts ---

def get_accounts():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()]


def get_account(account_id: int):
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        return dict(r) if r else None


def upsert_account(account_id: int, data: dict):
    keys = ["name", "total_fund_gbp", "num_positions", "color", "notes"]
    with get_conn() as conn:
        updates = {k: data[k] for k in keys if k in data}
        if updates:
            set_clause = ", ".join(f"{k}=:{k}" for k in updates)
            conn.execute(f"UPDATE accounts SET {set_clause} WHERE id=:id",
                         {"id": account_id, **updates})
            conn.commit()


# --- Stocks ---

def upsert_stock(symbol, data: dict):
    keys = ["name", "sector", "industry", "description", "website", "employees",
            "market_cap_usd", "last_fundamental_check",
            "roe", "roi", "roa", "eps_growth_ttm", "eps_next_yr_pct", "eps_5yr_pct",
            "peg_ratio", "debt_equity", "quick_ratio", "current_ratio", "institutional_pct", "fundamental_pass", "fail_reasons",
            "analyst_consensus", "analyst_mean_score", "analyst_count",
            "analyst_target_mean", "analyst_target_high", "analyst_target_low",
            "analyst_strong_buy", "analyst_buy", "analyst_hold",
            "analyst_sell", "analyst_strong_sell",
            "first_trade_year"]
    with get_conn() as conn:
        conn.execute(f"""
            INSERT INTO stocks (symbol, {', '.join(keys)})
            VALUES (:{', :'.join(['symbol'] + keys)})
            ON CONFLICT(symbol) DO UPDATE SET
            {', '.join(f'{k}=excluded.{k}' for k in keys)}
        """, {"symbol": symbol, **{k: data.get(k) for k in keys}})
        conn.commit()


def get_passing_stocks():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM stocks WHERE fundamental_pass=1 ORDER BY symbol"
        ).fetchall()]


def get_watch_candidates():
    """Stocks that failed fundamentals but pass the hard criteria (QR/CR/D/E) and PEG < 2.0.
    Python-side passes_for_watch() does the final at-most-2-growth-failures check."""
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("""
            SELECT * FROM stocks
            WHERE fundamental_pass=0
              AND (quick_ratio IS NULL OR quick_ratio >= 1.0)
              AND (current_ratio IS NULL OR current_ratio >= 2.0)
              AND (debt_equity IS NULL OR debt_equity < 0.35)
              AND (peg_ratio IS NULL OR peg_ratio < 2.0)
            ORDER BY symbol
        """).fetchall()]


def get_all_stocks():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM stocks ORDER BY fundamental_pass DESC, symbol"
        ).fetchall()]


def get_stock(symbol):
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM stocks WHERE symbol=?", (symbol,)).fetchone()
        return dict(r) if r else None


# --- Watchlist ---

def upsert_watchlist(symbol, data: dict):
    keys = ["name", "calculator_pct", "trough_confidence", "num_troughs_found",
            "avg_historical_drop", "mrh_price", "mrh_date", "current_price",
            "current_drop_pct", "signal_status", "last_price_check", "invested",
            "manually_added", "notes"]
    with get_conn() as conn:
        existing = conn.execute("SELECT symbol FROM watchlist WHERE symbol=?", (symbol,)).fetchone()
        if existing:
            updates = {k: data[k] for k in keys if k in data}
            if updates:
                set_clause = ", ".join(f"{k}=:{k}" for k in updates)
                conn.execute(f"UPDATE watchlist SET {set_clause} WHERE symbol=:symbol",
                             {"symbol": symbol, **updates})
        else:
            insert_data = {"symbol": symbol}
            insert_data.update({k: data.get(k) for k in keys})
            cols = ["symbol"] + [k for k in keys if k in data or data.get(k) is not None]
            conn.execute(
                f"INSERT INTO watchlist ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})",
                {c: insert_data.get(c) for c in cols}
            )
        conn.commit()


def get_watchlist():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM watchlist ORDER BY signal_status DESC, symbol"
        ).fetchall()]


def get_watchlist_item(symbol):
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM watchlist WHERE symbol=?", (symbol,)).fetchone()
        return dict(r) if r else None


def remove_from_watchlist(symbol):
    with get_conn() as conn:
        conn.execute("DELETE FROM watchlist WHERE symbol=?", (symbol,))
        conn.commit()


# --- Positions ---

def _position_high(conn, symbol: str, account_id: int = None):
    sql, args = "SELECT mrh_used FROM positions WHERE symbol=? AND mrh_used > 0", [symbol.upper()]
    if account_id is not None:
        sql, args = sql + " AND account_id=?", args + [account_id]
    row = conn.execute(sql + " ORDER BY entry_date, id LIMIT 1", args).fetchone()
    return row["mrh_used"] if row else None


def position_high(symbol: str, account_id: int = None):
    """The high an open position was entered on, kept until it is fully sold. None if not held."""
    with get_conn() as conn:
        return _position_high(conn, symbol, account_id)


def _set_position_high(conn, symbol: str, account_id: int, high: float):
    symbol = symbol.upper()
    conn.execute("UPDATE positions SET mrh_used=? WHERE symbol=? AND account_id=?", (high, symbol, account_id))
    # The watchlist row drives the chart, screener and signals, so it follows the position
    lead = _position_high(conn, symbol)
    conn.execute("""UPDATE watchlist SET mrh_date=CASE WHEN ABS(mrh_price-?)<0.005 THEN mrh_date END,
                    mrh_price=?, current_drop_pct=(?-current_price)/? WHERE symbol=?""",
                 (lead, lead, lead, lead, symbol))


def set_position_high(symbol: str, account_id: int, high: float):
    """Correct the high for a whole position: every buy in it shares one."""
    with get_conn() as conn:
        _set_position_high(conn, symbol, account_id, high)
        conn.commit()


def lock_position_highs(symbol: str, high: float):
    """Buys saved before highs were kept with them: fix them to the high shown for them today."""
    with get_conn() as conn:
        for r in conn.execute("SELECT DISTINCT account_id FROM positions WHERE symbol=?", (symbol,)).fetchall():
            if high and _position_high(conn, symbol, r["account_id"]) is None:
                _set_position_high(conn, symbol, r["account_id"], high)
        conn.commit()


def add_position(symbol, entry_level, entry_price_usd, shares_bought,
                 amount_gbp, amount_usd, fx_rate, entry_date, notes="", account_id=1,
                 mrh_used=None):
    """Record a buy. The first one sets the position's high; later ones keep it."""
    with get_conn() as conn:
        locked = _position_high(conn, symbol, account_id)
        if not mrh_used:
            w = conn.execute("SELECT mrh_price FROM watchlist WHERE symbol=?", (symbol,)).fetchone()
            mrh_used = w["mrh_price"] if w else None
        mrh_used = locked or mrh_used
        conn.execute("""
            INSERT INTO positions
            (symbol, account_id, entry_level, entry_price_usd, shares_bought,
             amount_gbp, amount_usd, fx_rate, entry_date, notes, mrh_used)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (symbol, account_id, entry_level, entry_price_usd, shares_bought,
              amount_gbp, amount_usd, fx_rate, entry_date, notes, mrh_used))
        conn.execute("UPDATE watchlist SET invested=1 WHERE symbol=?", (symbol,))
        if mrh_used:
            _set_position_high(conn, symbol, account_id, mrh_used)
        # A filled limit order is no longer pending: drop the matching one (same stock, ~same size)
        row = conn.execute(
            "SELECT id FROM pending_orders WHERE symbol=? AND account_id=? AND order_type='buy' "
            "AND ABS(shares-?) <= MAX(0.01, ?*0.01) ORDER BY ABS(limit_price_usd-?) LIMIT 1",
            (symbol, account_id, shares_bought, shares_bought, entry_price_usd or 0)).fetchone()
        if row:
            conn.execute("DELETE FROM pending_orders WHERE id=?", (row["id"],))
        conn.commit()


def add_pending_order(account_id: int, symbol: str, shares: float, limit_price_usd: float,
                      order_type: str = "buy") -> bool:
    """Record a pending order (buy, stop or sell). Returns False if an identical one is already recorded."""
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM pending_orders WHERE symbol=? AND account_id=? "
                        "AND ABS(shares-?)<0.01 AND ABS(limit_price_usd-?)<0.005",
                        (symbol.upper(), account_id, shares, limit_price_usd)).fetchone():
            return False
        conn.execute("INSERT INTO pending_orders (account_id, symbol, shares, limit_price_usd, created_at, order_type) "
                     "VALUES (?,?,?,?,?,?)", (account_id, symbol.upper(), shares, limit_price_usd,
                                              datetime.utcnow().strftime("%Y-%m-%d"), order_type))
        conn.commit()
        return True


def pending_exists(account_id: int, symbol: str, shares: float, limit_price_usd: float) -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM pending_orders WHERE symbol=? AND account_id=? "
                            "AND ABS(shares-?)<0.01 AND ABS(limit_price_usd-?)<0.005",
                            (symbol.upper(), account_id, shares, limit_price_usd)).fetchone() is not None


def get_pending_orders(account_id: int = None):
    with get_conn() as conn:
        q = "SELECT * FROM pending_orders" + (" WHERE account_id=?" if account_id else "") + " ORDER BY symbol, limit_price_usd DESC"
        return [dict(r) for r in conn.execute(q, (account_id,) if account_id else ()).fetchall()]


def set_pending_type(order_id: int, order_type: str):
    with get_conn() as conn:
        conn.execute("UPDATE pending_orders SET order_type=? WHERE id=?", (order_type, order_id))
        conn.commit()


def get_buy_orders():
    """Only buy orders set cash aside; stops and sell limits do not."""
    return [o for o in get_pending_orders() if o["order_type"] == "buy"]


def delete_pending_order(order_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM pending_orders WHERE id=?", (order_id,))
        conn.commit()


def get_positions(symbol=None, account_id=None):
    with get_conn() as conn:
        if symbol and account_id:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM positions WHERE symbol=? AND account_id=? ORDER BY entry_level",
                (symbol, account_id)
            ).fetchall()]
        if symbol:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM positions WHERE symbol=? ORDER BY account_id, entry_level", (symbol,)
            ).fetchall()]
        if account_id:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM positions WHERE account_id=? ORDER BY symbol, entry_level", (account_id,)
            ).fetchall()]
        return [dict(r) for r in conn.execute(
            "SELECT * FROM positions ORDER BY symbol, account_id, entry_level"
        ).fetchall()]


def update_position(position_id: int, symbol: str, entry_level: float,
                    entry_price_usd: float, shares_bought: float,
                    amount_gbp: float, amount_usd: float, fx_rate: float,
                    entry_date: str, notes: str = "", mrh_used: float = None):
    with get_conn() as conn:
        conn.execute("""
            UPDATE positions
            SET entry_level=?, entry_price_usd=?, shares_bought=?,
                amount_gbp=?, amount_usd=?, fx_rate=?, entry_date=?, notes=?
            WHERE id=? AND symbol=?
        """, (entry_level, entry_price_usd, shares_bought,
              amount_gbp, amount_usd, fx_rate, entry_date, notes,
              position_id, symbol.upper()))
        row = conn.execute("SELECT account_id FROM positions WHERE id=?", (position_id,)).fetchone()
        if row and mrh_used:
            _set_position_high(conn, symbol, row["account_id"], mrh_used)
        conn.commit()


def delete_position(position_id: int, symbol: str = None):
    with get_conn() as conn:
        if symbol:
            conn.execute("DELETE FROM positions WHERE id=? AND symbol=?",
                         (position_id, symbol.upper()))
        else:
            conn.execute("DELETE FROM positions WHERE id=?", (position_id,))
        conn.commit()


def record_sell(symbol: str, account_id: int, shares_sold: float, sell_price_usd: float,
                proceeds_gbp: float, fx_rate: float, sell_date: str, notes: str = "",
                cost_override: float = None):
    """Close (fully or partly) a position and log the realised result.

    Cost basis is taken pro-rata from the open entries. A sale of >= 99.5% of
    the shares removes every entry; a smaller sale shrinks each entry
    proportionally so the average entry price is unchanged.
    Returns the closed_trades row as a dict.
    """
    symbol = symbol.upper()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM positions WHERE symbol=? AND account_id=?", (symbol, account_id)
        ).fetchall()
        archive_rows = []
        if not rows:
            # Entries already removed by hand: log the sale against a cost basis the user supplies
            if cost_override is None:
                raise ValueError(f"No open {symbol} position in account {account_id}. "
                                 "Enter the original cost in £ to log it anyway.")
            cost_gbp = cost_override
            first_entry = None
        else:
            total_shares = sum(r["shares_bought"] for r in rows)
            frac = min(1.0, shares_sold / total_shares) if total_shares else 1.0
            full_close = frac >= 0.995
            if full_close:
                frac = 1.0
            cost_gbp = cost_override if cost_override is not None else sum(r["amount_gbp"] for r in rows) * frac
            first_entry = min(r["entry_date"] for r in rows)
            if full_close:
                archive_rows = rows
            else:
                keep = 1.0 - frac
                for r in rows:
                    conn.execute(
                        "UPDATE positions SET shares_bought=?, amount_gbp=?, amount_usd=? WHERE id=?",
                        (r["shares_bought"] * keep, r["amount_gbp"] * keep, r["amount_usd"] * keep, r["id"]),
                    )
        profit = proceeds_gbp - cost_gbp
        profit_pct = profit / cost_gbp if cost_gbp else None
        cur = conn.execute("""
            INSERT INTO closed_trades
            (symbol, account_id, shares_sold, sell_price_usd, proceeds_gbp, cost_gbp,
             profit_gbp, profit_pct, fx_rate, sell_date, first_entry_date, notes)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (symbol, account_id, shares_sold, sell_price_usd, proceeds_gbp, cost_gbp,
              profit, profit_pct, fx_rate, sell_date, first_entry, notes))
        for r in archive_rows:  # keep the buys on record once the position is gone
            conn.execute("""
                INSERT INTO closed_entries (closed_trade_id, symbol, account_id, entry_level, entry_price_usd,
                                            shares_bought, amount_gbp, fx_rate, entry_date)
                VALUES (?,?,?,?,?,?,?,?,?)
            """, (cur.lastrowid, symbol, account_id, r["entry_level"], r["entry_price_usd"],
                  r["shares_bought"], r["amount_gbp"], r["fx_rate"], r["entry_date"]))
        if archive_rows:
            conn.execute("DELETE FROM positions WHERE symbol=? AND account_id=?", (symbol, account_id))
            conn.execute("UPDATE watchlist SET invested=0 WHERE symbol=?", (symbol,))
            # Position gone, so any stop or sell order against it is finished with
            conn.execute("DELETE FROM pending_orders WHERE symbol=? AND account_id=? AND order_type!='buy'",
                         (symbol, account_id))
        acct = conn.execute("SELECT name, total_fund_gbp FROM accounts WHERE id=?", (account_id,)).fetchone()
        fund_before = fund_after = None
        if acct:
            fund_before = acct["total_fund_gbp"]
            fund_after = _recompute_fund(conn, account_id, fallback_delta=profit)
        conn.commit()
        out = dict(conn.execute("SELECT * FROM closed_trades WHERE id=?", (cur.lastrowid,)).fetchone())
        out.update(account_name=acct["name"] if acct else None, fund_before=fund_before, fund_after=fund_after)
        return out


def _recompute_fund(conn, account_id: int, fallback_delta: float = 0.0) -> float:
    """Account fund = recorded deposits + realised profit + cash interest, once any deposit is recorded.

    Accounts with no deposits yet (fund typed in by hand) just get the delta applied.
    Returns the new fund.
    """
    cur = conn.execute("SELECT total_fund_gbp FROM accounts WHERE id=?", (account_id,)).fetchone()[0]
    dep = conn.execute("SELECT COUNT(*), COALESCE(SUM(amount_gbp),0) FROM deposits WHERE account_id=?",
                       (account_id,)).fetchone()
    if dep[0]:
        profit = conn.execute("SELECT COALESCE(SUM(profit_gbp),0) FROM closed_trades WHERE account_id=?",
                              (account_id,)).fetchone()[0]
        interest = conn.execute("SELECT COALESCE(SUM(amount_gbp),0) FROM interest WHERE account_id=?",
                                (account_id,)).fetchone()[0]
        new = dep[1] + profit + interest
    else:
        new = cur + fallback_delta
    conn.execute("UPDATE accounts SET total_fund_gbp=? WHERE id=?", (new, account_id))
    return new


def add_deposit(account_id: int, amount_gbp: float, deposit_date: str, notes: str = ""):
    with get_conn() as conn:
        acct = conn.execute("SELECT name, total_fund_gbp FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not acct:
            raise ValueError(f"No account {account_id}")
        conn.execute("INSERT INTO deposits (account_id, amount_gbp, deposit_date, notes) VALUES (?,?,?,?)",
                     (account_id, amount_gbp, deposit_date, notes))
        after = _recompute_fund(conn, account_id)
        conn.commit()
        return {"account_name": acct["name"], "fund_before": acct["total_fund_gbp"], "fund_after": after}


def add_interest(account_id: int, amount_gbp: float, interest_date: str, notes: str = ""):
    with get_conn() as conn:
        acct = conn.execute("SELECT name, total_fund_gbp FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not acct:
            raise ValueError(f"No account {account_id}")
        conn.execute("INSERT INTO interest (account_id, amount_gbp, interest_date, notes) VALUES (?,?,?,?)",
                     (account_id, amount_gbp, interest_date, notes))
        after = _recompute_fund(conn, account_id)
        conn.commit()
        return {"account_name": acct["name"], "fund_before": acct["total_fund_gbp"], "fund_after": after}


def interest_exists(account_id: int, interest_date: str, amount_gbp: float) -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM interest WHERE account_id=? AND interest_date=? AND ABS(amount_gbp-?)<0.005",
                            (account_id, interest_date, amount_gbp)).fetchone() is not None


def get_interest(account_id: int = None):
    with get_conn() as conn:
        if account_id:
            rows = conn.execute("SELECT * FROM interest WHERE account_id=? ORDER BY interest_date DESC, id DESC",
                                (account_id,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM interest ORDER BY interest_date DESC, id DESC").fetchall()
        return [dict(r) for r in rows]


def delete_interest(interest_id: int):
    with get_conn() as conn:
        r = conn.execute("SELECT account_id FROM interest WHERE id=?", (interest_id,)).fetchone()
        if not r:
            return
        conn.execute("DELETE FROM interest WHERE id=?", (interest_id,))
        _recompute_fund(conn, r["account_id"])
        conn.commit()


def reset_trade_data() -> dict:
    """Wipe positions, closed trades, deposits and interest so history can be re-imported.

    Keeps the watchlist, stock data, MRH/calculator settings and the accounts themselves
    (slots, notes). A timestamped copy of the database file is saved first.
    """
    import shutil
    backup = DB_PATH.with_name(f"{DB_PATH.name}.bak-{datetime.utcnow().strftime('%Y%m%d-%H%M%S')}")
    with get_conn() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copy2(DB_PATH, backup)
    counts = {}
    with get_conn() as conn:
        for t in ("positions", "closed_trades", "closed_entries", "deposits", "interest"):
            counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            conn.execute(f"DELETE FROM {t}")
        conn.execute("UPDATE watchlist SET invested=0")
        conn.commit()
    counts["backup"] = backup.name
    return counts


def get_deposits(account_id: int):
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM deposits WHERE account_id=? ORDER BY deposit_date DESC, id DESC", (account_id,)
        ).fetchall()]


def delete_deposit(deposit_id: int):
    with get_conn() as conn:
        r = conn.execute("SELECT account_id FROM deposits WHERE id=?", (deposit_id,)).fetchone()
        if not r:
            return
        conn.execute("DELETE FROM deposits WHERE id=?", (deposit_id,))
        _recompute_fund(conn, r["account_id"])
        conn.commit()


def deposit_exists(account_id: int, deposit_date: str, amount_gbp: float) -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM deposits WHERE account_id=? AND deposit_date=? AND ABS(amount_gbp-?)<0.005",
                            (account_id, deposit_date, amount_gbp)).fetchone() is not None


def get_trade_history():
    """Every buy (open entries and those archived when a position closed) and every sell, newest first."""
    with get_conn() as conn:
        rows = []
        for r in conn.execute("SELECT * FROM positions").fetchall():
            rows.append({"date": r["entry_date"], "side": "buy", "symbol": r["symbol"], "account_id": r["account_id"],
                         "shares": r["shares_bought"], "price_usd": r["entry_price_usd"], "gbp": r["amount_gbp"],
                         "level": r["entry_level"], "profit": None, "profit_pct": None, "open": True, "ord": 0})
        for r in conn.execute("SELECT * FROM closed_entries").fetchall():
            rows.append({"date": r["entry_date"], "side": "buy", "symbol": r["symbol"], "account_id": r["account_id"],
                         "shares": r["shares_bought"], "price_usd": r["entry_price_usd"], "gbp": r["amount_gbp"],
                         "level": r["entry_level"], "profit": None, "profit_pct": None, "open": False, "ord": 0})
        for r in conn.execute("SELECT * FROM closed_trades").fetchall():
            rows.append({"date": r["sell_date"], "side": "sell", "symbol": r["symbol"], "account_id": r["account_id"],
                         "shares": r["shares_sold"], "price_usd": r["sell_price_usd"], "gbp": r["proceeds_gbp"],
                         "level": None, "profit": r["profit_gbp"], "profit_pct": r["profit_pct"], "open": False, "ord": 1})
    rows.sort(key=lambda x: (x["date"] or "", x["ord"]), reverse=True)
    return rows


def get_closed_trades(limit=200):
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM closed_trades ORDER BY sell_date DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()]


def closed_trade_exists(symbol: str, account_id: int, sell_date: str, shares_sold: float) -> bool:
    with get_conn() as conn:
        r = conn.execute(
            "SELECT 1 FROM closed_trades WHERE symbol=? AND account_id=? AND sell_date=? "
            "AND ABS(shares_sold-?) < 0.01", (symbol.upper(), account_id, sell_date, shares_sold)
        ).fetchone()
        return r is not None


def position_exists(symbol: str, account_id: int, entry_date: str, shares: float) -> bool:
    """True if a buy with this symbol/date/size is already recorded (open or in a closed position)."""
    with get_conn() as conn:
        for table in ("positions", "closed_entries"):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE symbol=? AND account_id=? AND entry_date=? "
                "AND ABS(shares_bought-?) < 0.01", (symbol.upper(), account_id, entry_date, shares)
            ).fetchone():
                return True
        return False


def get_invested_symbols(account_id=None):
    with get_conn() as conn:
        if account_id:
            rows = conn.execute(
                "SELECT DISTINCT symbol FROM positions WHERE account_id=?", (account_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT DISTINCT symbol FROM positions").fetchall()
        return [r[0] for r in rows]


# --- Alerts ---

def alert_already_sent(symbol, alert_type, hours_window=24):
    with get_conn() as conn:
        r = conn.execute("""
            SELECT id FROM alerts
            WHERE symbol=? AND alert_type=?
            AND sent_at > datetime('now', ? || ' hours')
        """, (symbol, alert_type, f"-{hours_window}")).fetchone()
        return r is not None


def log_alert(symbol, alert_type, message, email_sent=False):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO alerts (symbol, alert_type, message, email_sent)
            VALUES (?, ?, ?, ?)
        """, (symbol, alert_type, message, 1 if email_sent else 0))
        conn.commit()


def get_recent_alerts(limit=50):
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM alerts ORDER BY sent_at DESC LIMIT ?", (limit,)
        ).fetchall()]


# --- Settings ---

def get_setting(key, default=None):
    with get_conn() as conn:
        r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else default


def set_setting(key, value):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value))
        )
        conn.commit()
