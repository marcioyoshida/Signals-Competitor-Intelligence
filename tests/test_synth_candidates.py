import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.synth import candidates as _candidates
from src.synth.candidates import (_passes_quality_gate, extract_candidates,
                                  score_from_lenses)


def test_pixbet_seed_does_not_fuse_other_entities_sec():
    """A 'PixBet' news seed must NOT staple another entity's SEC filing via a
    false Pix domain-link — 'PixBet' contains the substring 'pix' but is not the
    Pix payment system (regression: cross-entity nexus on cand-news card)."""
    seed = {"id": "news:1", "_lens": "news", "is_new": True,
            "title": "PF identifica conexão entre PixBet e advogado em lavagem de dinheiro"}
    stone_sec = {"id": "sec:1", "_lens": "sec", "is_new": True, "company": "StoneCo Ltd.",
                 "title": "StoneCo Ltd. reports Q2 2026 results"}
    assert _candidates._soft_related(seed, [stone_sec], set()) == []


def test_real_pix_seed_still_fuses_acquirer_sec():
    """The Pix payment-system domain-link still works as a WORD match."""
    seed = {"id": "bcb:1", "_lens": "regulatory", "is_new": True,
            "subject": "Novas regras do Pix para instituições de pagamento"}
    stone_sec = {"id": "sec:1", "_lens": "sec", "is_new": True, "company": "StoneCo Ltd.",
                 "title": "StoneCo Ltd. Pix volumes rise in Q2 2026"}
    rel = _candidates._soft_related(seed, [stone_sec], set())
    assert [r["id"] for r in rel] == ["sec:1"]


def test_specific_entity_seed_rejects_other_entity_structured_signal():
    # issue #50: a news seed about ONE entity must not accrete a DIFFERENT tracked
    # entity's Pix/SEC/juros signal — even when "Pix" appears (the domain_link bug that
    # stapled BB's Pix onto a Consórcio Magalu seed / StoneCo's SEC onto sportingbet).
    seed = {"id": "news:9", "_lens": "news", "is_new": True,
            "title": "Nubank amplia parcerias no mercado de Pix"}
    bb_pix = {"id": "pix:bb", "_lens": "pix", "is_new": True,
              "institution": "Banco do Brasil", "title": "Banco do Brasil movimenta o Pix"}
    stone_sec = {"id": "sec:stone", "_lens": "sec", "is_new": True,
                 "company": "StoneCo Ltd.", "title": "StoneCo Pix volumes rise"}
    assert _candidates._soft_related(seed, [bb_pix, stone_sec], set()) == []


def test_specific_entity_seed_rejects_untracked_institution_entrant():
    # issue #50: ICBC (untracked) authorization must not fuse as "color" onto an Itaú seed.
    seed = {"id": "news:10", "_lens": "news", "is_new": True, "title": "Itaú lança novo produto"}
    icbc = {"id": "ent:icbc", "_lens": "entrants", "is_new": True,
            "institution": "ICBC do Brasil Banco Múltiplo S.A.", "title": "ICBC autorizado pelo BCB"}
    assert _candidates._soft_related(seed, [icbc], set()) == []


def test_same_entity_signals_still_fuse():
    # the fix must not break genuine same-subject corroboration.
    seed = {"id": "news:11", "_lens": "news", "is_new": True, "title": "Nubank divulga resultados"}
    nu_sec = {"id": "sec:nu", "_lens": "sec", "is_new": True,
              "company": "Nu Holdings", "title": "Nubank reports Q2 results"}
    assert [r["id"] for r in _candidates._soft_related(seed, [nu_sec], set())] == ["sec:nu"]


def _news_only_cand(*, is_new, publishers=1, score=0.5):
    """A news-only candidate cluster (no official-filing 2nd lens)."""
    sources = [{"_lens": "news", "is_new": is_new, "publisher": f"outlet{i}"}
               for i in range(publishers)]
    return {"lenses": ["news"], "sources": sources, "threat_score": score,
            "is_alert": False, "seed": {"_lens": "news"}}


def test_news_corroboration_floor_is_two_publishers():
    # issue #9 lever: a genuinely-new news-only story surfaces at 2 distinct
    # outlets (was 3) -> the volume path for privately-held firms.
    assert _candidates.DEFAULT_NEWS_MIN_PUBLISHERS == 2
    two = _news_only_cand(is_new=True, publishers=2, score=0.35)
    assert _passes_quality_gate(two, min_lenses=2, min_score=0.40) is True


def test_lone_single_outlet_news_still_dropped():
    # one outlet is never enough — lone-promo protection preserved
    one = _news_only_cand(is_new=True, publishers=1, score=0.60)
    assert _passes_quality_gate(one, min_lenses=2, min_score=0.40) is False


def test_news_corroboration_still_gates_on_score():
    two_lowscore = _news_only_cand(is_new=True, publishers=2, score=0.20)
    assert _passes_quality_gate(two_lowscore, min_lenses=2, min_score=0.40) is False


