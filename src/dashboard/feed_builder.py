"""Aggregate per-narrative JSON objects into one static dashboard feed.

Stage B writes `narratives/{date}/{id}.json` to the digests bucket. This module
rolls the most recent window of those into a single `dashboard/feed.json` that
the static warroom UI fetches — feed items (sorted by threat), per-entity
timelines, and KPI rollups. No API/backend: the data changes once a day, so a
pre-built static file keeps cost at the CloudFront request floor (no idle cost).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from decimal import Decimal
from typing import Any, Callable
from urllib.parse import urlparse

import boto3

from src.dashboard.topics import topic_options, topics_of
from src.synth.narrative_guards import strip_internal_ids as _strip_internal_ids
from src.ingest import capital_social
from src.synth import card_brief, macro_correlate


def _strip_ids(text: str) -> str:
    return _strip_internal_ids(text)[0]


def _json_default(o: Any) -> Any:
    """Registry-derived fields (e.g. ESG ise_b3_weight_pct) arrive as DynamoDB
    Decimal; feed.json is JSON, so serialize Decimal as a plain number."""
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")

try:  # reuse the display-name map Stage B already maintains
    from src.synth.synthesize import ENTITY_LABELS
except Exception:  # pragma: no cover - dashboard must build even if synth import shifts
    ENTITY_LABELS = {}

try:  # recompute legacy (factor-less) scores through the current blended model
    from src.synth.candidates import score_from_lenses
except Exception:  # pragma: no cover - degrade to stored score if synth import shifts
    score_from_lenses = None

NARRATIVES_PREFIX = "narratives/"
# Published to the static site bucket root; index.html fetches "feed.json".
FEED_KEY = "feed.json"
# ADR 016 — the Entry Portal's scoped slice (entry-tier industries only). The Entry
# dashboard fetches THIS, never feed.json, so a higher-tier industry can't leak.
ENTRY_FEED_KEY = "feed.entry.json"
# E2 (#154) — the PUBLIC conversion sample. Credential-free, so it is a strict subset
# of the entry slice, not a second projection of the full feed. See derive_sample_feed.
SAMPLE_FEED_KEY = "feed.sample.json"
# #203: the BCB IF.data system ranking (ifdata_market) is banking-sector intelligence.
IFDATA_MARKET_SECTORS = frozenset({"banking", "investment-banking"})
# real-estate-funds is the one entry vertical that is BOTH ga_ready and not CCO-thin
# under the #117 sales-tier gate, so the sample can show real depth rather than a
# vertical we would not yet pitch. Overridable, but changing it should follow that
# measurement, not taste.
SAMPLE_INDUSTRY = "real-estate-funds"
SAMPLE_CARD_LIMIT = 12

try:  # single source of truth for the entry-tier vertical set (ADR 016)
    from src.dashboard.tenant_config import ENTRY_INDUSTRIES
except Exception:  # pragma: no cover - keep the feed buildable if the module shifts
    ENTRY_INDUSTRIES = ("agri-funds", "betting", "consorcio", "crypto", "real-estate-funds")

# ADR 015 §3 — per-entity expansion MOMENTUM. A weighted COUNT (never a 0–1 index)
# of expansion-lens narratives per entity over the feed window: the fastest-cadence
# "who's moving into the market" signal. The lens identifiers are the ones narratives
# actually carry (`n["lenses"]`), from src.synth.candidates.LENS_WEIGHT — new-entrant
# licensing (`entrants`), public/securities offerings (`ofertas`), new fund/class
# registrations (`funds`), daily fund flows (`inf_diario`), and Pix key activity
# (`pix`). New-entrant licensing + offerings are the strongest expansion tells, so they
# weigh 2; a routine fund/flow/Pix registration weighs 1. A narrative counts once, at
# the max weight among its expansion lenses (so a multi-lens card isn't double-counted).
# NOTE: hiring/LinkedIn velocity is deliberately NOT included — there is no such
# ingester (CLAUDE.md: LinkedIn only via a licensed aggregator, not built).
EXPANSION_LENS_WEIGHTS: dict[str, int] = {
    "entrants": 2,
    "ofertas": 2,
    "funds": 1,
    "inf_diario": 1,
    "pix": 1,
}
EXPANSION_LENSES = frozenset(EXPANSION_LENS_WEIGHTS)


def _momentum_weight(lenses: list[str] | None) -> int:
    """Expansion weight a single narrative contributes: the max weight over its
    expansion lenses (0 if it carries none), so a card is counted once, not per lens."""
    return max(
        (EXPANSION_LENS_WEIGHTS[l] for l in (lenses or []) if l in EXPANSION_LENS_WEIGHTS),
        default=0,
    )


# Below this many narratives over the window, an industry module aggregates too
# little to feel worth an add-on subscription — flagged so we don't sell a thin
# feed. Zero narratives while entities are tracked is a coverage_gap (worse).
LOW_VOLUME_NARRATIVES = 3


def _score(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def entity_label(entity: str | None) -> str:
    if not entity:
        return "—"
    return ENTITY_LABELS.get(entity) or _slug_label(str(entity))


# #400: a registry id with no curated label read as a slug fragment on the card title
# ("Agrogreen-Capital", "Vgia11", "Fidc"). Separators become spaces; a B3 ticker (4 letters +
# 1–2 digits) and the fund/legal-form acronyms are upper-cased; every other word is capitalised.
_TICKER_RE = re.compile(r"^[a-z]{4}\d{1,2}$")
_ACRONYMS = frozenset({"fidc", "fip", "fii", "fiagro", "fi", "fic", "sa", "s/a", "scd", "sep", "scfi",
                       "dtvm", "ctvm", "cvm", "bcb", "ip", "cfi", "ltda", "xp", "btg", "bb", "bv"})


def _slug_label(slug: str) -> str:
    words = [w for w in re.split(r"[-_\s]+", slug.strip()) if w]
    return " ".join(w.upper() if (_TICKER_RE.match(w.lower()) or w.lower() in _ACRONYMS) else
                    w if not w.islower() else w.capitalize() for w in words) or "—"


def display_label(entity: str | None, kind: str | None) -> str:
    """Headline label for a narrative — falls back to kind when entity-less."""
    if entity:
        return entity_label(entity)
    k = str(kind or "")
    if k.startswith("regulatory"):
        return "Regulatório"
    if k.startswith("competitor"):
        return "Sinal de concorrente"
    return "Sinal de mercado"


def subject_label(n: dict[str, Any]) -> str:
    """Headline for a card — the entity, or the non-entity subject (ADR 003 Wave 1
    theme/instrument/set axes) so entity-less cards still title legibly."""
    if n.get("incident_title"):
        return f"Incidente · {n['incident_title']}"
    if n.get("pair_label"):
        return f"Relacional · {n['pair_label']}"
    if n.get("entity"):
        return display_label(n.get("entity"), n.get("kind"))
    if n.get("theme_display"):
        return f"Tema · {n['theme_display']}"
    if n.get("instrument_label"):
        return f"Regulatório · {n['instrument_label']}"
    if n.get("cohort_label"):
        return f"Setor · {n['cohort_label']}"
    if n.get("hub"):
        return f"Ecossistema · {n['hub']}"
    return display_label(None, n.get("kind"))


def _source_of(citation: dict[str, Any]) -> str | None:
    """Best-effort source label for a citation (explicit source or URL host)."""
    src = citation.get("source")
    if src:
        return str(src)
    url = citation.get("url")
    if isinstance(url, str) and url.startswith("http"):
        host = urlparse(url).netloc
        return host or None
    return None


def build_industry_volume(
    items: list[dict[str, Any]],
    industry_map: dict[str, list[str]] | None,
    industry_meta: dict[str, dict[str, Any]] | None,
    *,
    latest: str | None,
) -> list[dict[str, Any]]:
    """Per-industry narrative VOLUME + coverage over the window.

    Attributes each feed item to the industry module(s) of the entities it names
    (via ``industry_map``), counting each narrative once per touched industry.
    Answers the packaging question: does an industry add-on actually aggregate
    signals, or would a subscriber see an empty feed?

    - ``entities``: distinct tracked entities in this module (concentration).
    - ``narratives``/``alerts``/``peak_score``: signal volume in the window.
    - ``covered``: produced at least one narrative.
    - ``low_volume``: produced some, but below the worth-selling floor.
    - ``coverage_gap``: entities are tracked yet zero narratives surfaced — a
      module we'd bill for that went silent this window (a gap to investigate).
    """
    industry_map = industry_map or {}
    industry_meta = industry_meta or {}

    # Concentration: tracked entities per module (registry side).
    ent_count: dict[str, int] = {}
    for inds in industry_map.values():
        for slug in inds:
            ent_count[slug] = ent_count.get(slug, 0) + 1

    # Volume: narratives per module (narrative side).
    vol: dict[str, dict[str, Any]] = {}

    def bucket(slug: str) -> dict[str, Any]:
        return vol.setdefault(
            slug,
            {"narratives": 0, "narratives_latest": 0, "alerts": 0,
             "peak_score": 0.0, "active": set()},
        )

    for x in items:
        ents = set(x.get("entities") or [])
        if x.get("entity"):
            ents.add(x["entity"])
        touched: dict[str, set[str]] = {}
        for ent in ents:
            for slug in industry_map.get(ent, []):
                touched.setdefault(slug, set()).add(ent)
        for slug, slug_ents in touched.items():
            b = bucket(slug)
            b["narratives"] += 1
            if x["date"] and x["date"] == latest:
                b["narratives_latest"] += 1
            if x.get("is_alert"):
                b["alerts"] += 1
            b["peak_score"] = max(b["peak_score"], x.get("threat_score") or 0.0)
            b["active"].update(slug_ents)

    slugs = set(industry_meta) | set(ent_count) | set(vol)
    out: list[dict[str, Any]] = []
    for slug in slugs:
        meta = industry_meta.get(slug) or {}
        b = vol.get(slug) or {}
        narratives = int(b.get("narratives", 0))
        entities = ent_count.get(slug, 0)
        out.append(
            {
                "slug": slug,
                "display_name": meta.get("display_name") or slug.replace("-", " ").title(),
                "tier": meta.get("tier"),
                "entities": entities,
                "active_entities": len(b.get("active", ())),
                "narratives": narratives,
                "narratives_latest": int(b.get("narratives_latest", 0)),
                "alerts": int(b.get("alerts", 0)),
                "peak_score": round(float(b.get("peak_score", 0.0)), 1),
                "covered": narratives > 0,
                "low_volume": 0 < narratives < LOW_VOLUME_NARRATIVES,
                "coverage_gap": entities > 0 and narratives == 0,
            }
        )
    out.sort(key=lambda r: (r["narratives"], r["entities"], r["slug"]), reverse=True)
    return out


# #117: sales-tier thresholds that reproduce the 2026-09-12 manual readiness pass
# (docs/2026-09-11-adr-launch-readiness.md, "Coverage-gated GA sector list") exactly —
# maturity>=70 caught banking/fintech/investment-banking and nothing else; narratives<10
# caught closed-pension/securitization/private-markets (private-markets scores a moderate
# 46 on maturity but has only 5 narratives, so maturity alone would have missed it).
_SALES_TIER_GA_MATURITY = 70
_SALES_TIER_NOT_READY_NARRATIVES = 10
# CCO reads as "insufficient signal" below this — banking/fintech (13 reputation rows each)
# are the only sectors meaningfully above it; everything else sits at 0-4.
_SALES_TIER_CCO_MIN_REPUTATION = 5


def _apply_sales_tiers(feed: dict[str, Any]) -> None:
    """Tag each `feed["industries"]` row with `sales_tier` (ga_ready/adequate/not_ready) and a
    `sales_tier_cco_thin` flag, derived from the officer-block numbers `executive.build_executive`
    already computed above (`cpo.by_industry[].maturity`/`narratives`, `cco.by_industry[].
    n_integrity`/`n_rep`) — so the tier list is READ, not re-derived from memory or a stale doc
    snapshot every time someone needs to know which sectors can be pitched today (issue #117)."""
    cpo_by = (((feed.get("executive") or {}).get("cpo") or {}).get("by_industry") or {})
    cco_by = (((feed.get("executive") or {}).get("cco") or {}).get("by_industry") or {})
    for row in feed.get("industries") or []:
        slug = row.get("slug")
        cpo = cpo_by.get(slug) or {}
        cco = cco_by.get(slug) or {}
        maturity = cpo.get("maturity") or 0
        narratives = cpo.get("narratives", row.get("narratives", 0))
        if maturity >= _SALES_TIER_GA_MATURITY:
            tier = "ga_ready"
        elif narratives < _SALES_TIER_NOT_READY_NARRATIVES:
            tier = "not_ready"
        else:
            tier = "adequate"
        row["sales_tier"] = tier
        row["sales_tier_maturity"] = maturity
        row["sales_tier_cco_thin"] = (
            int(cco.get("n_integrity") or 0) == 0
            and int(cco.get("n_rep") or 0) < _SALES_TIER_CCO_MIN_REPUTATION
        )


_FOCUS_LABELS = {"IPCA": "IPCA", "Selic": "Selic", "PIB Total": "PIB", "Câmbio": "Câmbio (R$/US$)"}


def _is_recent(iso_date: str | None, *, days: int) -> bool:
    try:
        return (dt.date.today() - dt.date.fromisoformat(str(iso_date)[:10])).days <= days
    except (TypeError, ValueError):
        return False


def build_macro(
    macro: dict[str, Any] | None, gdelt_macro: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Turn the digest's macro slice into the standalone Macro-panel payload:
    current Selic + last Copom decision, and the Focus medians with WoW shifts.
    A recent Copom decision or a notable Focus shift becomes an alert card.

    ``gdelt_macro`` (O3, #138) is GDELT's macro-theme headlines (Fed/rates/forex/
    funds) — entity-less by design, so it does NOT become a narrative/card like
    everything else in the feed. Product-strategy call: this is global backdrop
    context, never a standalone reading surface (every buyer already has a
    Bloomberg terminal for Fed headlines) — it only earns its place as a thin
    modifier on the ONE panel every officer already shares. Capped to 5 and
    trimmed to just what a header strip needs; the full daily set lives in
    ``lambda-digests/gdelt_macro/{date}.json`` for anything that wants more.
    """
    macro = macro or {}
    selic = macro.get("selic") or None
    focus = [f for f in (macro.get("focus") or []) if f.get("median") is not None]
    cards: list[dict[str, Any]] = []

    if selic:
        d = selic.get("last_decision") or {}
        recent = _is_recent(d.get("date"), days=12)
        arrow = {"alta": "↑", "baixa": "↓"}.get(d.get("direction"), "→")
        if d.get("direction") in ("alta", "baixa"):
            detail = (
                f"Copom {'elevou' if d['direction'] == 'alta' else 'reduziu'} a Selic "
                f"em {abs(int(d.get('bps') or 0))} bps ({d.get('previous')}% → {d.get('value')}%) "
                f"em {d.get('date')}."
            )
        else:
            detail = f"Copom manteve a Selic em {selic.get('current')}% (última mudança em {d.get('date')})."
        cards.append({
            "kind": "selic",
            "title": f"Selic {selic.get('current')}% a.a. {arrow}",
            "detail": detail,
            "is_alert": recent,
            "as_of": selic.get("as_of"),
        })

    # Focus: one card per indicator/year with a notable WoW shift (threshold by
    # indicator scale). PIB/Câmbio move on a larger scale than IPCA/Selic.
    thresh = {"IPCA": 0.05, "Selic": 0.05, "PIB Total": 0.1, "Câmbio": 0.03}
    for f in focus:
        delta = f.get("delta")
        if delta is None or abs(delta) < thresh.get(f["indicator"], 0.05):
            continue
        up = delta > 0
        cards.append({
            "kind": "focus",
            "title": f"Focus: {_FOCUS_LABELS.get(f['indicator'], f['indicator'])} {f['ref_year']} → {f['median']}%",
            "detail": (
                f"Mediana das expectativas {'subiu' if up else 'caiu'} "
                f"{abs(delta):+.2f} p.p. na semana (para {f['ref_year']})."
            ),
            "is_alert": False,
            "as_of": f.get("date"),
        })

    headlines = [
        {"title": h.get("title"), "url": h.get("url"), "publisher": h.get("publisher"), "date": h.get("date")}
        for h in (gdelt_macro or [])
        if isinstance(h, dict) and h.get("title") and h.get("url")
    ][:5]
    return {"selic": selic, "focus": focus, "cards": cards, "gdelt_macro": headlines}


#: entity_attrs[eid][THREAT_HISTORY_KEY] = {"mean", "n", "from", "to"}: the entity's mean threat
#: (0–100, executive scale) over the days BEFORE the feed window. It rides on entity_attrs so
#: every per-tenant projection scopes it with the entity (by_key), and the Entry projection
#: drops it. Read by executive._momentum for the Mapa Competitivo trajectory
#: (``prior_momentum``: where the dot sat a week ago).
THREAT_HISTORY_KEY = "threat_w3"


def _threat_100(v: Any) -> float:
    t = _score(v)
    return t * 100 if t <= 1 else t


def _attach_threat_history(entity_attrs: dict[str, Any] | None,
                           history: list[dict[str, Any]] | None,
                           canon: dict[str, str]) -> dict[str, Any] | None:
    """A copy of entity_attrs with THREAT_HISTORY_KEY on every REGISTERED entity that has
    narratives in ``history``. Never adds an entity the registry does not hold."""
    if not entity_attrs or not history:
        return entity_attrs
    acc: dict[str, list[Any]] = {}
    for n in history:
        if not isinstance(n, dict):
            continue
        x = _project_item(n)
        _canonicalize_item(x, canon)
        e = x.get("entity")
        # radar-backed cards are skipped by executive._cards (#371–#375): the prior window must
        # average the same card set, or prior_momentum compares two different populations
        if not e or e not in entity_attrs or not x.get("date") or x.get("radar_backed"):
            continue
        a = acc.setdefault(e, [0.0, 0, x["date"], x["date"]])
        a[0] += _threat_100(x.get("threat_score"))
        a[1] += 1
        a[2], a[3] = min(a[2], x["date"]), max(a[3], x["date"])
    if not acc:
        return entity_attrs
    out = dict(entity_attrs)
    for e, (tot, n, d0, d1) in acc.items():
        out[e] = {**(out[e] or {}), THREAT_HISTORY_KEY: {"mean": round(tot / n, 2), "n": n, "from": d0, "to": d1}}
    return out


def _days_to(deadline: Any, fallback: Any = None) -> int | None:
    """Days from today (UTC) to an ISO ``deadline``; the stored count when unparseable."""
    if not deadline:
        return fallback if isinstance(fallback, int) else None
    try:
        return (dt.date.fromisoformat(str(deadline)[:10]) - dt.date.today()).days
    except ValueError:
        return fallback if isinstance(fallback, int) else None


def _project_item(n: dict[str, Any]) -> dict[str, Any]:
    """Project one narrative (or thread card) into a feed item — one shared schema."""
    # Legacy narratives (persisted before threat_factors) carry a stale, saturated
    # score from a superseded heuristic. Recompute through the current blended model
    # from their recorded lenses so they rank on one scale; new narratives (which
    # already have factors) are untouched. Non-destructive — display only.
    tfactors = n.get("threat_factors") or {}
    if tfactors or score_from_lenses is None or not n.get("lenses"):
        tscore = _score(n.get("threat_score"))
    else:
        tscore, tfactors = score_from_lenses(n.get("lenses"), bool(n.get("is_alert")))
    return {
        "id": n.get("id"),
        # date = run_date (when surfaced) — drives sort/window/timeline; data_date =
        # source age ("dados de"). Legacy objects with no run_date fall back to as_of.
        "date": (n.get("run_date") or n.get("as_of") or "")[:10],
        # run_at = BRT timestamp of the run that last changed this narrative.
        "run_at": n.get("run_at") or "",
        "data_date": (n.get("as_of") or n.get("run_date") or "")[:10],
        "kind": n.get("kind"),
        # ADR 003: narrative-type facets. Cross-sectional cards carry no axis
        # (implicitly "cross_sectional"); derived axes set them so the UI can filter
        # and flag inference. is_inference => label, not fact.
        "axis": n.get("axis"),
        "subject_type": n.get("subject_type"),
        "is_inference": bool(n.get("is_inference")),
        "direction": n.get("direction"),
        "entity": n.get("entity"),
        "entity_label": display_label(n.get("entity"), n.get("kind")),
        # subject_label headlines non-entity axes (theme/instrument/set/incident) so
        # they don't render blank; swot_hint + deadline carry Wave 1 axis payload.
        "subject_label": subject_label(n),
        "swot_hint": n.get("swot_hint"),
        "deadline": n.get("deadline"),
        # #378: recount from the date at feed-build time; the card's own count froze when it
        # was written and the card lives 14 days in the window.
        "days_to_deadline": _days_to(n.get("deadline"), n.get("days_to_deadline")),
        "deadline_source": n.get("deadline_source"),
        "deadline_cue": n.get("deadline_cue"),
        # thread payload (Wave 2): status + development count + reg-lifecycle stage.
        "status": n.get("status"),
        # ADR 009: regulatory change intelligence — Phase A change list + §3 LLM record.
        "n_changes": n.get("n_changes"),
        "changes": n.get("changes") or [],
        "change_record": n.get("change_record"),
        "consolidated": n.get("consolidated"),   # #294: BCB consolidated text (version, amendments)
        "n_developments": n.get("n_developments"),
        "latest_dev_id": n.get("latest_dev_id"),      # thread: the card its latest dev shows
        "latest_dev_date": n.get("latest_dev_date"),
        "current_stage": n.get("current_stage"),
        # #371–#375: the card's gate passed only with CPO-radar (YouTube) evidence — the
        # executive panels skip it (synth/executive._cards); the feed and SWOT keep it.
        "radar_backed": bool(n.get("radar_backed")),
        "pattern": n.get("pattern"),  # behavioral axis: drumbeat / multi_front
        "relation": n.get("relation"),  # relational axis: co_mention / convergence / dispute
        "horizon_days": n.get("horizon_days"),  # predictive axis: forecast window
        "hub": n.get("hub"),  # ecosystem axis: the infrastructure hub
        "n_dependents": n.get("n_dependents"),  # ecosystem axis: exposed count
        "entities": n.get("entities") or [],
        # A card's self-declared industries (e.g. regulatory instrument cards, #51 nexus).
        # Entity-bearing cards get this overwritten by the ADR-017 denorm below; subject
        # cards with no entities keep their own affected cohort.
        "industries": n.get("industries") or [],
        # ADR 009 / #70: the affected DOMAIN drives recall-first SCOPING for entity-less reg
        # cards; `affected_industries` is the PRECISE cohort kept for display (chips).
        "domain": n.get("domain"),
        "affected_industries": n.get("affected_industries") or [],
        # #195: where the cohort came from ("federal_acts" = the act's own classification) +
        # cross-industry compliance tags (AML) — not industries.
        "industries_source": n.get("industries_source"),
        "compliance_tags": n.get("compliance_tags") or [],
        # the acts a fused regulatory card restates (ref + ingest-time industries): the
        # scoping fallback in _card_industries reads them, so they must survive projection
        "source_acts": [{"ref": a.get("ref"), "industries": a.get("industries") or []}
                        for a in (n.get("source_acts") or []) if isinstance(a, dict)],
        "lenses": n.get("lenses") or [],
        # ADR #34 Phase 2: coarse topic rollup (from lenses+axis) for the dashboard
        # topic filter + agent grounding boost. Derived here so no synth/backfill.
        "topics": topics_of(n),
        "is_alert": bool(n.get("is_alert")),
        "threat_score": tscore,
        "threat_factors": tfactors,
        "threat_score_note": n.get("threat_score_note"),
        # #417: three short parts; only emitted while the switch is on (card_brief.finish)
        **({"brief": n.get("brief"), "index_facts": {k: n[k] for k in ("days_since_last", "mean_gap_days") if k in n}}
           if card_brief.enabled() else {}),
        # #280: published narratives restated internal source keys ("código CVM
        # cvm:fiagro:…:pl") — stripped here too, so stored narratives are clean on the next build.
        "narrative": _strip_ids(n.get("narrative") or ""),
        "citations": [c for c in (n.get("citations") or []) if isinstance(c, dict)],
        "source_ids": n.get("source_ids") or [],
        "mode": n.get("mode"),
        # ADR 006: frameworks this narrative updated (evidence-matched) -> on-card strips.
        "fw_updates": n.get("fw_updates") or {},
    }


# ADR 016 — the Entry Portal is scoped on TWO dimensions: industry AND depth. These are
# the DEEP, derived analytical axes (ADR 003 Waves 2–3: inferences, not public-filing
# facts) that must not surface in the shallow Entry feed.
_DEEP_AXES = {"relational", "predictive", "ecosystem", "operatives", "operative", "behavioral"}


def _is_shallow_card(c: dict[str, Any]) -> bool:
    """A shallow public-filing card (fact), not a derived-axis inference. Entry keeps
    only these (issue #44); the deep axes (relational/predictive/ecosystem/behavioral/
    operatives) are dropped from the entry slice."""
    if c.get("is_inference"):
        return False
    if str(c.get("axis") or "").lower() in _DEEP_AXES:
        return False
    if c.get("relation") or c.get("horizon_days") is not None or c.get("hub") or c.get("pattern"):
        return False
    return True


def _regulatory_coverage() -> dict[str, Any]:
    """#2 CVM/BCB regulated-segment coverage scan (best-effort; {} on failure)."""
    try:
        from src.ingest import reg_coverage
        return reg_coverage.coverage_report()
    except Exception as exc:  # pragma: no cover - best-effort, never break the feed
        print(f"Warning: regulatory coverage unavailable: {exc}")
        return {}


def _canonical_map(entity_attrs: dict[str, Any] | None) -> dict[str, str]:
    """{duplicate_id -> surviving_id} from the registry's `canonical_id` (see
    `entity_registry.set_canonical_id`). Chains are followed to their end so a merge of a
    merge still resolves; a cycle (which the setter refuses, but a legacy row could carry)
    is dropped rather than followed, so a corrupt row can never hang the feed build."""
    attrs = entity_attrs or {}
    out: dict[str, str] = {}
    for eid, a in attrs.items():
        target = (a or {}).get("canonical_id")
        if not target or target == eid:
            continue
        seen, cur, ok = {eid}, str(target), True
        while True:
            if cur in seen:            # loops back on itself — unusable, drop the merge
                ok = False
                break
            seen.add(cur)
            nxt = (attrs.get(cur) or {}).get("canonical_id")
            if not nxt or str(nxt) == cur:
                break                  # cur is the end of the chain: the survivor
            cur = str(nxt)
        if ok:
            out[eid] = cur
    return out


def _fold_ids(ids: list[Any], canon: dict[str, str]) -> list[Any]:
    """An id list onto surviving ids, de-duplicated, first occurrence's position kept."""
    seen: set[Any] = set()
    out = []
    for e in ids:
        e2 = canon.get(e, e) if isinstance(e, str) else e
        if e2 not in seen:
            seen.add(e2)
            out.append(e2)
    return out


def _canonicalize_item(item: dict[str, Any], canon: dict[str, str]) -> None:
    """Rewrite a feed item's entity references to their surviving ids, in place.

    Covers `swot_hint.entities` too: a thematic/cohort card lists every participating id
    there, so a twin pair showed up as two participants (`itau` + `itau-unibanco`) and the
    SWOT store filed the same O/T bullet under both. The hint is replaced, not mutated —
    it is shared with the source narrative."""
    if not canon:
        return
    ent = item.get("entity")
    if ent and ent in canon:
        item["entity"] = canon[ent]
        item["entity_label"] = display_label(canon[ent], item.get("kind"))
    if item.get("entities"):
        item["entities"] = _fold_ids(item["entities"], canon)
    hint = item.get("swot_hint")
    if isinstance(hint, dict) and isinstance(hint.get("entities"), list):
        item["swot_hint"] = {**hint, "entities": _fold_ids(hint["entities"], canon)}


def _fin_rank(row: dict[str, Any], survivor: str) -> tuple[Any, ...]:
    """Which of several financial statements folding onto one survivor represents it.

    Consolidated beats individual, then the larger revenue: a holding's consolidated
    statement already contains its operating bank's, so the larger one is the group and
    the smaller one is a part of it. Then the newer period, then the survivor's own row."""
    try:
        rev = float(row.get("revenue") or 0)
    except (TypeError, ValueError):
        rev = 0.0
    return (row.get("basis") == "consolidated", rev, str(row.get("period") or ""),
            row.get("entity_id") == survivor)


def _canonicalize_financials(rows: list[dict[str, Any]] | None,
                             canon: dict[str, str]) -> list[dict[str, Any]]:
    """Fold CVM financial statements onto surviving ids: ONE statement per institution.

    `market_structure` (product_intel R3) sums `revenue` per industry and takes the top row
    as the leader, and BCG positions read the same rows, so a twin id here meant the banking
    leader rendered as `itau-unibanco` (#377). Two statements folding onto one survivor are
    never summed — they are a holding and its own bank (different CNPJs, one consolidating
    the other) or the same filing matched twice; adding them double counts the group. The
    representative is picked by `_fin_rank`; the others are dropped. Rows keep their order.
    """
    if not rows or not canon:
        return list(rows or [])
    best: dict[str, int] = {}
    for i, r in enumerate(rows):
        eid = r.get("entity_id") if isinstance(r, dict) else None
        if not eid:
            continue
        tgt = canon.get(eid, eid)
        j = best.get(tgt)
        if j is None or _fin_rank(r, tgt) > _fin_rank(rows[j], tgt):
            best[tgt] = i
    keep = {i: tgt for tgt, i in best.items()}
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        eid = r.get("entity_id") if isinstance(r, dict) else None
        if not eid:
            out.append(r)
        elif i in keep:
            out.append(r if r["entity_id"] == keep[i] else {**r, "entity_id": keep[i]})
    return out


def _canonicalize_sector_events(events: list[dict[str, Any]] | None,
                                canon: dict[str, str]) -> list[dict[str, Any]]:
    """Fold each #177 sector event's affected `entities` onto surviving ids, de-duplicated.

    The roster is every entity_attrs row of the industry, twins included, so a banking
    event listed `itau` AND `itau-unibanco` and its `n_affected` counted one bank twice.
    `n_affected` is recounted only where it was the roster size (an event built without a
    roster keeps whatever count it carried)."""
    if not events or not canon:
        return list(events or [])
    out = []
    for ev in events:
        ents = ev.get("entities") if isinstance(ev, dict) else None
        if not isinstance(ents, list) or not any(e in canon for e in ents if isinstance(e, str)):
            out.append(ev)
            continue
        folded = _fold_ids(ents, canon)
        ev2 = {**ev, "entities": folded}
        if ev.get("n_affected") == len(ents):
            ev2["n_affected"] = len(folded)
        out.append(ev2)
    return out


def _canonicalize_map(m: dict[str, Any] | None, canon: dict[str, str]) -> dict[str, Any]:
    """Re-key an entity-keyed side map (financials, market share, …) onto surviving ids.

    #151: every one of these maps is keyed by whichever id its *ingester* resolved to,
    while the entity cards are keyed by the canonical id. When an institution's financials
    land on the duplicate half of a merged pair — which is the normal case, because the
    CNPJ lives on the discovered twin and the curated brand is the survivor — the card
    looks up its own id, misses, and silently shows no financials at all.

    This was masked until now: `bcb_resultados.merge` was append-only, so the store still
    held a stale record under the old id as well and the lookup happened to hit. Fixing
    that eviction removed the mask, so the re-keying has to be explicit.

    An existing entry for the surviving id always wins over one inherited from a duplicate.
    """
    if not m or not canon:
        return dict(m or {})
    out: dict[str, Any] = {}
    for eid, v in m.items():
        out.setdefault(canon.get(eid, eid), v)
    for eid, v in m.items():          # the survivor's own row is authoritative
        if eid not in canon:
            out[eid] = v
    return out


def _bullet_key(b: Any) -> Any:
    """Identity of a framework bullet for de-duplication: (dimension, whitespace/case-folded
    text). Two twins of one institution often carry the SAME templated thesis."""
    if not isinstance(b, dict):
        return id(b)
    return (b.get("dimension"), " ".join(str(b.get("text") or "").split()).casefold())


def _canonicalize_frameworks(m: dict[str, Any] | None, canon: dict[str, str],
                             entity_attrs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Re-key a curated framework map ({entity: [bullets]} or the SWOT belief index
    {entity: {dimensions: {S: [...]}, counts, label}}) onto surviving ids, MERGING.

    The framework drafters group narratives by whatever id the resolver handed out, so a
    merged twin (`itau-unibanco` -> `itau`) ends up with its own Ansoff/BCG/Four Corners
    theses. Shipped as-is, the /exec growth grids drew one bank twice in one quadrant
    ("Itaú" + "Itau Unibanco", "Banco Pan" + "Pan"), breaking cross-grid highlighting and
    inflating entity counts (#377). `_canonicalize_map`'s first-wins `setdefault` is wrong
    here — it would silently drop the twin's bullets — so lists are concatenated: the
    survivor's own bullets first, then the twin's, identical (dimension, text) collapsed.
    """
    if not m or not canon:
        return dict(m or {})
    attrs = entity_attrs or {}
    out: dict[str, Any] = {}
    for eid in sorted(m, key=lambda e: e in canon):      # survivors' own rows first
        v, tgt = m[eid], canon.get(eid, eid)
        if isinstance(v, list):
            cur = out.setdefault(tgt, [])
            seen = {_bullet_key(b) for b in cur}
            for b in v:
                k = _bullet_key(b)
                if k not in seen:
                    seen.add(k)
                    cur.append(b)
        elif isinstance(v, dict) and isinstance(v.get("dimensions"), dict):   # SWOT index
            if tgt not in out:
                out[tgt] = {**v, "dimensions": {d: list(bl or [])
                                                for d, bl in v["dimensions"].items()}}
            else:
                dims = out[tgt]["dimensions"]
                for d, bl in v["dimensions"].items():
                    dst = dims.setdefault(d, [])
                    seen = {_bullet_key({"text": b.get("text")}) for b in dst
                            if isinstance(b, dict)}
                    dst.extend(b for b in (bl or []) if isinstance(b, dict)
                               and _bullet_key({"text": b.get("text")}) not in seen)
            if tgt != eid:        # only an entry that absorbed a twin is relabelled/recounted
                rec = out[tgt]
                rec["entity"] = tgt
                rec["label"] = (attrs.get(tgt) or {}).get("label") or rec.get("label")
                rec["counts"] = {d: sum(1 for b in bl if isinstance(b, dict)
                                        and b.get("status", "active") == "active")
                                 for d, bl in rec["dimensions"].items()}
        else:
            out.setdefault(tgt, v)
    return out


def _build_groups(entity_attrs: dict[str, Any] | None) -> dict[str, list[str]]:
    """ADR 017 corporate groups: {parent_id: sorted[child sub-entity ids]} from the
    entities' `parent` links. Only parents that are themselves tracked are kept.

    Both ends run through the `canonical_id` map first (#151). A `parent` is written once,
    at discovery, and never revisited — so when the parent is later merged away as a
    duplicate the child keeps pointing at the dead id, and the group is filed under an id
    that no feed item survives under. Four entities were in that state live
    (`goldman-sachs-corretora` -> `goldman-sachs`, already merged into `goldman_sachs`;
    likewise `zurich`, `allianz` and `pan`), which split each of those groups away from the
    surviving parent's card.
    """
    attrs = entity_attrs or {}
    canon = _canonical_map(attrs)
    groups: dict[str, list[str]] = {}
    for eid, a in attrs.items():
        p = (a or {}).get("parent")
        if not p:
            continue
        p = canon.get(str(p), str(p))
        child = canon.get(eid, eid)
        if p in attrs and p != child:
            groups.setdefault(p, []).append(child)
    return {p: sorted(set(kids)) for p, kids in groups.items()}


def build_feed(
    narratives: list[dict[str, Any]],
    *,
    generated_at: str | None = None,
    reviews: list[dict[str, Any]] | None = None,
    industry_map: dict[str, list[str]] | None = None,
    industry_meta: dict[str, dict[str, Any]] | None = None,
    macro: dict[str, Any] | None = None,
    gdelt_macro: list[dict[str, Any]] | None = None,
    swot: dict[str, Any] | None = None,
    tows_curated: dict[str, list[dict[str, Any]]] | None = None,
    porter_curated: dict[str, list[dict[str, Any]]] | None = None,
    pestle_curated: dict[str, list[dict[str, Any]]] | None = None,
    ansoff_curated: dict[str, list[dict[str, Any]]] | None = None,
    bcg_curated: dict[str, list[dict[str, Any]]] | None = None,
    four_corners_curated: dict[str, list[dict[str, Any]]] | None = None,
    seven_s_curated: dict[str, list[dict[str, Any]]] | None = None,
    swot_proposals: list[dict[str, Any]] | None = None,
    graph_proposals: list[dict[str, Any]] | None = None,
    thread_cards: list[dict[str, Any]] | None = None,
    distress: list[dict[str, Any]] | None = None,
    entity_attrs: dict[str, dict[str, Any]] | None = None,
    coverage_gaps: list[dict[str, Any]] | None = None,
    reputation: list[dict[str, Any]] | None = None,
    financials: list[dict[str, Any]] | None = None,
    market_share: dict[str, float] | None = None,
    soundness: dict[str, dict[str, Any]] | None = None,
    balancete: dict[str, dict[str, Any]] | None = None,
    financial_tone: dict[str, dict[str, Any]] | None = None,
    fundamentals: dict[str, dict[str, Any]] | None = None,
    inadimplencia: dict[str, dict[str, Any]] | None = None,
    resultados: dict[str, dict[str, Any]] | None = None,
    pilar3_km1: dict[str, dict[str, Any]] | None = None,
    history_narratives: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure aggregation: narratives -> feed payload. No I/O.

    Feed items are sorted newest-date-first then by threat_score desc. Entity
    timelines carry per-date count + peak score for compact sparklines. KPIs are
    scoped to the latest date, except entities/sources which span the window.
    """
    items: list[dict[str, Any]] = [
        _project_item(n) for n in narratives if isinstance(n, dict)
    ]
    # Wave 2 incident threads: grouping cards over signals ALREADY counted above.
    # They join the feed (filterable/sortable) but are kept out of KPI/timeline
    # aggregation below so they never double-count a story's daily developments.
    thread_items = [_project_item(c) for c in (thread_cards or []) if isinstance(c, dict)]
    # Drop a grouping/thread card when its latest development is a card ALREADY
    # standalone in the feed (same id + date) — else the thread re-displays today's
    # daily fusion narrative verbatim and reads as a duplicate. A thread whose latest
    # development is NOT independently in the feed (older than the window, or a card
    # type not surfaced) still adds genuinely new content and is kept.
    present = {(x["id"], x["date"]) for x in items if x.get("id")}
    thread_items = [
        t for t in thread_items
        if not (t.get("latest_dev_id")
                and (t["latest_dev_id"], t.get("latest_dev_date")) in present)
    ]

    # Collapse merged duplicates (registry `canonical_id`) BEFORE anything aggregates by
    # entity. Two ids for one company (`pan`/`banco_pan`, `goldman-sachs`/`goldman_sachs`)
    # otherwise split that company's signal across two timelines and draw it as two dots on
    # the Mapa Competitivo — the low-signal twin landing at a momentum of exactly 0.0 and
    # reading as a real, static competitor. Applied once, before any entity aggregation, so
    # timelines, momentum, the ADR-017 industry denorm and `groups` all agree.
    canon = _canonical_map(entity_attrs)
    for x in items + thread_items:
        _canonicalize_item(x, canon)
    entity_attrs = _attach_threat_history(entity_attrs, history_narratives, canon)

    items.sort(key=lambda x: (x["date"], x["threat_score"]), reverse=True)
    dates = sorted({x["date"] for x in items if x["date"]})
    latest = dates[-1] if dates else None
    # "dados de" = newest underlying source date (data_date), independent of when
    # the run happened; can lag behind `latest` when a source (e.g. CVM) is stale.
    data_dates = sorted({x["data_date"] for x in items if x["data_date"]})
    data_as_of = data_dates[-1] if data_dates else latest

    # Per-entity timelines (peak score + count per date), for sparklines.
    by_entity: dict[str, dict[str, Any]] = {}
    for x in items:
        ent = x["entity"]
        if not ent:
            continue
        rec = by_entity.setdefault(
            ent, {"entity": ent, "label": x["entity_label"], "by_date": {}, "momentum": 0}
        )
        day = rec["by_date"].setdefault(
            x["date"], {"date": x["date"], "count": 0, "max_score": 0.0}
        )
        day["count"] += 1
        day["max_score"] = max(day["max_score"], x["threat_score"])
        # ADR 015 §3: weighted count of this entity's expansion-lens narratives.
        rec["momentum"] += _momentum_weight(x["lenses"])

    # #151 — the entity cards below are keyed by the CANONICAL id, so every entity-keyed
    # side map has to be re-keyed the same way or a merged institution loses its numbers.
    imap = _canonicalize_map(industry_map, canon)
    share_map = _canonicalize_map(market_share, canon)
    soundness_map = _canonicalize_map(soundness, canon)
    balancete_map = _canonicalize_map(balancete, canon)
    tone_map = _canonicalize_map(financial_tone, canon)
    fund_map = _canonicalize_map(fundamentals, canon)
    npl_map = _canonicalize_map(inadimplencia, canon)
    res_map = _canonicalize_map(resultados, canon)
    km1_map = _canonicalize_map(pilar3_km1, canon)
    entities: list[dict[str, Any]] = []
    for rec in by_entity.values():
        timeline = [rec["by_date"][d] for d in sorted(rec["by_date"])]
        entities.append(
            {
                "entity": rec["entity"],
                "label": rec["label"],
                "timeline": timeline,
                "peak_score": max((t["max_score"] for t in timeline), default=0.0),
                # ADR 015 §3: per-entity expansion momentum (weighted count, int, default 0).
                "momentum": int(rec.get("momentum", 0)),
                # ADR 015 §3: IF.data market share (%) if the entity resolved to an
                # IF.data row, else None — never an invented number.
                "market_share_pct": share_map.get(rec["entity"]),
                # ADR 022 Tier A: BCB prudential solvency (Índice de Basileia et al.,
                # + band) if the entity resolved to a capital-report row, else None.
                "soundness": soundness_map.get(rec["entity"]),
                # ADR 022 Tier B: monthly balancete trajectory (latest + MoM slope), else None.
                "balancete": balancete_map.get(rec["entity"]),
                # ADR 022 Phase 5: FinBERT financial-tone (inference; corpus pilar3|solvency_facts).
                "financial_tone": tone_map.get(rec["entity"]),
                # ADR 022 Tier-1: competitor fundamentals (ROE/ROA/leverage/headroom/share), else None.
                "fundamentals": fund_map.get(rec["entity"]),
                # ADR 022 Tier-2: inadimplência/NPL (15+ dias, PF/PJ split), else None.
                "inadimplencia": npl_map.get(rec["entity"]),
                # ADR 022 Tier-3: operating efficiency (opex/ativo), else None.
                "resultados": res_map.get(rec["entity"]),
                # Multi-bank Pilar 3 KM1: LCR/NSFR (liquidity, not in IF.data) + Basileia, else None.
                "pilar3_km1": km1_map.get(rec["entity"]),
                "total": sum(t["count"] for t in timeline),
                # industry slugs this entity belongs to — lets the dashboard group
                # the entity monitor under each industry (fused coverage panel).
                "industries": sorted(imap.get(rec["entity"], [])),
            }
        )
    entities.sort(key=lambda r: (r["peak_score"], r["total"]), reverse=True)

    latest_items = [x for x in items if x["date"] == latest]
    sources = {
        s
        for x in items
        for c in x["citations"]
        if (s := _source_of(c))
    }

    # The licensed vertical universe — the recall-first target for a sector-wide reg card
    # (#70). A tenant can license ANY canonical module (even before an entity exists for it),
    # so scope to the canonical taxonomy (+ any live extras), not just industries in play.
    from src.ingest.reg_coverage import INDUSTRY_SLUGS as _CANON_INDUSTRIES
    _reg_universe = sorted(set(_CANON_INDUSTRIES) | set(industry_meta or {}))

    # ADR 017: denormalize each card's industries (union of its entities' registry
    # industries) onto the card, so the Entry fork, the per-tenant read boundary, and
    # the dashboard toggles all scope by the CARD — exact once a conglomerate's lines
    # are sub-entities (a sub-entity card then carries its single lower industry).
    def _card_industries(c: dict[str, Any]) -> list[str]:
        s: set[str] = set()
        for e in [c.get("entity"), *(c.get("entities") or [])]:
            if e:
                s.update(imap.get(e, []))
        if s:
            return sorted(s)
        # No entity to denormalize from. A regulatory card scopes by its affected DOMAIN,
        # RECALL-FIRST (#70): a sector-wide rule (catch-all `Setor financeiro` / unknown
        # domain) reaches EVERY licensed tenant, so no tenant's Radar Regulatório is empty;
        # a specific domain scopes to its verticals. Intersected with the live universe.
        # #195: a reg card whose cohort came from the ACT's own federal_acts call scopes to exactly
        # that cohort (a crypto rule belongs on the crypto panel, not every tenant's).
        if c.get("industries_source") == "federal_acts" and c.get("affected_industries"):
            keep = set(_reg_universe)
            scoped = sorted({str(i).strip().lower() for i in c["affected_industries"]
                             if str(i).strip().lower() in keep})
            if scoped:
                return scoped
        # a fused regulatory card (cand-bcb:…) carries no domain: scope it by its own acts'
        # ingest-time industries (IN BCB 788 → banking) instead of leaving it on no panel
        act_inds = {str(i).strip().lower() for a in (c.get("source_acts") or []) if isinstance(a, dict)
                    for i in (a.get("industries") or []) if i}
        if act_inds and not c.get("domain"):
            scoped = sorted(act_inds & {str(u).strip().lower() for u in _reg_universe})
            if scoped:
                return scoped
        dom = c.get("domain")
        if dom:
            from src.synth import regulatory
            return regulatory.industries_for_domain(dom, universe=_reg_universe)
        # else preserve a subject card's self-declared industries (#51 nexus).
        return sorted({str(i).strip().lower() for i in (c.get("industries") or []) if i})

    for c in items + thread_items:
        c["industries"] = _card_industries(c)

    # Issue #7 Phase 2: ground each issuer's BCG position in real financials (revenue
    # growth × relative share vs the industry leader) — a hard-number anchor for the
    # BCG framework, computed against the current industry map.
    # #377: one statement per SURVIVING id first — `imap` is canonical, and the
    # market_structure built from these rows downstream must never count a group twice.
    financials = _canonicalize_financials(financials, canon)
    if financials:
        from src.synth import bcg as _bcg

        financials = _bcg.position_from_financials(financials, imap)

    # Regulatory INSTRUMENT cards use a date-independent id (regulatory-<instrument>),
    # so a re-emission on a new date leaves the older copy in the window — the same rule
    # twice, the stale copy carrying pre-fix citations. Collapse instrument-subject cards
    # to their latest date per id (entity cards keep every date — each is a distinct daily
    # event, i.e. a timeline, not a duplicate).
    def _dedup_instrument_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        best: dict[str, dict[str, Any]] = {}
        out: list[dict[str, Any]] = []
        for c in cards:
            if c.get("subject_type") != "instrument":
                out.append(c)
                continue
            cid = c.get("id")
            prev = best.get(cid)
            if prev is None or (c.get("date") or "") > (prev.get("date") or ""):
                best[cid] = c
        return out + list(best.values())

    # Merge incident threads into the displayed feed (after KPI/entity aggregation).
    feed_items = sorted(
        _dedup_instrument_cards(items + thread_items),
        key=lambda x: (x["date"], x["threat_score"]), reverse=True,
    )

    if card_brief.enabled():
        card_brief.finish(feed_items)
        for x in feed_items:
            x.pop("index_facts", None)

    # CSO dimension 3 (O3 follow-on, #138): a deterministic, template-generated
    # macro-correlation note on narratives that land near a known macro event —
    # see macro_correlate.py's docstring for why this doesn't need the propose->vet
    # review gate PESTLE/SWOT proposals go through (no LLM call, nothing to hallucinate).
    # Needs the SAME built macro object the "macro" key below uses, so build it once here.
    built_macro = build_macro(macro, gdelt_macro)
    feed_items = macro_correlate.annotate_feed_items(feed_items, built_macro)

    feed = {
        "generated_at": generated_at
        or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "as_of": data_as_of,
        "run_date": latest,
        "dates": dates,
        "kpis": {
            "narratives_latest": len(latest_items),
            "alerts_latest": sum(1 for x in latest_items if x["is_alert"]),
            "entities_tracked": len(entities),
            "sources": len(sources),
            "narratives_total": len(items),
        },
        "feed": feed_items,
        "entities": entities,
        # Per-industry volume + coverage (ADR 002 Phase B): drives module
        # packaging and flags add-ons that would aggregate too little.
        "industries": build_industry_volume(
            items, industry_map, industry_meta, latest=latest
        ),
        # Industry taxonomy for the review-queue pick control (slug -> label).
        "industry_options": [
            {"slug": s, "display_name": (m or {}).get("display_name") or s}
            for s, m in sorted((industry_meta or {}).items())
        ],
        # #2 CVM/BCB coverage scan: which regulated segments we ingest as signals vs.
        # maintain an entity roster for (registry sync). The gap/signal-only list is the
        # #14 Official-Registry-Sync roadmap. A durable, measured artifact, not a one-off.
        "regulatory_coverage": _regulatory_coverage(),
        # ADR #34 Phase 2: topic filter options (only topics present in the feed).
        "topic_options": topic_options(feed_items),

        # Pending entity-registry review proposals (ADR step 5), read-only surface.
        "reviews": reviews or [],
        # Standalone Macro panel: Copom/Selic + Focus (market-wide context), now
        # joined by O3's GDELT macro-theme headlines (Fed/rates/forex/funds) — see
        # build_macro's docstring for why these are folded into the SAME panel
        # rather than a new one (product-strategy call: never a standalone reading
        # surface, only backdrop on an existing one).
        "macro": built_macro,
        # ADR 004 step 2: per-entity SWOT belief store (compact index) — the war
        # room renders a S/W/O/T panel for the selected entity. {} when absent.
        # Every framework map is folded onto canonical ids like the feed items above, or a
        # merged twin shows up as a second institution in the same grid (#377).
        "swot": _canonicalize_frameworks(
            (swot or {}).get("entities", {}) if swot else {}, canon, entity_attrs),
        # ADR 006: curated TOWS postures, grouped by entity.
        "tows": _canonicalize_frameworks(tows_curated, canon, entity_attrs),
        # ADR 006: curated Porter assessments, grouped by entity.
        "porter": _canonicalize_frameworks(porter_curated, canon, entity_attrs),
        # ADR 006: curated PESTLE/Ansoff/BCG/Four Corners/7S, grouped by entity.
        "pestle": _canonicalize_frameworks(pestle_curated, canon, entity_attrs),
        "ansoff": _canonicalize_frameworks(ansoff_curated, canon, entity_attrs),
        "bcg": _canonicalize_frameworks(bcg_curated, canon, entity_attrs),
        "four_corners": _canonicalize_frameworks(four_corners_curated, canon, entity_attrs),
        "seven_s": _canonicalize_frameworks(seven_s_curated, canon, entity_attrs),
        # ADR 004 step 3: pending reconcile proposals (contradict/new bullets from the
        # LLM stance loop) — surfaced read-only for the review queue (never auto-applied).
        "swot_proposals": [
            p for p in (swot_proposals or []) if p.get("status", "pending") == "pending"
        ],
        # ADR 003 Wave 3: pending relationship-graph proposals (relational convergence/
        # dispute + operative common-control/person). Review-gated, never auto-published
        # — surfaced read-only until the Phase C vetting UI.
        "graph_proposals": [
            p for p in (graph_proposals or []) if p.get("status", "pending") == "pending"
        ],
        # Option A (2026-08-25): entity-tagged corporate distress (RJ/falência) mined
        # from news + persisted. Read-only list, most-recent first. [] when absent.
        "distress": distress or [],
        # #143: material moves in registered capital (Receita), derived from the entity
        # attributes ABOVE rather than a store of its own — the registry holds the value
        # and the one it replaced, so there is nothing to keep in sync. A capital move is
        # the visible shadow of a junta act we cannot read directly (#26).
        "capital_moves": capital_social.moves_from_attrs(entity_attrs),
        # Curated per-entity classification attributes (ownership nature, compliance
        # certifications, ticker, industries) — queryable entity facts for the agent
        # + dashboard. Keyed by entity_id. Covers the WHOLE registry, not just
        # narrative-bearing entities.
        "entity_attrs": entity_attrs or {},
        # ADR 017: corporate groups {parent_id: [child sub-entity ids]} — a tier-1
        # entity's lower-industry lines. Drives the dashboard's "show group" opt-in
        # (fold a parent's children's cards into its view on demand).
        "groups": _build_groups(entity_attrs),
        # ADR-014 coverage-gap loop: unanswered in-domain questions awaiting triage/
        # remediation. Read-only list (open + proposed), most-frequent first.
        "coverage_gaps": coverage_gaps or [],
        # Reclame Aqui consumer-reputation snapshots (#31), worst-score first.
        "reputation": reputation or [],
        # Issue #7 / ADR 011 stage 6: per-issuer financial statement metrics (CVM DFP/ITR)
        # — revenue/net income/assets/equity + derived net margin, YoY growth, leverage.
        # Keyed grounding for the agent + a financial lens on the frameworks.
        "financials": financials or [],
    }
    # one display name per news outlet across every citation/source in the feed
    from src.synth import outlets
    outlets.name_in_place(feed)
    return feed


def _scope_sector_blocks(feed: dict[str, Any], keep: set[str], row_ok: Any) -> dict[str, Any]:
    """#203: top-level blocks keyed or tagged by SECTOR that a tenant may see only for its
    licensed sectors. ``silence`` rows are entity-bound (same test as the other entity lists);
    ``market_structure`` / ``pricing`` are keyed by industry slug; ``ifdata_market`` is the BCB
    IF.data banking-system ranking, so it belongs to the banking licences only. Market-wide
    context (``macro``, ``source_health``, ``coverage_confidence``) stays shared on purpose.
    ``executive`` is rebuilt from the scoped feed afterwards, so its copies follow."""
    def by_slug(d: Any) -> dict[str, Any]:
        return {k: v for k, v in (d or {}).items() if str(k).strip().lower() in keep}
    return {
        "silence": [r for r in (feed.get("silence") or []) if row_ok(r)],
        "market_structure": by_slug(feed.get("market_structure")),
        "pricing": by_slug(feed.get("pricing")),
        "ifdata_market": (feed.get("ifdata_market") or {})
        if keep & IFDATA_MARKET_SECTORS else {},
    }


def _without_unoffered(node: Any, hide: frozenset[str]) -> Any:
    """#434: ``node`` without the slugs in ``hide``, as a list value or a dict key. A rule that
    concerns every sector is tagged with every industry, so the tag of one we don't offer yet would
    show as a chip on any tenant's card. Copy-on-write: an untouched branch is returned as is (the
    feed is shared, never edited in place)."""
    if isinstance(node, dict):
        out = {k: _without_unoffered(v, hide) for k, v in node.items() if k not in hide}
        same = len(out) == len(node) and all(out[k] is node[k] for k in out)
        return node if same else out
    if isinstance(node, list):
        kept = [_without_unoffered(v, hide) for v in node
                if not (isinstance(v, str) and v in hide)]
        same = len(kept) == len(node) and all(a is b for a, b in zip(kept, node))
        return node if same else kept
    return node


def scope_feed_to_modules(feed: dict[str, Any], modules: Any, *,
                          decisions: list[dict[str, Any]] | None = None,
                          tdr_baseline_hours: float | None = None) -> dict[str, Any]:
    """Server-authoritative per-tenant projection (issue #48 / ADR 016 SaaS): the full
    feed scoped to a tenant's licensed ``modules`` (industries). Unlike the Entry fork it
    keeps full depth, industry labels, and corporate groups — and, per the ADR-017 tier-1
    opt-in, folds in the children of any IN-SCOPE parent (a tenant entitled to a
    conglomerate is entitled to its group). Fail closed: empty modules ⇒ empty feed.

    Identical delivery for the two tier-1 planes (your framing): SaaS serves this from the
    shared multi-tenant endpoint; an AWS Marketplace tenant runs the same projection in its
    own account. The read boundary is the same either way.

    ``decisions`` (#424) are the CALLER'S OWN tenant's decisions, read by the feed API: they put
    the decided state, the outcome reviews and the metrics back into the rebuilt officer block.
    The full feed's own decision rollup is never carried over (it covers every tenant).
    """
    keep = {str(i).strip().lower() for i in (modules or [])}
    attrs = feed.get("entity_attrs") or {}
    ent_ind = {
        e: {str(i).strip().lower() for i in ((a or {}).get("industries") or [])}
        for e, a in attrs.items()
    }
    scoped = {e for e, inds in ent_ind.items() if inds & keep}
    if not keep:
        scoped = set()
    # ADR 017 tier-1 opt-in: add descendants of any in-scope parent (recursive).
    groups = feed.get("groups") or {}
    stack = [e for e in scoped if e in groups]
    while stack:
        for child in groups.get(stack.pop(), []):
            if child not in scoped:
                scoped.add(child)
                if child in groups:
                    stack.append(child)

    def card_ok(c: dict[str, Any]) -> bool:
        inds = c.get("industries")
        if inds is not None and {str(i).strip().lower() for i in inds} & keep:
            return True
        for e in [c.get("entity"), *(c.get("entities") or [])]:
            if e and e in scoped:  # covers group children (a licensed parent's lines)
                return True
        return False

    def row_ok(r: dict[str, Any]) -> bool:
        e = r.get("entity") or r.get("entity_id")
        return bool(e and e in scoped)

    def by_key(d: Any) -> dict[str, Any]:
        return {e: v for e, v in (d or {}).items() if e in scoped}

    feed_items = [c for c in (feed.get("feed") or []) if card_ok(c)]
    entities = [r for r in (feed.get("entities") or []) if r.get("entity") in scoped]
    latest = feed.get("run_date")
    latest_items = [c for c in feed_items if c.get("date") == latest]
    sources = {
        s for c in feed_items for cit in (c.get("citations") or []) if (s := _source_of(cit))
    }
    out = dict(feed)
    out.update(
        {
            "scoped_modules": sorted(keep),
            "feed": feed_items,
            "entities": entities,
            "entity_attrs": by_key(attrs),
            "groups": {p: ks for p, ks in groups.items() if p in scoped},
            "kpis": {
                "narratives_latest": len(latest_items),
                "alerts_latest": sum(1 for c in latest_items if c.get("is_alert")),
                "entities_tracked": len(entities),
                "sources": len(sources),
                "narratives_total": len(feed_items),
            },
            "industries": [i for i in (feed.get("industries") or []) if i.get("slug") in keep],
            "industry_options": [
                o for o in (feed.get("industry_options") or []) if o.get("slug") in keep
            ],
            "topic_options": topic_options(feed_items),
            "swot": by_key(feed.get("swot")),
            "tows": by_key(feed.get("tows")),
            "porter": by_key(feed.get("porter")),
            "pestle": by_key(feed.get("pestle")),
            "ansoff": by_key(feed.get("ansoff")),
            "bcg": by_key(feed.get("bcg")),
            "four_corners": by_key(feed.get("four_corners")),
            "seven_s": by_key(feed.get("seven_s")),
            "reviews": [r for r in (feed.get("reviews") or []) if row_ok(r)],
            "swot_proposals": [r for r in (feed.get("swot_proposals") or []) if row_ok(r)],
            "graph_proposals": [r for r in (feed.get("graph_proposals") or []) if row_ok(r)],
            "distress": [r for r in (feed.get("distress") or []) if row_ok(r)],
            "capital_moves": [r for r in (feed.get("capital_moves") or []) if row_ok(r)],
            "reputation": [r for r in (feed.get("reputation") or []) if row_ok(r)],
            "coverage_gaps": [r for r in (feed.get("coverage_gaps") or []) if row_ok(r)],
            "financials": [r for r in (feed.get("financials") or []) if row_ok(r)],
            "product_radar": scope_product_radar(feed.get("product_radar"), row_ok),  # #159
            # #177: an industry-level event is visible only to tenants licensed for it.
            "sector_events": scope_sector_events(feed.get("sector_events"), keep),
            "enforcement": _scope_enforcement(feed.get("enforcement"), keep, row_ok),  # #193
            "bcb_supervision": _scope_bcb_supervision(feed.get("bcb_supervision"), keep, row_ok),  # #378
            "sanctions": _scope_sanctions(feed.get("sanctions"), keep, row_ok),  # #381
            "standard_setters": _scope_standard_setters(feed.get("standard_setters"), keep),  # #382
            **_scope_sector_blocks(feed, keep, row_ok),  # #203
            "integrity": {"findings": [], "counts": {}, "total": 0, "withheld": True},  # operator-only; #211 "withheld" ≠ "audited clean"
            "regulatory_coverage": {},                                # operator-only (#2)
            "mobile_usage": {},  # operator-only (#165) — per-officer device usage
            "tenant_usage": {},  # operator-only (#288) — per-tenant adoption
            "source_runs": [],  # operator-only (#139) — raw per-source telemetry incl. error
                                # text; clients get only the reduced "coverage_confidence" score,
                                # which `dict(feed)` already carried over unchanged.
            # operator-only: the roadmap names rejected routes and their reasons, which is
            # internal strategy, not a tenant's view of its own market.
            "source_coverage": {},
        }
    )
    out["executive"] = _rescope_executive(out, decisions=decisions,
                                          tdr_baseline_hours=tdr_baseline_hours)
    from src.ingest.registry import NOT_OFFERED
    hide = NOT_OFFERED - keep
    return _without_unoffered(out, hide) if hide else out


def _entry_industry_row(
    row: dict[str, Any], feed_items: list[dict[str, Any]], latest_items: list[dict[str, Any]],
    entities: list[dict[str, Any]],
) -> dict[str, Any]:
    """#222: the Entry page's Cobertura drawer read the FULL pipeline's industry summary (every
    narrative in the store, the registry's entity universe: "57 narr · 174 ent · 34 alrt") while
    the page itself shows the Entry slice (36 shallow cards, 20 monitored entities). Recompute the
    counts on the slice the tenant actually receives, so the drawer and the header agree. Coverage
    flags (covered/low_volume/coverage_gap/sales tier) are pipeline facts and are kept."""
    slug = row.get("slug")
    cards = [c for c in feed_items if slug in (c.get("industries") or [])]
    ents = [e for e in entities if slug in (e.get("industries") or [])]
    active = {c.get("entity") for c in cards if c.get("entity")}
    scores = [float(c.get("threat_score") or 0) for c in cards]
    return {
        **row,
        "narratives": len(cards),
        "narratives_latest": sum(1 for c in latest_items if slug in (c.get("industries") or [])),
        "alerts": sum(1 for c in cards if c.get("is_alert")),
        "entities": len(ents),
        "active_entities": len(active),
        "peak_score": round(max(scores), 2) if scores else 0.0,
    }


def derive_entry_feed(
    feed: dict[str, Any], *, industries: Any = ENTRY_INDUSTRIES
) -> dict[str, Any]:
    """ADR 016 "fork the feed, not the pipeline": a strict projection of the full feed
    down to the entry-tier industries ONLY. Not a second sensor — every entity-bearing
    section is filtered to entities in the entry industries, so a higher-tier industry
    (or an entity outside the entry set) can never appear in the Entry Portal. KPIs and
    topic options are recomputed for the slice. Fail closed: a row we can't attribute to
    an entry entity is dropped rather than carried over.

    Depth note: the entry industries are themselves the shallow public-filing verticals,
    so scoping by industry already yields the shallow slice; a stricter lens/axis depth
    filter (drop relational/predictive/operative cards) is a documented follow-on.
    """
    keep = {str(i).strip().lower() for i in (industries or [])}
    attrs = feed.get("entity_attrs") or {}
    ent_ind = {
        e: {str(i).strip().lower() for i in ((a or {}).get("industries") or [])}
        for e, a in attrs.items()
    }
    entry_entities = {e for e, inds in ent_ind.items() if inds & keep}

    def card_ok(c: dict[str, Any]) -> bool:
        # Prefer the card's denormalized industries (ADR 017); fall back to entity
        # membership for any card built before the field existed.
        inds = c.get("industries")
        if inds is not None:
            return bool({str(i).strip().lower() for i in inds} & keep)
        for e in [c.get("entity"), *(c.get("entities") or [])]:
            if e and e in entry_entities:
                return True
        return False

    def row_ok(r: dict[str, Any]) -> bool:
        e = r.get("entity") or r.get("entity_id")
        return bool(e and e in entry_entities)

    def by_entity_key(d: Any) -> dict[str, Any]:
        return {e: v for e, v in (d or {}).items() if e in entry_entities}

    def scrub_industries(inds: Any) -> list[str]:
        # a multi-industry entity can sit in an entry AND a higher tier; the Entry
        # dashboard must show ONLY its entry industries, never a higher-tier chip.
        return sorted(i for i in (inds or []) if str(i).strip().lower() in keep)

    # Entry keeps only cards that are BOTH in an entry industry (card_ok) AND shallow
    # public-filing facts (issue #44) — the deep derived axes never reach the Entry feed.
    feed_items = [
        {**c, "industries": scrub_industries(c.get("industries"))}
        for c in (feed.get("feed") or [])
        if card_ok(c) and _is_shallow_card(c)
    ]
    entities = [
        {**r, "industries": scrub_industries(r.get("industries"))}
        for r in (feed.get("entities") or [])
        if r.get("entity") in entry_entities
    ]
    latest = feed.get("run_date")
    latest_items = [c for c in feed_items if c.get("date") == latest]
    sources = {
        s for c in feed_items for cit in (c.get("citations") or []) if (s := _source_of(cit))
    }

    out = dict(feed)  # inherit generated_at/as_of/dates/macro/etc, then override slices
    out.update(
        {
            "tier": "entry",
            "feed": feed_items,
            "entities": entities,
            "entity_attrs": {
                e: {**{k: v for k, v in (a or {}).items() if k != THREAT_HISTORY_KEY},
                    "industries": scrub_industries((a or {}).get("industries"))}
                for e, a in attrs.items()
                if e in entry_entities
            },
            # tier-1 parents aren't in Entry, so the corporate groups collapse to {}.
            "groups": {},
            "kpis": {
                "narratives_latest": len(latest_items),
                "alerts_latest": sum(1 for c in latest_items if c.get("is_alert")),
                "entities_tracked": len(entities),
                "sources": len(sources),
                "narratives_total": len(feed_items),
            },
            # #222: counts recomputed on the slice the Entry tenant receives (see helper).
            "industries": [
                _entry_industry_row(i, feed_items, latest_items, entities)
                for i in (feed.get("industries") or []) if i.get("slug") in keep
            ],
            "industry_options": [
                o for o in (feed.get("industry_options") or []) if o.get("slug") in keep
            ],
            "topic_options": topic_options(feed_items),
            # per-entity framework/belief stores — scope to entry entities
            "swot": by_entity_key(feed.get("swot")),
            "tows": by_entity_key(feed.get("tows")),
            "porter": by_entity_key(feed.get("porter")),
            "pestle": by_entity_key(feed.get("pestle")),
            "ansoff": by_entity_key(feed.get("ansoff")),
            "bcg": by_entity_key(feed.get("bcg")),
            "four_corners": by_entity_key(feed.get("four_corners")),
            "seven_s": by_entity_key(feed.get("seven_s")),
            # entity-attributed lists — keep only rows bound to an entry entity
            "reviews": [r for r in (feed.get("reviews") or []) if row_ok(r)],
            "swot_proposals": [r for r in (feed.get("swot_proposals") or []) if row_ok(r)],
            "graph_proposals": [r for r in (feed.get("graph_proposals") or []) if row_ok(r)],
            "distress": [r for r in (feed.get("distress") or []) if row_ok(r)],
            "capital_moves": [r for r in (feed.get("capital_moves") or []) if row_ok(r)],
            "reputation": [r for r in (feed.get("reputation") or []) if row_ok(r)],
            "coverage_gaps": [r for r in (feed.get("coverage_gaps") or []) if row_ok(r)],
            "financials": [r for r in (feed.get("financials") or []) if row_ok(r)],
            "product_radar": scope_product_radar(feed.get("product_radar"), row_ok),  # #159
            "sector_events": scope_sector_events(feed.get("sector_events"), keep),  # #177
            "enforcement": _scope_enforcement(feed.get("enforcement"), keep, row_ok),  # #193
            "bcb_supervision": _scope_bcb_supervision(feed.get("bcb_supervision"), keep, row_ok),  # #378
            "sanctions": {},  # #381: sanctions screening is SaaS depth — never in Entry
            "standard_setters": _scope_standard_setters(feed.get("standard_setters"), keep),  # #382
            **_scope_sector_blocks(feed, keep, row_ok),  # #203
            "integrity": {"findings": [], "counts": {}, "total": 0, "withheld": True},  # operator-only; #211 "withheld" ≠ "audited clean"
            "regulatory_coverage": {},                                # operator-only (#2)
            "source_runs": [],  # operator-only (#139) — see scope_feed_to_modules
            "mobile_usage": {},  # operator-only (#165)
            "tenant_usage": {},  # operator-only (#288)
            "source_coverage": {},  # operator-only — see scope_feed_to_modules
        }
    )
    out["executive"] = _rescope_executive(out)
    return out


# ADR 016 / ADR 024: the SaaS-only depth an Entry plan does NOT include — the list the
# Entry guide promises (site/docs/index.html "O que não está incluído no Entry"): distress/RJ,
# capital moves, reputation/conduct, structured financials, the per-officer executive
# dashboards (incl. the CPO product radar), and the per-entity framework stores.
ENTRY_TENANT_WITHHELD_LISTS = (
    "distress", "capital_moves", "reputation", "reviews", "financials",
    "swot_proposals", "graph_proposals", "silence",
)
ENTRY_TENANT_WITHHELD_STORES = (
    "swot", "tows", "porter", "pestle", "ansoff", "bcg", "four_corners", "seven_s",
    "product_radar", "sanctions",  # #381: sanctions screening is SaaS depth
)


def scope_feed_for_entry_tenant(feed: dict[str, Any], modules: Any) -> dict[str, Any]:
    """`GET /api/feed` for a tenant whose effective tier is ``entry`` (paid Entry or the
    14-day trial): the SAME ADR 016 entry slice the static Entry portal is built from
    (`derive_entry_feed` — entry-tier industries, shallow public-filing cards only),
    narrowed to the tenant's own modules, with the SaaS-only depth emptied. Fail closed: a
    module outside ENTRY_INDUSTRIES is dropped, never served at Entry depth or full depth."""
    entry = {str(i).strip().lower() for i in ENTRY_INDUSTRIES}
    mods = sorted({str(m).strip().lower() for m in (modules or [])} & entry)
    out = derive_entry_feed(feed, industries=tuple(mods))
    for key in ENTRY_TENANT_WITHHELD_LISTS:
        out[key] = []
    for key in ENTRY_TENANT_WITHHELD_STORES:
        out[key] = {}
    out["executive"] = {"officers": [], "cso": {}}  # absent, not filtered (see sample)
    out["scoped_modules"] = mods
    out["entry_withheld"] = sorted(
        ENTRY_TENANT_WITHHELD_LISTS + ENTRY_TENANT_WITHHELD_STORES + ("executive",))
    return out


# #419 (ADR 033) — what an individual account receives, DENY BY DEFAULT: a section is served only
# if it is named here. Everything else is emptied, so a section added to the feed later stays out
# of the free plan until someone decides otherwise.
INDIVIDUAL_SECTIONS = frozenset({
    "generated_at", "run_date", "as_of", "dates", "scoped_modules", "feed", "entities", "entity_attrs",
    "groups", "kpis", "industries", "industry_options", "topic_options", "macro",
    "coverage_confidence", "executive"})
INDIVIDUAL_BOARD_SECTIONS = {   # what that one board (or its Hoje) reads outside its own block
    "cso": frozenset({"product_radar"}),
    "cpo": frozenset({"product_radar", "graph_proposals"}),
    "risk": frozenset(), "cco": frozenset(), "cro": frozenset()}


def scope_feed_for_individual(feed: dict[str, Any], module: str, board: str, *,
                              decisions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """`GET /api/feed` for an individual account: the tenant projection of ONE sector, cut to ONE
    board. ``decisions`` are that person's own. Raises KeyError on an unknown board."""
    keep = INDIVIDUAL_SECTIONS | INDIVIDUAL_BOARD_SECTIONS[board]
    out = scope_feed_to_modules(feed, [module], decisions=decisions)
    withheld = sorted(k for k, v in out.items() if k not in keep and v)
    for k, v in out.items():
        if k not in keep:
            out[k] = {} if isinstance(v, dict) else [] if isinstance(v, list) else None
    ex = out.get("executive") or {}
    mine: dict[str, Any] = {k: ex.get(k) for k in ("generated_at", "as_of", "sectors")}
    mine.update(
        officers=[board], engagement={}, metrics=ex.get("metrics") or {},
        reference={k: v for k, v in (ex.get("reference") or {}).items() if k == board},
        # the Estratégia board is the one that sees every open item; the others see their own
        flow=[t for t in ex.get("flow") or [] if board == "cso" or board in (t.get("officer"), t.get("handoff"))],
        silence=(ex.get("silence") or []) if board in ("cso", "risk") else [])
    mine[board] = ex.get(board) or {}
    if board == "cso":   # Hoje on Estratégia lists the sector's regulatory events, and only those
        events = ((ex.get("cro") or {}).get("panels") or {}).get("sector_events") or []
        mine["cro"] = {"panels": {"sector_events": events}}
    out["executive"] = mine
    out["individual_withheld"] = withheld
    return out


def derive_sample_feed(
    feed: dict[str, Any], *, industry: str = SAMPLE_INDUSTRY,
    limit: int = SAMPLE_CARD_LIMIT,
) -> dict[str, Any]:
    """E2 (#154): the PUBLIC, credential-free conversion sample — one entry vertical,
    deliberately truncated.

    This is the only artifact Onça publishes to an anonymous reader, so it is built by
    SUBTRACTION from the already-scoped entry feed rather than by assembling something
    new. `derive_entry_feed` is the thing that has been reviewed for leaks; re-deriving
    a public slice straight off the full feed would put a second, unreviewed filter on
    the most exposed path we have.

    Three things are withheld, each for a different reason:

    - **Depth.** distress / capital_moves / reputation / financials / the framework
      stores (SWOT, TOWS, Porter…) and the officer `executive` block are the entry
      tier's actual value. Publishing them leaves nothing to buy. The sample proves the
      corpus is real; it does not deliver the product.
    - **The roster.** Entities are cut to only those the surviving cards cite — NOT
      every entity in the vertical. The curated registry IS the commercial asset
      (ADR: registry as API product); a public list of every institution we track,
      with aliases and classifications, hands a competitor the expensive half for free.
    - **Volume.** `limit` most-recent cards, so the reader sees the shape and the
      citation quality without receiving a usable substitute for a subscription.

    `withheld` is emitted so the page can state honestly what is hidden and how much of
    it there is. A sample that silently omits the good parts reads as a thin product
    rather than a preview, which is the opposite of what a conversion surface is for.
    """
    slug = str(industry).strip().lower()
    out = derive_entry_feed(feed, industries=(slug,))

    cards = sorted(
        out.get("feed") or [], key=lambda c: str(c.get("date") or ""), reverse=True
    )
    if any("hoje" in c for c in cards):      # #417: a stranger sees only cards that say why they matter
        cards = card_brief.one_per_story([c for c in cards if (c.get("brief") or {}).get("why")]) or cards
    kept = cards[: max(0, int(limit))]
    shown: set[str] = set()
    for c in kept:
        for e in [c.get("entity"), *(c.get("entities") or [])]:
            if e:
                shown.add(e)

    withheld = {
        "cards": max(0, len(cards) - len(kept)),
        "entities": max(0, len(out.get("entities") or []) - len(shown)),
        "sections": sorted(
            k for k in ("distress", "capital_moves", "reputation", "financials", "swot",
                        "tows", "porter", "pestle", "ansoff", "bcg", "four_corners",
                        "seven_s", "executive", "product_radar", "sector_events", "enforcement",
                        "bcb_supervision", "sanctions", "standard_setters")
            if out.get(k)
        ),
    }

    out.update({
        "tier": "sample",
        "sample": True,
        "sample_of": slug,
        "feed": kept,
        "entities": [r for r in (out.get("entities") or []) if r.get("entity") in shown],
        "entity_attrs": {
            e: a for e, a in (out.get("entity_attrs") or {}).items() if e in shown
        },
        "topic_options": topic_options(kept),
        "withheld": withheld,
    })
    # Paid depth — emptied AFTER `withheld` is counted, so the page can say what it is
    # not showing. Anything entity-attributed that survives here would also re-expose
    # the roster the cut above just removed.
    for key in ("distress", "capital_moves", "reputation", "financials", "coverage_gaps",
                "reviews", "swot_proposals", "graph_proposals", "sector_events", "enforcement"):
        out[key] = []
    for key in ("swot", "tows", "porter", "pestle", "ansoff", "bcg", "four_corners",
                "seven_s", "groups", "product_radar", "bcb_supervision", "sanctions", "standard_setters"):
        out[key] = {}
    # Not _rescope_executive({}) — the officer dashboard is the entry tier's headline
    # feature and this block has leaked unscoped once before (see _rescope_executive).
    # On the one anonymous path, absent beats filtered.
    out["executive"] = {"officers": [], "cso": {}}
    out["kpis"] = {
        "narratives_latest": sum(1 for c in kept if c.get("date") == feed.get("run_date")),
        "alerts_latest": sum(
            1 for c in kept if c.get("date") == feed.get("run_date") and c.get("is_alert")
        ),
        "entities_tracked": len(shown),
        "sources": len({
            s for c in kept for cit in (c.get("citations") or []) if (s := _source_of(cit))
        }),
        "narratives_total": len(kept),
    }
    return out


def _rescope_executive(scoped_feed: dict[str, Any], *,
                       decisions: list[dict[str, Any]] | None = None,
                       tdr_baseline_hours: float | None = None) -> dict[str, Any]:
    """`feed.executive` is DERIVED from the sections above (cards/distress/reputation/...),
    but it was never itself re-scoped by either projection above — `GET /api/feed` and the
    public, no-auth `feed.entry.json` both carried the FULL unscoped officer dashboard (CSO/
    CRO/CCO/CPO `by_industry` for every sector, `__all__` aggregates over the whole corpus)
    alongside a correctly-filtered feed (2026-09-12, industry-sector scoped sessions).
    Rebuilding it from the already-scoped projection reuses build_executive's own aggregation
    semantics exactly — no separate per-field re-filtering logic to keep in sync or get wrong."""
    try:
        from src.synth import executive

        return executive.build_executive(scoped_feed, decisions=decisions,
                                         tdr_baseline_hours=tdr_baseline_hours)
    except Exception as exc:  # pragma: no cover - fail closed, never leak the unscoped block
        print(f"Warning: scoped executive rebuild failed: {exc}")
        return {"officers": [], "cso": {}}


def _recent_dates(window_days: int) -> set[str]:
    today = dt.date.today()
    return {(today - dt.timedelta(days=i)).isoformat() for i in range(window_days)}


def load_recent_narratives(
    bucket: str,
    window_days: int = 14,
    *,
    s3: Any | None = None,
) -> list[dict[str, Any]]:
    """Read narrative objects for the last window_days from narratives/{date}/."""
    return [n for _, n in _load_narratives_by_date(bucket, _recent_dates(window_days), s3=s3)]


def load_narrative_history(
    bucket: str,
    window_days: int = 14,
    history_days: int = 21,
    *,
    s3: Any | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(the feed window's narratives, the narratives of the days BEFORE it up to history_days).

    One listing pass. Only the window is published as cards; the older slice feeds the Mapa
    Competitivo trajectory (``THREAT_HISTORY_KEY``), so the published feed, its counts and the
    Ask grounding stay a 14-day window."""
    window = _recent_dates(window_days)
    rows = _load_narratives_by_date(bucket, window | _recent_dates(max(history_days, window_days)), s3=s3)
    return [n for d, n in rows if d in window], [n for d, n in rows if d not in window]


def _load_narratives_by_date(
    bucket: str, wanted: set[str], *, s3: Any | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    s3 = s3 or boto3.client("s3")
    out: list[tuple[str, dict[str, Any]]] = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=NARRATIVES_PREFIX):
        for obj in page.get("Contents") or []:
            key = obj["Key"]
            # narratives/{date}/{id}.json
            parts = key.split("/")
            if len(parts) < 3 or not key.endswith(".json"):
                continue
            if parts[1] not in wanted:
                continue
            try:
                body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
                out.append((parts[1], json.loads(body.decode("utf-8"))))
            except Exception as exc:  # pragma: no cover - skip unreadable objects
                print(f"Warning: skip narrative {key}: {exc}")
    return out


def load_pending_reviews(*, limit: int = 50) -> list[dict[str, Any]]:
    """Read pending entity-registry review proposals and attach display labels.

    Best-effort and read-only: any failure (no table, no access) yields an empty
    list so the feed still publishes. Labels resolve entity_id/target_id slugs to
    display names so the dashboard can render a human-readable proposal.
    """
    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        return []
    try:
        from src.synth import entity_registry

        names: dict[str, str] = {}

        def label(eid: str | None) -> str | None:
            if not eid:
                return None
            if eid not in names:
                ent = entity_registry.get_entity(eid)
                names[eid] = (ent or {}).get("display_name") or eid
            return names[eid]

        out: list[dict[str, Any]] = []
        # #359: fresh-signal order (a parked candidate that just hit an RJ headline leads),
        # not oldest-first — with ~1.5k pending, the oldest slice was all anyone saw.
        for r in entity_registry.list_reviews(status="pending", ranked=True)[:limit]:
            out.append(
                {
                    "review_id": r.get("review_id"),
                    "kind": r.get("kind"),
                    "member": r.get("entity_id"),
                    "member_label": label(r.get("entity_id")),
                    "leader": r.get("target_id"),
                    "leader_label": label(r.get("target_id")),
                    "proposed": r.get("proposed"),
                    "reason": r.get("reason"),
                    "hint": r.get("hint"),
                    "confidence": r.get("confidence"),
                    "created_at": r.get("created_at"),
                    "signal_score": r.get("signal_score"),
                    "signals": (r.get("signals") or [])[-3:],
                    "stale": r.get("stale"),
                }
            )
        return out
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load pending reviews failed: {exc}")
        return []


def load_industry_data() -> tuple[dict[str, list[str]], dict[str, dict[str, Any]]]:
    """Read the entity→industry map and the industry taxonomy from the registry.

    Best-effort and read-only: any failure (no table, no access) yields empty
    maps so the feed still publishes (industries section simply empty)."""
    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        return {}, {}
    try:
        from src.synth import entity_registry

        return entity_registry.entity_industry_map(), dict(entity_registry.INDUSTRIES)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load industry data failed: {exc}")
        return {}, {}


def load_entity_attributes() -> dict[str, dict[str, Any]]:
    """Per-entity classification attrs (ownership/certifications/ticker) from the
    registry, best-effort. {} when the table is unavailable."""
    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        return {}
    try:
        from src.synth import entity_registry

        return entity_registry.list_entity_attributes()
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load entity attributes failed: {exc}")
        return {}


def _load_macro() -> dict[str, Any] | None:
    """Read the macro slice from the latest structured digest (best-effort)."""
    try:
        from src.synth import digest_io

        digest = digest_io.load_latest_digest_from_s3()
        return (digest or {}).get("macro")
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load macro slice failed: {exc}")
        return None


def _load_gdelt_macro() -> list[dict[str, Any]]:
    """O3 (#138): the GDELT macro-theme headlines (Fed/rates/forex/funds),
    entity-less by design. Best-effort — a Lambda that never ran yet (or the
    daily sweep failing) must not affect the rest of the feed build."""
    try:
        from src.synth import digest_io

        digest = digest_io.load_latest_digest_from_s3()
        items = (digest or {}).get("gdelt_macro")
        return items if isinstance(items, list) else []
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load gdelt_macro slice failed: {exc}")
        return []


def _load_threads(digests_bucket: str) -> list[dict[str, Any]]:
    """Read incident-thread feed cards (ADR 003 Wave 2), best-effort. [] if absent."""
    try:
        from src.synth import threads

        body = boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=threads.INDEX_KEY
        )["Body"].read()
        return json.loads(body.decode("utf-8")).get("cards", [])
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load thread index failed: {exc}")
        return []


def _load_reg_lifecycles(digests_bucket: str) -> list[dict[str, Any]]:
    """Read regulatory-lifecycle thread cards (ADR 003 Wave 2), best-effort. [] if absent."""
    try:
        from src.synth import regulatory

        body = boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=regulatory.REG_LIFECYCLE_INDEX_KEY
        )["Body"].read()
        return json.loads(body.decode("utf-8")).get("cards", [])
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load reg-lifecycle index failed: {exc}")
        return []


def _load_financials(digests_bucket: str) -> list[dict[str, Any]]:
    """Read the per-issuer financial-statement store (issue #7), best-effort. [] if absent."""
    try:
        from src.ingest import cvm_financials

        records = cvm_financials.load_index(digests_bucket)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load financials index failed: {exc}")
        return []
    # #93: valuation needs a same-day price, so it is joined here (daily) rather than in the
    # monthly financials run. Best-effort — a quote outage leaves the statements intact.
    try:
        from src.synth import entity_registry, valuation

        tickers = {e["entity_id"]: e["ticker"] for e in entity_registry.list_entities()
                   if e.get("ticker")}
        valuation.attach(records, tickers)
    except Exception as exc:  # pragma: no cover - best-effort
        print(f"Warning: valuation join failed: {exc}")
    attach_issuer_kpis(records, _load_issuer_kpis(digests_bucket))
    return records


def _load_issuer_kpis(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """#152 issuer-workbook KPI store (monthly financials run), best-effort. {} if absent."""
    try:
        from src.ingest import mziq_workbooks

        return mziq_workbooks.kpis_by_entity(mziq_workbooks.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load issuer KPIs failed: {exc}")
        return {}


def attach_issuer_kpis(records: list[dict[str, Any]], kpis: dict[str, dict[str, Any]]) -> None:
    """#152 — join the issuer-reported ratios onto their CVM financials record as a SEPARATE
    ``issuer_kpis`` block, never into ``revenue`` or any top-level field that
    ``market_structure`` / ``bcg`` read. Attach-only: an issuer with no financials record is
    not given a synthetic one, so no card appears that the statements store does not back."""
    for rec in records:
        k = kpis.get(rec.get("entity_id"))
        if k:
            rec["issuer_kpis"] = {"period": k.get("period"), "period_label": k.get("period_label"),
                                  "source_url": k.get("source_url"), "metrics": k.get("metrics") or {}}


def _load_product_radar(digests_bucket: str | None) -> dict[str, Any]:
    """#159 ``product_radar/latest.json`` (daily cpo_radar run), best-effort. {} if absent."""
    if not digests_bucket:
        return {}
    try:
        from src.ingest import cpo_radar

        return attach_product_radar(cpo_radar.load_radar(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load product radar failed: {exc}")
        return {}


def attach_product_radar(radar: dict[str, Any] | None) -> dict[str, Any]:
    """The feed-facing slice of the radar: events/alerts + source status + product meta. The
    per-product ingestion telemetry (``coverage``, token/quota usage) stays in S3 — like
    ``source_runs`` it is operator detail, not a client's view of its market."""
    r = radar or {}
    if not r.get("events") and not r.get("sources"):
        return {}
    return {"as_of": r.get("as_of"), "generated_at": r.get("generated_at"),
            "window_days": r.get("window_days"), "thresholds": r.get("thresholds") or {},
            "sources": r.get("sources") or {},
            "products": [{k: p.get(k) for k in ("id", "name", "entity", "app")}
                         for p in (r.get("products") or [])],
            "events": list(r.get("events") or []), "alerts": list(r.get("alerts") or [])}


def scope_product_radar(radar: dict[str, Any] | None, row_ok: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """Entity-scope the radar for a tenant / entry projection: events, alerts and product meta
    survive only when bound to an in-scope entity (fail closed on unbound rows)."""
    if not radar:
        return {}
    return dict(radar,
                events=[e for e in (radar.get("events") or []) if row_ok(e)],
                alerts=[e for e in (radar.get("alerts") or []) if row_ok(e)],
                products=[p for p in (radar.get("products") or []) if row_ok(p)])


def _load_sector_events(digests_bucket: str | None, entity_attrs: dict[str, Any] | None
                        ) -> list[dict[str, Any]]:
    """#177 ``sector_events/latest.json`` (written by synth), best-effort. [] if absent.
    Affected entities are recomputed from THIS feed's ``entity_attrs`` (active roster)."""
    if not digests_bucket:
        return []
    try:
        from src.synth import sector_events

        events = sector_events.for_feed(sector_events.load_store(digests_bucket),
                                        entity_attrs=entity_attrs)
        return _canonicalize_sector_events(events, _canonical_map(entity_attrs))  # #377
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load sector events failed: {exc}")
        return []


def _load_enforcement(digests_bucket: str | None, entity_attrs: dict[str, Any] | None
                      ) -> list[dict[str, Any]]:
    """#193 ``enforcement/latest.json`` (the CCO sanctions/enforcement register, written by
    synth), best-effort. [] if absent. Industries/labels come from THIS feed's roster."""
    if not digests_bucket:
        return []
    try:
        from src.synth import enforcement

        return enforcement.for_feed(enforcement.load_store(digests_bucket), entity_attrs=entity_attrs)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load enforcement register failed: {exc}")
        return []


def _load_bcb_supervision(digests_bucket: str | None, entity_attrs: dict[str, Any] | None
                          ) -> dict[str, Any]:
    """#378 BCB supervision (PAS sanctions, Pix data incidents, open consultations) from
    ``reference/bcb_supervision.json`` (structured ingest), best-effort. {} if absent."""
    if not digests_bucket:
        return {}
    try:
        from src.ingest import bcb_supervision

        doc = json.loads(boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=bcb_supervision.STATE_KEY)["Body"].read())
        return bcb_supervision.for_feed(doc, entity_attrs=entity_attrs)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load BCB supervision failed: {exc}")
        return {}


def _scope_bcb_supervision(block: dict[str, Any] | None, industries: Any,
                           row_ok: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    from src.ingest import bcb_supervision

    return bcb_supervision.scope(block, industries or [], row_ok)


def _load_sanctions(digests_bucket: str | None, entity_attrs: dict[str, Any] | None
                    ) -> dict[str, Any]:
    """#381 international sanctions lists (UN/OFAC/EU/UK) from ``reference/sanctions.json``
    (sanctions ingest branch), best-effort. {} if absent."""
    if not digests_bucket:
        return {}
    try:
        from src.ingest import sanctions

        doc = json.loads(boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=sanctions.STATE_KEY)["Body"].read())
        return sanctions.for_feed(doc, entity_attrs=entity_attrs)
    except Exception as exc:  # noqa: BLE001 - best-effort
        print(f"Warning: load sanctions failed: {exc}")
        return {}


def _scope_sanctions(block: dict[str, Any] | None, industries: Any,
                     row_ok: Any) -> dict[str, Any]:
    from src.ingest import sanctions

    return sanctions.scope(block, industries or [], row_ok)


def _load_standard_setters(digests_bucket: str | None) -> dict[str, Any]:
    """#382 international standard-setters (BIS/BCBS/CPMI, FSB), best-effort. {} if absent."""
    if not digests_bucket:
        return {}
    try:
        from src.ingest import standard_setters

        doc = json.loads(boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=standard_setters.STATE_KEY)["Body"].read())
        return standard_setters.for_feed(doc)
    except Exception as exc:  # noqa: BLE001 - best-effort
        print(f"Warning: load standard setters failed: {exc}")
        return {}


def _scope_standard_setters(block: dict[str, Any] | None, industries: Any) -> dict[str, Any]:
    from src.ingest import standard_setters

    return standard_setters.scope(block, industries or [])


def _scope_enforcement(actions: list[dict[str, Any]] | None, industries: Any,
                       row_ok: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """#193 tenant / entry scoping: an entity-bound action follows its entity; an unbound one
    (a public act about an untracked institution) needs no industry or a licensed one."""
    from src.synth import enforcement

    return enforcement.scope(actions, industries or [], row_ok)


def scope_sector_events(events: list[dict[str, Any]] | None, industries: Any) -> list[dict[str, Any]]:
    """Tenant / entry scoping for #177 events: keep an event only when its industry is licensed.
    Fail closed — an event without an industry is dropped. Its affected-entity ids need no
    separate filter: they are exactly that (licensed) industry's roster."""
    keep = {str(i).strip().lower() for i in (industries or [])}
    return [e for e in (events or []) if str(e.get("industry") or "").strip().lower() in keep]


def _load_distress(digests_bucket: str) -> list[dict[str, Any]]:
    """Read the entity-tagged distress store (option A), best-effort. [] if absent."""
    try:
        from src.synth import distress

        idx = distress.load_index(digests_bucket)
        return distress.list_records(idx)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load distress index failed: {exc}")
        return []


def _load_reputation(digests_bucket: str) -> list[dict[str, Any]]:
    """Read the consumer-reputation stores: BCB complaints ranking (#31, the only one
    populated today) + ANS IGR for saúde suplementar (#140, default-off until the
    health-plan sub-entities are registered) + Reclame Aqui (built but parked, needs an
    authorized feed). Best-effort — each store is optional and absent stores are skipped.

    Records carry their own ``source``; downstream must read it rather than assume a
    provider (see agent_ask.reputation_cards)."""
    out: list[dict[str, Any]] = []
    try:
        from src.ingest import bcb_reclamacoes

        out += bcb_reclamacoes.list_records(bcb_reclamacoes.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load BCB reclamações store failed: {exc}")
    try:
        from src.ingest import reclame_aqui

        out += reclame_aqui.list_records(reclame_aqui.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load Reclame Aqui store failed: {exc}")
    try:
        from src.ingest import ans_igr

        out += ans_igr.list_records(ans_igr.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load ANS IGR store failed: {exc}")
    return out


def _load_market_share(digests_bucket: str) -> dict[str, float]:
    """Read the IF.data market-share store (ADR 015 §3) as {entity_id: share_pct},
    best-effort. {} when absent so entities emit market_share_pct=null."""
    try:
        from src.ingest import bcb_ifdata

        return bcb_ifdata.share_by_entity(bcb_ifdata.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load IF.data market-share store failed: {exc}")
        return {}


def _load_soundness(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """Read the prudential-solvency store (ADR 022 Tier A) as {entity_id: {basileia,...,band}},
    best-effort. {} when absent so entities emit soundness=null."""
    try:
        from src.ingest import bcb_soundness

        return bcb_soundness.soundness_by_entity(bcb_soundness.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load prudential-solvency store failed: {exc}")
        return {}


def _load_balancete(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """Read the monthly balancete store (ADR 022 Tier B) as {entity_id: trajectory} (latest + MoM),
    best-effort. {} when absent so entities emit balancete=null."""
    try:
        from src.ingest import bcb_balancete

        return bcb_balancete.trajectory_by_entity(bcb_balancete.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load balancete store failed: {exc}")
        return {}


def _load_financial_tone(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """Read the FinBERT financial-tone store (ADR 022 Phase 5) as {entity_id: {net, corpus}},
    best-effort. Labelled inference; corpus='pilar3' (real risk-report text) or 'solvency_facts'."""
    try:
        from src.synth import financial_tone

        idx = financial_tone.load_index(digests_bucket)
        return {eid: {"net": r.get("financial_tone_net"), "corpus": r.get("corpus")}
                for eid, r in (idx.get("records") or {}).items()
                if r.get("financial_tone_net") is not None}
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load financial-tone store failed: {exc}")
        return {}


def _load_fundamentals(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """Read the competitor-fundamentals store (ADR 022 Tier-1) as {entity_id: {roe,roa,...}},
    best-effort. Labelled inference (ROE/ROA annualised)."""
    try:
        from src.ingest import bcb_fundamentals

        return bcb_fundamentals.fundamentals_by_entity(bcb_fundamentals.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load fundamentals store failed: {exc}")
        return {}


def _load_inadimplencia(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """Read the NPL/inadimplência store (ADR 022 Tier-2) as {entity_id: {npl_total, band, ...}},
    best-effort. Delinquency 15+ dias (broader than 90+), labelled."""
    try:
        from src.ingest import bcb_inadimplencia

        return bcb_inadimplencia.npl_by_entity(bcb_inadimplencia.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load inadimplência store failed: {exc}")
        return {}


def _load_resultados(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """Read the operating-efficiency store (ADR 022 Tier-3) as {entity_id: {opex_ativo_pct}},
    best-effort. Annualised opex ÷ ativo from the balancete P&L, labelled inference."""
    try:
        from src.ingest import bcb_resultados

        return bcb_resultados.resultados_by_entity(bcb_resultados.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load resultados store failed: {exc}")
        return {}


def _load_km1(digests_bucket: str) -> dict[str, dict[str, Any]]:
    """Read the Pilar 3 KM1 store (multi-bank LCR/NSFR/Basileia via DASFN) as {entity_id: {...}},
    best-effort. LCR/NSFR are the liquidity metrics NOT in IF.data."""
    try:
        from src.ingest import bcb_km1

        return bcb_km1.km1_by_entity(bcb_km1.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load Pilar 3 KM1 store failed: {exc}")
        return {}


def _load_coverage_gaps(digests_bucket: str) -> list[dict[str, Any]]:
    """Read the coverage-gap store (ADR-014), best-effort. [] if absent."""
    try:
        from src.synth import coverage

        idx = coverage.load_index(digests_bucket)
        return coverage.list_open(idx)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load coverage gaps failed: {exc}")
        return []


def _load_relational(digests_bucket: str) -> list[dict[str, Any]]:
    """Read factual relational (co_mention) cards (ADR 003 Wave 3), best-effort. [] if absent."""
    try:
        from src.synth import relational

        body = boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=relational.GRAPH_INDEX_KEY
        )["Body"].read()
        return json.loads(body.decode("utf-8")).get("cards", [])
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load relational cards failed: {exc}")
        return []


def _load_graph_proposals(digests_bucket: str) -> list[dict[str, Any]]:
    """Read pending graph proposals: relational edges + operative persons (Wave 3)."""
    out: list[dict[str, Any]] = []
    try:
        from src.synth import operatives, relational

        s3 = boto3.client("s3")
        for key in (relational.RELATIONAL_PROPOSALS_KEY,
                    operatives.PERSON_PROPOSALS_KEY):
            try:
                body = s3.get_object(Bucket=digests_bucket, Key=key)["Body"].read()
                out.extend(json.loads(body.decode("utf-8")).get("proposals", []))
            except Exception:
                continue
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load graph proposals failed: {exc}")
    return out


def _load_swot_proposals(digests_bucket: str) -> list[dict[str, Any]]:
    """Read pending SWOT proposals — reconcile (ADR 004 step 3), cold-start seeds
    (step 4), and staleness re-reviews (belief maintenance). All are review-gated and
    render in the same war-room panel."""
    out: list[dict[str, Any]] = []
    s3 = boto3.client("s3")
    from src.synth import (ansoff, bcg, four_corners, pestle, porter,
                           seven_s, swot_maintenance, swot_reconcile, swot_seed, tows)

    for key in (swot_reconcile.PROPOSALS_KEY, swot_seed.SEED_PROPOSALS_KEY,
                swot_maintenance.MAINTENANCE_PROPOSALS_KEY, tows.TOWS_PROPOSALS_KEY,
                porter.PORTER_PROPOSALS_KEY, pestle.PESTLE_PROPOSALS_KEY,
                ansoff.ANSOFF_PROPOSALS_KEY, bcg.BCG_PROPOSALS_KEY,
                four_corners.FOUR_CORNERS_PROPOSALS_KEY, seven_s.SEVEN_S_PROPOSALS_KEY):
        try:
            body = s3.get_object(Bucket=digests_bucket, Key=key)["Body"].read()
            out.extend(json.loads(body.decode("utf-8")).get("proposals", []))
        except Exception:  # pragma: no cover - best-effort, read-only (may be absent)
            continue
    return out


def _load_swot(digests_bucket: str) -> dict[str, Any] | None:
    """Read the compact SWOT belief index (ADR 004 step 2), best-effort. None if absent."""
    try:
        from src.synth import swot_store

        body = boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=swot_store.INDEX_KEY
        )["Body"].read()
        return json.loads(body.decode("utf-8"))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: load SWOT index failed: {exc}")
        return None


def _load_tows_curated(digests_bucket: str) -> dict[str, list[dict[str, Any]]]:
    """ADR 006: load curated TOWS beliefs from swot/curated.json, grouped by entity."""
    try:
        from src.synth import swot_store

        body = boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=swot_store.CURATED_KEY
        )["Body"].read()
        data = json.loads(body.decode("utf-8"))
        retired = {r.get("target_bullet_id") for r in data.get("retirements", [])
                   if r.get("target_bullet_id")}
        by_ent: dict[str, list[dict[str, Any]]] = {}
        for b in data.get("bullets", []):
            if b.get("framework") != "tows":
                continue
            if b.get("id") in retired:
                continue
            ent = b.get("entity")
            if ent:
                by_ent.setdefault(ent, []).append({
                    "dimension": b.get("dimension"),
                    "text": b.get("text"),
                    # the drafter's own confidence (for the dashboard heatmap);
                    # legacy bullets without it fall back to the curated pin.
                    "confidence": b.get("confidence", swot_store.CURATED_CONFIDENCE),
                    "status": "active",
                    "origin": b.get("origin"),
                })
        return by_ent
    except Exception:
        return {}


def _load_porter_curated(digests_bucket: str) -> dict[str, list[dict[str, Any]]]:
    """ADR 006: load curated Porter beliefs from swot/curated.json, grouped by entity."""
    return _load_fw_curated(digests_bucket, "porter")


# #377: frameworks whose proposals may carry a label-only radar source line (#369/#373).
# Bullets approved before the curated record kept it get it joined back at read time.
RADAR_PROPOSAL_STORES = {"ansoff": "ansoff/proposals.json",
                         "four_corners": "four_corners/proposals.json"}


def _radar_by_proposal(proposals_doc: dict[str, Any] | None) -> dict[str, list[dict[str, str]]]:
    """proposal id -> [{id, label}] (label-only; anything else on the ref is dropped). Pure."""
    out: dict[str, list[dict[str, str]]] = {}
    for p in (proposals_doc or {}).get("proposals") or []:
        refs = [{"id": str(r["id"]), "label": str(r["label"])}
                for r in (p.get("radar_evidence") or [])
                if isinstance(r, dict) and r.get("id") and r.get("label")]
        if refs and p.get("id"):
            out[str(p["id"])] = refs
    return out


def _load_fw_curated(digests_bucket: str, framework: str) -> dict[str, list[dict[str, Any]]]:
    """ADR 006: load curated beliefs for a framework from swot/curated.json, grouped by entity."""
    try:
        from src.synth import swot_store

        s3c = boto3.client("s3")
        body = s3c.get_object(
            Bucket=digests_bucket, Key=swot_store.CURATED_KEY
        )["Body"].read()
        data = json.loads(body.decode("utf-8"))
        radar_by_id: dict[str, list[dict[str, str]]] = {}
        if framework in RADAR_PROPOSAL_STORES:
            try:
                radar_by_id = _radar_by_proposal(json.loads(s3c.get_object(
                    Bucket=digests_bucket, Key=RADAR_PROPOSAL_STORES[framework])["Body"].read()))
            except Exception:
                radar_by_id = {}
        retired = {r.get("target_bullet_id") for r in data.get("retirements", [])
                   if r.get("target_bullet_id")}
        by_ent: dict[str, list[dict[str, Any]]] = {}
        for b in data.get("bullets", []):
            if b.get("framework") != framework:
                continue
            if b.get("id") in retired:
                continue
            ent = b.get("entity")
            if ent:
                by_ent.setdefault(ent, []).append({
                    "dimension": b.get("dimension"),
                    "text": b.get("text"),
                    # the drafter's own confidence (for the dashboard heatmap);
                    # legacy bullets without it fall back to the curated pin.
                    "confidence": b.get("confidence", swot_store.CURATED_CONFIDENCE),
                    "status": "active",
                    "origin": b.get("origin"),
                    # #377: evidence count + label-only radar source line (#369) for /exec.
                    "n_evidence": len(b.get("evidence") or []),
                    **({"radar_evidence": radar} if (radar := b.get("radar_evidence")
                                                       or radar_by_id.get(str(b.get("id")))) else {}),
                })
        return by_ent
    except Exception:
        return {}


def _load_fw_updates_by_narrative(digests_bucket: str) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Map narrative id -> {framework: [{dimension, text, confidence, date}]} for the
    framework bullets that cite that narrative in their ``evidence``.

    Powers the on-card framework strips: a card shows a framework strip ONLY when
    that framework CHANGED for this narrative — the caller keeps rows whose bullet
    ``date`` (the belief's change/draft date, stable across mere re-approvals)
    equals the card's run date, so a standing-but-unchanged belief draws no strip.
    SWOT bullets carry no ``framework`` key, so they are keyed as ``swot``."""
    try:
        from src.synth import swot_store

        body = boto3.client("s3").get_object(
            Bucket=digests_bucket, Key=swot_store.CURATED_KEY
        )["Body"].read()
        data = json.loads(body.decode("utf-8"))
        retired = {r.get("target_bullet_id") for r in data.get("retirements", [])
                   if r.get("target_bullet_id")}
        out: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for b in data.get("bullets", []):
            if b.get("id") in retired:
                continue
            fw = b.get("framework") or "swot"
            row = {
                "dimension": b.get("dimension"),
                "text": b.get("text"),
                "confidence": b.get("confidence", swot_store.CURATED_CONFIDENCE),
                "date": str(b.get("date") or "")[:10],
            }
            for nid in dict.fromkeys(b.get("evidence") or []):  # dedup, keep order
                if nid:
                    out.setdefault(nid, {}).setdefault(fw, []).append(row)
        return out
    except Exception:
        return {}


def feed_size_metrics(new_bytes: int, prev_bytes: int | None) -> list[dict[str, Any]]:
    """ADR 030 size watch: feed.json size, and its change against the previous publish. A jump
    or a drop over 30% in one run pages: on 2026-11-02 a run took feed.json to 7.2 MB and the
    widest tenant's /api/feed went past Lambda's 6 MB response cap; a sudden drop is lost data."""
    out = [{"MetricName": "FeedJsonBytes", "Value": new_bytes, "Unit": "Bytes"}]
    if prev_bytes:
        out.append({"MetricName": "FeedGrowthPct", "Unit": "Percent",
                    "Value": round((new_bytes - prev_bytes) * 100.0 / prev_bytes, 2)})
    return out


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Build feed.json from recent narratives and publish it to the site bucket."""
    digests_bucket = os.environ.get("ONCA_DIGESTS_BUCKET")
    site_bucket = os.environ.get("ONCA_SITE_BUCKET")
    window_days = int(os.environ.get("ONCA_FEED_WINDOW_DAYS", "14"))
    # The week before the window: Mapa Competitivo trajectory only, never published as cards.
    history_days = int(os.environ.get("ONCA_FEED_HISTORY_DAYS", "21"))

    if not digests_bucket:
        return {"statusCode": 200, "body": json.dumps({"status": "no_digests_bucket"})}

    try:
        narratives, history = load_narrative_history(digests_bucket, window_days, history_days)
    except Exception as exc:  # pragma: no cover - the trajectory is best-effort; the feed is not
        print(f"Warning: narrative history skipped: {exc}")
        narratives, history = load_recent_narratives(digests_bucket, window_days), []
    # Attach the frameworks each narrative CHANGED on its run — a framework strip
    # shows only when this ticket actually moved that framework (a bullet whose
    # change-date matches the card's run date), not merely because the entity has a
    # standing belief citing this narrative. Keeps cards showing only the few
    # frameworks their signal touched (empty box filled / belief updated).
    fw_updates = _load_fw_updates_by_narrative(digests_bucket)
    for n in narratives:
        if not isinstance(n, dict):
            continue
        upd = fw_updates.get(n.get("id"))
        if not upd:
            continue
        run_date = (n.get("run_date") or n.get("as_of") or "")[:10]
        changed: dict[str, list[dict[str, Any]]] = {}
        for fw, rows in upd.items():
            fresh = [{"dimension": r["dimension"], "text": r["text"], "confidence": r["confidence"]}
                     for r in rows if r.get("date") == run_date]
            if fresh:
                changed[fw] = fresh
        if changed:
            n["fw_updates"] = changed
    industry_map, industry_meta = load_industry_data()
    feed = build_feed(
        narratives,
        reviews=load_pending_reviews(),
        industry_map=industry_map,
        industry_meta=industry_meta,
        macro=_load_macro(),
        gdelt_macro=_load_gdelt_macro(),
        swot=_load_swot(digests_bucket),
        tows_curated=_load_tows_curated(digests_bucket),
        porter_curated=_load_porter_curated(digests_bucket),
        pestle_curated=_load_fw_curated(digests_bucket, "pestle"),
        ansoff_curated=_load_fw_curated(digests_bucket, "ansoff"),
        bcg_curated=_load_fw_curated(digests_bucket, "bcg"),
        four_corners_curated=_load_fw_curated(digests_bucket, "four_corners"),
        seven_s_curated=_load_fw_curated(digests_bucket, "seven_s"),
        swot_proposals=_load_swot_proposals(digests_bucket),
        graph_proposals=_load_graph_proposals(digests_bucket),
        thread_cards=(_load_threads(digests_bucket) + _load_reg_lifecycles(digests_bucket)
                      + _load_relational(digests_bucket)),
        distress=_load_distress(digests_bucket),
        entity_attrs=load_entity_attributes(),
        coverage_gaps=_load_coverage_gaps(digests_bucket),
        reputation=_load_reputation(digests_bucket),
        financials=_load_financials(digests_bucket),
        market_share=_load_market_share(digests_bucket),
        soundness=_load_soundness(digests_bucket),
        balancete=_load_balancete(digests_bucket),
        financial_tone=_load_financial_tone(digests_bucket),
        fundamentals=_load_fundamentals(digests_bucket),
        inadimplencia=_load_inadimplencia(digests_bucket),
        resultados=_load_resultados(digests_bucket),
        pilar3_km1=_load_km1(digests_bucket),
        history_narratives=history,
    )
    # ADR 018 Phase 3: continuous integrity audit over the registry + this feed —
    # operator-facing findings (scoped OUT of the entry/tenant slices below).
    try:
        from src.synth import entity_registry, integrity

        ents = entity_registry.list_entities()
        feed["integrity"] = integrity.audit(feed, ents)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: integrity audit skipped: {exc}")
        ents = []
        feed["integrity"] = {"findings": [], "counts": {}, "total": 0}
    # Product ingestion enrichment (R1–R6): certifications/firmographics per entity + source-health
    # / market-structure / pricing — grounded in registry+feed data. Best-effort, before executive.
    try:
        from src.synth import product_intel

        product_intel.enrich_feed(feed)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: product enrichment skipped: {exc}")
    # #364: lifecycle gate — a liquidated / bankrupt / intervened entity gets no growth
    # frameworks and no industry-inferred BCB badge. After the enrichment above (which adds the
    # badge) and before the executive block (which re-projects SWOT/TOWS into officer panels).
    try:
        from src.synth import lifecycle

        lifecycle.apply_gate(feed)
    except Exception as exc:  # pragma: no cover - best-effort
        print(f"Warning: lifecycle gate skipped: {exc}")
    # SURF-8: expected-but-absent signals (ADR-003 silence axis) as a cross-officer quiet-alert.
    # Read-only projection at feed-build — NOT written to narratives/, so it never resets an
    # entity's freshness (the feedback loop the silence pipeline guards against).
    try:
        from src.synth import feature_store, silence

        _ea = feed.get("entity_attrs") or {}
        _feat = feature_store.load_features(digests_bucket)
        feed["silence"] = [{
            "entity": c["entity"], "label": c["label"],
            "industries": ((_ea.get(c["entity"]) or {}).get("industries") or []),
            "days_since_last": c["days_since_last"], "mean_gap_days": c["mean_gap_days"],
            "silence_tier": c["silence_tier"], "score": silence._silence_score(c),
            "last_seen": c["last_seen"], "briefing": silence.build_narrative(c)["narrative"],
        } for c in silence.nominate(_feat, recent_narratives=feed.get("feed") or [])]
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: silence projection skipped: {exc}")
        feed["silence"] = []
    # #76/R5: real per-INGESTER run telemetry (reliability) — complements the feed-derived
    # lens-freshness proxy (feed.source_health) by exposing sources that ERRORED or never ran,
    # which the proxy cannot see. Read-only load of the durable source-health store.
    try:
        from src.ingest import source_health as _sh

        feed["source_runs"] = _sh.as_rows(_sh.load_index(digests_bucket))
        feed["coverage_confidence"] = _sh.coverage_confidence(feed["source_runs"])
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: source_runs load skipped: {exc}")
        feed["source_runs"] = []
        feed["coverage_confidence"] = {"score": None, "n_sources": 0, "n_healthy": 0, "n_attention": 0, "n_lagging": 0}
    # Source-coverage roadmap ("Fontes" rail tab): every acquisition route, live or
    # rejected, with its number measured off this feed rather than asserted.
    # MUST run after source_health/source_runs are attached above — it joins to both,
    # and running it earlier silently yields a roadmap with no numbers on it.
    try:
        from src.synth import source_coverage

        feed["source_coverage"] = source_coverage.build(feed, n_entities=len(ents) or None)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: source coverage skipped: {exc}")
        feed["source_coverage"] = {}
    # #75/R3: system-wide IF.data market size (SFN asset base) + leaders — the credit/asset-stock
    # size the CVM-revenue market_structure (listed issuers only) can't give. Read-only.
    try:
        from src.ingest import bcb_ifdata as _ifd

        feed["ifdata_market"] = _ifd.system_size(_ifd.load_index(digests_bucket))
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: ifdata_market load skipped: {exc}")
        feed["ifdata_market"] = {}
    # #159: CPO Product Radar (daily cpo_radar ingester) — attached before the executive block
    # so build_cpo can project it. Best-effort: absent store → {} and the panel says so.
    feed["product_radar"] = _load_product_radar(digests_bucket)
    # #177: industry-level regulatory events (synth → sector_events/latest.json), attached before
    # the executive block so CRO reg_threat / n_changes / "Eventos setoriais" can project them.
    feed["sector_events"] = _load_sector_events(digests_bucket, feed.get("entity_attrs"))
    # #193: the CCO sanctions/enforcement register (BCB liquidações, SPA/COAF/CVM sanctions,
    # CEIS/CNEP, enforcement news) — attached before the executive block so build_cco sees it.
    feed["enforcement"] = _load_enforcement(digests_bucket, feed.get("entity_attrs"))
    # #378: BCB supervision (PAS, Pix data incidents, consultations) for the CRO board.
    feed["bcb_supervision"] = _load_bcb_supervision(digests_bucket, feed.get("entity_attrs"))
    # #381: international sanctions lists (Brazil-linked designations + roster matches) — CCO.
    feed["sanctions"] = _load_sanctions(digests_bucket, feed.get("entity_attrs"))
    # #382: international standard-setters → CRO "Padrões internacionais" (early warning).
    feed["standard_setters"] = _load_standard_setters(digests_bucket)
    # ADR 021 §D/§G: the per-officer executive block (read-track: CSO), industry-scoped.
    # Derived from the feed above — no new data; best-effort so a failure never blocks publish.
    try:
        from src.synth import decision_log, engagement_log, executive

        try:
            _decisions = decision_log.list_decisions()  # OncaDecisionLog → §E metrics
        except Exception as exc:  # pragma: no cover - decision store best-effort
            print(f"Warning: decision log read skipped: {exc}")
            _decisions = []
        try:
            _engagement = engagement_log.list_engagement()  # OncaEngagementLog → §E engagement
        except Exception as exc:  # pragma: no cover - engagement store best-effort
            print(f"Warning: engagement log read skipped: {exc}")
            _engagement = []
        try:  # §E TDR: the per-tenant baseline is RECORDED (durable store, else env), never assumed.
            _tdr_base = decision_log.get_tdr_baseline()
        except Exception:  # pragma: no cover - baseline store best-effort
            _tdr_base = None
        if _tdr_base is None:
            try:
                _tdr_base = float(os.environ.get("ONCA_TDR_BASELINE_HOURS") or 0) or None
            except (TypeError, ValueError):
                _tdr_base = None
        try:  # DEC-1: outcome-review window (days a decision may stay pendente before it is due).
            _review_days = int(os.environ.get("ONCA_OUTCOME_REVIEW_DAYS") or 7)
        except (TypeError, ValueError):
            _review_days = 7
        _push_stats: dict[str, Any] = {}
        try:  # #165 operator-only: phone usage by device class (the M2 store-app gate evidence)
            from src.synth import mobile_usage
            feed["mobile_usage"] = mobile_usage.build(_engagement, _decisions)
            if os.environ.get("ONCA_PUSH_TABLE"):   # #167 send/delivered/opened counters
                from src.dashboard import push as _push
                _push_stats = _push.stats()
                feed["mobile_usage"]["push"] = {k: v for k, v in _push_stats.items() if k != "users_by_tenant"}
        except Exception as exc:  # pragma: no cover - best-effort, read-only
            print(f"Warning: mobile usage skipped: {exc}")
        try:  # #288 operator-only: per-tenant adoption ("Uso por cliente"), internal traffic excluded
            from src.synth import tenant_usage
            _tenants: list[dict[str, Any]] = []
            if os.environ.get("ONCA_TENANT_CONFIG_TABLE"):
                from src.dashboard.tenant_config import list_tenant_items
                _tenants = list_tenant_items()
            feed["tenant_usage"] = tenant_usage.build(
                _engagement, _tenants, push_by_tenant=_push_stats.get("users_by_tenant"))
        except Exception as exc:  # pragma: no cover - best-effort, read-only
            print(f"Warning: tenant usage skipped: {exc}")
        feed["executive"] = executive.build_executive(feed, decisions=_decisions,
                                                       engagement=_engagement, tdr_baseline_hours=_tdr_base,
                                                       outcome_review_days=_review_days)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: executive block skipped: {exc}")
        feed["executive"] = {"officers": [], "cso": {}}
    try:
        _apply_sales_tiers(feed)
    except Exception as exc:  # pragma: no cover - best-effort, read-only
        print(f"Warning: sales tier tagging skipped: {exc}")
    # Weekly CSO brief PUSH delivery (pilot-persona loop habit lever) — turns the /exec board
    # into a delivered ritual (Teams/Slack/email) instead of a dashboard you have to visit.
    # Gated OFF by default; fail-closed per channel (weekly_digest degrades to None when a
    # channel's webhook/email isn't configured — nothing sent, nothing fabricated). Runs only
    # on the configured weekday so a once-daily pipeline doesn't re-send every day.
    _sector_report = None
    if os.environ.get("ONCA_WEEKLY_DIGEST", "false").lower() in ("1", "true", "yes"):
        try:
            import datetime as _dt

            from src.dashboard import weekly_digest

            _wd_day = int(os.environ.get("ONCA_DIGEST_WEEKDAY", "0"))  # 0 = Monday
            # Schedule off the RUN date, not feed.as_of. `as_of` is the CORPUS date — on a
            # Monday run it commonly still reads Sunday (verified live 2026-09-21), so gating
            # on it shifts the brief a day and, worse, skips the week entirely whenever no
            # digest carries that Monday's date. The recipient would never know.
            _as_of = _dt.date.today()
            _wd_bucket = os.environ.get("ONCA_DIGESTS_BUCKET")
            # The weekday gate alone would send three times every Monday — the pipeline runs
            # 3x/day and each run rebuilds the feed. `should_send` adds a dated marker so the
            # send is once-per-day; only a run that actually delivered marks it, so a run
            # blocked by bad config leaves the day open for the next one to retry.
            if weekly_digest.should_send(
                    _as_of.isoformat(), weekday=_wd_day, bucket=_wd_bucket):
                _report = weekly_digest.send_weekly_digest(
                    feed, dashboard_url=os.environ.get("ONCA_DASHBOARD_URL"))
                print(f"Weekly CSO digest ({_as_of}): {_report}")
                if _wd_bucket and weekly_digest.delivered(_report):
                    weekly_digest.mark_sent(_wd_bucket, _as_of.isoformat(), _report)
            # #159: the weekly CPO Product Radar digest — same weekday and channels, its own
            # opt-in flag and its OWN dated marker: a CSO retry never re-sends it, and a failed
            # CPO send is retried by the day's later runs regardless of the CSO brief.
            if os.environ.get("ONCA_CPO_DIGEST", "false").lower() in ("1", "true", "yes") \
                    and weekly_digest.should_send(_as_of.isoformat(), weekday=_wd_day,
                                                  bucket=_wd_bucket, key=weekly_digest.CPO_SENT_KEY):
                try:
                    _cpo = weekly_digest.send_cpo_digest(
                        feed, dashboard_url=os.environ.get("ONCA_DASHBOARD_URL"),
                        as_of=_as_of.isoformat())
                    print(f"Weekly CPO radar digest ({_as_of}): {_cpo}")
                    if _wd_bucket and weekly_digest.delivered(_cpo):
                        weekly_digest.mark_sent(_wd_bucket, _as_of.isoformat(), _cpo,
                                                key=weekly_digest.CPO_SENT_KEY)
                except Exception as exc:  # pragma: no cover - best-effort
                    print(f"Warning: CPO radar digest skipped: {exc}")
            # Per-sector opt-in digest (owner 2026-10-02): one email per opted-in user to their
            # own login email, one section per opted sector still licensed today. Same weekday
            # gate; de-duplicated PER USER (`last_sent` on the opt-in row), so the day's later
            # runs only retry users that failed.
            if os.environ.get("ONCA_SECTOR_DIGEST", "false").lower() in ("1", "true", "yes") \
                    and os.environ.get("ONCA_PUSH_TABLE") \
                    and weekly_digest.should_send(_as_of.isoformat(), weekday=_wd_day):
                try:
                    from src.dashboard import digest_optin

                    _sector_report = digest_optin.send_sector_digests(feed, today=_as_of.isoformat())
                    print(f"Weekly sector digests ({_as_of}): {_sector_report}")
                except Exception as exc:  # pragma: no cover - best-effort
                    print(f"Warning: sector digests skipped: {exc}")
        except Exception as exc:  # pragma: no cover - best-effort, never blocks publish
            print(f"Warning: weekly digest skipped: {exc}")
    # ADR 019 Phase 3b — vertical feed scoping: a sectorial deployment publishes ONLY its
    # own vertical's industries. financial-services (default) spans the whole taxonomy →
    # vertical_industries is None → no scoping, so Onça's feed is unchanged (non-breaking).
    from src.ingest import registry as _registry

    _vertical = os.environ.get("ONCA_VERTICAL", _registry.VERTICAL_FS)
    _vinds = _registry.vertical_industries(_vertical)
    if _vinds is not None:
        feed = scope_feed_to_modules(feed, _vinds)
        feed["vertical"] = _vertical

    body = json.dumps(feed, ensure_ascii=False, default=_json_default).encode("utf-8")
    # ADR 016: the entry-scoped slice (entry-tier industries only) — written alongside
    # the full feed so the Entry Portal serves ONLY entry data (no higher-tier leak).
    entry_feed = derive_entry_feed(feed)
    entry_body = json.dumps(entry_feed, ensure_ascii=False, default=_json_default).encode("utf-8")
    # E2 (#154): the public conversion sample, derived from the entry slice above.
    sample_feed = derive_sample_feed(feed)
    sample_body = json.dumps(
        sample_feed, ensure_ascii=False, default=_json_default
    ).encode("utf-8")

    published = None
    if site_bucket:
        s3 = boto3.client("s3")
        try:
            prev_bytes = s3.head_object(Bucket=site_bucket, Key=FEED_KEY)["ContentLength"]
        except Exception:  # noqa: BLE001 - first publish, or no read grant: no growth figure
            prev_bytes = None
        try:
            s3.put_object(
                Bucket=site_bucket,
                Key=FEED_KEY,
                Body=body,
                ContentType="application/json",
                CacheControl="no-cache",
            )
            published = f"s3://{site_bucket}/{FEED_KEY}"
            # Issue #109: a heartbeat metric so a CloudWatch alarm can catch feed staleness —
            # a case the pipeline's OWN failure alarms can't see, since a run can succeed end
            # to end and still publish nothing new (e.g. every source returns empty). Missing
            # data is what the alarm treats as breaching, not this metric's absence of a value.
            try:
                boto3.client("cloudwatch").put_metric_data(
                    Namespace="Onca",
                    MetricData=[{"MetricName": "FeedPublished", "Value": 1, "Unit": "Count"},
                                *feed_size_metrics(len(body), prev_bytes)],
                )
            except Exception as exc:  # pragma: no cover - metric emission is best-effort
                print(f"Warning: FeedPublished metric skipped: {exc}")
        except Exception as exc:  # pragma: no cover - publish is best-effort
            print(f"Warning: feed publish failed: {exc}")
        try:
            s3.put_object(
                Bucket=site_bucket,
                Key=ENTRY_FEED_KEY,
                Body=entry_body,
                ContentType="application/json",
                CacheControl="no-cache",
            )
        except Exception as exc:  # pragma: no cover - publish is best-effort
            print(f"Warning: entry feed publish failed: {exc}")
        try:
            s3.put_object(
                Bucket=site_bucket,
                Key=SAMPLE_FEED_KEY,
                Body=sample_body,
                ContentType="application/json",
                CacheControl="no-cache",
            )
        except Exception as exc:  # pragma: no cover - publish is best-effort
            print(f"Warning: sample feed publish failed: {exc}")

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "status": "ok",
                "as_of": feed["as_of"],
                "feed_count": len(feed["feed"]),
                "entry_feed_count": len(entry_feed["feed"]),
                "sample_feed_count": len(sample_feed["feed"]),
                "entities": len(feed["entities"]),
                "industries_covered": sum(1 for i in feed["industries"] if i["covered"]),
                "industry_coverage_gaps": [
                    i["slug"] for i in feed["industries"] if i["coverage_gap"]
                ],
                "reviews_pending": len(feed["reviews"]),
                "published": published,
                "sector_digest": _sector_report,
            }
        ),
    }
