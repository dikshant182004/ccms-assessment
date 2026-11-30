# -*- coding: utf-8 -*-
"""Feature construction for e-filing classification.

Input fields (from the High Court /api/efiling feed, or the labelled CSVs):
court, case_type, petitioner, respondents, prayer.

We build two text blocks:

* ``respondents_text`` - the respondents alone (routing signal #1);
* ``full_text`` - respondents + prayer + case type + court (routing signal #2,
  used by both stages).

The grouping key for leakage-resistant validation is the first respondent's
AUTHORITY (e.g. "district collector", "municipal commissioner", "private"):
filings that share an authority are near-duplicates, so a validation split
that keeps the same authority in both train and test overstates accuracy.
The evaluation reports BOTH a stratified random split (comparable to naive
practice) and a grouped split over authorities.
"""
from __future__ import annotations

import re

_SPLIT = re.compile(r"\s*;\s*")
_R_PREFIX = re.compile(r"^R-\d+\s*", re.IGNORECASE)


def parse_respondent_list(respondents: str | None) -> list[str]:
    if not respondents:
        return []
    out = []
    for part in _SPLIT.split(respondents.strip()):
        part = _R_PREFIX.sub("", part.strip()).strip()
        if part:
            out.append(part)
    return out


def authority_of(respondent: str) -> str:
    """The office/organization of one respondent, e.g. 'the district collector' -> 'district collector'."""
    text = respondent.strip().lower()
    text = re.sub(r"^r-\d+\s*", "", text)
    text = re.sub(r"^(the\s+)+", "", text)
    text = text.split(",")[0].strip()
    text = re.sub(r"[^a-z0-9\s&]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def authority_group(respondents: str | None) -> str:
    """Grouping key: the authority of the FIRST respondent (leakage axis)."""
    parts = parse_respondent_list(respondents)
    return authority_of(parts[0]) if parts else "(none)"


def build_text(
    court: str | None,
    case_type: str | None,
    petitioner: str | None,
    respondents: str | None,
    prayer: str | None,
) -> str:
    """The full classification text: respondents carry the routing signal,
    prayer/case_type/court add context. Petitioner names are deliberately
    NOT used (they would leak, and they do not indicate the department)."""
    return " | ".join(
        p for p in (respondents or "", case_type or "", court or "", prayer or "") if p
    )


def build_features(row: dict) -> dict:
    return {
        "filing_id": row.get("filing_id"),
        "text": build_text(
            row.get("court"), row.get("case_type"), row.get("petitioner"),
            row.get("respondents"), row.get("prayer"),
        ),
        "group": authority_group(row.get("respondents")),
        "respondents": row.get("respondents") or "",
        "prayer": row.get("prayer") or "",
    }
