#!/usr/bin/env python3
"""
momentum_fill.py - store what each stock was doing BEFORE the insider bought, so we can test
ideas like "buying after a drop is a weaker signal" against real results.

Only prices up to the day BEFORE the purchase are used (no look-ahead).
Fills: mom_30d_pct, mom_90d_pct, mom_365d_pct, pct_from_52w_high, pct_from_52w_low, vol_60d_pct.
Nothing else is touched. Safe to re-run: it only picks rows never checked (or unpriced rows
last tried more than 14 days ago). Progress is saved after every ticker.

Usage:  python momentum_fill.py            # fill what is missing
        python momentum_fill.py --max 200  # at most 200 tickers this run
"""
import os, sys, math
from datetime import date, timedelta
import pandas as pd


def compute_momentum(close, tx_date):
    """close: pd.Series indexed by date (ascending). Returns dict using only dates < tx_date."""
    out = dict(mom_30d_pct=None, mom_90d_pct=None, mom_365d_pct=None,
               pct_from_52w_high=None, pct_from_52w_low=None, vol_60d_pct=None)
    s = close[close.index < pd.Timestamp(tx_date)].dropna()
    if len(s) < 5:
        return out
    last_dt, last = s.index[-1], float(s.iloc[-1])
    if last <= 0:
        return out

    def back(days):
        # price on/just before (last_dt - days); require history that actually reaches back that far
        target = last_dt - pd.Timedelta(days=days)
        if s.index[0] > target + pd.Timedelta(days=7):
            return None
        p = s[s.index <= target]
        return float(p.iloc[-1]) if len(p) else None

    for key, days in (("mom_30d_pct", 30), ("mom_90d_pct", 90), ("mom_365d_pct", 365)):
        p = back(days)
        if p and p > 0:
            out[key] = round((last / p - 1) * 100, 2)

    yr = s[s.index >= last_dt - pd.Timedelta(days=365)]
    if len(yr) >= 60 and s.index[0] <= last_dt - pd.Timedelta(days=330):
        out["pct_from_52w_high"] = round((last / float(yr.max()) - 1) * 100, 2)
        lo = float(yr.min())
        if lo > 0:
            out["pct_from_52w_low"] = round((last / lo - 1) * 100, 2)

    r = s.pct_change().dropna().tail(60)
    if len(r) >= 40:
        out["vol_60d_pct"] = round(float(r.std()) * math.sqrt(252) * 100, 2)
    return out


def main():
    import psycopg2, yfinance as yf
    maxn = int(sys.argv[sys.argv.index("--max") + 1]) if "--max" in sys.argv else 10**9
    conn = psycopg2.connect(os.environ["SUPABASE_DB_URL"])
    cur = conn.cursor()
    cur.execute("""
        SELECT t.id, t.ticker, t.transaction_date::date
        FROM insider_trades t
        WHERE t.id IN (SELECT id FROM insider_trades_open_market)
          AND t.ticker IS NOT NULL
          AND (t.mom_checked_at IS NULL
               OR (t.mom_30d_pct IS NULL AND t.mom_checked_at < now() - interval '14 days'))
        ORDER BY t.ticker, t.transaction_date
    """)
    rows = cur.fetchall()
    by_t = {}
    for i, tk, d in rows:
        by_t.setdefault(tk, []).append((i, d))
    print(f"{len(rows)} rows across {len(by_t)} tickers to fill")
    done = got = 0
    for tk, items in list(by_t.items())[:maxn]:
        d0 = min(d for _, d in items) - timedelta(days=400)
        d1 = max(d for _, d in items) + timedelta(days=1)
        close = None
        try:
            h = yf.Ticker(tk).history(start=str(d0), end=str(d1), auto_adjust=True)
            if h is not None and not h.empty:
                close = h["Close"].copy()
                close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
        except Exception as e:
            print(f"  {tk}: lookup error {type(e).__name__}")
            continue        # transient: leave unchecked so tomorrow retries
        for i, d in items:
            m = compute_momentum(close, d) if close is not None else {}
            cur.execute("""UPDATE insider_trades SET mom_30d_pct=%s, mom_90d_pct=%s, mom_365d_pct=%s,
                           pct_from_52w_high=%s, pct_from_52w_low=%s, vol_60d_pct=%s, mom_checked_at=now()
                           WHERE id=%s""",
                        (m.get("mom_30d_pct"), m.get("mom_90d_pct"), m.get("mom_365d_pct"),
                         m.get("pct_from_52w_high"), m.get("pct_from_52w_low"), m.get("vol_60d_pct"), i))
            got += m.get("mom_30d_pct") is not None
        conn.commit()
        done += len(items)
    cur.execute("""SELECT count(*), count(t.mom_30d_pct), count(t.pct_from_52w_high)
                   FROM insider_trades t WHERE t.id IN (SELECT id FROM insider_trades_open_market)""")
    n, a, b = cur.fetchone()
    print(f"this run: {done} rows processed, {got} priced. Overall visible rows {n}: mom_30d {a}, 52w-high {b}")


if __name__ == "__main__":
    main()
