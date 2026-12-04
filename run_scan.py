"""Run a full fundamental scan and write results directly to the DB."""
import sys, logging
sys.path.insert(0, '.')
logging.basicConfig(level=logging.WARNING)

import database as db
import fetcher

db.init_db()
symbols = fetcher.get_nasdaq_symbols()
print(f'Scanning {len(symbols)} symbols...', flush=True)

passed = 0
for i, sym in enumerate(symbols):
    data = fetcher.fetch_fundamentals(sym)
    result, fails = fetcher.apply_vax_filter(data)
    db.upsert_stock(sym, {**data, 'fundamental_pass': result, 'fail_reasons': str(fails) if fails else None})
    if result:
        passed += 1
        print(f'  PASS: {sym}', flush=True)
    if (i + 1) % 100 == 0:
        print(f'  {i+1}/{len(symbols)} done, {passed} passing so far', flush=True)

print(f'Done. {passed} stocks pass VAX criteria.')
