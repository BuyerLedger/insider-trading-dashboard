"""rare_buys.py - emails you when a RARE buy shows up (score >= MIN_SCORE, people only, last 10 days).
Reads the database, never changes purchase data. It only writes its own small table (rare_alerts) so you are
never emailed about the same purchase twice. A candidate is NOT verified: check the Form 4 before you write about it.

Needs these GitHub secrets: SUPABASE_DB_URL, GMAIL_USER, GMAIL_APP_PASSWORD.
Set TEST_EMAIL=true to just send a test message."""
import os, smtplib, sys
from email.message import EmailMessage
import psycopg2

MIN_SCORE = int(os.environ.get("MIN_SCORE", "5"))
HERE = os.path.dirname(os.path.abspath(__file__))


def edgar_link(ticker):
    return f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={ticker}&type=4&dateb=&owner=include&count=40"


def money(v):
    return f"${float(v):,.0f}" if v is not None else "n/a"


def format_alert(r):
    d, ticker, name, title, val, pct, score, why, also = r[:9]
    lines = [f"{ticker}  |  {name} ({title})",
             f"  Bought {money(val)} on {d}" + (f", about {pct}% of the company" if pct is not None else ""),
             f"  Score {score}: {why}" + (f"  (also: {also})" if also else ""),
             f"  Form 4 list: {edgar_link(ticker)}"]
    if pct is not None and float(pct) >= 25:
        lines.append("  WARNING: that % of company looks too high to be real. Probably bad market cap data. Check before using.")
    return "\n".join(lines)


def build_body(rows):
    head = (f"{len(rows)} rare buy candidate(s) found (score {MIN_SCORE}+).\n"
            "These are CANDIDATES, not verified facts. Before writing about one:\n"
            "  1. Open the Form 4 on EDGAR and confirm it is an open-market purchase (code P) and the amounts match.\n"
            "  2. Check the company and the buyer are what we think (not a fund, gift, or unit placement).\n"
            "  3. Be careful with wording: describe what was filed, do not imply it predicts anything.\n")
    return head + "\n" + "\n\n".join(format_alert(r) for r in rows) + "\n"


def send_email(subject, body):
    user = os.environ.get("GMAIL_USER", "").strip()
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not user or not pw:
        sys.exit("STOP: GMAIL_USER or GMAIL_APP_PASSWORD is empty. Add both as REPOSITORY secrets in "
                 "Settings > Secrets and variables > Actions, with exactly those names.")
    if len(pw) != 16:
        sys.exit(f"STOP: the app password should be 16 letters with no spaces; the saved one has {len(pw)} characters.")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, os.environ.get("ALERT_TO", user), subject
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)


def main():
    if os.environ.get("TEST_EMAIL", "").lower() == "true":
        send_email("Buyer Ledger: test alert", "If you can read this, rare-buy email alerts are set up correctly.")
        print("Test email sent.")
        return
    sql = open(os.path.join(HERE, "rare_buys.sql")).read().replace("__MIN_SCORE__", str(MIN_SCORE))
    conn = psycopg2.connect(os.environ["SUPABASE_DB_URL"])
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS rare_alerts (
                         alert_key text PRIMARY KEY, score int, alerted_at timestamptz DEFAULT now())""")
        cur.execute("ALTER TABLE rare_alerts ENABLE ROW LEVEL SECURITY")
        cur.execute("REVOKE ALL ON rare_alerts FROM anon, authenticated")
        conn.commit()
        cur.execute(sql)
        rows = cur.fetchall()
        cur.execute("SELECT alert_key FROM rare_alerts")
        seen = {k for (k,) in cur.fetchall()}
        new = [r for r in rows if f"{r[9]}|{r[1]}|{r[0]}" not in seen]
        print(f"{len(rows)} candidates in the last 10 days, {len(new)} new.")
        if not new:
            return
        send_email(f"Buyer Ledger: {len(new)} rare buy candidate(s)", build_body(new))
        for r in new:   # only mark as sent AFTER the email went out
            cur.execute("INSERT INTO rare_alerts (alert_key, score) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (f"{r[9]}|{r[1]}|{r[0]}", r[6]))
        conn.commit()
        print("Email sent.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
