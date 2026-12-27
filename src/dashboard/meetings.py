"""#437 meeting-timed pack: the board's meeting dates, and a brief ready before each one.

Company accounts on a paid path only (ADR 033 decision 4); an individual has no board brief.

* **Dates.** A secretaria or administrador enters the meeting dates (``set_meetings``). Up to
  :data:`MAX_UPCOMING` future dates within :data:`HORIZON_DAYS`; past ones are kept (the last
  :data:`KEEP_PAST`) so a pack knows where the previous meeting left off. Stored on the tenant row.
* **The brief.** :data:`LEAD_DAYS` days before a meeting, a daily job starts the account's board
  brief (ADR 031) about its own institution, for the period since the previous meeting
  (:data:`DEFAULT_PERIOD_DAYS` when there is none). It goes through the same spend gate as a
  brief someone starts by hand, with one idempotency key per meeting, so a meeting never gets two
  runs. A refused gate (no plan, no model) is noted and retried the next day of the window.
* **The rest of the pack** is read from the feed and the decisions when someone opens it, with no
  model call: open decisions whose grounds moved since the previous meeting or whose review falls
  due by the meeting, and the moves of watched companies and the alerts of the period.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Iterable

MAX_UPCOMING = 8
KEEP_PAST = 12
HORIZON_DAYS = 400
LEAD_DAYS = 3
DEFAULT_PERIOD_DAYS = 30
MAX_CARDS = 10
JOB_EVENT = {"meeting_packs": "scheduled"}
ACTOR = "meeting-pack"


class Invalid(ValueError):
    """A date list that can't be saved; the message is for the person."""


def _d(s: Any) -> _dt.date | None:
    try:
        return _dt.date.fromisoformat(str(s or "").strip()[:10])
    except ValueError:
        return None


def br(d: Any) -> str:
    x = _d(d)
    return x.strftime("%d/%m/%Y") if x else str(d or "")


def clean(raw: Any, *, previous: Iterable[str] = (), today: _dt.date) -> list[str]:
    """The stored list after an edit: the given upcoming dates plus the past ones already kept.
    A past date can't be added or removed here; it is history."""
    if not isinstance(raw, list):
        raise Invalid("informe as datas das reuniões (AAAA-MM-DD)")
    up: set[_dt.date] = set()
    for x in raw:
        d = _d(x)
        if d is None or len(str(x).strip()) != 10:
            raise Invalid(f"data inválida: {str(x)[:20]}")
        if d < today:
            raise Invalid(f"{br(d)} já passou")
        if d > today + _dt.timedelta(days=HORIZON_DAYS):
            raise Invalid(f"{br(d)} está a mais de {HORIZON_DAYS} dias")
        up.add(d)
    if len(up) > MAX_UPCOMING:
        raise Invalid(f"no máximo {MAX_UPCOMING} reuniões futuras")
    past = sorted({d for d in (_d(p) for p in previous) if d and d < today})[-KEEP_PAST:]
    return [d.isoformat() for d in past + sorted(up)]


def previous_meeting(meetings: Iterable[str], date: str) -> str:
    """Where the period of the meeting on ``date`` starts: the meeting before it, or 30 days."""
    d = _d(date)
    before = sorted(x for x in (_d(m) for m in meetings) if x and d and x < d)
    start = before[-1] if before else d - _dt.timedelta(days=DEFAULT_PERIOD_DAYS)
    return start.isoformat()


def due(meetings: Iterable[str], today: _dt.date) -> list[str]:
    """The meetings whose pack should exist by now: from LEAD_DAYS before, through the day itself."""
    out = []
    for m in meetings:
        d = _d(m)
        if d and d - _dt.timedelta(days=LEAD_DAYS) <= today <= d:
            out.append(d.isoformat())
    return sorted(out)


def key_for(date: str) -> str:
    return f"meeting:{date}"


def task_for(date: str, since: str) -> str:
    return (f"Pauta da reunião do conselho de {br(date)}: o que mudou desde {br(since)} para a "
            "instituição e seus concorrentes, que riscos e oportunidades pedem posição do conselho "
            "e quais decisões em aberto precisam ser revistas.")


