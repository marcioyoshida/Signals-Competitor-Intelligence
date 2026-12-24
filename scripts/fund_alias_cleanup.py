#!/usr/bin/env python3
"""#416: take generic one-word aliases (IMOBILIARIO, PRIME, HIGH) off FII/FIAGRO funds.

A fund's alias is generic when it is one word, not a ticker, and that word also stands in the
names of MIN_SHARED or more registry entities. Dry run by default:

  AWS_PROFILE=... ONCA_ENTITIES_TABLE=... python scripts/fund_alias_cleanup.py
  AWS_PROFILE=... ONCA_ENTITIES_TABLE=... ONCA_CURATION_LOG_TABLE=... \\
      python scripts/fund_alias_cleanup.py --apply --backup <file>

--apply writes the untouched rows to --backup first, strips through entity_registry.strip_aliases
and journals each fund (ADR 018, source "curated"). A fund a curator vetted (trusted) and a fund that
would be left with no name at all are reported and skipped."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.synth import entity_registry as er  # noqa: E402

MIN_SHARED = 4


def _names(e: dict) -> list[str]:
    return [er.normalize_alias(str(f)) for f in
            [e.get("display_name"), *(e.get("alias_forms") or []), *(e.get("aliases") or [])] if f]


def plan(entities: list[dict]) -> list[dict]:
    """[{entity_id, trusted, strip, kept, stuck}] for every fund that holds a generic word."""
    spread: Counter = Counter()
    for e in entities:
        spread.update({w for n in _names(e) for w in re.findall(r"[A-Z0-9]+", n)})
    out = []
    for e in entities:
        if not er._is_vehicle(e):
            continue
        forms = e.get("alias_forms") or []
        strip = sorted({f for f in forms if er._loose_word(f)
                        and spread[er.normalize_alias(f)] >= MIN_SHARED})
        if strip:
            kept = [f for f in forms if f not in strip]
            out.append({"entity_id": e["entity_id"], "strip": strip, "kept": kept,
                        "trusted": e.get("confidence") == "curated" or bool(e.get("news_safe")),
                        "stuck": not kept and not e.get("cnpj_roots")})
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
        print(f"{p['entity_id'][:48]:50}{'trusted ' if p['trusted'] else ''}"
              f"{'STUCK ' if p['stuck'] else ''}- {p['strip']}  keeps {p['kept'][:3]}")
    print(f"{len(todo)} funds, {sum(len(p['strip']) for p in todo)} aliases")
    if not a.apply:
        return 0
    ids = {p["entity_id"] for p in todo}
    with open(a.backup, "x") as fh:
        json.dump([e for e in ents if e["entity_id"] in ids], fh, ensure_ascii=False, default=str)
    os.environ.setdefault("ONCA_CURATION_ACTOR", "fund_alias_cleanup")
    done = 0
    for p in todo:
        if p["stuck"] or p["trusted"]:
            continue
        removed = er.strip_aliases(p["entity_id"], p["strip"])
        if removed:
            er._log(p["entity_id"], "strip_aliases", "curated",
                    {"field": "aliases", "removed": removed, "reason": "#416 generic word"})
            done += 1
    print(f"applied: {done} funds")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
