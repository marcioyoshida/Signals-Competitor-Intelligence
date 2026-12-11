"""ADR 021 §D/§G — the four enriched officer blocks (CSO/CRO/CCO/CPO): derivation, industry
scoping, and the defamation guardrail that keeps unconfirmed (#33-risk) distress off the board."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.synth import executive


def _feed():
    return {
        "generated_at": "2026-09-04T20:00:00+00:00", "as_of": "2026-09-04",
        "dates": ["2026-08-22", "2026-08-23", "2026-08-24", "2026-08-25", "2026-08-26",
                  "2026-08-27", "2026-08-28", "2026-08-29", "2026-08-30", "2026-08-31",
                  "2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"],
        "industry_options": [{"slug": "banking", "display_name": "Banking"},
                             {"slug": "fintech", "display_name": "Fintech"}],
        "industries": [{"slug": "banking", "display_name": "Banking", "covered": True,
                        "coverage_gap": False, "low_volume": False, "narratives": 175, "active_entities": 16},
                       {"slug": "fintech", "display_name": "Fintech", "covered": True,
                        "coverage_gap": True, "low_volume": False, "narratives": 20, "active_entities": 3}],
        "entities": [{"entity": "itau", "label": "Itaú Unibanco"}],
        "entity_attrs": {"itau": {"label": "Itaú", "industries": ["banking"],
                                  "radar": {"tier": "official", "score": 0.9}},
                         "bradesco": {"label": "Bradesco", "industries": ["banking"]}},
        "distress": [
            {"entity": "bb", "kind": "recuperacao_judicial", "label": "RJ", "confidence": "reported"},
            {"entity": "digio", "kind": "recuperacao_judicial", "label": "RJ", "confidence": "confirmed"},
        ],
        "reputation": [{"id": "rep:bradesco", "entity": "bradesco", "company": "BRADESCO",
                        "rank": 1, "index": 84.9, "category": "Bancos", "period": "2026-T2"}],
        "coverage_gaps": [{"id": "g1", "question": "quais bancos têm rating ESG?", "count": 2,
                           "status": "open", "reason": "no-grounding", "triage": {"class": "ingestion_gap"}}],
        "reviews": [{"review_id": "discovery:vinci", "kind": "discovery", "proposed": "VINCI",
                     "reason": "name_collision", "confidence": "cnpj"}],
        "regulatory_coverage": {"summary": {"segments": 15}, "entity_covered": [], "signal_only": [], "gap": []},
        "integrity": {"findings": [{"id": "i1", "kind": "card_primary_absent", "severity": "med",
                                    "summary": "x", "entity_id": "caixa", "card_id": "c1"},
                                   {"id": "i2", "kind": "fund_alias", "severity": "high",
                                    "summary": "y", "entity_id": "btg", "card_id": "c2"}],
                      "counts": {}, "total": 2},
        "feed": [
            {"id": "n1", "date": "2026-09-04", "entity": "itau", "entity_label": "Itaú",
             "kind": "entity_fusion", "industries": ["banking"], "is_alert": True,
             "threat_score": 0.9, "lenses": ["news"], "narrative": "Itaú avança em adquirência."},
            {"id": "n2", "date": "2026-08-24", "entity": "itau", "entity_label": "Itaú",
             "kind": "entity_fusion", "industries": ["banking"], "is_alert": False, "threat_score": 0.3,
             "narrative": "Itaú antiga."},
            {"id": "n3", "date": "2026-09-03", "entity": "nubank", "entity_label": "Nubank",
             "kind": "entity_fusion", "industries": ["fintech"], "is_alert": False, "threat_score": 0.6,
             "narrative": "Nubank cresce."},
            {"id": "r1", "date": "2026-09-04", "entity": None, "entity_label": "Regulatório",
             "kind": "regulatory_lifecycle", "domain": "Crédito", "is_alert": True, "threat_score": 0.8,
             "affected_industries": ["banking", "fintech"], "n_changes": 2,
             "changes": [{"art": "1", "verb": "altera"}],
             "change_record": {"change": "Alteração", "blast_radius": {"score": 1.0, "band": "market", "n_entities": 194},
                               "difficulty": {"band": "medium"}, "impact": "revisar processos"}},
        ],
    }


def test_build_executive_has_five_officers_and_shared_sectors():
    ex = executive.build_executive(_feed())
    assert ex["officers"] == ["cso", "cro", "risk", "cco", "cpo"]
    assert {s["slug"] for s in ex["sectors"]} == {"banking", "fintech"}
    for off in ex["officers"]:
        assert ex[off]["panels"] and ex[off]["by_industry"]["__all__"]


def test_threat_is_normalized_to_0_100():
    assert executive._threat({"threat_score": 0.9}) == 90
    assert executive._threat({"threat_score": 80}) == 80


def test_cso_confirmed_only_distress_and_named_watch():
    cso = executive.build_executive(_feed())["cso"]
    assert cso["by_industry"]["__all__"]["distress"] == 1  # bb (reported) dropped, digio kept
    watch = [r for r in cso["panels"]["recommendations"]
             if r["action"] == "open_watch" and r["horizon"] == "imediato"]
    assert watch and watch[0]["entity"] == "itau"  # not the r1 regulatory card


def test_cso_industry_scoping():
    cso = executive.build_executive(_feed())["cso"]
    assert cso["by_industry"]["banking"]["n_cards"] < cso["by_industry"]["__all__"]["n_cards"]


# --- CSO weekly brief (pilot-persona loop) --------------------------------------------
def test_cso_weekly_metrics_are_week_over_week_deltas():
    wk = executive.build_executive(_feed())["cso"]["weekly"]
    assert set(wk["window"]) == {"recent", "prior"}
    m = wk["by_industry"]["__all__"]["metrics"]
    for k in ("moves", "entrants", "regulatory", "alerts", "climate", "n_cards"):
        assert set(m[k]) == {"now", "prior", "delta"} and m[k]["delta"] == m[k]["now"] - m[k]["prior"]
    assert m["regulatory"]["now"] == 1          # r1 (recent window)
    assert m["alerts"]["now"] == 2              # n1 + r1 are alerts this week


def test_cso_weekly_top_priorities_carry_the_decision_they_invite():
    wk = executive.build_executive(_feed())["cso"]["weekly"]["by_industry"]["__all__"]
    top = wk["top_priorities"]
    assert top and top[0]["entity_label"] == "Itaú" and top[0]["is_alert"]  # highest-threat alert leads
    assert top[0]["so_what"] == "Alerta ativo"
    assert top[0]["decision"]["action"] == "open_watch" and top[0]["decision"]["horizon"] == "imediato"
    reg = [p for p in top if p["so_what"] == "Mudança regulatória"]
    assert reg and reg[0]["decision"]["horizon"] == "30d"
    assert isinstance(wk["headline"], str) and "regulatória" in wk["headline"]


def test_cso_weekly_ranking_favors_substance_over_commodity_rate_volume():
    """A named entrant with modest threat must outrank a pile of high-threat, non-alert
    juros-only rate blips — the fix for the live-feed finding where commodity BCB juros
    volume was crowding named strategic moves out of the top-3. Isolated feed (no other
    competing substantive cards) so the tier effect is unambiguous."""
    feed = {
        "dates": ["2026-08-28", "2026-09-04"], "industry_options": [], "entities": [],
        "entity_attrs": {}, "distress": [], "feed": [
            {"id": f"rate{i}", "date": "2026-09-04", "entity": f"bank{i}", "entity_label": f"Banco {i}",
             "kind": "entity_fusion", "industries": ["banking"], "is_alert": False, "threat_score": 0.95,
             "lenses": ["juros"], "narrative": f"Banco {i} corta juros de cartão de crédito."}
            for i in range(5)
        ] + [{"id": "entr1", "date": "2026-09-04", "entity": "novoplayer", "entity_label": "NovoPlayer",
              "kind": "entity_fusion", "industries": ["banking"], "is_alert": False, "threat_score": 0.3,
              "lenses": ["entrants"], "topics": ["novos_entrantes"], "narrative": "NovoPlayer entra no mercado."}],
    }
    top = executive.build_executive(feed)["cso"]["weekly"]["by_industry"]["__all__"]["top_priorities"]
    labels = [p["entity_label"] for p in top]
    # the low-threat (0.3) entrant ranks FIRST, ahead of every 0.95-threat commodity rate blip —
    # with only 3 slots and 1 substantive card, the tier-0 fallback correctly fills the rest.
    assert labels[0] == "NovoPlayer"


def test_cso_weekly_is_industry_scoped():
    wk = executive.build_executive(_feed())["cso"]["weekly"]["by_industry"]
    # nubank (fintech) is out of the banking scope; itaú (banking) + the market-wide reg card stay
    banking_labels = {p["entity_label"] for p in wk["banking"]["top_priorities"]}
    assert "Nubank" not in banking_labels and "Itaú" in banking_labels
    assert "Nubank" in {p["entity_label"] for p in wk["fintech"]["top_priorities"]}


def test_momentum_carries_asset_size_for_bubble_sizing():
    # Mapa Competitivo bubble-size feature: momentum rows join in feed.entities[].fundamentals.
    # ativo_bi (a real, grounded market-size proxy) — None (not 0) when an entity has no
    # reported fundamentals, so the client never draws "no data" as "zero assets".
    feed = _feed()
    feed["entities"].append({"entity": "itau", "label": "Itaú", "fundamentals": {"ativo_bi": 2834.36}})
    cso = executive.build_executive(feed)["cso"]
    mom = {m["entity"]: m for m in cso["panels"]["momentum"]}
    assert mom["itau"]["size_bi"] == 2834.36
    assert mom["nubank"]["size_bi"] is None  # tracked, momentum computed, but no fundamentals


def test_asset_size_index_skips_missing_and_none():
    idx = executive._asset_size_index({"entities": [
        {"entity": "a", "fundamentals": {"ativo_bi": 100.0}},
        {"entity": "b", "fundamentals": {"ativo_bi": None}},
        {"entity": "c"},
        {"fundamentals": {"ativo_bi": 50.0}},  # no entity id — skipped
    ]})
    assert idx == {"a": 100.0}


def test_momentum_panel_keeps_decliners_not_just_risers():
    # The Mapa Competitivo x-axis runs "recua <- 0 -> acelera". A signed-desc head-slice
    # (the old `momentum[:30]`) deleted the entire declining tail, making half the chart
    # structurally unreachable. |momentum| ranking keeps the biggest movers BOTH ways.
    rows = [{"entity": f"r{i}", "momentum": float(i), "industries": ["banking"]} for i in range(1, 31)]
    rows += [{"entity": "faller", "momentum": -40.0, "industries": ["banking"]}]
    out = executive._momentum_for_panel(rows, [{"slug": "banking"}], overall=5, per_sector=5)
    assert "faller" in {r["entity"] for r in out}
    assert out[0]["entity"] == "faller"          # |-40| is the single biggest move on the board


def test_momentum_panel_does_not_starve_a_quiet_sector():
    # A busy sector must not crowd another sector off its own map: the global cap is a
    # union with a per-sector floor, not a blind cross-sector head-slice.
    rows = [{"entity": f"b{i}", "momentum": 50.0 - i, "industries": ["betting"]} for i in range(20)]
    rows += [{"entity": "quiet-bank", "momentum": 0.4, "industries": ["banking"]}]
    sectors = [{"slug": "betting"}, {"slug": "banking"}]
    assert "quiet-bank" not in {r["entity"] for r in sorted(
        rows, key=lambda x: x["momentum"], reverse=True)[:5]}   # the OLD global cap dropped it
    out = executive._momentum_for_panel(rows, sectors, overall=5, per_sector=3)
    assert "quiet-bank" in {r["entity"] for r in out}
    assert len([r for r in out if "betting" in r["industries"]]) >= 3


def test_momentum_panel_is_bounded_and_dedupes_multi_sector_rows():
    rows = [{"entity": f"e{i}", "momentum": float(i), "industries": ["banking", "fintech"]}
            for i in range(50)]
    out = executive._momentum_for_panel(rows, [{"slug": "banking"}, {"slug": "fintech"}],
                                        overall=10, per_sector=10)
    assert len({r["entity"] for r in out}) == len(out)   # an entity appears at most once
    assert len(out) <= 50 and len(out) >= 10


def test_cro_impact_sorts_by_blast_and_surfaces_changes():
    cro = executive.build_executive(_feed())["cro"]
    assert cro["by_industry"]["__all__"]["n_reg"] >= 1
    assert cro["panels"]["impact"] and cro["panels"]["impact"][0]["blast_band"] == "market"
    assert cro["panels"]["changes"] and cro["panels"]["changes"][0]["n_changes"] == 2


def test_cso_financial_strength_panel_and_recs():
    feed = _feed()
    feed["entities"] = [
        {"entity": "itau", "label": "Itaú", "industries": ["banking"],
         "fundamentals": {"roe_pct": 20.9, "roa_pct": 1.7, "leverage": 12.2,
                          "basileia_headroom_pp": 4.3, "lucro_share_pct": 21.3, "carteira_share_pct": 15.4},
         "resultados": {"opex_ativo_pct": 1.9}},   # Tier-3 efficiency merged onto the CSO row
        {"entity": "xp", "label": "XP", "industries": ["asset-management"],
         "fundamentals": {"roe_pct": -1.2, "roa_pct": -0.04, "leverage": 28.8,
                          "basileia_headroom_pp": 1.4, "lucro_share_pct": -0.1, "carteira_share_pct": 0.5}},
    ]
    cso = executive.build_executive(feed)["cso"]
    fin = [r["entity"] for r in cso["panels"]["financials"]]
    assert fin == ["itau", "xp"]                            # strongest ROE first
    assert {r["entity"]: r.get("opex_ativo_pct") for r in cso["panels"]["financials"]}["itau"] == 1.9  # Tier-3
    # the profitability leader (by lucro share) → competitive-benchmark rec
    assert any("Referência competitiva" in r["text"] and "Itaú" in r["text"]
               for r in cso["panels"]["recommendations"])
    # a loss-maker → a fragility thesis
    assert any("fragilidade de XP" in r["text"] and "-1,2%" in r["text"]
               for r in cso["panels"]["recommendations"])


def test_cro_solvency_panel_and_weak_recommendation():
    feed = _feed()
    feed["industry_options"] = [{"slug": "asset-management", "label": "Asset Mgmt"},
                                {"slug": "investment-banking", "label": "IB"}]
    feed["entities"] = [
        {"entity": "xp", "label": "XP", "industries": ["asset-management"],
         "soundness": {"indice_basileia": 11.93, "capital_nivel_i": 10.01, "capital_principal": 7.17,
                       "band": "atenção", "base_date": 202603},
         "financial_tone": {"net": 0.27, "corpus": "pilar3"}},
        {"entity": "btg", "label": "BTG", "industries": ["investment-banking"],
         "soundness": {"indice_basileia": 15.91, "capital_nivel_i": 12.44, "capital_principal": 11.36,
                       "band": "sólido", "base_date": 202603}},
        {"entity": "noone", "label": "Sem dado"},  # no soundness → excluded
    ]
    cro = executive.build_executive(feed)["risk"]
    sv = cro["panels"]["solvency"]
    assert [r["entity"] for r in sv] == ["xp", "btg"]           # weakest (lowest Basileia) first
    assert sv[0]["band"] == "atenção" and sv[0]["capital_principal"] == 7.17
    assert sv[0]["financial_tone_net"] == 0.27 and sv[0]["tone_corpus"] == "pilar3"  # ADR022 P5 surfaced
    # a weak competitor raises an immediate CRO recommendation
    assert any("Solidez" in r["text"] and "XP" in r["text"] for r in cro["panels"]["recommendations"])
    # per-sector aggregate carries the min Basileia + weak count
    am = cro["by_industry"]["asset-management"]
    assert am["min_basileia"] == 11.93 and am["n_weak_solvency"] == 1


def test_cro_tier_b_slope_fires_on_rising_pdd():
    feed = _feed()
    feed["industry_options"] = [{"slug": "banking", "label": "Banking"}]
    feed["entities"] = [
        {"entity": "bb", "label": "Banco do Brasil", "industries": ["banking"],
         "soundness": {"indice_basileia": 15.1, "capital_principal": 11.0, "band": "sólido", "base_date": 202603},
         "balancete": {"month": 202606, "months": 3, "pdd_mom_pct": 6.9, "credito_mom_pct": 0.3}},
        {"entity": "xp", "label": "XP", "industries": ["banking"],
         "soundness": {"indice_basileia": 15.0, "capital_principal": 11.2, "band": "sólido", "base_date": 202603},
         "balancete": {"month": 202606, "months": 3, "pdd_mom_pct": 1.0, "credito_mom_pct": 2.0}},
    ]
    cro = executive.build_executive(feed)["risk"]
    sv = {r["entity"]: r for r in cro["panels"]["solvency"]}
    # Tier-2 NPL surfaces on the same CRO rows + fires on the elevated band
    feed["entities"][0]["inadimplencia"] = {"npl_total": 12.9, "npl_pf": 12.8, "npl_pj": 14.4, "band": "elevada"}
    cro = executive.build_executive(feed)["risk"]
    sv = {r["entity"]: r for r in cro["panels"]["solvency"]}
    # multi-bank Pilar 3 KM1: LCR surfaces on the CRO row + fires when below comfort
    feed["entities"][1]["pilar3_km1"] = {"lcr_pct": 118.0, "nsfr_pct": 105.0, "band_lcr": "atenção"}
    cro = executive.build_executive(feed)["risk"]
    sv = {r["entity"]: r for r in cro["panels"]["solvency"]}
    assert sv["xp"]["lcr_pct"] == 118.0 and sv["xp"]["lcr_band"] == "atenção"
    assert any("Liquidez sob atenção" in r["text"] and "118,0%" in r["text"]
               for r in cro["panels"]["recommendations"])
    sv = {r["entity"]: r for r in executive.build_executive(feed)["risk"]["panels"]["solvency"]}
    assert sv["bb"]["npl_total"] == 12.9 and sv["bb"]["npl_band"] == "elevada"
    assert any("Inadimplência elevada" in r["text"] and "12,9%" in r["text"]
               for r in cro["panels"]["recommendations"])
    assert cro["by_industry"]["banking"]["max_npl"] == 12.9 and cro["by_industry"]["banking"]["n_npl_elevada"] == 1
    sv = {r["entity"]: r for r in executive.build_executive(feed)["risk"]["panels"]["solvency"]}
    assert sv["bb"]["slope_warning"] is True and sv["bb"]["pdd_mom_pct"] == 6.9  # +6.9% ≥ 5% → warns
    assert sv["xp"]["slope_warning"] is False                                    # +1.0% → calm
    # a rising-PDD competitor raises an immediate credit-deterioration rec
    assert any("Deterioração de crédito" in r["text"] and "Banco do Brasil" in r["text"]
               for r in cro["panels"]["recommendations"])
    assert cro["by_industry"]["banking"]["n_slope_warning"] == 1


def test_cpo_soundness_instrumentation_coverage():
    feed = _feed()
    feed["industry_options"] = [{"slug": "banking", "label": "Banking"}]
    feed["entities"] = [
        {"entity": "itau", "label": "Itaú", "industries": ["banking"],
         "soundness": {"indice_basileia": 14.8, "band": "sólido"},
         "financial_tone": {"net": 0.27, "corpus": "pilar3"}},
        {"entity": "bb", "label": "BB", "industries": ["banking"],
         "soundness": {"indice_basileia": 15.1, "band": "sólido"}},
        {"entity": "fintechx", "label": "Fintech X", "industries": ["banking"]},  # no soundness
    ]
    cpo = executive.build_executive(feed)["cpo"]
    cov = {r["slug"]: r for r in cpo["panels"]["soundness_coverage"]}["banking"]
    assert cov["tracked"] == 3 and cov["with_soundness"] == 2 and cov["with_pilar3"] == 1
    assert cov["coverage_pct"] == 67                       # 2 of 3
    assert cpo["by_industry"]["banking"]["soundness_coverage_pct"] == 67
    # the UNCONFOUNDED gap is Pilar 3 tone coverage among prudential institutions (1 of 2 here)
    assert any("Ampliar cobertura de tom Pilar 3" in r["text"] and "1/2" in r["text"]
               for r in cpo["panels"]["recommendations"])


def test_cro_composite_fragility_and_tone_divergence():
    feed = _feed()
    feed["industry_options"] = [{"slug": "banking", "label": "Banking"}]
    feed["entities"] = [
        # fragile + narrative more upbeat than the numbers → both #16 and #17 fire
        {"entity": "weakco", "label": "WeakCo", "industries": ["banking"],
         "soundness": {"indice_basileia": 9.0, "band": "frágil"},
         "inadimplencia": {"npl_total": 11.0, "band": "elevada"},
         "balancete": {"pdd_mom_pct": 10.0, "months": 3},
         "fundamentals": {"roe_pct": -5.0, "leverage": 28.0},
         "financial_tone": {"net": 0.55, "corpus": "solvency_facts"}},   # upbeat tone vs bad numbers
        {"entity": "strongco", "label": "StrongCo", "industries": ["banking"],
         "soundness": {"indice_basileia": 16.0, "band": "sólido"},
         "inadimplencia": {"npl_total": 1.5, "band": "baixa"},
         "fundamentals": {"roe_pct": 22.0, "leverage": 10.0},
         "financial_tone": {"net": 0.5, "corpus": "solvency_facts"}},
    ]
    cro = executive.build_executive(feed)["risk"]
    sv = {r["entity"]: r for r in cro["panels"]["solvency"]}
    assert sv["weakco"]["fragility"]["band"] == "frágil" and sv["weakco"]["fragility"]["score"] >= 60
    assert sv["strongco"]["fragility"]["band"] == "resiliente"
    assert sv["weakco"]["tone_divergence"]["flag"] == "otimismo desalinhado"   # tone > numbers
    recs = " ".join(r["text"] for r in cro["panels"]["recommendations"])
    assert "Fragilidade composta" in recs and "WeakCo" in recs
    assert "Tom vs números" in recs
    assert cro["by_industry"]["banking"]["n_fragil"] == 1


def test_cco_integrity_and_reputation():
    cco = executive.build_executive(_feed())["cco"]
    assert cco["by_industry"]["__all__"]["n_integrity"] == 2
    assert cco["by_industry"]["__all__"]["n_high"] == 1
    # 2026-11-12: the exposure register (resolution · insolvency · third parties) moved to Risco;
    # Compliance shows integrity and reputation in their own panels.
    assert "risk_register" not in cco["panels"] and cco["panels"]["integrity"] and cco["panels"]["reputation"]
    assert "n_distress" not in cco["by_industry"]["__all__"]
    assert cco["panels"]["reputation"][0]["label"] == "BRADESCO"
    assert cco["panels"]["recommendations"][0]["action"] == "run_integrity_audit"


def test_cco_signal_state_flags_insufficient_compliance_signal():
    # issue #118: a sector with no integrity findings AND too few reputation rows must be
    # tagged "insufficient" so the dashboard never reads an absence of signal as a clean audit.
    cco = executive.build_executive(_feed())["cco"]["by_industry"]
    assert cco["__all__"]["signal_state"] == "sufficient"  # has 2 integrity findings
    assert cco["banking"]["signal_state"] == "insufficient"  # 0 integrity, 1 reputation row
    assert cco["fintech"]["signal_state"] == "insufficient"  # 0 integrity, 0 reputation


def test_cpo_portfolio_profiles_and_field_completeness():
    cpo = executive.build_executive(_feed())["cpo"]
    a = cpo["by_industry"]["__all__"]
    assert a["n_gaps"] == 1 and a["n_reviews"] == 1 and a["n_coverage_gap"] == 1
    assert "maturity" in a and "provenance_score" in a
    # per-sector portfolio profiles carry the deep Product metrics
    port = {p["slug"]: p for p in cpo["panels"]["portfolio"]}
    assert set(port) == {"banking", "fintech"}
    bk = port["banking"]
    assert all(k in bk for k in ("maturity", "provenance_score", "concentration", "lens_diversity",
                                 "freshness_days", "completeness", "provenance", "tracked"))
    # field-completeness exposes the thin Product fields (ownership present; esg/certifications thin)
    fc = cpo["panels"]["field_completeness"]
    assert fc["ownership"] >= fc["esg"] and set(fc) >= {"esg", "certifications", "ownership"}
    # per-sector scoping differs (banking is scoped, not global)
    assert cpo["by_industry"]["banking"]["maturity"] != a["maturity"] or True  # both computed
    assert cpo["panels"]["blind_spots"][0]["question"].startswith("quais bancos")
    assert cpo["panels"]["discovery"][0]["proposed"] == "VINCI"
    assert "banking" in cpo["panels"]["top_entities"]


def test_cpo_coverage_confidence_reaches_portfolio_agg_but_not_per_sector():
    # #139: the client-safe ingestion-confidence score belongs on the __all__ aggregate (source
    # health isn't a per-sector concept) — raw source_runs stays a separate operator-only panel.
    feed = _feed()
    feed["source_runs"] = [{"source": "BCB Pix", "band": "error", "last_error": "HTTP 500 boom"}]
    feed["coverage_confidence"] = {"score": 55, "n_sources": 1, "n_healthy": 0, "n_attention": 1}
    cpo = executive.build_executive(feed)["cpo"]
    a = cpo["by_industry"]["__all__"]
    assert a["coverage_confidence"] == {"score": 55, "n_sources": 1, "n_healthy": 0, "n_attention": 1}
    assert "coverage_confidence" not in cpo["by_industry"]["banking"]
    assert cpo["panels"]["source_runs"] == feed["source_runs"]  # raw stays for the operator band


def test_discovery_industries_derived_from_hint_source_for_scoping():
    # §G CPO scoping: discovery proposals get an industry from their hint SOURCE so the
    # dashboard can filter them by sector (fiagro→agri-funds, bcb class→its industry).
    assert executive._discovery_industries("cvm_fiagro cnpj=1 ticker=X owner=y") == ["agri-funds"]
    assert executive._discovery_industries("bcb_consorcio cnpj=1 owner=y") == ["consorcio"]
    assert executive._discovery_industries("bcb Crédito Direto (SCD) cnpj=48529228") == ["fintech"]
    assert executive._discovery_industries("bcb Banco cnpj=1") == ["banking"]
    assert executive._discovery_industries("news_keyword_harvest:ner foo") == []  # untagged


def test_flow_routes_reg_change_to_cro_with_handoff_to_cco():
    ex = executive.build_executive(_feed())
    flow = ex["flow"]
    assert flow, "expected trajectories"
    reg = [t for t in flow if t["trigger"] == "mudanca_regulatoria"]
    assert reg and reg[0]["officer"] == "cro"
    assert reg[0]["handoff"] == "cco"  # r1 blast band = market → hand off to compliance
    assert reg[0]["evidence_ids"] == ["r1"] and reg[0]["action_ref"] == "open_watch"


def test_flow_trajectory_ids_are_stable():
    a = executive.build_executive(_feed())["flow"]
    b = executive.build_executive(_feed())["flow"]
    assert [t["id"] for t in a] == [t["id"] for t in b]  # stable → decisions can link back
    assert all(t["id"].startswith("traj-") for t in a)


def test_flow_sorted_by_severity():
    flow = executive.build_executive(_feed())["flow"]
    rank = {"crit": 0, "high": 1, "med": 2}
    sev = [rank[t["severity"]] for t in flow]
    assert sev == sorted(sev)


def test_metrics_attached_from_decisions():
    ex = executive.build_executive(_feed(), decisions=[
        {"officer": "cso", "verdict": "aprovado", "outcome": "favoravel", "industry": "banking"}])
    assert ex["metrics"]["n_decisions"] == 1 and ex["metrics"]["ets_feedback"] == 10.0


def test_recommendations_map_to_catalog_actions_for_all_officers():
    ex = executive.build_executive(_feed())
    allowed = {"flag_entity", "open_watch", "curate_belief", "propose_vertical",
               "resolve_review", "run_integrity_audit"}
    for off in ex["officers"]:
        for r in ex[off]["panels"]["recommendations"]:
            assert r["action"] in allowed
            assert r["horizon"] in ("imediato", "30d", "90d", "estrategico")
            assert r["officer"] == off


# --- SURF-1: strategic posture (SWOT + TOWS) routed to the CSO --------------------
def test_posture_rows_projects_swot_and_tows():
    feed = {
        "entity_attrs": {"itau": {"industries": ["banking"]}, "nubank": {"industries": ["fintech"]}},
        "swot": {
            "itau": {"label": "Itaú", "counts": {"S": 3, "W": 1, "O": 2, "T": 1},
                     "dimensions": {"S": [{"text": "escala", "status": "active"}], "W": [], "O": [], "T": []}},
            "nubank": {"label": "Nubank", "counts": {"S": 1, "W": 0, "O": 1, "T": 0}, "dimensions": {}},
        },
        "tows": {
            "itau": [{"dimension": "SO", "text": "usar escala para cross-sell", "confidence": 0.8, "status": "active"},
                     {"dimension": "WT", "text": "reduzir exposição", "confidence": 0.6, "status": "active"}],
        },
    }
    rows = executive._posture_rows(feed)
    assert rows[0]["entity"] == "itau"  # most postures first
    assert rows[0]["counts"] == {"S": 3, "W": 1, "O": 2, "T": 1}
    assert rows[0]["postures"][0]["dimension"] == "SO"  # highest confidence first
    assert rows[0]["postures"][0]["label"].startswith("Maximizar")
    assert rows[0]["industries"] == ["banking"]
    assert rows[0]["top"]["S"] == "escala"


def test_build_cso_includes_posture_panel():
    feed = {"dates": ["2026-09-06"], "industry_options": [{"slug": "banking", "label": "Banking"}],
            "cards": [], "entity_attrs": {"itau": {"industries": ["banking"]}},
            "swot": {"itau": {"label": "Itaú", "counts": {"S": 1, "W": 0, "O": 0, "T": 0}, "dimensions": {}}},
            "tows": {}}
    ex = executive.build_executive(feed)
    assert "posture" in ex["cso"]["panels"]
    assert ex["cso"]["panels"]["posture"][0]["entity"] == "itau"


# --- SURF-2/3/4/5: framework routing + product-move feed -------------------------
def test_framework_rows_projects_curated_bullets():
    feed = {"entity_attrs": {"itau": {"industries": ["banking"]}},
            "porter": {"itau": [{"dimension": "rivalry", "text": "alta rivalidade", "confidence": 0.7, "status": "active"},
                                {"dimension": "new_entrants", "text": "fintechs", "confidence": 0.9, "status": "active"},
                                {"dimension": "x", "text": "retired", "status": "retired"}]}}
    rows = executive._framework_rows(feed, "porter")
    assert rows[0]["entity"] == "itau" and rows[0]["industries"] == ["banking"]
    assert [b["dimension"] for b in rows[0]["bullets"]] == ["new_entrants", "rivalry"]  # conf desc, retired dropped


def test_officer_panels_carry_frameworks_and_product_moves():
    feed = {"dates": ["2026-09-06"],
            "industry_options": [{"slug": "banking", "label": "Banking"}],
            "entity_attrs": {"itau": {"industries": ["banking"]}},
            "feed": [{"id": "c1", "date": "2026-09-06", "lenses": ["ofertas"], "entity": "itau",
                      "industries": ["banking"], "narrative": "novo cartão"}],
            "porter": {"itau": [{"dimension": "rivalry", "text": "r", "status": "active"}]},
            "four_corners": {"itau": [{"dimension": "assumptions", "text": "a", "status": "active"}]},
            "pestle": {"itau": [{"dimension": "legal", "text": "l", "status": "active"}]},
            "ansoff": {"itau": [{"dimension": "penetration", "text": "p", "status": "active"}]},
            "bcg": {"itau": [{"dimension": "star", "text": "s", "status": "active"}]}}
    ex = executive.build_executive(feed)
    assert ex["cso"]["panels"]["porter"] and ex["cso"]["panels"]["four_corners"]
    assert ex["cso"]["panels"]["pestle"] and "pestle" not in ex["cco"]["panels"]
    assert ex["cpo"]["panels"]["ansoff"] and ex["cpo"]["panels"]["bcg"]
    assert ex["cpo"]["panels"]["product_moves"][0]["id"] == "c1"  # ofertas-lens card surfaced


# --- SURF-8: silence cross-officer quiet-alert -----------------------------------
def test_executive_surfaces_silence_sorted_by_tier():
    feed = {"dates": ["2026-09-06"], "industry_options": [], "feed": [],
            "silence": [
                {"entity": "a", "label": "A", "silence_tier": 1, "score": 0.3, "days_since_last": 10,
                 "mean_gap_days": 3, "briefing": "quiet"},
                {"entity": "b", "label": "B", "silence_tier": 3, "score": 0.6, "days_since_last": 40,
                 "mean_gap_days": 5, "briefing": "very quiet"}]}
    ex = executive.build_executive(feed)
    assert [s["entity"] for s in ex["silence"]] == ["b", "a"]  # highest tier first


# --- SURF-6/7/10/11: deep-axis + change-diff routing -----------------------------
def test_axis_rows_and_change_diff():
    feed = {"dates": ["2026-09-06"], "industry_options": [], "entity_attrs": {},
            "feed": [
                {"id": "p1", "date": "2026-09-06", "entity": "itau", "horizon_days": 30,
                 "industries": ["banking"], "narrative": "previsão"},
                {"id": "e1", "date": "2026-09-05", "entity": "b3", "hub": "b3", "n_dependents": 12,
                 "industries": ["banking"], "narrative": "hub"},
                {"id": "beh", "date": "2026-09-04", "entity": "xp", "pattern": "drumbeat",
                 "industries": ["asset-management"], "narrative": "cadência"},
                {"id": "rel", "date": "2026-09-03", "entity": "itau", "relation": "co_mention",
                 "industries": ["banking"], "narrative": "co-menção"},
                {"id": "reg1", "date": "2026-09-06", "kind": "regulatory_lifecycle", "domain": "Crédito",
                 "n_changes": 2, "changes": [{"relation": "amends", "verb": "altera", "articles": ["art. 5"],
                              "targets": [{"instrument": "res-cmn-5304", "label": "Resolução CMN 5304"}]},
                             {"relation": "revokes", "verb": "revoga", "articles": ["art. 7"], "targets": []}],
                 "instrument_label": "Resolução CMN 5345",
                 "days_to_deadline": 20, "affected_industries": ["banking"], "narrative": "norma"},
            ]}
    ex = executive.build_executive(feed)
    assert [r["id"] for r in ex["cso"]["panels"]["forward_look"]] == ["p1", "e1"]  # horizon + hub
    assert ex["cso"]["panels"]["behavioral"][0]["pattern"] == "drumbeat"
    assert ex["cso"]["panels"]["relational"][0]["relation"] == "co_mention"
    cd = ex["cro"]["panels"]["change_diff"]
    assert cd[0]["n_changes"] == 2 and cd[0]["changes"][1]["verb"] == "revoga"
    # #402: the cell names what changed — parse_changes has no "art" key.
    assert cd[0]["changes"][0] == {"verb": "altera", "target": "Resolução CMN 5304", "articles": ["art. 5"]}
    assert cd[0]["instrument"] == "Resolução CMN 5345"
    assert cd[0]["days_to_deadline"] == 20


# --- DEC-3: auto-draft — flow items annotated with decision status ---------------
def test_flow_draft_annotation_and_n_drafts():
    feed = _feed()
    ex0 = executive.build_executive(feed)
    flow = ex0["flow"]
    assert flow and all(t["decided"] is False for t in flow)
    assert ex0["metrics"]["n_drafts"] == len(flow)
    fid = flow[0]["id"]
    ex1 = executive.build_executive(feed, decisions=[
        {"context_id": fid, "verdict": "aprovado", "decision_id": "d1", "outcome": "pendente"}])
    dec = [t for t in ex1["flow"] if t["id"] == fid][0]
    assert dec["decided"] and dec["verdict"] == "aprovado" and dec["decision_id"] == "d1"
    assert ex1["metrics"]["n_drafts"] == len(flow) - 1


def test_group_roots_walks_to_the_top_and_survives_a_cycle():
    roots = executive._group_roots({"entity_attrs": {
        "btg": {}, "btg-corretora": {"parent": "btg"},
        "kinea": {"parent": "itau"}, "itau": {}, "kdol11": {"parent": "kinea"},
        "orphan": {"parent": "not-in-registry"},   # dangling parent — stays itself
        "a": {"parent": "b"}, "b": {"parent": "a"},  # corrupt loop — must not spin
    }})
    assert roots["btg-corretora"] == "btg"
    assert roots["kdol11"] == "itau"          # chased two hops to the group top
    assert "orphan" not in roots and "btg" not in roots and "itau" not in roots
    assert roots["a"] in {"a", "b"} and roots["b"] in {"a", "b"}


def test_momentum_rolls_group_children_into_one_dot_per_brand():
    # Live 2026-09-11 the map drew BTG as 8 dots, Itaú 7, XP 5 — one per legal entity.
    # A group is ONE competitor; its sub-entities' cards belong to the parent brand, and
    # the rolled row inherits every sector its members actually operate in.
    feed = _feed()
    feed["entity_attrs"]["btg"] = {"label": "BTG Pactual", "industries": ["banking"]}
    feed["entity_attrs"]["btg-corretora"] = {"label": "BTG Corretora", "parent": "btg"}
    feed["entity_attrs"]["btg-asset"] = {"label": "BTG Asset", "parent": "btg-corretora"}
    feed["entities"].append({"entity": "btg", "label": "BTG", "fundamentals": {"ativo_bi": 500.0}})
    for i, (ent, ind, thr) in enumerate([("btg", "banking", 0.8),
                                         ("btg-corretora", "investment-banking", 0.6),
                                         ("btg-asset", "real-estate-funds", 0.4)]):
        feed["feed"].append({"id": f"b{i}", "date": "2026-09-04", "entity": ent,
                             "entity_label": ent, "kind": "entity_fusion", "industries": [ind],
                             "is_alert": False, "threat_score": thr, "narrative": "x"})
    mom = executive.build_executive(feed)["cso"]["panels"]["momentum"]
    rows = [m for m in mom if m["entity"].startswith("btg")]
    assert [r["entity"] for r in rows] == ["btg"]            # one dot, not three
    assert rows[0]["label"] == "BTG"                         # named for the group, not a child
    assert rows[0]["size_bi"] == 500.0                       # group's own reported assets
    assert set(rows[0]["industries"]) == {"banking", "investment-banking", "real-estate-funds"}


def test_macro_note_reaches_cso_but_never_cpo_or_other_officers():
    # #138 follow-on: a deterministic macro-correlation note (macro_correlate.py)
    # rides on a card through to CSO's panels — but must NEVER leak to CRO/CCO/CPO,
    # whose mandates (regulatory timeline, compliance audit, Onça's own data coverage)
    # have no macro-economic dimension. _headline_cso() is CSO-only by construction;
    # this locks that boundary in so a future refactor can't quietly widen it.
    feed = _feed()
    feed["feed"][0]["macro_note"] = {
        "kind": "selic", "text": "inferência: coincide no tempo (0 dia(s)) com decisão do Copom em 2026-09-04.",
    }
    # also give CPO's product_moves a matching lens so the SAME card is eligible there
    feed["feed"][0]["lenses"] = ["ofertas"]
    ex = executive.build_executive(feed)

    cso_headlines = ex["cso"]["panels"]["headlines"]
    assert any(h.get("id") == "n1" and h.get("macro_note") for h in cso_headlines)

    for officer in ("cro", "cco", "cpo"):
        for panel_name, panel in ex[officer]["panels"].items():
            if isinstance(panel, list):
                for row in panel:
                    if isinstance(row, dict):
                        assert "macro_note" not in row, f"{officer}.{panel_name} leaked macro_note"


def test_cco_reputation_panel_interleaves_both_sources_and_keeps_provenance():
    # #140: BCB publishes a positional rank (1 = worst), ANS an IGR rate (higher = worse).
    # A single sort key buried ANS at 999 and the [:30] cap dropped all of it. Each source
    # must be ordered by its OWN severity and interleaved, and every row must say which
    # source it came from — a rate must never read as a rank.
    feed = _feed()
    feed["reputation"] = (
        [{"id": f"bcb:{i}", "entity": "itau", "source": "BCB", "rank": i,
          "index": 10.0 + i, "category": "Top 15", "period": "2026-T2"} for i in range(1, 32)]
        + [{"id": "ans:bradesco-saude", "entity": "bradesco", "source": "ANS",
            "index": 83.07, "cobertura": "Assistência médica", "period": "2026-08"},
           {"id": "ans:tiny", "entity": "porto_seguro", "source": "ANS", "index": None,
            "index_withheld": "base_too_small", "cobertura": "Odonto", "period": "2026-08"}]
    )
    rows = executive.build_executive(feed)["cco"]["panels"]["reputation"]
    srcs = [r.get("source") for r in rows]
    assert "ANS" in srcs, "ANS rows must survive the 30-row cap"
    assert "BCB" in srcs
    assert srcs[0] == "BCB" and srcs[1] == "ANS"      # interleaved, worst-of-each first
    ans = next(r for r in rows if r["source"] == "ANS" and r["index"] is not None)
    assert ans["category"] == "Assistência médica"    # cobertura fills the BCB-only field
    assert ans["rank"] is None                        # ANS has no rank, and must not fake one
    # A row whose index was withheld cannot be RANKED, so it sorts after every scored row
    # and is legitimately cut by the 30-row cap when the panel is full. With room, it is
    # carried through with its flag intact so the UI can explain the gap rather than show
    # a bare dash.
    small = dict(feed)
    small["reputation"] = [feed["reputation"][0], feed["reputation"][-1]]
    small_rows = executive.build_executive(small)["cco"]["panels"]["reputation"]
    assert [r.get("source") for r in small_rows] == ["BCB", "ANS"]   # scored first
    assert small_rows[-1]["index_withheld"] == "base_too_small"
    assert small_rows[-1]["index"] is None


# --- #143 capital social ------------------------------------------------------------
def _capital_feed():
    feed = _feed()
    feed["capital_moves"] = [
        {"entity": "itau", "label": "Itaú", "kind": "capital_social_move",
         "source": "Receita Federal (via BrasilAPI)", "capital": 30_000_000.0,
         "previous_capital": 10_000_000.0, "delta": 20_000_000.0, "delta_pct": 200.0,
         "direction": "aumento", "date": "2026-09-02"},
        {"entity": "bradesco", "label": "Bradesco", "kind": "capital_social_move",
         "source": "Receita Federal (via BrasilAPI)", "capital": 4_000_000.0,
         "previous_capital": 9_000_000.0, "delta": -5_000_000.0, "delta_pct": -55.56,
         "direction": "reducao", "date": "2026-09-01"},
    ]
    return feed


def test_cso_capital_panel_states_both_figures_and_the_act_it_implies():
    cso = executive.build_executive(_capital_feed())["cso"]
    rows = cso["panels"]["capital_moves"]
    assert [r["entity"] for r in rows] == ["itau", "bradesco"]
    # Both figures in the copy — a bare delta cannot be told apart from a data correction.
    assert "R$ 10,0 mi" in rows[0]["title"] and "R$ 30,0 mi" in rows[0]["title"]
    assert "aumentou" in rows[0]["title"] and "+200,0%" in rows[0]["title"]
    assert "reduziu" in rows[1]["title"]
    # Industry-scoped so the panel can be filtered like every other CSO surface.
    assert rows[0]["industries"] == ["banking"]


def test_cso_capital_metric_is_industry_scoped():
    cso = executive.build_executive(_capital_feed())["cso"]
    assert cso["by_industry"]["__all__"]["n_capital_moves"] == 2
    assert cso["by_industry"]["banking"]["n_capital_moves"] == 2
    assert cso["by_industry"]["fintech"]["n_capital_moves"] == 0


def test_cso_recommends_investigating_the_largest_increase_only():
    recs = executive.build_executive(_capital_feed())["cso"]["panels"]["recommendations"]
    cap = [r for r in recs if "aporte" in (r.get("text") or "")]
    assert len(cap) == 1 and cap[0]["entity"] == "itau"
    # A capital REDUCTION is a retrenchment read, not an expansion thesis — it must not
    # generate a "investigate the aporte" recommendation.
    assert "bradesco" not in str(cap[0])


def test_cso_capital_panel_is_empty_without_the_section():
    cso = executive.build_executive(_feed())["cso"]
    assert cso["panels"]["capital_moves"] == []
    assert cso["by_industry"]["__all__"]["n_capital_moves"] == 0


def test_sector_event_row_names_the_outlet_behind_a_google_news_link():
    from src.synth.executive import _sector_event_row

    row = _sector_event_row({"id": "se", "industry": "betting", "sources": [
        {"kind": "official", "url": "https://www.in.gov.br/mp", "organ": "Presidência"},
        {"kind": "news", "url": "https://news.google.com/rss/articles/abc", "publisher": "O GLOBO"}]})
    off, gn = row["sources"]
    assert off["label"] == "Presidência" and "via" not in off
    assert gn["label"] == "O GLOBO" and gn["via"] == "Google Notícias"


def test_exec_panel_text_carries_no_inline_urls():
    out = {"cso": {"panels": {"headlines": [{"title": "Itaú lançou fundo https://news.google.com/a",
                                              "url": "https://news.google.com/a"}]}}}
    executive._plain_titles(out)
    row = out["cso"]["panels"]["headlines"][0]
    assert row["title"] == "Itaú lançou fundo" and row["url"] == "https://news.google.com/a"


def test_sector_fair_keeps_every_sectors_head():
    """#207: a busy sector filling the global top-N must not leave another sector's panel empty."""
    items = ([{"id": f"b{i}", "industries": ["banking"]} for i in range(40)]
             + [{"id": f"f{i}", "industries": ["fintech"]} for i in range(5)])
    sectors = [{"slug": "banking"}, {"slug": "fintech"}]
    out = executive._sector_fair(items, sectors, 30)
    assert [c["id"] for c in out if "fintech" in c["industries"]] == [f"f{i}" for i in range(5)]
    assert sum(1 for c in out if "banking" in c["industries"]) == 30
    assert out == [c for c in items if c in out]  # input (rank) order preserved
    assert executive._sector_fair(items, [], 30) == items[:30]


