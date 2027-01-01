"""#417 (ADR 033): a card says what happened, why it matters to this reader and what to consider.

The old writer fused every signal of a company into one paragraph, and the old score took the
strongest source TYPE and the biggest percentage of any source. So one R$ 133 mi fund made its
manager a 94, while a leak of 470 thousand Pix keys scored 46.

Here a card is about its **lead fact**: the strongest NEW signal.

* **o que aconteceu** is written by code from the source's own fields, never by the model
  (exception: SEC filings are in English, so the model gives one Portuguese sentence that must
  pass the number check).
* **por que importa** is inference, written by a rule chosen from the type of event and, for
  products, the segment the headline names. The model was measured on 420 real cards and dropped:
  Nova Lite wrote "pode enfrentar maior concorrência" for almost anything. When no rule fits,
  ``why`` is None: the card says so and stays off Hoje.
* **o que considerar** is a question chosen by the type of event. It is never advice.
* **score** = the weight of the lead event plus corroboration, explained in one line by
  ``score_line``. A fund's move counts little for the company that manages it.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import unicodedata
from typing import Any, Callable

from src.synth.fmt_br import compact, num, pct

NO_WHY = "A fonte não permite dizer o efeito para o setor."
HIGH = 0.65            # the UI's red band; an "alerta" needs it
STALE_DAYS = 10        # an older item can still be "new" to us, but it does not lead as news
FUND_LENSES = frozenset({"inf_diario", "funds", "ofertas"})
ACT_LENSES = frozenset({"regulatory", "dou", "cvm_normas"})
BACKDROP = frozenset({"market"})
_SEVERITY = {"critical": 0.95, "high": 0.8, "medium": 0.55, "low": 0.2}


def fold(s: Any) -> str:
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()


# --- what kind of event ---------------------------------------------------------------------------
# Order matters: the first match wins. (key, label, weight, patterns on accent-folded text, question)
EVENTS: list[tuple[str, str, float, str, str]] = [
    ("denied", "suspeita negada pela empresa", 0.45,
     r"\bnega\b.*(?:vazament|falha|ataque|invas)", ""),
    ("leak", "vazamento de dados ou fraude", 0.95,
     r"vazament|incidente (?:de seguranca|cibern)|dados expostos|expoe dados|exposicao de dados|falha de seguranca|ataque (?:hacker|cibern)|invas[ao]o|desvi(?:o|ou) de r\$",
     "Quanto tempo a sua operação levaria para detectar o mesmo tipo de falha, e quem avisa cliente e regulador?"),
    ("insolvency", "insolvência ou intervenção", 0.95,
     r"falencia|recuperacao judicial|liquidacao extrajudicial|intervencao (?:do|no) b|decreta (?:a )?liquidacao",
     "Qual é a sua exposição direta e indireta a {quem}, e há prazo para habilitar crédito?"),
    ("stock", "cotação ou lista de ativos", 0.15,
     r"\bacoes\b.*\b(?:fecha|cae|caem|sobe|tomba|despenca|dispara|em destaque)|ibovespa|cotac(?:ao|oes)|preco/lucro|operacoes descontinuadas|resultado operacional de|sobrecompra|stoch|tomba \d|melhores (?:fiagros|fiis|acoes|fundos)|preco-alvo",
     ""),
    ("claim", "processo de cliente ou trabalhista", 0.35,
     r"aposentad|\bidos[oa]\b|indeniza|condenad\w* a pagar|ex-funcionari|rescis(?:ao|oes) (?!d[eo] contrato)trabalh|cobram rescis|trabalhista|consumidor(?:a)? (?:ganha|processa|sera)",
     ""),
    ("fund_news", "notícia de fundo", 0.35, r"\b[a-z]{4}11\b", ""),
    ("buyback", "recompra de ações", 0.35,
     r"recompra|repurchase|(?:aquisicao|compra) de ate .{0,30}acoes|acoes em circulacao|propria emissao", ""),
    ("exit", "negócio ou mercado abandonado", 0.5,
     r"\bdescarta|\bdesiste|\bcancela|\barquiva|encerra\w* (?:a |as )?(?:operac|plataforma)|fecha (?:a )?operac|nao (?:deve |vai )?(?:adquirir|comprar)",
     "A saída abre espaço para vocês, ou aponta um problema que vocês também têm?"),
    ("rule", "mudança de regra", 0.75,
     r"nov[ao]s? regras?|mudam? regras|medida provisoria|resolucao (?:bcb|cmn|cvm|cnsp)|(?:aprova|sanciona) (?:projeto|lei)|"
     r"(?:banco central|\bbc\b|\bcvm\b|susep|\bcmn\b|governo|camara|senado|fazenda)\b.{0,60}\b(?:regras?|normas?|exige|proibe|proibiu|limita\w*|adia)\b",
     "A sua instituição está no alcance da mudança? Quem responde pela adaptação, e até quando?"),
    ("debate", "regra em discussão", 0.5,
     r"proibicao|\boutorga|projeto de lei|regulamentacao|consulta publica",
     "Que parte da sua operação depende desse mercado, e o que muda nela em cada desfecho?"),
    ("enforcement", "investigação ou sanção", 0.8,
     r"\bmulta(?:d[oa]|r)?\b|sancion|investiga|operacao da (?:pf|policia)|policia federal|denuncia|condena|processo administrativo|inquerito",
     "A prática questionada existe também na sua operação?"),
    ("ma", "aquisição ou fusão", 0.85,
     r"\baquisicao|\badquir(?:e|iu|ir)|\bcompra(?: d[aoe]s?)? (?:controle|participacao|fatia|empresa|corretora|gestora|banco|operacao)|\bincorpora(?:cao|r)|\bfusao\b|\bopa\b|venda d[aeo] (?:controle|participacao|fatia|carteira)",
     "O que muda na oferta combinada, e quais clientes seus ficam mais expostos a ela?"),
    ("outage", "falha de serviço", 0.6,
     r"fora do ar|instabilidade|indisponibilidade|apagao",
     "O seu plano de contingência cobre a mesma falha no mesmo horário?"),
    ("dividend", "distribuição de resultado", 0.4,
     r"dividendo|juros sobre (?:o )?capital|proventos|\bjcp\b",
     "A distribuição indica menos capital para crescer em alguma linha em que vocês competem?"),
    ("pr", "ação institucional", 0.15,
     r"podcast|\bpremio\b|premiad|premiacao|sala vip|arte lab|exposicao\b|cashback|patrocin|\bselo\b|certificacao|festival|transmissao ao vivo|vagas|estagio|curso gratuito|natal\b",
     ""),
    ("capital", "captação", 0.55,
     r"\bipo\b|follow-on|aumento de capital|\bcapta(?:cao|r)?\b|\baporte\b|rodada|emissao de (?:debentures|notas|bonds)",
     "O capital novo muda o apetite de {quem} em alguma linha em que vocês competem?"),
    ("investment", "investimento anunciado", 0.6,
     r"investiment\w* de r\$|\binvest(?:e|ir|ira|iu) r\$|\bplano de investimento",
     "Em que frente esse investimento encurta a sua vantagem, e em quanto tempo?"),
    ("results", "resultado financeiro", 0.55,
     r"\blucro|prejuizo|balanco|\bresultados?\b|\brentabilidade|\broe\b|guidance|investor day|earnings|inadimplencia",
     "Que linha explica o resultado de {quem}, e como a sua se compara?"),
    ("leadership", "mudança de liderança", 0.5,
     r"conselho de administracao|nov[oa] (?:ceo|cfo|cto)|(?:ceo|cfo|cto) (?:deixa|sai|renuncia|assume)|(?:assume|nomeia|anuncia).{0,30}\b(?:ceo|cfo|cto)\b|novo presidente|nov[oa] diretor|renuncia|nomea|resign|chief \w+ officer",
     "A mudança altera prioridade ou interlocutor em algum negócio que vocês têm em comum?"),
    ("expansion", "expansão ou licença", 0.6,
     r"\blicenca\b|autoriza(?:cao|do)|internaciona|expans[ao]|novos mercados|operar (?:banco )?n[oa]",
     "{quem} passa a poder oferecer algo que hoje só vocês oferecem?"),
    ("product", "produto ou parceria", 0.5,
     r"\blanca|lancament|parceria|novo produto|nova plataforma|passa a oferecer|estreia|disputa|tarifa|\btaxa zero",
     "Vocês têm resposta para o mesmo cliente, ou é preciso decidir se vale ter?"),
]
_EV = [(k, lab, w, re.compile(p), q) for k, lab, w, p, q in EVENTS]
_OTHER = ("other", "notícia sem tipo definido", 0.3, "")

RATE_Q = "A sua taxa no mesmo produto está acima ou abaixo de {rate} ao ano?"
RULE_Q = "A sua instituição está no alcance do ato? Quem responde pela adaptação{prazo}?"
RULE_Q_LOW = "O ato exige algum ajuste de rotina ou de arquivo enviado ao regulador?"
ENTRANT_Q = "O novo participante disputa o mesmo cliente que vocês?"


def event_of(text: Any) -> tuple[str, str, float, str]:
    t = fold(text)
    for key, label, w, pat, q in _EV:
        if pat.search(t):
            return key, label, w, q
    return _OTHER


# --- plain names, dates and money -------------------------------------------------------------------
_KEEP = {"FIDC", "FII", "FIAGRO", "FIP", "FIF", "FIC", "CRI", "CRA", "DTVM", "CVM", "BCB", "CMN", "BTG", "XP", "BB",
         "RCVM", "DI", "RF", "CDI", "IPCA", "II", "III", "IV", "VI", "IP", "S.A.", "S/A", "CCTVM", "CFI", "ESG",
         "HSI", "RV", "IE", "SPA/MF", "C6", "B3", "ABC", "BRB", "BMG", "SPA", "MF", "BBA", "SA", "TI", "CEIS", "CNEP"}
_FIX = {"BCO": "Banco", "ITAU": "Itaú", "PICPAY": "PicPay", "S.A": "S.A.", "S.A.": "S.A.", "S/A": "S.A.", "LTDA": "Ltda.", "LTDA.": "Ltda.",
        "NUBANK": "Nubank", "MERCADOPAGO": "MercadoPago", "CREDITORIOS": "Creditórios", "AGRONEGOCIO": "Agronegócio"}
_SMALL = {"de", "da", "do", "das", "dos", "e", "em", "para", "por", "a", "o", "no", "na", "nos", "nas", "à", "ao", "com"}
_LIABILITY = re.compile(r"[\s,–-]*(?:DE\s+)?(?:RESPONSABILIDADE|RESP\.?)\s+(?:LIMITADA|LTDA\.?)\.?\s*$|\s+RL\s*$", re.I)
_MONTH = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")


def nice(name: Any) -> str:
    """An ALL-CAPS registry name in reading case; mixed-case names are left alone."""
    s = " ".join(str(name or "").split())
    s = _LIABILITY.sub("", s).strip(" ,.-–") if _LIABILITY.search(s) else s
    if not s or sum(c.islower() for c in s) > len(s) * 0.2:
        return s
    out = []
    for i, w in enumerate(s.split(" ")):
        core = w.strip("(),")
        if core.upper() in _FIX:
            out.append(w.replace(core, _FIX[core.upper()]))
            continue
        if core.upper() in _KEEP or any(c.isdigit() for c in core):
            out.append(w)
        elif i and core.lower() in _SMALL:
            out.append(w.lower())
        else:
            out.append("-".join(p[:1].upper() + p[1:].lower() for p in w.split("-")))
    return " ".join(out)


def day(d: Any) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(d or ""))
    return f"{int(m[3])} {_MONTH[int(m[2]) - 1]}" if m and 1 <= int(m[2]) <= 12 else ""


def brl(v: Any) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ""
    for scale, suf in ((1e9, " bi"), (1e6, " mi"), (1e3, " mil")):
        if abs(x) >= scale:
            return f"R$ {compact(x / scale, 1)}{suf}"
    return f"R$ {num(round(x))}"


def _article(ref: str) -> str:
    return "o " if re.match(r"(?:comunicado|ato|despacho|decreto|edital|aviso)", fold(ref)) else "a "


def _f(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _lower_first(s: str) -> str:
    return s[:1].lower() + s[1:] if s[1:2].islower() else s


def _end(s: str) -> str:
    s = s.strip()
    return s if s.endswith((".", "!", "?", "…")) else s + "."


def _clip(s: str, n: int = 260) -> str:
    if len(s) <= n:
        return s
    return s[: n - 1].rsplit(" ", 1)[0].rstrip(" ,;:(") + "…"


# --- one source -> one fact ---------------------------------------------------------------------------
def _cade_ruling(s: dict[str, Any]) -> str | None:
    """The ruling on THIS case: one despacho lists many, so read only up to the next case number."""
    text, ac = str(s.get("text") or ""), str(s.get("ac_number") or "")
    i = text.find(ac) if ac else -1
    if i < 0 or "concentracao" not in fold(text[max(0, i - 40):i]):
        return None
    tail = fold(re.split(r"\d{5}\.\d{6}/\d{4}-\d{2}", text[i + len(ac):])[0])
    return ("aprovou sem restrições" if "aprovacao sem restric" in tail else
            "aprovou com restrições" if "aprovacao com restric" in tail or "condicionada" in tail else
            "reprovou" if "reprovacao" in tail else None)


def fact_of(s: dict[str, Any], *, vehicle: bool = False) -> dict[str, Any] | None:
    """{text, event, label, weight, question, date, ...} for one source row, or None when the row
    holds nothing a reader could use."""
    lens = str(s.get("_lens") or "")
    d = s.get("date") or s.get("event_date") or s.get("registered") or s.get("filed") or s.get("period_end")
    on = f" em {day(d)}" if day(d) else ""
    out: dict[str, Any] = {"lens": lens, "date": str(d or "")[:10], "id": s.get("id"), "url": s.get("url"),
                           "publisher": s.get("publisher"), "ask": False, "why": None}

    if lens == "juros" and _f(s.get("rate_year")) is not None and _f(s.get("prev_value")) is not None:
        now, prev = float(s["rate_year"]), float(s["prev_value"])
        prod = " ".join(p.strip() for p in str(s.get("modality") or "").split(" - ")[:-1]) or str(s.get("modality") or "")
        prod = prod[:1].lower() + prod[1:]
        seg = " para empresas" if "JUR" in fold(s.get("segment")).upper() else " para pessoas físicas" if s.get("segment") else ""
        up = now > prev
        out.update(event="rate", label="mudança de taxa de juros",
                   weight=min(0.6, 0.35 + abs(now - prev) / 100 * 0.6),
                   text=f"{nice(s.get('institution'))}: a taxa média de {prod}{seg} {'subiu' if up else 'caiu'} de "
                        f"{num(prev, 1)}% para {num(now, 1)}% ao ano, segundo o Banco Central.",
                   why=(f"Se a taxa se mantiver, abre espaço de preço para quem cobra menos em {prod}." if up else
                        f"Se a taxa se mantiver, aumenta a pressão de preço em {prod} sobre quem disputa o mesmo cliente."),
                   question=RATE_Q.format(rate=f"{num(now, 1)}%"))
        return out
    if lens == "pix" and _f(s.get("pct_change")) is not None:
        out.update(event="volume", label="variação de volume Pix", weight=min(0.6, 0.25 + abs(float(s["pct_change"])) / 200),
                   text=f"{nice(s.get('institution'))}: o volume de Pix variou {pct(s['pct_change'], 1)} no período, segundo o Banco Central.",
                   question="A variação veio de clientes que também são seus?")
        return out
    if lens == "inf_diario" and s.get("fund_name"):
        now, prev = _f(s.get("pl")), _f(s.get("prev_value"))
        if now is None or prev is None:
            return None
        who = f" ({_who(s)})" if _who(s) else ""
        out.update(event="fund_move", label="variação de patrimônio de um fundo",
                   weight=0.5 if vehicle else 0.2,
                   text=f"O patrimônio do fundo {nice(s['fund_name'])}{who} foi de {brl(prev)} para {brl(now)}{on}, segundo a CVM.",
                   question="A entrada veio de um cotista só ou de captação nova?" if vehicle else "")
        return out
    if lens == "funds" and s.get("fund_name"):
        when = f" em {day(s.get('registered'))}" if day(s.get("registered")) else ""
        who = f" ({_who(s)})" if _who(s) else ""
        out.update(event="fund_new", label="registro de fundo", weight=0.35 if vehicle else 0.2,
                   text=f"A CVM registrou o fundo {nice(s['fund_name'])}{who}{when}.", question="")
        return out
    if lens == "ofertas" and s.get("issuer"):
        amt = _f(s.get("amount")) or 0
        size = f" de {brl(amt)}" if amt > 0 else ""
        lead = f"; coordenador líder: {nice(s['leader']).rstrip('.')}" if s.get("leader") else ""
        out.update(event="offer", label="oferta pública registrada", weight=min(0.55, 0.2 + (amt / 1e9) * 0.3),
                   text=f"{nice(s['issuer'])} registrou na CVM uma oferta de {str(s.get('security') or 'títulos').lower().replace('fidc', 'FIDC').replace('fiagro', 'FIAGRO').replace('fii', 'FII')}{size}{on}{lead}.",
                   question="")
        return out
    if lens == "entrants":
        lic = s.get("license_class") or s.get("entity_type") or "instituição autorizada"
        out.update(event="entrant", label="novo participante autorizado",
                   weight=0.7 if re.search(r"SCD|SEP|Pagamento|Banco", str(lic)) else 0.35,
                   text=f"{nice(s.get('name'))} passou a constar no cadastro do Banco Central como {lic}.",
                   why="Mais um participante autorizado a disputar a mesma linha de negócio.", question=ENTRANT_Q)
        return out
    if lens in ACT_LENSES or s.get("kind") == "regulatory":
        return _act_fact(s, out)
    if lens == "antitrust":
        parties = _clip(nice(s.get("parties")), 160)
        if not parties:
            return None
        ruling = _cade_ruling(s)
        out.update(event="antitrust", label="decisão do CADE", weight=0.6 if ruling else 0.4,
                   text=f"O CADE {ruling} o ato de concentração entre {parties} (despacho de {day(d)})." if ruling
                        else f"O CADE publicou despacho{on} sobre {parties}.",
                   why="Sem restrição do CADE, as partes ficam livres para concluir o negócio e usá-lo na oferta aos clientes."
                       if ruling == "aprovou sem restrições" else None,
                   question="O que essa combinação acrescenta à oferta deles que a sua não tem?" if ruling else "")
        return out
    if lens == "sanctions":
        out.update(event="enforcement", label="sanção em cadastro federal", weight=0.8,
                   text=f"{nice(s.get('company'))} consta no {s.get('cadastro')} com {_lower_first(str(s.get('category') or 'sanção'))}, por {nice(s.get('orgao'))}.",
                   why="Uma sanção ativa restringe contratos com o setor público enquanto durar.",
                   question="Vocês têm contrato ou exposição com {quem}?")
        return out
    if lens == "fatos":
        subj = nice(s.get("subject"))
        if not subj:
            return None
        k, lab, w, q = event_of(subj)
        out.update(event=k, label=lab, weight=w, ask=k not in ("pr", "other"), question=q,
                   text=_end(f"{nice(s.get('company'))} publicou {str(s.get('doc_type') or 'documento')} na CVM{on}: {_clip(subj)}"))
        return out
    if lens == "sec":
        subj = " ".join(str(s.get("subject") or "").split())
        k, lab, w, q = event_of(subj)
        out.update(event=k, label=lab, weight=w, ask=k not in ("pr", "other"), question=q, english=subj[:900],
                   text=f"{s.get('company') or 'A empresa'} protocolou um {s.get('form') or 'documento'} na SEC{on}.")
        return out
    title = " ".join(str(s.get("title") or s.get("subject") or "").split())
    if lens == "news" and title:
        k, lab, w, q = event_of(title)
        if title.rstrip().endswith("?"):          # a headline that asks is not a fact
            k, lab, w, q = _OTHER
        out.update(event=k, label=lab, weight=w, ask=k not in ("pr", "other"), question=q, title=title,
                   text=_end(f"{s.get('publisher') or 'A imprensa'} noticiou{on}: {_clip(title)}"))
        return out
    return None


def _who(s: dict[str, Any]) -> str:
    m, a = nice(s.get("manager")), nice(s.get("admin"))
    return "; ".join(x for x in (f"gestor: {m}" if m else "", f"administrador: {a}" if a and a != m else "") if x)


_ACT_REF = re.compile(r"^(?:PORTARIA|DESPACHO|RESOLU|INSTRU|ATO|EDITAL|CIRCULAR|LEI|DECRETO|MEDIDA)", re.I)


def _act_fact(s: dict[str, Any], out: dict[str, Any]) -> dict[str, Any] | None:
    sev = str(s.get("severity") or "").lower()
    w = _SEVERITY.get(sev, 0.4)
    ref = " ".join(x for x in (str(s.get("doc_type") or ""), f"nº {s['number']}" if s.get("number") else "") if x)
    subj = " ".join(str(s.get("subject") or s.get("title") or "").split())
    if not s.get("number") and _ACT_REF.match(subj):       # a DOU act: the subject is only its own name
        ref, subj = re.sub(r", de \d.*$", "", nice(subj), flags=re.I), ""
    body = f": {_lower_first(_clip(subj))}" if subj else ""
    when = f" em {day(out['date'])}" if day(out["date"]) else ""
    organ = _organ(s)
    out.update(event="act", label=f"ato oficial de severidade {_SEV_PT.get(sev, 'não classificada')}", weight=w, act_ref=ref, subject=subj,
               text=_end(f"{organ} publicou {_article(ref) + ref if ref else 'um ato'}{when}{body}"),
               ask=bool(subj) and w >= 0.5, question=RULE_Q if w >= 0.5 else RULE_Q_LOW if subj else "")
    return out


_SEV_PT = {"critical": "crítica", "high": "alta", "medium": "média", "low": "baixa"}
_ORGANS = [("comite gestor do imposto sobre bens", "O Comitê Gestor do IBS"),   # #458, before "executivo"
           ("apostas", "A Secretaria de Prêmios e Apostas"), ("defesa economica", "O CADE"), ("seguros privados", "A SUSEP"),
           ("previdencia complementar", "A PREVIC"), ("banco central", "O Banco Central"), ("valores mobiliarios", "A CVM"),
           ("presidencia", "A Presidência da República"), ("executivo", "O Poder Executivo")]


def _organ(s: dict[str, Any]) -> str:
    t = fold(s.get("organ"))
    for needle, name in _ORGANS:
        if needle in t:
            return name
    if "CMN" in str(s.get("doc_type") or ""):
        return "O Conselho Monetário Nacional"
    return {"BCB": "O Banco Central", "CVM": "A CVM", "SUSEP": "A SUSEP",
            "CGIBS": "O Comitê Gestor do IBS"}.get(str(s.get("source") or ""), "O Diário Oficial")


# --- the lead fact and the score -----------------------------------------------------------------------
def _age(d: str, today: str) -> int:
    try:
        return (dt.date.fromisoformat(today[:10]) - dt.date.fromisoformat(d[:10])).days
    except ValueError:
        return 0


_STOP = {"para", "pelo", "pela", "sobre", "apos", "como", "mais", "seus", "suas", "brasil", "banco", "grupo", "2026", "2027"}


def _toks(f: dict[str, Any]) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{4,}", fold(f.get("title") or "")) if t not in _STOP}


_CLICK = re.compile(r"\?|;|veja|saiba|entenda|confira|recomenda")


def _names(label: Any) -> list[str]:
    toks = [t for t in re.findall(r"[a-z0-9]{2,}", fold(label)) if t not in ("sa", "de", "do", "da", "holdings")]
    return [t for t in toks if t not in _STOP] or toks      # "Banco do Brasil" is all stop words


def _mentions(text: Any, label: Any, aliases: Any = ()) -> bool:
    """The text names the company: a word of its display name, or one of its other names in full
    (a listed fund is stored as "XP Malls" and appears in headlines as its ticker)."""
    t = fold(text)
    return any(re.search(rf"\b{re.escape(n)}\b", t) for n in [*_names(label), *(fold(a) for a in aliases or () if len(str(a)) > 2)])


def _leads_with(title: Any, label: Any, aliases: Any = ()) -> bool:
    """The headline opens with this company ("Tema: Binance acelera…" counts)."""
    t = fold(title)
    if any(re.match(rf"(?:grupo |banco )?{re.escape(fold(a))}\b", part) for a in [label, *(aliases or ())] if len(str(a or "")) > 2
           for part in (t, t.split(":", 1)[-1].strip())):
        return True
    for part in (t, t.split(":", 1)[-1]):
        words = [w for w in re.findall(r"[a-z0-9]+", part) if w not in ("grupo", "banco", "fintech", "o", "a", "os", "as")]
        if words and words[0] in _names(label):
            return True
    return False


def pick(sources: list[dict[str, Any]], *, today: str, vehicle: bool = False, label: str | None = None,
         regulatory: bool = False, aliases: Any = ()) -> dict[str, Any] | None:
    """The lead fact, its corroborating facts (same story) and how many other new facts there were."""
    facts = []
    for s in sources or []:
        if not s.get("is_new") or s.get("_lens") in BACKDROP:
            continue
        f = fact_of(s, vehicle=vehicle)
        if f:
            if f["lens"] in ("news", "fatos", "sec") and _age(f["date"], today) > STALE_DAYS:
                f["weight"] = round(f["weight"] * 0.5, 3)
            if f["lens"] == "news" and label and not _mentions(f.get("title"), label, aliases):
                f["weight"] = round(f["weight"] * 0.6, 3)      # the headline does not name the company
            if vehicle and f["lens"] in ("news", "fatos") and not f.get("why"):
                hit = next((x for x in _FUND_NEWS if x[0].search(fold(f.get("title") or f["text"]))), None)
                if hit and _mentions(f["text"], label, aliases):
                    f.update(event="fund_news", label=hit[1], weight=hit[2], why=hit[3], question=hit[4])
            if regulatory and f["event"] not in ("act", "rule", "debate", "enforcement"):
                f["weight"] = round(f["weight"] * 0.4, 3)      # a "Regulatório" card is about a rule
            if f["event"] == "act" and not f.get("subject"):
                f["weight"] = min(f["weight"], 0.6)            # nothing says what the act does: no red band
            facts.append(f)
    if not facts:
        return None

    def same(a: dict[str, Any], b: dict[str, Any]) -> bool:
        return a is not b and bool(a.get("title")) and len(_toks(a) & _toks(b)) >= 2

    lead = max(facts, key=lambda f: (f["weight"], _mentions(f["text"], label, aliases),
                                     not _CLICK.search(fold(f["text"])) and len(f.get("title") or "") < 160, sum(same(f, g) for g in facts), f["date"]))
    support = [g for g in facts if same(lead, g)]
    outlets = {fold(x.get("publisher")) for x in [lead, *support] if x.get("publisher")}
    return {"lead": lead, "support": support, "outlets": len(outlets), "others": len(facts) - 1 - len(support)}


def score(p: dict[str, Any] | None) -> tuple[float, dict[str, Any]]:
    """0–1: the lead event's weight, plus up to 0.05 when several outlets report the same story."""
    if not p:
        return 0.1, {"lead": 0.1, "event": None, "label": "sem fato novo", "outlets": 0}
    lead = p["lead"]
    bonus = min(0.05, 0.025 * max(0, p["outlets"] - 1))
    return round(min(1.0, lead["weight"] + bonus), 3), {
        "lead": round(lead["weight"], 3), "event": lead["event"], "label": lead["label"], "outlets": p["outlets"]}


