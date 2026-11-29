"""ADR 022 Tier B — monthly COSIF balancete trajectory (offline, fixture-based)."""
import io
import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.ingest import bcb_balancete as bal

_CSV = (
    "Balancete\nData\nFonte\n"
    "#DATA_BASE;DOCUMENTO;CNPJ;AGENCIA;NOME_INSTITUICAO;COD_CONGL;NOME_CONGL;TAXONOMIA;CONTA;NOME_CONTA;SALDO\n"
    "202606;4010;00000000;;BCO DO BRASIL S.A.;;;X;1600000007;OPERAÇÕES DE CRÉDITO;885144512970,00\n"
    "202606;4010;00000000;;BCO DO BRASIL S.A.;;;X;4100000009;DEPÓSITOS;946578045790,00\n"
    "202606;4010;00000000;;BCO DO BRASIL S.A.;;;X;6000000004;Patrimônio Líquido;175415862980,00\n"
    "202606;4010;00000000;;BCO DO BRASIL S.A.;;;X;1899900004;(-) PROVISÃO CRÉDITO;-6652348940,00\n"
    "202606;4010;00000000;;BCO DO BRASIL S.A.;;;X;7110000003;Rendas (ignored);999,00\n"
    "202606;4016;00000000;;BCO DO BRASIL S.A.;;;X;1600000007;doc 4016 ignored;1,00\n"
)


def _zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("202606BANCOS.CSV", _CSV.encode("latin-1"))
    return buf.getvalue()


def test_num_parses_decimal_comma():
    assert bal._num("2259788502441,17") == 2259788502441.17
    assert bal._num("-6652348940,00") == -6652348940.0
    assert bal._num("") is None and bal._num("x") is None


def test_fetch_month_maps_codes_to_lines_and_ignores_others(monkeypatch):
    class _R:
        content = _zip_bytes()
        def raise_for_status(self): pass
    monkeypatch.setattr(bal.requests, "get", lambda *a, **k: _R())
    data = bal.fetch_month(202606)
    bb = data["00000000"]
    assert bb["name"] == "BCO DO BRASIL S.A."
    # R$ → R$ mil (÷1000)
    assert bb["lines"]["credito"] == 885144512.97
    assert bb["lines"]["depositos"] == 946578045.79
    assert bb["lines"]["patrimonio_liquido"] == 175415862.98
    # #397: the 1899… pair is other receivables only — kept under its own name, never "pdd"
    assert bb["lines"]["pdd_outros_creditos"] == 6652348.94   # sign flipped to positive magnitude
    assert "pdd" not in bb["lines"]
    assert "7110000003" not in bb["lines"]           # non-target account ignored


def test_map_to_entities_largest_credito_wins():
    data = {"A": {"name": "ITAU FIN", "lines": {"credito": 10.0}},
            "B": {"name": "ITAU", "lines": {"credito": 50.0}}}
    per = bal.map_to_entities(data, resolver=lambda i: ["itau"])
    assert set(per) == {"itau"} and per["itau"]["lines"]["credito"] == 50.0


def test_append_month_is_append_only_and_sorted():
    per = {"bb": {"name": "BB", "lines": {"credito": 100.0, "pdd": 5.0}}}
    idx = bal.append_month(None, 202605, per)
    idx = bal.append_month(idx, 202606, {"bb": {"name": "BB", "lines": {"credito": 110.0, "pdd": 6.0}}})
    idx = bal.append_month(idx, 202606, {"bb": {"name": "BB", "lines": {"credito": 999.0}}})  # dup month → no-op
    s = idx["records"]["bb"]["series"]
    assert [p["month"] for p in s] == [202605, 202606]
    assert s[-1]["credito"] == 110.0 and idx["latest_month"] == 202606
    assert idx["line_map"]["credito"] == "1600000007"


def test_trajectory_computes_mom_pct_and_ignores_a_points_own_pdd():
    idx = bal.append_month(None, 202605, {"bb": {"name": "BB", "lines": {"credito": 100.0, "pdd": 5.0}}})
    idx = bal.append_month(idx, 202606, {"bb": {"name": "BB", "lines": {"credito": 110.0, "pdd": 6.0}}})
    t = bal.trajectory(idx["records"]["bb"])
    assert t["month"] == 202606 and t["credito"] == 110.0 and t["credito_mom_pct"] == 10.0
    # a monthly point's "pdd" is the pre-fix other-receivables number: never a slope
    assert "pdd" not in t and "pdd_mom_pct" not in t


