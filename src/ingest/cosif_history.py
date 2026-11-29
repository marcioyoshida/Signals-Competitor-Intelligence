"""#397 M1: historical COSIF balancete panel for every lender, 2010 onward (local backfill).

The live ``bcb_balancete`` keeps tracked entities only and appends to ``balancete/index.json``.
This module never touches that store. It parses the same BCB files for **all** institutions
into a panel (one row per CNPJ root and base month) that an early-warning model trains on.

Sources:
- banks: ``cosif/Bancos/{ym}BANCOS.ZIP`` (``.csv.zip`` from 2022-12), monthly;
- non-bank institutions: ``cosif/Sociedades/{ym}SOCIEDADES…``, monthly;
- credit cooperatives: no bulk file. One per-institution file per cooperative,
  ``individualizados/{ym}/4010/{ym}-4010-{cnpj8}.ZIP``, sampled quarterly (owner, 2026-11-29),
  for the singular cooperatives (``Tcb`` B3S) that IF.data ``IfDataCadastro`` lists that quarter.

**Two pinned charts.** COSIF changed in 2025-01 (CMN Res. 4.966): bulk-file account codes went
from 8 to 10 digits, and the loan-loss provision accounts were split. Each row carries
``chart`` (``cosif8`` or ``cosif10``), set by its base month, so a model can treat the switch
as a series break. Per-institution files write new-chart codes in 8 digits. The ``cosif10`` codes are the live map's (``bcb_balancete.LINE_CODES`` and
``OUTROS_CREDITOS_PDD_CODES``), imported, not copied.

Values are in R$ mil (thousands), as in the live store. Only document 4010 (the monthly
balancete) is kept; 4016 (the half-year balance) and the conglomerate documents are not.
"""
from __future__ import annotations

import io
import zipfile
from typing import Any, Iterable, Mapping

from src.ingest import bcb_balancete as live

BULK_FAMILIES = ("Bancos", "Sociedades")
INDIVIDUAL_URL = ("https://www4.bcb.gov.br/fis/cosif/cont/balan/individualizados/"
                  "{ym}/4010/{ym}-4010-{cnpj8}.ZIP")
CADASTRO_URL = ("https://olinda.bcb.gov.br/olinda/servico/IFDATA/versao/v1/odata/"
                "IfDataCadastro(AnoMes=@AnoMes)?@AnoMes={ym}&$format=json&$top=20000")
COOP_TCB = "B3S"
MAP_VERSION = "cosif-panel-v2"  # bump on any change to CHARTS or the columns (v2: IF.data prudential fields)
DOC = "4010"

LINES = ("credito", "depositos", "patrimonio_liquido", "disponibilidades", "ativo_total", "pdd",
         "provision_expense_ytd")
# Lines summed over several accounts.
SUMMED = frozenset({"ativo_total", "pdd"})
# Stored as a positive magnitude.
MAGNITUDE = frozenset({"pdd", "provision_expense_ytd"})
CHARTS: dict[str, dict[str, frozenset[str]]] = {
    # Up to 2024 (8 digits; before 2010-12 zero-padded to 10, "0016000001").
    "cosif8": {"credito": frozenset({"16000001"}), "depositos": frozenset({"41000007"}),
               "patrimonio_liquido": frozenset({"60000002"}),
               "disponibilidades": frozenset({"11000006"}),
               # Group 1 (circulante e realizável) + group 2 (permanente). Never 39999993
               # "TOTAL GERAL DO ATIVO": it includes the memorandum (compensação) accounts.
               "ativo_total": frozenset({"10000007", "20000004"}),
               # Stock of (-) provisões para operações de crédito + para outros créditos.
               "pdd": frozenset({"16900008", "18900006"}),
               # (-) Aprovisionamentos e ajustes patrimoniais, year to date. Broader than credit
               # (contingencies too): not comparable with the cosif10 line.
               "provision_expense_ytd": frozenset({"81800009"})},
    # From 2025 (10 digits, CMN Res. 4.966).
    "cosif10": {**{k: frozenset({v}) for k, v in live.LINE_CODES.items()},
                "ativo_total": frozenset({"1000000009", "2000000008"}),
                # The bulk file no longer publishes the stock of provisions on credit
                # operations (BB 2024-12: 58.7 bn in 16900008; 2026-06: none in group 16). The
                # live map's OUTROS_CREDITOS_PDD_CODES cover other receivables only, so the stock stays empty
                # here rather than mixing two definitions.
                "pdd": frozenset(),
                # (-) Despesas de provisão para risco de crédito, year to date.
                "provision_expense_ytd": frozenset({"8199200005"})},
}
CHART_SWITCH = 202501   # first base month on the 10-digit chart (every bulk file agrees)
# The per-institution files write a new-chart code as the first 8 digits of the bulk file's
# 10 (1600000007 → 16000000; 8199200005 → 81992000): same shape as an old 8-digit code, so the
# chart comes from the base month, never from the code length.
_CODE_LINE = {chart: {code: line for line, codes in m.items() for code in codes}
              for chart, m in CHARTS.items()}