def test_steady_state_news_not_counted_for_corroboration():
    # _distinct_news_publishers counts only is_new outlets -> 2 steady-state
    # outlets do not corroborate
    steady = _news_only_cand(is_new=False, publishers=2, score=0.60)
    assert _passes_quality_gate(steady, min_lenses=2, min_score=0.40) is False


def test_score_from_lenses_desaturates_legacy():
    # A legacy narrative that once scored ~1.0 with a strong multi-lens cluster
    # recomputes to a bounded, sub-1.0 value on the current model.
    score, factors = score_from_lenses(
        ["entrants", "ofertas", "pix", "inf_diario", "market"], is_alert=True)
    assert 0.5 < score < 0.75          # de-saturated (was 1.0)
    assert factors["signal"] == 0.9    # entrants is the strongest lens
    assert factors["magnitude"] == 0.0  # unrecoverable historically


def test_score_from_lenses_ranks_strength_and_breadth():
    strong_broad, _ = score_from_lenses(["regulatory", "fatos", "sec"], is_alert=True)
    weak_narrow, _ = score_from_lenses(["funds"], is_alert=False)
    single_strong, _ = score_from_lenses(["regulatory"], is_alert=True)
    assert strong_broad > single_strong > weak_narrow
    assert weak_narrow < 0.4           # a lone routine filing stays low


def test_score_from_lenses_handles_empty():
    score, factors = score_from_lenses([], is_alert=False)
    assert 0.0 <= score <= 1.0
    assert factors["breadth"] == 0.0


def test_inf_diario_drops_subfloor_aum_even_when_new():
    """Near-zero / negative-AUM funds yield meaningless |pct_change|>100% and
    must be filtered by the absolute-PL floor regardless of is_new."""
    digest = {
        "inf_diario_moves": {
            "items": [
                {
                    "id": "cvm-inf:shell",
                    "fund_name": "ITAÚ SMALL CAP VALUATION II",
                    "admin": "ITAU UNIBANCO S.A.",
                    "pl": -34210.63,
                    "pct_change": -104.51,
                    "url": "https://dados.cvm.gov.br/dataset/fi-doc-inf_diario",
                    "is_new": True,
                },
                {
                    "id": "cvm-inf:real",
                    "fund_name": "ITAÚ SOBERANO RF",
                    "admin": "ITAU UNIBANCO S.A.",
                    "pl": 5e10,
                    "pct_change": 2.1,
                    "url": "https://dados.cvm.gov.br/dataset/fi-doc-inf_diario",
                    "is_new": True,
                },
            ],
            "context": [],
        },
    }
    cands = extract_candidates(digest, max_candidates=10, min_lenses=1, min_score=0.0)
    src_ids = {s.get("id") for c in cands for s in (c.get("sources") or [])}
    assert "cvm-inf:shell" not in src_ids
    assert "cvm-inf:real" in src_ids


def test_extract_regulatory_and_competitor_candidates():
    digest = {
        "regulatory": {
            "items": [
                {
                    "id": "bcb:1",
                    "doc_type": "Resolução",
                    "subject": "Pix payment institution rules",
                    "url": "https://www.bcb.gov.br/r1",
                    "is_new": True,
                }
            ],
            "context": [],
        },
        "ofertas": {
            "items": [],
            "context": [
                {
                    "id": "of:1",
                    "issuer": "Demo payment company",
                    "security": "Debêntures",
                    "url": "https://dados.cvm.gov.br/o1",
                }
            ],
        },
        "pix_moves": {"items": [], "context": []},
    }
    cands = extract_candidates(digest, max_candidates=5)
    assert cands
    assert cands[0]["sources"]


