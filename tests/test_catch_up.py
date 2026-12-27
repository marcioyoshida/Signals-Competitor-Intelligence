"""#437 "Desde a sua última visita": per person, both plans, no AI call."""
import datetime as dt
import json
from pathlib import Path

import pytest

from src.dashboard import act_api, catch_up as cu, mcp_server, roles, tenant_config
from src.synth import decision_log as dl
from tests.test_board_roles import Decisions, Members, _act

T, IND = "acme", tenant_config.INDIVIDUAL_PREFIX + "solo"
NOW = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.timezone.utc)


def _z(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _card(cid, *, run, alert=True, entity="banco_a", data_date="2026-12-20", story=None, **kw):
    c = {"id": cid, "run_at": _z(run), "date": data_date, "data_date": data_date, "is_alert": alert,
         "entity": entity, "entities": [entity], "threat_score": kw.pop("threat", 0.5),
         "industries": ["banking"], "narrative": f"título {cid}"}
    if story:
        c["story"] = story
    c.update(kw)
    return c


def _feed(*cards):
    return {"feed": list(cards)}


# ---- the pure digest ----------------------------------------------------------------------------
def test_first_visit_shows_the_last_24_hours():
    f = _feed(_card("a", run=NOW - dt.timedelta(hours=2)), _card("old", run=NOW - dt.timedelta(days=3)))
    out = cu.digest(f, since=None, base=None, now=_z(NOW))
    assert out["first_visit"] and [x["id"] for x in out["new"]] == ["a"] and out["updated"] == []
    assert out["since"] == _z(NOW - dt.timedelta(hours=24))


def test_new_changed_and_unchanged_cards_since_the_last_visit():
    since = NOW - dt.timedelta(days=1)
    before = _feed(_card("same", run=since - dt.timedelta(days=2)),
                   _card("dev", run=since - dt.timedelta(days=2), data_date="2026-12-20"),
                   _card("stage", run=since - dt.timedelta(days=2), current_stage="publicacao"),
                   _card("s1", run=since - dt.timedelta(days=2), story="ev-1"),
                   _card("quiet", run=since - dt.timedelta(days=2), alert=False, entity="banco_z"))
    base = cu.parse_snapshot(cu.snapshot(before["feed"], set()))
    after = _feed(_card("same", run=since - dt.timedelta(days=2)),
                  _card("dev", run=NOW, data_date="2026-12-26"),
                  _card("stage", run=NOW, current_stage="vigencia"),
                  _card("s1", run=since - dt.timedelta(days=2), story="ev-1"),
                  _card("s2", run=NOW, story="ev-1", threat=0.9),          # a known event, another company
                  _card("fresh", run=NOW, threat=0.2),
                  _card("mine", run=NOW, alert=False, entity="banco_w"),    # watched, not an alert
                  _card("quiet2", run=NOW, alert=False, entity="banco_z"))  # neither: not told
    out = cu.digest(after, since=_z(since), base=base, watched=["banco_w"], now=_z(NOW))
    assert not out["first_visit"]
    assert [x["id"] for x in out["new"]] == ["mine", "fresh"]               # watched first
    assert out["new"][0]["watched"] is True
    upd = {x["id"]: x["what"] for x in out["updated"]}
    assert upd == {"dev": "fato novo em 26/12", "stage": "mudou de estado: vigencia"}   # s2 not told again


def test_the_newest_run_of_a_card_is_the_one_compared():
    since = NOW - dt.timedelta(days=1)
    runs = [_card("c", run=since - dt.timedelta(days=d), data_date=f"2026-12-{20 - d}") for d in (1, 2, 3)]
    base = cu.parse_snapshot(cu.snapshot(runs, set()))
    assert len(base) == 1
    assert cu.digest(_feed(*runs), since=_z(since), base=base, now=_z(NOW))["n_updated"] == 0
    out = cu.digest(_feed(_card("c", run=NOW, data_date="2026-12-26"), *runs), since=_z(since), base=base, now=_z(NOW))
    assert [x["what"] for x in out["updated"]] == ["fato novo em 26/12"] and out["new"] == []


def test_one_row_per_event():
    since = NOW - dt.timedelta(days=1)
    out = cu.digest(_feed(_card("x1", run=NOW, story="ev", threat=0.9), _card("x2", run=NOW, story="ev")),
                    since=_z(since), base={}, now=_z(NOW))
    assert [x["id"] for x in out["new"]] == ["x1"]


def test_the_snapshot_holds_no_titles_or_ids():
    s = cu.snapshot([_card("regulatory-in-bcb-792", run=NOW)], set())
    assert "regulatory" not in s and "título" not in s and "banco_a" not in s
    assert len(s) < 40


def test_decisions_whose_grounds_moved_or_whose_review_fell_due():
    since = _z(NOW - dt.timedelta(days=1))
    decs = [{"decision_id": "d1", "question": "Q1", "outcome": "pendente", "created_at": "2026-12-20T00:00:00Z",
             "grounds": [{"what": "antigo", "seen_at": _z(NOW - dt.timedelta(days=3))},
                         {"what": "novo fato", "seen_at": _z(NOW - dt.timedelta(hours=1)), "url": "https://x"}]},
            {"decision_id": "d2", "question": "Q2", "outcome": "pendente", "created_at": "2026-09-28T09:00:00Z"},
            {"decision_id": "d3", "outcome": "acertou", "created_at": "2026-12-20T00:00:00Z",
             "grounds": [{"what": "x", "seen_at": _z(NOW)}]},
            {"decision_id": "d4", "outcome": "pendente", "created_at": "2026-12-20T00:00:00Z",
             "grounds": [{"what": "visto", "seen_at": _z(NOW - dt.timedelta(days=3))}]}]
    out = cu.digest(_feed(), since=since, base={}, decisions=decs, now=_z(NOW))
    got = {d["decision_id"]: d for d in out["decisions"]}
    assert set(got) == {"d1", "d2"}                     # closed and already-seen ones stay out
    assert got["d1"]["grounds_moved"] == 1 and got["d1"]["last"]["what"] == "novo fato"
    assert got["d2"]["review_due"] and got["d2"]["review_at"] == "2026-12-27"


# ---- the visit: one baseline per visit, per person, per account ---------------------------------
def test_a_visit_keeps_its_baseline_until_a_30_minute_gap():
    m = Members()
    s1 = cu.snapshot([_card("a", run=NOW)], set())
    assert cu.visit(T, "u1", s1, individual=False, table=m, now=_z(NOW)) == (None, None)
    assert m.items[(T, "u1")]["role"] == roles.MEMBRO           # a company member reads as membro
    # a reload ten minutes later is the same (first) visit
    assert cu.visit(T, "u1", s1, individual=False, table=m, now=_z(NOW + dt.timedelta(minutes=10))) == (None, None)
    # two hours later: a new visit whose baseline is where the last one ended
    later = NOW + dt.timedelta(hours=2)
    since, base = cu.visit(T, "u1", "", individual=False, table=m, now=_z(later))
    assert since == _z(NOW + dt.timedelta(minutes=10)) and base == cu.parse_snapshot(s1)
    # and a reload keeps it
    assert cu.visit(T, "u1", "", individual=False, table=m, now=_z(later + dt.timedelta(minutes=5))) == (since, base)
    # another person in the same account has their own
    assert cu.visit(T, "u2", s1, individual=False, table=m, now=_z(later)) == (None, None)


def test_an_individual_gets_no_role():
    m = Members()
    cu.visit(IND, "solo", "", individual=True, table=m, now=_z(NOW))
    assert "role" not in m.items[(IND, "solo")]


# ---- through the act API ------------------------------------------------------------------------
@pytest.fixture
def acct(monkeypatch):
    members, decisions = Members(), Decisions()
    now = dt.datetime.now(dt.timezone.utc)
    feed = _feed(_card("a", run=now - dt.timedelta(hours=1)), _card("w", run=now - dt.timedelta(hours=1),
                                                                     alert=False, entity="banco_w"))
    cfgs = {T: {"tenant_id": T, "modules": ["banking"], "watchlist": ["banco_w"]},
            IND: {"tenant_id": IND, "modules": ["banking"]}, "other": {"tenant_id": "other"}}
    monkeypatch.setattr(roles, "_table", lambda table=None: table or members)
    monkeypatch.setattr(dl._er, "_table", lambda table=None: table or decisions)
    monkeypatch.setattr(act_api.entity_registry, "_table", lambda table=None: table or decisions)
    monkeypatch.setattr(tenant_config, "get_tenant_config", lambda t, **k: cfgs.get(t))
    monkeypatch.setattr(act_api, "_account_feed", lambda tenant: feed)
    journal = []
    monkeypatch.setattr(act_api, "_journal", lambda *a, **k: journal.append(a))
    for did, tenant in (("dmine", T), ("dtheirs", "other")):
        decisions.items[f"DECISION#{did}"] = {
            "pk": f"DECISION#{did}", "decision_id": did, "tenant": tenant, "dec_tenant": tenant,
            "question": did, "outcome": "pendente", "created_at": _z(now - dt.timedelta(days=5)),
            "grounds": [{"what": "mudou", "seen_at": _z(now)}]}
    return {"members": members, "feed": feed, "journal": journal, "now": now}


def _age(acct, tenant, sub, hours):
    row = acct["members"].items[(tenant, sub)]
    row["visit_at"] = _z(dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours))


