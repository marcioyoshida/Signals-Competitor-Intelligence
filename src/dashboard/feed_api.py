"""Per-tenant scoped feed (`GET /api/feed`, issue #48 / ADR 016 SaaS tier).

Server-authoritative: the client never receives the full feed. A verified Cognito
identity → tenant → licensed ``modules`` (onca-tenant-config) → the feed is scoped to
those modules (plus any in-scope conglomerate's group lines, ADR 017) before it leaves
the server. This is the multi-tenant mechanism: one endpoint behind the JWT authorizer,
scoped per identity through the shared CloudFront — no per-tenant distributions.

The same projection backs both tier-1 planes: SaaS serves it from this shared endpoint;
an AWS Marketplace tenant runs the identical Lambda in its own account. Fail closed —
no identity, or a provisioned-but-empty tenant, gets nothing.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
from typing import Any

# Lambda caps a response at 6 MB; an all-modules tenant's scoped feed passed it (live
# 2026-11-03: feed.json 7.2 MB -> 413 RequestEntityTooLarge -> "feed indisponível (HTTP 500)").
# Gzip whenever the client takes it, and always above this size (JSON shrinks ~10x).
GZIP_ALWAYS_ABOVE = 1_000_000


def _resp(status: int, body: Any) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body, ensure_ascii=False, default=str),
    }


def _compress(out: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    body = out["body"].encode("utf-8")
    h = {str(k).lower(): v for k, v in ((event or {}).get("headers") or {}).items()}
    if "gzip" not in str(h.get("accept-encoding") or "") and len(body) <= GZIP_ALWAYS_ABOVE:
        return out
    out["body"] = base64.b64encode(gzip.compress(body, compresslevel=6)).decode("ascii")
    out["isBase64Encoded"] = True
    out["headers"]["content-encoding"] = "gzip"
    out["headers"]["vary"] = "accept-encoding"
    return out


def emit_size_metric(raw_bytes: int, response_bytes: int) -> None:
    """ADR 030 size watch: CloudWatch embedded-metric line (no API call, no IAM). The alarm
    fires at 4 MB of response payload, well before Lambda's 6 MB cap."""
    print(json.dumps({"_aws": {"Timestamp": int(__import__("time").time() * 1000), "CloudWatchMetrics": [{
        "Namespace": "Onca", "Dimensions": [["Service"]],
        "Metrics": [{"Name": "FeedResponseBytes", "Unit": "Bytes"},
                    {"Name": "FeedResponseRawBytes", "Unit": "Bytes"}]}]},
        "Service": "FeedApi", "FeedResponseBytes": response_bytes, "FeedResponseRawBytes": raw_bytes}))


def _etag(s3_etag: str, tenant: Any, tier: Any, modules: list[str], billing: Any, upgrade: Any,
          prefs: Any = None) -> str:
    """#285: a revisit re-downloaded the whole scoped feed (617 KB gzip for a sovereign admin) on
    every open of the PWA, though feed.json changes ~3x/day. The ETag covers everything the
    response depends on: the published object and the caller's entitlement."""
    import hashlib

    basis = json.dumps([s3_etag, tenant, tier, sorted(modules), billing, upgrade, prefs],
                       sort_keys=True, ensure_ascii=False, default=str)
    return '"' + hashlib.sha256(basis.encode()).hexdigest()[:32] + '"'


def _if_none_match(event: dict[str, Any]) -> set[str]:
    """The ETags the client holds, weak-compared (RFC 9110 §13.1.2): CloudFront's gzip turns our
    strong ETag into W/"…" on the way out, so the browser sends the weak form back."""
    h = {str(k).lower(): v for k, v in ((event or {}).get("headers") or {}).items()}
    raw = str(h.get("if-none-match") or "")
    return {t.strip().removeprefix("W/") for t in raw.split(",") if t.strip()}


