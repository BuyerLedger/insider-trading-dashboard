"""
Builds the Buyers table ONCE (on a schedule) and saves it in the buyer_summary table,
so the website just reads ~1,000 finished rows instead of rebuilding everything on every visit.
Same rules as the website used: episodes = same buyer + same stock within 30 days, rating needs 3 matured episodes.
"""
import os
import sys
import pandas as pd
import psycopg2
from psycopg2.extras import execute_values

SOURCE_VIEW = "insider_trades_open_market"

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS buyer_summary (
    variant              text NOT NULL,      -- 'all' or 'no_institutions'
    buyer_key            text NOT NULL,
    latest_purchase      text,
    insider_name         text,
    search_text          text,
    track_record_rating  text,
    latest_ticker        text,
    all_tickers          text,
    purchases            integer,
    buying_episodes      integer,
    matured_episodes     integer,
    no_price_data        integer,
    avg_60d_alpha        text,
    avg_180d_alpha       text,
    total_invested       text,
    updated_at           timestamptz DEFAULT now(),
    PRIMARY KEY (variant, buyer_key)
);
"""


def fmt_pct(x):
    if x is None or pd.isnull(x):
        return "N/A"
    return f"+{x:.1f}%" if x >= 0 else f"{x:.1f}%"


def load(conn):
    query = f"""
        SELECT v.*, t.buyer_id, b.display_name AS buyer_name, b.member_names
        FROM {SOURCE_VIEW} v
        LEFT JOIN insider_trades t ON t.id = v.id
        LEFT JOIN buyers b ON b.buyer_id = t.buyer_id
        ORDER BY v.transaction_date DESC
        LIMIT 60000;
    """
    df = pd.read_sql(query, conn)
    df["buyer_key"] = df["buyer_id"].apply(lambda x: f"b{int(x)}" if pd.notnull(x) else None)
    df["buyer_key"] = df["buyer_key"].fillna("n:" + df["insider_name"].astype(str))
    df["buyer_name"] = df["buyer_name"].fillna(df["insider_name"])
    df["member_names"] = df["member_names"].fillna("")
    df = df.groupby(["transaction_date", "ticker", "buyer_key"], as_index=False).agg({
        "buyer_name": "first", "member_names": "first", "insider_name": "first",
        "est_value": "sum",
        "return_60d_pct": "first", "return_180d_pct": "first",
        "bench_return_60d_pct": "first", "bench_return_180d_pct": "first",
    })
    df["parsed_date"] = pd.to_datetime(df["transaction_date"].astype(str).str[:10])
    df["alpha_60d_num"] = (pd.to_numeric(df["return_60d_pct"], errors="coerce")
                           - pd.to_numeric(df["bench_return_60d_pct"], errors="coerce"))
    df["alpha_180d_num"] = (pd.to_numeric(df["return_180d_pct"], errors="coerce")
                            - pd.to_numeric(df["bench_return_180d_pct"], errors="coerce"))
    df["insider_name"] = df["buyer_name"]
    return df


def hide_institutions(df):
    pattern = "|".join(["LLC", "L.P.", "PARTNERS", "FUNDS", "CAPITAL", "INVESTMENT", "MANAGEMENT"])
    return df[~df["insider_name"].str.upper().str.contains(pattern, na=False)]


def build(dir_source, variant):
    now = pd.Timestamp.now().normalize()
    rows = []
    for buyer_key, grp in dir_source.groupby("buyer_key"):
        insider = grp["insider_name"].iloc[0]
        g = grp.sort_values(by="parsed_date", ascending=False)
        asc = g.sort_values(["ticker", "parsed_date"])
        gap = asc.groupby("ticker")["parsed_date"].diff().dt.days
        asc = asc.assign(_new=(gap.isna() | (gap > 30)))
        eps = asc[asc["_new"]]
        n_eps = len(eps)
        m60 = eps["alpha_60d_num"].dropna()
        m180 = eps["alpha_180d_num"].dropna()
        a60 = m60.mean() if not m60.empty else None
        a180 = m180.mean() if not m180.empty else None
        matured = len(eps[eps["alpha_60d_num"].notnull() | eps["alpha_180d_num"].notnull()])

        if matured < 3:
            rating = "⏳ Too early to rate"
        else:
            vals = [x for x in [a60, a180] if x is not None]
            blended = sum(vals) / len(vals)
            rating = ("🏆 Strong Performer" if blended >= 5.0
                      else "⚖️ Medium Performer" if blended >= -2.0
                      else "📉 Poor Performer")

        elapsed = (now - eps["parsed_date"]).dt.days
        unpriced = int((eps["alpha_60d_num"].isna() & eps["alpha_180d_num"].isna() & (elapsed >= 90)).sum())
        if n_eps and unpriced / n_eps > 0.2 and not rating.startswith("⏳"):
            rating += " ⚠️"

        rows.append((
            variant, buyer_key, str(g["transaction_date"].iloc[0])[:10], insider,
            f"{insider} {grp['member_names'].iloc[0]}", rating, g["ticker"].iloc[0],
            ", ".join(g["ticker"].unique()), int(len(g)), int(n_eps), int(matured), unpriced,
            fmt_pct(a60), fmt_pct(a180), f"${g['est_value'].sum():,.0f}",
        ))
    return rows


def main():
    url = os.environ.get("SUPABASE_DB_URL")
    if not url:
        sys.exit("Missing SUPABASE_DB_URL")
    conn = psycopg2.connect(url)
    try:
        df = load(conn)
        if df.empty:
            sys.exit("No rows loaded; leaving the existing summary untouched.")
        rows = build(df, "all") + build(hide_institutions(df), "no_institutions")
        with conn:
            with conn.cursor() as cur:
                cur.execute(CREATE_SQL)
                cur.execute("DELETE FROM buyer_summary;")
                execute_values(cur, """
                    INSERT INTO buyer_summary (variant, buyer_key, latest_purchase, insider_name, search_text,
                        track_record_rating, latest_ticker, all_tickers, purchases, buying_episodes,
                        matured_episodes, no_price_data, avg_60d_alpha, avg_180d_alpha, total_invested)
                    VALUES %s""", rows)
        print(f"buyer_summary refreshed: {len(rows)} rows ({len(df)} purchase rows read)")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