def score_line(value: float, factors: dict[str, Any]) -> str:
    """The score in one line, from its own inputs."""
    v = round(float(value or 0) * 100)
    band = "alta" if value >= HIGH else "média" if value >= 0.4 else "baixa"
    f = factors or {}
    if "label" in f:
        extra = f", noticiado por {f['outlets']} veículos" if (f.get("outlets") or 0) > 1 else ""
        return f"{v}/100 ({band}): {f['label']}{extra}."
    if "overrun_ratio" in f:
        return f"{v}/100 ({band}): silêncio {num(f['overrun_ratio'], 1)} vezes maior que o intervalo habitual."
    if "score_last" in f:
        return (f"{v}/100 ({band}) para a mudança de ritmo: a pontuação da empresa foi de {round(100 * f['baseline_mean'])} "
                f"(média) para {round(100 * f['score_last'])}.")
    if "cohort_mean" in f:
        return f"{v}/100 ({band}): atividade acima da média de {f.get('peers') or 'outros'} concorrentes do setor."
    if "n_fronts" in f:
        return f"{v}/100 ({band}): {f['n_fronts']} frentes ao mesmo tempo." if f["n_fronts"] else f"{v}/100 ({band}): ritmo de atividade."
    if "entity_count" in f:
        return f"{v}/100 ({band}): {f['entity_count']} concorrentes no mesmo tema."
    if "n_developments" in f:
        return f"{v}/100 ({band}): {f['n_developments']} desdobramentos do mesmo assunto."
    if "has_deadline" in f:
        n = f.get("days_to_deadline")
        return f"{v}/100 ({band}): " + (f"prazo em {n} dias." if n is not None else "ato sem prazo identificado.")
    if "n_dependents" in f:
        return f"{v}/100 ({band}): {f['n_dependents']} fundos dependem do mesmo administrador."
    return f"{v}/100 ({band}): índice calculado pela Onça."


