"""#397 M3: serve the lender early-warning model in the plain Lambda bundle (stdlib only).

Training (``src/ml/early_warning.py``, scikit-learn/pandas) runs locally. ``export_model`` (in
``scripts/promote_early_warning.py``) turns the fitted gradient-boosting model into JSON: the trees
(threshold, NaN direction, children, leaf value, plus each node's count-weighted expected value
for the driver attribution), the baseline raw score and an isotonic calibration table. This
module rebuilds the features from the same COSIF/IF.data rows and evaluates the trees without
numpy or scikit-learn. ``tests/test_ew_serve.py`` pins both against the training code.

Drivers are path attributions (Saabas): along each tree's decision path, the change in the
node's expected value is credited to the feature split on. They are summed over trees, grouped
(``DRIVER_GROUPS``) and the three largest positive contributions are reported. They explain the
model's score; they make no statement about the institution.
"""
from __future__ import annotations

import bisect
import math
from typing import Any, Iterable, Mapping

FEATURE_VERSION = "ew-features-v1"
BASILEIA_MIN = 0.105
GROWTH_LINES = {"assets": "ativo_total", "credit": "credito", "deposits": "depositos",
                "equity": "patrimonio_liquido"}
SEGMENTS = {"bulk:bancos": "bank", "bulk:sociedades": "nonbank", "individual:cooperativa": "coop"}
IN_REGIME = ("LIQUIDACAO", "INTERVENCAO", "RAET", "REGIME")
# Bands on the cross-sectional rank of the base month, as evaluated in M2 (top 5%).
BANDS = (("elevated", 0.05), ("watch", 0.15))
DRIVER_GROUPS = {
    "log_assets": "size", "equity_assets": "capital (equity/assets)",
    "equity_negative": "capital (equity/assets)", "credit_assets": "balance-sheet mix",
    "deposits_assets": "balance-sheet mix", "cash_assets": "liquidity (cash/assets)",
    "basileia": "Basileia ratio", "basileia_below_min": "Basileia ratio",
    "basileia_missing": "Basileia ratio", "basileia_from_conglomerate": "Basileia ratio",
    "seg_bank": "segment", "seg_nonbank": "segment", "seg_coop": "segment",
}
# A segment prior says nothing about the institution itself: it moves the score but is not reported.
NOT_DRIVERS = frozenset({"segment"})
for _h, _w in (("g4", "1-year"), ("g1", "1-quarter")):
    for _g in GROWTH_LINES:
        DRIVER_GROUPS[f"{_h}_{_g}"] = f"{_w} change in {_g}"


def _v(v: Any) -> float | None:
    """None for a missing value, whether it arrives as None or NaN."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def _ratio(a: float | None, b: float | None) -> float:
    if a is None or b is None or b == 0:
        return math.nan
    return a / b


def _log_growth(cur: float | None, prev: float | None) -> float:
    if cur is None or prev is None or not (cur > 0 and prev > 0):
        return math.nan
    return math.log(cur) - math.log(prev)


_NUMERIC = frozenset({"ativo_total", "patrimonio_liquido", "credito", "depositos", "disponibilidades",
                      "basileia", "npl_eh", "npl_h"})


def feature_row(row: Mapping[str, Any], prev_q: Mapping[str, Any] | None,
                prev_y: Mapping[str, Any] | None) -> dict[str, float]:
    """One institution-quarter's features, as ``early_warning.features`` computes them.
    ``row`` is a panel row (with ``basileia``/``basileia_level`` attached); the two others are the
    same institution 3 and 12 months earlier, or None."""
    row = {k: (_v(v) if k in _NUMERIC else v) for k, v in row.items()}
    prev_q = {k: _v(v) for k, v in (prev_q or {}).items() if k in _NUMERIC}
    prev_y = {k: _v(v) for k, v in (prev_y or {}).items() if k in _NUMERIC}
    a = row.get("ativo_total")
    pl = row.get("patrimonio_liquido")
    f: dict[str, float] = {
        "log_assets": math.log(a) if a is not None and a > 0 else math.nan,
        "equity_assets": _ratio(pl, a), "credit_assets": _ratio(row.get("credito"), a),
        "deposits_assets": _ratio(row.get("depositos"), a),
        "cash_assets": _ratio(row.get("disponibilidades"), a),
        "equity_negative": 1.0 if pl is not None and pl < 0 else 0.0,
    }
    for tag, prev in (("g4", prev_y), ("g1", prev_q)):
        for g, col in GROWTH_LINES.items():
            f[f"{tag}_{g}"] = _log_growth(row.get(col), (prev or {}).get(col))
    b = row.get("basileia")
    f["basileia"] = math.nan if b is None else max(-1.0, min(1.0, float(b)))
    f["basileia_below_min"] = math.nan if b is None else float(b < BASILEIA_MIN)
    f["basileia_missing"] = float(b is None)
    f["basileia_from_conglomerate"] = float(row.get("basileia_level") == "conglomerate")
    f["npl_eh"] = math.nan if row.get("npl_eh") is None else float(row["npl_eh"])
    f["npl_h"] = math.nan if row.get("npl_h") is None else float(row["npl_h"])
    f["npl_missing"] = float(row.get("npl_eh") is None)
    seg = SEGMENTS.get(str(row.get("source")))
    for s in ("bank", "nonbank", "coop"):
        f[f"seg_{s}"] = float(seg == s)
    return f


def in_regime(row: Mapping[str, Any]) -> bool:
    tax = str(row.get("taxonomy") or "").upper()
    return any(k in tax for k in IN_REGIME)


class Model:
    """The exported model: ``{"features", "baseline", "trees", "calibration", ...}``."""

    def __init__(self, doc: Mapping[str, Any]):
        self.doc = doc
        self.features: list[str] = list(doc["features"])
        self.baseline = float(doc["baseline"])
        self.trees = doc["trees"]
        cal = doc.get("calibration") or {}
        self.cal_x, self.cal_y = list(cal.get("x") or []), list(cal.get("y") or [])
        self.version = doc.get("model_version")

    def _walk(self, tree: Mapping[str, list], x: list[float], contrib: list[float] | None) -> float:
        n = 0
        while not tree["leaf"][n]:
            i = tree["feature"][n]
            v = x[i]
            left = tree["missing_left"][n] if math.isnan(v) else v <= tree["threshold"][n]
            nxt = tree["left"][n] if left else tree["right"][n]
            if contrib is not None:
                contrib[i] += tree["expected"][nxt] - tree["expected"][n]
            n = nxt
        return tree["value"][n]

    def vector(self, feats: Mapping[str, float]) -> list[float]:
        return [float(feats.get(k, math.nan)) for k in self.features]

    def raw(self, x: list[float]) -> float:
        return self.baseline + sum(self._walk(t, x, None) for t in self.trees)

    def probability(self, x: list[float]) -> float:
        """The model's own probability (sigmoid of the raw score), before calibration."""
        return 1.0 / (1.0 + math.exp(-self.raw(x)))

    def calibrated(self, p: float) -> float:
        """Isotonic map (piecewise linear between the fitted points, flat outside)."""
        if not self.cal_x:
            return p
        if p <= self.cal_x[0]:
            return self.cal_y[0]
        if p >= self.cal_x[-1]:
            return self.cal_y[-1]
        j = bisect.bisect_right(self.cal_x, p)
        x0, x1, y0, y1 = self.cal_x[j - 1], self.cal_x[j], self.cal_y[j - 1], self.cal_y[j]
        return y0 if x1 == x0 else y0 + (y1 - y0) * (p - x0) / (x1 - x0)

    def contributions(self, x: list[float]) -> dict[str, float]:
        c = [0.0] * len(self.features)
        for t in self.trees:
            self._walk(t, x, c)
        return dict(zip(self.features, c))

    def drivers(self, x: list[float], k: int = 3) -> list[dict[str, Any]]:
        """The ``k`` feature groups that raise this score most (positive contributions only)."""
        by: dict[str, float] = {}
        for f, v in self.contributions(x).items():
            g = DRIVER_GROUPS.get(f, f)
            by[g] = by.get(g, 0.0) + v
        top = sorted(((g, v) for g, v in by.items() if v > 0 and g not in NOT_DRIVERS), key=lambda t: -t[1])[:k]
        return [{"driver": g, "contribution": round(v, 4)} for g, v in top]


