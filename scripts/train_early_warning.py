#!/usr/bin/env python3
"""#397 M2: train and evaluate the lender early-warning model, leave-years-out. Local, no AWS.

    .venv/bin/python -I scripts/train_early_warning.py --panel /var/tmp/ew397/out/cosif_panel.parquet

Writes ``eval/early_warning/metrics.json`` and ``eval/early_warning/calibration.png``:
aggregate metrics only (the repo is public: no per-institution score is ever written here).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ml import early_warning as ew  # noqa: E402

M0 = ROOT / "docs" / "2026-11-29-distress-labels-m0.json"
OUT = ROOT / "eval" / "early_warning"
TEST_YEARS = range(2014, 2026)
IFDATA_ERA = 2016   # first full test year whose rows carry IF.data Basileia (published from 2015-03)
# The DoD gate (#397).
GATE = {"pr_auc_lift_min": 3.0, "recall_top5_min": 0.5}


def plot(preds: dict, path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(1, 2, figsize=(10, 4.2))
    for name, p in preds.items():
        if name.startswith("baseline"):
            continue
        cal = ew.calibration(p)
        ax[0].plot([c["mean_score"] for c in cal], [c["observed_rate"] for c in cal], "o-", label=name)
    lim = max(ax[0].get_xlim()[1], ax[0].get_ylim()[1])
    ax[0].plot([0, lim], [0, lim], ":", color="grey", lw=1)
    ax[0].set(xlabel="mean predicted probability (bin)", ylabel="observed event rate",
              title="Calibration, out-of-time 2014–2025")
    ax[0].legend(fontsize=8)
    from sklearn.metrics import precision_recall_curve
    for name, p in preds.items():
        pr, rc, _ = precision_recall_curve(p["y"], p["score"])
        ax[1].plot(rc, pr, label=name, lw=1.2)
    base = float(next(iter(preds.values()))["y"].mean())
    ax[1].axhline(base, ls=":", color="grey", lw=1)
    ax[1].set(xlabel="recall", ylabel="precision", title="Precision–recall", yscale="log")
    ax[1].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=120)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--panel", type=Path, default=Path("/var/tmp/ew397/out/cosif_panel.parquet"))
    ap.add_argument("--boot", type=int, default=1000)
    a = ap.parse_args()
    panel, events = ew.load(a.panel, M0)
    observed_to = int(dt.date.today().strftime("%Y%m"))
    df = ew.labelled(ew.features(panel), events, observed_to)
    makers = {"logistic_l2": ew.Logit, "hist_gbm": ew.GBM,
              "baseline_basileia": ew.Basileia, "baseline_equity_assets": ew.Leverage}
    preds = {k: ew.rolling_origin(df, m, TEST_YEARS) for k, m in makers.items()}
    res: dict = {}
    for k, p in preds.items():
        m = ew.metrics(p)
        m["ci95"] = ew.bootstrap_ci(p, n=a.boot)
        m["by_segment"] = {s: ew.metrics(g) for s, g in p.groupby("segment") if g["y"].sum()}
        m["calibration"] = ew.calibration(p)
        # IF.data publishes Basileia from 2015-03 only: the like-for-like window for the baseline.
        late = p[p["test_year"] >= IFDATA_ERA]
        m[f"test_{IFDATA_ERA}_{max(TEST_YEARS)}"] = {**ew.metrics(late), "ci95": ew.bootstrap_ci(late, n=a.boot)}
        res[k] = m
        print(k, {x: m[x] for x in ("events", "base_rate", "pr_auc", "pr_auc_lift",
                                    "recall_top5_rows", "recall_top5_events")}, m["ci95"], flush=True)
    full = ew.Logit().fit(df[list(ew.FEATURES)], df["y"].to_numpy())

    era = f"test_{IFDATA_ERA}_{max(TEST_YEARS)}"

    def passes(k):
        m = res[k]
        return bool(m["pr_auc_lift"] >= GATE["pr_auc_lift_min"] and m["recall_top5_events"] >= GATE["recall_top5_min"]
                    and m[era]["pr_auc"] > res["baseline_basileia"][era]["pr_auc"])
    gate = {k: passes(k) for k in ("logistic_l2", "hist_gbm")}
    # Ship the simpler model unless the GBM clearly beats it: its PR-AUC CI floor above the
    # logistic point estimate.
    gbm_clear = res["hist_gbm"]["ci95"]["pr_auc"][0] > res["logistic_l2"]["pr_auc"]
    chosen = "hist_gbm" if gbm_clear and gate["hist_gbm"] else "logistic_l2"
    doc = {"schema": "onca/early-warning-metrics/v1", "issue": 397, "built_on": dt.date.today().isoformat(),
           "feature_version": ew.FEATURE_VERSION, "panel": str(a.panel.name), "horizon_months": ew.HORIZON_MONTHS,
           "validation": "rolling origin by year: train on base months <= Dec T-2, test base months in T",
           "test_years": [min(TEST_YEARS), max(TEST_YEARS)], "observed_to": observed_to,
           "training_rows": int(len(df)), "training_positive_rows": int(df["y"].sum()),
           "features": list(ew.FEATURES), "gate": GATE, "gate_pass": gate, "chosen": chosen,
           "gbm_clearly_better": bool(gbm_clear),
           "logistic_coefficients_full_fit": full.coefficients(ew.FEATURES), "models": res}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "metrics.json").write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    plot(preds, OUT / "calibration.png")
    print(json.dumps({"gate_pass": gate, "chosen": chosen}, indent=1))
    print(f"wrote {(OUT / 'metrics.json').relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
