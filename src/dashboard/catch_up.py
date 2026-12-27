"""#437 "Desde a sua última visita": what reached this person's feed since they last opened Onça.

Built from the published feed and the account's own decisions, with no AI call. It serves both
doors (ADR 033): an individual's phone and a board member's desk. In order:

1. **Novos**: cards the person had not had before. Watched companies come first, then the rest
   of the alert-class cards, by threat.
2. **Atualizados**: cards they already had that gained dated evidence or changed state (stage,
   lifecycle, status, deadline). A new card about an event (``story``) they already had is not
   told again: one news item becomes a card for each company it names.
3. **Decisões**: open decisions of the account whose grounds changed (#447) or whose review date
   (90 days) passed since the last visit.

**What "last visit" means.** One row per person per account in the member table (#426), keyed by
the verified login: ``visit_at`` (the latest call), ``visit_since`` (where the current visit's
baseline starts) and two snapshots of the cards worth telling: ``seen`` (as of ``visit_at``) and
``seen_base`` (as of the end of the previous visit). Calls less than :data:`VISIT_GAP_S` apart
are one visit, so reloads and a second tab keep the same baseline. A snapshot holds hashed card
ids with each card's evidence date and a hash of its state, never a title. Account deletion
removes the row (``account.purge_member``).

The first visit has no snapshot: it shows what arrived in the last 24 hours.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
from typing import Any, Iterable

VISIT_GAP_S = 30 * 60
FIRST_VISIT_H = 24
MAX_SEEN = 1500
MAX_ITEMS = 12


def _h(s: str, n: int = 10) -> str:
    return hashlib.sha256(str(s).encode()).hexdigest()[:n]


def _parse(ts: Any) -> _dt.datetime | None:
    s = str(ts or "").strip()
    if not s:
        return None
    try:
        t = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)


def _iso(t: _dt.datetime) -> str:
    return t.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entities(c: dict[str, Any]) -> set[str]:
    return {str(e) for e in [c.get("entity"), *(c.get("entities") or [])] if e}


def _threat(c: dict[str, Any]) -> float:
    try:
        return float(c.get("threat_score") or 0)
    except (TypeError, ValueError):
        return 0.0


def worth(c: dict[str, Any], watched: set[str]) -> bool:
    """A card the catch-up tells about: an alert, or any card about a watched company."""
    return bool(c.get("is_alert")) or bool(watched and _entities(c) & watched)


def _state(c: dict[str, Any]) -> str:
    return "|".join(str(c.get(k) or "") for k in ("current_stage", "lifecycle", "status", "deadline"))


def fingerprint(c: dict[str, Any]) -> str:
    """``<evidence date>/<state hash>``: the date of the card's newest fact and its state."""
    ev = str(c.get("latest_dev_date") or c.get("data_date") or c.get("date") or "")[:10]
    return f"{ev}/{_h(_state(c), 4)}"


def _run(c: dict[str, Any]) -> _dt.datetime | None:
    return _parse(c.get("run_at") or c.get("date"))


def latest(cards: Iterable[dict[str, Any]], watched: set[str]) -> list[dict[str, Any]]:
    """The newest version of each card worth telling. The feed keeps two weeks of runs, so one
    card id appears once per run; the newest run is what the person sees now."""
    floor = _dt.datetime.min.replace(tzinfo=_dt.timezone.utc)
    best: dict[str, dict[str, Any]] = {}
    for c in cards:
        if not c.get("id") or not worth(c, watched):
            continue
        cur = best.get(c["id"])
        if cur is None or (_run(c) or floor) > (_run(cur) or floor):
            best[c["id"]] = c
    return sorted(best.values(), key=lambda c: _run(c) or floor, reverse=True)


def snapshot(cards: Iterable[dict[str, Any]], watched: set[str]) -> str:
    """The cards worth telling, as ``hid=fingerprint`` joined by ``;`` (newest kept)."""
    return ";".join(f"{_h(c['id'])}={fingerprint(c)}" for c in latest(cards, watched)[:MAX_SEEN])


def parse_snapshot(s: Any) -> dict[str, str] | None:
    if s is None:
        return None
    out: dict[str, str] = {}
    for part in str(s).split(";"):
        k, sep, v = part.partition("=")
        if sep and k:
            out[k] = v
    return out


def _stories(cards: Iterable[dict[str, Any]], base: dict[str, str]) -> set[str]:
    return {str(c["story"]) for c in cards if c.get("story") and _h(c.get("id", "")) in base}


def _what_changed(c: dict[str, Any], old: str) -> str:
    o_ev, _, o_st = old.partition("/")
    n_ev, _, n_st = fingerprint(c).partition("/")
    if n_st != o_st:
        st = c.get("lifecycle") or c.get("current_stage") or c.get("status")
        return f"mudou de estado: {st}" if st else "mudou de estado"
    if n_ev > o_ev:
        return f"fato novo em {n_ev[8:10]}/{n_ev[5:7]}" if len(n_ev) == 10 else "fato novo"
    return "atualizado"


