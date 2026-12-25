"""#417: o que aconteceu / por que importa / o que considerar, and a score its own inputs explain."""
from __future__ import annotations

import copy

import pytest

from src.dashboard import watchlist, weekly_digest
from src.synth import card_brief as B
from src.synth import lambda_handler

TODAY = "2026-12-20"


def news(title, i="n1", pub="Jornal", **kw):
    return {"id": i, "_lens": "news", "kind": "news", "title": title, "publisher": pub, "published": TODAY,
            "date": TODAY, "url": f"https://ex.com/{i}", "is_new": True, **kw}


def fund(**kw):
    return {"id": "f1", "_lens": "inf_diario", "fund_name": "ALFA RENDA FIXA", "admin": "BANCO ALFA S.A.", "pl": 133_400_000, "prev_value": 20_200_000,
            "pct_change": 560.0, "date": TODAY, "url": "https://ex.com/f1", "is_new": True, **kw}


def test_a_fund_move_alone_never_makes_its_manager_a_high_threat():
    b = B.build([fund()], today=TODAY, label="Banco Alfa")
    assert b["score"] < 0.4 and b["why"] is None
    assert "fundo" in b["score_line"] and "baixa" in b["score_line"]


def test_the_event_sets_the_score_not_the_biggest_percentage():
    leak = B.build([fund(), news("Banco Alfa expõe dados de 470 mil chaves Pix")], today=TODAY, label="Banco Alfa")
    assert leak["score"] >= B.HIGH and leak["factors"]["event"] == "leak"
    assert "vazamento" in leak["score_line"] and "alta" in leak["score_line"]
    assert leak["why"] and leak["consider"].endswith("?")


@pytest.mark.parametrize("title,event", [
    ("Banco Alfa nega vazamento de dados de clientes", "denied"),
    ("Idoso cai em golpe e Banco Alfa é condenado a pagar R$ 10 mil", "claim"),
    ("Banco Alfa aprova recompra de até 10% das ações", "buyback"),
    ("Banco Alfa desiste de licença em Portugal e encerra operação", "exit"),
    ("Pesquisa: maioria é a favor da proibição das bets", "debate"),
    ("Banco Central muda regras do Pix e cria limite noturno", "rule"),
    ("Banco Alfa renova patrocínio com torneio", "pr"),
    ("O que pensa o CEO do Banco Alfa sobre o Brasil", "other"),
])
def test_event_types(title, event):
    assert B.event_of(title)[0] == event


def test_no_rule_means_no_why_and_no_question():
    b = B.build([news("Banco Alfa aparece em estudo da consultoria")], today=TODAY, label="Banco Alfa")
    assert b["why"] is None and b["consider"] is None and b["why_basis"] == "unsupported"
    assert B.NO_WHY in B.as_text(b)


def test_the_why_never_comes_from_the_model():
    calls = []
    B.build([news("Banco Alfa lança cartão global")], today=TODAY, label="Banco Alfa", ask=lambda p, s: calls.append(p))
    assert calls == []


def test_a_headline_about_someone_else_gets_no_claim_about_this_company():
    b = B.build([news("Rival do Banco Alfa, Beta lança cartão")], today=TODAY, label="Banco Alfa")
    assert b["why"] is None


def test_no_text_the_rules_write_is_investment_advice():
    import inspect
    import re

    text = B.fold(inspect.getsource(B._rule_why) + inspect.getsource(B._act_why) + " ".join(e[4] for e in B.EVENTS))
    assert not re.search(r"\b(compre|venda seu|invista|recomendamos|vale comprar)\b", text)


def test_an_sec_translation_with_a_new_number_is_dropped():
    s = {"id": "s1", "_lens": "sec", "ticker": "ALFA", "form": "6-K", "company": "Alfa Holdings", "filed": TODAY,
         "text": "Alfa announced a net income of US$ 10 million for the quarter ended in September.", "is_new": True,
         "url": "https://sec.gov/x"}
    b = B.build([s], today=TODAY, label="Alfa", ask=lambda p, q: "A Alfa anunciou lucro de US$ 99 milhões.")
    assert "99" not in b["what"]


def _card(**kw):
    return {"id": "c1", "date": TODAY, "run_date": TODAY, "kind": "entity_fusion", "entity": "alfa", "entity_label": "Banco Alfa",
            "is_alert": True, "threat_score": 0.8, "threat_factors": {"signal": 1}, "threat_score_note": "estimated_v1",
            "narrative": "Texto [1] https://ex.com/a", "citations": [{"url": "https://ex.com/a"}], "source_ids": ["n1"], **kw}


