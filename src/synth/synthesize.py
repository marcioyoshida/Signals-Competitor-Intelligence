"""Build flagged narratives from candidates — LLM preferred, heuristic fallback."""
from __future__ import annotations

import datetime as dt
from typing import Any

from src.synth import bedrock_llm, citations, fmt_br, narrative_guards
from src.synth.entities import known_parents

# Brazil runs UTC-3 year-round (no DST since 2019). The pipeline fires a few
# times per day inside office hours (BRT), so the operator's "today" is the BRT
# calendar day, not UTC's. run_date partitions narratives by the day Onça
# surfaced them; run_at additionally stamps the wall-clock time of the run so
# the card can show which intraday pass (e.g. 06:45 vs 12:30) last changed it.
_BRT = dt.timezone(dt.timedelta(hours=-3))


def run_date_today() -> str:
    return dt.datetime.now(_BRT).date().isoformat()


def run_at_now() -> str:
    return dt.datetime.now(_BRT).replace(microsecond=0).isoformat()


SYSTEM = (
    "You are a competitive-intelligence analyst for Brazilian financial services. "
    "Write the briefing in Brazilian Portuguese (pt-BR) — the readers are "
    "non-bilingual executives. Write a short flagged briefing (3–6 sentences). "
    "When a Source provides an http(s) URL, cite the claim by pasting that URL "
    "verbatim as plain text. If a Source has no URL, refer to it by name only — "
    "never write a URL, the literal word 'None', angle brackets like "
    "'<BCB-Autorizacoes>', or a placeholder such as '(URL: ...)'. "
    "Do not invent URLs or numbers. If uncertain, say so. "
    "Prefer Portuguese for regulatory titles when present. "
    "The briefing is standalone: do NOT open with a connective such as "
    "'Além disso', 'Ademais', 'Também' or 'Por fim' — there is no prior text. "
    "Return only the briefing prose — no title, heading, or markdown."
)
# 2026-10-04: date/regulator/SEC rules were tried here and measured on live candidates (3 runs
# each): any addition — even just "Today:" plus per-source dates — cut the URLs the model pastes
# on BCB-comunicado briefings from ~4-5 to ~1. Those failure shapes are caught by
# narrative_guards instead, so the prompt stays as it was.

# pt-BR discourse connectors that presume preceding text. When the LLM opens a
# (often single-signal) narrative with one of these, the card reads as truncated
# ("Além disso, o fundo Kinea…" with nothing before it). Stripped post-hoc — the
# prompt asks the model to avoid them, but the model doesn't always comply.
_DANGLING_OPENERS = (
    "além do mais", "além disso", "da mesma forma", "de igual modo",
    "por sua vez", "por outro lado", "dessa forma", "desse modo",
    "por último", "por fim", "adicionalmente", "outrossim", "igualmente",
    "ademais", "também", "assim", "ainda", "ademais disso",
)


def _strip_dangling_opener(text: str) -> str:
    """Drop a leading connective ('Além disso,') that presumes prior text.

    Only strips when the connector is immediately followed by a comma — the
    unambiguous discourse-marker form — so subordinating uses ('Ainda que…',
    'Assim como…') are left intact. Re-capitalizes the new first word.
    """
    s = (text or "").lstrip()
    low = s.lower()
    for op in _DANGLING_OPENERS:
        if low.startswith(op) and s[len(op):len(op) + 1] == ",":
            rest = s[len(op) + 1:].lstrip()
            return (rest[0].upper() + rest[1:]) if rest else s
    return s

ENTITY_LABELS = {
    "previ": "Previ (BB)", "petros": "Petros (Petrobras)", "funcef": "Funcef (Caixa)",
    "valia": "Valia (Vale)",
    "opea_sec": "Opea Securitizadora", "true_sec": "True Securitizadora",
    "virgo_sec": "Virgo Securitizadora", "cerc": "CERC",
    "bradesco_seguros": "Bradesco Seguros", "sulamerica": "SulAmérica",
    "caixa_seguradora": "Caixa Seguradora", "mapfre": "MAPFRE Brasil",
    "tokio_marine": "Tokio Marine", "zurich_seguros": "Zurich Seguros",
    "allianz_seguros": "Allianz Brasil",
    "nubank": "Nubank / Nu Holdings",
    "stone": "Stone / StoneCo",
    "pagseguro": "PagSeguro / PagBank",
    "inter": "Inter&Co",
    "xp": "XP Inc / XP Investimentos",
    "itau": "Itaú",
    "btg": "BTG Pactual",
    "bradesco": "Bradesco",
    "santander": "Santander",
    "bb": "Banco do Brasil",
    "caixa": "Caixa Econômica Federal",
    "picpay": "PicPay",
    "mercado_pago": "Mercado Pago",
    "c6": "C6 Bank",
    "original": "Banco Original",
    "neon": "Neon",
    "creditas": "Creditas",
    "recargapay": "RecargaPay",
    "infinitepay": "InfinitePay (CloudWalk)",
    "nomad": "Nomad",
}

