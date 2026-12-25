"""#431: who a press headline is about — shared names, cited sources, and the solo card's company."""
import pytest

from src.synth import candidates, entities


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    monkeypatch.delenv("ONCA_ENTITIES_TABLE", raising=False)
    names = {
        "cielo": ["CIELO", "CIELO S.A"], "neon": ["NEON", "NEON PAGAMENTOS"], "stone": ["STONE", "STONECO"],
        "xp": ["XP"], "caixa": ["CAIXA", "CAIXA ECONOMICA"], "nomad": ["NOMAD"], "bb": ["BB", "BANCO DO BRASIL"],
        "bloomberg": ["BLOOMBERG"], "serasa": ["SERASA", "SERASA EXPERIAN"], "bradesco": ["BRADESCO"],
        "banco_master": ["BANCO MASTER", "MASTER"], "mercado_pago": ["MERCADO PAGO"], "nubank": ["NUBANK"],
        "binance": ["BINANCE"], "g5_partners": ["G5 PARTNERS"],
    }
    monkeypatch.setattr(entities, "_alias_map", lambda: names)
    monkeypatch.setattr(entities, "_canonical_ids", lambda: {})
    monkeypatch.setattr(entities, "_trust_map", lambda: {})
    monkeypatch.setattr(entities, "_attribution_role_map", lambda: {})
    monkeypatch.setattr(entities, "_vehicle_ids", lambda: frozenset())
    monkeypatch.setattr(
        entities, "_ambiguous_tokens",
        lambda: frozenset({"NEON", "STONE", "XP", "CAIXA", "NOMAD", "BB", "MASTER"}),
    )
    monkeypatch.setenv("ONCA_RESOLVE_PREFILTER", "false")


def who(title, source="News"):
    return entities.resolve_entities({"source": source, "title": title, "subject": title})


@pytest.mark.parametrize("title", [
    "Rastreador de carteiras cripto Cielo encerrará operações cinco meses após adquirir robô de trading",
    "Cielo Finance encerrará plataforma de trading de cripto cinco meses após aquisição da OdinBot",
    "Google retira cartão de clima do Android Auto na interface Cielo",
    "Quantum Cielo Lio Plus vs Google Pixel 10 Pro Fold",
    "Gemini 4 Neon: token mais barato, conta maior para clientes",
    "Ações da Alphabet sobem após relatos de uso recorde do Neon",
    "Caixa por ação de Neo-Neon Holdings Ltd",
    "Sean Stone atribui entraves à paz na Ucrânia a bancos",
    "Queens of the Stone Age anuncia turnê no Brasil",
    "Geração de caixa cresce e banco vê lucro",
    "Requisitos de seguro saúde D7 e Digital Nomad Visa em Portugal",
    "Neon, jelly e poás: 8 apostas para as unhas neste verão",
])
def test_the_other_thing_with_that_name_is_not_the_company(title):
    assert who(title) == []


@pytest.mark.parametrize("title,entity", [
    ("Cielo registra lucro de R$ 224,79 mi no terceiro trimestre de 2026", "cielo"),
    ("Cielo celebra resultados de projetos em evento em São Paulo", "cielo"),
    ("Vazamento expõe dados de 472 mil chaves Pix ligadas à fintech Neon", "neon"),
    ("Neon expõe 471,8 mil chaves Pix, diz Banco Central", "neon"),
    ("Banco Central comunica incidente envolvendo dados da Neon Pagamentos", "neon"),
    ("Stone tem lucro de R$ 542 milhões no 3° trimestre", "stone"),
    ("StoneCo anuncia novo diretor", "stone"),
    ("Lucro líquido da XP Inc. cresce 4% no terceiro trimestre", "xp"),
    ("Caixa fora do ar hoje: o banco já explicou por que o Pix parou?", "caixa"),
    ("Nomad capta R$ 172 milhões em rodada liderada pela Tether", "nomad"),
])
def test_a_second_clue_names_the_company(title, entity):
    assert who(title) == [entity]


def test_a_house_view_is_about_the_other_company():
    assert who("Banco do Brasil (BBAS3): XP vê recuperação lenta e corta preço-alvo") == ["bb"]


