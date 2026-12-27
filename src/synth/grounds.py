"""Assumption watch — #447 (ADR 033 user story #437, order item 3).

A decision may rest on a few premises. Each premise names ONE thing Onça already watches, by id:

* ``entity``    — a registry company. Its events: alert-class feed cards that name it (a new card
  id), and enforcement or distress records about it.
* ``rule``      — a regulatory instrument (the ``regulatory-<instrument>`` lifecycle card) or a
  sector event. Its events: a new source act on that card, a later act that amends or revokes it,
  a new source on the sector event.
* ``indicator`` — ``selic`` or ``focus:<indicator>:<year>`` (the Focus survey median). An event is
  a new Selic rate, or a Focus median at least ``FOCUS_STEP`` points away from the baseline.

When a premise is saved its **baseline** is stored: the event keys that already exist (and the
indicator's value). Only keys that are new after that count, so nothing is matched by text and no
model is called. The hourly sweep (``push.notifier_handler``) adds each new key to the baseline and
keeps the event on the decision, which is how an event is raised once per decision.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
from typing import Any, Callable

KINDS = ("entity", "rule", "indicator")
BY = ("person", "agent")
MAX_ASSUMPTIONS = 8
MAX_TEXT = 300
MAX_BASELINE = 1500          # hashed keys per premise; the oldest go first
MAX_EVENTS = 30              # events kept on a decision; the newest stay
FOCUS_STEP = 0.25            # percentage points (Câmbio: R$ 0,25)
_RULE_PREFIX = "regulatory-"


class Invalid(ValueError):
    """A premise the account can't watch."""


def _h(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _cards(feed: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in feed.get("feed") or [] if isinstance(c, dict)]


def _first_url(c: dict[str, Any]) -> str | None:
    for s in (c.get("citations") or []) + (c.get("sources") or []):
        if isinstance(s, dict) and str(s.get("url") or "").startswith(("https://", "http://")):
            return str(s["url"])
    u = c.get("latest_url") or c.get("url")
    return str(u) if str(u or "").startswith(("https://", "http://")) else None


def _title(c: dict[str, Any]) -> str:
    for k in ("title", "latest_title", "headline", "label", "entity_label", "brief"):
        v = c.get(k)
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())[:200]
    return ""


# ---- what each kind of premise can watch -----------------------------------------------------
def _instrument(card_id: str) -> str:
    return card_id[len(_RULE_PREFIX):] if card_id.startswith(_RULE_PREFIX) else card_id