_CODE_LINE["cosif10"].update({code[:8]: line for code, line in list(_CODE_LINE["cosif10"].items())})


def bulk_url(ym: int, family: str) -> str:
    ext = "ZIP" if ym <= 202211 else "csv.zip"
    return (f"https://www.bcb.gov.br/content/estabilidadefinanceira/cosif/{family}/"
            f"{ym}{family.upper()}.{ext}")


def normal_code(code: str) -> str:
    """Files before 2010-12 zero-pad the 8-digit codes to 10 ("0016000001")."""
    c = code.strip()
    return c[2:] if len(c) == 10 and c.startswith("00") else c


def chart_for(ym: int) -> str:
    return "cosif10" if ym >= CHART_SWITCH else "cosif8"


def _num(v: str) -> float | None:
    v = (v or "").strip().replace(" ", "")
    if not v:
        return None
    try:
        return float(v.replace(".", "").replace(",", ".")) if "," in v else float(v)
    except ValueError:
        return None


def read_csv(data: bytes | io.BytesIO | str) -> list[str]:
    """The lines of the one CSV inside a balancete zip (latin-1)."""
    src = io.BytesIO(data) if isinstance(data, bytes) else data
    with zipfile.ZipFile(src) as z:
        name = next((n for n in z.namelist() if n.upper().endswith(".CSV")), None)
        return z.read(name).decode("latin-1").splitlines() if name else []


def _columns(header: str) -> dict[str, int]:
    """Both header layouts: ``#DATA_BASE;DOCUMENTO;CNPJ;…;CONTA;NOME_CONTA;SALDO`` (2010-12 on)
    and ``DATA;CNPJ;NOME INSTITUICAO;ATRIBUTO;DOCUMENTO;CONTA;NOME CONTA;SALDO`` (before)."""
    cols = [c.strip().upper().replace(" ", "_") for c in header.lstrip("#").split(";")]
    idx = {c: i for i, c in enumerate(cols)}
    return {"ym": idx.get("DATA_BASE", idx.get("DATA")), "doc": idx.get("DOCUMENTO"),
            "cnpj": idx["CNPJ"], "name": idx.get("NOME_INSTITUICAO"), "account": idx["CONTA"],
            "value": idx["SALDO"], "taxonomy": idx.get("TAXONOMIA")}


def parse(lines: Iterable[str], *, source: str) -> list[dict[str, Any]]:
    """One panel row per (CNPJ root, base month) of document 4010, with the pinned lines.
    A row has a value for a line only if the institution reported one of its accounts."""
    it = iter(lines)
    col = None
    for line in it:
        if "CNPJ" in line and ";" in line and "CONTA" in line.upper():
            col = _columns(line)
            break
    if col is None:
        return []
    rows: dict[tuple[str, int], dict[str, Any]] = {}
    for line in it:
        p = line.split(";")
        if len(p) <= max(v for v in col.values() if v is not None):
            continue
        if col["doc"] is not None and p[col["doc"]].strip() != DOC:
            continue
        cnpj = p[col["cnpj"]].strip().zfill(8)
        try:
            ym = int(p[col["ym"]].strip()[:6])
        except (TypeError, ValueError):
            continue
        code = normal_code(p[col["account"]])
        chart = chart_for(ym)
        line_id = _CODE_LINE[chart].get(code)
        key = (cnpj, ym)
        row = rows.get(key)
        if row is None:
            row = rows[key] = {"cnpj8": cnpj, "ym": ym, "chart": chart, "source": source,
                               "name": p[col["name"]].strip() if col["name"] is not None else None,
                               "taxonomy": p[col["taxonomy"]].strip() if col["taxonomy"] is not None else None,
                               **{k: None for k in LINES}}
        if line_id:
            v = _num(p[col["value"]])
            if v is not None:
                v = abs(v) if line_id in MAGNITUDE else v
                row[line_id] = (row[line_id] or 0.0) + v if line_id in SUMMED else v
    return [_scaled(r) for r in rows.values()]


def _scaled(r: dict[str, Any]) -> dict[str, Any]:
    """Saldo is in reais; the panel is in R$ mil, like the live store."""
    for k in LINES:
        if r[k] is not None:
            r[k] = round(r[k] / 1000.0, 3)
    return r


def cooperatives(cadastro: Iterable[Mapping[str, Any]]) -> list[str]:
    """CNPJ roots of the singular credit cooperatives operating that quarter: ``Tcb`` B3S,
    active or under a resolution regime (a failing cooperative must stay in the panel)."""
    return sorted({str(r["CodInst"]).zfill(8) for r in cadastro
                   if r.get("Tcb") == COOP_TCB and r.get("Situacao") in ("A", "LE")
                   and str(r.get("CodInst") or "").isdigit()})


def quarter_months(start: int, end: int) -> list[int]:
    return [y * 100 + m for y in range(start // 100, end // 100 + 1) for m in (3, 6, 9, 12)
            if start <= y * 100 + m <= end]


def months(start: int, end: int) -> list[int]:
    return [y * 100 + m for y in range(start // 100, end // 100 + 1) for m in range(1, 13)
            if start <= y * 100 + m <= end]
