"""#424 — a client sees its own decisions, only its own, and decides an item once."""
import datetime as dt
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.dashboard import act_api, feed_api, feed_builder, tenant_config
from src.synth import decision_log as dl
from src.synth import executive
from tests.test_executive import _feed as exec_feed


class ConditionalCheckFailedException(Exception):
    pass


class Table:
    """In-memory table with the two condition forms the claim uses, and the tenant index."""

    def __init__(self):
        self.items = {}
        self.queries = []

    def get_item(self, Key, **_):
        it = self.items.get(Key["pk"])
        return {"Item": dict(it)} if it else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        cur = self.items.get(Item["pk"])
        if ConditionExpression == "attribute_not_exists(pk)" and cur:
            raise ConditionalCheckFailedException()
        if ConditionExpression == "decision_id = :d" and (
                not cur or cur["decision_id"] != ExpressionAttributeValues[":d"]):
            raise ConditionalCheckFailedException()
        assert not any(isinstance(v, float) for v in Item.values()), "DynamoDB refuses floats"
        self.items[Item["pk"]] = dict(Item)

    def delete_item(self, Key):
        self.items.pop(Key["pk"], None)

    def query(self, IndexName, KeyConditionExpression, ScanIndexForward, **_):
        assert IndexName == dl.TENANT_INDEX
        tenant = KeyConditionExpression.get_expression()["values"][1]
        self.queries.append(tenant)
        rows = [dict(i) for i in self.items.values() if i.get("dec_tenant") == tenant]
        return {"Items": sorted(rows, key=lambda r: r["created_at"], reverse=not ScanIndexForward)}


@pytest.fixture
def tbl(monkeypatch):
    t = Table()
    monkeypatch.setattr(dl._er, "_table", lambda table=None: table or t)
    monkeypatch.setattr(dl._er, "_log", lambda *a, **k: None)
    return t


def _decide(ctx, tenant="acme", verdict="aprovado", **k):
    return dl.record_decision(officer="cso", recommendation="r", verdict=verdict, actor="u1",
                              context_id=ctx, tenant=tenant, **k)


def _age(tbl, it, days):
    when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    tbl.items[f"DECISION#{it['decision_id']}"]["created_at"] = when.isoformat()


# --- one decision per item --------------------------------------------------------------
@pytest.mark.parametrize("ctx", ["traj-abc", "traj-30d-abc", "rec-90d-abc", "weekly:cand-ent-x"])
def test_a_second_decision_on_the_same_item_is_refused(tbl, ctx):
    first = _decide(ctx)
    with pytest.raises(dl.AlreadyDecided) as e:
        _decide(ctx, verdict="rejeitado")
    assert e.value.existing["decision_id"] == first["decision_id"]
    assert [k for k in tbl.items if k.startswith("DECISION#")] == [f"DECISION#{first['decision_id']}"]
    _decide(ctx, tenant="outra")          # another client decides for itself


def test_a_company_keyed_item_reopens_and_a_dated_act_does_not(tbl):
    for ctx, days, reopens in (("weekly:cand-ent-x", 8, True), ("weekly:cand-ent-y", 6, False),
                               ("rec-30d-a", 31, True), ("traj-a", 900, False)):
        _age(tbl, _decide(ctx), days)
        if reopens:
            _decide(ctx)
        else:
            with pytest.raises(dl.AlreadyDecided):
                _decide(ctx)


def test_postponed_and_legacy_contexts_do_not_close(tbl):
    _decide("traj-p", verdict="adiado")
    _decide("traj-p")
    for _ in range(2):
        _decide("30d")          # what pages sent before #424: a horizon, not an item


def test_a_slot_whose_decision_was_deleted_is_free_again(tbl):
    it = _decide("traj-z")
    tbl.delete_item({"pk": f"DECISION#{it['decision_id']}"})   # account deletion (#251)
    assert _decide("traj-z")["decision_id"] != it["decision_id"]


def test_losing_the_race_leaves_no_decision_behind(tbl, monkeypatch):
    winner = {}
    real = tbl.put_item

    def racing(Item, **kw):
        if Item["pk"].startswith("DECLOCK#") and not winner:
            winner["x"] = True
            real({"pk": "DECISION#w", "type": "decision", "decision_id": "w", "verdict": "rejeitado",
                  "context_id": "traj-r", "tenant": "acme", "dec_tenant": "acme",
                  "created_at": dl._er._now_iso()})
            real({**Item, "decision_id": "w"})
        return real(Item, **kw)

    monkeypatch.setattr(tbl, "put_item", racing)
    with pytest.raises(dl.AlreadyDecided) as e:
        _decide("traj-r")
    assert e.value.existing["decision_id"] == "w"
    assert [k for k in tbl.items if k.startswith("DECISION#")] == ["DECISION#w"]


