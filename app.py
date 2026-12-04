from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hmac
import os
import uuid
import pandas as pd
import psycopg2
import streamlit as st
import yfinance as yf

# The site reads ONLY from this view: canonical rows, hard-quality-flagged rows removed,
# open-market purchases only. Never point it back at the raw insider_trades table.
SOURCE_VIEW = "insider_trades_open_market"

st.set_page_config(
    page_title="Buyer Ledger",
    page_icon=("logo.png" if os.path.exists("logo.png") else "📈"),
    layout="wide",
    initial_sidebar_state="expanded",
)


def get_db_connection():
    conn_url = os.environ.get("SUPABASE_DB_URL")
    if not conn_url:
        raise ValueError("Missing SUPABASE_DB_URL environment variable.")
    return psycopg2.connect(conn_url)


@st.cache_data(ttl=86400)
def get_stock_sector(ticker):
    if not ticker or ticker.upper() in ["UNKNOWN", "NONE", "NULL", "N/A"]:
        return "Unclassified"

    sector_fallbacks = {
        "PBPB": "Consumer Cyclical",
        "TTSH": "Healthcare",
    }
    cleaned_upper = ticker.upper().strip()
    if cleaned_upper in sector_fallbacks:
        return sector_fallbacks[cleaned_upper]

    try:
        cleaned_ticker = ticker.replace(".", "-")
        stock = yf.Ticker(cleaned_ticker)
        sector = stock.info.get("sector")
        if sector:
            return sector
    except Exception:
        pass
    return "Unclassified"


NO_PERF = (None, None, None, None, None)


@st.cache_data(ttl=86400)
def calculate_trade_performance(ticker, benchmark_ticker, tx_date_str, shares):
    """Return (dollar_return, pct_return, price_30d_change_pct, bench_pct, alpha_pct).

    Any value that cannot be computed is None (shown as N/A), never 0.0:
    0.0 would be indistinguishable from a real 0% return.

    Uses UNADJUSTED closes so the base price matches the share count in the filing,
    and adds dividends separately (so dividends are not double-counted).
    """
    if (
        not ticker
        or ticker.upper() in ["UNKNOWN", "NONE", "NULL", "N/A"]
        or not shares
        or shares <= 0
    ):
        return NO_PERF

    clean_date_str = str(tx_date_str)[:10]
    cleaned_ticker = ticker.replace(".", "-")

    try:
        stock = yf.Ticker(cleaned_ticker)
        tx_date = pd.to_datetime(clean_date_str)
        hist = stock.history(start=clean_date_str, auto_adjust=False)
        if hist.empty:
            return NO_PERF

        # Base = first close on/after the transaction date; refuse a base more than 7 days away.
        base_dt = hist.index[0].tz_localize(None) if hist.index.tz is not None else hist.index[0]
        if (base_dt - tx_date).days > 7:
            return NO_PERF
        base_price = float(hist["Close"].iloc[0])
        if base_price <= 0:
            return NO_PERF

        current_price = stock.fast_info.get("lastPrice") or float(hist["Close"].iloc[-1])
        if not current_price or current_price <= 0:
            return NO_PERF

        base_value = shares * base_price
        capital_gain = shares * (current_price - base_price)

        dividends = stock.dividends
        total_div_dollar = 0.0
        if not dividends.empty:
            if dividends.index.tz is not None:
                dividends.index = dividends.index.tz_localize(None)
            total_div_per_share = dividends[dividends.index >= tx_date].sum()
            total_div_dollar = shares * float(total_div_per_share)

        total_dollar_return = capital_gain + total_div_dollar
        percent_return = (total_dollar_return / base_value) * 100.0

        # Price drift in the 30 days BEFORE the purchase (used by the conviction score).
        price_30d_change_pct = None
        start_30d = tx_date - pd.Timedelta(days=30)
        hist_30d = stock.history(
            start=start_30d.strftime("%Y-%m-%d"), end=clean_date_str, auto_adjust=False
        )
        if not hist_30d.empty and len(hist_30d) >= 2:
            old_p = float(hist_30d["Close"].iloc[0])
            new_p = float(hist_30d["Close"].iloc[-1])
            if old_p > 0:
                price_30d_change_pct = ((new_p - old_p) / old_p) * 100.0

        benchmark_pct_return = None
        if benchmark_ticker and benchmark_ticker not in ["None", "UNKNOWN", ""]:
            try:
                b_stock = yf.Ticker(benchmark_ticker)
                b_hist = b_stock.history(start=clean_date_str, auto_adjust=False)
                if not b_hist.empty:
                    b_start = float(b_hist["Close"].iloc[0])
                    b_cur = b_stock.fast_info.get("lastPrice") or float(b_hist["Close"].iloc[-1])
                    if b_start > 0 and b_cur:
                        benchmark_pct_return = ((b_cur - b_start) / b_start) * 100.0
            except Exception:
                pass

        alpha = (
            percent_return - benchmark_pct_return
            if benchmark_pct_return is not None
            else None
        )
        return (
            total_dollar_return,
            percent_return,
            price_30d_change_pct,
            benchmark_pct_return,
            alpha,
        )
    except Exception:
        return NO_PERF


TAG_INFO = {
    "strength": {
        "icon": "💪", "name": "Buying into strength",
        "rule": "The stock was up more than 30% in the 90 days before the purchase, or more than 10% in the 30 days before.",
        "short_rule": "The stock had already gone up 30% or more in the 3 months before the purchase (or 10% or more in the last month).",
        "phrase": "Purchases made after the stock was already rising",
        "read": "A higher average, but the typical purchase did no better than the rest. It marks purchases with more big winners, not better odds.",
    },
    "record": {
        "icon": "🏆", "name": "Good buyer track record",
        "rule": "This buyer has at least 2 earlier buying episodes with a 60-day result, and they beat their market index by an average of 5 percentage points or more.",
        "short_rule": "This buyer's earlier purchases (at least 2) beat the market by 5 or more percentage points on average.",
        "phrase": "Purchases by buyers with a good track record",
        "read": "The best-supported tag, but the support is weak. When we count each buying spree once and use only results known at the time, the typical gap versus other purchases is under 1 point and could be chance. It was not driven by a few famous buyers, but a buyer's past record is not a prediction. Unproven until the out-of-sample results arrive.",
    },
    "size": {
        "icon": "📏", "name": "Meaningful size",
        "rule": "The purchase is at least 0.02% of the company's market value.",
        "short_rule": "The purchase was at least 0.02% of the company's total value (about $20,000 in a $100 million company). Most purchases are, so it tells us little.",
        "phrase": "Purchases of at least 0.02% of the company's market value",
        "read": "This applies to more than half of all purchases, so it does not separate winners from losers. We keep recording it, but we do not show it on rows.",
    },
    "mega": {
        "icon": "🏛️", "name": "Mega-cap",
        "rule": "The company was worth more than $10 billion at the time of purchase.",
        "short_rule": "A very large company, worth more than $10 billion when the purchase was made.",
        "phrase": "Purchases in companies worth over $10 billion",
        "read": "Mega-caps produced fewer big winners, but the typical mega-cap purchase did about as well as any other. The average is lower, the typical result is not.",
    },
}
SCORECARD_KEY = {"strength": "strength", "record": "proven record", "size": "meaningful size", "mega": "mega-cap"}


