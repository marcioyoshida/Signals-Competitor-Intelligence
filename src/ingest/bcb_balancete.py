"""ADR 022 Tier B — monthly COSIF balancete trajectory.

The genuinely *monthly* per-institution series between the quarterly Basileia snapshots (Tier A is
quarterly IF.data). Source: BCB's monthly bulk balancete CSV (doc 4010 Balancete Patrimonial),
`.../cosif/Bancos/{YYYYMM}BANCOS.csv.zip` — one file per month, all banks, semicolon-delimited,
latin-1, decimal comma. We extract a **small, explicit** COSIF account→line map (the ADR's "real
work" — a mis-mapped account silently corrupts the slope, so the map is pinned and cited in-store),
resolve the institution name to a tracked entity, and **append one point per month** to a durable
`balancete/index.json` per-entity `series[]`. Month-over-month deltas on the lines that move first
(crédito, PDD/provisões, depósitos) are the leading indicator Tier A confirms a quarter later.

Values are stored in **R$ mil** (thousands). Only institutions that resolve are kept (null over
invented). Append-only: a month already in an entity's series is a no-op.

**PDD is quarterly, from IF.data (#397 finding, 2026-11-29).** Under the 10-digit chart (CMN Res.
4.966, from 2025-01) the bulk balancete no longer publishes the stock of provisions on credit
operations: group 16 sums sub-accounts that are already net, and the provision lives in deep
sub-accounts (``1611001404`` …) that neither the bulk nor the per-institution file carries. The
two ``1899…`` accounts the map used to read are provisions on *other receivables* only (BB
2026-06: R$ 6.65 bn, against an expected-loss stock of R$ 96.4 bn). They stay in the monthly
point as ``pdd_outros_creditos``; the ``pdd`` line now comes from IF.data Relatório 2 (Ativo),
individual institutions (``TipoInstituicao=3``, keyed on the same CNPJ root), one point per
quarter in ``records[eid].pdd_stock[]``. Each point carries ``def``:

- ``cosif_16900008`` — "Provisão sobre Operações de Crédito" (d2), up to 2024-12;
- ``res4966_perda_esperada`` — "Perda Esperada" (e2) on credit operations, from 2025-03.

The two are a **series break** (Res. 4.966 moved to expected loss: BB 58.7 → 74.4 bn between
2024-12 and 2025-03 with no deterioration behind it), so a change is only computed between
consecutive quarters of the same definition.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import zipfile
from typing import Any, Callable

import requests

BULK_URL = "https://www.bcb.gov.br/content/estabilidadefinanceira/cosif/Bancos/{ym}BANCOS.csv.zip"
INDEX_KEY = "balancete/index.json"
PUBLIC_URL = "https://www.bcb.gov.br/estabilidadefinanceira/balancetesbalancospatrimoniais"

# Explicit, pinned COSIF account→line map (headline aggregates). Cited in the store.
LINE_CODES: dict[str, str] = {
    "credito": "1600000007",          # Operações de Crédito
    "depositos": "4100000009",        # Depósitos
    "patrimonio_liquido": "6000000004",  # Patrimônio Líquido
    "disponibilidades": "1100000002",    # Disponibilidades (liquidity proxy — NOT the LCR)
}
# "(-) Provisão para perdas de crédito" on OTHER RECEIVABLES (transações de pagamento + outros
# créditos), summed, positive magnitude. NOT the loan-loss provision: see the module docstring.
OUTROS_CREDITOS_PDD_CODES = frozenset({"1899600005", "1899900004"})
_WANT = set(LINE_CODES.values()) | OUTROS_CREDITOS_PDD_CODES
_DOC = "4010"

# Loan-loss provision stock: IF.data Relatório 2 (Ativo), individual institutions, quarterly.
IFDATA_BASE = "https://olinda.bcb.gov.br/olinda/servico/IFDATA/versao/v1/odata"
IFDATA_TIPO_INDIVIDUAL = 3
IFDATA_REL_ATIVO = "2"
CHART_SWITCH = 202501   # first base month on the CMN Res. 4.966 chart
PDD_DEF_LEGACY = "cosif_16900008"
PDD_DEF_RES4966 = "res4966_perda_esperada"
PDD_LINE_SOURCE = ("IF.data Rel. 2 (Ativo), TipoInstituicao=3, trimestral: 'Provisão sobre Operações "
                   "de Crédito' (d2) até 2024-12; 'Perda Esperada' (e2) de Operações de Crédito desde 2025")
SERIES_BREAKS = [{"line": "pdd", "at": CHART_SWITCH,
                  "reason": "CMN Res. 4.966: provisão incorrida → perda esperada; sem variação calculada "
                            "entre definições"}]
# Materiality guard on the quarterly change (R$ mil). Below it a percentage is base-effect noise
# (dry run 2026-11-29: R$ 0.6 mn of provisions on a R$ 30 mn book read +1,098%).
PDD_MIN_CARTEIRA = 1_000_000.0   # gross credit book ≥ R$ 1 bn
PDD_MIN_PREV = 10_000.0          # previous stock ≥ R$ 10 mn
# Monthly-point key the bulk files wrote as "pdd" before the fix (other receivables only).
_LEGACY_POINT_KEY = "pdd"
OUTROS_KEY = "pdd_outros_creditos"


def _num(v: str | None) -> float | None:
    if not v:
        return None
    try:
        return float(v.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def fetch_month(ym: int, *, timeout: int = 120) -> dict[str, dict[str, Any]]:
    """{cnpj8: {name, lines:{line: R$mil}}} for a base month YYYYMM (doc 4010)."""
    resp = requests.get(BULK_URL.format(ym=ym), timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    name = next((n for n in zf.namelist() if n.upper().endswith(".CSV")), None)
    if not name:
        raise requests.RequestException(f"no CSV in {ym} balancete zip")
    raw = io.TextIOWrapper(zf.open(name), encoding="latin-1")
    for _ in range(3):          # 3 preamble lines before the header
        raw.readline()
    reader = csv.DictReader(raw, delimiter=";")
    by_cnpj: dict[str, dict[str, Any]] = {}
    for row in reader:
        if row.get("DOCUMENTO") != _DOC:
            continue
        conta = row.get("CONTA")
        if conta not in _WANT:
            continue
        cnpj = row.get("CNPJ")
        val = _num(row.get("SALDO"))
        if not cnpj or val is None:
            continue
        rec = by_cnpj.setdefault(cnpj, {"name": row.get("NOME_INSTITUICAO"), "raw": {}})
        rec["raw"][conta] = rec["raw"].get(conta, 0.0) + val / 1000.0   # R$ → R$ mil
    # collapse raw accounts → named lines
    out: dict[str, dict[str, Any]] = {}
    for cnpj, rec in by_cnpj.items():
        raw = rec["raw"]
        lines = {line: round(raw[code], 2) for line, code in LINE_CODES.items() if code in raw}
        outros = sum(raw[c] for c in OUTROS_CREDITOS_PDD_CODES if c in raw)
        if outros:
            lines[OUTROS_KEY] = round(-outros, 2)   # accounts are negative; positive magnitude
        if lines:
            out[cnpj] = {"name": rec["name"], "lines": lines}
    return out


def latest_month(today: dt.date | None = None) -> int:
    """Most recent month with a published bulk balancete (probe backwards)."""
    today = today or dt.date.today()
    y, m = today.year, today.month
    for _ in range(6):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        ym = y * 100 + m
        try:
            r = requests.head(BULK_URL.format(ym=ym), timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                return ym
        except requests.RequestException:
            continue
    raise requests.RequestException("Could not determine a balancete month")


def map_to_entities(month_data: dict[str, dict[str, Any]], *,
                    resolver: Callable[[dict[str, Any]], list[str]],
                    cnpj_resolver: Callable[[Any], str | None] | None = None,
                    ) -> dict[str, dict[str, Any]]:
    """Resolve institutions → {entity_id: {name, lines}} (largest crédito wins on collision).

    #149 — **CNPJ first, name second.** COSIF abbreviates ``BANCO`` to ``BCO``, which the
    alias map does not carry, so name-only matching resolved 63 of 169 institutions and
    missed Banco do Brasil entirely. The same CSV carries the CNPJ; an exact root match is
    direct evidence and is preferred over a name guess whenever it is available.
    """
    if cnpj_resolver is None:
        from src.synth import entities as _ent

        cnpj_resolver = _ent.resolve_by_cnpj
    best: dict[str, dict[str, Any]] = {}
    for cnpj, rec in month_data.items():
        name = rec.get("name")
        if not name:
            continue
        by_cnpj = cnpj_resolver(cnpj)
        if by_cnpj:
            ents = [by_cnpj]
        else:
            try:
                ents = resolver({"source": "News", "title": name, "institution": name}) or []
            except Exception:  # pragma: no cover
                ents = []
        cred = (rec.get("lines") or {}).get("credito") or 0
        for eid in ents:
            prev = best.get(eid)
            if prev is None or cred > ((prev.get("lines") or {}).get("credito") or 0):
                best[eid] = {"entity": eid, "cnpj": cnpj, "name": name, "lines": rec.get("lines") or {}}
    return best


def append_month(index: dict[str, Any] | None, ym: int, per_entity: dict[str, dict[str, Any]], *,
                 today: dt.date | None = None) -> dict[str, Any]:
    """Append one monthly point per entity (append-only — an existing month is a no-op)."""
    today = today or dt.date.today()
    records: dict[str, dict[str, Any]] = dict((index or {}).get("records") or {})
    for eid, rec in per_entity.items():
        entry = records.setdefault(eid, {"entity": eid, "name": rec.get("name"), "series": []})
        if rec.get("cnpj"):
            entry["cnpj"] = rec["cnpj"]      # the institution the month's lines came from
        if any(p.get("month") == ym for p in entry["series"]):
            continue
        entry["series"].append({"month": ym, **(rec.get("lines") or {})})
        entry["series"].sort(key=lambda p: p["month"])
        entry["name"] = rec.get("name") or entry.get("name")
    latest = max(ym, int((index or {}).get("latest_month") or 0))
    return {**_store_meta(index), "as_of": today.isoformat(), "latest_month": latest,
            "count": len(records), "records": records}


def _store_meta(index: dict[str, Any] | None) -> dict[str, Any]:
    """Top-level fields that document the store's definitions (kept on every write)."""
    meta = {k: v for k, v in (index or {}).items()
            if k in ("latest_pdd_quarter", "pdd_repair", "attribution_repair")}
    return {**meta,
            "line_map": {**LINE_CODES, OUTROS_KEY: "+".join(sorted(OUTROS_CREDITOS_PDD_CODES)),
                         "pdd": PDD_LINE_SOURCE},
            "series_breaks": SERIES_BREAKS}


