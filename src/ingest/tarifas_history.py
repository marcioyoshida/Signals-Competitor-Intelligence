"""BCB bank-fee tables, kept as dated snapshots (#335, ADR 031 Board M1).

Olinda ``Informes_ListaTarifasPorInstituicaoFinanceira`` (probed 2026-11-16) serves only the
fees **in force today**: per institution (8-digit CNPJ root) and client type (F/J), each
service with its maximum value, unit, periodicity and ``DataVigencia`` (the date the current
value took effect). There is no history endpoint. So fee history is:

* the past, partly: ``DataVigencia`` dates the last change of each current fee (Itaú's 33
  personal-account fees took effect between 2012 and 2025);
* the future, fully: one dated snapshot per run under ``board_history/tarifas/{date}.json.gz``,
  diffed by ``changes``.

Scope per snapshot: the BCB institution groups for banks (03: private, public and Caixa,
154 institutions), credit-finance companies (07, 103), payment institutions (12, 199) and
direct-credit companies (13, 141): about 600 institutions × F/J. Credit cooperatives (735) are
left out. ``Informes_ListaValoresDeServicoBancario`` adds the min / average / max of every
service per group, the market reference. Its maximum is sometimes the filler 99,999.99,
which inflates the average; such rows carry ``placeholder_max``.

Attribution: each institution root through the #330 map at the snapshot date. It makes no
model calls.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import time
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote

from src.ingest import bcb_entity_history as eh

BASE = "https://olinda.bcb.gov.br/olinda/servico/Informes_ListaTarifasPorInstituicaoFinanceira/versao/v1/odata"
BASE_VALORES = "https://olinda.bcb.gov.br/olinda/servico/Informes_ListaValoresDeServicoBancario/versao/v1/odata"
PREFIX = "board_history/tarifas/"
SCHEMA = "onca/tarifas-snapshot/v1"
GROUPS = {"03": "Bancos privados + públicos + Caixa", "07": "Sociedades de Crédito, Financiamento e Investimento",
          "12": "Instituição de Pagamento", "13": "Sociedade de Crédito Direto"}
CLIENT_TYPES = ("F", "J")
PLACEHOLDER = 99_999.0


def snapshot_key(day: str) -> str:
    return f"{PREFIX}{day}.json.gz"


def _url(base: str, fn: str, params: Mapping[str, str]) -> str:
    sig = ",".join(f"{k}=@{k}" for k in params)
    args = "&".join(f"@{k}={quote(repr_odata(v))}" for k, v in params.items())
    return f"{base}/{fn}({sig})?{args}&$format=json&$top=100000"


def repr_odata(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _get(url: str, tries: int = 4) -> Any:
    import requests
    last: Exception | None = None
    for i in range(tries):
        try:
            r = requests.get(url, timeout=90)
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2 * (i + 1))
    raise last  # type: ignore[misc]


def institutions(group: str, get: Callable[[str], Any] = _get) -> list[dict[str, str]]:
    url = _url(BASE, "ListaInstituicoesDeGrupoConsolidado", {"CodigoGrupoConsolidado": group})
    return [{"cnpj8": str(r["Cnpj"]).zfill(8)[:8], "name": r.get("Nome")} for r in get(url).get("value", [])]


def fees(cnpj8: str, client: str, get: Callable[[str], Any] = _get) -> list[dict[str, Any]]:
    url = _url(BASE, "ListaTarifasPorInstituicaoFinanceira", {"PessoaFisicaOuJuridica": client, "CNPJ": cnpj8})
    return [{"code": r.get("CodigoServico"), "service": r.get("Servico"), "unit": r.get("Unidade"),
             "since": r.get("DataVigencia"), "max": r.get("ValorMaximo"), "value_type": r.get("TipoValor"),
             "periodicity": r.get("Periodicidade")} for r in get(url).get("value", [])]


def market(group: str, client: str, get: Callable[[str], Any] = _get) -> list[dict[str, Any]]:
    url = _url(BASE_VALORES, "ListaValoresServicoBancario",
               {"PessoaFisicaOuJuridica": client, "CodigoGrupoConsolidado": group})
    return [{"code": r.get("CodigoServico"), "service": r.get("NomeServico"), "min": r.get("ValorMinimo"),
             "avg": r.get("ValorMedio"), "max": r.get("ValorMaximo"),
             "placeholder_max": is_placeholder(r.get("ValorMaximo"))} for r in get(url).get("value", [])]


def is_placeholder(v: Any) -> bool:
    """BCB's group reference reports 99,999.99 as a maximum: a filler, not a price. It drags
    the group average (account opening averaged R$2,915 in the bank group, 2026-11-16), so
    a consumer must not read ``avg`` as a typical fee when this is set."""
    return isinstance(v, (int, float)) and v >= PLACEHOLDER


def snapshot(day: str, emap: Mapping[str, Any], *, groups: Iterable[str] = tuple(GROUPS),
             get: Callable[[str], Any] = _get, pause: float = 0.25, workers: int = 1,
             log: Callable[[str], None] = lambda _m: None) -> dict[str, Any]:
    """Every in-scope institution's F/J fee table and each group's market reference.

    ``workers`` > 1 fetches institutions in parallel (#395: the monthly Lambda uses 3 so ~1,200
    calls fit well inside 15 minutes); each worker still pauses between its own calls."""
    from concurrent.futures import ThreadPoolExecutor

    insts: dict[str, dict[str, Any]] = {}
    for g in groups:
        for inst in institutions(g, get):
            insts.setdefault(inst["cnpj8"], {**inst, "groups": []})["groups"].append(g)
        time.sleep(pause)

    def one(cnpj8: str) -> int:
        inst, bad = insts[cnpj8], 0
        inst["entity_id"] = eh.entity_at(emap, cnpj8, day)
        for c in CLIENT_TYPES:
            try:
                inst[c] = fees(cnpj8, c, get)
            except Exception:  # noqa: BLE001 - one institution must not stop the snapshot
                inst[c] = None
                bad += 1
            time.sleep(pause)
        return bad

    failed = 0
    with ThreadPoolExecutor(max(1, int(workers))) as ex:
        for i, bad in enumerate(ex.map(one, sorted(insts))):
            failed += bad
            if i % 100 == 99:
                log(f"  {i + 1}/{len(insts)} institutions")
    ref = {g: {c: market(g, c, get) for c in CLIENT_TYPES} for g in groups}
    return {"schema": SCHEMA, "date": day, "source": BASE, "groups": {g: GROUPS.get(g) for g in groups},
            "institutions": insts, "market": ref, "failed": failed,
            "calls": len(insts) * len(CLIENT_TYPES)}


def changes(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Fee moves between two snapshots: (institution, client type, service) whose maximum or
    effective date changed, plus fees that appeared or were withdrawn.

    #395: a table whose call FAILED (``None``) on either side is unknown, not empty; diffing it
    would report every fee of that institution as withdrawn (or new). Such pairs are skipped.

    Only institutions in BOTH snapshots are diffed: one that left (or joined) the month's list of
    institutions was not queried that month, so its fees are unknown, not withdrawn (or new). The
    first live diff (2026-12-16) reported 47 "withdrawn" fees that were all four institutions
    missing from December's list. ``list_moves`` reports those separately."""
    out = []
    oi, ni = old.get("institutions") or {}, new.get("institutions") or {}
    for cnpj8 in sorted(set(oi) & set(ni)):
        for c in CLIENT_TYPES:
            if (cnpj8 in oi and (oi[cnpj8] or {}).get(c) is None) or \
                    (cnpj8 in ni and (ni[cnpj8] or {}).get(c) is None):
                continue
            a = {f["code"]: f for f in ((oi.get(cnpj8) or {}).get(c) or [])}
            b = {f["code"]: f for f in ((ni.get(cnpj8) or {}).get(c) or [])}
            for code in sorted(set(a) | set(b)):
                fa, fb = a.get(code), b.get(code)
                if fa and fb and (fa.get("max"), fa.get("since")) == (fb.get("max"), fb.get("since")):
                    continue
                out.append({"cnpj8": cnpj8, "entity_id": (ni.get(cnpj8) or oi.get(cnpj8) or {}).get("entity_id"),
                            "client": c, "code": code, "service": (fb or fa).get("service"),
                            "from": fa.get("max") if fa else None, "to": fb.get("max") if fb else None,
                            "since": fb.get("since") if fb else None,
                            "kind": "new" if not fa else "withdrawn" if not fb else "changed"})
    return out


