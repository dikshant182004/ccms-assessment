# -*- coding: utf-8 -*-
"""
Simulated High Court middleware, for local testing only. Standard library only.

    python mock_hc_middleware.py            # serves on http://localhost:8025

It serves data/hc_middleware_cases.csv. Responses reflect the middleware as it stood at `until`,
so replaying a past run (python ccms_fetch.py --now ...) gives what that run would have seen.

Endpoints (all times IST, format YYYY-MM-DDTHH:MM)
    GET /api/cases?since=...&until=...
        Cases marked as government cases in the window (since, until], selected by
        marked_government_case_at. Add &by=updated to select by updated_at instead.
    GET /api/efiling?limit=100&offset=0
        Raw e-filings, before anyone marks them as government cases.
        Available from the High Court but never used by CCMS.
    GET /health

Like the real middleware, it is not perfectly reliable. Set environment variables to change that:
    FAIL_RATE   (default 0.05)  share of /api/cases calls that return 503 or hang for 35 s
    RESEND_RATE (default 0.02)  share of records that are sent again in a later response
"""
import csv
import json
import os
import random
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "..", "data")
FAIL_RATE = float(os.environ.get("FAIL_RATE", "0.05"))
RESEND_RATE = float(os.environ.get("RESEND_RATE", "0.02"))
TS = "%Y-%m-%d %H:%M:%S"

with open(os.path.join(DATA, "hc_middleware_cases.csv"), encoding="utf-8") as fh:
    CASES = list(csv.DictReader(fh))
for c in CASES:
    c["_marked"] = datetime.strptime(c["marked_government_case_at"], TS)
    c["_created"] = datetime.strptime(c["created_at"], TS)
    c["_updated"] = datetime.strptime(c["updated_at"], TS)
with open(os.path.join(DATA, "ai", "efilings_unlabelled.csv"), encoding="utf-8") as fh:
    EFILINGS = list(csv.DictReader(fh))

_resend = []


def as_of(c, at):
    """the record as the middleware held it at time `at` (None if it did not exist yet)."""
    if c["_created"] > at:
        return None
    current = c["_updated"] <= at
    return {
        "cnr": c["cnr"],
        "sr_no": c["sr_no"],
        "case_no": c["case_no"] if current else c["sr_no"],
        "case_type": c["case_type"],
        "court": c["court"],
        "petitioner_name": c["petitioner_name"],
        "respondents": c["respondents"],
        "marked_government_case_at": c["marked_government_case_at"],
        "first_hearing_date": c["first_hearing_date"],
        "updated_at": c["updated_at"] if current else c["created_at"],
    }


class H(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/health":
            return self._send(200, {"status": "ok"})
        if u.path == "/api/efiling":
            off, lim = int(q.get("offset", 0)), min(int(q.get("limit", 100)), 500)
            return self._send(200, EFILINGS[off:off + lim])
        if u.path == "/api/cases":
            r = random.random()
            if r < FAIL_RATE / 2:
                return self._send(503, {"error": "Service Unavailable"})
            if r < FAIL_RATE:
                time.sleep(35)
                return self._send(504, {"error": "Gateway Timeout"})
            try:
                since = datetime.strptime(q["since"], "%Y-%m-%dT%H:%M")
                until = datetime.strptime(q["until"], "%Y-%m-%dT%H:%M")
            except (KeyError, ValueError):
                return self._send(400, {"error": "since and until are required, format YYYY-MM-DDTHH:MM"})
            field = "_updated" if q.get("by") == "updated" else "_marked"
            out = []
            for c in CASES:
                if since < c[field] <= until:
                    rec = as_of(c, until)
                    if rec is not None:
                        out.append(rec)
            extra = list(_resend); _resend.clear()
            for rec in out:
                if random.random() < RESEND_RATE:
                    _resend.append(rec)
            return self._send(200, out + extra)
        return self._send(404, {"error": "not found"})

    def log_message(self, fmt, *a):
        print("%s %s" % (datetime.now().strftime("%H:%M:%S"), fmt % a))


if __name__ == "__main__":
    print("mock HC middleware on http://localhost:8025  (%d records, FAIL_RATE=%s)" % (len(CASES), FAIL_RATE))
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8025"))
    print("mock HC middleware on http://%s:%d  (%d records, FAIL_RATE=%s)" % (host, port, len(CASES), FAIL_RATE))
    ThreadingHTTPServer((host, port), H).serve_forever()