def display_tags(raw):
    """Tags as shown on the page: 📏 is recorded but not shown (too common to mean anything); mega-cap reworded."""
    parts = [p.strip() for p in str(raw or "").split("·") if p.strip()]
    out = []
    for p in parts:
        if p.startswith("📏"):
            continue
        if p.startswith("🏆"):
            p = "🏆 Good buyer track record"
        if p.startswith("🏛️"):
            p = "🏛️ Mega-cap (fewer big winners)"
        out.append(p)
    return " · ".join(out)


@st.cache_data(ttl=600)
def load_tag_evidence():
    """How each tag has performed (signal_scorecard view) plus the date range of the data."""
    conn = get_db_connection()
    try:
        ev = pd.read_sql("SELECT * FROM signal_scorecard", conn)
        rng = pd.read_sql("SELECT MIN(transaction_date) AS lo, MAX(transaction_date) AS hi FROM " + SOURCE_VIEW, conn)
    except Exception:
        return pd.DataFrame(), None, None
    finally:
        conn.close()
    return ev, rng["lo"].iloc[0], rng["hi"].iloc[0]


COLORS = {  # border colour, translucent background (readable in light and dark mode)
    "green": ("#2ea043", "rgba(46,160,67,0.16)"),
    "red": ("#da3633", "rgba(218,54,51,0.16)"),
    "blue": ("#1f6feb", "rgba(31,111,235,0.16)"),
    "amber": ("#d29922", "rgba(210,153,34,0.18)"),
    "gray": ("#8b949e", "rgba(139,148,158,0.16)"),
}


def tag_headline(key, ev):
    """Plain-words verdict for a tag, computed from the live scorecard. Returns None if there is no data."""
    if ev is None or ev.empty or "n_purchases" not in ev.columns:
        return None
    t = ev[(ev["tag"] == SCORECARD_KEY[key]) & (~ev["out_of_sample"])]
    al = ev[(ev["tag"] == "all purchases") & (~ev["out_of_sample"])]
    if t.empty or al.empty:
        return None
    t, al = t.iloc[0], al.iloc[0]
    total, flagged = int(al["n_purchases"]), int(t["n_purchases"])
    if total == 0:
        return None
    share = flagged / total
    if pd.isnull(t["hit_pct_60d"]) or int(t["n_60d"]) < 100:
        color, label = "amber", "Too early to tell"
        return dict(color=color, label=label, share=share,
                    short=f"Makes up {share:.0%} of purchases.<br>Too few results so far to judge.",
                    long=f"{TAG_INFO[key]['phrase']} make up {share:.0%} of all {total:,} purchases, but there are too few results so far to judge them.")
    hit, hit_a = float(t["hit_pct_60d"]), float(al["hit_pct_60d"])
    med, med_a = float(t["median_a60"]), float(al["median_a60"])
    mean, mean_a = float(t["mean_a60"]), float(al["mean_a60"])
    better = (hit - hit_a >= 2.0) and (med - med_a >= 0.5)
    worse = (hit - hit_a <= -2.0) and (med - med_a <= -0.5)
    if better and mean - mean_a <= -2.0:
        color, label = "amber", "Steadier, but fewer big winners"
    elif better:
        color, label = "green", "Did better than most"
    elif worse:
        color, label = "red", "Did worse than most"
    elif mean - mean_a >= 2.0:
        color, label = "blue", "A few big winners, typical buy no better"
    elif mean - mean_a <= -2.0:
        color, label = "amber", "Fewer big winners, typical buy fine"
    else:
        color, label = "gray", "No real difference"
    short = (f"Covers {share:.0%} of purchases.<br>"
             f"After 60 days, {hit:.0f} out of 100 of these beat the market. For all purchases: {hit_a:.0f} out of 100.<br>"
             f"The typical one finished {abs(med):.1f} points {'ahead of' if med >= 0 else 'behind'} the market. For all purchases: {abs(med_a):.1f} points {'ahead' if med_a >= 0 else 'behind'}.")
    long = (f"{TAG_INFO[key]['phrase']} make up {share:.0%} of all {total:,} purchases. After 60 days, {hit:.0f} in 100 beat the market "
            f"(all purchases: {hit_a:.0f} in 100). The typical result was {med:+.1f} points vs the market (all purchases: {med_a:+.1f}), "
            f"and the average was {mean:+.1f} (all purchases: {mean_a:+.1f}).")
    if not pd.isnull(t["hit_pct_180d"]) and int(t["n_180d"]) >= 100:
        long += (f" After 180 days, {float(t['hit_pct_180d']):.0f} in 100 beat the market (all purchases: {float(al['hit_pct_180d']):.0f}) "
                 f"and the typical result was {float(t['median_a180']):+.1f} (all purchases: {float(al['median_a180']):+.1f}).")
    long += " (\"Typical\" is the middle purchase. The average is lifted by a few big winners.)"
    return dict(color=color, label=label, share=share, short=short, long=long)


def tag_box_html(key, ev, compact=False):
    """Coloured box with the tag, its rule and what our data says. One line of HTML (no newlines)."""
    info = TAG_INFO[key]
    h = tag_headline(key, ev)
    border, bg = COLORS[h["color"] if h else "gray"]
    label = h["label"] if h else "Evidence not available yet"
    body = (h["short"] if compact else h["long"]) if h else ""
    rule = info["short_rule"] if compact else info["rule"]
    extra = " (not shown on rows)" if key == "size" and compact else ""
    return (f'<div style="border-left:5px solid {border};background:{bg};padding:8px 12px;margin:8px 0;border-radius:6px;">'
            f'<div style="font-weight:700;">{info["icon"]} {info["name"]}{extra}</div>'
            f'<div style="font-size:0.85em;opacity:0.85;margin:2px 0 4px 0;">{rule}</div>'
            f'<div style="display:inline-block;background:{border};color:#fff;border-radius:10px;padding:1px 9px;font-size:0.8em;font-weight:600;">{label}</div>'
            f'<div style="font-size:0.85em;margin-top:5px;">{body}</div></div>')


