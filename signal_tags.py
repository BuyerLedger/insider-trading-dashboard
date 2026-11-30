#!/usr/bin/env python3
"""
signal_tags.py - writes the FROZEN experimental tags (rules v1, fixed 2026-11-30) to signal_log.

Rules (never edit these for "v1"; a new rule set must be a new version):
  strength : stock up >30% in the 90 days before the purchase, or >10% in the 30 days before
  size     : purchase >= 0.02% of the company's market value
  record   : the buyer has 2+ EARLIER, MATURED buying episodes whose average 60-day alpha was >= +5
             ("matured" = the episode began at least 62 days before this purchase; the buyer's current
             episode is never counted, so no future information is used)
  mega     : company worth more than $10B

A purchase is logged once, after its momentum fields are filled, and never changed afterwards.
Usage:  python signal_tags.py
"""
import os
import numpy as np
import pandas as pd

VERSION = "v1"
OUT_OF_SAMPLE_FROM = pd.Timestamp("2026-10-01")   # these purchases had no 60-day result when the rules were frozen


def compute_signals(df):
    """df columns: id, date, ticker, insider_name, buyer_id, est_value, market_cap, mom_30d_pct, mom_90d_pct,
    return_60d_pct, bench_return_60d_pct. Returns df plus the flag columns."""
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"])
    d["bkey"] = np.where(d["buyer_id"].notna(), "b" + d["buyer_id"].fillna(0).astype(int).astype(str),
                         "n:" + d["insider_name"].astype(str))
    d["a60"] = d["return_60d_pct"] - d["bench_return_60d_pct"]
    d = d.sort_values(["bkey", "ticker", "date", "id"]).reset_index(drop=True)
    gap = d.groupby(["bkey", "ticker"])["date"].diff().dt.days
    d["ep"] = (gap.isna() | (gap > 30)).cumsum()

    first = d.sort_values(["date", "id"]).groupby("ep").head(1)
    ep_start = first.set_index("ep")["date"]
    ep_a60 = first.set_index("ep")["a60"]
    ep_bkey = first.set_index("ep")["bkey"]
    by_buyer = {}
    for ep in ep_start.index:
        by_buyer.setdefault(ep_bkey[ep], []).append((ep, ep_start[ep], ep_a60[ep]))

    prior_n, prior_mean = [], []
    for r in d.itertuples():
        eps = [a for (ep, st, a) in by_buyer.get(r.bkey, [])
               if ep != r.ep and pd.notna(a) and st + pd.Timedelta(days=62) <= r.date]
        prior_n.append(len(eps))
        prior_mean.append(float(np.mean(eps)) if eps else np.nan)
    d["prior_n"] = prior_n
    d["prior_mean"] = prior_mean

    mc = d["market_cap"]
    d["pct_of_company"] = np.where(mc > 0, d["est_value"] / mc * 100, np.nan)
    d["f_strength"] = ((d["mom_90d_pct"] > 30) | (d["mom_30d_pct"] > 10)).fillna(False)
    d["f_size"] = (d["pct_of_company"] >= 0.02).fillna(False)
    d["f_record"] = ((d["prior_n"] >= 2) & (d["prior_mean"] >= 5)).fillna(False)
    d["f_mega"] = (mc > 1e10).fillna(False)

    def tag(r):
        t = []
        if r.f_strength: t.append("💪 Buying into strength")
        if r.f_record:   t.append("🏆 Proven buyer record")
        if r.f_size:     t.append("📏 Meaningful size")
        if r.f_mega:     t.append("🏛️ Mega-cap (historically weaker)")
        return " · ".join(t)
    d["tags"] = [tag(r) for r in d.itertuples()]
    return d


def main():
    import psycopg2
    from psycopg2.extras import execute_values
    conn = psycopg2.connect(os.environ["SUPABASE_DB_URL"])
    cur = conn.cursor()
    cur.execute("""
        SELECT t.id, t.transaction_date::date, t.ticker, t.insider_name, t.buyer_id, t.est_value, t.market_cap,
               t.mom_30d_pct, t.mom_90d_pct, t.return_60d_pct, t.bench_return_60d_pct, t.mom_checked_at IS NOT NULL
        FROM insider_trades t
        WHERE t.id IN (SELECT id FROM insider_trades_open_market)""")
    cols = ["id", "date", "ticker", "insider_name", "buyer_id", "est_value", "market_cap", "mom_30d_pct",
            "mom_90d_pct", "return_60d_pct", "bench_return_60d_pct", "mom_done"]
    df = pd.DataFrame(cur.fetchall(), columns=cols)
    for c in ["est_value", "market_cap", "mom_30d_pct", "mom_90d_pct", "return_60d_pct", "bench_return_60d_pct"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    cur.execute("SELECT id FROM signal_log")
    logged = {r[0] for r in cur.fetchall()}

    d = compute_signals(df)
    new = d[(~d["id"].isin(logged)) & d["mom_done"]]
    print(f"{len(d)} visible purchases, {len(logged)} already logged, {len(new)} new to log")

    def nn(x):
        return None if pd.isna(x) else x
    rows = [(int(r.id), VERSION, bool(r.date >= OUT_OF_SAMPLE_FROM), bool(r.f_strength), bool(r.f_size),
             bool(r.f_record), bool(r.f_mega), r.tags, nn(r.mom_30d_pct), nn(r.mom_90d_pct),
             nn(r.pct_of_company), int(r.prior_n), nn(r.prior_mean)) for r in new.itertuples()]
    if rows:
        execute_values(cur, """INSERT INTO signal_log (id, rules_version, out_of_sample, f_strength, f_size, f_record,
                               f_mega, tags, mom_30d_pct, mom_90d_pct, pct_of_company, prior_n, prior_mean)
                               VALUES %s ON CONFLICT (id) DO NOTHING""", rows, page_size=1000)
    conn.commit()
    cur.execute("""SELECT COUNT(*), COUNT(*) FILTER (WHERE tags <> ''), COUNT(*) FILTER (WHERE out_of_sample)
                   FROM signal_log""")
    n, tg, oos = cur.fetchone()
    print(f"signal_log now holds {n} rows ({tg} with a tag, {oos} out-of-sample)")


if __name__ == "__main__":
    main()
