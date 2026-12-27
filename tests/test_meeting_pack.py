"""#437 meeting-timed pack: meeting dates per company account and a brief before each one."""
import datetime as dt
import json
from pathlib import Path

import pytest

from src.dashboard import act_api, meetings as mt, roles, tenant_config
from src.synth import decision_log as dl
from tests.test_board_roles import Decisions, Members, _act

T, IND = "acme", tenant_config.INDIVIDUAL_PREFIX + "solo"
TODAY = dt.date(2027, 1, 10)


# ---- dates --------------------------------------------------------------------------------------
def test_dates_are_validated_and_past_meetings_stay_as_history():
    ms = mt.clean(["2027-02-01", "2027-01-20", "2027-01-20"], previous=["2026-12-15", "2027-03-01"], today=TODAY)
    assert ms == ["2026-12-15", "2027-01-20", "2027-02-01"]      # a future date not resent is removed
    for bad, msg in ((["2027-01-09"], "já passou"), (["20270120"], "inválida"), (["2028-06-01"], "400 dias"),
                     ([f"2027-02-{d:02d}" for d in range(1, 10)], "no máximo"), ("2027-02-01", "informe")):
        with pytest.raises(mt.Invalid, match=msg):
            mt.clean(bad, today=TODAY)


def test_the_period_starts_at_the_previous_meeting():
    ms = ["2026-12-15", "2027-01-20"]
    assert mt.previous_meeting(ms, "2027-01-20") == "2026-12-15"
    assert mt.previous_meeting(ms, "2026-12-15") == "2026-11-15"   # none before: 30 days
    assert mt.due(ms + ["2027-01-13", "2027-01-14"], TODAY) == ["2027-01-13"]   # 3 days out, through the day
    assert mt.due(["2027-01-10"], TODAY) == ["2027-01-10"]
    assert "20/01/2027" in mt.task_for("2027-01-20", "2026-12-15") and 10 <= len(mt.task_for("2027-01-20", "2026-12-15")) <= 800


# ---- the daily job ------------------------------------------------------------------------------
def test_the_job_starts_one_brief_per_meeting_and_retries_a_refusal():
    rows = [{"tenant_id": T, "meetings": ["2026-12-15", "2027-01-13", "2027-02-01"]},
            {"tenant_id": IND, "meetings": ["2027-01-13"]},             # individuals: never
            {"tenant_id": "poor", "meetings": ["2027-01-12"]},
            {"tenant_id": "none"}]
    started, saved, journal = [], {}, []

    def start(tenant, date, since):
        started.append((tenant, date, since))
        return (202, {"run_id": f"r-{tenant}-{date}"}) if tenant == T else (402, {"reason": "not_paying:trial"})

    res = mt.run_job(tenants=rows, start=start, save=lambda t, p: saved.__setitem__(t, p),
                     journal=lambda t, d: journal.append((t, d)), today=TODAY, now="2027-01-10T11:30:00Z")
    assert started == [(T, "2027-01-13", "2026-12-15"), ("poor", "2027-01-12", "2026-12-13")]
    assert saved[T]["2027-01-13"]["run_id"] == "r-acme-2027-01-13" and saved["poor"]["2027-01-12"]["status"] == "refused"
    assert res == {"started": 1, "refused": 1, "kept": 0, "failed": 0} and len(journal) == 2
    # the next day: the started one is kept, the refused one is tried again
    rows[0]["meeting_packs"], rows[2]["meeting_packs"] = saved[T], saved["poor"]
    started.clear()
    res = mt.run_job(tenants=rows, start=start, save=lambda t, p: None, journal=lambda t, d: None,
                     today=TODAY + dt.timedelta(days=1), now="x")
    assert started == [("poor", "2027-01-12", "2026-12-13")] and res["kept"] == 1


def test_one_failing_account_does_not_stop_the_others():
    def start(tenant, date, since):
        if tenant == "a":
            raise RuntimeError("boom")
        return 202, {"run_id": "r"}
    res = mt.run_job(tenants=[{"tenant_id": "a", "meetings": ["2027-01-12"]}, {"tenant_id": "b", "meetings": ["2027-01-12"]}],
                     start=start, save=lambda t, p: None, journal=lambda t, d: None, today=TODAY, now="x")
    assert res["failed"] == 1 and res["started"] == 1


def test_only_the_exact_scheduled_event_runs_the_job(monkeypatch):
    calls = []
    monkeypatch.setattr(act_api, "run_meeting_job", lambda: calls.append(1) or {"status": "ok"})
    assert act_api.lambda_handler({"meeting_packs": "scheduled"}, None) == {"status": "ok"}
    r = act_api.lambda_handler({"meeting_packs": "scheduled", "requestContext": {"http": {"method": "POST"}},
                                "body": "{}"}, None)
    assert calls == [1] and r["statusCode"] == 403


def test_the_job_uses_the_board_briefs_own_start_and_gate(monkeypatch):
    seen = {}

    def brief(args, actor):
        seen.update(args=args, actor=actor)
        return "applied", 202, {"run_id": "r1"}
    monkeypatch.setattr(act_api, "_act_board_brief", brief)
    monkeypatch.setattr(tenant_config, "list_tenant_items",
                        lambda **k: [{"tenant_id": T, "meetings": [(dt.date.today() + dt.timedelta(days=2)).isoformat()]}])
    saved = {}
    monkeypatch.setattr(tenant_config, "set_meeting_packs", lambda t, p, **k: saved.update({t: p}))
    monkeypatch.setattr(act_api, "_journal", lambda *a, **k: None)
    out = act_api.run_meeting_job()
    assert out["started"] == 1 and seen["actor"] == mt.ACTOR
    assert seen["args"]["tenant_id"] == T and seen["args"]["_idem"].startswith("meeting:")
    assert "tenant" not in seen["args"]          # the operator form: the gate reads the named account


