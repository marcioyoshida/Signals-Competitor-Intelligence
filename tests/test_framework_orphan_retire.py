"""#429 — framework notes written from cards a clean-up removed are retired, not deleted."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "framework_orphan_retire", Path(__file__).resolve().parents[1] / "scripts" / "framework_orphan_retire.py")
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)


def _b(i, ev, fw=None, ent="fundo"):
    return {"id": i, "entity": ent, "evidence": ev, **({"framework": fw} if fw else {})}


def test_a_note_on_removed_cards_only_is_retired_and_one_with_a_live_card_stays():
    cur = {"bullets": [_b("p1", ["gone-a", "gone-b"], "porter"), _b("p2", ["gone-a", "live"], "porter")],
           "retirements": []}
    assert R.plan(cur, {"gone-a", "gone-b"}, tows_pairs={}, beliefs={}) == {"p1": "evidence removed"}


def test_an_already_retired_note_is_left_alone():
    cur = {"bullets": [_b("p1", ["gone-a"], "porter")], "retirements": [{"target_bullet_id": "p1"}]}
    assert R.plan(cur, {"gone-a"}, tows_pairs={}, beliefs={}) == {}


def test_tows_goes_when_it_touches_a_removed_card_and_a_pair_is_no_longer_held():
    cur = {"bullets": [_b("t1", ["gone-a", "live"], "tows"), _b("t2", ["gone-a", "live"], "tows"),
                       _b("t3", ["live"], "tows")], "retirements": []}
    pairs = {"t1": ["fundo:x:S", "fundo:y:O"], "t2": ["fundo:x:S", "fundo:z:O"], "t3": ["fundo:q:S"]}
    held = {"fundo": {"fundo:x:S", "fundo:z:O"}}
    assert R.plan(cur, {"gone-a"}, tows_pairs=pairs, beliefs=held) == {
        "t1": "pairs a note that rested on a removed card"}


def test_seven_s_goes_when_any_of_its_cards_was_removed():
    cur = {"bullets": [_b("s1", ["gone-a", "live"], "seven_s"), _b("s2", ["live"], "seven_s")],
           "retirements": []}
    assert R.plan(cur, {"gone-a"}, tows_pairs={}, beliefs={}) == {"s1": "built partly on a removed card"}


def test_only_pending_proposals_on_removed_cards_are_rejected():
    store = {"proposals": [
        {"id": "a", "status": "pending", "evidence": ["gone-a"]},
        {"id": "b", "status": "pending", "narrative_id": "gone-a"},
        {"id": "c", "status": "pending", "evidence": ["gone-a", "live"]},
        {"id": "d", "status": "approved", "evidence": ["gone-a"]},
        {"id": "e", "status": "pending"},
    ]}
    assert [p["id"] for p in R.stale_proposals(store, {"gone-a"})] == ["a", "b"]


def test_a_pending_review_of_a_retired_note_is_settled():
    store = {"proposals": [
        {"id": "stale:p1:2026-11-01", "kind": "stale", "status": "pending", "target_bullet_id": "p1"},
        {"id": "stale:p2:2026-11-01", "kind": "stale", "status": "pending", "target_bullet_id": "p2"},
        {"id": "stale:p1:2026-10-01", "kind": "stale", "status": "rejected", "target_bullet_id": "p1"},
    ]}
    assert [p["id"] for p in R.settled_reviews(store, {"p1"})] == ["stale:p1:2026-11-01"]
