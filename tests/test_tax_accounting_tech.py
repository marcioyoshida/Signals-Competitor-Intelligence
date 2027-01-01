"""#434: the industry "Tecnologia fiscal e contábil" — taxonomy gate, sources, classifier, names."""
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.dashboard import tenant_config as tc
from src.ingest import cgibs, dou, federal_acts, registry, trade_press
from src.synth import entities, entity_registry, regulatory

S = "tax-accounting-tech"

_PAGE = """
<div id="accordion-1" class="panel-group"><h3 class="panel-title">RESOLUÇÃO CGIBS Nº 6, DE 30 DE ABRIL DE 2026</h3>
<p><a href="/upload/arquivos/202604/30084927-res-6.pdf" download="">Res CGIBS N 6 <small>(.pdf 2,76 MBytes)</small></a></p>
<p><strong>Regulamenta o Imposto sobre Bens e Serviços (IBS) e dá outras providências.</strong></p>
<p>Publicado e disponibilizado no site do CGIBS em 30/04/2026</p></div>
<div id="accordion-2" class="panel-group"><h4 class="panel-title">RESOLUÇÃO CGIBS Nº 23, DE 02 DE DEZEMBRO DE 2026</h4>
<p><strong><a href="/upload/arquivos/202612/02165956-r23.pdf">Resolucao CGIBS n 23 2026 (.pdf 589,21 KBytes)</a></strong></p>
<p><strong>Altera a Resolução CGIBS nº 6, que regulamenta o Imposto sobre Bens e Serviços (IBS).</strong></p></div>
<div id="accordion-3" class="panel-group"><h4 class="panel-title">RESOLUÇÃO CGIBS Nº 24, DE 02 DE DEZEMBRO DE 2026</h4>
<p><strong><a href="/upload/arquivos/202612/02165955-r24.pdf">Resolucao CGIBS n 24 2026</a><br></strong></p>
<p><strong>Dispõe sobre o procedimento das licitações e contratações do Comitê Gestor.</strong></p></div>
<div id="accordion-4" class="panel-group"><p><a href="/upload/arquivos/202612/02165955-r24.pdf">RESOLUÇÃO CGIBS Nº 24, DE 02 DE DEZEMBRO DE 2026</a></p></div>
"""
_RSS = """<rss><channel><item><title><![CDATA[Receita Federal e Comitê Gestor ampliam prazo para pagar CBS e IBS]]></title>
<link><![CDATA[https://www.cgibs.gov.br/ampliam-prazo]]></link><dc:date>2026-12-16T13:41:00Z</dc:date>
<description><![CDATA[Novo prazo vale de janeiro a outubro de 2027.]]></description></item>
<item><title><![CDATA[Comitê Gestor publica portaria e instala Comissão de Ética]]></title>
<link><![CDATA[https://www.cgibs.gov.br/etica]]></link><dc:date>2026-12-22T17:49:00Z</dc:date></item>
<item><title><![CDATA[Prazo novo]]></title><link>https://evil.example/x</link><dc:date>2026-12-22T17:49:00Z</dc:date></item>
</channel></rss>"""


# --- not offered to anyone --------------------------------------------------------------------
def test_the_industry_exists_but_cannot_be_sold_or_granted():
    assert entity_registry.INDUSTRIES[S]["display_name"] == "Tecnologia Fiscal e Contábil"
    assert S in tc.NOT_READY_INDUSTRIES and tc.band_of(S) is None and S not in tc.ENTRY_INDUSTRIES
    assert not any(tc.module_allowed(t, S) for t in tc.STOREFRONT_TIERS)
    from infra import identity
    assert S not in identity.INDUSTRY_GROUPS


# --- CGIBS reader -----------------------------------------------------------------------------
def test_cgibs_keeps_tax_rules_and_drops_its_internal_business():
    acts = {a["id"]: a for a in cgibs.parse_resolucoes(_PAGE)}
    assert set(acts) == {"cgibs:resolucao-6-2026", "cgibs:resolucao-23-2026"}   # 24 = tenders, both panels
    a = acts["cgibs:resolucao-23-2026"]
    assert a["text"].startswith("Altera a Resolução") and a["date"] == "2026-12-02"  # date from the upload path
    assert a["url"] == "https://cgibs.gov.br/upload/arquivos/202612/02165956-r23.pdf"
    assert [n["title"] for n in cgibs.parse_rss(_RSS)] == ["Receita Federal e Comitê Gestor ampliam prazo para pagar CBS e IBS"]