def status(row: dict[str, Any] | None, today: _dt.date) -> dict[str, Any]:
    """What the page shows: upcoming meetings with their pack, and the recent past ones."""
    row = row or {}
    ms = sorted({m for m in (str(x)[:10] for x in row.get("meetings") or []) if _d(m)})
    packs = row.get("meeting_packs") or {}

    def one(m: str) -> dict[str, Any]:
        d = _d(m)
        p = packs.get(m) or {}
        return {"date": m, "since": previous_meeting(ms, m),
                "pack_from": (d - _dt.timedelta(days=LEAD_DAYS)).isoformat(),
                "pack": {k: p.get(k) for k in ("run_id", "status", "reason", "at") if p.get(k)} or None}

    return {"upcoming": [one(m) for m in ms if _d(m) >= today],
            "past": [one(m) for m in ms if _d(m) < today][-3:][::-1], "lead_days": LEAD_DAYS}


def digest(feed: dict[str, Any], *, since: str, date: str, watched: Iterable[str] = (),
           decisions: Iterable[dict[str, Any]] = (), now: str | None = None) -> dict[str, Any]:
    """The part of the pack that needs no model: the period's moves and the decisions to revisit."""
    from src.dashboard import catch_up as cu

    w = {str(e) for e in watched or []}
    start = cu._parse(since + "T00:00:00Z")
    cards = [c for c in cu.latest(feed.get("feed") or [], w) if (cu._run(c) or start) > start]
    told: set[str] = set()
    rows = []
    for c in sorted(cards, key=lambda c: (not (cu._entities(c) & w), -cu._threat(c))):
        s = str(c.get("story") or "")
        if s and s in told:
            continue
        if s:
            told.add(s)
        rows.append({"id": c["id"], "watched": bool(cu._entities(c) & w)})
    decs = list(decisions or [])
    open_n = sum(1 for d in decs if str(d.get("outcome") or "pendente") == "pendente")
    # the period's grounds changes, and every review that falls due by the meeting day
    revisit = cu._decisions(decs, since + "T00:00:00Z", date + "T23:59:59Z")
    return {"date": date, "since": since, "n_cards": len(rows), "cards": rows[:MAX_CARDS],
            "open_decisions": open_n, "decisions": revisit[:MAX_CARDS], "n_decisions": len(revisit)}


def run_job(*, tenants: list[dict[str, Any]], start: Any, save: Any, journal: Any,
            today: _dt.date, now: str) -> dict[str, int]:
    """The daily pass. ``start(tenant, date, since) -> (status_code, body)`` is the board brief's
    own start (gate included); ``save(tenant, packs)`` and ``journal(tenant, detail)`` persist."""
    from src.dashboard.tenant_config import is_individual_id

    n = {"started": 0, "refused": 0, "kept": 0, "failed": 0}
    for row in tenants:
        tenant = str(row.get("tenant_id") or "")
        if not tenant or is_individual_id(tenant) or not row.get("meetings"):
            continue
        ms = [str(m)[:10] for m in row.get("meetings") or []]
        packs = dict(row.get("meeting_packs") or {})
        changed = False
        for m in due(ms, today):
            cur = packs.get(m) or {}
            if cur.get("run_id") and cur.get("status") != "refused":
                n["kept"] += 1
                continue
            since = previous_meeting(ms, m)
            try:
                code, body = start(tenant, m, since)
            except Exception as exc:  # noqa: BLE001 - one account's failure never stops the rest
                print(f"Warning: meeting pack start failed: {type(exc).__name__}")
                n["failed"] += 1
                continue
            if code in (200, 202) and body.get("run_id"):
                packs[m] = {"run_id": body["run_id"], "status": "started", "at": now}
                n["started"] += 1
            else:
                packs[m] = {"status": "refused", "reason": str(body.get("reason") or code), "at": now}
                n["refused"] += 1
            journal(tenant, {"date": m, "since": since, **packs[m]})
            changed = True
        if changed:
            save(tenant, packs)
    return n
