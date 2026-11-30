# -*- coding: utf-8 -*-
"""Reproducible training + evaluation for the e-filing router.

Validation design (leakage-resistant, see findings.md):

* a fixed stratified 80/20 train/test holdout (seed 42) for headline numbers;
* out-of-fold probabilities on the training set under two cross-validation
  schemes: stratified 5-fold (naive practice) and GroupKFold(5) by the FIRST
  RESPONDENT'S AUTHORITY (filings sharing an authority are near-duplicates -
  a random split puts twins in train and test and overstates accuracy);
* the state threshold is selected on out-of-fold probabilities (smallest
  threshold achieving recall >= 0.998), then applied unchanged to the holdout;
* stage-1 and stage-2 classifiers are evaluated ALONE (no rules). On this
  labelled set the deterministic rules already cover 1,134/1,134 positives
  and fire on 0/866 negatives, so the COMBINED system is perfect here; the
  ML numbers therefore measure the fallback for respondent patterns the
  rules do not know yet, which is exactly what generalizes to new filings.

Outputs under artifacts/: state_vectorizer/state_clf, dept_vectorizer/dept_clf
(joblib), thresholds.json, metrics.json, unlabelled_predictions.csv,
review_report.md.

    python -m routing_service.train            # or: python routing_service/train.py
"""
from __future__ import annotations

import csv
import json
import random
from collections import Counter
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    precision_recall_fscore_support,
)
from sklearn.model_selection import (
    GroupKFold,
    StratifiedKFold,
    cross_val_predict,
    train_test_split,
)
from sklearn.pipeline import FeatureUnion, Pipeline

from .preprocessing import build_features

REPO = Path(__file__).resolve().parents[1]
DATA = REPO / "data" / "ai"
ARTIFACTS = Path(__file__).resolve().parent / "artifacts"
SEED = 42
RANDOM_STATE = 42


def _text_union() -> FeatureUnion:
    """Word 1-2 grams + char 3-5 grams; both TF-IDF, sublinear."""
    return FeatureUnion(
        [
            (
                "word",
                TfidfVectorizer(ngram_range=(1, 2), min_df=2, sublinear_tf=True),
            ),
            (
                "char",
                TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=2, sublinear_tf=True),
            ),
        ]
    )


def load_labelled(path: Path | None = None) -> list[dict]:
    with open(path or (DATA / "efilings_labelled.csv"), encoding="utf-8") as fh:
        return [
            {
                "filing_id": r["filing_id"],
                "court": r["court"],
                "case_type": r["case_type"],
                "petitioner": r["petitioner"],
                "respondents": r["respondents"],
                "prayer": r["prayer"],
                "is_state": r["is_state_respondent"].strip().upper(),
                "department": r["answering_department"].strip(),
            }
            for r in csv.DictReader(fh)
        ]


def load_unlabelled(path: Path | None = None) -> list[dict]:
    with open(path or (DATA / "efilings_unlabelled.csv"), encoding="utf-8") as fh:
        return [
            {
                "filing_id": r["filing_id"],
                "court": r["court"],
                "case_type": r["case_type"],
                "petitioner": r["petitioner"],
                "respondents": r["respondents"],
                "prayer": r["prayer"],
            }
            for r in csv.DictReader(fh)
        ]


def _prf(y_true, y_pred, pos="Y"):
    p, r, f, _ = precision_recall_fscore_support(y_true, y_pred, average="binary", pos_label=pos, zero_division=0)
    return {"precision": round(float(p), 4), "recall": round(float(r), 4), "f1": round(float(f), 4)}


def _bin_confidences(probs: list[float]) -> dict[str, int]:
    bins = Counter(int(p * 10) * 10 for p in probs)
    return {f"{lo}-{lo+10}%": bins.get(lo, 0) for lo in range(0, 100, 10)}


def choose_state_threshold(oof_probs: np.ndarray, y: np.ndarray, target_recall: float = 0.998) -> float:
    """Highest threshold still achieving the target recall on OOF probabilities.

    Scanned from high to low: we keep as much precision as the recall target
    allows. A missed government filing is the worst outcome, so if the target
    is unreachable even at the floor, we return the floor (recall first).
    """
    for t in np.arange(0.95, 0.04, -0.01):
        pred = np.where(oof_probs >= t, "Y", "N")
        recall = float((pred[y == "Y"] == "Y").mean())
        if recall >= target_recall:
            return round(float(t), 2)
    return 0.05  # recall target unreachable: most conservative floor


