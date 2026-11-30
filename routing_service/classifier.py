# -*- coding: utf-8 -*-
"""Two-stage e-filing classifier: is the State a respondent, then which department.

Design (see findings.md, Phase C):

* Stage 1 (is_state_respondent) is RECALL-FIRST. A government filing routed
  as "not our concern" disappears before anyone looks at it - that is the
  CCMS failure mode this whole rebuild fixes. The deterministic rules from
  ``respondent_rules`` are applied FIRST: any respondent matching a state
  secretary/organization/officer pattern is state, with certainty. The ML
  model only decides the remainder, and its threshold is tuned on validation
  for high recall; predictions near the boundary go to human review instead
  of being silently discarded.
* Stage 2 (answering_department) prefers rules as well: if a respondent maps
  to a department, that is the answer with high confidence. Otherwise a
  TF-IDF + Logistic Regression classifier proposes a department, but low
  confidence means REVIEW_REQUIRED - the CCMS cell routes it by hand.

Models are plain scikit-learn; artifacts are joblib dumps under artifacts/.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import joblib

from .preprocessing import build_text
from .respondent_rules import route_respondents

ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"

# defaults; the trained thresholds override them via thresholds.json
DEFAULT_STATE_THRESHOLD = 0.50
DEFAULT_STATE_REVIEW_FLOOR = 0.30   # predicted N but this close -> human review
DEFAULT_DEPT_THRESHOLD = 0.45


@dataclass
class Prediction:
    filing_id: str | None
    is_state_respondent: bool
    state_confidence: float
    state_rule_matched: bool
    department: str | None
    department_confidence: float
    department_rule_matched: bool
    alternative_departments: list[tuple[str, float]] = field(default_factory=list)
    matched_respondent: str | None = None
    evidence: str = ""
    review_required: bool = False
    explanation: str = ""


class EfilingRouter:
    """Loads artifacts and predicts. Rules first, ML second, review third."""

    def __init__(self, artifacts_dir: str | Path = ARTIFACTS_DIR) -> None:
        self.artifacts_dir = Path(artifacts_dir)
        self.state_vectorizer = joblib.load(self.artifacts_dir / "state_vectorizer.joblib")
        self.state_clf = joblib.load(self.artifacts_dir / "state_clf.joblib")
        self.dept_vectorizer = joblib.load(self.artifacts_dir / "dept_vectorizer.joblib")
        self.dept_clf = joblib.load(self.artifacts_dir / "dept_clf.joblib")
        with open(self.artifacts_dir / "thresholds.json", encoding="utf-8") as fh:
            self.thresholds = json.load(fh)
        with open(self.artifacts_dir / "metrics.json", encoding="utf-8") as fh:
            self.metrics = json.load(fh)

    # ------------------------------------------------------------------
    @property
    def state_threshold(self) -> float:
        return float(self.thresholds.get("state_threshold", DEFAULT_STATE_THRESHOLD))

    @property
    def state_review_floor(self) -> float:
        return float(self.thresholds.get("state_review_floor", DEFAULT_STATE_REVIEW_FLOOR))

    @property
    def dept_threshold(self) -> float:
        return float(self.thresholds.get("dept_threshold", DEFAULT_DEPT_THRESHOLD))

    # ------------------------------------------------------------------
    def predict(
        self,
        *,
        filing_id: str | None = None,
        court: str | None = None,
        case_type: str | None = None,
        petitioner: str | None = None,
        respondents: str = "",
        prayer: str | None = None,
    ) -> Prediction:
        if not respondents or not respondents.strip():
            raise ValueError("respondents is required and must be non-empty")

        text = build_text(court, case_type, petitioner, respondents, prayer)

        # ---- stage 0: deterministic rules --------------------------------
        rule = route_respondents(respondents)
        rule_state = bool(rule.department or rule.state_respondent_evidence)
        if rule_state:
            p_state = 1.0
        else:
            proba = self.state_clf.predict_proba(self.state_vectorizer.transform([text]))[0]
            pos_idx = list(self.state_clf.classes_).index("Y") if "Y" in self.state_clf.classes_ else 1
            p_state = float(proba[pos_idx])

        is_state = rule_state or p_state >= self.state_threshold

        # ---- stage 1: department (rules first, ML second) -----------------
        department = None
        dept_conf = 0.0
        dept_rule_matched = False
        alternatives: list[tuple[str, float]] = []
        matched_respondent = rule.matched_respondent if rule.department else None
        evidence = rule.evidence if rule.department else ""

        if rule.department:
            department = rule.department
            dept_conf = 0.99 if rule.confidence == "HIGH" else 0.90
            dept_rule_matched = True
        elif is_state:
            probs = self.dept_clf.predict_proba(self.dept_vectorizer.transform([text]))[0]
            order = sorted(
                zip(self.dept_clf.classes_, probs), key=lambda kv: -kv[1]
            )
            top_name, top_p = str(order[0][0]), float(order[0][1])
            department = top_name if top_p >= self.dept_threshold else None
            dept_conf = top_p
            alternatives = [(str(n), float(p)) for n, p in order[1:3]]

        # ---- review policy: never silently discard ------------------------
        review = False
        reasons = []
        if not is_state and p_state >= self.state_review_floor:
            review = True
            reasons.append(
                f"state-respondent probability {p_state:.2f} is close to the decision boundary"
            )
        if is_state and department is None:
            review = True
            reasons.append(
                "state respondent detected but no department reached the confidence threshold"
                + (f"; rules left unmatched: {rule.unmatched_governmental[:2]}" if rule.unmatched_governmental else "")
            )
        if rule.unmatched_governmental and not is_state:
            review = True
            reasons.append(
                f"respondents look governmental but match no rule: {rule.unmatched_governmental[:2]}"
            )

        if rule_state and rule.department:
            explanation = f"rule: state respondent confirmed; department = {rule.department} ({rule.evidence})"
        elif is_state and department:
            explanation = (
                f"state respondent (p={p_state:.2f}"
                + (", rule-matched" if rule_state else "")
                + f"); department = {department} (p={dept_conf:.2f}"
                + (", rule" if dept_rule_matched else ", ML") + ")"
            )
        elif is_state:
            explanation = f"state respondent (p={p_state:.2f}) but department unresolved -> human review"
        else:
            explanation = f"not a state respondent (p={p_state:.2f})"
        if reasons:
            explanation += "; review: " + "; ".join(reasons)

        return Prediction(
            filing_id=filing_id,
            is_state_respondent=is_state,
            state_confidence=round(p_state, 4),
            state_rule_matched=rule_state,
            department=department,
            department_confidence=round(dept_conf, 4),
            department_rule_matched=dept_rule_matched,
            alternative_departments=[(n, round(p, 4)) for n, p in alternatives],
            matched_respondent=matched_respondent,
            evidence=evidence,
            review_required=review,
            explanation=explanation,
        )

    def predict_dict(self, payload: dict) -> dict:
        p = self.predict(
            filing_id=payload.get("filing_id"),
            court=payload.get("court"),
            case_type=payload.get("case_type"),
            petitioner=payload.get("petitioner"),
            respondents=payload.get("respondents", ""),
            prayer=payload.get("prayer"),
        )
        out = asdict(p)
        out["alternative_departments"] = [
            {"department": n, "probability": p} for n, p in out["alternative_departments"]
        ]
        return out