def test_catch_up_for_a_company_member(acct):
    st, body = _act("catch_up", {}, sub="u1")
    assert st == 200 and body["first_visit"]
    assert [x["id"] for x in body["new"]] == ["w", "a"]          # the watched company first
    # a later visit: a new card and a changed one
    _age(acct, T, "u1", 2)
    acct["feed"]["feed"].append(_card("b", run=acct["now"]))
    acct["feed"]["feed"][0]["data_date"] = "2026-12-26"
    st, body = _act("catch_up", {}, sub="u1")
    assert st == 200 and not body["first_visit"]
    assert [x["id"] for x in body["new"]] == ["b"]
    assert [x["id"] for x in body["updated"]] == ["a"]


def test_catch_up_shows_only_the_accounts_own_decisions(acct):
    _act("catch_up", {}, sub="u1")
    _age(acct, T, "u1", 2)
    st, body = _act("catch_up", {"tenant": "other"}, sub="u1")   # a body tenant is ignored
    assert st == 200 and [d["decision_id"] for d in body["decisions"]] == ["dmine"]


def test_catch_up_on_the_individual_plan(acct):
    st, body = _act("catch_up", {}, sub="solo", tenant=IND)
    assert st == 200 and [x["id"] for x in body["new"]] == ["a"]
    assert "role" not in acct["members"].items[(IND, "solo")]


