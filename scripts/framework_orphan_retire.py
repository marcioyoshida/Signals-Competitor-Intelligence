#!/usr/bin/env python3
"""#429: retire the framework notes written from cards that a clean-up has since removed.

The card clean-ups (#416, #428, #430, #431) moved wrong cards to ``ops/backup/issue-*/``. The
framework notes the drafters wrote from those cards stayed in ``swot/curated.json``. A card id is
*gone* when a backup holds it and no live card under ``narratives/`` has that id on any date.

  * a note whose evidence cards are all gone -> retired;
  * a TOWS note that touches a gone card and pairs a SWOT note the belief file no longer holds,
    or a 7S note that touches a gone card (it records no SWOT pairs) -> retired: they are
    syntheses, so one wrong input taints them;
  * a pending proposal whose evidence cards are all gone -> rejected, so it never reaches a panel;
  * a pending review of a note that is now retired ("still valid?") -> approved, which is what
    approving it would do anyway, so it leaves the review queue.

Retirement goes through the frameworks' own lifecycle (a ``retirements`` entry, as an approved
challenge writes); nothing is deleted. --apply copies every store it changes to --backup first.

    AWS_PROFILE=... python scripts/framework_orphan_retire.py --bucket B            # dry run
    AWS_PROFILE=... python scripts/framework_orphan_retire.py --bucket B --apply --backup ops/backup/issue-429-DATE

Prints counts only."""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.synth import swot_store  # noqa: E402

TAG = "issue-429"
DERIVED = ("tows", "seven_s")
PROPOSAL_STORES = ("swot/proposals.json", "swot/seed_proposals.json", "swot/maintenance_proposals.json",
                   "tows/proposals.json",
                   "porter/proposals.json", "pestle/proposals.json", "ansoff/proposals.json",
                   "bcg/proposals.json", "four_corners/proposals.json", "seven_s/proposals.json")


def _evidence(x: dict[str, Any]) -> set[str]:
    ev = x.get("evidence") or ([x["narrative_id"]] if x.get("narrative_id") else [])
    return {str(e) for e in ev if e}


def plan(curated: dict[str, Any], gone: set[str], *, tows_pairs: dict[str, list[str]],
         beliefs: dict[str, set[str] | None]) -> dict[str, str]:
    """{bullet id: reason} for the notes to retire. ``gone``: removed card ids; ``tows_pairs``:
    TOWS note id -> the SWOT note ids it pairs; ``beliefs``: entity -> SWOT note ids its belief
    file holds now (None when there is no file)."""
    retired = {r.get("target_bullet_id") for r in curated.get("retirements", [])}
    out: dict[str, str] = {}
    for b in curated.get("bullets", []):
        bid, ev = b.get("id"), _evidence(b)
        if not bid or bid in retired or not ev:
            continue
        fw = b.get("framework", swot_store.DEFAULT_FRAMEWORK)
        if ev <= gone:
            out[bid] = "evidence removed"
        elif fw in DERIVED and ev & gone:
            if fw == "seven_s":
                out[bid] = "built partly on a removed card"
            else:
                held = beliefs.get(b.get("entity"))
                if held is not None and any(p not in held for p in tows_pairs.get(bid, [])):
                    out[bid] = "pairs a note that rested on a removed card"
    return out


def stale_proposals(store: dict[str, Any], gone: set[str]) -> list[dict[str, Any]]:
    """Pending proposals whose evidence cards are all gone."""
    return [p for p in store.get("proposals", [])
            if p.get("status") == "pending" and _evidence(p) and _evidence(p) <= gone]


