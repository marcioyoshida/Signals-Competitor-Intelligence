#!/usr/bin/env python3
"""#430: compare old (name) and new (issuer CNPJ) attribution of CVM material facts, then fix the
stored cards of the last N days.

For each stored CVM material fact the old company is what its name matched; the new one is the
company that holds the filer's CNPJ (or, when that CNPJ is unknown, a name match that is not
registered under another CNPJ). For each card about one company that cites a fact:
  * every source is a fact that is no longer that company's -> the card moves to the backup prefix;
  * some sources are such facts -> those facts leave the card (the rest stays);
  * otherwise the card is kept.
Cards about several companies are counted, not changed. Run card_brief_backfill.py --apply
afterwards, then Threads and FeedBuilder once.

    AWS_PROFILE=... ONCA_ENTITIES_TABLE=... python scripts/fato_issuer_cleanup.py --bucket B
    ... --apply --backup ops/backup/issue-430-DATE
    ... --recheck --apply --backup ops/backup/issue-430-DATE   # after a registry fix: re-decide
                                                              # the backed-up cards, restore kept ones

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

SOURCE = "CVM-FatoRelevante"
PREFIX = "cvm-fato:"
ONE_COMPANY = ("entity_fusion", "competitor:fatos", "competitor:news")


def old_and_new(item: dict) -> tuple[list[str], list[str]]:
    """(companies by name alone, companies with the issuer CNPJ rule) for one stored fact."""
    return entities.resolve_entities({**item, "cnpj": None}), entities.resolve_entities(item)


def decide(card: dict, new: dict[str, set[str]]) -> tuple[str, dict | None]:
    """('move' | 'trim' | 'keep' | 'many', the new card). ``new``: fact id -> its companies now."""
    ids = card.get("source_ids") or []
    facts = [i for i in ids if i in new]
    if not facts:
        return "keep", None
    if card.get("kind") not in ONE_COMPANY or not card.get("entity"):
        return "many", None
    # a card keeps the id it was stored with; the fact gives the id that survived a merge
    entity = entities.canonical_ids([card["entity"]])[0]
    off = [i for i in facts if entity not in new[i]]
    if not off:
        return "keep", None
    if len(off) == len(ids):
        return "move", None
    return "trim", {**card, "source_ids": [i for i in ids if i not in off]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--digests", default="lambda-digests/")
    ap.add_argument("--days", type=int, default=91)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup", help="prefix for the untouched copies (required with --apply)")
    ap.add_argument("--recheck", action="store_true", help="re-decide the cards under --backup")
    a = ap.parse_args()
    if a.recheck and not a.backup:
        ap.error("--recheck needs --backup")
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
        bprefix = f"{(a.backup or '').strip('/')}/"
        if a.recheck:   # the untouched copies, keyed by the live key they came from
            cards = list(keys(bprefix))
            docs = [(k[len(bprefix):], d) for k, d in zip(cards, ex.map(get, cards))]
        else:
            cards = [k for k in keys("narratives/") if k.split("/")[1] >= floor]
            docs = [(k, d) for k, d in zip(cards, ex.map(get, cards))
                    if isinstance(d, dict) and any(str(i).startswith(PREFIX) for i in d.get("source_ids") or [])]
        items: dict[str, dict] = {}

        def walk(x):
            if isinstance(x, dict):
                if str(x.get("source")) == SOURCE and str(x.get("id", "")).startswith(PREFIX):
                    items.setdefault(str(x["id"]), x)
                else:
                    for v in x.values():
                        walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        digests = [k for k in keys(a.digests) if any(c.isdigit() for c in k)]
        for dig in ex.map(get, digests):
            walk(dig)
        entities.resolve_entities({"source": SOURCE, "name": "x"})  # load the registry once, then fork
        with multiprocessing.get_context("fork").Pool(12) as pool:
            pairs = dict(zip(items, pool.map(old_and_new, items.values(), 50)))
        new = {i: set(n) for i, (_, n) in pairs.items()}
        m: collections.Counter = collections.Counter()
        for i, (o, n) in pairs.items():
            has_cnpj = len("".join(c for c in str(items[i].get("cnpj") or "") if c.isdigit())) >= 8
            m["with_cnpj" if has_cnpj else "without_cnpj"] += 1
            if has_cnpj and entities._filing_issuer(items[i])[0]:
                m["cnpj_known"] += 1
            m["same" if set(o) == set(n) else "changed"] += 1
            if o and not n:
                m["old_some_new_none"] += 1
            if set(o) != set(n) and n:
                m["new_differs_but_some"] += 1
            if len(o) > 1:
                m["old_several"] += 1
            if len(n) > 1:
                m["new_several"] += 1
        n_act: collections.Counter = collections.Counter()

        def one(kd):
            k, d = kd
            act, newcard = decide(d, new)
            if a.recheck:
                if a.apply:
                    if act == "move":
                        s3.delete_object(Bucket=a.bucket, Key=k)
                    else:
                        s3.put_object(Bucket=a.bucket, Key=k, ContentType="application/json",
                                      Body=json.dumps(newcard or d, ensure_ascii=False, indent=2).encode())
                return act, k, d.get("kind")
            if a.apply and act in ("move", "trim"):
                s3.copy_object(Bucket=a.bucket, Key=f"{a.backup.strip('/')}/{k}", CopySource={"Bucket": a.bucket, "Key": k})
                if act == "move":
                    s3.delete_object(Bucket=a.bucket, Key=k)
                else:
                    s3.put_object(Bucket=a.bucket, Key=k, ContentType="application/json",
                                  Body=json.dumps(newcard, ensure_ascii=False, indent=2).encode())
            return act, k, d.get("kind")
        done = list(ex.map(one, docs))
    for act, _, kind in done:
        n_act[act] += 1
    many_off = sum(1 for (k, d) in docs if decide(d, new)[0] == "many"
                   and any(i in new and not new[i] & set(entities.canonical_ids(d.get("entities") or []))
                           for i in d.get("source_ids") or []))
    print("APPLIED" if a.apply else "DRY RUN", f"{len(digests)} digests, {len(items)} facts:", dict(m))
    print(f"{len(docs)} cards cite a fact:", dict(n_act), f"(several-company cards citing a fact of none of theirs: {many_off})")
    main.items, main.pairs, main.done = items, pairs, done  # for an interactive look; never printed (names)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