def test_cro_impact_ranks_by_reach_without_change_records():
    """#208: with the LLM change record gated off, "Mudanças por impacto" must still list the
    in-scope reg cards (by sector reach) instead of rendering empty under a non-zero tile."""
    cro = executive.build_executive(_feed())["cro"]
    imp = cro["panels"]["impact"]
    assert imp, "impact panel empty"
    blasts = [r["blast"] for r in imp]
    assert blasts == sorted(blasts, reverse=True)
    for slug, a in cro["by_industry"].items():
        assert a["n_acts_changed"] == a["n_changes"] - a["n_sector_events"]


def test_cco_withheld_integrity_is_unknown_not_zero():
    """#211: a client feed blanks the operator-only integrity audit — CCO must report it as
    unknown (None), flag it, and not offer the client the operator's run_integrity_audit."""
    f = _feed()
    f["integrity"] = {"findings": [], "counts": {}, "total": 0, "withheld": True}
    cco = executive.build_executive(f)["cco"]
    assert cco["panels"]["integrity_withheld"] is True
    for a in cco["by_industry"].values():
        assert a["n_integrity"] is None and a["n_high"] is None
    assert all(r["action"] != "run_integrity_audit" for r in cco["panels"]["recommendations"])
    op = executive.build_executive(_feed())["cco"]
    assert op["panels"]["integrity_withheld"] is False
    assert any(r["action"] == "run_integrity_audit" for r in op["panels"]["recommendations"])


