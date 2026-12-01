#!/usr/bin/env python3
"""#397 M3: train the served early-warning model, gate it, export it, and (optionally) promote it.

    .venv/bin/python -I scripts/promote_early_warning.py                       # evaluate + export locally
    AWS_PROFILE=my2027 .venv/bin/python -I scripts/promote_early_warning.py --upload --promote

Steps (owner choice 2026-11-29: gradient boosting):
1. Leave-years-out evaluation of gradient boosting on ``SERVING_FEATURES`` (no risk-level
   features: IF.data stopped publishing them in 2025) and the Basileia-alone baseline.
2. Gate (#397 DoD): PR-AUC lift >= 3, top-5% event recall >= 0.5, PR-AUC above Basileia alone
   on the like-for-like 2016+ window. **A failed gate never moves the pointer.**
3. Isotonic calibration fitted on the pooled out-of-time scores.
4. Final fit on every labelled row; trees exported to JSON for ``src/ml/ew_serve.py``; the stdlib
   evaluator must reproduce scikit-learn's probabilities on every training row (|Δ| < 1e-9).
5. ``--upload`` writes ``models/early_warning/{version}/{model,metrics}.json``; ``--promote`` then
   sets the SSM pointer ``/onca/early-warning/model-version`` (gate permitting).

Rollback: set the pointer back to the previous version (printed on promotion; SSM keeps the
parameter history), then run the state machine with ``{"force": true}``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ml import early_warning as ew  # noqa: E402
from src.ml import ew_job, ew_serve  # noqa: E402

M0 = ROOT / "docs" / "2026-11-29-distress-labels-m0.json"
EVAL_OUT = ROOT / "eval" / "early_warning" / "serving_metrics.json"
BUCKET = "onca-digests-668449743071"
TEST_YEARS = range(2014, 2026)
ERA = 2016
GATE = {"pr_auc_lift_min": 3.0, "recall_top5_min": 0.5}
TAGS = [{"Key": "project", "Value": "onssa"}, {"Key": "Project", "Value": "onssa"}]


def export(m: ew.GBM, calib, *, version: str) -> dict:
    trees = [ew_serve.tree_from_sklearn(pred.nodes) for it in m.m._predictors for pred in it]
    return {"schema": "onca/early-warning-model/v1", "model_version": version, "kind": "hist_gbm",
            "feature_version": ew.FEATURE_VERSION, "features": list(m.cols),
            "baseline": float(m.m._baseline_prediction.ravel()[0]), "trees": trees,
            "calibration": {"method": "isotonic, pooled out-of-time 2014-2025",
                            "x": [float(v) for v in calib.X_thresholds_],
                            "y": [float(v) for v in calib.y_thresholds_]}}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--panel", type=Path, default=Path("/var/tmp/ew397/out/cosif_panel.parquet"))
    ap.add_argument("--out", type=Path, default=Path("/var/tmp/ew397/models"))
    ap.add_argument("--boot", type=int, default=1000)
    ap.add_argument("--upload", action="store_true")
    ap.add_argument("--promote", action="store_true")
    a = ap.parse_args()
    import numpy as np
    from sklearn.isotonic import IsotonicRegression

    panel, events = ew.load(a.panel, M0)
    observed_to = int(dt.date.today().strftime("%Y%m"))
    df = ew.labelled(ew.features(panel), events, observed_to)
    cols = list(ew.SERVING_FEATURES)
    oot = ew.rolling_origin(df, ew.GBM, TEST_YEARS, cols)
    base = ew.rolling_origin(df, ew.Basileia, TEST_YEARS, cols)
    res = {}
    for name, p in (("hist_gbm_serving", oot), ("baseline_basileia", base)):
        late = p[p["test_year"] >= ERA]
        res[name] = {**ew.metrics(p), "ci95": ew.bootstrap_ci(p, n=a.boot),
                     f"test_{ERA}_{max(TEST_YEARS)}": {**ew.metrics(late), "ci95": ew.bootstrap_ci(late, n=a.boot)}}
    m, b = res["hist_gbm_serving"], res["baseline_basileia"]
    era = f"test_{ERA}_{max(TEST_YEARS)}"
    checks = {"pr_auc_lift": m["pr_auc_lift"] >= GATE["pr_auc_lift_min"],
              "recall_top5_events": m["recall_top5_events"] >= GATE["recall_top5_min"],
              "beats_basileia_pr_auc_2016on": m[era]["pr_auc"] > b[era]["pr_auc"]}
    gate_pass = all(checks.values())

    calib = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0).fit(oot["score"], oot["y"])
    final = ew.GBM().fit(df[cols], df["y"].to_numpy())
    draft = export(final, calib, version="pending")
    digest = hashlib.sha256(json.dumps(draft["trees"], sort_keys=True).encode()).hexdigest()[:8]
    version = f"ew-gbm-{dt.date.today():%Y%m%d}-{digest}"
    doc = {**draft, "model_version": version}

    served = ew_serve.Model(doc)
    X = df[final.cols]
    want = final.predict(df[cols])
    got = np.array([served.probability([float(v) for v in row]) for row in X.itertuples(index=False)])
    parity = float(np.max(np.abs(want - got)))
    if parity > 1e-9:
        raise SystemExit(f"stdlib evaluator disagrees with scikit-learn: max |Δ| = {parity}")

    metrics = {"schema": "onca/early-warning-serving-metrics/v1", "issue": 397, "model_version": version,
               "built_on": dt.date.today().isoformat(), "feature_version": ew.FEATURE_VERSION,
               "features": cols, "training_rows": int(len(df)), "training_positive_rows": int(df["y"].sum()),
               "test_years": [min(TEST_YEARS), max(TEST_YEARS)], "gate": GATE, "checks": checks,
               "gate_pass": gate_pass, "parity_max_abs_diff": parity,
               "calibration_points": len(doc["calibration"]["x"]),
               "calibrated_top_bin": ew.calibration(oot.assign(score=[served.calibrated(s) for s in oot["score"]]))[-1],
               "models": res}
    d = a.out / version
    d.mkdir(parents=True, exist_ok=True)
    (d / "model.json").write_text(json.dumps(doc) + "\n", encoding="utf-8")
    (d / "metrics.json").write_text(json.dumps(metrics, indent=1) + "\n", encoding="utf-8")
    EVAL_OUT.write_text(json.dumps(metrics, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({"version": version, "gate_pass": gate_pass, "checks": checks, "parity": parity,
                      "gbm": {k: m[k] for k in ("events", "pr_auc", "pr_auc_lift", "recall_top5_events")},
                      "gbm_ci95": m["ci95"], "basileia": {k: b[k] for k in ("pr_auc", "recall_top5_events")}},
                     indent=1))

    if a.upload:
        import boto3
        s3 = boto3.client("s3")
        for name in ("model.json", "metrics.json"):
            s3.upload_file(str(d / name), BUCKET, f"{ew_job.MODEL_PREFIX}{version}/{name}")
            print(f"s3://{BUCKET}/{ew_job.MODEL_PREFIX}{version}/{name}")
    if a.promote:
        if not gate_pass:
            print("GATE FAILED: the pointer is unchanged; the previous model keeps scoring.")
            return 2
        if not a.upload:
            raise SystemExit("--promote needs --upload (the pointer must name an uploaded model)")
        import boto3
        ssm = boto3.client("ssm")
        try:
            prev = ssm.get_parameter(Name=ew_job.POINTER_PARAM)["Parameter"]["Value"]
            ssm.put_parameter(Name=ew_job.POINTER_PARAM, Value=version, Type="String", Overwrite=True)
        except ssm.exceptions.ParameterNotFound:
            prev = None
            ssm.put_parameter(Name=ew_job.POINTER_PARAM, Value=version, Type="String", Tags=TAGS,
                              Description="#397 served early-warning model version (rollback: set it back)")
        print(f"promoted {version} (previous: {prev}); rollback = put-parameter {ew_job.POINTER_PARAM} {prev}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
