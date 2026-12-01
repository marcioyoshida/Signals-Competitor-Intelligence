# #397 M3 — serving the lender early-warning model (2026-11-29)

Owner decision (2026-11-29): serve **gradient boosting**. M2 write-up:
[`2026-11-29-early-warning-m2.md`](2026-11-29-early-warning-m2.md).

## What runs

| Piece | Where |
|---|---|
| Model (versioned) | `s3://onca-digests-668449743071/models/early_warning/{version}/model.json` (+ `metrics.json`) |
| Pointer to the served version | SSM `/onca/early-warning/model-version` |
| Scoring job | Lambda `onca-early-warning-score` (`src/ml/ew_job.py`), Step Functions `onca-early-warning` |
| Schedule | EventBridge, the 7th and 21st at 07:00 UTC, after the monthly financials pipeline (6th) |
| Output | `s3://onca-digests-668449743071/risk/early_warning/{base_month}.json` (private bucket) |
| Alarm | `Onca-EarlyWarningFailures` → the Onça alerts topic |
| Stack | `OncaEarlyWarningStack` (`infra/early_warning_stack.py`), tags `project` and `Project` |

**Base month** = the newest quarter end with both the COSIF bulk files and IF.data Basileia
published, because the model was trained on same-quarter Basileia. COSIF arrives about 60 days
after the base month and Basileia about 90, so scores land about 3 months after it. A run is a
no-op when that base month's file already carries the served model version.

**Scored:** every bank and non-bank lender in the bulk files (about 890 at 2026-06). The band
is the rank within that cross-section, as evaluated in M2:

| Band | Rank |
|---|---|
| `elevated` | top 5% |
| `watch` | 5–15% |
| `baseline` | the rest |

Institutions already under a regime are left out. **Written:** only the tracked entities, matched
by the CNPJ the balancete ingest already stored. Each record has:
- `probability_12m` (isotonic-calibrated), `model_score`, `rank_share`, `band`;
- the top 3 `drivers`: path attributions summed by feature group. The segment prior is never
  reported as a driver.

Every file carries `model_version` and `feature_version`. Cooperatives are not in the bulk
files and are not scored by the live job.

## Served model `ew-gbm-20261129-8310b929`

Gradient boosting on `SERVING_FEATURES`: the M2 features **without the risk-level (NPL)
features**. IF.data stopped publishing the risk-level report in 2025, so every served row would
otherwise carry `npl_missing = 1`, a value training saw only before 2014.

Out of time (rolling origin, 95% CIs from an institution bootstrap;
[`eval/early_warning/serving_metrics.json`](../eval/early_warning/serving_metrics.json)):

| Window | Events | PR-AUC | Lift | Events caught in top 5% |
|---|---|---|---|---|
| 2014–25 | 23 | 0.058 (0.019–0.177) | 56× | 0.91 (0.78–1.00) |
| 2016–25 | 20 | 0.116 (0.026–0.274) | 103× | 0.90 (0.75–1.00) |
| Basileia alone, 2016–25 | 20 | 0.019 | 17× | 0.95 |

**Gate** (#397), all passed:
- PR-AUC lift ≥ 3×;
- top-5% event recall ≥ 0.5;
- PR-AUC above Basileia alone on 2016–25.

The trees are exported to JSON and evaluated in pure Python (no numpy or scikit-learn in the
Lambda). Over all 102,006 training rows the evaluator's largest difference from scikit-learn is 8e-16.

**Calibration** is isotonic, fitted on the pooled out-of-time scores (34 points). Its fit is
measured on those same scores, so it is in-sample. A held-out check needs the next year of events.

## Promote, roll back, rescore

```bash
# evaluate + export + gate (local; needs the M1 panel in /var/tmp/ew397)
.venv/bin/python -I scripts/promote_early_warning.py
# upload and move the pointer: only when the gate passes (a failed gate exits 2, pointer unchanged)
AWS_PROFILE=my2027 .venv/bin/python -I scripts/promote_early_warning.py --upload --promote
```

**Rollback:** the promotion prints the previous version, and SSM keeps the parameter history.

```bash
AWS_PROFILE=my2027 aws ssm put-parameter --name /onca/early-warning/model-version --overwrite --type String --value <previous version>
AWS_PROFILE=my2027 aws stepfunctions start-execution --state-machine-arn <EarlyWarningStateMachineArn> --input '{"force": true}'
```

Old model versions are never deleted, so any version can be served again by moving the pointer.

## First live runs (2026-11-30 / 12-01)

1. **Failed: the payload rendered as the literal string `"$"`.**
   `TaskInput.from_json_path_at("$")` with `payload_response_only` does that.
   - Fix: the task now passes `{"input.$": "$"}`, and the handler unwraps `input` and ignores
     non-dict events.
   - Tests: `test_score_task_passes_the_execution_input_as_an_object`,
     `test_handler_accepts_wrapped_bare_and_junk_events`.
2. **Failed: IF.data returned HTTP 500 for 2026-09 Basileia.** The 2026-09 COSIF bulk files were
   already out.
   - Fix: a 5xx for one quarter falls back to the previous quarter.
   - When every quarter tried returns 5xx, the run raises `IF.data unavailable`, then retries
     and alarms. It never silently skips.
3. **Failed as intended: IF.data was down for every quarter.** The fix from run 2 worked. The
   scheduled runs on the 7th and 21st pick it up once IF.data is back. A manual `{}` run is
   also safe.

Deploy note: IAM tag keys are case-insensitive. The stack's `Project` tag goes on each
non-IAM resource, never on the stack (two failed deploys on 2026-11-30).

## Not yet done (#397)

- **Retraining pipeline in the cloud.** Training stays local: scikit-learn and pandas don't fit the
  zip Lambda, and Docker isn't available here. A container-image training Lambda is the next step.
- **M4 surface.** Needs owner sign-off; authenticated tenants only; defamation guards.
- **Restatement check** (from M2): not done yet.