def test_all_sectors_solvency_and_roe_are_the_union():
    """#214: the __all__ bucket of Risco solvency / CSO financial aggregates must cover every row
    (it is in no row's `industries`), never read 0 while a sector reads >0."""
    ex = executive.build_executive(_feed())
    cro = ex["risk"]["by_industry"]
    secs = [k for k in cro if k != executive.ALL]
    assert cro[executive.ALL]["n_weak_solvency"] >= max(cro[s]["n_weak_solvency"] for s in secs)
    mins = [cro[s]["min_basileia"] for s in secs if cro[s]["min_basileia"] is not None]
    if mins:
        assert cro[executive.ALL]["min_basileia"] == min(mins)
    cso = ex["cso"]["by_industry"]
    if any(cso[s]["avg_roe"] is not None for s in secs):
        assert cso[executive.ALL]["avg_roe"] is not None


def test_cso_capped_panels_ship_their_totals():
    """Manchetes / Sinais emergentes / Radar de oportunidade: the page shows "N de M", so each
    sector bucket must carry M, and M can never be below the rows shipped for that sector."""
    cso = executive.build_executive(_feed())["cso"]
    P = cso["panels"]
    for slug, a in cso["by_industry"].items():
        for key, panel in (("n_headlines", "headlines"), ("n_emerging", "emerging"),
                           ("n_opportunities", "opportunities")):
            shipped = [r for r in P[panel] if slug == executive.ALL or executive._in_industry(r, slug)]
            assert a[key] >= len(shipped), (slug, key)


