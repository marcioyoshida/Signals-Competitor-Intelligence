"""#419 (ADR 033) — the free individual briefing plan: one person, one sector, one board, three
competitors, and a clean way into a company account. Fixture data only."""
import datetime as dt
import inspect
import json
import re

import pytest

from src.board import gate
from src.dashboard import (account, act_api, agent_ask, api_keys, digest_optin, early_warning_panel, feed_api,
                           feed_builder, ibis, invites, lambda_pretoken, onboard, person_prefs, push,
                           self_register, tenant_config as tc, upgrade, watchlist as wl)
from src.synth import decision_kb, decision_log as dl, entity_registry as er
from tests.test_executive import _feed as exec_feed

NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)


class ConditionalCheckFailedException(Exception):
    pass


class Table:
    """In-memory DynamoDB table: string and boto3 conditions, SET / ADD / REMOVE updates."""

    def __init__(self, *keys, broken=False):
        self.keys, self.items, self.broken = keys, {}, broken

    def _k(self, d):
        return tuple(d[k] for k in self.keys)

    def _ok(self, cond, item, names, vals):
        if cond is None:
            return True
        if isinstance(cond, str):
            for n, real in (names or {}).items():
                cond = re.sub(re.escape(n) + r"\b", real, cond)
            cond = re.sub(r"attribute_not_exists\((\w+)\)", r"('\1' not in item)", cond)
            cond = re.sub(r"attribute_exists\((\w+)\)", r"('\1' in item)", cond)
            cond = re.sub(r"(\w+) = (:\w+)", r"(item.get('\1') == vals['\2'])", cond)
            cond = cond.replace(" AND ", " and ").replace(" OR ", " or ")
            return eval(cond, {}, {"item": item, "vals": vals or {}})
        e = cond.get_expression()
        op, v = e["operator"], e["values"]
        rec = lambda c: self._ok(c, item, names, vals)
        a = None if op in ("AND", "OR", "NOT") else item.get(v[0].name)
        return {"AND": lambda: rec(v[0]) and rec(v[1]), "OR": lambda: rec(v[0]) or rec(v[1]),
                "NOT": lambda: not rec(v[0]), "attribute_exists": lambda: a is not None,
                "attribute_not_exists": lambda: a is None, "=": lambda: a == v[1],
                "<": lambda: a is not None and a < v[1], ">": lambda: a is not None and a > v[1],
                "begins_with": lambda: str(a or "").startswith(v[1])}[op]()

    def get_item(self, Key, **_):
        if self.broken:
            raise RuntimeError("down")
        it = self.items.get(self._k(Key))
        return {"Item": dict(it)} if it else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None, **_):
        assert "float" not in {type(v).__name__ for v in Item.values()}
        if not self._ok(ConditionExpression, self.items.get(self._k(Item), {}), {}, ExpressionAttributeValues):
            raise ConditionalCheckFailedException()
        self.items[self._k(Item)] = dict(Item)

    def delete_item(self, Key, **_):
        old = self.items.pop(self._k(Key), None)
        return {"Attributes": old} if old else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None, ConditionExpression=None,
                    ExpressionAttributeNames=None, **_):
        vals, names = ExpressionAttributeValues or {}, ExpressionAttributeNames or {}
        cur = dict(self.items.get(self._k(Key), {}))
        if not self._ok(ConditionExpression, cur, names, vals):
            raise ConditionalCheckFailedException()
        cur.update(Key)
        for a, v in re.findall(r"([#\w]+) = (:\w+)", UpdateExpression.split("SET ", 1)[1]):
            cur[names.get(a, a)] = vals[v]
        for a, v in re.findall(r"ADD (\w+) (:\w+)", UpdateExpression):
            cur[a] = cur.get(a, 0) + vals[v]
        self.items[self._k(Key)] = cur
        return {"Attributes": dict(cur)}

    def scan(self, **_):
        return {"Items": [dict(i) for i in self.items.values()]}

    def query(self, KeyConditionExpression, IndexName=None, **_):
        name, value = (lambda v: (v[0].name, v[1]))(KeyConditionExpression.get_expression()["values"])
        return {"Items": [dict(i) for i in self.items.values() if i.get(name) == value]}


