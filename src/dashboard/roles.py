"""#426 — board roles inside a company account (ADR 033).

Three roles:

* ``membro`` reads, asks and proposes (runs a board brief). It records nothing.
* ``secretaria`` also records the decision, the board's adoption and the outcome.
* ``administrador`` also manages people: roles and seat handover. An administrador may record too.

The act API enforces this; the page only hides what a role can't use. An unknown or missing role
reads as ``membro``, the least access.

**When roles apply.** A company account runs without roles until its first administrador is set
(``set_tenant_admin``, operator only, or onboarding #387). From then on the tenant row carries
``roles_on`` and enforcement never switches off, even if the last administrador's account is
deleted: an operator then sets a new one. Individual accounts never have roles; their one person
decides for themselves.

**Members.** Rows in ``ONCA_TENANT_MEMBERS_TABLE`` (pk ``tenant_id``, sk ``sub``): ``role``,
``contact`` (the e-mail on the person's own token, shown only to the account's administradores),
``first_seen``, ``last_seen``, ``role_at``, ``role_by``. A person appears when they open Onça
(``team_status``). Every role change and handover is journaled under ``MEMBERS#<tenant>`` with
member codes, never a login id. Account deletion removes the row (``account.purge_member``).

**Seat handover.** Only an administrador, and never for their own seat (owner, 2026-12-27). The
next holder takes the seat's open decisions (``owner_seat``), which are also its pending reviews,
and its watched companies. Each decision moved is journaled on the decision itself.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
from typing import Any

MEMBRO, SECRETARIA, ADMIN = "membro", "secretaria", "administrador"
ROLES = (MEMBRO, SECRETARIA, ADMIN)
LABELS = {MEMBRO: "membro", SECRETARIA: "secretaria", ADMIN: "administrador"}
#: What a role may do beyond reading, asking and proposing.
RECORD = frozenset({"record_decision", "decide_board_brief", "set_outcome", "set_board_adoption",
                    "set_assumptions", "review_grounds",   # #447 premises and their review
                    "set_meetings"})                        # #437 the board's meeting dates
MANAGE = frozenset({"set_member_role", "hand_over_seat"})
GUARDED = RECORD | MANAGE
_MAY = {MEMBRO: frozenset(), SECRETARIA: RECORD, ADMIN: RECORD | MANAGE}
ENV = "ONCA_TENANT_MEMBERS_TABLE"
_SUBJECT = "MEMBERS#"


class Refused(Exception):
    """A people change that must not run. ``status`` is the HTTP code, ``reason`` a short id."""

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status, self.reason, self.message = status, reason, message


def normalize(role: Any) -> str:
    r = str(role or "").strip().lower()
    return r if r in ROLES else MEMBRO


def enforced(cfg: dict[str, Any] | None) -> bool:
    return bool((cfg or {}).get("roles_on"))


def may(role: str | None, intent: str) -> bool:
    """``role`` None means the account has no roles yet: everything works as before."""
    if role is None:
        return True
    return intent in _MAY[normalize(role)]


def member_id(tenant: str, sub: str) -> str:
    """What the page and the journal use to name a member: never the login id."""
    return hashlib.sha256(f"{tenant}|{sub}".encode()).hexdigest()[:16]


def code(tenant: str, sub: str) -> str:
    """The short label the register shows ("membro XXXXXX"); its first six characters."""
    return "membro " + member_id(tenant, sub)[:6].upper()


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _table(table: Any | None = None) -> Any | None:
    if table is not None:
        return table
    name = os.environ.get(ENV)
    if not name:
        return None
    import boto3

    return boto3.resource("dynamodb").Table(name)


def configured(table: Any | None = None) -> bool:
    return _table(table) is not None


def get_member(tenant: str, sub: str, *, table: Any | None = None) -> dict[str, Any] | None:
    t = _table(table)
    if t is None or not tenant or not sub:
        return None
    return t.get_item(Key={"tenant_id": tenant, "sub": sub}).get("Item") or None


def list_members(tenant: str, *, table: Any | None = None) -> list[dict[str, Any]]:
    t = _table(table)
    if t is None or not tenant:
        return []
    from boto3.dynamodb.conditions import Key

    out: list[dict[str, Any]] = []
    kw: dict[str, Any] = {"KeyConditionExpression": Key("tenant_id").eq(tenant)}
    while True:
        page = t.query(**kw)
        out += [m for m in page.get("Items", []) if m.get("tenant_id") == tenant]
        if not page.get("LastEvaluatedKey"):
            return out
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def role_of(cfg: dict[str, Any] | None, tenant: str, sub: str, *,
            table: Any | None = None) -> str | None:
    """The caller's role, or None while the account has no roles."""
    if not enforced(cfg):
        return None
    m = get_member(tenant, sub, table=table)
    return normalize((m or {}).get("role"))