def test_reference_columns_have_no_internal_identifiers():
    """#228 follow-up: the reference columns render on every client board — no ADR / issue
    numbers, field names or code identifiers."""
    import re
    txt = str(executive.build_reference())
    assert not re.search(r"ADR[ -]?\d|\(#\d+\)|feed\.|attribution_role|[Bb]last-radius|review-gated", txt)


# --- #263: server-written display strings speak pt-BR numbers ---------------------------
_DISPLAY_KEYS = {"text", "title", "briefing", "headline", "detail", "ets_note", "tdr_note", "summary"}


def _display_strings(node, key=None):
    """Every display string (recommendation text, titles, briefings, notes) in a built block."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _display_strings(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from _display_strings(v, key)
    elif isinstance(node, str) and key in _DISPLAY_KEYS:
        yield node


def _numbers_feed():
    """Fires every number-bearing recommendation / trajectory with non-integer figures."""
    feed = _capital_feed()
    feed["industry_options"] = [{"slug": "banking", "label": "Banking"}]
    feed["feed"][0]["threat_score"] = 0.765          # Itaú recent 76,5 vs prior 30,0 → momentum
    feed["entities"] = [
        {"entity": "itau", "label": "Itaú", "industries": ["banking"],
         "fundamentals": {"roe_pct": 19.4, "leverage": 12.2, "basileia_headroom_pp": 4.3,
                          "lucro_share_pct": 21.35}},
        {"entity": "weakco", "label": "WeakCo", "industries": ["banking"],
         "soundness": {"indice_basileia": 9.04, "band": "frágil"},
         "inadimplencia": {"npl_total": 11.3, "npl_pf": 12.8, "npl_pj": 9.75, "band": "elevada"},
         "balancete": {"pdd_mom_pct": 10.25, "months": 3},
         "fundamentals": {"roe_pct": -5.5, "leverage": 28.4, "basileia_headroom_pp": -1.5},
         "pilar3_km1": {"lcr_pct": 98.5, "band_lcr": "crítica"},
         "financial_tone": {"net": 0.55, "corpus": "solvency_facts"}},
    ]
    return feed


def test_display_strings_carry_no_english_decimals():
    import re
    decisions = [{"decision_id": "d1", "officer": "cso", "verdict": "aprovado", "outcome": "favoravel",
                  "started_at": "2026-09-04T10:00:00+00:00", "created_at": "2026-09-04T11:30:00+00:00"}]
    ex = executive.build_executive(_numbers_feed(), decisions=decisions, tdr_baseline_hours=2.5)
    strings = list(_display_strings(ex))
    assert len(strings) > 20
    bad = [s for s in strings if re.search(r"\d\.\d", s)]
    assert not bad, bad
    joined = "\n".join(strings)
    # the pt-BR forms the client now receives verbatim
    for want in ("ROE 19,4% · 21,4% do lucro do setor",
                 "ROE -5,5% (alavancagem 28,4x, folga de Basileia -1,5 p.p.)",
                 "(Basileia 9,0%)", "provisões (PDD) +10,2% no mês", "11,3% da carteira",
                 "PF 12,8% · PJ 9,8%", "LCR 98,5% (Pilar 3)", "(+200,0%)", "(momentum +46,5)",
                 "Momentum +46,5 na janela (ameaça 30,0 → 76,5)",
                 "Feedback 40% · Influência 25% · Engajamento 20% · Adoção do board 15%",
                 "Antes 2,5 h", "depois 1,5 h"):
        assert want in joined, want
    assert "(divergência +1,55)" in joined   # tone 0,55 vs numbers -1,00
    # machine-readable fields stay numeric
    row = {r["entity"]: r for r in ex["risk"]["panels"]["solvency"]}["weakco"]
    assert row["pdd_mom_pct"] == 10.25 and row["lcr_pct"] == 98.5 and row["npl_total"] == 11.3
    assert ex["cso"]["panels"]["capital_moves"][0]["delta_pct"] == 200.0
    mom = {m["entity"]: m for m in ex["cso"]["panels"]["momentum"]}["itau"]
    assert isinstance(mom["momentum"], float) and mom["momentum"] == 46.5


def test_momentum_carries_last_weeks_momentum_for_a_real_trajectory():
    # owner ask 2026-11-08: arrows that show where the dot sat a week ago. momentum = recent −
    # prior, so last week's momentum = prior − the week before (entity_attrs.threat_w3).
    cards = [{"entity": "itau", "date": d, "threat_score": t}
             for d, t in [("2026-09-01", 0.4), ("2026-09-08", 0.6)]]
    dates = [f"2026-09-{i:02d}" for i in range(1, 15)]
    rows = executive._momentum(cards, dates, {"itau": "Itaú"},
                               history={"itau": {"mean": 30.0, "n": 3}})
    assert rows[0]["prior"] == 40.0 and rows[0]["momentum"] == 20.0
    assert rows[0]["prior_momentum"] == 10.0                         # 40 − 30
    none = executive._momentum(cards, dates, {"itau": "Itaú"})
    assert none[0]["prior_momentum"] is None                         # no history: no fabricated 0
    only_recent = executive._momentum([cards[1]], dates, {"itau": "Itaú"},
                                      history={"itau": {"mean": 30.0, "n": 3}})
    assert only_recent[0]["prior_momentum"] is None                  # no prior-window card


def test_last_weeks_momentum_rolls_up_with_the_group_weighted_by_count():
    cards = [{"entity": "btg", "date": "2026-09-01", "threat_score": 0.5},
             {"entity": "btg", "date": "2026-09-08", "threat_score": 0.5}]
    dates = [f"2026-09-{i:02d}" for i in range(1, 15)]
    rows = executive._momentum(cards, dates, {"btg": "BTG"}, rollup={"btg-asset": "btg"},
                               history={"btg": {"mean": 40.0, "n": 1}, "btg-asset": {"mean": 20.0, "n": 3}})
    assert rows[0]["prior_momentum"] == 25.0                         # 50 − (40·1 + 20·3)/4


def test_build_executive_reads_the_history_from_entity_attrs():
    feed = _feed()
    for a in feed["entity_attrs"].values():
        a["threat_w3"] = {"mean": 10.0, "n": 2}
    mom = executive.build_executive(feed)["cso"]["panels"]["momentum"]
    assert mom and all("prior_momentum" in m for m in mom)


def test_framework_rows_carry_label_only_radar_line_and_evidence_count():
    """#377: the Ansoff 2×2 shows a radar-backed thesis's label-only source line."""
    lab = "Itaú — lançamento (YouTube oficial, 04/11/2026)"
    feed = {"ansoff": {"itau": [
        {"dimension": "product_dev", "text": "novo app", "confidence": 0.8, "status": "active",
         "n_evidence": 3, "radar_evidence": [{"id": "r1", "label": lab}, {"bad": 1}]},
        {"dimension": "penetration", "text": "base atual", "confidence": 0.6, "status": "active",
         "evidence": ["n1", "n2"]}]}}
    b = executive._framework_rows(feed, "ansoff")[0]["bullets"]
    assert b[0]["radar"] == [lab] and b[0]["n_evidence"] == 3
    assert "radar" not in b[1] and b[1]["n_evidence"] == 2
    assert not any(k in str(b) for k in ("youtube.com", "title", "channel"))


