# #397 M2 — lender early-warning model: leave-years-out evaluation (2026-11-29)

Full numbers: [`eval/early_warning/metrics.json`](../eval/early_warning/metrics.json); plot:
[`eval/early_warning/calibration.png`](../eval/early_warning/calibration.png). Code:
`src/ml/early_warning.py`, `src/ingest/ifdata_history.py`, `scripts/train_early_warning.py`.
Aggregates only: no institution is named or scored in this repository.

## Setup

- **Rows.** Quarter-end base months, 2010–2025, for every bank, non-bank lender and singular
  credit cooperative in the M1 panel (`cosif-panel-v2`, S3). 102,006 rows, 141 positive.
- **Target.** An intervention, extrajudicial liquidation or RAET (M0 lender events) in the 12
  months after the base month. Rows from the event on, rows already marked "in liquidation", and
  base months whose 12-month window is not yet observed are dropped.
- **Features** (`ew-features-v1`, chart-invariant): size, equity/assets, credit/assets,
  deposits/assets, cash/assets, negative equity; 1- and 4-quarter log growth of assets, credit,
  deposits and equity; Basileia (clipped to ±100%) and "below 10.5%"; non-performing share
  (risk levels E–H, and H) of the classified portfolio; segment; missing-value flags.
  Provision lines are left out: the 2025 chart publishes neither the same expense line nor the stock.
- **IF.data coverage.** The API serves risk levels from 2014-06 to 2024-12 (the 2025 rules
  replaced the report) and Basileia from 2015-03. Before that, the flags mark them missing.
- **Validation.** Rolling origin: for test year T, train on base months up to December of T-2
  (outcome known before T began), score T. Test years 2014–2025: 23 events out of sample.
  Top 5% is ranked within each base quarter, as it would be served; tied scores rank low.
  95% CIs: 1,000 bootstrap resamples of institutions, stratified by whether the institution had an event.

## Results (out of time)

| Model | Test years | Events | PR-AUC (95% CI) | Lift over base rate | Events caught in top 5% (95% CI) |
|---|---|---|---|---|---|
| Penalised logistic | 2014–25 | 23 | 0.024 (0.009–0.078) | 23× | 0.83 (0.65–0.96) |
| Gradient boosting | 2014–25 | 23 | 0.063 (0.022–0.172) | 61× | 0.87 (0.74–1.00) |
| Basileia alone | 2014–25 | 23 | 0.011 (0.005–0.025) | 10× | 0.91 (0.78–1.00) |
| Equity/assets alone | 2014–25 | 23 | 0.019 (0.007–0.047) | 18× | 0.61 (0.39–0.78) |
| Penalised logistic | 2016–25 | 20 | 0.025 (0.011–0.076) | 23× | 0.85 (0.70–1.00) |
| Gradient boosting | 2016–25 | 20 | 0.115 (0.034–0.259) | 102× | 0.85 (0.70–1.00) |
| Basileia alone | 2016–25 | 20 | 0.019 (0.011–0.036) | 17× | 0.95 (0.85–1.00) |

Base rate: 0.10% of institution-quarters. 2016–25 is the like-for-like window for the Basileia
baseline (IF.data publishes Basileia from 2015-03).

## Against the definition of done

| Criterion | Result |
|---|---|
| PR-AUC ≥ 3× base rate | **Pass**: both models (23× and 61×; CI floors 8× and 20×) |
| Recall in the top 5% ≥ 0.5 on held-out years | **Pass**: 0.83 and 0.87 of events flagged in at least one quarter of their 12-month window |
| Beats Basileia alone | **Partly.** On ranking precision (PR-AUC) both models beat it, gradient boosting by ~6×. On top-5% recall Basileia alone is as good or better: it catches institutions already below the minimum, at low precision. |
| Calibration plot | Included. Both models overstate risk in the top bin (≈ 7–9% predicted vs 4–6% observed): M3 must recalibrate (isotonic or Platt on a held-out year). |

**Model choice.** The rule fixed before the run: ship the logistic model unless gradient boosting
"clearly" beats it, meaning gradient boosting's PR-AUC 95% CI floor sits above the logistic point
estimate. It doesn't (0.022 vs 0.024), so the rule picks the **logistic** model, even though
gradient boosting's point estimate is 2.7× higher (4.5× in 2016–25). This choice is for the owner.

## Caveats

- **Few events.** Only 23 events are out of sample, and the CIs are wide. One more event can move a
  segment's recall by 10–20 points. Per segment: banks 8 events, non-banks 10, cooperatives 5.
- **Post-hoc changes, disclosed.** After a first trial run (with no IF.data), winsorising went from
  1–99% to 0.1–99.9%: the 1% clip flattened the negative-equity tail. After the first full run,
  the Basileia feature was clipped to ±100% and the "below 10.5%" rule flag was added. Both changes
  were domain-motivated, but both were made after seeing test-year results.
- **Revisions.** IF.data and COSIF are downloaded as they stand today. A restatement published after
  an intervention would leak into the features. No check has been made for this yet.
- **Publication lag.** A base month's COSIF is out about 60 days later, and IF.data about 90 days
  later. The 12-month horizon counts from the base month, so in practice there is about 9 months of
  lead time.
- **Series breaks.** In 2025 risk levels vanish from IF.data. The COSIF chart switch leaves the
  ratios used here comparable.