# --- #149: CNPJ-first resolution ------------------------------------------------------

def test_cnpj_match_beats_the_name_path():
    """COSIF abbreviates BANCO to BCO, which the alias map does not carry — name-only
    matching left 106 of 169 institutions unresolved and missed Banco do Brasil entirely."""
    month = {"00000000": {"name": "BCO DO BRASIL S.A.", "lines": {"credito": 885_100_000.0}}}
    out = bal.map_to_entities(
        month, resolver=lambda i: [], cnpj_resolver=lambda c: "bb" if c == "00000000" else None)
    assert set(out) == {"bb"}
    assert out["bb"]["lines"]["credito"] == 885_100_000.0


def test_name_path_still_runs_when_the_cnpj_is_unknown():
    month = {"99999999": {"name": "BANCO INTER", "lines": {"credito": 1.0}}}
    out = bal.map_to_entities(month, resolver=lambda i: ["inter"], cnpj_resolver=lambda c: None)
    assert set(out) == {"inter"}


def test_cnpj_match_does_not_spray_the_row_across_sibling_entities():
    """Live 2026-09-20: 'UBS BB BI S.A.' resolved by name to ['bb', 'ubs-bb-corretora',
    'ubs-bb'] — UBS BB's balance sheet was being attributed to Banco do Brasil. The CNPJ
    names exactly one owner."""
    month = {"18520834": {"name": "UBS BB BI S.A.", "lines": {"credito": 10.0}}}
    out = bal.map_to_entities(
        month, resolver=lambda i: ["bb", "ubs-bb-corretora", "ubs-bb"],
        cnpj_resolver=lambda c: "ubs-bb")
    assert set(out) == {"ubs-bb"}


# --- #397: loan-loss provision stock from IF.data, quarterly ------------------------------

def _ifrow(cod, grupo, col, saldo):
    return {"CodInst": cod, "Grupo": grupo, "NomeColuna": col + " \n(x)", "Saldo": saldo}


# BB, live IF.data Rel. 2 TipoInstituicao=3 (R$): 2024-12 old layout, 2025 Res. 4.966 layout.
_IF_2412 = [_ifrow("00000000", "Operações de Crédito", "Operações de Crédito", 924_780_000_000.0),
            _ifrow("00000000", "Operações de Crédito", "Provisão sobre Operações de Crédito", -58_740_000_000.0),
            _ifrow("00000000", "Operações de Crédito", "Operações de Crédito Líquidas de Provisão", 866_040_000_000.0),
            _ifrow("00000000", "Arrendamento Mercantil", "Provisão sobre Arrendamento Mercantil", -1.0)]
_IF_2503 = [_ifrow("00000000", "Operações de Crédito", "Valor Contábil Bruto", 938_050_000_000.0),
            _ifrow("00000000", "Operações de Crédito", "Perda Esperada", -74_350_000_000.0),
            _ifrow("00000000", "Outras Operações com Características de Concessão de Crédito",
                   "Perda Esperada", -9_000_000_000.0)]
_IF_2506 = [_ifrow("00000000", "Operações de Crédito", "Valor Contábil Bruto", 948_620_000_000.0),
            _ifrow("00000000", "Operações de Crédito", "Perda Esperada", -80_700_000_000.0)]


def test_parse_pdd_stock_reads_both_layouts_and_only_credit_operations():
    old = bal.parse_pdd_stock(_IF_2412)["00000000"]
    assert old == {"carteira_bruta": 924_780_000.0, "pdd": 58_740_000.0, "def": bal.PDD_DEF_LEGACY}
    new = bal.parse_pdd_stock(_IF_2503)["00000000"]
    # the "outras operações" Perda Esperada (9 bn) is not the credit-operations stock
    assert new == {"carteira_bruta": 938_050_000.0, "pdd": 74_350_000.0, "def": bal.PDD_DEF_RES4966}
    assert bal.parse_pdd_stock([_ifrow("1", "Operações de Crédito", "Valor Contábil Bruto", 5.0)]) == {}


def _idx_bb():
    return bal.append_month(None, 202606, {"bb": {"cnpj": "00000000", "name": "BB",
                                                  "lines": {"credito": 885_144_512.97}}})