def settled_reviews(store: dict[str, Any], retired: set[str]) -> list[dict[str, Any]]:
    """Pending reviews (stale / challenge) of a note that is already retired."""
    return [p for p in store.get("proposals", [])
            if p.get("status") == "pending" and p.get("target_bullet_id") in retired]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup", help="prefix for the untouched stores (required with --apply)")
    a = ap.parse_args()
    if a.apply and not a.backup:
        ap.error("--apply needs --backup")
    import boto3

    s3 = boto3.client("s3")

    def keys(prefix):
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=a.bucket, Prefix=prefix):
            yield from (o["Key"] for o in page.get("Contents") or [])

    def load(key):
        o = s3.get_object(Bucket=a.bucket, Key=key)
        return json.loads(o["Body"].read()), o["ETag"]

    live = {k.split("/")[2][:-5] for k in keys("narratives/") if k.count("/") == 2 and k.endswith(".json")}
    backed = {m.group(1) for k in keys("ops/backup/")
              if (m := re.match(r"ops/backup/issue-[^/]+/narratives/[^/]+/(.+)\.json$", k))}
    gone = backed - live
    curated, etag = load(swot_store.CURATED_KEY)
    tows = load("tows/proposals.json")[0].get("proposals", [])
    pairs = {p["id"]: p.get("paired_beliefs") or [] for p in tows}
    beliefs: dict[str, set[str] | None] = {}
    for ent in {b.get("entity") for b in curated.get("bullets", []) if b.get("framework") == "tows"}:
        try:
            beliefs[ent] = {x["id"] for x in load(f"swot/{ent}.json")[0].get("bullets", [])}
        except Exception:
            beliefs[ent] = None
    todo = plan(curated, gone, tows_pairs=pairs, beliefs=beliefs)
    by_id = {b["id"]: b for b in curated["bullets"]}
    n = collections.Counter((by_id[i].get("framework", "swot"), why) for i, why in todo.items())
    ents = {by_id[i].get("entity") for i in todo}
    retired_after = {r.get("target_bullet_id") for r in curated.get("retirements", [])} | set(todo)
    stores = {k: load(k)[0] for k in PROPOSAL_STORES if _exists(s3, a.bucket, k)}
    stale = {k: stale_proposals(v, gone) for k, v in stores.items()}
    settle = {k: settled_reviews(v, retired_after) for k, v in stores.items()}
    print("APPLY" if a.apply else "DRY RUN", f"{len(gone)} removed card ids; retire {len(todo)} notes "
          f"on {len(ents)} companies:", {f"{f}/{w}": c for (f, w), c in sorted(n.items())})
    print("reject pending proposals:", {k: len(v) for k, v in stale.items() if v})
    print("close reviews of retired notes:", {k: len(v) for k, v in settle.items() if v})
    if not a.apply:
        return 0
    at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    pre = a.backup.strip("/")
    if todo:
        s3.copy_object(Bucket=a.bucket, Key=f"{pre}/{swot_store.CURATED_KEY}",
                       CopySource={"Bucket": a.bucket, "Key": swot_store.CURATED_KEY})
    for bid, why in todo.items():
        curated["retirements"].append({"target_bullet_id": bid, "entity": by_id[bid].get("entity"),
                                       "proposal_id": f"{TAG}:{bid}", "approved_at": at, "reason": f"{TAG}: {why}"})
    if todo:
        curated["generated_at"] = at
        # refuse to overwrite a store the pipeline changed while this ran
        s3.put_object(Bucket=a.bucket, Key=swot_store.CURATED_KEY, IfMatch=etag, ContentType="application/json",
                      CacheControl="no-cache", Body=json.dumps(curated, ensure_ascii=False).encode())
    for key in stores:
        reject = {p["id"] for p in stale[key]}
        close = {p["id"] for p in settle[key]} - reject
        if not reject and not close:
            continue
        store, tag = load(key)
        s3.copy_object(Bucket=a.bucket, Key=f"{pre}/{key}", CopySource={"Bucket": a.bucket, "Key": key})
        for p in store.get("proposals", []):
            if p.get("status") != "pending":
                continue
            if p.get("id") in reject:
                p.update(status="rejected", decided_at=at, decided_by=TAG, reason="evidence removed")
            elif p.get("id") in close:
                p.update(status="approved", decided_at=at, decided_by=TAG, reason="note already retired")
        s3.put_object(Bucket=a.bucket, Key=key, IfMatch=tag, ContentType="application/json",
                      CacheControl="no-cache", Body=json.dumps(store, ensure_ascii=False).encode())
    print("applied")
    return 0


def _exists(s3: Any, bucket: str, key: str) -> bool:
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except Exception:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