REG = {"itau": {"industries": ["banking"]}, "bradesco": {"industries": ["banking"]},
       "santander": {"industries": ["banking"]}, "caixa": {"industries": ["banking"]},
       "nubank": {"industries": ["fintech"]}}


@pytest.fixture
def db(monkeypatch):
    class DB:
        tenants, fed = Table("tenant_id"), Table("email")
        prefs, entities = Table("sub", "tenant_id"), Table("pk")
    monkeypatch.setattr(tc, "_table", lambda table=None: table or DB.tenants)
    monkeypatch.setattr(tc, "_federated_table", lambda table=None: table or DB.fed)
    monkeypatch.setattr(person_prefs, "_table", lambda table=None: table or DB.prefs)
    monkeypatch.setenv(person_prefs.ENV, "prefs")
    monkeypatch.setattr(er, "_table", lambda table=None: table or DB.entities)
    monkeypatch.setattr(er, "_log", lambda *a, **k: None)
    monkeypatch.setattr(er, "get_entity", lambda e, *a, **k: REG.get(e))
    monkeypatch.setattr(act_api, "_journal", lambda *a, **k: DB.journal.append(a))
    DB.journal = []
    tc.put_tenant_config("acme", "saas", ["banking"])
    return DB


def _new(db, sector="banking", board="cso", sub="p1"):
    tid = tc.put_individual(sector, board, by="op")["tenant_id"]
    code = invites.issue(tid, issued_by="op")["code"]
    assert invites.redeem(code, sub=sub, email=f"{sub}@example.com", ip=None)["ok"]
    return tid


def _claims(sub, tenant, **k):
    return {"requestContext": {"authorizer": {"jwt": {"claims": {
        "sub": sub, "custom:tenant": tenant, "email": f"{sub}@example.com", "email_verified": "true", **k}}},
        "http": {"method": "POST"}}}


def _act(sub, tenant, intent, args=None, **k):
    r = act_api.lambda_handler({**_claims(sub, tenant, **k), "body": json.dumps({"intent": intent, "args": args or {}})}, None)
    return r["statusCode"], json.loads(r["body"])


# --- the account -------------------------------------------------------------------------------
def test_the_account_is_one_ready_sector_and_one_known_board(db):
    row = tc.put_individual("banking", "cro", by="op")
    assert re.fullmatch(r"ind-[0-9a-f]{16}", row["tenant_id"]) and row["modules"] == ["banking"]
    for sector, board in (("closed-pension", "cso"), ("securitization", "cso"), ("private-markets", "cro"),
                          ("nope", "cso"), ("banking", "ceo"), ("", "")):
        with pytest.raises(ValueError):
            tc.put_individual(sector, board, by="op")


def test_the_licence_is_empty_except_where_the_plan_is_named(db):
    cfg = tc.get_tenant_config(_new(db))
    assert cfg["modules"] == [] and cfg["tier"] == "individual" and cfg["billing"] is None
    assert cfg["individual"] == {"module": "banking", "board": "cso"}
    assert tc.licensed_modules(cfg) == ["banking"] and tc.watch_limit(cfg) == 3
    assert tc.licensed_modules(tc.get_tenant_config("acme")) == ["banking"]


@pytest.mark.parametrize("change", [{"modules": ["banking", "fintech"]}, {"modules": ["securitization"]},
                                    {"modules": []}, {"board": "x"}, {"tier": "saas"}, {"tier": "sovereign"}])
def test_a_row_that_is_not_the_plan_opens_nothing(db, change):
    tid = _new(db)
    db.tenants.items[(tid,)].update(change)
    cfg = tc.get_tenant_config(tid)
    assert cfg["modules"] == [] and cfg["individual"] is None and tc.licensed_modules(cfg) == []


