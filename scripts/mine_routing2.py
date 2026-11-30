# -*- coding: utf-8 -*-
"""Deeper mining: secretary strings that escape the regex, and org-disambiguation for officer titles."""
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


labelled = load(DATA / "ai" / "efilings_labelled.csv")
unlabelled = load(DATA / "ai" / "efilings_unlabelled.csv")
hc = load(DATA / "hc_middleware_cases.csv")

print("== Secretary-like strings NOT matched by the secretary regex (all sources) ==")
seen = Counter()
for row in labelled + unlabelled + hc:
    for r in split_respondents(row.get("respondents", "")):
        if re.search(r"secretary", r, re.IGNORECASE) and not SECRETARY_RE.search(r):
            seen[r[:110]] += 1
for s, n in seen.most_common(40):
    print(f"  {n:4d}  {s}")

print("\n== Full respondent strings for ambiguous officer titles (labelled Y) ==")
for title in ["executive engineer", "superintending engineer", "commissioner", "managing director",
              "registrar", "assistant engineer", "member secretary", "executive officer", "dean",
              "principal", "joint commissioner"]:
    print(f"\n-- {title} --")
    c = Counter()
    for row in labelled:
        if row["is_state_respondent"] != "Y":
            continue
        for r in split_respondents(row["respondents"]):
            if r.lower().lstrip("the ").startswith(title):
                c[(r[:100], row["answering_department"])] += 1
    for (r, d), n in c.most_common(6):
        print(f"   {n:3d} {d[:38]:38s} | {r}")

print("\n== Where does 'union of india' appear (Y rows): full respondent lists (sample) ==")
n = 0
for row in labelled:
    if row["is_state_respondent"] == "Y" and "union of india" in row["respondents"].lower():
        print("  ", row["respondents"][:170])
        n += 1
        if n >= 4:
            break

print("\n== Do N rows ever contain a state-officer respondent? (should be none) ==")
STATE_OFFICERS = ["district collector", "tahsildar", "block development officer", "commissioner of police",
                  "superintendent of police", "revenue divisional officer", "village administrative officer"]
hits = Counter()
for row in labelled:
    if row["is_state_respondent"] == "N":
        low = row["respondents"].lower()
        for o in STATE_OFFICERS:
            if o in low:
                hits[(row["filing_id"], o)] += 1
print("  ", dict(hits) or "none")

print("\n== R-1-only accuracy of first-officer rules: what fraction of Y rows have a government respondent at all positions ==")
pos = Counter()
for row in labelled:
    if row["is_state_respondent"] != "Y":
        continue
    rs = split_respondents(row["respondents"])
    gov = [bool(SECRETARY_RE.search(r)) or any(o in r.lower() for o in STATE_OFFICERS) for r in rs]
    pos[(gov.index(True) + 1) if True in gov else 0] += 1
print("   position of first government respondent (0 = none matched by quick check):", dict(sorted(pos.items())))
