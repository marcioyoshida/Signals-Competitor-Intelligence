"""#397 M3: the monthly early-warning scoring job (Lambda ``onca-early-warning-score``).

1. Pick the base month: the newest quarter end with both the COSIF bulk files and IF.data
   Basileia published (the model was trained on same-quarter Basileia).
2. No-op when ``risk/early_warning/{base_month}.json`` already carries the current model version.
3. Load the model named by the SSM pointer (``/onca/early-warning/model-version``) from
   ``models/early_warning/{version}/model.json``. A failed promotion never moves the pointer,
   so the job keeps scoring with the previous model.
4. Score every bank and non-bank institution in the bulk files (the band is a rank within that
   cross-section), then write only the **tracked** entities, matched by the CNPJ already stored
   in ``balancete/index.json``. Cooperatives are not in the bulk files and are not scored here.

The output is private (digests bucket) and never surfaced without the owner's sign-off (M4).
Everything it writes is a statistical risk band with its model and feature versions.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from typing import Any

from src.ingest import cosif_history as ch
from src.ingest import ifdata_history as ih
from src.ml import ew_serve

OUT_PREFIX = "risk/early_warning/"
MODEL_PREFIX = "models/early_warning/"
POINTER_PARAM = "/onca/early-warning/model-version"
BALANCETE_KEY = "balancete/index.json"
LATEST_KEY = OUT_PREFIX + "latest.json"      # what GET /api/feed reads (#397 M4)
EVAL_WINDOW = "test_2016_2025"
UA = {"User-Agent": "Mozilla/5.0 (compatible; OncaEarlyWarning/1.0)"}
SCHEMA = "onca/early-warning-scores/v1"


def _get(url: str, *, timeout: int = 180):
    import requests
    r = requests.get(url, timeout=timeout, headers=UA)
    return r


def _quarter_ends(today: dt.date, back: int = 6) -> list[int]:
    y, m = today.year, today.month
    out = []
    while len(out) < back:
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        if m % 3 == 0:
            out.append(y * 100 + m)
    return out


def _bulk_ok(ym: int) -> bool:
    r = _get(ch.bulk_url(ym, "Bancos"), timeout=60)
    return r.status_code == 200 and not r.headers.get("content-type", "").startswith("text/html")


class Unavailable(Exception):
    """IF.data answered 5xx for a month."""


def _basileia_rows(ym: int) -> list[dict]:
    r = _get(ih.BASILEIA_URL.format(ym=ym))
    if r.status_code >= 500:
        raise Unavailable(f"IF.data {r.status_code} for {ym}")
    r.raise_for_status()
    return r.json().get("value") or []


def base_month(today: dt.date | None = None) -> tuple[int, list[dict]] | None:
    """(newest quarter end with bulk + Basileia published, its Basileia rows), or None.

    A 5xx for one quarter (an unpublished quarter, or a partial outage) moves on to the
    previous quarter. If every quarter tried was a 5xx, IF.data itself is down (2026-11-29 and
    2026-11-30/12-01, for hours): raise, and the state machine retries and then alarms.
    """
    errors, tried = [], 0
    for ym in _quarter_ends(today or dt.date.today()):
        if not _bulk_ok(ym):
            continue
        tried += 1
        try:
            rows = _basileia_rows(ym)
        except Unavailable as e:
            errors.append(str(e))
            continue
        if rows:
            return ym, rows
    if tried and len(errors) == tried:
        raise RuntimeError("IF.data unavailable: " + "; ".join(errors))
    return None


def _bulk_rows(ym: int) -> dict[str, dict[str, Any]]:
    """CNPJ root → panel row for one month (banks win over non-banks, as in the panel)."""
    out: dict[str, dict[str, Any]] = {}
    for fam, src in (("Sociedades", "bulk:sociedades"), ("Bancos", "bulk:bancos")):
        r = _get(ch.bulk_url(ym, fam))
        if r.status_code != 200 or r.headers.get("content-type", "").startswith("text/html"):
            continue
        for row in ch.parse(ch.read_csv(r.content), source=src):
            out[row["cnpj8"]] = row
    return out


def _s3():
    import boto3
    return boto3.client("s3")


def load_model(bucket: str, *, s3=None, ssm=None) -> ew_serve.Model:
    import boto3
    ssm = ssm or boto3.client("ssm")
    version = ssm.get_parameter(Name=POINTER_PARAM)["Parameter"]["Value"]
    body = (s3 or _s3()).get_object(Bucket=bucket, Key=f"{MODEL_PREFIX}{version}/model.json")["Body"].read()
    doc = json.loads(body)
    if doc.get("model_version") != version:
        raise RuntimeError(f"model.json version {doc.get('model_version')!r} does not match the pointer {version!r}")
    return ew_serve.Model(doc)


def tracked_cnpjs(bucket: str, *, s3=None) -> dict[str, str]:
    """CNPJ root → tracked entity id, from the live balancete store (read only)."""
    idx = json.loads((s3 or _s3()).get_object(Bucket=bucket, Key=BALANCETE_KEY)["Body"].read())
    out = {}
    for eid, rec in (idx.get("records") or {}).items():
        c = "".join(ch_ for ch_ in str(rec.get("cnpj") or "") if ch_.isdigit())[:8]
        if len(c) == 8:
            out[c] = eid
    return out


def evaluation(metrics: dict[str, Any] | None) -> dict[str, Any] | None:
    """The served model's out-of-time numbers with 95% CIs (shown on the board, #397 M4)."""
    m = ((metrics or {}).get("models") or {}).get("hist_gbm_serving") or {}
    w = m.get(EVAL_WINDOW) or {}
    if not w:
        return None
    return {"window": "2016-2025", "events": w.get("events"),
            "recall_top5_events": w.get("recall_top5_events"), "pr_auc_lift": w.get("pr_auc_lift"),
            "ci95": {k: (w.get("ci95") or {}).get(k) for k in ("recall_top5_events", "pr_auc_lift")}}