def test_every_other_writer_refuses_an_individual_account(db):
    tid = _new(db)
    for call in (lambda: tc.put_tenant_config(tid, "saas", ["banking"]),
                 lambda: tc.map_federated_email("b@example.com", tid, "saas"),
                 lambda: tc.cognito_upsert_user("pool", "b@example.com", tid, "saas", client=object()),
                 lambda: tc.apply_purchase(tid, "saas_premium", "banking", "grant", event_id="evt_1"),
                 lambda: tc.apply_combo_purchase(tid, "pagamentos", "grant", event_id="evt_1"),
                 lambda: tc.set_tenant_prefs(tid, watchlist=["itau"])):
        with pytest.raises(ValueError):
            call()
    with pytest.raises(onboard.Rejected):
        onboard.attach_login(tid, "saas", google_email="b@example.com", federated_table=db.fed)


# --- one person --------------------------------------------------------------------------------
def test_one_seat_even_with_two_live_codes(db):
    tid = tc.put_individual("banking", "cso", by="op")["tenant_id"]
    a, b = (invites.issue(tid, issued_by="op")["code"] for _ in range(2))
    assert invites.redeem(a, sub="p1", email=None, ip=None)["ok"]
    assert invites.redeem(b, sub="p2", email=None, ip=None) == {"ok": False, "reason": "invalid"}
    assert ("sub#p2",) not in db.fed.items
    with pytest.raises(ValueError):
        invites.issue(tid, issued_by="op")
    assert "p1" not in json.dumps(db.tenants.items[(tid,)])      # only a one-way hash of the login


def test_an_individual_invitation_carries_only_that_plan(db):
    tid = tc.put_individual("banking", "cso", by="op")["tenant_id"]
    with pytest.raises(ValueError):
        invites.issue(tid, "sovereign", issued_by="op")
    with pytest.raises(ValueError):
        invites.issue("acme", "individual", issued_by="op")


def test_nobody_is_invited_while_the_switch_is_off(db, monkeypatch):
    tid = tc.put_individual("banking", "cso", by="op")["tenant_id"]
    monkeypatch.delenv(person_prefs.ENV, raising=False)
    with pytest.raises(ValueError, match="not open yet"):
        invites.issue(tid, issued_by="op")
    assert invites.issue("acme", issued_by="op")["code"]              # company invitations are unaffected


def test_switched_off_a_companys_list_works_as_before(db, monkeypatch):
    monkeypatch.delenv(person_prefs.ENV, raising=False)
    monkeypatch.setattr(person_prefs, "_table", lambda table=None: None)
    assert _act("ana", "acme", "set_watchlist", {"entity_ids": ["itau"]})[0] == 200
    assert db.tenants.items[("acme",)]["watchlist"] == ["itau"]
    assert _get_feed(monkeypatch, "bia", "acme")[1]["watchlist_personal"] is False


# --- the read boundary -------------------------------------------------------------------------
def _full():
    f = exec_feed()
    f.update(financials=[{"entity": "itau"}], distress=[{"entity": "itau", "date": "2026-12-25"}],
             swot={"itau": {"s": 1}}, brand_new_section=[{"entity": "itau"}], brand_new_map={"a": 1})
    f.setdefault("entity_attrs", {})["itau"] = {"industries": ["banking"], "label": "Itaú"}
    return f


@pytest.mark.parametrize("board", tc.BOARDS)
def test_only_one_board_and_only_named_sections_leave_the_server(board):
    out = feed_builder.scope_feed_for_individual(_full(), "banking", board)
    ex = out["executive"]
    assert ex["officers"] == [board] and set(ex["reference"]) <= {board} and ex["engagement"] == {}
    others = set(tc.BOARDS) - {board}
    if board == "cso":
        assert set(ex["cro"]) == {"panels"} and set(ex["cro"]["panels"]) == {"sector_events"}
        others -= {"cro"}
    assert not others & set(ex)
    allowed = feed_builder.INDIVIDUAL_SECTIONS | feed_builder.INDIVIDUAL_BOARD_SECTIONS[board]
    extra = {k for k, v in out.items() if v and k not in allowed} - {"individual_withheld"}
    assert not extra
    assert {"brand_new_section", "brand_new_map", "financials", "distress", "swot"} <= set(out["individual_withheld"])
    assert all(board in (t.get("officer"), t.get("handoff")) for t in ex["flow"]) or board == "cso"