def test_the_write_api_answers_409_with_the_standing_decision(tbl, monkeypatch):
    monkeypatch.setattr(act_api, "_journal", lambda *a, **k: None)
    ev = lambda v: {"requestContext": {"http": {"method": "POST"}, "authorizer": {"jwt": {"claims": {
        "sub": "u1", "custom:tenant": "acme"}}}}, "body": json.dumps({
            "intent": "record_decision", "officer": "cso", "args": {
                "officer": "cso", "recommendation": "r", "verdict": v, "context_id": "traj-q"}})}
    first = act_api.lambda_handler(ev("aprovado"), None)
    again = act_api.lambda_handler(ev("rejeitado"), None)
    b = json.loads(again["body"])
    assert first["statusCode"] == 200 and again["statusCode"] == 409
    assert b["already_decided"] and b["verdict"] == "aprovado"
    assert b["decision_id"] == json.loads(first["body"])["decision_id"]


# --- the feed ---------------------------------------------------------------------------
def test_every_decidable_item_carries_its_state():
    ex = executive.build_executive(exec_feed())
    recs = [r for o in ("cso", "cro", "risk", "cco", "cpo") for r in ex[o]["panels"]["recommendations"]]
    pri = [p for w in ex["cso"]["weekly"]["by_industry"].values() for p in w["top_priorities"]]
    assert recs and pri and not any(x["decided"] for x in recs + pri)
    assert all(dl.closing_days(x["context_id"]) for x in recs + pri)
    now = dl._er._now_iso()
    ds = [{"decision_id": f"d{i}", "context_id": x["context_id"], "verdict": "rejeitado",
           "created_at": now} for i, x in enumerate((recs[0], pri[0]))]
    ex = executive.build_executive(exec_feed(), decisions=ds)
    recs = [r for o in ("cso", "cro", "risk", "cco", "cpo") for r in ex[o]["panels"]["recommendations"]]
    pri = [p for w in ex["cso"]["weekly"]["by_industry"].values() for p in w["top_priorities"]]
    assert recs[0]["decided"] and recs[0]["verdict"] == "rejeitado" and pri[0]["decided"]
    old = [{**d, "created_at": "2020-01-01T00:00:00+00:00"} for d in ds]
    ex = executive.build_executive(exec_feed(), decisions=old)
    assert not ex["cso"]["weekly"]["by_industry"]["__all__"]["top_priorities"][0]["decided"]


def test_moving_figures_do_not_reopen_a_recommendation():
    r = {"horizon": "90d", "text": "Formular tese sobre Bmg (momentum +20,7)", "action": "x", "officer": "cso"}
    assert executive._rec_context(r) == executive._rec_context({**r, "text": r["text"].replace("+20,7", "+18,2")})
    assert executive._rec_context(r) != executive._rec_context({**r, "text": r["text"].replace("Bmg", "Pine")})


@pytest.fixture
def api(tbl, monkeypatch):
    """The feed endpoint over a full feed whose own rollup holds the OTHER client's decisions."""
    import boto3

    from tests.test_feed_api import _FakeS3

    full = {**exec_feed(), "entity_attrs": {}, "groups": {}}
    full["executive"] = {"metrics": {"n_decisions": 99, "outcomes_due": [{"decision_id": "vazou"}]}}
    s3 = _FakeS3(full)
    monkeypatch.setattr(boto3, "client", lambda name: s3)

    class DDB:
        def Table(self, name):
            assert name == "registry"
            return tbl

    monkeypatch.setattr(boto3, "resource", lambda name: DDB())
    monkeypatch.setenv("ONCA_SITE_BUCKET", "b")
    monkeypatch.setenv("ONCA_DECISIONS_TABLE", "registry")
    cfg = {"acme": {"tier": "saas", "modules": ["banking"], "tdr_baseline_hours": 24.0},
           "outra": {"tier": "saas", "modules": ["banking"]},
           "entrada": {"tier": "entry", "modules": ["agri-funds"]}}
    monkeypatch.setattr(tenant_config, "get_tenant_config", lambda t: cfg.get(t))

    def get(tenant, **headers):
        r = feed_api.lambda_handler({"headers": headers, "requestContext": {"authorizer": {"jwt": {
            "claims": {"sub": "u", "custom:tenant": tenant}}}}}, None)
        return r, (json.loads(r["body"]) if r["statusCode"] == 200 else None)
    return get


