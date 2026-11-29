"""#397 M0: historical distress labels from the BCB resolution-regime register."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from src.ingest import distress_labels as dl

ROOT = Path(__file__).resolve().parents[1]


def _detail(i, name, cnpj, tipo, start, seg="Banco Múltiplo", **kw):
    return {"identificador": i, "Nome": name, "Cnpj": cnpj, "Segmento": seg, "Situacao": "Encerrado",
            "TipoRegime": tipo, "DataInicio": f"{start}T03:00:00Z", "DataEncerramento": None,
            "Paragrafo1": f"<p>Decretada por meio do <a href='https://www.bcb.gov.br/x?numero={i}'>"
                          f"Ato do Presidente Nº {i}, de 01/01/2012</a>.</p>",
            "Paragrafo2": "<table><tr><td>***.986.***-22</td><td>FULANO DE TAL</td></tr></table>",
            "Responsavel": "LIQUIDANTE FULANO", "Emails": "x@y.z", **kw}


def test_label_row_keeps_no_people():
    r = dl.label_row(_detail(2120, "BANCO BVA S.A.", "32254138000103", "Intervenção", "2012-10-19"))
    assert set(r) == set(dl.LABEL_FIELDS)
    blob = json.dumps(r, ensure_ascii=False)
    assert "FULANO" not in blob and "***" not in blob and "x@y.z" not in blob
    assert r["act"] == "Ato do Presidente Nº 2120, de 01/01/2012" and r["kind"] == "intervencao"


def test_registry_exits_and_mergers_are_never_positives():
    # distress/registry_exits.json rows: no regime type, no cause; the ones seen were mergers (#361)
    exit_row = {"cnpj": "11414839", "name": "COOPERATIVA ACREDICOOP", "entity_type": "Cooperativa de Crédito",
                "registry": "SedesSociedades", "date": "2026-11-28"}
    merger = {"cnpj": "12345678", "name": "BANCO X", "kind": None, "tipo": "Incorporação", "start": "2020-01-01"}
    voluntary = {"cnpj": "12345679", "name": "Y DTVM", "kind": None, "tipo": "Liquidação Ordinária", "start": "2020-01-01"}
    assert not any(dl.is_positive(r) for r in (exit_row, merger, voluntary))
    assert dl.events([exit_row, merger, voluntary]) == []


def test_intervention_then_liquidation_is_one_event():
    rows = [dl.label_row(_detail(2120, "BANCO BVA S.A.", "32254138000103", "Intervenção", "2012-10-19")),
            dl.label_row(_detail(2200, "BANCO BVA S.A.", "32254138000103", "Liquidação Extrajudicial", "2013-06-19")),
            dl.label_row(_detail(9, "BANCO BVA S.A.", "32254138000103", "Liquidação Extrajudicial", "2019-01-01"))]
    evs = dl.events(rows)
    assert [e["event_date"] for e in evs] == ["2012-10-19", "2019-01-01"]      # > 24 months apart: new event
    assert [l["kind"] for l in evs[0]["chain"]] == ["intervencao", "liquidacao_extrajudicial"]
    assert evs[0]["chain"][0]["source"].endswith("identificador=2120")


def test_group_episodes_same_day_and_same_name_root():
    evs = [{"cnpj8": "1", "name": "BANCO RURAL S.A.", "event_date": "2013-08-02"},
           {"cnpj8": "2", "name": "BANCO SIMPLES S.A.", "event_date": "2013-08-02"},
           {"cnpj8": "3", "name": "BANCO MASTER S/A", "event_date": "2025-11-18"},
           {"cnpj8": "4", "name": "BANCO MASTER MÚLTIPLO S.A.", "event_date": "2026-03-17"},
           {"cnpj8": "5", "name": "BANCO PLENO S.A.", "event_date": "2026-02-18"}]
    eps = dl.episodes(evs)
    assert [e["members"] for e in eps] == [["1", "2"], ["3", "4"], ["5"]]
    assert dl.name_root("BANCO MASTER DE INVESTIMENTO S.A.") == "master"


def _zip(text: str) -> io.BytesIO:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("201012BANCOS.CSV", text.encode("latin-1"))
    b.seek(0)
    return b


def test_cosif_cnpjs_reads_both_layouts():
    new = ("Balancete\nData\nFonte\n#DATA_BASE;DOCUMENTO;CNPJ;AGENCIA;NOME_INSTITUICAO;COD_CONGL\n"
           "201012;4010;32254138;;BCO BVA;\n201012;4010;00000000;;BCO DO BRASIL;\n")
    old = "Balancete\nDATA;CNPJ;NOME INSTITUICAO;ATRIBUTO\n200906;62136254;BCO CRUZEIRO;x\n"
    assert dl.cosif_cnpjs(_zip(new)) == {"32254138", "00000000"}
    assert dl.cosif_cnpjs(_zip(old)) == {"62136254"}


def test_attach_cosif_window_is_the_12_months_before():
    evs = [{"cnpj8": "32254138", "segment": "Banco Múltiplo", "event_date": "2012-10-19"}]
    pres = {201112: {"B": {"32254138"}}, 201206: {"S": {"32254138"}}, 201212: {"B": {"32254138"}}}
    e = dl.attach_cosif(evs, pres)[0]
    assert e["cosif_snapshots"] == [201112, 201206] and e["cosif"] == ["B", "S"]   # 2012-12 is after
    assert e["credit"] and e["bank"]


def test_cosif_url_switches_name_after_2022_11():
    assert dl.cosif_url(202211).endswith("/Bancos/202211BANCOS.ZIP")
    assert dl.cosif_url(202212).endswith("/Bancos/202212BANCOS.csv.zip")
    assert dl.cosif_url(201012, "Sociedades").endswith("/Sociedades/201012SOCIEDADES.ZIP")


def test_committed_m0_table_is_consistent():
    doc = json.loads((ROOT / "docs" / "2026-11-29-distress-labels-m0.json").read_text(encoding="utf-8"))
    evs = doc["events"]
    assert doc["counts"] == dl.count(evs)
    assert all(e["event_date"] >= doc["since"] and e["chain"][0]["act"] and e["chain"][0]["source"] for e in evs)
    assert all(l["kind"] in dl.POSITIVE_KINDS for e in evs for l in e["chain"])
    blob = json.dumps(doc, ensure_ascii=False)
    assert "***" not in blob and "respons" not in blob.lower()                 # no people in a public repo
