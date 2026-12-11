"""#405 — "Quais foram os principais sinais regulatórios desta semana?" on /exec Ask.

Live 12-10 the question was ranked topically: "sinais" matched the thematic/ecosystem boilerplate
("os sinais citados são a evidência"), so fund/rate cards filled the pool, chips pointed at a CVM
dataset landing page labelled "Sinal de mercado", and percentages kept English decimals.
"""
from __future__ import annotations

from src.dashboard import agent_ask as aa
from src.synth import synthesize

Q = "Quais foram os principais sinais regulatórios desta semana?"
LANDING = "https://dados.cvm.gov.br/dataset/fi-cad"
ACT_URL = "https://www.bcb.gov.br/estabilidadefinanceira/exibenormativo?tipo=Resolu%C3%A7%C3%A3o%20BCB&numero=901"


def _reg(i: int, date: str, **kw):
    c = {"id": f"regulatory-res-bcb-{i}", "kind": "regulatory_lifecycle", "date": date,
         "entity": None, "entity_label": "Regulatório", "subject_label": f"Regulatório · Resolução BCB {i}",
         "lenses": ["regulatory"], "topics": ["regulacao"], "threat_score": 0.25,
         "narrative": f"Radar regulatório — Resolução BCB {i}. O BCB publicou a Resolução BCB nº {i} "
                      "sobre gerenciamento de riscos de instituições de pagamento.",
         "citations": [{"url": ACT_URL.replace("901", str(i)), "source": "BCB",
                        "title": f"Resolução BCB {i} — norma oficial (BCB)", "canonical": True}]}
    c.update(kw)
    return c


def _thematic(date: str = "2026-12-10"):
    # entity-less rollup with the "sinais" boilerplate and only dataset landing pages as sources
    return {"id": "thematic-funds", "kind": "thematic", "date": date, "entity": None,
            "entity_label": "Sinal de mercado", "subject_label": "Tema · Fundos",
            "lenses": ["funds", "regulatory"], "topics": ["fundos", "regulacao"], "threat_score": 0.9,
            "is_alert": True,
            "narrative": "Corrente setorial — fundos: variação patrimonial de 75.62% em fundo acompanhado. "
                         "Índice agregado — os sinais citados são a evidência; sinais regulatórios indiretos.",
            "citations": [{"url": LANDING}, {"url": "https://dados.cvm.gov.br/dataset/fi-doc-inf_diario"}]}


def _feed():
    return [_reg(901, "2026-12-09"), _reg(902, "2026-12-10"), _reg(700, "2026-11-20"), _thematic()]


# --- (1) grounding: the week's regulatory acts, not market rollups -----------------------------

def test_regulatory_week_question_grounds_on_the_windows_regulatory_cards_only():
    cards, mode = aa.select_grounding(Q, _feed(), with_mode=True)
    ids = [c["id"] for c in cards]
    assert mode == "reg-digest"
    assert set(ids) == {"regulatory-res-bcb-901", "regulatory-res-bcb-902"}   # 700 is out of window
    assert "thematic-funds" not in ids


def test_regulatory_digest_includes_sector_events_and_enforcement():
    feed = {"feed": [_reg(901, "2026-12-09")],
            "sector_events": [{"id": "sector_event:fintech:x", "industry": "fintech", "date": "2026-12-08",
                               "title": "Comunicado nº 1", "severity": "high", "sources": [
                                   {"kind": "official", "source": "BCB", "title": "Comunicado nº 1",
                                    "date": "2026-12-08", "url": "https://www.bcb.gov.br/x?tipo=Comunicado&numero=1"}]}],
            "enforcement": [{"id": "enf:x", "date": "2026-12-07", "authority": "BCB", "kind": "sancao",
                             "label": "Instituição X", "title": "Sanção", "severity": "medium",
                             "sources": [{"kind": "official", "label": "BCB", "title": "Ato 2",
                                          "date": "2026-12-07", "url": "https://www.bcb.gov.br/x?tipo=Ato&numero=2"}]}]}
    pool = feed["feed"] + aa.sector_event_cards(feed) + aa.enforcement_cards(feed)
    cards, mode = aa.select_grounding(Q, pool, with_mode=True)
    assert mode == "reg-digest"
    assert {c["id"] for c in cards} == {"regulatory-res-bcb-901", "sector_event:fintech:x", "enf:x"}


