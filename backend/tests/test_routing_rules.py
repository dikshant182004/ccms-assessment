"""Routing rule tests: the ten required scenarios, run against the real
rule tables, plus two REAL-DATA checks over all 2,000 labelled e-filings and
the department master CSV.
"""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from routing_service.respondent_rules import (
    DEPARTMENTS,
    match_department_name,
    route_respondents,
)

REPO = Path(__file__).resolve().parents[2]


def secretary(name: str) -> str:
    return f"R-1 The Secretary to Government, {name} Department, Secretariat, Chennai 600 009"


# ---------------------------------------------------------------- 1
def test_all_canonical_department_names_route():
    """Every canonical department name routes from the standard secretary form."""
    assert len(DEPARTMENTS) == 38  # the supplied master (departments.csv)
    for dept in DEPARTMENTS:
        result = route_respondents(secretary(dept))
        assert result.department == dept, f"{dept} did not route from its own name: {result.evidence}"
        assert result.confidence == "HIGH"


# ---------------------------------------------------------------- 2
@pytest.mark.parametrize(
    "alias,expected",
    [
        ("Public (Services.B) Dept.", "Public"),
        ("Public (Services.A) Dept.", "Public"),
        ("Public (Protocol) Dept.", "Public"),
        ("Human Resources Management", "Human Resource Management"),
        ("Municipal Administration & Water Supply", "Municipal Administration and Water Supply"),
        ("Home, Prohibition & Excise", "Home, Prohibition and Excise"),
        ("Co-operation", "Co-operation, Food and Consumer Protection"),
        ("Animal Husbandry", "Animal Husbandry, Dairying and Fisheries"),
        ("Revenue", "Revenue and Disaster Management"),
        ("Highways", "Highways and Minor Ports"),
        ("Information Technology", "Information Technology and Digital Services"),
    ],
)
def test_department_aliases(alias, expected):
    result = route_respondents(secretary(alias))
    assert result.department == expected


def test_fuzzy_alias_matches_misspelled_feed_names():
    """The feed misspells department names; the fuzzy pass must still resolve."""
    for typo, expected in [
        ("Pbulic Works", "Public Works"),
        ("Human Resource Manageemnt", "Human Resource Management"),
        ("Revenue and Disaster Mnaagement", "Revenue and Disaster Management"),
        ("Natural Resuorces", "Natural Resources"),
        ("Co-operatoin, Food and Consumer Protection", "Co-operation, Food and Consumer Protection"),
    ]:
        dept, conf = match_department_name(typo)
        assert dept == expected, f"{typo!r} -> {dept} ({conf}), expected {expected}"


def test_secretary_prefix_form_department_of():
    """'Secretary to Government, Department of X, Secretariat' (the other form)."""
    result = route_respondents(
        "R-1 The Secretary to Government, Department of Home, Prohibition and Excise, Secretariat, Chennai 600 009"
    )
    assert result.department == "Home, Prohibition and Excise"
    result = route_respondents(
        "R-1 The Additional Chief Secretary to Government, Department of Human Resource Management, Secretariat, Chennai 600 009"
    )
    assert result.department == "Human Resource Management"


# ---------------------------------------------------------------- 3 + 4
def test_district_collector_and_tahsildar_route_to_revenue():
    for respondents in (
        "R-1 The District Collector, Coimbatore",
        "R-1 The Tahsildar, Hosur Taluk, Tirunelveli District; R-2 The Secretary to Government, Public (Services.B) Dept., Secretariat",
        "R-1 The Revenue Divisional Officer, Coimbatore; R-2 The Village Administrative Officer, Melur",
    ):
        result = route_respondents(respondents)
        assert result.department == "Revenue and Disaster Management", respondents


# ---------------------------------------------------------------- 5
def test_municipality_routes_to_municipal_administration():
    """T-105: WP/41118/2026 - R-1 a Municipality, R-2 the Water Resources
    Secretary. The GP office is right: it is a Municipal Administration case."""
    result = route_respondents(
        "R-1 The Commissioner, Attur Municipality; R-2 The Principal Secretary to Government, Water Resources Department, Secretariat, Chennai 600 009"
    )
    assert result.department == "Municipal Administration and Water Supply"
    assert result.matched_respondent.startswith("The Commissioner, Attur Municipality")
    assert "Water Resources" in result.secondary_departments


def test_central_psu_corporations_do_not_route_as_municipal():
    """'Indian Oil Corporation' / 'LIC of India' are CENTRAL PSUs, not city
    corporations - the bare 'corporation' rule must not fire on them."""
    for respondents in (
        "R-1 Indian Oil Corporation Ltd., rep. by its Chief Area Manager, Salem",
        "R-1 Life Insurance Corporation of India, rep. by its Divisional Manager, Madurai",
        "R-1 The Tamil Nadu Mercantile Bank Ltd., rep. by its Managing Director, Thoothukudi",
    ):
        result = route_respondents(respondents)
        assert result.department is None, respondents
        assert result.review_required is False


