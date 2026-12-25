"""#430 — a CVM material fact goes to the company that holds the filer's CNPJ, before any name.

A filing carries its issuer's CNPJ. Matched by name, a legal name holding a common sector word
("ZETA CAPITAL S.A.") landed on an unrelated institution that uses the word as its brand."""
import pytest

from src.synth import entities as E
from src.synth import entity_registry as er
from tests.test_entity_registry import FakeTable


@pytest.fixture
def reg(monkeypatch):
    t = FakeTable()
    er.put_entity("capital", "Capital", ["CAPITAL", "CAPITAL PAGAMENTOS"], cnpj_roots=["33333333"],
                  industries=["payments"], confidence="curated", table=t)
    er.put_entity("zeta", "Zeta", ["ZETA CAPITAL S.A.", "ZETA"], cnpj_roots=["44444444"],
                  industries=["banking"], confidence="curated", table=t)
    er.put_entity("omega", "Omega", ["OMEGA CAPITAL"], industries=["banking"], confidence="curated", table=t)
    monkeypatch.setenv("ONCA_ENTITIES_TABLE", "t")
    monkeypatch.setattr(er, "_table", lambda table=None: table or t)
    er.clear_cache()
    for f in (E._entity_token_index, E._alias_map):
        getattr(f, "cache_clear", lambda: None)()
    yield t
    er.clear_cache()
    for f in (E._entity_token_index, E._alias_map):
        getattr(f, "cache_clear", lambda: None)()


def _fato(company, cnpj=None, subject="Fato Relevante"):
    return {"id": "cvm-fato:1", "source": "CVM-FatoRelevante", "kind": "competitor",
            "company": company, "name": company, "subject": subject,
            **({"cnpj": cnpj} if cnpj else {})}


def test_the_cnpj_holder_gets_the_filing_and_no_name_competes(reg):
    assert E.resolve_entities(_fato("ZETA CAPITAL S.A.", "44444444000100")) == ["zeta"]


def test_the_cnpj_wins_even_when_the_text_names_someone_else(reg):
    it = _fato("ZETA CAPITAL S.A.", "44444444000100", subject="Acordo com Capital Pagamentos")
    assert E.resolve_entities(it) == ["zeta"]


def test_an_unknown_filer_never_lands_on_a_company_with_another_cnpj(reg):
    assert E.resolve_entities(_fato("ALFA CAPITAL S.A.", "55555555000100")) == []


def test_an_unknown_filer_may_still_match_a_company_with_no_cnpj_on_file(reg):
    assert E.resolve_entities(_fato("OMEGA CAPITAL S.A.", "55555555000100")) == ["omega"]


def test_a_filing_without_a_cnpj_matches_by_name_as_before(reg):
    assert "capital" in E.resolve_entities(_fato("ALFA CAPITAL S.A."))


def test_a_merged_twin_holding_the_cnpj_gives_the_survivor(reg):
    er.put_entity("zeta-sa", "Zeta S.A.", ["ZETA SA"], cnpj_roots=["66666666"],
                  industries=["banking"], confidence="cnpj", table=reg)
    reg.items["ENT#zeta-sa"]["canonical_id"] = "zeta"
    er.clear_cache()
    assert E.resolve_entities(_fato("ZETA S.A.", "66666666000100")) == ["zeta"]


def test_other_sources_with_a_cnpj_field_are_unchanged(reg):
    it = {"id": "x", "source": "BCB", "name": "ALFA CAPITAL S.A.", "cnpj": "55555555000100"}
    assert "capital" in E.resolve_entities(it)


def test_a_subsidiarys_filing_also_counts_for_its_group(reg):
    er.put_entity("zeta-seguridade", "Zeta Seguridade", ["ZETA SEGURIDADE"], cnpj_roots=["77777777"],
                  industries=["insurance"], confidence="curated", parent="zeta", table=reg)
    er.clear_cache()
    assert E.resolve_entities(_fato("ZETA SEGURIDADE PARTICIPACOES S.A.", "77777777000100")) == [
        "zeta-seguridade", "zeta"]


def test_a_groups_filing_does_not_reach_its_subsidiaries(reg):
    er.put_entity("zeta-consorcio", "Zeta Consórcio", ["ZETA CONSORCIO"], industries=["consortium"],
                  confidence="curated", parent="zeta", table=reg)
    er.clear_cache()
    it = _fato("ZETA CAPITAL S.A.", "44444444000100", subject="Venda da Zeta Consorcio")
    assert E.resolve_entities(it) == ["zeta"]
