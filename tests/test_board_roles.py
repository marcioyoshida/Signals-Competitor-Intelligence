"""#426 — board roles inside a company account: membro / secretaria / administrador, seat handover."""
import json
import re
from pathlib import Path

import pytest

from src.dashboard import account, act_api, decisions_register as reg, roles, tenant_config
from src.synth import decision_log as dl
from tests.test_tenant_decisions import Table as DecisionsTable

T = "acme"


class CondFailed(Exception):
    """Stands in for DynamoDB's ConditionalCheckFailedException."""


class Members:
    """In-memory (tenant_id, sub) table that runs the SET expressions roles.py writes."""

    def __init__(self):
        self.items = {}

    def _k(self, Key):
        return (Key["tenant_id"], Key["sub"])

    def get_item(self, Key, **_):
        it = self.items.get(self._k(Key))
        return {"Item": dict(it)} if it else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, ExpressionAttributeNames=None,
                    ReturnValues=None, **_):
        names = ExpressionAttributeNames or {}
        cur = dict(self.items.get(self._k(Key)) or dict(Key))
        assert UpdateExpression.startswith("SET ")
        for part in re.split(r",\s*(?![^()]*\))", UpdateExpression[4:]):
            lhs, rhs = (x.strip() for x in part.split("=", 1))
            lhs = names.get(lhs, lhs)
            m = re.fullmatch(r"if_not_exists\(([^,]+),\s*(:\w+)\)", rhs)
            if m:
                if names.get(m.group(1).strip(), m.group(1).strip()) not in cur:
                    cur[lhs] = ExpressionAttributeValues[m.group(2)]
            else:
                cur[lhs] = ExpressionAttributeValues[rhs]
        self.items[self._k(Key)] = cur
        return {"Attributes": dict(cur)}

    def query(self, KeyConditionExpression, **_):
        tenant = KeyConditionExpression.get_expression()["values"][1]
        return {"Items": [dict(v) for (t, _s), v in self.items.items() if t == tenant]}

    def delete_item(self, Key):
        self.items.pop(self._k(Key), None)


class Decisions(DecisionsTable):
    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues):
        it = self.items.get(Key["pk"])
        if not it:
            raise CondFailed()
        e = ExpressionAttributeValues.get(":e")
        if e is not None and not (it.get("owner_seat") == e or ("owner_seat" not in it and it.get("actor") == e)):
            raise CondFailed()
        it["owner_seat"], it["seat_at"] = ExpressionAttributeValues[":s"], ExpressionAttributeValues[":t"]


@pytest.fixture
def world(monkeypatch):
    members, decisions, journal, cfgs = Members(), Decisions(), [], {T: {"tenant_id": T, "modules": ["banking"]}}
    monkeypatch.setattr(roles, "_table", lambda table=None: table or members)
    monkeypatch.setattr(dl._er, "_table", lambda table=None: table or decisions)
    monkeypatch.setattr(dl._er, "_log", lambda subject, action, source, detail: journal.append((subject, action, detail)))
    monkeypatch.setattr(tenant_config, "get_tenant_config", lambda t, **k: cfgs.get(t))
    monkeypatch.setattr(tenant_config, "set_roles_on", lambda t, **k: cfgs[t].update(roles_on=True))
    monkeypatch.setattr(act_api, "_journal", lambda *a, **k: journal.append(("act",) + a))
    return {"members": members, "decisions": decisions, "journal": journal, "cfgs": cfgs}


def _join(world, sub, role=None, email=None, tenant=T):
    roles.touch(tenant, sub, email or f"{sub}@acme.test")
    if role:
        world["members"].items[(tenant, sub)]["role"] = role


def _roles_on(world, admin="boss"):
    _join(world, admin, roles.ADMIN)
    world["cfgs"][T]["roles_on"] = True