# ---------------------------------------------------------------- 6
def test_multiple_respondents_scan_in_order():
    """Private/central R-1s are skipped; the first government respondent wins."""
    result = route_respondents(
        "R-1 Union of India, rep. by its Secretary, Ministry of Home Affairs, New Delhi; "
        "R-2 The Secretary to Government, Agriculture and Farmers Welfare Department, Secretariat, Chennai 600 009; "
        "R-3 The District Forest Officer, Coimbatore"
    )
    assert result.department == "Agriculture and Farmers Welfare"
    assert "Environment, Climate Change and Forests" in result.secondary_departments
    # and the central respondent is not treated as state evidence
    assert all("Union of India" not in e for e in result.state_respondent_evidence)


# ---------------------------------------------------------------- 7
def test_unknown_respondent_is_reported_not_guessed():
    result = route_respondents("R-1 The Executive Engineer, Some New Board, Hosur")
    assert result.department is None
    assert result.unmatched_governmental, "a government-looking respondent must be reported"
    assert result.review_required is True
    dept, conf = match_department_name("Some New Board")
    assert dept is None and conf == "NONE"


# ---------------------------------------------------------------- 8
def test_wp47321_respondents_route_to_public():
    """The exact respondents string of WP/47321/2026 (CNR HCMA013559382026)."""
    result = route_respondents(
        "R-1 The Secretary to Government, Public (Services.B) Dept., Secretariat, Chennai 600 009; "
        "R-2 The Tahsildar, Hosur Taluk, Tirunelveli District; "
        "R-3 The Additional Chief Secretary to Government, Human Resources Management Department, Secretariat, Chennai 600 009"
    )
    assert result.department == "Public"
    assert "Human Resource Management" in result.secondary_departments


# ---------------------------------------------------------------- 9
def test_organization_disambiguation():
    """Same office title, different organizations -> different departments."""
    cases = [
        ("R-1 The Executive Engineer, WRD, Sivagangai", "Water Resources"),
        ("R-1 The Executive Engineer, PWD (Buildings), Salem", "Public Works"),
        ("R-1 The Managing Director, TNSTC (Thanjavur) Ltd.", "Transport"),
        ("R-1 The Registrar, Thanjavur University", "Higher Education"),
        ("R-1 The Dean, Government Medical College Hospital, Vellore", "Health and Family Welfare"),
        ("R-1 The Member Secretary, Local Planning Authority, Coimbatore", "Housing and Urban Development"),
        ("R-1 The Joint Commissioner, HR&CE, Theni", "Tourism, Culture and Religious Endowments"),
    ]
    for respondents, expected in cases:
        result = route_respondents(respondents)
        assert result.department == expected, respondents


def test_labour_court_and_passport_office_are_not_state_departments():
    """Presiding Officer, Labour Court (59/59 N rows) and the Regional
    Passport Officer (central) are fora / central bodies - never a state dept."""
    for respondents in (
        "R-1 M/s. Melur Textiles Pvt. Ltd., rep. by its Managing Director; R-2 The Presiding Officer, Labour Court, Vellore",
        "R-1 The Regional Passport Officer, Madurai",
    ):
        result = route_respondents(respondents)
        assert result.department is None
        assert result.review_required is False


# ---------------------------------------------------------------- 10
def test_unresolved_secretary_goes_to_human_review():
    """A 'Secretary to Government, X' whose department cannot be resolved is a
    certain state respondent with an unknown department -> human review."""
    result = route_respondents("R-1 The Secretary to Government, Zzz Qqq Department, Secretariat, Chennai 600 009")
    assert result.department is None
    assert result.state_respondent_evidence, "an unresolved Secretary is still a state respondent"
    assert result.review_required is True


def test_empty_and_malformed_input():
    assert route_respondents("").department is None
    assert route_respondents(None).department is None
    assert route_respondents("R-1").department is None
    assert route_respondents("   ").review_required is False


# ---------------------------------------------------------------- real data
def test_rules_match_the_supplied_department_master():
    with open(REPO / "data" / "ai" / "departments.csv", encoding="utf-8") as fh:
        names = [r["department"].strip() for r in csv.DictReader(fh)]
    assert sorted(names) == sorted(DEPARTMENTS), "rules master must equal data/ai/departments.csv"


def test_rules_on_all_2000_labelled_e_filings():
    """REAL DATA: on the labelled e-filings the rules must (a) never fire a
    department on a non-state filing, (b) route every state filing to the
    correct answering department."""
    with open(REPO / "data" / "ai" / "efilings_labelled.csv", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    pos = [r for r in rows if r["is_state_respondent"] == "Y"]
    neg = [r for r in rows if r["is_state_respondent"] == "N"]
    assert len(rows) == 2000 and len(pos) == 1134 and len(neg) == 866

    wrong = [r for r in pos if route_respondents(r["respondents"]).department != r["answering_department"]]
    assert not wrong, (
        f"{len(wrong)} state filings routed to the wrong department; first: "
        f"{wrong[0]['filing_id'] if wrong else None}"
    )
    fired = [r for r in neg if route_respondents(r["respondents"]).department]
    assert not fired, f"{len(fired)} non-state filings wrongly routed, e.g. {fired[0]['filing_id']}"