# --- why it matters -----------------------------------------------------------------------------------------
SYSTEM_SEC = (
    "Resuma em UMA frase em português do Brasil, com até 30 palavras, o fato principal do trecho de um documento "
    "da SEC. Use só o que está no trecho. Mantenha números e moeda como estão. Sem opinião. "
    "Responda só com a frase. Se o trecho for só capa ou aviso legal, responda NADA."
)
_NUM = re.compile(r"\d+(?:[.,]\d+)*")


_ABOUT = re.compile(r"que (?:disp[õo]e sobre|consolida|estabelece|disciplina|regulamenta|institui|define|trata d[aeo]s?)\s+(.+)", re.I)


def _act_why(lead: dict[str, Any]) -> str | None:
    """Read from the act's own summary, so nothing is added to it."""
    if lead["weight"] < 0.5 or not lead.get("subject"):
        return None
    subj = lead["subject"]
    f = fold(subj)
    if re.search(r"remessa|envio|prestacao de informac|informacoes (?:relativas|periodicas)|leiaute", f):
        return "Cria ou muda uma obrigação de informar o regulador: quem está no alcance precisa de dado, rotina e responsável."
    if re.match(r"(?:altera|revoga|modifica|acrescenta)", f):
        m = _ABOUT.search(subj)
        topic = f" sobre {_clip(re.split(r'[,;.]', m[1])[0].strip(), 110)}" if m else ""
        return f"Muda uma regra já em vigor{topic}: quem a cumpre precisa comparar o texto novo com o que faz hoje."
    if re.match(r"(?:dispoe|estabelece|institui|disciplina|regulamenta|define|fixa)", f):
        return "Fixa uma regra para quem está no alcance do ato: quem ainda não a cumpre precisa se adaptar."
    if re.match(r"divulga (?:a )?(?:intencao|pedido) de cancel", f):
        return "Se confirmado, a instituição citada deixa de poder operar: quem tem contrato ou exposição com ela precisa rever."
    if re.match(r"(?:decreta|declara|comunica a decretacao)", f):
        return "Muda a situação da instituição citada: quem tem exposição a ela precisa rever a posição."
    return None


