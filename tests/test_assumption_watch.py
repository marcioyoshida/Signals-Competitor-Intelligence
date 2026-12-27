"""#447 — assumption watch: premises on a decision, baselines, the sweep, the review."""
import copy

import pytest

from src.synth import grounds as g

FEED = {
    "entities": [{"entity": "alfa", "label": "Alfa"}, {"entity": "beta", "label": "Beta"}],
    "feed": [
        {"id": "c1", "kind": "entity_fusion", "is_alert": True, "entities": ["alfa"], "date": "2026-12-20",
         "citations": [{"label": "x", "url": "https://ex.test/1"}]},
        {"id": "c2", "kind": "competitor:news", "is_alert": False, "entities": ["alfa"], "date": "2026-12-21"},
        {"id": "regulatory-res-cmn-1", "kind": "regulatory_lifecycle", "date": "2026-12-20",
         "source_ids": ["dou:a"], "brief": "Resolução CMN 1"},
    ],
    "enforcement": [],
    "distress": [],
    "sector_events": [{"id": "sector_event:banking:x", "title": "Novo marco", "date": "2026-12-22",
                       "sources": [{"id": "s1", "url": "https://ex.test/s1", "date": "2026-12-22"}]}],
    "macro": {"selic": {"current": 13.75, "as_of": "2026-12-26"},
              "focus": [{"indicator": "IPCA", "ref_year": 2026, "median": 5.2, "date": "2026-12-18"}]},
}


def _asm(kind, wid, text="premissa"):
    return [{"text": text, "watch": {"kind": kind, "id": wid}}]


def test_a_premise_names_something_the_account_watches_or_is_refused():
    with pytest.raises(g.Invalid):
        g.clean(_asm("entity", "gama"), FEED)
    with pytest.raises(g.Invalid):
        g.clean(_asm("mood", "alfa"), FEED)
    with pytest.raises(g.Invalid):
        g.clean([{"text": " ", "watch": {"kind": "entity", "id": "alfa"}}], FEED)
    with pytest.raises(g.Invalid):
        g.clean(_asm("entity", "alfa") * (g.MAX_ASSUMPTIONS + 1), FEED)
    a = g.clean(_asm("entity", "alfa"), FEED, role="secretaria")[0]
    assert a["watch"]["label"] == "Alfa" and a["by"] == "person" and a["role"] == "secretaria"
    assert len(a["base"]["keys"]) == 1             # c1 exists today: it is the baseline, not news


def test_nothing_changes_until_new_evidence_arrives():
    d = {"decision_id": "d1", "outcome": "pendente",
         "assumptions": g.clean(_asm("entity", "alfa") + _asm("rule", "regulatory-res-cmn-1")
                                + _asm("indicator", "selic") + _asm("indicator", "focus:IPCA:2026"), FEED)}
    assert g.sweep_decision(d, FEED) is None


def test_a_new_alert_an_amending_act_and_a_new_rate_are_each_raised_once():
    d = {"decision_id": "d1", "outcome": "pendente",
         "assumptions": g.clean(_asm("entity", "alfa") + _asm("rule", "regulatory-res-cmn-1")
                                + _asm("indicator", "selic"), FEED)}
    f2 = copy.deepcopy(FEED)
    f2["feed"].append({"id": "c3", "kind": "entity_fusion", "is_alert": True, "entities": ["alfa"]})
    f2["feed"].append({"id": "c4", "kind": "competitor:news", "is_alert": False, "entities": ["alfa"]})  # not an alert
    f2["feed"].append({"id": "regulatory-res-cmn-2", "kind": "regulatory_lifecycle", "brief": "Resolução CMN 2",
                       "changes": [{"verb": "revoga", "targets": [{"instrument": "res-cmn-1"}]}]})
    f2["macro"]["selic"]["current"] = 13.5
    asm, new = g.sweep_decision(d, f2)
    assert sorted(e["a"] for e in new) == [0, 1, 2]
    assert {e["what"] for e in new} == {"evento", "revoga", "novo valor"}
    d["assumptions"] = asm
    assert g.sweep_decision(d, f2) is None         # the baseline absorbed them