def test_a_subsidiary_with_the_parents_initials_is_not_the_parent():
    assert who("BB Seguridade tem lucro acima do esperado") == []


def test_the_official_gazette_keeps_the_plain_rule():
    assert who("Cielo", source="DOU") == ["cielo"]
    assert who("Caixa e banco", source="DOU") == []


@pytest.mark.parametrize("title", [
    "Crédito rural cai 26,6% no Brasil, aponta Serasa Experian",
    "Tentativas de fraude avançam na Black November, diz Serasa",
    "Pix ganha espaço nos pagamentos para a Black Friday, aponta Mercado Pago",
    "Pesquisa do Mercado Pago aponta acesso a crédito como desafio",
    "“Não tem clima para cortar os juros”, diz economista-chefe da G5 Partners",
    "Black Friday cresce 21,4% no digital, mostra Cielo",
    "Blackstone capta US$ 1 bilhão para fundo de crédito — Bloomberg News",
    "Ardshinbank considera IPO em Londres, diz Bloomberg",
    "Hora do Bitcoin | Cripto Zion na Binance Square",
])
def test_a_source_cited_after_the_statement_is_not_the_subject(title):
    assert who(title) == []


@pytest.mark.parametrize("title,entity", [
    ("Crédito está travado, diz presidente do Bradesco", "bradesco"),  # speaks for the company
    ("Serasa lança conta para negativados, diz jornal", "serasa"),
    ("Como a Ambipar inflou números do Banco Master", "banco_master"),
    ("Bloomberg adiciona painel de stablecoins ao terminal", "bloomberg"),
    ("Serasa sofre ataque; nada vazou, diz Serasa", "serasa"),
])
def test_a_company_that_is_also_the_subject_stays(title, entity):
    assert who(title) == [entity]


def _press(i, title):
    return {"id": f"n{i}", "source": "News", "title": title, "subject": title}


def test_solo_card_takes_the_only_company_every_headline_names():
    both = _press(1, "Nubank e Bradesco disputam folha")
    one = _press(2, "Bradesco renova folha")
    assert candidates._card_entity(["bradesco"], [one]) == "bradesco"
    assert candidates._card_entity(["nubank", "bradesco"], [both, one]) == "bradesco"
    assert candidates._card_entity(["nubank", "bradesco"], [both]) is None
    assert candidates._card_entity(["nubank", "bradesco"], [both, both]) is None
    assert candidates._card_entity([], [_press(3, "Juros sobem"), one]) is None


def test_stored_cards_follow_the_same_rules():
    from scripts.press_subject_cleanup import decide
    news = {"a": {"cielo"}, "b": set(), "c": {"neon"}, "d": {"neon", "nubank"}}
    card = lambda ids, entity=None, kind="entity_fusion": {"kind": kind, "entity": entity, "source_ids": ids}  # noqa: E731
    assert decide(card(["b", "filing"], "cielo"), news)[0] == "move"
    assert decide(card(["b", "filing"], "cielo"), news, {"b"})[0] == "trim"  # "…, diz Cielo" and its filing
    assert decide(card(["b", "filing"], "neon"), news)[0] == "trim"
    assert decide(card(["b"], "neon", "news_corroborated"), news)[0] == "move"
    act, new = decide(card(["a", "b", "filing"], "cielo"), news)
    assert act == "trim" and new["source_ids"] == ["a", "filing"]
    act, new = decide(card(["c", "d"], None, "competitor:news"), news)
    assert act == "name" and new["entity"] == "neon"
    assert decide(card(["c", "pix:1"], None, "competitor:news"), news)[0] == "name"
    assert decide(card(["b", "c"], None, "competitor:news"), news)[0] == "keep"
    assert decide(card(["filing"], "cielo"), news)[0] == "keep"


def test_a_card_stored_under_a_merged_id_keeps_its_company(monkeypatch):
    from scripts.press_subject_cleanup import decide
    monkeypatch.setattr(entities, "_canonical_ids", lambda: {"itau-unibanco": "itau"})
    assert decide({"kind": "news_corroborated", "entity": "itau-unibanco", "source_ids": ["a"]}, {"a": {"itau"}})[0] == "keep"