def options(feed: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    """Everything a premise may watch in an ALREADY-SCOPED feed (the page's picker reads this)."""
    ents = [{"id": str(e["entity"]), "label": str(e.get("label") or e["entity"])}
            for e in feed.get("entities") or [] if isinstance(e, dict) and e.get("entity")]
    rules = [{"id": str(c["id"]), "label": _title(c) or _instrument(str(c["id"]))}
             for c in _cards(feed) if c.get("kind") == "regulatory_lifecycle" and c.get("id")]
    rules += [{"id": str(e["id"]), "label": _title(e) or str(e["id"])}
              for e in feed.get("sector_events") or [] if isinstance(e, dict) and e.get("id")]
    ind = [{"id": "selic", "label": "Selic"}] if (feed.get("macro") or {}).get("selic") else []
    seen: set[str] = set()
    for f in (feed.get("macro") or {}).get("focus") or []:
        i = f"focus:{f.get('indicator')}:{f.get('ref_year')}"
        if f.get("indicator") and f.get("ref_year") and i not in seen:
            seen.add(i)
            ind.append({"id": i, "label": f"Focus {f['indicator']} {f['ref_year']} (mediana)"})
    return {"entity": ents, "rule": rules, "indicator": ind}


def _events(feed: dict[str, Any], kind: str, wid: str) -> list[dict[str, Any]]:
    """Every event the watched thing has in this feed: {key, date, title, url}."""
    out: list[dict[str, Any]] = []
    if kind == "entity":
        for c in _cards(feed):
            names = set(c.get("entities") or []) | ({c["entity"]} if c.get("entity") else set())
            if c.get("is_alert") and wid in names and c.get("id"):
                out.append({"key": f"card:{c['id']}", "date": c.get("data_date") or c.get("date"),
                            "title": _title(c), "url": _first_url(c), "what": "evento"})
        for lst, what in (("enforcement", "processo"), ("distress", "recuperação ou falência")):
            for e in feed.get(lst) or []:
                if not isinstance(e, dict) or not e.get("id"):
                    continue
                if e.get("entity") == wid or wid in (e.get("entities") or []):
                    out.append({"key": f"{lst}:{e['id']}", "date": e.get("date"), "title": _title(e),
                                "url": _first_url(e), "what": what})
    elif kind == "rule":
        inst = _instrument(wid)
        for c in _cards(feed):
            cid = str(c.get("id") or "")
            if cid == wid and c.get("kind") == "regulatory_lifecycle":
                for sid in c.get("source_ids") or []:
                    out.append({"key": f"act:{sid}", "date": c.get("date"), "title": _title(c),
                                "url": _first_url(c), "what": "novo ato"})
            elif c.get("kind") == "regulatory_lifecycle" and cid != wid:
                for ch in c.get("changes") or []:
                    if any(isinstance(t, dict) and t.get("instrument") == inst for t in ch.get("targets") or []):
                        out.append({"key": f"amended-by:{cid}", "date": c.get("date"), "title": _title(c),
                                    "url": _first_url(c), "what": str(ch.get("verb") or "altera")})
                        break
        for e in feed.get("sector_events") or []:
            if isinstance(e, dict) and e.get("id") == wid:
                for s in e.get("sources") or []:
                    k = s.get("id") or s.get("url") if isinstance(s, dict) else None
                    if k:
                        out.append({"key": f"source:{k}", "date": s.get("date") or e.get("date"),
                                    "title": _title(s) or _title(e), "url": _first_url({"sources": [s]}),
                                    "what": "nova fonte"})
    return out


def _value(feed: dict[str, Any], wid: str) -> tuple[float | None, str | None]:
    macro = feed.get("macro") or {}
    if wid == "selic":
        s = macro.get("selic") or {}
        return (float(s["current"]) if s.get("current") is not None else None), s.get("as_of")
    if wid.startswith("focus:"):
        _, ind, year = (wid.split(":", 2) + ["", ""])[:3]
        for f in macro.get("focus") or []:
            if str(f.get("indicator")) == ind and str(f.get("ref_year")) == year and f.get("median") is not None:
                return float(f["median"]), f.get("date")
    return None, None


def exists(feed: dict[str, Any], kind: str, wid: str) -> bool:
    if kind == "indicator":
        return _value(feed, wid)[0] is not None
    return any(o["id"] == wid for o in options(feed).get(kind, []))


# ---- premises on a decision --------------------------------------------------------------------
def baseline(feed: dict[str, Any], kind: str, wid: str) -> dict[str, Any]:
    if kind == "indicator":
        v, as_of = _value(feed, wid)
        # a string: DynamoDB stores no Python float
        return {"value": None if v is None else repr(v), "as_of": as_of, "at": _now()}
    keys = sorted({_h(e["key"]) for e in _events(feed, kind, wid)})
    return {"keys": keys[-MAX_BASELINE:], "at": _now()}


def clean(raw: Any, feed: dict[str, Any], *, previous: list[dict[str, Any]] | None = None,
          by: str = "person", agent: str | None = None, role: str | None = None) -> list[dict[str, Any]]:
    """Validate a client's premises against the account's scoped feed and stamp each new one with
    its baseline. A premise kept unchanged (same text and watch) keeps its baseline and author."""
    if not isinstance(raw, list):
        raise Invalid("premissas: envie uma lista")
    if len(raw) > MAX_ASSUMPTIONS:
        raise Invalid(f"no máximo {MAX_ASSUMPTIONS} premissas por decisão")
    prev = {(p.get("text"), (p.get("watch") or {}).get("kind"), (p.get("watch") or {}).get("id")): p
            for p in previous or []}
    out: list[dict[str, Any]] = []
    for a in raw:
        if not isinstance(a, dict):
            raise Invalid("premissa inválida")
        text = " ".join(str(a.get("text") or "").split())[:MAX_TEXT]
        w = a.get("watch") if isinstance(a.get("watch"), dict) else {}
        kind, wid = str(w.get("kind") or "").strip(), str(w.get("id") or "").strip()[:200]
        if not text:
            raise Invalid("escreva a premissa")
        if kind not in KINDS or not wid:
            raise Invalid("escolha o que acompanhar: empresa, norma ou indicador")
        old = prev.get((text, kind, wid))
        if old:
            out.append(old)
            continue
        if not exists(feed, kind, wid):
            raise Invalid("isso não está entre o que sua conta acompanha")
        label = next((o["label"] for o in options(feed).get(kind, []) if o["id"] == wid), wid)
        row: dict[str, Any] = {"text": text, "watch": {"kind": kind, "id": wid, "label": label[:200]},
                               "by": by if by in BY else "person", "base": baseline(feed, kind, wid)}
        if row["by"] == "agent":
            row["agent"] = str(agent or "")[:60] or None
        elif role:
            row["role"] = role
        out.append(row)
    return out


def changes(assumption: dict[str, Any], feed: dict[str, Any]) -> list[dict[str, Any]]:
    """The premise's events that are new since its baseline (the feed is the account's own scope)."""
    w = assumption.get("watch") or {}
    kind, wid, base = w.get("kind"), str(w.get("id") or ""), assumption.get("base") or {}
    if kind == "indicator":
        v, as_of = _value(feed, wid)
        try:
            b = float(base.get("value"))
        except (TypeError, ValueError):
            return []
        if v is None:
            return []
        moved = v != b if wid == "selic" else abs(v - b) >= FOCUS_STEP
        if not moved:
            return []
        return [{"key": f"value:{wid}:{v}", "date": as_of, "what": "novo valor",
                 "title": f"{w.get('label') or wid}: {b:g} → {v:g}", "url": None, "value": repr(v)}]
    known = set(base.get("keys") or [])
    seen: set[str] = set()
    out = []
    for e in _events(feed, kind, wid):
        h = _h(e["key"])
        if h not in known and h not in seen:
            seen.add(h)
            out.append(e)
    return out


def sweep_decision(d: dict[str, Any], feed: dict[str, Any], *, now: str | None = None
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """New events for one open decision: (updated assumptions, new events) or None when nothing
    changed. The baseline absorbs every new key so the same event is never raised twice."""
    if str(d.get("outcome") or "pendente") != "pendente" or not d.get("assumptions"):
        return None
    now = now or _now()
    asm = [dict(a) for a in d["assumptions"]]
    new: list[dict[str, Any]] = []
    for i, a in enumerate(asm):
        evs = changes(a, feed)
        if not evs:
            continue
        base = dict(a.get("base") or {})
        if (a.get("watch") or {}).get("kind") == "indicator":
            base["value"] = evs[-1]["value"]
        else:
            base["keys"] = (list(base.get("keys") or []) + [_h(e["key"]) for e in evs])[-MAX_BASELINE:]
        a["base"] = base
        for e in evs:
            new.append({"a": i, "key": _h(e["key"]), "what": e.get("what"), "title": e.get("title") or None,
                        "date": e.get("date"), "url": e.get("url"), "seen_at": now,
                        "premise": a.get("text")})
    return (asm, new) if new else None


def sweep(tenants: list[str], *, decisions_of: Callable[[str], list[dict[str, Any]]],
          feed_of: Callable[[str], dict[str, Any] | None], save: Callable[..., bool],
          journal: Callable[..., None], now: str | None = None) -> dict[tuple[str, str], list[str]]:
    """One pass over every account's open decisions with premises. Returns, per (tenant, owner
    seat), the keys of the events just raised (the push notifier counts them for that person)."""
    owed: dict[tuple[str, str], list[str]] = {}
    for t in tenants:
        decs = [d for d in decisions_of(t) if d.get("assumptions") and str(d.get("outcome") or "pendente") == "pendente"]
        if not decs:
            continue
        feed = feed_of(t)
        if not feed:
            continue
        for d in decs:
            res = sweep_decision(d, feed, now=now)
            if not res:
                continue
            asm, new = res
            if not save(d, asm, new):
                continue
            for e in new:
                journal(d["decision_id"], e)
            seat = str(d.get("owner_seat") or d.get("actor") or "")
            if seat:
                owed.setdefault((t, seat), []).extend(f"{d['decision_id']}:{e['key']}" for e in new)
    return owed


def public(d: dict[str, Any]) -> dict[str, Any]:
    """What the register shows: premises without baselines, the events and whether any is unreviewed."""
    asm = [{"text": a.get("text"), "kind": (a.get("watch") or {}).get("kind"),
            "watch": (a.get("watch") or {}).get("id"), "label": (a.get("watch") or {}).get("label"),
            "by": a.get("by") or "person", "agent": a.get("agent"), "role": a.get("role")}
           for a in d.get("assumptions") or []]
    evs = list(d.get("grounds") or [])
    reviewed = str(d.get("grounds_reviewed_at") or "")
    open_n = sum(1 for e in evs if str(e.get("seen_at") or "") > reviewed)
    return {"assumptions": asm, "grounds": evs, "grounds_open": open_n,
            "grounds_reviewed_at": d.get("grounds_reviewed_at")}