def render_tag_evidence(key, ev, lo, hi):
    """The data behind one tag, in plain words. Numbers update from the database."""
    info = TAG_INFO[key]
    st.markdown(tag_box_html(key, ev), unsafe_allow_html=True)
    if ev is None or ev.empty:
        st.info("The evidence table is not available yet.")
        st.markdown(f"**Our read:** {info['read']}")
        return

    def pick(tag, oos):
        r = ev[(ev["tag"] == tag) & (ev["out_of_sample"] == oos)]
        return r.iloc[0] if len(r) else None

    def num(v, nd=1, signed=False):
        if v is None or pd.isnull(v):
            return "n/a"
        return f"{float(v):+.{nd}f}" if signed else f"{float(v):,.{nd}f}"

    t_in, a_in = pick(SCORECARD_KEY[key], False), pick("all purchases", False)
    t_out = pick(SCORECARD_KEY[key], True)
    if t_in is None or a_in is None:
        st.markdown(f"**Our read:** {info['read']}")
        return
    total = int(a_in.get("n_purchases") or 0)
    flagged = int(t_in.get("n_purchases") or 0)
    span = ""
    if lo is not None and hi is not None:
        span = f" ({pd.to_datetime(lo):%b %Y} to {pd.to_datetime(hi):%b %Y})"
    share = f"{flagged / total:.0%}" if total else "n/a"
    st.markdown(f"**Flagged:** {flagged:,} of {total:,} purchases{span}, or {share}.")
    rows = pd.DataFrame({
        "": ["Beat the market", "Typical result (middle purchase)", "Average result", "Purchases with a result"],
        "60 days, tagged": [f"{num(t_in['hit_pct_60d'])}%", num(t_in["median_a60"], 1, True), num(t_in["mean_a60"], 1, True), f"{int(t_in['n_60d']):,}"],
        "60 days, all purchases": [f"{num(a_in['hit_pct_60d'])}%", num(a_in["median_a60"], 1, True), num(a_in["mean_a60"], 1, True), f"{int(a_in['n_60d']):,}"],
        "180 days, tagged": [f"{num(t_in['hit_pct_180d'])}%", num(t_in["median_a180"], 1, True), num(t_in["mean_a180"], 1, True), f"{int(t_in['n_180d']):,}"],
        "180 days, all purchases": [f"{num(a_in['hit_pct_180d'])}%", num(a_in["median_a180"], 1, True), num(a_in["mean_a180"], 1, True), f"{int(a_in['n_180d']):,}"],
    })
    st.dataframe(rows, hide_index=True, use_container_width=True)
    st.markdown(f"**Our read (as of 2026-11-30):** {info['read']}")
    n_out = int(t_out["n_purchases"]) if t_out is not None else 0
    n_out60 = int(t_out["n_60d"]) if t_out is not None else 0
    if n_out60 > 0:
        st.markdown(f"**Out-of-sample test** (purchases from Oct 1, 2026, after the rules were frozen): {n_out:,} flagged, {n_out60:,} with a 60-day result. Typical result {num(t_out['median_a60'], 1, True)} points vs the market, and {num(t_out['hit_pct_60d'])} in 100 beat it.")
    else:
        st.markdown(f"**Out-of-sample test** (purchases from Oct 1, 2026, after the rules were frozen): {n_out:,} flagged so far, none with a 60-day result yet. The first arrive around February 2027.")
    st.caption("These figures come from the same data we used to find the rules, so they flatter the tags. The out-of-sample test above is the honest one. \"Result\" = the stock's return minus a market index matched to the company's size, in percentage points.")


def add_signal_tags(df):
    """Experimental signal tags, read from the frozen signal_log table (rules v1, fixed 2026-11-30).

    The tags are computed nightly by signal_tags.py and never changed afterwards, so the track record of
    each tag can be checked honestly (see the signal_scorecard view). Blank = no tag.
    """
    df["parsed_date"] = pd.to_datetime(df["transaction_date"].astype(str).str[:10])
    if "sig_tags" in df.columns:
        df["Signals"] = df["sig_tags"].fillna("").apply(display_tags)
    else:
        df["Signals"] = ""
    return df.sort_values(by="parsed_date", ascending=False).reset_index(drop=True)


def fmt_pct(x):
    if x is None or pd.isnull(x):
        return "N/A"
    return f"+{x:.1f}%" if x >= 0 else f"{x:.1f}%"


def enrich_dataframe(df):
    """Applies live YFinance performance calculations, signal tags, and formatting."""
    if df.empty:
        return df

    group_cols = ["transaction_date", "ticker", "insider_name"]
    agg_rules = {
        "sector": "first",
        "insider_title": "first",
        "shares_bought": "sum",
        "shares_owned_following": "last",
        "est_value": "sum",
        "market_cap": "first",
        "market_cap_category": "first",
        "benchmark_ticker": "first",
        "return_60d_pct": "first",
        "return_180d_pct": "first",
        "bench_return_60d_pct": "first",
        "bench_return_180d_pct": "first",
        "sig_tags": "first",
        "sig_mom30": "first",
        "sig_mom90": "first",
        "sig_pct_company": "first",
        "sig_prior_n": "first",
        "sig_prior_mean": "first",
        "sig_oos": "first",
    }
    active_agg = {k: v for k, v in agg_rules.items() if k in df.columns}
    df = df.groupby(group_cols, as_index=False).agg(active_agg)

    df["sector"] = df.apply(
        lambda row: get_stock_sector(row["ticker"])
        if row.get("sector") in ["Unclassified", None, ""]
        else row.get("sector", "Unclassified"),
        axis=1,
    )

    # Each row needs several live price lookups. Run them side by side (they mostly wait on the network)
    # instead of one after another: this is what made the Latest purchases tab slow.
    _jobs = [
        (row["ticker"], row.get("benchmark_ticker"), row["transaction_date"], float(row["shares_bought"] or 0))
        for _, row in df.iterrows()
    ]
    with ThreadPoolExecutor(max_workers=16) as _pool:
        perf = list(_pool.map(lambda a: calculate_trade_performance(*a), _jobs))
    df["Unrealized Profit ($)"] = pd.to_numeric([p[0] for p in perf], errors="coerce")
    df["Return (%)"] = pd.to_numeric([p[1] for p in perf], errors="coerce")
    df["price_30d_change_pct"] = pd.to_numeric([p[2] for p in perf], errors="coerce")
    df["Benchmark Return (%)"] = pd.to_numeric([p[3] for p in perf], errors="coerce")
    df["Alpha Return (%)"] = pd.to_numeric([p[4] for p in perf], errors="coerce")

    df = add_signal_tags(df)

    def format_market_cap(x):
        if pd.notnull(x) and x > 0:
            if x >= 1e9:
                return f"${x / 1e9:.1f}B"
            elif x >= 1e6:
                return f"${x / 1e6:.1f}M"
            return f"${x:,.0f}"
        return "N/A"

    df["Market Cap at Tx"] = df["market_cap"].apply(format_market_cap)
    df["Shares Bought"] = df["shares_bought"].apply(
        lambda x: f"+{x:,.0f}" if pd.notnull(x) else "+0"
    )
    df["Est. Value ($)"] = df["est_value"].apply(
        lambda x: f"${x:,.0f}" if pd.notnull(x) else "$0"
    )


    current_date = pd.Timestamp.now().normalize()

    def is_new(row):
        tx_date = pd.to_datetime(str(row["transaction_date"])[:10])
        return (current_date - tx_date).days <= 2

    # A purchase made in the last 2 days has barely had time to move, and a "+0.0%" would read as
    # "went nowhere". Say it is too new instead of showing a number that means nothing yet.
    def format_gain(row):
        if is_new(row):
            return "Too new"
        profit = row["Unrealized Profit ($)"]
        if pd.isnull(profit):
            return "N/A"
        return f"+${profit:,.0f}" if profit >= 0 else f"-${abs(profit):,.0f}"

    def format_return(row):
        if is_new(row):
            return "Too new"
        ret = row["Return (%)"]
        if pd.isnull(ret):
            return "N/A"
        return fmt_pct(ret)

    df["Unrealized Gain"] = df.apply(format_gain, axis=1)
    df["Total Return"] = df.apply(format_return, axis=1)

    def compute_horizon_alpha(row, stock_ret_col, bench_ret_col, days_required):
        s_ret = row.get(stock_ret_col)
        b_ret = row.get(bench_ret_col)
        tx_date = pd.to_datetime(str(row["transaction_date"])[:10])

        if pd.notnull(s_ret) and pd.notnull(b_ret):
            alpha_val = float(s_ret) - float(b_ret)
            return alpha_val, fmt_pct(alpha_val)

        days_elapsed = (current_date - tx_date).days
        if days_elapsed < days_required:
            return None, "Pending"
        return None, "N/A"

    alpha_60_results = df.apply(
        lambda r: compute_horizon_alpha(r, "return_60d_pct", "bench_return_60d_pct", 60), axis=1
    )
    df["alpha_60d_num"] = [res[0] for res in alpha_60_results]
    df["60D Alpha"] = [res[1] for res in alpha_60_results]

    alpha_180_results = df.apply(
        lambda r: compute_horizon_alpha(r, "return_180d_pct", "bench_return_180d_pct", 180), axis=1
    )
    df["alpha_180d_num"] = [res[0] for res in alpha_180_results]
    df["180D Alpha"] = [res[1] for res in alpha_180_results]

    df["Benchmark Return"] = df["Benchmark Return (%)"].apply(fmt_pct)
    df["Alpha Return"] = df["Alpha Return (%)"].apply(fmt_pct)
    _too_new = df.apply(is_new, axis=1)
    df.loc[_too_new, ["Benchmark Return", "Alpha Return"]] = "Too new"

    return df


