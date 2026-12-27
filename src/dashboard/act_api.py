"""Write-capable Agent API — `POST /api/act` (ADR 020, Phase 1).

The read half of the Agent API (`/api/ask`, ADR 010) answers questions; this is the
**write** half — a thin, authorized, *audited* orchestration layer over the safe
mutation primitives we already trust. Phase 1 proves the **write contract** with NO
officers yet (those are Phase 2): a typed, allow-listed action catalog, a tier-authz
gate, per-request idempotency, a propose-vs-apply classifier, and an append-only
journal entry for every call.

Design (ADR 020 §1):
  * **Authorization** — fronted by CloudFront like the other operator endpoints (basic-
    auth edge + shared origin secret; the Function URL itself is AuthType AWS_IAM,
    reachable only via CloudFront's SigV4-signed OAC origin request). Writes
    require an *elevated* capability and are **fail-closed**. The origin-secret operator
    (no JWT) is the elevated legacy actor — consistent with `review_action`/`run_trigger`;
    a JWT identity must carry an elevated Cognito **group** claim (`operator`/`admin`).
    **Never `tier`** (ADR 016 addendum Decision 2, 2026-09-23): `tier` is a pricing/
    entitlement axis (which modules/signal depth a tenant licenses) — a paying
    `sovereign`-tier tenant on shared SaaS infra is a customer, not an operator, and
    must not get registry-mutation rights just for buying the deepest license. A group
    is a role grant; only a group can carry that meaning correctly.
  * **Typed catalog** — an intent can only be one of a fixed allowlist (`_CATALOG`); an
    arbitrary-mutation surface never exists by construction. Each entry declares its
    execution class (`apply` | `propose`) and a validated handler.
  * **Two execution classes** — `apply` is reversible/idempotent/low-blast (trigger a run,
    resolve an already-queued proposal, roll a field back). `propose` writes a review-queue
    proposal for anything high-stakes; a human/elevated operator promotes it.
  * **Idempotency** — one `idempotency_key` per request; a replay returns the stored result.
  * **Audit** — every call is journaled to `OncaCurationLog` (ADR 018) with actor, args,
    and outcome (`applied` | `proposed` | `blocked` | `noop`).
  * **No fabrication** — Phase 1 dispatch is deterministic (no LLM); args are typed/validated.
"""
from __future__ import annotations

import base64
import json
import os
import re
from typing import Any, Callable

from src.dashboard import auth, officers, roles
from src.synth import entity_registry

# Cognito GROUPS that carry the elevated write capability — a role grant, not a
# purchase. ADR 016 addendum Decision 2 (2026-09-23): this used to also accept
# `tier in {"operator", "sovereign"}`, which meant any tenant provisioned at the
# `sovereign` PRICING tier got operator/registry-mutation rights on shared SaaS
# infra just by being a paying customer — a real, live entitlement-model bug
# (confirmed: no Cognito group named "operator"/"admin" existed at all before
# this fix; the seeded QA admin persona's elevated access came ENTIRELY from
# its `tier` claim). `tier` is never consulted here now.
_ELEVATED_GROUPS = {"operator", "admin"}

APPLY = "apply"
PROPOSE = "propose"

# The synthetic entity id under which non-entity actions (a pipeline run) are journaled,
# so every act lands in the same append-only audit substrate.
_ACT_SUBJECT = "__act__"