def test_entity_fusion_from_context_when_items_empty():
    """Context-only fusion still works when emit-on-change is opted out.

    (By default require_change suppresses steady-state context restatements —
    see test_change_only_drops_steady_state_cluster — but the fusion capability
    itself must still function when a caller opts out.)"""
    digest = {
        "regulatory": {"items": [], "context": [], "count": 49, "new_count": 0},
        "sec_filings": {
            "items": [],
            "context": [
                {
                    "id": "sec:nu:1",
                    "ticker": "NU",
                    "form": "6-K",
                    "company": "Nu Holdings Ltd.",
                    "url": "https://www.sec.gov/nu",
                    "source": "SEC-EDGAR",
                },
                {
                    "id": "sec:nu:pix",
                    "ticker": "NU",
                    "form": "6-K",
                    "company": "Nu Holdings Ltd.",
                    "url": "https://www.sec.gov/nu2",
                    "source": "SEC-EDGAR",
                },
            ],
            "count": 117,
            "new_count": 0,
        },
        "ofertas": {
            "items": [],
            "context": [
                {
                    "id": "of:btg:1",
                    "issuer": "Some Issuer SA",
                    "leader": "BTG PACTUAL INVESTMENT BANKING",
                    "security": "Debêntures",
                    "url": "https://dados.cvm.gov.br/of",
                    "source": "CVM-Ofertas",
                }
            ],
            "count": 91,
            "new_count": 0,
        },
        "market": {
            "items": [
                {"institution": "ITAU", "value": 1e12, "share_pct": 14.8},
                {"institution": "NU PAGAMENTOS", "value": 1e11, "share_pct": 2.0},
            ]
        },
        "inf_diario_moves": {
            "items": [],
            "context": [
                {
                    "id": "cvm-inf:1:2026-07-16",
                    "fund_name": "ITAÚ SOBERANO RF",
                    "admin": "ITAU UNIBANCO S.A.",
                    "pl": 5e10,
                    "url": "https://dados.cvm.gov.br/dataset/fi-doc-inf_diario",
                    "cnpj": "123",
                }
            ],
            "as_of": "2026-07-16",
        },
        "pix_moves": {
            "items": [],
            "context": [
                {
                    "id": "pix:nu",
                    "institution": "NU PAGAMENTOS - IP",
                    "ispb": "18236120",
                    "tx_value": 1e9,
                }
            ],
        },
        "juros_moves": {"items": [], "context": []},
        "new_entrants": {"items": [], "context": []},
        "competitor": {"items": [], "context": []},
    }
    cands = extract_candidates(
        digest, max_candidates=10, min_lenses=2, min_score=0.4, require_change=False
    )
    assert cands, "context-only multi-lens digest must yield candidates"
    # Quality bar: multi-lens entity fusions
    assert any(c.get("kind") == "entity_fusion" for c in cands)
    assert all(len(c.get("lenses") or []) >= 2 or c.get("is_alert") for c in cands)
    entities = {e for c in cands for e in (c.get("entities") or [])}
    assert entities & {"itau", "btg", "nubank"}
    assert any(c.get("as_of") == "2026-07-16" for c in cands)
    # And by default (emit-on-change) this steady-state digest yields nothing.
    assert extract_candidates(digest, max_candidates=10, min_lenses=2, min_score=0.4) == []


def test_quality_gate_drops_single_lens_context_noise():
    digest = {
        "sec_filings": {
            "context": [
                {
                    "id": "sec:only",
                    "ticker": "XP",
                    "form": "6-K",
                    "company": "XP Inc",
                    "url": "https://sec/xp",
                }
            ]
        },
        "market": {"items": []},
        "ofertas": {"context": []},
        "regulatory": {"items": [], "context": []},
        "pix_moves": {"items": [], "context": []},
        "juros_moves": {"items": [], "context": []},
        "inf_diario_moves": {"items": [], "context": []},
        "competitor": {"items": [], "context": []},
        "new_entrants": {"items": [], "context": []},
    }
    cands = extract_candidates(digest, max_candidates=10, min_lenses=2, min_score=0.45)
    # Single-lens non-alert context should not pass the quality gate
    assert cands == []


def test_max_candidates_cap():
    digest = {
        "regulatory": {
            "items": [
                {
                    "id": f"bcb:{i}",
                    "subject": f"topic unique{i}zzzz",
                    "url": f"https://x/{i}",
                    "is_new": True,
                }
                for i in range(20)
            ]
        }
    }
    cands = extract_candidates(digest, max_candidates=3)
    assert len(cands) == 3


def test_multi_lens_entity_scores_higher_than_single():
    digest = {
        "sec_filings": {
            "context": [
                {
                    "id": "sec:stne",
                    "ticker": "STNE",
                    "form": "6-K",
                    "company": "StoneCo",
                    "url": "https://sec/stne",
                    "is_new": True,
                }
            ]
        },
        "market": {
            "items": [
                # won't match stone
                {"institution": "ITAU", "share_pct": 10, "value": 1}
            ]
        },
        "ofertas": {
            "context": [
                {
                    "id": "of:stone",
                    "issuer": "Stone Sociedade de Crédito",
                    "leader": "XP INVESTIMENTOS",
                    "security": "Debêntures",
                    "url": "https://cvm/stone",
                }
            ]
        },
    }
    cands = extract_candidates(digest, max_candidates=5)
    stone = next((c for c in cands if c.get("entity") == "stone" or "stone" in (c.get("entities") or [])), None)
    assert stone is not None
    assert len(stone.get("lenses") or []) >= 2
    assert stone["threat_score"] >= 0.4


def _steady_btg_digest():
    """A 2-lens BTG cluster built purely from steady-state context (no is_new)."""
    return {
        "ofertas": {"items": [], "context": [
            {"id": "of1", "issuer": "BTG PACTUAL", "security": "Debêntures",
             "leader": "BTG PACTUAL", "url": "https://dados.cvm.gov.br/o"}]},
        "inf_diario_moves": {"items": [], "context": [
            {"id": "inf1", "fund_name": "BTG PACTUAL TESOURO SELIC",
             "admin": "BTG PACTUAL", "pl": 5e10, "url": "https://dados.cvm.gov.br/i"}]},
    }