def load_metrics(bucket: str, version: str, *, s3=None) -> dict[str, Any] | None:
    try:
        return json.loads((s3 or _s3()).get_object(Bucket=bucket, Key=f"{MODEL_PREFIX}{version}/metrics.json")["Body"].read())
    except Exception as e:  # the panel then shows no evaluation block; scoring still runs
        print(f"early-warning: metrics.json unreadable for {version}: {type(e).__name__}")
        return None


def build(model: ew_serve.Model, ym: int, basileia_rows: list[dict], cadastro: list[dict],
          cur: dict, prev_q: dict, prev_y: dict, tracked: dict[str, str],
          now: dt.datetime | None = None, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    bas = ih.basileia(basileia_rows)
    prud = ih.attach(cur.keys(), cadastro, bas, {})
    rows = {c: {**r, **prud[c]} for c, r in cur.items()}
    scored = ew_serve.score_cross_section(model, rows, prev_q, prev_y)
    records = {}
    for c, eid in sorted(tracked.items(), key=lambda t: t[1]):
        if c in scored:
            records[eid] = {"cnpj8": c, "name": cur[c].get("name"), "segment": ew_serve.SEGMENTS.get(cur[c]["source"]),
                            **scored[c]}
    bands: dict[str, int] = {}
    for s in scored.values():
        bands[s["band"]] = bands.get(s["band"], 0) + 1
    return {"schema": SCHEMA, "issue": 397, "base_month": ym, "horizon_months": 12,
            "model_version": model.version, "feature_version": ew_serve.FEATURE_VERSION,
            "generated_at": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"),
            "scored_institutions": len(scored), "band_counts": bands,
            "bands": {"elevated": "top 5% of scored institutions this base month",
                      "watch": "top 5-15%", "baseline": "the rest"},
            "evaluation": evaluation(metrics),
            "basileia_coverage": round(sum(1 for r in rows.values() if r.get("basileia") is not None) / max(len(rows), 1), 4),
            "note": ("Statistical risk band from public COSIF and IF.data figures. It ranks institutions "
                     "by modelled 12-month probability of a BCB resolution regime; it is not a statement "
                     "about any institution."),
            "records": records}


def run(bucket: str, *, today: dt.date | None = None, force: bool = False, s3=None, ssm=None) -> dict[str, Any]:
    s3 = s3 or _s3()
    model = load_model(bucket, s3=s3, ssm=ssm)
    found = base_month(today)
    if not found:
        return {"status": "no_base_month"}
    ym, bas_rows = found
    key = f"{OUT_PREFIX}{ym}.json"
    if not force:
        try:
            prev = json.loads(s3.get_object(Bucket=bucket, Key=LATEST_KEY)["Body"].read())
            if prev.get("model_version") == model.version and prev.get("base_month") == ym:
                return {"status": "noop", "base_month": ym, "model_version": model.version}
        except s3.exceptions.NoSuchKey:
            pass
    cad = _get(ch.CADASTRO_URL.format(ym=ym))
    cad.raise_for_status()
    cadastro = cad.json().get("value") or []
    cur, prev_q, prev_y = (_bulk_rows(m) for m in (ym, ch_add(ym, -3), ch_add(ym, -12)))
    if not cur:
        raise RuntimeError(f"no bulk rows for {ym}")
    doc = build(model, ym, bas_rows, cadastro, cur, prev_q, prev_y, tracked_cnpjs(bucket, s3=s3),
                metrics=load_metrics(bucket, model.version, s3=s3))
    body = json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8")
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
    # latest.json last: a reader never sees a pointer to a base month that failed to write
    s3.put_object(Bucket=bucket, Key=LATEST_KEY, Body=body, ContentType="application/json")
    return {"status": "ok", "base_month": ym, "model_version": model.version, "key": key,
            "scored_institutions": doc["scored_institutions"], "tracked_scored": len(doc["records"]),
            "band_counts": doc["band_counts"], "basileia_coverage": doc["basileia_coverage"]}


def ch_add(ym: int, months: int) -> int:
    n = (ym // 100) * 12 + (ym % 100 - 1) + months
    return (n // 12) * 100 + n % 12 + 1


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """Step Functions task. ``{"force": true}`` rescores a base month already written."""
    ev = event if isinstance(event, dict) else {}
    ev = ev.get("input") if isinstance(ev.get("input"), dict) else ev   # the state machine wraps it
    return run(os.environ["ONCA_DIGESTS_BUCKET"], force=ev.get("force") is True)
