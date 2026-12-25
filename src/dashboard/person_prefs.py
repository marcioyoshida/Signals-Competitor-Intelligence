"""Per-PERSON watchlist, score weights and alert preferences (#419, ADR 033).

Until #419 these lived on the tenant row (#302), so two people of one company shared one list. A
row here belongs to one login in one account: key ``sub`` + ``tenant_id``. The same person who
later joins a company gets a second, separate row there.

Resolution, per field: the person's own value if they ever saved one, else the organisation's
default (the tenant row, which only an operator writes now), else nothing. An individual account
has no organisation default to inherit.

Nobody but the person reads a row: ``/api/feed`` and ``set_watchlist`` use the VERIFIED sub, the
notifier and the weekly e-mail use the sub on that person's own subscription. Account deletion
removes every row of the sub (``account.purge_person_prefs``).

Without ``ONCA_PERSON_PREFS_TABLE`` nothing changes: the tenant-level values apply.
"""
from __future__ import annotations

import os
from typing import Any

FIELDS = ("watchlist", "score_weights", "alert_prefs")
ENV = "ONCA_PERSON_PREFS_TABLE"


class Unavailable(Exception):
    """The row could not be read. Callers must not treat this as "no preferences saved"."""


def _table(table: Any | None = None) -> Any | None:
    if table is not None:
        return table
    name = os.environ.get(ENV)
    if not name:
        return None
    import boto3

    return boto3.resource("dynamodb").Table(name)


def configured() -> bool:
    return bool(os.environ.get(ENV))


def _plain(item: dict[str, Any] | None) -> dict[str, Any]:
    item = item or {}
    out: dict[str, Any] = {}
    if "watchlist" in item:
        out["watchlist"] = [str(e) for e in item["watchlist"] or []]
    if "score_weights" in item:
        out["score_weights"] = {str(k): float(v) for k, v in (item["score_weights"] or {}).items()}
    if "alert_prefs" in item:
        out["alert_prefs"] = {str(k): bool(v) for k, v in (item["alert_prefs"] or {}).items()}
    return out


def get(sub: str | None, tenant_id: str | None, *, table: Any | None = None) -> dict[str, Any]:
    """Only the fields this person saved. Raises :class:`Unavailable` when the read fails."""
    t = _table(table)
    if t is None or not sub or not tenant_id:
        return {}
    try:
        return _plain(t.get_item(Key={"sub": str(sub), "tenant_id": str(tenant_id)}).get("Item"))
    except Exception as exc:
        raise Unavailable(type(exc).__name__) from None


def put(sub: str, tenant_id: str, *, watchlist: list[str] | None = None,
        score_weights: dict[str, float] | None = None, alert_prefs: dict[str, bool] | None = None,
        table: Any | None = None) -> dict[str, Any]:
    """Write ONLY the fields given (already validated by ``watchlist.clean_*``)."""
    from decimal import Decimal

    from src.dashboard.tenant_config import _now

    if not sub or not tenant_id:
        raise ValueError("a person's preferences need a login and an account")
    sets, vals = ["updated_at = :t"], {":t": _now().isoformat(timespec="seconds")}
    if watchlist is not None:
        sets.append("watchlist = :w"); vals[":w"] = list(watchlist)
    if score_weights is not None:
        sets.append("score_weights = :s")
        vals[":s"] = {k: Decimal(str(v)) for k, v in score_weights.items()}
    if alert_prefs is not None:
        sets.append("alert_prefs = :a"); vals[":a"] = dict(alert_prefs)
    r = _table(table).update_item(Key={"sub": str(sub), "tenant_id": str(tenant_id)},
                                  UpdateExpression="SET " + ", ".join(sets),
                                  ExpressionAttributeValues=vals, ReturnValues="ALL_NEW")
    return _plain(r.get("Attributes"))


def merge(cfg: dict[str, Any] | None, own: dict[str, Any] | None) -> dict[str, Any] | None:
    """The config with the person's own preferences over the organisation's defaults. The plan's
    competitor limit is applied here, so a list saved under a larger plan never exceeds it."""
    from src.dashboard.tenant_config import watch_limit

    if cfg is None:
        return None
    out = {**cfg, **{k: v for k, v in (own or {}).items() if k in FIELDS}}
    out["watchlist"] = list(out.get("watchlist") or [])[:watch_limit(cfg)]
    return out


def effective(cfg: dict[str, Any] | None, sub: str | None, *, table: Any | None = None) -> dict[str, Any] | None:
    """``merge`` over a fresh read. Raises :class:`Unavailable` when the read fails."""
    return merge(cfg, get(sub, (cfg or {}).get("tenant_id"), table=table))


def purge(sub: str, *, table: Any | None = None) -> int:
    """Delete every row of this person (account deletion)."""
    t = _table(table)
    if t is None or not sub:
        return 0
    from boto3.dynamodb.conditions import Key

    n, kw = 0, {"KeyConditionExpression": Key("sub").eq(str(sub))}
    while True:
        page = t.query(**kw)
        for it in page.get("Items") or []:
            if it.get("sub") == sub:
                t.delete_item(Key={"sub": it["sub"], "tenant_id": it["tenant_id"]})
                n += 1
        if not page.get("LastEvaluatedKey"):
            return n
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
