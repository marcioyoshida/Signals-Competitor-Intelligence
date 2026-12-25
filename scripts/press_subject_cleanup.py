#!/usr/bin/env python3
"""#431: apply the press-subject rules (shared names, cited sources) to the stored cards.

A card is stored with the company it was given that day. For each press card of the last N days:
  * no headline names the card's company any more and nothing else supports it, or the headlines
    are about the other thing with that name -> the card moves to the backup prefix;
  * otherwise the headlines that do not name it leave the card (its filings stay);
  * a solo card without a company whose seed, or every headline, names one -> it gets that company.
Run card_brief_backfill.py --apply afterwards, then Threads and FeedBuilder once.

    AWS_PROFILE=... ONCA_ENTITIES_TABLE=... python scripts/press_subject_cleanup.py --bucket B
    ... --apply --backup ops/backup/issue-431-DATE

Prints aggregates only. The untouched copy of every changed card stays under --backup."""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import multiprocessing
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.synth import entities  # noqa: E402

KINDS = ("entity_fusion", "news_corroborated", "competitor:news")


# Companies whose stored text tells the story of the other thing with that name: a filing on the
# same card does not save it.
OTHER_THING = frozenset({"cielo"})


def decide(card: dict, news: dict[str, set[str]], cited: frozenset[str] | set[str] = frozenset()) -> tuple[str, dict | None]:
    """('move' | 'trim' | 'name' | 'keep', the new card). ``news``: headline id -> companies it
    names; ``cited``: headlines that only quote the company ("…, diz Cielo")."""
    ids = card.get("source_ids") or []
    known = [i for i in ids if i in news]
    # A card keeps the id it was stored with; the headline gives the id that survived a merge.
    entity = next(iter(entities.canonical_ids([card["entity"]])), None) if card.get("entity") else None
    if card.get("kind") not in KINDS or not known:
        return "keep", None
    if not entity:
        # as candidates._card_entity: the seed's only company, else the only one every headline names
        # (the other sources of such a card are Pix figures, which name no one)
        common = news.get(ids[0]) or set()
        if len(common) != 1:
            common = set.intersection(*(news[i] for i in known))
        if card["kind"] != "competitor:news" or len(common) != 1:
            return "keep", None
        common = set(common)
        name = common.pop()
        return "name", {**card, "entity": name, "entities": [name]}
    off = [i for i in known if entity not in news[i]]
    only_press = len(known) == len(ids)
    if off and len(off) == len(known) and (only_press or entity in OTHER_THING and not set(off) <= cited):
        return "move", None
    # A solo card may follow its seed: its related headlines need not name the company.
    if off and card["kind"] != "competitor:news":
        return "trim", {**card, "source_ids": [i for i in ids if i not in off]}
    return "keep", None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--digests", default="lambda-digests/")
    ap.add_argument("--days", type=int, default=91)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup", help="prefix for the untouched copies (required with --apply)")
    a = ap.parse_args()
    if a.apply and not a.backup:
        ap.error("--apply needs --backup")
    import boto3
    from botocore.config import Config

    s3 = boto3.client("s3", config=Config(max_pool_connections=32))

    def get(k):
        return json.loads(s3.get_object(Bucket=a.bucket, Key=k)["Body"].read())

    def keys(prefix):
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=a.bucket, Prefix=prefix):
            yield from (o["Key"] for o in page.get("Contents") or [] if o["Key"].endswith(".json"))

    floor = (dt.date.today() - dt.timedelta(days=a.days)).isoformat()
    with ThreadPoolExecutor(24) as ex:
        cards = [k for k in keys("narratives/") if k.split("/")[1] >= floor]
        docs = [(k, d) for k, d in zip(cards, ex.map(get, cards)) if isinstance(d, dict) and d.get("kind") in KINDS]
        want = {i for _, d in docs for i in d.get("source_ids") or []}
        items: dict[str, dict] = {}

        def walk(x):
            if isinstance(x, dict):
                if str(x.get("source")) == "News" and str(x.get("id")) in want:
                    items.setdefault(str(x["id"]), x)
                else:
                    for v in x.values():
                        walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        for dig in ex.map(get, [k for k in keys(a.digests) if any(c.isdigit() for c in k)]):
            walk(dig)
        entities.resolve_entities({"source": "News", "title": "x"})  # load the registry once, then fork
        with multiprocessing.get_context("fork").Pool(12) as pool:
            news = {i: set(e) for i, e in zip(items, pool.map(entities.resolve_entities, items.values(), 50))}
        aliases = entities._alias_map()
        cited = {i for i, s in items.items() for e in OTHER_THING
                 if entities._tail_source_only(aliases.get(e, []), entities._texts(s))}
        n: collections.Counter = collections.Counter()

        def one(kd):
            k, d = kd
            act, new = decide(d, news, cited)
            if a.apply and act != "keep":
                s3.copy_object(Bucket=a.bucket, Key=f"{a.backup.strip('/')}/{k}", CopySource={"Bucket": a.bucket, "Key": k})
                if act == "move":
                    s3.delete_object(Bucket=a.bucket, Key=k)
                else:
                    s3.put_object(Bucket=a.bucket, Key=k, ContentType="application/json",
                                  Body=json.dumps(new, ensure_ascii=False, indent=2).encode())
            return act, k, d.get("entity"), new
        done = list(ex.map(one, docs))
    for act, _, _, _ in done:
        n[act] += 1
    print("APPLIED" if a.apply else "DRY RUN", len(news), "headlines", dict(n))
    main.items = items
    main.done = done  # for an interactive look; never printed (names)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