def touch(tenant: str, sub: str, email: str | None, *, table: Any | None = None) -> dict[str, Any] | None:
    """Note that a person uses this account (creates them as ``membro``); keeps their contact."""
    t = _table(table)
    if t is None or not tenant or not sub:
        return None
    now = _now()
    contact = str(email or "").strip().lower()[:200] or None
    expr = "SET last_seen = :n, first_seen = if_not_exists(first_seen, :n), #r = if_not_exists(#r, :m)"
    vals: dict[str, Any] = {":n": now, ":m": MEMBRO}
    if contact:
        expr += ", contact = :c"
        vals[":c"] = contact
    out = t.update_item(Key={"tenant_id": tenant, "sub": sub}, UpdateExpression=expr,
                        ExpressionAttributeNames={"#r": "role"}, ExpressionAttributeValues=vals,
                        ReturnValues="ALL_NEW")
    return out.get("Attributes")


def public(m: dict[str, Any], *, tenant: str, viewer: str | None, admin: bool) -> dict[str, Any]:
    """A member as the page sees it. The contact e-mail only for an administrador."""
    sub = str(m.get("sub") or "")
    out = {"member_id": member_id(tenant, sub), "code": code(tenant, sub),
           "you": bool(viewer) and sub == viewer, "role": normalize(m.get("role")),
           "role_label": LABELS[normalize(m.get("role"))], "last_seen": m.get("last_seen"),
           "role_at": m.get("role_at")}
    if admin:
        out["contact"] = m.get("contact")
    return out


def _by_id(tenant: str, mid: str, *, table: Any | None = None) -> dict[str, Any] | None:
    mid = str(mid or "").strip().lower()
    if not mid:
        return None
    return next((m for m in list_members(tenant, table=table)
                 if member_id(tenant, str(m.get("sub") or "")) == mid), None)


def _journal(tenant: str, action: str, detail: dict[str, Any]) -> None:
    from src.synth import entity_registry as _er

    _er._log(f"{_SUBJECT}{tenant}", action, "curated", detail)


def _admins(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in members if normalize(m.get("role")) == ADMIN]


def set_role(tenant: str, target_id: str, role: str, *, by_sub: str | None,
             table: Any | None = None) -> dict[str, Any]:
    """An administrador (or the operator, ``by_sub`` None) sets one member's role."""
    if str(role or "").strip().lower() not in ROLES:
        raise Refused(400, "bad-role", "papel desconhecido")
    role = normalize(role)
    t = _table(table)
    if t is None:
        raise Refused(503, "unavailable", "papéis indisponíveis nesta instalação")
    members = list_members(tenant, table=t)
    target = next((m for m in members if member_id(tenant, str(m.get("sub") or "")) == str(target_id or "").strip().lower()), None)
    if target is None:
        raise Refused(404, "no-member", "pessoa não encontrada nesta conta")
    before = normalize(target.get("role"))
    if before == role:
        return {"before": before, "after": role, "changed": False}
    if before == ADMIN and len(_admins(members)) <= 1:
        raise Refused(409, "last-admin", "a conta precisa de pelo menos um administrador; "
                                         "nomeie outro antes de mudar este papel")
    by = code(tenant, by_sub) if by_sub else "operador Onça"
    t.update_item(Key={"tenant_id": tenant, "sub": target["sub"]},
                  UpdateExpression="SET #r = :r, role_at = :n, role_by = :b",
                  ExpressionAttributeNames={"#r": "role"},
                  ExpressionAttributeValues={":r": role, ":n": _now(), ":b": by})
    _journal(tenant, "set_member_role", {"member": code(tenant, target["sub"]), "before": before,
                                         "after": role, "by": by})
    return {"before": before, "after": role, "changed": True}