_SEGMENTS = [(n, re.compile(p)) for n, p in (
    ("opera apostas", r"\bbets?\b|apostas"),
    ("vende consórcio", r"consorcio"),
    ("oferece cripto", r"cripto|bitcoin|stablecoin|\btoken"),
    ("emite cartão", r"\bcart(?:ao|oes)\b"),
    ("tem programa de pontos", r"\bpontos\b|milhas|fidelidade"),
    ("vende seguro", r"\bseguros?\b|seguradora|previdencia"),
    ("vende maquininha", r"maquininha|adquirencia"),
    ("oferece derivativos", r"\bfuturos?\b.*\b(?:contrato|acoes|perpetu)|derivativo"),
    ("estrutura FIDC", r"\bfidcs?\b"),
    ("distribui fundos", r"\bfundos?\b|\betfs?\b"),
    ("vende crédito", r"consignado|\bemprestimo|\bcredito\b|financiamento"),
    ("oferece conta digital", r"\bconta (?:digital|global|internacional|corrente)"),
    ("atende pequenas empresas", r"\bpmes?\b|\bmeis?\b|pequen[ao]s (?:empresas|negocios)"),
    ("atende clientes de alta renda", r"alta renda|segmento premium|\bprivate\b"),
    ("oferece pagamento por Pix", r"\bpix\b"))]
