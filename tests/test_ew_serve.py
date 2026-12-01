"""#397 M3: the stdlib serving path must reproduce the training features and model exactly."""
from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pandas as pd

from src.ml import early_warning as ew
from src.ml import ew_job, ew_serve


def _panel(n=40, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for c in range(n):
        src = ("bulk:bancos", "bulk:sociedades", "individual:cooperativa")[c % 3]
        for ym in (202003, 202006, 202009, 202012, 202103):
            a = float(rng.lognormal(8, 1)) if rng.random() > .05 else None
            rows.append({"cnpj8": f"{c:08d}", "ym": ym, "source": src, "taxonomy": "X", "chart": "cosif8",
                         "ativo_total": a, "credito": float(rng.lognormal(7, 1)),
                         "depositos": None if rng.random() < .1 else float(rng.lognormal(7, 1)),
                         "patrimonio_liquido": float(rng.normal(500, 400)), "disponibilidades": float(rng.lognormal(4, 1)),
                         "basileia": None if rng.random() < .3 else float(rng.normal(.15, .5)),
                         "basileia_level": rng.choice(["own", "conglomerate", None]),
                         "npl_eh": None if rng.random() < .5 else float(rng.random() * .2), "npl_h": .01})
    return pd.DataFrame(rows)


def _same(a, b):
    return (math.isnan(a) and math.isnan(b)) or abs(a - b) < 1e-12


def test_feature_row_matches_the_training_features():
    p = _panel()
    f = ew.features(p).set_index(["cnpj8", "ym"])
    rows = {(r["cnpj8"], r["ym"]): r for r in p.to_dict("records")}
    for r in p[p["ym"] == 202103].to_dict("records"):
        got = ew_serve.feature_row(r, rows.get((r["cnpj8"], 202012)), rows.get((r["cnpj8"], 202003)))
        want = f.loc[(r["cnpj8"], 202103)]
        for k in ew.FEATURES:
            assert _same(got[k], float(want[k])), (k, got[k], want[k])


def test_exported_trees_reproduce_sklearn_and_attributions_add_up():
    rng = np.random.default_rng(1)
    X = pd.DataFrame(rng.normal(size=(3000, 4)), columns=list("abcd"))
    X.loc[X.index % 9 == 0, "b"] = np.nan
    y = ((X["a"] + X["b"].fillna(2) + rng.normal(size=3000)) > 2.5).astype(int).to_numpy()
    m = ew.GBM().fit(X, y)
    doc = {"model_version": "t", "features": m.cols, "baseline": float(m.m._baseline_prediction.ravel()[0]),
           "trees": [ew_serve.tree_from_sklearn(p.nodes) for it in m.m._predictors for p in it]}
    s = ew_serve.Model(doc)
    want = m.predict(X)
    for i in range(0, 3000, 37):
        x = [float(v) for v in X.iloc[i]]
        assert abs(s.probability(x) - want[i]) < 1e-12
        # Saabas: baseline + root expectations + contributions == raw score
        root = sum(t["expected"][0] for t in doc["trees"])
        assert abs(doc["baseline"] + root + sum(s.contributions(x).values()) - s.raw(x)) < 1e-9


def test_calibration_is_piecewise_linear_and_clipped():
    s = ew_serve.Model({"features": [], "baseline": 0, "trees": [], "calibration": {"x": [.1, .3], "y": [.0, .2]}})
    assert s.calibrated(.0) == 0 and s.calibrated(.9) == .2 and abs(s.calibrated(.2) - .1) < 1e-12


def _stub_model(weight_on="equity_assets"):
    # one stump: low equity/assets → higher score
    tree = {"feature": [0, 0, 0], "threshold": [0.05, 0, 0], "missing_left": [False, False, False],
            "left": [1, 0, 0], "right": [2, 0, 0], "leaf": [False, True, True], "value": [0, 2.0, -1.0],
            "expected": [0.0, 2.0, -1.0]}
    return ew_serve.Model({"model_version": "ew-test", "features": [weight_on], "baseline": -3.0, "trees": [tree]})


def test_cross_section_bands_ties_and_regime_rows():
    rows = {f"{i:08d}": {"cnpj8": f"{i:08d}", "source": "bulk:bancos", "taxonomy": "BANCO",
                         "ativo_total": 100.0, "patrimonio_liquido": 1.0 if i < 1 else 20.0} for i in range(40)}
    rows["00000039"]["taxonomy"] = "IF EM LIQUIDACAO EXTRAJUDICIAL"
    out = ew_serve.score_cross_section(_stub_model(), rows, {}, {})
    assert "00000039" not in out and len(out) == 39
    assert out["00000000"]["band"] == "elevated" and out["00000000"]["rank_share"] == round(1 / 39, 4)
    assert out["00000005"]["band"] == "baseline" and out["00000005"]["rank_share"] == 1.0   # 38 tied: rank low
    assert out["00000000"]["drivers"] == [{"driver": "capital (equity/assets)", "contribution": 2.0}]


def test_build_writes_tracked_entities_only_with_versions():
    cur = {c: {"cnpj8": c, "ym": 202606, "source": "bulk:bancos", "taxonomy": "BANCO", "name": f"BCO {c}",
               "ativo_total": 100.0, "patrimonio_liquido": 3.0 if c == "11111111" else 30.0}
           for c in ("11111111", "22222222", "33333333")}
    bas = [{"CodInst": "11111111", "NomeColuna": "Índice de Basileia \n(n) = (e) / (j)", "Saldo": 0.09}]
    doc = ew_job.build(_stub_model(), 202606, bas, [], cur, {}, {}, {"11111111": "banco_x", "99999999": "gone"},
                       now=dt.datetime(2026, 11, 29, tzinfo=dt.timezone.utc))
    assert set(doc["records"]) == {"banco_x"} and doc["scored_institutions"] == 3
    assert doc["model_version"] == "ew-test" and doc["feature_version"] == ew_serve.FEATURE_VERSION
    # top of 3: rank share 1/3, outside the top 15%
    assert doc["records"]["banco_x"]["rank_share"] == round(1 / 3, 4) and doc["records"]["banco_x"]["band"] == "baseline"
    assert doc["basileia_coverage"] == round(1 / 3, 4)


def test_segment_prior_is_never_reported_as_a_driver():
    tree = {"feature": [0, 0, 0], "threshold": [0.5, 0, 0], "missing_left": [False, False, False],
            "left": [1, 0, 0], "right": [2, 0, 0], "leaf": [False, True, True], "value": [0, -1.0, 2.0],
            "expected": [0.0, -1.0, 2.0]}
    m = ew_serve.Model({"features": ["seg_bank"], "baseline": 0.0, "trees": [tree]})
    assert m.contributions([1.0]) == {"seg_bank": 2.0} and m.drivers([1.0]) == []


def test_quarter_ends_and_month_arithmetic():
    assert ew_job._quarter_ends(dt.date(2026, 11, 29), back=3) == [202609, 202606, 202603]
    assert ew_job._quarter_ends(dt.date(2027, 1, 5), back=2) == [202612, 202609]
    assert ew_job.ch_add(202606, -12) == 202506 and ew_job.ch_add(202603, -3) == 202512
    assert ew_serve.FEATURE_VERSION == ew.FEATURE_VERSION and ew_serve.BASILEIA_MIN == ew.BASILEIA_MIN


def test_base_month_skips_an_unpublished_quarter_that_ifdata_answers_with_500(monkeypatch):
    import pytest

    class R:
        def __init__(self, code, rows=()):
            self.status_code, self._rows = code, list(rows)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(self.status_code)

        def json(self):
            return {"value": self._rows}

    answers = {202609: R(500), 202606: R(200, [{"x": 1}])}
    monkeypatch.setattr(ew_job, "_bulk_ok", lambda ym: ym in answers)
    monkeypatch.setattr(ew_job, "_get", lambda url, **k: next(v for ym, v in answers.items() if f"={ym}&" in url))
    assert ew_job.base_month(dt.date(2026, 11, 30)) == (202606, [{"x": 1}])
    answers[202606] = R(503)                       # IF.data itself down: fail loudly, never silently skip
    with pytest.raises(RuntimeError, match="IF.data unavailable"):
        ew_job.base_month(dt.date(2026, 11, 30))