def test_pdd_trajectory_quarter_on_quarter_with_monthly_equivalent():
    idx = _idx_bb()
    bal.append_pdd_quarter(idx, 202503, bal.parse_pdd_stock(_IF_2503))
    bal.append_pdd_quarter(idx, 202506, bal.parse_pdd_stock(_IF_2506))
    bal.append_pdd_quarter(idx, 202506, {"00000000": {"pdd": 1.0, "def": "x"}})  # dup quarter → no-op
    t = bal.trajectory(idx["records"]["bb"])
    assert t["pdd"] == 80_700_000.0 and t["pdd_quarter"] == 202506 and t["pdd_def"] == bal.PDD_DEF_RES4966
    assert t["pdd_qoq_pct"] == 8.5                     # 74.35 → 80.70 bn
    assert t["pdd_mom_pct"] == 2.8                     # (1.0854)^(1/3) − 1
    assert t["pdd_cobertura_pct"] == 8.51 and not t.get("pdd_break")
    assert idx["latest_pdd_quarter"] == 202506


def test_no_change_across_the_res4966_break():
    """BB 58.7 → 74.4 bn (+26.6%) between 2024-12 and 2025-03 is the move to expected loss,
    not deterioration: it must never reach the board as a slope."""
    idx = _idx_bb()
    bal.append_pdd_quarter(idx, 202412, bal.parse_pdd_stock(_IF_2412))
    bal.append_pdd_quarter(idx, 202503, bal.parse_pdd_stock(_IF_2503))
    t = bal.trajectory(idx["records"]["bb"])
    assert t["pdd_break"] is True and "pdd_qoq_pct" not in t and "pdd_mom_pct" not in t


def test_no_change_across_a_missing_quarter():
    idx = _idx_bb()
    bal.append_pdd_quarter(idx, 202503, bal.parse_pdd_stock(_IF_2503))
    bal.append_pdd_quarter(idx, 202509, bal.parse_pdd_stock(_IF_2506))
    assert "pdd_qoq_pct" not in bal.trajectory(idx["records"]["bb"])


def test_store_documents_the_pdd_definition_and_break():
    idx = _idx_bb()
    assert idx["line_map"]["pdd"].startswith("IF.data Rel. 2")
    assert idx["line_map"]["pdd_outros_creditos"] == "1899600005+1899900004"
    assert idx["series_breaks"][0]["line"] == "pdd" and idx["series_breaks"][0]["at"] == 202501
    assert idx["records"]["bb"]["cnpj"] == "00000000"


def _stored_index():
    """Shape of the live store before the fix (2026-09-20): no cnpj, pdd = other receivables."""
    return {"as_of": "2026-09-20", "latest_month": 202606,
            "line_map": {"pdd": "1899600005+1899900004"}, "count": 2,
            "records": {"bb": {"entity": "bb", "name": "BCO DO BRASIL S.A.", "series": [
                            {"month": 202605, "credito": 880.0, "pdd": 6.5},
                            {"month": 202606, "credito": 885.0, "pdd": 6.65}]},
                        "keb": {"entity": "keb", "name": "KEB", "series": [{"month": 202606, "credito": 1.0}]}}}


def test_repair_renames_sets_cnpj_attaches_stock_and_is_idempotent():
    stock = {202503: bal.parse_pdd_stock(_IF_2503), 202506: bal.parse_pdd_stock(_IF_2506)}
    orig = _stored_index()
    new, changes = bal.repair_pdd(orig, cnpj_by_entity={"bb": "00000000", "keb": "02318507"},
                                  stock_by_quarter=stock)
    assert orig["records"]["bb"]["series"][0]["pdd"] == 6.5          # input not mutated
    bb = new["records"]["bb"]
    assert [p.get("pdd_outros_creditos") for p in bb["series"]] == [6.5, 6.65]
    assert all("pdd" not in p for p in bb["series"])
    assert bb["cnpj"] == "00000000" and [p["quarter"] for p in bb["pdd_stock"]] == [202503, 202506]
    assert "pdd_stock" not in new["records"]["keb"]                  # no IF.data row: null over invented
    ops = sorted({c["op"] for c in changes})
    assert ops == ["add_pdd_stock", "rename_pdd_outros", "set_cnpj"] and len(changes) == 6
    assert new["line_map"]["pdd"].startswith("IF.data") and new["pdd_repair"]["changes"] == 6
    again, changes2 = bal.repair_pdd(new, cnpj_by_entity={"bb": "00000000"}, stock_by_quarter=stock)
    assert changes2 == [] and again["records"] == new["records"]