_ABROAD = re.compile(r"\beua\b|estados unidos|austral|corean|coreia|europ|portugal|dubai|toquio|angola|\bmexico|argentin|\bindia\b|\bchina\b|\bna base\b|\brede base\b")


# A card about a listed fund: its reader runs or distributes funds of the same kind.
_FUND_NEWS = [(re.compile(p), lab, w, why, q) for p, lab, w, why, q in (
    (r"inadimpl|calote", "inadimplência em fundo", 0.6,
     "Quem paga aluguel ou crédito ao fundo e atrasa reduz a receita dele, e a distribuição pode cair junto.",
     "Os seus fundos têm o mesmo devedor ou inquilino?"),
    (r"\bfusao|incorpora|extincao", "fusão de fundos", 0.6,
     "Junta as duas carteiras: a gestora fica com um fundo maior e o investidor com uma opção a menos.",
     "Algum fundo seu perde escala na comparação com o fundo combinado?"),
    (r"\bemissao|nova oferta|follow-on|\bcapta", "emissão de cotas", 0.5,
     "Se a emissão captar, há mais dinheiro na disputa pelos mesmos ativos.",
     "Que ativos do seu alvo esse fundo também pode comprar?"),
    (r"\b(?:compra|adquir|vende|venda|aquisicao)\w*\b.*(?:imove|galp|shopping|ativo|loja|predio|edificio|\bcri)", "compra ou venda de ativo", 0.5,
     "O preço da transação serve de referência para ativos parecidos na carteira de outros fundos.",
     "O preço bate com a marcação dos seus ativos parecidos?"),
    (r"dividendo|rendimento|distribui|proventos", "distribuição de fundo", 0.4,
     "A distribuição é uma referência direta para quem administra fundos do mesmo tipo.",
     "Como a sua distribuição se compara, com o mesmo nível de risco?"))]


