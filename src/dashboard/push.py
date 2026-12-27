"""Content-free push alerts for alert-class events — #167.

Policy (applies to every officer, every tenant): **a push carries no finding content.** The
notification text is fixed ("Novo alerta no seu painel Onça" + a count); the finding is only
visible after the app opens, i.e. after auth. A tenant opt-in for headlines would be a separate,
explicit decision — not a default.

Pieces:
* ``api_handler`` — Cognito-JWT routes ``GET /api/me/push`` (public key + this device's prefs),
  ``POST /api/me/push/subscribe`` and ``/unsubscribe`` (logout removes the device's subscription),
  and two UNAUTHENTICATED service-worker routes keyed by the subscription endpoint (an unguessable
  capability URL): ``POST /api/push/pending`` returns only a count and clears it,
  ``POST /api/push/opened`` counts a tap.
* ``notifier_handler`` — hourly (07–20 BRT). For each subscription it scopes the published feed
  EXACTLY as ``/api/feed`` does for that user (tenant modules / industry groups, fail closed),
  picks the alert-class events for the subscriber's officer and opted-in types, and pushes once
  per run when there is anything new — subject to quiet hours and a daily cap (overflow rolls into
  the next push's count). 404/410 from the push service prunes the subscription; three failures in
  a row prune it too. Every send/delivered/opened is counted per day for the operator view.

Alert-class sources (all EXISTING feed fields — nothing new is derived here):
  radar       product_radar.alerts           (App Store outage / complaint spike, z ≥ 3)
  distress    distress                        (RJ / falência / distress records)
  regulatory  sector_events critical|high     (sector-wide normative acts, #177)
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
from typing import Any

from src.dashboard import person_prefs, watchlist as wl

TYPES = ("radar", "distress", "regulatory")
OFFICER_TYPES = {"cso": list(TYPES), "cpo": ["radar"], "cco": ["distress"], "cro": ["regulatory"], "risk": ["distress"]}
DEFAULT_QUIET = (21, 7)          # BRT hours [start, end)
DEFAULT_DAILY_CAP = 3
MAX_FAILS = 3
BRT = dt.timezone(dt.timedelta(hours=-3))
TARGET = "/exec#hoje-alertas"
# #256 (ADR 029): a store-app device subscribes with its Expo push token as the "endpoint"; Expo's
# push service relays to APNs/FCM. Same table, prefs, scoping, quiet hours and cap as web push.
_EXPO_EP = re.compile(r"expo:ExponentPushToken\[[A-Za-z0-9_-]{10,64}\]")
EXPO_SEND_URL = "https://exp.host/--/api/v2/push/send"
NATIVE_TITLE = "Novo alerta no seu painel Onça"


def ok_endpoint(ep: str) -> bool:
    """A web-push endpoint (https capability URL) or a store-app Expo token — nothing else."""
    return ep.startswith("https://") or bool(_EXPO_EP.fullmatch(ep))


def native_message(ep: str, count: int) -> dict[str, Any]:
    """The whole native payload. Content-free by policy: a fixed title and a COUNT, never a finding."""
    n = max(1, int(count or 0))
    return {"to": ep[len("expo:"):], "title": NATIVE_TITLE,
            "body": f"{n} {'novo alerta' if n == 1 else 'novos alertas'}",
            "data": {"target": TARGET}, "sound": "default", "priority": "high", "channelId": "alerts"}


def expo_send(ep: str, count: int, *, post: Any = None) -> int:
    """Send one native push through Expo. Maps Expo's ticket onto web-push status codes so
    ``notify`` treats both alike: DeviceNotRegistered -> 410 (prune), other errors -> 500."""
    if post is None:
        import requests

        def post(url: str, payload: Any) -> Any:
            return requests.post(url, json=payload, timeout=15,
                                 headers={"accept": "application/json", "content-type": "application/json"})
    r = post(EXPO_SEND_URL, [native_message(ep, count)])
    if not 200 <= int(getattr(r, "status_code", 500)) < 300:
        return int(getattr(r, "status_code", 500))
    try:
        ticket = (r.json().get("data") or [{}])[0]
    except Exception:
        return 500
    if ticket.get("status") == "ok":
        return 201
    return 410 if (ticket.get("details") or {}).get("error") == "DeviceNotRegistered" else 500


# ---- store ----------------------------------------------------------------------------------
def _table(table: Any | None = None) -> Any:
    if table is not None:
        return table
    import boto3

    return boto3.resource("dynamodb").Table(os.environ["ONCA_PUSH_TABLE"])


def sub_key(endpoint: str) -> str:
    return "SUB#" + hashlib.sha256(str(endpoint).encode()).hexdigest()[:40]


def _today(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(BRT)).astimezone(BRT).date().isoformat()


def _bump(stat: str, n: int = 1, *, table: Any | None = None, now: dt.datetime | None = None) -> None:
    try:
        _table(table).update_item(Key={"pk": f"STATS#{_today(now)}"},
                                  UpdateExpression="ADD #s :n", ExpressionAttributeNames={"#s": stat},
                                  ExpressionAttributeValues={":n": n})
    except Exception as exc:  # pragma: no cover - counters are best-effort
        print(f"Warning: push stat {stat} not counted: {exc}")


def stats(days: int = 28, *, table: Any | None = None) -> dict[str, Any]:
    """Operator view: per-day sent/delivered/failed/pruned/opened + live subscriptions (and the
    distinct subscribed users per tenant, #288)."""
    t = _table(table)
    rows, subs, last = [], 0, None
    users: dict[str, set] = {}   # #288: distinct subscribed users per tenant (operator view)
    kw: dict[str, Any] = {}
    while True:
        page = t.scan(**kw)
        for it in page.get("Items", []):
            pk = str(it.get("pk") or "")
            if pk.startswith("SUB#"):
                subs += 1
                users.setdefault(str(it.get("tenant") or ""), set()).add(str(it.get("user") or pk))
            elif pk.startswith("STATS#"):
                rows.append({"date": pk[6:], **{k: int(v) for k, v in it.items() if k != "pk"}})
        last = page.get("LastEvaluatedKey")
        if not last:
            break
        kw["ExclusiveStartKey"] = last
    rows.sort(key=lambda r: r["date"], reverse=True)
    return {"subscriptions": subs, "days": rows[:days],
            "users_by_tenant": {k: len(v) for k, v in users.items() if k}}


# ---- scoping (identical to /api/feed) -------------------------------------------------------
def modules_for(tenant: str | None, groups: list[str] | None, *, individual: bool = False) -> list[str]:
    """The sectors a login may read. ``individual=True`` is for the surfaces the free individual
    plan includes (alerts, weekly e-mail). MCP, OAuth and the rest leave it out, and an individual
    account then holds nothing (#419); a sector group never widens it either."""
    from src.dashboard.tenant_config import get_tenant_config, is_individual_id, licensed_modules

    if is_individual_id(tenant):
        return licensed_modules(get_tenant_config(tenant)) if individual else []
    mods: list[str] = []
    if tenant:
        mods = list((get_tenant_config(tenant) or {}).get("modules") or [])
    if not mods and groups:
        from src.synth.entity_registry import INDUSTRIES

        mods = sorted({g.strip().lower() for g in groups if g.strip().lower() in INDUSTRIES})
    return mods


def alert_events(scoped: dict[str, Any], types: list[str], *, now: dt.date | None = None,
                 window_days: int = 3, only: set[str] | None = None) -> list[tuple[str, str]]:
    """(type, event_id) for every alert-class event in an ALREADY-SCOPED feed, recent only.
    ``only`` (#302 "só meus concorrentes") keeps entity events about those ids and drops the
    sector-wide regulatory ones."""
    floor = ((now or dt.date.today()) - dt.timedelta(days=window_days)).isoformat()
    out: list[tuple[str, str]] = []
    if "radar" in types:
        for a in ((scoped.get("product_radar") or {}).get("alerts") or []):
            if str(a.get("date") or "") >= floor and a.get("id") and (only is None or a.get("entity") in only):
                out.append(("radar", str(a["id"])))
    if "distress" in types:
        for d in scoped.get("distress") or []:
            key = d.get("id") or f"{d.get('entity')}:{d.get('date')}:{d.get('event') or d.get('kind')}"
            if str(d.get("date") or "") >= floor and (only is None or d.get("entity") in only):
                out.append(("distress", str(key)))
    if "regulatory" in types and only is None:
        for e in scoped.get("sector_events") or []:
            if e.get("severity") in ("critical", "high") and str(e.get("date") or "") >= floor and e.get("id"):
                out.append(("regulatory", str(e["id"])))
    return out


def in_quiet(now: dt.datetime, quiet: tuple[int, int] = DEFAULT_QUIET) -> bool:
    h = now.astimezone(BRT).hour
    start, end = quiet
    return (start <= h or h < end) if start > end else (start <= h < end)


# ---- API --------------------------------------------------------------------------------------
def _resp(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {"statusCode": status, "headers": {"content-type": "application/json", "cache-control": "no-store"},
            "body": json.dumps(body, ensure_ascii=False)}


def _body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _public_key() -> str:
    from src.dashboard import webpush

    return base64.urlsafe_b64encode(webpush.public_key(_private_key())).rstrip(b"=").decode()


_PRIV: int | None = None


def _private_key() -> int:
    global _PRIV
    if _PRIV is None:
        import boto3

        from src.dashboard import webpush

        val = boto3.client("ssm").get_parameter(Name=os.environ["ONCA_VAPID_PARAM"],
                                                WithDecryption=True)["Parameter"]["Value"]
        _PRIV = webpush.load_private_key(val)
    return _PRIV


def _clean_prefs(p: dict[str, Any], officer: str) -> dict[str, Any]:
    types = [t for t in (p.get("types") or OFFICER_TYPES.get(officer, list(TYPES))) if t in TYPES]
    try:
        cap = max(1, min(10, int(p.get("daily_cap") or DEFAULT_DAILY_CAP)))
    except (TypeError, ValueError):
        cap = DEFAULT_DAILY_CAP
    q = p.get("quiet") or list(DEFAULT_QUIET)
    try:
        quiet = [int(q[0]) % 24, int(q[1]) % 24]
    except (TypeError, ValueError, IndexError):
        quiet = list(DEFAULT_QUIET)
    return {"types": types, "daily_cap": cap, "quiet": quiet}


def api_handler(event: dict[str, Any], context: Any, *, table: Any | None = None) -> dict[str, Any]:
    from src.dashboard.auth import identity_from_event

    path = str(event.get("rawPath") or "").rstrip("/")
    method = str(((event.get("requestContext") or {}).get("http") or {}).get("method") or "POST").upper()
    t = _table(table)
    if "/digest" in path:   # per-sector weekly digest opt-in shares this Lambda + table
        from src.dashboard import digest_optin

        return digest_optin.api_handler(event, context, table=t)
    body = _body(event)

    # --- service-worker routes (no JWT: the endpoint URL is the capability) ---
    if path.endswith("/api/push/pending") or path.endswith("/api/push/opened"):
        ep = str(body.get("endpoint") or "")
        if not ok_endpoint(ep):
            return _resp(400, {"error": "endpoint required"})
        key = {"pk": sub_key(ep)}
        if path.endswith("/opened"):
            if t.get_item(Key=key).get("Item"):
                _bump("opened", table=t)
            return _resp(200, {"ok": True})
        it = t.get_item(Key=key).get("Item")
        if not it:
            return _resp(200, {"count": 0, "target": TARGET})
        t.update_item(Key=key, UpdateExpression="SET pending = :z", ExpressionAttributeValues={":z": 0})
        return _resp(200, {"count": int(it.get("last_count") or 0), "target": TARGET})

    identity = identity_from_event(event)
    if identity is None:
        return _resp(403, {"error": "forbidden"})

    if method == "GET":
        ep = ""
        qs = event.get("queryStringParameters") or {}
        ep = str(qs.get("endpoint") or "")
        it = t.get_item(Key={"pk": sub_key(ep)}).get("Item") if ep else None
        mine = it if it and it.get("user") == identity.sub else None
        return _resp(200, {"public_key": _public_key(), "types": list(TYPES),
                           "subscribed": bool(mine), "prefs": (mine or {}).get("prefs")})

    ep = str(((body.get("subscription") or {}).get("endpoint")) or body.get("endpoint") or "")
    if not ok_endpoint(ep):
        return _resp(400, {"error": "subscription endpoint required"})
    key = {"pk": sub_key(ep)}
    if path.endswith("/unsubscribe"):
        it = t.get_item(Key=key).get("Item")
        if it and it.get("user") == identity.sub:
            t.delete_item(Key=key)
        return _resp(200, {"ok": True})
    if path.endswith("/subscribe"):
        officer = str(body.get("officer") or "cso").lower()
        if officer not in OFFICER_TYPES:
            officer = "cso"
        mods = modules_for(identity.tenant, identity.groups, individual=True)
        if not mods:
            return _resp(403, {"error": "no entitlement"})
        item = {**key, "endpoint": ep, "user": identity.sub, "tenant": identity.tenant,
                "groups": list(identity.groups or []), "officer": officer,
                "prefs": _clean_prefs(body.get("prefs") or {}, officer),
                "seen": [], "pending": 0, "fails": 0, "sent_day": "", "sent_today": 0,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "primed": False}
        prev = t.get_item(Key=key).get("Item")
        if prev and prev.get("user") == identity.sub:     # re-subscribe keeps history (no re-blast)
            item.update({k: prev[k] for k in ("seen", "primed", "sent_day", "sent_today") if k in prev})
        t.put_item(Item=item)
        return _resp(200, {"ok": True, "prefs": item["prefs"]})
    return _resp(404, {"error": "not found"})


# ---- notifier ---------------------------------------------------------------------------------
def notify(feed: dict[str, Any], subs: list[dict[str, Any]], *, now: dt.datetime, send: Any,
           save: Any, drop: Any, bump: Any, scope: Any, modules: Any,
           tenant_prefs: Any = None, person: Any = None, extra: Any = None) -> dict[str, int]:
    """One pass over every subscription. Pure orchestration — I/O is injected (tests).
    ``person(cfg, sub)`` (#419) puts that login's own preferences over the organisation's.
    ``extra(sub)`` (#447) adds that person's own events, e.g. the changed grounds of a decision
    they own; they count whatever the alert types chosen, under the same quiet hours and cap."""
    tally = {"sent": 0, "skipped_quiet": 0, "capped": 0, "pruned": 0, "failed": 0, "primed": 0}
    today = _today(now)
    for s in subs:
        prefs = s.get("prefs") or {}
        mods = modules(s.get("tenant"), s.get("groups"))
        if not mods:                                   # entitlement gone: stop pinging
            drop(s); tally["pruned"] += 1; bump("pruned")
            continue
        sc = scope(feed, mods)
        # #302: the tenant's watchlist adds its own event class and can narrow the rest
        cfg = tenant_prefs(s.get("tenant")) if tenant_prefs and s.get("tenant") else None
        if cfg and person:
            try:
                cfg = person(cfg, s.get("user"))
            except person_prefs.Unavailable:           # their choices are unknown: next hour, not a guess
                tally["failed"] += 1
                continue
        in_scope = {r.get("entity") for r in sc.get("entities") or []} | set(sc.get("entity_attrs") or {})
        watch = [e for e in (cfg or {}).get("watchlist") or [] if e in in_scope]
        ap = wl.alert_prefs_of(cfg)
        only = set(watch) if watch and ap["only_watchlist"] else None
        types = prefs.get("types") or []
        if (cfg or {}).get("individual"):              # #419: the alerts of their one board
            types = [t for t in types if t in OFFICER_TYPES[cfg["individual"]["board"]]]
        evs = alert_events(sc, types, now=now.date(), only=only)
        if watch and ap["push"]:
            evs += wl.watch_events(sc, watch, now=now.date())
        if extra:
            evs += list(extra(s) or [])
        seen = set(s.get("seen") or [])
        new = [e for e in evs if f"{e[0]}:{e[1]}" not in seen]
        s["seen"] = sorted(seen | {f"{a}:{b}" for a, b in evs})[-500:]
        if not s.get("primed"):                        # first run after subscribing: no history blast
            s["primed"] = True; save(s); tally["primed"] += 1
            continue
        s["pending"] = int(s.get("pending") or 0) + len(new)
        if not s["pending"]:
            save(s)
            continue
        if s.get("sent_day") != today:
            s["sent_day"], s["sent_today"] = today, 0
        if in_quiet(now, tuple(prefs.get("quiet") or DEFAULT_QUIET)):
            save(s); tally["skipped_quiet"] += 1
            continue
        if int(s.get("sent_today") or 0) >= int(prefs.get("daily_cap") or DEFAULT_DAILY_CAP):
            save(s); tally["capped"] += 1               # rolls into tomorrow's first push
            continue
        status = send(s["endpoint"], s["pending"])
        bump("sent")
        if status in (404, 410):
            drop(s); tally["pruned"] += 1; bump("pruned")
            print(f"push: subscription gone ({status}), pruned {s['pk']}")
            continue
        if not 200 <= status < 300:
            s["fails"] = int(s.get("fails") or 0) + 1
            tally["failed"] += 1; bump("failed")
            if s["fails"] >= MAX_FAILS:
                drop(s); tally["pruned"] += 1; bump("pruned")
                print(f"push: {s['fails']} failures in a row ({status}), pruned {s['pk']}")
            else:
                save(s)
            continue
        bump("delivered")
        s.update(fails=0, last_count=s["pending"], pending=0,
                 sent_today=int(s.get("sent_today") or 0) + 1, last_sent=now.isoformat())
        save(s); tally["sent"] += 1
    return tally


def grounds_sweep(feed: dict[str, Any], *, scope: Any, modules: Any, tenants: list[str] | None = None,
                  decisions_of: Any = None, save: Any = None, journal: Any = None) -> dict[tuple[str, str], list[str]]:
    """#447: raise the changed grounds of every account's open decisions, each account read in its
    own scope. Returns {(tenant, owner seat): [event keys]} for the push below. I/O injectable."""
    from src.synth import decision_log, entity_registry as _er, grounds

    if tenants is None:
        from src.dashboard.tenant_config import list_tenant_items

        tenants = sorted({str(i.get("tenant_id")) for i in list_tenant_items() if i.get("tenant_id")})
    dt_ = None
    if not decisions_of or not save:
        import boto3   # NOT ONCA_ENTITIES_TABLE: that name would switch on registry loading here

        dt_ = boto3.resource("dynamodb").Table(os.environ["ONCA_DECISIONS_TABLE"])
    decisions_of = decisions_of or (lambda t: decision_log.list_tenant_decisions(t, table=dt_))
    save = save or (lambda d, asm, new: decision_log.save_grounds(
        d["decision_id"], asm, (list(d.get("grounds") or []) + new)[-grounds.MAX_EVENTS:],
        expect_v=int(d.get("asm_v") or 0), table=dt_))
    journal = journal or (lambda did, e: _er._log(f"DECISION#{did}", "grounds_changed", "structured",
                                                  {k: e.get(k) for k in ("a", "key", "what", "date", "url")}))
    scoped: dict[tuple[str, ...], dict[str, Any]] = {}

    def feed_of(t: str) -> dict[str, Any] | None:
        mods = tuple(sorted(modules(t, None)))
        if not mods:
            return None
        if mods not in scoped:
            scoped[mods] = scope(feed, list(mods))
        return scoped[mods]

    return grounds.sweep(tenants, decisions_of=decisions_of, feed_of=feed_of, save=save, journal=journal)


def notifier_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    import boto3

    from src.dashboard import webpush
    from src.dashboard.feed_builder import scope_feed_to_modules

    t = _table()
    feed = json.loads(boto3.client("s3").get_object(Bucket=os.environ["ONCA_SITE_BUCKET"],
                                                    Key="feed.json")["Body"].read())
    subs, kw = [], {}
    while True:
        page = t.scan(**kw)
        subs += [it for it in page.get("Items", []) if str(it.get("pk") or "").startswith("SUB#")]
        if not page.get("LastEvaluatedKey"):
            break
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    d = _private_key()
    subject = os.environ.get("ONCA_VAPID_SUBJECT", "mailto:contato@onssa.org")
    cache: dict[tuple, list[str]] = {}
    tcache: dict[str, Any] = {}

    def tenant_prefs(tenant: Any) -> Any:
        if tenant not in tcache:
            from src.dashboard.tenant_config import get_tenant_config
            tcache[tenant] = get_tenant_config(tenant)
        return tcache[tenant]

    def modules(tenant: Any, groups: Any) -> list[str]:
        k = (tenant, tuple(groups or []))
        if k not in cache:
            cache[k] = modules_for(tenant, list(groups or []), individual=True)
        return cache[k]

    def send(ep: str, count: int = 0) -> int:
        try:
            if ep.startswith("expo:"):
                return expo_send(ep, count)
            return webpush.send(ep, d, subject=subject)
        except Exception as exc:
            print(f"push: send error {type(exc).__name__}")
            return 599

    owed: dict[tuple[str, str], list[str]] = {}
    try:   # #447 — never blocks the alerts themselves
        owed = grounds_sweep(feed, scope=scope_feed_to_modules, modules=modules)
        print(f"grounds sweep: {sum(len(v) for v in owed.values())} event(s) for {len(owed)} seat(s)")
    except Exception as exc:  # noqa: BLE001
        print(f"grounds sweep failed: {type(exc).__name__}: {str(exc)[:200]}")

    def extra(s: dict[str, Any]) -> list[tuple[str, str]]:
        return [("grounds", k) for k in owed.get((str(s.get("tenant") or ""), str(s.get("user") or "")), [])]

    tally = notify(feed, subs, now=dt.datetime.now(BRT), send=send,
                   save=lambda s: t.put_item(Item=s), drop=lambda s: t.delete_item(Key={"pk": s["pk"]}),
                   bump=lambda k: _bump(k, table=t), scope=scope_feed_to_modules, modules=modules,
                   tenant_prefs=tenant_prefs, person=person_prefs.effective, extra=extra)
    print(f"push notifier: {tally} over {len(subs)} subscription(s)")
    return tally