FEED_COLUMNS = """v.transaction_date, v.ticker, v.sector, v.insider_name, v.insider_title,
                   v.shares_bought, v.shares_owned_following, v.est_value,
                   v.market_cap, v.market_cap_category, v.benchmark_ticker,
                   v.return_60d_pct, v.return_180d_pct, v.bench_return_60d_pct, v.bench_return_180d_pct,
                   s.tags AS sig_tags, s.mom_30d_pct AS sig_mom30, s.mom_90d_pct AS sig_mom90,
                   s.pct_of_company AS sig_pct_company, s.prior_n AS sig_prior_n,
                   s.prior_mean AS sig_prior_mean, s.out_of_sample AS sig_oos"""


@st.cache_data(ttl=600)
def load_filtered_feed(selected_year, selected_month, max_rows):
    conn = get_db_connection()
    try:
        where_clauses = []
        params = []
        # transaction_date is a DATE in the view, so use EXTRACT (text functions like LEFT fail on dates).
        if selected_year == "Older":
            where_clauses.append("EXTRACT(YEAR FROM v.transaction_date::date) < 2024")
        elif selected_year != "All Years":
            where_clauses.append("EXTRACT(YEAR FROM v.transaction_date::date) = %s")
            params.append(int(selected_year))

        months_list = [
            "All Months", "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December"
        ]
        if selected_month != "All Months":
            month_idx = months_list.index(selected_month)
            where_clauses.append("EXTRACT(MONTH FROM v.transaction_date::date) = %s")
            params.append(int(month_idx))

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""
        params.append(int(max_rows))

        query = f"""
            SELECT {FEED_COLUMNS}
            FROM {SOURCE_VIEW} v
            LEFT JOIN signal_log s ON s.id = v.id
            {where_sql}
            ORDER BY v.transaction_date DESC
            LIMIT %s;
        """
        df = pd.read_sql(query, conn, params=params)
    finally:
        conn.close()

    return enrich_dataframe(df)


@st.cache_data(ttl=600)
def load_full_history_for_directory(limit_rows=60000, buyer_key=None, buyer_name=None):
    """Fast load using ONLY pre-computed Supabase columns (zero live yfinance calls) so Tab 2 loads instantaneously."""
    conn = get_db_connection()
    try:
        # Each row is attributed to a BUYER (a person plus the funds/firms filing with them),
        # built by build_buyer_groups.py + link_buyers.sql. Rows with no buyer yet fall back to the name.
        _where, _params = "", []
        if buyer_name:
            # Fallback when the saved buyer ID is out of date (buyer IDs change whenever buyers are rebuilt).
            _where = ("WHERE v.id IN (SELECT t2.id FROM insider_trades t2 JOIN buyers b2 ON b2.buyer_id = t2.buyer_id "
                      "WHERE b2.display_name = %s UNION SELECT id FROM insider_trades "
                      "WHERE buyer_id IS NULL AND insider_name = %s)")
            _params = [str(buyer_name), str(buyer_name)]
        elif buyer_key:
            if str(buyer_key).startswith("b"):
                _where, _params = ("WHERE v.id IN (SELECT id FROM insider_trades WHERE buyer_id = %s)",
                               [int(str(buyer_key)[1:])])
            else:
                _where, _params = ("WHERE v.id IN (SELECT id FROM insider_trades WHERE buyer_id IS NULL AND insider_name = %s)",
                               [str(buyer_key)[2:]])
        query = f"""
            SELECT v.*, t.buyer_id, b.display_name AS buyer_name, b.member_names,
                   s.tags AS sig_tags, s.mom_30d_pct AS sig_mom30, s.mom_90d_pct AS sig_mom90,
                   s.pct_of_company AS sig_pct_company, s.prior_n AS sig_prior_n,
                   s.prior_mean AS sig_prior_mean, s.out_of_sample AS sig_oos
            FROM {SOURCE_VIEW} v
            LEFT JOIN insider_trades t ON t.id = v.id
            LEFT JOIN buyers b ON b.buyer_id = t.buyer_id
            LEFT JOIN signal_log s ON s.id = v.id
            {_where}
            ORDER BY v.transaction_date DESC
            LIMIT %s;
        """
        df = pd.read_sql(query, conn, params=_params + [int(limit_rows)])
    finally:
        conn.close()

    if df.empty:
        return df

    df["buyer_key"] = df["buyer_id"].apply(lambda x: f"b{int(x)}" if pd.notnull(x) else None)
    df["buyer_key"] = df["buyer_key"].fillna("n:" + df["insider_name"].astype(str))
    df["buyer_name"] = df["buyer_name"].fillna(df["insider_name"])
    df["member_names"] = df["member_names"].fillna("")

    df = df.groupby(["transaction_date", "ticker", "buyer_key"], as_index=False).agg({
        "buyer_name": "first",
        "member_names": "first",
        "insider_name": "first",
        "sector": "first",
        "insider_title": "first",
        "shares_bought": "sum",
        "shares_owned_following": "last",
        "est_value": "sum",
        "market_cap": "first",
        "market_cap_category": "first",
        "benchmark_ticker": "first",
        "return_60d_pct": "first",
        "return_180d_pct": "first",
        "bench_return_60d_pct": "first",
        "bench_return_180d_pct": "first",
        "sig_tags": "first",
        "sig_mom30": "first",
        "sig_mom90": "first",
        "sig_pct_company": "first",
        "sig_prior_n": "first",
        "sig_prior_mean": "first",
        "sig_oos": "first",
    })

    df["parsed_date"] = pd.to_datetime(df["transaction_date"].astype(str).str[:10])
    current_date = pd.Timestamp.now().normalize()

    days_elapsed = (current_date - df["parsed_date"]).dt.days

    def horizon_alpha(stock_col, bench_col, days_required):
        a = pd.to_numeric(df[stock_col], errors="coerce") - pd.to_numeric(df[bench_col], errors="coerce")
        labels = [fmt_pct(v) if pd.notnull(v) else ("Pending" if d < days_required else "N/A")
                  for v, d in zip(a, days_elapsed)]
        return a.where(a.notnull(), None), labels

    df["alpha_60d_num"], df["60D Alpha"] = horizon_alpha("return_60d_pct", "bench_return_60d_pct", 60)
    df["alpha_180d_num"], df["180D Alpha"] = horizon_alpha("return_180d_pct", "bench_return_180d_pct", 180)

    # From here on the buyer's display name is the name shown everywhere on the directory tab
    df["insider_name"] = df["buyer_name"]

    return df