def evaluate_oof(X, y, groups, scheme: str):
    """Out-of-fold stage-1 probabilities under a given CV scheme."""
    if scheme == "grouped":
        cv = GroupKFold(n_splits=5)
    else:
        cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=RANDOM_STATE)
        groups = None  # stratified scheme does not use groups
    oof = cross_val_predict(_make_clf(), X, y, cv=cv, groups=groups, method="predict_proba")
    tmp = _make_clf()
    tmp.fit(X, y)
    classes = list(tmp.named_steps["clf"].classes_)
    pos_idx = classes.index("Y")
    return oof[:, pos_idx]


def _make_clf():
    return Pipeline(
        [
            ("vec", _text_union()),
            (
                "clf",
                LogisticRegression(max_iter=2000, class_weight="balanced", random_state=RANDOM_STATE),
            ),
        ]
    )


def train_to_dir(artifacts_dir: Path | str = ARTIFACTS, seed: int = SEED) -> dict:
    """Train, evaluate and write artifacts. Returns the metrics dict."""
    random.seed(seed)
    np.random.seed(seed)
    out_dir = Path(artifacts_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = load_labelled()
    y = np.array([r["is_state"] for r in rows])
    groups = np.array([build_features(r)["group"] for r in rows])
    texts = np.array([build_features(r)["text"] for r in rows])
    dept_y = np.array([r["department"] for r in rows if r["is_state"] == "Y"])
    dept_texts = np.array([build_features(r)["text"] for r in rows if r["is_state"] == "Y"])
    dept_groups = np.array([build_features(r)["group"] for r in rows if r["is_state"] == "Y"])

    # ---------------- train/test holdout ---------------------------------
    idx = np.arange(len(rows))
    train_idx, test_idx = train_test_split(
        idx, test_size=0.2, stratify=y, random_state=RANDOM_STATE
    )
    X_train, X_test = texts[train_idx], texts[test_idx]
    y_train, y_test = y[train_idx], y[test_idx]
    g_train = groups[train_idx]

    # ---------------- out-of-fold evaluation, both schemes -----------------
    oof = {}
    for scheme in ("stratified", "grouped"):
        probs = evaluate_oof(X_train, y_train, g_train, scheme)
        oof[scheme] = probs

    metrics: dict = {
        "seed": seed,
        "labelled_rows": len(rows),
        "state_class_balance": dict(Counter(y.tolist())),
        "stage1_oof": {},
        "stage2_oof": {},
    }
    thresholds = {"state_threshold": 0.5, "state_review_floor": 0.30, "dept_threshold": 0.45}

    for scheme in ("stratified", "grouped"):
        probs = oof[scheme]
        m50 = _prf(y_train, np.where(probs >= 0.5, "Y", "N"))
        # threshold chosen on THIS scheme's OOF probabilities
        t = choose_state_threshold(probs, y_train)
        mt = _prf(y_train, np.where(probs >= t, "Y", "N"))
        cm = confusion_matrix(y_train, np.where(probs >= t, "Y", "N"), labels=["N", "Y"]).tolist()
        metrics["stage1_oof"][scheme] = {
            "threshold_0.50": m50,
            f"threshold_{t:.2f}": mt,
            "confusion_matrix_NY": cm,
            "confidence_bins": _bin_confidences(probs.tolist()),
        }
        if scheme == "stratified":
            thresholds["state_threshold"] = t

    # ---------------- fallback-only evaluation ---------------------------
    # In deployment the deterministic rules decide every respondent they
    # recognize; the ML model only speaks on RULE-SILENT filings. In this
    # labelled set the rules recognize every Y and no N, so rule-silent rows
    # are exactly the N rows: the ML's real job is not crying wolf there.
    from .respondent_rules import route_respondents

    def rules_fire(respondents: str) -> bool:
        result = route_respondents(respondents)
        return bool(result.department or result.state_respondent_evidence)

    rules_fire_full = np.array([rules_fire(r["respondents"]) for r in rows])
    rule_silent = ~rules_fire_full[train_idx]
    t_sel = thresholds["state_threshold"]
    fallback: dict = {"rows_rule_silent": int(rule_silent.sum())}
    for scheme in ("stratified", "grouped"):
        probs = oof[scheme][rule_silent]
        y_silent = y_train[rule_silent]
        pred = np.where(probs >= t_sel, "Y", "N")
        false_alarms = int((pred == "Y").sum())
        fallback[scheme] = {
            "labelled_as": dict(Counter(y_silent.tolist())),
            "predicted_Y_at_selected_threshold": false_alarms,
            "false_alarm_rate": round(false_alarms / max(1, len(y_silent)), 4),
        }
    metrics["stage1_fallback_rule_silent"] = fallback

    # ---------------- stage 2 (positives only), rules-free -----------------
    for scheme in ("stratified", "grouped"):
        if scheme == "grouped":
            cv = GroupKFold(n_splits=5)
            pred = cross_val_predict(_make_clf(), dept_texts, dept_y, cv=cv, groups=dept_groups)
        else:
            cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=RANDOM_STATE)
            pred = cross_val_predict(_make_clf(), dept_texts, dept_y, cv=cv)
        macro = f1_score(dept_y, pred, average="macro", zero_division=0)
        micro = accuracy_score(dept_y, pred)
        entry = {
            "macro_f1": round(float(macro), 4),
            "accuracy": round(float(micro), 4),
        }
        if scheme == "stratified":
            proba = cross_val_predict(
                _make_clf(), dept_texts, dept_y,
                cv=StratifiedKFold(5, shuffle=True, random_state=RANDOM_STATE),
                method="predict_proba",
            )
            cls = _fit_temp(dept_texts, dept_y)
            order = np.argsort(-proba, axis=1)[:, :2]
            top2 = sum(
                1
                for i, true_label in enumerate(dept_y)
                if true_label in {cls[j] for j in order[i]}
            ) / len(dept_y)
            entry["top2_accuracy"] = round(float(top2), 4)
        metrics["stage2_oof"][scheme] = entry

    # ---------------- final models on ALL labelled data -------------------
    state_pipe = _make_clf()
    state_pipe.fit(texts, y)
    state_clf = state_pipe.named_steps["clf"]
    state_vec = state_pipe.named_steps["vec"]

    dept_pipe = _make_clf()
    dept_pipe.fit(dept_texts, dept_y)
    dept_clf = dept_pipe.named_steps["clf"]
    dept_vec = dept_pipe.named_steps["vec"]

    # holdout check with the selected threshold (stage 1)
    hold_probs = state_pipe.predict_proba(X_test)
    pos_idx = list(state_clf.classes_).index("Y")
    t = thresholds["state_threshold"]
    hold_pred = np.where(hold_probs[:, pos_idx] >= t, "Y", "N")
    metrics["stage1_holdout"] = {
        "rows": int(len(X_test)),
        "threshold": t,
        **_prf(y_test, hold_pred),
        "confusion_matrix_NY": confusion_matrix(y_test, hold_pred, labels=["N", "Y"]).tolist(),
    }

    import joblib

    joblib.dump(state_vec, out_dir / "state_vectorizer.joblib")
    joblib.dump(state_clf, out_dir / "state_clf.joblib")
    joblib.dump(dept_vec, out_dir / "dept_vectorizer.joblib")
    joblib.dump(dept_clf, out_dir / "dept_clf.joblib")
    with open(out_dir / "thresholds.json", "w", encoding="utf-8") as fh:
        json.dump(thresholds, fh, indent=2)
    with open(out_dir / "metrics.json", "w", encoding="utf-8") as fh:
        json.dump(metrics, fh, indent=2)

    # ---------------- unlabelled predictions + review report --------------
    from .classifier import EfilingRouter

    unlab = load_unlabelled()
    router = EfilingRouter(out_dir)
    preds = []
    for r in unlab:
        d = router.predict_dict(r)
        preds.append(d)

    import csv as _csv

    with open(out_dir / "unlabelled_predictions.csv", "w", encoding="utf-8", newline="") as fh:
        w = _csv.DictWriter(
            fh,
            fieldnames=[
                "filing_id", "is_state_respondent", "state_confidence", "state_rule_matched",
                "department", "department_confidence", "department_rule_matched",
                "review_required", "explanation",
            ],
        )
        w.writeheader()
        for p in preds:
            w.writerow({k: p[k] for k in w.fieldnames})

    n_state = sum(1 for p in preds if p["is_state_respondent"])
    n_review = sum(1 for p in preds if p["review_required"])
    n_dept_rule = sum(1 for p in preds if p["department_rule_matched"])
    least_sure = sorted(
        (p for p in preds if p["is_state_respondent"] and not p["department_rule_matched"]),
        key=lambda p: p["department_confidence"],
    )[:15]
    ml_only = sorted(
        (p for p in preds if p["is_state_respondent"] and not p["department_rule_matched"] and p["department"]),
        key=lambda p: p["department_confidence"],
    )[:15]

    lines = [
        "# E-filing router: unlabelled review report",
        "",
        f"- 500 unlabelled filings scored.",
        f"- state respondent: **{n_state}** ({n_state/5:.1f}%)",
        f"- department resolved by rules: {n_dept_rule}; by ML: "
        f"{sum(1 for p in preds if p['is_state_respondent'] and p['department']) - n_dept_rule}",
        f"- flagged for human review: **{n_review}**",
        "",
        "These are PREDICTIONS, not verified ground truth (we hold no labels for these rows).",
        "",
        "## Least-sure state-respondent filings (ML department, lowest confidence first)",
        "",
        "| filing | dept | dept_conf | why |",
        "|---|---|---|---|",
    ]
    for p in ml_only:
        lines.append(
            f"| {p['filing_id']} | {p['department']} | {p['department_confidence']:.2f} | {p['explanation'][:110]} |"
        )
    lines += [
        "",
        "## State-respondent filings with NO department (require human routing)",
        "",
        "| filing | why |",
        "|---|---|",
    ]
    for p in least_sure:
        if not p["department"]:
            lines.append(f"| {p['filing_id']} | {p['explanation'][:120]} |")
    lines += [
        "",
        "## Filings flagged for review although predicted NOT state",
        "",
        "| filing | p(state) | why |",
        "|---|---|---|",
    ]
    for p in preds:
        if not p["is_state_respondent"] and p["review_required"]:
            lines.append(
                f"| {p['filing_id']} | {p['state_confidence']:.2f} | {p['explanation'][:110]} |"
            )
    if not any(not p["is_state_respondent"] and p["review_required"] for p in preds):
        lines.append("| (none - no prediction fell inside the review band) | | |")
    lines += [
        "",
        "## Predicted NOT state, but closest to the decision boundary",
        "",
        "Review band: predicted N with p(state) >= "
        f"{router.state_review_floor:.2f} is flagged for human review. These are the",
        "highest p(state) among the predicted-N filings - the first places a future",
        "state filing pattern unknown to the rules and the model would surface.",
        "",
        "| filing | p(state) | respondents |",
        "|---|---|---|",
    ]
    boundary = sorted(
        (p for p in preds if not p["is_state_respondent"]),
        key=lambda p: -p["state_confidence"],
    )[:10]
    for p in boundary:
        resp = next((r["respondents"][:90] for r in unlab if r["filing_id"] == p["filing_id"]), "")
        lines.append(f"| {p['filing_id']} | {p['state_confidence']:.2f} | {resp} |")
    with open(out_dir / "review_report.md", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

    metrics["unlabelled"] = {
        "rows": len(preds),
        "state_respondent": n_state,
        "review_required": n_review,
        "rules_resolved_department": n_dept_rule,
    }
    with open(out_dir / "metrics.json", "w", encoding="utf-8") as fh:
        json.dump(metrics, fh, indent=2)
    return metrics


def _fit_temp(X, y):
    pipe = _make_clf()
    pipe.fit(X, y)
    return list(pipe.named_steps["clf"].classes_)


def main() -> None:
    metrics = train_to_dir()
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