def test_named_act_change_and_distress_questions_are_not_a_regulatory_digest():
    assert not aa.regulatory_digest_intent("O que muda com a Resolução BCB 901 esta semana?")
    assert not aa.regulatory_digest_intent("o que o BCB mudou na regulação de bancos?")
    assert not aa.regulatory_digest_intent("Houve mudança regulatória no setor de apostas?")
    assert aa.regulatory_digest_intent("Quais as novas normas recentes?")
    assert aa.select_grounding("Quem entrou em falência regulatória esta semana?", _feed(),
                               with_mode=True)[1] == "topical"


def test_no_regulatory_card_in_window_declines_without_model_or_kb():
    feed = {"feed": [_thematic(), _reg(700, "2026-11-20")]}
    calls: list = []
    out = aa.answer(Q, feed=feed, converser=lambda *a, **k: calls.append(a) or "x [thematic-funds]",
                    kb_retrieve=lambda q: calls.append(q) or [{"id": "kb:0", "subject": "lei antiga"}])
    assert out["grounded"] is False and out["reason"] == "no-grounding" and calls == []


# --- (2)+(3) citations: never a landing page, always a distinguishing label ---------------------

def test_citation_strips_dataset_landing_pages_and_carries_a_label():
    cards = [aa._compact_card(_thematic()), aa._compact_card(_reg(901, "2026-12-09"))]
    cits = {c["id"]: c for c in aa.validate_citations("a [thematic-funds] b [regulatory-res-bcb-901]", cards)}
    th = cits["thematic-funds"]
    assert th["url"] is None and th["sources"] == []          # landing pages never stand in
    assert th["title"] == "Tema · Fundos" and th["label"] == "Tema · Fundos · 10/12/2026"
    reg = cits["regulatory-res-bcb-901"]
    assert reg["url"].startswith("https://www.bcb.gov.br/") and reg["publisher"] == "BCB"
    assert reg["label"] == "Regulatório · Resolução BCB 901 · BCB · 09/12/2026"
    assert reg["date"] == "2026-12-09" and reg["date_br"] == "09/12/2026"


def test_citation_links_the_official_act_over_a_news_mirror_and_names_it():
    card = {"id": "cand-bcb:Comunicado:7", "kind": "regulatory_fusion", "date": "2026-12-04", "entity": None,
            "entity_label": "Regulatório", "subject_label": "Regulatório", "narrative": "BCB comunicado",
            "citations": [{"url": "https://news.google.com/rss/articles/abc", "label": "Portal"},
                          {"url": "https://www.bcb.gov.br/x?tipo=Comunicado&numero=7"}]}
    (c,) = aa.validate_citations("x [cand-bcb:Comunicado:7]", [aa._compact_card(card)])
    assert c["url"] == "https://www.bcb.gov.br/x?tipo=Comunicado&numero=7"
    assert c["title"] == "Comunicado 7" and c["publisher"] == "BCB"


def test_kb_citation_never_links_a_landing_page():
    (c,) = aa.validate_citations("x [kb:0]", [], [{"id": "kb:0", "title": "Doc", "url": LANDING, "date": "2026-12-01"}])
    assert c["url"] is None and c["sources"] == [] and c["label"] == "Doc · 01/12/2026"


def test_sector_event_citations_keep_publisher_title_and_date():
    feed = {"sector_events": [{"id": "sector_event:fintech:x", "industry": "fintech", "date": "2026-12-08",
                               "sources": [{"kind": "official", "source": "BCB", "title": "Comunicado nº 1",
                                            "date": "2026-12-08", "url": "https://www.bcb.gov.br/x"}]}]}
    (card,) = aa.sector_event_cards(feed)
    assert card["citations"] == [{"url": "https://www.bcb.gov.br/x", "label": "BCB",
                                  "title": "Comunicado nº 1", "date": "2026-12-08"}]


def test_citation_on_a_card_that_cannot_carry_the_claim_is_dropped():
    cards = [aa._compact_card(_thematic()), aa._compact_card(_reg(901, "2026-12-09"))]
    text = ("- A CVM divulgou comunicados sobre incidentes cibernéticos em corretoras [thematic-funds].\n"
            "- O BCB publicou a Resolução BCB nº 901 sobre gerenciamento de riscos [regulatory-res-bcb-901].\n"
            "- A Resolução BCB nº 555 entrou em vigor [regulatory-res-bcb-901].")
    out = aa.drop_unsupported_citations(text, cards)
    assert "[thematic-funds]" not in out                               # no shared content
    assert out.count("[regulatory-res-bcb-901]") == 1                  # act 555 ≠ card's act 901
    assert "cibernéticos em corretoras." in out                        # claim kept, uncited


# --- (4) numbers in pt-BR -----------------------------------------------------------------------