# --- loan-loss provision stock (IF.data, quarterly) -------------------------------------

def _ifdata_ativo_url(quarter: int, *, top: int | None = None) -> str:
    url = (f"{IFDATA_BASE}/IfDataValores(AnoMes=@A,TipoInstituicao=@T,Relatorio=@R)"
           f"?@A={quarter}&@T={IFDATA_TIPO_INDIVIDUAL}&@R='{IFDATA_REL_ATIVO}'&$format=json")
    return url + (f"&$top={top}" if top else "")


def _col(nome: str | None) -> str:
    return (nome or "").split("\n")[0].strip()


def parse_pdd_stock(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{cnpj8: {pdd, carteira_bruta, def}} in R$ mil from IF.data Rel. 2 rows (one quarter).

    Old layout: group "Operações de Crédito", columns "Operações de Crédito (d1)" (gross) and
    "Provisão sobre Operações de Crédito (d2)". Res. 4.966 layout: "Valor Contábil Bruto (e1)" and
    "Perda Esperada (e2)". Only the credit-operations group: leasing and "outras operações com
    características de concessão de crédito" carry their own Perda Esperada and are left out."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if _col(r.get("Grupo")) != "Operações de Crédito" or r.get("Saldo") is None:
            continue
        code, col = str(r.get("CodInst") or ""), _col(r.get("NomeColuna"))
        if not code:
            continue
        v = float(r["Saldo"]) / 1000.0
        rec = out.setdefault(code, {})
        if col == "Perda Esperada":
            rec["pdd"], rec["def"] = round(abs(v), 2), PDD_DEF_RES4966
        elif col == "Provisão sobre Operações de Crédito":
            rec["pdd"], rec["def"] = round(abs(v), 2), PDD_DEF_LEGACY
        elif col in ("Valor Contábil Bruto", "Operações de Crédito"):
            rec["carteira_bruta"] = round(v, 2)
    return {c: rec for c, rec in out.items() if rec.get("pdd") is not None}


def fetch_pdd_stock(quarter: int) -> dict[str, dict[str, Any]]:
    from src.ingest.bcb_soundness import _get

    return parse_pdd_stock(_get(_ifdata_ativo_url(quarter)))


def latest_pdd_quarter(today: dt.date | None = None) -> int | None:
    """Newest quarter IF.data Rel. 2 (individual) has rows for, or None (probe with $top=1)."""
    from src.ingest.bcb_ifdata import _candidate_base_dates
    from src.ingest.bcb_soundness import _get

    for q in _candidate_base_dates(today):
        try:
            if _get(_ifdata_ativo_url(q, top=1), tries=2):
                return q
        except requests.RequestException:
            continue
    return None


def append_pdd_quarter(index: dict[str, Any], quarter: int,
                       stock: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Attach one quarter of the IF.data stock to every record with a known CNPJ root
    (append-only per quarter). Returns the index (mutated)."""
    for entry in ((index or {}).get("records") or {}).values():
        rec = stock.get(str(entry.get("cnpj") or ""))
        if not rec:
            continue
        pts = entry.setdefault("pdd_stock", [])
        if any(p.get("quarter") == quarter for p in pts):
            continue
        pts.append({"quarter": quarter, **rec})
        pts.sort(key=lambda p: p["quarter"])
    index["latest_pdd_quarter"] = max(quarter, int(index.get("latest_pdd_quarter") or 0))
    return index


def _quarter_index(q: int) -> int:
    return (q // 100) * 4 + ((q % 100) - 1) // 3


def trajectory(entry: dict[str, Any]) -> dict[str, Any]:
    """Latest value + month-over-month % move per line, from an entity's series[]."""
    s = entry.get("series") or []
    if not s:
        return {}
    last = s[-1]
    prev = s[-2] if len(s) > 1 else None
    out: dict[str, Any] = {"month": last.get("month")}
    for line in LINE_CODES:
        cur = last.get(line)
        out[line] = cur
        if prev and prev.get(line) not in (None, 0) and cur is not None:
            out[f"{line}_mom_pct"] = round(100 * (cur - prev[line]) / prev[line], 1)
    out["months"] = len(s)
    out.update(pdd_trajectory(entry))
    return out


def pdd_trajectory(entry: dict[str, Any]) -> dict[str, Any]:
    """Latest IF.data provision stock and its quarter-on-quarter change.

    ``pdd_mom_pct`` is the **monthly-equivalent** of the quarterly change (compounded), so the
    board's monthly thresholds keep their meaning; ``pdd_qoq_pct`` is the change as published.
    No change across a definition break (``pdd_break``), a gap of more than one quarter, or a
    book below the materiality guard (``pdd_guarded`` names the reason).
    A monthly point's own ``pdd`` (the pre-fix other-receivables number) is never read."""
    pts = [p for p in (entry.get("pdd_stock") or []) if p.get("pdd") is not None]
    if not pts:
        return {}
    last = pts[-1]
    out: dict[str, Any] = {"pdd": last["pdd"], "pdd_quarter": last["quarter"],
                           "pdd_def": last.get("def"), "pdd_basis": "ifdata_trimestral"}
    cart = last.get("carteira_bruta") or 0.0
    cov = 100 * last["pdd"] / cart if cart > 0 else None
    if cov is not None and cov <= 100:
        out["pdd_cobertura_pct"] = round(cov, 2)
    prev = pts[-2] if len(pts) > 1 else None
    guard = ("sem_carteira" if cov is None else "cobertura_implausivel" if cov > 100 else
             "carteira_pequena" if cart < PDD_MIN_CARTEIRA else
             "base_pequena" if prev and prev["pdd"] < PDD_MIN_PREV else None)
    if prev and prev.get("def") != last.get("def"):
        out["pdd_break"] = True
    elif guard and prev:
        out["pdd_guarded"] = guard
    elif (prev and prev["pdd"] and _quarter_index(last["quarter"]) - _quarter_index(prev["quarter"]) == 1):
        ratio = last["pdd"] / prev["pdd"]
        out["pdd_qoq_pct"] = round(100 * (ratio - 1), 1)
        out["pdd_mom_pct"] = round(100 * (ratio ** (1 / 3) - 1), 1)
    return out


def trajectory_by_entity(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{entity_id: trajectory} for entities with a series — the projection feed_builder joins onto
    entities[].balancete so the CRO axis can read the monthly slope (ADR 022 Phase 4/slope)."""
    out: dict[str, dict[str, Any]] = {}
    for eid, entry in ((index or {}).get("records") or {}).items():
        t = trajectory(entry)
        if t:
            out[eid] = t
    return out


def load_index(bucket: str, *, s3: Any | None = None) -> dict[str, Any]:
    import boto3

    s3 = s3 or boto3.client("s3")
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=INDEX_KEY)["Body"].read())
    except Exception:  # pragma: no cover
        return {}


def publish(index: dict[str, Any], bucket: str, *, s3: Any | None = None) -> str:
    import boto3

    s3 = s3 or boto3.client("s3")
    s3.put_object(Bucket=bucket, Key=INDEX_KEY,
                  Body=json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8"),
                  ContentType="application/json")
    return f"s3://{bucket}/{INDEX_KEY}"


def run(bucket: str | None = None, *, today: dt.date | None = None, force: bool = False,
        months: list[int] | None = None, s3: Any | None = None) -> dict[str, Any]:
    """Fetch month(s) → resolve → append, then the newest IF.data provision quarter.
    Default: the latest month with an append-only no-op guard (no-op only when neither a new month
    nor a new IF.data quarter is out). `months` backfills an explicit list (each appended if
    absent — history is never rewritten)."""
    from src.synth.entities import resolve_entities

    targets = list(months) if months else [latest_month(today)]
    pdd_q = latest_pdd_quarter(today)
    if not months and bucket and not force:
        idx0 = load_index(bucket, s3=s3)
        if (idx0.get("latest_month") == targets[0] and idx0.get("count")
                and (pdd_q is None or int(idx0.get("latest_pdd_quarter") or 0) >= pdd_q)):
            return {"status": "noop", "month": targets[0], "reason": "month and PDD quarter unchanged",
                    "records": idx0.get("count")}
    idx = load_index(bucket, s3=s3) if bucket else None
    total_mapped = 0
    for ym in sorted(targets):
        data = fetch_month(ym)
        per_entity = map_to_entities(data, resolver=resolve_entities)
        idx = append_month(idx, ym, per_entity, today=today)
        total_mapped += len(per_entity)
    pdd_attached = 0
    if idx and pdd_q:
        before = sum(len(e.get("pdd_stock") or []) for e in idx["records"].values())
        append_pdd_quarter(idx, pdd_q, fetch_pdd_stock(pdd_q))
        pdd_attached = sum(len(e.get("pdd_stock") or []) for e in idx["records"].values()) - before
    if bucket and idx and idx.get("count"):
        publish(idx, bucket, s3=s3)
    return {"status": "ok", "months": sorted(targets), "mapped": total_mapped,
            "pdd_quarter": pdd_q, "pdd_points_added": pdd_attached,
            "records": (idx or {}).get("count")}


# --- one-off repair of points stored before the PDD fix ---------------------------------

REPAIR_TAG = "pdd-ifdata-397"
BACKUP_KEY = f"backups/balancete/{REPAIR_TAG}/index.json"


def repair_pdd(index: dict[str, Any], *, cnpj_by_entity: dict[str, str],
               stock_by_quarter: dict[int, dict[str, dict[str, Any]]],
               today: dt.date | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Correct a stored index in memory. Returns (new index, change list). Idempotent.

    1. A monthly point on the 10-digit chart whose ``pdd`` holds the other-receivables sum is
       renamed to ``pdd_outros_creditos`` (value unchanged). Points before the switch are left
       alone (the live store never held one).
    2. Records missing ``cnpj`` get the CNPJ root the latest month resolved to.
    3. Each quarter of the IF.data stock is attached (append-only per quarter).
    """
    import copy

    today = today or dt.date.today()
    idx = copy.deepcopy(index or {})
    changes: list[dict[str, Any]] = []
    for eid, entry in sorted((idx.get("records") or {}).items()):
        for p in entry.get("series") or []:
            if (int(p.get("month") or 0) >= CHART_SWITCH and _LEGACY_POINT_KEY in p
                    and OUTROS_KEY not in p):
                v = p.pop(_LEGACY_POINT_KEY)
                p[OUTROS_KEY] = v
                changes.append({"entity": eid, "month": p["month"], "op": "rename_pdd_outros", "value": v})
        if not entry.get("cnpj") and cnpj_by_entity.get(eid):
            entry["cnpj"] = cnpj_by_entity[eid]
            changes.append({"entity": eid, "op": "set_cnpj", "value": entry["cnpj"]})
    for q in sorted(stock_by_quarter):
        before = {eid: len(e.get("pdd_stock") or []) for eid, e in (idx.get("records") or {}).items()}
        append_pdd_quarter(idx, q, stock_by_quarter[q])
        for eid, e in (idx.get("records") or {}).items():
            if len(e.get("pdd_stock") or []) > before.get(eid, 0):
                pt = next(p for p in e["pdd_stock"] if p["quarter"] == q)
                changes.append({"entity": eid, "quarter": q, "op": "add_pdd_stock",
                                "value": pt["pdd"], "def": pt.get("def")})
    idx.update(_store_meta(idx))
    if changes:
        idx["pdd_repair"] = {"tag": REPAIR_TAG, "on": today.isoformat(), "changes": len(changes)}
    return idx, changes


def cnpj_for_records(index: dict[str, Any], month: dict[str, dict[str, Any]],
                     per_entity: dict[str, dict[str, Any]]) -> dict[str, str]:
    """CNPJ root per stored record: today's resolution first, else the one institution of the
    latest month whose name equals the record's stored name (that row is where the stored lines
    came from — e.g. aliases filled by the pre-#149 name path). Ambiguous names get none."""
    by_name: dict[str, list[str]] = {}
    for cnpj, rec in month.items():
        by_name.setdefault(rec.get("name") or "", []).append(cnpj)
    out: dict[str, str] = {}
    for eid, entry in ((index or {}).get("records") or {}).items():
        if (per_entity.get(eid) or {}).get("cnpj"):
            out[eid] = per_entity[eid]["cnpj"]
        elif len(by_name.get(entry.get("name") or "", [])) == 1:
            out[eid] = by_name[entry["name"]][0]
    return out


def run_repair(bucket: str, *, quarters: list[int], apply: bool = False,
               s3: Any | None = None, today: dt.date | None = None) -> dict[str, Any]:
    """Dry run by default. With ``apply``: back the index up once to ``BACKUP_KEY`` (never
    overwritten on a re-run), then publish the repaired index."""
    import boto3
    from src.synth.entities import resolve_entities

    s3 = s3 or boto3.client("s3")
    index = load_index(bucket, s3=s3)
    if not index.get("records"):
        return {"status": "error", "reason": "empty or unreadable index"}
    ym = int(index["latest_month"])
    month = fetch_month(ym)
    per_entity = map_to_entities(month, resolver=resolve_entities)
    cnpj_by_entity = cnpj_for_records(index, month, per_entity)
    stock = {int(q): fetch_pdd_stock(int(q)) for q in quarters}
    new, changes = repair_pdd(index, cnpj_by_entity=cnpj_by_entity, stock_by_quarter=stock, today=today)
    no_cnpj = sorted(eid for eid, e in new["records"].items() if not e.get("cnpj"))
    summary: dict[str, Any] = {
        "status": "dry_run", "latest_month": ym, "quarters": sorted(stock),
        "ifdata_institutions": {q: len(v) for q, v in stock.items()},
        "records": len(new["records"]), "changes": len(changes),
        "by_op": {op: sum(1 for c in changes if c["op"] == op)
                  for op in ("rename_pdd_outros", "set_cnpj", "add_pdd_stock")},
        "records_without_cnpj": no_cnpj,
        "trajectory_sample": {eid: pdd_trajectory(new["records"][eid])
                              for eid in sorted(new["records"]) if new["records"][eid].get("pdd_stock")},
        "change_list": changes,
    }
    if apply and changes:
        try:
            s3.head_object(Bucket=bucket, Key=BACKUP_KEY)
            summary["backup"] = f"kept existing s3://{bucket}/{BACKUP_KEY}"
        except Exception:
            s3.put_object(Bucket=bucket, Key=BACKUP_KEY,
                          Body=json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8"),
                          ContentType="application/json")
            summary["backup"] = f"s3://{bucket}/{BACKUP_KEY}"
        summary["published"] = publish(new, bucket, s3=s3)
        summary["status"] = "applied"
    return summary


# --- one-off repair of points attributed to the wrong institution (pre-#149) -----------
#
# Audit 2026-11-29 (every stored point vs the bulk file for the record's ``cnpj``): the
# pre-#149 name path wrote a sister institution's lines under an entity, and the store is
# append-only, so the first wrong write stuck. ``bb`` held UBS BB BI (18520834), ``bmg`` held
# BMG Consignado (50585090), ``c6`` held C6 Consig (61348538) — 202604..202606 each — and
# ``ebury`` 202606 disagreed with BCB's republished file. Separately, 15 records hold a CNPJ the
# registry now assigns to another entity (``btg-corretora``/``btag11`` carry Banco BTG Pactual,
# ``ubs-bb-corretora`` carries UBS BB BI, ``morgan`` carries J.P. Morgan …): the name spray.

ATTRIBUTION_TAG = "attribution-cnpj-397"
ATTRIBUTION_BACKUP_KEY = f"backups/balancete/{ATTRIBUTION_TAG}/index.json"
_POINT_LINES = (*LINE_CODES, OUTROS_KEY)


def _point_lines(p: dict[str, Any]) -> dict[str, Any]:
    return {k: p[k] for k in _POINT_LINES if p.get(k) is not None}


def repair_attribution(index: dict[str, Any], *, months: dict[int, dict[str, dict[str, Any]]],
                       owner_of: Callable[[str], str | None],
                       today: dt.date | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Make every stored point equal the bulk file of its record's CNPJ. Returns (new index,
    change list). Idempotent; the input is not mutated.

    1. A record whose ``cnpj`` the registry assigns to **another** entity (``owner_of``) is
       moved to that entity when it has no record of its own, else dropped (the owner already
       holds the same institution). A CNPJ that resolves to nobody keeps its record.
    2. A point whose lines differ from ``months[m][cnpj]`` takes the bulk lines:
       ``reattribute_point`` when the stored lines are another CNPJ's row that month (``from``
       names it), ``restate_point`` otherwise (BCB republished the file). A CNPJ absent from a
       month's file leaves the point alone.
    3. The record's name follows its CNPJ's name in the latest fetched month.
    """
    import copy

    today = today or dt.date.today()
    idx = copy.deepcopy(index or {})
    recs: dict[str, dict[str, Any]] = idx.get("records") or {}
    changes: list[dict[str, Any]] = []
    for eid in sorted(recs):
        entry = recs[eid]
        owner = owner_of(entry.get("cnpj") or "")
        if not owner or owner == eid:
            continue
        del recs[eid]
        if owner in recs:
            changes.append({"entity": eid, "op": "drop_record", "cnpj": entry.get("cnpj"), "owner": owner})
        else:
            recs[owner] = {**entry, "entity": owner}
            changes.append({"entity": eid, "op": "move_record", "cnpj": entry.get("cnpj"), "to": owner})
    latest = max(months) if months else None
    for eid in sorted(recs):
        entry = recs[eid]
        cnpj = entry.get("cnpj")
        if not cnpj:
            continue
        for i, p in enumerate(entry.get("series") or []):
            month = months.get(int(p.get("month") or 0))
            src = (month or {}).get(cnpj)
            if not src:
                continue
            got, want = _point_lines(p), dict(src.get("lines") or {})
            if got == want:
                continue
            frm = sorted(c for c, r in month.items() if c != cnpj and (r.get("lines") or {}) == got)
            entry["series"][i] = {**{k: v for k, v in p.items() if k not in _POINT_LINES}, **want}
            changes.append({"entity": eid, "month": p["month"], "cnpj": cnpj,
                            "op": "reattribute_point" if frm else "restate_point",
                            **({"from": frm[0], "from_name": month[frm[0]].get("name")} if frm else {}),
                            "before": got, "after": want})
        name = ((months.get(latest) or {}).get(cnpj) or {}).get("name") if latest else None
        if name and entry.get("name") != name:
            changes.append({"entity": eid, "op": "set_name", "before": entry.get("name"), "after": name})
            entry["name"] = name
    idx["records"] = recs
    idx["count"] = len(recs)
    idx.update(_store_meta(idx))
    if changes:
        idx["attribution_repair"] = {"tag": ATTRIBUTION_TAG, "on": today.isoformat(), "changes": len(changes)}
    return idx, changes


def run_attribution_repair(bucket: str, *, apply: bool = False, s3: Any | None = None,
                           owner_of: Callable[[str], str | None] | None = None,
                           today: dt.date | None = None) -> dict[str, Any]:
    """Dry run by default: fetch every stored month's bulk file, compare, report. With ``apply``:
    back the index up once to ``ATTRIBUTION_BACKUP_KEY`` (never overwritten), then publish.
    Refuses to run when the CNPJ registry answers for none of the stored CNPJs (a registry
    outage would otherwise read as "nobody owns anything" and hide every move/drop)."""
    import boto3

    s3 = s3 or boto3.client("s3")
    if owner_of is None:
        from src.synth.entities import resolve_by_cnpj as owner_of
    index = load_index(bucket, s3=s3)
    if not index.get("records"):
        return {"status": "error", "reason": "empty or unreadable index"}
    owners = {e.get("cnpj"): owner_of(e.get("cnpj") or "") for e in index["records"].values()}
    if not any(owners.values()):
        return {"status": "error", "reason": "CNPJ registry resolved none of the stored CNPJs"}
    wanted = sorted({int(p["month"]) for e in index["records"].values() for p in e.get("series") or []})
    months = {ym: fetch_month(ym) for ym in wanted}
    new, changes = repair_attribution(index, months=months, owner_of=lambda c: owners.get(c), today=today)
    ops = ("move_record", "drop_record", "reattribute_point", "restate_point", "set_name")
    summary: dict[str, Any] = {
        "status": "dry_run", "months": wanted, "records_before": len(index["records"]),
        "records_after": len(new["records"]), "changes": len(changes),
        "by_op": {op: sum(1 for c in changes if c["op"] == op) for op in ops},
        "cnpj_unresolved": sorted(eid for eid, e in new["records"].items() if not owners.get(e.get("cnpj"))),
        "absent_from_bulk": sorted({f"{eid}:{p['month']}" for eid, e in new["records"].items()
                                    for p in e.get("series") or []
                                    if e.get("cnpj") not in months.get(int(p["month"]), {})}),
        "change_list": changes,
    }
    if apply and changes:
        try:
            s3.head_object(Bucket=bucket, Key=ATTRIBUTION_BACKUP_KEY)
            summary["backup"] = f"kept existing s3://{bucket}/{ATTRIBUTION_BACKUP_KEY}"
        except Exception:
            s3.put_object(Bucket=bucket, Key=ATTRIBUTION_BACKUP_KEY,
                          Body=json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8"),
                          ContentType="application/json")
            summary["backup"] = f"s3://{bucket}/{ATTRIBUTION_BACKUP_KEY}"
        summary["published"] = publish(new, bucket, s3=s3)
        summary["status"] = "applied"
    return summary


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """OncaFinancialsPipeline BalanceteTask (ADR 022 Phase 2). `{"months":[YYYYMM,...]}` backfills.
    `{"repair_pdd": {"quarters": [YYYYMM, ...], "apply": false}}` runs the one-off PDD repair
    (dry run unless ``apply`` is true). ``{"repair_attribution": {"apply": false}}`` re-derives every
    stored point from the bulk file of its record's CNPJ (same dry-run rule)."""
    import os

    bucket = os.environ.get("ONCA_DIGESTS_BUCKET")
    ev = event or {}
    if ev.get("repair_attribution"):
        body = run_attribution_repair(bucket, apply=ev["repair_attribution"].get("apply") is True)
    elif ev.get("repair_pdd"):
        rp = ev["repair_pdd"]
        body = run_repair(bucket, quarters=[int(q) for q in rp.get("quarters") or []],
                          apply=rp.get("apply") is True)
    else:
        body = run(bucket, force=bool(ev.get("force")), months=ev.get("months"))
    return {"statusCode": 200, "body": json.dumps(body, ensure_ascii=False)}