# Plain pt-BR names for the signal "lenses" (data sources fused into a narrative).
LENS_LABELS = {
    "regulatory": "Regulatório (BCB)",
    "fatos": "Fato Relevante (CVM)",
    "dou": "Diário Oficial (DOU)",
    "sec": "Documentos SEC (EUA)",
    "ofertas": "Ofertas de distribuição (CVM)",
    "inf_diario": "Patrimônio de fundos (CVM)",
    "funds": "Registro de fundos (CVM)",
    "pix": "Movimentação Pix",
    "juros": "Juros médios (BCB)",
    "entrants": "Novos entrantes (BCB)",
    "news": "Imprensa (notícias)",
    "market": "Participação de mercado",
}


def synthesize_candidate(
    candidate: dict[str, Any],
    *,
    use_llm: bool = True,
) -> dict[str, Any] | None:
    """Return a narrative record with enforced citations, or None if unusable."""
    sources = list(candidate.get("sources") or [])
    raw_text: str | None = None
    mode = "heuristic"

    if use_llm:
        prompt = _build_prompt(candidate)
        raw_text = bedrock_llm.converse(
            prompt,
            model_id=bedrock_llm.DEFAULT_SYNTH_MODEL,
            system=SYSTEM,
        )
        if raw_text:
            mode = "llm"

    guards: dict[str, Any] = {}
    if raw_text and mode == "llm":
        g = narrative_guards.apply(raw_text, sources, run_date_today())
        if g["dropped_regulator"] or g["dropped_stale_future"] or g["sec_fixed"]:
            guards = {k: v for k, v in g.items() if k != "text" and v}
            print(f"synthesize: guards on {candidate.get('id')}: "
                  f"{ {k: (len(v) if isinstance(v, list) else v) for k, v in guards.items()} }")
        raw_text = g["text"] or None

    if not raw_text:
        raw_text = _heuristic_narrative(candidate)
        mode = "heuristic"

    guarded = citations.enforce_citations(raw_text, sources)
    if not guarded["ok"]:
        raw_text = _heuristic_narrative(candidate, force_urls=True)
        guarded = citations.enforce_citations(raw_text, sources)
        mode = "heuristic"
        if not guarded["ok"]:
            return None

    return {
        "id": candidate.get("id"),
        "kind": candidate.get("kind"),
        "entity": candidate.get("entity"),
        "entities": candidate.get("entities") or [],
        "lenses": candidate.get("lenses") or [],
        "is_alert": bool(candidate.get("is_alert")),
        "threat_score": candidate.get("threat_score"),
        "threat_factors": candidate.get("threat_factors") or {},
        "threat_score_note": "estimated_v1",
        "narrative": _strip_dangling_opener(guarded["narrative"]),
        "citations": guarded["citations"],
        "dropped_urls": guarded["dropped_urls"],
        "mode": mode,
        # sentences the deterministic guards removed/changed (narrative_guards), for audit
        **({"guards": guards} if guards else {}),
        # run_date = when Onça surfaced it (partitions S3 + drives the feed
        # window/timeline); as_of = age of the underlying source data ("dados de").
        # These diverge when a source lags (e.g. CVM Informe Diário over a weekend).
        "run_date": run_date_today(),
        "run_at": run_at_now(),
        "as_of": candidate.get("as_of") or run_date_today(),
        "data_as_of": candidate.get("data_as_of") or {},
        "source_ids": [s.get("id") for s in sources if s.get("id")],
        # #195: the ingest-time federal_acts call per regulatory source, so a reg card built from
        # this (LLM-fused) narrative takes its industries from the ACT, not a regex over the prose.
        "source_acts": source_acts(sources),
    }


