"""#397 M2: historical IF.data prudential series for every lender, quarterly (local backfill).

Two IF.data reports, one request each per quarter, for all institutions at once:

- **Basileia** (``Informações de Capital``, report 5) at ``TipoInstituicao=1`` (prudential
  conglomerates and independent institutions). A row's ``CodInst`` is the CNPJ root of an
  independent institution or a ``C…`` prudential-conglomerate code.
- **Credit by risk level** (report 8, Res. 2.682 levels AA–H) at ``TipoInstituicao=2``
  (financial conglomerates and independent institutions): ``E``–``H`` over ``Total Geral`` is
  the non-performing proxy (``npl_eh``), ``H`` alone the loss proxy (``npl_h``).

An institution inside a conglomerate gets the conglomerate's value, matched through that
quarter's ``IfDataCadastro`` (``CodConglomeradoPrudencial`` for report 5,
``CodConglomeradoFinanceiro`` for report 8). Each value records which level it came from
(``*_level``: ``own`` or ``conglomerate``), so a model can tell them apart.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

BASE = "https://olinda.bcb.gov.br/olinda/servico/IFDATA/versao/v1/odata"
_VALORES = (BASE + "/IfDataValores(AnoMes=@AnoMes,TipoInstituicao=@TipoInstituicao,Relatorio=@Relatorio)"
            "?@AnoMes={ym}&@TipoInstituicao={tipo}&@Relatorio=%27{rel}%27&$format=json&$top=200000")
BASILEIA_URL = _VALORES.format(ym="{ym}", tipo=1, rel=5) + \
    "&$filter=startswith(NomeColuna,%27%C3%8Dndice%20de%20Basileia%27)"
RISK_URL = _VALORES.format(ym="{ym}", tipo=2, rel=8)
BAD_LEVELS = ("E", "F", "G", "H")
FIELDS = ("basileia", "basileia_level", "npl_eh", "npl_h", "npl_level")


def basileia(rows: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """CodInst → Basileia ratio (a fraction: 0.15 = 15%)."""
    return {str(r["CodInst"]): float(r["Saldo"]) for r in rows
            if str(r.get("NomeColuna", "")).startswith("Índice de Basileia") and r.get("Saldo") is not None}


def risk_levels(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, float]]:
    """CodInst → {npl_eh, npl_h}: shares of the classified portfolio (``Total Geral``)."""
    by: dict[str, dict[str, float]] = {}
    for r in rows:
        if r.get("Saldo") is None:
            continue
        by.setdefault(str(r["CodInst"]), {})[str(r["NomeColuna"]).strip()] = float(r["Saldo"])
    out = {}
    for cod, lv in by.items():
        total = lv.get("Total Geral") or 0.0
        if total > 0:
            out[cod] = {"npl_eh": round(sum(lv.get(k, 0.0) for k in BAD_LEVELS) / total, 6),
                        "npl_h": round(lv.get("H", 0.0) / total, 6)}
    return out


def attach(cnpjs: Iterable[str], cadastro: Iterable[Mapping[str, Any]], bas: Mapping[str, float],
           risk: Mapping[str, Mapping[str, float]]) -> dict[str, dict[str, Any]]:
    """CNPJ root → the quarter's prudential fields, own value first, else the conglomerate's."""
    cad = {str(r["CodInst"]).zfill(8): r for r in cadastro if str(r.get("CodInst") or "").isdigit()}
    out = {}
    for c in cnpjs:
        row: dict[str, Any] = {k: None for k in FIELDS}
        cr = cad.get(c) or {}
        for code, level in ((c, "own"), (cr.get("CodConglomeradoPrudencial"), "conglomerate")):
            if code and code in bas:
                row["basileia"], row["basileia_level"] = bas[code], level
                break
        for code, level in ((c, "own"), (cr.get("CodConglomeradoFinanceiro"), "conglomerate"),
                            (cr.get("CodConglomeradoPrudencial"), "conglomerate")):
            if code and code in risk:
                row.update(risk[code])
                row["npl_level"] = level
                break
        out[c] = row
    return out