def test_the_page_offers_no_door_the_server_closes():
    page = (__import__("pathlib").Path(feed_api.__file__).parent / "site/v3/index.html").read_text(encoding="utf-8")
    hidden = page.split("body.is-ind #officerTabs", 1)[1].split("display:none", 1)[0]
    for door in ("#askPanel", 'data-view="conselho"', ".selwrap"):
        assert door in hidden
    join = page.split("function openJoinCompany", 1)[1].split("function wlMax", 1)[0]
    assert "checked" not in join.replace(":checked", "")     # no preselected answer about their decisions
    assert 'carry: pick() === "1"' in join


def test_every_board_has_a_section_rule():
    from src.synth.executive import OFFICERS
    assert set(tc.BOARDS) == set(OFFICERS) == set(feed_builder.INDIVIDUAL_BOARD_SECTIONS) == set(push.OFFICER_TYPES)


def _get_feed(monkeypatch, sub, tenant, feed=None, **k):
    import boto3
    from tests.test_feed_api import _FakeS3
    monkeypatch.setattr(boto3, "client", lambda name: _FakeS3(feed or _full()))
    monkeypatch.setenv("ONCA_SITE_BUCKET", "b")
    monkeypatch.setenv("ONCA_UPGRADE_LIVE", "true")
    r = feed_api.lambda_handler(_claims(sub, tenant, **k), None)
    return r, json.loads(r["body"])


def test_feed_api_serves_the_plan_and_sells_nothing(db, monkeypatch):
    tid = _new(db, board="cro")
    r, body = _get_feed(monkeypatch, "p1", tid, **{"cognito:groups": ["fintech", "banking"]})
    assert r["statusCode"] == 200 and body["tier"] == "individual" and body["scoped_modules"] == ["banking"]
    assert body["individual"] == {"module": "banking", "board": "cro"} and body["watchlist_max"] == 3
    assert body["upgrade"] == {"live": False, "combos": {}} and body["billing"] is None
    db.tenants.items[(tid,)]["modules"] = ["securitization"]      # became not ready: closed, not widened by a group
    r, body = _get_feed(monkeypatch, "p1", tid, **{"cognito:groups": ["fintech"]})
    assert r["statusCode"] == 403 and body["upgrade"]["live"] is False


# --- everything outside the plan ---------------------------------------------------------------
def test_surfaces_outside_the_plan_refuse(db, monkeypatch):
    tid = _new(db)
    cfg = tc.get_tenant_config(tid)
    assert push.modules_for(tid, ["banking"]) == []                 # MCP, A2A, OAuth, agent API
    assert push.modules_for(tid, ["fintech"], individual=True) == ["banking"]
    assert api_keys.api_access_refusal(cfg)
    db.tenants.items[(tid,)]["board_owner_ok"] = True
    d = gate.decide(tid, config=tc.get_tenant_config, raw_row=lambda t: db.tenants.items[(t,)],
                    client_model=lambda t: object())
    assert not d.allowed and d.reason == "individual_plan"
    env = {"ONCA_EARLY_WARNING_LIVE": "true", "ONCA_EARLY_WARNING_TENANTS": tid}
    assert not early_warning_panel.enabled_for(tid, "individual", env)
    assert upgrade.upgrade_url(tid, "saas_premium", "banking") is None
    for intent in sorted(act_api._MODEL_INTENTS | act_api._BOARD_INTENTS):
        assert _act("p1", tid, intent)[0] == 403, intent


def test_ask_refuses_before_the_quota_and_the_model(monkeypatch):
    monkeypatch.setattr(agent_ask, "_quota_take", lambda *a: pytest.fail("quota taken"))
    r = agent_ask.lambda_handler({**_claims("p1", "ind-0123456789abcdef"), "body": '{"q": "oi"}'}, None)
    assert r["statusCode"] == 403 and json.loads(r["body"])["reason"] == "individual-plan"


