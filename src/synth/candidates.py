"""Extract fusion candidates from an ingest digest (Stage B quality bar).

Uses both delta `items` (is_new) and `context` samples so real digests still
yield product narratives after state seeding empties the delta lists.

Quality gates (env-overridable via kwargs from the handler):
  - Prefer multi-lens entity clusters (≥ min_lenses, default 2)
  - Single-lens only if is_new and lens is high-value
  - Drop market-only / weak context noise
  - Optional PL floor on fund AUM context
  - Attach digest as_of dates onto candidates
"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Any
from uuid import uuid4

from src.ingest import registry as _reg  # ADR 019 — source/lens registry (single source of truth)
from src.synth.entities import canonical_ids, resolve_entities, signal_blob, tokens_for_match

# Lens priority when ranking multi-signal entity clusters.
# ADR 019 Phase 1: lens policy is now declared once per lens in the source registry
# (src/ingest/registry.py) and DERIVED here, instead of four hand-maintained frozensets
# that a new source had to remember to join (the #50-class "forgot a set" bug). Semantics
# are unchanged — the registry reproduces the previous literals exactly.
#
#  - LENS_WEIGHT: strategic weight per lens.
#  - HIGH_VALUE_SOLO_LENSES: a lone NEW signal on the lens can surface/alert on its own.
#    News is intentionally excluded (low-weight "color" — needs corroboration).
#  - BACKDROP_LENSES: market is backdrop only, never a solo seed.
#  - STRUCTURED_SUBJECT_LENSES (issue #50): per-subject lenses (a specific institution's own
#    filing/movement) may fuse into a cluster only when they SHARE the seed's tracked entity,
#    never as topical color for an unrelated seed. Only systemic lenses (regulatory/dou/
#    market/news) fuse entity-less. This stops other entities' signals accreting onto a seed.
LENS_WEIGHT = _reg.lens_weight()
HIGH_VALUE_SOLO_LENSES = _reg.solo_lenses()
BACKDROP_LENSES = _reg.backdrop_lenses()
STRUCTURED_SUBJECT_LENSES = _reg.structured_subject_lenses()

# Corroboration floor for a news-only (single-lens) cluster: how many DISTINCT
# outlets must independently carry the genuinely-new story before it surfaces on
# news alone. Lowered 3→2 (issue #9) to lift volume for privately-held firms
# (advisory/PE, data vendors) that have no official-filing 2nd lens — 2 outlets
# still filters lone single-outlet promos, and min_score + the cited-source drop
# still guard noise. Tunable without a deploy via ONCA_SYNTH_NEWS_MIN_PUBLISHERS.
DEFAULT_NEWS_MIN_PUBLISHERS = int(os.environ.get("ONCA_SYNTH_NEWS_MIN_PUBLISHERS", "2"))


# #275: soft fusion of an ENTITY-LESS seed used to admit any signal sharing ONE 4+-letter token —
# "PARA", "BRASIL", "CENTRAL" — so routine BCB communiqués (board appointments, TBF/TR rates)
# swallowed unrelated news (Andrew Bailey, Betano, a BYD car) and surfaced as alerts. Without a
# shared entity or a Pix domain link, a signal now needs TWO distinctive shared words.
SOFT_GENERIC_TOKENS = frozenset({
    "PARA", "PELO", "PELA", "PELOS", "PELAS", "COMO", "MAIS", "SOBRE", "ENTRE", "APÓS", "APOS",
    "ESTA", "ESTE", "ESSA", "ESSE", "ISSO", "SEUS", "SUAS", "QUAL", "QUAIS", "QUANDO", "ONDE",
    "AINDA", "TAMBÉM", "TAMBEM", "DESDE", "CONTRA", "SERÁ", "SERA", "PODE", "PODEM", "DEVE",
    "DEVEM", "ANOS", "HOJE", "NOVO", "NOVA", "NOVOS", "NOVAS", "TODOS", "TODAS", "SEGUNDO",
    "CONFORME", "PARTIR", "BRASIL", "BRASILEIRO", "BRASILEIRA", "BRASILEIROS", "BRASILEIRAS",
    "CENTRAL", "NACIONAL", "FEDERAL", "GOVERNO", "MERCADO", "EMPRESA", "EMPRESAS", "SETOR",
    "FINANCEIRO", "FINANCEIRA", "FINANCEIROS", "FINANCEIRAS", "INSTITUIÇÃO", "INSTITUIÇÕES",
    "INSTITUICAO", "INSTITUICOES", "SISTEMA", "BANCOS", "DIVULGA", "DIVULGOU", "COMUNICADO",
    "COMUNICADOS", "MILHÕES", "BILHÕES", "MILHOES", "BILHOES", "REAIS", "SOCIEDADES",
})
# Normative acts change a rule even when unscoped ("low"): they stay as a solo card. A low
# Comunicado / Ato is a routine notice (rates, appointments, compromissadas) — no card.
NORMATIVE_DOC_TYPES = ("resolu", "instru", "circular", "carta circular", "portaria")


def _is_routine_act(sig: dict[str, Any]) -> bool:
    return str(sig.get("severity") or "").lower() == "low"


def _is_normative(sig: dict[str, Any]) -> bool:
    return str(sig.get("doc_type") or "").strip().lower().startswith(NORMATIVE_DOC_TYPES)


def _entities_of(item: dict[str, Any]) -> list[str]:
    """Entities for a signal, honoring a pre-resolved ``_entities`` binding.

    Structured sources that carry an authoritative id (e.g. FIAGRO moves resolved
    by CNPJ in ingest) stamp ``_entities`` so clustering uses that exact entity and
    bypasses the free-text alias matcher — which over-resolves funds via their
    shared administrator name. Everything else falls back to resolve_entities().
    """
    pre = item.get("_entities")
    if pre is not None:
        # #377: an ingest-stamped CNPJ binding may name a merged twin — cluster on the survivor
        return canonical_ids(pre)
    # Memoize on the (transient) signal dict: resolve_entities scans the whole
    # registry, and clustering + O(n²) _soft_related re-resolve the same signals
    # many times per run. Caching per signal turns that into one resolve per
    # signal — the difference between a fast synth and a 5-min Lambda timeout as
    # the registry grows. Structured sources pre-stamp _entities (CNPJ-anchored).
    ents = resolve_entities(item)
    item["_entities"] = ents
    return ents


def extract_candidates(
    digest: dict[str, Any],
    max_candidates: int = 10,
    *,
    min_lenses: int | None = None,
    min_pl: float | None = None,
    min_score: float | None = None,
    require_change: bool | None = None,
    min_news_publishers: int | None = None,
) -> list[dict[str, Any]]:
    """Build correlation candidates from digest sections + context.

    With ``require_change`` (default on), only candidates carrying a genuine
    delta (``is_new`` — set on new documents and threshold-exceeding numeric
    moves) are emitted. This is the "report change, not presence" rule: without
    it, a multi-lens entity built purely from steady-state context surfaces a
    near-duplicate narrative every day, polluting the feed.
    """
    min_lenses = (
        min_lenses
        if min_lenses is not None
        else int(os.environ.get("ONCA_SYNTH_MIN_LENSES", "2"))
    )
    require_change = (
        require_change
        if require_change is not None
        else os.environ.get("ONCA_SYNTH_CHANGE_ONLY", "true").lower()
        in ("1", "true", "yes")
    )
    min_pl = (
        min_pl
        if min_pl is not None
        else float(os.environ.get("ONCA_SYNTH_MIN_FUND_PL", "100000000"))  # R$100M
    )
    min_score = (
        min_score
        if min_score is not None
        else float(os.environ.get("ONCA_SYNTH_MIN_SCORE", "0.40"))
    )
    # A news-only entity cluster surfaces when this many DISTINCT publishers
    # independently report it in the run — the line between a lone promo headline
    # (noise, stays out) and a materially-covered event (e.g. an earnings result).
    # Essential for privately-held entities (C6, PicPay) whose only channel is the
    # press — they have no B3 Fato Relevante to corroborate against.
    min_news_publishers = (
        min_news_publishers
        if min_news_publishers is not None
        else DEFAULT_NEWS_MIN_PUBLISHERS
    )

    as_of = _digest_as_of(digest)
    signals = _collect_signals(digest, min_pl=min_pl)
    if not signals:
        return []

    # 1) Entity clusters (multi-lens fusion) — primary product unit
    clusters = _cluster_by_entity(
        signals, min_lenses=min_lenses, min_news_publishers=min_news_publishers
    )
    candidates: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    for entity_id, members in clusters.items():
        if len(candidates) >= max_candidates * 2:  # gather then gate/sort
            break
        cand = _candidate_from_cluster(entity_id, members, as_of=as_of)
        for s in cand["sources"]:
            if s.get("id"):
                used_ids.add(str(s["id"]))
        candidates.append(cand)

    # 2) Regulatory seeds not already clustered (topic fusion)
    for reg in signals:
        if len(candidates) >= max_candidates * 2:
            break
        if reg.get("_lens") != "regulatory":
            continue
        rid = str(reg.get("id") or "")
        if rid and rid in used_ids:
            continue
        # #275: a routine (low-severity) act is never fused and never an alert; only a normative
        # one (a rule change) keeps a solo card — a routine Comunicado yields none.
        routine = _is_routine_act(reg)
        # an act about the regulator's own administration (staff health plan, internal rules)
        # binds no supervised institution: no card, even though it is a Resolução
        if routine and (not _is_normative(reg) or reg.get("internal_admin")):
            if rid:
                used_ids.add(rid)
            continue
        related = [] if routine else _soft_related(reg, signals, used_ids, limit=4)
        for r in related:
            if r.get("id"):
                used_ids.add(str(r["id"]))
        if rid:
            used_ids.add(rid)
        sources = [reg, *related]
        threat, factors = _score_threat(sources)
        candidates.append(
            {
                "id": f"cand-{_short_id(rid or uuid4().hex)}",
                "kind": "regulatory_fusion" if related else "regulatory",
                "seed": reg,
                "related": related,
                "sources": sources,
                "entities": _entities_of(reg),
                "lenses": _lenses(sources),
                "threat_score": threat,
                "threat_factors": factors,
                "is_alert": not routine and bool(reg.get("is_new") or any(r.get("is_new") for r in related)),
                **({"routine": True} if routine else {}),
                "as_of": as_of,
                "data_as_of": _sources_as_of(sources, as_of),
            }
        )

    # 3) High-value NEW competitor alerts only (no weak context solo seeds)
    for sig in sorted(signals, key=_signal_rank, reverse=True):
        if len(candidates) >= max_candidates * 2:
            break
        sid = str(sig.get("id") or "")
        if sid and sid in used_ids:
            continue
        if not sig.get("is_new"):
            continue
        if sig.get("_lens") in BACKDROP_LENSES:
            continue
        if sid:
            used_ids.add(sid)
        related = _soft_related(sig, signals, used_ids, limit=3)
        for r in related:
            if r.get("id"):
                used_ids.add(str(r["id"]))
        sources = [sig, *related]
        threat, factors = _score_threat(sources)
        seed_ents = _entities_of(sig)
        candidates.append(
            {
                "id": f"cand-{_short_id(sid or uuid4().hex)}",
                "kind": f"competitor:{sig.get('_lens') or 'signal'}",
                "seed": sig,
                "related": related,
                "sources": sources,
                # Attribute a single-entity alert to its subject so it "hits" that
                # entity (filter/strips) instead of the generic "Sinal de concorrente";
                # a genuinely multi-entity or entity-less seed stays unattributed.
                "entity": _card_entity(seed_ents, sources),
                "entities": seed_ents,
                "lenses": _lenses(sources),
                "threat_score": threat,
                "threat_factors": factors,
                "is_alert": True,
                "as_of": as_of,
                "data_as_of": _sources_as_of(sources, as_of),
            }
        )

    # Quality gate (+ emit-on-change: drop steady-state restatements)
    candidates = [
        c
        for c in candidates
        if _passes_quality_gate(
            c,
            min_lenses=min_lenses,
            min_score=min_score,
            min_news_publishers=min_news_publishers,
        )
        and (not require_change or _has_change(c))
    ]

    candidates.sort(
        key=lambda c: (
            # #434: a card about an industry we don't offer yet only fills a slot nobody else needs
            0 if not c.get("entities") and _reg.spare_slot_only(c.get("seed") or {}) else 1,
            1 if c.get("is_alert") else 0,
            len(c.get("lenses") or []),
            c.get("threat_score") or 0,
        ),
        reverse=True,
    )
    return candidates[:max_candidates]


def _card_entity(seed_ents: list[str], sources: list[dict[str, Any]]) -> str | None:
    """The one company a solo card is about: the seed's only company, or the only one that EVERY
    headline names (#431: a leak told by four outlets, one of which also names a rival)."""
    if len(seed_ents) == 1:
        return seed_ents[0]
    if len(sources) < 2 or not seed_ents:
        return None
    common = set(seed_ents).intersection(*(_entities_of(s) for s in sources))
    return common.pop() if len(common) == 1 else None


def _has_change(cand: dict[str, Any]) -> bool:
    """True if any source is a genuine delta (new doc or threshold move)."""
    return any(s.get("is_new") for s in (cand.get("sources") or []))


def _distinct_news_publishers(sources: list[dict[str, Any]]) -> int:
    """Count distinct publishers among the NEW news sources — the corroboration
    measure. Multiple independent outlets on one entity/event = material, not a
    single reposted promo."""
    pubs = {
        str(s.get("publisher") or "").strip().lower()
        for s in sources
        if s.get("_lens") == "news" and s.get("is_new")
    }
    pubs.discard("")
    pubs.discard("imprensa")  # the generic fallback label is not a distinct outlet
    return len(pubs)


def _passes_quality_gate(
    cand: dict[str, Any],
    *,
    min_lenses: int,
    min_score: float,
    min_news_publishers: int = DEFAULT_NEWS_MIN_PUBLISHERS,
) -> bool:
    lenses = [x for x in (cand.get("lenses") or []) if x not in BACKDROP_LENSES]
    # Counting backdrop separately: multi-lens can include market as 3rd
    all_lenses = cand.get("lenses") or []
    n_core = len(lenses)
    n_all = len(all_lenses)
    score = float(cand.get("threat_score") or 0)
    is_alert = bool(cand.get("is_alert"))
    seed_lens = (cand.get("seed") or {}).get("_lens")

    # Always drop pure market-only
    if n_all == 1 and seed_lens in BACKDROP_LENSES:
        return False
    if n_core == 0 and n_all <= 1:
        return False

    # Corroborated news: a news-only cluster surfaces when enough distinct
    # outlets independently report it (material event, not a lone promo). The
    # only path for privately-held entities with no official-filing channel.
    # Purely additive — it admits corroborated news, but falls through (never
    # rejects) so an operator lowering min_lenses/min_score still admits solo news.
    if (
        all_lenses
        and all(l == "news" for l in all_lenses)
        and _distinct_news_publishers(cand.get("sources") or []) >= min_news_publishers
        and score >= min_score * 0.75
    ):
        return True

    # Prefer multi-lens product unit
    if n_all >= min_lenses and score >= min_score * 0.85:
        return True
    if n_core >= min_lenses and score >= min_score * 0.85:
        return True

    # #275: a routine normative act (unscoped rule change) stays as a solo, non-alert card
    if cand.get("routine") and cand.get("kind") == "regulatory" and _is_normative(cand.get("seed") or {}):
        return True

    # Solo only for new high-value alerts
    if is_alert and n_core == 1 and seed_lens in HIGH_VALUE_SOLO_LENSES and score >= min_score:
        return True
    if is_alert and n_all >= 2 and score >= min_score * 0.9:
        return True

    return False


def _digest_as_of(digest: dict[str, Any]) -> str | None:
    """Best-effort digest timestamp for product surfaces."""
    inf = digest.get("inf_diario_moves") or {}
    if isinstance(inf, dict) and inf.get("as_of"):
        return str(inf["as_of"])[:10]
    # fall back to newest filed/event_date in any section
    dates: list[str] = []
    for key in ("sec_filings", "ofertas", "regulatory", "competitor"):
        for item in _section_pool(digest, key):
            for dk in ("filed", "event_date", "registered", "date"):
                v = item.get(dk)
                if v:
                    dates.append(str(v)[:10])
    return max(dates) if dates else None


def _sources_as_of(sources: list[dict[str, Any]], fallback: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for s in sources:
        lens = str(s.get("_lens") or "signal")
        for dk in ("filed", "event_date", "registered", "date", "anomes"):
            if s.get(dk):
                out[lens] = str(s[dk])[:10]
                break
    if fallback and "digest" not in out:
        out["digest"] = fallback
    return out


def _collect_signals(
    digest: dict[str, Any],
    *,
    min_pl: float = 0.0,
) -> list[dict[str, Any]]:
    """Flatten items + context from each section into tagged signal dicts."""
    # ADR 019 Phase 1: the (digest section → lens) mapping now comes from the source
    # registry (src/ingest/registry.py), in the same order. Adding a source is one spec
    # there, not an edit here. (E.g. `fiagro_moves` reuses the `funds` lens deliberately —
    # a material NEW PL/cotista move alerts like a fresh CVM fund-class filing.)
    sections = _reg.section_lens_pairs()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for section_key, lens in sections:
        for item in _section_pool(digest, section_key):
            if not isinstance(item, dict):
                continue
            row = dict(item)
            row["_lens"] = lens
            # Noise: funds below the AUM floor. Use absolute PL so near-zero or
            # negative-AUM shells (which yield meaningless |pct_change| > 100%,
            # e.g. a R$-34k fund reading "-104.51%") are dropped even when the
            # move is_new — otherwise they headline the feed as false threats.
            if lens == "inf_diario":
                pl = row.get("pl")
                try:
                    if pl is not None and abs(float(pl)) < min_pl:
                        continue
                except (TypeError, ValueError):
                    pass
            # Market rows lack ids — synthesize stable ones
            if not row.get("id"):
                if lens == "market":
                    inst = row.get("institution") or "unknown"
                    row["id"] = f"market:{inst}"
                    row["source"] = row.get("source") or "BCB-IFDATA"
                else:
                    row["id"] = f"{lens}:{uuid4().hex[:10]}"
            iid = str(row["id"])
            if iid in seen:
                continue
            seen.add(iid)
            out.append(row)
    return out


def _section_pool(digest: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Merge delta items with context samples (items first)."""
    section = digest.get(key)
    legacy_lists = {
        "regulatory": digest.get("new_normativos"),
        "competitor": digest.get("new_fund_filings"),
        "ofertas": digest.get("new_ofertas"),
        "sec_filings": digest.get("new_sec_filings"),
    }
    items: list[dict[str, Any]] = []
    if isinstance(section, dict):
        items.extend(list(section.get("items") or []))
        items.extend(list(section.get("context") or []))
    elif isinstance(section, list):
        items.extend(section)
    legacy = legacy_lists.get(key)
    if isinstance(legacy, list):
        items.extend(legacy)
    # Dedup by id while preserving order
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        iid = str(it.get("id") or "")
        if iid and iid in seen:
            continue
        if iid:
            seen.add(iid)
        out.append(it)
    return out


def _cluster_by_entity(
    signals: list[dict[str, Any]],
    *,
    min_lenses: int = 2,
    min_news_publishers: int = DEFAULT_NEWS_MIN_PUBLISHERS,
) -> dict[str, list[dict[str, Any]]]:
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sig in signals:
        for ent in _entities_of(sig):
            clusters[ent].append(sig)
    kept: dict[str, list[dict[str, Any]]] = {}
    for ent, members in clusters.items():
        uniq: dict[str, dict[str, Any]] = {}
        for m in members:
            uniq[str(m.get("id"))] = m
        members = list(uniq.values())
        lenses = {m.get("_lens") for m in members}
        core = lenses - BACKDROP_LENSES
        has_new = any(m.get("is_new") for m in members)
        has_move = any(
            m.get("pct_change") is not None and abs(float(m.get("pct_change") or 0)) >= 10
            for m in members
        )
        # Product bar: multi-lens preferred; single-lens only for new high-value
        if len(lenses) >= min_lenses or len(core) >= min_lenses:
            kept[ent] = members
        elif has_new and (core & HIGH_VALUE_SOLO_LENSES):
            kept[ent] = members
        elif has_move and len(core) >= 1 and len(lenses) >= 2:
            kept[ent] = members
        # News-only, but corroborated by enough distinct outlets (material event).
        elif core == {"news"} and _distinct_news_publishers(members) >= min_news_publishers:
            kept[ent] = members
    return kept


def _candidate_from_cluster(
    entity_id: str,
    members: list[dict[str, Any]],
    *,
    as_of: str | None = None,
) -> dict[str, Any]:
    # Seed: prefer regulatory, else SEC, else highest threat component
    def seed_key(m: dict[str, Any]) -> tuple:
        return (
            1 if m.get("_lens") == "regulatory" else 0,
            1 if m.get("is_new") else 0,
            1 if m.get("_lens") == "sec" else 0,
            abs(float(m.get("pct_change") or 0)),
        )

    ordered = sorted(members, key=seed_key, reverse=True)
    seed = ordered[0]
    related = ordered[1:]
    sources = ordered
    threat, factors = _score_threat(sources)
    lenses = _lenses(sources)
    core = [l for l in lenses if l not in BACKDROP_LENSES]
    news_only = core == ["news"]
    return {
        "id": f"cand-ent-{entity_id}",
        # A corroborated news-only cluster is press coverage, not a cross-source
        # fusion — label it honestly so the card/scoring reflect that.
        "kind": "news_corroborated" if news_only else "entity_fusion",
        "entity": entity_id,
        "seed": seed,
        "related": related,
        "sources": sources,
        "entities": [entity_id],
        "lenses": lenses,
        "threat_score": threat,
        "threat_factors": factors,
        # News alone is "color": surface it, but never as a red alert (it lacks an
        # official-source delta). Cross-source clusters keep their is_new alert.
        "is_alert": (not news_only) and any(m.get("is_new") for m in members),
        "as_of": as_of,
        "data_as_of": _sources_as_of(sources, as_of),
    }


_ACT_LENSES = ("regulatory", "dou", "cvm_normas")


def _is_official_act(sig: dict[str, Any]) -> bool:
    return sig.get("kind") == "regulatory" or sig.get("_lens") in _ACT_LENSES


def _act_key(sig: dict[str, Any]) -> str | None:
    from src.synth import regulatory  # lazy: regulatory imports the synth stack
    ref = sig.get("title") or " ".join(str(x) for x in (sig.get("doc_type"), sig.get("number")) if x)
    return regulatory.own_instrument(ref)


def _same_instrument(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """The same act from two sources (the BCB page and its DOU publication) may still fuse."""
    ka = _act_key(a)
    return bool(ka) and ka == _act_key(b)


def _soft_related(
    seed: dict[str, Any],
    signals: list[dict[str, Any]],
    used: set[str],
    limit: int = 3,
) -> list[dict[str, Any]]:
    seed_ents = set(_entities_of(seed))
    seed_toks = tokens_for_match(seed)
    related: list[dict[str, Any]] = []
    for sig in signals:
        sid = str(sig.get("id") or "")
        if sid and (sid == str(seed.get("id")) or sid in used):
            continue
        if sig.get("_lens") == seed.get("_lens") and not sig.get("is_new"):
            continue
        sig_ents = set(_entities_of(sig))
        shares_entity = bool(seed_ents & sig_ents)
        # Fusion is gated by the SEED (issue #50). A SPECIFIC-SUBJECT seed — one that
        # resolved to a tracked entity (a competitor/news card about that entity) — admits
        # ONLY same-subject signals: a signal naming a DIFFERENT entity, or an untracked
        # institution's OWN filing, is a different story, never "color". This is what
        # stapled StoneCo's SEC onto a sportingbet seed and BB's Pix / ICBC's entrant
        # authorization onto a Consórcio Magalu seed. A SYSTEMIC/entity-less seed (a
        # regulatory act) may still gather topically-linked signals (the reg-affected-
        # players case), but never a per-institution structured signal about an UNTRACKED
        # institution (a distinct subject, not context).
        if not shares_entity:
            if seed_ents:
                continue  # specific-subject seed → no cross-entity fusion
            if _is_official_act(seed) and _is_official_act(sig) and not _same_instrument(seed, sig):
                continue  # two different acts are two stories (BCB IN 788 ≠ SPA/MF IN 32)
            if sig.get("_lens") in STRUCTURED_SUBJECT_LENSES and not sig_ents:
                continue  # untracked institution's own filing → a different subject
        # Payments-domain link (Pix). Only REACHABLE now for a systemic seed or a
        # same-entity signal (the guard above drops a specific-subject seed first), so it
        # can no longer fabricate a cross-entity nexus — it just links a Pix regulatory
        # change to the acquirers it affects. Match PIX as a WORD ("PixBet" ≠ Pix system).
        blob = (signal_blob(seed) + " " + signal_blob(sig)).upper()
        domain_link = bool(re.search(r"\bPIX\b", blob)) and sig.get("_lens") in (
            "sec", "ofertas", "pix", "juros"
        )
        score = 3 if shares_entity else 0
        overlap = (seed_toks & tokens_for_match(sig)) - SOFT_GENERIC_TOKENS
        if not shares_entity and not domain_link and len(overlap) < 2:
            continue  # #275: one shared word is a coincidence, not a topic
        if len(overlap) >= 1:
            score += min(2, len(overlap))
        if domain_link:
            score += 1
        if score <= 0:
            continue
        related.append(sig)
        related.sort(
            key=lambda m: (
                1 if m.get("is_new") else 0,
                1 if set(_entities_of(m)) & seed_ents else 0,
            ),
            reverse=True,
        )
        if len(related) >= limit:
            break
    return related[:limit]


def _lenses(sources: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for s in sources:
        lens = s.get("_lens")
        if lens and lens not in out:
            out.append(str(lens))
    return out


# How strategic each lens is on its own (0–1). Drives the score's "signal" axis:
# a regulatory change or a new entrant matters more than a routine fund filing.
STRATEGIC_WEIGHT = {
    "regulatory": 1.0,
    "entrants": 0.9,
    "fatos": 0.88,
    "dou": 0.82,
    "sec": 0.85,
    "ofertas": 0.6,
    "pix": 0.55,
    "juros": 0.55,
    "inf_diario": 0.5,
    "funds": 0.4,
    "news": 0.55,  # qualitative color — lower authority than official filings
    "market": 0.3,
}

# For a new entrant, the license class refines the signal: a new credit fintech
# (SCD/SEP) or payment institution is a sharper competitive signal than a new
# consórcio or cooperative. Keyed on bcb_autorizacoes.classify_license labels.
ENTRANT_CLASS_WEIGHT = {
    "Crédito Direto (SCD)": 0.95,
    "Empréstimo P2P (SEP)": 0.95,
    "Instituição de Pagamento": 0.9,
    "Banco": 0.9,
    "Financeira (SCFI)": 0.8,
    "Microcrédito (SCMEPP)": 0.7,
    "Corretora/DTVM": 0.5,
    "Companhia Hipotecária": 0.45,
    "Leasing": 0.45,
    "Agência de Fomento": 0.4,
    "Cooperativa": 0.25,
    "Consórcio": 0.2,
}


def _source_signal(s: dict[str, Any]) -> float:
    """Strategic weight of one source; entrants refined by license class."""
    lens = s.get("_lens")
    if lens == "entrants":
        return ENTRANT_CLASS_WEIGHT.get(s.get("license_class"), 0.6)
    return STRATEGIC_WEIGHT.get(str(lens), 0.4)


def _score_weights() -> dict[str, float]:
    """Blend weights for the four score axes (env-tunable), normalized to sum 1."""
    w = {
        "signal": float(os.environ.get("ONCA_SCORE_W_SIGNAL", "0.45")),
        "magnitude": float(os.environ.get("ONCA_SCORE_W_MAGNITUDE", "0.30")),
        "novelty": float(os.environ.get("ONCA_SCORE_W_NOVELTY", "0.15")),
        "breadth": float(os.environ.get("ONCA_SCORE_W_BREADTH", "0.10")),
    }
    total = sum(w.values()) or 1.0
    return {k: v / total for k, v in w.items()}


def _magnitude(sources: list[dict[str, Any]]) -> float:
    """Largest normalized numeric move among sources (0–1). 20%→0.5, 50%→0.71."""
    best = 0.0
    for s in sources:
        pct = s.get("pct_change")
        if pct is None:
            continue
        try:
            p = abs(float(pct))
        except (TypeError, ValueError):
            continue
        best = max(best, p / (p + 20.0))
    return best


def _score_threat(sources: list[dict[str, Any]]) -> tuple[float, dict[str, float]]:
    """Estimated threat score (0–1) as a transparent weighted blend of four axes.

    Not a calibrated model — a bounded, explainable estimate that spreads across
    the range (a weighted average of 0–1 axes only reaches 1.0 if every axis
    does). Returns (score, factor breakdown) so the UI can show *why*.

    - signal:    most strategic lens present (regulatory/entrant > routine filing)
    - magnitude: biggest normalized numeric move (pct_change)
    - novelty:   genuine delta (is_new) vs steady-state context
    - breadth:   multi-lens corroboration, with diminishing returns
    """
    lenses = _lenses(sources)
    core = [l for l in lenses if l not in BACKDROP_LENSES]
    signal = max((_source_signal(s) for s in sources), default=0.3)
    magnitude = _magnitude(sources)
    novelty = 1.0 if any(s.get("is_new") for s in sources) else 0.3
    n = len(core) or (1 if lenses else 0)
    breadth = 1.0 - 0.6 ** n if n else 0.0

    w = _score_weights()
    score = (
        w["signal"] * signal
        + w["magnitude"] * magnitude
        + w["novelty"] * novelty
        + w["breadth"] * breadth
    )
    factors = {
        "signal": round(signal, 3),
        "magnitude": round(magnitude, 3),
        "novelty": round(novelty, 3),
        "breadth": round(breadth, 3),
    }
    return round(min(1.0, score), 3), factors


def score_from_lenses(
    lenses: list[str] | None, is_alert: bool
) -> tuple[float, dict[str, float]]:
    """Blended score from recorded lenses + the alert flag only.

    For **legacy** narratives persisted before ``threat_factors`` existed: they carry
    a stale, often-saturated score from a superseded heuristic but no source-level
    detail (``pct_change``/``is_new``). Recomputing through the *current* model on the
    recorded lenses de-saturates them so old cards rank on the same scale as new ones.
    ``magnitude`` is unrecoverable historically → 0 (conservative). Uses the same
    ``STRATEGIC_WEIGHT`` / ``_score_weights`` as the live path, so it is the current
    model, not a second heuristic.
    """
    ls = [str(x) for x in (lenses or [])]
    core = [l for l in ls if l not in BACKDROP_LENSES]
    signal = max((STRATEGIC_WEIGHT.get(l, 0.4) for l in ls), default=0.3)
    novelty = 1.0 if is_alert else 0.3
    n = len(core) or (1 if ls else 0)
    breadth = 1.0 - 0.6 ** n if n else 0.0
    w = _score_weights()
    score = (
        w["signal"] * signal
        + w["magnitude"] * 0.0
        + w["novelty"] * novelty
        + w["breadth"] * breadth
    )
    factors = {
        "signal": round(signal, 3),
        "magnitude": 0.0,
        "novelty": round(novelty, 3),
        "breadth": round(breadth, 3),
    }
    return round(min(1.0, score), 3), factors


def _signal_rank(sig: dict[str, Any]) -> float:
    base = LENS_WEIGHT.get(str(sig.get("_lens")), 0.05)
    if sig.get("is_new"):
        base += 0.5
    try:
        base += min(0.3, abs(float(sig.get("pct_change") or 0)) / 50.0)
    except (TypeError, ValueError):
        pass
    return base


def _short_id(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9:_-]+", "-", str(value))[:48]
    return cleaned or uuid4().hex[:12]