def set_first_admin(tenant: str, email: str, *, table: Any | None = None) -> dict[str, Any]:
    """Operator: make the member with this e-mail an administrador and switch roles on. The person
    must have opened Onça once in this account (so the row knows their login)."""
    e = str(email or "").strip().lower()
    hits = [m for m in list_members(tenant, table=table) if str(m.get("contact") or "") == e] if e else []
    if not hits:
        raise Refused(404, "no-member", "ninguém com esse e-mail entrou nesta conta ainda")
    if len(hits) > 1:
        raise Refused(409, "ambiguous", "mais de uma pessoa com esse e-mail nesta conta")
    from src.dashboard import tenant_config

    res = set_role(tenant, member_id(tenant, hits[0]["sub"]), ADMIN, by_sub=None, table=table)
    tenant_config.set_roles_on(tenant)
    return {**res, "member": code(tenant, hits[0]["sub"]), "roles_on": True}


def hand_over(tenant: str, from_id: str, to_id: str, *, by_sub: str,
              table: Any | None = None, decisions_table: Any | None = None,
              watch_limit: int | None = None) -> dict[str, Any]:
    """Move one seat to another member: its open decisions (``owner_seat``) and its watchlist."""
    from src.dashboard import person_prefs
    from src.synth import decision_log, entity_registry as _er

    frm, to = _by_id(tenant, from_id, table=table), _by_id(tenant, to_id, table=table)
    if frm is None or to is None:
        raise Refused(404, "no-member", "pessoa não encontrada nesta conta")
    if frm["sub"] == to["sub"]:
        raise Refused(400, "same-seat", "escolha outra pessoa para receber")
    if frm["sub"] == by_sub:
        raise Refused(403, "own-seat", "ninguém passa a própria cadeira; outro administrador faz isso")
    by, a, b = code(tenant, by_sub), code(tenant, frm["sub"]), code(tenant, to["sub"])
    moved = failed = 0
    now = _now()
    # the act Lambda reaches decisions through the registry table (it has no decisions-API env)
    dt = decisions_table or _er._table()
    for d in decision_log.list_tenant_decisions(tenant, table=dt):
        seat = d.get("owner_seat") or d.get("actor")
        if seat != frm["sub"] or str(d.get("outcome") or "pendente") != "pendente":
            continue
        try:
            decision_log.set_owner_seat(d["decision_id"], to["sub"], expect=seat, table=dt)
            _er._log(f"DECISION#{d['decision_id']}", "hand_over", "curated",
                     {"field": "owner_seat", "new": b, "before": a, "by": by})
            moved += 1
        except Exception as exc:  # noqa: BLE001 - one row must not stop the rest
            print(f"Warning: a decision did not move: {type(exc).__name__}")
            failed += 1
    watched, watch_failed = 0, False
    if person_prefs.configured():
        try:
            own = person_prefs.get(frm["sub"], tenant)
            theirs = person_prefs.get(to["sub"], tenant)
            src = list(own.get("watchlist") or [])
            if src:
                merged = list(dict.fromkeys([*(theirs.get("watchlist") or []), *src]))
                if watch_limit:
                    merged = merged[:watch_limit]
                person_prefs.put(to["sub"], tenant, watchlist=merged)
                watched = len(set(merged) - set(theirs.get("watchlist") or []))
        except Exception as exc:  # noqa: BLE001 - the decisions already moved; say so, don't undo
            print(f"Warning: watchlist handover failed: {type(exc).__name__}")
            watch_failed = True
    _journal(tenant, "hand_over_seat", {"from": a, "to": b, "by": by, "decisions": moved,
                                        "failed": failed, "watch_added": watched,
                                        "watch_failed": watch_failed, "at": now})
    return {"from": a, "to": b, "decisions": moved, "failed": failed, "watch_added": watched,
            "watch_failed": watch_failed}
