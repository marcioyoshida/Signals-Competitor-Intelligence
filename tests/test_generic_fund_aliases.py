"""#416 — a fund is identified by CNPJ, ticker or full name, never by one loose word of its name.

Discovery had given funds aliases such as IMOBILIARIO, PRIME and HIGH, and in structured sources
those words claimed other funds' CVM offers."""
import pytest

from src.synth import entities as E
from src.synth import entity_registry as er
from src.synth.entity_discovery import _profile_from_fiagro
from tests.test_entity_registry import FakeTable

GENERIC = ("IMOBILIARIO", "PRIME", "HIGH")


@pytest.fixture
def reg(monkeypatch):
    t = FakeTable()
    # the live state: three unvetted funds, each holding a generic word
    for i, w in enumerate(GENERIC):
        er.put_entity(f"fundo-{i}", w.title(), [w, f"FUNDO ALFA {w} LTDA"], cnpj_roots=[f"1111111{i}"],
                      industries=["real-estate-funds"], confidence="cnpj", table=t)
    er.put_entity("dono", "Dono FII", ["DONO FII"], cnpj_roots=["22222222"],
                  industries=["real-estate-funds"], confidence="cnpj", table=t)
    monkeypatch.setenv("ONCA_ENTITIES_TABLE", "t")
    monkeypatch.setattr(er, "_table", lambda table=None: table or t)
    er.clear_cache()
    for f in (E._entity_token_index, E._alias_map):
        getattr(f, "cache_clear", lambda: None)()
    yield t
    er.clear_cache()
    for f in (E._entity_token_index, E._alias_map):
        getattr(f, "cache_clear", lambda: None)()


def _offer(title, cnpj=None):
    return {"id": "cvm-oferta:1", "source": "CVM", "topic": "ofertas", "title": title,
            "summary": "", **({"issuer_cnpj": cnpj} if cnpj else {})}


@pytest.mark.parametrize("word", GENERIC)
def test_one_generic_word_never_claims_an_offer(reg, word):
    assert E.resolve_entities(_offer(f"Oferta de cotas: BETA {word} FII")) == []


def test_the_issuer_cnpj_names_the_fund_and_shuts_out_the_others(reg):
    got = E.resolve_entities(_offer("Oferta: BETA PRIME IMOBILIARIO HIGH", "22.222.222/0001-00"))
    assert got == ["dono"]


def test_an_unknown_issuer_is_not_given_to_a_fund_of_the_same_manager(reg):
    it = {**_offer("Oferta: OMEGA AGRO FIAGRO", "99999999000100"), "manager": "FUNDO ALFA PRIME LTDA",
          "summary": "gestor FUNDO ALFA PRIME LTDA"}
    assert E.resolve_entities(it) == []
    assert E.resolve_entities({k: v for k, v in it.items() if k != "issuer_cnpj"}) == ["fundo-1"]


def test_without_a_cnpj_the_full_name_still_matches(reg):
    assert E.resolve_entities(_offer("Oferta: FUNDO ALFA PRIME LTDA")) == ["fundo-1"]


@pytest.mark.parametrize("word", GENERIC)
def test_discovery_and_enrich_cannot_write_the_word(reg, word):
    reg.items.pop(f"ALIAS#{word}")      # free for the taking: the #201 ownership check is not enough
    er.accumulate_aliases("dono", [word, f"DONO {word} FUNDO"], source="enrich", table=reg)
    ent = er.get_entity("dono", table=reg)
    names = {er.normalize_alias(a) for a in (ent.get("aliases") or []) + (ent.get("alias_forms") or [])}
    assert word not in names and f"DONO {word} FUNDO" in names


@pytest.mark.parametrize("word", GENERIC)
def test_the_fund_profile_offers_no_single_word_alias(word):
    p = _profile_from_fiagro({"fund_name": f"{word} FUNDO DE INVESTIMENTO IMOBILIARIO",
                              "cnpj": "33333333000100"})
    assert p["cnpj_roots"] == ["33333333"]
    assert word not in {str(a).upper() for v in p.values() if isinstance(v, (list, tuple, set)) for a in v}


def test_a_ticker_is_not_a_loose_word():
    assert not er._loose_word("HGLG11") and not er._loose_word("TICKER:HGLG11")
    assert not er._loose_word("ALFA PRIME") and er._loose_word("prime")


def test_clear_cache_forgets_the_fund_list(reg):
    assert "dono" in er.load_vehicle_ids()
    reg.items.pop(next(k for k, v in reg.items.items() if v.get("entity_id") == "dono" and v.get("type") == "entity"))
    er.clear_cache()
    assert "dono" not in er.load_vehicle_ids()


def test_the_cleanup_takes_the_shared_word_and_nothing_else(monkeypatch):
    from scripts import fund_alias_cleanup as c

    fund = lambda i, *forms, **k: {"entity_id": i, "alias_forms": list(forms),
                                   "industries": ["agri-funds"], **k}
    ents = [fund("a", "PRIME", "ALFA PRIME FII", "ALFA11", "TICKER:ALFA11"), fund("b", "BETA PRIME"),
            fund("c", "GAMA PRIME"), fund("d", "ZETA", "ZETA PRIME"), fund("e", "PRIME", confidence="curated"),
            {"entity_id": "gestora", "alias_forms": ["PRIME"], "industries": ["asset-management"]}]
    got = {p["entity_id"]: p for p in c.plan(ents)}
    assert set(got) == {"a", "e"} and got["a"]["strip"] == ["PRIME"] and not got["a"]["trusted"]
    assert got["a"]["kept"] == ["ALFA PRIME FII", "ALFA11", "TICKER:ALFA11"] and got["e"]["trusted"]