def _decisions(decisions: Iterable[dict[str, Any]], since: str, now: str) -> list[dict[str, Any]]:
    from src.synth.decision_log import review_date

    out: list[dict[str, Any]] = []
    for d in decisions:
        if str(d.get("outcome") or "pendente") != "pendente":
            continue
        moved = [e for e in d.get("grounds") or [] if str(e.get("seen_at") or "") > since]
        due = review_date(d)
        review_due = bool(due) and since[:10] < due <= now[:10]
        if not moved and not review_due:
            continue
        last = max(moved, key=lambda e: str(e.get("seen_at") or "")) if moved else None
        out.append({"decision_id": d.get("decision_id"), "question": d.get("question"),
                    "grounds_moved": len(moved), "review_due": review_due, "review_at": due,
                    "last": ({"what": last.get("what"), "date": last.get("date"), "url": last.get("url"),
                              "premise": last.get("premise")} if last else None)})
    out.sort(key=lambda r: (-r["grounds_moved"], not r["review_due"], str(r.get("review_at") or "")))
    return out


def digest(feed: dict[str, Any], *, since: str | None, base: dict[str, str] | None,
           watched: Iterable[str] = (), decisions: Iterable[dict[str, Any]] = (),
           now: str | None = None) -> dict[str, Any]:
    """The catch-up. ``since`` and ``base`` are the previous visit's end and snapshot (both None
    on a first visit). Card items carry only ids and what changed; the page has the cards."""
    now_t = _parse(now) or _dt.datetime.now(_dt.timezone.utc)
    first = base is None
    since_t = _parse(since) if since else None
    if first or since_t is None:
        since_t = now_t - _dt.timedelta(hours=FIRST_VISIT_H)
    since_s, now_s = _iso(since_t), _iso(now_t)
    w = {str(e) for e in watched or []}
    cards = latest(feed.get("feed") or [], w)
    base = base or {}
    known = _stories(cards, base)
    new, upd, told = [], [], set()
    for c in sorted(cards, key=lambda c: (not (_entities(c) & w), -_threat(c))):
        hid = _h(c["id"])
        run = _run(c)
        story = str(c.get("story") or "")
        item = {"id": c["id"], "watched": bool(_entities(c) & w)}
        if hid in base:
            if fingerprint(c) != base[hid] and not (story and story in told):
                upd.append({**item, "what": _what_changed(c, base[hid])})
                if story:
                    told.add(story)
            continue
        # one row per event, and none for an event the person already had: a story names one
        # news item, which becomes a card for each company it mentions
        if run is None or run <= since_t or (story and (story in told or story in known)):
            continue
        if story:
            told.add(story)
        new.append(item)
    decs = _decisions(decisions, since_s, now_s)
    return {"since": since_s, "first_visit": first, "n_new": len(new), "n_updated": len(upd),
            "n_decisions": len(decs), "new": new[:MAX_ITEMS], "updated": upd[:MAX_ITEMS],
            "decisions": decs[:MAX_ITEMS]}


# ---- the visit itself: one row per person per account (the #426 member table) -----------------
def visit(tenant: str, sub: str, snap: str, *, individual: bool, table: Any | None = None,
          now: str | None = None) -> tuple[str | None, dict[str, str] | None]:
    """Record this call and return the visit's baseline: (since, base snapshot). Both are None
    on the first visit. Raises when the table can't be read (the caller says so, never guesses)."""
    from src.dashboard import roles

    t = roles._table(table)
    if t is None or not tenant or not sub:
        raise LookupError("no member table")
    now_t = _parse(now) or _dt.datetime.now(_dt.timezone.utc)
    now_s = _iso(now_t)
    row = t.get_item(Key={"tenant_id": tenant, "sub": sub}).get("Item") or {}
    last = _parse(row.get("visit_at"))
    sets = ["visit_at = :n", "seen = :s", "first_seen = if_not_exists(first_seen, :n)"]
    vals: dict[str, Any] = {":n": now_s, ":s": snap}
    names: dict[str, str] = {}
    if not individual:                      # a company member reads as membro until set (#426)
        sets.append("#r = if_not_exists(#r, :m)")
        vals[":m"] = roles.MEMBRO
        names["#r"] = "role"
    if last is None:                        # first visit
        since, base = None, None
    elif (now_t - last).total_seconds() <= VISIT_GAP_S:   # the same visit: same baseline
        since, base = row.get("visit_since"), parse_snapshot(row.get("seen_base"))
        if since is None:
            base = None
    else:                                   # a new visit: the previous one ends at visit_at
        since, base = row.get("visit_at"), parse_snapshot(row.get("seen")) or {}
        sets += ["visit_since = :v", "seen_base = :b"]
        vals[":v"], vals[":b"] = since, row.get("seen") or ""
    kw: dict[str, Any] = {"Key": {"tenant_id": tenant, "sub": sub},
                          "UpdateExpression": "SET " + ", ".join(sets), "ExpressionAttributeValues": vals}
    if names:
        kw["ExpressionAttributeNames"] = names
    t.update_item(**kw)
    return since, base
