"""#414: resolution-regime questions (liquidação extrajudicial, intervenção, RAET) ground on the
distress store, and old KB documents never carry a present-tense status. Synthetic ids only."""
import datetime as dt

import pytest

from src.dashboard import agent_ask as aa

TODAY = dt.date.today()
OLD = "2016-04-30"


@pytest.mark.parametrize("q", [
    "Quais instituições estão em liquidação extrajudicial? Cite a fonte de cada uma.",
    "Algum banco entrou em liquidação este ano?",
    "O BCB decretou intervenção em alguma corretora?",
    "Quais bancos estão sob RAET?",
    "Houve cassação da autorização de alguma instituição?",
    "Quais instituições foram liquidadas em 2025?",
    "O Banco X está em recuperação judicial?",
])
def test_distress_status_questions_are_detected(q):
    assert aa.distress_intent(q)


@pytest.mark.parametrize("q", [
    "Como funciona a liquidação de pagamentos no Pix?",
    "A liquidação em D+1 muda o caixa das adquirentes?",
    "O que a intervenção cambial do BCB fez com o dólar?",
    "Qual o prazo de liquidação de boletos?",
    "O BC fez intervenção no câmbio essa semana?",
    "Houve intervenção no mercado de câmbio?",
])
def test_settlement_and_fx_questions_are_not_distress(q):
    assert not aa.distress_intent(q)


def _feed():
    return {"entities": [{"entity": "banco_alfa", "label": "Banco Alfa"}],
            "distress": [{"entity": "banco_alfa", "kind": "liquidacao_extrajudicial",
                          "label": "Liquidação extrajudicial", "first_seen": "2026-11-20",
                          "last_seen": "2026-11-20", "latest_title": "Ato do BCB"}],
            "feed": [{"id": "news:1", "entity": "banco_beta", "entity_label": "Banco Beta",
                      "date": "2026-12-01", "lenses": ["mercado"],
                      "narrative": "Banco Beta: imprensa cita liquidação extrajudicial de concorrente"}]}


def _run(q, kb):
    seen = {}

    def conv(user, system=None, max_tokens=700):
        seen["user"] = user
        return "O Banco Alfa está em liquidação extrajudicial [distress:banco_alfa:liquidacao_extrajudicial]."
    calls = []

    def kb_fn(query):
        calls.append(query)
        return kb
    r = aa.answer(q, feed=_feed(), converser=conv, kb_retrieve=kb_fn)
    return r, seen.get("user", ""), calls


def test_live_regime_question_never_grounds_on_an_old_report():
    stale = [{"id": "kb:0", "date": OLD, "title": "REF abr/2016",
              "subject": "instituições em liquidação extrajudicial: Banco Gama, Corretora Delta"}]
    r, user, _ = _run("Quais instituições estão em liquidação extrajudicial? Cite a fonte de cada uma.", stale)
    assert "Banco Gama" not in user and "kb:0" not in user      # the 2016 chapter never reaches the model
    assert "news:1" not in user                                  # news cards stay out (#33)
    assert [c["id"] for c in r["citations"]] == ["distress:banco_alfa:liquidacao_extrajudicial"]


def test_regime_question_keeps_a_recent_decree():
    recent = [{"id": "kb:0", "date": TODAY.isoformat(), "title": "Ato BCB — liquidação extrajudicial"}]
    _, user, calls = _run("O BCB decretou alguma liquidação extrajudicial este mês?", recent)
    assert calls and "kb:0" in user


def test_rj_question_still_never_sees_the_kb():
    _, _, calls = _run("Quem está em recuperação judicial?", [{"id": "kb:0", "date": TODAY.isoformat()}])
    assert calls == []


def test_stale_regime_snippets_are_dropped_from_any_question():
    sn = [{"id": "kb:0", "date": OLD, "subject": "o Banco Gama S.A. em liquidação extrajudicial desde 2015"},
          {"id": "kb:1", "date": OLD, "subject": "A Lei 6.024 define procedimentos; a resolução trata de capital"},
          {"id": "kb:2", "date": "2026-11-30", "subject": "o BCB decretou a liquidação extrajudicial da Corretora Delta"},
          {"id": "kb:3", "date": None, "subject": "instituição sob intervenção"},
          {"id": "kb:4", "date": "2015-01-01", "subject": "a liquidação de pagamentos no Pix ocorre em tempo real"}]
    kept = aa.drop_stale_regime_snippets(sn, today=dt.date(2026, 12, 11))
    assert [s["id"] for s in kept] == ["kb:1", "kb:2", "kb:4"]


def test_recent_snippets_drops_undated_and_old():
    sn = [{"id": "a", "date": OLD}, {"id": "b", "date": None}, {"id": "c", "date": "2026-12-01"}]
    assert [s["id"] for s in aa.recent_snippets(sn, today=dt.date(2026, 12, 11))] == ["c"]