def filter_out_institutions(df, hide_flag):
    if not hide_flag or df.empty:
        return df
    fund_keywords = [
        "LLC", "L.P.", "PARTNERS", "FUNDS", "CAPITAL", "INVESTMENT", "MANAGEMENT"
    ]
    pattern = "|".join(fund_keywords)
    return df[
        ~df["insider_name"].str.upper().str.contains(pattern, na=False)
    ].reset_index(drop=True)


@st.cache_data(ttl=300)
def load_buyer_summary(hide_flag):
    """Fast path: the finished table written by build_buyer_summary.py. Returns None if it is not there yet."""
    conn = get_db_connection()
    try:
        df = pd.read_sql(
            """SELECT latest_purchase AS "Latest Purchase", buyer_key AS "Buyer Key", search_text AS "Search Text",
                      insider_name AS "Insider Name", track_record_rating AS "Track Record Rating",
                      latest_ticker AS "Latest Ticker", all_tickers AS "All Tickers", purchases AS "Purchases",
                      buying_episodes AS "Buying Episodes", matured_episodes AS "Matured Episodes",
                      no_price_data AS "No Price Data", avg_60d_alpha AS "Avg 60D Alpha",
                      avg_180d_alpha AS "Avg 180D Alpha", total_invested AS "Total Invested ($)"
               FROM buyer_summary WHERE variant = %s""",
            conn, params=["no_institutions" if hide_flag else "all"])
    except Exception:
        return None
    finally:
        conn.close()
    return df if not df.empty else None


def build_buyer_table(hide_flag):
    fast = load_buyer_summary(hide_flag)
    if fast is not None:
        return fast
    return build_buyer_table_live(hide_flag)


@st.cache_data(ttl=600, show_spinner="Loading buyer records (first time only)...")
def build_buyer_table_live(hide_flag):
    """Slow fallback: builds the whole buyers table from raw rows (used only if buyer_summary is empty)."""
    dir_source = filter_out_institutions(load_full_history_for_directory(), hide_flag)
    if dir_source.empty:
        return pd.DataFrame()
    grouped_records = []
    for buyer_key, grp in dir_source.groupby("buyer_key"):
        insider = grp["insider_name"].iloc[0]
        grp_sorted = grp.sort_values(by="parsed_date", ascending=False)
        latest_tx_date = str(grp_sorted["transaction_date"].iloc[0])[:10]
        latest_ticker = grp_sorted["ticker"].iloc[0]
        all_tickers = ", ".join(grp_sorted["ticker"].unique())
        total_trades = len(grp_sorted)
        total_invested = grp_sorted["est_value"].sum()

        # BUYING EPISODES: purchases of the same ticker by the same buyer, each within 30 days of the
        # previous one, are ONE decision. Performance is measured from the FIRST purchase of each episode.
        asc = grp_sorted.sort_values(["ticker", "parsed_date"])
        gap_days = asc.groupby("ticker")["parsed_date"].diff().dt.days
        asc = asc.assign(_new_ep=(gap_days.isna() | (gap_days > 30)))
        episodes = asc[asc["_new_ep"]]
        n_episodes = len(episodes)

        matured_60 = episodes["alpha_60d_num"].dropna()
        matured_180 = episodes["alpha_180d_num"].dropna()

        avg_60_alpha = matured_60.mean() if not matured_60.empty else None
        avg_180_alpha = matured_180.mean() if not matured_180.empty else None
        matured_trade_count = len(episodes[episodes["alpha_60d_num"].notnull() | episodes["alpha_180d_num"].notnull()])

        if matured_trade_count < 3:   # launch bar: no rating until 3 matured buying episodes
            rating = "⏳ Too early to rate"
        else:
            valid_horizon_means = [x for x in [avg_60_alpha, avg_180_alpha] if x is not None]
            blended_horizon_alpha = sum(valid_horizon_means) / len(valid_horizon_means)

            if blended_horizon_alpha >= 5.0:
                rating = "🏆 Strong Performer"
            elif blended_horizon_alpha >= -2.0:
                rating = "⚖️ Medium Performer"
            else:
                rating = "📉 Poor Performer"

        # Episodes old enough to have a 60D/180D result but with NO price data (delisted, acquired,
        # foreign...). They can't be scored, so show them and flag the rating instead of hiding them.
        elapsed_days = (pd.Timestamp.now().normalize() - episodes["parsed_date"]).dt.days
        unpriced = int((episodes["alpha_60d_num"].isna() & episodes["alpha_180d_num"].isna()
                        & (elapsed_days >= 90)).sum())
        if n_episodes and unpriced / n_episodes > 0.2 and not rating.startswith("⏳"):
            rating += " ⚠️"

        grouped_records.append({
            "Latest Purchase": latest_tx_date,
            "Buyer Key": buyer_key,
            "Search Text": f"{insider} {grp['member_names'].iloc[0]}",
            "Insider Name": insider,
            "Track Record Rating": rating,
            "Latest Ticker": latest_ticker,
            "All Tickers": all_tickers,
            "Purchases": total_trades,
            "Buying Episodes": n_episodes,
            "Matured Episodes": matured_trade_count,
            "No Price Data": unpriced,
            "Avg 60D Alpha": fmt_pct(avg_60_alpha),
            "Avg 180D Alpha": fmt_pct(avg_180_alpha),
            "Total Invested ($)": f"${total_invested:,.0f}",
        })

    return pd.DataFrame(grouped_records)


def log_visit():
    """Record ONE anonymous visit per browser session: time, a random id, and the optional ?src= tag.
    No names, IP addresses or personal data. Visits from a link ending in ?src=me (or ?stats=...) are skipped."""
    if st.session_state.get("visit_logged"):
        return
    st.session_state["visit_logged"] = True
    try:
        src = str(st.query_params.get("src", "") or "").strip()[:40]
        if src.lower() == "me" or st.query_params.get("stats"):
            return
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO site_visits (session_id, source) VALUES (%s, %s)",
                            (uuid.uuid4().hex, src or None))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass   # the counter must never break the page