class _S3:
    def __init__(self, index):
        self.objs = {bal.INDEX_KEY: json.dumps(index).encode()}
        self.puts = []

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objs[Key])}

    def head_object(self, Bucket, Key):
        if Key not in self.objs:
            raise KeyError(Key)

    def put_object(self, Bucket, Key, Body, ContentType):
        self.puts.append(Key)
        self.objs[Key] = Body


def _patch_repair_sources(monkeypatch):
    import src.synth.entities as ents
    monkeypatch.setattr(ents, "resolve_entities", lambda i: [])
    monkeypatch.setattr(bal, "fetch_month", lambda ym: {"00000000": {"name": "BB", "lines": {"credito": 1.0}}})
    monkeypatch.setattr(bal, "map_to_entities", lambda data, resolver: {
        "bb": {"entity": "bb", "cnpj": "00000000", "name": "BB", "lines": {}}})
    monkeypatch.setattr(bal, "fetch_pdd_stock", lambda q: bal.parse_pdd_stock(
        {202503: _IF_2503, 202506: _IF_2506}[q]))


def test_run_repair_dry_run_writes_nothing(monkeypatch):
    _patch_repair_sources(monkeypatch)
    s3 = _S3(_stored_index())
    out = bal.run_repair("b", quarters=[202503, 202506], s3=s3)
    assert out["status"] == "dry_run" and s3.puts == []
    assert out["by_op"] == {"rename_pdd_outros": 2, "set_cnpj": 1, "add_pdd_stock": 2}
    assert out["records_without_cnpj"] == ["keb"]
    assert out["trajectory_sample"]["bb"]["pdd_qoq_pct"] == 8.5


def test_run_repair_apply_backs_up_once_then_publishes(monkeypatch):
    _patch_repair_sources(monkeypatch)
    s3 = _S3(_stored_index())
    out = bal.run_repair("b", quarters=[202503, 202506], apply=True, s3=s3)
    assert out["status"] == "applied" and s3.puts == [bal.BACKUP_KEY, bal.INDEX_KEY]
    backup = json.loads(s3.objs[bal.BACKUP_KEY])
    assert backup["records"]["bb"]["series"][0]["pdd"] == 6.5        # the pre-repair store
    # a re-run on the repaired store changes nothing and never overwrites the backup
    out2 = bal.run_repair("b", quarters=[202503, 202506], apply=True, s3=s3)
    assert out2["changes"] == 0 and s3.puts == [bal.BACKUP_KEY, bal.INDEX_KEY]


def test_lambda_repair_is_a_dry_run_unless_apply_is_literally_true(monkeypatch):
    seen = {}
    monkeypatch.setattr(bal, "run_repair", lambda bucket, quarters, apply: seen.update(q=quarters, a=apply) or {})
    bal.lambda_handler({"repair_pdd": {"quarters": ["202506"], "apply": "yes"}}, None)
    assert seen == {"q": [202506], "a": False}


def test_run_noop_only_when_month_and_pdd_quarter_are_both_stored(monkeypatch):
    idx = _idx_bb()
    idx["latest_pdd_quarter"] = 202603
    monkeypatch.setattr(bal, "latest_month", lambda today=None: 202606)
    monkeypatch.setattr(bal, "latest_pdd_quarter", lambda today=None: 202606)
    store = {"idx": idx}
    monkeypatch.setattr(bal, "load_index", lambda bucket, s3=None: store["idx"])
    monkeypatch.setattr(bal, "fetch_month", lambda ym: {})
    monkeypatch.setattr(bal, "fetch_pdd_stock", lambda q: bal.parse_pdd_stock(_IF_2506))
    monkeypatch.setattr(bal, "publish", lambda index, bucket, s3=None: store.update(idx=index))
    import src.synth.entities as ents
    monkeypatch.setattr(ents, "resolve_entities", lambda i: [])
    out = bal.run("b")       # same month, but a new IF.data quarter is out → not a no-op
    assert out["status"] == "ok" and out["pdd_points_added"] == 1
    assert store["idx"]["latest_pdd_quarter"] == 202606
    assert bal.run("b")["status"] == "noop"