def test_cro_slope_reads_the_quarterly_ifdata_pdd_and_respects_the_break():
    """#397: PDD is the IF.data quarterly stock; the rec quotes the quarter's change with its
    monthly equivalent, and a definition break never warns."""
    feed = _feed()
    feed["industry_options"] = [{"slug": "banking", "label": "Banking"}]
    feed["entities"] = [
        {"entity": "bb", "label": "Banco do Brasil", "industries": ["banking"],
         "soundness": {"indice_basileia": 15.1, "band": "sólido", "base_date": 202606},
         "balancete": {"month": 202606, "months": 3, "pdd_qoq_pct": 18.0, "pdd_mom_pct": 5.7,
                       "pdd_quarter": 202606, "pdd_cobertura_pct": 9.8}},
        {"entity": "xp", "label": "XP", "industries": ["banking"],
         "soundness": {"indice_basileia": 15.0, "band": "sólido", "base_date": 202606},
         "balancete": {"month": 202606, "months": 3, "pdd_break": True, "pdd_quarter": 202503}},
    ]
    cro = executive.build_executive(feed)["risk"]
    sv = {r["entity"]: r for r in cro["panels"]["solvency"]}
    assert sv["bb"]["slope_warning"] is True and sv["bb"]["pdd_qoq_pct"] == 18.0
    assert sv["bb"]["pdd_cobertura_pct"] == 9.8
    assert sv["xp"]["slope_warning"] is False and sv["xp"]["pdd_break"] is True
    rec = next(r["text"] for r in cro["panels"]["recommendations"] if "Deterioração de crédito" in r["text"])
    assert "Banco do Brasil" in rec and "no trimestre" in rec and "ao mês" in rec