def show_owner_stats():
    """Visitor numbers, shown ONLY when the link ends in ?stats=<your key> and STATS_KEY is set in Streamlit secrets."""
    try:
        key = st.secrets.get("STATS_KEY")
    except Exception:
        key = None
    given = st.query_params.get("stats")
    if not key or not given or not hmac.compare_digest(str(given), str(key)):
        return
    try:
        conn = get_db_connection()
        try:
            daily = pd.read_sql("SELECT day, visits FROM visits_summary WHERE day >= CURRENT_DATE - 29 ORDER BY day", conn)
            total = pd.read_sql("SELECT COUNT(*) AS n FROM site_visits", conn)["n"].iloc[0]
            srcs = pd.read_sql(
                "SELECT COALESCE(source, '(no tag)') AS source, COUNT(*) AS visits FROM site_visits "
                "WHERE visited_at >= now() - interval '30 days' GROUP BY 1 ORDER BY 2 DESC LIMIT 15", conn)
        finally:
            conn.close()
    except Exception as e:
        st.warning(f"Visitor stats not available yet: {e}")
        return
    with st.expander("📈 Visitor stats (owner only)", expanded=True):
        today = pd.Timestamp.now(tz="America/New_York").date()
        d = daily.copy()
        d["day"] = pd.to_datetime(d["day"]).dt.date
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Visits today", int(d.loc[d["day"] == today, "visits"].sum()))
        c2.metric("Last 7 days", int(d.loc[d["day"] > today - pd.Timedelta(days=7), "visits"].sum()))
        c3.metric("Last 30 days", int(d["visits"].sum()))
        c4.metric("All time", int(total))
        if not d.empty:
            st.bar_chart(d.set_index("day")["visits"])
        if not srcs.empty:
            st.caption("Where visits came from (last 30 days), by the ?src= tag on the link")
            st.dataframe(srcs, hide_index=True, use_container_width=True)
        st.caption("One visit = one browser session. A person who returns tomorrow counts again, "
                   "and several tabs count separately. Visits tagged ?src=me are never recorded.")


log_visit()
show_owner_stats()

SUBSTACK_URL = "https://buyerledger.substack.com/subscribe"

st.markdown(
    "<style>"
    ".block-container{padding-top:2.6rem !important;padding-bottom:1rem !important;} "
    "header[data-testid='stHeader']{height:2.4rem !important;} "
    "div[data-testid='stVerticalBlock']{gap:0.45rem !important;} "
    "div[data-testid='stHorizontalBlock']{gap:0.5rem !important;} "
    "div[data-testid='stImage']{margin:0 !important;} "
    "div[data-testid='stRadio']{margin:0 !important;} "
    "div[data-testid='stTextInput']{margin:0 !important;} "
    "hr{margin:0.6rem 0 !important;}"
    "</style>",
    unsafe_allow_html=True,
)
_logo_col, _title_col = st.columns([1, 14])
with _logo_col:
    if os.path.exists("logo.png"):
        st.image("logo.png", width=44)
with _title_col:
    st.markdown(
        "<div style='font-size:1.7rem;font-weight:700;line-height:1.1;margin-top:2px'>Buyer Ledger "
        "<span style='font-size:0.95rem;font-weight:400;color:#888'>· Insider buying, brought to life.</span></div>",
        unsafe_allow_html=True,
    )

VIEW_BUYERS = "🕵️ Buyers & track records"
VIEW_FEED = "📊 Latest purchases"
# Only the selected view runs (st.tabs ran BOTH on every click, which made the page slow, especially on phones).
_v_col, _link_col = st.columns([4, 2])
with _v_col:
    view = st.radio("View", [VIEW_BUYERS, VIEW_FEED], horizontal=True,
                    label_visibility="collapsed", key="main_view")
with _link_col:
    st.caption(f"[Free weekly issue]({SUBSTACK_URL})")

st.sidebar.header("Filter Dashboard")
hide_institutions = st.sidebar.checkbox(
    "Hide Institutional / Fund Entities", value=False
)

_MONTHS = ["All Months", "January", "February", "March", "April", "May", "June",
           "July", "August", "September", "October", "November", "December"]

if view == VIEW_BUYERS:
    buyer_year = st.sidebar.selectbox("Latest purchase: year", ["All Years", "2026", "2025", "2024"])
    buyer_month = st.sidebar.selectbox("Latest purchase: month", _MONTHS, index=0)
    buyer_ratings = st.sidebar.multiselect(
        "Track record rating", ["Strong", "Medium", "Poor", "Too early to rate"],
        help="Show only buyers with these ratings. Leave empty to show all.")
    buyer_min_eps = st.sidebar.slider(
        "Minimum episodes with results", 0, 10, 0,
        help="Hide buyers with fewer buying episodes old enough to have a measured result.")

