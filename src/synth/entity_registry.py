"""Entities registry (DynamoDB) — ADR docs/2026-08-17-adr-entities-registry.md.

Single-table lookup design (O(1) exact resolution, no GSI):
  pk = "ENT#<entity_id>"    -> entity record (display_name, aliases, sector, ...)
  pk = "ALIAS#<norm>"       -> {entity_id}   (accent-folded name index)
  pk = "NAME#<norm>"        -> {entity_ids[]} (display_name index; #14 — lets
                              resolve_by_name be O(1) instead of a full scan)
  pk = "CNPJ#<root8>"       -> {entity_id}   (exact join key)

This file grows with the ADR rollout: the table + curated seed and `put_entity`
write primitive (step 1); the read helpers `resolve_entities` uses (step 2);
`auto_create_from_entrant` — CNPJ-keyed auto-create from BCB entrants (step 3);
and `accumulate_aliases` — data-derived alias accumulation from structured CVM
signals (step 4). Steps 5–7 (review queue, per-tenant config, UI) build on these.

Module-level imports stay free of src.synth.* so ingest can reuse the write
primitives later without pulling synth; the curated seed imports lazily.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import unicodedata
from decimal import Decimal
from typing import Any, Iterable


def _ddb_safe(obj: Any) -> Any:
    """Recursively coerce values into DynamoDB-storable types.

    boto3's DynamoDB resource rejects Python ``float`` ("Float types are not
    supported"); convert to ``Decimal`` (via str, to avoid binary-float drift).
    Used for free-form blobs like a review ``payload`` that may carry a fund's
    PL / cotistas as floats.
    """
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, dict):
        return {k: _ddb_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ddb_safe(v) for v in obj]
    return obj


def normalize_alias(value: str) -> str:
    """Accent-stripped, uppercased, whitespace-collapsed key for name matching."""
    nfkd = unicodedata.normalize("NFKD", str(value or ""))
    folded = "".join(c for c in nfkd if not unicodedata.combining(c)).upper()
    return " ".join(folded.split())


def _table(table: Any | None = None) -> Any:
    if table is not None:
        return table
    import boto3

    return boto3.resource("dynamodb").Table(
        os.environ.get("ONCA_ENTITIES_TABLE", "onca-entities")
    )


# ADR 018 Phase 1 — per-field curation provenance. Every registry write stamps who/what
# set a field, so Phase 2's write-precedence can tell a curated value from an automated
# one. Ranked weakest→strongest: inferred < enrich < discovery < structured < curated <
# fixture (a human/API `curated` write, and the code seed, are the strongest).
PROV_SOURCES = ("inferred", "enrich", "discovery", "structured", "curated", "fixture")
PROV_RANK = {s: i for i, s in enumerate(PROV_SOURCES)}
# ADR 018 Phase 2 — protection level for write-precedence. A human/API `curated` edit and
# the code `fixture` seed are BOTH top (curated must be able to override the seed), so an
# automated writer can never demote either. Higher wins; a lower-ranked write is rejected.
_PROV_PROTECT = {"inferred": 0, "enrich": 2, "discovery": 2, "structured": 3,
                 "curated": 4, "fixture": 4}  # enrich==discovery (enrich follows discovery)


_TICKER_ALIAS = re.compile(r"^(?:TICKER:)?[A-Z]{4}\d{1,2}$")


def _is_protected(ent: dict[str, Any], field: str = "industries") -> bool:
    """The field's provenance is curated/fixture (top protection) — an automated write may
    not overwrite it."""
    src = (ent.get("_prov") or {}).get(field, {}).get("source")
    return _PROV_PROTECT.get(src, 0) >= 4


def _is_automated(source: str) -> bool:
    return _PROV_PROTECT.get(source, 0) < 4


def _may_write(ent: dict[str, Any], field: str, source: str) -> bool:
    """Phase 2: may a write from `source` set `field`? A field with no provenance is open;
    otherwise the write must be at least as strong as the field's current provenance —
    this is the GENERAL form of the #52/ADR-017 point-guards (discovery can't demote a
    curated/fixture institution's industries)."""
    cur = (ent.get("_prov") or {}).get(field)
    if not cur:
        return True
    return _PROV_PROTECT.get(source, 0) >= _PROV_PROTECT.get(cur.get("source"), 0)