def test_change_only_drops_steady_state_cluster():
    d = _steady_btg_digest()
    # min_score=0 isolates the change-gate from the (now stricter) score threshold
    assert not any(
        c["kind"] == "entity_fusion"
        for c in extract_candidates(d, require_change=True, min_score=0.0)
    )
    # opting out keeps the steady-state cluster (old behavior)
    assert any(
        c["kind"] == "entity_fusion"
        for c in extract_candidates(d, require_change=False, min_score=0.0)
    )


def test_change_only_keeps_changed_cluster():
    d = _steady_btg_digest()
    # a genuine new offering (is_new) for the same entity -> emitted even change-only
    d["ofertas"]["items"] = [
        {"id": "of-new", "issuer": "BTG PACTUAL", "security": "Debêntures",
         "leader": "BTG PACTUAL", "url": "https://dados.cvm.gov.br/new", "is_new": True}
    ]
    assert any(
        c["kind"] == "entity_fusion"
        for c in extract_candidates(d, require_change=True, min_score=0.0)
    )


def test_threat_score_model_ranks_and_spreads():
    """Real scoring: strategic+novel+big-move outranks routine; bounded, explainable."""
    from src.synth.candidates import _score_threat

    routine, rf = _score_threat([
        {"_lens": "funds", "id": "f1"},  # steady routine filing, no is_new/move
    ])
    strategic, sf = _score_threat([
        {"_lens": "regulatory", "id": "r1", "is_new": True},
        {"_lens": "sec", "id": "s1", "is_new": True},
        {"_lens": "inf_diario", "id": "i1", "is_new": True, "pct_change": 45},
    ])
    assert 0.0 <= routine <= 1.0 and 0.0 <= strategic <= 1.0
    assert strategic > routine + 0.2            # meaningfully separated, not saturated
    assert strategic < 1.0                      # weighted blend doesn't peg at 1.0
    # factor breakdown is present and reflects inputs
    assert set(sf) == {"signal", "magnitude", "novelty", "breadth"}
    assert sf["signal"] == 1.0                  # regulatory present
    assert sf["novelty"] == 1.0 and rf["novelty"] == 0.3
    assert sf["magnitude"] > 0                  # the 45% move registers


def test_threat_score_magnitude_scales_with_move():
    from src.synth.candidates import _score_threat

    small, _ = _score_threat([{"_lens": "inf_diario", "id": "a", "is_new": True, "pct_change": 5}])
    big, _ = _score_threat([{"_lens": "inf_diario", "id": "b", "is_new": True, "pct_change": 80}])
    assert big > small


def test_entrant_license_class_drives_score():
    """A new credit fintech (SCD) outscores a new consórcio — same lens, diff class."""
    from src.synth.candidates import _score_threat

    scd, sf = _score_threat([
        {"_lens": "entrants", "id": "e1", "is_new": True,
         "license_class": "Crédito Direto (SCD)"},
    ])
    consorcio, cf = _score_threat([
        {"_lens": "entrants", "id": "e2", "is_new": True,
         "license_class": "Consórcio"},
    ])
    assert scd > consorcio + 0.2
    assert sf["signal"] >= 0.9 and cf["signal"] <= 0.3


def test_entrant_scd_beats_consorcio_end_to_end():
    scd = extract_candidates({
        "new_entrants": {"items": [{
            "id": "bcb-auth:1", "name": "NOVA SCD LTDA",
            "license_class": "Crédito Direto (SCD)", "entity_type": "Sociedade de Crédito Direto",
            "is_new": True}], "context": []}},
        max_candidates=5, min_lenses=1, min_score=0.0)
    con = extract_candidates({
        "new_entrants": {"items": [{
            "id": "bcb-auth:2", "name": "NOVO CONSORCIO SA",
            "license_class": "Consórcio", "entity_type": "Administradora de Consórcio",
            "is_new": True}], "context": []}},
        max_candidates=5, min_lenses=1, min_score=0.0)
    assert scd and con
    assert scd[0]["threat_score"] > con[0]["threat_score"]


def test_fatos_material_fact_high_value_and_resolves_entity():
    from src.synth.synthesize import _describe_signal
    d = {"fatos": {"items": [{
        "id": "cvm-fato:P1", "company": "BANCO BRADESCO S.A.", "name": "BANCO BRADESCO S.A.",
        "doc_type": "Fato Relevante", "subject": "Aquisição de participação relevante",
        "date": "2026-08-13", "url": "https://rad.cvm.gov.br/x", "is_new": True}],
        "context": []}}
    cands = extract_candidates(d, max_candidates=5, min_lenses=1, min_score=0.0)
    assert cands
    c = cands[0]
    assert "fatos" in c["lenses"]
    assert "bradesco" in (c.get("entities") or [])
    assert c["threat_score"] >= 0.5  # strategic disclosure + novel
    # narrative uses the Fato Relevante branch, not the regulatory one
    txt = _describe_signal({**d["fatos"]["items"][0], "_lens": "fatos"})
    assert txt.startswith("Fato Relevante")  # not the "Regulatório" branch
    assert "BANCO BRADESCO" in txt and "Aquisição de participação" in txt