def test_focus_moves_only_past_the_step():
    d = {"decision_id": "d1", "outcome": "pendente", "assumptions": g.clean(_asm("indicator", "focus:IPCA:2026"), FEED)}
    f2 = copy.deepcopy(FEED)
    f2["macro"]["focus"][0]["median"] = 5.4
    assert g.sweep_decision(d, f2) is None
    f2["macro"]["focus"][0]["median"] = 5.5
    assert g.sweep_decision(d, f2)[1][0]["title"].endswith("5.2 → 5.5")


def test_closed_decisions_are_not_watched():
    d = {"decision_id": "d1", "outcome": "favoravel", "assumptions": g.clean(_asm("indicator", "selic"), FEED)}
    f2 = copy.deepcopy(FEED)
    f2["macro"]["selic"]["current"] = 12.0
    assert g.sweep_decision(d, f2) is None


def test_an_unchanged_premise_keeps_its_baseline_and_author():
    first = g.clean(_asm("entity", "alfa"), FEED, by="agent", agent="cso")
    f2 = copy.deepcopy(FEED)
    f2["feed"].append({"id": "c9", "kind": "x", "is_alert": True, "entities": ["alfa"]})
    again = g.clean(_asm("entity", "alfa") + _asm("entity", "beta", "outra"), f2, previous=first, role="secretaria")
    assert again[0] is first[0] and again[0]["by"] == "agent" and again[1]["by"] == "person"


def test_the_sweep_reads_each_account_in_its_own_scope_and_owes_the_owner_seat():
    da = {"decision_id": "a1", "outcome": "pendente", "owner_seat": "s-a", "actor": "s-old",
          "assumptions": g.clean(_asm("indicator", "selic"), FEED)}
    db = {"decision_id": "b1", "outcome": "pendente", "actor": "s-b",
          "assumptions": g.clean(_asm("indicator", "selic"), FEED)}
    moved = copy.deepcopy(FEED)
    moved["macro"]["selic"]["current"] = 12.5
    feeds = {"ta": moved, "tb": FEED}
    saved, journal = [], []
    owed = g.sweep(["ta", "tb"], decisions_of=lambda t: {"ta": [da], "tb": [db]}[t], feed_of=feeds.get,
                   save=lambda d, a, n: saved.append(d["decision_id"]) or True,
                   journal=lambda did, e: journal.append(did))
    assert saved == ["a1"] and journal == ["a1"] and list(owed) == [("ta", "s-a")]


def test_a_lost_save_raises_nothing():
    d = {"decision_id": "a1", "outcome": "pendente", "actor": "s",
         "assumptions": g.clean(_asm("indicator", "selic"), FEED)}
    moved = copy.deepcopy(FEED)
    moved["macro"]["selic"]["current"] = 12.5
    journal = []
    owed = g.sweep(["t"], decisions_of=lambda t: [d], feed_of=lambda t: moved, save=lambda *a: False,
                   journal=lambda *a: journal.append(a))
    assert owed == {} and journal == []


def test_the_register_view_hides_baselines_and_counts_unreviewed_events():
    d = {"assumptions": g.clean(_asm("entity", "alfa"), FEED),
         "grounds": [{"a": 0, "key": "k1", "seen_at": "2026-12-27T10:00:00+00:00"},
                     {"a": 0, "key": "k2", "seen_at": "2026-12-28T10:00:00+00:00"}],
         "grounds_reviewed_at": "2026-12-27T12:00:00+00:00"}
    p = g.public(d)
    assert "base" not in str(p["assumptions"]) and p["grounds_open"] == 1


# ---- through the act API, the sweep wiring, the push, the register and the page -----------------
import json
import re
from decimal import Decimal
from pathlib import Path

from src.dashboard import act_api, decisions_register as reg, push, roles
from src.synth import decision_log as dl
from tests.test_board_roles import Members, _act, _join, _record, _roles_on, world  # noqa: F401
from tests.test_board_roles import Decisions as _SeatDecisions


class CondFailed(Exception):
    """Named like DynamoDB's ConditionalCheckFailedException."""


