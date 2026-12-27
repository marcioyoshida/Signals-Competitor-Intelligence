"""The decision register (#425): one company's decisions as a list, a detail and an export.

What the board sees in Onça and what leaves it are deliberately different (owner, 2026-12-27,
ADR 033 addendum "decision support when work moves to AI"):

- **In Onça** a decision shows everything, each part labelled by who wrote it: the agents'
  recommendation (``by: agent``) next to what people recorded (``by: person``).
- **The minutes PDF and the CSV** hold only what people recorded plus the cited sources. They are
  built from :data:`EXPORT_FIELDS`, an allow-list: a field reaches an export only when someone
  adds it there, and ``tests/test_decisions_register.py`` fails when an agent-written field does.

Who recorded a decision is shown as "você" to that person and as a stable member code to
everyone else, because the record keeps an opaque login id. Board roles (#426) will replace it.
"""
from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import io
import json
import unicodedata
from typing import Any, Iterable

from src.synth.decision_log import review_date
from src.synth import grounds as _grounds

BOARD_NAMES = {"cso": "Estratégia", "risk": "Risco", "cco": "Compliance", "cpo": "Produto",
               "cro": "Regulatório", "board": "Conselho"}
VERDICTS = {"aprovado": "Aprovada", "rejeitado": "Rejeitada", "adiado": "Adiada"}
OUTCOMES = {"pendente": "pendente", "favoravel": "favorável", "desfavoravel": "desfavorável",
            "neutro": "neutro"}
STATUSES = {"aberta": "em aberto", "vencida": "revisão vencida", "concluida": "concluída"}
ROLE_LABELS = {"membro": "membro", "secretaria": "secretaria", "administrador": "administrador"}
_MODIFIED = "Modificada a partir da opção"      # act_api's prefix on a board's own wording

#: The ONLY fields an export may carry, in column order. Each is written by a person, or is a
#: date, an identifier or a cited public source. Never add the agents' recommendation, the board
#: brief, its options or its dissents here (owner, 2026-12-27).
EXPORT_FIELDS = ("decision_id", "created_at", "board_name", "question", "person_text",
                 "verdict_label", "rationale", "recorded_by", "recorded_role", "owner",
                 "board_adopted", "board_at",
                 "outcome_label", "outcome_note", "outcome_at", "review_at", "status_label",
                 "evidence_ref", "premises", "sources")
#: What a person wrote in a decision; the rest of the record comes from the agents or the system.
PERSON_FIELDS = ("question", "verdict", "rationale", "board_adopted", "outcome", "outcome_note")
MAX_EXPORT = 500


def member_label(actor: Any, *, tenant: str, viewer: str | None = None) -> str:
    a = str(actor or "")
    if viewer and a == viewer:
        return "você"
    if a == "operator":
        return "operador Onça"
    if a.startswith("deleted-user:"):
        return "conta excluída"
    if not a:
        return "—"
    return "membro " + hashlib.sha256(f"{tenant}|{a}".encode()).hexdigest()[:6].upper()


def decided_by(d: dict[str, Any]) -> str:
    """Who wrote the decided text: ``person`` only when the board wrote its own wording."""
    by = d.get("recommendation_by")
    if by in ("agent", "person"):
        return by
    return "person" if str(d.get("rationale") or "").startswith(_MODIFIED) else "agent"


def status_of(d: dict[str, Any], today: str) -> str:
    if str(d.get("outcome") or "pendente") != "pendente":
        return "concluida"
    rv = review_date(d)
    return "vencida" if rv and rv < today else "aberta"


def _sources(d: dict[str, Any]) -> list[dict[str, Any]]:
    out = [dict(s) for s in (d.get("sources") or []) if isinstance(s, dict)]
    seen = {s.get("url") for s in out if s.get("url")}
    for r in d.get("references") or []:          # links someone opened while deciding (§H)
        u = (r or {}).get("url") if isinstance(r, dict) else None
        if u and u not in seen:
            seen.add(u)
            out.append({"source": "consultado", "as_of": str(r.get("ts") or "")[:10] or None, "url": u})
    return out