def _act(intent, args=None, sub="u1", tenant=T, **claims):
    ev = {"requestContext": {"http": {"method": "POST"}, "authorizer": {"jwt": {"claims": {
        "sub": sub, "custom:tenant": tenant, "email": f"{sub}@acme.test", "email_verified": "true", **claims}}}},
        "body": json.dumps({"intent": intent, "args": args or {}})}
    r = act_api.lambda_handler(ev, None)
    return r["statusCode"], json.loads(r["body"])


def _record(sub="u1", tenant=T, ctx="traj-a"):
    return _act("record_decision", {"officer": "cso", "recommendation": "r", "verdict": "aprovado",
                                    "context_id": ctx}, sub=sub, tenant=tenant)


# ---- the role rules ---------------------------------------------------------------------------
def test_unknown_or_missing_roles_get_the_least_access():
    assert roles.normalize("chefe") == roles.normalize(None) == roles.MEMBRO
    assert not any(roles.may(roles.MEMBRO, i) for i in roles.GUARDED)
    assert all(roles.may(roles.SECRETARIA, i) for i in roles.RECORD)
    assert not any(roles.may(roles.SECRETARIA, i) for i in roles.MANAGE)
    assert all(roles.may(roles.ADMIN, i) for i in roles.GUARDED)
    assert all(roles.may(None, i) for i in roles.GUARDED)      # an account with no roles yet


def test_a_person_appears_as_membro_and_keeps_the_role_given(world):
    roles.touch(T, "u1", "U1@Acme.test")
    m = world["members"].items[(T, "u1")]
    assert m["role"] == roles.MEMBRO and m["contact"] == "u1@acme.test" and m["first_seen"]
    m["role"] = roles.SECRETARIA
    roles.touch(T, "u1", None)
    assert world["members"].items[(T, "u1")]["role"] == roles.SECRETARIA


# ---- enforcement in the act API ---------------------------------------------------------------
def test_without_roles_every_member_records_as_before(world):
    s, b = _record()
    assert s == 200
    d = world["decisions"].items[f"DECISION#{b['decision_id']}"]
    assert "actor_role" not in d and d["owner_seat"] == "u1"


def test_a_membro_is_refused_every_record_and_the_board_gate(world):
    _roles_on(world)
    _join(world, "u1")
    for intent, args in (("record_decision", {"officer": "cso", "recommendation": "r", "verdict": "aprovado"}),
                         ("decide_board_brief", {"run_id": "r1", "choice": "aceitar"})):
        s, b = _act(intent, args)
        assert (s, b["reason"], b["role"]) == (403, "role", "membro"), intent
    did = next(iter(world["decisions"].items), None)
    assert did is None                                          # nothing was written


def test_outcome_and_adoption_need_a_recording_role_too(world):
    _roles_on(world)
    _join(world, "sec", roles.SECRETARIA)
    _, b = _record(sub="sec")
    _join(world, "u1")
    for intent, args in (("set_outcome", {"decision_id": b["decision_id"], "outcome": "favoravel"}),
                         ("set_board_adoption", {"decision_id": b["decision_id"], "adopted": True})):
        assert _act(intent, args)[0] == 403
    assert world["decisions"].items[f"DECISION#{b['decision_id']}"]["outcome"] == "pendente"


def test_the_secretaria_records_and_the_role_is_kept_on_the_decision_and_journal(world):
    _roles_on(world)
    _join(world, "sec", roles.SECRETARIA)
    s, b = _record(sub="sec")
    assert s == 200
    d = world["decisions"].items[f"DECISION#{b['decision_id']}"]
    assert d["actor_role"] == "secretaria"
    s, _ = _act("set_board_adoption", {"decision_id": b["decision_id"], "adopted": True}, sub="sec")
    assert s == 200 and world["decisions"].items[f"DECISION#{b['decision_id']}"]["board_role"] == "secretaria"
    rec = [j for j in world["journal"] if j[1] == "record_decision" and j[0].startswith("DECISION#")][0]
    assert rec[2]["role"] == "secretaria"
    acts = [j for j in world["journal"] if j[0] == "act" and j[2] == "record_decision"]
    assert acts and acts[0][4]["role"] == "secretaria"


