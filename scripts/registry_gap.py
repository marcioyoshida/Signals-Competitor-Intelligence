#!/usr/bin/env python3
"""#394: measure the registry gap in the BCB histories, and apply the reviewed plan.

    AWS_PROFILE=my2027 .venv/bin/python scripts/registry_gap.py [--with-plan] [--out FILE]
    AWS_PROFILE=my2027 .venv/bin/python scripts/registry_gap.py --apply

Measuring is read-only. It rebuilds the #330 map in memory from the stored register
snapshots against today's registry (plus the plan's roots with ``--with-plan``), then counts
the unattributed #334 rate rows and #335 complaint rows per conglomerate leader root, with
the evidence for each: a complaint row already matched by name, a pending discovery review
that owns the root, or a registry name match. Its report is written to ``--out`` (default
under /var/tmp). It reads S3 and the registry; it fetches nothing from BCB.

``--apply`` validates ``config/registry_cnpj_roots.json`` first and writes nothing if any
root is owned by another entity. Then it attaches roots (journaled ``add_cnpj_roots``),
adds the listed aliases, approves the listed discovery reviews and creates the listed
entities (``news_search`` off).
Afterwards run ``scripts/build_entity_history.py`` and the #333/#334/#335/#336 backfills.
No model calls.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ingest import bcb_entity_history as eh  # noqa: E402
from src.ingest import juros_history as jh  # noqa: E402
from src.ingest import reclamacoes_history as rh  # noqa: E402
from src.ingest import registry_gap as rg  # noqa: E402

BUCKET = "onca-digests-668449743071"
PLAN = ROOT / "config" / "registry_cnpj_roots.json"


def _table_env() -> None:
    import boto3
    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        names = boto3.client("dynamodb").list_tables()["TableNames"]
        hits = [n for n in names if n.startswith("OncaPrototypeStack-OncaEntitiesTable")]
        if len(hits) != 1:
            raise SystemExit(f"set ONCA_ENTITIES_TABLE (found {hits})")
        os.environ["ONCA_ENTITIES_TABLE"] = hits[0]


def _reviews(reg) -> dict[str, dict]:
    out = {}
    for r in reg.list_reviews("pending"):
        prof = (r.get("payload") or {}).get("profile") or {}
        if r.get("kind") == "discovery" and prof.get("cnpj_roots"):
            out[r["review_id"]] = prof
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--bucket", default=BUCKET)
    ap.add_argument("--plan", default=str(PLAN))
    ap.add_argument("--with-plan", action="store_true", help="measure as if the plan were applied")
    ap.add_argument("--apply", action="store_true", help="write the plan to the registry")
    ap.add_argument("--out", default="/var/tmp/registry_gap_394.json")
    ap.add_argument("--top", type=int, default=60)
    args = ap.parse_args()

    import boto3
    _table_env()
    from src.synth import entity_registry as reg

    plan = json.loads(Path(args.plan).read_text(encoding="utf-8")) if Path(args.plan).exists() else {}
    ents = reg.list_entities(include_inactive=True)
    root_owner = dict(reg.load_cnpj_root_map(force=True))
    reviews = _reviews(reg)
    alias_owner = {str(it["pk"])[len("ALIAS#"):]: it.get("entity_id") for it in reg._scan_type(reg._table(), "alias")}
    errs = rg.validate(plan, reviews, root_owner, [e["entity_id"] for e in ents],
                       alias_owner, reg.normalize_alias) if plan else []
    if args.apply:
        if not plan or errs:
            print("plan not applied:\n  " + "\n  ".join(errs or ["no plan"]))
            return 1
        return _apply(reg, plan)
    for e in errs:
        print(f"plan error: {e}")

    s3 = boto3.client("s3")
    keys = []
    pag = s3.get_paginator("list_objects_v2")
    for page in pag.paginate(Bucket=args.bucket, Prefix="entity_history/cadastro/"):
        keys += [o["Key"] for o in page.get("Contents", [])]
    quarters = sorted(int(k.rsplit("/", 1)[1].split(".")[0]) for k in keys if k.endswith(".json.gz"))
    snaps = {q: eh.get_snapshot(s3, args.bucket, q) or [] for q in quarters}
    root_map = dict(root_owner)
    if args.with_plan:
        root_map.update(rg.plan_roots(plan, reviews))
    emap = eh.build_map(snaps, root_map, eh.canonical_map(ents))
    print(f"map: {len(quarters)} quarters {quarters[0]}..{quarters[-1]}, roots {len(emap['roots'])}"
          + (" (with plan)" if args.with_plan else ""))

    juros = rh.get_json(s3, args.bucket, jh.SERIES_KEY) or {}
    points = [(c8, p[0]) for by in (juros.get("panel") or {}).values() for c8, pts in by.items() for p in pts]
    comp = rh.get_json(s3, args.bucket, rh.SERIES_KEY) or {}
    rows = []
    for label in comp.get("periods") or []:
        rows += (rh.get_json(s3, args.bucket, f"{rh.PREFIX}{label}.json") or {}).get("rows") or []
    leaders_cache: dict[int, dict] = {}

    def leaders_for(as_of: str) -> dict:
        q = min(eh.quarter_of(as_of), quarters[-1])
        if q not in leaders_cache:
            leaders_cache[q] = rh.conglomerate_leaders(snaps.get(q) or [])
        return leaders_cache[q]

    names: dict[str, list[str]] = {}
    planned_alias = {}
    if args.with_plan:
        for eid, aliases in rg.plan_aliases(plan, reviews).items():
            for a in aliases:
                planned_alias.setdefault(reg.normalize_alias(a), eid)

    def resolve(n: str) -> list[str]:
        if n not in names:
            na = reg.normalize_alias(n)
            names[n] = reg.resolve_by_name(n) or ([planned_alias[na]] if na in planned_alias else [])
        return names[n]

    inds = {e["entity_id"]: list(e.get("industries") or []) for e in ents}
    m = rg.measure(emap, points, rows, leaders_for, resolve, lambda eid: inds.get(eid, []))
    print(f"rates: {m['rates_unattributed']}/{m['rates']} unattributed ({100 * m['rate_share']:.1f}%); "
          f"complaints: {m['complaints_unattributed']}/{m['complaints']} ({100 * m['complaint_share']:.1f}%)")

    # Evidence for each gap leader.
    pairs: dict[str, set] = {}
    for eid, pts in (comp.get("entities") or {}).items():
        for r in pts:
            if r.get("attribution") == "name" and (r.get("leader_cnpj8") or r.get("cnpj8")):
                pairs.setdefault(r.get("leader_cnpj8") or r["cnpj8"], set()).add(eid)
    review_by_root = {rg._root8(c): rid for rid, p in reviews.items() for c in p.get("cnpj_roots") or []}
    by_tokens: dict[tuple, set] = {}
    for e in ents:
        for n in [e.get("display_name"), *(e.get("aliases") or [])]:
            t = tuple(rg.tokens(n))
            if t:
                by_tokens.setdefault(t, set()).add(e["entity_id"])
    for lead, g in m["gap"].items():
        ev = {}
        if lead in pairs:
            ev["complaint_name_match"] = sorted(pairs[lead])
        if lead in review_by_root:
            ev["pending_review"] = review_by_root[lead]
        reg_hits = set()
        for n in g["names"]:
            t = tuple(rg.tokens(n))
            for k in (t, t[:2], t[:1]):
                if k and k in by_tokens:
                    reg_hits |= by_tokens[k]
                    break
        if reg_hits:
            ev["registry_name_match"] = sorted(reg_hits)
        if lead in root_owner:
            ev["owned_by"] = root_owner[lead]
        g["evidence"] = ev
    Path(args.out).write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    for lead, g in list(m["gap"].items())[:args.top]:
        print(f"  {lead:>10} rates {g['rates']:5} complaints {g['complaints']:3}  {g['names'][0][:48]:48}  {g['evidence']}")
    print(f"report: {args.out}")
    return 0


def _apply(reg, plan: dict) -> int:
    added = 0
    for eid, roots in (plan.get("attach") or {}).items():
        got = reg.add_cnpj_roots(eid, roots, source="curated")
        added += len(got)
        print(f"attach {eid}: {got}")
    for eid, forms in (plan.get("aliases") or {}).items():
        print(f"aliases {eid}: {reg.accumulate_aliases(eid, forms, source='curated')}")
    for rid in plan.get("approve_reviews") or []:
        item = reg.resolve_review(rid, "approved", payload={"decided_by": "registry_gap_394"})
        print(f"review {rid}: {(item or {}).get('entity_id') or 'not pending'}")
    for c in plan.get("create") or []:
        prof = {k: c[k] for k in ("entity_id", "display_name", "aliases", "industries", "cnpj_roots") if k in c}
        prof["confidence"] = "curated"
        eid = reg.create_from_profile(prof, source="curated", reason="registry_gap_394")
        print(f"create {c['entity_id']}: {eid}")
    print(f"done: {added} roots attached")
    return 0


if __name__ == "__main__":
    sys.exit(main())