def _tenant_decisions(tenant: str | None) -> list[dict[str, Any]] | None:
    """#424: the caller's own decisions, so its board shows what it decided. None = the read
    failed: the board is still served, without them, and is not cached."""
    table = os.environ.get("ONCA_DECISIONS_TABLE")
    if not table or not tenant:
        return []
    from src.synth.decision_log import list_tenant_decisions

    try:
        return list_tenant_decisions(tenant, table_name=table)
    except Exception as exc:
        print(f"feed_api: decisions unavailable: {type(exc).__name__}")
        return None


def upgrade_info() -> dict[str, Any]:
    """#187: may the dashboard send buyers to the storefront yet? OFF until Signals-Storefront
    #6/#7/#8 ship: before that a checkout can't attach to the tenant, and the customer would pay
    and get nothing. Flipping it is one env var (ONCA_UPGRADE_LIVE) on this Lambda."""
    from src.dashboard.tenant_config import combos_payload

    live = os.environ.get("ONCA_UPGRADE_LIVE", "false").lower() in ("1", "true", "yes")
    return {"live": live,
            "storefront": os.environ.get("ONCA_STOREFRONT_URL", "https://signals-llc.store"),
            # curated combos (ADR 024 amendment 2026-10-02) — the page reads them from here
            "combos": combos_payload()}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    from src.dashboard.auth import identity_from_event, industry_groups

    identity = identity_from_event(event)
    # This endpoint is tenant-only (no legacy operator fallback): a verified identity
    # is required, and it must be entitled to at least one module — either a
    # provisioned tenant (below), or a plain industry Cognito group (no tenant_config
    # row needed; see auth.industry_groups).
    if identity is None:
        return _resp(403, {"error": "forbidden"})

    from src.dashboard import person_prefs
    from src.dashboard.tenant_config import get_tenant_config, is_individual_id, watch_limit

    tenant_id = identity.tenant
    tier = None
    modules: list[str] = []
    billing = None
    cfg: dict[str, Any] | None = None
    if tenant_id:
        cfg = get_tenant_config(tenant_id)
        modules = list((cfg or {}).get("modules") or [])
        tier = (cfg or {}).get("tier")
        billing = (cfg or {}).get("billing")  # #187: trial / paid / lapsed (storefront tenants)
    # #419: one person, one sector, one board. A sector group never widens it, and nothing is for
    # sale to an individual, in the app or by a link from it.
    personal = is_individual_id(tenant_id)
    individual = (cfg or {}).get("individual")
    upgrade = {"live": False, "combos": {}} if personal else upgrade_info()
    if individual:
        modules = [individual["module"]]
    if not modules and not personal:
        groups = industry_groups(identity)
        if groups:
            modules, tenant_id, tier = groups, None, "group"
    if not modules:  # fail closed — unprovisioned / no entitlement ⇒ nothing
        return _resp(403, {"error": "no entitlement", "tenant": identity.tenant, "billing": billing,
                           "upgrade": upgrade})

    bucket = os.environ.get("ONCA_SITE_BUCKET")
    if not bucket:
        return _resp(500, {"error": "not configured"})
    try:
        import boto3

        from src.dashboard.feed_builder import (scope_feed_for_entry_tenant, scope_feed_for_individual,
                                                scope_feed_to_modules)

        s3 = boto3.client("s3")
        # #397 M4: the early-warning panel is attached HERE, per allowlisted tenant, and never
        # enters the shared feed.json (which public and operator copies are derived from).
        from src.dashboard import early_warning_panel as ewp
        # A Cognito-group user (no tenant row) qualifies only through its own tenant CLAIM being on
        # the explicit allowlist (the owner's `operator` login, 2026-12-06).
        ew_on = ewp.enabled_for(tenant_id, tier) or (
            tier == "group" and ewp.enabled_for(identity.tenant, "group-claim"))
        ew_bucket = os.environ.get("ONCA_DIGESTS_BUCKET") if ew_on else None
        ew_tag = ""
        if ew_bucket:
            try:
                ew_tag = s3.head_object(Bucket=ew_bucket, Key=ewp.LATEST_KEY).get("ETag", "")
            except Exception as exc:  # no scores yet: the board simply has no panel
                print(f"feed_api: early-warning scores unavailable: {type(exc).__name__}")
                ew_bucket = None
        # #424: the officer suite is SaaS only. The tenant is the VERIFIED claim, the same value
        # record_decision files under (a Cognito-group user has one without a tenant row).
        decisions = _tenant_decisions(identity.tenant) if tier != "entry" else []
        baseline = (cfg or {}).get("tdr_baseline_hours")
        # #419: this PERSON's watchlist, weights and alert choices. A failed read serves the
        # board without them and, like a failed decisions read, is not cached.
        prefs_ok = True
        try:
            cfg = person_prefs.effective(cfg, identity.sub)
        except person_prefs.Unavailable as exc:
            print(f"feed_api: preferences unavailable: {exc}")
            cfg, prefs_ok = person_prefs.merge(cfg, None), False
        etag = _etag(s3.head_object(Bucket=bucket, Key="feed.json").get("ETag", "") + ew_tag,
                     tenant_id, tier, modules, billing, upgrade,
                     [(cfg or {}).get(k) for k in ("watchlist", "score_weights", "alert_prefs")]
                     + [individual, person_prefs.configured(), baseline, [[d.get(k) for k in ("decision_id", "verdict", "outcome", "board_adopted")]
                                   for d in decisions or []]])
        cache = {"cache-control": "private, no-cache", "etag": etag}
        if decisions is None or not prefs_ok:
            cache = {}
        elif etag in _if_none_match(event):
            return {"statusCode": 304, "headers": cache, "body": ""}
        raw = s3.get_object(Bucket=bucket, Key="feed.json")["Body"].read()
        # ADR 016/024: an Entry tenant (paid Entry or its trial — effective tier "entry"; an
        # active SaaS sub lifts it to "saas" in tenant_config.effective_entitlement) gets the
        # Entry slice at Entry depth, never the full SaaS projection of its module.
        if individual:
            scoped = scope_feed_for_individual(json.loads(raw), individual["module"],
                                               individual["board"], decisions=decisions)
        elif tier == "entry":
            scoped = scope_feed_for_entry_tenant(json.loads(raw), modules)
        else:
            scoped = scope_feed_to_modules(json.loads(raw), modules, decisions=decisions,
                                           tdr_baseline_hours=baseline)
        # #302/#419: the person's own watchlist / weights, applied inside its scope (never widens it)
        from src.dashboard.watchlist import apply_to_feed
        apply_to_feed(scoped, cfg)
        if ew_bucket:
            try:   # never let the panel take the whole board down
                ewp.attach(scoped, json.loads(s3.get_object(Bucket=ew_bucket, Key=ewp.LATEST_KEY)["Body"].read()))
            except Exception as exc:
                print(f"feed_api: early-warning panel skipped: {type(exc).__name__}")
        scoped["tenant"] = tenant_id
        scoped["tier"] = tier
        scoped["billing"] = billing
        scoped["individual"] = individual
        scoped["watchlist_max"] = watch_limit(cfg)
        scoped["watchlist_personal"] = person_prefs.configured()
        if not prefs_ok:   # the page must not offer to save over a list it could not show
            scoped["prefs_unavailable"] = True
        scoped["upgrade"] = upgrade
        out = _resp(200, scoped)
        out["headers"].update(cache)
        raw_len = len(out["body"].encode("utf-8"))
        out = _compress(out, event)
        emit_size_metric(raw_len, len(out["body"]))
        return out
    except Exception as exc:  # pragma: no cover - read-only, best-effort
        print(f"feed_api error: {exc}")
        return _resp(500, {"error": "feed unavailable"})
