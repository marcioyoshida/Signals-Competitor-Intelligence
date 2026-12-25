#!/usr/bin/env python3
"""#417 go-live: write the brief and the event score on the stored cards of the last N days.

The trend cards compare a company's scores over 90 days, so switching the scale for new cards only
would read as a fall for everyone. Run this right before turning ONCA_CARD_BRIEF on.

    AWS_PROFILE=... python scripts/card_brief_backfill.py --bucket B            # dry run, aggregates only
    AWS_PROFILE=... python scripts/card_brief_backfill.py --bucket B --apply
    AWS_PROFILE=... python scripts/card_brief_backfill.py --bucket B --rollback --apply

Every card keeps its old score in ``score_v1``; --rollback copies it back. Prints no names.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.synth import card_brief, candidates, entity_registry  # noqa: E402


def keys(s3, bucket, prefix):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        yield from (o["Key"] for o in page.get("Contents") or [] if o["Key"].endswith(".json"))


def rebrief(card, src, meta):
    """The card with its brief, or None when it is not a synthesis card or its sources are gone."""
    ids = card.get("source_ids") or []
    have = [src[i] for i in ids if i in src]
    if card.get("threat_score_note") not in ("estimated_v1", "event_v2") or not have:
        return None
    return card_brief.attach(card, have, meta=meta.get(card.get("entity")))


def undo(card):
    old = card.pop("score_v1", None)
    if not old:
        return None
    card.pop("brief", None)
    card.update(old)
    return card


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--digests", default="lambda-digests/")
    ap.add_argument("--days", type=int, default=91)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    a = ap.parse_args()
    import boto3
    from botocore.config import Config

    s3 = boto3.client("s3", config=Config(max_pool_connections=32))
    get = lambda k: json.loads(s3.get_object(Bucket=a.bucket, Key=k)["Body"].read())  # noqa: E731
    floor = (dt.date.today() - dt.timedelta(days=a.days)).isoformat()
    cards = [k for k in keys(s3, a.bucket, "narratives/") if k.split("/")[1] >= floor]
    n = collections.Counter()
    with ThreadPoolExecutor(24) as ex:
        docs = list(ex.map(get, cards))
        src, meta = {}, {}
        if not a.rollback:
            want = {i for d in docs for i in d.get("source_ids") or []}
            for dig in ex.map(get, [k for k in keys(s3, a.bucket, a.digests) if any(c.isdigit() for c in k)]):
                for s in candidates._collect_signals(dig, min_pl=1e8):
                    i = str(s.get("id") or "")
                    if i in want and (i not in src or s.get("is_new") and not src[i].get("is_new")):
                        src[i] = s
            meta = {e.get("entity_id"): e for e in entity_registry.list_entities()}

        def one(kd):
            k, d = kd
            new = undo(d) if a.rollback else rebrief(d, src, meta)
            if new and a.apply:
                s3.put_object(Bucket=a.bucket, Key=k, ContentType="application/json",
                              Body=json.dumps(new, ensure_ascii=False, indent=2).encode())
            return new
        for new in ex.map(one, zip(cards, docs)):
            n["changed" if new else "left as is"] += 1
            if new and new.get("brief"):
                n["with a why" if new["brief"].get("why") else "without a why"] += 1
    print("APPLIED" if a.apply else "DRY RUN", dict(n))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