def test_fiagro_pl_move_yields_solo_funds_alert():
    """A material FIAGRO PL move (task b) reuses the 'funds' lens — one NEW
    move is enough to alert solo, same as a fresh CVM fund-class filing, and
    the narrative branch must render the PL/% metric (not misdescribe it)."""
    from src.synth.synthesize import _describe_signal

    d = {
        "fiagro_moves": {
            "items": [
                {
                    "id": "cvm:fiagro:61865683000100",
                    "source": "CVM-FIAGRO",
                    "kind": "competitor",
                    "event": "pl_move",
                    "fund_name": "SANTO REIS FIAGRO IMOBILIARIO",
                    "ticker": None,
                    "cnpj": "61865683000100",
                    "admin": "PLANNER CORRETORA",
                    "manager": "X GESTORA",
                    "pl": 221_700_000.0,
                    "prev_value": 109_300_000.0,
                    "pct_change": 102.8,
                    "as_of": "2026-07-01",
                    "yyyymm": "202607",
                    "url": "https://dados.cvm.gov.br/dataset/fiagro-doc-inf_mensal",
                    "industry": "agri-funds",
                    "is_new": True,
                }
            ],
            "context": [],
        }
    }
    cands = extract_candidates(d, max_candidates=5, min_lenses=1, min_score=0.0)
    assert cands
    c = cands[0]
    assert c["kind"] == "competitor:funds"
    assert "funds" in c["lenses"]
    assert c["is_alert"] is True
    assert c["threat_score"] > 0.5  # a 102.8% PL move carries real magnitude

    txt = _describe_signal({**d["fiagro_moves"]["items"][0], "_lens": "funds"})
    assert "SANTO REIS" in txt
    assert "102,80%" in txt  # pt-BR decimal (#405)
    assert txt.startswith("Patrimônio de fundo")


def test_fiagro_cotista_move_narrative_does_not_mix_up_pl():
    """A cotista-surge event must not be rendered with the PL branch's wording
    (it carries no 'pl' field — see cvm_fiagro.for_cotista_moves)."""
    from src.synth.synthesize import _describe_signal

    sig = {
        "id": "cvm:fiagro:66397199000100",
        "event": "cotista_move",
        "fund_name": "ECOAGRO DATAGRO FIAGRO",
        "cnpj": "66397199000100",
        "admin": "ADMIN X",
        "cotistas": 2178,
        "prev_value": 1630,
        "pct_change": 33.6,
        "url": "https://dados.cvm.gov.br/dataset/fiagro-doc-inf_mensal",
        "_lens": "funds",
        "is_new": True,
    }
    txt = _describe_signal(sig)
    assert txt.startswith("Base de cotistas FIAGRO")
    assert "ECOAGRO DATAGRO" in txt and "33,60%" in txt  # pt-BR decimal (#405)
    assert "PL=" not in txt


def test_fiagro_new_registration_narrative():
    from src.synth.synthesize import _describe_signal

    sig = {
        "id": "fiagro:newreg:42336323000109",
        "event": "new_registration",
        "fund_name": "CERES CONFINA FIAGRO",
        "cnpj": "42336323000109",
        "admin": "BTG PACTUAL",
        "registered": "2026-07-08",
        "pl": 60_000_000.0,
        "url": "https://dados.cvm.gov.br/dataset/fiagro-doc-inf_mensal",
        "_lens": "funds",
        "is_new": True,
    }
    txt = _describe_signal(sig)
    assert txt.startswith("Nova classe FIAGRO registrada")
    assert "CERES CONFINA" in txt and "2026-07-08" in txt


def test_fiagro_new_registration_alone_does_not_solo_alert():
    """Anti-fabrication (QA-added): a bare new-class registration carries no
    magnitude (no pct_change) — _score_threat scores it ~0.37, below the
    default ONCA_SYNTH_MIN_SCORE=0.40 solo-alert floor, even though 'funds'
    is a HIGH_VALUE_SOLO_LENSES member. It must NOT surface as a standalone
    candidate; it needs a second corroborating lens/source to clear the gate."""
    d = {
        "fiagro_moves": {
            "items": [
                {
                    "id": "fiagro:newreg:99999999000100",
                    "event": "new_registration",
                    "fund_name": "SOME NEW FIAGRO CLASS",
                    "cnpj": "99999999000100",
                    "admin": "SOME ADMIN DTVM",
                    "registered": "2026-08-01",
                    "url": "https://dados.cvm.gov.br/dataset/fiagro-doc-inf_mensal",
                    "industry": "agri-funds",
                    "is_new": True,
                }
            ],
            "context": [],
        }
    }
    cands = extract_candidates(d, max_candidates=5, min_lenses=2, min_score=0.40)
    assert cands == []


