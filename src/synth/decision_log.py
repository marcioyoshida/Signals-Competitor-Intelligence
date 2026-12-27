"""ADR 021 §D Step 1 — the append-only decision-capture store (`OncaDecisionLog`).

Every executive decision on an officer recommendation — *aprovado / rejeitado / adiado* — is
recorded here, then (once observed) stamped with a realized *outcome*. Decisions + outcomes are
the highest-value proprietary data the product produces: the labels for the §E metrics (ETS/TDR)
and the §F expertise flywheel (promoted into the KB as precedents).

Storage: `DECISION#<id>` items in the entities table (type=``decision``), reusing the registry
client — same pattern as `ACT#`/`WATCH#`/`REVIEW#`, so no new table/grant is needed to ship the
capture. (A dedicated `OncaDecisionLog` table is a clean future extraction once volume/query
patterns justify it.) The §H CORS beacon later appends consulted-source links to `references`.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import uuid
from decimal import Decimal
from typing import Any

from src.synth import entity_registry as _er

_VERDICTS = {"aprovado", "rejeitado", "adiado"}
_OUTCOMES = {"pendente", "favoravel", "desfavoravel", "neutro"}

# #425 / ADR 033 addendum (owner, 2026-12-27): every decision is reviewed 90 days after it is
# recorded. Decisions recorded before the field existed get the same date, computed on read.
REVIEW_DAYS = 90
_BY = {"agent", "person"}
_MAX_SOURCES = 40


def review_date(d: dict[str, Any]) -> str | None:
    """The decision's review date (YYYY-MM-DD): stored, or 90 days after it was recorded."""
    if d.get("review_at"):
        return str(d["review_at"])[:10]
    try:
        at = _dt.datetime.fromisoformat(str(d.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (at + _dt.timedelta(days=REVIEW_DAYS)).date().isoformat()


def _clean_sources(sources: Any) -> list[dict[str, Any]]:
    """Cited public sources kept on the decision (#425): name, date and link only, never text."""
    out: list[dict[str, Any]] = []
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        row = {k: str(s.get(k) or "").strip()[:300] or None for k in ("source", "as_of", "url")}
        if row["url"] and not row["url"].startswith(("https://", "http://")):
            row["url"] = None
        if row["source"] or row["url"]:
            out.append(row)
    return out[:_MAX_SOURCES]

# DEC-5 (#98) — decisions under ADR-018 governance (WRITE side). The reward-signal labels a
# human stamps on a decision (its realized ``outcome`` and ``board_adopted`` flag) are the
# highest-value fields the product produces (§E/§F). They get the same per-field provenance +
# write-precedence + rollback the entity registry gives curated classification: a weaker/
# automated write may never DEMOTE a human's label, and a bad stamp can be reverted over the
# journal. We reuse the registry's ADR-018 primitives (``_prov_entry`` / ``_PROV_PROTECT`` /
# ``_log`` / ``entity_history``) so there is ONE governance mechanism, not two. Journal + prov
# key the decision as ``DECISION#<id>`` (the item pk), so ``entity_history`` reads it back.
_MISSING = object()
_GOVERNED_FIELDS = ("outcome", "board_adopted")  # rollback-supported reward-signal labels


# #424: a client reads its decisions through this sparse index (key ``dec_tenant``, written on
# decisions only), never by scanning the registry.
TENANT_INDEX = "decisions_by_tenant"


class AlreadyDecided(Exception):
    """A second decision on an item this tenant has already closed (#424)."""

    def __init__(self, existing: dict[str, Any]) -> None:
        super().__init__("already decided")
        self.existing = existing


def closing_days(context_id: str | None) -> int | None:
    """How long a decision closes the item it was made on. 0 = for good (a dated act, an
    insolvency), N = N days, None = never (free-form contexts, and the bare horizon that pages
    sent before #424). The item ids of the weekly brief and of recurring drafts name a COMPANY,
    not an event, so closing them for good would also hide next month's news about it."""
    ctx = str(context_id or "")
    if ctx.startswith("weekly:"):
        return 7
    m = re.match(r"(?:traj|rec)-(\d+)d-", ctx)
    if m:
        return int(m.group(1))
    return 0 if ctx.startswith("traj-") else None


def is_closing(d: dict[str, Any], now: _dt.datetime | None = None) -> bool:
    """Does this decision still close its item? A postponed one (adiado) never does."""
    days = closing_days(d.get("context_id"))
    if days is None or d.get("verdict") == "adiado":
        return False
    if days == 0 or not d.get("created_at"):
        return True
    try:
        made = _dt.datetime.fromisoformat(str(d["created_at"]).replace("Z", "+00:00"))
    except ValueError:
        return True
    if made.tzinfo is None:
        made = made.replace(tzinfo=_dt.timezone.utc)
    return (now or _dt.datetime.now(_dt.timezone.utc)) < made + _dt.timedelta(days=days)


def _claim(t: Any, tenant: str, item: dict[str, Any]) -> str | None:
    """Take the (tenant, item) slot for a closing decision, atomically: two people of one client
    deciding at once cannot both win. Returns the slot's pk, or raises :class:`AlreadyDecided`.
    The slot holds no personal data, so an account deletion leaves it; one whose decision is gone
    or has expired is taken over."""
    ctx = str(item["context_id"])
    pk = "DECLOCK#" + hashlib.sha256(f"{tenant}|{ctx}".encode()).hexdigest()[:32]
    slot = {"pk": pk, "type": "decision_lock", "decision_id": item["decision_id"]}
    for _ in range(3):
        held = t.get_item(Key={"pk": pk}, ConsistentRead=True).get("Item")
        if held:
            prior = t.get_item(Key={"pk": f"DECISION#{held['decision_id']}"},
                               ConsistentRead=True).get("Item")
            if prior and is_closing(prior):
                raise AlreadyDecided(prior)
            cond = {"ConditionExpression": "decision_id = :d",
                    "ExpressionAttributeValues": {":d": held["decision_id"]}}
        else:
            cond = {"ConditionExpression": "attribute_not_exists(pk)"}
        try:
            t.put_item(Item=slot, **cond)
            return pk
        except Exception as exc:
            if "ConditionalCheckFailed" not in f"{type(exc).__name__} {exc}":
                raise
    raise AlreadyDecided({"context_id": ctx})


def _table(table: Any | None = None):
    return _er._table(table)


def _prov_of(it: dict[str, Any], field: str) -> dict[str, Any] | None:
    return (it.get("_prov") or {}).get(field)


def _may_write(it: dict[str, Any], field: str, source: str) -> bool:
    """ADR-018 precedence for a decision field: a field with no provenance is open; otherwise
    the write must be at least as strong as the field's current provenance. Blocks an automated
    (inferred/enrich) writer from demoting a human ``curated`` label."""
    cur = _prov_of(it, field)
    if not cur:
        return True
    return _er._PROV_PROTECT.get(source, 0) >= _er._PROV_PROTECT.get(cur.get("source"), 0)


def _stamp(it: dict[str, Any], fields: tuple[str, ...], source: str,
           confidence: str | None = None) -> None:
    prov = it.setdefault("_prov", {})
    for f in fields:
        prov[f] = dict(_er._prov_entry(source, confidence))


def record_decision(
    *,
    officer: str,
    recommendation: str,
    verdict: str,
    actor: str,
    industry: str | None = None,
    action_ref: str | None = None,
    evidence_id: str | None = None,
    context_id: str | None = None,
    rationale: str | None = None,
    started_at: str | None = None,
    source: str = "curated",
    tenant: str | None = None,
    device: str | None = None,
    question: str | None = None,
    recommendation_by: str = "agent",
    sources: Any = None,
    actor_role: str | None = None,
    table: Any | None = None,
) -> dict[str, Any]:
    """Append a decision. Returns the stored item (incl. the generated ``decision_id``).

    ``verdict`` ∈ {aprovado, rejeitado, adiado}. Outcome starts ``pendente`` — set later via
    :func:`set_outcome` when the result is observed. ``started_at`` (ISO) is when the executive
    FIRST engaged the item — with ``created_at`` it gives the real deliberation time (§E TDR).
    ``source`` (ADR-018, DEC-5) stamps who set the label — a human/API decision is ``curated``.
    ``tenant`` is the deciding identity's tenant (a JWT caller may only touch its own tenant's
    decisions, #161); ``device`` = phone|tablet|desktop, so phone decisions are visible (#168).
    Raises ValueError on a bad verdict / empty recommendation, and :class:`AlreadyDecided` when
    the tenant already holds a decision that closes the same item (#424).

    #425: ``question`` is what a person asked (a board brief's question), ``recommendation_by``
    says who wrote the decided text (``agent`` — an officer's or the board brief's option — or
    ``person``, when the board rewrote it), and ``sources`` are the cited public sources, kept
    here because the board run they come from expires after 90 days."""
    verdict = (verdict or "").strip().lower()
    if verdict not in _VERDICTS:
        raise ValueError(f"verdict must be one of {sorted(_VERDICTS)}")
    if not (recommendation or "").strip():
        raise ValueError("recommendation required")
    if recommendation_by not in _BY:
        raise ValueError(f"recommendation_by must be one of {sorted(_BY)}")
    did = uuid.uuid4().hex[:16]
    item = {
        "pk": f"DECISION#{did}",
        "type": "decision",
        "decision_id": did,
        "context_id": context_id,
        "officer": (officer or "").strip() or None,
        "industry": (industry or "").strip() or None,
        "recommendation": recommendation.strip(),
        "action_ref": action_ref,
        "evidence_id": evidence_id,
        "verdict": verdict,
        "rationale": (rationale or "").strip() or None,
        "actor": actor,
        "started_at": (started_at or "").strip() or None,
        "tenant": (tenant or "").strip() or None,
        "dec_tenant": (tenant or "").strip() or None,   # #424: the TENANT_INDEX key
        "device": (device or "").strip() or None,
        "created_at": _er._now_iso(),
        "outcome": "pendente",
        "outcome_note": None,
        "outcome_at": None,
        "references": [],
        "question": " ".join(str(question or "").split())[:800] or None,
        "recommendation_by": recommendation_by,
        "sources": _clean_sources(sources) or None,
        # #426: the role the recorder held in the company account (None: no roles yet) and the
        # seat responsible for the decision, which a handover moves.
        "actor_role": (actor_role or None),
        "owner_seat": actor,
    }
    item["review_at"] = review_date(item)
    _stamp(item, _GOVERNED_FIELDS, source)  # DEC-5: birth-provenance on the reward-signal labels
    t = _table(table)
    if item["tenant"] and is_closing(item):
        # The decision is written first and withdrawn if the slot is taken: a slot must never
        # point at a decision that does not exist yet, or a second caller would take it over.
        _put(t, item)
        try:
            _claim(t, item["tenant"], item)
        except Exception:
            t.delete_item(Key={"pk": item["pk"]})
            raise
    else:
        _put(t, item)
    _er._log(f"DECISION#{did}", "record_decision", source,
             {"field": "verdict", "new": verdict, "before": None, "officer": item["officer"], "actor": actor,
              "role": item["actor_role"]})
    return item


def _put(t: Any, item: dict[str, Any]) -> None:
    t.put_item(Item={k: v for k, v in item.items() if v is not None or k in
                     ("context_id", "action_ref", "evidence_id", "rationale",
                      "outcome_note", "outcome_at")})


def get_decision(decision_id: str, table: Any | None = None) -> dict[str, Any] | None:
    it = _table(table).get_item(Key={"pk": f"DECISION#{decision_id}"}).get("Item")
    return it or None


def set_outcome(
    decision_id: str,
    outcome: str,
    *,
    actor: str,
    note: str | None = None,
    source: str = "curated",
    actor_role: str | None = None,
    table: Any | None = None,
) -> dict[str, Any] | None:
    """Stamp the realized outcome on an existing decision. ``outcome`` ∈ {pendente, favoravel,
    desfavoravel, neutro}. Returns the updated item, or None if the decision does not exist.
    (This is the reward-signal label for §E/§F.)

    DEC-5 (#98): under ADR-018 write-precedence, a weaker/automated ``source`` may NOT demote a
    human ``curated`` outcome — such a write is rejected (item unchanged) and journalled as
    ``blocked``. Human/API stamps are ``curated`` (the default) and always win. Every applied
    write is journalled with its before/after so it can be rolled back."""
    outcome = (outcome or "").strip().lower()
    if outcome not in _OUTCOMES:
        raise ValueError(f"outcome must be one of {sorted(_OUTCOMES)}")
    t = _table(table)
    it = t.get_item(Key={"pk": f"DECISION#{decision_id}"}).get("Item")
    if not it:
        return None
    if not _may_write(it, "outcome", source):
        _er._log(f"DECISION#{decision_id}", "blocked", source,
                 {"field": "outcome", "rejected": outcome,
                  "held": it.get("outcome"), "reason": "precedence"})
        return it
    before = it.get("outcome")
    it["outcome"] = outcome
    it["outcome_note"] = (note or "").strip() or None
    it["outcome_at"] = _er._now_iso()
    it["outcome_by"] = actor
    if actor_role:
        it["outcome_role"] = actor_role
    _stamp(it, ("outcome",), source)
    t.put_item(Item=it)
    _er._log(f"DECISION#{decision_id}", "set_outcome", source,
             {"field": "outcome", "new": outcome, "before": before, "actor": actor, "role": actor_role})
    return it


def set_board_adoption(
    decision_id: str,
    adopted: bool,
    *,
    actor: str,
    source: str = "curated",
    actor_role: str | None = None,
    table: Any | None = None,
) -> dict[str, Any] | None:
    """Flag whether a decision was escalated to / adopted by the board — the §E Board-Adoption
    component of the ETS. Returns the updated item, or None if the decision does not exist.

    DEC-5 (#98): governed like :func:`set_outcome` — a weaker/automated ``source`` may not demote
    a human ``curated`` flag; applied writes are journalled with before/after for rollback."""
    t = _table(table)
    it = t.get_item(Key={"pk": f"DECISION#{decision_id}"}).get("Item")
    if not it:
        return None
    if not _may_write(it, "board_adopted", source):
        _er._log(f"DECISION#{decision_id}", "blocked", source,
                 {"field": "board_adopted", "rejected": bool(adopted),
                  "held": it.get("board_adopted"), "reason": "precedence"})
        return it
    before = it.get("board_adopted")
    it["board_adopted"] = bool(adopted)
    it["board_at"] = _er._now_iso()
    it["board_by"] = actor
    if actor_role:
        it["board_role"] = actor_role
    _stamp(it, ("board_adopted",), source)
    t.put_item(Item=it)
    _er._log(f"DECISION#{decision_id}", "set_board_adoption", source,
             {"field": "board_adopted", "new": bool(adopted), "before": before, "actor": actor,
              "role": actor_role})
    return it


def append_reference(
    decision_id: str,
    url: str,
    *,
    officer: str | None = None,
    table: Any | None = None,
) -> bool:
    """§H beacon hook: append a consulted-source link to a decision's evidence trail. Best-effort,
    idempotent per url. Returns True if the reference was added."""
    if not (url or "").strip():
        return False
    t = _table(table)
    it = t.get_item(Key={"pk": f"DECISION#{decision_id}"}).get("Item")
    if not it:
        return False
    refs = list(it.get("references") or [])
    if any(r.get("url") == url for r in refs):
        return False
    refs.append({"url": url, "officer": officer, "ts": _er._now_iso()})
    it["references"] = refs
    t.put_item(Item=it)
    return True


def link_action(decision_id: str, *, intent: str, outcome: str, actor: str,
                act_key: str | None = None, table: Any | None = None) -> bool:
    """DEC-6 (#99): record on a decision the `/api/act` action it authorized — closing the loop
    from a captured decision to its EXECUTION and effect. Appends to the decision's ``actions``
    trail (intent + the call's outcome). Best-effort; returns True if stamped."""
    t = _table(table)
    it = t.get_item(Key={"pk": f"DECISION#{decision_id}"}).get("Item")
    if not it:
        return False
    acts = list(it.get("actions") or [])
    acts.append({"intent": intent, "outcome": outcome, "actor": actor,
                 "act_key": act_key, "at": _er._now_iso()})
    it["actions"] = acts
    t.put_item(Item=it)
    return True


def mark_promoted(decision_id: str, table: Any | None = None) -> bool:
    """Seen-set gate for §H decision→KB promotion: stamp a decision as promoted so the next
    pipeline cycle never re-ingests it. Returns True if stamped."""
    t = _table(table)
    it = t.get_item(Key={"pk": f"DECISION#{decision_id}"}).get("Item")
    if not it:
        return False
    it["kb_promoted"] = True
    it["kb_promoted_at"] = _er._now_iso()
    t.put_item(Item=it)
    return True


_TDR_CONFIG_PK = "CONFIG#tdr_baseline"


def set_tdr_baseline(hours: Any, *, actor: str, table: Any | None = None) -> dict[str, Any]:
    """Record the **TDR baseline** of the OPERATOR board (ADR-021 §E, DEC-2): the typical
    *pre-Onça* decision latency in hours — a REAL number, never assumed. A client's own baseline
    lives on its tenant row (#424, ``tenant_config.set_tenant_tdr_baseline``).
    Stored as a singleton ``CONFIG#tdr_baseline`` item so it survives without a redeploy (the env
    ``ONCA_TDR_BASELINE_HOURS`` remains a fallback). Raises ValueError on a non-positive value."""
    try:
        h = float(hours)
    except (TypeError, ValueError):
        raise ValueError("hours must be a number")
    if not 0 < h < 100_000:   # also refuses NaN and infinity
        raise ValueError("baseline hours must be > 0")
    item = {"pk": _TDR_CONFIG_PK, "type": "config", "config": "tdr_baseline",
            "baseline_hours": h, "actor": actor, "set_at": _er._now_iso()}
    # DynamoDB refuses a float: until #424 this write failed on the live table.
    _table(table).put_item(Item={**item, "baseline_hours": Decimal(str(h))})
    return item


def get_tdr_baseline(table: Any | None = None) -> float | None:
    """The recorded per-tenant TDR baseline in hours, or None if never recorded."""
    it = _table(table).get_item(Key={"pk": _TDR_CONFIG_PK}).get("Item")
    if not it:
        return None
    try:
        h = float(it.get("baseline_hours"))
        return h if h > 0 else None
    except (TypeError, ValueError):
        return None


# DEC-5 (#98) — ADR-018 rollback over the decision journal. Each governed write logs its NEW and
# BEFORE value, so a field's value "just before time T" is the NEW value of the most recent write
# strictly earlier than T (mirrors the registry's ``field_value_before``). Rollback re-applies it
# as a ``curated`` write, so it wins precedence and re-stamps provenance.
def decision_history(decision_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    """The mutation journal for one decision, newest first. [] if no log table is configured."""
    return _er.entity_history(f"DECISION#{decision_id}", limit=limit)


def _dec_field_before(history: list[dict[str, Any]], field: str, before_ts: str) -> Any:
    for h in history:  # newest first
        if str(h.get("ts", "")) >= str(before_ts):
            continue
        d = h.get("detail") or {}
        if d.get("field") == field and "new" in d:
            return d.get("new")
    return _MISSING


def rollback_decision_field(decision_id: str, field: str, before_ts: str, *,
                            actor: str, table: Any | None = None) -> bool:
    """Restore a governed field (``outcome`` / ``board_adopted``) to its value just before
    ``before_ts`` — undoes a bad stamp. Re-applied as a ``curated`` write (wins precedence).
    Returns True if a rollback was applied."""
    if field not in _GOVERNED_FIELDS:
        raise ValueError(f"rollback unsupported for {field!r}; one of {_GOVERNED_FIELDS}")
    v = _dec_field_before(decision_history(decision_id), field, before_ts)
    if v is _MISSING:
        return False
    if field == "outcome":
        ok = set_outcome(decision_id, str(v), actor=actor, source="curated", table=table) is not None
    else:
        ok = set_board_adoption(decision_id, bool(v), actor=actor, source="curated", table=table) is not None
    if ok:
        _er._log(f"DECISION#{decision_id}", "rollback", "curated",
                 {"field": field, "restored": v, "before": before_ts, "actor": actor})
    return ok


def revert_decision_since(decision_id: str, since_ts: str, *, actor: str,
                          table: Any | None = None) -> list[str]:
    """Roll back every governed field a decision changed at/after ``since_ts`` to its prior
    state. Returns the fields reverted (undoes a bad automated run in one shot)."""
    hist = decision_history(decision_id)
    touched = {(h.get("detail") or {}).get("field") for h in hist
               if str(h.get("ts", "")) >= str(since_ts)}
    return [f for f in _GOVERNED_FIELDS
            if f in touched and rollback_decision_field(decision_id, f, since_ts,
                                                        actor=actor, table=table)]


def list_decisions(
    *,
    officer: str | None = None,
    industry: str | None = None,
    since: str | None = None,
    table: Any | None = None,
) -> list[dict[str, Any]]:
    """Scan captured decisions (newest first), optionally filtered by officer / industry /
    created-at floor. Powers the §E metrics rollup and the §F KB promotion."""
    items = _er._scan_type(_table(table), "decision")
    out = []
    for d in items:
        if officer and d.get("officer") != officer:
            continue
        if industry and d.get("industry") != industry:
            continue
        if since and str(d.get("created_at") or "") < since:
            continue
        out.append(d)
    out.sort(key=lambda d: str(d.get("created_at") or ""), reverse=True)
    return out


def move_decisions(frm: str, to: str, *, actor: str, modules: list[str],
                   table: Any | None = None) -> dict[str, int]:
    """#419: a person joining a company takes THEIR OWN decisions along, having said so. Only rows
    of account ``frm`` made by ``actor`` move, and only those in a sector the company licenses
    (or with no sector); the rest stay where they were. An item a colleague already closed stays
    closed by the colleague's decision; the moved one is kept as history."""
    keep = {str(m).strip().lower() for m in modules or []}
    out = {"moved": 0, "outside": 0, "failed": 0}
    t = _table(table)
    for d in list_tenant_decisions(frm, table=t):
        if d.get("actor") != actor:
            continue
        ind = str(d.get("industry") or "").strip().lower()
        if ind and ind != "__all__" and ind not in keep:
            out["outside"] += 1
            continue
        try:
            t.update_item(Key={"pk": d["pk"]},
                          UpdateExpression="SET tenant = :n, dec_tenant = :n, moved_from = :f, moved_at = :t",
                          ConditionExpression="dec_tenant = :f AND actor = :a",
                          ExpressionAttributeValues={":n": to, ":f": frm, ":a": actor, ":t": _er._now_iso()})
            if is_closing(d):
                try:
                    _claim(t, to, d)
                except AlreadyDecided:
                    pass
            out["moved"] += 1
        except Exception as exc:
            print(f"Warning: a decision did not move: {type(exc).__name__}")
            out["failed"] += 1
    return out


def _asm_cond(expect_v: int) -> tuple[str, dict[str, Any]]:
    """Premises change only on an open decision, and only from the version the caller read."""
    cond = "attribute_exists(pk) AND outcome = :p AND "
    cond += "(attribute_not_exists(asm_v) OR asm_v = :v)" if not expect_v else "asm_v = :v"
    return cond, {":p": "pendente", ":v": int(expect_v or 0)}


def set_assumptions(decision_id: str, assumptions: list[dict[str, Any]], *, actor: str,
                    role: str | None = None, expect_v: int = 0, table: Any | None = None) -> int:
    """#447: replace an open decision's premises (already validated and baselined by
    ``grounds.clean``). Returns the new version; a concurrent change or a closed decision raises
    the store's conditional-check error instead of overwriting."""
    t = _table(table)
    cond, vals = _asm_cond(expect_v)
    nv = int(expect_v or 0) + 1
    vals.update({":a": assumptions, ":n": nv, ":t": _er._now_iso()})
    t.update_item(Key={"pk": f"DECISION#{decision_id}"},
                  UpdateExpression="SET assumptions = :a, asm_v = :n, asm_at = :t",
                  ConditionExpression=cond, ExpressionAttributeValues=vals)
    _er._log(f"DECISION#{decision_id}", "set_assumptions", "curated",
             {"actor": actor, "role": role, "n": len(assumptions),
              "watch": [(a.get("watch") or {}).get("kind") for a in assumptions]})
    return nv


def save_grounds(decision_id: str, assumptions: list[dict[str, Any]], events: list[dict[str, Any]], *,
                 expect_v: int, table: Any | None = None) -> bool:
    """#447 sweep: store the moved baselines and the decision's full event list (newest kept).
    False when the decision changed or closed meanwhile; the next sweep tries again."""
    t = _table(table)
    cond, vals = _asm_cond(expect_v)
    vals.update({":a": assumptions, ":g": events, ":n": int(expect_v or 0) + 1, ":t": _er._now_iso()})
    try:
        t.update_item(Key={"pk": f"DECISION#{decision_id}"},
                      UpdateExpression="SET assumptions = :a, grounds = :g, asm_v = :n, grounds_at = :t",
                      ConditionExpression=cond, ExpressionAttributeValues=vals)
    except Exception as exc:  # noqa: BLE001 - a lost race or a closed decision
        if "ConditionalCheckFailed" in type(exc).__name__ or "ConditionalCheckFailed" in str(exc):
            return False
        raise
    return True


def review_grounds(decision_id: str, *, actor: str, role: str | None = None,
                   table: Any | None = None) -> str:
    """#447: a person with a recording role saw the changed grounds. The decision stays as it was."""
    t = _table(table)
    now = _er._now_iso()
    t.update_item(Key={"pk": f"DECISION#{decision_id}"},
                  UpdateExpression="SET grounds_reviewed_at = :t, grounds_reviewed_by = :a, "
                                   "grounds_reviewed_role = :r",
                  ConditionExpression="attribute_exists(pk) AND attribute_exists(grounds)",
                  ExpressionAttributeValues={":t": now, ":a": actor, ":r": role})
    _er._log(f"DECISION#{decision_id}", "review_grounds", "curated", {"actor": actor, "role": role})
    return now


def set_owner_seat(decision_id: str, sub: str, *, expect: str | None,
                   table: Any | None = None) -> None:
    """#426 seat handover: the decision's responsible member becomes ``sub``. ``expect`` is the
    seat the caller read (``owner_seat``, or the recorder when none was set); a concurrent change
    makes the write fail instead of overwriting it."""
    t = _table(table)
    cond, vals = "attribute_exists(pk)", {":s": sub, ":t": _er._now_iso()}
    if expect:
        cond += " AND (owner_seat = :e OR (attribute_not_exists(owner_seat) AND actor = :e))"
        vals[":e"] = expect
    t.update_item(Key={"pk": f"DECISION#{decision_id}"},
                  UpdateExpression="SET owner_seat = :s, seat_at = :t",
                  ConditionExpression=cond, ExpressionAttributeValues=vals)


def list_tenant_decisions(tenant: str, *, table_name: str | None = None,
                          table: Any | None = None) -> list[dict[str, Any]]:
    """#424: ONE tenant's decisions, newest first, from the sparse tenant index. The feed API may
    query that index and nothing else in the registry table, so the tenant key is the only way in."""
    tenant = str(tenant or "").strip()
    if not tenant:
        return []
    if table is None:
        import boto3

        table = boto3.resource("dynamodb").Table(table_name or os.environ["ONCA_DECISIONS_TABLE"])
    from boto3.dynamodb.conditions import Key

    out: list[dict[str, Any]] = []
    kw: dict[str, Any] = {"IndexName": TENANT_INDEX, "ScanIndexForward": False,
                          "KeyConditionExpression": Key("dec_tenant").eq(tenant)}
    while True:
        page = table.query(**kw)
        # belt and braces: a row that names another tenant never leaves this function
        out += [d for d in page.get("Items", []) if d.get("tenant") == tenant]
        if not page.get("LastEvaluatedKey"):
            return out
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