def _rule_why(lead: dict[str, Any], label: str | None) -> str | None:
    t, who = fold(lead["text"]), (label or "a empresa").split(" / ")[0]
    own = _leads_with(lead.get("title"), label, lead.get("aliases"))      # the headline is about this company
    seg = next((n for n, pat in _SEGMENTS if pat.search(t)), None)
    if lead["event"] == "leak":
        return ("Um caso assim pode levar o regulador a cobrar o mesmo controle de quem opera de forma parecida."
                if re.search(r"\bpix\b|clientes|contas?\b", t) else None)
    if lead["event"] == "results" and own and not re.search(r"\bpreve|projeta|estima", t):
        if re.search(r"prejuizo|queda|\bcai\b|recu(?:a|ou)|piora", t):
            return f"Um resultado mais fraco pode levar {who} a rever preço, crédito ou presença nas linhas menos rentáveis."
        if re.search(r"recorde|cresce|\balta\b|avanca|\bsobe\b|supera", t):
            return f"Um resultado forte dá margem para {who} investir em preço ou crédito nas linhas em que compete."
    if lead["event"] == "rule":
        if re.search(r"\badia|prorrog|posterga", t):
            return "Dá mais prazo de adaptação a quem está no alcance da regra e adia a vantagem de quem já se preparou."
        return f"Quem {seg} precisa conferir se o seu processo atende à regra nova antes de ela valer." if seg else None
    if lead["event"] == "debate":
        official = re.search(r"governo|congresso|camara|senado|\bstf\b|justica|\bagu\b|fazenda|banco central|\bcvm\b|susep", t)
        return f"O desfecho define o que quem {seg} pode oferecer." if seg and official else None
    if lead["event"] == "act":
        return _act_why(lead)
    if lead["event"] == "ma" and re.search(r"\bopa\b", t):
        return "Se concluída, uma OPA do controlador tende a deixar a empresa com menos minoritários e mais presa às decisões do grupo."
    if lead["event"] == "exit":
        if re.search(r"adquir|aquisi|compra", t) and not re.search(r"encerra|apos (?:a )?(?:adquirir|aquisicao)", t):
            return "Sem o negócio, as duas instituições seguem como concorrentes separadas."
        if re.search(r"desiste|encerra|fecha", t):
            return "Quem já atende esse mercado fica com um concorrente a menos."
        return None
    if lead["event"] in ("product", "expansion"):
        seg = None if _ABROAD.search(t) else seg
        return f"Quem {seg} passa a disputar o mesmo cliente com {who}." if seg and own else None
    if lead["event"] == "capital" and (own or label and re.search(r"\baporte\b.* n[oa] ", t)):
        return f"Com mais capital, {who} ganha margem para crescer e investir em oferta."
    if lead["event"] == "enforcement" and re.search(r"\bcade\b|\bcvm\b|banco central|\bbc\b|procon|senacon", t):
        return "Uma decisão do regulador sobre essa prática serve de referência para as outras instituições que a adotam."
    if lead["event"] == "outage":
        return "Uma falha repetida abre espaço para o cliente testar outro aplicativo como conta principal."
    return None