def test_cgibs_lookback_and_classification():
    pages = {cgibs.RESOLUCOES_URL: _PAGE, cgibs.RSS_URL: _RSS}
    acts = federal_acts.annotate(cgibs.fetch_recent(30, fetcher=pages.__getitem__, today=dt.date(2026, 12, 25)))
    assert [a["date"] for a in acts] == ["2026-12-16", "2026-12-02"]
    assert all(a["industries"] == [S] for a in acts)


def test_cgibs_layout_change_is_an_error_not_an_empty_day():
    with pytest.raises(RuntimeError):
        cgibs.fetch_recent(fetcher=lambda u: "<html>manutenção</html>")


# --- Diário Oficial ---------------------------------------------------------------------------
_RFB = "Ministério da Fazenda/Secretaria Especial da Receita Federal do Brasil"


def _act(organ, doc_type, section="DO1", **kw):
    return {"organ": organ, "doc_type": doc_type, "section": section, "kind": "regulatory", "source": "DOU", **kw}


def test_tax_issuers_apply_to_the_tax_phrases_only():
    scopes = registry.dou_topic_organs()
    joint = _act(_RFB, "Ato")
    assert dou._organ_in_scope(_RFB, scopes["Imposto sobre Bens e Serviços"], joint)
    assert not dou._organ_in_scope(_RFB, scopes["instituições financeiras"], joint)
    regional = _RFB + "/Secretaria-Adjunta/Superintendência Regional da Receita Federal do Brasil 6ª Região Fiscal"
    assert not dou._organ_in_scope(regional, scopes["Imposto sobre Bens e Serviços"], _act(regional, "Ato"))
    cfc = "Entidades de Fiscalização do Exercício das Profissões Liberais/Conselho Federal de Contabilidade"
    phrase = "Conselho Federal de Contabilidade"
    assert dou._organ_in_scope(cfc, scopes[phrase], _act(cfc, "Norma Complementar"))
    assert not dou._organ_in_scope(cfc, scopes[phrase], _act(cfc, "Aviso", section="DO3"))


def test_split_payment_reaches_the_new_industry_and_the_payment_sectors():
    want = {S, "banking", "acquiring", "fintech"}
    # ATO TÉCNICO CONJUNTO 17, DOU 2026-12-21 (search snippet: the highlight splits the phrase)
    act = _act("Ministério da Fazenda/Secretaria-Adjunta/Subsecretaria de Arrecadação, Cadastros e Atendimento",
               "Ato Declaratório", title="ATO TÉCNICO CONJUNTO RFB/SUARA/CGIBS/DIRETORIA-EXECUTIVA Nº 17, DE 17 DE DEZEMBRO DE 2026",
               text="Aprova documentação que especifica, referente a procedimentos e padrões operacionais aplicáveis à "
                    "Plataforma Pública do Split ... Payment.")
    assert dou._organ_in_scope(act["organ"], registry.dou_topic_organs()["split payment"], act)
    assert set(federal_acts.classify(act)["industries"]) == want
    assert set(registry.dou_topic_terms()["split payment"]) == want
    assert set(regulatory.industries_for_domain("Split payment", entity_registry.INDUSTRIES)) == want


def test_a_tax_act_is_not_a_banking_act():
    act = _act(_RFB, "Ato", title="ATO CONJUNTO RFB/CGIBS Nº 27, DE 22 DE DEZEMBRO DE 2026",
               text="Dispõe sobre os documentos fiscais eletrônicos do Imposto sobre Bens e Serviços.")
    assert federal_acts.classify(act)["industries"] == [S]
    assert federal_acts.industries_in("CBS News mostra síndrome IBS") == []


def test_tax_acts_come_last_in_the_full_text_budget():
    recs = [_act(_RFB, "Ato", url=f"t{i}", normative=True) for i in range(dou.FULL_TEXT_MAX_PER_RUN)]
    recs.append(_act("Secretaria de Prêmios e Apostas", "Portaria", url="spa"))
    seen: list[str] = []
    dou._attach_full_text(recs, lambda u: seen.append(u) or "")
    assert seen[0] == "spa" and len(seen) == dou.FULL_TEXT_MAX_PER_RUN