def list_moves(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Institutions that left or joined the month's list (not queried on one side)."""
    oi, ni = old.get("institutions") or {}, new.get("institutions") or {}

    def row(cnpj8: str, inst: Mapping[str, Any] | None) -> dict[str, Any]:
        return {"cnpj8": cnpj8, "entity_id": (inst or {}).get("entity_id")}
    return {"left": [row(k, oi[k]) for k in sorted(set(oi) - set(ni))],
            "joined": [row(k, ni[k]) for k in sorted(set(ni) - set(oi))]}


def changes_doc(day: str, prev: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    return {"schema": "onca/tarifas-changes/v2", "date": day, "previous": prev,
            "changes": changes(old, new), **{f"{k}_list": v for k, v in list_moves(old, new).items()}}


def put_json(s3: Any, bucket: str, key: str, doc: Any) -> None:
    s3.put_object(Bucket=bucket, Key=key, ContentType="application/json", ContentEncoding="gzip",
                  Body=gzip.compress(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()))


def get_json(s3: Any, bucket: str, key: str) -> Any:
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception:  # noqa: BLE001
        return None
    try:
        body = gzip.decompress(body)
    except OSError:
        pass
    return json.loads(body)


def latest_snapshot_key(s3: Any, bucket: str, before: str | None = None) -> str | None:
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=PREFIX):
        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".json.gz")]
    keys = sorted(k for k in keys if before is None or k < snapshot_key(before))
    return keys[-1] if keys else None


def today() -> str:
    return dt.date.today().isoformat()


