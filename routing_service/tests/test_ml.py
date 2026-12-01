# -*- coding: utf-8 -*-
"""ML service tests: reproducible training, recall-first thresholds, batch
and invalid-input handling, and the real unlabelled predictions."""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from fastapi.testclient import TestClient  # noqa: E402

from routing_service.classifier import EfilingRouter  # noqa: E402
from routing_service.main import app  # noqa: E402
from routing_service.respondent_rules import route_respondents  # noqa: E402
from routing_service.train import ARTIFACTS, load_labelled, train_to_dir  # noqa: E402

ARTIFACTS_DIR = Path(ARTIFACTS)


@pytest.fixture(scope="module")
def router() -> EfilingRouter:
    return EfilingRouter(ARTIFACTS_DIR)


# ---------------------------------------------------------------- health + artifacts
def test_artifacts_exist_and_health(router):
    for name in ("state_vectorizer.joblib", "state_clf.joblib", "dept_vectorizer.joblib",
                 "dept_clf.joblib", "thresholds.json", "metrics.json",
                 "unlabelled_predictions.csv", "review_report.md"):
        assert (ARTIFACTS_DIR / name).exists(), f"missing artifact: {name}"
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["thresholds"]["state_threshold"] == router.state_threshold


def test_reproducible_training(tmp_path):
    """Re-running training with the same seed reproduces the metrics exactly."""
    metrics = train_to_dir(tmp_path)
    committed = json.loads((ARTIFACTS_DIR / "metrics.json").read_text())
    # compare everything except the unlabelled section (same either way)
    assert metrics["stage1_holdout"] == committed["stage1_holdout"]
    assert metrics["stage1_oof"]["stratified"] == committed["stage1_oof"]["stratified"]
    assert metrics["stage1_oof"]["grouped"] == committed["stage1_oof"]["grouped"]
    assert metrics["stage2_oof"] == committed["stage2_oof"]
    # the freshly trained router predicts identically
    fresh = EfilingRouter(tmp_path)
    assert fresh.state_threshold == router_state_threshold()


def router_state_threshold():
    return json.loads((ARTIFACTS_DIR / "thresholds.json").read_text())["state_threshold"]


# ---------------------------------------------------------------- quality gates
def test_stage1_holdout_and_recall(router):
    m = router.metrics
    holdout = m["stage1_holdout"]
    assert holdout["recall"] >= 0.99, f"state-recall below 0.99: {holdout}"
    assert holdout["precision"] >= 0.95
    # leakage-resistant grouped CV: still recall-first
    grouped = m["stage1_oof"]["grouped"]
    grouped_recall = next(
        v["recall"] for k, v in grouped.items() if k.startswith("threshold_") and k != "threshold_0.50"
    )
    assert grouped_recall >= 0.99, "grouped (unseen authority) recall must stay >= 0.99"
    # random-split numbers must not be the only evidence (leakage guard)
    assert m["stage1_oof"]["stratified"] != m["stage1_oof"]["grouped"]


def test_stage2_department_metrics(router):
    m = router.metrics["stage2_oof"]
    assert m["stratified"]["macro_f1"] >= 0.95
    assert m["stratified"]["top2_accuracy"] >= 0.95
    assert m["grouped"]["macro_f1"] >= 0.90


def test_confusion_matrix_present(router):
    cm = router.metrics["stage1_holdout"]["confusion_matrix_NY"]
    # [[TN, FP], [FN, TP]] - every state filing must be caught (FN == 0)
    assert cm[1][0] == 0, f"state-respondent false negatives: {cm}"


# ---------------------------------------------------------------- prediction behaviour
def test_rules_first_and_review_policy(router):
    # definite state respondent -> rule-matched, no review
    p = router.predict(
        respondents="R-1 The Secretary to Government, Public (Services.B) Dept., Secretariat",
        prayer="writ petition", case_type="WP", court="Madras",
    )
    assert p.is_state_respondent and p.state_rule_matched
    assert p.department == "Public" and p.department_rule_matched
    assert not p.review_required

    # non-state but government-looking -> must be flagged for review, never
    # silently discarded
    p = router.predict(
        respondents="R-1 The Executive Engineer, Mystery Board, Hosur",
        prayer="writ petition", case_type="WP", court="Madras",
    )
    assert p.review_required is True

    # clearly private -> not state, no review
    p = router.predict(
        respondents="R-1 M/s. Sivakasi Textiles Pvt. Ltd., rep. by its Managing Director",
        prayer="writ petition", case_type="WP", court="Madras",
    )
    assert p.is_state_respondent is False
    assert p.review_required is False

    # central government is NOT the State of Tamil Nadu
    p = router.predict(
        respondents="R-1 Union of India, rep. by its Secretary, Ministry of Railways, New Delhi",
        prayer="writ petition", case_type="WP", court="Madras",
    )
    assert p.is_state_respondent is False


