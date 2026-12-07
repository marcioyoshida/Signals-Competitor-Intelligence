"""#394: the registry gap per conglomerate leader, the reviewed plan's safety checks, and the
complaint-ranking name forms ("BCO DAYCOVAL S.A", "STONE IP") that the register and the
registry don't carry."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ingest import bcb_entity_history as eh  # noqa: E402
from src.ingest import reclamacoes_history as rh  # noqa: E402
from src.ingest import registry_gap as rg  # noqa: E402


def _row(code, name, leader=None, group=None):
    return {"CodInst": code, "NomeInstituicao": name, "Situacao": "A",
            "CnpjInstituicaoLider": leader, "CodConglomeradoPrudencial": group}


def _emap(root_map):
    # 11111111 leads a group with member 22222222 in 2020; in 2021 the member joins 33333333's
    # group (an acquisition). 44444444 stands alone.
    snaps = {202003: [_row("11111111", "BANCO A S.A.", "11111111", "C1"),
                      _row("22222222", "FINANCEIRA A S.A.", "11111111", "C1"),
                      _row("33333333", "BANCO B S.A.", "33333333", "C2"),
                      _row("44444444", "LOJA CFI S.A.")],
             202103: [_row("11111111", "BANCO A S.A.", "11111111", "C1"),
                      _row("22222222", "FINANCEIRA A S.A.", "33333333", "C2"),
                      _row("33333333", "BANCO B S.A.", "33333333", "C2"),
                      _row("44444444", "LOJA CFI S.A.")]}
    return eh.build_map(snaps, root_map)


def test_gap_is_counted_per_leader_at_each_rows_own_date():
    m = _emap({"33333333": "banco-b"})
    pts = [("22222222", "2020-03-31"), ("22222222", "2021-03-31"), ("11111111", "2020-03-31"),
           ("44444444", "2021-03-31"), ("33333333", "2021-03-31")]
    out = rg.measure(m, pts, [], lambda as_of: {})
    assert out["rates"] == 5 and out["rates_unattributed"] == 3
    # The member's 2020 row hangs on its then leader; its 2021 row is already banco-b's.
    assert out["gap"]["11111111"]["rates"] == 2 and out["gap"]["44444444"]["rates"] == 1
    assert "22222222" not in out["gap"]
    # Attaching the leader root closes the member too, and only at the dates it led it.
    m2 = _emap({"33333333": "banco-b", "11111111": "banco-a"})
    assert eh.entity_at(m2, "22222222", "2020-03-31") == "banco-a"
    assert eh.entity_at(m2, "22222222", "2021-03-31") == "banco-b"


def test_complaint_rows_use_leaders_then_a_unique_name():
    m = _emap({"33333333": "banco-b"})
    rows = [{"kind": "conglomerado", "name": "BCO B S.A (conglomerado)", "cnpj8": None, "as_of": "2021-03-31"},
            {"kind": "conglomerado", "name": "STONE IP (conglomerado)", "cnpj8": None, "as_of": "2021-03-31"},
            {"kind": "instituicao", "name": "LOJA CFI S.A.", "cnpj8": "44444444", "as_of": "2021-03-31"}]
    leaders = {"banco b": "33333333"}
    names = {"stone": ["stone"]}
    out = rg.measure(m, [], rows, lambda as_of: leaders, lambda n: names.get(n, []))
    assert out["complaints_unattributed"] == 1 and list(out["gap"]) == ["44444444"]


def test_name_variants_expand_abbreviations_and_drop_only_legal_tails():
    v = lambda s: rh.name_variants(rh.name_key(s))  # noqa: E731
    assert "banco daycoval" in v("BCO DAYCOVAL S.A (conglomerado)")
    assert "banco do estado do pa" in v("BCO DO EST. DO PA S.A. (conglomerado)")
    assert v("STONE IP (conglomerado)")[-1] == "stone"
    assert v("ZEMA CFI (conglomerado)")[-1] == "zema"
    assert "paypal" in v("PAYPAL DO BRASIL IP (conglomerado)")
    assert "banco" not in v("BANCO DO BRASIL (conglomerado)")
    assert v("ITAU (conglomerado)") == ["itau"]


def test_a_loose_name_never_binds_a_namesake_outside_the_ranking_or_an_ambiguous_one():
    reg = {"futuro": ["futuro"], "stone": ["stone"], "alfa": ["alfa", "alfa-corretora"],
           "futuro pension": ["futuro"]}
    inds = {"futuro": ["insurance"], "stone": ["acquiring", "fintech"]}.get
    res = lambda n: reg.get(n, [])  # noqa: E731
    assert rh.resolve_unique("FUTURO SCD (conglomerado)", res, inds) is None
    assert rh.resolve_unique("STONE IP (conglomerado)", res, inds) == "stone"
    assert rh.resolve_unique("ALFA SCFI (conglomerado)", res, inds) is None      # ambiguous
    assert rh.resolve_unique("FUTURO PENSION (conglomerado)", res, inds) == "futuro"  # exact


def test_leader_for_tries_the_variants():
    assert rh.leader_for({"banco daycoval": "62232889"}, "BCO DAYCOVAL S.A (conglomerado)") == "62232889"
    assert rh.leader_for({"banco daycoval": "62232889"}, "OUTRO (conglomerado)") is None


def _norm(s):
    return " ".join(str(s).upper().split())


def test_validate_refuses_a_moved_root_a_taken_alias_and_a_duplicate_entity():
    reviews = {"discovery:lecca": {"entity_id": "lecca", "display_name": "Lecca", "aliases": ["Lecca"],
                                   "cnpj_roots": ["07652226"]}}
    known = ["sofisa", "alfa", "yamaha"]
    ok = {"attach": {"sofisa": ["60889128"]}, "approve_reviews": ["discovery:lecca"],
          "create": [{"entity_id": "banese", "display_name": "Banese", "industries": ["banking"],
                      "cnpj_roots": ["13009717"], "aliases": ["BANESE"]}],
          "aliases": {"yamaha": ["YAMAHA MOTOR"]}}
    assert rg.validate(ok, reviews, {}, known, {}, _norm) == []
    assert rg.plan_roots(ok, reviews) == {"60889128": "sofisa", "07652226": "lecca", "13009717": "banese"}

    moved = rg.validate(ok, reviews, {"60889128": "alfa"}, known, {}, _norm)
    assert any("owned by alfa" in e for e in moved)
    taken = rg.validate(ok, reviews, {}, known, {"BANESE": "alfa"}, _norm)
    assert any("alias 'BANESE' is held by alfa" in e for e in taken)
    dup = dict(ok, create=[dict(ok["create"][0], entity_id="sofisa")])
    assert any("exists" in e for e in rg.validate(dup, reviews, {}, known, {}, _norm))
    twice = dict(ok, attach={"sofisa": ["13009717"]})
    assert any("planned for both" in e for e in rg.validate(twice, reviews, {}, known, {}, _norm))
    assert any("not a pending" in e for e in rg.validate(dict(ok, approve_reviews=["discovery:x"]),
                                                          reviews, {}, known, {}, _norm))


def test_the_committed_plan_is_well_formed():
    plan = json.loads((ROOT / "config" / "registry_cnpj_roots.json").read_text(encoding="utf-8"))
    roots = [r for rs in plan["attach"].values() for r in rs]
    roots += [r for c in plan["create"] for r in c["cnpj_roots"]]
    assert all(len(r) == 8 and r.isdigit() for r in roots)
    assert len(roots) == len(set(roots))
    ids = [c["entity_id"] for c in plan["create"]]
    assert len(ids) == len(set(ids)) and not set(ids) & set(plan["attach"])
    assert all(c["industries"] and c["display_name"] for c in plan["create"])
    # Liquidated banks stay with the #397 episodes, not the registry.
    for liquidated in ("33884941", "09526594", "33124959", "32254138", "62136254", "58497702"):
        assert liquidated not in roots