def test_cnpj_for_records_falls_back_to_an_exact_unique_stored_name():
    index = {"records": {"bb": {"name": "BB"}, "xp": {"name": "BCO XP S.A."},
                         "dup": {"name": "SAME"}, "gone": {"name": "NOT IN MONTH"}}}
    month = {"00000000": {"name": "BCO DO BRASIL S.A."}, "33264668": {"name": "BCO XP S.A."},
             "1": {"name": "SAME"}, "2": {"name": "SAME"}}
    per = {"bb": {"cnpj": "00000000"}}
    assert bal.cnpj_for_records(index, month, per) == {"bb": "00000000", "xp": "33264668"}


def _two_quarters(prev_pdd, pdd, cart):
    idx = _idx_bb()
    bal.append_pdd_quarter(idx, 202603, {"00000000": {"pdd": prev_pdd, "carteira_bruta": cart, "def": "d"}})
    bal.append_pdd_quarter(idx, 202606, {"00000000": {"pdd": pdd, "carteira_bruta": cart, "def": "d"}})
    return bal.trajectory(idx["records"]["bb"])


def test_materiality_guard_suppresses_base_effect_slopes():
    # dry run 2026-11-29: R$ 0.6 mn on a R$ 30 mn book read +1,098% q/q
    t = _two_quarters(50.0, 600.0, 30_000.0)
    assert t["pdd_guarded"] == "carteira_pequena" and "pdd_qoq_pct" not in t and t["pdd"] == 600.0
    t = _two_quarters(3_850.0, 7_600.0, 2_310_000.0)          # J.P. Morgan: R$ 3.9 → 7.6 mn
    assert t["pdd_guarded"] == "base_pequena" and "pdd_mom_pct" not in t
    t = _two_quarters(12_000.0, 371_700.0, 27.0)               # coverage 1,371,241%: wrong book
    assert t["pdd_guarded"] == "cobertura_implausivel" and "pdd_cobertura_pct" not in t
    assert _two_quarters(12_000.0, 13_000.0, 0.0)["pdd_guarded"] == "sem_carteira"
    t = _two_quarters(969_000.0, 1_341_600.0, 19_030_000.0)    # Digio: material, +38% → kept
    assert t["pdd_qoq_pct"] == 38.5 and "pdd_guarded" not in t


# --- attribution repair (pre-#149 name spray) ---------------------------------------------

def _bulk():
    """Two months of a bulk file: BB, its sister UBS BB BI, and a restating Ebury."""
    m = {"00000000": {"name": "BCO DO BRASIL S.A.", "lines": {"credito": 885.0, "patrimonio_liquido": 175.0}},
         "18520834": {"name": "UBS BB BI S.A.", "lines": {"patrimonio_liquido": 48.0, "disponibilidades": 0.5}},
         "13059145": {"name": "EBURY", "lines": {"depositos": 31.0, "disponibilidades": 16.8}},
         "30306294": {"name": "BANCO BTG PACTUAL S.A.", "lines": {"credito": 23.0}}}
    m5 = {k: {**v, "lines": dict(v["lines"])} for k, v in m.items()}
    m5["00000000"]["lines"]["credito"] = 880.0
    return {202605: m5, 202606: m}


def _contaminated():
    return {"latest_month": 202606, "count": 5, "records": {
        "bb": {"entity": "bb", "name": "UBS BB BI S.A.", "cnpj": "00000000", "pdd_stock": [{"quarter": 202606}],
               "series": [{"month": 202605, "patrimonio_liquido": 48.0, "disponibilidades": 0.5},
                          {"month": 202606, "patrimonio_liquido": 48.0, "disponibilidades": 0.5}]},
        "ubs-bb": {"entity": "ubs-bb", "name": "UBS BB BI S.A.", "cnpj": "18520834",
                   "series": [{"month": 202606, "patrimonio_liquido": 48.0, "disponibilidades": 0.5}]},
        "ubs-bb-corretora": {"entity": "ubs-bb-corretora", "name": "UBS BB BI S.A.", "cnpj": "18520834",
                             "series": [{"month": 202606, "patrimonio_liquido": 48.0, "disponibilidades": 0.5}]},
        "btg-corretora": {"entity": "btg-corretora", "name": "BANCO BTG PACTUAL S.A.", "cnpj": "30306294",
                          "series": [{"month": 202606, "credito": 23.0}]},
        "ebury": {"entity": "ebury", "name": "EBURY", "cnpj": "13059145",
                  "series": [{"month": 202606, "depositos": 31.0, "disponibilidades": 14.8}]}}}