def test_invalid_input_raises():
    with pytest.raises(ValueError):
        EfilingRouter(ARTIFACTS_DIR).predict(respondents="   ")


def test_batch_prediction_and_invalid_input_via_api(router):
    client = TestClient(app)
    r = client.post("/api/v1/predict", json={
        "filing_id": "EF1", "court": "Madras", "case_type": "WP",
        "petitioner": "X", "prayer": "y",
        "respondents": "R-1 The District Collector, Coimbatore",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["filing_id"] == "EF1"
    assert body["department"] == "Revenue and Disaster Management"
    assert body["is_state_respondent"] is True
    assert body["department_rule_matched"] is True

    r = client.post("/api/v1/predict/batch", json={"filings": [
        {"respondents": "R-1 The Tahsildar, Hosur Taluk"},
        {"respondents": "R-1 M/s. Melur Textiles Pvt. Ltd."},
    ]})
    assert r.status_code == 200
    preds = r.json()["predictions"]
    assert len(preds) == 2
    assert preds[0]["is_state_respondent"] and not preds[1]["is_state_respondent"]

    # invalid input: empty respondents
    r = client.post("/api/v1/predict", json={"respondents": ""})
    assert r.status_code == 422
    r = client.post("/api/v1/predict/batch", json={"filings": []})
    assert r.status_code == 422


def test_rules_introspection_endpoint():
    client = TestClient(app)
    r = client.get("/api/v1/rules")
    assert r.status_code == 200
    body = r.json()
    assert len(body["departments"]) == 38
    assert any(o["department"] == "Revenue and Disaster Management" for o in body["officers"])


# ---------------------------------------------------------------- real data
def test_rules_perfect_on_all_2000_labelled_rows():
    """REAL DATA check (mirrors the backend test): rules correct on every
    positive, silent on every negative."""
    rows = load_labelled()
    assert len(rows) == 2000
    pos = [r for r in rows if r["is_state"] == "Y"]
    neg = [r for r in rows if r["is_state"] == "N"]
    assert len(pos) == 1134 and len(neg) == 866
    for r in pos:
        assert route_respondents(r["respondents"]).department == r["department"], r["filing_id"]
    for r in neg:
        assert route_respondents(r["respondents"]).department is None, r["filing_id"]


def test_unlabelled_predictions_cover_all_500(router):
    """REAL DATA: the committed predictions cover all 500 unlabelled filings;
    every state prediction carries a department or a review flag."""
    with open(ARTIFACTS_DIR / "unlabelled_predictions.csv", encoding="utf-8") as fh:
        preds = list(csv.DictReader(fh))
    assert len(preds) == 500
    with open(REPO / "data" / "ai" / "efilings_unlabelled.csv", encoding="utf-8") as fh:
        source = list(csv.DictReader(fh))
    assert {p["filing_id"] for p in preds} == {r["filing_id"] for r in source}
    n_state = 0
    for p in preds:
        flag = p["is_state_respondent"] == "True"
        if flag:
            n_state += 1
            assert p["department"] or p["review_required"] == "True", (
                f"{p['filing_id']}: state filing without department or review flag"
            )
    assert n_state == router.metrics["unlabelled"]["state_respondent"]
    # and the report explains the least-sure cases
    report = (ARTIFACTS_DIR / "review_report.md").read_text()
    assert "least-sure" in report.lower() or "Predicted NOT state" in report
    assert "PREDICTIONS" in report, "must not present unlabelled output as verified truth"


# ---------------------------------------------------------------- health when degraded
def test_health_degraded_when_artifacts_missing(tmp_path, monkeypatch):
    """No artifacts -> HTTP 200 + status=degraded (never a false 'ok')."""
    from routing_service import main as main_mod

    monkeypatch.setattr(main_mod, "router_obj", None)
    monkeypatch.setattr(main_mod, "ARTIFACTS_DIR", tmp_path)
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "degraded"
    assert "artifacts" in body["detail"]


def test_health_degraded_when_artifacts_corrupt(tmp_path, monkeypatch):
    """Corrupt joblib files must degrade /health, not crash it with a 500."""
    from routing_service import main as main_mod

    for name in ("state_vectorizer.joblib", "state_clf.joblib",
                 "dept_vectorizer.joblib", "dept_clf.joblib"):
        (tmp_path / name).write_bytes(b"this is not a joblib file")
    (tmp_path / "thresholds.json").write_text("{}")
    (tmp_path / "metrics.json").write_text("{}")
    monkeypatch.setattr(main_mod, "router_obj", None)
    monkeypatch.setattr(main_mod, "ARTIFACTS_DIR", tmp_path)
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "degraded"
    assert body["detail"]
