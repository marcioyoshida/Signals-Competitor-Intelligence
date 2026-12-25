"""ADR 021 §D/§G — the per-officer executive blocks (`feed.executive`).

Four **enriched** officer dashboards (CSO/CRO/CCO/CPO), each a DERIVED, per-industry-aware view
built entirely from fields the feed already carries — no new data, no fabrication. Every panel
item references a real card/entity id so the v3 app links to its grounding; composite scores
(e.g. the Strategic Climate Index) are transparent, documented formulas surfaced as *inferences*,
never facts.

Industry scoping (§G) is a client-side filter: each item carries `industries` (empty ⇒
sector-agnostic, shown under every sector); per-industry headline aggregates are precomputed
here under each block's `by_industry[slug]` (+ `__all__`). Defamation guardrail: distress on an
executive surface is gated to CONFIRMED confidence (`_trusted_distress`) — `reported` news
distress carries the #33 counterparty mis-attribution risk and stays off the board.
"""
from __future__ import annotations

import re

from itertools import zip_longest
from typing import Any

from src.synth import card_brief
from src.synth.regulatory import _INDUSTRY_PT
from src.synth.fmt_br import num, pct, pp, signed, signed_pct
from src.synth.text_pt import pt_count

ALL = "__all__"
# Internal ids (decision log, KB, act API). Display names: Estratégia, Regulatório, Risco,
# Compliance, Produto — no C-suite acronyms reach a user (owner, 2026-11-12).
OFFICERS = ("cso", "cro", "risk", "cco", "cpo")

_MOVE_TOPICS = {"concorrencia", "novos_entrantes"}
_MOVE_LENSES = {"entrants", "ofertas", "market"}
_MA_CUES = ("aquisi", "fusão", "fusao", "compra", "incorpora", "joint venture", "m&a", "cade")
_REG_KINDS = ("regulatory_lifecycle", "regulatory_fusion")


# --- shared helpers -------------------------------------------------------------------
def _cards(feed: dict[str, Any]) -> list[dict[str, Any]]:
    # #371–#375: a derived card that exists only because CPO-radar (YouTube) evidence widened its
    # gate is `radar_backed`; Ameaça/Manchetes/Sinais/Movimentos/Momentum stay narrative-driven
    # (owner, 2026-11-08), so the executive panels never read it. It stays in the feed itself.
    return [c for c in (feed.get("feed") or []) if isinstance(c, dict) and not c.get("radar_backed")]


def _in_industry(item: dict[str, Any], slug: str | None) -> bool:
    if not slug or slug == ALL:
        return True
    inds = set(item.get("industries") or []) | set(item.get("affected_industries") or [])
    return slug in inds


def _is_opportunity(c: dict[str, Any]) -> bool:
    """An O card, or a competitor's setback (sign "-" on a card about an entity). A rule's
    sector-wide Threat (regulatory swot_hint T/-, no entity) is a burden on everyone,
    never an opportunity (RN ANS 683 sat first in Oportunidades on 2026-11-16)."""
    h = c.get("swot_hint") or {}
    if h.get("dimension") == "O":
        return True
    if h.get("sign") != "-":
        return False
    return bool(c.get("entity") or c.get("entities")) and not h.get("instrument")

def _threat(card: dict[str, Any]) -> float:
    """Threat on a 0–100 scale (feed threat_score is 0–1)."""
    try:
        v = float(card.get("threat_score") or 0)
    except (TypeError, ValueError):
        return 0.0
    return v * 100 if v <= 1 else v


def _third_party_distress(feed: dict[str, Any]) -> list[dict[str, Any]]:
    """#356/#357: trusted distress of an entity's ECONOMIC GROUP or of a CORRESPONDENT it
    contracts — a third-party risk for the entity's compliance officer, never the entity's own
    insolvency (kept out of `_trusted_distress` and its tiles)."""
    from src.synth.distress import TRUSTED_CONFIDENCE

    return [d for d in (feed.get("distress") or [])
            if d.get("confidence") in TRUSTED_CONFIDENCE and d.get("entity")
            and d.get("role") in ("group", "correspondent")]


def _trusted_distress(feed: dict[str, Any]) -> list[dict[str, Any]]:
    """Distress safe for an executive/board surface: CONFIRMED confidence only. `reported`
    news distress carries #33 counterparty mis-attribution risk (a bank named in a retailer's
    RJ news must never show as itself insolvent)."""
    # The store grades regulatory / curated / corroborated / reported — it never wrote
    # "confirmed", so this gate admitted NOTHING and every executive insolvency tile read 0
    # (found 2026-11-05, Euro17 audit). Trusted = anything but a single-outlet report.
    from src.synth.distress import TRUSTED_CONFIDENCE

    return [d for d in (feed.get("distress") or [])
            if d.get("confidence") in TRUSTED_CONFIDENCE and d.get("entity")
            and (d.get("role") or "self") == "self"]  # #356/#357 group/correspondent rows: not "itself insolvent"


def _recent_window(dates: list[str]) -> tuple[set[str], set[str]]:
    ds = sorted(str(d) for d in (dates or []))
    return set(ds[-7:]), set(ds[-14:-7])