# ---- through the act API ------------------------------------------------------------------------
class Cfg:
    def __init__(self, rows):
        self.rows = rows

    def get_item(self, Key, **_):
        it = self.rows.get(Key["tenant_id"])
        return {"Item": dict(it)} if it else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, ConditionExpression=None, **_):
        field, val = UpdateExpression[4:].split(" = ")
        self.rows[Key["tenant_id"]][field] = ExpressionAttributeValues[val]


@pytest.fixture
def acct(monkeypatch):
    members, decisions = Members(), Decisions()
    soon = (dt.date.today() + dt.timedelta(days=2)).isoformat()
    rows = {T: {"tenant_id": T, "modules": ["banking"], "meetings": [soon], "watchlist": ["banco_w"],
                "meeting_packs": {soon: {"run_id": "r1", "status": "started"}}},
            IND: {"tenant_id": IND}}
    cfg = Cfg(rows)
    monkeypatch.setattr(tenant_config, "_table", lambda table=None: table or cfg)
    monkeypatch.setattr(tenant_config, "get_tenant_config", lambda t, **k: rows.get(t))
    monkeypatch.setattr(roles, "_table", lambda table=None: table or members)
    monkeypatch.setattr(dl._er, "_table", lambda table=None: table or decisions)
    monkeypatch.setattr(act_api.entity_registry, "_table", lambda table=None: table or decisions)
    now = dt.datetime.now(dt.timezone.utc)
    z = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    feed = {"feed": [{"id": "c1", "run_at": z(now), "is_alert": True, "entity": "banco_a", "threat_score": 0.4},
                     {"id": "c2", "run_at": z(now), "is_alert": False, "entity": "banco_w", "threat_score": 0.1},
                     {"id": "old", "run_at": z(now - dt.timedelta(days=90)), "is_alert": True, "entity": "banco_a"}]}
    monkeypatch.setattr(act_api, "_account_feed", lambda tenant: feed)
    journal = []
    monkeypatch.setattr(act_api, "_journal", lambda *a, **k: journal.append(a))
    decisions.items["DECISION#d1"] = {"pk": "DECISION#d1", "decision_id": "d1", "tenant": T, "dec_tenant": T,
                                      "question": "Q", "outcome": "pendente", "created_at": z(now - dt.timedelta(days=3)),
                                      "grounds": [{"what": "mudou", "seen_at": z(now)}]}
    decisions.items["DECISION#x"] = {"pk": "DECISION#x", "decision_id": "x", "tenant": "other", "dec_tenant": "other",
                                     "outcome": "pendente", "created_at": z(now), "grounds": [{"seen_at": z(now)}]}
    return {"rows": rows, "soon": soon, "journal": journal, "members": members}


def test_status_and_the_pack_of_one_meeting(acct):
    st, body = _act("meeting_status", {})
    assert st == 200 and [m["date"] for m in body["upcoming"]] == [acct["soon"]]
    assert body["upcoming"][0]["pack"]["run_id"] == "r1"
    st, body = _act("meeting_status", {"date": acct["soon"]})
    m = body["meeting"]
    assert [c["id"] for c in m["cards"]] == ["c2", "c1"]            # watched first, the old one out of period
    assert [d["decision_id"] for d in m["decisions"]] == ["d1"] and m["open_decisions"] == 1
    assert _act("meeting_status", {"date": "2031-01-01"})[0] == 404
    assert not any(a[1] == "meeting_status" for a in acct["journal"])


def test_dates_are_set_by_the_people_who_record(acct):
    later = (dt.date.today() + dt.timedelta(days=40)).isoformat()
    st, body = _act("set_meetings", {"dates": [acct["soon"], later]})
    assert st == 200 and acct["rows"][T]["meetings"] == [acct["soon"], later]
    assert _act("set_meetings", {"dates": ["2020-01-01"]})[0] == 400
    # once roles are on, a membro can read the dates but not change them
    roles.touch(T, "u1", "u1@acme.test")
    acct["rows"][T]["roles_on"] = True
    assert _act("set_meetings", {"dates": [later]}, sub="u1")[0] == 403
    assert _act("meeting_status", {}, sub="u1")[0] == 200
    acct["members"].items[(T, "u1")]["role"] = roles.SECRETARIA
    assert _act("set_meetings", {"dates": [later]}, sub="u1")[0] == 200


def test_individuals_have_no_meetings(acct):
    assert _act("meeting_status", {}, sub="solo", tenant=IND)[0] == 403
    assert _act("set_meetings", {"dates": []}, sub="solo", tenant=IND)[0] == 403


def test_agents_cannot_set_dates_that_start_paid_runs():
    assert "set_meetings" in act_api._NO_MCP and "set_meetings" in roles.RECORD


def test_the_schedule_and_the_page():
    infra = Path("infra/app.py").read_text()
    assert "OncaMeetingPackDaily" in infra and '{"meeting_packs": "scheduled"}' in infra
    html = Path("src/dashboard/site/v3/index.html").read_text()
    assert 'conselhoAct("meeting_status"' in html and 'conselhoAct("set_meetings"' in html
    assert "Reuniões do conselho" in html