def run_id_of(d: dict[str, Any]) -> str | None:
    ctx = str(d.get("context_id") or "")
    return ctx.split(":", 1)[1] if ctx.startswith("board:") else None


def row(d: dict[str, Any], *, tenant: str, viewer: str | None, today: str) -> dict[str, Any]:
    """One decision as Onça shows it, every part labelled by who wrote it."""
    by = decided_by(d)
    st = status_of(d, today)
    officer = str(d.get("officer") or "")
    return {
        "decision_id": d.get("decision_id"),
        "created_at": d.get("created_at"),
        "date": str(d.get("created_at") or "")[:10],
        "board": officer,
        "board_name": BOARD_NAMES.get(officer, officer or "—"),
        "industry": d.get("industry"),
        "question": d.get("question"),
        "decided_text": {"text": d.get("recommendation"), "by": by},
        "person_text": d.get("recommendation") if by == "person" else None,
        "verdict": d.get("verdict"),
        "verdict_label": VERDICTS.get(str(d.get("verdict")), d.get("verdict")),
        "rationale": d.get("rationale"),
        "recorded_by": member_label(d.get("actor"), tenant=tenant, viewer=viewer),
        # #426: the role the recorder held (none before the account had roles) and the seat now
        # responsible for the decision, which a handover moves.
        "recorded_role": ROLE_LABELS.get(str(d.get("actor_role") or "")),
        "owner": member_label(d.get("owner_seat") or d.get("actor"), tenant=tenant, viewer=viewer),
        "handed_over_at": d.get("seat_at"),
        "board_adopted": bool(d.get("board_adopted")),
        "board_at": d.get("board_at"),
        "outcome": d.get("outcome") or "pendente",
        "outcome_label": OUTCOMES.get(str(d.get("outcome") or "pendente"), d.get("outcome")),
        "outcome_note": d.get("outcome_note"),
        "outcome_at": d.get("outcome_at"),
        "review_at": review_date(d),
        "status": st,
        "status_label": STATUSES[st],
        "evidence_ref": d.get("evidence_id"),
        "sources": _sources(d),
        "run_id": run_id_of(d),
        "by": {**{f: "person" for f in PERSON_FIELDS}, "decided_text": by},
        # #447: the premises (with who wrote each) and the grounds that changed since
        **_grounds.public(d),
        # what may leave Onça: the premises a PERSON wrote, never one an agent proposed
        "premises": [{"text": a["text"], "watch": a.get("label") or a.get("watch")}
                     for a in _grounds.public(d)["assumptions"] if a.get("by") != "agent"],
    }


def _fold(s: Any) -> str:
    s = unicodedata.normalize("NFD", str(s or "")).casefold()
    return "".join(c for c in s if not unicodedata.combining(c))


def matches(r: dict[str, Any], *, board: str | None = None, frm: str | None = None,
            to: str | None = None, status: str | None = None, q: str | None = None) -> bool:
    if board and r["board"] != board:
        return False
    if frm and r["date"] < frm:
        return False
    if to and r["date"] > to:
        return False
    if status and r["status"] != status:
        return False
    if q:
        hay = _fold(" ".join(str(x or "") for x in (
            r["question"], r["decided_text"]["text"], r["rationale"], r["outcome_note"],
            r["board_name"], r["evidence_ref"], r["decision_id"])))
        if not all(w in hay for w in _fold(q).split()):
            return False
    return True


