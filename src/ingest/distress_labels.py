"""#397 M0: historical distress labels from the BCB resolution-regime register.

The live ingest of the same register is ``bcb_regimes`` (#362, active regimes only); this
module reuses its parser over the full history (closed regimes included).

Source: the register behind https://www.bcb.gov.br/estabilidadefinanceira/regimesresolucao —
``api/servico/sitebcb/regime_resolucao_ativo?filtro=(Situacao ne|eq 'Ativo')`` lists every
regime, ``api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=N`` gives each one's
type, start date, institution CNPJ and the decreeing act.

Rules:
- **Positives are official resolution regimes only**: liquidação extrajudicial, intervenção,
  RAET. The register lists nothing else. Registry exits (``distress/registry_exits.json``) are
  never a label: an exit carries no cause, and the ones seen so far were cooperative mergers
  (#361).
- **Institution fields only.** The detail page also lists the controllers and former
  administrators whose assets were frozen. Those people are never read into a record (the
  repo is public).
- **One event per institution episode.** Regimes on the same CNPJ within 24 months (an
  intervention, then the liquidation) are one event, dated by the first act.
- **Independent episodes.** Same-day decrees on several institutions (Rural 2013, Master 2025)
  and later decrees on the same name root within 24 months are one group episode. A model
  sees them as one failure, not four.
- **COSIF history.** An event counts for the go rule only if its CNPJ files a balancete in the
  12 months before the event (bank or non-bank bulk file).
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Iterable, Mapping

from src.ingest import bcb_regimes as regimes

CLOSED_URL = f"{regimes.BASE}/regime_resolucao_ativo?filtro=(Situacao%20ne%20%27Ativo%27)"
COSIF_URL = "https://www.bcb.gov.br/content/estabilidadefinanceira/cosif/{family}/{ym}{FAMILY}.{ext}"

POSITIVE_KINDS = frozenset({"liquidacao_extrajudicial", "intervencao", "raet"})
CREDIT_SEGMENTS = frozenset({
    "Banco Múltiplo", "Banco Comercial", "Banco de Investimento", "Banco de Desenvolvimento",
    "Caixa Econômica Estadual", "Sociedade de Crédito, Financiamento e Investimento",
    "Sociedade de Crédito Direto", "Sociedade de Crédito ao Microempreendedor",
    "Companhia Hipotecária", "Sociedade de Crédito Imobiliário",
    "Sociedade de Crédito Imobiliário - Repassadora"})
COOPERATIVE_SEGMENTS = frozenset({"Cooperativa de Crédito"})
# Per-institution monthly balancete (any CNPJ, cooperatives included; no bulk file covers them).
INDIVIDUAL_URL = ("https://www4.bcb.gov.br/fis/cosif/cont/balan/individualizados/"
                  "{ym}/4010/{ym}-4010-{cnpj8}.ZIP")
INDIVIDUAL_LAGS = (1, 2, 3, 6, 12)
BANK_SEGMENTS = frozenset({"Banco Múltiplo", "Banco Comercial", "Banco de Investimento",
                           "Banco de Desenvolvimento", "Caixa Econômica Estadual"})
EVENT_GAP_DAYS = 730
GO_MIN = 30
_STOP = {"banco", "bco", "s.a.", "s/a", "sa", "s.a", "de", "do", "da", "dos", "das", "cia", "companhia",
         "sociedade", "credito", "crédito", "financiamento", "e", "investimento", "investimentos",
         "cooperativa", "economia", "mutuo", "mútuo", "rural", "livre", "admissao", "admissão",
         "associados", "poupanca", "poupança", "servicos", "serviços", "financeiros", "ltda",
         "ltda.", "empregados", "servidores", "profissionais", "administradora", "consorcio",
         "consórcio", "consorcios", "consórcios", "distribuidora", "corretora", "titulos",
         "títulos", "valores", "mobiliarios", "mobiliários", "cambio", "câmbio"}


def cosif_url(ym: int, family: str = "Bancos") -> str:
    """The monthly bulk balancete: ``{ym}BANCOS.ZIP`` up to 2022-11, ``.csv.zip`` after."""
    return COSIF_URL.format(family=family, ym=ym, FAMILY=family.upper(),
                            ext="ZIP" if ym <= 202211 else "csv.zip")


LABEL_FIELDS = ("id", "name", "cnpj", "segment", "tipo", "kind", "situacao", "start", "end",
                "act", "act_url")


def label_row(detail: Mapping[str, Any]) -> dict[str, Any] | None:
    """A register detail reduced to the institution, via ``bcb_regimes.normalize``. People
    (``Responsavel``, the frozen-asset table), e-mails and sites are never kept."""
    r = regimes.normalize(dict(detail))
    if not r:
        return None
    out = {k: r[k] for k in LABEL_FIELDS}
    out["act"] = " ".join(str(out["act"]).split()).replace(" ,", ",") if out["act"] else None
    return out


def is_positive(row: Mapping[str, Any]) -> bool:
    """Only an official resolution regime with a start date is a positive. A registry exit
    (no ``kind``) never is: exits carry no cause and include cooperative mergers (#361)."""
    return row.get("kind") in POSITIVE_KINDS and bool(row.get("start")) and bool(row.get("cnpj"))


def events(rows: Iterable[Mapping[str, Any]], gap_days: int = EVENT_GAP_DAYS) -> list[dict[str, Any]]:
    """One event per institution episode: positive regimes on the same CNPJ root within
    ``gap_days`` (intervention then liquidation), dated by the first act."""
    by: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        if is_positive(r):
            by.setdefault(str(r["cnpj"])[:8], []).append(r)
    out: list[dict[str, Any]] = []
    for c8, rs in by.items():
        cur: dict[str, Any] | None = None
        last = None
        for r in sorted(rs, key=lambda r: str(r["start"])):
            d = dt.date.fromisoformat(str(r["start"]))
            if cur and last and (d - last).days <= gap_days:
                cur["chain"].append(_link(r))
                last = d
                continue
            cur = {"cnpj8": c8, "name": r.get("name"), "segment": r.get("segment"),
                   "event_date": d.isoformat(), "first_kind": r.get("kind"), "chain": [_link(r)]}
            last = d
            out.append(cur)
    return sorted(out, key=lambda e: (e["event_date"], e["cnpj8"]))


def _link(r: Mapping[str, Any]) -> dict[str, Any]:
    return {"kind": r.get("kind"), "start": r.get("start"), "end": r.get("end"),
            "act": r.get("act"), "act_url": r.get("act_url"),
            "falencia": regimes.is_falencia_closure(r.get("situacao")),
            "source": regimes.DETAIL_URL.format(id=r.get("id"))}


def ym_add(ym: int, k: int) -> int:
    y, m = divmod(ym // 100 * 12 + ym % 100 - 1 + k, 12)
    return y * 100 + m + 1


def attach_cosif(evs: list[dict[str, Any]], presence: Mapping[int, Mapping[str, set[str]]],
                 months: int = 12) -> list[dict[str, Any]]:
    """Mark the bulk balancete families (``B`` banks, ``S`` non-banks) in which the event's
    CNPJ appears during the ``months`` before the event month."""
    for e in evs:
        ym = int(e["event_date"][:7].replace("-", ""))
        snaps = sorted(s for s in presence if ym_add(ym, -months) <= s <= ym_add(ym, -1))
        e["cosif"] = sorted({fam for s in snaps for fam, ids in presence[s].items() if e["cnpj8"] in ids})
        e["cosif_snapshots"] = snaps
        e["credit"] = e.get("segment") in CREDIT_SEGMENTS
        e["bank"] = e.get("segment") in BANK_SEGMENTS
        e["lender"] = e["credit"] or e.get("segment") in COOPERATIVE_SEGMENTS
    return evs


def attach_individual(evs: list[dict[str, Any]], found: Mapping[str, int | None]) -> list[dict[str, Any]]:
    """Add family ``I`` (per-institution balancete, ``INDIVIDUAL_URL``) for events the bulk files
    miss. ``found`` maps cnpj8 to the base month found in the 12 months before, or None."""
    for e in evs:
        ym = found.get(e["cnpj8"])
        if ym and "I" not in e["cosif"]:
            e["cosif"] = sorted(e["cosif"] + ["I"])
            e["individual_month"] = ym
    return evs


def name_root(name: str | None) -> str:
    words = [w for w in re.findall(r"[\wÀ-ÿ./]+", (name or "").lower()) if w not in _STOP]
    return words[0] if words else ""


def episodes(evs: Iterable[Mapping[str, Any]], months: int = 24) -> list[dict[str, Any]]:
    """Group episodes. Same name root (generic words dropped) within ``months``, or a decree
    on the same day as another BANK's (Rural's four banks, 2013-08-02). Unrelated non-banks
    decreed in one batch stay separate."""
    eps: list[dict[str, Any]] = []
    for e in sorted(evs, key=lambda e: e["event_date"]):
        d, root = dt.date.fromisoformat(e["event_date"]), name_root(e.get("name"))
        bank = e.get("segment") in BANK_SEGMENTS
        hit = next((x for x in eps if (bank and x["bank"] and x["date"] == e["event_date"])
                    or (root and root in x["roots"]
                        and (d - dt.date.fromisoformat(x["last"])).days <= months * 31)), None)
        if hit:
            hit["members"].append(e["cnpj8"])
            hit["roots"].add(root)
            hit["last"] = e["event_date"]
            continue
        eps.append({"date": e["event_date"], "last": e["event_date"], "roots": {root} - {""},
                    "members": [e["cnpj8"]], "bank": bank})
    return [{"date": x["date"], "members": x["members"]} for x in eps]


def count(evs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """The M0 counts behind the go/no-go, per scope."""
    scopes = {"bank_file": [e for e in evs if "B" in e.get("cosif", [])],
              "credit_institutions": [e for e in evs if e.get("cosif") and e.get("credit")],
              "lenders": [e for e in evs if e.get("cosif") and e.get("lender")],
              "any_cosif": [e for e in evs if e.get("cosif")]}
    return {k: {"institution_events": len(v), "independent_episodes": len(episodes(v))}
            for k, v in scopes.items()} | {"all_events": len(evs)}


def cosif_cnpjs(path: Any) -> set[str]:
    """The CNPJ roots in one bulk balancete zip (both header layouts: ``#DATA_BASE;…;CNPJ``
    since 2010-12, ``DATA;CNPJ;…`` before)."""
    import zipfile

    with zipfile.ZipFile(path) as z:
        name = next((n for n in z.namelist() if n.upper().endswith(".CSV")), None)
        if not name:
            return set()
        lines = z.read(name).decode("latin-1").splitlines()
    head = next((i for i, l in enumerate(lines[:20]) if "CNPJ" in l and ";" in l), None)
    if head is None:
        return set()
    ci = [c.strip() for c in lines[head].lstrip("#").split(";")].index("CNPJ")
    return {p[ci].strip().zfill(8) for p in (l.split(";") for l in lines[head + 1:])
            if len(p) > ci and p[ci].strip().isdigit()}
