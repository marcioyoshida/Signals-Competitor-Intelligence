"""Decision register API (#425), for a signed-in company member.

- ``GET /api/me/decisions`` — the caller's company decisions, newest first. Filters: ``board``,
  ``from`` / ``to`` (YYYY-MM-DD), ``status`` (aberta | vencida | concluida) and ``q`` (text).
- ``GET /api/me/decisions?id=<decision_id>`` — one decision as it stood when it was taken: the
  record, every part labelled by who wrote it, its journal and, while the run still exists, the
  board brief it came from.
- ``GET /api/me/decisions/export?format=pdf|csv`` — one decision (``id``) or the filtered list,
  built from the allow-list in :mod:`decisions_register`. Each export gets an identifier and a
  content SHA-256, both returned as headers and journaled.

Tenant boundary: the tenant is the verified token claim. Decisions are read only through the
tenant index (``decision_log.list_tenant_decisions``); a decision's journal and its board run are
read only after the index has shown that the decision belongs to the caller's tenant.
The entry plan and the individual plan get nothing here (ADR 033: the company buys the record).
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import re
import uuid
from typing import Any

from src.dashboard import decisions_register as reg

_ID = re.compile(r"^[0-9a-f]{16}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _resp(status: int, body: Any, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {"statusCode": status,
            "headers": {"content-type": "application/json; charset=utf-8", "cache-control": "no-store",
                        **(headers or {})},
            "body": json.dumps(body, ensure_ascii=False, default=str)}


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).date().isoformat()


def _filters(qs: dict[str, Any]) -> dict[str, Any] | str:
    f = {"board": (qs.get("board") or "").strip() or None,
         "frm": (qs.get("from") or "").strip() or None,
         "to": (qs.get("to") or "").strip() or None,
         "status": (qs.get("status") or "").strip() or None,
         "q": " ".join(str(qs.get("q") or "").split())[:200] or None}
    for k in ("frm", "to"):
        if f[k] and not _DATE.match(f[k]):
            return "datas no formato AAAA-MM-DD"
    if f["status"] and f["status"] not in reg.STATUSES:
        return "status deve ser aberta, vencida ou concluida"
    if f["board"] and f["board"] not in reg.BOARD_NAMES:
        return "área desconhecida"
    return f


def _scope_text(f: dict[str, Any], one: str | None) -> str:
    if one:
        return f"decisão {one}"
    parts = []
    if f.get("frm") or f.get("to"):
        parts.append(f"período {f.get('frm') or 'início'} a {f.get('to') or 'hoje'}")
    if f.get("board"):
        parts.append(f"área {reg.BOARD_NAMES.get(f['board'], f['board'])}")
    if f.get("status"):
        parts.append(f"situação {reg.STATUSES[f['status']]}")
    if f.get("q"):
        parts.append(f"busca \"{f['q']}\"")
    return ", ".join(parts) or "todas as decisões"


def _board_pack(tenant: str, run_id: str | None) -> tuple[str | None, str | None]:
    """(markdown, state): the board brief while its run exists; state says why there is none."""
    if not run_id:
        return None, None
    name = os.environ.get("ONCA_BOARD_RUNS_TABLE")
    if not name:
        return None, "indisponível"
    try:
        import boto3

        from src.board import artifact, store

        run = store.get_run(boto3.resource("dynamodb").Table(name), tenant, run_id)
    except Exception as exc:
        print(f"decisions_api: board run unavailable: {type(exc).__name__}")
        return None, "indisponível"
    if not run:
        return None, "expirado"          # the run's 90-day retention (#344) has passed
    return artifact.render_markdown(run), "disponível"


def _journal(subject: str, by: str, detail: dict[str, Any]) -> bool:
    """Journal an export. ``by`` is the member code, never the login id (#252), so the row holds
    nothing an account deletion would have to find."""
    from src.synth import entity_registry as er

    if er._log_table() is None:
        return False
    er._log(subject, "export", "curated", {**detail, "by": by})
    return True


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    from src.dashboard.auth import identity_from_event
    from src.dashboard.tenant_config import get_tenant_config, is_individual_id
    from src.synth import decision_log

    identity = identity_from_event(event)
    tenant = (identity.tenant or "").strip() if identity else ""
    if not identity or not tenant:
        return _resp(403, {"error": "entre com a conta da sua organização"})
    if is_individual_id(tenant):
        return _resp(403, {"error": "o registro de decisões é das contas de empresa"})
    cfg = get_tenant_config(tenant) or {}
    if cfg.get("tier") == "entry":
        return _resp(403, {"error": "o registro de decisões não faz parte do plano Entry"})

    qs = event.get("queryStringParameters") or {}
    path = str(event.get("rawPath") or "")
    f = _filters(qs)
    if isinstance(f, str):
        return _resp(400, {"error": f})
    one = (qs.get("id") or "").strip() or None
    if one and not _ID.match(one):
        return _resp(400, {"error": "identificador inválido"})

    try:
        raw = decision_log.list_tenant_decisions(tenant)
    except Exception as exc:
        print(f"decisions_api: decisions unavailable: {type(exc).__name__}")
        return _resp(503, {"error": "registro indisponível, tente de novo"})
    today = _today()
    by_id = {d.get("decision_id"): d for d in raw}
    rows = [reg.row(d, tenant=tenant, viewer=identity.sub, today=today) for d in raw]

    if path.endswith("/export"):
        fmt = (qs.get("format") or "pdf").strip().lower()
        if fmt not in ("pdf", "csv"):
            return _resp(400, {"error": "format deve ser pdf ou csv"})
        if one:
            picked = [r for r in rows if r["decision_id"] == one]
            if not picked:
                return _resp(404, {"error": "decisão não encontrada"})
        else:
            picked = [r for r in rows if reg.matches(r, **f)]
            if not picked:
                return _resp(404, {"error": "nenhuma decisão neste filtro"})
            if len(picked) > reg.MAX_EXPORT:
                return _resp(413, {"error": f"mais de {reg.MAX_EXPORT} decisões; reduza o período"})
        picked.sort(key=lambda r: str(r["created_at"] or ""))
        records = [reg.for_export(r, tenant=tenant, raw=by_id[r["decision_id"]]) for r in picked]
        sha = reg.content_hash(records)
        now = _dt.datetime.now(_dt.timezone.utc)
        export_id = f"EXP-{now:%Y%m%d}-{uuid.uuid4().hex[:8].upper()}"
        detail = {"format": fmt, "export_id": export_id, "sha256": sha, "n": len(records),
                  "ids": [r["decision_id"] for r in records], "scope": _scope_text(f, one), "tenant": tenant}
        # An export that can't be journaled is not handed out (#425: exports are journaled).
        try:
            ok = _journal(f"DECISION#{one}" if one else f"DECISIONS#{tenant}",
                          reg.member_label(identity.sub, tenant=tenant), detail)
        except Exception as exc:
            print(f"decisions_api: export journal failed: {type(exc).__name__}")
            ok = False
        if not ok:
            return _resp(503, {"error": "não foi possível registrar a exportação; tente de novo"})
        head = {"x-onca-export-id": export_id, "x-onca-content-sha256": sha,
                "access-control-expose-headers": "x-onca-export-id, x-onca-content-sha256",
                "cache-control": "no-store"}
        name = f"decisoes-{export_id}.{fmt}"
        if fmt == "csv":
            return {"statusCode": 200, "headers": {**head, "content-type": "text/csv; charset=utf-8",
                                                   "content-disposition": f'attachment; filename="{name}"'},
                    "body": reg.to_csv(records)}
        pdf = reg.to_pdf(records, export_id=export_id, sha=sha, scope=_scope_text(f, one), now=now)
        return {"statusCode": 200, "isBase64Encoded": True,
                "headers": {**head, "content-type": "application/pdf",
                            "content-disposition": f'attachment; filename="{name}"'},
                "body": base64.b64encode(pdf).decode()}

    if one:
        r = next((x for x in rows if x["decision_id"] == one), None)
        if not r:
            return _resp(404, {"error": "decisão não encontrada"})
        hist = reg.history_rows(decision_log.decision_history(one), tenant=tenant, viewer=identity.sub)
        md, state = _board_pack(tenant, r["run_id"])
        return _resp(200, {"decision": r, "history": hist, "board_pack": md, "board_pack_state": state,
                           "today": today})

    shown = [r for r in rows if reg.matches(r, **f)]
    counts = {k: sum(1 for r in rows if r["status"] == k) for k in reg.STATUSES}
    boards = sorted({r["board"] for r in rows if r["board"]})
    return _resp(200, {"decisions": shown, "n": len(shown), "total": len(rows), "counts": counts,
                       "boards": [{"id": b, "name": reg.BOARD_NAMES.get(b, b)} for b in boards],
                       "today": today})
