"""health_check.py - READ-ONLY daily check. Exits with an error (-> GitHub emails you) if anything looks stale.
Checks: (1) newest purchase / newest load, (2) purchases missing momentum or tags, (3) nightly jobs actually ran."""
import json, os, subprocess, sys
from datetime import datetime, timedelta, timezone
import psycopg2

NIGHTLY = ["Patch Prices", "Fill Price Momentum", "Log Signal Tags", "Link Buyers"]
MAX_JOB_AGE_H = 36          # a daily job older than this did not run (or was skipped)
MAX_DATA_AGE_DAYS = 5       # newest purchase date, covers weekends and holidays
MAX_LOAD_AGE_DAYS = 4       # newest row added to the table
MAX_MISSING = 5             # purchases older than 3 days that should already have momentum / tags


def judge_data(newest_tx, newest_load, missing_momentum, missing_log, today, now):
    """Pure function: returns a list of problem strings."""
    problems = []
    if newest_tx is None or (today - newest_tx).days > MAX_DATA_AGE_DAYS:
        problems.append(f"newest purchase is {newest_tx} (older than {MAX_DATA_AGE_DAYS} days): live loader may be stuck")
    if newest_load is None or (now - newest_load) > timedelta(days=MAX_LOAD_AGE_DAYS):
        problems.append(f"no new rows added since {newest_load} (more than {MAX_LOAD_AGE_DAYS} days)")
    if missing_momentum > MAX_MISSING:
        problems.append(f"{missing_momentum} purchases (3-60 days old) have no momentum check: Fill Price Momentum may not be running")
    if missing_log > MAX_MISSING:
        problems.append(f"{missing_log} purchases with momentum are not in signal_log: Log Signal Tags may not be running")
    return problems


def judge_job(name, created_at, conclusion, now):
    """Pure function: problem string or None for one workflow's most recent run."""
    if created_at is None:
        return f"{name}: no runs found"
    age_h = (now - created_at).total_seconds() / 3600
    if age_h > MAX_JOB_AGE_H:
        return f"{name}: last run was {age_h:.0f} hours ago (did the schedule skip?)"
    if conclusion not in ("success", None, ""):
        return f"{name}: latest run finished with '{conclusion}'"
    return None


def db_problems(now):
    conn = psycopg2.connect(os.environ["SUPABASE_DB_URL"])
    cur = conn.cursor()
    cur.execute("SELECT MAX(transaction_date) FROM insider_trades_open_market")
    newest_tx = cur.fetchone()[0]
    cur.execute("SELECT MAX(created_at) FROM insider_trades")
    newest_load = cur.fetchone()[0]
    cur.execute("""SELECT COUNT(*) FROM insider_trades t
                   WHERE t.id IN (SELECT id FROM insider_trades_open_market)
                     AND t.transaction_date BETWEEN CURRENT_DATE - 60 AND CURRENT_DATE - 3
                     AND t.mom_checked_at IS NULL""")
    missing_momentum = cur.fetchone()[0]
    cur.execute("""SELECT COUNT(*) FROM insider_trades t
                   WHERE t.id IN (SELECT id FROM insider_trades_open_market)
                     AND t.mom_checked_at IS NOT NULL
                     AND t.transaction_date >= DATE '2026-11-30' - 0 AND t.transaction_date <= CURRENT_DATE - 3
                     AND NOT EXISTS (SELECT 1 FROM signal_log s WHERE s.id = t.id)""")
    missing_log = cur.fetchone()[0]
    conn.close()
    if newest_load is not None and newest_load.tzinfo is None:
        newest_load = newest_load.replace(tzinfo=timezone.utc)
    print(f"newest purchase {newest_tx} | newest load {newest_load} | missing momentum {missing_momentum} | missing log {missing_log}")
    return judge_data(newest_tx, newest_load, missing_momentum, missing_log, now.date(), now)


def job_problems(now):
    out = []
    for name in NIGHTLY:
        try:
            res = subprocess.run(["gh", "run", "list", "--workflow", name, "--limit", "1",
                                  "--json", "createdAt,conclusion,status"],
                                 capture_output=True, text=True, timeout=60)
            runs = json.loads(res.stdout or "[]")
        except Exception as e:
            out.append(f"{name}: could not read run history ({str(e)[:60]})")
            continue
        if not runs:
            out.append(judge_job(name, None, None, now)); continue
        r = runs[0]
        created = datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00"))
        concl = r.get("conclusion") if r.get("status") == "completed" else None
        print(f"{name}: last run {created}  {r.get('status')}/{r.get('conclusion')}")
        p = judge_job(name, created, concl, now)
        if p:
            out.append(p)
    return out


def main():
    now = datetime.now(timezone.utc)
    problems = db_problems(now) + job_problems(now)
    if problems:
        print("\nPROBLEMS FOUND:")
        for p in problems:
            print(" -", p)
        sys.exit(1)
    print("\nAll checks passed.")


if __name__ == "__main__":
    main()