def test_two_clients_never_see_each_other(tbl, api):
    a, b = _decide("traj-1"), _decide("traj-2", tenant="outra", verdict="rejeitado")
    for it in (a, b):
        _age(tbl, it, 10)
    (_, fa), (_, fb) = api("acme"), api("outra")
    ma, mb = fa["executive"]["metrics"], fb["executive"]["metrics"]
    assert [d["decision_id"] for d in ma["outcomes_due"]] == [a["decision_id"]]
    assert [d["decision_id"] for d in mb["outcomes_due"]] == [b["decision_id"]]
    assert (ma["n_decisions"], ma["n_approved"]) == (1, 1) and (mb["n_decisions"], mb["n_approved"]) == (1, 0)
    assert b["decision_id"] not in json.dumps(fa) and a["decision_id"] not in json.dumps(fb)
    assert "vazou" not in json.dumps(fa) + json.dumps(fb)
    assert ma["tdr_baseline_hours"] == 24.0 and mb["tdr_baseline_hours"] is None


def test_a_decision_survives_the_reload(tbl, api):
    r, f = api("acme")
    item = f["executive"]["flow"][0]
    assert not item["decided"]
    _decide(item["id"])
    r2, f2 = api("acme", **{"if-none-match": r["headers"]["etag"]})
    assert r2["statusCode"] == 200                      # the old ETag no longer matches
    got = next(t for t in f2["executive"]["flow"] if t["id"] == item["id"])
    assert got["decided"] and got["verdict"] == "aprovado"
    assert api("acme", **{"if-none-match": r2["headers"]["etag"]})[0]["statusCode"] == 304


def test_a_failed_read_serves_the_board_uncached(tbl, api, monkeypatch):
    monkeypatch.setattr(tbl, "query", lambda **k: 1 / 0)
    r, f = api("acme")
    assert f["executive"]["flow"] and "etag" not in r["headers"]
    assert r["headers"]["cache-control"] == "no-store"


def test_an_entry_client_reads_no_decisions(tbl, api):
    assert api("entrada")[0]["statusCode"] == 200 and tbl.queries == []


def test_public_projections_carry_no_decision_state():
    out = feed_builder.scope_feed_to_modules({**exec_feed(), "entity_attrs": {}, "groups": {},
                                              "executive": {"metrics": {"n_decisions": 9}}}, ["banking"])
    assert out["executive"]["metrics"]["n_decisions"] == 0


# --- the baseline -----------------------------------------------------------------------
def test_the_baseline_is_one_clients_own(monkeypatch):
    calls = []

    class T:
        def update_item(self, **k):
            calls.append(k)
            if k["Key"]["tenant_id"] == "nao":
                raise ConditionalCheckFailedException()

    monkeypatch.setattr(tenant_config, "_table", lambda table=None: T())
    assert act_api._act_set_tdr_baseline({"tenant_id": "acme", "hours": 16}, "op")[1] == 200
    assert calls[0]["Key"] == {"tenant_id": "acme"} and "attribute_exists" in calls[0]["ConditionExpression"]
    assert not isinstance(calls[0]["ExpressionAttributeValues"][":h"], float)
    assert act_api._act_set_tdr_baseline({"tenant_id": "nao", "hours": 16}, "op")[1] == 404
    assert act_api._act_set_tdr_baseline({"tenant_id": "acme", "hours": 0}, "op")[1] == 400
    assert "tdr_baseline_hours" in tenant_config._PREF_FIELDS       # a re-put keeps it
    assert "set_tdr_baseline" not in act_api._SELF_SERVICE          # the client does not set it


def test_the_operator_baseline_is_stored_as_a_decimal(tbl):
    assert dl.set_tdr_baseline(16, actor="op")["baseline_hours"] == 16.0   # Table refuses floats
    assert dl.get_tdr_baseline() == 16.0


def test_the_page_matches_who_may_do_what():
    page = (Path(__file__).resolve().parents[1] / "src/dashboard/site/v3/index.html").read_text()
    assert "const needBase = ADMIN &&" in page
    assert "p.context_id ||" in page and "r.context_id ||" in page
    assert page.count("res.already_decided") == 3