def _prov_entry(source: str, confidence: str | None = None) -> dict[str, Any]:
    import datetime as _dt

    entry = {"source": str(source),
             "set_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
    if confidence:  # omit None — keep the DynamoDB map free of NULLs
        entry["confidence"] = str(confidence)
    return entry


def entity_provenance(entity_id: str, table: Any | None = None) -> dict[str, Any]:
    """ADR 018: the per-field provenance map {field: {source, confidence?, set_at}}."""
    return (get_entity(entity_id, table=table) or {}).get("_prov") or {}


# ADR 018 Phase 1b — append-only mutation journal (audit + rollback substrate). Written to
# a SEPARATE table (ONCA_CURATION_LOG_TABLE) so it never bloats the entity scans; a no-op
# when unset (tests, local). Best-effort: a log failure never blocks the registry write.
_LOG_TABLE_CACHE: Any | None = None


def _log_table() -> Any | None:
    global _LOG_TABLE_CACHE
    name = os.environ.get("ONCA_CURATION_LOG_TABLE")
    if not name:
        return None
    if _LOG_TABLE_CACHE is None:
        import boto3

        _LOG_TABLE_CACHE = boto3.resource("dynamodb").Table(name)
    return _LOG_TABLE_CACHE


def _log(entity_id: str, action: str, source: str, detail: dict[str, Any] | None = None) -> None:
    t = _log_table()
    if t is None:
        return
    try:
        import datetime as _dt
        import uuid

        ts = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")
        # WHO, not just what: `source` is the write-precedence class (enrich/discovery/
        # curated), which says nothing about which human or job made the change. The
        # actor is set by the authenticated caller (registry_api sets it from the
        # verified JWT); "system" when the writer is an unattended pipeline task.
        t.put_item(Item=_ddb_safe({
            "entity_id": str(entity_id), "ts": f"{ts}#{uuid.uuid4().hex[:8]}",
            "action": str(action), "source": str(source),
            "actor": os.environ.get("ONCA_CURATION_ACTOR") or "system",
            "detail": detail or {},
        }))
    except Exception as exc:  # pragma: no cover - best-effort, never blocks a write
        print(f"Warning: curation-log write failed for {entity_id}: {exc}")


def entity_history(entity_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    """ADR 018: the mutation journal for one entity, newest first. [] if no log table."""
    t = _log_table()
    if t is None:
        return []
    try:
        from boto3.dynamodb.conditions import Key

        r = t.query(KeyConditionExpression=Key("entity_id").eq(str(entity_id)),
                    ScanIndexForward=False, Limit=limit)
        return list(r.get("Items") or [])
    except Exception:  # pragma: no cover
        return []


# ADR 018 Phase 4 — rollback over the journal. The log records each write's NEW value, so a
# field's value "before time T" is the newest logged value strictly earlier than T. Only the
# ownership fields (industries/parent) are rollback-supported; aliases are additive.
_MISSING = object()
_ROLLBACK_FIELDS = ("industries", "parent")


def _field_from_log(entry: dict[str, Any], field: str) -> Any:
    d = entry.get("detail") or {}
    action = entry.get("action")
    if action == "set_industries" and field == "industries":
        return d.get("new")
    if action == "set_parent" and field == "parent":
        return d.get("parent")
    if action == "put" and field in d:
        return d.get(field)
    return _MISSING


def field_value_before(entity_id: str, field: str, before_ts: str,
                       *, history: list[dict[str, Any]] | None = None) -> Any:
    """The field's value as of the last write strictly earlier than ``before_ts`` (the
    journal ts sorts lexically), or ``_MISSING`` if there is no prior value."""
    hist = history if history is not None else entity_history(entity_id)
    for h in hist:  # newest first
        if str(h.get("ts", "")) < str(before_ts):
            v = _field_from_log(h, field)
            if v is not _MISSING:
                return v
    return _MISSING


def rollback_field(entity_id: str, field: str, before_ts: str, *,
                   history: list[dict[str, Any]] | None = None, table: Any | None = None) -> bool:
    """Restore ``field`` to its value just before ``before_ts`` (a curated write, so it wins
    precedence and re-stamps provenance). Returns True if a rollback was applied."""
    if field not in _ROLLBACK_FIELDS:
        raise ValueError(f"rollback unsupported for {field!r}; one of {_ROLLBACK_FIELDS}")
    v = field_value_before(entity_id, field, before_ts, history=history)
    if v is _MISSING:
        return False
    ok = (set_industries(entity_id, v or [], source="curated", table=table) if field == "industries"
          else set_parent(entity_id, v or None, source="curated", table=table))
    if ok:
        _log(entity_id, "rollback", "curated", {"field": field, "restored": v, "before": before_ts})
    return ok


def revert_entity_since(entity_id: str, since_ts: str, *, table: Any | None = None) -> list[str]:
    """Roll back every rollback-supported field an entity changed at/after ``since_ts`` to
    its state just before. Returns the fields reverted (undoes a bad run in one shot)."""
    hist = entity_history(entity_id)
    touched = {f for h in hist if str(h.get("ts", "")) >= str(since_ts)
               for f in _ROLLBACK_FIELDS if _field_from_log(h, f) is not _MISSING}
    reverted = [f for f in touched
                if rollback_field(entity_id, f, since_ts, history=hist, table=table)]
    return reverted


def _stamp(entity: dict[str, Any], fields: Iterable[str], source: str,
           confidence: str | None = None) -> None:
    prov = entity.setdefault("_prov", {})
    entry = _prov_entry(source, confidence)
    for f in fields:
        prov[f] = dict(entry)


def put_entity(
    entity_id: str,
    display_name: str,
    aliases: Iterable[str],
    *,
    alias_forms: Iterable[str] | None = None,
    sector: str | None = None,
    industries: Iterable[str] | None = None,
    license_class: str | None = None,
    cnpj_roots: Iterable[str] = (),
    ticker: str | None = None,
    controllers: list[str] | None = None,
    confidence: str = "cnpj",
    canonical_id: str | None = None,
    news_term: str | None = None,
    ambiguous_tokens: Iterable[str] | None = None,
    news_exclude: Iterable[str] | None = None,
    fatos_term: str | None = None,
    news_search: bool = True,
    ownership: str | None = None,
    certifications: Iterable[str] | None = None,
    attribution_role: str | None = None,
    parent: str | None = None,
    source: str = "curated",
    prov: dict[str, Any] | None = None,
    table: Any | None = None,
) -> dict[str, Any]:
    """Upsert an entity + its ALIAS#/CNPJ# lookup items. Returns the entity item.

    ``aliases`` seed the normalized ALIAS# index (exact lookup). ``alias_forms``
    (defaults to ``aliases``) are the *raw* strings used by resolve_entities'
    substring matching — preserving curated hacks like "STONE " / "TICKER:STNE".
    """
    t = _table(table)
    # ADR 018 Phase 2 (precedence, generalized): a *fresh* automated write (discovery/
    # enrich create, prov=None) may not OVERWRITE an existing entity whose classification is
    # curated/fixture-protected. This is the general form of the #52 create-overwrite guard
    # ("XP" FIAGRO fund colliding onto the curated `xp` institution): identity-clobbering is
    # blocked at the single writer, not just in discover_fiagro. Delegating setters pass an
    # explicit `prov` (assign_ticker) and are exempt — they preserve the protected fields.
    _prior = get_entity(entity_id, table=t)  # for the protected check + set-once created_at (#106)
    if prov is None and _is_automated(source):
        if _prior is not None and _is_protected(_prior, "industries"):
            _log(entity_id, "blocked", source, {"field": "put", "reason": "protected-entity-overwrite"})
            return _prior
    raw = [str(a) for a in (alias_forms if alias_forms is not None else aliases) if str(a).strip()]
    norm = sorted(
        {normalize_alias(a) for a in aliases if str(a).strip() and not str(a).upper().startswith("TICKER:")}
    )
    # #201: an automated write never takes over an ALIAS# key another entity owns (a fund
    # created as "ITAÚ ICDI11" had taken ALIAS#ITAU from the bank). A fund vehicle drops such
    # a name outright, since resolve_entities would otherwise match every "Itaú" to the fund.
    foreign: set[str] = set()
    if _is_automated(source):
        for na in norm:
            owner = t.get_item(Key={"pk": f"ALIAS#{na}"}).get("Item")
            if owner and owner.get("entity_id") not in (None, entity_id):
                foreign.add(na)
        if foreign and _is_vehicle({"industries": list(industries or ())}):
            raw = [a for a in raw if normalize_alias(a) not in foreign]
            norm = [na for na in norm if na not in foreign]
    if parent:  # #428: a subsidiary answers to its own name, never to its parent's bare one
        child = {"entity_id": entity_id, "display_name": display_name, "parent": parent}
        borrowed = parent_brands(child, *_parent_rows(child, t), forms=raw)
        if borrowed:
            raw = [a for a in raw if a not in borrowed]
            if normalize_alias(display_name) not in {normalize_alias(a) for a in raw}:
                raw.append(display_name)
            gone = {normalize_alias(a) for a in borrowed}
            norm = sorted((set(norm) - gone) | {normalize_alias(display_name)})
    roots = sorted({str(r)[:8] for r in cnpj_roots if str(r).strip()})
    entity = {
        "pk": f"ENT#{entity_id}",
        "type": "entity",
        "entity_id": entity_id,
        "display_name": display_name,
        "aliases": norm,
        "alias_forms": raw,
        "cnpj_roots": roots,
        "controllers": controllers or [],
        "confidence": confidence,
        "active": True,
        "canonical_id": canonical_id or entity_id,
        # #106: durable set-once creation time (preserved across re-puts/enrichment) so the
        # ingestion follow-up probe can age an entity by CREATION, not last modification.
        "created_at": (_prior or {}).get("created_at") or _now_iso(),
    }
    inds = sorted({str(i).strip().lower() for i in (industries or ()) if str(i).strip()})
    if inds:
        entity["industries"] = inds
    if sector:
        entity["sector"] = sector
    if license_class:
        entity["license_class"] = license_class
    if ticker:
        entity["ticker"] = ticker
    # Curation for SEARCH, held on the entity record so it is API-editable with no
    # code deploy (was hardcoded NEWS_TERM_OVERRIDES / AMBIGUOUS_TOKENS):
    #  - news_term: the Google-News query phrase (overrides the display_name default),
    #  - ambiguous_tokens: this entity's bare tokens that are common words, so they
    #    may resolve only from a structured identity source, never a free-text
    #    headline (e.g. "STONE"; but "STONECO" stays distinctive). `ambiguous` is a
    #    convenience flag = the list is non-empty.
    if news_term:
        entity["news_term"] = str(news_term)
    #  - fatos_term: the CVM issuer-name phrase used to pull this entity's material
    #    facts (Fato Relevante / Comunicado ao Mercado) — a STRUCTURED identity
    #    source, so a B3-listed entity resolves from its filing, not a fragile
    #    news headline. Only set for entities that actually file (listed issuers).
    #  - news_search: False makes the entity structured-only for news — it is not
    #    added to the Google-News query set (e.g. "Porto Seguro" collides with the
    #    Bahia city; its identity comes from the fatos_term instead).
    if fatos_term:
        entity["fatos_term"] = str(fatos_term)
    if not news_search:
        entity["news_search"] = False
    #  - news_exclude: phrases that DISQUALIFY a headline match for this entity —
    #    the curated answer to #135 mode 2 (true homonyms, where two real things
    #    share a brand and no string rule can separate them). Measured live case:
    #    "NEON 2026" is an innovation event in Alagoas, not Neon the bank.
    if news_exclude:
        entity["news_exclude"] = sorted(
            {str(x).strip() for x in news_exclude if str(x).strip()}
        )
    if ambiguous_tokens is not None:
        toks = sorted(
            {
                str(a).upper().strip()
                for a in ambiguous_tokens
                if str(a).strip() and " " not in str(a).strip()
            }
        )
        entity["ambiguous_tokens"] = toks
        entity["ambiguous"] = bool(toks)
    # Curated CLASSIFICATION attributes (queryable entity facts, API-editable):
    #  - ownership: legal/control nature — public (companhia aberta/listed),
    #    governmental (wholly state-owned), mixed (sociedade de economia mista —
    #    public control + private capital), or private.
    #  - certifications: compliance/certification labels (e.g. "ISO 27001",
    #    "PCI-DSS") — evidenced/curated, never assumed.
    if ownership:
        entity["ownership"] = str(ownership)
    if certifications is not None:
        entity["certifications"] = sorted(
            {str(c).strip() for c in certifications if str(c).strip()}
        )
    #  - attribution_role: how news naming this entity is attributed — `competitor`
    #    (default, lenient) vs `operator`/`data_provider`/`regulator` (bind to
    #    subject only; the entity is often the actor/source in others' news).
    if attribution_role:
        entity["attribution_role"] = str(attribution_role)
    #  - parent: the tier-1 conglomerate this entity is a line-of-business of (ADR 017).
    #    A sub-entity (e.g. a bank's FIAGRO/consórcio arm) links to its parent so the
    #    parent can stay tagged tier-1 only while the lower-industry activity lives here;
    #    the tier-1 opt-in toggle folds a parent's children back in on demand.
    if parent:
        entity["parent"] = str(parent)
    # ADR 018: stamp provenance. A full rebuild (seed/create) stamps every field it set
    # with `source`; a delegating setter (assign_ticker) passes a pre-built `prov` so the
    # other fields keep their existing provenance and only the changed one is re-stamped.
    if prov is not None:
        entity["_prov"] = prov
    else:
        _stamp(entity, [k for k in ("industries", "aliases", "cnpj_roots", "ticker",
                                    "parent", "ownership", "certifications", "attribution_role")
                        if k in entity], source, confidence)
    t.put_item(Item=entity)
    if parent and parent != entity_id:
        # A sub-entity never takes its parent's ALIAS# key, whatever the source: "SAFRA" is
        # the bank, not Safra Corretora (live 2026-11-02, see find_arm_held_aliases).
        for na in norm:
            owner = t.get_item(Key={"pk": f"ALIAS#{na}"}).get("Item")
            if owner and owner.get("entity_id") == parent:
                foreign.add(na)
    for na in norm:
        if na not in foreign:
            t.put_item(Item={"pk": f"ALIAS#{na}", "type": "alias", "entity_id": entity_id})
    for r in roots:
        t.put_item(Item={"pk": f"CNPJ#{r}", "type": "cnpj", "entity_id": entity_id})
    _index_display_name(t, entity_id, display_name)  # #14: keep resolve_by_name O(1)
    _log(entity_id, "put", source,  # ADR 018 Phase 1b
         {"industries": entity.get("industries"), "ticker": entity.get("ticker")})
    return entity


def get_entity(entity_id: str, table: Any | None = None) -> dict[str, Any] | None:
    return _table(table).get_item(Key={"pk": f"ENT#{entity_id}"}).get("Item")


# ADR 011 §2 — B3 ticker → entity. Curated map of tracked, currently-B3-listed
# entities to their primary B3 ticker (ON/PN/UNIT), or the B3 **BDR** code for the
# foreign-primary fintechs (Nubank/XP/Stone/PagSeguro/Inter trade on Nasdaq/NYSE;
# their B3 representation is a BDR). Conservative on purpose — only confident,
# active listings (precision > recall; the discovery scan proposes the rest).
B3_TICKERS: dict[str, str] = {
    "itau": "ITUB4", "bb": "BBAS3", "bradesco": "BBDC4", "santander": "SANB11",
    "btg": "BPAC11", "b3": "B3SA3", "porto_seguro": "PSSA3", "bb_seguridade": "BBSE3",
    "caixa_seguridade": "CXSE3", "banco_pan": "BPAN4", "abc_brasil": "ABCB4",
    "bmg": "BMGB4", "banco_pine": "PINE4",
    # B3 BDRs of the foreign-listed fintechs:
    "nubank": "ROXO34", "xp": "XPBR31", "stone": "STOC31", "pagseguro": "PAGS34",
    "inter": "INBR32",
}


def assign_ticker(entity_id: str, ticker: str, *, source: str = "enrich",
                  table: Any | None = None) -> bool:
    """Set an existing entity's B3 ``ticker`` and make the ticker resolvable.

    Idempotent. Adds the ticker to the entity's aliases/alias_forms so ticker-keyed
    news/filings ("...ITUB4...") cluster into the entity (a B3 ticker is a distinctive
    4-letter+digit token, safe as a non-ambiguous alias). Returns True if it changed.
    Enrichment of an EXISTING entity only — never creates one (that's the discovery
    scan's curated path)."""
    t = _table(table)
    e = get_entity(entity_id, table=t)
    if not e:
        return False
    ticker = str(ticker).strip().upper()
    forms = list(e.get("alias_forms") or [])
    if e.get("ticker") == ticker and ticker in forms:
        return False  # already assigned
    if ticker not in forms:
        forms.append(ticker)
    # Re-upsert through put_entity so the ALIAS# index + all curation fields are
    # rebuilt consistently (put_entity is the single writer of the entity record).
    put_entity(
        entity_id,
        e.get("display_name") or entity_id,
        list(e.get("aliases") or []) + [ticker],
        alias_forms=forms,
        sector=e.get("sector"),
        industries=e.get("industries"),
        license_class=e.get("license_class"),
        cnpj_roots=e.get("cnpj_roots") or [],
        ticker=ticker,
        controllers=e.get("controllers"),
        confidence=e.get("confidence", "curated"),
        canonical_id=e.get("canonical_id"),
        news_term=e.get("news_term"),
        ambiguous_tokens=e.get("ambiguous_tokens"),
        fatos_term=e.get("fatos_term"),
        news_search=e.get("news_search", True),
        ownership=e.get("ownership"),
        certifications=e.get("certifications"),
        # ADR 018: preserve other fields' provenance, re-stamp only `ticker`.
        prov={**(e.get("_prov") or {}), "ticker": _prov_entry(source)},
        table=t,
    )
    return True


def backfill_tickers(table: Any | None = None) -> list[tuple[str, str]]:
    """Assign the curated B3 tickers to existing entities. Returns [(id, ticker)]
    actually changed. Idempotent — safe to re-run (seed-style migration)."""
    t = _table(table)
    changed = []
    for eid, ticker in B3_TICKERS.items():
        if assign_ticker(eid, ticker, table=t):
            changed.append((eid, ticker))
    return changed


# --- Ownership / control nature (curated + derived) -----------------------
# The four-way legal/control classification (owner-requested). Most tracked
# entities DERIVE (listed -> public; else private); this curated map holds only
# the non-derivable cases: wholly state-owned (governmental) and sociedades de
# economia mista (mixed — public control + private capital, usually also listed,
# so they must override the plain "public" derivation).
OWNERSHIP_VALUES = ("public", "governmental", "mixed", "private")
OWNERSHIP: dict[str, str] = {
    "caixa": "governmental",          # 100% federal (empresa pública), não listada
    "bndes": "governmental",          # banco de desenvolvimento, 100% federal
    "bb": "mixed",                    # Banco do Brasil — sociedade de economia mista
    "bb_seguridade": "mixed",         # controlada listada do BB
    "caixa_seguridade": "mixed",      # controlada listada da Caixa
    "banrisul": "mixed",              # controle do Estado do RS, listada
    "banco_do_nordeste": "governmental",
    "banestes": "mixed",
}


def classify_ownership(entity: dict[str, Any]) -> str:
    """Derive an entity's control nature. Curated override wins; else a listed
    issuer (has a ticker or a CVM fatos identity) is `public`; otherwise `private`."""
    eid = str(entity.get("entity_id") or "")
    if eid in OWNERSHIP:
        return OWNERSHIP[eid]
    if entity.get("ownership") in OWNERSHIP_VALUES:
        return entity["ownership"]
    if entity.get("ticker") or entity.get("fatos_term"):
        return "public"
    return "private"


def backfill_ownership(table: Any | None = None) -> list[tuple[str, str]]:
    """Set `ownership` on every active entity from classify_ownership. Idempotent;
    returns [(id, ownership)] actually changed."""
    t = _table(table)
    changed: list[tuple[str, str]] = []
    for e in list_entities(table=t):
        want = classify_ownership(e)
        if e.get("ownership") != want:
            update_entity(e["entity_id"], {"ownership": want}, table=t)
            changed.append((e["entity_id"], want))
    return changed


# --- Compliance / certifications (curated, evidenced — never assumed) ------
# Certification claims are accuracy-critical (a company is/ isn't ISO-certified),
# so this seed is intentionally conservative: populate only from a verifiable
# source (the company's own disclosure / an accredited registry). Empty entries
# are fine — the attribute is *scoped and queryable* even before it is filled,
# via analyst curation or a future evidence-backed detector.
CERTIFICATIONS: dict[str, list[str]] = {}


def set_certifications(
    entity_id: str, certs: Iterable[str], *, source: str = "curated", table: Any | None = None
) -> bool:
    """Set an entity's certification list (non-destructive to other fields). Returns True if
    changed.

    ADR-018 (#74): ``source`` stamps provenance and gates write-precedence — the register-verified
    populate (`bcb_autorizacoes` → ``structured``) fills the 0% field but may NOT demote a human
    ``curated`` certification list. A verified certification is a REAL registry fact, never an
    industry inference."""
    t = _table(table)
    e = get_entity(entity_id, table=t)
    if not e:
        return False
    want = sorted({str(c).strip() for c in certs if str(c).strip()})
    if sorted(e.get("certifications") or []) == want:
        return False
    if not _may_write(e, "certifications", source):  # ADR 018 Phase 2
        _log(entity_id, "blocked", source,
             {"field": "certifications", "attempted": want,
              "held_by": (e.get("_prov") or {}).get("certifications", {}).get("source")})
        return False
    e["certifications"] = want
    _stamp(e, ["certifications"], source)  # ADR 018
    t.put_item(Item=e)
    _log(entity_id, "set_certifications", source, {"new": want})
    return True


def backfill_certifications(table: Any | None = None) -> list[str]:
    """Apply the curated CERTIFICATIONS seed to existing entities. Idempotent."""
    t = _table(table)
    changed: list[str] = []
    for eid, certs in CERTIFICATIONS.items():
        if set_certifications(eid, certs, table=t):
            changed.append(eid)
    return changed


# --- ESG standing (proxy: B3 ISE membership, issue #30) --------------------
# "Which banks have an ESG rating?" landed as a coverage gap because no source
# ingests it. Proprietary agency ratings (MSCI ESG, Sustainalytics, S&P Global
# ESG) are paid/access-gated — confirmed live 2026-08-30 (Sustainalytics'
# public company page 301-redirects into a gated flow; MSCI's tool is a
# lead-gen search page, not a data feed; CDP has no public bulk-disclosure
# API). BCB's GRSAC report (Resolução CMN 4.945/2021) is a real disclosure
# regime but is published per-institution as a PDF on each bank's own site,
# not centralized/machine-readable by BCB.
#
# The best FREE, OPEN, *citable* proxy is **B3 ISE membership**: B3's own
# Índice de Sustentabilidade Empresarial (ISE B3) is a public equity index
# whose annual constituent selection *is* an ESG standing signal (companies
# apply, are scored on a public questionnaire, and only the top cohort is
# admitted). `src/ingest/esg_ise_b3.py` fetches the live portfolio from B3's
# own (undocumented but working) `indexProxy/GetPortfolioDay` JSON endpoint —
# no auth, no key. Modeled the same way as `certifications`: curated/evidenced,
# never assumed, empty until backfilled from a real fetch.
ESG_KEYS = ("ise_b3", "ise_b3_cycle", "ise_b3_weight_pct", "as_of", "source_url")


def set_esg(entity_id: str, esg: dict[str, Any] | None, *, source: str = "structured",
            table: Any | None = None) -> bool:
    """Set an entity's curated `esg` signal dict (e.g. {"ise_b3": True,
    "ise_b3_cycle": "2026-2027", "weight_pct": 2.809, "as_of": "2026-08-31",
    "source_url": "..."}). Non-destructive to other fields. Returns True if
    changed. `esg=None`/`{}` clears the attribute (e.g. dropped from the index
    on the next annual rebalance)."""
    t = _table(table)
    e = get_entity(entity_id, table=t)
    if not e:
        return False
    want = {k: esg[k] for k in ESG_KEYS if esg and k in esg and esg[k] is not None} if esg else {}
    # Normalize through _ddb_safe (float -> Decimal) before comparing, so a
    # re-run comparing against an already-persisted (Decimal-typed) value is
    # idempotent rather than "changed" on every call.
    want_safe = _ddb_safe(want)
    if (e.get("esg") or {}) == want_safe:
        return False
    prov = {**(e.get("_prov") or {}), "esg": _prov_entry(source)}  # ADR 018
    update_entity(entity_id, {"esg": want_safe, "_prov": prov}, table=t)
    _log(entity_id, "set_esg", source, {"ise_b3": bool(want.get("ise_b3"))})
    return True


def record_capital_social(
    entity_id: str,
    value: float | None,
    *,
    source: str = "enrich",
    table: Any | None = None,
    now: Any | None = None,
) -> dict[str, Any] | None:
    """#143 — persist an entity's registered capital, keeping the value it replaced.

    The registry is the single source of truth for capital (there is deliberately no
    parallel index that could drift from it), so the *prior* value must live here too —
    otherwise a change is unobservable the moment it is written. The stored shape is
    ``capital = {value, previous, changed_at, first_seen}``: one nested map rather than
    three loose top-level fields, matching the `esg` precedent.

    Returns None when nothing was written (unknown entity, no value, an unchanged value,
    or a write the field's ADR-018 provenance outranks). Otherwise returns what changed:
    ``{entity, value, previous, changed_at}`` with ``previous=None`` on a cold first
    observation — which is a write but NOT a signal, since there is nothing to compare.

    `value` is taken pre-parsed (see `ingest.capital_social.parse_capital`) so the
    registry keeps no knowledge of the upstream payload format.
    """
    import datetime as _dt

    t = _table(table)
    e = get_entity(entity_id, table=t)
    if not e or value is None:
        return None
    if not _may_write(e, "capital", source):  # ADR 018 Phase 2 write-precedence
        return None
    new_value = _ddb_safe(float(value))
    cur = e.get("capital") or {}
    prev_value = cur.get("value")
    if prev_value is not None and prev_value == new_value:
        return None  # idempotent: the monthly refresh re-reads the same number
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).isoformat(timespec="seconds")
    record: dict[str, Any] = {"value": new_value, "first_seen": cur.get("first_seen") or stamp}
    if prev_value is not None:
        record["previous"] = prev_value
        record["changed_at"] = stamp
    prov = {**(e.get("_prov") or {}), "capital": _prov_entry(source)}
    update_entity(entity_id, {"capital": record, "_prov": prov}, table=t)
    _log(entity_id, "record_capital_social", source,
         {"value": str(new_value), "previous": str(prev_value) if prev_value is not None else None})
    return {"entity": entity_id, "value": float(new_value),
            "previous": float(prev_value) if prev_value is not None else None,
            "changed_at": record.get("changed_at")}


def backfill_esg_ise_b3(
    portfolio: dict[str, Any], *, table: Any | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """Apply a fetched ISE B3 portfolio (see `esg_ise_b3.fetch_portfolio` +
    `match_tracked_entities`) to the registry via the curated B3 ticker map.
    Idempotent; returns [(entity_id, esg_dict)] actually changed. A tracked
    entity that HAD `ise_b3: true` but is no longer in this cycle's portfolio
    is explicitly cleared here (annual rebalance can drop a member — leaving
    a stale `ise_b3: true` would be a fabricated claim)."""
    t = _table(table)
    changed: list[tuple[str, dict[str, Any]]] = []
    tickers_in_portfolio = {c.get("ticker") for c in portfolio.get("constituents", [])}
    for eid, ticker in B3_TICKERS.items():
        hit = next((c for c in portfolio.get("constituents", []) if c.get("ticker") == ticker), None)
        if hit:
            esg = {
                "ise_b3": True,
                "ise_b3_cycle": portfolio.get("cycle"),
                "ise_b3_weight_pct": hit.get("weight_pct"),
                "as_of": portfolio.get("as_of"),
                # cite the human ISE B3 page, not the base64 API endpoint.
                "source_url": portfolio.get("page_url") or portfolio.get("source_url"),
            }
            if set_esg(eid, esg, table=t):
                changed.append((eid, esg))
        elif ticker not in tickers_in_portfolio:
            e = get_entity(eid, table=t)
            if e and (e.get("esg") or {}).get("ise_b3"):
                if set_esg(eid, None, table=t):
                    changed.append((eid, {}))
    return changed


# --- Attribution role (news-subject binding, issue #33) -------------------
# Some tracked entities are habitually the *actor / venue / source* of news that
# is really ABOUT another company — a market operator (B3) delists/suspends other
# issuers, a data vendor / credit bureau (Serasa, Economatica, Boa Vista, Quod) is
# cited for figures about others. Attributing those third-party-subject narratives
# to them poisons every downstream signal (feed, threat scores, SWOT, distress —
# see the B3 "recuperação extrajudicial" false positive). This curated role tells
# resolve_entities to attribute such an entity ONLY when it is the story's subject,
# not when it is merely the actor/source. `competitor` (default) keeps the normal,
# lenient attribution — a competitor that also acts (e.g. Cielo antecipando
# recebíveis) is never suppressed.
ATTRIBUTION_ROLES = ("competitor", "operator", "data_provider", "regulator", "advisor")
ATTRIBUTION_ROLE: dict[str, str] = {
    # advisor: investment banks named in OTHERS' news as the analyst/underwriter/
    # advisor ("segundo o JP Morgan", "IPO coordenado pela X", "escolheu a X para
    # liderar") — not the story's subject. They ARE competitors (advisory/IB
    # modules), so this only raises the bar: a genuine subject mention or a
    # structured/ticker match still resolves (issue #38).
    "jpmorgan": "advisor",
    "goldman_sachs": "advisor",
    "morgan_stanley": "advisor",
    "bank_of_america": "advisor",
    "bofa": "advisor",
    "citi": "advisor",
    "citigroup": "advisor",
    "ubs": "advisor",
    "barclays": "advisor",
    "jefferies": "advisor",
    "lazard": "advisor",
    "evercore": "advisor",
    "b3": "operator",                 # bolsa/depositária — delista/suspende emissores
    "cvm": "regulator",
    "bcb": "regulator",
    "bacen": "regulator",
    "susep": "regulator",
    "previc": "regulator",
    "coaf": "regulator",
    "cade": "regulator",
    "serasa": "data_provider",        # bureau de crédito — citado por dados de terceiros
    "serasa_experian": "data_provider",
    "boa_vista": "data_provider",
    "quod": "data_provider",
    "economatica": "data_provider",   # provedor de dados de mercado
    "anbima": "data_provider",
    "neurotech": "data_provider",
}


def classify_attribution_role(entity: dict[str, Any]) -> str:
    """An entity's news-attribution role. Curated seed wins; else a written
    `attribution_role`; else `competitor` (the default, lenient attribution)."""
    eid = str(entity.get("entity_id") or "")
    if eid in ATTRIBUTION_ROLE:
        return ATTRIBUTION_ROLE[eid]
    if entity.get("attribution_role") in ATTRIBUTION_ROLES:
        return entity["attribution_role"]
    return "competitor"


def backfill_attribution_roles(table: Any | None = None) -> list[tuple[str, str]]:
    """Set `attribution_role` on every active entity from
    classify_attribution_role. Idempotent; returns [(id, role)] changed."""
    t = _table(table)
    changed: list[tuple[str, str]] = []
    for e in list_entities(table=t):
        want = classify_attribution_role(e)
        if e.get("attribution_role") != want:
            update_entity(e["entity_id"], {"attribution_role": want}, table=t)
            changed.append((e["entity_id"], want))
    return changed


def set_attribution_role(entity_id: str, role: str, *, table: Any | None = None) -> bool:
    """Curate an entity's attribution role (must be a known role). True if changed."""
    if role not in ATTRIBUTION_ROLES:
        raise ValueError(f"unknown attribution_role: {role!r}")
    t = _table(table)
    e = get_entity(entity_id, table=t)
    if not e or e.get("attribution_role") == role:
        return False
    update_entity(entity_id, {"attribution_role": role}, table=t)
    return True


_ROLE_MAP_CACHE: dict[str, str] | None = None
_SUBENTITY_CACHE: "dict[str, list[tuple[str, frozenset[str]]]] | None" = None


def load_subentities(
    table: Any | None = None, force: bool = False
) -> dict[str, list[tuple[str, frozenset[str]]]]:
    """{parent_id: [(child_id, frozenset(industries))]} — ADR 017 corporate groups,
    cached. Drives news→sub-entity re-attribution (issue #47)."""
    global _SUBENTITY_CACHE
    if _SUBENTITY_CACHE is not None and not force:
        return _SUBENTITY_CACHE
    out: dict[str, list[tuple[str, frozenset[str]]]] = {}
    for e in list_entities(table=table):
        p = e.get("parent")
        if p:
            out.setdefault(str(p), []).append(
                (e["entity_id"], frozenset(str(i).lower() for i in (e.get("industries") or [])))
            )
    _SUBENTITY_CACHE = out
    return out


def load_attribution_roles(table: Any | None = None, force: bool = False) -> dict[str, str]:
    """{entity_id: attribution_role} for every active entity (cached), curated
    seed overriding any written value. Drives resolve_entities' subject-binding."""
    global _ROLE_MAP_CACHE
    if _ROLE_MAP_CACHE is not None and not force:
        return _ROLE_MAP_CACHE
    roles: dict[str, str] = {}
    for e in list_entities(table=table):
        roles[e["entity_id"]] = classify_attribution_role(e)
    _ROLE_MAP_CACHE = roles
    return roles


# #159 — CPO Product Radar subject config, stored ON the entity the radar's events bind to.
# The registry is the source of truth (like cnpj_roots); src/ingest/cpo_radar_subjects.json
# is seed-only. Shape: name, aliases, search_query, namesake_risk, apple_app_ids
# [{id, name}], youtube_channels [{id, handle, title}], related_entities [entity ids],
# active (default True).
PRODUCT_RADAR_KEYS = ("name", "aliases", "search_query", "namesake_risk", "apple_app_ids",
                      "youtube_channels", "related_entities", "active")


def set_product_radar(entity_id: str, cfg: dict[str, Any] | None, *, source: str = "curated",
                      table: Any | None = None) -> bool:
    """Set (or clear, with None/{}) an entity's CPO Product Radar subject config.
    Non-destructive to other fields; idempotent; provenance-stamped and audit-logged
    (ADR 018). A subject must name at least one Apple app or YouTube channel — a config
    the radar cannot fetch anything for is rejected rather than silently stored."""
    t = _table(table)
    e = get_entity(entity_id, table=t)
    if not e:
        return False
    want = {k: cfg[k] for k in PRODUCT_RADAR_KEYS if cfg and k in cfg and cfg[k] is not None} if cfg else {}
    if want and not (want.get("apple_app_ids") or want.get("youtube_channels")):
        raise ValueError(f"product_radar for {entity_id}: needs apple_app_ids or youtube_channels")
    if want:
        want.setdefault("name", e.get("display_name") or entity_id)
        want["aliases"] = [str(a) for a in (want.get("aliases") or [])]
        want["related_entities"] = [str(r) for r in (want.get("related_entities") or [])
                                    if str(r) != entity_id]
        want["active"] = bool(want.get("active", True))
    want_safe = _ddb_safe(want)
    if (e.get("product_radar") or {}) == want_safe:
        return False
    prov = {**(e.get("_prov") or {}), "product_radar": _prov_entry(source)}  # ADR 018
    update_entity(entity_id, {"product_radar": want_safe, "_prov": prov}, table=t)
    _log(entity_id, "set_product_radar", source,
         {"active": bool(want.get("active")) if want else False,
          "apps": len(want.get("apple_app_ids") or []), "channels": len(want.get("youtube_channels") or [])})
    return True


def list_product_radar_subjects(table: Any | None = None) -> list[dict[str, Any]]:
    """Active radar subjects in the shape cpo_radar consumes: the product id IS the entity
    id, and ``onca_entities`` = [entity_id, *related_entities] (events bind to [0])."""
    out: list[dict[str, Any]] = []
    for e in list_entities(table=table):
        pr = e.get("product_radar") or {}
        if not pr or not pr.get("active", True):
            continue
        eid = e["entity_id"]
        out.append({
            "id": eid, "name": pr.get("name") or e.get("display_name") or eid,
            "aliases": list(pr.get("aliases") or []), "search_query": pr.get("search_query") or "",
            "namesake_risk": pr.get("namesake_risk") or "",
            "apple_app_ids": _json_safe(list(pr.get("apple_app_ids") or [])),
            "youtube_channels": _json_safe(list(pr.get("youtube_channels") or [])),
            "onca_entities": [eid, *[r for r in (pr.get("related_entities") or []) if r != eid]],
        })
    return out


def list_product_radar_configs(table: Any | None = None) -> list[dict[str, Any]]:
    """EVERY radar subject config (active AND paused) for the curation admin — the stored
    config as-is plus entity id/label and provenance. ``list_product_radar_subjects`` is
    the radar's consumption view (active only); this is the operator's management view."""
    out: list[dict[str, Any]] = []
    for e in list_entities(table=table):
        pr = e.get("product_radar") or {}
        if not pr:
            continue
        eid = e["entity_id"]
        out.append({
            "entity_id": eid, "display_name": e.get("display_name") or eid,
            "name": pr.get("name") or e.get("display_name") or eid,
            "aliases": list(pr.get("aliases") or []),
            "search_query": pr.get("search_query") or "",
            "namesake_risk": pr.get("namesake_risk") or "",
            "apple_app_ids": _json_safe(list(pr.get("apple_app_ids") or [])),
            "youtube_channels": _json_safe(list(pr.get("youtube_channels") or [])),
            "related_entities": list(pr.get("related_entities") or []),
            "active": bool(pr.get("active", True)),
            "prov": _json_safe(((e.get("_prov") or {}).get("product_radar")) or {}),
        })
    return out


def list_entity_attributes(table: Any | None = None) -> dict[str, dict[str, Any]]:
    """Compact per-entity classification map for the feed/agent: every active
    entity → {label, ownership, certifications, ticker, industries,
    attribution_role, esg}. Ownership/role are always derived (present even
    when not yet written); esg is empty ({}) until backfilled from a real
    fetch (ise_b3 membership — see esg_ise_b3.py, issue #30)."""
    out: dict[str, dict[str, Any]] = {}
    for e in list_entities(table=table):
        out[e["entity_id"]] = {
            "label": e.get("display_name") or e["entity_id"],
            "ownership": classify_ownership(e),
            "certifications": e.get("certifications") or [],
            "ticker": e.get("ticker"),
            "industries": e.get("industries") or [],
            "attribution_role": classify_attribution_role(e),
            "esg": e.get("esg") or {},
            # ADR 017: the tier-1 conglomerate this entity is a sub-entity of, if any —
            # lets the dashboard fold a parent's lower-industry group in on demand.
            "parent": e.get("parent"),
            # A MERGE target: this id and `canonical_id` are the SAME legal entity recorded
            # twice (an id-convention twin — `pan` vs `banco_pan`, `goldman-sachs` vs
            # `goldman_sachs`). Distinct from `parent`, which relates two DIFFERENT legal
            # entities in one group. Only emitted when it actually points elsewhere, so the
            # common case stays absent rather than echoing the entity's own id.
            "canonical_id": (e.get("canonical_id")
                             if e.get("canonical_id") and e.get("canonical_id") != e["entity_id"]
                             else None),
            # #14 radar tier: how strong the evidence for this entity is (official
            # registry > structured filing > CNPJ-only > news-only), from its ADR-018
            # provenance. A reliability read, not a threat score.
            "radar": _entity_radar_tier(e),
            # #143 registered capital {value, previous, changed_at, first_seen}. Carried
            # here so the feed build derives capital moves from the scan it ALREADY does,
            # instead of a second store that could fall out of step with the registry.
            # Public Receita data, so it is client-safe.
            "capital": _json_safe(e.get("capital") or {}),
        }
    return out


def _json_safe(obj: Any) -> Any:
    """Decimal -> float for the feed payload (json.dumps cannot encode Decimal).

    The inverse of `_ddb_safe`: DynamoDB hands numbers back as Decimal, and every other
    attribute in this map happens to be a string/bool/list, so `capital` is the first
    numeric one to cross into the feed.
    """
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def _entity_radar_tier(entity: dict[str, Any]) -> dict[str, Any]:
    """#14 radar score for an entity from its strongest provenance confidence."""
    from src.ingest import reg_coverage
    return reg_coverage.entity_radar(entity)


def resolve_by_alias(name: str, table: Any | None = None) -> str | None:
    item = _table(table).get_item(Key={"pk": f"ALIAS#{normalize_alias(name)}"}).get("Item")
    return item.get("entity_id") if item else None


def resolve_by_cnpj(cnpj_root: str, table: Any | None = None) -> str | None:
    root = "".join(ch for ch in str(cnpj_root or "") if ch.isdigit())[:8]
    if not root:
        return None
    item = _table(table).get_item(Key={"pk": f"CNPJ#{root}"}).get("Item")
    return item.get("entity_id") if item else None


def _index_display_name(t: Any, entity_id: str, display_name: str | None) -> None:
    """Maintain the ``NAME#<norm(display_name)>`` index item (#14).

    A display_name is not necessarily one of the entity's aliases, so the ALIAS#
    index alone can miss it. The NAME# item holds a *list* of entity_ids (display
    names can collide across entities) so ``resolve_by_name`` stays a two-get_item
    lookup instead of a full table scan. Add-only on the write path: a changed
    display_name leaves a stale reference, which only makes resolution more
    conservative (an extra candidate → treated as ambiguous, never an auto-hijack).
    ``reindex_display_names`` rebuilds the index cleanly.
    """
    na = normalize_alias(display_name or "")
    if not na:
        return
    item = t.get_item(Key={"pk": f"NAME#{na}"}).get("Item") or {
        "pk": f"NAME#{na}", "type": "name", "entity_ids": []
    }
    ids = list(item.get("entity_ids") or [])
    if entity_id not in ids:
        ids.append(entity_id)
        item["entity_ids"] = ids
        t.put_item(Item=item)


def resolve_by_name(name: str, table: Any | None = None) -> list[str]:
    """Return every entity_id a name resolves to — the normalized ALIAS# index
    plus the NAME# display-name index (both O(1) get_item lookups, #14).

    Returns a *list* so a caller can distinguish a unique hit (safe to enrich)
    from an ambiguous one (send to review), and an empty list when the name is
    unknown. Unlike ``resolve_by_alias`` (exact alias index only) this also
    matches display names, which structured discovery keys on before an entity
    has accumulated aliases.

    The NAME# index is maintained by ``put_entity``; run ``reindex_display_names``
    once to backfill a table written before this index existed.
    """
    na = normalize_alias(name)
    if not na:
        return []
    t = _table(table)
    hits: list[str] = []
    alias = t.get_item(Key={"pk": f"ALIAS#{na}"}).get("Item")
    if alias and alias.get("entity_id"):
        hits.append(alias["entity_id"])
    name_item = t.get_item(Key={"pk": f"NAME#{na}"}).get("Item")
    for eid in (name_item.get("entity_ids") if name_item else []) or []:
        if eid and eid not in hits:
            hits.append(eid)
    return hits


def reindex_display_names(table: Any | None = None) -> int:
    """Rebuild the ``NAME#`` display-name index from scratch (#14 backfill/repair).

    One bounded, paginated scan of the entity records (not per-row): deletes every
    existing NAME# item, then re-derives the index from current display_names. Safe
    to run anytime — makes the index authoritative (drops stale references a changed
    display_name may have left). Returns the number of NAME# index items written.
    """
    t = _table(table)
    for old in _scan_type(t, "name"):
        pk = old.get("pk")
        if pk:
            t.delete_item(Key={"pk": pk})
    by_name: dict[str, list[str]] = {}
    for e in _scan_type(t, "entity"):
        eid = e.get("entity_id")
        na = normalize_alias(e.get("display_name") or "")
        if not eid or not na:
            continue
        ids = by_name.setdefault(na, [])
        if eid not in ids:
            ids.append(eid)
    for na, ids in by_name.items():
        t.put_item(Item={"pk": f"NAME#{na}", "type": "name", "entity_ids": ids})
    return len(by_name)


def backfill_created_at(table: Any | None = None) -> int:
    """#106: stamp a durable ``created_at`` on entities written before that field existed,
    using the earliest per-field provenance ``set_at`` as the best creation estimate (else
    now). Set-once — a later put_entity preserves it. Returns the number of entities stamped.
    Run once so the ingestion follow-up probe ages entities correctly instead of resetting
    them all to 'now' on their next re-put."""
    t = _table(table)
    n = 0
    for e in _scan_type(t, "entity"):
        if e.get("created_at"):
            continue
        stamps = [(v or {}).get("set_at") for v in (e.get("_prov") or {}).values()
                  if isinstance(v, dict)]
        stamps = [s for s in stamps if s]
        e["created_at"] = min(stamps) if stamps else _now_iso()
        t.put_item(Item=e)
        n += 1
    return n


def name_owned_by_other(
    name: str, *, exclude_id: str | None = None, table: Any | None = None
) -> bool:
    """True when ``name`` already resolves to a *different* entity.

    The guard the discovery auto-create path uses so a newly-found fund/brand
    never hijacks a name a curated entity already owns (StoneX must not steal
    StoneCo's name). Mirrors the inline owner check in ``accumulate_aliases``.
    """
    return any(eid != exclude_id for eid in resolve_by_name(name, table=table))


def _slug(value: str) -> str:
    """Readable, ascii entity_id from a name (accent-folded, lowercase, _-joined)."""
    s = re.sub(r"[^a-z0-9]+", "_", normalize_alias(value).lower()).strip("_")
    return s[:40]


def auto_create_from_entrant(
    entrant: dict[str, Any], *, confidence: str = "cnpj", table: Any | None = None
) -> str | None:
    """ADR step 3: CNPJ-keyed auto-create of an entity from a new BCB entrant.

    Makes a quietly-registered fintech resolvable for *future* signals (a later
    CVM offering, DOU act, or news headline) without a redeploy. Expects the
    entrant already enriched by Receita (``trade_name`` / ``legal_name`` /
    ``controllers``). Idempotent by CNPJ root; returns the entity_id when a new
    record is written, else ``None`` (already mapped, or no CNPJ to key on).

    Writes ``confidence`` (default ``"cnpj"`` — the safe, auto-committable case in the
    ADR; pass ``"structured"`` for an official-register promotion → radar tier ``registry``).
    Grouping this CNPJ under a parent brand (``canonical_id``) stays a
    review-queue decision (step 5), so this never merges into a curated entity.
    """
    root = "".join(ch for ch in str(entrant.get("cnpj") or "") if ch.isdigit())[:8]
    if len(root) < 8:
        return None
    t = _table(table)
    if resolve_by_cnpj(root, table=t):  # already known — idempotent no-op
        return None

    brand = str(entrant.get("trade_name") or "").strip()
    legal = str(entrant.get("legal_name") or entrant.get("name") or "").strip()
    # Raw substring forms resolve_entities matches against future signal blobs.
    forms: list[str] = []
    for v in (brand, legal, str(entrant.get("name") or "").strip()):
        if len(v) >= 4 and v.upper() not in {f.upper() for f in forms}:
            forms.append(v)
    if not forms:
        return None

    display = brand or legal or f"CNPJ {root}"
    entity_id = _slug(brand or legal) or f"ent_{root}"
    existing = get_entity(entity_id, table=t)
    if existing and root not in (existing.get("cnpj_roots") or []):
        entity_id = f"{entity_id}_{root}"  # never clobber a different entity

    inds, _needs_review = classify_industries(entrant)
    put_entity(
        entity_id,
        display,
        forms,
        alias_forms=forms,
        cnpj_roots=[root],
        controllers=entrant.get("controllers") or None,
        license_class=entrant.get("license_class"),
        sector="fintech" if entrant.get("is_fintech") else None,
        industries=inds or None,
        confidence=confidence,
        table=t,
    )
    return entity_id


def _loose_word(form: Any) -> bool:
    """#416: a single word that is neither a ticker nor a ``TICKER:`` form ("IMOBILIARIO",
    "PRIME", "HIGH")."""
    f = str(form or "").strip().upper()
    return bool(f) and " " not in f and not _TICKER_ALIAS.match(f)


def parent_brands(ent: dict[str, Any], *parents: dict[str, Any] | None,
                  forms: Iterable[str] | None = None) -> list[str]:
    """#428: the raw forms of ``ent`` that are its parent's name, not its own.

    A form is the parent's when the parent answers to it (alias, label or id) and the child's own name merely
    extends it: "Itau" for "Itau Corretora", "Safra" for "J Safra". A name that IS the child's
    ("Bradescard", which Bradesco also lists), a full legal name and a ticker stay with the child."""
    held = {normalize_alias(a) for p in parents if p and p.get("entity_id") != ent.get("entity_id")
            for a in [*(p.get("alias_forms") or []), *(p.get("aliases") or []), p.get("display_name") or "",
                      re.sub(r"[-_]", " ", str(p.get("entity_id")))]}
    own = normalize_alias(str(ent.get("display_name") or ""))
    out = []
    for f in (ent.get("alias_forms") or ent.get("aliases") or []) if forms is None else forms:
        na = normalize_alias(str(f))
        if na in held and na != own and f" {na} " in f" {own} " and not _TICKER_ALIAS.match(na):
            out.append(f)
    return out


def _parent_rows(ent: dict[str, Any], t: Any) -> list[dict[str, Any]]:
    """The parent's row and, when that row was merged away, the surviving one."""
    pid = ent.get("parent")
    if not pid or pid == ent.get("entity_id"):
        return []
    row = get_entity(str(pid), table=t)
    cid = (row or {}).get("canonical_id")
    if cid == ent.get("entity_id"):
        return []
    return [r for r in (row, get_entity(str(cid), table=t) if cid and cid != pid else None) if r]


def accumulate_aliases(
    entity_id: str,
    forms: Iterable[str],
    *,
    source: str = "enrich",
    table: Any | None = None,
) -> list[str]:
    """ADR step 4: fold data-derived name forms into a resolved entity's aliases.

    When a structured signal (a CVM offering's razão social, a fato relevante's
    company name) names an entity we *already* resolve by CNPJ, add that name so
    future name-only signals (news, DOU) about it resolve too — recall grows the
    more an entity appears. Only *data-derived* forms belong here; fuzzy or
    colloquial nicknames need review (step 5), never auto-commit.

    Idempotent: writes only genuinely-new forms. A normalized name already owned
    by a *different* entity is left untouched (StoneX must not steal StoneCo's
    name) and skipped for the review queue. Returns the raw forms actually added.
    """
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return []
    # ADR 018 Phase 2 (precedence, generalized): an automated accumulation onto a curated/
    # fixture-protected entity may not introduce a *ticker-shaped* alias (FII/FIAGRO code, e.g.
    # BTAL11 / TICKER:CPTA11). A ticker is identity-grade and belongs to exactly one issuer;
    # letting a fund ticker land as an institution alias is precisely the #52 feedback-loop
    # fuel (ticker re-resolves the fund onto the institution → re-enrich). Real ticker
    # assignment flows through assign_ticker, so this never blocks a legitimate ticker.
    forms = list(forms)
    if _is_automated(source) and _is_protected(ent, "industries"):
        forms = [f for f in forms if not _TICKER_ALIAS.match(str(f or "").strip().upper())]
    # #428: a subsidiary never picks up its parent's bare name, whatever the source.
    borrowed = parent_brands(ent, *_parent_rows(ent, t), forms=forms)
    forms = [f for f in forms if f not in borrowed]
    norm_set = set(ent.get("aliases") or [])
    cur_forms = list(ent.get("alias_forms") or [])
    forms_upper = {f.upper() for f in cur_forms}

    added: list[str] = []
    new_norm: list[str] = []
    vehicle = _is_vehicle(ent)
    for raw in forms:
        f = str(raw or "").strip()
        if len(f) < 4:  # too short to be a safe substring key for resolve_entities
            continue
        if vehicle and _is_automated(source) and _loose_word(f):
            continue  # #416: one word of a fund's name is not its identity
        if vehicle:  # #201: a fund never picks up a name another entity owns, even as a form
            na0 = normalize_alias(f)
            owner0 = t.get_item(Key={"pk": f"ALIAS#{na0}"}).get("Item") if na0 else None
            if owner0 and owner0.get("entity_id") not in (None, entity_id):
                continue
        if f.upper() not in forms_upper:
            cur_forms.append(f)
            forms_upper.add(f.upper())
            added.append(f)
        na = normalize_alias(f)
        if not na or na in norm_set:
            continue
        owner = t.get_item(Key={"pk": f"ALIAS#{na}"}).get("Item")
        if owner and owner.get("entity_id") not in (None, entity_id):
            continue  # another entity owns this name — leave it for review (step 5)
        norm_set.add(na)
        new_norm.append(na)

    if not added and not new_norm:
        return []  # nothing new — skip the write

    ent["aliases"] = sorted(norm_set)
    ent["alias_forms"] = cur_forms
    _stamp(ent, ["aliases"], source)  # ADR 018
    t.put_item(Item=ent)
    for na in new_norm:
        t.put_item(Item={"pk": f"ALIAS#{na}", "type": "alias", "entity_id": entity_id})
    _log(entity_id, "accumulate_aliases", source, {"added": added})
    return added


def strip_aliases(
    entity_id: str,
    forms: Iterable[str],
    *,
    table: Any | None = None,
) -> list[str]:
    """Remove specific raw alias forms from an entity (and their ``ALIAS#`` index
    items, when still owned by this entity). Idempotent; preserves every other
    field. Returns the raw forms actually removed.

    The inverse of ``accumulate_aliases`` — used to undo data-quality pollution
    where non-identity strings (e.g. a shared administrator/servicer legal name)
    were wrongly indexed as identity aliases and caused resolve_entities to fan a
    signal out to every entity sharing that string. Never touches ``cnpj_roots``,
    ``display_name``, ``ticker``, or aliases not listed in ``forms``.
    """
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return []
    strip_norm = {normalize_alias(f) for f in forms if str(f).strip()}
    if not strip_norm:
        return []
    cur_forms = list(ent.get("alias_forms") or [])
    kept_forms = [f for f in cur_forms if normalize_alias(f) not in strip_norm]
    removed = [f for f in cur_forms if normalize_alias(f) in strip_norm]
    if not removed:
        return []
    kept_norm = sorted(
        {
            normalize_alias(f)
            for f in kept_forms
            if str(f).strip() and not str(f).upper().startswith("TICKER:")
        }
    )
    ent["alias_forms"] = kept_forms
    ent["aliases"] = kept_norm
    t.put_item(Item=ent)
    # Delete ALIAS# items for norms we removed and no kept form still maps to,
    # but only when the index still points at THIS entity (don't steal another's).
    for na in {normalize_alias(f) for f in removed} - set(kept_norm):
        if not na:
            continue
        item = t.get_item(Key={"pk": f"ALIAS#{na}"}).get("Item")
        if item and item.get("entity_id") == entity_id:
            t.delete_item(Key={"pk": f"ALIAS#{na}"})
    return removed


#: #201: fund VEHICLES only (not every leaf industry). A FII/FIAGRO is named after its manager
#: ("ITAÚ ICDI11"), so discovery handed it the manager's bare brand as an alias.
_VEHICLE_INDUSTRIES = frozenset({"agri-funds", "real-estate-funds"})
_LEGAL_SUFFIX = re.compile(r"(?:\s+(?:LTDA|S A|SA|ME|EIRELI))+$")
_FUND_WORDS = re.compile(r"\b(?:FUNDO|FII|FIAGRO|FIDC|FIP)\b")


def _is_vehicle(ent: dict[str, Any]) -> bool:
    inds = set(ent.get("industries") or [])
    return bool(inds) and not (inds - _VEHICLE_INDUSTRIES)


def _name_key(value: Any) -> str:
    """Punctuation- and legal-suffix-free name key: "PÁTRIA INVESTIMENTOS LTDA." and
    "PATRIA INVESTIMENTOS" collide."""
    k = " ".join(re.sub(r"[^A-Z0-9 ]+", " ", normalize_alias(str(value or ""))).split())
    return _LEGAL_SUFFIX.sub("", k)


def find_misheld_aliases(entities: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """#201 audit (pure): every name a fund vehicle holds that is a non-fund entity's own name
    (display name, id or alias): the manager/bank brand a fund was named after. Returns
    ``{holder, key, forms, target}`` per (fund, name); ticker forms are never flagged."""
    ents = [e for e in entities if e.get("entity_id")]
    cands: dict[str, list[dict[str, Any]]] = {}
    for e in ents:
        if _is_vehicle(e):
            continue
        for k in {_name_key(v) for v in [e.get("display_name"), e["entity_id"],
                                          *(e.get("aliases") or [])]}:
            if len(k) >= 2:
                cands.setdefault(k, []).append(e)

    def own_name(e: dict[str, Any], k: str) -> bool:
        return k in (_name_key(e.get("display_name")), _name_key(e["entity_id"]))

    # Several entities can share a name (itau, itau-consorcio): the key belongs to the
    # top-level one: no parent, then curated, then the one whose own name it is.
    owners = {k: min(es, key=lambda e: (bool(e.get("parent")), e.get("confidence") != "curated",
                                        not own_name(e, k), e["entity_id"]))["entity_id"]
              for k, es in cands.items()}
    out: list[dict[str, Any]] = []
    for e in ents:
        if not _is_vehicle(e):
            continue
        by_key: dict[str, list[str]] = {}
        for f in e.get("alias_forms") or e.get("aliases") or []:
            k = _name_key(f)
            # the fund's own ticker or legal name is ITS identity, even when an institution
            # wrongly carries it too (that is the reverse, #52, pollution)
            if str(f).upper().startswith("TICKER:") or _TICKER_ALIAS.match(k) \
                    or _FUND_WORDS.search(k):
                continue
            if owners.get(k) not in (None, e["entity_id"]):
                by_key.setdefault(k, []).append(str(f))
        out.extend({"holder": e["entity_id"], "key": k, "forms": fs, "target": owners[k]}
                   for k, fs in sorted(by_key.items()))
    return out


def propose_alias_reassignments(table: Any | None = None) -> list[str]:
    """Queue one ``alias_reassign`` review per finding of ``find_misheld_aliases`` (#201).
    Idempotent: a decided review is never reopened. Returns the newly queued ids."""
    t = _table(table)
    queued: list[str] = []
    for m in find_misheld_aliases(_scan_type(t, "entity")):
        rid = propose_review(
            "alias_reassign", key=f"{m['holder']}:{m['key']}", entity_id=m["holder"],
            target_id=m["target"], proposed=m["forms"][0],
            reason="fund_holds_institution_name",
            hint=f"{m['holder']} holds {m['forms']} — the own name of {m['target']}",
            confidence="curated", payload={"key": m["key"], "forms": m["forms"]}, table=t)
        if rid:
            queued.append(rid)
    return queued


def reassign_alias(holder_id: str, key: str, target_id: str, *, source: str = "curated",
                   table: Any | None = None) -> dict[str, Any]:
    """Take a name away from a fund and give its ALIAS# key back to its real owner (#201).

    Removes every raw form of ``key`` from the holder. An ALIAS# key goes to the target only
    if the target already carries that alias (a bare "PATRIA" is NOT added to Pátria
    Investimentos, where it would start matching the common word). Otherwise the key is
    deleted. A holder whose display name IS the name gets its ticker appended."""
    t = _table(table)
    holder, target = get_entity(holder_id, table=t), get_entity(target_id, table=t)
    if not holder or not target:
        return {}
    forms = [str(f) for f in holder.get("alias_forms") or []
             if not str(f).upper().startswith("TICKER:") and _name_key(f) == key]
    removed = strip_aliases(holder_id, forms, table=t)
    tgt_norms = set(target.get("aliases") or [])
    indexed = []
    for na in sorted({normalize_alias(f) for f in forms}):
        if na in tgt_norms:
            t.put_item(Item={"pk": f"ALIAS#{na}", "type": "alias", "entity_id": target_id})
            indexed.append(na)
        else:
            item = t.get_item(Key={"pk": f"ALIAS#{na}"}).get("Item")
            if item and item.get("entity_id") == holder_id:
                t.delete_item(Key={"pk": f"ALIAS#{na}"})
    holder = get_entity(holder_id, table=t) or holder
    renamed = None
    if _name_key(holder.get("display_name")) == key and holder.get("ticker"):
        old_na = normalize_alias(holder.get("display_name") or "")
        renamed = f"{holder['display_name']} {holder['ticker']}"
        holder["display_name"] = renamed
        name_item = t.get_item(Key={"pk": f"NAME#{old_na}"}).get("Item")
        if name_item and holder_id in (name_item.get("entity_ids") or []):
            name_item["entity_ids"] = [x for x in name_item["entity_ids"] if x != holder_id]
            t.put_item(Item=name_item)
    _stamp(holder, ["aliases"], source)
    t.put_item(Item=holder)
    if renamed:
        _index_display_name(t, holder_id, renamed)
    detail = {"key": key, "removed": removed, "to": target_id, "indexed": indexed,
              "renamed": renamed}
    _log(holder_id, "reassign_alias", source, detail)
    _log(target_id, "reassign_alias", source, {**detail, "from": holder_id})
    return detail


def find_arm_held_aliases(entities: Iterable[dict[str, Any]],
                          alias_owner: dict[str, str]) -> list[dict[str, str]]:
    """Audit (pure): ALIAS# keys held by a sub-entity (ADR 017 ``parent``) that are its parent's
    brand. Live 2026-11-02: ``ALIAS#SAFRA`` resolved to ``safra-corretora`` and SANTANDER/NEON/
    MERCADO PAGO went to their brokerages, 39 keys in all. A key goes back to the parent only if
    it is the parent's own name (display name or id), the parent carries it as an alias, and it
    is not the arm's own name (a JV such as ``zurich-santander`` keeps "ZURICH SANTANDER").
    Returns ``{key, holder, parent}``."""
    ents = {e["entity_id"]: e for e in entities if e.get("entity_id")}
    out: list[dict[str, str]] = []
    for key, holder in sorted(alias_owner.items()):
        e = ents.get(holder)
        parent = (e or {}).get("parent")
        if not e or not parent or parent == holder or parent not in ents:
            continue
        p = ents[parent]
        if key not in set(p.get("aliases") or []):
            continue
        # Only the parent's own brand moves. A longer legal name the parent happens to carry
        # ("SPARTA FIAGRO FUNDO…", "UBS BB CORRETORA DE CAMBIO…") is the arm's identity.
        if _name_key(key) not in (_name_key(p.get("display_name")), _name_key(parent)):
            continue
        if _name_key(key) in (_name_key(e.get("display_name")), _name_key(holder)):
            continue
        out.append({"key": key, "holder": holder, "parent": parent})
    return out


def repoint_arm_aliases(table: Any | None = None, *, dry_run: bool = True) -> list[dict[str, str]]:
    """Give each ``find_arm_held_aliases`` key back to the parent. Only the ALIAS# index item
    moves; the arm keeps its alias list (its legal name still resolves by CNPJ)."""
    t = _table(table)
    owner = {i["pk"][6:]: i["entity_id"] for i in _scan_type(t, "alias") if i.get("entity_id")}
    found = find_arm_held_aliases(_scan_type(t, "entity"), owner)
    if not dry_run:
        for m in found:
            t.put_item(Item={"pk": f"ALIAS#{m['key']}", "type": "alias", "entity_id": m["parent"]})
            _log(m["parent"], "repoint_alias", "curated", {"key": m["key"], "from": m["holder"]})
    return found


def add_cnpj_roots(
    entity_id: str,
    roots: Iterable[str],
    *,
    source: str = "curated",
    table: Any | None = None,
) -> list[str]:
    """Attach CNPJ 8-digit roots to an entity, writing the CNPJ# lookup items.

    The counterpart of :func:`accumulate_aliases` for the exact join key. Needed
    because ``cnpj_roots`` is protected from the generic patch path (it requires the
    CNPJ# reindex done here). Non-destructive (preserves every other field), idempotent
    (skips roots the entity already has), and it never **steals** a root already owned
    by a *different* entity (returns it unwritten). Returns the roots actually added.

    ADR 018 Phase 1b: journaled like every other registry mutation — an
    ``add_cnpj_roots`` entry when roots are written, a ``blocked`` entry when the only
    outcome was a refused steal. ``source`` is the write-precedence class recorded there.
    """
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return []
    cur = set(ent.get("cnpj_roots") or [])
    added: list[str] = []
    refused: dict[str, str] = {}
    for r in roots:
        root = "".join(ch for ch in str(r or "") if ch.isdigit())[:8]
        if len(root) < 8 or root in cur:
            continue
        owner = t.get_item(Key={"pk": f"CNPJ#{root}"}).get("Item")
        if owner and owner.get("entity_id") not in (None, entity_id):
            refused[root] = str(owner.get("entity_id"))
            continue  # another entity owns this CNPJ — never steal it
        cur.add(root)
        added.append(root)
    if not added:
        if refused:
            _log(entity_id, "blocked", source,
                 {"field": "cnpj_roots", "reason": "cnpj-owned-by-other", "refused": refused})
        return []
    ent["cnpj_roots"] = sorted(cur)
    t.put_item(Item=ent)
    for root in added:
        t.put_item(Item={"pk": f"CNPJ#{root}", "type": "cnpj", "entity_id": entity_id})
    _log(entity_id, "add_cnpj_roots", source,
         {"added": added, **({"refused": refused} if refused else {})})
    return added


# --- Review queue (ADR step 5) -------------------------------------------------
# The "propose, don't auto-commit" cases (grouping CNPJs under one brand, fuzzy
# name matches, colloquial nicknames) never mutate an entity directly. They queue
# a REVIEW# item a human approves/rejects — approval applies the change, rejection
# records the decision so the producer won't re-propose it. Same single table:
#   pk = "REVIEW#<review_id>" -> { kind, entity_id, target_id, proposed, status, ... }


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _scan_type(t: Any, type_: str) -> list[dict[str, Any]]:
    """Return all items of a given ``type`` (paginated scan)."""
    out: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}
    while True:
        resp = t.scan(**kwargs)
        out.extend(it for it in resp.get("Items", []) if it.get("type") == type_)
        start = resp.get("LastEvaluatedKey")
        if not start:
            break
        kwargs["ExclusiveStartKey"] = start
    return out


def _review_id(kind: str, key: str) -> str:
    """Stable id so a producer re-run proposes the same thing at most once."""
    slug = re.sub(r"[^a-z0-9]+", "_", normalize_alias(key).lower()).strip("_")
    return f"{kind}:{slug}"[:120]


def propose_review(
    kind: str,
    *,
    key: str,
    entity_id: str | None = None,
    target_id: str | None = None,
    proposed: str | None = None,
    reason: str = "",
    hint: str = "",
    confidence: str = "fuzzy",
    payload: dict[str, Any] | None = None,
    table: Any | None = None,
) -> str | None:
    """Queue a human-review proposal. Idempotent by (kind, key): an already
    queued OR already decided proposal is left untouched (never reopened, never
    duplicated). Returns the review_id if newly queued, else ``None``.

    ``payload`` carries structured evidence for the curator (e.g. a discovery
    candidate's profile, source, doc_count, sample titles) — surfaced in the
    review UI but never auto-applied; stored verbatim on the review item.
    """
    t = _table(table)
    rid = _review_id(kind, key)
    if t.get_item(Key={"pk": f"REVIEW#{rid}"}).get("Item"):
        return None
    t.put_item(
        Item={
            "pk": f"REVIEW#{rid}",
            "type": "review",
            "review_id": rid,
            "kind": kind,
            "entity_id": entity_id,
            "target_id": target_id,
            "proposed": proposed,
            "reason": reason,
            "hint": hint,
            "confidence": confidence,
            "payload": _ddb_safe(payload or {}),
            "status": "pending",
            "created_at": _now_iso(),
        }
    )
    return rid


def list_reviews(status: str | None = "pending", table: Any | None = None, *,
                 ranked: bool = False) -> list[dict[str, Any]]:
    """Return review items (default: pending), oldest first — or, ``ranked`` (#359), by fresh
    signal score first, then oldest first, each carrying ``signal_score`` / ``stale``."""
    items = [
        r for r in _scan_type(_table(table), "review")
        if status is None or r.get("status") == status
    ]
    items.sort(key=lambda r: r.get("created_at") or "")
    return rank_reviews(items) if ranked else items


# --- #359 review triage: fresh signals first ----------------------------------------------
# 1,462 pending reviews (2026-11-05) ordered oldest-first meant a parked candidate that suddenly
# turned up in an RJ headline (Euro17) was row ~900 of a list nobody reads. Producers now append
# ``signals`` to the pending review they matched; the queue reads in signal order.
SIGNAL_WEIGHTS = {"distress": 10.0, "enforcement": 8.0, "dou": 4.0, "news": 2.0}
SIGNAL_HALF_LIFE_DAYS = 30.0
STALE_AFTER_DAYS = 60
MAX_SIGNALS = 12


def review_signal_score(item: dict[str, Any], *, today: _dt.date | None = None) -> float:
    """Sum of signal weights, halved every ``SIGNAL_HALF_LIFE_DAYS`` of signal age."""
    today = today or _dt.date.today()
    score = 0.0
    for sg in item.get("signals") or []:
        try:
            age = (today - _dt.date.fromisoformat(str(sg.get("date"))[:10])).days
        except ValueError:
            age = 0
        score += SIGNAL_WEIGHTS.get(str(sg.get("kind")), 1.0) * 0.5 ** (max(age, 0) / SIGNAL_HALF_LIFE_DAYS)
    return round(score, 3)


def rank_reviews(items: list[dict[str, Any]], *, today: _dt.date | None = None) -> list[dict[str, Any]]:
    """Copies of ``items`` with ``signal_score`` and ``stale`` (no signal and older than
    ``STALE_AFTER_DAYS``), ordered by score desc, then age (oldest first). Read-time only — the
    stored items are never rewritten for ranking."""
    today = today or _dt.date.today()
    floor = (today - _dt.timedelta(days=STALE_AFTER_DAYS)).isoformat()
    out = []
    for r in items:
        x = dict(r)
        x["signal_score"] = review_signal_score(r, today=today)
        x["stale"] = x["signal_score"] == 0 and str(r.get("created_at") or "") < floor
        out.append(x)
    out.sort(key=lambda r: (-r["signal_score"], r.get("created_at") or ""))
    return out


def record_review_signal(review_id: str, signal: dict[str, Any], *,
                         table: Any | None = None) -> bool:
    """Append a fresh-evidence signal (``{kind, ref, date, label}``) to a PENDING review,
    dedup by (kind, ref). Returns True when added."""
    t = _table(table)
    item = t.get_item(Key={"pk": f"REVIEW#{review_id}"}).get("Item")
    if not item or item.get("status") != "pending":
        return False
    sigs = list(item.get("signals") or [])
    key = (str(signal.get("kind")), str(signal.get("ref")))
    if any((str(x.get("kind")), str(x.get("ref"))) == key for x in sigs):
        return False
    sigs.append({k: str(v) for k, v in signal.items() if v is not None})
    item["signals"] = sigs[-MAX_SIGNALS:]
    item["last_signal_at"] = _now_iso()
    t.put_item(Item=item)
    return True


def create_from_profile(profile: dict[str, Any], *, source: str = "discovery",
                        reason: str = "", table: Any | None = None) -> str | None:
    """#359/#355: create a tracked entity from a structured discovery profile (the payload a
    BCB/SUSEP/SPA producer queued). ``news_search`` stays False — many institution brands are
    generic, so news reaches it through the structured CNPJ path and the distress watch.
    Idempotent: an entity already owning the CNPJ root is returned instead of duplicated."""
    eid = str(profile.get("entity_id") or "").strip()
    if not eid:
        return None
    roots = [str(r)[:8] for r in (profile.get("cnpj_roots") or []) if r]
    for r in roots:
        owner = resolve_by_cnpj(r, table=table)
        if owner:
            return owner
    if get_entity(eid, table=table):
        return eid
    put_entity(eid, profile.get("display_name") or eid, profile.get("aliases") or [],
               cnpj_roots=roots, industries=list(profile.get("industries") or []),
               confidence=str(profile.get("confidence") or "structured"),
               news_search=False, source=source, table=table)
    _log(eid, "created", source, {"reason": reason or "review_approved",
                                   "license_class": profile.get("license_class")})
    return eid


def _apply_review(
    item: dict[str, Any], *, table: Any, payload: dict[str, Any] | None = None
) -> None:
    """Commit an approved proposal. Group-merge links a member under the group
    leader via ``canonical_id``; fuzzy/nickname promote the proposed alias;
    industry assigns the curator-chosen module(s) (from ``payload['industries']``,
    falling back to the ``proposed`` hint)."""
    kind = item.get("kind")
    if kind == "group_merge" and item.get("entity_id") and item.get("target_id"):
        ent = get_entity(item["entity_id"], table=table)
        if ent:
            ent["canonical_id"] = item["target_id"]
            ent["needs_review"] = False
            table.put_item(Item=ent)
    elif kind in ("fuzzy_alias", "nickname") and item.get("entity_id") and item.get("proposed"):
        accumulate_aliases(item["entity_id"], [item["proposed"]], table=table)
    elif kind == "alias_reassign" and item.get("entity_id") and item.get("target_id"):
        # #201: move a manager/bank name off a fund, back to the institution that owns it
        key = str((item.get("payload") or {}).get("key") or _name_key(item.get("proposed")))
        reassign_alias(item["entity_id"], key, item["target_id"], table=table)
    elif kind == "news_safe" and item.get("entity_id"):
        # promote a vetted new entity so its bare brand resolves from news/DOU
        set_news_safe(item["entity_id"], True, table=table)
    elif kind == "discovery":
        # #359: this branch was missing — approving a discovery proposal marked it approved and
        # created NOTHING. A structured profile (BCB/SUSEP/SPA producer) becomes the entity; a
        # news-only surface becomes a curated entity a curator vetted.
        pl = item.get("payload") or {}
        prof = dict(pl.get("profile") or {})
        if not prof and (item.get("proposed") or pl.get("surface")):
            name = str(item.get("proposed") or pl.get("surface"))
            prof = {"entity_id": re.sub(r"[^a-z0-9]+", "-", normalize_alias(name).lower()).strip("-"),
                    "display_name": name, "aliases": [name],
                    "industries": [pl["industry"]] if pl.get("industry") else [],
                    "confidence": "curated"}
        if (payload or {}).get("industries"):
            prof["industries"] = list(payload["industries"])
        eid = create_from_profile(prof, source="curated" if prof.get("confidence") == "curated"
                                  else "discovery", reason="review_approved", table=table)
        if eid:
            item["entity_id"] = eid
    elif kind == "industry" and item.get("entity_id"):
        # curator picks the industry module(s) for an entrant we couldn't classify
        chosen = list((payload or {}).get("industries") or [])
        if not chosen and item.get("proposed"):
            chosen = [item["proposed"]]
        if chosen:
            set_industries(item["entity_id"], chosen, table=table)


def resolve_review(
    review_id: str,
    decision: str,
    table: Any | None = None,
    *,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Approve (apply the proposal) or reject a pending review. No-op if the
    review is missing or already decided. Returns the updated item.

    ``payload`` carries decision-time input for reviews whose approval needs a
    choice (industry: ``{"industries": [...]}``)."""
    if decision not in ("approved", "rejected"):
        raise ValueError("decision must be 'approved' or 'rejected'")
    t = _table(table)
    item = t.get_item(Key={"pk": f"REVIEW#{review_id}"}).get("Item")
    if not item or item.get("status") != "pending":
        return None
    if decision == "approved":
        _apply_review(item, table=t, payload=payload)
    item["status"] = decision
    item["decided_at"] = _now_iso()
    if (payload or {}).get("decided_by"):
        item["decided_by"] = str(payload["decided_by"])  # e.g. distress_override (#355)
        if payload.get("evidence"):
            item["decided_evidence"] = str(payload["evidence"])
    t.put_item(Item=item)
    return item


def table_review(review_id: str, note: str, table: Any | None = None) -> dict[str, Any] | None:
    """Set a PENDING review aside (status ``tabled``) — out of the curator's queue,
    neither applied nor rejected, reason kept. Reversible via ``untable_review``;
    ``propose_review`` never re-queues it. No-op unless currently pending."""
    t = _table(table)
    item = t.get_item(Key={"pk": f"REVIEW#{review_id}"}).get("Item")
    if not item or item.get("status") != "pending":
        return None
    item.update(status="tabled", tabled_note=note, tabled_at=_now_iso())
    t.put_item(Item=item)
    return item


def untable_review(review_id: str, table: Any | None = None) -> dict[str, Any] | None:
    """Return a tabled review to the pending queue."""
    t = _table(table)
    item = t.get_item(Key={"pk": f"REVIEW#{review_id}"}).get("Item")
    if not item or item.get("status") != "tabled":
        return None
    item["status"] = "pending"
    t.put_item(Item=item)
    return item


def propose_news_safe(entity_id: str, brand: str, *, table: Any | None = None) -> str | None:
    """Queue a review to let a new entity's bare brand resolve from news/DOU
    (ADR 002). Idempotent by entity_id; a curator approves it once the brand is
    verified distinctive enough for free text. Returns the review_id if queued."""
    return propose_review(
        "news_safe",
        key=entity_id,
        entity_id=entity_id,
        proposed=brand,
        reason="novo entrante — liberar a marca em notícias/DOU?",
        confidence="fuzzy",
        table=table,
    )


def propose_industry(
    entity_id: str, brand: str, *, hint: str = "", table: Any | None = None
) -> str | None:
    """Queue a review to assign an industry module to an entrant whose license
    did not map cleanly (ADR 002 Phase B). Idempotent by entity_id; the curator
    picks the module(s) at approval time. Returns the review_id if queued."""
    return propose_review(
        "industry",
        key=entity_id,
        entity_id=entity_id,
        proposed=None,
        reason="entrante sem licença classificável — atribuir módulo de indústria",
        hint=hint,
        confidence="fuzzy",
        table=table,
    )


def propose_group_merges(table: Any | None = None) -> int:
    """ADR step 5 producer: entities sharing a QSA controller are a hint they
    belong to one brand/group. Propose (never auto-commit — StoneX ≠ StoneCo)
    linking each member under a leader via ``canonical_id``. A curated member is
    preferred as leader so auto-created CNPJs group under the trusted brand.
    Returns the count of *newly* queued proposals."""
    t = _table(table)
    by_controller: dict[str, list[dict[str, Any]]] = {}
    for e in _scan_type(t, "entity"):
        for c in e.get("controllers") or []:
            k = normalize_alias(c)
            if k:
                by_controller.setdefault(k, []).append(e)

    queued = 0
    for controller, members in by_controller.items():
        uniq = {m["entity_id"]: m for m in members}
        if len(uniq) < 2:
            continue
        curated = [m for m in uniq.values() if m.get("confidence") == "curated"]
        leader = (curated[0] if curated else min(uniq.values(), key=lambda m: m["entity_id"]))
        for eid, m in uniq.items():
            if eid == leader["entity_id"]:
                continue
            if m.get("canonical_id") and m["canonical_id"] != eid:
                continue  # already grouped under something
            rid = propose_review(
                "group_merge",
                key=f"{eid}->{leader['entity_id']}",
                entity_id=eid,
                target_id=leader["entity_id"],
                reason=f"shared controller: {controller}",
                hint=controller,
                confidence="fuzzy",
                table=t,
            )
            if rid:
                queued += 1
    return queued


# #151 — legal-form and filler words only. Everything else is left in, because in this
# registry the "generic-looking" words are the DISCRIMINATING ones: a corretora, a
# seguradora and a DTVM are separate legal entities correctly modelled as sub-entities
# (ADR 017 `parent`), not duplicates of the bank. Dropping CORRETORA/SEGUROS from the
# comparison turned `bradesco_seguros`/`bradesco` and every `*-corretora` into false
# positives and would have flooded the queue.
#: Industries whose members are fund vehicles, not institutions. Mirrors
#: `entity_discovery._LEAF_INDUSTRIES` — kept local so the registry does not import the
#: discovery module, which imports it.
_FUND_INDUSTRIES = frozenset({
    "agri-funds", "betting", "consorcio", "crypto", "real-estate-funds",
})

_MERGE_STOPWORDS = frozenset({
    "SA", "S", "A", "LTDA", "ME", "EPP", "EIRELI", "DO", "DA", "DE", "DOS", "DAS", "E",
    "BANCO", "BCO", "BANK", "BRASIL", "BRAZIL", "GRUPO", "HOLDING", "HOLDINGS",
    "INSTITUICAO", "PAGAMENTO", "MULTIPLO", "COMERCIAL", "INVESTIMENTO", "INVESTIMENTOS",
})


def _merge_key(name: str | None) -> frozenset[str]:
    """Order-insensitive token set of a name, minus punctuation and legal-form noise.
    `Banco ABC Brasil` and `ABC` both reduce to {ABC}; `Morgan Stanley` stays
    {MORGAN, STANLEY}; `J.P. MORGAN` reduces to {JP, MORGAN} so it meets `JP MORGAN`."""
    raw = re.sub(r"[^A-Z0-9 ]", "", normalize_alias(name or ""))
    return frozenset(t for t in raw.split() if t and t not in _MERGE_STOPWORDS)


def _merge_keys(entity: dict[str, Any]) -> set[frozenset[str]]:
    """The entity's *most complete* names, as merge keys.

    Aliases have to be considered and not just the display name, or the `morgan`/`jpmorgan`
    pair is invisible: discovery truncated that entity's display name to the bare surname
    "Morgan", and only its alias carries the full `BANCO J.P. MORGAN S.A.` that meets
    `J.P. Morgan Brasil`. But indexing *every* alias is too permissive in the other
    direction — `abc-corretora` also carries a bare "ABC" alias, which would file it under
    the same key as Banco ABC Brasil and propose merging a brokerage into its parent bank.

    So only the longest token set an entity is known by is indexed. A partial alias can no
    longer stand in for the entity's identity, while a truncated display name is still
    repaired by the full legal name sitting next to it.
    """
    keys = {k for k in (_merge_key(n) for n in
                        [entity.get("display_name"), entity.get("entity_id"),
                         *(entity.get("aliases") or [])]) if k}
    if not keys:
        return set()
    widest = max(len(k) for k in keys)
    return {k for k in keys if len(k) == widest}


def propose_name_merges(table: Any | None = None) -> int:
    """ADR step 5 producer: two entities whose names reduce to the *same* token set, where
    exactly one of them holds a CNPJ, are probably one institution recorded twice.

    This is the shape #149 created. Curated entities are hand-written brands and mostly
    carry no CNPJ; discovery creates a second id from the BCB/Receita name and puts the
    CNPJ there. CNPJ-first resolution then lands the financials on the discovered twin
    while the news and the analyst curation sit on the curated one.

    **Proposes, never auto-commits** — same rule as `propose_group_merges`, and for the
    same reason (StoneX != StoneCo). The judgement a machine cannot make here is duplicate
    vs. sub-entity: `abc` (CNPJ 28195667, *Banco ABC Brasil S.A.*) really is `abc_brasil`,
    but `xp-investimentos` (CNPJ 02332886, *XP Investimentos CCTVM*) is a subsidiary of
    `xp` and must stay a `parent` link. Both look identical to this detector, so both are
    queued and a curator decides.

    Deliberately narrow: exact token-set equality, not the subset/prefix matching that
    first suggested itself. Subset matching scored 118 candidates on the live registry and
    was dominated by correctly-parented fund vehicles (24 XP funds, 13 Bradesco
    subsidiaries, Capitânia's FIIs). Equality scores 8 groups — small enough that a human
    can actually work the queue. Returns the count of *newly* queued proposals.
    """
    t = _table(table)
    by_key: dict[frozenset[str], dict[str, dict[str, Any]]] = {}
    for e in _scan_type(t, "entity"):
        if not e.get("entity_id"):
            continue
        # Fund vehicles carry their sponsor's brand as their whole name (`PÁTRIA`,
        # `KINEA`, `XP`) and are legitimately hundreds of distinct entities under one
        # manager. They are sub-entities by construction — never duplicates of the
        # sponsor — and including them is what turned this detector into a flood.
        inds = set(e.get("industries") or [])
        if inds and not (inds - _FUND_INDUSTRIES):
            continue
        for key in _merge_keys(e):
            by_key.setdefault(key, {})[e["entity_id"]] = e

    queued = 0
    seen_pairs: set[tuple[str, str]] = set()
    for key, uniq in by_key.items():
        if len(uniq) < 2:
            continue
        with_cnpj = [m for m in uniq.values() if m.get("cnpj_roots")]
        without = [m for m in uniq.values() if not m.get("cnpj_roots")]
        if not with_cnpj or not without:
            continue  # both sides identified, or neither — no CNPJ-split to repair
        # The survivor is the curated brand when there is one: it carries the analyst's
        # display name and industries, and the discovered twin carries only a CNPJ.
        curated = [m for m in without if m.get("confidence") == "curated"] or without
        leader = min(curated, key=lambda m: m["entity_id"])
        for eid, m in uniq.items():
            if eid == leader["entity_id"]:
                continue
            if m.get("canonical_id") and m["canonical_id"] != eid:
                continue  # already merged under something
            pair = (eid, leader["entity_id"])
            if pair in seen_pairs:   # an entity can match a twin under several of its names
                continue
            seen_pairs.add(pair)
            rid = propose_review(
                "group_merge",
                key=f"{eid}->{leader['entity_id']}",
                entity_id=eid,
                target_id=leader["entity_id"],
                reason=f"same normalized name ({' '.join(sorted(key))}), only one side has a CNPJ",
                hint=" ".join(sorted(key)),
                confidence="fuzzy",
                table=t,
            )
            if rid:
                queued += 1
    return queued


# --- Industry taxonomy (ADR 002 Phase B) --------------------------------------
# Canonical modules under the "financial-services" umbrella. Slug -> display +
# provisional pricing tier (NOT final — set from measured volume/concentration).
# Stored as IND#<slug> items so the taxonomy is editable without a redeploy.
INDUSTRIES: dict[str, dict[str, str]] = {
    "banking": {"display_name": "Banking", "tier": "premium"},
    "investment-banking": {"display_name": "Investment Banking", "tier": "premium"},
    "insurance": {"display_name": "Insurance", "tier": "mid"},
    "asset-management": {"display_name": "Asset Management", "tier": "mid"},
    "wealth-management": {"display_name": "Wealth Management", "tier": "mid"},
    "private-markets": {"display_name": "Private Markets (VC/PE)", "tier": "premium"},
    "fintech": {"display_name": "Fintech", "tier": "entry"},
    "financial-data-analytics": {"display_name": "Financial Data & Analytics", "tier": "mid"},
    "advisory": {"display_name": "Advisory", "tier": "entry"},
    "crypto": {"display_name": "Crypto & Digital Assets", "tier": "mid"},
    "consorcio": {"display_name": "Consórcios", "tier": "entry"},
    "betting": {"display_name": "Betting & iGaming", "tier": "mid"},
    "real-estate-funds": {"display_name": "Fundos Imobiliários (FIIs)", "tier": "mid"},
    "agri-funds": {"display_name": "Fundos do Agro (FIAGRO)", "tier": "mid"},
    "acquiring": {"display_name": "Adquirência (Maquininhas)", "tier": "mid"},
    # Closed pension funds (EFPCs) — PREVIC-regulated (like insurance is SUSEP-regulated).
    "closed-pension": {"display_name": "Previdência Fechada (EFPCs)", "tier": "premium"},
    # Securitization & credit — securitizadoras, FIDC/CRI/CRA, receivables registradoras,
    # credit originators (SCDs, retailers/embedded finance). CVM + BCB regulated.
    "securitization": {"display_name": "Securitização & Crédito", "tier": "premium"},
    # #434: software and online services for tax and bookkeeping (Thomson Reuters/Domínio, Omie,
    # Qive…). Audit and tax FIRMS stay in "advisory". Not offered yet (NOT_READY_INDUSTRIES).
    "tax-accounting-tech": {"display_name": "Tecnologia Fiscal e Contábil", "tier": "mid"},
}
_PARENT_SECTOR = "financial-services"

# License class -> industry, SAFE subset only (unambiguous). Others (Corretora/
# DTVM, Leasing, Cooperativa, …) are left for review — they don't map 1:1.
LICENSE_INDUSTRY: dict[str, str] = {
    "Instituição de Pagamento": "fintech",
    "Crédito Direto (SCD)": "fintech",
    "Empréstimo P2P (SEP)": "fintech",
    "Financeira (SCFI)": "fintech",
    "Microcrédito (SCMEPP)": "fintech",
    "Banco": "banking",
}


# #103: regulated-registry license classes → industry. Non-fintech entrants
# (SUSEP insurers, SPA bookmakers, PREVIC EFPCs) carry an unambiguous supervised
# class, so they are a SAFE auto-tag too — no curator round-trip needed.
REGULATED_LICENSE_INDUSTRY: dict[str, str] = {
    # SPA / Ministério da Fazenda — authorized betting operators
    "Casa de apostas (SPA/MF)": "betting",
    # PREVIC — closed (occupational) pension entities
    "EFPC (previdência complementar fechada)": "closed-pension",
    # SUSEP — every supervised class competes in the insurance market (the /seguros vertical)
    "Seguradora": "insurance",
    "Seguradora (vida/previdência)": "insurance",
    "Seguradora (saúde)": "insurance",
    "Resseguradora": "insurance",
    "Capitalização": "insurance",
    "Previdência aberta (EAPC)": "insurance",
}


def classify_industries(entrant: dict[str, Any]) -> tuple[list[str], bool]:
    """Auto-tag the SAFE case only. Returns (industries, needs_review):
    a clear license (or an explicit, valid ``industry`` from a structured registry) →
    its industry; anything ambiguous → ([], needs_review=True) so a curator assigns it
    (reuses the step-5 review queue)."""
    # An explicit industry from a structured source (e.g. CVM cadastro) is authoritative.
    explicit = str(entrant.get("industry") or "").strip().lower()
    if explicit and explicit in INDUSTRIES:
        return [explicit], False
    lic = str(entrant.get("license_class") or "").strip()
    if lic in LICENSE_INDUSTRY:
        return [LICENSE_INDUSTRY[lic]], False
    if lic in REGULATED_LICENSE_INDUSTRY:  # #103: non-fintech supervised classes
        return [REGULATED_LICENSE_INDUSTRY[lic]], False
    if entrant.get("is_fintech"):
        return ["fintech"], False
    return [], True  # unknown/ambiguous — propose for review


def set_industries(
    entity_id: str, industries: Iterable[str], table: Any | None = None,
    *, source: str = "curated",
) -> bool:
    """Assign an entity's industry module(s) and clear its needs_review flag —
    the review-queue action for an entrant we couldn't auto-classify. Returns
    True if the entity existed and was updated."""
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return False
    inds = sorted({str(i).strip().lower() for i in industries if str(i).strip()})
    # ADR 018 Phase 2: an automated write must not demote a curated/fixture industry set.
    if not _may_write(ent, "industries", source):
        _log(entity_id, "blocked", source,
             {"field": "industries", "attempted": inds,
              "held_by": (ent.get("_prov") or {}).get("industries", {}).get("source")})
        return False
    if inds:
        ent["industries"] = inds
    else:
        ent.pop("industries", None)
    ent["needs_review"] = False
    _stamp(ent, ["industries"], source)  # ADR 018
    t.put_item(Item=ent)
    _log(entity_id, "set_industries", source, {"new": inds})
    return True


def _would_cycle(entity_id: str, parent: str, table: Any | None = None) -> bool:
    """True if pointing `entity_id` at `parent` would close a parent loop (ADR 017).

    Walks up from the proposed parent; if we come back to `entity_id` the link is a cycle.
    Bounded by a hop cap so an ALREADY-corrupt graph can't hang the caller.
    """
    if parent == entity_id:
        return True
    seen = {entity_id}
    cur = parent
    for _ in range(32):
        if cur in seen:   # revisiting ANY node means the chain closes on itself
            return True
        seen.add(cur)
        nxt = (get_entity(cur, table=table) or {}).get("parent")
        if not nxt:
            return False
        cur = str(nxt)
    return True  # depth cap hit: treat an unresolvable chain as unsafe


def set_parent(entity_id: str, parent: str | None, table: Any | None = None,
               *, source: str = "curated") -> bool:
    """Link a sub-entity to its tier-1 conglomerate parent (ADR 017), or clear it with
    ``parent=None``. Returns True if the entity existed and was updated."""
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return False
    if not _may_write(ent, "parent", source):  # ADR 018 Phase 2
        _log(entity_id, "blocked", source, {"field": "parent", "attempted": parent})
        return False
    if parent and _would_cycle(entity_id, str(parent), table=t):
        # A parent cycle makes the ADR-017 group a closed loop: every consumer that walks
        # parent->children (feed `groups`, the v2 industry slice, any rollup) either spins or
        # silently truncates, and the "tier-1 opt-in" toggle folds a group into itself. The
        # live registry sits one write away from this — `zurich`->`zurich_seguros` and
        # `allianz`->`allianz_seguros` already exist, so linking the arm back to the brand
        # would close the loop. Refuse and journal rather than write a corrupt graph.
        _log(entity_id, "blocked", source, {"field": "parent", "attempted": parent,
                                            "reason": "cycle"})
        return False
    if parent:
        ent["parent"] = str(parent)
    else:
        ent.pop("parent", None)
    _stamp(ent, ["parent"], source)  # ADR 018
    t.put_item(Item=ent)
    _log(entity_id, "set_parent", source, {"parent": parent})
    return True


def set_canonical_id(entity_id: str, canonical_id: str | None, table: Any | None = None,
                     *, source: str = "curated") -> bool:
    """Record that `entity_id` is a DUPLICATE of `canonical_id` — the same legal entity held
    twice under two id conventions — or clear it with ``canonical_id=None``.

    Not the same as `set_parent`: a parent relates two different legal entities inside one
    corporate group (ADR 017), while this says "these two rows are one company". Consumers
    collapse the duplicate into the canonical id, so the merge has an actual effect on the
    feed instead of being recorded and ignored.

    Refuses to point an entity at a MISSING target or to close a canonical loop; both would
    leave a card attributed to an id nothing can resolve.
    """
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return False
    if not _may_write(ent, "canonical_id", source):  # ADR 018 Phase 2
        _log(entity_id, "blocked", source, {"field": "canonical_id", "attempted": canonical_id})
        return False
    if canonical_id:
        target = str(canonical_id)
        if not get_entity(target, table=t):
            _log(entity_id, "blocked", source, {"field": "canonical_id", "attempted": target,
                                                "reason": "missing_target"})
            return False
        seen, cur = {entity_id}, target
        for _ in range(32):
            if cur in seen:
                _log(entity_id, "blocked", source, {"field": "canonical_id",
                                                    "attempted": target, "reason": "cycle"})
                return False
            seen.add(cur)
            nxt = (get_entity(cur, table=t) or {}).get("canonical_id")
            if not nxt or str(nxt) == cur:
                break
            cur = str(nxt)
        ent["canonical_id"] = target
    else:
        ent["canonical_id"] = entity_id   # put_entity's default: its own id = not merged
    _stamp(ent, ["canonical_id"], source)  # ADR 018
    t.put_item(Item=ent)
    _log(entity_id, "set_canonical_id", source, {"canonical_id": canonical_id})
    return True


def children_of(parent_id: str, table: Any | None = None) -> list[str]:
    """Entity ids whose `parent` is `parent_id` (ADR 017 corporate group). Drives the
    tier-1 opt-in toggle — folding a conglomerate's lower-industry lines back in."""
    pid = str(parent_id)
    return sorted(
        e["entity_id"]
        for e in _scan_type(_table(table), "entity")
        if e.get("entity_id") and e.get("parent") == pid
    )


def entity_industry_map(table: Any | None = None) -> dict[str, list[str]]:
    """{entity_id: [industry slugs]} for every tracked entity. Used downstream
    (feed builder) to attribute narrative volume to industry modules without a
    second registry scan per narrative."""
    out: dict[str, list[str]] = {}
    for e in _scan_type(_table(table), "entity"):
        eid = e.get("entity_id")
        if eid:
            out[eid] = list(e.get("industries") or [])
    return out


# News search terms are DERIVED from the registry (the single source of truth for
# the tracked-entity set) so the news watchlist can never drift out of sync with
# it again (the C6/PicPay false-silence root cause). The query phrase defaults to a
# cleaned display_name; a few brands whose bare form is ambiguous or an awkward
# query get a curated override (a precise phrase that Google News + the headline
# phrase-match resolve cleanly). New entities auto-inherit the default.
NEWS_TERM_OVERRIDES: dict[str, str] = {
    "pagseguro": "PagBank",
    "inter": "Banco Inter",
    # The press names the listed entity "XP Inc." — "XP Investimentos" as an exact
    # phrase returns nothing (missed its Q2 earnings); bare "XP" is ambiguous.
    "xp": "XP Inc",
    "itau": "Itaú Unibanco",
    "santander": "Santander Brasil",
    # The full legal name "Caixa Econômica Federal" is too precise to match
    # headlines (0 results); bare "Caixa" is the common word (cashbox) and is
    # dropped in free-text. "Caixa Econômica" is the phrase the press actually uses.
    "caixa": "Caixa Econômica",
    # EFPCs + securitizadoras: disambiguated queries (bare PREVI/VALIA/CERC are common
    # words → the query adds context so the press coverage is the right subject).
    "previ": "Previ previdência", "petros": "Fundação Petros", "funcef": "Funcef Caixa",
    "valia": "Valia previdência", "opea_sec": "Opea Securitizadora",
    "true_sec": "True Securitizadora", "virgo_sec": "Virgo Securitizadora",
    "cerc": "CERC recebíveis",
}


def _clean_news_term(display_name: str | None) -> str:
    """First brand segment of a display_name as a clean query phrase.

    "Nubank / Nu Holdings" -> "Nubank"; "InfinitePay (CloudWalk)" -> "InfinitePay".
    """
    term = str(display_name or "").split("/")[0]
    term = re.sub(r"\(.*?\)", "", term)  # drop parentheticals
    return re.sub(r"\s+", " ", term).strip()


def news_query_term(
    entity_id: str | None, display_name: str | None, *, stored: str | None = None
) -> str:
    """Best Google-News query phrase for an entity.

    Precedence: the registry's own ``news_term`` (``stored`` — API-editable data)
    → the code override map (seed/fallback) → a cleaned display_name → the id.
    """
    return (
        stored
        or NEWS_TERM_OVERRIDES.get(str(entity_id or ""))
        or _clean_news_term(display_name)
        or str(entity_id or "")
    )


def news_terms(table: Any | None = None, *, trusted_only: bool = True,
               industry: str | None = None) -> list[str]:
    """Derive news search phrases for tracked entities from the registry (``industry``: only the
    entities tagged with that slug).

    Only *trusted* entities (curated or human-vetted ``news_safe``) are included by
    default — the same gate that lets a bare brand resolve in free-text — so an
    unvetted auto-created entrant is not news-searched until promoted, and a newly
    curated/promoted entity joins automatically. Sorted, de-duplicated (case-fold).
    """
    out: list[str] = []
    seen: set[str] = set()
    for e in _scan_type(_table(table), "entity"):
        if not e.get("active", True):
            continue
        if industry and industry not in (e.get("industries") or []):
            continue
        # Structured-only entities (news_search=False) are excluded from the news
        # query set — their identity comes from a structured source (fatos_term).
        if e.get("news_search", True) is False:
            continue
        if trusted_only and not (
            e.get("confidence") == "curated" or e.get("news_safe")
        ):
            continue
        term = news_query_term(
            e.get("entity_id"), e.get("display_name"), stored=e.get("news_term")
        )
        key = term.lower()
        if term and key not in seen:
            seen.add(key)
            out.append(term)
    return sorted(out)


def news_excludes(table: Any | None = None) -> dict[str, list[str]]:
    """``{news_term_lower: [disqualifying phrase, ...]}`` for headline matching.

    #135 mode 2: word-boundary matching fixes a short name swallowing a longer word,
    but it cannot separate two real things that share a whole-word brand. That needs
    curation, not a string rule — so the disqualifying phrases are registry data
    (API-editable, same as ``news_term``/``ambiguous_tokens``), keyed by the search
    term the ingester actually matches on rather than by entity_id.

    Keyed on the term (not the id) because several entities can share one term
    (``neon`` and ``neon-corretora`` both search "Neon"); their exclusions merge, which
    is the safe direction — an exclusion suppresses a mis-attribution, so over-applying
    it costs a little recall, while under-applying it ships a wrong attribution.
    """
    out: dict[str, list[str]] = {}
    for e in _scan_type(_table(table), "entity"):
        if not e.get("active", True):
            continue
        excl = [str(x).strip() for x in (e.get("news_exclude") or []) if str(x).strip()]
        if not excl:
            continue
        term = news_query_term(
            e.get("entity_id"), e.get("display_name"), stored=e.get("news_term")
        )
        if not term:
            continue
        merged = set(out.get(term.lower()) or []) | set(excl)
        out[term.lower()] = sorted(merged)
    return out


def fatos_terms(table: Any | None = None, *, trusted_only: bool = True) -> list[str]:
    """Derive CVM material-fact (Fato Relevante) issuer-name phrases from the
    registry — the STRUCTURED lens for B3-listed entities.

    Only entities with an explicit ``fatos_term`` (set for listed issuers) are
    included, so an entity resolves from its filing rather than a fragile news
    headline (and a place-name brand like "Porto Seguro" stops depending on news).
    Mirrors :func:`news_terms`' trust gate. Sorted, de-duplicated (case-fold)."""
    out: list[str] = []
    seen: set[str] = set()
    for e in _scan_type(_table(table), "entity"):
        if not e.get("active", True):
            continue
        term = str(e.get("fatos_term") or "").strip()
        if not term:
            continue
        if trusted_only and not (
            e.get("confidence") == "curated" or e.get("news_safe")
        ):
            continue
        key = term.lower()
        if key not in seen:
            seen.add(key)
            out.append(term)
    return sorted(out)


def seed_industries(table: Any | None = None) -> int:
    """Write the canonical IND# taxonomy items. Idempotent."""
    t = _table(table)
    for slug, meta in INDUSTRIES.items():
        t.put_item(
            Item={
                "pk": f"IND#{slug}",
                "type": "industry",
                "slug": slug,
                "display_name": meta["display_name"],
                "parent": _PARENT_SECTOR,
                "tier": meta["tier"],
            }
        )
    return len(INDUSTRIES)


def industry_rollup(table: Any | None = None) -> dict[str, dict[str, Any]]:
    """Per-industry CONCENTRATION measurement: distinct tracked entities per
    industry (few players = concentrated = premium). One input to data-driven
    pricing; the other (signal/narrative volume) is measured downstream from
    narratives. Untagged entities count under '_unclassified'."""
    rollup: dict[str, dict[str, Any]] = {
        slug: {"display_name": meta["display_name"], "tier": meta["tier"], "entities": 0}
        for slug, meta in INDUSTRIES.items()
    }
    rollup["_unclassified"] = {"display_name": "(unclassified)", "tier": None, "entities": 0}
    for e in _scan_type(_table(table), "entity"):
        inds = e.get("industries") or []
        if not inds:
            rollup["_unclassified"]["entities"] += 1
        for slug in inds:
            rollup.setdefault(
                slug, {"display_name": slug, "tier": None, "entities": 0}
            )["entities"] += 1
    return rollup


def _seed_ambiguous_tokens(aliases: Iterable[str]) -> list[str]:
    """This entity's bare tokens that are common words (its ⊆ of AMBIGUOUS_TOKENS).

    Migration source for the per-entity ``ambiguous_tokens`` field — reads the
    hardcoded AMBIGUOUS_TOKENS set once, at seed time, so it becomes registry data.
    Only the actual common-word token is captured (STONE), not the entity's other
    distinctive single-token aliases (STONECO, STNE).
    """
    from src.synth.entities import AMBIGUOUS_TOKENS

    out: set[str] = set()
    for a in aliases:
        s = str(a).upper().strip()
        if not s:
            continue
        # A ticker symbol (TICKER:XP) is itself a bare token — its symbol can be a
        # common word (XP), so unwrap it before the common-word check.
        tok = s.split(":", 1)[1] if s.startswith("TICKER:") else s
        if tok and " " not in tok and tok in AMBIGUOUS_TOKENS:
            out.add(tok)
    return sorted(out)


def seed(table: Any | None = None) -> int:
    """Populate the registry from the curated ENTITY_ALIASES (confidence=curated)
    and the canonical IND# taxonomy, with curated entity→industry tags. Also seeds
    the per-entity SEARCH curation (news_term, ambiguous) from the code fixtures —
    after which the registry, not the code, is authoritative (API-editable)."""
    from src.synth.entities import ENTITY_ALIASES, ENTITY_INDUSTRIES
    from src.synth.synthesize import ENTITY_LABELS

    t = _table(table)
    seed_industries(table=t)
    count = 0
    for entity_id, aliases in ENTITY_ALIASES.items():
        names: list[str] = []
        ticker: str | None = None
        for alias in aliases:
            if str(alias).upper().startswith("TICKER:"):
                ticker = str(alias).split(":", 1)[1]
                names.append(ticker)
            else:
                names.append(str(alias))
        display_name = ENTITY_LABELS.get(entity_id, entity_id.replace("_", " ").title())
        put_entity(
            entity_id,
            display_name,
            names,
            alias_forms=list(aliases),  # exact curated forms for substring matching
            ticker=ticker,
            industries=ENTITY_INDUSTRIES.get(entity_id),
            confidence="curated",
            news_term=news_query_term(entity_id, display_name),
            ambiguous_tokens=_seed_ambiguous_tokens(aliases),
            source="fixture",  # ADR 018: the code seed is the strongest provenance
            table=t,
        )
        count += 1
    return count


def backfill_curation(table: Any | None = None, *, force: bool = False) -> int:
    """Non-destructive migration: set news_term + ambiguous on EXISTING entities
    without a full reseed, so runtime-set fields (news_safe, accumulated aliases,
    industry assignments) are preserved. Idempotent. Returns entities updated.

    ``force`` re-derives both fields from code (ignoring stored values) — a
    "resync from code" after the seed logic changes; without it, an already-set
    field is left as-is (so a human/API edit is never clobbered)."""
    t = _table(table)
    updated = 0
    for e in _scan_type(t, "entity"):
        eid = e.get("entity_id")
        if not eid:
            continue
        alias_forms = e.get("alias_forms") or e.get("aliases") or []
        stored_term = None if force else e.get("news_term")
        news_term = news_query_term(eid, e.get("display_name"), stored=stored_term)
        toks = e.get("ambiguous_tokens")
        if toks is None or force:
            toks = _seed_ambiguous_tokens(alias_forms)
        changed = e.get("news_term") != news_term or e.get("ambiguous_tokens") != toks
        if changed:
            e["news_term"] = news_term
            e["ambiguous_tokens"] = list(toks)
            e["ambiguous"] = bool(toks)
            t.put_item(Item=e)
            updated += 1
    return updated


# Cached maps for resolve_entities, built in ONE scan and reused per Lambda
# execution env: {entity_id: [raw alias forms]} and {entity_id: trusted_for_free_text}.
# "Trusted" = a curated entity OR one a human promoted (news_safe) — governs whether
# a bare single-token alias may resolve from free-text (news/DOU); see ADR 002.
_ALIAS_MAP_CACHE: dict[str, list[str]] | None = None
_TRUST_MAP_CACHE: dict[str, bool] | None = None
_AMBIG_TOKENS_CACHE: set[str] | None = None
_CNPJ_ROOT_CACHE: dict[str, str] | None = None
# {merged twin -> surviving id} from `canonical_id` (chains followed, cycles dropped) —
# filled by the same scan; see `load_canonical_map`.
_CANON_CACHE: dict[str, str] | None = None
_VEHICLE_CACHE: frozenset[str] | None = None  # #416: fund vehicles, off the same scan


def _follow_canonical(raw: dict[str, str]) -> dict[str, str]:
    """{twin: survivor} from raw {entity_id: canonical_id} pairs. Mirrors
    `feed_builder._canonical_map`: chains collapse to their end, a cycle is dropped."""
    out: dict[str, str] = {}
    for eid, target in raw.items():
        seen, cur = {eid}, target
        while cur in raw and cur not in seen:
            seen.add(cur)
            cur = raw[cur]
        if cur not in seen:
            out[eid] = cur
    return out


def _load_maps(
    table: Any | None = None, force: bool = False
) -> tuple[dict[str, list[str]], dict[str, bool], set[str], dict[str, str]]:
    global _ALIAS_MAP_CACHE, _TRUST_MAP_CACHE, _AMBIG_TOKENS_CACHE, _CNPJ_ROOT_CACHE
    global _CANON_CACHE, _VEHICLE_CACHE
    if (
        _ALIAS_MAP_CACHE is not None
        and _TRUST_MAP_CACHE is not None
        and _AMBIG_TOKENS_CACHE is not None
        and _CNPJ_ROOT_CACHE is not None
        and _CANON_CACHE is not None
        and _VEHICLE_CACHE is not None
        and not force
    ):
        return _ALIAS_MAP_CACHE, _TRUST_MAP_CACHE, _AMBIG_TOKENS_CACHE, _CNPJ_ROOT_CACHE
    t = _table(table)
    aliases: dict[str, list[str]] = {}
    trust: dict[str, bool] = {}
    ambig: set[str] = set()
    roots: dict[str, str] = {}
    root_owners: dict[str, set[str]] = {}
    merged: dict[str, str] = {}
    vehicles: set[str] = set()
    rows: dict[str, dict[str, Any]] = {}
    kwargs: dict[str, Any] = {}
    while True:
        resp = t.scan(**kwargs)
        for it in resp.get("Items", []):
            if it.get("type") == "entity" and it.get("entity_id"):
                eid = it["entity_id"]
                rows[eid] = it
                forms = list(it.get("alias_forms") or it.get("aliases") or [])
                aliases[eid] = forms
                trust[eid] = it.get("confidence") == "curated" or bool(it.get("news_safe"))
                cid = it.get("canonical_id")
                if cid and str(cid) != eid:
                    merged[eid] = str(cid)
                if _is_vehicle(it):
                    vehicles.add(eid)
                # The entity's own common-word tokens feed the free-text
                # ambiguity set (precise: STONE, not the distinctive STONECO).
                for tok in it.get("ambiguous_tokens") or []:
                    t2 = str(tok).upper().strip()
                    if t2:
                        ambig.add(t2)
                # #149 — CNPJ root -> entity, off the SAME scan (no extra read).
                for raw in it.get("cnpj_roots") or []:
                    root = "".join(c for c in str(raw) if c.isdigit())[:8]
                    if len(root) == 8:
                        root_owners.setdefault(root, set()).add(eid)
        start = resp.get("LastEvaluatedKey")
        if not start:
            break
        kwargs["ExclusiveStartKey"] = start
    # #428: whatever the stored row says, a subsidiary does not match on its parent's bare
    # name ("Itaú" is not Itaú Consórcio). Group news reaches it through the parent link.
    for eid, it in rows.items():
        pid = str(it.get("parent") or "")
        if not pid or merged.get(pid, pid) == merged.get(eid, eid):
            continue
        borrowed = parent_brands(it, rows.get(pid), rows.get(merged.get(pid, "")), forms=aliases[eid])
        if borrowed:
            aliases[eid] = [f for f in aliases[eid] if f not in borrowed]
    # A root claimed by more than one entity is ambiguous evidence, which is not
    # evidence: drop it rather than pick. (Measured 2026-09-20: 1,686 roots across
    # 1,824 entities, zero contested — so this is a guard, not a filter.)
    roots = {r: next(iter(owners)) for r, owners in root_owners.items() if len(owners) == 1}
    _ALIAS_MAP_CACHE, _TRUST_MAP_CACHE, _AMBIG_TOKENS_CACHE, _CNPJ_ROOT_CACHE = (
        aliases, trust, ambig, roots)
    _CANON_CACHE = _follow_canonical(merged)
    _VEHICLE_CACHE = frozenset(vehicles)
    return aliases, trust, ambig, roots


def load_alias_map(table: Any | None = None, force: bool = False) -> dict[str, list[str]]:
    """Return {entity_id: raw alias forms} from the registry (cached)."""
    return _load_maps(table, force)[0]


def load_canonical_map(table: Any | None = None, force: bool = False) -> dict[str, str]:
    """Return {merged twin: surviving id} from the registry's ``canonical_id`` (cached,
    same scan as the aliases).

    #377 — a merge recorded with ``set_canonical_id`` (``itau-unibanco`` -> ``itau``,
    ``pan`` -> ``banco_pan``) keeps the twin's ALIAS#/CNPJ# rows, so name and CNPJ lookups
    still answer with the twin and narratives — then framework theses — are minted under
    it. Resolution consumers fold their output through this map; the registry-level
    ``resolve_by_*`` lookups stay raw (they answer "which row owns this key").
    """
    _load_maps(table, force)
    return dict(_CANON_CACHE or {})


def load_vehicle_ids(table: Any | None = None, force: bool = False) -> frozenset[str]:
    """Ids of the FII/FIAGRO fund vehicles (cached, same scan as the aliases). #416: a fund is
    identified by CNPJ, ticker or full name, never by one loose word of its name."""
    _load_maps(table, force)
    return _VEHICLE_CACHE or frozenset()


def load_trust_map(table: Any | None = None, force: bool = False) -> dict[str, bool]:
    """Return {entity_id: trusted-for-free-text}. Trusted iff curated or news_safe."""
    return _load_maps(table, force)[1]


def load_cnpj_root_map(table: Any | None = None, force: bool = False) -> dict[str, str]:
    """Return {cnpj_root8: entity_id} from the registry (cached, same scan as the aliases).

    #149 — CNPJ is exact evidence where a name is a guess. COSIF writes ``BCO DO BRASIL
    S.A.``; the alias map carries ``BANCO DO BRASIL``, so the country's largest bank did not
    resolve at all from the monthly balancete.
    """
    return _load_maps(table, force)[3]


def load_ambiguous_tokens(table: Any | None = None, force: bool = False) -> set[str]:
    """Return the set of bare tokens that are common words (registry-flagged
    ``ambiguous`` entities) — the free-text resolution guardrail as registry data
    rather than the hardcoded AMBIGUOUS_TOKENS set."""
    return _load_maps(table, force)[2]


def set_news_safe(entity_id: str, value: bool = True, table: Any | None = None) -> bool:
    """Promote (or demote) an entity so its bare single-token brand may resolve
    from free-text news/DOU — the review-queue action for a vetted new entity.
    Returns True if the entity existed and was updated."""
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return False
    ent["news_safe"] = bool(value)
    t.put_item(Item=ent)
    return True


def set_ambiguous_tokens(entity_id: str, tokens: Iterable[str],
                         table: Any | None = None) -> bool:
    """Mark this entity's bare tokens as common words, so they no longer resolve an
    entity from free text on their own (`load_ambiguous_tokens` reads these).

    The counterpart of `set_news_safe`: that one PROMOTES a bare brand to resolve
    from news, this one DEMOTES one that never should have. Both exist because the
    registry, not the code, is authoritative — the built-in AMBIGUOUS_TOKENS is a
    seed, not the live set.

    Note these entities are real, licensed institutions (Banco Sistema, OM DTVM,
    BR Consórcios) — it is only their SHORT alias that is non-identifying. Marking
    the token must never imply deleting or deactivating the entity.

    Returns True if the entity existed and was updated.
    """
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return False
    toks = sorted({
        str(a).upper().strip() for a in (tokens or ()) if str(a).strip()
    })
    ent["ambiguous_tokens"] = toks
    t.put_item(Item=ent)
    return True


def clear_cache() -> None:
    global _ALIAS_MAP_CACHE, _TRUST_MAP_CACHE, _AMBIG_TOKENS_CACHE, _ROLE_MAP_CACHE
    global _CNPJ_ROOT_CACHE, _CANON_CACHE, _VEHICLE_CACHE, _SUBENTITY_CACHE
    _ALIAS_MAP_CACHE = None
    _TRUST_MAP_CACHE = None
    _AMBIG_TOKENS_CACHE = None
    _ROLE_MAP_CACHE = None
    _CNPJ_ROOT_CACHE = None
    _CANON_CACHE = None
    _VEHICLE_CACHE = None
    _SUBENTITY_CACHE = None


# --- Curation CRUD (operator API surface) --------------------------------------
# Primitives for the registry-as-API-product: read/list/create/patch/deactivate
# the ENT# curation records. Aliases are NOT patched here (they need ALIAS#
# reindexing) — use accumulate_aliases via the dedicated aliases endpoint.

# Fields an operator may PATCH, with how each is normalized. Protected keys
# (pk, type, entity_id, canonical_id, aliases, alias_forms, cnpj_roots) are never
# writable through the patch path.
_PATCH_STR = frozenset({"display_name", "news_term", "fatos_term", "confidence", "sector", "license_class", "ticker", "ownership", "attribution_role"})
_PATCH_BOOL = frozenset({"news_safe", "active", "news_search"})


def list_entities(
    table: Any | None = None, *, include_inactive: bool = False
) -> list[dict[str, Any]]:
    """All entity curation records, sorted by id (inactive excluded by default)."""
    out = [
        e
        for e in _scan_type(_table(table), "entity")
        if include_inactive or e.get("active", True)
    ]
    out.sort(key=lambda e: str(e.get("entity_id") or ""))
    return out


def update_entity(
    entity_id: str, patch: dict[str, Any], table: Any | None = None
) -> dict[str, Any] | None:
    """Apply a whitelisted partial update to an entity; return it, or None if
    absent. Preserves every field not named in ``patch``. Unknown/protected keys
    are ignored. ``ambiguous_tokens`` also refreshes the ``ambiguous`` flag."""
    t = _table(table)
    ent = get_entity(entity_id, table=t)
    if not ent:
        return None
    for key, val in (patch or {}).items():
        if key in _PATCH_STR:
            if val in (None, ""):
                ent.pop(key, None)
            else:
                ent[key] = str(val)
        elif key in _PATCH_BOOL:
            ent[key] = bool(val)
        elif key == "ambiguous_tokens":
            toks = sorted(
                {
                    str(x).upper().strip()
                    for x in (val or [])
                    if str(x).strip() and " " not in str(x).strip()
                }
            )
            ent["ambiguous_tokens"] = toks
            ent["ambiguous"] = bool(toks)
        elif key == "news_exclude":
            # #135 mode 2 (homonyms): phrases that DISQUALIFY a headline match for
            # this entity. Multi-word allowed (unlike ambiguous_tokens) — a homonym
            # is usually distinguished by a phrase ("NEON 2026", the innovation
            # event, vs. Neon the bank), not a bare token.
            ent["news_exclude"] = sorted(
                {str(x).strip() for x in (val or []) if str(x).strip()}
            )
        elif key == "industries":
            ent["industries"] = sorted(
                {str(i).strip().lower() for i in (val or []) if str(i).strip()}
            )
            ent["needs_review"] = False
        elif key == "controllers":
            ent["controllers"] = [str(c) for c in (val or [])]
        elif key == "certifications":
            ent["certifications"] = sorted(
                {str(c).strip() for c in (val or []) if str(c).strip()}
            )
        elif key == "esg":
            ent["esg"] = _ddb_safe(dict(val)) if val else {}
        elif key == "capital":
            # #143 capital social {value, previous, changed_at, first_seen}.
            ent["capital"] = _ddb_safe(dict(val)) if val else {}
        elif key == "product_radar":
            # #159 CPO Product Radar subject config (see set_product_radar). Empty clears it.
            if val:
                ent["product_radar"] = _ddb_safe(dict(val))
            else:
                ent.pop("product_radar", None)
        elif key == "_prov":
            # ADR 018. Callers pass the WHOLE merged map ({**existing, field: entry}),
            # never a fragment, so this replaces rather than patches. Without this branch
            # a provenance stamp passed to update_entity was silently dropped as an
            # unknown key — set_esg has been writing `esg` with no `_prov["esg"]`, which
            # left the field open to demotion by any later automated write.
            ent["_prov"] = _ddb_safe(dict(val)) if val else {}
        # else: unknown/protected key — ignored
    t.put_item(Item=ent)
    return ent


def deactivate_entity(entity_id: str, table: Any | None = None) -> dict[str, Any] | None:
    """Soft-delete: set active=False (curation is never hard-deleted)."""
    return update_entity(entity_id, {"active": False}, table=table)


if __name__ == "__main__":
    print(f"seeded {seed()} curated entities into {os.environ.get('ONCA_ENTITIES_TABLE', 'onca-entities')}")
