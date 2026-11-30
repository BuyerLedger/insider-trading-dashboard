"""diagnose_missing_prices.py - READ-ONLY. For the tickers with the most unscored purchases, ask Yahoo
what it has, and sort them into: delisted/acquired, no data at all, or data exists but our DB is empty."""
import os, sys, time
from datetime import date
import psycopg2
import yfinance as yf

SQL = """
SELECT ticker, COUNT(*) AS n_rows, MIN(transaction_date) AS first_tx, MAX(transaction_date) AS last_tx
FROM insider_trades
WHERE is_canonical AND cardinality(dq_hard) = 0
  AND transaction_date >= DATE '2024-01-01'
  AND transaction_date <= CURRENT_DATE - 60
  AND return_60d_pct IS NULL
GROUP BY ticker
ORDER BY n_rows DESC
LIMIT 60
"""

def main():
    conn = psycopg2.connect(os.environ["SUPABASE_DB_URL"])
    cur = conn.cursor()
    cur.execute(SQL)
    rows = cur.fetchall()
    conn.close()
    cats = {"A_delisted_or_ended": 0, "B_no_data_at_all": 0, "C_yahoo_has_data_db_empty": 0}
    print(f"{'ticker':8s} {'rows':>5s} {'first_tx':10s} {'yahoo_first':11s} {'yahoo_last':10s} {'closes':>6s}  category")
    for tk, n, first_tx, last_tx in rows:
        yfirst = ylast = "-"
        closes = 0
        try:
            h = yf.Ticker(tk).history(start="2023-12-01", end=str(date.today()), auto_adjust=True)
            if h is not None and not h.empty:
                closes = len(h)
                yfirst, ylast = str(h.index[0].date()), str(h.index[-1].date())
        except Exception as e:
            print("  error", tk, str(e)[:80])
        if closes == 0:
            cat = "B_no_data_at_all"
        elif ylast < str(date.fromordinal(date.today().toordinal() - 20)):
            cat = "A_delisted_or_ended"
        else:
            cat = "C_yahoo_has_data_db_empty"
        cats[cat] += int(n)
        print(f"{tk:8s} {n:5d} {str(first_tx):10s} {yfirst:11s} {ylast:10s} {closes:6d}  {cat}")
        time.sleep(0.4)
    print("\nPURCHASE ROWS BY CATEGORY (top 60 tickers):", cats)

main()