def test_answer_percentages_are_pt_br_and_act_numbers_untouched():
    assert aa.br_percentages("variação de 75.62% e 561.36 % pela MP 1.394 (1.234 cotas)") == \
        "variação de 75,62% e 561,36 % pela MP 1.394 (1.234 cotas)"


def test_end_to_end_regulatory_week_answer():
    feed = {"feed": _feed()}
    seen: dict = {}

    def conv(user, system=None, max_tokens=0):
        seen["user"] = user
        return ("- O BCB publicou a Resolução BCB nº 902 sobre gerenciamento de riscos [regulatory-res-bcb-902].\n"
                "- A CVM divulgou incidentes cibernéticos de corretoras, alta de 75.62% [thematic-funds].")
    out = aa.answer(Q, feed=feed, converser=conv)
    assert "thematic-funds" not in seen["user"]                         # never grounded on it
    assert [c["id"] for c in out["citations"]] == ["regulatory-res-bcb-902"]
    assert "75,62%" in out["answer"] and "75.62%" not in out["answer"]


def test_synth_prompt_formats_pct_change_pt_br():
    assert synthesize._pct_br(75.62) == "75,62%"
    assert synthesize._pct_br("n/d") == "n/d"
    assert "pct_change=106,52%" in synthesize._one_line({"fund_name": "Fundo X", "pct_change": 106.52})


# --- (5) #413 entity match: a citation must be about the institution the sentence names ---------

def _distress(ent: str, label: str, kind: str = "liquidacao") -> dict:
    return aa._compact_card({"id": f"distress:{ent}:{kind}", "entity": ent, "entity_label": label,
                             "entities": [ent], "date": "2026-12-01",
                             "narrative": f"{label}: Liquidação extrajudicial (desde 2026-11-20). Ato do BCB"})


def test_citation_to_another_institutions_card_is_dropped_despite_shared_words():
    cards = [_distress("banco_alfa", "Banco Alfa"), _distress("banco_beta", "Banco Beta")]
    text = "O Banco Alfa está em liquidação extrajudicial [distress:banco_alfa:liquidacao] [distress:banco_beta:liquidacao]."
    out = aa.drop_unsupported_citations(text, cards)
    assert "[distress:banco_alfa:liquidacao]" in out
    assert "[distress:banco_beta:liquidacao]" not in out
    assert "liquidação extrajudicial" in out                     # claim kept, never re-pointed


def test_citation_naming_both_institutions_keeps_each_card():
    cards = [_distress("banco_alfa", "Banco Alfa"), _distress("banco_beta", "Banco Beta")]
    text = ("O Banco Alfa e o Banco Beta estão em liquidação extrajudicial "
            "[distress:banco_alfa:liquidacao] [distress:banco_beta:liquidacao].")
    assert aa.drop_unsupported_citations(text, cards) == text


def test_card_listing_the_named_institution_is_kept():
    group = aa._compact_card({"id": "grupo-gama:1", "entity": "grupo_gama", "entity_label": "Grupo Gama",
                              "entities": ["grupo_gama", "banco_alfa"],
                              "narrative": "Grupo Gama anuncia reorganização societária do conglomerado"})
    cards = [group, _distress("banco_alfa", "Banco Alfa")]
    text = "O Banco Alfa passa por reorganização societária no conglomerado [grupo-gama:1]."
    assert aa.drop_unsupported_citations(text, cards) == text


def test_untracked_institution_is_matched_by_its_legal_name():
    untracked = aa._compact_card({"id": "distress:cnpj:00000001:liquidacao", "entity": None,
                                  "entity_label": "Delta Sociedade de Crédito S.A.", "entities": [],
                                  "narrative": "Delta Sociedade de Crédito S.A.: Liquidação extrajudicial"})
    cards = [untracked, _distress("banco_beta", "Banco Beta")]
    text = ("A Delta Sociedade de Crédito S.A. está em liquidação extrajudicial "
            "[distress:banco_beta:liquidacao] [distress:cnpj:00000001:liquidacao].")
    out = aa.drop_unsupported_citations(text, cards)
    assert "[distress:cnpj:00000001:liquidacao]" in out and "[distress:banco_beta:liquidacao]" not in out


def test_sentence_naming_no_institution_keeps_the_word_overlap_rule():
    cards = [_distress("banco_alfa", "Banco Alfa"), _distress("banco_beta", "Banco Beta")]
    text = "Duas instituições estão em liquidação extrajudicial [distress:banco_beta:liquidacao]."
    assert aa.drop_unsupported_citations(text, cards) == text
