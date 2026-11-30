# -*- coding: utf-8 -*-
"""Deterministic respondent->department routing rules.

Single source of truth for department matching, used both by the CCMS backend
(at ingest time and by the routing API) and by the e-filing ML service (rules
run first; the classifier only handles what the rules cannot).

Every table below was mined from the supplied data, not invented - see
``scripts/mine_routing.py`` and ``findings.md`` for the evidence:

* the High Court feed abbreviates department names ("Human Resources
  Management", "Municipal Administration & Water Supply", "Public
  (Services.B) Dept.") and frequently misspells them ("pbulic",
  "manageemnt", "co-operatoin") - hence alias + fuzzy-tolerant matching;
* the department also appears as "Secretary to Government, Department of X"
  (prefix form) as well as "Secretary to Government, X Department";
* non-secretariat respondents are routed by ORGANIZATION (TANGEDCO, TNSTC,
  HR&CE, a Municipality, a University, ...) when one is present - office
  titles like "Executive Engineer" are ambiguous on their own - and by
  distinctive OFFICER title otherwise (District Collector, Tahsildar, ...).

Policy: scan respondents in order (R-1, R-2, ...); the first respondent that
maps to a department is the PRIMARY department; later mapped departments are
recorded as secondary. A respondent that looks governmental but maps nowhere
is never silently treated as non-government - it is reported so the case goes
to human review.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

# ---------------------------------------------------------------------------
# department master (data/ai/departments.csv - 38 canonical names)
# kept in sync by backend/test_routing_rules.py::test_master_matches_csv
# ---------------------------------------------------------------------------
DEPARTMENTS: tuple[str, ...] = (
    "Adi Dravidar and Tribal Welfare",
    "Agriculture and Farmers Welfare",
    "Animal Husbandry, Dairying and Fisheries",
    "Backward Classes and Minorities Welfare",
    "Commercial Taxes and Registration",
    "Co-operation, Food and Consumer Protection",
    "Energy",
    "Environment, Climate Change and Forests",
    "Finance",
    "Handlooms and Textiles",
    "Health and Family Welfare",
    "Higher Education",
    "Highways and Minor Ports",
    "Home, Prohibition and Excise",
    "Housing and Urban Development",
    "Human Resource Management",
    "Industries, Investment Promotion and Commerce",
    "Information Technology and Digital Services",
    "Labour Welfare and Skill Development",
    "Law",
    "Micro, Small and Medium Enterprises",
    "Municipal Administration and Water Supply",
    "Natural Resources",
    "Planning and Development",
    "Public",
    "Public Works",
    "Revenue and Disaster Management",
    "Rural Development and Panchayat Raj",
    "School Education",
    "Social Welfare and Women Empowerment",
    "Special Programme Implementation",
    "Tamil Development and Information",
    "Tourism, Culture and Religious Endowments",
    "Transport",
    "Water Resources",
    "Welfare of Differently Abled Persons",
    "Youth Welfare and Sports Development",
    "Legislative Assembly Secretariat",
)

# ---------------------------------------------------------------------------
# normalization
# ---------------------------------------------------------------------------


def normalize(name: str) -> str:
    """Normalize for matching: lower-case, '&' -> 'and', punctuation -> space."""
    s = (name or "").lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------------------
# alias table (normalized short forms observed in the feed)
# evidence: mining section 1 - each short form appears with counts in the data
# ---------------------------------------------------------------------------
_SHORT_FORM_ALIASES: dict[str, str] = {
    # Public (Services.A/B, Protocol, Special.A are all the Public Department)
    "public services a": "Public",
    "public services b": "Public",
    "public protocol": "Public",
    "public special a": "Public",
    # short forms seen in "Secretary to Government, X Department"
    "human resources management": "Human Resource Management",
    "municipal administration": "Municipal Administration and Water Supply",
    "municipal administration and water supply": "Municipal Administration and Water Supply",
    "home": "Home, Prohibition and Excise",
    "revenue": "Revenue and Disaster Management",
    "co operation": "Co-operation, Food and Consumer Protection",
    "animal husbandry": "Animal Husbandry, Dairying and Fisheries",
    "rural development": "Rural Development and Panchayat Raj",
    "backward classes": "Backward Classes and Minorities Welfare",
    "commercial taxes": "Commercial Taxes and Registration",
    "agriculture": "Agriculture and Farmers Welfare",
    "highways": "Highways and Minor Ports",
    "social welfare": "Social Welfare and Women Empowerment",
    "labour welfare": "Labour Welfare and Skill Development",
    "tourism": "Tourism, Culture and Religious Endowments",
    "housing": "Housing and Urban Development",
    "health": "Health and Family Welfare",
    "industries": "Industries, Investment Promotion and Commerce",
    "adi dravidar": "Adi Dravidar and Tribal Welfare",
    "environment": "Environment, Climate Change and Forests",
    "information technology": "Information Technology and Digital Services",
    "planning": "Planning and Development",
    "micro small and medium enterprises": "Micro, Small and Medium Enterprises",
}

# canonical names also work through normalize() ("co-operation" -> "co operation")
ALIASES: dict[str, str] = {
    normalize(k): v for k, v in _SHORT_FORM_ALIASES.items()
}

_FUZZY_THRESHOLD_SHORT = 0.80   # for normalized strings of <= 8 chars
_FUZZY_THRESHOLD_LONG = 0.86    # for longer names
_FUZZY_MARGIN = 0.04            # best must beat runner-up by this much


def match_department_name(name: str) -> tuple[str | None, str]:
    """Resolve a captured department name to a canonical department.

    Returns (canonical_name, confidence) - confidence is HIGH for an exact
    (canonical or alias) match, MEDIUM for a typo-tolerant fuzzy match, and
    (None, "NONE") when nothing matches safely.
    """
    key = normalize(name)
    if not key:
        return None, "NONE"
    if key in _CANONICAL_KEYS:
        return _CANONICAL_KEYS[key], "HIGH"
    if key in ALIASES:
        return ALIASES[key], "HIGH"
    # fuzzy pass - the feed misspells department names ("pbulic", "manageemnt").
    # Ambiguity is measured against the best RIVAL department (candidates that
    # resolve to the same department are not rivals), so an alias family never
    # trips the margin guard.
    threshold = _FUZZY_THRESHOLD_SHORT if len(key) <= 8 else _FUZZY_THRESHOLD_LONG
    best: str | None = None
    best_ratio = -1.0
    best_dept: str | None = None
    rival_ratio = -1.0
    for candidate, dept in _ALL_KEYS.items():
        ratio = SequenceMatcher(None, key, candidate).ratio()
        if ratio > best_ratio:
            if best is not None and best_dept != dept:
                rival_ratio = max(rival_ratio, best_ratio)
            best, best_ratio, best_dept = candidate, ratio, dept
        elif dept != best_dept and ratio > rival_ratio:
            rival_ratio = ratio
    if best is not None and best_ratio >= threshold and best_ratio - rival_ratio >= _FUZZY_MARGIN:
        return _ALL_KEYS[best], "MEDIUM"
    return None, "NONE"


_CANONICAL_KEYS: dict[str, str] = {normalize(d): d for d in DEPARTMENTS}
_ALL_KEYS: dict[str, str] = {**_CANONICAL_KEYS, **ALIASES}


# ---------------------------------------------------------------------------
# respondent parsing
# ---------------------------------------------------------------------------
_RESPONDENT_SPLIT = re.compile(r"\s*;\s*")
_R_PREFIX = re.compile(r"^R-\d+\s*", re.IGNORECASE)


def parse_respondents(respondents: str | None) -> list[str]:
    """Split a respondents string into individual respondent descriptions."""
    if not respondents:
        return []
    out = []
    for part in _RESPONDENT_SPLIT.split(respondents.strip()):
        part = _R_PREFIX.sub("", part.strip()).strip()
        if part:
            out.append(part)
    return out


# ---------------------------------------------------------------------------
# rule tables
# ---------------------------------------------------------------------------

# Secretariat respondents: "The Secretary to Government, X Department, ..."
# and the prefix form "The Secretary to Government, Department of X, ...".
# Both forms are seen in the data (mining section: 128 non-canonical variants).
_SECRETARY_TITLE = r"(?:additional chief |principal |special |joint )?secretary to government"
SECRETARY_RE_SUFFIX = re.compile(
    _SECRETARY_TITLE + r"\s*,\s*(.+?)\s*\b(?:department|dept)\b\.?",
    re.IGNORECASE,
)
SECRETARY_RE_PREFIX = re.compile(
    _SECRETARY_TITLE + r"\s*,\s*department of\s+(.+?)(?:\s*,\s*secretariat\b|\s*,\s*chennai\b|$)",
    re.IGNORECASE,
)

# Organizations seen in respondents (mining section 2). Matched with word
# boundaries so short acronyms (WRD, PWD) do not fire inside other words.
# Order within one respondent: secretary -> organization -> officer.
_ORG_PATTERNS: tuple[tuple[str, str], ...] = (
    # state PSUs and boards
    (r"\btangedco\b", "Energy"),
    (r"\btneb\b", "Energy"),
    (r"\btnstc\b", "Transport"),
    (r"\bsetc\b", "Transport"),
    (r"\bhr\s*&\s*ce\b", "Tourism, Culture and Religious Endowments"),
    (r"\btnuhdb\b", "Housing and Urban Development"),
    (r"\bwrd\b", "Water Resources"),
    (r"\bpwd\b", "Public Works"),
    (r"local planning authority", "Housing and Urban Development"),
    (r"slum clearance board", "Housing and Urban Development"),
    (r"co[-\s]?operative societies", "Co-operation, Food and Consumer Protection"),
    (r"arulmigu", "Tourism, Culture and Religious Endowments"),
    # local government bodies
    (r"municipal corporation", "Municipal Administration and Water Supply"),
    (r"municipality", "Municipal Administration and Water Supply"),
    (r"town panchayat", "Municipal Administration and Water Supply"),
    (r"\bcorporation\b", "Municipal Administration and Water Supply"),
    # education and health institutions
    (r"government arts college", "Higher Education"),
    (r"govt[.]? arts college", "Higher Education"),
    (r"government medical college", "Health and Family Welfare"),
    (r"govt[.]? medical college", "Health and Family Welfare"),
    (r"government hospital", "Health and Family Welfare"),
    (r"medical college hospital", "Health and Family Welfare"),
    (r"university", "Higher Education"),  # "Central University" excluded by NON_STATE_ORGS
)
ORG_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = tuple(
    (re.compile(p, re.IGNORECASE), dept, p) for p, dept in _ORG_PATTERNS
)

# Non-state organizations - CENTRAL government, judicial fora or private
# bodies (all verified against the labelled data: every "Labour Court" row is
# N, every "Passport Officer" row is N, etc.). They must never produce a state
# department; the ML stage handles everything else.
NON_STATE_ORGS: tuple[str, ...] = (
    "union of india",
    "government of india",
    "ministry of",          # central ministries ("rep. by its Secretary, Ministry of ...")
    "kendriya vidyalaya",
    "central university",
    "regional provident fund commissioner",
    "passport officer",      # Ministry of External Affairs (central)
    "labour court",         # judicial forum, not a state respondent (59/59 N)
    "mercantile bank",      # private bank
    "oil corporation",      # central PSU (Indian Oil Corporation Ltd.)
    "insurance corporation",  # central PSU (Life Insurance Corporation of India)
    "corporation of india",   # central PSUs
    "state bank",           # State Bank of India (central PSU)
    "private respondent",
    "private limited",
    "pvt. ltd",
    "pvt ltd",
    "m/s.",
    "m/s ",
    "educational trust",
    "cricket association",
)

# Distinctive officer titles (mining section 2). "Executive Engineer",
# "Managing Director", "Registrar" etc. are deliberately absent: they are
# ambiguous without the organization (handled above) and unresolved ones go
# to human review instead of a guess.
OFFICER_RULES: tuple[tuple[str, str], ...] = (
    ("district collector", "Revenue and Disaster Management"),
    ("tahsildar", "Revenue and Disaster Management"),
    ("district revenue officer", "Revenue and Disaster Management"),
    ("revenue divisional officer", "Revenue and Disaster Management"),
    ("sub collector", "Revenue and Disaster Management"),
    ("district forest officer", "Environment, Climate Change and Forests"),
    ("forest ranger", "Environment, Climate Change and Forests"),
    ("block development officer", "Rural Development and Panchayat Raj"),
    ("district panchayat officer", "Rural Development and Panchayat Raj"),
    ("district social welfare officer", "Social Welfare and Women Empowerment"),
    ("district adi dravidar", "Adi Dravidar and Tribal Welfare"),
    ("district differently abled welfare officer", "Welfare of Differently Abled Persons"),
    ("district educational officer", "School Education"),
    ("chief educational officer", "School Education"),
    ("director of school education", "School Education"),
    ("director of collegiate education", "Higher Education"),
    ("regional transport officer", "Transport"),
    ("assistant commissioner (st)", "Commercial Taxes and Registration"),
    ("sub registrar", "Commercial Taxes and Registration"),
    ("district supply officer", "Co-operation, Food and Consumer Protection"),
    ("joint director of health services", "Health and Family Welfare"),
    ("director of public health", "Health and Family Welfare"),
    ("inspector of police", "Home, Prohibition and Excise"),
    ("superintendent of police", "Home, Prohibition and Excise"),
    ("commissioner of police", "Home, Prohibition and Excise"),
)

# Respondent text that suggests a government body even when no rule matched.
# Used to decide "needs human review" instead of silently dropping the case.
GOVERNMENT_LOOKING = (
    "government",
    "secretariat",
    "secretary to government",
    "department",
    "dept.",
    "collector",
    "commissioner",
    "officer",
    "engineer",
    "superintendent",
    "registrar",
    "dean",
    "principal",
    "managing director",
    "member secretary",
    "tamil nadu",
    "taluk",
    "district",
    "village",
    "panchayat",
    "municipal",
    "corporation",
    "university",
    "hospital",
    "board",
    "authority",
)


def _is_non_state(text_lower: str) -> bool:
    return any(marker in text_lower for marker in NON_STATE_ORGS)


# ---------------------------------------------------------------------------
# result type
# ---------------------------------------------------------------------------


@dataclass
class RoutingResult:
    department: str | None = None
    confidence: str = "NONE"        # HIGH | MEDIUM | NONE
    matched_respondent: str | None = None
    evidence: str = ""
    secondary_departments: list[str] = field(default_factory=list)
    unmatched_governmental: list[str] = field(default_factory=list)
    state_respondent_evidence: list[str] = field(default_factory=list)
    review_required: bool = False

    @property
    def routed(self) -> bool:
        return self.department is not None


def _match_one_respondent(r: str) -> tuple[str | None, str, str]:
    """Try secretary -> organization -> officer on a single respondent.

    Returns (department, confidence, evidence) - all None/'NONE'/'' when
    nothing matched.
    """
    low = r.lower()
    if _is_non_state(low):
        return None, "NONE", ""
    m = SECRETARY_RE_PREFIX.search(r) or SECRETARY_RE_SUFFIX.search(r)
    if m:
        dept, conf = match_department_name(m.group(1))
        if dept:
            return dept, conf, f"secretary form: {m.group(1).strip()!r} -> {dept} ({conf})"
        # a Secretary to Government that we could not resolve is a strong
        # government signal - report it as unmatched, never as non-government
        return None, "NONE", f"unresolved secretary: {r[:80]!r}"
    for org_re, dept, pattern in ORG_RULES:
        if org_re.search(r):
            return dept, "HIGH", f"organization rule: {pattern!r} -> {dept}"
    for officer, dept in OFFICER_RULES:
        if officer in low:
            return dept, "HIGH", f"officer rule: {officer!r} -> {dept}"
    return None, "NONE", ""


def route_respondents(respondents: str | None) -> RoutingResult:
    """Route a respondents string to the primary answering department.

    Respondents are scanned in order (R-1 first). The first respondent that
    resolves to a department is the primary; any later distinct departments
    are recorded as secondary stakeholders. Government-looking respondents
    that resolve nowhere are reported so the caller can send the case for
    human review instead of losing it.
    """
    result = RoutingResult()
    parts = parse_respondents(respondents)
    for r in parts:
        low = r.lower()
        if _is_non_state(low):
            continue
        # definite state-respondent evidence for the e-filing classifier
        if SECRETARY_RE_PREFIX.search(r) or SECRETARY_RE_SUFFIX.search(r) or any(
            org_re.search(r) for org_re, _, _ in ORG_RULES
        ) or any(officer in low for officer, _ in OFFICER_RULES):
            result.state_respondent_evidence.append(r[:120])

        dept, conf, evidence = _match_one_respondent(r)
        if dept and result.department is None:
            result.department = dept
            result.confidence = conf
            result.matched_respondent = r
            result.evidence = evidence
        elif dept and dept != result.department and dept not in result.secondary_departments:
            result.secondary_departments.append(dept)

    # what still looks governmental but produced no department?
    for r in parts:
        low = r.lower()
        if _is_non_state(low):
            continue
        if result.department and r == result.matched_respondent:
            continue
        mapped = _match_one_respondent(r)[0] is not None
        if not mapped and any(marker in low for marker in GOVERNMENT_LOOKING):
            result.unmatched_governmental.append(r)

    result.review_required = result.department is None and bool(result.unmatched_governmental)
    return result