READERS = {   # every module that reads an entitlement, and how the individual plan is handled there
    "feed_api.py": "scope_feed_for_individual", "push.py": "is_individual_id", "act_api.py": "is_individual_id",
    "agent_ask.py": "is_individual_id", "invites.py": "is_individual_id", "digest_optin.py": "individual=True",
    # #425: the decision register is the company's record (ADR 033); an individual gets 403
    "decisions_api.py": "if is_individual_id(tenant)",
    # #426: the last-administrador check on deletion; an individual account has no roles
    "account.py": "if not tenant or tc.is_individual_id(tenant)",
    # these need a non-empty cfg["modules"], which an individual account never has
    "ibis.py": 'cfg.get("modules")', "agent_api.py": "api_access_refusal",
    "api_keys_api.py": "api_access_refusal", "handler.py": "if not modules", "mcp_server.py": "if not modules",
    # these grant no data: session length; the in-account plane (an individual row is plane saas)
    "session_api.py": "idle", "resolve_api.py": '"marketplace"', "onboard.py": "attach_login",
}


def test_every_entitlement_reader_is_accounted_for():
    from pathlib import Path
    root = Path(feed_api.__file__).resolve().parents[1]
    seen = {}
    for p in root.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        if re.search(r"\b(get_tenant_config|modules_for)\b", text) and p.name not in ("tenant_config.py", "gate.py"):
            seen.setdefault(p.name, "")
            seen[p.name] += text
    assert set(seen) == set(READERS), "decide what the individual plan gets in this module, then list it"
    for name, how in READERS.items():
        assert how in seen[name], name


# --- one list per person -----------------------------------------------------------------------
def test_three_competitors_enforced_on_write_and_on_read(db, monkeypatch):
    tid = _new(db)
    assert _act("p1", tid, "set_watchlist", {"entity_ids": ["itau", "bradesco", "santander"]})[0] == 200
    st, body = _act("p1", tid, "set_watchlist", {"entity_ids": ["itau", "bradesco", "santander", "caixa"]})
    assert st == 400 and "3" in body["error"]
    assert _act("p1", tid, "set_watchlist", {"entity_ids": ["nubank"]})[0] == 400     # another sector
    db.prefs.items[("p1", tid)]["watchlist"] = ["itau", "bradesco", "santander", "caixa"]
    assert person_prefs.effective(tc.get_tenant_config(tid), "p1")["watchlist"] == ["itau", "bradesco", "santander"]


def test_colleagues_do_not_share_a_list(db, monkeypatch):
    tc.set_tenant_prefs("acme", watchlist=["caixa"])                 # the organisation's default
    assert _act("ana", "acme", "set_watchlist", {"entity_ids": ["itau"], "_sub": "bia"})[0] == 200
    cfg = tc.get_tenant_config("acme")
    assert person_prefs.effective(cfg, "ana")["watchlist"] == ["itau"]
    assert person_prefs.effective(cfg, "bia")["watchlist"] == ["caixa"]
    assert db.tenants.items[("acme",)]["watchlist"] == ["caixa"]
    assert _act("ana", "acme", "set_watchlist", {"entity_ids": []})[1]["watchlist"] == []   # empty is a choice
    assert "itau" not in json.dumps(db.journal, default=str)        # the journal never says whom


def test_a_failed_read_is_not_mistaken_for_no_preferences(db, monkeypatch):
    tid = _new(db)
    db.prefs.broken = True
    r, body = _get_feed(monkeypatch, "p1", tid)
    assert r["statusCode"] == 200 and body["prefs_unavailable"] and "etag" not in r["headers"]
    assert _act("p1", tid, "set_watchlist", {"entity_ids": ["itau"]})[0] == 503


def test_the_feed_etag_follows_the_person(db, monkeypatch):
    _act("ana", "acme", "set_watchlist", {"entity_ids": ["itau"]})
    tag = lambda sub: _get_feed(monkeypatch, sub, "acme")[0]["headers"]["etag"]
    before = tag("bia")
    assert tag("ana") != before == tag("bia")


