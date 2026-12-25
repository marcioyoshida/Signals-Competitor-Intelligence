"""#428 — a subsidiary answers to its own name or CNPJ, never to its parent's bare name.

Discovery gave Itaú Consórcio the alias "ITAÚ", so a bank story or a fund filing became a card
whose subject was the consórcio company."""
import pytest

from src.synth import entities as E
from src.synth import entity_registry as er
from tests.test_entity_registry import FakeTable


@pytest.fixture
def reg(monkeypatch):
    t = FakeTable()
    er.put_entity("itau", "Itaú", ["ITAÚ", "ITAU"], industries=["banking"], confidence="curated", table=t)
    er.put_entity("bradesco", "Bradesco", ["BRADESCO", "BRADESCARD"], industries=["banking"],
                  confidence="curated", table=t)
    monkeypatch.setenv("ONCA_ENTITIES_TABLE", "t")
    monkeypatch.setattr(er, "_table", lambda table=None: table or t)
    er.clear_cache()
    monkeypatch.setattr(er, "_SUBENTITY_CACHE", None)
    yield t
    er.clear_cache()


LEGAL = "ITAÚ ADMINISTRADORA DE CONSÓRCIOS LTDA."


def _arm(t, **kw):
    return er.put_entity("itau-consorcio", "Itaú Consórcio", [LEGAL, "ITAÚ"], cnpj_roots=["00000776"],
                         industries=["consorcio"], confidence="cnpj", parent="itau",
                         source="discovery", table=t, **kw)


def _item(title, source="CVM"):
    return {"id": "x:1", "source": source, "title": title, "summary": ""}


def test_a_new_subsidiary_gets_its_own_name_instead_of_the_parents(reg):
    ent = _arm(reg)
    assert ent["alias_forms"] == [LEGAL, "Itaú Consórcio"]
    assert "ITAU" not in ent["aliases"] and "ITAU CONSORCIO" in ent["aliases"]
    assert reg.get_item(Key={"pk": "ALIAS#ITAU"})["Item"]["entity_id"] == "itau"


def test_the_next_discovery_run_does_not_bring_the_brand_back(reg):
    er.put_entity("itau-consorcio", "Itaú Consórcio", [LEGAL], industries=["consorcio"],
                  confidence="cnpj", parent="itau", source="discovery", table=reg)
    assert er.accumulate_aliases("itau-consorcio", [LEGAL, "ITAÚ"], table=reg) == []


def test_a_row_that_still_holds_the_brand_does_not_match_on_it(reg):
    _arm(reg)
    row = reg.get_item(Key={"pk": "ENT#itau-consorcio"})["Item"]
    reg.put_item(Item={**row, "alias_forms": [LEGAL, "ITAÚ"], "aliases": ["ITAU"]})
    er.clear_cache()
    assert E.resolve_entities(_item("ITAÚ MANTIS FUNDO DE INVESTIMENTO RENDA FIXA")) == ["itau"]


def test_its_own_name_and_the_line_of_business_still_reach_it(reg):
    _arm(reg)
    er.clear_cache()
    assert "itau-consorcio" in E.resolve_entities(_item(LEGAL))
    assert E.resolve_entities(_item("Itaú lança novo consórcio de imóveis", "News")) == ["itau", "itau-consorcio"]


def test_a_child_brand_the_parent_also_lists_stays_with_the_child(reg):
    ent = er.put_entity("bradescard", "Bradescard", ["BANCO BRADESCARD S.A.", "Bradescard"],
                        industries=["banking"], confidence="structured", parent="bradesco",
                        source="discovery", table=reg)
    assert "Bradescard" in ent["alias_forms"]
    er.clear_cache()
    assert "bradescard" in E.resolve_entities(_item("Bradescard muda tarifa"))


def test_a_parent_merged_into_another_row_still_protects_its_name(reg):
    er.put_entity("gs", "Goldman", ["GOLDMAN SACHS"], industries=["banking"], confidence="curated", table=reg)
    er.put_entity("gs-old", "Goldman Sachs", ["GOLDMAN SACHS SA"], industries=["banking"],
                  confidence="structured", canonical_id="gs", table=reg)
    ent = er.put_entity("gs-corretora", "Goldman Sachs Corretora", ["Goldman Sachs"], parent="gs-old",
                        industries=["investment-banking"], source="discovery", table=reg)
    assert ent["alias_forms"] == ["Goldman Sachs Corretora"]


def test_a_row_that_is_its_own_parent_keeps_its_name(reg):
    ent = er.put_entity("pine", "Pine", ["PINE", "BANCO PINE"], parent="pine", industries=["banking"], table=reg)
    assert ent["alias_forms"] == ["PINE", "BANCO PINE"]


def test_the_parents_id_counts_as_its_name_even_when_it_is_not_an_alias(reg):
    er.put_entity("c6", "C6 Bank", ["BANCO C6"], industries=["banking"], confidence="curated", table=reg)
    ent = er.put_entity("c6-corretora", "C6 Corretora", ["C6 CTVM LTDA.", "C6"], parent="c6",
                        industries=["investment-banking"], source="discovery", table=reg)
    assert ent["alias_forms"] == ["C6 CTVM LTDA.", "C6 Corretora"]


def test_a_funds_ticker_is_its_own_even_when_the_manager_lists_it(reg):
    er.put_entity("sparta", "Sparta", ["SPARTA", "CRAA11"], industries=["asset-management"], table=reg)
    ent = er.put_entity("craa11", "SPARTA CRAA11", ["CRAA11", "SPARTA"], parent="sparta",
                        industries=["agri-funds"], source="curated", table=reg)
    assert ent["alias_forms"] == ["CRAA11", "SPARTA CRAA11"]


def test_a_fund_filing_that_says_consorcio_is_not_about_the_consorcio_company(reg):
    _arm(reg)
    er.clear_cache()
    offer = {**_item("MEZZUS RECEBÍVEIS DE CONSÓRCIO FIDC, administrador ITAÚ UNIBANCO"), "id": "cvm-oferta:r160:1"}
    assert E.resolve_entities(offer) == ["itau"]