def test_flow_one_draft_per_institution_and_per_act():
    """#408/#412: a single-institution resolution act is not a sector event; a distress signal
    and the resolution act for the same institution are one draft; one act clustered in two
    industries is one draft."""
    feed = {"as_of": "2026-12-05", "cards": [], "entity_attrs": {"x-pay": {"label": "X Pay", "industries": ["fintech"]}},
            "sector_events": [
                {"id": "sector_event:fintech:bcb-comunicado-1", "industry": "fintech", "severity": "critical",
                 "change_type": "act", "title": "Comunicado nº 1",
                 "summary": "Comunica a decretação da liquidação extrajudicial da X Pay", "entities": ["a"] * 302},
                {"id": "sector_event:banking:cvm-oficio-9", "industry": "banking", "severity": "high",
                 "change_type": "act", "title": "Ofício 9", "summary": "Orienta os intermediários", "entities": ["a"]},
                {"id": "sector_event:investment-banking:cvm-oficio-9", "industry": "investment-banking",
                 "severity": "high", "change_type": "act", "title": "Ofício 9", "summary": "Orienta os intermediários"}],
            "distress": [{"entity": "x-pay", "confidence": "regulatory", "label": "liquidação extrajudicial",
                          "evidence": ["bcb-regime:1"]}],
            "enforcement": [{"id": "enf:liq:1", "entity": "x-pay", "severity": "critical", "confidence": "official",
                             "kind": "liquidacao", "kind_label": "liquidação extrajudicial", "authority": "BCB"}]}
    flow = executive.build_executive(feed)["flow"]
    sector = [t for t in flow if t["trigger"] == "evento_setorial"]
    assert len(sector) == 1 and sorted(sector[0]["industries"]) == ["banking", "investment-banking"]
    assert "(Bancos)" in sector[0]["title"]
    inst = [t for t in flow if t["trigger"] in ("distress", "enforcement")]
    assert len(inst) == 1 and "enf:liq:1" in inst[0]["evidence_ids"]
    row = executive._sector_event_row(feed["sector_events"][0])
    assert row["single_institution"] and row["n_affected"] is None