def test_an_unknown_stored_role_is_a_membro(world):
    _roles_on(world)
    _join(world, "u1", "presidente")
    assert _record()[0] == 403


def test_a_role_that_cannot_be_read_refuses_instead_of_allowing(world, monkeypatch):
    _roles_on(world)
    monkeypatch.setattr(roles, "get_member", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ddb")))
    s, b = _record()
    assert (s, b["reason"]) == (503, "roles-unavailable")


def test_individual_accounts_decide_for_themselves(world):
    s, _ = _record(tenant="ind-abc123")
    assert s == 200
    s, b = _act("team_status", tenant="ind-abc123")
    assert (s, b["applies"]) == (200, False)
    assert _act("set_member_role", {"member_id": "x", "role": "secretaria"}, tenant="ind-abc123")[0] == 403


# ---- people and roles ---------------------------------------------------------------------------
def test_team_status_shows_people_only_to_an_administrador(world):
    _roles_on(world)
    s, b = _act("team_status", sub="u1")
    assert s == 200 and b["role"] == "membro" and not b["may_record"] and "members" not in b
    assert (T, "u1") in world["members"].items                  # noted as a member on the visit
    s, b = _act("team_status", sub="boss")
    assert b["may_manage"] and {m["contact"] for m in b["members"]} == {"boss@acme.test", "u1@acme.test"}
    assert b["members"][0]["you"] and all("sub" not in m for m in b["members"])
    assert not [j for j in world["journal"] if j[0] == "act" and j[2] == "team_status"]


def test_an_administrador_changes_roles_and_the_change_is_journaled_by_code(world):
    _roles_on(world)
    _join(world, "u1")
    mid = roles.member_id(T, "u1")
    assert _act("set_member_role", {"member_id": mid, "role": "secretaria"}, sub="u1")[0] == 403
    s, b = _act("set_member_role", {"member_id": mid, "role": "secretaria"}, sub="boss")
    assert (s, b["before"], b["after"]) == (200, "membro", "secretaria")
    j = [x for x in world["journal"] if x[0] == f"MEMBERS#{T}"][-1]
    assert j[1] == "set_member_role" and j[2]["member"] == roles.code(T, "u1")
    assert "u1" not in json.dumps(j[2]) and "boss" not in json.dumps(j[2])
    assert _record()[0] == 200


def test_the_account_keeps_at_least_one_administrador(world):
    _roles_on(world)
    s, b = _act("set_member_role", {"member_id": roles.member_id(T, "boss"), "role": "membro"}, sub="boss")
    assert (s, b["reason"]) == (409, "last-admin")
    assert _act("set_member_role", {"member_id": roles.member_id(T, "boss"), "role": "chefe"}, sub="boss")[0] == 400


def test_people_changes_wait_for_the_first_administrador(world):
    _join(world, "u1")
    s, b = _act("set_member_role", {"member_id": roles.member_id(T, "u1"), "role": "administrador"})
    assert (s, b["reason"]) == (409, "roles-off")


def test_only_the_operator_sets_the_first_administrador_and_the_journal_has_no_email(world, monkeypatch):
    _join(world, "u1")
    assert _act("set_tenant_admin", {"tenant_id": T, "email": "u1@acme.test"})[0] == 403
    monkeypatch.setattr(act_api, "origin_secret_ok", lambda e: True, raising=False)
    from src.dashboard import auth
    monkeypatch.setattr(auth, "origin_secret_ok", lambda e: True)
    r = act_api.lambda_handler({"requestContext": {"http": {"method": "POST"}}, "body": json.dumps(
        {"intent": "set_tenant_admin", "args": {"tenant_id": T, "email": "U1@acme.test"}})}, None)
    assert r["statusCode"] == 200 and world["cfgs"][T]["roles_on"]
    assert world["members"].items[(T, "u1")]["role"] == roles.ADMIN
    act = [j for j in world["journal"] if j[0] == "act" and j[2] == "set_tenant_admin"][0]
    assert "@" not in json.dumps(act[4]["args"]) and act[4]["args"]["member"] == roles.code(T, "u1")
    with pytest.raises(roles.Refused):
        roles.set_first_admin(T, "nobody@acme.test")


# ---- seat handover ----------------------------------------------------------------------------
def test_a_handover_moves_the_open_decisions_and_journals_who_to_whom(world):
    _roles_on(world)
    _join(world, "a", roles.SECRETARIA)
    _join(world, "b")
    open1 = _record(sub="a", ctx="traj-1")[1]["decision_id"]
    done = _record(sub="a", ctx="traj-2")[1]["decision_id"]
    _act("set_outcome", {"decision_id": done, "outcome": "favoravel"}, sub="a")
    other = _record(sub="boss", ctx="traj-3")[1]["decision_id"]
    s, b = _act("hand_over_seat", {"from_member": roles.member_id(T, "a"), "to_member": roles.member_id(T, "b")},
                sub="boss")
    assert (s, b["decisions"], b["failed"]) == (200, 1, 0)
    items = world["decisions"].items
    assert items[f"DECISION#{open1}"]["owner_seat"] == "b"
    assert items[f"DECISION#{done}"]["owner_seat"] == "a"        # a closed decision keeps its seat
    assert items[f"DECISION#{other}"]["owner_seat"] == "boss"
    seat = [j for j in world["journal"] if j[0] == f"MEMBERS#{T}" and j[1] == "hand_over_seat"][0][2]
    assert (seat["from"], seat["to"], seat["by"]) == (roles.code(T, "a"), roles.code(T, "b"), roles.code(T, "boss"))
    moved = [j for j in world["journal"] if j[0] == f"DECISION#{open1}" and j[1] == "hand_over"]
    assert moved and moved[0][2]["new"] == roles.code(T, "b")


def test_only_an_administrador_hands_over_and_never_their_own_seat(world):
    _roles_on(world)
    _join(world, "a", roles.SECRETARIA)
    _join(world, "b")
    args = {"from_member": roles.member_id(T, "a"), "to_member": roles.member_id(T, "b")}
    assert _act("hand_over_seat", args, sub="a")[0] == 403
    s, b = _act("hand_over_seat", {"from_member": roles.member_id(T, "boss"), "to_member": roles.member_id(T, "b")},
                sub="boss")
    assert (s, b["reason"]) == (403, "own-seat")
    s, b = _act("hand_over_seat", {"from_member": roles.member_id(T, "a"), "to_member": roles.member_id(T, "a")},
                sub="boss")
    assert (s, b["reason"]) == (400, "same-seat")


def test_a_handover_never_reaches_another_account(world):
    _roles_on(world)
    _join(world, "a", roles.SECRETARIA)
    _join(world, "x", tenant="other")
    s, b = _act("hand_over_seat", {"from_member": roles.member_id(T, "a"), "to_member": roles.member_id("other", "x")},
                sub="boss")
    assert (s, b["reason"]) == (404, "no-member")


def test_a_handover_adds_the_watched_companies(world, monkeypatch):
    from src.dashboard import person_prefs
    _roles_on(world)
    _join(world, "a", roles.SECRETARIA)
    _join(world, "b")
    lists = {"a": {"watchlist": ["e1", "e2"]}, "b": {"watchlist": ["e2", "e9"]}}
    monkeypatch.setattr(person_prefs, "configured", lambda: True)
    monkeypatch.setattr(person_prefs, "get", lambda sub, t, **k: dict(lists.get(sub, {})))
    monkeypatch.setattr(person_prefs, "put", lambda sub, t, **k: lists.setdefault(sub, {}).update(k))
    res = roles.hand_over(T, roles.member_id(T, "a"), roles.member_id(T, "b"), by_sub="boss")
    assert lists["b"]["watchlist"] == ["e2", "e9", "e1"] and res["watch_added"] == 1


# ---- account deletion ---------------------------------------------------------------------------
def test_the_last_administrador_cannot_delete_their_account(world):
    _roles_on(world)
    with pytest.raises(account.Blocked) as e:
        account.check_last_admin("boss", T)
    assert e.value.status == 409
    _join(world, "boss2", roles.ADMIN)
    account.check_last_admin("boss", T)                        # another administrador: fine
    account.check_last_admin("u1", "ind-abc")                  # individuals have no roles


def test_deletion_removes_the_member_row(world):
    _join(world, "u1")
    _join(world, "u1", tenant="old")
    fed = Members()
    fed.get_item = lambda Key, **_: {"Item": {"prior_tenant": "old"}}
    assert account.purge_member("u1", T, federated=fed) == 2
    assert not world["members"].items


# ---- the register -----------------------------------------------------------------------------
def test_the_register_shows_who_recorded_in_which_role_and_who_is_responsible(world):
    _roles_on(world)
    _join(world, "sec", roles.SECRETARIA)
    _join(world, "b")
    did = _record(sub="sec")[1]["decision_id"]
    roles.hand_over(T, roles.member_id(T, "sec"), roles.member_id(T, "b"), by_sub="boss")
    d = world["decisions"].items[f"DECISION#{did}"]
    r = reg.row(d, tenant=T, viewer="sec", today="2026-12-27")
    assert (r["recorded_by"], r["recorded_role"], r["owner"]) == ("você", "secretaria", roles.code(T, "b"))
    rec = reg.for_export(r, tenant=T, raw=d)
    assert rec["recorded_by"] == roles.code(T, "sec") and rec["recorded_role"] == "secretaria"
    assert rec["owner"] == roles.code(T, "b")
    assert "papel_de_quem_registrou" in reg.to_csv([rec]).splitlines()[0]
    h = reg.history_rows([{"ts": "2026-12-27T10:00:00Z#1", "action": "record_decision",
                           "detail": {"actor": "sec", "role": "secretaria"}}], tenant=T, viewer="b")
    assert h[0]["role"] == "secretaria"


# ---- the page -----------------------------------------------------------------------------------
HTML = (Path(__file__).resolve().parents[1] / "src/dashboard/site/v3/index.html").read_text(encoding="utf-8")


def test_the_page_hides_record_controls_from_a_membro_and_shows_people_to_administradores():
    assert 'if (!isInd()) teamLoad();' in HTML
    assert 'conselhoAct("team_status", {})' in HTML
    assert "body.role-membro .cap button[data-v]" in HTML and "body.role-membro .brd" in HTML
    pack = HTML[HTML.index("function conselhoPack"):HTML.index("function conselhoWireGate")]
    assert pack.index("if (!teamMayRecord())") < pack.index('data-cs="aceitar"')
    assert 'hojeSec("dc-pessoas", "Pessoas e papéis"' in HTML
    team = HTML[HTML.index("const TEAM = "):HTML.index("// --- #168 decisions from the phone")]
    assert set(re.findall(r'"(set_member_role|hand_over_seat|team_status)"', team)) == {
        "set_member_role", "hand_over_seat", "team_status"}
    assert "Confirmar passagem" in team                         # a handover asks twice


def test_roles_on_survives_the_real_config_read():
    """#448: the role gate reads the tenant through get_tenant_config, which must keep the flag."""
    class Row:
        def __init__(self, item):
            self.item = item

        def get_item(self, Key):
            return {"Item": dict(self.item, tenant_id=Key["tenant_id"])}

    on = tenant_config.get_tenant_config(T, table=Row({"tier": "saas", "modules": ["banking"], "roles_on": True}))
    off = tenant_config.get_tenant_config(T, table=Row({"tier": "saas", "modules": ["banking"]}))
    assert roles.enforced(on) and not roles.enforced(off)