def export_record(r: dict[str, Any]) -> dict[str, Any]:
    """The allow-listed copy of a register row: what may leave Onça."""
    out = {k: r.get(k) for k in EXPORT_FIELDS}
    out["recorded_by"] = "membro" if r.get("recorded_by") == "você" else r.get("recorded_by")
    out["owner"] = "membro" if r.get("owner") == "você" else r.get("owner")
    out["sources"] = [{k: s.get(k) for k in ("source", "as_of", "url")} for s in r.get("sources") or []]
    out["premises"] = [{"text": p.get("text"), "watch": p.get("watch")} for p in r.get("premises") or []]
    return out


def for_export(r: dict[str, Any], *, tenant: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Export rows never say "você": the reader of a PDF is not the person who recorded it."""
    fixed = dict(r)
    fixed["recorded_by"] = member_label(raw.get("actor"), tenant=tenant)
    fixed["owner"] = member_label(raw.get("owner_seat") or raw.get("actor"), tenant=tenant)
    return export_record(fixed)


def content_hash(records: list[dict[str, Any]]) -> str:
    """SHA-256 of the exported content (canonical JSON). The same records give the same hash in
    PDF and CSV, and the export journal keeps it, so a copy can be checked later."""
    body = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode()).hexdigest()


_CSV_HEAD = {"decision_id": "identificador", "created_at": "registrada_em", "board_name": "area",
             "question": "pergunta", "person_text": "texto_do_conselho", "verdict_label": "decisao",
             "rationale": "fundamentacao", "recorded_by": "registrada_por",
             "recorded_role": "papel_de_quem_registrou", "owner": "responsavel",
             "board_adopted": "adotada_pelo_conselho", "board_at": "adotada_em",
             "outcome_label": "resultado", "outcome_note": "nota_do_resultado",
             "outcome_at": "resultado_em", "review_at": "revisao_em", "status_label": "situacao",
             "evidence_ref": "referencia_do_item", "premises": "premissas", "sources": "fontes"}


def _csv_cell(v: Any) -> str:
    s = "" if v is None else ("sim" if v is True else "não" if v is False else str(v))
    # a cell a spreadsheet would run as a formula is kept as text
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def to_csv(records: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([_CSV_HEAD[k] for k in EXPORT_FIELDS])
    for rec in records:
        cells = []
        for k in EXPORT_FIELDS:
            v = rec.get(k)
            if k == "sources":
                v = " | ".join(" ".join(x for x in (s.get("source"), s.get("as_of"), s.get("url")) if x)
                               for s in v or [])
            elif k == "premises":
                v = " | ".join(f"{p.get('text')} ({p.get('watch')})" if p.get("watch") else str(p.get("text"))
                               for p in v or [])
            cells.append(_csv_cell(v))
        w.writerow(cells)
    return "\ufeff" + buf.getvalue()        # BOM: Excel opens accents correctly


def _d(s: Any) -> str:
    s = str(s or "")[:10]
    try:
        return _dt.date.fromisoformat(s).strftime("%d/%m/%Y")
    except ValueError:
        return s or "—"


NOTE = ("Este documento contém só o que as pessoas registraram e as fontes citadas. As "
        "recomendações dos agentes, o briefing e as divergências ficam no Onça, em Decisões, pelo "
        "identificador de cada decisão. O SHA-256 é calculado sobre o conteúdo exportado e fica "
        "no histórico de exportações da conta.")


def pdf_blocks(records: list[dict[str, Any]], *, export_id: str, sha: str, scope: str,
               now: _dt.datetime) -> list[tuple[Any, ...]]:
    blocks: list[tuple[Any, ...]] = [
        ("h1", "Registro de decisões"),
        ("kv", "Exportação", export_id),
        ("kv", "Gerado em", now.strftime("%d/%m/%Y %H:%M UTC")),
        ("kv", "Escopo", scope),
        ("kv", "Decisões", str(len(records))),
        ("kv", "Conteúdo (SHA-256)", sha),
        ("space",), ("p", NOTE), ("rule",)]
    for rec in records:
        blocks += [("h2", f"{_d(rec['created_at'])} · {rec['board_name']} · {rec['verdict_label']}"),
                   ("kv", "Identificador", rec["decision_id"])]
        if rec.get("question"):
            blocks.append(("kv", "Pergunta", rec["question"]))
        if rec.get("person_text"):
            blocks.append(("kv", "Texto aprovado pelo conselho", rec["person_text"]))
        blocks += [("kv", "Fundamentação", rec.get("rationale")),
                   ("kv", "Registrada por", rec.get("recorded_by") +
                    (f" ({rec['recorded_role']})" if rec.get("recorded_role") else "")),
                   ("kv", "Responsável", rec.get("owner")),
                   ("kv", "Adotada pelo conselho",
                    f"sim, em {_d(rec['board_at'])}" if rec.get("board_adopted") else "não registrado")]
        res = rec.get("outcome_label") or "pendente"
        if rec.get("outcome_at") and res != "pendente":
            res += f", em {_d(rec['outcome_at'])}"
        if rec.get("outcome_note"):
            res += f" — {rec['outcome_note']}"
        blocks += [("kv", "Resultado", res),
                   ("kv", "Revisão", f"{_d(rec.get('review_at'))} ({rec.get('status_label')})"),
                   ("kv", "Referência do item", rec.get("evidence_ref"))]
        prem = rec.get("premises") or []
        if prem:
            blocks.append(("kv", "Premissas", str(len(prem))))
            blocks += [("p", "- " + str(p.get("text")) + (f" (acompanha: {p['watch']})" if p.get("watch") else ""))
                       for p in prem]
        srcs = rec.get("sources") or []
        if srcs:
            blocks.append(("kv", "Fontes", str(len(srcs))))
            blocks += [("p", "- " + " · ".join(x for x in (s.get("source"), s.get("as_of"), s.get("url")) if x))
                       for s in srcs]
        blocks.append(("rule",))
    return blocks


def to_pdf(records: list[dict[str, Any]], *, export_id: str, sha: str, scope: str,
           now: _dt.datetime | None = None) -> bytes:
    from src.dashboard import pdf_lite

    now = now or _dt.datetime.now(_dt.timezone.utc)
    return pdf_lite.render(pdf_blocks(records, export_id=export_id, sha=sha, scope=scope, now=now),
                           title=f"Registro de decisões {export_id}",
                           footer=f"Onça Setorial · Registro de decisões · {export_id} · sha256 {sha[:16]}",
                           now=now)


_ACTIONS = {"record_decision": "registrada", "set_outcome": "resultado", "set_board_adoption": "adoção pelo conselho",
            "rollback": "valor restaurado", "export": "exportada",
            "hand_over": "passagem de responsável", "move": "movida para a conta da empresa",
            "set_assumptions": "premissas definidas", "grounds_changed": "fundamentos mudaram",
            "review_grounds": "mudança de fundamentos revista"}


def history_rows(entries: Iterable[dict[str, Any]], *, tenant: str, viewer: str | None) -> list[dict[str, Any]]:
    """The decision's journal, oldest first, in plain words; rejected writes are left out."""
    out = []
    me = member_label(viewer, tenant=tenant) if viewer else None
    for e in entries or []:
        det = e.get("detail") or {}
        if det.get("rejected") is not None:
            continue
        action = str(e.get("action") or "")
        out.append({"at": str(e.get("ts") or "").split("#", 1)[0],
                    "what": _ACTIONS.get(action, action),
                    "field": det.get("field"),
                    "new": det.get("new") if det.get("field") != "board_adopted" else bool(det.get("new")),
                    "before": det.get("before"),
                    "format": det.get("format"),
                    "role": ROLE_LABELS.get(str(det.get("role") or "")),
                    "by": ("você" if det["by"] == me else det["by"]) if det.get("by")
                    else member_label(det.get("actor"), tenant=tenant, viewer=viewer) if det.get("actor") else None})
    return sorted(out, key=lambda h: h["at"])
