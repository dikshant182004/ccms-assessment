# -*- coding: utf-8 -*-
"""Mine respondent patterns from the supplied data to build and validate the routing rules.

Read-only analysis (no database). Outputs:

1. every distinct department-name variant that appears in a
   "Secretary to Government, X Department/Dept." respondent, with counts;
2. non-secretary authority prefixes (Collector, Tahsildar, Municipality, ...)
   and, for the labelled e-filings, the distribution of answering departments
   observed for each - this is the evidence for the officer rule table;
3. accuracy of the "first match in respondent order" policy on the labelled
   positives, once the candidate tables are applied;
4. coverage of the unlabelled filings.

Run:  python scripts/mine_routing.py
"""
from __future__ import annotations

import csv
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

DATA = REPO / "data"
SECRETARY_RE = re.compile(
    r"(?:additional chief |principal |special |joint )?secretary to government\s*,\s*(.+?)\s*(?:department|dept)\.?[,;]",
    re.IGNORECASE,
)


def load(path):
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def split_respondents(s):
    out = []
    for part in re.split(r"\s*;\s*", s or ""):
        part = re.sub(r"^R-\d+\s*", "", part.strip(), flags=re.IGNORECASE).strip()
        if part:
            out.append(part)
    return out


def main():
    hc = load(DATA / "hc_middleware_cases.csv")
    labelled = load(DATA / "ai" / "efilings_labelled.csv")
    unlabelled = load(DATA / "ai" / "efilings_unlabelled.csv")
    ccms = load(DATA / "ccms_cases.csv")
    departments = [r["department"] for r in load(DATA / "ai" / "departments.csv")]
    dept_set = {d.lower() for d in departments}
    print(f"departments.csv has {len(departments)} entries\n")

    # ---- 1. secretary variants -------------------------------------------------
    variants = Counter()
    for row in hc + ccms:
        for r in split_respondents(row.get("respondents", "")):
            m = SECRETARY_RE.search(r)
            if m:
                variants[m.group(1).strip().lower()] += 1
    for row in labelled + unlabelled:
        for r in split_respondents(row.get("respondents", "")):
            m = SECRETARY_RE.search(r)
            if m:
                variants[m.group(1).strip().lower()] += 1
    print("== Secretary-name variants (all sources) ==")
    exact = [v for v in variants if v in dept_set]
    nonexact = [v for v in variants if v not in dept_set]
    print(f"canonical-exact: {len(exact)}, NOT canonical: {len(nonexact)}")
    for v, n in variants.most_common():
        tag = "" if v in dept_set else "   <-- needs alias"
        if tag:
            print(f"  {n:5d}  {v}{tag}")

    # ---- 2. non-secretary authorities in labelled data -------------------------
    print("\n== Non-secretary authority prefixes in labelled Y rows ==")
    # strip the locality tail after the first comma, keep the office part
    auth_dept = defaultdict(Counter)
    for row in labelled:
        if row["is_state_respondent"] != "Y":
            continue
        for r in split_respondents(row["respondents"]):
            if SECRETARY_RE.search(r):
                continue
            office = r.split(",")[0].strip().lower()
            office = re.sub(r"^(the )+", "", office)
            auth_dept[office][row["answering_department"]] += 1
    for office, counts in sorted(auth_dept.items(), key=lambda kv: -sum(kv[1].values())):
        total = sum(counts.values())
        top, n = counts.most_common(1)[0]
        if total >= 3:
            print(f"  {total:4d}  {office[:70]:70s} -> {top} ({n}/{total})")

    # ---- 3. labelled N rows: what do their respondents look like? -------------
    print("\n== Top respondent prefixes in labelled N rows (should NOT map to state depts) ==")
    n_auth = Counter()
    for row in labelled:
        if row["is_state_respondent"] == "Y":
            continue
        for r in split_respondents(row["respondents"])[:1]:
            office = re.sub(r"^(the )+", "", r.split(",")[0].strip().lower())
            n_auth[office] += 1
    for office, n in n_auth.most_common(15):
        print(f"  {n:4d}  {office[:80]}")

    # ---- 4. policy check on labelled positives, using the tables --------------
    print("\n== 'First match in respondent order' policy vs labels ==")
    try:
        from routing_service.respondent_rules import route_respondents

        ok = bad = norule = 0
        misses = []
        for row in labelled:
            if row["is_state_respondent"] != "Y":
                continue
            result = route_respondents(row["respondents"])
            if result.department is None:
                norule += 1
                misses.append((row["filing_id"], "NO RULE", row["respondents"][:90], row["answering_department"]))
            elif result.department == row["answering_department"]:
                ok += 1
            else:
                bad += 1
                misses.append((row["filing_id"], result.department, row["respondents"][:90], row["answering_department"]))
        print(f"  rule-matched & correct: {ok}, rule-matched & wrong: {bad}, no rule: {norule}")
        for fid, got, resp, want in misses[:25]:
            print(f"    {fid}: want={want!r} got={got!r} :: {resp}")

        print("\n== Rule coverage on unlabelled filings ==")
        cov = Counter()
        least = []
        for row in unlabelled:
            result = route_respondents(row["respondents"])
            cov["department" if result.department else ("govt-unmatched" if result.unmatched_governmental else "nothing-governmental")] += 1
            if result.unmatched_governmental:
                least.append((row["filing_id"], result.unmatched_governmental[:2]))
        print(f"  {dict(cov)}")
        for fid, um in least[:20]:
            print(f"    {fid}: unmatched={um}")
    except ImportError as e:
        print(f"  (rules module not written yet: {e})")


if __name__ == "__main__":
    main()
