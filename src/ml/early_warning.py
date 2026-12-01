"""#397 M2: features, labels and leave-years-out evaluation for the lender early-warning model.

Input: the M1 panel (``cosif-panel-v2``: one row per CNPJ root and base month) and the M0
labels (``docs/2026-11-29-distress-labels-m0.json``). Everything here is local and offline.

- **Grid.** Quarter-end base months only (cooperatives are sampled quarterly; banks and
  non-banks are monthly, and their quarter ends are kept).
- **Target.** ``y = 1`` if the institution's distress event (intervention, liquidation, RAET)
  falls in the 12 months after the base month. Rows from the event month on are dropped (the
  institution is already under a regime), as are rows the register marks as being in
  liquidation, and base months whose 12-month window is not yet observed.
- **Features** are chart-invariant ratios and growth rates (see ``FEATURES``). The provision
  lines are left out: the 2025 chart publishes neither the same expense line nor the stock.
- **Validation** is rolling-origin by year: for test year T, the model trains on base months up
  to December of T-2 (whose 12-month outcome was known before T began) and scores T.

Nothing here names an institution in its output: metrics are aggregates.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

FEATURE_VERSION = "ew-features-v1"
HORIZON_MONTHS = 12
BASILEIA_MIN = 0.105
SEGMENTS = {"bulk:bancos": "bank", "bulk:sociedades": "nonbank", "individual:cooperativa": "coop"}
# Base-row taxonomies that mean "already under a regime": never a prediction target.
IN_REGIME = ("LIQUIDACAO", "INTERVENCAO", "RAET", "REGIME")
RATIOS = ("equity_assets", "credit_assets", "deposits_assets", "cash_assets")
GROWTH = ("assets", "credit", "deposits", "equity")
FEATURES = (
    "log_assets", *RATIOS, "equity_negative",
    *(f"g4_{g}" for g in GROWTH), *(f"g1_{g}" for g in GROWTH),
    "basileia", "basileia_below_min", "basileia_missing", "basileia_from_conglomerate",
    "npl_eh", "npl_h", "npl_missing",
    "seg_bank", "seg_nonbank", "seg_coop",
)
# Served model: no risk-level features (IF.data report 8 ends 2024-12; the 2025 rules replaced it),
# so every served row would otherwise carry npl_missing = 1, a value training saw only pre-2014.
SERVING_FEATURES = tuple(f for f in FEATURES if not f.startswith("npl_"))
LINE = {"assets": "ativo_total", "credit": "credito", "deposits": "depositos", "equity": "patrimonio_liquido"}


def ym_add(ym: int, months: int) -> int:
    n = (ym // 100) * 12 + (ym % 100 - 1) + months
    return (n // 12) * 100 + n % 12 + 1


def label_events(m0: dict[str, Any]) -> dict[str, list[int]]:
    """CNPJ root → sorted event months (YYYYMM) of the lender events with COSIF history."""
    out: dict[str, list[int]] = {}
    for e in m0["events"]:
        if e.get("lender") and e.get("cosif"):
            out.setdefault(e["cnpj8"], []).append(int(e["event_date"][:7].replace("-", "")))
    return {k: sorted(v) for k, v in out.items()}


def _safe_div(a: pd.Series, b: pd.Series) -> pd.Series:
    return a / b.where(b.abs() > 0)


def _log_growth(cur: pd.Series, prev: pd.Series) -> pd.Series:
    ok = (cur > 0) & (prev > 0)
    return np.log(cur.where(ok)) - np.log(prev.where(ok))


def features(panel: pd.DataFrame) -> pd.DataFrame:
    """Quarter-end rows with ``FEATURES``; keeps cnpj8, ym, segment."""
    q = panel[panel["ym"] % 100 % 3 == 0].copy()
    for k in ("basileia", "basileia_level", "npl_eh", "npl_h"):   # a v1 panel has no IF.data fields
        if k not in q:
            q[k] = None
    q[["basileia", "npl_eh", "npl_h"]] = q[["basileia", "npl_eh", "npl_h"]].astype(float)
    q["segment"] = q["source"].map(SEGMENTS)
    a = q["ativo_total"]
    q["log_assets"] = np.log(a.where(a > 0))
    q["equity_assets"] = _safe_div(q["patrimonio_liquido"], a)
    q["credit_assets"] = _safe_div(q["credito"], a)
    q["deposits_assets"] = _safe_div(q["depositos"], a)
    q["cash_assets"] = _safe_div(q["disponibilidades"], a)
    q["equity_negative"] = (q["patrimonio_liquido"] < 0).astype(float)
    keyed = q.set_index(["cnpj8", "ym"])
    for lag, tag in ((12, "g4"), (3, "g1")):
        prev_idx = list(zip(q["cnpj8"], q["ym"].map(lambda m: ym_add(int(m), -lag))))
        for g, col in LINE.items():
            prev = keyed[col].reindex(prev_idx).to_numpy()
            q[f"{tag}_{g}"] = _log_growth(q[col], pd.Series(prev, index=q.index))
    q["basileia_missing"] = q["basileia"].isna().astype(float)
    # Reported ratios run from -10 to 100 at tiny institutions: what matters is the distance to
    # the rule. 10.5% = the 8% minimum + the 2.5% conservation buffer (CMN Res. 4.193/4.783).
    q["basileia_below_min"] = (q["basileia"] < BASILEIA_MIN).astype(float).where(q["basileia"].notna())
    q["basileia"] = q["basileia"].clip(-1.0, 1.0)
    q["basileia_from_conglomerate"] = (q["basileia_level"] == "conglomerate").astype(float)
    q["npl_missing"] = q["npl_eh"].isna().astype(float)
    for s in ("bank", "nonbank", "coop"):
        q[f"seg_{s}"] = (q["segment"] == s).astype(float)
    return q[["cnpj8", "ym", "segment", "taxonomy", *FEATURES]].reset_index(drop=True)


def labelled(feat: pd.DataFrame, events: dict[str, list[int]], observed_to: int) -> pd.DataFrame:
    """Adds ``y`` and ``event_ym``; drops in-regime rows and unobserved horizons."""
    df = feat.copy()
    first = {c: v[0] for c, v in events.items()}
    df["first_event"] = df["cnpj8"].map(first)
    tax = df["taxonomy"].fillna("").str.upper()
    in_regime = tax.str.contains("|".join(IN_REGIME))
    after = df["first_event"].notna() & (df["ym"] >= df["first_event"].fillna(0))
    df = df[~in_regime & ~after & (df["ym"].map(lambda m: ym_add(int(m), HORIZON_MONTHS)) <= observed_to)].copy()
    ev = df["first_event"]
    end = df["ym"].map(lambda m: ym_add(int(m), HORIZON_MONTHS))
    df["y"] = (ev.notna() & (ev > df["ym"]) & (ev <= end)).astype(int)
    df["event_ym"] = ev.where(df["y"] == 1)
    return df.drop(columns=["first_event"]).reset_index(drop=True)


# ── models ─────────────────────────────────────────────────────────────────────

def _clip_bounds(x: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    # 0.1–99.9%: distress lives in the tails (negative equity, collapsing deposits); 1–99% flattened them
    return x.quantile(0.001), x.quantile(0.999)


class Logit:
    """Penalised logistic regression: median imputation (missing flags are features),
    0.1–99.9% winsorising and standardising on the training fold only."""
    name = "logistic_l2"

    def __init__(self, C: float = 0.05):
        self.C = C

    def fit(self, x: pd.DataFrame, y: np.ndarray) -> "Logit":
        from sklearn.linear_model import LogisticRegression
        self.lo, self.hi = _clip_bounds(x)
        self.med = x.median()
        z = self._prep(x, fit=True)
        self.m = LogisticRegression(C=self.C, max_iter=5000).fit(z, y)
        return self

    def _prep(self, x: pd.DataFrame, fit: bool = False) -> np.ndarray:
        z = x.clip(self.lo, self.hi, axis=1).fillna(self.med).fillna(0.0)
        if fit:
            self.mu, self.sd = z.mean(), z.std().replace(0, 1.0).fillna(1.0)
        return ((z - self.mu) / self.sd).to_numpy()

    def predict(self, x: pd.DataFrame) -> np.ndarray:
        return self.m.predict_proba(self._prep(x))[:, 1]

    def coefficients(self, names: Iterable[str]) -> dict[str, float]:
        return {n: round(float(c), 4) for n, c in zip(names, self.m.coef_[0])}


class GBM:
    """Histogram gradient boosting (scikit-learn's LightGBM-style learner; native NaNs).
    Shallow and strongly regularised: the positives number in the dozens."""
    name = "hist_gbm"

    def fit(self, x: pd.DataFrame, y: np.ndarray) -> "GBM":
        from sklearn.ensemble import HistGradientBoostingClassifier
        self.m = HistGradientBoostingClassifier(max_depth=3, max_iter=200, learning_rate=0.05,
                                                min_samples_leaf=200, l2_regularization=1.0,
                                                random_state=0)
        self.cols = [c for c in x.columns if x[c].notna().any()]   # e.g. Basileia before IF.data starts
        self.m.fit(x[self.cols].to_numpy(), y)
        return self

    def predict(self, x: pd.DataFrame) -> np.ndarray:
        return self.m.predict_proba(x[self.cols].to_numpy())[:, 1]


class Basileia:
    """Single-ratio baseline: lower Basileia = higher risk. Missing → the training median."""
    name = "baseline_basileia"

    def fit(self, x: pd.DataFrame, y: np.ndarray) -> "Basileia":
        med = x["basileia"].median()
        self.med = float(med) if pd.notna(med) else 0.0
        return self

    def predict(self, x: pd.DataFrame) -> np.ndarray:
        return -x["basileia"].fillna(self.med).clip(-1, 1).to_numpy()


class Leverage(Basileia):
    """Second single-ratio baseline, present for every row: equity / assets."""
    name = "baseline_equity_assets"

    def fit(self, x: pd.DataFrame, y: np.ndarray) -> "Leverage":
        self.med = float(x["equity_assets"].median())
        return self

    def predict(self, x: pd.DataFrame) -> np.ndarray:
        return -x["equity_assets"].fillna(self.med).clip(-1, 1).to_numpy()


def rolling_origin(df: pd.DataFrame, make, test_years: Iterable[int],
                   cols: Iterable[str] = FEATURES) -> pd.DataFrame:
    """Out-of-time predictions: train on base months ≤ Dec T-2, score year T."""
    cols = list(cols)
    out = []
    for t in test_years:
        tr = df[df["ym"] <= (t - 2) * 100 + 12]
        te = df[(df["ym"] // 100) == t]
        if te.empty or tr["y"].sum() == 0:
            continue
        m = make().fit(tr[cols], tr["y"].to_numpy())
        out.append(te[["cnpj8", "ym", "segment", "y", "event_ym"]].assign(score=m.predict(te[cols]), test_year=t))
    return pd.concat(out, ignore_index=True)


# ── metrics ────────────────────────────────────────────────────────────────────

def pr_auc(y: np.ndarray, s: np.ndarray) -> float:
    from sklearn.metrics import average_precision_score
    return float(average_precision_score(y, s)) if y.sum() else float("nan")


def top_share_flags(pred: pd.DataFrame, share: float = 0.05) -> pd.Series:
    """True for rows in the top ``share`` of scores within their base month (as served)."""
    r = pred.groupby("ym")["score"].rank(ascending=False, method="max")   # ties rank low: no credit for a constant score
    n = pred.groupby("ym")["score"].transform("size")
    return r <= np.ceil(share * n)


def recall_top(pred: pd.DataFrame, share: float = 0.05) -> float:
    pos = pred["y"] == 1
    return float(top_share_flags(pred, share)[pos].mean()) if pos.any() else float("nan")


def event_recall_top(pred: pd.DataFrame, share: float = 0.05) -> float:
    """Share of events flagged (top ``share`` of their quarter) in at least one of the base
    quarters of their 12-month window."""
    p = pred.assign(top=top_share_flags(pred, share))
    ev = p[p["y"] == 1].groupby(["cnpj8", "event_ym"])["top"].any()
    return float(ev.mean()) if len(ev) else float("nan")


def metrics(pred: pd.DataFrame) -> dict[str, float]:
    y, s = pred["y"].to_numpy(), pred["score"].to_numpy()
    base = float(y.mean())
    ap = pr_auc(y, s)
    return {"rows": int(len(y)), "positive_rows": int(y.sum()),
            "events": int(pred[pred["y"] == 1].groupby(["cnpj8", "event_ym"]).ngroups),
            "base_rate": round(base, 6), "pr_auc": round(ap, 4),
            "pr_auc_lift": round(ap / base, 2) if base else None,
            "recall_top5_rows": round(recall_top(pred), 4),
            "recall_top5_events": round(event_recall_top(pred), 4)}


def bootstrap_ci(pred: pd.DataFrame, n: int = 1000, seed: int = 0) -> dict[str, list[float]]:
    """95% CIs, resampling institutions (all their rows together, stratified by whether the
    institution has an event), so correlated quarters of one institution never count as
    independent evidence. The top-5% flags are those of the real cross-section (as served);
    only the sample of institutions varies."""
    from sklearn.metrics import average_precision_score
    rng = np.random.default_rng(seed)
    p = pred.reset_index(drop=True)
    y, s = p["y"].to_numpy(), p["score"].to_numpy()
    top = top_share_flags(p).to_numpy()
    codes, inst = np.unique(p["cnpj8"].to_numpy(), return_inverse=True)
    order = np.argsort(inst, kind="stable")
    starts = np.searchsorted(inst[order], np.arange(len(codes)))
    ends = np.append(starts[1:], len(order))
    has = np.zeros(len(codes), bool)
    np.logical_or.at(has, inst, y == 1)
    # per institution: events and whether each was flagged in any of its window's quarters
    ev = p[p["y"] == 1].assign(top=top[p["y"].to_numpy() == 1]).groupby(["cnpj8", "event_ym"])["top"].any()
    ev_by = {}
    for (c, _), f in ev.items():
        ev_by.setdefault(c, []).append(bool(f))
    pos, neg = np.flatnonzero(has), np.flatnonzero(~has)
    vals: dict[str, list[float]] = {"pr_auc": [], "pr_auc_lift": [], "recall_top5_rows": [], "recall_top5_events": []}
    for _ in range(n):
        pick = np.concatenate([rng.choice(pos, len(pos)), rng.choice(neg, len(neg))])
        idx = np.concatenate([order[starts[k]:ends[k]] for k in pick])
        yb, sb = y[idx], s[idx]
        base = yb.mean()
        ap = average_precision_score(yb, sb)
        vals["pr_auc"].append(ap)
        vals["pr_auc_lift"].append(ap / base)
        vals["recall_top5_rows"].append(top[idx][yb == 1].mean())
        flags = [f for k in pick if codes[k] in ev_by for f in ev_by[codes[k]]]
        vals["recall_top5_events"].append(float(np.mean(flags)))
    return {k: [round(float(np.percentile(v, 2.5)), 4), round(float(np.percentile(v, 97.5)), 4)]
            for k, v in vals.items() if v}


def calibration(pred: pd.DataFrame, bins: int = 10) -> list[dict[str, float]]:
    """Reliability table on quantile bins of the score (top bins split finer)."""
    p = pred.sort_values("score")
    edges = np.unique(np.quantile(p["score"], [0, .5, .8, .9, .95, .98, .99, .995, 1.0][: bins]))
    p["bin"] = np.clip(np.searchsorted(edges, p["score"], side="right") - 1, 0, len(edges) - 2)
    out = []
    for b, g in p.groupby("bin"):
        out.append({"n": int(len(g)), "mean_score": round(float(g["score"].mean()), 6),
                    "observed_rate": round(float(g["y"].mean()), 6), "positives": int(g["y"].sum())})
    return out


def load(panel_path: Path, m0_path: Path) -> tuple[pd.DataFrame, dict[str, list[int]]]:
    panel = pd.read_parquet(panel_path)
    return panel, label_events(json.loads(m0_path.read_text(encoding="utf-8")))