def test_fiagro_pl_and_cotista_move_same_fund_distinct_ids_both_survive():
    """FIXED (was a defect): a fund with BOTH a material PL move and a material
    cotista move in one run must keep both. for_pl_moves()/for_cotista_moves()
    now suffix the id by event (":pl" / ":cotista"), so candidates._section_pool's
    dedup-by-id no longer silently drops the second event."""
    from src.ingest import cvm_fiagro

    cnpj = "55555555000100"
    row = {
        "id": f"cvm:fiagro:{cnpj}",
        "fund_name": "DUAL MOVE FIAGRO",
        "cnpj": cnpj,
        "pl": 140.0,
        "cotistas": 100,
        "url": "https://dados.cvm.gov.br/dataset/fiagro-doc-inf_mensal",
    }
    pl = cvm_fiagro.for_pl_moves([row])[0]
    cot = cvm_fiagro.for_cotista_moves([row])[0]
    assert pl["id"] != cot["id"]  # distinct, event-scoped ids
    for m in (pl, cot):
        m["is_new"] = True
        m["pct_change"] = 40.0
    d = {"fiagro_moves": {"items": [pl, cot], "context": []}}
    signals = _candidates._collect_signals(d)
    events = {s.get("event") for s in signals}
    assert events == {"pl_move", "cotista_move"}, (
        f"only {events} survived — the second event was dropped by id dedup"
    )


def test_fiagro_move_attributes_only_to_preresolved_entity_no_fanout():
    """FIXED P0: a FIAGRO move pre-resolved by CNPJ (``_entities``) must attribute
    to exactly that one fund — NOT fan out to co-administered funds via the shared
    administrator alias. candidates now honors ``_entities`` and bypasses the
    free-text matcher for these events."""
    move = {
        "id": "cvm:fiagro:99999999000100:pl",
        "event": "pl_move",
        "fund_name": "FUND A FIAGRO",
        "cnpj": "99999999000100",
        # shared administrator that would otherwise over-resolve via free text:
        "admin": "SHARED ADMINISTRADORA DE FUNDOS S.A.",
        "manager": "SHARED ADMINISTRADORA DE FUNDOS S.A.",
        "pl": 200.0,
        "prev_value": 100.0,
        "pct_change": 100.0,
        "is_new": True,
        "_entities": ["fund-a"],
        "url": "https://dados.cvm.gov.br/dataset/fiagro-doc-inf_mensal",
    }
    d = {"fiagro_moves": {"items": [move], "context": []}}
    cands = _candidates.extract_candidates(d, min_lenses=1)
    ents = {e for c in cands for e in (c.get("entities") or [])}
    assert ents == {"fund-a"}, f"expected only fund-a, got {ents} (fan-out?)"


def test_dou_act_is_high_value_and_resolves_entity():
    from src.synth.synthesize import _describe_signal
    d = {"dou": {"items": [{
        "id": "dou:despacho-cade-941", "company": "BANCO BTG PACTUAL", "name": "BANCO BTG PACTUAL",
        "doc_type": "Despacho", "title": "DESPACHO SG Nº 941 - Ato de Concentração",
        "organ": "Ministério da Justiça/Conselho Administrativo de Defesa Econômica",
        "date": "2026-08-13", "url": "https://www.in.gov.br/web/dou/-/despacho-cade-941",
        "is_new": True}], "context": []}}
    cands = extract_candidates(d, max_candidates=5, min_lenses=1, min_score=0.0)
    assert cands
    c = cands[0]
    assert "dou" in c["lenses"]
    assert "btg" in (c.get("entities") or [])
    assert c["threat_score"] >= 0.5
    txt = _describe_signal({**d["dou"]["items"][0], "_lens": "dou"})
    assert txt.startswith("Diário Oficial") and "(CADE)" in txt


def _c6_news(title, publisher, url, *, is_new=True):
    return {
        "id": f"news:{publisher}:{title[:8]}", "source": "News", "kind": "competitor",
        "_lens": "news", "company": "C6 Bank", "name": "C6 Bank",
        "title": title, "subject": title, "publisher": publisher, "url": url,
        "is_new": is_new,
    }