def test_alerts_use_the_persons_list_and_their_one_board(db):
    tid = _new(db, board="cro")
    person_prefs.put("p1", tid, watchlist=["itau"])
    sub = {"pk": "SUB#1", "user": "p1", "tenant": tid, "endpoint": "e", "primed": True,
           "prefs": {"types": list(push.TYPES), "quiet": [0, 0]}}
    seen = []
    feed = {"entities": [{"entity": "itau"}], "distress": [{"entity": "itau", "date": NOW.date().isoformat(), "event": "x"}],
            "feed": [{"id": "w", "entity": "itau", "is_alert": True, "date": NOW.date().isoformat()}]}
    kw = dict(now=NOW, send=lambda ep, n=0: seen.append(n) or 201, save=lambda s: None, drop=lambda s: None,
              bump=lambda k: None, scope=lambda f, m: f, tenant_prefs=tc.get_tenant_config, person=person_prefs.effective,
              modules=lambda t, g: push.modules_for(t, g, individual=True))
    push.notify(feed, [sub], **kw)
    assert sub["seen"] == ["watch:w"]                               # no insolvency alert on Regulatório
    db.prefs.broken = True
    assert push.notify(feed, [dict(sub)], **kw)["failed"] == 1


def test_the_weekly_email_reads_the_persons_list():
    src = inspect.getsource(digest_optin.send_sector_digests)
    assert 'person_prefs.effective(tenant_prefs(row.get("tenant")), row.get("sub"))' in src


# --- individual → company ----------------------------------------------------------------------
def _decide(sub, tenant, ctx, industry="banking"):
    return dl.record_decision(officer="cso", recommendation="r", verdict="aprovado", actor=sub, context_id=ctx,
                              tenant=tenant, industry=industry)["decision_id"]


def _join(sub, tid, code, **args):
    return _act(sub, tid, "join_company", {"invite": code, **args})


def test_nothing_happens_without_an_explicit_choice(db):
    tid = _new(db)
    code = invites.issue("acme", issued_by="op")["code"]
    for args in ({}, {"carry": None}, {"carry": "true"}, {"carry": 1}):
        st, body = _join("p1", tid, code, **args)
        assert st == 400 and body["reason"] == "choice"
    assert db.fed.items[("sub#p1",)]["tenant_id"] == tid
    assert _join("p1", tid, code, carry=False)[0] == 200              # the code was still good


def test_joining_without_carrying_tells_the_company_nothing(db):
    tid = _new(db)
    did = _decide("p1", tid, "traj-a")
    person_prefs.put("p1", tid, watchlist=["itau"])
    st, body = _join("p1", tid, invites.issue("acme", issued_by="op")["code"], carry=False)
    assert st == 200 and body["joined"] == {"tier": "saas", "carried": False}
    assert db.fed.items[("sub#p1",)]["tenant_id"] == "acme"
    assert dl.list_tenant_decisions("acme", table=db.entities) == []
    assert db.entities.items[(f"DECISION#{did}",)]["tenant"] == tid
    assert ("p1", "acme") not in db.prefs.items


def test_carrying_moves_only_their_own_decisions_in_the_companys_sectors(db):
    tid = _new(db)
    mine, other = _decide("p1", tid, "traj-a"), _decide("p1", tid, "traj-b", industry="fintech")
    theirs = _decide("ana", "acme", "traj-a")                          # a colleague closed the same item
    person_prefs.put("p1", tid, watchlist=["itau", "nubank"], alert_prefs={"push": False})
    st, body = _join("p1", tid, invites.issue("acme", issued_by="op")["code"], carry=True)
    assert body["joined"]["decisions"] == {"moved": 1, "outside": 1, "failed": 0}
    assert {d["decision_id"] for d in dl.list_tenant_decisions("acme", table=db.entities)} == {mine, theirs}
    assert [d["decision_id"] for d in dl.list_tenant_decisions(tid, table=db.entities)] == [other]
    assert db.prefs.items[("p1", "acme")]["watchlist"] == ["itau"]
    assert person_prefs.effective(tc.get_tenant_config("acme"), "ana")["watchlist"] == []
    with pytest.raises(dl.AlreadyDecided):
        _decide("p1", "acme", "traj-a")


