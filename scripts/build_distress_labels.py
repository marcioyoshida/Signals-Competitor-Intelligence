#!/usr/bin/env python3
"""#397 M0: count historical distress positives (go/no-go). Local, read-only, no AWS.

    .venv/bin/python -I scripts/build_distress_labels.py --cache /var/tmp/ew397

Downloads (once, into ``--cache``, one request at a time with a pause) the BCB resolution-
regime register, every regime's detail and the June/December bulk balancetes (banks and
non-bank institutions) since 2009. Writes ``docs/2026-11-29-distress-labels-m0.json`` (every
institution event since 2010, each with its decree act and register URL) and prints the
counts. The register's people (controllers, former administrators) are dropped at parse time.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ingest import bcb_regimes as regimes  # noqa: E402
from src.ingest import distress_labels as dl  # noqa: E402

OUT = ROOT / "docs" / "2026-11-29-distress-labels-m0.json"
SINCE = "2010-01-01"
PAUSE_S = 0.3


def _get(url: str, path: Path, binary: bool = False) -> Path | None:
    import requests
    if path.exists() and path.stat().st_size:
        return path
    for attempt in range(6):
        try:
            r = requests.get(url, timeout=60, headers=regimes.UA)
            time.sleep(PAUSE_S)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            path.write_bytes(r.content)
            return path
        except requests.RequestException:
            time.sleep(2 * (attempt + 1))
    raise SystemExit(f"could not fetch {url}")


def regime_rows(cache: Path) -> list[dict]:
    det = cache / "dl" / "det"
    det.mkdir(parents=True, exist_ok=True)
    ids = []
    for op, url in (("ne", dl.CLOSED_URL), ("eq", regimes.ACTIVE_URL)):
        p = _get(url, cache / "dl" / f"regimes_{op}.json")
        ids += [r["identificador"] for r in json.loads(p.read_text(encoding="utf-8"))["conteudo"]]
    rows = []
    for i in ids:
        p = _get(regimes.DETAIL_URL.format(id=i), det / f"{i}.json")
        for d in json.loads(p.read_text(encoding="utf-8")).get("conteudo") or []:
            row = dl.label_row(d)
            if row:
                rows.append(row)
    return rows


def presence(cache: Path, last_ym: int) -> dict[int, dict[str, set[str]]]:
    out: dict[int, dict[str, set[str]]] = {}
    d = cache / "dl" / "cosif"
    d.mkdir(parents=True, exist_ok=True)
    for y in range(2009, last_ym // 100 + 1):
        for m in (6, 12):
            ym = y * 100 + m
            if ym > last_ym:
                continue
            for fam, tag in (("Bancos", "B"), ("Sociedades", "S")):
                p = _get(dl.cosif_url(ym, fam), d / f"{tag}{ym}.zip")
                if not p or not zipfile.is_zipfile(p):
                    continue
                out.setdefault(ym, {})[tag] = dl.cosif_cnpjs(p)
    return out


def individual(cache: Path, evs: list[dict]) -> dict[str, int | None]:
    """For events the bulk files miss: the first per-institution balancete found in the
    months before the event (range request of 4 bytes; cached)."""
    import requests
    path = cache / "indiv_probe.json"
    found = json.loads(path.read_text()) if path.exists() else {}
    for e in evs:
        if e["cosif"] or e["cnpj8"] in found:
            continue
        ym0, hit = int(e["event_date"][:7].replace("-", "")), None
        for k in dl.INDIVIDUAL_LAGS:
            ym = dl.ym_add(ym0, -k)
            r = requests.get(dl.INDIVIDUAL_URL.format(ym=ym, cnpj8=e["cnpj8"]), timeout=60,
                             headers={**regimes.UA, "Range": "bytes=0-3"})
            time.sleep(PAUSE_S)
            if r.status_code in (200, 206):
                hit = ym
                break
        found[e["cnpj8"]] = hit
    path.write_text(json.dumps(found))
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cache", type=Path, default=Path("/var/tmp/ew397"))
    a = ap.parse_args()
    rows = regime_rows(a.cache)
    today = dt.date.today()
    evs = [e for e in dl.events(rows) if e["event_date"] >= SINCE]
    dl.attach_cosif(evs, presence(a.cache, today.year * 100 + today.month))
    dl.attach_individual(evs, individual(a.cache, evs))
    counts = dl.count(evs)
    eps = {k: dl.episodes([e for e in evs if f(e)]) for k, f in (
        ("bank_file", lambda e: "B" in e["cosif"]),
        ("credit_institutions", lambda e: e["cosif"] and e["credit"]),
        ("lenders", lambda e: e["cosif"] and e["lender"]))}
    doc = {"schema": "onca/distress-labels-m0/v1", "issue": 397, "built_on": today.isoformat(),
           "since": SINCE, "go_rule": f">= {dl.GO_MIN} positive institution-events with COSIF history",
           "source": {"register": dl.CLOSED_URL, "active": regimes.ACTIVE_URL,
                      "detail": regimes.DETAIL_URL, "cosif": dl.cosif_url(201012)},
           "regime_records": len(rows), "counts": counts, "episodes": eps, "events": evs}
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(counts, indent=1))
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
