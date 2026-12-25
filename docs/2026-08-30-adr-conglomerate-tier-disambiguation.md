# ADR 017 — Conglomerate multi-tier disambiguation (sub-entities + card-level industry + tier-1 opt-in)

Status: **Concluded (2026-10-28)** — all three phases shipped 2026-08-30. Phase 1
`b707df0` (registry `parent` + `set_parent`/`children_of`, card-level `industries`);
Phase 2 `58303ed` (consórcio source + sub-entity discovery) + `12a5e3d` (news →
sub-entity attribution, #47 closed), later hardened by `d5c10f1` (auto-link FIAGRO
funds) and `75e5130` (orphan sub-entity links + `set_parent` cycle guard); Phase 3
`b1fa441` ("show group" toggle, in `site/index.html` + `v2/app.js`), with
`scope_feed_to_modules` folding a licensed parent's children server-side. Nothing left;
residual attribution misses are curation, not ADR work. Was: ACCEPTED 2026-08-30.
Relates to ADR 016 (distribution tiers), ADR 013
(entity classification attrs), ADR 011 (entity discovery), ADR 005/entities registry.

## Problem

Narratives are consolidated **by entity** (`candidates._cluster_by_entity` fuses all
of an entity's signals across all lenses into one `entity_fusion` card), and a card's
industry is inherited from the **entity's** industry set (`feed_builder` reads
`entity_attrs[e].industries`). That is fine for a single-line player, but large
conglomerates — **Itaú, Bradesco, Banco do Brasil, Caixa** (and BTG, XP) — operate
across every tier: tier-1 banking / investment-banking **and** lower-tier lines like
consórcio and FIAGRO/FII funds. Two failure modes follow:

1. **Leak (over-inclusion).** If the parent is tagged with a lower industry, ALL its
   cards — including tier-1 M&A / results — fuse into that entity and surface in the
   lower-industry view (e.g. a BTG "Tesouro Selic" fund card and its Macro Day appearing
   in the Entry Portal's FIAGRO slice). This is what triggered this ADR.
2. **Under-representation.** If we simply strip the lower industry off the parent (the
   BTG/BB hotfix), the conglomerate's *genuine* lower-industry activity disappears from
   the lower view — because those signals were attributed to the tier-1 parent.

Root insight: **a signal's industry is a property of WHICH ENTITY it is about, not of its
lens.** Lenses are data *sources* (`news`, `regulatory`, `pix`, `funds`…) and are almost
all cross-industry, so industry cannot be derived from the lens. Therefore the unit of
attribution — the entity — is where the disambiguation must happen.

## Decision

Adopt a **three-part** model (chosen over "split fusion by lens", which fails because lens
≠ industry):

### 1. Sub-entity modeling (primary mechanism)
A conglomerate's line of business is its **own entity** with a `parent` link to the
tier-1 entity and a **single lower industry**. Structured, CNPJ-identified filings
(FIAGRO/FII funds, consórcio registrations) attribute to the **sub-entity** by its own
identity; the tier-1 **parent stays tagged tier-1 only** and never carries a lower
industry. Precedent: BTG's FIAGRO funds already exist as their own entities
(`btg-ceres`, `btca11`, …) via discovery — generalize that. A sub-entity fuses only its
own line's signals, so its cards are correctly single-industry and scope cleanly.

- Registry: entities gain an optional **`parent`** field (`ENT#child.parent = "itau"`).
- The parent is discoverable from its children (`children_of(parent)`), enabling the
  tier-1 opt-in below and a "corporate group" rollup.

### 2. Card-level industry provenance (refinement / robustness)
Every feed card carries an explicit **`industries`** array (denormalized: the union of
its entities' registry industries). Scoping (Entry feed fork, per-tenant read boundary,
the dashboard toggles) filters by the **card's** industries, not by re-deriving from the
entity each time. With sub-entities in place a card's `industries` is its sub-entity's
single industry, so scoping is exact. This is the load-bearing primitive both delivery
tiers already lean on — making it explicit on the card future-proofs it.

### 3. Tier-1 opt-in toggle (never permanently hide)
A higher-tier tenant entitled to a conglomerate is entitled to its whole corporate group.
The lower-industry sub-entity cards are **hidden by default** in the tier-1 view (keep the
tier-1 signal clean) but a tenant **may toggle them on** ("show group's consórcio / funds
lines"). Mechanism: the parent↔child link lets the dashboard fold a parent's children's
cards in on demand; entitlement already permits it (the tenant licenses the parent's
tier). This is a *view* preference over already-entitled data, not a second paywall — the
inverse of the Entry Portal, where lower tiers can never see tier-1 (enforced at feed
build, ADR 016).

## Phasing

- **Phase 1 (this ADR's first cut — DONE 2026-08-30):** the durable foundation.
  - Card-level `industries` denormalized onto every feed card; Entry fork + agent scope by
    it (equivalent today, exact once sub-entities land).
  - Registry `parent` field + `set_parent`/`children_of` primitives.
  - Durable cleanup of the runtime FIAGRO-enrich pollution on `btg`/`bb` (the code-level
    brand-match fix `37fb048` already stops recurrence; the fixture already has the
    conglomerates as tier-1 only).
- **Phase 2 (DONE 2026-08-30, `58303ed` + `12a5e3d`):** create the first conglomerate sub-entities (Itaú/Bradesco/BB consórcio +
  fund lines) with `parent` links; route their structured filings to them; verify the
  lower views show the sub-entity, not the parent.
- **Phase 3 (DONE 2026-08-30, `b1fa441`):** the tier-1 opt-in toggle in the SaaS dashboard + a `children_of` rollup;
  entitlement passes through unchanged (group is under the parent's tier).

## Consequences
- Tier-1 views stay clean; lower views gain genuine conglomerate coverage without tier-1
  bleed; nothing entitled is permanently hidden.
- More entities (one per conglomerate line) — acceptable; discovery already does this for
  funds. Sub-entity attribution is only as good as the structured identity (clean for
  CNPJ filings; news about "Itaú's consórcio arm" still resolves to the parent — a known
  residual, same class as the manager==brand note in the FIAGRO memory).
- `parent`/`industries` are additive fields; existing consumers are unaffected.

## Addendum 2026-12-24 — a subsidiary is matched by its own name (#428)

Discovery gave each subsidiary its parent's bare brand as an alias ("ITAÚ" on Itaú Consórcio), so
bank news and fund filings became cards whose subject was the subsidiary. Over 90 days, 604 of 612
stored subsidiary cards cited nothing about the subsidiary.

**Decision.** A subsidiary is matched by its own name or CNPJ. A name belongs to the parent when the
parent answers to it (alias, label or id) and the subsidiary's name merely extends it. A name that is
the subsidiary's own (Bradescard), a full legal name and a fund ticker stay with the subsidiary.

- `entity_registry.parent_brands` is the rule. `put_entity` and `accumulate_aliases` apply it on
  write and `_load_maps` on read, so an old row cannot match on the parent's brand.
- News about a line of business still reaches the one subsidiary in that line ("Itaú … consórcio").
  A fund filing does not: a FIDC of consórcio receivables is about the fund.
- Group events reach a followed subsidiary through the parent link. In the tenant's own feed the
  parent's card carries `group_event_for` and the app labels it "evento do grupo". It gets no
  watchlist boost and no alert.
- Rows are cleaned with `scripts/parent_brand_cleanup.py` (dry run, backup, journal).

## Addendum 2026-12-25 — who a press headline is about (#431)

Three rules in `src/synth/entities.py`, for `source: News` only (official acts keep the plain rule):

1. **Shared names** (`_SHARED_BRANDS`: Cielo, Neon, Stone, XP, Caixa, BB, Nomad, Genial, Previ, Pier, BMG, Bloomberg).
   The bare name counts when three things agree: the word before it is not part of another name ("Sean Stone",
   "Gemini 4 Neon"), nothing points to the other thing (`other`, `after`), and the headline has a second clue
   (a sector word, a place, R$). A full name or ticker still decides alone.
2. **Cited sources.** "…, aponta X", "…, segundo estudo da X", "— X News": X is the source, not the subject. A chief
   executive or director speaks for the company ("diz CEO do X"), so X stays. "Dados da X" in a leak is the news itself.
3. **Solo press cards** carry the one company that every headline names.

A subsidiary whose label is the parent's name plus "Brasil" gives that form to the parent (#428 rule, by data).

Measured over 90 days, 15,557 headlines: 542 company links dropped, 221 added. Of 195 added links read one by one,
194 were right (the other is fixed and tested). To add a shared name, add a row to `_SHARED_BRANDS` and a test, then run
`scripts/press_subject_cleanup.py` and `scripts/card_brief_backfill.py` on the stored cards.

Known limit: a company quoted at the end about itself ("…, diz X") also loses the link.