def test_attach_leaves_narrative_and_citations_alone_and_keeps_the_old_score():
    c = _card()
    before = copy.deepcopy(c)
    B.attach(c, [news("Banco Alfa lança cartão global")], meta={"display_name": "Banco Alfa"})
    B.attach(c, [news("Banco Alfa lança cartão global")], meta={"display_name": "Banco Alfa"})   # idempotent
    assert (c["narrative"], c["citations"]) == (before["narrative"], before["citations"])
    assert c["score_v1"]["threat_score"] == 0.8 and c["threat_score_note"] == "event_v2"
    assert c["brief"]["citations"] == [{"url": "https://ex.com/n1", "label": "Jornal"}]


def _briefed(i, title, date=TODAY, **kw):
    return B.attach(_card(id=i, date=date, run_date=date, source_ids=[i], **kw), [news(title, i, published=date)],
                    meta={"display_name": "Banco Alfa"})


def test_finish_marks_what_reaches_hoje_and_groups_one_story():
    a = _briefed("a", "Banco Alfa expõe dados de 470 mil chaves Pix")
    b = _briefed("b", "Falha no Banco Alfa expõe dados de 470 mil chaves Pix de clientes")
    quiet = _briefed("q", "Banco Alfa aparece em estudo")
    index = _card(id="s", kind="silence", source_ids=[], threat_factors={"overrun_ratio": 6.1},
                  index_facts={"days_since_last": 17, "mean_gap_days": 2.8})
    thread = _card(id="t", latest_dev_id="a", latest_dev_date=TODAY)
    B.finish([a, b, quiet, index, thread])
    assert [c["hoje"] for c in (a, b, quiet, index)] == [True, True, False, False]
    assert a["story"] == b["story"] == thread["story"]
    assert thread["brief"]["what"] == a["brief"]["what"] and "17 dias" in index["brief"]["what"]
    assert len(B.one_per_story([a, b, thread])) == 1


def test_push_and_digest_follow_hoje_once_there_are_briefs_and_is_alert_before():
    a, q = _briefed("a", "Banco Alfa expõe dados de 470 mil chaves Pix"), _briefed("q", "Banco Alfa aparece em estudo")
    B.finish([a, q])
    import datetime as dt

    now = dt.date.fromisoformat(TODAY)
    assert watchlist.watch_events({"feed": [a, q]}, ["alfa"], now=now) == [("watch", "a")]
    part = watchlist.digest_part({"feed": [a, q], "entities": []}, ["alfa"], today=TODAY)
    assert len(part["lines"]) == 1 and "Por que importa" in part["lines"][0]
    old = [_card(id="x"), _card(id="y")]
    assert len(watchlist.watch_events({"feed": old}, ["alfa"], now=now)) == 2
    assert "Por que" not in watchlist.digest_part({"feed": old, "entities": []}, ["alfa"], today=TODAY)["lines"][0]
    line = weekly_digest._priority_lines([{"so_what": "Alerta", "entity_label": "Banco Alfa", "brief": a["brief"]}])[0]
    assert "Por que importa" in line and "O que considerar" in line


@pytest.mark.parametrize("flag", ["0", "1"])
def test_the_switch(monkeypatch, flag):
    """Off: the stored card is exactly the old one."""
    from src.dashboard import feed_builder

    monkeypatch.setenv("ONCA_CARD_BRIEF", flag)
    written = []
    cand = {"id": "c1", "kind": "entity_fusion", "entity": "alfa", "is_alert": True, "threat_score": 0.8,
            "threat_factors": {"signal": 1}, "sources": [news("Banco Alfa lança cartão global")]}
    monkeypatch.setattr(lambda_handler.digest_io, "load_digest_from_event", lambda e: {"x": 1})
    monkeypatch.setattr(lambda_handler.candidates, "extract_candidates", lambda d, max_candidates: [cand])
    monkeypatch.setattr(lambda_handler.digest_io, "write_narrative", lambda r: written.append(copy.deepcopy(r)) or None)
    monkeypatch.setattr(lambda_handler, "_registry_entities", lambda: [{"entity_id": "alfa", "display_name": "Banco Alfa"}])
    monkeypatch.setenv("ONCA_SYNTH_USE_LLM", "false")
    monkeypatch.delenv("ONCA_DIGESTS_BUCKET", raising=False)
    lambda_handler.lambda_handler({}, None)
    card = written[0]
    assert ("brief" in card) == (flag == "1") and (card["threat_score"] == 0.8) == (flag == "0")
    item = feed_builder.build_feed([card])["feed"][0]
    assert ("brief" in item, "hoje" in item) == ((flag == "1"),) * 2
    assert "index_facts" not in item