def source_acts(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact per-act classification of the regulatory sources ({id, ref, industries,
    compliance_tags, severity}); ``ref`` is the act's own name ("Resolução BCB 589" / the DOU
    title) so the regulatory axis can bind it to the instrument it threads."""
    out: list[dict[str, Any]] = []
    for s in sources or []:
        if not isinstance(s, dict) or s.get("kind") != "regulatory" or not s.get("severity"):
            continue
        ref = s.get("title") or " ".join(str(x) for x in (s.get("doc_type"), s.get("number")) if x)
        out.append({"id": s.get("id"), "ref": str(ref or "")[:160],
                    "industries": list(s.get("industries") or []),
                    "compliance_tags": list(s.get("compliance_tags") or []),
                    "severity": s.get("severity")})
    return out


def _build_prompt(candidate: dict[str, Any]) -> str:
    lines = [
        f"Entity: {candidate.get('entity') or candidate.get('entities') or 'n/a'}",
        f"Lenses: {', '.join(candidate.get('lenses') or [])}",
        "Sources (use only these URLs):",
    ]
    for s in candidate.get("sources") or []:
        url = s.get("url")
        url_field = url if url else "(no link — refer by name, do not write a URL)"
        lines.append(
            f"- lens={s.get('_lens')} id={s.get('id')} source={s.get('source')} "
            f"url={url_field} summary={_one_line(s)}"
        )
    lines.append("")
    lines.append("Write the flagged briefing now, fusing the lenses into one narrative.")
    return "\n".join(lines)


def _pct_br(v: Any) -> str:
    """A ``pct_change`` (already in percent units) as pt-BR display text: 75.62 → "75,62%" (#405 —
    the raw float reached the briefing as "variação percentual de 106.52" and the Ask answer
    copied it). A non-numeric value passes through unchanged."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return str(v)
    return fmt_br.pct(x, 2)


def _one_line(src: dict[str, Any]) -> str:
    for key in (
        "subject",
        "fund_name",
        "issuer",
        "name",
        "company",
        "institution",
        "security",
        "modality",
        "ticker",
        "form",
    ):
        if src.get(key):
            extra = ""
            if src.get("pct_change") is not None:
                extra = f" pct_change={_pct_br(src.get('pct_change'))}"
            if src.get("pl") is not None:
                extra += f" pl={src.get('pl')}"
            return f"{src[key]}{extra}"[:220]
    return str(src.get("id") or "")[:80]


def _heuristic_narrative(
    candidate: dict[str, Any],
    *,
    force_urls: bool = False,
) -> str:
    """Deterministic multi-lens briefing from structured fields."""
    seed = candidate.get("seed") or {}
    related = candidate.get("related") or []
    entity = candidate.get("entity")
    entity_label = ENTITY_LABELS.get(str(entity or ""), str(entity or "").title() or None)
    parts: list[str] = []

    if candidate.get("kind") == "entity_fusion" and entity_label:
        lenses = ", ".join(LENS_LABELS.get(l, l) for l in (candidate.get("lenses") or []))
        parts.append(
            f"Sinais combinados sobre {entity_label}, cruzando várias fontes "
            f"({lenses})."
        )

    parts.append(_describe_signal(seed))
    for rel in related[:4]:
        parts.append(_describe_signal(rel, prefix="Relacionado"))

    if force_urls:
        for s in candidate.get("sources") or []:
            if s.get("url"):
                parts.append(f"Fonte: {s['url']}")  # #400: PT — the model echoed "Source:" into cards

    return " ".join(p for p in parts if p)


_DOU_ORGANS = [
    ("Defesa Econômica", "CADE"),
    ("Seguros Privados", "SUSEP"),
    ("Previdência Complementar", "PREVIC"),
    ("Banco Central", "BACEN"),
    ("Valores Mobiliários", "CVM"),
    ("Conselho Nacional de Seguros", "CNSP"),
    ("Conselho Monetário", "CMN"),
    ("Secretaria de Prêmios e Apostas", "SPA"),          # #174
    ("Atos do Poder Executivo", "Poder Executivo"),      # MPs, decrees
    ("Presidência da República", "Presidência"),
    ("Ministério da Fazenda/Gabinete do Ministro", "Min. Fazenda"),
]


def _dou_organ(organ: str | None) -> str:
    """Short label for a DOU publishing body (from its hierarchyStr)."""
    text = organ or ""
    for needle, short in _DOU_ORGANS:
        if needle in text:
            return short
    return (text.split("/")[-1] or "DOU")[:40]


