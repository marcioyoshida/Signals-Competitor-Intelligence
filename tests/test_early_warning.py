"""#397 M2: early-warning features, labels, out-of-time split and the IF.data prudential join."""
from __future__ import annotations

import numpy as np
import pandas as pd

from src.ingest import ifdata_history as ih
from src.ml import early_warning as ew


def _panel(cnpj="11111111", months=(201912, 202003, 202006, 202009, 202012, 202103), source="bulk:bancos",
           tax="BANCO MULTIPLO", **over):
    rows = []
    for i, m in enumerate(months):
        r = {"cnpj8": cnpj, "ym": m, "source": source, "taxonomy": tax, "chart": "cosif8",
             "ativo_total": 1000.0 * (1 + i), "credito": 500.0, "depositos": 600.0,
             "patrimonio_liquido": 100.0, "disponibilidades": 10.0,
             "basileia": 0.15, "basileia_level": "own", "npl_eh": 0.03, "npl_h": 0.01}
        r.update(over.get(m, {}))
        rows.append(r)
    return pd.DataFrame(rows)


def test_ym_add_crosses_years():
    assert ew.ym_add(202011, 3) == 202102 and ew.ym_add(202101, -1) == 202012 and ew.ym_add(202012, 12) == 202112


def test_features_growth_uses_the_same_institution_lagged_quarter():
    f = ew.features(_panel()).set_index("ym")
    assert np.isclose(f.loc[202003, "g1_assets"], np.log(2000 / 1000))
    assert np.isclose(f.loc[202012, "g4_assets"], np.log(5000 / 1000))
    assert np.isnan(f.loc[201912, "g1_assets"])          # no earlier quarter
    assert f.loc[202003, "equity_assets"] == 100 / 2000 and f.loc[202003, "seg_bank"] == 1.0


def test_label_window_drops_post_event_and_unobserved_rows():
    f = ew.features(_panel())
    df = ew.labelled(f, {"11111111": [202011]}, observed_to=202606).set_index("ym")
    # event 2020-11: base months 2019-12 .. 2020-09 have it within 12 months
    assert df["y"].to_dict() == {201912: 1, 202003: 1, 202006: 1, 202009: 1}
    assert 202012 not in df.index                         # already under the regime
    late = ew.labelled(f, {}, observed_to=202012)
    assert late["ym"].max() == 201912                     # 2020-03 + 12 m is not observed yet
    assert ew.labelled(f, {"11111111": [202204]}, observed_to=202606).set_index("ym")["y"].to_dict()[202006] == 0


def test_rows_in_liquidation_are_never_targets():
    p = _panel(tax="IF EM LIQUIDACAO EXTRAJUDICIAL")
    assert ew.labelled(ew.features(p), {}, observed_to=202606).empty


def test_rolling_origin_never_trains_on_unresolved_labels():
    seen = {}

    class Spy(ew.Basileia):
        def fit(self, x, y):
            seen.setdefault("n", []).append(len(x))
            return super().fit(x, y)

    rng = np.random.default_rng(0)
    rows = []
    for c in range(30):
        for y in range(2012, 2017):
            for q in (3, 6, 9, 12):
                rows.append({"cnpj8": f"{c:08d}", "ym": y * 100 + q, "segment": "bank", "y": int(rng.random() < .1),
                             "event_ym": None, **{k: rng.random() for k in ew.FEATURES}})
    df = pd.DataFrame(rows)
    pred = ew.rolling_origin(df, Spy, [2015, 2016])
    assert seen["n"] == [30 * 4 * 2, 30 * 4 * 3]           # 2012–13 for 2015; 2012–14 for 2016
    assert set(pred["test_year"]) == {2015, 2016} and (pred["ym"] // 100 == pred["test_year"]).all()


def test_event_recall_counts_an_event_once():
    # ranked within each base month: "a" tops 2020-03 but not 2020-06
    pred = pd.DataFrame({"cnpj8": ["a", "a", "b", "c", "b", "c"], "ym": [202003, 202006, 202003, 202003, 202006, 202006],
                         "y": [1, 1, 0, 0, 0, 0], "event_ym": [202011, 202011, None, None, None, None],
                         "score": [.9, .1, .2, .3, .5, .6]})
    assert ew.event_recall_top(pred, share=0.34) == 1.0 and ew.recall_top(pred, share=0.34) == 0.5


def test_risk_levels_and_basileia_parse():
    rows = [{"CodInst": "11111111", "NomeColuna": lv, "Saldo": v} for lv, v in
            (("AA", None), ("A", 70.0), ("E", 5.0), ("H", 5.0), ("Total Geral", 100.0))]
    assert ih.risk_levels(rows) == {"11111111": {"npl_eh": 0.1, "npl_h": 0.05}}
    bas = ih.basileia([{"CodInst": "C0080075", "NomeColuna": "Índice de Basileia \n(m) = (e) / (i)", "Saldo": 0.16},
                       {"CodInst": "C0080075", "NomeColuna": "Índice de Imobilização \n(o)", "Saldo": 0.3}])
    assert bas == {"C0080075": 0.16}


def test_attach_prefers_own_value_then_the_conglomerate():
    cad = [{"CodInst": "11111111", "CodConglomeradoPrudencial": "C0080075", "CodConglomeradoFinanceiro": "C0010069"},
           {"CodInst": "22222222", "CodConglomeradoPrudencial": None, "CodConglomeradoFinanceiro": None}]
    got = ih.attach(["11111111", "22222222", "33333333"], cad,
                    {"C0080075": 0.16, "22222222": 0.2}, {"C0010069": {"npl_eh": 0.04, "npl_h": 0.01}})
    assert got["11111111"]["basileia"] == 0.16 and got["11111111"]["basileia_level"] == "conglomerate"
    assert got["11111111"]["npl_eh"] == 0.04 and got["11111111"]["npl_level"] == "conglomerate"
    assert got["22222222"]["basileia_level"] == "own" and got["22222222"]["npl_eh"] is None
    assert all(v is None for v in got["33333333"].values())
