"""#397 M4: the "elevated-risk band" panel on the Risk board (officer ``risk``), per request.

The scores (``risk/early_warning/latest.json`` in the PRIVATE digests bucket, written by
``src/ml/ew_job.py``) never enter the shared ``feed.json``: that file is copied into the public
entry and sample feeds, the MCP server, push and the board pack. Instead ``GET /api/feed``
attaches this panel to ONE authenticated tenant's already-scoped feed, and only when:

1. the kill switch ``ONCA_EARLY_WARNING_LIVE`` is on;
2. the tenant id is on ``ONCA_EARLY_WARNING_TENANTS`` (explicit allowlist; owner sign-off per
   tenant, #397). Cognito-group users with no tenant row never qualify;
3. the tier is a full one (never ``entry`` or ``group``);
4. a scored institution is inside the tenant's own scope (``entity_attrs`` of the scoped feed).

Wording (defamation guard, #397): a statistical risk band from public COSIF and IF.data figures,
ranked against every scored institution of the same base month; never a statement about an
institution. The model's own disclaimer is shown verbatim, with the model version and the
out-of-time evaluation with its 95% confidence intervals. No CNPJ and no raw BCB name leave
the server: the row uses the tracked entity's own label. Only the ``elevated`` and ``watch``
bands are listed; ``baseline`` is counted only.
"""
from __future__ import annotations

import os
from typing import Any

LATEST_KEY = "risk/early_warning/latest.json"
SCHEMA = "onca/early-warning-scores/v1"
LISTED = ("elevated", "watch")
FULL_TIERS_EXCLUDED = frozenset({"entry", "group", "individual"})
BAND_PT = {"elevated": "Elevada", "watch": "Observação", "baseline": "Base"}
DRIVER_PT = {
    "size": "porte",
    "capital (equity/assets)": "capital (PL/ativo)",
    "balance-sheet mix": "composição do balanço",
    "liquidity (cash/assets)": "liquidez (caixa/ativo)",
    "Basileia ratio": "índice de Basileia",
}
_CHANGE_PT = {"1-year": "variação em 1 ano", "1-quarter": "variação no trimestre"}
# #404: the balance-sheet line names behind ew_serve.GROWTH_LINES, in Portuguese.
_LINE_PT = {"assets": "ativo total", "credit": "carteira de crédito", "deposits": "depósitos",
            "equity": "patrimônio líquido"}
_MONTHS_PT = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")
TITLE = "Alerta antecipado: faixa estatística de risco"
WORDING = ("Faixa estatística calculada por modelo a partir de dados públicos do Banco Central "
           "(COSIF e IF.data). Ordena as instituições pela probabilidade modelada de entrar em "
           "regime de resolução do BCB em 12 meses. Não é uma afirmação sobre nenhuma instituição.")


def _truthy(v: str | None) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes")


def allowed_tenants(env: dict[str, str] | None = None) -> frozenset[str]:
    env = os.environ if env is None else env
    return frozenset(t.strip() for t in str(env.get("ONCA_EARLY_WARNING_TENANTS") or "").split(",") if t.strip())


def enabled_for(tenant_id: str | None, tier: str | None, env: dict[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if not _truthy(env.get("ONCA_EARLY_WARNING_LIVE")) or not tenant_id:
        return False
    if (tier or "") in FULL_TIERS_EXCLUDED:
        return False
    return tenant_id in allowed_tenants(env)


def driver_pt(name: str) -> str:
    if name in DRIVER_PT:
        return DRIVER_PT[name]
    for en, pt in _CHANGE_PT.items():
        if name.startswith(en + " change in "):
            line = name.split(" change in ", 1)[1]
            return f"{pt}: {_LINE_PT.get(line, line)}"
    return name


def month_label(base_month: Any) -> str | None:
    """202606 -> "jun/2026" (#404: the raw YYYYMM code read as a typo)."""
    s = str(base_month or "")
    if len(s) == 6 and s.isdigit() and 1 <= int(s[4:]) <= 12:
        return f"{_MONTHS_PT[int(s[4:]) - 1]}/{s[:4]}"
    return None


def _ci(m: dict[str, Any], key: str) -> list[float] | None:
    v = (m.get("ci95") or {}).get(key)
    return [round(float(x), 3) for x in v] if isinstance(v, (list, tuple)) and len(v) == 2 else None


def panel(doc: dict[str, Any] | None, scoped: dict[str, Any]) -> dict[str, Any] | None:
    """The panel for one tenant's scoped feed, or None (bad/absent doc, nothing in scope)."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return None
    attrs = scoped.get("entity_attrs") or {}
    rows, counts = [], {b: 0 for b in BAND_PT}
    for eid, rec in (doc.get("records") or {}).items():
        if eid not in attrs or not isinstance(rec, dict):
            continue
        b = rec.get("band")
        if b not in counts:
            continue
        counts[b] += 1
        if b not in LISTED:
            continue
        a = attrs.get(eid) or {}
        p = rec.get("probability_12m")
        rows.append({
            "entity": eid,
            "label": a.get("label") or eid,
            "industries": list(a.get("industries") or []),
            "band": b, "band_label": BAND_PT[b],
            "probability_12m": round(float(p), 4) if isinstance(p, (int, float)) else None,
            "rank_share": round(float(rec["rank_share"]), 4) if isinstance(rec.get("rank_share"), (int, float)) else None,
            "drivers": [driver_pt(str(d.get("driver"))) for d in (rec.get("drivers") or [])
                        if isinstance(d, dict) and d.get("driver")][:3],
        })
    if not sum(counts.values()):
        return None
    rows.sort(key=lambda r: (LISTED.index(r["band"]), r["rank_share"] if r["rank_share"] is not None else 1.0))
    ev = doc.get("evaluation") or {}
    return {
        "title": TITLE, "wording": WORDING, "model_note": doc.get("note"),
        "base_month": doc.get("base_month"), "base_month_label": month_label(doc.get("base_month")),
        "horizon_months": doc.get("horizon_months"),
        "model_version": doc.get("model_version"), "feature_version": doc.get("feature_version"),
        "generated_at": doc.get("generated_at"), "scored_institutions": doc.get("scored_institutions"),
        "bands": {"elevated": "5% mais altos entre todas as instituições pontuadas no mês-base",
                  "watch": "entre 5% e 15%", "baseline": "demais"},
        "evaluation": {
            "window": ev.get("window"), "events": ev.get("events"),
            "recall_top5_events": ev.get("recall_top5_events"), "recall_top5_events_ci95": _ci(ev, "recall_top5_events"),
            "pr_auc_lift": ev.get("pr_auc_lift"), "pr_auc_lift_ci95": _ci(ev, "pr_auc_lift"),
        } if ev else None,
        "counts": counts, "rows": rows,
    }


def attach(scoped: dict[str, Any], doc: dict[str, Any] | None) -> bool:
    """Put the panel on ``executive.risk.panels.early_warning``; True when attached."""
    p = panel(doc, scoped)
    risk = ((scoped.get("executive") or {}).get("risk"))
    if p is None or not isinstance(risk, dict):
        return False
    risk.setdefault("panels", {})["early_warning"] = p
    agg = risk.get("by_industry")
    if isinstance(agg, dict):   # a separate count, never folded into the "sinais graves" hero
        for slug, a in agg.items():
            if isinstance(a, dict):
                a["n_ew_elevated"] = sum(1 for r in p["rows"] if r["band"] == "elevated"
                                         and (slug in ("__all__", None) or slug in r["industries"]))
    return True