def test_catch_up_is_signed_in_only_unjournaled_and_not_an_agent_tool(acct, monkeypatch):
    _act("catch_up", {}, sub="u1")
    assert not any(a and a[1] == "catch_up" for a in acct["journal"])
    assert "catch_up" in act_api._NO_MCP and "catch_up" in act_api._NO_REPLAY
    monkeypatch.setattr(act_api, "_authorize", lambda event: ("operator", True))
    monkeypatch.setattr("src.dashboard.auth.origin_secret_ok", lambda event: True)
    r = act_api.lambda_handler({"requestContext": {"http": {"method": "POST"}},
                                "body": json.dumps({"intent": "catch_up", "args": {"tenant": T, "_sub": "u1"}})}, None)
    assert r["statusCode"] == 403                                 # the operator leg names no person


def test_catch_up_says_so_when_it_cannot_answer(acct, monkeypatch):
    def boom(tenant):
        raise RuntimeError("s3")
    monkeypatch.setattr(act_api, "_account_feed", boom)
    st, body = _act("catch_up", {}, sub="u1")
    assert st == 503 and "new" not in body


def test_account_deletion_removes_the_visit(acct):
    from src.dashboard import account

    _act("catch_up", {}, sub="u1")
    assert account.purge_member("u1", T) == 1 and (T, "u1") not in acct["members"].items


def test_the_page_asks_the_server_and_keeps_a_device_fallback():
    html = Path("src/dashboard/site/v3/index.html").read_text()
    assert 'conselhoAct("catch_up"' in html and "Desde a sua última visita" in html
    assert "hoje-alertas" in html and "hojeBaseline(OFFICER)" in html