def test_an_industry_not_offered_only_uses_spare_slots():
    assert registry.NOT_OFFERED <= set(tc.NOT_READY_INDUSTRIES)
    from src.ingest import lambda_port as lp
    rows = [{"id": "t1", "query_kind": "sector", "industries": [S]},
            {"id": "b", "query_kind": "sector", "industries": ["banking"]},
            {"id": "t2", "query_kind": "sector", "industries": [S]},
            {"id": "both", "query_kind": "sector", "industries": [S, "banking"]}]
    assert [r["id"] for r in lp._sector_rows(rows)] == ["b", "both", "t1", "t2"]
    assert not registry.spare_slot_only({"industries": [S], "company": "Omie"})

    from src.synth import candidates
    def act(i, inds):
        return {"id": f"dou:{i}", "source": "DOU", "kind": "regulatory", "is_new": True, "severity": "high",
                "title": f"RESOLUÇÃO Nº {i}, DE 20 DE DEZEMBRO DE 2026", "text": "Estabelece regras.",
                "doc_type": "Resolução", "date": "2026-12-20", "industries": inds}
    digest = {"dou": {"items": [act(1, [S]), act(2, [S]), act(3, ["betting"])], "context": []}}
    one = candidates.extract_candidates(digest, max_candidates=2)
    assert one[0]["seed"]["industries"] == ["betting"] and len(one) == 2


# --- press ------------------------------------------------------------------------------------
def test_tax_words_open_the_news_gate_only_for_tax_companies():
    tax = frozenset({"omie"})
    assert trade_press._in_context("Omie prepara empresas para a nota fiscal do IBS", "Omie", tax)
    assert not trade_press._in_context("Nubank explica o imposto de renda", "Nubank", tax)
    assert not trade_press._in_context("Omie patrocina festival de música", "Omie", tax)


@pytest.mark.parametrize("title,eid,hit", [
    ("Synchro lança software fiscal para o split payment", "synchro", True),
    ("Shimano Synchro estreia no Tour de France", "synchro", False),
    ("Nibo compra startup de contabilidade", "nibo", True),
    ("Restaurante Nibo abre unidade em Pinheiros", "nibo", False),
    ("IOB: o que muda na tributação em 2027", "iob", True),
    ("IOB apresenta estudo sobre câncer de mama", "iob", False),
    ("Questor anuncia ERP com inteligência artificial", "questor", True),
])
def test_shared_names_need_a_tax_clue(title, eid, hit):
    assert entities._shared_brand_named(entities._SHARED_BRANDS[eid], {"title": title}) is hit


def test_tenant_feed_never_names_the_unoffered_industry():
    """A rule for every sector carries every industry tag; a tenant must not see this one."""
    import copy
    import json

    from src.dashboard.feed_builder import scope_feed_to_modules

    feed = {
        "run_date": "2026-12-25",
        "feed": [{"id": "a", "date": "2026-12-25", "narrative": "x", "citations": [],
                  "industries": ["banking", "fintech", "tax-accounting-tech"]},
                 {"id": "b", "date": "2026-12-25", "narrative": "y", "citations": [],
                  "industries": ["tax-accounting-tech"]}],
        "entities": [{"entity": "omie", "industries": ["fintech", "tax-accounting-tech"]},
                     {"entity": "sovos", "industries": ["tax-accounting-tech"]}],
        "entity_attrs": {"omie": {"industries": ["fintech", "tax-accounting-tech"]},
                         "sovos": {"industries": ["tax-accounting-tech"]}},
        "industries": [{"slug": "fintech"}, {"slug": "tax-accounting-tech"}],
        "industry_options": [{"slug": "fintech"}, {"slug": "tax-accounting-tech"}],
    }
    before = copy.deepcopy(feed)
    out = scope_feed_to_modules(feed, ["fintech"])
    assert "tax-accounting-tech" not in json.dumps(out)
    assert [c["id"] for c in out["feed"]] == ["a"]
    assert [e["entity"] for e in out["entities"]] == ["omie"]
    assert feed == before  # the shared feed is not edited in place
    # A tenant that does hold it (a named buyer with an explicit plan) still gets it.
    assert "tax-accounting-tech" in json.dumps(scope_feed_to_modules(feed, ["tax-accounting-tech"]))


