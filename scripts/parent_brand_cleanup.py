#!/usr/bin/env python3
"""#428: take the parent's bare brand ("ITAÚ") off its subsidiaries ("Itaú Consórcio").

The rule is entity_registry.parent_brands: only a name the parent answers to and the child's
own name merely extends. The child gets its own name as an alias instead. Dry run by default:

  AWS_PROFILE=... ONCA_ENTITIES_TABLE=... python scripts/parent_brand_cleanup.py
  AWS_PROFILE=... ONCA_ENTITIES_TABLE=... ONCA_CURATION_LOG_TABLE=... \\
      python scripts/parent_brand_cleanup.py --apply --backup <file>

--apply writes the untouched rows to --backup first and journals each change (ADR 018)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.synth import entity_registry as er  # noqa: E402


def plan(entities: list[dict]) -> list[dict]:
    """[{entity_id, parent, strip, kept, add}] for every child that holds its parent's brand."""
    rows = {e["entity_id"]: e for e in entities}

    def canon(eid: str) -> str:
        return str((rows.get(eid) or {}).get("canonical_id") or eid)

    out = []
    for e in entities:
        pid = str(e.get("parent") or "")
        if not pid or canon(pid) == canon(e["entity_id"]):
            continue
        strip = er.parent_brands(e, rows.get(pid), rows.get(canon(pid)))
        if strip:
            out.append({"entity_id": e["entity_id"], "parent": canon(pid), "strip": strip,
                        "kept": [f for f in e.get("alias_forms") or [] if f not in strip],
                        "add": str(e["display_name"])})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup", help="file for the rows as they were (required with --apply)")
    a = ap.parse_args()
    if a.apply and not (a.backup and os.environ.get("ONCA_CURATION_LOG_TABLE")):
        ap.error("--apply needs --backup and ONCA_CURATION_LOG_TABLE (the change must be journaled)")
    ents = er._scan_type(er._table(), "entity")
    todo = plan(ents)
    for p in todo:
        print(f"{p['entity_id'][:40]:42}({p['parent']}) - {p['strip']}  + {p['add']!r}  keeps {p['kept'][:3]}")
    print(f"{len(todo)} subsidiaries")
    if not a.apply:
        return 0
    ids = {p["entity_id"] for p in todo}
    with open(a.backup, "x") as fh:
        json.dump([e for e in ents if e["entity_id"] in ids], fh, ensure_ascii=False, default=str)
    os.environ.setdefault("ONCA_CURATION_ACTOR", "parent_brand_cleanup")
    done = 0
    for p in todo:
        removed = er.strip_aliases(p["entity_id"], p["strip"])
        er.accumulate_aliases(p["entity_id"], [p["add"]], source="curated")
        if removed:
            er._log(p["entity_id"], "strip_aliases", "curated",
                    {"field": "aliases", "removed": removed, "reason": "#428 parent's bare brand"})
            done += 1
    print(f"applied: {done} subsidiaries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