if view == VIEW_FEED:
    selected_year = st.sidebar.selectbox(
        "Filter by Year", ["All Years", "2026", "2025", "2024", "Older"]
    )

    months = [
        "All Months", "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ]
    selected_month = st.sidebar.selectbox("Filter by Month", months, index=0)

    max_rows = st.sidebar.slider(
        "Max Rows to Load", 50, 1000, 100, step=50
    )

    df_feed_raw = load_filtered_feed(selected_year, selected_month, max_rows)
    df = filter_out_institutions(df_feed_raw, hide_institutions)

    show_flags_only = st.sidebar.checkbox(
        "Show only rows with a signal tag", value=False
    )

    show_all_cols = st.sidebar.checkbox(
        "Show all table columns (wider)", value=False,
        help="The default table shows the main columns. Turn this on to also see sector, shares, company size and benchmark.",
    )

    st.sidebar.markdown("---")
    with st.sidebar.expander("🧪 Signal tags (experimental)"):
        _ev_df, _ev_lo, _ev_hi = load_tag_evidence()
        for _k in ("record", "strength", "mega", "size"):
            st.markdown(tag_box_html(_k, _ev_df, compact=True), unsafe_allow_html=True)
        st.markdown("""
**Blank** = no tag. Most purchases have none. Click a tag under the table for the full data.

Colours compare each tag with all purchases, on past data. Rules were found on that data and **frozen on 2026-11-30**;
purchases from 2026-10-01 on are a true out-of-sample test. Effects are small and may not hold. Not predictions.
""")

    if not df.empty:
        st.sidebar.markdown("---")
        st.sidebar.markdown("### 💾 Export Data")
        csv_export = df.to_csv(index=False).encode("utf-8")
        st.sidebar.download_button(
            label="📥 Download Current Feed (CSV)",
            data=csv_export,
            file_name="insider_trades_filtered.csv",
            mime="text/csv",
        )


if view == VIEW_FEED:
    if not df.empty:
        display_source = df
        if show_flags_only:
            display_source = display_source[display_source["Signals"] != ""]

        feed_search = st.text_input("Search", "", key="feed_search",
                                    placeholder="🔍 Search ticker, insider or title (searches the rows loaded; raise Max Rows in the sidebar for more)",
                                    label_visibility="collapsed")
        if feed_search.strip():
            _q = feed_search.strip().upper()
            display_source = display_source[
                display_source["ticker"].astype(str).str.upper().str.contains(_q, regex=False, na=False)
                | display_source["insider_name"].astype(str).str.upper().str.contains(_q, regex=False, na=False)
                | display_source["insider_title"].astype(str).str.upper().str.contains(_q, regex=False, na=False)
            ]

        # The main columns are always shown. The rest sit behind a sidebar checkbox so the table fits
        # on screen, and every detail is also shown when you click a row.
        table_cols = [
            ("transaction_date", "Transaction Date"),
            ("Signals", "🧪 Signals"),
            ("ticker", "Ticker"),
            ("insider_name", "Insider Name"),
            ("insider_title", "Title"),
            ("Est. Value ($)", "Est. Value ($)"),
            ("Total Return", "Return to Date"),
            ("60D Alpha", "60-Day vs Market"),
            ("180D Alpha", "180-Day vs Market"),
        ]
        if show_all_cols:
            table_cols += [
                ("sector", "Sector"),
                ("Shares Bought", "Shares Bought"),
                ("Unrealized Gain", "Unrealized Gain (Inc. Divs)"),
                ("Market Cap at Tx", "Market Cap at Tx"),
                ("market_cap_category", "Market Cap Tier"),
                ("benchmark_ticker", "Benchmark"),
                ("Benchmark Return", "Benchmark Return"),
                ("Alpha Return", "Return vs Market to Date"),
            ]

        display_df = display_source[[src for src, _ in table_cols]].copy()
        display_df.columns = [label for _, label in table_cols]

        _vs_market_help = (
            "How far the stock finished ahead of (+) or behind (-) a market index matched to the company's size, "
            "in percentage points, {n} days after the purchase. "
            "“Pending” = not enough time has passed. “N/A” = no price data (for example the company was later acquired)."
        )
        event = st.dataframe(
            display_df,
            use_container_width=True,
            on_select="rerun",
            selection_mode="single-row",
            key="insider_table_selection",
            column_config={
                "🧪 Signals": st.column_config.TextColumn(width="small"),
                "Return to Date": st.column_config.TextColumn(
                    help="The stock's price change since the purchase, with dividends. “Too new” = bought in the last 2 days."
                ),
                "60-Day vs Market": st.column_config.TextColumn(help=_vs_market_help.format(n=60)),
                "180-Day vs Market": st.column_config.TextColumn(help=_vs_market_help.format(n=180)),
            },
        )

        selected_indices = event.get("selection", {}).get("rows", [])

        st.markdown("### 🔍 Inspect a Trade")
        if len(selected_indices) > 0:
            selected_row = display_source.iloc[selected_indices[0]]
            st.write(f"**Selected:** {selected_row['ticker']} — {selected_row['insider_name']} ({str(selected_row['transaction_date'])[:10]})")
            col_a, col_b = st.columns(2)
            with col_a:
                st.write(f"**Title:** {selected_row['insider_title']}  |  **Sector:** {selected_row['sector']}")
                st.write(f"**Shares bought:** {selected_row['Shares Bought']}  |  **Estimated value:** {selected_row['Est. Value ($)']}")
                st.write(f"**Company size at purchase:** {selected_row['Market Cap at Tx']} ({selected_row['market_cap_category']})")
                st.write(f"**Return to date:** {selected_row['Total Return']}  |  **Gain/loss:** {selected_row['Unrealized Gain']}")
                st.write(f"**Market index ({selected_row['benchmark_ticker']}, matched to company size) to date:** {selected_row['Benchmark Return']}  |  **Stock vs market to date:** {selected_row['Alpha Return']}")
                st.write(f"**60-day result vs market:** {selected_row['60D Alpha']}  |  **180-day result vs market:** {selected_row['180D Alpha']}")
                st.write(f"**Signals:** {selected_row['Signals'] or 'none'}")
                if pd.notnull(selected_row.get("sig_oos")):
                    st.caption("Out-of-sample (the rules were frozen before this trade's result existed)." if bool(selected_row["sig_oos"]) else "In-sample (the rules were found using data like this).")
            with col_b:
                def _p(v):
                    return fmt_pct(v) if pd.notnull(v) else "N/A"
                st.write("**Stock move in the 90 days before the purchase:** " + _p(selected_row.get("sig_mom90")))
                st.write("**Stock move in the 30 days before the purchase:** " + _p(selected_row.get("sig_mom30")))
                pc = selected_row.get("sig_pct_company")
                st.write("**Purchase as % of the company's value:** " + (f"{float(pc):.3f}%" if pd.notnull(pc) else "N/A"))
                pn, pm = selected_row.get("sig_prior_n"), selected_row.get("sig_prior_mean")
                st.write("**Buyer's earlier record:** " + (f"{int(pn)} earlier completed buying episodes, average 60-day result vs market {fmt_pct(pm)}" if pd.notnull(pn) and int(pn) > 0 and pd.notnull(pm) else "no earlier completed episodes"))
            ev_df, ev_lo, ev_hi = load_tag_evidence()
            shown = [k for k in ("strength", "record", "mega") if TAG_INFO[k]["icon"] in str(selected_row["Signals"])]
            for k in shown:
                with st.expander(f"{TAG_INFO[k]['icon']} Why this trade is tagged: {TAG_INFO[k]['name']}"):
                    render_tag_evidence(k, ev_df, ev_lo, ev_hi)
        else:
            st.info("👆 Click any row in the table above to see its details.")

        st.markdown("---")
        st.subheader("🧪 The tags and the data behind them")
        st.caption("Click a tag to see what it means and how those purchases actually did. Numbers update automatically.")
        ev_df, ev_lo, ev_hi = load_tag_evidence()
        for k in ("record", "strength", "mega", "size"):
            with st.expander(f"{TAG_INFO[k]['icon']} {TAG_INFO[k]['name']}" + ("  (recorded, not shown on rows)" if k == "size" else "")):
                render_tag_evidence(k, ev_df, ev_lo, ev_hi)
    else:
        st.warning("No transactions found for the selected filters.")

else:

    _all_buyers = build_buyer_table(hide_institutions)

    if not _all_buyers.empty:
        _s1, _s2, _s3 = st.columns([4, 2, 2])
        search_query = _s1.text_input("Search", "", key="dir_search", placeholder="🔍 Search buyer name or ticker",
                                      label_visibility="collapsed")
        rated_only = _s2.checkbox("Has track record", value=False,
                                  help="Only buyers with 3 or more buying episodes old enough to have a measured result.")
        more_cols = _s3.checkbox("More columns", value=False)

        agg_df = _all_buyers

        if search_query:
            q = search_query.upper()
            agg_df = agg_df[
                agg_df["Insider Name"].str.upper().str.contains(q, na=False) |
                agg_df["Search Text"].str.upper().str.contains(q, regex=False, na=False) |
                agg_df["All Tickers"].str.upper().str.contains(q, na=False)
            ]

        if rated_only:
            agg_df = agg_df[~agg_df["Track Record Rating"].str.startswith("⏳")]
        if buyer_year != "All Years":
            agg_df = agg_df[agg_df["Latest Purchase"].str[:4] == buyer_year]
        if buyer_month != "All Months":
            agg_df = agg_df[agg_df["Latest Purchase"].str[5:7].astype(int) == _MONTHS.index(buyer_month)]
        if buyer_ratings:
            _mask = pd.Series(False, index=agg_df.index)
            for _r in buyer_ratings:
                _mask |= agg_df["Track Record Rating"].str.contains(_r, regex=False)
            agg_df = agg_df[_mask]
        if buyer_min_eps:
            agg_df = agg_df[agg_df["Matured Episodes"] >= buyer_min_eps]

        agg_df = agg_df.sort_values(by="Latest Purchase", ascending=False).reset_index(drop=True)

        _buyer_cols = ["Latest Purchase", "Insider Name", "Latest Ticker", "Track Record Rating",
                       "Matured Episodes", "Avg 60D Alpha"]
        if more_cols:
            _buyer_cols += ["All Tickers", "Purchases", "Buying Episodes", "No Price Data",
                            "Avg 180D Alpha", "Total Invested ($)"]
        _buyer_config = {
            "Buying Episodes": st.column_config.NumberColumn(
                "Buying Episodes",
                help="Purchases of the same stock by the same buyer within 30 days of each other count as one episode.",
            ),
            "Matured Episodes": st.column_config.NumberColumn(
                "Episodes with Results",
                help="Episodes old enough (60+ days) to have a measured result.",
            ),
            "No Price Data": st.column_config.NumberColumn(
                "Can't Be Scored",
                help="Old episodes with no price history, for example because the company was later acquired or delisted.",
            ),
            "Avg 60D Alpha": st.column_config.TextColumn(
                "Avg 60-Day vs Market",
                help="Average of how far each episode finished ahead of (+) or behind (-) its market index after 60 days, in percentage points.",
            ),
            "Avg 180D Alpha": st.column_config.TextColumn(
                "Avg 180-Day vs Market",
                help="The same measure after 180 days.",
            ),
        }
        _buyer_config = {k: v for k, v in _buyer_config.items() if k in _buyer_cols}

        p_event = st.dataframe(
            agg_df[_buyer_cols],
            use_container_width=True,
            hide_index=True,
            column_config=_buyer_config,
            on_select="rerun",
            selection_mode="single-row",
            key="purchaser_table_selection"
        )

        p_selected_indices = p_event.get("selection", {}).get("rows", [])
        if len(p_selected_indices) > 0:
            chosen_row = agg_df.iloc[p_selected_indices[0]]
            chosen_purchaser = chosen_row["Insider Name"]
            chosen_key = chosen_row["Buyer Key"]

            st.markdown("---")
            st.markdown(f"### 📄 Full trade history: {chosen_purchaser}")

            st.caption("A rating describes this buyer's past results. It is not a prediction: in our data, past record has been only a weak hint about the next purchase.")
            # The rating column is wider so text like "Medium Performer" is not cut off.
            m1, m2, m3, m4 = st.columns([2.2, 1.3, 1.3, 1.3])
            m1.metric("Track Record Rating", chosen_row["Track Record Rating"])
            m2.metric("Episodes with Results", f"{chosen_row['Matured Episodes']} of {chosen_row['Buying Episodes']}",
                      help="An episode = purchases of the same stock within 30 days of each other, counted once, measured from the first purchase. It has a result once 60+ days have passed.")
            m3.metric("Avg 60-Day vs Market", chosen_row["Avg 60D Alpha"],
                      help="Average of how far each episode finished ahead of (+) or behind (-) its market index after 60 days, in percentage points.")
            m4.metric("Avg 180-Day vs Market", chosen_row["Avg 180D Alpha"],
                      help="The same measure after 180 days.")

            # Enrich ONLY the selected buyer's trades on demand (fast!)
            raw_buyer_df = load_full_history_for_directory(5000, chosen_key).copy()
            if raw_buyer_df.empty:
                raw_buyer_df = load_full_history_for_directory(5000, None, chosen_purchaser).copy()
            if raw_buyer_df.empty:
                st.info("No trade rows found for this buyer (key: " + str(chosen_key) + "). Please tell the site owner.")
                st.stop()
            enriched_buyer_df = enrich_dataframe(raw_buyer_df).sort_values(by="parsed_date", ascending=False)

            purchaser_trades = enriched_buyer_df[[
                "transaction_date", "ticker", "Signals",
                "Shares Bought", "Est. Value ($)", "Total Return", "Alpha Return", "60D Alpha", "180D Alpha"
            ]]
            purchaser_trades.columns = [
                "Transaction Date", "Ticker", "🧪 Signals",
                "Shares Bought", "Est. Value ($)", "Return to Date", "Stock vs Market to Date", "60-Day vs Market", "180-Day vs Market"
            ]
            st.dataframe(
                purchaser_trades,
                use_container_width=True,
                column_config={"🧪 Signals": st.column_config.TextColumn(width="small")},
            )
        else:
            st.info("👆 Click any buyer above to see their full trade history and how each purchase did against the market.")
    else:
        st.warning("No historical data available.")


st.markdown("---")
with st.expander("ℹ️ How this works & its limits"):
    st.markdown("""
**What is tracked.** Open-market stock purchases (SEC Form 4, transaction code P) of **$50,000 or more** in a
single filing day, by company insiders and large holders. Coverage starts **January 2024**. Sales, stock awards,
option exercises, gifts and shares withheld for taxes are not included, even though they also appear on Form 4.

**What is left out.** Purchases that are part of an IPO, follow-on offering or private placement (identified from the
filing's own footnotes and price patterns), market makers, mutual funds, non-US listings and weekend-dated filings.
A few filings are checked and excluded by hand. No filter is perfect, so always confirm important trades on
[SEC EDGAR](https://www.sec.gov/edgar/search/).

**Buyers.** A person and the funds or firms that file *together* with them on the same Form 4 are combined into one
buyer. Similar names are never merged unless confirmed by hand.

**Track record.** Purchases of the same stock by the same buyer within 30 days count as **one buying episode**,
measured from its first purchase. Returns are the stock's price change over 60 and 180 days compared with a
benchmark chosen by company size at purchase (small = IWM, mid = IJH, large = SPY). A buyer is only rated after
**3 episodes with results** (60+ days old): Strong (beat the market by 5 points or more on average), Medium (between 2 points behind and 5 ahead), Poor (more than 2 points behind).
Stocks that were delisted or acquired have no price data. These are counted in the "Can't Be Scored" column,
and a ⚠️ next to a rating means over 20% of that buyer's episodes could not be scored.

**Signal tags (experimental, no score).** We tested every idea we could (insider title, dollar size, position
increase, company size, sector, cluster buying, momentum, buyer record) against actual results. Most predicted nothing,
so there is no score. Four weak patterns showed up in more than one year: stocks that were **already rising**,
**meaningful-size** purchases (not tiny ones), buyers with a **good track record**, and **mega-caps** (which lag).
We tested about 45 ideas, so some of this may be chance. In particular, a buyer's past record is only a weak hint about
their next purchase: when we count each buying spree once, the difference is small and not reliable. The rules were **frozen on 2026-11-30** and every purchase is
logged with its tags at the time, so we can show how they really perform. Among purchases we could score, the typical
one did not beat its benchmark, and the averages are pulled up by a few big winners. About 1 in 9 purchases
cannot be scored (companies later acquired or delisted have no price history), so that statement may change
once we add a data source that keeps those stocks. A blank means no tag.

**Timing.** Insiders file up to two business days after a trade, and quarterly SEC data lags the newest filings,
so the newest rows are the least verified.
About 1 in 20 purchases is filed more than 5 days after the trade, and about 1 in 60 more than 30 days after.
Results are measured from the trade date, so for those late filings part of the move happened before the public could see it.

*This is research information, not investment advice. Past results do not predict future returns.*

Corrections and questions: thebuyerledger@gmail.com
""")