def _resp(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def _body(event: dict[str, Any]) -> dict[str, Any] | None:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        try:
            raw = base64.b64decode(raw).decode("utf-8")
        except Exception:
            return None
    try:
        v = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return v if isinstance(v, dict) else None


def _authorize(event: dict[str, Any]) -> tuple[str, bool]:
    """Return (actor, elevated). The origin-secret operator (no JWT) is elevated by
    design — the same trust the other operator endpoints assume. A JWT identity is
    elevated only if it carries an elevated Cognito GROUP claim — never `tier`
    (ADR 016 addendum Decision 2): `tier` is what a tenant licenses, not a role."""
    identity = auth.identity_from_event(event)
    if identity is None:
        return "operator", True  # origin-secret already verified in the handler
    elevated = bool(_ELEVATED_GROUPS.intersection(identity.groups))
    return (identity.sub or "unknown"), elevated


# ---- idempotency (registry table, pk=ACT#<key>) ------------------------------------
def _act_key(idempotency_key: str) -> dict[str, str]:
    return {"pk": f"ACT#{idempotency_key}"}


def _get_act(idempotency_key: str, table: Any | None = None) -> dict[str, Any] | None:
    """Return the stored {status, result} for a prior request, or None. The result is
    kept as a JSON string so DynamoDB never coerces numbers to Decimal (which would
    break json.dumps on replay)."""
    try:
        item = entity_registry._table(table).get_item(Key=_act_key(idempotency_key)).get("Item")
    except Exception:
        return None
    if not item:
        return None
    try:
        return {"status": int(item.get("status") or 200),
                "result": json.loads(item.get("result_json") or "{}")}
    except (ValueError, TypeError):
        return None


def _put_act(idempotency_key: str, status: int, result: dict[str, Any],
             table: Any | None = None) -> None:
    try:
        entity_registry._table(table).put_item(
            Item={**_act_key(idempotency_key), "type": "act", "status": int(status),
                  "result_json": json.dumps(result, ensure_ascii=False),
                  "created_at": entity_registry._now_iso()}
        )
    except Exception as exc:  # pragma: no cover - best-effort, never blocks the response
        # The key is `<sub>:<client key>` — never log it (#252: server logs carry no user ids).
        print(f"Warning: act idempotency store failed: {type(exc).__name__}")


def _journal(subject: str, intent: str, actor: str, detail: dict[str, Any]) -> None:
    """Append the act to OncaCurationLog (ADR 018). Best-effort — never blocks."""
    entity_registry._log(subject or _ACT_SUBJECT, f"act:{intent}", actor, detail)


# ---- action handlers ---------------------------------------------------------------
# Each returns (outcome, http_status, detail). outcome ∈ applied|proposed|blocked|noop.

def _act_trigger_run(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: schedule ONE debounced pipeline run at the top of the next hour."""
    pipeline_arn = os.environ.get("ONCA_PIPELINE_ARN")
    role_arn = os.environ.get("ONCA_SCHEDULER_ROLE_ARN")
    name = os.environ.get("ONCA_SCHEDULE_NAME", "onca-adhoc-run")
    if not pipeline_arn or not role_arn:
        return "blocked", 500, {"error": "trigger not configured"}
    from src.dashboard import run_trigger

    at = run_trigger.next_top_of_hour()
    params = {
        "Name": name,
        "ScheduleExpression": f"at({at})",
        "ScheduleExpressionTimezone": "America/Sao_Paulo",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": {"Arn": pipeline_arn, "RoleArn": role_arn, "Input": "{}"},
        "ActionAfterCompletion": "DELETE",
        "State": "ENABLED",
        "Description": "Onca ad-hoc pipeline run (act, debounced, self-deleting).",
    }
    import boto3

    sch = boto3.client("scheduler")
    try:
        sch.create_schedule(**params)
        created = True
    except sch.exceptions.ConflictException:
        sch.update_schedule(**params)
        created = False
    return "applied", 200, {"at": at, "created": created, "debounced": not created}


def _act_resolve_review(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: promote (approve) or reject an already-queued review proposal. The
    proposal was queued by a discovery/coverage path; this is the elevated decision."""
    review_id = str(args.get("review_id") or "").strip()
    decision = args.get("decision")
    if not review_id or decision not in ("approved", "rejected"):
        return "blocked", 400, {"error": "review_id and decision (approved|rejected) required"}
    extra: dict[str, Any] = {}
    inds = args.get("industries")
    if isinstance(inds, list):
        extra["industries"] = [str(i) for i in inds if str(i).strip()]
    item = entity_registry.resolve_review(review_id, decision, payload=extra or None)
    if item is None:
        return "noop", 409, {"detail": "missing or already decided", "review_id": review_id}
    return "applied", 200, {"review_id": review_id, "decision": decision,
                            "kind": item.get("kind")}


def _act_rollback_field(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: restore a rollback-supported field (industries|parent) to its value just
    before a timestamp — reversible by construction (a curated write over the journal)."""
    entity_id = str(args.get("entity_id") or "").strip()
    field = str(args.get("field") or "").strip()
    before_ts = str(args.get("before_ts") or "").strip()
    if not entity_id or not field or not before_ts:
        return "blocked", 400, {"error": "entity_id, field and before_ts required"}
    try:
        ok = entity_registry.rollback_field(entity_id, field, before_ts)
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    if not ok:
        return "noop", 409, {"detail": "no prior value to restore", "entity_id": entity_id}
    return "applied", 200, {"entity_id": entity_id, "field": field, "before_ts": before_ts}


def _act_revert_entity(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: roll back every rollback-supported field an entity changed at/after a
    timestamp — undo a bad run in one shot."""
    entity_id = str(args.get("entity_id") or "").strip()
    since_ts = str(args.get("since_ts") or "").strip()
    if not entity_id or not since_ts:
        return "blocked", 400, {"error": "entity_id and since_ts required"}
    reverted = entity_registry.revert_entity_since(entity_id, since_ts)
    if not reverted:
        return "noop", 409, {"detail": "nothing to revert", "entity_id": entity_id}
    return "applied", 200, {"entity_id": entity_id, "reverted": reverted}


def _act_propose_registry_change(
    args: dict[str, Any], actor: str
) -> tuple[str, int, dict[str, Any]]:
    """propose: the SAFE way to request a high-stakes registry change — it never mutates
    the registry, it queues a review-queue proposal for a human/elevated tier to promote.
    This is the target an officer (Phase 2) emits for an industry/parent change."""
    entity_id = str(args.get("entity_id") or "").strip()
    field = str(args.get("field") or "").strip()
    if not entity_id or field not in ("industries", "parent"):
        return "blocked", 400, {"error": "entity_id and field (industries|parent) required"}
    value = args.get("value")
    reason = str(args.get("reason") or "act: proposed registry change").strip()
    rid = entity_registry.propose_review(
        kind="act_registry",
        key=f"{entity_id}:{field}",
        entity_id=entity_id,
        proposed=json.dumps(value, ensure_ascii=False) if value is not None else None,
        reason=reason,
        hint=f"field={field} by={actor}",
        confidence="curated",
        payload={"entity_id": entity_id, "field": field, "value": value, "actor": actor},
    )
    if rid is None:
        return "noop", 409, {"detail": "already proposed", "entity_id": entity_id, "field": field}
    return "proposed", 202, {"review_id": rid, "entity_id": entity_id, "field": field}


# ---- Phase 2 officer actions (each backed by an existing safe primitive) -----------
def _act_open_watch(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: open a durable watch on an entity/segment/instrument (Strategic/Regulator).
    Additive, reversible (a WATCH# item), low-blast — the auto-apply safe class."""
    target = str(args.get("target") or "").strip()
    if not target:
        return "blocked", 400, {"error": "target required"}
    kind = str(args.get("kind") or "watch").strip()
    note = str(args.get("note") or "").strip()
    pk = f"WATCH#{kind}#{entity_registry.normalize_alias(target)}"
    try:
        entity_registry._table().put_item(Item={
            "pk": pk, "type": "watch", "target": target, "kind": kind, "note": note,
            "by": actor, "created_at": entity_registry._now_iso(),
        })
    except Exception as exc:  # pragma: no cover - store best-effort
        return "blocked", 500, {"error": f"watch store failed: {exc}"}
    return "applied", 200, {"watch": pk, "target": target, "kind": kind}


def _act_run_integrity_audit(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (read-only): run the integrity detectors over the live feed + registry and
    return the finding counts (Compliance). No mutation — a diagnostic."""
    from src.synth import integrity

    bucket = os.environ.get("ONCA_SITE_BUCKET")
    feed: dict[str, Any] = {}
    if bucket:
        try:
            import boto3

            obj = boto3.client("s3").get_object(Bucket=bucket, Key="feed.json")
            feed = json.loads(obj["Body"].read())
        except Exception as exc:  # pragma: no cover - feed best-effort
            print(f"Warning: integrity audit could not load feed.json: {exc}")
    report = integrity.audit(feed, entity_registry.list_entities())
    top = [f for f in report.get("findings", []) if f.get("severity") == "high"][:10]
    return "applied", 200, {"total": report.get("total"), "counts": report.get("counts"),
                            "high": top}


def _act_flag_entity(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """propose: flag a sanction/distress/integrity hit on an entity for human review
    (Compliance). Queues a review — never mutates the entity."""
    entity_id = str(args.get("entity_id") or "").strip()
    reason = str(args.get("reason") or "").strip()
    if not entity_id or not reason:
        return "blocked", 400, {"error": "entity_id and reason required"}
    rid = entity_registry.propose_review(
        kind="compliance_flag", key=entity_id, entity_id=entity_id,
        reason=reason, hint=f"flag by={actor}", confidence="curated",
        payload={"entity_id": entity_id, "reason": reason, "actor": actor,
                 "risk": args.get("risk")},
    )
    if rid is None:
        return "noop", 409, {"detail": "already flagged", "entity_id": entity_id}
    return "proposed", 202, {"review_id": rid, "entity_id": entity_id}


def _act_curate_belief(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """propose: propose a competitive-belief bullet for review (Strategic). Never writes
    the belief store directly — the ADR-004 vetting path promotes it."""
    entity_id = str(args.get("entity_id") or "").strip()
    bullet = str(args.get("bullet") or "").strip()
    axis = str(args.get("axis") or "strength").strip()
    if not entity_id or not bullet:
        return "blocked", 400, {"error": "entity_id and bullet required"}
    rid = entity_registry.propose_review(
        kind="belief_bullet", key=f"{entity_id}:{axis}:{bullet[:40]}", entity_id=entity_id,
        proposed=bullet, reason=f"tese ({axis})", hint=f"axis={axis} by={actor}",
        confidence="fuzzy",
        payload={"entity_id": entity_id, "axis": axis, "bullet": bullet, "actor": actor},
    )
    if rid is None:
        return "noop", 409, {"detail": "already proposed", "entity_id": entity_id}
    return "proposed", 202, {"review_id": rid, "entity_id": entity_id, "axis": axis}


def _act_propose_vertical(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """propose: propose a new industry/vertical for review (Product, ADR-019). Queues a
    review — provisioning a vertical stays a curated decision."""
    name = str(args.get("name") or "").strip()
    rationale = str(args.get("rationale") or "").strip()
    if not name:
        return "blocked", 400, {"error": "name required"}
    rid = entity_registry.propose_review(
        kind="vertical_proposal", key=entity_registry.normalize_alias(name),
        proposed=name, reason=rationale or "nova vertical", hint=f"by={actor}",
        confidence="fuzzy", payload={"name": name, "rationale": rationale, "actor": actor},
    )
    if rid is None:
        return "noop", 409, {"detail": "already proposed", "name": name}
    return "proposed", 202, {"review_id": rid, "name": name}


# ---- ADR 021 §D Step 1: decision capture (append-only, auto-apply) -----------------
def _act_record_decision(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: capture an executive decision on an officer recommendation (append-only). The
    reward-signal label for the ADR-021 metrics + KB flywheel. Low-blast (a new DECISION# item)."""
    from src.synth import decision_log

    try:
        item = decision_log.record_decision(
            officer=str(args.get("officer") or "").strip(),
            recommendation=str(args.get("recommendation") or "").strip(),
            verdict=str(args.get("verdict") or "").strip(),
            actor=actor,
            industry=(args.get("industry") or None),
            action_ref=(args.get("action_ref") or None),
            evidence_id=(args.get("evidence_id") or None),
            context_id=(args.get("context_id") or None),
            rationale=(args.get("rationale") or None),
            started_at=(args.get("started_at") or None),
            tenant=(args.get("tenant") or None),
            device=_device(args.get("device")),
            actor_role=args.get("_role"),
        )
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    except decision_log.AlreadyDecided as exc:   # #424: one decision per item and client
        return "blocked", 409, {"error": "este item já tem uma decisão registrada",
                                "already_decided": True,
                                "decision_id": exc.existing.get("decision_id"),
                                "verdict": exc.existing.get("verdict")}
    out = {"decision_id": item["decision_id"], "verdict": item["verdict"],
           "officer": item.get("officer"), "industry": item.get("industry")}
    if args.get("assumptions"):     # #447: premises with the decision; a bad one never undoes it
        _o, code, res = _set_premises(item["decision_id"], args["assumptions"], args, actor)
        out["assumptions" if code == 200 else "assumptions_error"] = (
            res.get("assumptions") if code == 200 else res.get("error"))
    return "applied", 200, out


def _act_set_outcome(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: stamp the realized outcome on a captured decision (the §E/§F label)."""
    from src.synth import decision_log

    did = str(args.get("decision_id") or "").strip()
    if not did:
        return "blocked", 400, {"error": "decision_id required"}
    try:
        item = decision_log.set_outcome(did, str(args.get("outcome") or "").strip(),
                                        actor=actor, note=args.get("note"),
                                        actor_role=args.get("_role"))
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    if item is None:
        return "noop", 404, {"detail": "decision not found", "decision_id": did}
    # NB: not "outcome" — that key is the top-level result verb (applied|noop|…).
    return "applied", 200, {"decision_id": did, "decision_outcome": item["outcome"]}


def _act_set_board_adoption(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: flag a decision as escalated to / adopted by the board — the §E Board-Adoption
    ETS component."""
    from src.synth import decision_log

    did = str(args.get("decision_id") or "").strip()
    if not did:
        return "blocked", 400, {"error": "decision_id required"}
    adopted = bool(args.get("adopted", True))
    item = decision_log.set_board_adoption(did, adopted, actor=actor, actor_role=args.get("_role"))
    if item is None:
        return "noop", 404, {"detail": "decision not found", "decision_id": did}
    return "applied", 200, {"decision_id": did, "board_adopted": item["board_adopted"]}


def _act_append_reference(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: the §H CORS-beacon target — append a consulted first-party source link to a
    decision's evidence trail (feeds the decision's KB precedent). Best-effort, no PII."""
    from src.synth import decision_log

    did = str(args.get("decision_id") or "").strip()
    url = str(args.get("url") or "").strip()
    if not did or not url:
        return "blocked", 400, {"error": "decision_id and url required"}
    ok = decision_log.append_reference(did, url, officer=args.get("officer"))
    if not ok:
        return "noop", 404, {"detail": "decision not found or duplicate url", "decision_id": did}
    return "applied", 200, {"decision_id": did, "url": url}


def _act_record_engagement(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (telemetry): capture an executive attention event — a headline expand/open (§E
    Engagement). Append-only, NOT journaled (high-frequency). Best-effort."""
    from src.synth import engagement_log

    try:
        item = engagement_log.record_engagement(
            kind=str(args.get("kind") or "headline"), actor=actor,
            officer=args.get("officer"), sector=args.get("sector"),
            card_id=args.get("card_id"), entity=args.get("entity"),
            action=args.get("action"), key=args.get("key"), threat_score=args.get("threat_score"),
            industries=args.get("industries") if isinstance(args.get("industries"), list) else None,
            topics=args.get("topics") if isinstance(args.get("topics"), list) else None,
            tenant=(args.get("tenant") or None), device=_device(args.get("device")),
            standalone=(bool(args["standalone"]) if "standalone" in args else None))
    except ValueError as exc:   # #287: an interaction off the KINDS list
        return "blocked", 400, {"error": str(exc)}
    except Exception as exc:  # pragma: no cover - telemetry best-effort
        return "noop", 200, {"detail": f"engagement skipped: {exc}"}
    return "applied", 200, {"engagement_id": item["engagement_id"], "kind": item["kind"],
                            "action": item["action"]}


def _act_set_tdr_baseline(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: record the §E **TDR baseline** (DEC-2) — the typical pre-Onça decision latency, in
    hours. A REAL number measured with the client, never assumed. Operator only: with ``tenant_id``
    it is that client's baseline (#424), without it the operator board's own."""
    from src.synth import decision_log

    tenant_id = str(args.get("tenant_id") or "").strip()
    if tenant_id:
        from src.dashboard.tenant_config import set_tenant_tdr_baseline

        try:
            hours = set_tenant_tdr_baseline(tenant_id, args.get("hours"))
        except ValueError as exc:
            return "blocked", 400, {"error": str(exc)}
        except KeyError:
            return "noop", 404, {"detail": "unknown tenant", "tenant_id": tenant_id}
        return "applied", 200, {"baseline_hours": hours, "tenant_id": tenant_id}
    try:
        item = decision_log.set_tdr_baseline(args.get("hours"), actor=actor)
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    return "applied", 200, {"baseline_hours": item["baseline_hours"], "set_at": item["set_at"]}


# ---- #159 CPO Product Radar subjects (curation admin) -------------------------------
# The radar's subjects live on their entity as `product_radar` (entity_registry.
# set_product_radar). These intents let the curation admin manage them without a Python
# call. Every write is a CURATED write (source="curated", the curator precedence class,
# same as rollback_field) and set_product_radar journals it under the calling actor.
_APPLE_ID_RE = re.compile(r"^\d{5,12}$")
_YT_CHANNEL_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


class _as_actor:
    """Attribute the registry's own journal row (entity_registry._log reads the ambient
    ONCA_CURATION_ACTOR, as registry_api sets it) to the /api/act caller, then restore."""

    def __init__(self, actor: str) -> None:
        self.actor, self.prev = actor, None

    def __enter__(self) -> None:
        self.prev = os.environ.get("ONCA_CURATION_ACTOR")
        os.environ["ONCA_CURATION_ACTOR"] = str(self.actor)

    def __exit__(self, *exc: Any) -> None:
        if self.prev is None:
            os.environ.pop("ONCA_CURATION_ACTOR", None)
        else:
            os.environ["ONCA_CURATION_ACTOR"] = self.prev


def _as_list(v: Any, *, sep: str = ",") -> list[Any]:
    """A list arg, or a comma/newline-separated string (the admin form's text inputs)."""
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [x for x in v if x is not None and str(x).strip() != ""]
    return [p.strip() for p in str(v).replace("\n", sep).split(sep) if p.strip()]


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("false", "0", "no", "off", "")


def _norm_apps(v: Any, current: list[Any], label: str) -> list[dict[str, str]]:
    """Apple app ids → [{id, name}]. The radar formats `name` for every app, so an id added
    by id alone keeps its existing name, else takes the subject label. Raises ValueError."""
    known = {str(a.get("id")): a for a in current if isinstance(a, dict)}
    out: list[dict[str, str]] = []
    for x in _as_list(v):
        d = x if isinstance(x, dict) else {"id": x}
        aid = str(d.get("id") or "").strip().lower().removeprefix("id")
        if not _APPLE_ID_RE.match(aid):
            raise ValueError(f"invalid Apple app id: {d.get('id')!r}")
        if aid in {a["id"] for a in out}:
            continue
        name = str(d.get("name") or (known.get(aid) or {}).get("name") or label)
        out.append({"id": aid, "name": name})
    return out


def _norm_channels(v: Any, current: list[Any], label: str) -> list[dict[str, str]]:
    """YouTube channel ids (UC…) → [{id, handle, title}], keeping a known channel's
    handle/title. Raises ValueError on a malformed id."""
    known = {str(c.get("id")): c for c in current if isinstance(c, dict)}
    out: list[dict[str, str]] = []
    for x in _as_list(v):
        d = x if isinstance(x, dict) else {"id": x}
        cid = str(d.get("id") or "").strip()
        if not _YT_CHANNEL_RE.match(cid):
            raise ValueError(f"invalid YouTube channel id (UC + 22 chars): {cid!r}")
        if cid in {c["id"] for c in out}:
            continue
        k = known.get(cid) or {}
        out.append({"id": cid, "handle": str(d.get("handle") or k.get("handle") or ""),
                    "title": str(d.get("title") or k.get("title") or label)})
    return out


def _radar_entity(args: dict[str, Any]) -> tuple[str, dict[str, Any] | None, tuple | None]:
    """(entity_id, entity, error-tuple). The error tuple is a ready handler return."""
    eid = str(args.get("entity_id") or "").strip()
    if not eid:
        return eid, None, ("blocked", 400, {"error": "entity_id required"})
    ent = entity_registry.get_entity(eid)
    if not ent:
        return eid, None, ("blocked", 404, {"error": "entity not found", "entity_id": eid})
    return eid, ent, None


def _act_set_product_radar(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: upsert an entity's radar subject config. A field absent from args keeps its
    stored value (so a partial edit never drops e.g. related_entities or a paused state);
    a field present replaces it. Rejected (400) with no app and no channel."""
    eid, ent, err = _radar_entity(args)
    if err:
        return err
    cur = dict(ent.get("product_radar") or {})
    name = str(args.get("name") or "").strip() or cur.get("name") or ent.get("display_name") or eid
    cfg: dict[str, Any] = {"name": name}
    try:
        for k in ("search_query", "namesake_risk"):
            cfg[k] = str(args[k]).strip() if k in args and args[k] is not None else cur.get(k) or ""
        cfg["aliases"] = ([str(a) for a in _as_list(args["aliases"])] if "aliases" in args
                          else list(cur.get("aliases") or []))
        cfg["apple_app_ids"] = (_norm_apps(args["apple_app_ids"], list(cur.get("apple_app_ids") or []), name)
                                if "apple_app_ids" in args else list(cur.get("apple_app_ids") or []))
        cfg["youtube_channels"] = (_norm_channels(args["youtube_channels"],
                                                  list(cur.get("youtube_channels") or []), name)
                                   if "youtube_channels" in args else list(cur.get("youtube_channels") or []))
        cfg["related_entities"] = ([str(r) for r in _as_list(args["related_entities"])]
                                   if "related_entities" in args else list(cur.get("related_entities") or []))
        cfg["active"] = _truthy(args["active"]) if "active" in args else bool(cur.get("active", True))
        with _as_actor(actor):
            changed = entity_registry.set_product_radar(eid, cfg, source="curated")
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc), "entity_id": eid}
    detail = {"entity_id": eid, "created": not cur, "active": cfg["active"],
              "apps": len(cfg["apple_app_ids"]), "channels": len(cfg["youtube_channels"])}
    return ("applied", 200, detail) if changed else ("noop", 200, {**detail, "detail": "unchanged"})


def _set_radar_active(args: dict[str, Any], actor: str, active: bool) -> tuple[str, int, dict[str, Any]]:
    eid, ent, err = _radar_entity(args)
    if err:
        return err
    cur = dict(ent.get("product_radar") or {})
    if not cur:
        return "noop", 404, {"error": "no product_radar config", "entity_id": eid}
    if bool(cur.get("active", True)) == active:
        return "noop", 200, {"entity_id": eid, "active": active, "detail": "unchanged"}
    with _as_actor(actor):
        entity_registry.set_product_radar(eid, {**cur, "active": active}, source="curated")
    return "applied", 200, {"entity_id": eid, "active": active}


def _act_pause_product_radar(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: stop the radar watching a subject — the config is KEPT (active=False)."""
    return _set_radar_active(args, actor, False)


def _act_resume_product_radar(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: re-activate a paused subject with its stored config."""
    return _set_radar_active(args, actor, True)


def _act_remove_product_radar(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply: clear an entity's radar config (the entity itself is untouched). Reversible
    through the journal, which records what was set."""
    eid, ent, err = _radar_entity(args)
    if err:
        return err
    if not ent.get("product_radar"):
        return "noop", 200, {"entity_id": eid, "detail": "no product_radar config"}
    with _as_actor(actor):
        entity_registry.set_product_radar(eid, None, source="curated")
    return "applied", 200, {"entity_id": eid, "removed": True}


def _act_list_product_radar(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (read-only): every radar subject, active AND paused — the admin's list."""
    subs = entity_registry.list_product_radar_configs()
    return "applied", 200, {"subjects": subs, "count": len(subs)}


# Intents whose calls are NOT written to the OncaCurationLog audit journal (high-frequency
# telemetry, or a pure read — not a state mutation).
_DEVICES = frozenset({"phone", "tablet", "desktop"})


def _device(v: Any) -> str | None:
    """#165: a device CLASS only — anything else (a raw UA, a model string) is dropped."""
    d = str(v or "").strip().lower()
    return d if d in _DEVICES else None


def _act_revoke_user_sessions(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (#164 remote sign-out): Cognito global sign-out for one user — every refresh token
    is revoked, so the user's installed app lands on the login gate at its next launch (its
    ``/api/session/refresh`` gets 401 and the client wipes its per-user caches)."""
    import boto3

    username = str(args.get("username") or args.get("email") or "").strip()
    pool = os.environ.get("ONCA_USER_POOL_ID") or ""
    if not username or not pool:
        return "blocked", 400, {"error": "username (or email) required"}
    try:
        boto3.client("cognito-idp").admin_user_global_sign_out(UserPoolId=pool, Username=username)
    except Exception as exc:
        name = type(exc).__name__
        if "UserNotFound" in name or "UserNotFound" in str(exc):
            return "noop", 404, {"detail": "user not found"}
        return "blocked", 502, {"error": f"sign-out failed: {name}"}
    return "applied", 200, {"revoked": True}


# ---- client reports from the Ask chat (src/dashboard/feedback.py) --------------------------------
def _act_report_feedback(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service): a client's defect/suggestion from the chat → the private triage store.
    The text is NEVER journaled or logged (_NO_JOURNAL): the curation log and CloudWatch outlive
    the report's 90-day retention."""
    from src.dashboard import feedback

    r = feedback.record_report(kind=args.get("kind"), text=args.get("text"), sub=actor,
                               tenant=args.get("tenant"), turn=args.get("turn"),
                               context=args.get("context"))
    if not r["ok"]:
        status = 429 if r["reason"] == "daily-limit" else 400
        return "blocked", status, {"reason": r["reason"], **({"limit": r["limit"]} if "limit" in r else {})}
    feedback.notify_owner(str(args.get("kind") or "").lower())
    return "applied", 200, {"report_id": r["report_id"]}


def _act_list_feedback(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (operator): the /v2/admin "Relatos" triage list."""
    from src.dashboard import feedback

    rows = feedback.list_reports(status=(str(args.get("status") or "").strip() or None))
    return "applied", 200, {"reports": rows, "n": len(rows)}


def _act_set_feedback_status(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (operator): triage one report — novo | ticket (+ ticket_url) | descartado."""
    from src.dashboard import feedback

    rid, status = str(args.get("report_id") or ""), str(args.get("status") or "")
    if not feedback.set_status(rid, status, ticket_url=args.get("ticket_url")):
        return "noop", 404, {"detail": "report not found or invalid status", "report_id": rid}
    return "applied", 200, {"report_id": rid, "status": status}


# ---- #251 self-service account deletion (src/dashboard/account.py) ----------------------------
def _act_delete_account(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service): delete the CALLER's own account. ``args`` is built by lambda_handler
    from the verified token only (sub, username, email, tenant) plus the typed confirmation word —
    a client-supplied target never reaches here."""
    from src.dashboard import account

    if str(args.get("confirm") or "").strip().upper() != account.CONFIRM_WORD:
        return "blocked", 400, {"reason": "confirm", "error": f"digite {account.CONFIRM_WORD} para confirmar"}
    try:
        counts = account.delete_account(sub=str(args.get("_sub") or ""), username=args.get("_username"),
                                        email=args.get("_email"), tenant=args.get("tenant"))
    except account.Blocked as exc:
        return "blocked", exc.status, {"reason": exc.reason, "error": exc.message}
    except Exception as exc:   # every step is idempotent: the user can simply try again
        print(f"Warning: delete_account failed: {type(exc).__name__}")
        return "blocked", 502, {"reason": "failed",
                                "error": "Não foi possível concluir a exclusão agora; tente de novo em instantes."}
    return ("applied" if counts["user_deleted"] else "noop"), 200, {"deleted": counts}


# ---- #249 invite codes (src/dashboard/invites.py) ---------------------------------------------
def _act_issue_invite(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (operator): a single-use, expiring code that links ONE federated login to a tenant —
    for an invited officer whose Apple relay address can't match the corporate e-mail map. The
    code is returned once and never stored, journaled or kept as an idempotency replay."""
    from src.dashboard import invites

    try:
        inv = invites.issue(str(args.get("tenant_id") or ""), args.get("tier") or None, issued_by=actor,
                            days=args.get("days"), label=args.get("label"))
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    return "applied", 200, {"invite": inv}


# ---- #419 individual account → company account ------------------------------------------------
_JOIN_ERRORS = {
    "invalid": (400, "Código inválido ou expirado. Confira com quem enviou o convite."),
    "rate-limited": (429, "Muitas tentativas. Espere um pouco e tente de novo."),
    "already-linked": (409, "Esta conta já mudou. Saia e entre de novo."),
    "not-individual": (409, "Só uma conta individual pode passar para a conta de uma empresa."),
}


def _act_join_company(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service): move the CALLER's login from their individual account to the company
    whose invitation they hold. ``args`` is built by lambda_handler from the verified token plus
    the code and the choice. What to do with their decisions has no default: without an explicit
    true or false nothing happens and the code stays unused."""
    from src.dashboard import invites

    if not isinstance(args.get("carry"), bool):
        return "blocked", 400, {"reason": "choice", "error": "escolha se quer levar as suas decisões"}
    r = invites.join_company(args.get("invite"), sub=str(args.get("_sub") or ""), email=args.get("_email"),
                             ip=args.get("_ip"), current=str(args.get("tenant") or ""),
                             carry=args["carry"])
    if not r["ok"]:
        status, msg = _JOIN_ERRORS.get(r["reason"], _JOIN_ERRORS["invalid"])
        return "blocked", status, {"reason": r["reason"], "error": msg}
    return "applied", 200, {"joined": {k: v for k, v in r.items() if k != "ok"}}


# ---- #302 per-tenant watchlist / score weights / alert prefs (ADR 001 §3) ----------------------
def _act_set_watchlist(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service): set the caller's OWN tenant's watchlist, score weights and/or alert
    prefs. Omitted fields stay as they are. A signed-in caller's tenant is the verified claim the
    handler put in ``args["tenant"]``; only the origin-secret operator (no identity, so no such
    key) may name ``tenant_id``. Every id must sit inside the tenant's licensed modules.

    #419: a signed-in caller writes their OWN list (``person_prefs``, keyed by the verified
    ``_sub``); a colleague never sees it. The operator writes the organisation's default."""
    from src.dashboard import person_prefs, tenant_config, watchlist as wl

    tenant = args.get("tenant") if "tenant" in args else args.get("tenant_id")
    tenant = str(tenant or "").strip()
    if not tenant:
        return "blocked", 403, {"error": "a watchlist belongs to an organisation account"}
    cfg = tenant_config.get_tenant_config(tenant)
    modules = tenant_config.licensed_modules(cfg)
    if not modules:
        return "blocked", 403, {"error": "no entitlement"}
    sub = str(args.get("_sub") or "") if person_prefs.configured() else ""
    if tenant_config.is_individual_id(tenant) and not sub:
        return "blocked", 503, {"error": "não foi possível salvar agora"}
    if sub:
        try:
            cfg = person_prefs.effective(cfg, sub)
        except person_prefs.Unavailable:
            return "blocked", 503, {"error": "não foi possível ler as suas preferências agora"}
    if not any(k in args for k in ("entity_ids", "score_weights", "alert_prefs")):
        return "noop", 200, {"watchlist": cfg.get("watchlist") or [],
                             "score_weights": cfg.get("score_weights") or {},
                             "alert_prefs": wl.alert_prefs_of(cfg)}
    try:
        ids = (wl.clean_watchlist(args["entity_ids"], tenant_config.watch_limit(cfg))
               if "entity_ids" in args else None)
        weights = wl.clean_score_weights(args["score_weights"]) if "score_weights" in args else None
        alerts = wl.clean_alert_prefs(args["alert_prefs"]) if "alert_prefs" in args else None
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    if ids:
        outside = [e for e in ids
                   if not wl.entitled(e, modules, lambda x: entity_registry.get_entity(x))]
        if outside:
            return "blocked", 400, {"error": "outside the licensed sectors", "entity_ids": outside}
    if sub:
        person_prefs.put(sub, tenant, watchlist=ids, score_weights=weights, alert_prefs=alerts)
        saved = person_prefs.effective(cfg, sub) or {}
        return "applied", 200, {"watchlist": saved.get("watchlist") or [],
                                "score_weights": saved.get("score_weights") or {},
                                "alert_prefs": wl.alert_prefs_of(saved)}
    try:
        saved = tenant_config.set_tenant_prefs(tenant, watchlist=ids, score_weights=weights,
                                               alert_prefs=alerts)
    except KeyError:
        return "blocked", 403, {"error": "no entitlement"}
    return "applied", 200, {**saved, "alert_prefs": wl.alert_prefs_of(saved)}


# ---- #347 BYOK: the tenant's own model key (src/synth/model_keys.py) ---------------------------
def _model_scope(args: dict[str, Any]) -> tuple[str, bool, dict[str, Any] | None]:
    """(tenant, may_manage, cfg). A signed-in caller's tenant is the verified claim the handler put
    in ``args["tenant"]``; they may manage the key only if their e-mail is on the tenant's
    ``model_admins`` list (or they're an elevated operator). Only the origin-secret operator (no
    identity) may name ``tenant_id``."""
    from src.dashboard import tenant_config

    identified = "tenant" in args
    tenant = str((args.get("tenant") if identified else args.get("tenant_id")) or "").strip()
    cfg = tenant_config.get_tenant_config(tenant) if tenant else None
    manage = bool(args.get("_elevated")) or tenant_config.is_model_admin(cfg, args.get("_email"))
    return tenant, manage, cfg


def _model_gate(args: dict[str, Any], *, manage: bool
                ) -> tuple[str, tuple[str, int, dict[str, Any]] | None]:
    from src.synth import model_keys

    tenant, may_manage, cfg = _model_scope(args)
    if not tenant or not cfg:
        return "", ("blocked", 403, {"error": "o modelo próprio pertence a uma conta de organização"})
    if not model_keys.configured():
        return "", ("blocked", 503, {"error": "conectar um modelo próprio não está habilitado aqui"})
    if manage and not may_manage:
        return "", ("blocked", 403, {"reason": "not-model-admin",
                                     "error": "só um administrador do modelo da sua organização "
                                              "pode conectar, testar ou remover a chave"})
    return tenant, None


def _act_model_status(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service, read-only): the organisation's own-model connection (never the key),
    the allowed models, the acknowledgement text and whether the caller may manage it. A model
    admin also gets what their own Bedrock role must trust (#350): Onça's broker principal and
    the tenant's external id (created on first view, then fixed)."""
    import os

    from src.dashboard import tenant_config
    from src.synth import client_model as cm, model_keys

    tenant, blocked = _model_gate(args, manage=False)
    if blocked:
        return blocked
    _t, manage, _c = _model_scope(args)
    conn = model_keys.connection(tenant)
    out: dict[str, Any] = {
        "connection": conn.public() if conn else None, "can_manage": manage,
        "models": [{"model": k, "label": v["label"], "provider": v["provider"],
                    "measured": bool(v.get("profile"))}      # #352
                   for k, v in cm.MODELS.items()],
        "default_model": cm.DEFAULT_MODEL, "acknowledgement": model_keys.ACKNOWLEDGEMENT,
        "acknowledgements": model_keys.ACKNOWLEDGEMENTS}
    broker = os.environ.get(cm.BROKER_ROLE_ENV, "")
    if manage and broker:
        try:
            out["bedrock"] = {"principal": broker,
                              "external_id": tenant_config.ensure_model_external_id(tenant),
                              "regions": list(cm.BEDROCK_REGIONS),
                              "template_url": "/docs/onca-bedrock-role.yaml"}
        except Exception as exc:  # noqa: BLE001 - the status still renders without it
            print(f"Warning: external id unavailable: {type(exc).__name__}")
    return "noop", 200, out


def _act_connect_model(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (model admin): connect or replace the organisation's own model key. The key is
    verified with a real call before it is sealed and stored, and is never returned."""
    from src.synth import client_model as cm, model_keys

    from src.dashboard import tenant_config

    tenant, blocked = _model_gate(args, manage=True)
    if blocked:
        return blocked
    model = str(args.get("model") or cm.DEFAULT_MODEL)
    try:
        if cm.MODELS.get(model, {}).get("provider") == cm.BEDROCK_ROLE:     # #350
            conn = model_keys.connect_role(
                tenant, role_arn=str(args.get("role_arn") or ""),
                region=str(args.get("region") or ""), model=model, actor=actor,
                external_id=tenant_config.ensure_model_external_id(tenant),
                acknowledged=_truthy(args.get("acknowledged")))
        else:
            conn = model_keys.connect(tenant, api_key=str(args.get("api_key") or ""),
                                      model=model, actor=actor,
                                      acknowledged=_truthy(args.get("acknowledged")))
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    except cm.ModelError as exc:
        return "blocked", 400, {"reason": exc.code, "error": cm.MESSAGES.get(exc.code, "")}
    except Exception as exc:  # noqa: BLE001 - KMS/DynamoDB: the type only, never the args
        print(f"Warning: connect_model store failed: {type(exc).__name__}")
        return "blocked", 503, {"reason": cm.UNAVAILABLE, "error": "não foi possível guardar a "
                                "chave agora; tente de novo em instantes"}
    return "applied", 200, {"connection": conn.public()}


def _act_test_model(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (model admin): one minimal real call on the stored key; stamps the result."""
    from src.synth import client_model as cm, model_keys

    tenant, blocked = _model_gate(args, manage=True)
    if blocked:
        return blocked
    try:
        target = model_keys.load_target(tenant)
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: model-key store failed: {type(exc).__name__}")
        return "blocked", 503, {"reason": cm.UNAVAILABLE, "error": cm.MESSAGES[cm.UNAVAILABLE]}
    if target is None:
        return "noop", 404, {"error": "nenhum modelo próprio conectado"}
    try:
        cm.verify(target)
    except cm.ModelError as exc:
        if exc.code != cm.UNAVAILABLE:      # a transient outage says nothing about the key
            model_keys.record_check(tenant, error=exc.code)
        conn = model_keys.connection(tenant)
        return "applied", 200, {"ok": False, "reason": exc.code, "error": cm.MESSAGES.get(exc.code, ""),
                                "connection": conn.public() if conn else None}
    model_keys.record_check(tenant)
    conn = model_keys.connection(tenant)
    return "applied", 200, {"ok": True, "connection": conn.public() if conn else None}


def _act_disconnect_model(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (model admin): remove the organisation's own model key; answers go back to Onça's
    hosted model on the next question."""
    from src.synth import model_keys

    tenant, blocked = _model_gate(args, manage=True)
    if blocked:
        return blocked
    return ("applied" if model_keys.disconnect(tenant) else "noop"), 200, {"connection": None}


def _act_set_model_admins(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (operator): who in a tenant may manage its own model key (``emails``, replaces)."""
    from src.dashboard import tenant_config

    tenant = str(args.get("tenant_id") or "").strip()
    try:
        admins = tenant_config.set_model_admins(tenant, _as_list(args.get("emails")))
    except KeyError:
        return "blocked", 404, {"error": "unknown tenant"}
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    return "applied", 200, {"tenant_id": tenant, "model_admins": admins}


# ---- #426 board roles inside a company account (src/dashboard/roles.py) -----------------------
_ROLE_REFUSAL = {
    "record": "só a secretaria ou um administrador registra decisões, adoção e resultado nesta conta",
    "manage": "só um administrador da conta muda papéis e passa cadeiras",
    "off": "os papéis ainda não estão ativos nesta conta; o primeiro administrador é definido "
           "pela equipe Onça",
}


def _role_gate(intent: str, identity: Any, event: dict[str, Any],
               args: dict[str, Any]) -> dict[str, Any] | None:
    """Enforce the caller's role (None = allowed). Sets ``_role`` (and ``_sub``/``_email`` for the
    team intents) on ``args``. Individual accounts have no roles: their person decides alone."""
    from src.dashboard import tenant_config

    tenant = str(identity.tenant or "")
    if tenant_config.is_individual_id(tenant) or not tenant:
        if intent in _TEAM_INTENTS and intent != "team_status":
            return _resp(403, {"reason": "individual-plan",
                               "error": "papéis são das contas de organização"})
        return None
    try:
        cfg = tenant_config.get_tenant_config(tenant)
        role = roles.role_of(cfg, tenant, identity.sub)
    except Exception as exc:  # noqa: BLE001 - fail closed: no role read, no record
        print(f"Warning: role lookup failed: {type(exc).__name__}")
        return _resp(503, {"reason": "roles-unavailable",
                           "error": "não foi possível verificar seu papel agora; tente de novo"})
    if intent in _TEAM_INTENTS:
        verified = str((auth._claims(event) or {}).get("email_verified")).lower() == "true"
        args["_sub"], args["_email"] = identity.sub, (identity.email if verified else None)
        args["_cfg"] = cfg
    if intent in roles.MANAGE and role is None:
        return _resp(409, {"reason": "roles-off", "error": _ROLE_REFUSAL["off"]})
    if intent != "team_status" and not roles.may(role, intent):   # the status is everyone's read
        return _resp(403, {"reason": "role", "role": role,
                           "error": _ROLE_REFUSAL["manage" if intent in roles.MANAGE else "record"]})
    args["_role"] = role
    return None


def _team_tenant(args: dict[str, Any]) -> str:
    return str(args.get("tenant") or "").strip()


def _act_team_status(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service, read-only): the caller's role in their company account; for an
    administrador, the people with their roles. Notes the caller as a member of the account."""
    from src.dashboard import tenant_config

    tenant = _team_tenant(args)
    if not tenant or tenant_config.is_individual_id(tenant):
        return "noop", 200, {"applies": False}
    cfg = args.pop("_cfg", None)
    sub = str(args.get("_sub") or "")
    try:
        roles.touch(tenant, sub, args.get("_email"))
    except Exception as exc:  # noqa: BLE001 - the status still answers
        print(f"Warning: member touch failed: {type(exc).__name__}")
    role = roles.role_of(cfg, tenant, sub)
    out: dict[str, Any] = {"applies": True, "roles_on": roles.enforced(cfg), "role": role,
                           "role_label": roles.LABELS.get(role or "", None),
                           "may_record": roles.may(role, "record_decision"),
                           "may_manage": role == roles.ADMIN, "you": roles.member_id(tenant, sub),
                           "roles": [{"id": r, "label": roles.LABELS[r]} for r in roles.ROLES]}
    if role == roles.ADMIN:
        ms = roles.list_members(tenant)
        out["members"] = sorted((roles.public(m, tenant=tenant, viewer=sub, admin=True) for m in ms),
                                key=lambda m: (not m["you"], m["role"] != roles.ADMIN,
                                               str(m.get("contact") or m["code"])))
    return "noop", 200, out


def _act_set_member_role(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (administrador): set one member's role (``member_id``, ``role``)."""
    args.pop("_cfg", None)
    try:
        res = roles.set_role(_team_tenant(args), str(args.get("member_id") or ""),
                             str(args.get("role") or ""), by_sub=str(args.get("_sub") or ""))
    except roles.Refused as exc:
        return "blocked", exc.status, {"reason": exc.reason, "error": exc.message}
    return ("applied" if res["changed"] else "noop"), 200, res


def _act_hand_over_seat(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (administrador, never for their own seat): move a member's open decisions and
    watched companies to another member (``from_member``, ``to_member``)."""
    from src.dashboard import tenant_config

    cfg = args.pop("_cfg", None)
    try:
        res = roles.hand_over(_team_tenant(args), str(args.get("from_member") or ""),
                              str(args.get("to_member") or ""), by_sub=str(args.get("_sub") or ""),
                              watch_limit=tenant_config.watch_limit(cfg))
    except roles.Refused as exc:
        return "blocked", exc.status, {"reason": exc.reason, "error": exc.message}
    return "applied", 200, res


def _act_set_tenant_admin(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (operator): make the member with ``email`` the company account's administrador and
    switch board roles on (``tenant_id``). The person must have opened Onça there once."""
    from src.dashboard import tenant_config

    tenant = str(args.get("tenant_id") or "").strip()
    if not tenant or tenant_config.is_individual_id(tenant):
        return "blocked", 400, {"error": "uma conta de organização"}
    if tenant_config.get_tenant_config(tenant) is None:
        return "blocked", 404, {"error": "unknown tenant"}
    try:
        res = roles.set_first_admin(tenant, str(args.get("email") or ""))
    except roles.Refused as exc:
        return "blocked", exc.status, {"reason": exc.reason, "error": exc.message}
    return "applied", 200, {"tenant_id": tenant, **res}


# ---- #447 assumption watch: the premises a decision rests on, and their changed grounds ------
_FEED_CACHE: dict[str, Any] = {}


def _account_feed(tenant: str) -> dict[str, Any]:
    """The published feed scoped to the account's licence exactly as its alerts are (cached per
    ETag in this container). A premise may only name something inside it."""
    import boto3

    from src.dashboard.feed_builder import scope_feed_to_modules
    from src.dashboard.push import modules_for

    bucket = os.environ["ONCA_SITE_BUCKET"]
    s3 = boto3.client("s3")
    tag = s3.head_object(Bucket=bucket, Key="feed.json").get("ETag", "")
    if _FEED_CACHE.get("tag") != tag:
        _FEED_CACHE.clear()
        _FEED_CACHE.update(tag=tag, feed=json.loads(s3.get_object(Bucket=bucket, Key="feed.json")["Body"].read()))
    mods = modules_for(tenant, None, individual=True)
    key = "scope:" + ",".join(sorted(mods))
    if key not in _FEED_CACHE:
        _FEED_CACHE[key] = scope_feed_to_modules(_FEED_CACHE["feed"], mods) if mods else {}
    return _FEED_CACHE[key]


def _act_assumption_options(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (read): what a premise may watch in the caller's account — companies, rules, indicators."""
    from src.synth import grounds

    tenant = str(args.get("tenant") or "").strip()
    if not tenant:
        return "blocked", 403, {"error": "só para contas"}
    try:
        return "noop", 200, {"options": grounds.options(_account_feed(tenant))}
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: assumption options failed: {type(exc).__name__}")
        return "blocked", 503, {"error": "não foi possível carregar as opções agora"}


def _set_premises(did: str, raw: Any, args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    from src.synth import decision_log, grounds

    d = decision_log.get_decision(did)
    if not d:
        return "blocked", 404, {"error": "decisão não encontrada"}
    if str(d.get("outcome") or "pendente") != "pendente":
        return "blocked", 409, {"reason": "closed", "error": "a decisão já tem resultado; as premissas ficam como estão"}
    tenant = str(args.get("tenant") or d.get("tenant") or "").strip()
    try:
        feed = _account_feed(tenant) if tenant else {}
        clean = grounds.clean(raw, feed, previous=d.get("assumptions") or [], role=args.get("_role"))
    except grounds.Invalid as exc:
        return "blocked", 400, {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - no feed, no baseline: refuse rather than guess
        print(f"Warning: premises feed unavailable: {type(exc).__name__}")
        return "blocked", 503, {"error": "não foi possível verificar as premissas agora; tente de novo"}
    try:
        v = decision_log.set_assumptions(did, clean, actor=actor, role=args.get("_role"),
                                         expect_v=int(d.get("asm_v") or 0))
    except Exception as exc:  # noqa: BLE001
        if "ConditionalCheckFailed" in type(exc).__name__ or "ConditionalCheckFailed" in str(exc):
            return "blocked", 409, {"reason": "changed", "error": "a decisão mudou; recarregue e tente de novo"}
        raise
    return "applied", 200, {"decision_id": did, "assumptions": grounds.public({"assumptions": clean})["assumptions"],
                            "version": v}


def _act_set_assumptions(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (secretaria/administrador once roles are on): replace an open decision's premises
    (``decision_id``, ``assumptions: [{text, watch: {kind, id}}]``). Each new premise gets the
    baseline of what exists today; a kept one keeps its own."""
    did = str(args.get("decision_id") or "").strip()
    if not did:
        return "blocked", 400, {"error": "decision_id required"}
    return _set_premises(did, args.get("assumptions"), args, actor)


def _act_review_grounds(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (secretaria/administrador once roles are on): mark the changed grounds as reviewed."""
    from src.synth import decision_log

    did = str(args.get("decision_id") or "").strip()
    try:
        at = decision_log.review_grounds(did, actor=actor, role=args.get("_role"))
    except Exception as exc:  # noqa: BLE001
        if "ConditionalCheckFailed" in type(exc).__name__ or "ConditionalCheckFailed" in str(exc):
            return "blocked", 409, {"error": "nada a revisar nesta decisão"}
        raise
    return "applied", 200, {"decision_id": did, "grounds_reviewed_at": at}


# ---- #437 "Desde a sua última visita": per person, both plans, no AI call --------------------
def _act_catch_up(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (read, signed-in only): what is new for the caller since their last visit, and the
    account's open decisions whose grounds moved. Records this visit (same baseline within 30 min)."""
    from src.dashboard import catch_up, person_prefs, tenant_config
    from src.synth import decision_log

    tenant, sub = str(args.get("tenant") or "").strip(), str(args.pop("_sub", "") or "")
    if not tenant or not sub:
        return "blocked", 403, {"error": "só para quem entrou na própria conta"}
    try:
        cfg = tenant_config.get_tenant_config(tenant) or {}
        if person_prefs.configured():
            cfg = person_prefs.effective(cfg, sub) or cfg
        feed = _account_feed(tenant)
    except Exception as exc:  # noqa: BLE001 - no feed or prefs: say so, never a wrong "nothing new"
        print(f"Warning: catch-up inputs unavailable: {type(exc).__name__}")
        return "blocked", 503, {"error": "não foi possível montar o resumo agora"}
    watched = {str(e) for e in cfg.get("watchlist") or []}
    try:
        since, base = catch_up.visit(tenant, sub, catch_up.snapshot(feed.get("feed") or [], watched),
                                     individual=tenant_config.is_individual_id(tenant))
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: catch-up visit unavailable: {type(exc).__name__}")
        return "blocked", 503, {"error": "não foi possível ler sua última visita agora"}
    try:
        decs = decision_log.list_tenant_decisions(tenant, table=entity_registry._table())
    except Exception as exc:  # noqa: BLE001 - the cards still answer; the page says decisions failed
        print(f"Warning: catch-up decisions unavailable: {type(exc).__name__}")
        decs = None
    out = catch_up.digest(feed, since=since, base=base, watched=watched, decisions=decs or [])
    if decs is None:
        out["decisions_error"] = True
    return "noop", 200, out


# ---- #437 meeting-timed pack: meeting dates per company account, a brief before each ---------
def _meeting_row(tenant: str) -> dict[str, Any]:
    from src.dashboard import tenant_config

    return tenant_config._table(None).get_item(Key={"tenant_id": tenant}).get("Item") or {}


def _act_meeting_status(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (read): the account's meeting dates and each one's pack; with ``date``, also the part
    of that meeting's pack read from the feed and the decisions (no model call)."""
    import datetime as _dt

    from src.dashboard import meetings, tenant_config
    from src.synth import decision_log

    tenant = str(args.get("tenant") or "").strip()
    if not tenant or tenant_config.is_individual_id(tenant):
        return "blocked", 403, {"reason": "individual-plan", "error": "as reuniões são das contas de organização"}
    try:
        row = _meeting_row(tenant)
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: meeting status unavailable: {type(exc).__name__}")
        return "blocked", 503, {"error": "não foi possível ler as reuniões agora"}
    today = _dt.datetime.now(_dt.timezone.utc).date()
    out = meetings.status(row, today)
    date = str(args.get("date") or "").strip()[:10]
    if date:
        known = {m["date"]: m for m in out["upcoming"] + out["past"]}
        if date not in known:
            return "blocked", 404, {"error": "reunião não encontrada"}
        try:
            feed = _account_feed(tenant)
            decs = decision_log.list_tenant_decisions(tenant, table=entity_registry._table())
        except Exception as exc:  # noqa: BLE001
            print(f"Warning: meeting pack inputs unavailable: {type(exc).__name__}")
            return "blocked", 503, {"error": "não foi possível montar a pauta agora"}
        out["meeting"] = {**known[date], **meetings.digest(
            feed, since=known[date]["since"], date=date,
            watched=[str(e) for e in row.get("watchlist") or []], decisions=decs)}
    return "noop", 200, out


def _act_set_meetings(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (secretaria/administrador once roles are on): replace the upcoming meeting dates
    (``dates: ["YYYY-MM-DD", ...]``). Past meetings stay as history."""
    import datetime as _dt

    from src.dashboard import meetings, tenant_config

    tenant = str(args.get("tenant") or args.get("tenant_id") or "").strip()
    if not tenant or tenant_config.is_individual_id(tenant):
        return "blocked", 403, {"reason": "individual-plan", "error": "as reuniões são das contas de organização"}
    today = _dt.datetime.now(_dt.timezone.utc).date()
    row = _meeting_row(tenant)
    if not row:
        return "blocked", 404, {"error": "conta não encontrada"}
    try:
        ms = meetings.clean(args.get("dates"), previous=row.get("meetings") or [], today=today)
    except meetings.Invalid as exc:
        return "blocked", 400, {"error": str(exc)}
    tenant_config.set_meetings(tenant, ms)
    return "applied", 200, meetings.status({**row, "meetings": ms}, today)


def run_meeting_job() -> dict[str, Any]:
    """The daily pass (EventBridge, fixed event ``meetings.JOB_EVENT``). Never raises."""
    import datetime as _dt

    from src.dashboard import meetings, tenant_config

    now = _dt.datetime.now(_dt.timezone.utc)

    def start(tenant: str, date: str, since: str) -> tuple[int, dict[str, Any]]:
        _o, code, body = _act_board_brief({"tenant_id": tenant, "task": meetings.task_for(date, since),
                                           "_idem": meetings.key_for(date)}, meetings.ACTOR)
        return code, body

    try:
        res = meetings.run_job(
            tenants=tenant_config.list_tenant_items(), start=start,
            save=lambda t, p: tenant_config.set_meeting_packs(t, p),
            journal=lambda t, d: _journal(f"MEETINGS#{t}", "meeting_pack", meetings.ACTOR, d),
            today=now.date(), now=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: meeting job failed: {type(exc).__name__}")
        return {"status": "failed"}
    print(f"meeting packs: {res}")
    return {"status": "ok", **res}


# ---- #328 board brief (ADR 031): start a run, read its status --------------------------------
_BOARD_REFUSALS = {
    "tenant_not_provisioned": "o briefing de conselho pertence a uma conta de organização",
    "no_tenant": "o briefing de conselho pertence a uma conta de organização",
    "tenant_lookup_failed": "não foi possível verificar a conta agora; tente de novo",
}
_BOARD_RUN_FIELDS = ("run_id", "status", "task", "target", "focal", "subject", "proximity",
                     "created_at", "gate", "client_billed",
                     "token_cap", "usage", "n_facts", "pack_gaps", "gaps", "synthesis", "dissents",
                     "dropped", "elapsed_s", "reason", "pack_sha")


def _board_tenant(args: dict[str, Any]) -> str:
    """The VERIFIED tenant for a signed-in caller; only the origin-secret operator may name one."""
    identified = "tenant" in args
    return str((args.get("tenant") if identified else args.get("tenant_id")) or "").strip()


def _act_board_brief(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service): start an outside-in board brief on one entity (ADR 031). The five
    boards debate over a frozen, cited context pack; the result is a brief for the board, never a
    capital or pricing decision. Runs only when someone pays for it (the tenant's own model, an
    active plan, or an operator flag). Needs `target` (entity id), `task` (the question) and an
    `idempotency_key`; a retry with the same key returns the same run."""
    import boto3

    from src.board import gate, store
    from src.dashboard import tenant_config

    tenant = _board_tenant(args)
    # #386: `subject` = what the question is about (legacy `target`); default: the focal
    # institution. The focal institution itself is NEVER taken from the request.
    subject = str(args.get("subject") or args.get("target") or "").strip()
    task = " ".join(str(args.get("task") or "").split())
    key = str(args.get("_idem") or "").strip()
    if not key:
        return "blocked", 400, {"error": "idempotency_key é obrigatório para iniciar um briefing"}
    if not (10 <= len(task) <= 800):
        return "blocked", 400, {"error": "informe `task` (10 a 800 caracteres) e, se quiser, `subject`"}
    sm = os.environ.get("ONCA_BOARD_STATE_MACHINE")
    if not sm:
        return "blocked", 503, {"error": "o briefing de conselho não está habilitado aqui"}

    def raw_row(t: str) -> dict[str, Any] | None:
        return tenant_config._table(None).get_item(Key={"tenant_id": t}).get("Item")

    def client(t: str) -> Any:
        from src.synth import model_keys
        return model_keys.connection(t) if model_keys.configured() else None

    d = gate.decide(tenant, config=tenant_config.get_tenant_config, raw_row=raw_row, client_model=client)
    if not d.allowed:
        msg = _BOARD_REFUSALS.get(d.reason, "o briefing de conselho exige um plano ativo ou o modelo "
                                            "próprio da sua organização conectado")
        return "blocked", 402, {"reason": d.reason, "error": msg}
    focal = str((raw_row(tenant) or {}).get("focal_entity") or "").strip()
    if not focal:
        return "blocked", 409, {"reason": "no_focal", "error": "a instituição da sua organização ainda "
                                "não foi definida (etapa do onboarding); fale com a Onça"}
    run_id = store.run_id_for(tenant, key)
    payload = {"tenant": tenant, "idempotency_key": key, "target": subject or focal,
               "subject": subject or focal, "task": task, "requested_by": actor}
    try:
        boto3.client("stepfunctions").start_execution(
            stateMachineArn=sm, name=f"brief-{run_id}", input=json.dumps(payload, ensure_ascii=False))
        started = True
    except Exception as exc:
        if (getattr(exc, "response", None) or {}).get("Error", {}).get("Code") != "ExecutionAlreadyExists":
            raise
        started = False
    return "applied", 202 if started else 200, {
        "run_id": run_id, "status": "queued" if started else "exists", "gate": d.reason,
        "focal": focal, "subject": subject or focal,
        "client_billed": d.client_billed, "next": "board_run_status"}


def _act_board_run_status(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service, read-only): one board brief run by `run_id` (status, synthesis,
    dissents, gaps, usage), or the organisation's 10 most recent runs. Never another tenant's."""
    import boto3

    from src.board import store

    tenant = _board_tenant(args)
    name = os.environ.get("ONCA_BOARD_RUNS_TABLE")
    if not tenant or not name:
        return "blocked", 403 if name else 503, {"error": "o briefing de conselho não está habilitado aqui"}
    table = boto3.resource("dynamodb").Table(name)
    run_id = str(args.get("run_id") or "").strip()
    if run_id:
        item = store.get_run(table, tenant, run_id)
        if not item:
            return "noop", 404, {"detail": "run not found", "run_id": run_id}
        from src.board import artifact

        out = {"run": _plain({k: item[k] for k in _BOARD_RUN_FIELDS if k in item})}
        if item.get("status") in ("complete", "partial"):
            out["board_pack"] = artifact.render_markdown(_plain(item))   # #327
        dec = store.get_decision(table, tenant, run_id)
        if dec:
            out["decision"] = _plain({k: dec[k] for k in ("decision_id", "choice", "option_id", "at")
                                      if k in dec})
        return "applied", 200, out
    runs = [{k: r[k] for k in ("run_id", "status", "target", "focal", "subject", "task", "created_at")
             if k in r} for r in store.list_runs(table, tenant, limit=10)]
    from src.dashboard import tenant_config
    focal = (tenant_config.get_tenant_config(tenant) or {}).get("focal_entity")
    return "applied", 200, {"runs": _plain(runs), "focal": focal}


_BOARD_CHOICES = {"aceitar": "aprovado", "modificar": "aprovado", "rejeitar": "rejeitado"}


def _act_decide_board_brief(args: dict[str, Any], actor: str) -> tuple[str, int, dict[str, Any]]:
    """apply (self-service): the board's human gate on a finished brief (ADR 031 §6). `choice`
    aceitar (one `option_id` as written), modificar (`option_id` + the board's own `text`) or
    rejeitar; optional `rationale`. Recorded once per run as a decision, so adoption
    (`set_board_adoption`) and the observed outcome (`set_outcome`) follow on its decision_id."""
    import boto3

    from src.board import store
    from src.synth import decision_log

    tenant = _board_tenant(args)
    name = os.environ.get("ONCA_BOARD_RUNS_TABLE")
    if not tenant or not name:
        return "blocked", 403 if name else 503, {"error": "o briefing de conselho não está habilitado aqui"}
    run_id = str(args.get("run_id") or "").strip()
    choice = str(args.get("choice") or "").strip().lower()
    if choice not in _BOARD_CHOICES:
        return "blocked", 400, {"error": "choice deve ser aceitar, modificar ou rejeitar"}
    table = boto3.resource("dynamodb").Table(name)
    run = store.get_run(table, tenant, run_id) if run_id else None
    if not run:
        return "noop", 404, {"detail": "run not found", "run_id": run_id}
    if run.get("status") not in ("complete", "partial") or not (run.get("synthesis") or {}).get("options"):
        return "blocked", 409, {"error": "este briefing não tem opções para decidir", "status": run.get("status")}
    if store.get_decision(table, tenant, run_id):
        return "blocked", 409, {"error": "este briefing já tem uma decisão registrada"}
    opts = {o.get("id"): o for o in run["synthesis"]["options"]}
    option_id = str(args.get("option_id") or "").strip() or None
    if choice != "rejeitar" and option_id not in opts:
        return "blocked", 400, {"error": "informe option_id de uma das opções do briefing",
                                "options": list(opts)}
    text = " ".join(str(args.get("text") or "").split())
    if choice == "modificar" and len(text) < 10:
        return "blocked", 400, {"error": "modificar exige o texto da opção como o conselho a aprovou"}
    if choice == "rejeitar":
        recommendation = f"Briefing de conselho ({run.get('target')}): nenhuma das opções adotada"
    elif choice == "modificar":
        recommendation = text
    else:
        recommendation = str(opts[option_id].get("description") or "")
    rationale = " ".join(str(args.get("rationale") or "").split()) or None
    if choice == "modificar":
        rationale = f"Modificada a partir da opção {option_id} do briefing." + (f" {rationale}" if rationale else "")
    try:
        item = decision_log.record_decision(
            officer="board", recommendation=recommendation, verdict=_BOARD_CHOICES[choice],
            actor=actor, context_id=f"board:{run_id}", action_ref=option_id,
            evidence_id=run.get("pack_sha"), rationale=rationale, tenant=tenant,
            device=_device(args.get("device")),
            # #425: kept on the decision, because the run expires after 90 days (#344)
            question=run.get("task"), recommendation_by="person" if choice == "modificar" else "agent",
            sources=run.get("cited_facts"), actor_role=args.get("_role"))
    except ValueError as exc:
        return "blocked", 400, {"error": str(exc)}
    if not store.link_decision(table, tenant=tenant, run_id=run_id, decision={
            "decision_id": item["decision_id"], "choice": choice, "option_id": option_id}):
        # a concurrent decision won the link; this one stays in the log, visibly unlinked
        return "blocked", 409, {"error": "outra decisão foi registrada para este briefing ao mesmo tempo",
                                "decision_id": item["decision_id"]}
    return "applied", 200, {"decision_id": item["decision_id"], "verdict": item["verdict"],
                            "choice": choice, "option_id": option_id, "run_id": run_id,
                            "next": ["set_board_adoption", "set_outcome"]}


def _plain(v: Any) -> Any:
    """DynamoDB Decimals → JSON numbers."""
    return json.loads(json.dumps(v, default=lambda x: int(x) if x == int(x) else float(x)))


# #347: args that must never reach the journal or an idempotency replay (a model API key).
_SECRET_ARGS = ("api_key",)
# #347: intents that carry a secret are never offered as MCP tools: a key typed into an agent
# conversation is a key in a transcript.
_NO_MCP = frozenset({"connect_model", "catch_up", "set_meetings"})   # #437: a person's visit; dates that start paid runs
_MODEL_INTENTS = frozenset({"model_status", "connect_model", "test_model", "disconnect_model"})


# report_feedback: the client's free text must not be copied into the curation journal.
_NO_JOURNAL = frozenset({"meeting_status", "record_engagement", "list_product_radar", "report_feedback", "list_feedback",
                         "board_run_status",
                         "team_status", "assumption_options", "catch_up"})   # #426: a read on every visit; role changes journal themselves

# results that must not be kept as an idempotency replay (#249: an invite code is shown once)
_NO_REPLAY = frozenset({"meeting_status", "issue_invite", "board_run_status", "team_status", "assumption_options", "catch_up"})  # a status must be read fresh

# DEC-6: decision-management intents operate ON a decision — they must NOT be linked back as
# "actions authorized BY" that decision (would self-reference).
_DECISION_INTENTS = frozenset({"record_decision", "set_outcome", "set_board_adoption", "decide_board_brief",
                               "set_tdr_baseline", "append_reference", "record_engagement",
                               "set_assumptions", "review_grounds"})


# intent -> (execution class, handler, journal-subject key in args)
_CATALOG: dict[str, tuple[str, Callable[..., tuple[str, int, dict[str, Any]]], str | None]] = {
    "trigger_run": (APPLY, _act_trigger_run, None),
    "resolve_review": (APPLY, _act_resolve_review, None),
    "rollback_field": (APPLY, _act_rollback_field, "entity_id"),
    "revert_entity": (APPLY, _act_revert_entity, "entity_id"),
    "propose_registry_change": (PROPOSE, _act_propose_registry_change, "entity_id"),
    # Phase 2 officer actions
    "open_watch": (APPLY, _act_open_watch, "target"),
    "run_integrity_audit": (APPLY, _act_run_integrity_audit, None),
    "flag_entity": (PROPOSE, _act_flag_entity, "entity_id"),
    "curate_belief": (PROPOSE, _act_curate_belief, "entity_id"),
    "propose_vertical": (PROPOSE, _act_propose_vertical, None),
    # ADR 021 §D Step 1 — decision capture (shared across officers)
    "record_decision": (APPLY, _act_record_decision, None),
    "set_outcome": (APPLY, _act_set_outcome, None),
    "set_board_adoption": (APPLY, _act_set_board_adoption, None),
    "set_tdr_baseline": (APPLY, _act_set_tdr_baseline, None),
    # ADR 021 §H — CORS followed-link beacon (shared)
    "append_reference": (APPLY, _act_append_reference, None),
    # ADR 021 §E — engagement telemetry (attention signal)
    "record_engagement": (APPLY, _act_record_engagement, None),
    # #159 CPO Product Radar subjects — curation admin (/v2/admin "Radar de produto")
    "set_product_radar": (APPLY, _act_set_product_radar, "entity_id"),
    "pause_product_radar": (APPLY, _act_pause_product_radar, "entity_id"),
    "resume_product_radar": (APPLY, _act_resume_product_radar, "entity_id"),
    "remove_product_radar": (APPLY, _act_remove_product_radar, "entity_id"),
    "list_product_radar": (APPLY, _act_list_product_radar, None),
    # #164 remote sign-out (operator only — elevated)
    "revoke_user_sessions": (APPLY, _act_revoke_user_sessions, None),
    # client reports from the chat (feedback.py): self-service report; operator triage
    "report_feedback": (APPLY, _act_report_feedback, None),
    "list_feedback": (APPLY, _act_list_feedback, None),
    "set_feedback_status": (APPLY, _act_set_feedback_status, "report_id"),
    # #249 invite codes (operator only — elevated)
    "issue_invite": (APPLY, _act_issue_invite, "tenant_id"),
    # #251 self-service account deletion (the caller's own account only)
    "delete_account": (APPLY, _act_delete_account, None),
    # #419 the caller's own login: individual account → the company that invited them
    "join_company": (APPLY, _act_join_company, None),
    # #302 the tenant's own watchlist / score weights / alert prefs (self-service)
    "set_watchlist": (APPLY, _act_set_watchlist, None),
    # #347 BYOK: the organisation's own model key (status: members; the rest: model admins)
    "model_status": (APPLY, _act_model_status, None),
    "connect_model": (APPLY, _act_connect_model, None),
    "test_model": (APPLY, _act_test_model, None),
    "disconnect_model": (APPLY, _act_disconnect_model, None),
    "set_model_admins": (APPLY, _act_set_model_admins, "tenant_id"),   # operator only
    # #328 board brief (ADR 031): start a run (spend-gated) and read its status
    "board_brief": (APPLY, _act_board_brief, "target"),
    "board_run_status": (APPLY, _act_board_run_status, None),
    "decide_board_brief": (APPLY, _act_decide_board_brief, None),   # #327 human gate
    # #426 board roles: the caller's role (and, for an administrador, the people); role changes
    # and seat handover; the operator sets a company account's first administrador.
    "team_status": (APPLY, _act_team_status, None),
    "set_member_role": (APPLY, _act_set_member_role, None),
    "hand_over_seat": (APPLY, _act_hand_over_seat, None),
    "set_tenant_admin": (APPLY, _act_set_tenant_admin, "tenant_id"),   # operator only
    # #447 assumption watch
    "assumption_options": (APPLY, _act_assumption_options, None),
    "set_assumptions": (APPLY, _act_set_assumptions, "decision_id"),
    "review_grounds": (APPLY, _act_review_grounds, "decision_id"),
    "catch_up": (APPLY, _act_catch_up, None),                     # #437
    "meeting_status": (APPLY, _act_meeting_status, None),         # #437 meeting pack
    "set_meetings": (APPLY, _act_set_meetings, None),
}
_MEETING_INTENTS = frozenset({"meeting_status", "set_meetings"})
_PREMISE_INTENTS = frozenset({"assumption_options", "set_assumptions", "review_grounds"})
_TEAM_INTENTS = frozenset({"team_status", "set_member_role", "hand_over_seat"})
_BOARD_INTENTS = frozenset({"board_brief", "board_run_status", "decide_board_brief"})

# #161: what a NON-elevated tenant identity (Cognito JWT via /api/me/act) may call — the officer's
# own decision capture and attention telemetry, nothing that touches the registry or pipeline.
_SELF_SERVICE = frozenset({"record_decision", "set_outcome", "set_board_adoption",
                           "append_reference", "record_engagement", "report_feedback",
                           "delete_account", "join_company", "set_watchlist", *_MODEL_INTENTS, *_BOARD_INTENTS,
                           *_TEAM_INTENTS, *_PREMISE_INTENTS, "catch_up", *_MEETING_INTENTS})
# #251: intents that only ever act on the verified caller — no origin-secret operator, no MCP.
_SELF_ONLY = frozenset({"delete_account", "join_company"})
# of those, the ones that act on an EXISTING decision — tenant-checked before they run
_ON_DECISION = frozenset({"set_outcome", "set_board_adoption", "append_reference",
                          "set_assumptions", "review_grounds"})


def catalog() -> dict[str, str]:
    """Public action catalog {intent: execution_class} — the fixed mutation surface."""
    return {intent: cls for intent, (cls, _h, _s) in _CATALOG.items()}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    # Two gates, both fail closed. CloudFront OAC signs the origin request with
    # SigV4 (the function URL is AuthType AWS_IAM, so an unsigned direct call never
    # reaches here); the origin secret CloudFront injects is the backstop.
    from src.dashboard.auth import origin_secret_ok

    # #161: /api/me/act reaches this handler through the Cognito HTTP API, whose JWT authorizer
    # has already verified the token (claims in requestContext.authorizer.jwt) — that identity
    # IS the gate there. Every other caller must be CloudFront's origin-secret operator path.
    # #437: the daily meeting-pack pass. Only a direct (IAM) invoke can send this exact event; a
    # Function URL or HTTP API request always carries requestContext and a body.
    from src.dashboard.meetings import JOB_EVENT

    if isinstance(event, dict) and event == JOB_EVENT:
        return run_meeting_job()
    identity = auth.identity_from_event(event)
    if identity is None and not origin_secret_ok(event):
        return _resp(403, {"error": "forbidden"})

    # GET → advertise the catalog + officer roster (helps clients discover intents/officers).
    method = str(((event.get("requestContext") or {}).get("http") or {}).get("method") or "POST")
    if method.upper() == "GET":
        return _resp(200, {"catalog": catalog(), "officers": officers.roster()})

    body = _body(event)
    if body is None:
        return _resp(400, {"error": "invalid JSON body"})

    actor, elevated = _authorize(event)
    intent = str(body.get("intent") or "").strip()
    if not elevated and not (identity is not None and intent in _SELF_SERVICE):
        return _resp(403, {"error": "write requires an elevated capability"})

    entry = _CATALOG.get(intent)
    if entry is None:
        return _resp(400, {"error": "unknown intent", "catalog": list(_CATALOG)})
    exec_class, handler, subject_key = entry
    args = dict(body.get("args")) if isinstance(body.get("args"), dict) else {}
    idem = str(body.get("idempotency_key") or "").strip()
    if intent in _SELF_ONLY:
        if identity is None:
            return _resp(403, {"error": "only a signed-in user can do this, to their own account"})
        # #251: ONLY the verified token decides whose account this is; any client arg but the
        # confirmation word is dropped. Nothing about it is stored under the raw sub (the
        # deletion just purged the ACT#<sub>: rows) — journaled under a one-way hash instead.
        claims = auth._claims(event) or {}
        given = args
        args = {"_sub": identity.sub, "_email": identity.email}
        if intent == "join_company":     # the code is never journaled (see below) nor replayed
            from src.dashboard.invites import client_ip

            args.update(invite=given.get("invite"), carry=given.get("carry"), _ip=client_ip(event))
        else:
            args.update(confirm=given.get("confirm"),
                        _username=claims.get("cognito:username") or claims.get("username") or identity.sub)
        idem = ""
    if identity is not None:
        # the tenant is the VERIFIED claim, never a client-supplied arg; idempotency keys are
        # per-caller so one tenant can never replay (and read) another's stored result
        args["tenant"] = identity.tenant
        if not elevated and intent in (_MODEL_INTENTS | _BOARD_INTENTS | _MEETING_INTENTS):
            from src.dashboard.tenant_config import is_individual_id

            if is_individual_id(identity.tenant):   # #419: neither is in the individual plan
                return _resp(403, {"reason": "individual-plan",
                                   "error": "este recurso é das contas de organização"})
        if intent in ("set_watchlist", "catch_up"):   # #419/#437: whose it is comes from the token
            args["_sub"] = identity.sub
        if intent in _MODEL_INTENTS:     # #347: the model-admin check reads a VERIFIED e-mail only
            verified = str((auth._claims(event) or {}).get("email_verified")).lower() == "true"
            args["_email"], args["_elevated"] = (identity.email if verified else None), elevated
        if idem:
            idem = f"{identity.sub}:{idem}"
        if not elevated and intent in _ON_DECISION:
            from src.synth import decision_log

            did = str(args.get("decision_id") or "").strip()
            dec = decision_log.get_decision(did) if did else None
            if not dec or not identity.tenant or dec.get("tenant") != identity.tenant:
                return _resp(404, {"outcome": "noop", "detail": "decision not found",
                                   "decision_id": did})
        if not elevated and (intent in roles.GUARDED or intent == "team_status"):
            refused = _role_gate(intent, identity, event, args)
            if refused is not None:
                return refused

    # Phase 2/3: officer scoping + chief-of-staff hand-off. An `officer` may only emit its
    # own catalog actions; an action owned EXCLUSIVELY by another officer is handed off to
    # that owner (journaled), not rejected. With no `officer`, an exclusively-owned action
    # auto-routes to its owner (the chief-of-staff dispatch).
    requested_officer = str(body.get("officer") or "").strip() or None
    handoff: dict[str, str] | None = None
    if requested_officer is not None:
        if not officers.is_officer(requested_officer):
            return _resp(400, {"error": "unknown officer", "officers": list(officers.OFFICERS)})
        if intent in officers.catalog(requested_officer):
            effective_officer: str | None = requested_officer
        else:
            owner = officers.owner_of(intent)
            if owner and owner != requested_officer:
                effective_officer = owner
                handoff = {"from": requested_officer, "to": owner}
            else:
                return _resp(403, {"error": "intent not in officer catalog",
                                   "officer": requested_officer,
                                   "allowed": list(officers.catalog(requested_officer))})
    else:
        effective_officer = officers.owner_of(intent)  # auto-route (may be None for shared)

    # Idempotent replay: a prior result for this key wins (no double-application).
    if idem:
        prior = _get_act(idem)
        if prior is not None:
            return _resp(prior["status"], {**prior["result"], "idempotent_replay": True})

    if identity is None:
        args.pop("_sub", None)           # a login is never named by the operator leg
    if identity is None and intent in _MODEL_INTENTS:
        args["_elevated"] = elevated     # the origin-secret operator names tenant_id
    if intent == "board_brief":          # #328: the run id derives from (tenant, raw key)
        args["_idem"] = str(body.get("idempotency_key") or "").strip()
    outcome, status, detail = handler(args, actor)
    args.pop("_idem", None)
    # #347: a secret never reaches the journal or the replay store; the last 4 identify it.
    for k in _SECRET_ARGS:
        if k in args:
            args[k] = "…" + str(args[k] or "")[-4:]
    role = args.pop("_role", None)
    for k in ("_email", "_elevated", "_sub", "_ip", "_cfg"):
        args.pop(k, None)
    if intent == "set_tenant_admin":     # #426: the journal names the member by code, not e-mail
        args = {"tenant_id": args.get("tenant_id"), "member": detail.get("member")}
    if intent == "set_watchlist" and identity is not None:   # #419: whom a person watches stays theirs
        args = {"tenant": args.get("tenant"), "changed": sorted(
            k for k in ("entity_ids", "score_weights", "alert_prefs") if k in args)}
    subject = str(args.get(subject_key)) if subject_key and args.get(subject_key) else _ACT_SUBJECT
    if intent == "join_company":
        args = {"tenant": args.get("tenant"), "carry": args.get("carry")}
    elif intent in _SELF_ONLY:
        from src.dashboard.account import user_hash

        actor = "deleted-user:" + user_hash(actor)
        args = {"tenant": args.get("tenant")}

    result = {
        "intent": intent,
        "execution_class": exec_class,
        "outcome": outcome,
        "actor": actor,
        "officer": effective_officer,
        "request_id": getattr(context, "aws_request_id", None),
        **detail,
    }
    if handoff:
        result["handoff"] = handoff
    # Journal every call (applied|proposed|blocked|noop) to OncaCurationLog — except
    # high-frequency telemetry intents (engagement), which have their own append-only store.
    if intent not in _NO_JOURNAL:
        _journal(subject, intent, actor, {
            "outcome": outcome, "execution_class": exec_class, "args": args,
            "officer": effective_officer, "handoff": handoff, "role": role,
            "request_id": result["request_id"], "idempotency_key": idem or None,
        })
    # DEC-6: close the decision→action loop — an action call carrying a `decision_id` stamps that
    # decision with its execution + effect. Skip the decision-management intents themselves.
    _did = str(args.get("decision_id") or "").strip()
    if _did and intent not in _DECISION_INTENTS:
        try:
            from src.synth import decision_log
            decision_log.link_action(_did, intent=intent, outcome=outcome, actor=actor,
                                     act_key=idem or None)
        except Exception as exc:  # pragma: no cover - link best-effort
            print(f"Warning: decision-action link skipped: {exc}")
    if idem and intent not in _NO_REPLAY:
        _put_act(idem, status, result)
    return _resp(status, result)