def test_corroborated_news_surfaces_for_private_entity():
    # C6 is privately held (no Fato Relevante) — earnings arrive only via press.
    # Six distinct outlets on the same result => material, must surface.
    items = [
        _c6_news("C6 Bank tem lucro de R$ 1,25 bi", "NeoFeed", "https://neofeed.com.br/a"),
        _c6_news("C6 Bank ve inadimplencia subir", "InfoMoney", "https://infomoney.com.br/b"),
        _c6_news("C6 Bank receita recorde", "Valor", "https://valor.globo.com/c"),
        _c6_news("C6 Bank lucro liquido R$1,3bi", "Exame", "https://exame.com/d"),
        _c6_news("C6 Bank amplia lucro", "Brazil Journal", "https://braziljournal.com/e"),
        _c6_news("No C6 Bank, salto de 20%", "NeoFeed", "https://neofeed.com.br/f"),
    ]
    cands = extract_candidates({"news": {"items": items, "context": []}}, max_candidates=10)
    assert len(cands) == 1
    c = cands[0]
    assert c["kind"] == "news_corroborated" and c["entity"] == "c6"
    assert c["lenses"] == ["news"]
    assert c["is_alert"] is False          # news is color, never a red alert
    assert 0.3 < c["threat_score"] < 0.6   # surfaces, but below an official delta


def test_lone_promo_headline_stays_out():
    # One outlet, two promo headlines -> not corroborated -> dropped (default gate).
    items = [
        _c6_news("C6 Bank cashback em dobro", "NeoFeed", "https://neofeed.com.br/p1"),
        _c6_news("C6 Bank promo de cartao", "NeoFeed", "https://neofeed.com.br/p2"),
    ]
    assert extract_candidates({"news": {"items": items, "context": []}}, max_candidates=10) == []


def test_news_publisher_threshold_is_tunable():
    items = [
        _c6_news("C6 Bank lucro", "NeoFeed", "https://neofeed.com.br/a"),
        _c6_news("C6 Bank receita", "Valor", "https://valor.globo.com/b"),
    ]
    # default threshold is now 2 (issue #9) -> 2 outlets admit ...
    cands = extract_candidates({"news": {"items": items, "context": []}})
    assert len(cands) == 1 and cands[0]["kind"] == "news_corroborated"
    # ... and raising it back to 3 drops them (still tunable).
    assert extract_candidates(
        {"news": {"items": items, "context": []}}, min_news_publishers=3
    ) == []


def test_news_item_surfaces_but_scores_below_official():
    from src.synth.synthesize import _describe_signal
    d = {"news": {"items": [{
        "id": "news:abc", "company": "Nubank", "name": "Nubank", "publisher": "Valor Econômico",
        "title": "Nubank tem lucro recorde no trimestre", "subject": "Nubank tem lucro recorde",
        "date": "2026-08-13", "url": "https://news.google.com/x", "is_new": True}], "context": []}}
    cands = extract_candidates(d, max_candidates=5, min_lenses=1, min_score=0.0)
    assert cands and "news" in cands[0]["lenses"]
    assert "nubank" in (cands[0].get("entities") or [])
    news_score = cands[0]["threat_score"]
    # a regulatory delta for the same entity should outrank the news item
    d2 = {"regulatory": {"items": [{"id": "bcb:1", "doc_type": "Resolução",
        "subject": "Nubank Pix rule", "url": "https://bcb/1", "is_new": True}], "context": []}}
    reg_score = extract_candidates(d2, max_candidates=5, min_lenses=1, min_score=0.0)[0]["threat_score"]
    assert reg_score > news_score
    txt = _describe_signal({**d["news"]["items"][0], "_lens": "news"})
    assert txt.startswith("Imprensa") and "Valor Econômico" in txt


def test_news_only_item_is_suppressed_at_prod_defaults():
    # A lone news headline (no corroborating lens) must NOT surface as an alert
    # under prod gating (min_lenses=2) — news is color, not a solo signal.
    d = {"news": {"items": [{
        "id": "news:promo", "company": "Nomad", "name": "Nomad",
        "title": "Cartão Nomad Explorer oferece pontos em dobro",
        "subject": "Nomad Explorer pontos em dobro",
        "date": "2026-08-17", "url": "https://news.google.com/x", "is_new": True}],
        "context": []}}
    cands = extract_candidates(d, max_candidates=5)  # prod defaults
    assert not any("nomad" in (c.get("entities") or []) for c in cands)
    # but news corroborated by a real regulatory delta for the same entity surfaces
    d["regulatory"] = {"items": [{"id": "bcb:9", "doc_type": "Resolução",
        "subject": "Nomad autorizada", "url": "https://bcb/9", "is_new": True}], "context": []}
    cands2 = extract_candidates(d, max_candidates=5)
    assert any("nomad" in (c.get("entities") or []) for c in cands2)