def band(rank_share: float) -> str:
    for name, cut in BANDS:
        if rank_share <= cut:
            return name
    return "baseline"


def score_cross_section(model: Model, rows: Mapping[str, Mapping[str, Any]],
                        prev_q: Mapping[str, Mapping[str, Any]], prev_y: Mapping[str, Mapping[str, Any]],
                        ) -> dict[str, dict[str, Any]]:
    """Scores every institution of the base month (the band is a rank within this cross-section,
    as evaluated). Institutions already under a regime are left out."""
    scored = {}
    for c, r in rows.items():
        if in_regime(r):
            continue
        x = model.vector(feature_row(r, prev_q.get(c), prev_y.get(c)))
        p = model.probability(x)
        scored[c] = {"x": x, "p": p}
    order = sorted(scored, key=lambda c: -scored[c]["p"])
    n = len(order)
    out = {}
    for i, c in enumerate(order):
        # ties rank low (as in M2): the share is the last position among equal scores
        j = i
        while j + 1 < n and scored[order[j + 1]]["p"] == scored[c]["p"]:
            j += 1
        share = (j + 1) / n
        s = scored[c]
        out[c] = {"probability_12m": round(model.calibrated(s["p"]), 5), "model_score": round(s["p"], 6),
                  "rank_share": round(share, 4), "band": band(share), "drivers": model.drivers(s["x"])}
    return out


def tree_from_sklearn(nodes: Iterable[Mapping[str, Any]]) -> dict[str, list]:
    """One scikit-learn HistGradientBoosting predictor (its ``nodes`` records) as plain lists,
    with each node's count-weighted expected leaf value for the attributions."""
    nodes = list(nodes)
    n = len(nodes)
    t: dict[str, list] = {"feature": [int(r["feature_idx"]) for r in nodes],
                          "threshold": [float(r["num_threshold"]) for r in nodes],
                          "missing_left": [bool(r["missing_go_to_left"]) for r in nodes],
                          "left": [int(r["left"]) for r in nodes], "right": [int(r["right"]) for r in nodes],
                          "leaf": [bool(r["is_leaf"]) for r in nodes],
                          "value": [float(r["value"]) for r in nodes]}
    if any(bool(r["is_categorical"]) for r in nodes):
        raise ValueError("categorical splits are not supported by the stdlib evaluator")
    count = [float(r["count"]) for r in nodes]
    exp = [0.0] * n

    def fill(i: int) -> tuple[float, float]:
        if t["leaf"][i]:
            exp[i] = t["value"][i]
            return t["value"][i] * count[i], count[i]
        sl, cl = fill(t["left"][i])
        sr, cr = fill(t["right"][i])
        exp[i] = (sl + sr) / (cl + cr) if cl + cr else 0.0
        return sl + sr, cl + cr

    fill(0)
    t["expected"] = [round(v, 12) for v in exp]
    return t