def build(sources: list[dict[str, Any]], *, today: str, label: str | None = None,
          vehicle: bool = False, regulatory: bool = False, aliases: Any = (), ask: Callable[[str, str], str | None] | None = None,
          deadline: str | None = None) -> dict[str, Any]:
    """The card's brief: {what, why, consider, why_basis, others, score, factors, score_line, citations}.

    ``ask(prompt, system)`` is the model call, used only to put an English SEC excerpt into Portuguese."""
    p = pick(sources, today=today, vehicle=vehicle, label=label, regulatory=regulatory, aliases=aliases)
    value, factors = score(p)
    if not p:
        return {"what": None, "why": None, "consider": None, "why_basis": "no new fact", "others": 0,
                "score": value, "factors": factors, "score_line": score_line(value, factors), "citations": []}
    lead = p["lead"]
    lead["aliases"] = aliases
    if lead.get("english") and ask is not None:
        pt = " ".join(str(ask("Trecho: " + lead["english"], SYSTEM_SEC) or "").split()).strip('"')
        if pt and not pt.upper().startswith("NADA") and len(pt) < 320 and not (
                set(_NUM.findall(pt)) - set(_NUM.findall(lead["english"]))):
            lead["text"] = _end(lead["text"].rstrip(".") + ": " + _lower_first(pt))
        else:
            lead["ask"] = False
    why = lead.get("why") or _rule_why(lead, label)
    basis = "rule" if why else "unsupported"
    consider = None
    if why and lead.get("question"):
        prazo = f" até {day(deadline)}" if deadline else ""
        consider = lead["question"].replace("{quem}", (label or "a empresa").split(" / ")[0]).replace("{prazo}", prazo)
    cites = []
    for f in [lead, *p["support"]][:4]:
        if f.get("url"):
            cites.append({"url": f["url"], **({"label": f["publisher"]} if f.get("publisher") else {})})
        elif f.get("id"):
            cites.append({"id": f["id"]})
    return {"what": lead["text"], "why": why, "consider": consider, "why_basis": basis, "others": p["others"],
            "score": value, "factors": factors, "score_line": score_line(value, factors), "citations": cites,
            "lead_id": lead.get("id")}


# --- calculated cards (silence, pattern, peers, trend): an index, not a fact -------------------------------
NO_WHY_INDEX = "Este é um índice calculado pela Onça, sem fato novo: não permite dizer o efeito para o setor."