def _labels(feed: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for e in (feed.get("entities") or []):
        if e.get("entity"):
            out[e["entity"]] = e.get("label") or e["entity"]
    for eid, a in (feed.get("entity_attrs") or {}).items():
        out.setdefault(eid, (a or {}).get("label") or eid)
    return out


def _industries_of(feed: dict[str, Any], entity: str | None) -> list[str]:
    if not entity:
        return []
    return list(((feed.get("entity_attrs") or {}).get(entity) or {}).get("industries") or [])


def _brl(value: float | None) -> str:
    """Compact BRL for a headline — 'R$ 1,2 bi'. Exact figures stay in the row's fields."""
    if value is None:
        return "—"
    v = float(value)
    for scale, suffix in ((1e9, " bi"), (1e6, " mi"), (1e3, " mil")):
        if abs(v) >= scale:
            return f"R$ {num(v / scale, 1)}{suffix}"
    return f"R$ {num(round(v))}"


def _capital_rows(feed: dict[str, Any], labels: dict[str, str]) -> list[dict[str, Any]]:
    """#143 — registered-capital moves as CSO expansion rows.

    The claim is deliberately narrow: a move in capital social means a corporate act was
    registered at a junta comercial, which is the closest credential-free read we have on
    acts themselves (#26 found every act route gated). It is NOT a funding round, a
    valuation or revenue, so the copy says only what moved, from what, to what — both
    figures, never a bare delta, since the source snapshot can also carry corrections.
    """
    out: list[dict[str, Any]] = []
    for m in feed.get("capital_moves") or []:
        e = m.get("entity")
        label = labels.get(e) or m.get("label") or e
        verb = "reduziu" if m.get("direction") == "reducao" else "aumentou"
        delta_pct = m.get("delta_pct")
        title = (f"{label} {verb} o capital social de {_brl(m.get('previous_capital'))} "
                 f"para {_brl(m.get('capital'))}")
        if delta_pct is not None:
            title += f" ({signed_pct(delta_pct)})"
        out.append({
            "entity": e, "label": label, "title": title, "date": m.get("date"),
            "capital": m.get("capital"), "previous_capital": m.get("previous_capital"),
            "delta": m.get("delta"), "delta_pct": delta_pct, "direction": m.get("direction"),
            "source": m.get("source"), "industries": _industries_of(feed, e),
        })
    return out


def _clip(text: Any, n: int) -> str:
    """#247: shorten client copy at a WORD boundary with "…" — a bare [:n] slice cut mid-word
    ("…direitos creditóri", "…alíquo"). Text that fits is returned untouched."""
    t = str(text or "").strip()
    if len(t) <= n:
        return t
    cut = t[: n - 1]
    sp = cut.rfind(" ")
    if sp >= n * 0.6:                      # don't throw away most of the line for one long word
        cut = cut[:sp]
    return cut.rstrip(" ,;:·—-") + "…"


def _headline(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": card.get("id"),
        "entity_label": card.get("entity_label") or card.get("entity") or "—",
        "date": card.get("date"),
        "threat_score": card.get("threat_score"),
        "is_alert": bool(card.get("is_alert")),
        "industries": card.get("industries") or [],
        "title": _clip((card.get("brief") or {}).get("what") or card.get("narrative"), 240),
    }


def _headline_cso(card: dict[str, Any]) -> dict[str, Any]:
    """CSO-only headline projection: `_headline()` plus `macro_note` (#138 follow-on).

    Deliberately NOT added to `_headline()` itself — that function also feeds CRO/
    CCO/CPO panels (product_moves, deep-axis rows) where a Fed/Selic correlation note
    has no business appearing. CSO is the one officer whose mandate (competitive
    momentum, ameaça×expansão) this context actually serves.
    """
    h = _headline(card)
    note = card.get("macro_note")
    if note:
        h["macro_note"] = note
    return h


_AXIS_EXTRAS = ("hub", "n_dependents", "relation", "pattern", "horizon_days")


def _axis_rows(feed: dict[str, Any], *fields: str) -> list[dict[str, Any]]:
    """Re-project narrative cards that carry a deep-axis field (SURF-6/7/11): behavioral
    (`pattern`), relational (`relation`), predictive (`horizon_days`), ecosystem (`hub`). The
    axes already ride on the cards — this just routes them to an officer panel, no new inference."""
    rows: list[dict[str, Any]] = []
    for c in _cards(feed):
        if not any(c.get(f) is not None for f in fields):
            continue
        h = _headline(c)
        for extra in _AXIS_EXTRAS:
            if c.get(extra) is not None:
                h[extra] = c.get(extra)
        rows.append(h)
    rows.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
    return rows


def _is_move(card: dict[str, Any]) -> bool:
    if set(card.get("topics") or []) & _MOVE_TOPICS or set(card.get("lenses") or []) & _MOVE_LENSES:
        return True
    blob = (card.get("narrative") or "").lower()
    return any(cue in blob for cue in _MA_CUES)


def _climate_index(cards: list[dict[str, Any]], n_distress: int) -> int:
    """Strategic Climate Index (0–100, higher = calmer) — transparent composite, labelled an
    inference in the UI. 100 minus recent avg threat, alert ratio, and a distress penalty."""
    if not cards:
        return 50
    avg_threat = sum(_threat(c) for c in cards) / len(cards)
    alert_ratio = sum(1 for c in cards if c.get("is_alert")) / len(cards)
    penalty = 0.6 * avg_threat + 0.3 * (alert_ratio * 100) + 0.1 * min(n_distress * 20, 100)
    return max(0, min(100, round(100 - penalty)))


def _asset_size_index(feed: dict[str, Any]) -> dict[str, float]:
    """entity_id → total assets (R$ bi, IF.data/CVM `fundamentals.ativo_bi`) — a grounded market-
    size proxy for the Mapa Competitivo bubble size. Independent of `_fundamentals_rows`' ROE
    gate: an entity can carry a balance-sheet size without a reported ROE. Only ~30% of tracked
    entities have this (listed/IF.data-covered institutions) — callers must treat a missing key
    as "no data", never default to 0 (0 would visually claim "no assets", which is false)."""
    out: dict[str, float] = {}
    for e in (feed.get("entities") or []):
        v = (e.get("fundamentals") or {}).get("ativo_bi")
        if v is not None and e.get("entity"):
            out[e["entity"]] = float(v)
    return out


def _group_roots(feed: dict[str, Any]) -> dict[str, str]:
    """{entity -> top of its ADR-017 corporate group}. Cycle-safe and depth-capped: a corrupt
    parent loop resolves to the entity itself rather than spinning."""
    attrs = feed.get("entity_attrs") or {}
    out: dict[str, str] = {}
    for eid in attrs:
        cur, seen = eid, {eid}
        for _ in range(16):
            nxt = (attrs.get(cur) or {}).get("parent")
            if not nxt or nxt not in attrs or nxt in seen:
                break
            seen.add(nxt)
            cur = str(nxt)
        if cur != eid:
            out[eid] = cur
    return out


def _threat_history(feed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{entity: {"mean", "n", ...}} — mean threat over the days BEFORE the feed window
    (feed_builder.THREAT_HISTORY_KEY on entity_attrs). Empty when the feed carries none."""
    return {e: a["threat_w3"] for e, a in (feed.get("entity_attrs") or {}).items()
            if isinstance(a, dict) and isinstance(a.get("threat_w3"), dict) and a["threat_w3"].get("n")}


def _momentum(cards: list[dict[str, Any]], dates: list[str],
              labels: dict[str, str], *, sizes: dict[str, float] | None = None,
              rollup: dict[str, str] | None = None,
              history: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Per-entity competitor momentum = recent-window avg threat − prior-window avg threat.

    With `rollup` ({child -> group root}), a conglomerate's sub-entities aggregate INTO the
    parent brand so the Mapa Competitivo draws one dot per competitor rather than one per
    legal entity (live 2026-09-11: BTG drew 8 dots, Itaú 7, XP 5). The rolled row carries the
    union of its members' industries, so a group shows up on every sector map it actually
    operates in — through its corretora on investment-banking, its funds on real-estate-funds
    — which is the honest read of a conglomerate's competitive footprint.

    With `history` (``_threat_history``: mean threat over the week BEFORE the prior window),
    each row also carries ``prior_momentum`` = prior − that week's mean: the momentum the entity
    had a week ago, so the map can draw where the dot sat then (x = prior_momentum, y = prior)
    and a real trajectory to now. None when the entity has no prior-window card or no history —
    never a fabricated 0.
    """
    recent, prior = _recent_window(dates)
    roll = rollup or {}
    hist: dict[str, list[float]] = {}
    for e, h in (history or {}).items():
        try:
            n, mean = int(h.get("n") or 0), float(h.get("mean"))
        except (TypeError, ValueError):
            continue
        if n > 0:
            a = hist.setdefault(roll.get(e, e), [0.0, 0])
            a[0] += mean * n
            a[1] += n
    acc: dict[str, dict[str, list[float]]] = {}
    inds: dict[str, set[str]] = {}
    for c in cards:
        e = c.get("entity")
        if not e:
            continue
        e = roll.get(e, e)
        d = str(c.get("date") or "")
        bucket = "recent" if d in recent else ("prior" if d in prior else None)
        if bucket is None:
            continue
        acc.setdefault(e, {"recent": [], "prior": []})[bucket].append(_threat(c))
        inds.setdefault(e, set()).update(c.get("industries") or [])
    out: list[dict[str, Any]] = []
    for e, w in acc.items():
        if not w["recent"]:
            continue
        rec = sum(w["recent"]) / len(w["recent"])
        pri = sum(w["prior"]) / len(w["prior"]) if w["prior"] else rec
        h = hist.get(e)
        prior_mom = round(pri - h[0] / h[1], 1) if (h and h[1] and w["prior"]) else None
        out.append({"entity": e, "label": labels.get(e, e), "recent": round(rec, 1),
                    "prior": round(pri, 1), "momentum": round(rec - pri, 1),
                    "prior_momentum": prior_mom,
                    "industries": sorted(inds.get(e, set())),
                    # None (not 0) when unknown — the client must fall back to a default
                    # bubble size, never render "no data" as "zero assets".
                    "size_bi": (sizes or {}).get(e)})
    out.sort(key=lambda x: x["momentum"], reverse=True)
    return out


def _momentum_for_panel(rows: list[dict[str, Any]], sectors: list[dict[str, str]], *,
                        per_sector: int = 24, overall: int = 30) -> list[dict[str, Any]]:
    """Select the momentum rows the CSO panels ship, WITHOUT starving any one sector.

    The panel payload feeds a client that filters per sector, so a blind global `rows[:30]`
    is wrong twice over:
      1. It caps ACROSS sectors — one busy sector's rows crowd every other sector's map down
         to a handful of dots (live 2026-09-09: banking had 17 eligible entities, 4 survived).
      2. `_momentum` sorts by SIGNED momentum, so a global head-slice deletes the whole
         declining tail — every incumbent losing threat (Itaú, BB, Bradesco, Santander,
         Nubank were all cut). The scatter's x-axis is labelled "recua ← 0 → acelera", so
         truncating one side makes half the chart structurally unreachable.

    Fix: rank by |momentum| (the biggest movers in EITHER direction are the story), then ship
    the union of the top `overall` globally and the top `per_sector` within each sector. Bounded
    by activity (only entities with a card in the recent window get a row at all), sector-fair,
    and sign-symmetric. Ties at 0.0 keep `_momentum`'s signed order underneath for stability.
    """
    ranked = sorted(rows, key=lambda x: (abs(x.get("momentum") or 0), x.get("momentum") or 0),
                    reverse=True)
    keep: dict[str, dict[str, Any]] = {r["entity"]: r for r in ranked[:overall] if r.get("entity")}
    for s in sectors or []:
        slug = s.get("slug")
        if not slug:
            continue
        n = 0
        for r in ranked:
            if slug in (r.get("industries") or []):
                keep.setdefault(r["entity"], r)
                n += 1
                if n >= per_sector:
                    break
    return [r for r in ranked if r.get("entity") in keep]


def _sector_fair(items: list[dict[str, Any]], sectors: list[dict[str, str]], n: int) -> list[dict[str, Any]]:
    """Cap a ranked card list at `n` overall AND `n` per sector, keeping the input order (#207).

    Same reason as `_momentum_for_panel`: the client filters these panels per sector, so a blind
    global `items[:n]` let one busy sector fill every slot — fintech's RADAR DE RISCO rendered
    0 rows under a "63 alertas" tile. Ship the union of the global head and each sector's head.
    """
    keep = {id(c) for c in items[:n]}
    for s in sectors or []:
        slug = s.get("slug")
        if slug:
            keep.update(id(c) for c in [c for c in items if _in_industry(c, slug)][:n])
    return [c for c in items if id(c) in keep]


def _fair_totals(rows: list[dict[str, Any]], sectors: list[dict[str, str]], n: int,
                 totals: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """`_sector_fair` + record the panel's true per-sector size in `totals[key]` (#218), so the
    page can say "N de M" instead of silently showing the first N (and no sector is starved)."""
    totals[key] = {slug: sum(1 for r in rows if _in_industry(r, slug))
                   for slug in [ALL] + [s["slug"] for s in sectors or [] if s.get("slug")]}
    return _sector_fair(rows, sectors, n)


def _by_industry(sectors: list[dict[str, str]], fn) -> dict[str, Any]:
    """Apply an aggregate builder `fn(slug)` for every sector + __all__."""
    return {slug: fn(slug) for slug in [ALL] + [s["slug"] for s in sectors]}


def _rec(horizon: str, text: str, action: str, *, officer: str, entity=None,
         evidence_id=None, industries=None) -> dict[str, Any]:
    return {"horizon": horizon, "text": text, "action": action, "officer": officer,
            "entity": entity, "evidence_id": evidence_id, "industries": industries or []}


# --- CSO weekly brief (pilot-persona loop) --------------------------------------------
# The CSO's job is a WEEKLY ritual about DELTA — "what changed in my competitive landscape
# and what decision does it invite" — not a live panel scan. `build_cso_weekly` synthesizes
# exactly that from the fields the feed already carries (dated cards + the recent/prior windows
# executive already computes): a plain-language headline, week-over-week metric deltas, the
# week's material bucketed into the CSO's decision categories, and the top-3 priorities each
# paired with the decision it invites. Pure derivation — no new data, no LLM, no fabrication.
# A "move" is a pricing/competitive act (rate cut, new offer, M&A) — substantive content that
# should win over a bare entrant tag. Note freshly-discovered sub-entities (consórcio/corretora)
# inherit `entrants`/`novos_entrantes` on EVERY card incl. a rate story, so entrant is the
# lowest-priority classification, used only when nothing more specific fits.
_MOVE_LENSES_CLS = {"juros", "ofertas", "market", "pricing"}
_ENTRANT_LENSES = {"entrants"}
_ENTRANT_TOPICS = {"novos_entrantes"}


def _is_entrant(c: dict[str, Any]) -> bool:
    return bool(set(c.get("lenses") or []) & _ENTRANT_LENSES
                or set(c.get("topics") or []) & _ENTRANT_TOPICS)


def _blast(c: dict[str, Any]) -> int:
    return len(c.get("affected_industries") or c.get("industries") or [])


def _delta(now: int, was: int) -> dict[str, int]:
    return {"now": now, "prior": was, "delta": now - was}


def _priority_class(c: dict[str, Any]) -> str:
    """Classify a week-priority card by its dominant signal — the SAME order drives both the
    `so_what` label and the decision it invites, so they never disagree. Substance (reg, then a
    pricing/M&A move) wins over the entrant tag freshly-discovered sub-entities carry everywhere."""
    if c.get("kind") in _REG_KINDS:
        return "regulatory"
    if set(c.get("lenses") or []) & _MOVE_LENSES_CLS or any(
            cue in (c.get("narrative") or "").lower() for cue in _MA_CUES):
        return "move"
    if _is_entrant(c):
        return "entrant"
    if c.get("is_alert"):
        return "alert"
    return "move"


_CLASS_LABEL = {"regulatory": "Mudança regulatória", "move": "Movimento competitivo",
                "entrant": "Novo entrante", "alert": "Alerta ativo"}

# A bare BCB-juros rate-table update is real signal (correctly counted as a "move" for metrics/
# buckets above) but HIGH VOLUME and routine — on the live feed it was crowding the weekly top-3
# out with automated rate blips, leaving no room for the low-volume, high-SIGNAL events (M&A,
# entrants, regulatory, genuine alerts) a CSO actually needs surfaced. This tier is used ONLY to
# rank the top-3 — it does not change `_priority_class`, so metrics/buckets/so_what/decision stay
# exactly as before (no scope creep into the honest volume counts).
_SUBSTANTIVE_LENSES = {"ofertas", "market", "pricing"}


def _is_commodity_rate_update(c: dict[str, Any]) -> bool:
    """A juros card is commodity unless it ALSO carries a genuinely substantive lens, an M&A
    cue, or is independently alert-worthy. Deliberately ignores the `entrants` lens/topic here:
    ADR-017 sub-entity discovery stamps `entrants`/`novos_entrantes` on every card for a fresh
    sub-entity, including its routine rate prints — that tag is known-unreliable noise on a
    juros card (the same finding that motivated `_priority_class`'s own reg→move precedence),
    so it must not be allowed to smuggle a rate blip past the commodity check."""
    lenses = set(c.get("lenses") or [])
    if "juros" not in lenses or lenses & _SUBSTANTIVE_LENSES:
        return False
    if c.get("is_alert"):
        return False  # a genuinely alert-worthy rate move still competes on its own merits
    return not any(cue in (c.get("narrative") or "").lower() for cue in _MA_CUES)


def _priority_rank_tier(c: dict[str, Any]) -> int:
    return 0 if _is_commodity_rate_update(c) else 1


def _priority_decision(c: dict[str, Any]) -> dict[str, Any]:
    """Map a week-priority card to the decision it invites (reuses the officer action catalog)."""
    label = c.get("entity_label") or c.get("entity") or "concorrente"
    cls = _priority_class(c)
    if cls == "regulatory":
        na = _blast(c)
        return _rec("30d", f"Avaliar impacto regulatório — {c.get('domain') or 'regulação'} "
                    f"(afeta {na} setor{'es' if na != 1 else ''})", "open_watch", officer="cso",
                    evidence_id=c.get("id"), industries=c.get("affected_industries") or [])
    if cls == "entrant":
        return _rec("30d", f"Dimensionar novo entrante: {label}", "curate_belief", officer="cso",
                    entity=c.get("entity"), evidence_id=c.get("id"), industries=c.get("industries") or [])
    if cls == "alert":
        return _rec("imediato", f"Abrir watch estratégico: {label}", "open_watch", officer="cso",
                    entity=c.get("entity"), evidence_id=c.get("id"), industries=c.get("industries") or [])
    return _rec("90d", f"Formular tese sobre o movimento de {label}", "curate_belief", officer="cso",
                entity=c.get("entity"), evidence_id=c.get("id"), industries=c.get("industries") or [])


def _story_key(c: dict[str, Any]):
    """Same-story signature: identical source_ids ⇒ the same underlying event, re-emitted per
    sub-entity (ADR-017). Falls back to the card id when a card has no source_ids."""
    sids = tuple(sorted(str(s) for s in (c.get("source_ids") or [])))
    return sids or ("__id__", c.get("id"))


def _dedup_by_story(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse cards that share a source signature, keeping the highest-signal representative
    (alert, then threat) — so one event counts once in the brief, not once per sub-entity."""
    best: dict[Any, dict[str, Any]] = {}
    for c in cards:
        k = _story_key(c)
        cur = best.get(k)
        if cur is None or (bool(c.get("is_alert")), _threat(c)) > (bool(cur.get("is_alert")), _threat(cur)):
            best[k] = c
    return list(best.values())


def _weekly_headline(m: dict[str, Any], top: list[dict[str, Any]]) -> str:
    """One deterministic plain-PT sentence the CSO can read in five seconds."""
    def _d(k: str) -> str:
        d = m[k]["delta"]
        return f" ({d:+d} vs. semana anterior)" if d else ""
    parts = [pt_count(m['moves']['now'], "movimento de concorrentes", "movimentos de concorrentes") + _d('moves'),
             pt_count(m['entrants']['now'], "novo entrante", "novos entrantes") + _d('entrants'),
             pt_count(m['regulatory']['now'], "mudança regulatória", "mudanças regulatórias") + _d('regulatory')]
    lead = "Semana calma no cenário competitivo." if not top else \
        f"Prioridade: {_clip(top[0]['title'], 120)}"
    return f"Nesta semana: {', '.join(parts)}. {lead}"


def build_cso_weekly(feed: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    cards, recent, prior = ctx["cards"], ctx["recent"], ctx["prior"]
    distress = _trusted_distress(feed)

    def _for(slug: str | None) -> dict[str, Any]:
        # Dedup by story up front so every count/bucket/priority is EVENT-level, not card-level —
        # ADR-017 re-emits one event per sub-entity, which would otherwise inflate the brief.
        rc = _dedup_by_story([c for c in cards if _in_industry(c, slug) and str(c.get("date") or "") in recent])
        pc = _dedup_by_story([c for c in cards if _in_industry(c, slug) and str(c.get("date") or "") in prior])
        sdist = [d for d in distress if slug in (ALL, None)
                 or slug in _industries_of(feed, d.get("entity"))]

        def _cls_of(cs, cl):
            return [c for c in cs if _priority_class(c) == cl]

        moves, entrants = _cls_of(rc, "move"), _cls_of(rc, "entrant")
        reg = [c for c in rc if c.get("kind") in _REG_KINDS]
        openings = [c for c in rc if c.get("kind") not in _REG_KINDS
                    and (c.get("swot_hint") or {}).get("dimension") in ("O", "T")]
        metrics = {
            "moves": _delta(len(moves), len(_cls_of(pc, "move"))),
            "entrants": _delta(len(entrants), len(_cls_of(pc, "entrant"))),
            "regulatory": _delta(len(reg), sum(1 for c in pc if c.get("kind") in _REG_KINDS)),
            "alerts": _delta(sum(1 for c in rc if c.get("is_alert")), sum(1 for c in pc if c.get("is_alert"))),
            "climate": _delta(_climate_index(rc, len(sdist)), _climate_index(pc, len(sdist))),
            "n_cards": _delta(len(rc), len(pc)),
        }
        # top priorities: substance (tier) first, then alert, then threat, then blast radius —
        # a routine commodity rate update never outranks a named strategic move on raw threat alone.
        ranked = sorted(rc, key=lambda c: (_priority_rank_tier(c), bool(c.get("is_alert")), _threat(c), _blast(c)),
                        reverse=True)
        if any("hoje" in c for c in rc):      # #417: a priority must say why it matters
            ranked = card_brief.one_per_story(sorted(
                (c for c in rc if (c.get("brief") or {}).get("why")), key=lambda c: (_threat(c), _blast(c)), reverse=True))
            named: set[str] = set()           # one priority per company
            brand = lambda c: " ".join(card_brief._names(c.get("entity_label") or c["entity"])[:1])  # noqa: E731 "Santander Brasil" = "Santander"
            ranked = [c for c in ranked if not c.get("entity") or brand(c) not in named and not named.add(brand(c))]
        top = []
        for c in ranked[:3]:
            h = _headline(c)
            if c.get("brief"):
                h["brief"] = {k: c["brief"].get(k) for k in ("what", "why", "consider", "score_line")}
            h["so_what"] = _CLASS_LABEL.get(_priority_class(c), "Movimento competitivo")
            h["decision"] = _priority_decision(c)
            top.append(h)
        return {"metrics": metrics, "headline": _weekly_headline(metrics, top),
                "top_priorities": top,
                "buckets": {"moves": [_headline(c) for c in moves[:10]],
                            "entrants": [_headline(c) for c in entrants[:10]],
                            "regulatory": [_reg_row(c) for c in reg[:10]],
                            "openings": [_headline(c) for c in openings[:10]]}}

    return {"by_industry": _by_industry(ctx["sectors"], _for),
            "window": {"recent": sorted(recent), "prior": sorted(prior)}}


# --- CSO (strategic) ------------------------------------------------------------------
def _fundamentals_rows(feed: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-entity financial strength (ADR 022 Tier-1) from feed.entities[].fundamentals — ROE/ROA/
    leverage/funding/headroom + market share of crédito & lucro. Strongest ROE first. Inference."""
    labels = _labels(feed)
    keys = ("roe_pct", "roa_pct", "leverage", "credito_captacoes_pct", "basileia_headroom_pp",
            "carteira_share_pct", "lucro_share_pct", "ativo_bi", "lucro_bi", "base_date")
    cvm = {r.get("entity_id"): r for r in (feed.get("financials") or [])}
    rows: list[dict[str, Any]] = []
    for e in (feed.get("entities") or []):
        fu = e.get("fundamentals") or {}
        if fu.get("roe_pct") is None:
            continue
        res = e.get("resultados") or {}      # ADR 022 Tier-3: operating efficiency (opex/ativo)
        fin = cvm.get(e.get("entity")) or {}
        cti = (fin.get("interim") or {}).get("cost_to_income") or fin.get("cost_to_income")
        val = fin.get("valuation") or {}
        kpi = (fin.get("issuer_kpis") or {}).get("metrics") or {}

        def _kpi_pct(name: str) -> float | None:
            # #152 — group-level figures only: a ``scope``d metric (Porto Bank's efficiency on
            # the Porto Seguro card) would read as the group's own ratio.
            m = kpi.get(name) or {}
            return round(m["value"] * 100, 1) if m.get("value") is not None and not m.get("scope") else None

        rows.append({"entity": e.get("entity"),
                     "label": e.get("label") or labels.get(e.get("entity")) or e.get("entity"),
                     "industries": e.get("industries") or _industries_of(feed, e.get("entity")),
                     "opex_ativo_pct": res.get("opex_ativo_pct"),
                     # #146: net PDD / carteira, annualised — the CRO's cost-of-credit read.
                     "custo_credito_pct": res.get("custo_credito_pct"),
                     # #92: CVM-filed (pessoal + adm) / (margem bruta pré-PDD + serviços).
                     "cost_to_income_pct": round(cti * 100, 1) if cti is not None else None,
                     # #152: the issuer's OWN published ratios (IR workbook), beside ours.
                     "issuer_efficiency_pct": _kpi_pct("efficiency_ratio"),
                     "nim_pct": _kpi_pct("nim"),
                     "stage3_pct": _kpi_pct("stage3_ratio"),
                     "issuer_kpi_period": (fin.get("issuer_kpis") or {}).get("period_label"),
                     # #93: market valuation at the latest close — price × CVM share count.
                     "market_cap_bi": round(val["market_cap"] / 1e9, 1) if val.get("market_cap") else None,
                     "pb": val.get("pb"), "pe": val.get("pe"), "price_date": val.get("price_date"),
                     # #300: {metric: reason} for a ratio the sanity guard suppressed.
                     "guarded": fu.get("guarded"),
                     **{k: fu.get(k) for k in keys}})
    rows.sort(key=lambda r: r["roe_pct"], reverse=True)
    return rows


_TOWS_LABELS = {"SO": "Maximizar (SO)", "ST": "Contra-atacar (ST)",
                "WO": "Superar (WO)", "WT": "Evitar (WT)"}


def _posture_rows(feed: dict[str, Any]) -> list[dict[str, Any]]:
    """CSO strategic-posture panel (SURF-1): route the ADR-006 framework belief store
    (`feed.swot` counts + `feed.tows` postures) into the executive block. Curated, evidence-linked
    — a re-projection of existing vetted beliefs, NOT new inference. Entities with the most
    strategic content (TOWS postures, then SWOT bullets) lead."""
    swot = feed.get("swot") or {}
    tows = feed.get("tows") or {}
    labels = _labels(feed)
    rows: list[dict[str, Any]] = []
    attrs = feed.get("entity_attrs") or {}
    for ent in set(swot) | set(tows):
        if ((attrs.get(ent) or {}).get("lifecycle") or {}).get("gated"):
            continue  # #364: a liquidated / bankrupt institution has no strategic posture
        sb = swot.get(ent) or {}
        counts = sb.get("counts") or {}
        dims = sb.get("dimensions") or {}
        postures = [{"dimension": b.get("dimension"),
                     "label": _TOWS_LABELS.get(b.get("dimension"), b.get("dimension")),
                     "text": b.get("text"), "confidence": b.get("confidence")}
                    for b in (tows.get(ent) or []) if b.get("status") in (None, "active")]
        postures.sort(key=lambda x: x.get("confidence") or 0, reverse=True)

        def _top(d: str) -> str | None:
            arr = [x for x in (dims.get(d) or []) if x.get("status") == "active"]
            return arr[0].get("text") if arr else None

        if not counts and not postures:
            continue
        rows.append({
            "entity": ent,
            "label": sb.get("label") or labels.get(ent) or str(ent).replace("_", " ").title(),
            "industries": _industries_of(feed, ent),
            "counts": {d: int(counts.get(d) or 0) for d in ("S", "W", "O", "T")},
            "postures": postures[:4],
            "top": {d: _top(d) for d in ("S", "W", "O", "T")},
        })
    rows.sort(key=lambda r: (len(r["postures"]), sum(r["counts"].values())), reverse=True)
    return rows


def _framework_rows(feed: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Route a curated ADR-006 framework belief set (`feed.<key>` = {entity: [bullets]}) into an
    officer panel: per-entity rows of the vetted, evidence-linked bullets (SURF-2/3/4). Pure
    re-projection — the frameworks already gather their OWN narrative evidence, no new inference."""
    fw = feed.get(key) or {}
    labels = _labels(feed)
    rows: list[dict[str, Any]] = []
    for ent, bullets in fw.items():
        active = []
        for b in (bullets or []):
            if b.get("status") not in (None, "active"):
                continue
            row = {"dimension": b.get("dimension"), "text": b.get("text"),
                   "confidence": b.get("confidence"),
                   "n_evidence": b.get("n_evidence", len(b.get("evidence") or []))}
            # #377: label-only radar source line (#369), e.g. "Itaú — lançamento (YouTube oficial, …)".
            radar = [str(r.get("label")) for r in (b.get("radar_evidence") or [])
                     if isinstance(r, dict) and r.get("label")]
            if radar:
                row["radar"] = radar[:2]
            active.append(row)
        if not active:
            continue
        active.sort(key=lambda x: x.get("confidence") or 0, reverse=True)
        rows.append({"entity": ent,
                     "label": labels.get(ent) or str(ent).replace("_", " ").title(),
                     "industries": _industries_of(feed, ent), "bullets": active[:6]})
    rows.sort(key=lambda r: len(r["bullets"]), reverse=True)
    return rows


def build_cso(feed: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    cards, dates, labels = ctx["cards"], ctx["dates"], ctx["labels"]
    financials = _fundamentals_rows(feed)
    recent = ctx["recent"]
    reg_cards = ctx["reg_cards"]
    distress = _trusted_distress(feed)
    news = [c for c in cards if c.get("kind") != "regulatory_lifecycle"]
    headlines = sorted(news, key=lambda c: (str(c.get("date") or ""), _threat(c)), reverse=True)
    emerging = [c for c in news if str(c.get("date") or "") in recent and _threat(c) >= 60]
    risks = sorted((c for c in cards if c.get("is_alert")), key=_threat, reverse=True)
    opps = [c for c in cards if _is_opportunity(c)]
    moves = [c for c in news if _is_move(c)]
    capital_rows = _capital_rows(feed, labels)
    momentum = _momentum(cards, dates, labels, sizes=_asset_size_index(feed),
                         rollup=_group_roots(feed), history=_threat_history(feed))

    def agg(slug):
        sc = [c for c in cards if _in_industry(c, slug)]
        sreg = [c for c in reg_cards if _in_industry(c, slug)]
        sdist = [d for d in distress if slug in (ALL, None)
                 or slug in _industries_of(feed, d.get("entity"))]
        smoves = [c for c in moves if _in_industry(c, slug)]
        # #214: `__all__` is in no row's industries — the all-sectors bucket must be the union.
        sfin = [r for r in financials if slug in (ALL, None) or slug in (r.get("industries") or [])]
        roes = [r["roe_pct"] for r in sfin if r.get("roe_pct") is not None]
        n = len(sc)
        return {"climate": _climate_index(sc, len(sdist)), "n_cards": n,
                # #215: the M in "Mudanças por alcance · N de M".
                "n_reg": len(sreg),
                # the M for Manchetes / Sinais emergentes / Radar de oportunidade (sector-fair caps).
                "n_headlines": sum(1 for c in news if _in_industry(c, slug)),
                "n_emerging": sum(1 for c in emerging if _in_industry(c, slug)),
                "n_opportunities": sum(1 for c in opps if _in_industry(c, slug)),
                "n_alerts": sum(1 for c in sc if c.get("is_alert")),
                "avg_threat": round(sum(_threat(c) for c in sc) / n, 1) if n else 0.0,
                "reg_threat": _scope_reg_threat(reg_cards, feed, slug, ctx["sectors"]),
                "n_moves": len(smoves), "distress": len(sdist),
                # #143: how many tracked competitors registered a capital act in the window.
                "n_capital_moves": sum(1 for r in capital_rows
                                       if slug in (ALL, None) or slug in (r.get("industries") or [])),
                # ADR 022 Tier-1: financial strength of the sector's tracked competitors.
                "avg_roe": round(sum(roes) / len(roes), 1) if roes else None,
                "n_negative_roe": sum(1 for r in sfin if (r.get("roe_pct") or 0) < 0)}

    recs = []
    named = sorted((c for c in cards if c.get("is_alert") and c.get("entity") in labels
                    and c.get("kind") not in _REG_KINDS), key=_threat, reverse=True)
    if named:
        t = named[0]
        recs.append(_rec("imediato", f"Abrir watch estratégico: {t.get('entity_label') or t.get('entity')}",
                         "open_watch", officer="cso", entity=t.get("entity"),
                         evidence_id=t.get("id"), industries=t.get("industries") or []))
    reg_sorted = sorted(reg_cards, key=lambda c: len(c.get("affected_industries") or []), reverse=True)
    if reg_sorted:
        r = reg_sorted[0]
        na = len(r.get("affected_industries") or [])
        recs.append(_rec("30d", f"Avaliar mudança regulatória — {r.get('domain') or 'regulação'} "
                         f"(afeta {na} setor{'es' if na != 1 else ''})", "open_watch",
                         officer="cso", evidence_id=r.get("id"), industries=r.get("affected_industries") or []))
    # #143: the biggest capital increase is a registered corporate act — worth a thesis, not
    # an alert. Increases only: a REDUCTION is a retrenchment read that belongs to the CRO's
    # risk register rather than the CSO's expansion watch.
    capital_up = sorted((r for r in capital_rows if r.get("direction") == "aumento"),
                        key=lambda r: r.get("delta") or 0.0, reverse=True)[:1]
    if capital_up:
        w = capital_up[0]
        recs.append(_rec("90d", f"Investigar o aporte em {w['label']} — capital social "
                         f"{_brl(w.get('previous_capital'))} → {_brl(w.get('capital'))}",
                         "curate_belief", officer="cso", entity=w.get("entity"),
                         industries=w.get("industries") or []))
    rising = [m for m in momentum if m["momentum"] > 0][:1]
    if rising:
        m = rising[0]
        recs.append(_rec("90d", f"Formular tese sobre o avanço de {m['label']} (momentum {signed(m['momentum'])})",
                         "curate_belief", officer="cso", entity=m["entity"], industries=m["industries"]))
    # financial strength: the profitability leader → competitive benchmark; a loss-maker → thesis.
    leader = sorted(financials, key=lambda r: (r.get("lucro_share_pct") or 0), reverse=True)[:1]
    if leader:
        w = leader[0]
        recs.append(_rec("estrategico", f"Referência competitiva: {w['label']} lidera rentabilidade "
                         f"(ROE {pct(w['roe_pct'])} · {pct(w['lucro_share_pct'])} do lucro do setor)",
                         "curate_belief", officer="cso", entity=w.get("entity"), industries=w.get("industries") or []))
    losers = [r for r in financials if (r.get("roe_pct") or 0) < 0]
    if losers:
        w = losers[0]
        recs.append(_rec("90d", f"Tese sobre fragilidade de {w['label']} — ROE {pct(w['roe_pct'])} "
                         f"(alavancagem {num(w.get('leverage'))}x, folga de Basileia {pp(w.get('basileia_headroom_pp'))})",
                         "curate_belief", officer="cso", entity=w.get("entity"), industries=w.get("industries") or []))

    return {"by_industry": _by_industry(ctx["sectors"], agg),
            # pilot-persona loop: the delta-framed weekly brief that turns the CSO board into a
            # ritual (what changed this week + the decision each invites).
            "weekly": build_cso_weekly(feed, ctx), "panels": {
        "headlines": [_headline_cso(c) for c in _sector_fair(headlines, ctx["sectors"], 30)],
        "emerging": [_headline_cso(c) for c in _sector_fair(emerging, ctx["sectors"], 20)],
        "risks": [_headline_cso(c) for c in _sector_fair(risks, ctx["sectors"], 30)],
        "opportunities": [_headline_cso(c) for c in _sector_fair(opps, ctx["sectors"], 20)],
        "moves": [_headline_cso(c) for c in _sector_fair(moves, ctx["sectors"], 20)],
        # #143: capital-social moves — the expansion read that sits next to entrants/ofertas.
        "capital_moves": capital_rows[:20],
        "momentum": _momentum_for_panel(momentum, ctx["sectors"]),
        # #218: true per-sector sizes of the capped panels ("N de M" on the page).
        "totals": (tot := {"momentum": {slug: sum(1 for m in momentum if slug == ALL or slug in (m.get("industries") or []))
                                         for slug in [ALL] + [x["slug"] for x in ctx["sectors"]]}}),
        "regulatory": [_reg_row(c) for c in _sector_fair(reg_sorted, ctx["sectors"], 20)],
        # ADR 022 Tier-1: competitor financial strength (ROE/ROA/leverage/headroom/share), inference.
        "financials": financials[:25],
        # SURF-1: strategic posture — SWOT beliefs + TOWS postures routed to the CSO.
        "posture": _fair_totals(_posture_rows(feed), ctx["sectors"], 24, tot, "posture"),
        # SURF-2: competitive frameworks (Porter five-forces + Four Corners) routed to the CSO.
        "porter": _fair_totals(_framework_rows(feed, "porter"), ctx["sectors"], 20, tot, "porter"),
        "four_corners": _fair_totals(_framework_rows(feed, "four_corners"), ctx["sectors"], 20, tot, "four_corners"),
        # SURF-3 (moved from the compliance board 2026-11-12): PESTLE is an environment scan.
        "pestle": _fair_totals(_framework_rows(feed, "pestle"), ctx["sectors"], 20, tot, "pestle"),
        # SURF-7: forward-look — predictive (horizon) + ecosystem (infrastructure hubs), inference.
        "forward_look": _axis_rows(feed, "horizon_days", "hub")[:24],
        # SURF-11: behavioral patterns (drumbeat / multi-front) — peer-cohort read.
        "behavioral": _fair_totals(_axis_rows(feed, "pattern"), ctx["sectors"], 20, tot, "behavioral"),
        # SURF-6: relational graph (co-mention / convergence / dispute), review-gated upstream.
        "relational": _axis_rows(feed, "relation")[:20],
        "recommendations": recs,
    }}


def _reg_row(c: dict[str, Any]) -> dict[str, Any]:
    cr = c.get("change_record") or {}
    # The headline: the change summary if the card has one, else its own narrative (most reg
    # cards — BCB Comunicados/fusions — carry only a narrative, no change_record). Never blank.
    title = cr.get("change") or _clip(c.get("narrative"), 240)
    return {"id": c.get("id"), "domain": c.get("domain") or c.get("subject_label"),
            "title": title,
            "affected_industries": c.get("affected_industries") or [],
            "current_stage": c.get("current_stage"), "days_to_deadline": c.get("days_to_deadline"),
            "deadline": c.get("deadline"), "deadline_source": c.get("deadline_source"),
            "threat_score": c.get("threat_score"), "blast": len(c.get("affected_industries") or []),
            "date": c.get("date"), "n_changes": c.get("n_changes"),
            "blast_band": (cr.get("blast_radius") or {}).get("band"),
            "difficulty_band": (cr.get("difficulty") or {}).get("band"),
            "change": cr.get("change"), "impact": cr.get("impact")}


def _change_cell(ch: dict[str, Any]) -> dict[str, Any]:
    """One enumerated change for the diff panel: the verb, the instrument(s) it hits, the articles."""
    targets = [t.get("label") or t.get("instrument") for t in (ch.get("targets") or []) if isinstance(t, dict)]
    return {"verb": ch.get("verb") or ch.get("relation") or "",
            "target": " e ".join(t for t in targets if t),
            "articles": [a for a in (ch.get("articles") or []) if a][:4]}


def _change_diff_rows(feed: dict[str, Any], reg_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """SURF-10: the compliance change-diff — reg cards with ENUMERATED article-level changes
    (reg_change/reg_diff) + the obligation deadline, for the CCO. Distinct from the CRO's
    blast-radius risk framing: this is 'what obligations changed, by when'."""
    rows = []
    for c in reg_cards:
        changes = c.get("changes") or []
        if not changes and not c.get("n_changes"):
            continue
        cr = c.get("change_record") or {}
        rows.append({
            "id": c.get("id"), "domain": c.get("domain") or c.get("subject_label"),
            "instrument": c.get("instrument_label")
                          or (c.get("subject_label") or "").removeprefix("Regulatório · ") or None,
            "title": cr.get("change") or _clip(c.get("narrative"), 200),
            "n_changes": c.get("n_changes") or len(changes),
            # #402: reg_change.parse_changes emits verb/targets/articles; there was never an
            # "art" key, so every row rendered "? altera".
            "changes": [_change_cell(ch) for ch in changes[:8]],
            "deadline": c.get("deadline"), "days_to_deadline": c.get("days_to_deadline"),
            "difficulty_band": (cr.get("difficulty") or {}).get("band"),
            "industries": c.get("affected_industries") or [],
        })
    rows.sort(key=lambda r: (r.get("n_changes") or 0), reverse=True)
    return rows


_WEAK_BANDS = ("frágil", "atenção")
# Rise in loan-loss provisions that flags credit deterioration, per month. #397: the stock is
# quarterly (IF.data) since the Res. 4.966 chart; `pdd_mom_pct` is its monthly equivalent.
_PDD_SLOPE_WARN_PCT = 5.0


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _fragility(row: dict[str, Any]) -> dict[str, Any] | None:
    """ADR 022 #16 — composite fragility (0–100, higher = more fragile) over the credit-risk signals
    we already hold: low Basileia, high NPL, rising PDD, weak ROE, high leverage. A transparent
    weighted average of the sub-scores that are present, renormalised to their weight (honest partial
    — like ETS). Inference. Needs ≥2 components."""
    bas, npl, pdd = row.get("indice_basileia"), row.get("npl_total"), row.get("pdd_mom_pct")
    roe, lev = row.get("roe_pct"), row.get("leverage")
    comps: list[tuple[float, float]] = []       # (weight, subscore 0–1, higher=worse)
    if bas is not None:  comps.append((0.30, _clamp((11.0 - bas) / 6.0, 0, 1)))   # <11% → fragile
    if npl is not None:  comps.append((0.25, _clamp(npl / 12.0, 0, 1)))           # 12%+ → 1
    if pdd is not None:  comps.append((0.20, _clamp(pdd / 15.0, 0, 1)))           # +15%/mo → 1
    if roe is not None:  comps.append((0.15, _clamp((10.0 - roe) / 25.0, 0, 1)))  # ROE −15% → 1
    if lev is not None:  comps.append((0.10, _clamp((lev - 12.0) / 18.0, 0, 1)))  # 30x → 1
    if len(comps) < 2:
        return None
    score = round(100 * sum(w * s for w, s in comps) / sum(w for w, _ in comps))
    band = "frágil" if score >= 60 else ("atenção" if score >= 33 else "resiliente")
    return {"score": score, "band": band, "n_components": len(comps)}


def _tone_divergence(row: dict[str, Any]) -> dict[str, Any] | None:
    """ADR 022 #17 — tone-vs-numbers divergence. FinBERT tone (−1..1) vs a numbers-health index
    (−1..1) from ROE/NPL/PDD. A large positive gap = narrative more upbeat than the numbers
    (credibility/spin watch); a large negative gap = numbers better than the tone. Inference."""
    tone = row.get("financial_tone_net")
    roe, npl, pdd = row.get("roe_pct"), row.get("npl_total"), row.get("pdd_mom_pct")
    parts: list[float] = []
    if roe is not None:  parts.append(_clamp((roe - 8.0) / 12.0, -1, 1))    # ROE 8%→0, 20%→+1, −4%→−1
    if npl is not None:  parts.append(-_clamp((npl - 4.0) / 6.0, -1, 1))    # NPL 4%→0, 10%→−1
    if pdd is not None:  parts.append(-_clamp(pdd / 10.0, -1, 1))           # rising PDD → negative
    if tone is None or not parts:
        return None
    nh = sum(parts) / len(parts)
    div = round(tone - nh, 2)
    flag = ("otimismo desalinhado" if div >= 0.4 else
            ("pessimismo desalinhado" if div <= -0.4 else None))
    return {"numbers_health": round(nh, 2), "divergence": div, "flag": flag}


def _solvency_rows(feed: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-entity prudential solvency (ADR 022 Tier A) from feed.entities[].soundness, merged with
    the Tier-B monthly balancete **slope** (feed.entities[].balancete). Weakest (lowest Índice de
    Basileia) first — the CRO's competitor-soundness view. `slope_warning` = provisions (PDD) rising
    MoM ≥ 5% — the leading indicator that moves months before the quarterly ratio."""
    labels = _labels(feed)
    rows: list[dict[str, Any]] = []
    for e in (feed.get("entities") or []):
        s = e.get("soundness") or {}
        bt = e.get("balancete") or {}
        ftone = e.get("financial_tone") or {}
        ina = e.get("inadimplencia") or {}
        fu = e.get("fundamentals") or {}      # #16/#17: ROE + leverage
        km1 = e.get("pilar3_km1") or {}       # multi-bank Pilar 3: LCR/NSFR (liquidity)
        has_solv = s.get("indice_basileia") is not None
        pdd_mom = bt.get("pdd_mom_pct")
        cred_mom = bt.get("credito_mom_pct")
        slope_warn = pdd_mom is not None and pdd_mom >= _PDD_SLOPE_WARN_PCT
        if not has_solv and not bt and not ina and not km1:
            continue
        rows.append({
            "entity": e.get("entity"),
            "label": e.get("label") or labels.get(e.get("entity")) or e.get("entity"),
            "indice_basileia": s.get("indice_basileia"),
            "capital_nivel_i": s.get("capital_nivel_i"),
            "capital_principal": s.get("capital_principal"),
            "razao_alavancagem": s.get("razao_alavancagem"),
            "band": s.get("band"),
            "base_date": s.get("base_date"),
            # Tier-B slope: crédito monthly; PDD = IF.data quarterly stock (#397), pdd_mom_pct its
            # monthly equivalent, pdd_qoq_pct the published change, pdd_break = definition change.
            "pdd_mom_pct": pdd_mom,
            "pdd_qoq_pct": bt.get("pdd_qoq_pct"),
            "pdd_quarter": bt.get("pdd_quarter"),
            "pdd_break": bool(bt.get("pdd_break")),
            "pdd_cobertura_pct": bt.get("pdd_cobertura_pct"),
            "credito_mom_pct": cred_mom,
            "balancete_month": bt.get("month"),
            "balancete_months": bt.get("months"),
            "slope_warning": slope_warn,
            # ADR 022 Phase 5 (inference): FinBERT tone + which corpus it read.
            "financial_tone_net": ftone.get("net"),
            "tone_corpus": ftone.get("corpus"),
            # ADR 022 Tier-2: inadimplência / NPL (15+ dias) + PF/PJ split + band.
            "npl_total": ina.get("npl_total"),
            "npl_pf": ina.get("npl_pf"),
            "npl_pj": ina.get("npl_pj"),
            "npl_band": ina.get("band"),
            "npl_guarded": ina.get("guarded"),        # #300: suppressed NPL metric -> reason
            "roe_pct": fu.get("roe_pct"),
            "leverage": fu.get("leverage"),
            # Multi-bank Pilar 3 KM1: LCR/NSFR (liquidity — the ADR §1 gap) + band.
            "lcr_pct": km1.get("lcr_pct"),
            "nsfr_pct": km1.get("nsfr_pct"),
            "lcr_band": km1.get("band_lcr"),
            "industries": e.get("industries") or _industries_of(feed, e.get("entity")),
        })
    # #16 composite fragility + #17 tone-vs-numbers divergence (derived from the row's own fields)
    for r in rows:
        r["fragility"] = _fragility(r)
        r["tone_divergence"] = _tone_divergence(r)
    # weakest capital first; entities with only a slope (no Basileia) sink to the end
    rows.sort(key=lambda r: (r["indice_basileia"] is None, r["indice_basileia"] if r["indice_basileia"] is not None else 0))
    return rows


# --- CRO (regulator) ------------------------------------------------------------------
# --- #177 industry-level sector events (feed.sector_events) ------------------------------
# A sector event is a documented regulatory shock to a whole industry (MP 1.394 banning bets).
# Its severity FLOORS that industry's reg_threat: averaging 8 routine BCB cards at 25 must not
# outvote a measure that shuts the sector down. Transparent, documented floors — not a model.
SECTOR_EVENT_FLOOR = {"critical": 90.0, "high": 70.0, "medium": 45.0}
# client copy: severity / confidence ids stay internal (same wording as SECTOR_SEV_PT /
# SECTOR_CONF_PT in /exec).
_SECTOR_SEV_PT = {"critical": "crítico", "high": "alto", "medium": "médio", "low": "baixo"}
_SECTOR_CONF_PT = {"official": "ato oficial", "corroborated": "imprensa · corroborado", "reported": "imprensa"}
_INTEGRITY_KIND_PT = {
    "fund_alias_on_institution": "ticker de fundo como apelido de instituição",
    "fund_holds_institution_name": "fundo com nome de instituição",
    "institution_leaf_pollution": "indústrias conflitantes no cadastro",
    "unbacked_cnpj": "CNPJ sem lastro", "parent_inversion": "controle invertido",
    "card_primary_absent": "entidade principal ausente do cartão",
}
_SECTOR_SEV_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _sector_events(feed: dict[str, Any], slug: str | None = ALL) -> list[dict[str, Any]]:
    evs = [e for e in (feed.get("sector_events") or []) if isinstance(e, dict) and e.get("industry")]
    if slug and slug != ALL:
        evs = [e for e in evs if e.get("industry") == slug]
    evs = sorted(evs, key=lambda e: str(e.get("date") or ""), reverse=True)  # newest first …
    return sorted(evs, key=lambda e: _SECTOR_SEV_RANK.get(e.get("severity") or "", 9))  # … within severity


def _sector_floor(events: list[dict[str, Any]]) -> float:
    return max((SECTOR_EVENT_FLOOR.get(e.get("severity") or "", 0.0) for e in events), default=0.0)


def _reg_threat(cards: list[dict[str, Any]], events: list[dict[str, Any]], *, floor: bool = True) -> float:
    base = round(sum(_threat(c) for c in cards) / len(cards), 1) if cards else 0.0
    return round(max(base, _sector_floor(events)), 1) if floor else base


def _scope_reg_threat(reg_cards: list[dict[str, Any]], feed: dict[str, Any], slug: str | None,
                      sectors: list[dict[str, str]]) -> float:
    """reg_threat for one scope. #279: the cross-sector aggregate is not floored (see _floors),
    but it must still read inside the range of its own sectors — "Todos" 25 under Banking 90 and
    Fintech 90 (both floored by Res. BCB 590) read as a contradiction. It is clamped to
    [min, max] of the per-sector values (sectors with any reg card or event)."""
    val = _reg_threat([c for c in reg_cards if _in_industry(c, slug)], _sector_events(feed, slug),
                      floor=_floors(slug, sectors))
    if slug in (ALL, None) and len(sectors) > 1:
        per = []
        for sec in sectors:
            sc = [c for c in reg_cards if _in_industry(c, sec["slug"])]
            ev = _sector_events(feed, sec["slug"])
            if sc or ev:
                per.append(_reg_threat(sc, ev))
        if per:
            val = round(min(max(val, min(per)), max(per)), 1)
    return val


def _floors(slug: str | None, sectors: list[dict[str, str]]) -> bool:
    """The floor is a per-SECTOR reading. The cross-sector "todos" aggregate is not floored by
    one sector's event (a banking+betting tenant's portfolio is not 90 because bets were banned)
    — unless the scope IS that one sector (a betting-only tenant's "todos")."""
    return slug not in (ALL, None) or len(sectors) <= 1


# #408/#412: a BCB comunicado or Ato do Presidente decreeing ONE institution's resolution regime
# is clustered as a sector "ato normativo" whose `entities` is the whole sector (302 fintechs).
# It is not a sector-wide rule: the flow's enforcement/distress lanes already carry it, and the
# panels must not claim the sector is affected.
_SINGLE_INSTITUTION_ACT = re.compile(
    r"liquida[çc][ãa]o extrajudicial|interven[çc][ãa]o|regime de administra[çc][ãa]o especial|"
    r"\bRAET\b|cancelamento da autoriza[çc][ãa]o|cassa[çc][ãa]o", re.I)


def _single_institution_act(e: dict[str, Any]) -> bool:
    return (e.get("change_type") == "act"
            and bool(_SINGLE_INSTITUTION_ACT.search(f"{e.get('title') or ''} {e.get('summary') or ''}")))


def _sector_event_row(e: dict[str, Any], labels: dict[str, str] | None = None) -> dict[str, Any]:
    srcs = []
    for s in (e.get("sources") or [])[:6]:
        row = {"kind": s.get("kind"), "title": s.get("title"), "url": s.get("url"),
               "date": s.get("date"), "label": s.get("organ") or s.get("publisher") or s.get("source"),
               "section": s.get("section")}
        if "news.google.com" in str(s.get("url") or ""):
            row["via"] = "Google Notícias"  # the link is a redirect; label names the outlet
        srcs.append(row)
    return {"id": e.get("id"), "industry": e.get("industry"), "industries": [e.get("industry")],
            "title": e.get("title"), "summary": e.get("summary"), "date": e.get("date"),
            "severity": e.get("severity"), "confidence": e.get("confidence"),
            "change_type": e.get("change_type"), "change_label": e.get("change_label"),
            "n_outlets": e.get("n_outlets") or 0, "n_official": e.get("n_official") or 0,
            "n_affected": (None if _single_institution_act(e)
                           else e.get("n_affected") or len(e.get("entities") or [])),
            "single_institution": _single_institution_act(e),
            "sources": srcs}


# --- #378: BCB supervision on the CRO board (official BCB data) --------------------------
def _bcb_sanction_rows(block: dict[str, Any] | None) -> list[dict[str, Any]]:
    """PAS decisions grouped per (institution, decision date): one row per institution-day with
    the number of decisions, total fine and statuses. Newest first, then the largest fine."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in (block or {}).get("pas") or []:
        key = (r.get("entity") or r.get("name") or "?", str(r.get("date") or ""))
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "id": r.get("id"), "entity": r.get("entity"),
                "label": r.get("label") or r.get("name"), "date": r.get("date"),
                "industries": list(r.get("industries") or []), "committee": r.get("committee"),
                "n_decisions": 0, "fine_total": 0.0, "penalties": [], "statuses": [],
                "appealed": False, "pas": [], "source": r.get("source"), "url": r.get("url")}
        g["n_decisions"] += 1
        g["fine_total"] += float(r.get("fine") or 0)
        g["appealed"] = g["appealed"] or bool(r.get("appealed"))
        for k, v in (("penalties", r.get("penalty")), ("statuses", r.get("status")), ("pas", r.get("pas"))):
            if v and v not in g[k]:
                g[k].append(v)
    rows = list(groups.values())
    rows.sort(key=lambda g: g["fine_total"], reverse=True)
    rows.sort(key=lambda g: str(g["date"] or ""), reverse=True)
    return rows


def _consulta_deadline_rows(block: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Open BCB public consultations as compliance-calendar rows (comment deadline)."""
    out = []
    for c in (block or {}).get("consultas") or []:
        if not isinstance(c.get("days_to_deadline"), int) or c["days_to_deadline"] < 0:
            continue
        out.append({"id": c.get("id"), "domain": f"Consulta pública BCB {c.get('number')}",
                    "title": c.get("subject"), "affected_industries": list(c.get("industries") or []),
                    "deadline": c.get("deadline"), "days_to_deadline": c["days_to_deadline"],
                    "deadline_source": "consulta", "date": None, "url": c.get("url"),
                    "kind": "consulta"})
    return out


def _days_ago(feed: dict[str, Any], days: int) -> str:
    """ISO date ``days`` before the feed's run date (falls back to today)."""
    import datetime as _dt

    base = str(feed.get("run_date") or (feed.get("dates") or [""])[-1] or "")
    try:
        d = _dt.date.fromisoformat(base[:10])
    except ValueError:
        d = _dt.date.today()
    return (d - _dt.timedelta(days=days)).isoformat()


def build_cro(feed: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """The Regulatório board (internal id ``cro``): what the rules say and when — sector events,
    acts and their reach, the change timeline, deadlines, open consultations and global
    standards. Prudential soundness moved to ``build_risk`` and BCB conduct sanctions to
    ``build_cco`` (owner, 2026-11-12: supervision outcomes are risk/compliance, rule-making is
    regulatory)."""
    reg = ctx["reg_cards"]
    sector_events = _sector_events(feed)
    timeline = sorted(reg, key=lambda c: str(c.get("date") or ""), reverse=True)
    # #208: the LLM change record is gated off by default (ONCA_REG_LLM, Bedrock cost), so
    # ranking ONLY cards that carry one left "Mudanças por impacto" permanently empty under a
    # non-zero "Maior alcance" tile. Rank every reg card: the rated blast score when present,
    # then the sector reach the tile itself counts (len(affected_industries)).
    impact = sorted((c for c in reg if c.get("change_record") or c.get("affected_industries")),
                    key=lambda c: ((c.get("change_record") or {}).get("blast_radius", {}).get("score", 0),
                                   len(c.get("affected_industries") or [])),
                    reverse=True)
    # #378: the calendar lists what is still due (a passed date is history, not a deadline)
    deadlines = sorted((c for c in reg if isinstance(c.get("days_to_deadline"), int)
                        and c["days_to_deadline"] >= 0),
                       key=lambda c: c.get("days_to_deadline"))
    changes = [c for c in reg if (c.get("n_changes") or 0) > 0]
    bcb = feed.get("bcb_supervision") or {}
    consultas = _consulta_deadline_rows(bcb)
    # #382: international standard-setters (BIS/BCBS/CPMI, FSB) — early warning before BCB/CVM.
    globals_ = list((feed.get("standard_setters") or {}).get("items") or [])

    def agg(slug):
        sr = [c for c in reg if _in_industry(c, slug)]
        sev_events = _sector_events(feed, slug)
        blasts = [len(c.get("affected_industries") or []) for c in sr]
        return {"n_reg": len(sr),
                # #177: a sector event floors the average (SECTOR_EVENT_FLOOR by severity).
                "reg_threat": _scope_reg_threat(reg, feed, slug, ctx["sectors"]),
                "reg_threat_cards": round(sum(_threat(c) for c in sr) / len(sr), 1) if sr else 0.0,
                "n_changes": sum(1 for c in sr if (c.get("n_changes") or 0) > 0) + len(sev_events),
                # #208: the acts-only part, so the tile can say "N atos + M eventos" honestly.
                "n_acts_changed": sum(1 for c in sr if (c.get("n_changes") or 0) > 0),
                "n_sector_events": len(sev_events),
                "sector_event_severity": sev_events[0].get("severity") if sev_events else None,
                "n_deadlines": sum(1 for c in sr if isinstance(c.get("days_to_deadline"), int)
                                   and c["days_to_deadline"] >= 0)
                               + sum(1 for c in consultas if _in_industry(c, slug)),
                "n_global_standards": sum(1 for r in globals_ if _in_industry(r, slug)),
                "max_blast": max(blasts) if blasts else 0}

    recs = []
    for ev in [e for e in sector_events if e.get("severity") in ("critical", "high")][:2]:
        label = {x["slug"]: x["label"] for x in ctx["sectors"]}.get(ev.get("industry")) or ev.get("industry")
        recs.append(_rec("imediato",
                         f"Evento setorial ({_SECTOR_SEV_PT.get(ev.get('severity'), ev.get('severity'))}) — {ev.get('change_label') or 'mudança regulatória'} "
                         f"no setor {label}: {_clip(ev.get('title'), 110)}",
                         "open_watch", officer="cro", evidence_id=ev.get("id"),
                         industries=[ev.get("industry")]))
    if impact:
        r = impact[0]
        recs.append(_rec("imediato", f"Acompanhar norma de maior alcance — {r.get('domain') or 'regulação'}",
                         "open_watch", officer="cro", evidence_id=r.get("id"),
                         industries=r.get("affected_industries") or []))
    if deadlines:
        r = deadlines[0]
        recs.append(_rec("30d", f"Prazo em {r.get('days_to_deadline')}d — {r.get('domain') or 'regulação'}",
                         "open_watch", officer="cro", evidence_id=r.get("id"),
                         industries=r.get("affected_industries") or []))
    fresh = [g for g in globals_ if str(g.get("date") or "") >= _days_ago(feed, 30)
             and set(g.get("topics") or []) & {"capital", "liquidity", "payments", "crypto", "resolution"}]
    if fresh:
        g = fresh[0]
        recs.append(_rec("30d", f"Padrão internacional recente — {g.get('body_label')}: "
                         f"{_clip(g.get('title'), 100)} → antecipar {', '.join(g.get('implementers') or [])}",
                         "open_watch", officer="cro", evidence_id=g.get("id"),
                         industries=g.get("industries") or []))
    return {"by_industry": _by_industry(ctx["sectors"], agg), "panels": {
        # #177: top of the CRO view — industry-level regulatory events, official act first.
        "sector_events": [_sector_event_row(e) for e in sector_events[:20]],
        "timeline": [_reg_row(c) for c in _sector_fair(timeline, ctx["sectors"], 50)],
        "impact": [_reg_row(c) for c in _sector_fair(impact, ctx["sectors"], 20)],
        # #378: act deadlines + open BCB consultation comment deadlines, soonest first
        "deadlines": sorted([_reg_row(c) for c in _sector_fair(deadlines, ctx["sectors"], 20)]
                            + consultas, key=lambda r: r.get("days_to_deadline") or 0),
        # #382: global standard → Brazilian implementer, newest first.
        "standard_setters": _sector_fair(globals_, ctx["sectors"], 30),
        "bcb_as_of": {"pas": bcb.get("pas_as_of"), "pix": bcb.get("pix_as_of"),
                      "consultas": bcb.get("consultas_as_of")},
        "changes": [{**_reg_row(c), "changes": (c.get("changes") or [])[:6]}
                    for c in _sector_fair(changes, ctx["sectors"], 20)],
        # SURF-10 (moved from the compliance board 2026-11-12): enumerated article changes +
        # deadline — what the rule text changed is regulatory change management.
        "totals": (tot := {}),  # #218
        "change_diff": _fair_totals(_change_diff_rows(feed, ctx["reg_cards"]), ctx["sectors"], 24, tot, "change_diff"),
        "recommendations": recs,
    }}


# --- Risco (internal id ``risk``, added 2026-11-12) ------------------------------------
# Owner, 2026-11-12: "Fiscalização & sanções" mixed two things. Resolution regimes (liquidação,
# intervenção, RAET, cassação) are prudential outcomes → this board, with insolvency (RJ /
# falência), prudential soundness and Pix data incidents (operational risk). Conduct sanctions
# stay on Compliance.
RESOLUTION_KINDS = frozenset({"liquidacao", "intervencao", "raet", "cassacao"})


def build_risk(feed: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    labels = ctx["labels"]
    solvency = _solvency_rows(feed)
    weak_solvency = [r for r in solvency if r.get("band") in _WEAK_BANDS]
    # Tier-B slope firing: competitors whose provisions are rising fastest MoM (credit deterioration).
    slope_warnings = sorted((r for r in solvency if r.get("slope_warning")),
                            key=lambda r: r.get("pdd_mom_pct") or 0, reverse=True)
    # Tier-2 asset-quality firing: highest inadimplência in the "elevada" band.
    npl_high = sorted((r for r in solvency if r.get("npl_band") == "elevada"),
                      key=lambda r: r.get("npl_total") or 0, reverse=True)
    # #16 composite fragility (most fragile first) + #17 optimism-divergence (tone > numbers).
    fragile = sorted((r for r in solvency if (r.get("fragility") or {}).get("band") == "frágil"),
                     key=lambda r: (r.get("fragility") or {}).get("score", 0), reverse=True)
    optimism = sorted((r for r in solvency if (r.get("tone_divergence") or {}).get("flag") == "otimismo desalinhado"),
                      key=lambda r: (r.get("tone_divergence") or {}).get("divergence", 0), reverse=True)
    # Multi-bank Pilar 3: lowest LCR below the comfort band (liquidity watch).
    lcr_low = sorted((r for r in solvency if r.get("lcr_band") in ("crítica", "atenção")),
                     key=lambda r: r.get("lcr_pct") or 999)
    resolution = [_enforcement_row(a, labels) for a in _enforcement(feed)
                  if a.get("kind") in RESOLUTION_KINDS]
    distress = _trusted_distress(feed)
    third = _third_party_distress(feed)
    pix = list((feed.get("bcb_supervision") or {}).get("pix_incidents") or [])
    # Insolvency exposure = confirmed RJ/falência on the roster + distressed third parties.
    # (Resolution regimes have their own panel — listing them here too repeated every row.)
    register = (
        [{"kind": "distress", "label": labels.get(d.get("entity"), d.get("entity")),
            "detail": d.get("label"), "industries": _industries_of(feed, d.get("entity")),
            "severity": "high"} for d in distress]
        + [{"kind": "terceiro", "label": labels.get(d.get("entity"), d.get("entity")),
            "detail": f"{d.get('label')} — {d.get('correspondent') or d.get('subject_name') or ''}".rstrip(" —"),
            "industries": _industries_of(feed, d.get("entity")), "severity": "med"} for d in third][:8])

    def agg(slug):
        ss = [r for r in solvency if slug in (ALL, None) or slug in (r.get("industries") or [])]
        npls = [r["npl_total"] for r in ss if r.get("npl_total") is not None]
        sres = [r for r in resolution if _in_scope_or_market(r, slug)]
        sd = [d for d in distress if slug in (ALL, None) or slug in _industries_of(feed, d.get("entity"))]
        # the hero counts INSTITUTIONS: one under a BCB regime that is also in liquidation
        # proceedings (MW, 2026-11-12) is one serious case, not two.
        grave = ({r.get("entity") or r.get("label") for r in sres}
                 | {d.get("entity") for d in sd}
                 | {r.get("entity") for r in ss if (r.get("fragility") or {}).get("band") == "frágil"})
        return {
                "n_grave": len(grave - {None, ""}),
                # ADR 022 Phase 4: prudential solvency of the sector's tracked competitors.
                "min_basileia": min((r["indice_basileia"] for r in ss if r["indice_basileia"] is not None), default=None),
                "n_weak_solvency": sum(1 for r in ss if r.get("band") in _WEAK_BANDS),
                "n_slope_warning": sum(1 for r in ss if r.get("slope_warning")),
                # ADR 022 Tier-2: sector asset quality (max/avg inadimplência).
                "max_npl": max(npls) if npls else None,
                "n_npl_elevada": sum(1 for r in ss if r.get("npl_band") == "elevada"),
                # ADR 022 #16: sector composite fragility (worst score + count frágil).
                "max_fragility": max([(r.get("fragility") or {}).get("score") for r in ss
                                      if r.get("fragility")], default=None),
                "n_fragil": sum(1 for r in ss if (r.get("fragility") or {}).get("band") == "frágil"),
                "n_lcr_low": sum(1 for r in ss if r.get("lcr_band") in ("crítica", "atenção")),
                "n_resolution": len(sres),
                "n_distress": len(sd),
                "n_pix_incidents": sum(1 for r in pix if _in_industry(r, slug))}

    recs = []
    bound = [r for r in resolution if r.get("entity")]
    if bound:
        r = bound[0]
        recs.append(_rec("imediato", f"Avaliar exposição de contraparte: {r.get('authority')} — "
                         f"{r.get('kind_label')} ({r.get('label')})", "open_watch", officer="risk",
                         entity=r.get("entity"), evidence_id=r.get("id"), industries=r.get("industries")))
    if weak_solvency:
        w = weak_solvency[0]
        recs.append(_rec("imediato",
                         f"Solidez sob {w['band']} — {w['label']} (Basileia {pct(w['indice_basileia'])})",
                         "open_watch", officer="risk", evidence_id=w.get("entity"),
                         industries=w.get("industries") or []))
    if slope_warnings:
        w = slope_warnings[0]
        recs.append(_rec("imediato",
                         f"Deterioração de crédito — {w['label']}: " + (
                             f"provisões (PDD) {signed_pct(w['pdd_qoq_pct'])} no trimestre "
                             f"(≈{signed_pct(w['pdd_mom_pct'])} ao mês)" if w.get("pdd_qoq_pct") is not None
                             else f"provisões (PDD) {signed_pct(w['pdd_mom_pct'])} no mês"),
                         "open_watch", officer="risk", evidence_id=w.get("entity"),
                         industries=w.get("industries") or []))
    if npl_high:
        w = npl_high[0]
        recs.append(_rec("imediato",
                         f"Inadimplência elevada — {w['label']}: {pct(w['npl_total'])} da carteira (15+ dias; "
                         f"PF {pct(w.get('npl_pf'))} · PJ {pct(w.get('npl_pj'))})",
                         "open_watch", officer="risk", evidence_id=w.get("entity"),
                         industries=w.get("industries") or []))
    if fragile:
        w = fragile[0]
        recs.append(_rec("imediato",
                         f"Fragilidade composta — {w['label']}: índice {num(w['fragility']['score'], 0)}/100 "
                         f"(capital·NPL·PDD·ROE·alavancagem)",
                         "open_watch", officer="risk", evidence_id=w.get("entity"),
                         industries=w.get("industries") or []))
    if optimism:
        w = optimism[0]
        recs.append(_rec("30d",
                         f"Tom vs números — {w['label']}: relato mais otimista que os indicadores "
                         f"(divergência {signed(w['tone_divergence']['divergence'], 2)}) — verificar credibilidade",
                         "curate_belief", officer="risk", evidence_id=w.get("entity"),
                         industries=w.get("industries") or []))
    if lcr_low:
        w = lcr_low[0]
        recs.append(_rec("30d",
                         f"Liquidez sob {w['lcr_band']} — {w['label']}: LCR {pct(w['lcr_pct'])} (Pilar 3)",
                         "open_watch", officer="risk", evidence_id=w.get("entity"),
                         industries=w.get("industries") or []))
    return {"by_industry": _by_industry(ctx["sectors"], agg), "panels": {
        # ADR 022 Phase 4: prudential solvency (Índice de Basileia et al.), weakest first.
        "solvency": solvency[:25],
        "resolution": resolution[:30],
        "register": register[:30],
        # #378: the BCB Pix data-incident register (operational risk)
        "pix_incidents": pix[:20],
        "recommendations": recs,
    }}


# --- CCO (compliance) -----------------------------------------------------------------
# #118: same threshold as feed_builder._SALES_TIER_CCO_MIN_REPUTATION — banking/fintech (13
# reputation rows each) are the only sectors meaningfully above it; the rest sit at 0-4.
_CCO_MIN_REPUTATION_SIGNAL = 5


def _rep_detail(r: dict[str, Any]) -> str:
    """#261: a risk-register line for one reputation row. BCB rows carry a positional rank;
    ANS rows carry only an IGR rate (no rank, sometimes withheld on a small book), so an
    unconditional "#{rank}" rendered "#None reclamações" for every ANS row."""
    idx = r.get("index")
    idx_txt = num(idx, 2)
    if r.get("rank") is not None:
        return f"#{r['rank']} reclamações · índice {idx_txt}"
    src = r.get("source") or "ANS"
    tail = " (base pequena)" if r.get("index_withheld") else ""
    return f"{src} · índice {idx_txt}{tail}"


# --- #193 sanctions / enforcement register (feed.enforcement) -------------------------------
# Supervisor actions against ONE operator: BCB liquidação/RAET/intervenção, SPA/COAF/CVM
# sanction proceedings, CEIS/CNEP, and enforcement news (CVM PAS, MPF operations). An action
# with no industry (a liquidated DTVM that is not on the roster) is market-wide: visible in
# every sector, like the page's inSector().
_ENF_SEV_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _enforcement(feed: dict[str, Any]) -> list[dict[str, Any]]:
    acts = [a for a in (feed.get("enforcement") or []) if isinstance(a, dict) and a.get("id")]
    acts = sorted(acts, key=lambda a: str(a.get("last_evidence") or a.get("date") or ""), reverse=True)
    return sorted(acts, key=lambda a: _ENF_SEV_RANK.get(a.get("severity") or "", 9))


def _in_scope_or_market(item: dict[str, Any], slug: str | None) -> bool:
    return not (item.get("industries") or []) or _in_industry(item, slug)


def _enforcement_row(a: dict[str, Any], labels: dict[str, str]) -> dict[str, Any]:
    srcs = [{"kind": s.get("kind"), "title": s.get("title"), "url": s.get("url"), "date": s.get("date"),
             "label": s.get("label")} for s in (a.get("sources") or [])[:6]]
    ent = a.get("entity")
    return {"id": a.get("id"), "kind": a.get("kind"), "kind_label": a.get("kind_label"),
            "authority": a.get("authority"), "entity": ent,
            "label": labels.get(ent) if ent else (a.get("label") or a.get("target")),
            "target": a.get("target"), "industries": list(a.get("industries") or []),
            "severity": a.get("severity"), "confidence": a.get("confidence"),
            "date": a.get("date"), "last_evidence": a.get("last_evidence"),
            "title": a.get("title"), "summary": a.get("summary"),
            "n_sources": len(a.get("sources") or []), "n_outlets": a.get("n_outlets") or 0,
            "sources": srcs}


def build_cco(feed: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    labels = ctx["labels"]
    # 2026-11-12: conduct only — resolution regimes (RESOLUTION_KINDS) live on the Risco board.
    enforcement = [_enforcement_row(a, labels) for a in _enforcement(feed)
                   if a.get("kind") not in RESOLUTION_KINDS]
    # #378 (moved from the regulatory board 2026-11-12): BCB PAS sanctions are conduct penalties.
    bcb_sanctions = _bcb_sanction_rows(feed.get("bcb_supervision") or {})
    findings = list((feed.get("integrity") or {}).get("findings") or [])
    # #211: client feeds blank the operator-only integrity audit. Report it as unknown (None),
    # never as a "0 findings" result, and don't offer the client an operator action.
    withheld = bool((feed.get("integrity") or {}).get("withheld"))
    # #381: international sanctions lists — roster matches (verify) + Brazil-linked entities.
    sl = feed.get("sanctions") or {}
    sl_matches = list(sl.get("matches") or [])
    sl_brazil = list(sl.get("brazil_entities") or [])
    # #140: the store now holds two scales that do NOT compare — BCB publishes a positional
    # rank (1 = worst), ANS an IGR rate (higher = worse, and withheld on a small book). A
    # single sort key would bury one source: ranking ANS rows at 999 pushed all 9 past the
    # 30-row cap, so none ever rendered. Order each source by its OWN severity and
    # interleave, so the worst of each surfaces regardless of the other's volume.
    _rep_all = feed.get("reputation") or []
    _ranked = sorted([r for r in _rep_all if r.get("rank") is not None],
                     key=lambda r: r["rank"])
    _rated = sorted([r for r in _rep_all if r.get("rank") is None and r.get("index") is not None],
                    key=lambda r: -(r.get("index") or 0))
    _unscored = [r for r in _rep_all if r.get("rank") is None and r.get("index") is None]
    reputation = [r for pair in zip_longest(_ranked, _rated) for r in pair if r is not None]
    reputation += _unscored

    def f_inds(f):
        return _industries_of(feed, f.get("entity_id"))

    integrity_rows = [{"id": f.get("id"), "kind": f.get("kind"), "severity": f.get("severity"),
                       "summary": f.get("summary"), "entity_id": f.get("entity_id"),
                       "card_id": f.get("card_id"), "industries": f_inds(f)} for f in findings]
    rep_rows = [{"id": r.get("id"), "entity": r.get("entity"), "label": r.get("company") or r.get("entity"),
                 "index": r.get("index"), "rank": r.get("rank"),
                 # ANS rows carry no `category` (that is a BCB field) — their nearest
                 # equivalent is the cobertura. Without this the row renders with an empty
                 # middle column and looks like a broken BCB row.
                 "category": r.get("category") or r.get("cobertura"),
                 # Provenance travels with the row: two sources on two scales now share
                 # this panel, and a rate from ANS must not read as a BCB rank.
                 "source": r.get("source"),
                 "index_withheld": r.get("index_withheld"),
                 "period": r.get("period"), "url": r.get("url"),
                 "industries": _industries_of(feed, r.get("entity"))} for r in reputation]
    def agg(slug):
        si = [i for i in integrity_rows if _in_industry(i, slug)]
        sr = [r for r in rep_rows if _in_industry(r, slug)]
        # #118: an integrity/reputation count of ~0 for a sector is almost always "this sector
        # has no compliance signal ingested" (the reputation store is the BCB complaints
        # ranking, which by construction only covers BCB-supervised institutions), not "this
        # sector was audited and found clean" — those two states must never look the same to
        # a buyer. NB this said "consumidor.gov.br" until 2026-09-18; that ingester (#63) has
        # never fed this store — it is default-off and its source host is now dead.
        insufficient = len(si) == 0 and len(sr) < _CCO_MIN_REPUTATION_SIGNAL
        se = [r for r in enforcement if _in_scope_or_market(r, slug)]
        return {"n_integrity": None if withheld else len(si), "n_rep": len(sr),
                "n_enforcement": len(se),
                "n_enforcement_severe": sum(1 for r in se if r.get("severity") in ("critical", "high")),
                "enforcement_severity": se[0].get("severity") if se else None,
                "n_high": None if withheld else sum(1 for i in si if i.get("severity") == "high"),
                "n_bcb_sanctions": sum(1 for g in bcb_sanctions if _in_industry(g, slug)),
                "bcb_fines_total": round(sum(g["fine_total"] for g in bcb_sanctions if _in_industry(g, slug)), 2),
                "worst_rank": min([r["rank"] for r in sr if r.get("rank")], default=None),
                # #381: sanctions lists in the sector
                "n_sanction_matches": sum(1 for r in sl_matches if _in_industry(r, slug)),
                "n_sanctions_brazil": sum(1 for r in sl_brazil if _in_industry(r, slug)),
                "signal_state": "insufficient" if insufficient else "sufficient"}

    recs = [] if withheld else [_rec("imediato", "Rodar auditoria de integridade do registro",
                                     "run_integrity_audit", officer="cco")]
    high = [i for i in integrity_rows if i.get("severity") == "high"]
    if high:
        i = high[0]
        recs.append(_rec("imediato", f"Sinalizar achado de integridade: {i.get('entity_id') or i.get('card_id')}",
                         "flag_entity", officer="cco", entity=i.get("entity_id"), industries=i.get("industries")))
    if sl_matches:
        m = sl_matches[0]
        recs.append(_rec("imediato", f"Verificar possível correspondência em lista de sanções — "
                         f"{m.get('label')} × {m.get('name')} ({m.get('list_short')}, "
                         f"{'CNPJ' if m.get('basis') == 'cnpj' else 'nome'})", "flag_entity",
                         officer="cco", entity=m.get("entity"), evidence_id=m.get("id"),
                         industries=m.get("industries")))
    bound = [r for r in enforcement if r.get("entity") and r.get("severity") in ("critical", "high")]
    if bound:
        r = bound[0]
        recs.append(_rec("imediato", f"Revisar exposição: {r.get('authority')} — {r.get('kind_label')} "
                         f"({r.get('label')})", "flag_entity", officer="cco", entity=r.get("entity"),
                         evidence_id=r.get("id"), industries=r.get("industries")))
    return {"by_industry": _by_industry(ctx["sectors"], agg), "panels": {
        # #193: supervisor actions against one operator — most severe, then newest, first.
        "enforcement": enforcement[:40],
        # #226: sector-fair, so a sector's own findings are never crowded out of the 40.
        "integrity": _sector_fair(integrity_rows, ctx["sectors"], 40),
        "integrity_withheld": withheld,
        "bcb_sanctions": bcb_sanctions[:30],
        # #381: sanctions lists — possible roster matches first, then Brazil-linked entities.
        "sanctions_lists": {"matches": sl_matches[:20], "brazil": sl_brazil[:40],
                            "lists": list(sl.get("lists") or []),
                            "brazil_individuals": dict(sl.get("brazil_individuals") or {}),
                            "as_of": sl.get("as_of")},
        "reputation": rep_rows[:30],
        "recommendations": recs,
    }}


# discovery proposals carry their SOURCE in the hint prefix — the sector signal for §G scoping.
_DISCOVERY_SOURCE_IND = {
    "cvm_fiagro": ["agri-funds"], "bcb_consorcio": ["consorcio"],
    "cvm_fii": ["real-estate-funds"], "bcb_fii": ["real-estate-funds"],
}


def _discovery_industries(hint: str | None) -> list[str]:
    h = (hint or "").strip()
    src = h.split(" ", 1)[0]
    if src in _DISCOVERY_SOURCE_IND:
        return list(_DISCOVERY_SOURCE_IND[src])
    if src == "bcb":  # discover_bcb_institutions: "bcb <ClassLabel> cnpj=..." → class→industry
        try:
            from src.synth.entity_discovery import _BCB_CLASS_MAP
            klass = h[4:].rsplit(" cnpj=", 1)[0].strip()
            ind = (_BCB_CLASS_MAP.get(klass) or (None,))[0]
            return [ind] if ind else []
        except Exception:  # pragma: no cover
            return []
    return []


# --- CPO (product) — rich per-sector Product intelligence -----------------------------
_TIER_WEIGHT = {"official": 1.0, "structured": 0.75, "registry": 0.5, "identified": 0.25}
_PRODUCT_FIELDS = ("ownership", "ticker", "parent", "esg", "certifications")


def _days_between(a: str | None, b: str | None) -> int | None:
    from datetime import date
    try:
        ya, ma, da = (int(x) for x in str(a)[:10].split("-"))
        yb, mb, db = (int(x) for x in str(b)[:10].split("-"))
        return abs((date(ya, ma, da) - date(yb, mb, db)).days)
    except Exception:
        return None


def _provenance_mix(attrs: list[dict[str, Any]]) -> dict[str, int]:
    mix: dict[str, int] = {}
    for a in attrs:
        r = (a or {}).get("radar")
        tier = r.get("tier") if isinstance(r, dict) else None
        if tier:
            mix[tier] = mix.get(tier, 0) + 1
    return mix


def _provenance_score(mix: dict[str, int]) -> int:
    n = sum(mix.values())
    if not n:
        return 0
    return round(100 * sum(_TIER_WEIGHT.get(t, 0) * c for t, c in mix.items()) / n)


def _sector_profile(feed: dict[str, Any], meta: dict[str, Any], cards_by: dict[str, list],
                    ents_by: dict[str, list], disc_by: dict[str, int]) -> dict[str, Any]:
    """A deep, decision-grade per-sector Product profile derived from feed.industries +
    entity_attrs + the sector's cards (+ discovery pipeline). Composite scores are transparent,
    documented formulas surfaced as *inferences*."""
    slug = meta.get("slug")
    as_of = feed.get("as_of")
    cards = cards_by.get(slug, [])
    attrs = ents_by.get(slug, [])
    universe = meta.get("entities") or 0
    tracked = meta.get("active_entities") or 0
    narratives = meta.get("narratives") or 0
    latest_n = meta.get("narratives_latest") or 0
    alerts = meta.get("alerts") or 0

    # per-entity card concentration (top-3 share) + source diversity + freshness
    per_ent: dict[str, int] = {}
    lenses: set[str] = set()
    dates: list[str] = []
    for c in cards:
        if c.get("entity"):
            per_ent[c["entity"]] = per_ent.get(c["entity"], 0) + 1
        lenses.update(c.get("lenses") or [])
        if c.get("date"):
            dates.append(str(c["date"]))
    n_cards = len(cards)
    top3 = sorted(per_ent.values(), reverse=True)[:3]
    concentration = round(sum(top3) / n_cards, 2) if n_cards else 0.0
    freshness_days = _days_between(as_of, max(dates)) if dates else None

    mix = _provenance_mix(attrs)
    prov_score = _provenance_score(mix)
    # per-sector field completeness (% of the sector's entities carrying each Product field)
    n_attrs = len(attrs) or 1
    completeness = {f: round(100 * sum(1 for a in attrs if (a or {}).get(f)) / n_attrs)
                    for f in _PRODUCT_FIELDS}

    # Coverage-maturity index (0–100, inference): breadth×depth×freshness×provenance.
    tracked_norm = min(tracked / 20, 1.0)
    vol_norm = min(narratives / 120, 1.0)
    fresh_norm = 1.0 if (freshness_days is not None and freshness_days <= 2) else (0.5 if latest_n else 0.15)
    maturity = round(100 * (0.30 * tracked_norm + 0.30 * vol_norm + 0.20 * fresh_norm + 0.20 * prov_score / 100))

    return {
        "slug": slug, "label": _INDUSTRY_PT.get(slug) or meta.get("display_name") or slug, "tier": meta.get("tier"),  # #411: PT label, like the e-mail options
        "industries": [slug],
        "covered": bool(meta.get("covered")), "coverage_gap": bool(meta.get("coverage_gap")),
        "low_volume": bool(meta.get("low_volume")),
        "universe": universe, "tracked": tracked, "narratives": narratives,
        "narratives_latest": latest_n, "alerts": alerts,
        "alert_rate": round(alerts / narratives, 2) if narratives else 0.0,
        "peak_score": meta.get("peak_score"),
        "cards": n_cards, "distinct_entities": len(per_ent), "lens_diversity": len(lenses),
        "freshness_days": freshness_days, "concentration": concentration,
        "discovery": disc_by.get(slug, 0),
        "provenance": mix, "provenance_score": prov_score, "completeness": completeness,
        "maturity": maturity,
    }


def _ifdata_market_labeled(feed: dict[str, Any]) -> dict[str, Any]:
    """#75: the IF.data system-wide size block with its top entities resolved to display labels."""
    m = dict(feed.get("ifdata_market") or {})
    if not m:
        return {}
    labels = _labels(feed)
    top, seen = [], set()
    for t in m.get("top") or []:
        # #410: one conglomerate figure mapped to several ids (bank, broker arm, unit ticker)
        # listed the same share three times — keep the first id per reported value.
        key = (t.get("value"), t.get("share_pct"))
        if t.get("value") is not None and key in seen:
            continue
        seen.add(key)
        top.append({**t, "label": _display_name(labels.get(t.get("entity")) or t.get("entity"))})
    m["top"] = top
    return m


def _display_name(label: Any) -> str:
    """#410: a registry id standing in for a name ("banco_pan", "itau-corretora") reads as a
    name: separators to spaces, words capitalised. Real labels (with capitals) pass through."""
    t = str(label or "")
    if not t or t != t.lower():
        return t
    # a word with no vowel ("xp", "btg", "bb") is an acronym
    return " ".join(w.upper() if not re.search(r"[aeiou]", w) else w.capitalize()
                    for w in re.split(r"[-_\s]+", t) if w)


def _product_radar(feed: dict[str, Any]) -> dict[str, Any]:
    """#159 CPO Product Radar — `feed.product_radar` (src/ingest/cpo_radar.py) projected into
    CPO rows: one per event (clustered creator videos / official uploads / App Store baseline
    alerts), each with its source links, date, product, type and a one-line reason. The radar
    is the evidence; nothing here is re-inferred. Industries come from the bound Onça entity so
    the /exec sector filter and tenant scoping apply."""
    radar = feed.get("product_radar") or {}
    labels = _labels(feed)
    rows = []
    for e in radar.get("events") or []:
        ent = e.get("entity")
        rows.append({
            "id": e.get("id"), "date": e.get("date"), "last_seen": e.get("last_seen"),
            "product": e.get("product"), "product_label": e.get("product_label") or labels.get(ent, ent),
            "entity": ent, "entity_label": labels.get(ent, e.get("product_label") or ent),
            "type": e.get("type"), "type_label": e.get("type_label") or e.get("type"),
            "source": e.get("source"), "confidence": e.get("confidence"),
            "title": e.get("title"), "reason": e.get("reason"), "url": e.get("url"),
            "sources": [{"url": s.get("url"), "label": s.get("channel") or s.get("title")}
                        for s in (e.get("sources") or []) if s.get("url")][:5],
            "n_sources": e.get("n_sources"),
            "dominant_version": e.get("dominant_version"),
            "error_strings": e.get("error_strings") or [],
            "industries": _industries_of(feed, ent),
        })
    rows.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
    return {"as_of": radar.get("as_of"), "sources": radar.get("sources") or {},
            "events": rows[:40],
            "n_alerts": sum(1 for r in rows if r["source"] == "appstore")}


def build_cpo(feed: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    industries = list(feed.get("industries") or [])
    gaps = list(feed.get("coverage_gaps") or [])
    reviews = [r for r in (feed.get("reviews") or []) if r.get("kind") == "discovery"]
    rc = feed.get("regulatory_coverage") or {}

    # index cards + entities + discovery by sector (single pass each)
    cards_by: dict[str, list] = {}
    for c in ctx["cards"]:
        for s in (c.get("industries") or []):
            cards_by.setdefault(s, []).append(c)
    ents_by: dict[str, list] = {}
    for a in (feed.get("entity_attrs") or {}).values():
        for s in ((a or {}).get("industries") or []):
            ents_by.setdefault(s, []).append(a)
    disc_rows = [{"id": r.get("review_id"), "proposed": r.get("proposed"), "reason": r.get("reason"),
                  "hint": r.get("hint"), "confidence": r.get("confidence"),
                  "industries": _discovery_industries(r.get("hint"))}
                 for r in reviews]
    disc_by: dict[str, int] = {}
    for d in disc_rows:
        for s in d["industries"]:
            disc_by[s] = disc_by.get(s, 0) + 1

    portfolio = [_sector_profile(feed, i, cards_by, ents_by, disc_by) for i in industries]
    portfolio.sort(key=lambda p: p["maturity"], reverse=True)
    by_slug = {p["slug"]: p for p in portfolio}

    # top entities per sector (by card volume) — the sector's tracked competitive set
    top_entities: dict[str, list] = {}
    labels = ctx["labels"]
    for s, cards in cards_by.items():
        cnt: dict[str, int] = {}
        for c in cards:
            if c.get("entity"):
                cnt[c["entity"]] = cnt.get(c["entity"], 0) + 1
        top_entities[s] = [{"entity": e, "label": labels.get(e, e), "cards": n, "industries": [s]}
                           for e, n in sorted(cnt.items(), key=lambda kv: kv[1], reverse=True)[:12]]

    coverage_map = [{"slug": p["slug"], "label": p["label"], "covered": p["covered"],
                     "coverage_gap": p["coverage_gap"], "low_volume": p["low_volume"],
                     "narratives": p["narratives"], "active_entities": p["tracked"],
                     "maturity": p["maturity"], "industries": [p["slug"]]} for p in portfolio]
    blind = sorted(gaps, key=lambda g: (g.get("status") != "open", -(g.get("count") or 0)))
    blind_rows = [{"id": g.get("id"), "question": g.get("question"), "count": g.get("count"),
                   "status": g.get("status"), "reason": g.get("reason"),
                   "triage": (g.get("triage") or {}).get("class"),
                   "issue_url": g.get("issue_url"), "industries": []} for g in blind]

    # portfolio-level field-completeness (exposes the thin Product fields, e.g. esg/certifications)
    all_attrs = [a for a in (feed.get("entity_attrs") or {}).values()]
    n_all = len(all_attrs) or 1
    field_completeness = {f: round(100 * sum(1 for a in all_attrs if (a or {}).get(f)) / n_all)
                          for f in _PRODUCT_FIELDS}

    # ADR 022 (CPO angle): prudential-soundness INSTRUMENTATION coverage per sector — how much of
    # each sector's tracked portfolio actually carries Basileia (Tier A) and a real-text tone
    # (pilar3). A Product/coverage-maturity signal, NOT the CRO's competitor-risk read.
    solv_cov: dict[str, dict[str, int]] = {}
    for e in (feed.get("entities") or []):
        has_s = (e.get("soundness") or {}).get("indice_basileia") is not None
        has_p3 = (e.get("financial_tone") or {}).get("corpus") == "pilar3"
        for s in (e.get("industries") or []):
            c = solv_cov.setdefault(s, {"tracked": 0, "with_soundness": 0, "with_pilar3": 0})
            c["tracked"] += 1
            c["with_soundness"] += int(has_s)
            c["with_pilar3"] += int(has_p3)

    def _cov_pct(s):
        c = solv_cov.get(s)
        return round(100 * c["with_soundness"] / c["tracked"]) if c and c["tracked"] else None

    # Only sectors where prudential soundness APPLIES. A non-prudential sector (betting/funds/VC has
    # no Índice de Basileia) shows 0% — or a misleading low % from a single outlier institution
    # mis-clustered into it (e.g. one bank arm tagged into agri-funds). We ingest the whole IF.data
    # universe, so applicability = a CLUSTER of regulated institutions (≥2 with Basileia); anything
    # less is excluded rather than shown as a false coverage "gap".
    _PRUDENTIAL_MIN = 2
    soundness_coverage = sorted(
        [{"slug": s, "label": (by_slug.get(s) or {}).get("label", s),
          "tracked": c["tracked"], "with_soundness": c["with_soundness"],
          "with_pilar3": c["with_pilar3"], "coverage_pct": _cov_pct(s),
          "industries": [s]} for s, c in solv_cov.items()
         # #410: only the scope's own sectors — an entity's secondary industry ("acquiring" on a
         # bank) is not a licensed sector and showed as a bare slug next to "2/2 setores".
         if c["with_soundness"] >= _PRUDENTIAL_MIN and s in by_slug],
        key=lambda r: (r["coverage_pct"] if r["coverage_pct"] is not None else 999))

    def agg(slug):
        if slug == ALL:
            tot = sum(c["tracked"] for c in solv_cov.values())
            hav = sum(c["with_soundness"] for c in solv_cov.values())
            return {"n_covered": sum(1 for p in portfolio if p["covered"]),
                    "n_coverage_gap": sum(1 for p in portfolio if p["coverage_gap"]),
                    "n_reviews": len(disc_rows),
                    "n_gaps": sum(1 for g in blind_rows if g["status"] == "open"),
                    "maturity": round(sum(p["maturity"] for p in portfolio) / len(portfolio)) if portfolio else 0,
                    "provenance_score": _provenance_score(_provenance_mix(all_attrs)),
                    "soundness_coverage_pct": round(100 * hav / tot) if tot else None,
                    # #139: client-safe reduction of raw source_runs (no source names/errors —
                    # those stay operator-only, see scope_feed_to_modules). Portfolio-wide only,
                    # source health isn't a per-sector concept.
                    "coverage_confidence": feed.get("coverage_confidence") or {}}
        p = by_slug.get(slug) or {}
        return {"n_covered": 1 if p.get("covered") else 0,
                "n_coverage_gap": 1 if p.get("coverage_gap") else 0,
                "n_reviews": p.get("discovery", 0),
                "n_gaps": sum(1 for g in blind_rows if g["status"] == "open"),
                "maturity": p.get("maturity", 0), "provenance_score": p.get("provenance_score", 0),
                "narratives": p.get("narratives", 0), "tracked": p.get("tracked", 0),
                "freshness_days": p.get("freshness_days"), "concentration": p.get("concentration"),
                "soundness_coverage_pct": _cov_pct(slug)}

    recs = []
    # weakest covered sector by maturity → deepen coverage
    weak = sorted([p for p in portfolio if p["covered"]], key=lambda p: p["maturity"])[:1]
    if weak:
        w = weak[0]
        recs.append(_rec("30d", f"Aprofundar cobertura em {w['label']} (maturidade {num(w['maturity'], 0)})",
                         "propose_vertical", officer="cpo", industries=[w["slug"]]))
    # thinnest Product field across the base → an ingestion requirement
    thin = sorted(field_completeness.items(), key=lambda kv: kv[1])[:1]
    if thin:
        f, pctv = thin[0]
        recs.append(_rec("estrategico", f"Fechar lacuna de metadado '{f}' (só {pct(pctv, 0)} da base)",
                         "propose_vertical", officer="cpo"))
    open_gaps = [g for g in blind_rows if g["status"] == "open"]
    if open_gaps:
        recs.append(_rec("imediato", f"Triagem de ponto cego: {open_gaps[0]['question']}",
                         "resolve_review", officer="cpo"))
    # Pilar 3 tone coverage is the UNCONFOUNDED instrumentation gap: among institutions that DO carry
    # Basileia (prudential), how many have their real risk-report (Pilar 3) ingested for tone. Unlike
    # a Basileia-coverage %, this can't be inflated by non-prudential entities (funds/betting/pure
    # insurers have no Basileia and aren't in the denominator) — so it's the honest Product ask.
    n_prudential = sum(r["with_soundness"] for r in soundness_coverage)
    n_pilar3 = sum(r["with_pilar3"] for r in soundness_coverage)
    if n_prudential and n_pilar3 < n_prudential:
        recs.append(_rec("30d",
                         f"Ampliar cobertura de tom Pilar 3 — só {n_pilar3}/{n_prudential} instituições "
                         f"prudenciais com relatório de risco ingerido",
                         "propose_vertical", officer="cpo"))

    return {"by_industry": _by_industry(ctx["sectors"], agg), "panels": {
        "portfolio": portfolio,
        "coverage_map": coverage_map,
        "top_entities": top_entities,
        "blind_spots": blind_rows[:30],
        "discovery": disc_rows[:40],
        "field_completeness": field_completeness,
        # SURF-4: growth/portfolio frameworks (Ansoff vectors + BCG quadrant) routed to the CPO.
        "totals": (tot := {}),  # #218
        "ansoff": _fair_totals(_framework_rows(feed, "ansoff"), ctx["sectors"], 20, tot, "ansoff"),
        "bcg": _fair_totals(_framework_rows(feed, "bcg"), ctx["sectors"], 20, tot, "bcg"),
        # SURF-5: product-move feed — launches/offers (ofertas/produto lens) for the CPO.
        "product_moves": [_headline(c) for c in _fair_totals(sorted(
            (c for c in ctx["cards"] if set(c.get("lenses") or []) & {"ofertas", "produto"}),
            key=lambda c: str(c.get("date") or ""), reverse=True), ctx["sectors"], 24, tot, "product_moves")],
        # #159: CPO Product Radar — App Store baseline alerts + dated product changes (YouTube).
        "product_radar": _product_radar(feed),
        "soundness_coverage": soundness_coverage,               # ADR 022 (CPO instrumentation angle)
        "source_health": feed.get("source_health") or [],       # R5 (lens-freshness proxy)
        "source_runs": feed.get("source_runs") or [],            # #76 (real per-ingester reliability, operator-only)
        "coverage_confidence": feed.get("coverage_confidence") or {},  # #139 (client-safe reduction)
        "market_structure": feed.get("market_structure") or {},  # R3 (CVM revenue, listed issuers)
        "ifdata_market": _ifdata_market_labeled(feed),           # #75 (IF.data system-wide asset base)
        "pricing": feed.get("pricing") or {},                    # R4
        "reg_coverage": {"summary": rc.get("summary") or {},
                         "entity_covered": rc.get("entity_covered") or [],
                         "signal_only": rc.get("signal_only") or [], "gap": rc.get("gap") or []},
        "recommendations": recs,
    }}


# --- Executive Flow (§D) — incident → Trajectory → officer → briefing -----------------
import hashlib


# #424: a draft keyed by a company rather than by a dated event comes back; a decision closes it
# for this many days (decision_log.closing_days reads the number off the id).
_RECURRING_DAYS = {"avanco_competitivo": 30}
_REC_DAYS = {"imediato": 30, "30d": 30, "90d": 90, "estrategico": 90}


def _tid(kind: str, key: str) -> str:
    """Stable Trajectory id (a decision's context_id links back to it across builds)."""
    days = _RECURRING_DAYS.get(kind)
    return (f"traj-{days}d-" if days else "traj-") + hashlib.sha1(f"{kind}:{key}".encode()).hexdigest()[:12]


def _rec_context(r: dict[str, Any]) -> str:
    """#424: the id a decision on this recommendation is filed under. The figures in the text are
    left out: "momentum +20,7" and "+18,2" tomorrow are the same advice."""
    text = re.sub(r"[\d.,+\-%]+", "", str(r.get("text") or ""))
    basis = [r.get("officer"), r.get("action"), r.get("entity"), r.get("evidence_id"),
             " ".join(text.split()).lower()]
    digest = hashlib.sha1("|".join(str(x or "") for x in basis).encode()).hexdigest()[:12]
    return f"rec-{_REC_DAYS.get(r.get('horizon'), 30)}d-{digest}"


def _mark_decided(item: dict[str, Any], by_ctx: dict[str, dict[str, Any]]) -> bool:
    d = by_ctx.get(item.get("context_id") or item.get("id"))
    item["decided"] = bool(d)
    item["verdict"] = d.get("verdict") if d else None
    item["decision_id"] = d.get("decision_id") if d else None
    return bool(d)


def _traj(kind, title, officer, severity, briefing, *, industries=None, evidence_ids=None,
          action=None, action_ref=None, handoff=None, key="") -> dict[str, Any]:
    return {"id": _tid(kind, key or title), "trigger": kind, "title": title, "officer": officer,
            "severity": severity, "briefing": briefing, "industries": industries or [],
            "evidence_ids": [e for e in (evidence_ids or []) if e], "action": action,
            "action_ref": action_ref, "handoff": handoff}


_SEV_RANK = {"crit": 0, "high": 1, "med": 2}


def build_flow(feed: dict[str, Any], ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """The Executive Flow: detect qualifying events → open a durable Trajectory (stable id) →
    route to the owning officer (the correlation engine) → a deterministic, cited briefing +
    the recommended catalog action. Grounded only — briefings restate the trigger's own fields,
    never invented facts. High-blast reg changes hand off CRO→CCO (compliance impact)."""
    labels, reg_cards = ctx["labels"], ctx["reg_cards"]
    out: list[dict[str, Any]] = []

    # Regulatory change with material blast-radius → CRO (hand off to CCO when market-wide).
    for c in sorted(reg_cards, key=lambda c: (c.get("change_record") or {}).get("blast_radius", {}).get("score", 0),
                    reverse=True):
        cr = c.get("change_record") or {}
        band = (cr.get("blast_radius") or {}).get("band")
        if band not in ("market", "broad", "sector"):
            continue
        sev = "crit" if band == "market" else "high"
        n_ind = len(c.get("affected_industries") or [])
        brief = (cr.get("impact") or f"Alcance {band}: afeta {pt_count(n_ind, 'setor', 'setores')}; "
                 f"dificuldade {(cr.get('difficulty') or {}).get('band') or 'n/d'}.")
        out.append(_traj("mudanca_regulatoria", f"Mudança regulatória — {c.get('domain') or 'regulação'}",
                         "cro", sev, brief, industries=c.get("affected_industries") or [],
                         evidence_ids=[c.get("id")], action="Avaliar e roteirizar a mudança",
                         action_ref="open_watch", key=c.get("id") or "",
                         handoff=("cco" if band == "market" else None)))
        if len(out) >= 4:
            break

    # #177: an industry-level regulatory event (critical/high) → CRO; a critical one (a sector
    # shut down / banned) also hands off to CCO. Briefing restates the event's own fields.
    seen_acts: dict[str, dict[str, Any]] = {}
    for ev in [e for e in _sector_events(feed) if e.get("severity") in ("critical", "high")
               and not _single_institution_act(e)]:
        # #408: one act clustered in two industries is one draft, with both industries.
        act = str(ev.get("id") or "").split(":", 2)[-1]
        if act and act in seen_acts:
            seen_acts[act]["industries"].append(ev.get("industry"))
            seen_acts[act]["evidence_ids"].append(ev.get("id"))
            continue
        if len(seen_acts) >= 3:
            break
        n_src = len(ev.get("sources") or [])
        brief = (f"{ev.get('summary') or ev.get('title') or ''} · "
                 f"{pt_count(ev.get('n_affected'), 'entidade acompanhada no setor', 'entidades acompanhadas no setor')} · "
                 f"{pt_count(n_src, 'fonte', 'fontes')} "
                 f"({_SECTOR_CONF_PT.get(ev.get('confidence'), ev.get('confidence') or '—')}).")
        out.append(_traj("evento_setorial",
                         f"Evento setorial — {ev.get('change_label') or 'mudança regulatória'} "
                         f"({_INDUSTRY_PT.get(ev.get('industry'), ev.get('industry'))})",
                         "cro", "crit" if ev.get("severity") == "critical" else "high", brief,
                         industries=[ev.get("industry")], evidence_ids=[ev.get("id")],
                         action="Avaliar exposição do setor e roteirizar resposta", action_ref="open_watch",
                         key=ev.get("id") or "", handoff="cco" if ev.get("severity") == "critical" else None))
        if act:
            seen_acts[act] = out[-1]

    # #408: one institution = one draft. A resolution act (enforcement lane) for an entity that
    # already has a distress draft folds its evidence into that draft; repeated acts for the same
    # institution fold into the first.
    by_subject: dict[str, dict[str, Any]] = {}

    # Confirmed insolvency on the roster → Risco (hand-off to Compliance for the flag).
    for d in _trusted_distress(feed):
        e = d.get("entity")
        if e and e in by_subject:
            by_subject[e]["evidence_ids"] += [x for x in (d.get("evidence") or [])[:2] if x]
            continue
        out.append(_traj("distress", f"Sinal de insolvência — {labels.get(e, e)}", "risk", "crit",
                         f"Processo de {d.get('label') or 'insolvência'} (confirmado).",
                         industries=_industries_of(feed, e), evidence_ids=(d.get("evidence") or [])[:2],
                         action="Sinalizar para revisão de compliance", action_ref="flag_entity", key=e or "",
                         handoff="cco"))
        if e:
            by_subject[e] = out[-1]

    # #193: an OFFICIAL critical enforcement act → Risco for a resolution regime (liquidação /
    # intervenção / RAET / cassação), Compliance otherwise; Compliance gets the hand-off either way.
    for a in [x for x in _enforcement(feed)
              if x.get("severity") == "critical" and x.get("confidence") == "official"][:3]:
        who = labels.get(a.get("entity")) if a.get("entity") else (a.get("target") or "instituição")
        subj = a.get("entity") or (a.get("target") or "").strip().lower()
        if subj and subj in by_subject:
            by_subject[subj]["evidence_ids"].append(a.get("id"))
            continue
        brief = (f"{a.get('title') or ''} · {a.get('authority')} · "
                 f"{pt_count(len(a.get('sources') or []), 'fonte oficial', 'fontes oficiais')}, {a.get('date')}.")
        out.append(_traj("enforcement", f"Medida de supervisão — {a.get('kind_label')} ({who})",
                         "risk" if a.get("kind") in RESOLUTION_KINDS else "cco", "crit", brief,
                         industries=list(a.get("industries") or []), evidence_ids=[a.get("id")],
                         action="Avaliar exposição de contraparte",
                         action_ref="flag_entity" if a.get("entity") else "open_watch",
                         key=a.get("id") or "",
                         handoff="cco" if a.get("kind") in RESOLUTION_KINDS else None))
        if subj:
            by_subject[subj] = out[-1]

    # High-severity integrity finding → CCO.
    for f in [x for x in ((feed.get("integrity") or {}).get("findings") or []) if x.get("severity") == "high"][:3]:
        # the audit's own summary is an operator note (English, internal ids) — the CCO brief
        # names the anomaly in Portuguese and the entity by its label.
        kind_pt = _INTEGRITY_KIND_PT.get(f.get("kind"), "inconsistência de cadastro")
        eid = f.get("entity_id")
        out.append(_traj("integridade", f"Achado de integridade — {kind_pt}", "cco", "high",
                         f"Inconsistência de cadastro ({kind_pt})"
                         + (f" em {labels.get(eid, eid)}" if eid else "")
                         + " — revisão de curadoria recomendada.",
                         industries=_industries_of(feed, f.get("entity_id")),
                         evidence_ids=[f.get("card_id")], action="Rodar auditoria de integridade",
                         action_ref="run_integrity_audit", key=f.get("id") or ""))

    # Competitor gaining the most momentum → CSO.
    momentum = _momentum(ctx["cards"], ctx["dates"], labels)
    for m in [x for x in momentum if x["momentum"] >= 15][:3]:
        out.append(_traj("avanco_competitivo", f"Avanço competitivo — {m['label']}", "cso",
                         "high" if m["momentum"] >= 25 else "med",
                         f"Momentum {signed(m['momentum'])} na janela (ameaça {num(m['prior'])} → {num(m['recent'])}).",
                         industries=m["industries"], action="Formular tese competitiva",
                         action_ref="curate_belief", key=m["entity"]))

    # Recurring blind spot (unanswered demand) → CPO.
    for g in sorted([x for x in (feed.get("coverage_gaps") or []) if x.get("status") == "open"],
                    key=lambda g: -(g.get("count") or 0))[:2]:
        out.append(_traj("ponto_cego", f"Ponto cego recorrente — {_clip(g.get('question'), 60)}", "cpo",
                         "med", f"Pergunta sem resposta {g.get('count') or 0}× · {(g.get('triage') or {}).get('class') or 'lacuna'}.",
                         action="Triar lacuna de cobertura", action_ref="resolve_review", key=g.get("id") or ""))

    out.sort(key=lambda t: _SEV_RANK.get(t["severity"], 9))
    return out[:14]


# --- Reference / playbooks (§H) — curated baseline per officer, labelled *referência* -
REFERENCE: dict[str, Any] = {
    "cso": {"title": "Playbook estratégico", "sections": [
        {"h": "Frameworks de estratégia (8)", "items": [
            "SWOT — forças, fraquezas, oportunidades, ameaças",
            "TOWS — cruzamento SO / ST / WO / WT", "Cinco Forças de Porter", "PESTLE",
            "Ansoff — matriz produto × mercado", "BCG — crescimento × participação",
            "Quatro Cantos (Four Corners)", "McKinsey 7S"]},
        {"h": "Eixos de posição", "items": [
            "Ameaça (0–100) × Expansão — o mapa de posição competitiva",
            "Momentum na janela (média recente − anterior)", "Grupos econômicos (controle comum)"]}]},
    "cro": {"title": "Referência regulatória", "sections": [
        {"h": "Ciclo do ato normativo", "items": [
            "Consulta pública → norma → fiscalização", "Alcance (setores afetados) × dificuldade",
            "Prazos de vigência e de adequação"]},
        {"h": "Reguladores e instrumentos (BR-FS)", "items": [
            "CVM — Resolução / Instrução / Deliberação",
            "BCB / CMN — Resolução BCB/CMN, Circular, Instrução Normativa",
            "SUSEP / CNSP — Circular / Resolução", "PREVIC — previdência complementar fechada"]}]},
    "risk": {"title": "Referência de risco", "sections": [
        {"h": "Solidez prudencial", "items": [
            "Capital — Índice de Basileia, CET1 (IF.data / Pilar 3)", "Liquidez — LCR (Pilar 3)",
            "Qualidade de crédito — PDD trimestral (IF.data), inadimplência 15+ dias", "Fragilidade composta (capital·NPL·PDD·ROE·alavancagem)"]},
        {"h": "Regimes e insolvência", "items": [
            "Regimes de resolução do BCB — liquidação extrajudicial, intervenção, RAET, cassação",
            "Recuperação judicial / falência (confirmadas)", "Contrapartes em distress (correspondentes)"]},
        {"h": "Risco operacional", "items": ["Incidentes com dados de chaves Pix (registro do BCB)"]}]},
    "cco": {"title": "Playbook de compliance", "sections": [
        {"h": "Taxonomia de conduta", "items": [
            "Sanções por conduta — BCB (PAS), CVM, SPA/MF, Procon", "Sanções — CEIS / CNEP",
            "Listas internacionais — ONU (vinculante, Lei 13.810/2019), OFAC, UE, Reino Unido",
            # Reclame Aqui is BUILT but parked (ONCA_RECLAME_AQUI default-off, no authorized
            # feed — see docs/CONTEXT.md "Deferred"), so naming it here promised a source the
            # panel has never been fed. BCB is the only reputation store actually loaded.
            "Antitruste — CADE", "Reputação-como-risco — ranking de reclamações do BCB",
            "Integridade do registro (anomalias / atribuição)"]},
        {"h": "Modelo de governança", "items": [
            "Proveniência por campo (inferido < enrich < descoberta < estruturado < curado < fixture)",
            "Precedência de escrita — automação não rebaixa o curado",
            "Auditoria contínua + rollback sobre o journal"]},
        {"h": "Guardrails", "items": [
            "LGPD — pessoas só como figuras públicas em papel público",
            "Difamação — não atribuir insolvência à contraparte citada numa notícia",
            "Papel na notícia — observadores (B3 / Serasa / reguladores) não são sujeitos"]}]},
    "cpo": {"title": "Referência de produto & cobertura", "sections": [
        {"h": "Cobertura", "items": [
            "Mapa CVM / BCB — segmentos regulados (roster / sinal / lacuna)",
            "Radar de proveniência por tier (oficial / estruturada / cadastral / identificada)",
            "Pontos cegos — perguntas sem resposta (loop de cobertura)"]},
        {"h": "Descoberta & fontes", "items": [
            "Propostas de descoberta (com revisão humana)", "Registro de fontes por vertical",
            "JTBD — quais tarefas do comprador a base atende"]},
        {"h": "Radar de produto", "items": [
            "Avaliações da App Store vs a própria linha de base (≥10/dia e z ≥3)",
            "Mudanças datadas em vídeos oficiais e de criadores (tutorial perene não conta)"]}]},
}


def build_reference() -> dict[str, Any]:
    return REFERENCE


# --- top level ------------------------------------------------------------------------
def build_executive(feed: dict[str, Any], *, decisions: list[dict[str, Any]] | None = None,
                    engagement: list[dict[str, Any]] | None = None,
                    tdr_baseline_hours: float | None = None,
                    outcome_review_days: int = 7) -> dict[str, Any]:
    """`feed.executive` — the four enriched officer blocks + shared sectors + the Executive Flow
    (§D trajectories) + the Decision-Trust metrics (§E, from `decisions`) + the Executive
    Engagement rollup (§E, from `engagement`)."""
    cards = _cards(feed)
    dates = list(feed.get("dates") or [])
    recent, prior = _recent_window(dates)
    sectors = [{"slug": o.get("slug"), "label": _INDUSTRY_PT.get(o.get("slug")) or o.get("display_name") or o.get("label") or o.get("slug")}  # #411
               for o in (feed.get("industry_options") or []) if o.get("slug")]
    labels = _labels(feed)
    ctx = {"cards": cards, "dates": dates, "recent": recent, "prior": prior, "labels": labels,
           "sectors": sectors, "reg_cards": [c for c in cards if c.get("kind") in _REG_KINDS]}
    engagement_roll = {}
    metrics = {}
    try:
        from src.synth import decision_metrics, engagement_log
        engagement_roll = engagement_log.aggregate(engagement or [], labels=labels)
        metrics = decision_metrics.compute_metrics(decisions or [], engagement=engagement_roll,
                                                   tdr_baseline_hours=tdr_baseline_hours,
                                                   outcome_review_days=outcome_review_days)
    except Exception as exc:  # pragma: no cover - metrics best-effort
        print(f"Warning: decision metrics skipped: {exc}")
    # DEC-3: auto-draft — each Executive-Flow trajectory is a pre-filled decision draft. Annotate
    # it with whether a decision already exists (context_id == trajectory.id) so the officer sees
    # an explicit pending worklist (undecided) vs the resolved ones, lifting capture.
    flow = build_flow(feed, ctx)
    from src.synth.decision_log import is_closing
    _by_ctx: dict[str, dict[str, Any]] = {}
    for d in sorted(decisions or [], key=lambda d: str(d.get("created_at") or "")):
        if d.get("context_id") and is_closing(d):
            _by_ctx[d["context_id"]] = d   # the newest one that still closes the item
    n_drafts = sum(not _mark_decided(t, _by_ctx) for t in flow)
    if isinstance(metrics, dict):
        metrics["n_drafts"] = n_drafts
    out = {
        "officers": list(OFFICERS),
        "generated_at": feed.get("generated_at"),
        "as_of": feed.get("as_of"),
        "sectors": sectors,
        "flow": flow,
        "metrics": metrics,
        "engagement": engagement_roll,
        "reference": REFERENCE,
        # SURF-8: cross-officer quiet-alert — expected-but-absent signals (silence axis), inference.
        "silence": sorted((feed.get("silence") or []),
                          key=lambda s: (s.get("silence_tier") or 0, s.get("score") or 0), reverse=True)[:20],
        "cso": build_cso(feed, ctx),
        "cro": build_cro(feed, ctx),
        "risk": build_risk(feed, ctx),
        "cco": build_cco(feed, ctx),
        "cpo": build_cpo(feed, ctx),
    }
    _plain_titles(out)
    # #424: recommendations and weekly priorities keep their decided state too, not only the flow.
    for off in ("cso", "cro", "risk", "cco", "cpo"):
        for r in ((out[off] or {}).get("panels") or {}).get("recommendations") or []:
            r["context_id"] = _rec_context(r)
            _mark_decided(r, _by_ctx)
    for w in (((out["cso"] or {}).get("weekly") or {}).get("by_industry") or {}).values():
        for p in w.get("top_priorities") or []:
            p["context_id"] = f"weekly:{p.get('id') or (p.get('decision') or {}).get('entity')}"
            _mark_decided(p, _by_ctx)
    return out


_PLAIN_KEYS = ("title", "summary", "headline", "detail", "text")


def _plain_titles(o: Any) -> None:
    """Panel rows are plain text cut from narratives; drop the inline URLs (and the "conforme
    divulgado em" that pointed at them) — each row keeps its links in url/sources."""
    from src.synth.citations import plain_text

    if isinstance(o, dict):
        for k, v in o.items():
            if k in _PLAIN_KEYS and isinstance(v, str) and "http" in v:
                o[k] = plain_text(v)
            else:
                _plain_titles(v)
    elif isinstance(o, list):
        for v in o:
            _plain_titles(v)