_OWNERS = {"00000000": "bb", "18520834": "ubs-bb", "30306294": "btg", "13059145": "ebury"}


def test_repair_attribution_reattributes_restates_moves_drops_and_is_idempotent():
    orig = _contaminated()
    new, changes = bal.repair_attribution(orig, months=_bulk(), owner_of=_OWNERS.get)
    assert orig["records"]["bb"]["series"][0] == {"month": 202605, "patrimonio_liquido": 48.0,
                                                  "disponibilidades": 0.5}   # input not mutated
    bb = new["records"]["bb"]
    assert bb["series"] == [{"month": 202605, "credito": 880.0, "patrimonio_liquido": 175.0},
                            {"month": 202606, "credito": 885.0, "patrimonio_liquido": 175.0}]
    assert bb["name"] == "BCO DO BRASIL S.A." and bb["pdd_stock"] == [{"quarter": 202606}]
    re = [c for c in changes if c["op"] == "reattribute_point"]
    assert {(c["month"], c["from"]) for c in re} == {(202605, "18520834"), (202606, "18520834")}
    # Ebury's stored row is nobody's: BCB republished the month
    st = [c for c in changes if c["op"] == "restate_point"]
    assert [(c["entity"], c["after"]["disponibilidades"]) for c in st] == [("ebury", 16.8)]
    # a corretora holding its bank's CNPJ: dropped when the owner has a record, moved when not
    assert "ubs-bb-corretora" not in new["records"] and "ubs-bb" in new["records"]
    assert "btg-corretora" not in new["records"] and new["records"]["btg"]["entity"] == "btg"
    assert new["records"]["btg"]["series"] == [{"month": 202606, "credito": 23.0}]
    assert new["count"] == 4 and new["attribution_repair"]["tag"] == bal.ATTRIBUTION_TAG
    again, changes2 = bal.repair_attribution(new, months=_bulk(), owner_of=_OWNERS.get)
    assert changes2 == [] and again["records"] == new["records"]


def test_repair_attribution_leaves_unresolved_and_absent_alone():
    idx = {"records": {"xp": {"entity": "xp", "name": "BCO XP S.A.", "cnpj": "33264668",
                              "series": [{"month": 202606, "credito": 9.0}]}}}
    new, changes = bal.repair_attribution(idx, months=_bulk(), owner_of=lambda c: None)
    assert changes == [] and new["records"] == idx["records"]


def test_run_attribution_repair_dry_run_then_apply_backs_up_once(monkeypatch):
    monkeypatch.setattr(bal, "fetch_month", lambda ym: _bulk()[ym])
    s3 = _S3(_contaminated())
    out = bal.run_attribution_repair("b", s3=s3, owner_of=_OWNERS.get)
    assert out["status"] == "dry_run" and s3.puts == [] and out["months"] == [202605, 202606]
    assert out["by_op"] == {"move_record": 1, "drop_record": 1, "reattribute_point": 2,
                            "restate_point": 1, "set_name": 1}
    out = bal.run_attribution_repair("b", s3=s3, owner_of=_OWNERS.get, apply=True)
    assert out["status"] == "applied" and s3.puts == [bal.ATTRIBUTION_BACKUP_KEY, bal.INDEX_KEY]
    assert json.loads(s3.objs[bal.ATTRIBUTION_BACKUP_KEY])["records"]["bb"]["name"] == "UBS BB BI S.A."
    out2 = bal.run_attribution_repair("b", s3=s3, owner_of=_OWNERS.get, apply=True)
    assert out2["changes"] == 0 and s3.puts == [bal.ATTRIBUTION_BACKUP_KEY, bal.INDEX_KEY]


def test_run_attribution_repair_refuses_when_the_registry_is_down(monkeypatch):
    monkeypatch.setattr(bal, "fetch_month", lambda ym: _bulk()[ym])
    s3 = _S3(_contaminated())
    out = bal.run_attribution_repair("b", s3=s3, owner_of=lambda c: None, apply=True)
    assert out["status"] == "error" and s3.puts == []


def test_lambda_attribution_repair_is_a_dry_run_unless_apply_is_literally_true(monkeypatch):
    seen = {}
    monkeypatch.setattr(bal, "run_attribution_repair", lambda bucket, apply: seen.update(a=apply) or {})
    bal.lambda_handler({"repair_attribution": {"apply": "true"}}, None)
    assert seen == {"a": False}