def derived(card: dict[str, Any], label: str | None) -> dict[str, Any] | None:
    """The brief of a card computed from other cards. It never has a ``why``, so it stays off Hoje."""
    f, who = card.get("threat_factors") or {}, label or "A empresa"
    kind, what = card.get("kind"), None
    if kind == "silence" and card.get("days_since_last") is not None:
        what = (f"Nenhum sinal público novo de {who} há {num(int(card['days_since_last']))} dias; "
                f"o habitual é um a cada {num(card.get('mean_gap_days'), 1)} dias.")
    elif kind == "behavioral" and f.get("n_fronts"):
        what = f"{who} aparece em {f['n_fronts']} tipos de evento ao mesmo tempo nos sinais do período."
    elif kind == "comparative" and f.get("entity_mean") is not None and f.get("cohort_mean") is not None:
        side = "acima" if f["entity_mean"] > f["cohort_mean"] else "abaixo"
        what = (f"A pontuação média de {who} está {side} da dos pares: {round(100 * f['entity_mean'])} contra "
                f"{round(100 * f['cohort_mean'])}, entre {f.get('peers')} concorrentes.")
    elif kind == "longitudinal" and f.get("score_last") is not None:
        verb = "subiu" if f["score_last"] > f["baseline_mean"] else "caiu"
        what = f"A pontuação de {who} {verb} para {round(100 * f['score_last'])}; a média própria é {round(100 * f['baseline_mean'])}."
    if not what:
        return None
    v = float(card.get("threat_score") or 0)
    return {"what": what, "why": None, "consider": None, "why_basis": "index", "others": 0, "score": v, "factors": f,
            "score_line": score_line(v, f), "citations": card.get("citations") or [], "lead_id": None}


# --- wiring: dark until ONCA_CARD_BRIEF is on ----------------------------------------------------------
_KEEP_KEYS = ("what", "why", "consider", "why_basis", "others", "score_line", "citations", "lead_id")
_FUND_INDUSTRIES = {"agri-funds", "real-estate-funds"}


def enabled() -> bool:
    return os.environ.get("ONCA_CARD_BRIEF", "").lower() in ("1", "true", "yes")


def attach(card: dict[str, Any], sources: list[dict[str, Any]], *, meta: dict[str, Any] | None = None,
           ask: Callable[[str, str], str | None] | None = None) -> dict[str, Any]:
    """Put the brief and its score on a stored card. The narrative and its citations are untouched
    (the frameworks read them); the old score stays in ``score_v1`` so a roll-back is a copy."""
    meta = meta or {}
    inds = set(meta.get("industries") or [])
    b = build(sources, today=str(card.get("run_date") or card.get("as_of") or ""),
              label=meta.get("display_name") if card.get("entity") else None,
              aliases=meta.get("aliases") or () if card.get("entity") else (),
              vehicle=bool(inds) and inds <= _FUND_INDUSTRIES,
              regulatory=str(card.get("kind") or "").startswith("regulatory"), ask=ask, deadline=card.get("deadline"))
    if "score_v1" not in card:
        card["score_v1"] = {"threat_score": card.get("threat_score"), "threat_factors": card.get("threat_factors"),
                            "threat_score_note": card.get("threat_score_note")}
    card.update(threat_score=b["score"], threat_factors=b["factors"], threat_score_note="event_v2",
                brief={k: b.get(k) for k in _KEEP_KEYS})
    return card


def _same_story(a: str, b: str, same_event: bool) -> bool:
    return len(_toks({"title": a}) & _toks({"title": b})) >= (2 if same_event else 3)


def finish(items: list[dict[str, Any]]) -> None:
    """Feed side, in place: every card gets a brief where one is possible, ``hoje`` (may it reach
    Hoje, push, digest or sample?) and ``story`` (cards about the same event share it).

    * calculated cards describe their index and never reach Hoje;
    * a thread or a regulatory follow-up reuses the brief of the card about the same source."""
    by_card = {(c.get("id"), c.get("date")): c for c in items if c.get("brief")}
    by_lead: dict[str, dict[str, Any]] = {}
    for c in items:
        lead = (c.get("brief") or {}).get("lead_id")
        if lead:
            by_lead.setdefault(lead, c)
    for c in items:
        if c.get("brief"):
            continue
        src = by_card.get((c.get("latest_dev_id"), c.get("latest_dev_date"))) or next(
            (by_lead[i] for i in c.get("source_ids") or [] if i in by_lead), None)
        if src:
            c.update(brief=dict(src["brief"]), threat_score=src["threat_score"], threat_factors=src["threat_factors"])
            continue
        d = derived({**c, **(c.get("index_facts") or {})}, c.get("entity_label") if c.get("entity") else None)
        if d:
            c["brief"] = {k: d.get(k) for k in _KEEP_KEYS}
    stories: list[tuple[str, str, str, Any]] = []      # (story, headline, date, event), oldest first
    for c in sorted(items, key=lambda x: str(x.get("date") or "")):
        b = c.get("brief") or {}
        c["hoje"] = bool(c.get("is_alert") and b.get("why"))
        if not b.get("lead_id"):
            continue
        head = b["what"].split(": ", 1)[-1] if " noticiou em " in (b.get("what") or "") else ""
        event = (c.get("threat_factors") or {}).get("event")
        hits = [s for s, h, d, ev in stories if s == b["lead_id"] or head and h and _same_story(head, h, ev == event)
                and _age(d, str(c.get("date") or "")) <= 5]
        c["story"] = hits[0] if hits else b["lead_id"]
        for old in set(hits[1:]) - {c["story"]}:       # this card ties two groups together
            stories = [(c["story"] if s == old else s, h, d, ev) for s, h, d, ev in stories]
            for x in items:
                if x.get("story") == old:
                    x["story"] = c["story"]
        stories.append((c["story"], head, str(c.get("date") or ""), event))


def reaches_reader(c: dict[str, Any]) -> bool:
    """Hoje, push, digest and sample: a new card that can say why it matters (every new card
    while the switch is off)."""
    return bool(c["hoje"]) if "hoje" in c else bool(c.get("is_alert"))


def one_per_story(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[Any] = set()
    out = []
    for c in cards:
        k = c.get("story") or ("id", c.get("id"))
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


def as_text(b: dict[str, Any] | None) -> str:
    """The three parts as plain text (e-mail)."""
    if not b or not b.get("what"):
        return ""
    return " ".join(x for x in (b["what"], f"Por que importa (inferência): {b['why']}" if b.get("why") else NO_WHY,
                                f"O que considerar: {b['consider']}" if b.get("consider") else "") if x)