CondFailed.__name__ = "ConditionalCheckFailedException"


class Decisions(_SeatDecisions):
    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues, **kw):
        if "owner_seat" in UpdateExpression:
            return super().update_item(Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues)
        it, v = self.items.get(Key["pk"]), ExpressionAttributeValues
        ok = it is not None
        if ok and ":p" in v:
            ok = it.get("outcome") == v[":p"] and (it.get("asm_v", 0) == v[":v"])
        if ok and "attribute_exists(grounds)" in ConditionExpression:
            ok = "grounds" in it
        if not ok:
            raise CondFailed()
        _walk_no_float(v)
        for part in UpdateExpression[4:].split(","):
            lhs, rhs = (x.strip() for x in part.split("="))
            it[lhs] = v[rhs]


def _walk_no_float(x):
    assert not isinstance(x, float), "DynamoDB stores no Python float"
    for y in (x.values() if isinstance(x, dict) else x if isinstance(x, list) else []):
        _walk_no_float(y)


@pytest.fixture
def acct(world, monkeypatch):
    decs = Decisions()
    monkeypatch.setattr(dl._er, "_table", lambda table=None: table or decs)
    monkeypatch.setattr(act_api, "_account_feed", lambda tenant: FEED)
    world["decisions"] = decs
    return world


def _premise(did, sub="u1", assumptions=None):
    return _act("set_assumptions", {"decision_id": did, "assumptions": assumptions or [
        {"text": "a Selic cai", "watch": {"kind": "indicator", "id": "selic"}}]}, sub=sub)


def test_premises_are_set_through_the_act_api_with_a_baseline_and_journaled(acct):
    did = _record()[1]["decision_id"]
    s, b = _premise(did)
    assert s == 200 and b["assumptions"][0]["label"] == "Selic" and "base" not in json.dumps(b)
    d = acct["decisions"].items[f"DECISION#{did}"]
    assert d["assumptions"][0]["base"]["value"] == "13.75" and d["asm_v"] == 1
    assert [j for j in acct["journal"] if j[0] == f"DECISION#{did}" and j[1] == "set_assumptions"]
    s, b = _premise(did, assumptions=[{"text": "x", "watch": {"kind": "entity", "id": "gama"}}])
    assert s == 400                                  # outside the account's scope


def test_premises_follow_the_roles_and_the_account(acct):
    _roles_on(acct)
    _join(acct, "sec", roles.SECRETARIA)
    did = _record(sub="sec")[1]["decision_id"]
    _join(acct, "u1")
    assert _premise(did, sub="u1")[0] == 403         # a membro proposes, doesn't record
    assert _premise(did, sub="sec")[0] == 200
    assert _act("set_assumptions", {"decision_id": did, "assumptions": []}, sub="x", tenant="other")[0] == 404


def test_a_closed_decision_keeps_its_premises(acct):
    did = _record()[1]["decision_id"]
    _act("set_outcome", {"decision_id": did, "outcome": "favoravel"})
    s, b = _premise(did)
    assert (s, b["reason"]) == (409, "closed")


def test_a_decision_may_be_recorded_with_its_premises(acct):
    s, b = _act("record_decision", {"officer": "cso", "recommendation": "r", "verdict": "aprovado", "context_id": "t9",
                                    "assumptions": [{"text": "Alfa segue líder", "watch": {"kind": "entity", "id": "alfa"}}]})
    assert s == 200 and b["assumptions"][0]["kind"] == "entity"
    s, b = _act("record_decision", {"officer": "cso", "recommendation": "r", "verdict": "aprovado", "context_id": "t10",
                                    "assumptions": [{"text": "x", "watch": {"kind": "entity", "id": "gama"}}]})
    assert s == 200 and b["assumptions_error"]       # the decision stands; the bad premise is said


