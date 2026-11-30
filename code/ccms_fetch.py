# -*- coding: utf-8 -*-
"""
CCMS - High Court middleware fetch job
Runs from cron every 2 hours:   0 */2 * * *  python ccms_fetch.py >> ../logs/ccms_fetch.log 2>&1

Pulls cases that the High Court has marked as government cases, routes each one
to a department using the main respondent (R-1), and stores it for the
department admin to approve and forward.

Maintained by the previous vendor until Oct 2026. Python 3.9+, standard library only.

Usage:
    python ccms_fetch.py                           # normal run (uses current time)
    python ccms_fetch.py --now "2026-11-12 16:00"  # replay a run at a given time (IST)
"""
import argparse
import json
import logging
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

MIDDLEWARE_URL = "http://localhost:8025"
DB_PATH = "ccms.db"
IST = timezone(timedelta(hours=5, minutes=30))  # the High Court middleware works in IST

logging.Formatter.converter = time.gmtime
logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)-5s %(message)s")
log = logging.getLogger("ccms_fetch")

DEPARTMENTS = [line.strip() for line in open("departments.txt", encoding="utf-8") if line.strip()]

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    case_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    cnr                TEXT,
    case_no            TEXT,
    case_type          TEXT,
    court              TEXT,
    petitioner_name    TEXT,
    respondents        TEXT,
    routed_department  TEXT,
    status             TEXT,
    first_hearing_date TEXT,
    received_at        TEXT
);
CREATE TABLE IF NOT EXISTS fetch_state (k TEXT PRIMARY KEY, v TEXT);
"""


def sanitize(value, maxlen=30):
    # fixed-width field in the legacy report module
    return value.strip().encode("utf-8")[:maxlen].decode("utf-8", errors="ignore")


def route(respondents):
    """Pick the department from R-1, e.g.
    'R-1 The Secretary to Government, Public Department, Secretariat, Chennai 600 009'"""
    r1 = respondents.split(";")[0]
    m = re.search(r"Government,\s*(.+?)\s+Department,", r1)
    if not m:
        return None
    name = m.group(1).strip()
    return name if name in DEPARTMENTS else None


def parse_hearing_date(s):
    # lenient parsing so fewer cases fail
    for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", help="run as if it were this IST time (YYYY-MM-DD HH:MM)")
    args = ap.parse_args()
    if args.now:
        now = datetime.strptime(args.now, "%Y-%m-%d %H:%M")
    else:
        now = datetime.now(IST).replace(tzinfo=None, second=0, microsecond=0)

    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    row = db.execute("SELECT v FROM fetch_state WHERE k='last_fetched'").fetchone()
    since = row[0] if row else "2026-01-01T00:00"
    until = now.strftime("%Y-%m-%dT%H:%M")
    log.info("fetch start window=(%s, %s]", since, until)

    # save cursor first so that a slow run does not fetch the same window twice
    db.execute("INSERT OR REPLACE INTO fetch_state VALUES ('last_fetched', ?)", (until,))
    db.commit()
    log.info("cursor saved last_fetched=%s", until)

    try:
        url = "%s/api/cases?since=%s&until=%s" % (MIDDLEWARE_URL, since, until)
        with urllib.request.urlopen(url, timeout=30) as resp:
            cases = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        log.error("fetch failed: %s", e)
        return
    except Exception as e:
        log.error("fetch failed: %s", getattr(e, "reason", e))
        return

    unrouted = 0
    for c in cases:
        dept = route(c["respondents"])
        if dept is None:
            unrouted += 1
        db.execute(
            "INSERT INTO cases (cnr, case_no, case_type, court, petitioner_name, respondents, routed_department,"
            " status, first_hearing_date, received_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (c["cnr"], c["case_no"], c["case_type"], c["court"], sanitize(c["petitioner_name"]), c["respondents"],
             dept, "PENDING_ADMIN" if dept else "NOT_DECIDED",
             parse_hearing_date(c["first_hearing_date"]), now.isoformat(sep=" ")))
    db.commit()
    log.info("fetched=%d inserted=%d unrouted=%d", len(cases), len(cases), unrouted)


if __name__ == "__main__":
    main()