def test_only_an_individual_account_can_move_and_only_into_a_company(db):
    code = invites.issue("acme", issued_by="op")["code"]
    assert _join("ana", "acme", code, carry=False)[0] == 409
    tid = _new(db)
    other = tc.put_individual("fintech", "cso", by="op")["tenant_id"]
    ind_code = invites.issue(other, issued_by="op")["code"]
    assert _join("p1", tid, ind_code, carry=False)[0] == 400
    assert invites.redeem(ind_code, sub="p9", email=None, ip=None)["ok"]    # left unused by the refusal
    assert _join("intruder", tid, code, carry=True)[0] == 409                # a token for an account they never held
    assert _join("p1", tid, code, carry=False)[0] == 200
    assert _join("p1", tid, invites.issue("acme", issued_by="op")["code"], carry=True)[0] == 409   # once


def test_the_code_never_reaches_the_journal(db):
    tid = _new(db)
    code = invites.issue("acme", issued_by="op")["code"]
    _join("p1", tid, "WRONG-" + code[6:], carry=True)
    _join("p1", tid, code, carry=True)
    assert code[6:] not in json.dumps(db.journal, default=str) and len(db.journal) == 2


def test_register_still_refuses_a_login_that_has_an_account(db):
    tid = _new(db)
    r = self_register.lambda_handler({**_claims("p1", tid), "body": '{"invite": "x"}'}, None)
    assert r["statusCode"] == 409


def test_the_next_token_names_the_company(db, monkeypatch):
    tid = _new(db)
    _join("p1", tid, invites.issue("acme", issued_by="op")["code"], carry=False)

    class Ddb:
        def get_item(self, TableName, Key):
            it = db.fed.items.get((Key["email"]["S"],))
            return {"Item": {k: {"S": str(v)} for k, v in it.items()}} if it else {}
    monkeypatch.setattr(lambda_pretoken, "FEDERATED_TABLE", "t")
    monkeypatch.setattr(lambda_pretoken, "_DDB", Ddb())
    ev = {"request": {"userAttributes": {"sub": "p1", "cognito:user_status": "EXTERNAL_PROVIDER"}}}
    out = lambda_pretoken.lambda_handler(ev, None)["response"]["claimsOverrideDetails"]["claimsToAddOrOverride"]
    assert out == {"custom:tenant": "acme", "custom:tier": "saas"}


# --- leaving, and what stays private -----------------------------------------------------------
def test_deletion_takes_both_accounts_and_every_list(db):
    tid = _new(db)
    keep = _new(db, sub="p2")
    person_prefs.put("p1", tid, watchlist=["itau"])
    person_prefs.put("p2", keep, watchlist=["itau"])
    _join("p1", tid, invites.issue("acme", issued_by="op")["code"], carry=True)
    assert account.drop_individual_tenants("p2", tid, tenants=db.tenants, federated=None) == 0   # not their seat
    assert account.drop_individual_tenants("p1", "acme", tenants=db.tenants, federated=db.fed) == 1
    assert account.purge_person_prefs("p1", table=db.prefs) == 2
    assert set(db.prefs.items) == {("p2", keep)} and (keep,) in db.tenants.items and ("acme",) in db.tenants.items
    assert account.tenant_plan(keep, "p2", "", tenants=db.tenants) == {"close": False, "reason": "individual"}


def test_a_clients_decision_never_enters_the_shared_knowledge_base():
    class S3:
        keys = []
        def put_object(self, **k):
            self.keys.append(k["Key"])
    base = {"outcome": "favoravel", "officer": "cso", "recommendation": "r"}
    rows = [{**base, "decision_id": "op"}, {**base, "decision_id": "client", "tenant": "acme"},
            {**base, "decision_id": "person", "dec_tenant": "ind-0123456789abcdef"}]
    assert decision_kb.promote_decisions(rows, bucket="b", s3=S3(), mark=lambda d: None) == ["op"]
    assert S3.keys == ["decisions/op.txt", "decisions/op.txt.metadata.json"]