def test_the_sweep_stores_each_event_once_and_review_keeps_the_decision(acct):
    did = _record()[1]["decision_id"]
    _premise(did)
    moved = copy.deepcopy(FEED)
    moved["macro"]["selic"]["current"] = 12.5
    kw = dict(scope=lambda f, m: f, modules=lambda t, g: ["banking"], tenants=["acme"],
              decisions_of=lambda t: [dict(x) for x in acct["decisions"].items.values() if x.get("tenant") == t])
    owed = push.grounds_sweep(moved, **kw, save=lambda d, a, n: dl.save_grounds(
        d["decision_id"], a, (list(d.get("grounds") or []) + n), expect_v=int(d.get("asm_v") or 0)),
        journal=lambda i, e: acct["journal"].append((f"DECISION#{i}", "grounds_changed", e)))
    assert list(owed) == [("acme", "u1")] and len(owed[("acme", "u1")]) == 1
    again = push.grounds_sweep(moved, **kw, save=lambda *a: pytest.fail("raised twice"), journal=lambda *a: None)
    assert again == {}
    d = acct["decisions"].items[f"DECISION#{did}"]
    assert d["grounds"][0]["what"] == "novo valor" and d["outcome"] == "pendente"
    r = reg.row(d, tenant="acme", viewer="u1", today="2026-12-27")
    assert r["grounds_open"] == 1
    assert _act("review_grounds", {"decision_id": did})[0] == 200
    d = acct["decisions"].items[f"DECISION#{did}"]
    assert reg.row(d, tenant="acme", viewer="u1", today="2026-12-27")["grounds_open"] == 0
    assert d["outcome"] == "pendente" and d["verdict"] == "aprovado"


def test_the_owner_seat_gets_a_push_count_for_its_grounds(monkeypatch):
    sub = {"pk": "SUB#1", "endpoint": "https://push.test/1", "tenant": "acme", "user": "u1", "primed": True,
           "prefs": {"types": []}}
    sent = []
    import datetime as _d
    tally = push.notify({}, [sub], now=_d.datetime(2026, 12, 27, 12, tzinfo=push.BRT),
                        send=lambda ep, n: sent.append(n) or 201, save=lambda s: None, drop=lambda s: None,
                        bump=lambda k: None, scope=lambda f, m: {}, modules=lambda t, g: ["banking"],
                        extra=lambda s: [("grounds", "d1:k1")] if s["user"] == "u1" else [])
    assert tally["sent"] == 1 and sent == [1]


def test_agent_premises_never_leave_onca():
    d = {"decision_id": "d1", "created_at": "2026-12-27T10:00:00+00:00", "actor": "u1", "verdict": "aprovado",
         "outcome": "pendente", "officer": "cso",
         "assumptions": g.clean(_asm("entity", "alfa", "escrita por pessoa"), FEED)
         + g.clean(_asm("entity", "beta", "proposta por agente"), FEED, by="agent", agent="cso")}
    r = reg.row(d, tenant="acme", viewer="u1", today="2026-12-27")
    assert {a["by"] for a in r["assumptions"]} == {"person", "agent"}
    rec = reg.for_export(r, tenant="acme", raw=d)
    text = reg.to_csv([rec]) + json.dumps(reg.pdf_blocks([rec], export_id="e", sha="s", scope="x",
                                                       now=__import__("datetime").datetime(2026, 12, 27)), ensure_ascii=False)
    assert "escrita por pessoa" in text and "proposta por agente" not in text and "premissas" in text


HTML = (Path(__file__).resolve().parents[1] / "src/dashboard/site/v3/index.html").read_text(encoding="utf-8")


def test_the_page_shows_premises_and_changed_grounds_and_hides_editing_from_a_membro():
    det = HTML[HTML.index("function decDetail"):HTML.index("function renderDecisoes")]
    assert "premSection(d)" in det and "dcOutcome(d)" in det
    prem = HTML[HTML.index("const PREM = "):HTML.index("// ---- #426 board roles")]
    assert prem.count("teamMayRecord()") >= 2 and "Marcar como revisto" in prem
    assert set(re.findall(r'conselhoAct\("([a-z_]+)"', prem)) == {"assumption_options", "set_assumptions",
                                                                   "review_grounds", "set_outcome"}
    assert "body.role-membro .dc-premf" in HTML and 'hojeSec("dc-atencao", "Pedem atenção"' in HTML