# --- #395: the monthly scheduled snapshot -------------------------------------------------
CHANGES_PREFIX = "board_history/tarifas_changes/"   # outside PREFIX: latest_snapshot_key lists PREFIX
STATUS_KEY = "ops/tarifas/latest.json"              # read by the ADR 030 canary (missed month)


def status_of(snap: Mapping[str, Any], *, key: str, previous: str | None,
              changes_list: list[dict[str, Any]] | None,
              moves: Mapping[str, list[Any]] | None = None) -> dict[str, Any]:
    """The small run summary the canary checks: date, coverage, failed share, change counts."""
    insts = snap.get("institutions") or {}
    calls = int(snap.get("calls") or len(insts) * len(CLIENT_TYPES))
    kinds: dict[str, int] = {}
    for ch in changes_list or []:
        kinds[ch["kind"]] = kinds.get(ch["kind"], 0) + 1
    return {"date": snap.get("date"), "key": key, "institutions": len(insts),
            "with_fees": sum(1 for i in insts.values() if i.get("F") or i.get("J")),
            "attributed": sum(1 for i in insts.values() if i.get("entity_id")),
            "calls": calls, "failed": int(snap.get("failed") or 0),
            "failed_share": round(int(snap.get("failed") or 0) / calls, 4) if calls else 1.0,
            "previous": previous, "changes": None if changes_list is None else len(changes_list),
            "changes_by_kind": kinds,
            "left_list": None if moves is None else len(moves.get("left_list") or []),
            "joined_list": None if moves is None else len(moves.get("joined_list") or [])}


def run_monthly(s3: Any, bucket: str, *, day: str | None = None, workers: int = 3,
                status_only: bool = False, dry_run: bool = False, groups: Iterable[str] | None = None,
                log: Callable[[str], None] = print,
                snap_fn: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Take today's snapshot, write it, diff it against the previous one, write the changes and
    the status. ``status_only`` rebuilds the status from the latest stored snapshot (no Olinda
    calls), e.g. to seed the canary's view of a snapshot taken by the script. ``dry_run`` fetches
    (optionally only some ``groups``) and writes nothing: a smoke test of the deployed function."""
    day = day or today()
    if dry_run:
        t0 = time.time()
        emap = eh.load_map(s3, bucket) or {"quarters": [], "roots": {}}
        kw = {"groups": list(groups)} if groups else {}
        snap = (snap_fn or snapshot)(day, emap, workers=workers, log=log, **kw)
        st = {**status_of(snap, key="(dry run: nothing written)", previous=None, changes_list=None),
              "dry_run": True, "groups": list(snap.get("groups") or []), "seconds": round(time.time() - t0, 1)}
        log(json.dumps(st, ensure_ascii=False))
        return st
    if status_only:
        key = latest_snapshot_key(s3, bucket)
        if not key:
            raise RuntimeError("no snapshot stored yet")
        snap = get_json(s3, bucket, key)
        prev = latest_snapshot_key(s3, bucket, before=snap["date"])
        doc = changes_doc(snap["date"], prev, get_json(s3, bucket, prev), snap) if prev else None
        if doc is not None:     # derived from two stored snapshots: safe to rewrite
            put_json(s3, bucket, f"{CHANGES_PREFIX}{snap['date']}.json.gz", doc)
    else:
        emap = eh.load_map(s3, bucket) or {"quarters": [], "roots": {}}
        snap = (snap_fn or snapshot)(day, emap, workers=workers, log=log)
        key = snapshot_key(day)
        prev = latest_snapshot_key(s3, bucket, before=day)
        # write the snapshot first: Olinda keeps no history, so the data is irreplaceable
        put_json(s3, bucket, key, snap)
        doc = changes_doc(day, prev, get_json(s3, bucket, prev), snap) if prev else None
        if doc is not None:
            put_json(s3, bucket, f"{CHANGES_PREFIX}{day}.json.gz", doc)
    st = status_of(snap, key=key, previous=prev, changes_list=doc["changes"] if doc else None, moves=doc)
    s3.put_object(Bucket=bucket, Key=STATUS_KEY, ContentType="application/json", CacheControl="no-cache",
                  Body=json.dumps(st, ensure_ascii=False, indent=1).encode())
    log(json.dumps(st, ensure_ascii=False))
    return st


def lambda_handler(event: Any, context: Any) -> dict[str, Any]:
    """Monthly (the 16th): ``{}`` takes the snapshot; ``{"status_only": true}`` rebuilds the
    latest changes file and the status from stored snapshots (no Olinda calls); ``{"dry_run": true, "groups": ["13"]}`` fetches and writes nothing. No model calls."""
    import os

    import boto3

    ev = event if isinstance(event, dict) else {}
    groups = [g for g in (ev.get("groups") or []) if g in GROUPS] or None
    return run_monthly(boto3.client("s3"), os.environ["ONCA_DIGESTS_BUCKET"],
                       workers=int(os.environ.get("ONCA_TARIFAS_WORKERS", "3")),
                       status_only=bool(ev.get("status_only")), dry_run=bool(ev.get("dry_run")),
                       groups=groups)
