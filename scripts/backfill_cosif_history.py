#!/usr/bin/env python3
"""#397 M1: build the historical COSIF panel for every lender (local; resumable).

    .venv/bin/python -I scripts/backfill_cosif_history.py --bulk      # banks + non-banks, monthly
    .venv/bin/python -I scripts/backfill_cosif_history.py --coops     # cooperatives, quarterly
    .venv/bin/python -I scripts/backfill_cosif_history.py --ifdata    # Basileia + risk levels, quarterly
    .venv/bin/python -I scripts/backfill_cosif_history.py --build     # → Parquet + manifest
    AWS_PROFILE=my2027 .venv/bin/python -I scripts/backfill_cosif_history.py --upload

Every download is cached under ``--cache`` (default /var/tmp/ew397) and skipped on a re-run,
so an interrupted run resumes. Requests are paced (``PAUSE_S`` per worker, at most 2 workers,
keep-alive sessions). The panel never touches the live ``balancete/index.json``. Upload goes
to ``s3://onca-digests-668449743071/ml/early_warning/backfill/<map version>/``.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ingest import cosif_history as ch  # noqa: E402
from src.ingest import ifdata_history as ih  # noqa: E402

START = 201001
PAUSE_S = 0.3
OLINDA_PAUSE_S = 10   # olinda.bcb.gov.br robots.txt Crawl-delay
WORKERS = 2
UA = {"User-Agent": "Mozilla/5.0 (compatible; OncaResearchBackfill/1.0)"}
BUCKET = "onca-digests-668449743071"
_local = threading.local()


def _session():
    import requests
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers.update(UA)
    return _local.s


def fetch(url: str, path: Path) -> str:
    """'ok' | 'missing' (404) | 'cached'. Retries transient errors with backoff."""
    if path.exists():
        return "cached"
    miss = path.with_suffix(".404")
    if miss.exists():
        return "missing"
    import requests
    for attempt in range(6):
        try:
            r = _session().get(url, timeout=90)
            time.sleep(PAUSE_S)
            path.parent.mkdir(parents=True, exist_ok=True)
            if r.status_code == 404 or (r.headers.get("content-type", "").startswith("text/html")):
                miss.touch()
                return "missing"
            r.raise_for_status()
            tmp = path.with_suffix(".part")
            tmp.write_bytes(r.content)
            tmp.rename(path)
            return "ok"
        except requests.RequestException:
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}")


def last_month() -> int:
    t = dt.date.today()
    return t.year * 100 + t.month


def bulk(cache: Path) -> None:
    d = cache / "dl" / "bulk"
    stat: dict[str, int] = {}
    for ym in ch.months(START, last_month()):
        for fam in ch.BULK_FAMILIES:
            s = fetch(ch.bulk_url(ym, fam), d / f"{fam[0]}{ym}.zip")
            stat[s] = stat.get(s, 0) + 1
        if ym % 100 == 12:
            print(f"bulk to {ym}: {stat}", flush=True)
    print(f"bulk done: {stat}", flush=True)


def coops(cache: Path) -> None:
    cad = cache / "dl" / "cad"
    out = cache / "dl" / "coop"
    skipped: list[int] = []
    for ym in ch.quarter_months(START, last_month()):
        cp = cad / f"{ym}.json"
        try:
            if fetch(ch.CADASTRO_URL.format(ym=ym), cp) == "missing":
                continue
        except RuntimeError:
            # IF.data down (seen 2026-11-29: HTTP 500 "Erro desconhecido" on every query).
            # Skip the quarter; a re-run fills it, everything else is cached.
            print(f"coops {ym}: SKIPPED, IF.data cadastro unavailable", flush=True)
            skipped.append(ym)
            continue
        rows = json.loads(cp.read_text(encoding="utf-8")).get("value") or []
        if not rows:
            continue
        ids = ch.cooperatives(rows)
        with cf.ThreadPoolExecutor(WORKERS) as pool:
            res = list(pool.map(lambda c: fetch(ch.INDIVIDUAL_URL.format(ym=ym, cnpj8=c),
                                                out / str(ym) / f"{c}.zip"), ids))
        print(f"coops {ym}: {len(ids)} listed · " + ", ".join(f"{k} {res.count(k)}" for k in sorted(set(res))),
              flush=True)
    print(f"coops done; skipped quarters: {skipped or 'none'}", flush=True)


def ifdata(cache: Path) -> None:
    """Two IF.data requests per quarter (report 5 Basileia, report 8 risk levels), all institutions."""
    d = cache / "dl" / "ifdata"
    skipped: list[str] = []
    for ym in ch.quarter_months(START, last_month()):
        for tag, url in (("bas", ih.BASILEIA_URL), ("risk", ih.RISK_URL)):
            p = d / f"{ym}_{tag}.json"
            if p.exists():
                continue
            try:
                fetch(url.format(ym=ym), p)
            except RuntimeError:
                skipped.append(f"{ym}_{tag}")
                print(f"ifdata {ym} {tag}: SKIPPED, unavailable", flush=True)
            time.sleep(OLINDA_PAUSE_S)
        rows = {t: len(_value(d / f"{ym}_{t}.json")) for t in ("bas", "risk")}
        print(f"ifdata {ym}: {rows}", flush=True)
    print(f"ifdata done; skipped: {skipped or 'none'}", flush=True)


def _value(p: Path) -> list[dict]:
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("value") or []
    except (OSError, ValueError):
        return []


def _prudential(cache: Path, panel: list[dict]) -> dict[str, int]:
    """Adds ``ih.FIELDS`` to each quarter-end row; other months get None."""
    d = cache / "dl" / "ifdata"
    by_q: dict[int, list[dict]] = {}
    for r in panel:
        for k in ih.FIELDS:
            r[k] = None
        if r["ym"] % 100 in (3, 6, 9, 12):
            by_q.setdefault(r["ym"], []).append(r)
    stat = {"quarters": 0, "basileia": 0, "npl": 0}
    for ym, rs in by_q.items():
        bas = ih.basileia(_value(d / f"{ym}_bas.json"))
        risk = ih.risk_levels(_value(d / f"{ym}_risk.json"))
        if not (bas or risk):
            continue
        stat["quarters"] += 1
        got = ih.attach({r["cnpj8"] for r in rs}, _value(cache / "dl" / "cad" / f"{ym}.json"), bas, risk)
        for r in rs:
            r.update(got[r["cnpj8"]])
            stat["basileia"] += r["basileia"] is not None
            stat["npl"] += r["npl_eh"] is not None
    return stat


def build(cache: Path) -> Path:
    import pyarrow as pa
    import pyarrow.parquet as pq
    rows: list[dict] = []
    manifest = {"map_version": ch.MAP_VERSION, "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "start": START, "files": {}, "rows_by_source": {}, "charts": {}}
    for f in sorted((cache / "dl" / "bulk").glob("*.zip")):
        src = {"B": "bulk:bancos", "S": "bulk:sociedades"}[f.name[0]]
        rs = ch.parse(ch.read_csv(f.read_bytes()), source=src)
        rows += rs
        manifest["files"][f.name] = len(rs)
    coop_dir = cache / "dl" / "coop"
    n_coop = 0
    for f in sorted(coop_dir.glob("*/*.zip")):
        rs = ch.parse(ch.read_csv(f.read_bytes()), source="individual:cooperativa")
        rows += rs
        n_coop += 1
    manifest["coop_files"] = n_coop
    manifest["coop_missing"] = len(list(coop_dir.glob("*/*.404")))
    seen: set[tuple[str, int]] = set()
    panel = []
    for r in sorted(rows, key=lambda r: (r["ym"], r["cnpj8"], r["source"])):
        k = (r["cnpj8"], r["ym"])
        if k not in seen:           # a CNPJ in two sources: bulk wins (sorted first)
            seen.add(k)
            panel.append(r)
    manifest["prudential"] = _prudential(cache, panel)
    for r in panel:
        manifest["rows_by_source"][r["source"]] = manifest["rows_by_source"].get(r["source"], 0) + 1
        manifest["charts"][f"{r['chart']}"] = manifest["charts"].get(f"{r['chart']}", 0) + 1
    manifest["rows"] = len(panel)
    manifest["institutions"] = len({r["cnpj8"] for r in panel})
    manifest["months"] = [min(r["ym"] for r in panel), max(r["ym"] for r in panel)] if panel else []
    switch = sorted({r["ym"] for r in panel if r["chart"] == "cosif10"})
    manifest["cosif10_from"] = switch[0] if switch else None
    out = cache / "out"
    out.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(panel), out / "cosif_panel.parquet", compression="zstd")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in manifest.items() if k != "files"}, indent=1))
    return out


def upload(cache: Path) -> None:
    import boto3
    s3 = boto3.client("s3")
    prefix = f"ml/early_warning/backfill/{ch.MAP_VERSION}/"
    for name in ("cosif_panel.parquet", "manifest.json"):
        s3.upload_file(str(cache / "out" / name), BUCKET, prefix + name)
        print(f"s3://{BUCKET}/{prefix}{name}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cache", type=Path, default=Path("/var/tmp/ew397"))
    for f in ("bulk", "coops", "ifdata", "build", "upload"):
        ap.add_argument(f"--{f}", action="store_true")
    a = ap.parse_args()
    if a.bulk:
        bulk(a.cache)
    if a.coops:
        coops(a.cache)
    if a.ifdata:
        ifdata(a.cache)
    if a.build:
        build(a.cache)
    if a.upload:
        upload(a.cache)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