def test_regulatory_fusion_does_not_absorb_unrelated_entity_news():
    """An entity-less regulatory card must not staple on an unrelated tracked
    entity's news via a coincidental shared token (the Oppens-cancellation card
    that pulled in Caixa Seguridade earnings as false 'color')."""
    digest = {
        "regulatory": {
            "items": [
                {
                    "id": "bcb:cancel",
                    "doc_type": "Comunicado",
                    "subject": "Pedido de cancelamento de autorizacao de sociedade de credito",
                    "url": "https://www.bcb.gov.br/x",
                    "is_new": True,
                }
            ],
            "context": [],
        },
        "news": {
            "items": [
                {
                    "id": "news:nubank",
                    "title": "Nubank amplia credito e lucro cresce no trimestre",
                    "publisher": "Valor",
                    "url": "https://valor.example/n",
                    "is_new": True,
                }
            ],
            "context": [],
        },
    }
    cands = extract_candidates(digest, max_candidates=10, min_lenses=2, min_score=0.0)
    # No entity-less card (e.g. the regulatory one) may carry the Nubank news.
    for c in cands:
        if not c.get("entities"):
            src_ids = {s.get("id") for s in (c.get("sources") or [])}
            assert "news:nubank" not in src_ids


def test_bcg_position_from_financials():
    from src.synth import bcg
    recs = [
        {"entity_id": "itau", "revenue": 300.0, "revenue_growth": 0.05},   # leader, slow
        {"entity_id": "pine", "revenue": 3.0, "revenue_growth": 0.30},     # small, fast
        {"entity_id": "btg", "revenue": 30.0, "revenue_growth": 0.06},     # IB leader
        {"entity_id": "nofin"},                                            # no numbers
    ]
    imap = {"itau": ["banking"], "pine": ["banking"],
            "btg": ["agri-funds", "asset-management"], "nofin": ["banking"]}
    out = {r["entity_id"]: r.get("bcg") for r in bcg.position_from_financials(recs, imap)}
    assert out["itau"]["quadrant"] == "cash_cow"       # share 1.0, growth 5% -> cash cow
    assert out["pine"]["quadrant"] == "question_mark"  # share 0.01, growth 30% -> ?
    # agri-funds is excluded (leaf) -> btg grouped by asset-management, where it leads
    assert out["btg"]["industry"] == "asset-management" and out["btg"]["quadrant"] == "cash_cow"
    assert out["nofin"] is None                        # no revenue/growth -> no bcg


# --- #275: routine acts and entity-less soft fusion ----------------------------------------
def _reg_digest(doc_type, subject, severity, news):
    return {"regulatory": {"items": [{"id": "bcb:1", "doc_type": doc_type, "subject": subject,
                                      "url": "https://www.bcb.gov.br/1", "is_new": True,
                                      "severity": severity}], "context": []},
            "news": {"items": news, "context": []}}


_UNRELATED_NEWS = [
    {"id": "news:bailey", "title": "Andrew Bailey alerta para supervisão de criptoativos no Banco Central da Inglaterra",
     "publisher": "Valor", "url": "https://v/1", "is_new": True},
    {"id": "news:byd", "title": "BYD testa o Denza B3 no Brasil para lançamento",
     "publisher": "Auto", "url": "https://a/1", "is_new": True},
]


def test_routine_comunicado_absorbs_no_news_and_yields_no_card():
    # live 10-13: Comunicado 46098 (board appointments) carried Bailey/Betano/BYD and was an alert
    d = _reg_digest("Comunicado", "Divulga nomes de pessoas eleitas para cargos de órgãos estatutários "
                    "de sociedades autorizadas a funcionar pelo Banco Central do Brasil", "low", _UNRELATED_NEWS)
    cands = extract_candidates(d, max_candidates=10, min_score=0.0)
    for c in cands:
        ids = {s.get("id") for s in c.get("sources") or []}
        assert "bcb:1" not in ids, c["id"]
        assert not ({"news:bailey", "news:byd"} <= ids)


def test_routine_normative_act_is_a_solo_non_alert_card():
    d = _reg_digest("Resolução BCB", "Revoga a Resolução BCB nº 297, que dispõe sobre a transferência de "
                    "fundos por meio de DOC e TEC no Brasil", "low", _UNRELATED_NEWS)
    reg = [c for c in extract_candidates(d, max_candidates=10) if c["seed"]["id"] == "bcb:1"]
    assert len(reg) == 1
    assert reg[0]["related"] == [] and reg[0]["is_alert"] is False and reg[0]["kind"] == "regulatory"


def test_entityless_seed_needs_two_distinctive_shared_words():
    seed = {"id": "bcb:2", "_lens": "regulatory", "is_new": True, "severity": "medium",
            "subject": "Banco Central do Brasil altera regras de crédito consignado para aposentados"}
    one_generic = {"id": "news:g", "_lens": "news", "is_new": True,
                   "title": "BYD testa o Denza B3 no Brasil para lançamento"}
    on_topic = {"id": "news:t", "_lens": "news", "is_new": True,
                "title": "Aposentados terão novas regras no consignado, diz BC"}
    assert [r["id"] for r in _candidates._soft_related(seed, [one_generic, on_topic], set())] == ["news:t"]