def _describe_signal(sig: dict[str, Any], prefix: str = "") -> str:
    lens = sig.get("_lens") or ""
    url = sig.get("url") or ""
    alert = " (novo)" if sig.get("is_new") else ""  # #400: "[NOVO]" leaked into cards as a raw tag
    head = f"{prefix}: " if prefix else ""

    if lens == "fatos":
        return (
            f"{head}{sig.get('doc_type') or 'Fato Relevante'}{alert}: "
            f"{sig.get('company') or sig.get('name') or 'companhia'} — "
            f"{sig.get('subject') or 'n/d'}. {url}"
        ).strip()
    if lens == "dou":
        organ = _dou_organ(sig.get("organ"))
        return (
            f"{head}Diário Oficial{alert} ({organ}): "
            f"{sig.get('title') or sig.get('subject') or 'ato'}. {url}"
        ).strip()
    if lens == "news":
        return (
            f"{head}Imprensa{alert} ({sig.get('publisher') or 'notícia'}): "
            f"{sig.get('title') or sig.get('subject') or ''}. {url}"
        ).strip()
    if lens == "regulatory" or sig.get("doc_type") or sig.get("subject"):
        return (
            f"{head}Regulatório{alert}: {sig.get('doc_type') or 'documento'} "
            f"{sig.get('number') or ''} — {sig.get('subject') or 'n/d'}. {url}"
        ).strip()
    if lens == "sec" or sig.get("ticker") and sig.get("form"):
        subj = (sig.get("subject") or "").strip()
        if not subj and isinstance(sig.get("text"), str):
            subj = sig["text"][:240].replace("\n", " ").strip()
        subj_s = f" — {subj}" if subj else ""
        return (
            f"{head}Documento SEC{alert}: {sig.get('ticker')} {sig.get('form')} "
            f"({sig.get('company') or ''}) protocolado {sig.get('filed') or ''}"
            f"{subj_s}. {url}"
        ).strip()
    if lens == "ofertas" or sig.get("issuer") or sig.get("security"):
        amt = sig.get("amount")
        amt_s = f" valor={amt}" if amt is not None else ""
        return (
            f"{head}Oferta CVM{alert}: {sig.get('security') or 'instrumento'} por "
            f"{sig.get('issuer') or 'emissor'}; líder {sig.get('leader') or 'n/d'}"
            f"{amt_s}. {url}"
        ).strip()
    # FIAGRO agri-funds events (task b) — checked ahead of the PL-move branch
    # below since a cotista-move row is on the "funds" lens too (reused, not a
    # dedicated lens) and must not be described with the wrong metric's %.
    if sig.get("event") == "cotista_move":
        pct = sig.get("pct_change")
        pct_s = f" variação={_pct_br(pct)}" if pct is not None else ""
        return (
            f"{head}Base de cotistas FIAGRO{alert}: {sig.get('fund_name') or sig.get('cnpj')} "
            f"cotistas={sig.get('cotistas')}{pct_s} (admin. {sig.get('admin') or 'n/d'}). {url}"
        ).strip()
    if sig.get("event") == "new_registration":
        return (
            f"{head}Nova classe FIAGRO registrada{alert}: "
            f"{sig.get('fund_name') or sig.get('cnpj')} — registro "
            f"{sig.get('registered') or 'n/d'} (admin. {sig.get('admin') or 'n/d'}). {url}"
        ).strip()
    if lens == "inf_diario" or sig.get("pl") is not None and sig.get("fund_name"):
        pct = sig.get("pct_change")
        pct_s = f" variação={_pct_br(pct)}" if pct is not None else ""
        return (
            f"{head}Patrimônio de fundo{alert}: {sig.get('fund_name') or sig.get('cnpj')} "
            f"PL={sig.get('pl')}{pct_s} (admin. {sig.get('admin') or 'n/d'}). {url}"
        ).strip()
    if lens == "pix" or (sig.get("ispb") and sig.get("tx_value") is not None):
        return (
            f"{head}Movimentação Pix{alert}: {sig.get('institution') or sig.get('ispb')} "
            f"valor={sig.get('tx_value')} variação={_pct_br(sig.get('pct_change'))}. {url}"
        ).strip()
    if lens == "juros" or sig.get("rate_year") is not None:
        return (
            f"{head}Juros{alert}: {sig.get('institution') or sig.get('cnpj8')} "
            f"{sig.get('modality') or ''} taxa_ano={sig.get('rate_year')} "
            f"variação={_pct_br(sig.get('pct_change'))}. {url}"
        ).strip()
    if lens == "entrants" or sig.get("entity_type"):
        name = sig.get("name") or sig.get("cnpj") or "entidade"
        brand = sig.get("trade_name")
        who = f"{name} ({brand})" if brand and brand.upper() not in str(name).upper() else name
        lic = sig.get("license_class") or sig.get("entity_type") or "entidade"
        ctrl = f" Controlador: {sig.get('controller')}." if sig.get("controller") else ""
        parents = known_parents(sig)
        plabel = ", ".join(ENTITY_LABELS.get(p, str(p).title()) for p in parents)
        parent_s = f" Vinculado a concorrente conhecido: {plabel}." if parents else ""
        text = f"{head}Novo entrante{alert}: {who} — {lic}.{ctrl}{parent_s}".strip()
        return text.replace("..", ".")
    if lens == "market" or sig.get("share_pct") is not None:
        return (
            f"{head}Participação de mercado: {sig.get('institution')} "
            f"share={sig.get('share_pct')} valor={sig.get('value')}."
        ).strip()
    if sig.get("fund_name"):
        return (
            f"{head}Registro de fundo{alert}: {sig.get('fund_name')} "
            f"(admin. {sig.get('admin') or 'n/d'}). {url}"
        ).strip()
    return f"{head}Sinal{alert} id={sig.get('id')}. {url}".strip()