# --- #458: found in the one-week review ------------------------------------------------------
_PAGE_458 = """
<div id="accordion-7" class="panel-group"><h4 class="panel-title">RESOLUÇÃO CGIBS Nº 27, DE 30 DE DEZEMBRO DE 2026</h4>
<p><a href="/upload/arquivos/202612/30132810-resolucao-cgibs-27-2026.pdf">Resolucao 27</a></p>
<p><strong>Altera a Resolução CGIBS nº 6, que regulamenta o Imposto sobre Bens e Serviços (IBS).</strong></p>
<p>Publicada e disponibilizada no site do CGIBS em 30/11/2026</p></div>
<div id="accordion-8" class="panel-group"><h4 class="panel-title">RESOLUÇÃO CGIBS Nº 25, DE 30 DE DEZEMBRO DE 2026</h4>
<p><a href="/upload/arquivos/202612/30132808-resolucao-cgibs-25-2026-remuneracao.pdf">Resolucao 25</a></p>
<p><strong>Institui as vantagens remuneratórias dos membros do Conselho Superior e dos servidores.</strong></p>
<p>Publicada e disponibilizada no site do CGIBS em 30/11/2026</p></div>
"""


def test_an_act_is_never_dated_before_it_was_signed():
    """The site says "de 30 de dezembro", "disponibilizada em 30/11": the upload path says 30/12."""
    acts = {a["id"]: a for a in cgibs.parse_resolucoes(_PAGE_458)}
    assert acts["cgibs:resolucao-27-2026"]["date"] == "2026-12-30"
    no_upload = _PAGE_458.replace("202612/30132810", "x")
    assert {a["id"]: a for a in cgibs.parse_resolucoes(no_upload)}["cgibs:resolucao-27-2026"]["date"] == "2026-12-30"
    assert cgibs._signed("RESOLUÇÃO CGIBS Nº 6, DE 30 DE ABRIL DE 2026") == "2026-04-30"
    assert cgibs._signed("RESOLUÇÃO CGIBS Nº 6, DE 31 DE FEVEREIRO DE 2026") is None


def test_the_committees_staff_pay_is_not_a_card():
    assert "cgibs:resolucao-25-2026" not in {a["id"] for a in cgibs.parse_resolucoes(_PAGE_458)}


def test_a_firewall_page_instead_of_rss_is_a_warning_not_zero_notices():
    rejected = "<html><head><title>Request Rejected</title></head><body>The requested URL was rejected.</body></html>"
    pages = {cgibs.RESOLUCOES_URL: _PAGE, cgibs.RSS_URL: rejected}
    acts = cgibs.fetch_recent(30, fetcher=pages.__getitem__, today=dt.date(2026, 12, 25))
    assert [a["id"] for a in acts] == ["cgibs:resolucao-23-2026"]       # the resolutions still count
    assert "not RSS" in cgibs.LAST_WARNING[0]
    assert "rejected" in cgibs.LAST_WARNING[0]
    cgibs.fetch_recent(30, fetcher={cgibs.RESOLUCOES_URL: _PAGE, cgibs.RSS_URL: _RSS}.__getitem__,
                       today=dt.date(2026, 12, 25))
    assert cgibs.LAST_WARNING == []                                     # cleared on the next good run


def test_a_cgibs_card_names_the_committee_not_the_diario_oficial():
    from src.synth import card_brief
    rec = {"source": "CGIBS", "organ": cgibs.ORGAN, "doc_type": "Resolução"}
    assert card_brief._organ(rec) == "O Comitê Gestor do IBS"
    assert card_brief._organ({"source": "CGIBS"}) == "O Comitê Gestor do IBS"
    assert card_brief._organ({"source": "DOU", "organ": "Atos do Poder Legislativo"}) == "O Diário Oficial"


def test_the_cgibs_warning_reaches_its_health_row():
    from src.ingest import lambda_port
    from src.ingest import source_health as sh
    import time as _time

    sh.reset()
    with lambda_port._source_budget(lambda_port.CGIBS_HEALTH_LABEL, _time.monotonic() + 60, 30):
        lambda_port._with_warning(lambda_port.CGIBS_HEALTH_LABEL, ["notices feed failed: x"], [])
    rec = sh.ledger()[lambda_port.CGIBS_HEALTH_LABEL]
    assert rec["last_error"] is None and rec["last_warning"] == "notices feed failed: x"
    assert next(s for s in registry.SOURCES if s.id == "cgibs").label == lambda_port.CGIBS_HEALTH_LABEL
