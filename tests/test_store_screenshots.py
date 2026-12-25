"""#432: the store pictures show official acts, never a named company's trouble."""
from scripts import store_screenshots as s

ACT = {"id": "a", "kind": "regulatory_fusion", "entity": None, "brief": {"why": "Muda uma regra."}, "threat_score": 0.8}


def _co(event, score):
    return {"id": event, "kind": "news", "entity": "acme", "entity_label": "Acme", "threat_factors": {"event": event}, "threat_score": score}


def _feed():
    return {"feed": [ACT, _co("leak", 0.9), _co("product", 0.4), _co("product", 0.7), _co("leak", 0.2), {**ACT, "id": "b", "brief": None}],
            "entities": [{"label": "Inter"}], "entity_attrs": {"beta": {"label": "Banco Beta"}, "x": None},
            "distress": [{"entity": "acme"}], "swot": {"acme": {}},
            "executive": {"silence": [1], "flow": [{"trigger": "distress", "title": "Sinal de insolvência — Acme"},
                                                    {"trigger": "evento_setorial", "title": "Evento setorial"}]},
            "product_radar": {"as_of": "x", "events": [1], "alerts": [1]}}


def test_only_acts_and_ordinary_company_news_below_the_alert_band_stay():
    out = s.neutral(_feed())
    assert [(c["id"], c["threat_score"]) for c in out["feed"]] == [("a", 0.8), ("product", 0.4)]


def test_sections_that_list_companies_under_a_problem_are_emptied_and_the_input_is_untouched():
    f = _feed()
    out = s.neutral(f)
    assert out["distress"] == [] and out["swot"] == {}
    assert [i["trigger"] for i in out["executive"]["flow"]] == ["evento_setorial"] and out["executive"]["silence"] == []
    assert out["product_radar"] == {"as_of": "x", "events": [], "alerts": []}
    assert f["distress"] and len(f["executive"]["flow"]) == 2 and f["product_radar"]["alerts"]


def test_a_company_name_left_on_screen_is_found_as_a_whole_word():
    names = s.company_names(_feed())
    assert names == {"Inter", "Banco Beta", "Acme"}
    assert s.named("Sinal de insolvência — Acme\nPico no app do Inter", names) == ["Acme", "Inter"]
    assert s.named("Padrões internacionais, Internacional, inter", names) == []
    assert s.named("Novo desde a sua última visita", {"Novo"}) == []
    assert s.named("Novo desde a sua última visita\nNovo lança cartão", {"Novo"}) == ["Novo"]