def test_a_regulatory_card_leads_with_the_rule_not_with_a_deal_in_the_press():
    src = [news("Fundo Gama adquire participação na corretora Delta", "n1"), news("Banco Central muda regras do Pix", "n2")]
    assert B.build(src, today=TODAY, regulatory=True)["lead_id"] == "n2"


def test_an_act_that_does_not_say_what_it_does_is_never_red():
    act = {"id": "d1", "_lens": "dou", "kind": "regulatory", "title": "INSTRUÇÃO NORMATIVA SPA/MF Nº 32", "severity": "high",
           "date": TODAY, "is_new": True, "url": "https://in.gov.br/x"}
    b = B.build([act], today=TODAY, regulatory=True)
    assert b["why"] is None and b["score"] < B.HIGH


def test_a_name_made_of_common_words_still_owns_its_headline():
    b = B.build([news("Banco do Brasil lança cartão global")], today=TODAY, label="Banco do Brasil")
    assert b["score"] == 0.5 and b["why"]


def test_a_card_that_ties_two_groups_makes_them_one_story():
    cards = [_briefed(i, t) for i, t in (("a", "Banco Alfa expõe dados de 471 mil chaves"),
                                         ("b", "Regulador comunica incidente de segurança na empresa Alfa"),
                                         ("c", "Incidente de segurança na Alfa expõe dados de chaves"))]
    B.finish(cards)
    assert len({c["story"] for c in cards}) == 1


def test_a_fund_card_speaks_to_whoever_runs_similar_funds():
    b = B.build([news("ABCD11 tem inquilino inadimplente")], today=TODAY, label="ABCD11", vehicle=True)
    assert "inadimplência" in b["score_line"] and b["why"] and b["consider"]
    assert B.build([news("ABCD11 tem inquilino inadimplente")], today=TODAY, label="Banco Alfa")["why"] is None


def test_a_filing_without_a_title_does_not_break_a_fund_card():
    f = {"id": "x1", "_lens": "fatos", "company": "ABCD11 FII", "doc_type": "Fato Relevante", "subject": "Assembleia Geral",
         "date": TODAY, "is_new": True}
    assert B.build([f], today=TODAY, label="ABCD11", vehicle=True)["what"]


def test_the_source_list_starts_with_the_source_of_the_fact():
    """On 49 of 157 real cards the longer text had not cited it."""
    from pathlib import Path

    site = Path(__file__).resolve().parents[1] / "src/dashboard/site"
    assert "f.brief.citations) || []).concat(f.citations" in (site / "v2/app.js").read_text()
    assert "c.brief.citations) || []).concat(c.citations" in (site / "sample/index.html").read_text()


def test_a_company_is_recognised_by_its_other_names():
    meta = {"display_name": "Alfa Malls", "aliases": ["ABCD11", "ALFA MALLS FII"], "industries": ["real-estate-funds"]}
    c = B.attach(_card(entity="abcd11"), [news("ABCD11 confirma pagamento de dividendos")], meta=meta)
    assert c["brief"]["why"] and c["threat_score"] == 0.4
    c = B.attach(_card(), [news("BetaBank lança cartão global")], meta={"display_name": "Alfa Holdings", "aliases": ["BETABANK"]})
    assert c["brief"]["why"] and c["threat_score"] == 0.5


def test_one_weekly_priority_per_brand():
    from src.synth import executive

    cards = [_briefed(i, t, entity_label=lab) for i, t, lab in (
        ("a", "Banco Alfa expõe dados de chaves Pix", "Alfa"), ("b", "Banco Alfa lança cartão global", "Alfa Brasil"))]
    cards[1]["entity"] = "alfa-brasil"
    B.finish(cards)
    top = executive.build_executive({"feed": cards, "run_date": TODAY, "dates": [TODAY]})["cso"]["weekly"]["by_industry"]["__all__"]["top_priorities"]
    assert len(top) == 1 and top[0]["brief"]["why"]
