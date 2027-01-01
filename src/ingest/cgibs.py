"""Ingest the resolutions and notices of the IBS Steering Committee, CGIBS (#434).

The Comitê Gestor do IBS writes the rules of the new goods-and-services tax. Its joint acts with
the Receita Federal run in the Diário Oficial (``dou.py`` reads them), but its OWN resolutions —
the IBS regulation itself, Resolução CGIBS 6/2026 — are published only on its site ("Publicada e
disponibilizada no site do CGIBS em …"), so the DOU never shows them.

**Terms (read 2026-12-25):** ``cgibs.gov.br/robots.txt`` is ``User-agent: * / Allow: /``;
``/termos-de-uso`` has browser advice and no restriction on access or reuse. The site is
the committee's own (hosted by PROCERGS), not a page of the www.gov.br portal, whose terms forbid
robots. Two GETs per run.

Two lenses: the resolutions page (one panel per act: title, summary, PDF link, publication date)
and the site's RSS feed (the notices that announce deadlines and rule changes; institutional news
is dropped). Records have the shape of ``cvm_normas``. A failed fetch raises, so source health
shows an error rather than "ok, 0 acts"; a field that can't be read stays empty.
"""
from __future__ import annotations

import datetime as dt
import html as _html
import re
from typing import Any, Callable

import requests

BASE = "https://cgibs.gov.br"
RESOLUCOES_URL = f"{BASE}/resolucoes"
RSS_URL = f"{BASE}/rss"
ORGAN = "Comitê Gestor do Imposto sobre Bens e Serviços (CGIBS)"
_UA = {"User-Agent": "Mozilla/5.0 (compatible; OncaBot/1.0; +https://onssa.org)"}
TIMEOUT = 30

_PANEL_RE = re.compile(r'<div id="accordion-\d+"')
_LINK_RE = re.compile(r'(?s)<a[^>]+href="(/upload/arquivos/[^"]+)"[^>]*>(.*?)</a>')
_TITLE_RE = re.compile(r'(?s)class="panel-title"[^>]*>(.*?)</(?:h\d|p)>')
_STRONG_RE = re.compile(r"(?s)<p[^>]*>\s*<strong>(.*?)</strong>\s*</p>")
_PUBLISHED_RE = re.compile(r"site do CGIBS em\s+(\d{2})/(\d{2})/(\d{4})")
_UPLOAD_DATE_RE = re.compile(r"/upload/arquivos/(\d{4})(\d{2})/(\d{2})")
_NUMBER_RE = re.compile(r"resolu\w*\s+(?:cgibs\s+)?(?:n[º°o.]{0,2}\s*)?(\d+)", re.I)
#: The committee's internal business (its budget, ethics panel, elections, staff): not a tax rule.
_INTERNAL_RE = re.compile(r"or[çc]ament|[ée]tica|elei[çc][ãa]o|regimento|licita[çc]|for[çc]a de trabalho|"
                          r"comiss[õo]es de trabalho|di[áa]rias|organograma|remunera", re.I)   # #458: staff pay
#: RSS notices worth a card: a deadline, a rule, a system taxpayers must use.
_RELEVANT_RE = re.compile(r"\bprazos?\b|prorrog|adia|regulament|resolu[çc]|portaria|\batos?\b|regras?\b|split|"
                          r"documentos? fisca|nota fiscal|\bDeRE\b|al[íi]quota|obrigat[óo]ri|leiaute|"
                          r"nota t[ée]cnica|comunicado|cr[ée]dito", re.I)
_CDATA_RE = re.compile(r"(?s)<!\[CDATA\[(.*?)\]\]>")
_MONTHS = {m: i for i, m in enumerate(("janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho",
                                        "agosto", "setembro", "outubro", "novembro", "dezembro"), 1)}
_SIGNED_RE = re.compile(r"\bDE\s+(\d{1,2})[º°]?\s+DE\s+([A-ZÇÃa-zçã]+)\s+DE\s+(\d{4})", re.I)
#: #458: the notices feed sometimes answers 200 with the site firewall's page instead of RSS
LAST_WARNING: list[str] = []


def _signed(title: str) -> str | None:
    """The act's own date from its title ("…, DE 30 DE DEZEMBRO DE 2026"), ISO, else None."""
    m = _SIGNED_RE.search(title or "")
    month = _MONTHS.get(m[2].lower().replace("ç", "c").replace("ã", "a")) if m else None
    if not month:
        return None
    try:
        return dt.date(int(m[3]), month, int(m[1])).isoformat()
    except ValueError:
        return None


def _text(fragment: str) -> str:
    frag = _CDATA_RE.sub(lambda m: m.group(1), fragment or "")
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", frag))).strip()


def _get(url: str) -> str:
    """GET on cgibs.gov.br only: a redirect to another site is never followed."""
    resp = requests.get(url, headers=_UA, timeout=TIMEOUT, allow_redirects=False)
    if resp.status_code != 200:
        raise RuntimeError(f"CGIBS answered HTTP {resp.status_code} for {url}")
    return resp.content.decode("utf-8", errors="replace")


def _record(rid: str, doc_type: str, title: str, text: str, date: str | None, url: str) -> dict[str, Any]:
    return {"id": rid, "source": "CGIBS", "kind": "regulatory", "organ": ORGAN, "doc_type": doc_type,
            "title": title, "subject": title, "text": text, "date": date, "url": url}


def parse_resolucoes(page: str) -> list[dict[str, Any]]:
    """One record per resolution on the page (its own internal business excluded)."""
    out: dict[str, dict[str, Any]] = {}
    internal: set[str] = set()
    for panel in _PANEL_RE.split(page or "")[1:]:
        link = _LINK_RE.search(panel)
        if not link:
            continue
        heading = _TITLE_RE.search(panel)
        title = _text(heading.group(1)) if heading else ""
        label = re.sub(r"\s*\(\.\w+[^)]*Bytes\)\s*$", "", _text(link.group(2)))
        title = title or label
        num = _NUMBER_RE.search(title) or _NUMBER_RE.search(label)
        if not num:
            continue
        summary = next((_text(s) for s in _STRONG_RE.findall(panel) if "<a " not in s), "")
        pub = _PUBLISHED_RE.search(_text(panel))
        up = _UPLOAD_DATE_RE.search(link.group(1))
        uploaded = f"{up[1]}-{up[2]}-{up[3]}" if up else None
        date = f"{pub[3]}-{pub[2]}-{pub[1]}" if pub else uploaded
        signed = _signed(title)
        if signed and date and date < signed:     # #458: "de 30 de dezembro", "publicada em 30/11"
            date = uploaded if uploaded and uploaded >= signed else signed
        year = re.search(r"\b(20\d{2})\b(?!.*\b20\d{2}\b)", title) or (date and re.match(r"(\d{4})", date))
        rid = f"cgibs:resolucao-{num.group(1)}-{year.group(1) if year else ''}".rstrip("-")
        if _INTERNAL_RE.search(f"{title} {label} {summary}"):
            internal.add(rid)  # the page repeats some acts in a panel without the summary
            continue
        out.setdefault(rid, _record(rid, "Resolução", title, summary or label, date, BASE + link.group(1)))
    return [r for rid, r in out.items() if rid not in internal]


def parse_rss(body: str) -> list[dict[str, Any]]:
    """The feed's notices that state a rule, a deadline or a system change."""
    if "<channel" not in (body or ""):
        snippet = _text(re.sub(r"(?s)<head>.*?</head>", "", body or ""))[:60]
        raise RuntimeError(f"CGIBS notices feed is not RSS: {snippet or 'empty'}")
    out: list[dict[str, Any]] = []
    for block in re.findall(r"(?s)<item>(.*?)</item>", body or ""):
        f = {t: _text(v) for t, v in re.findall(r"(?s)<(title|link|dc:date|description)>(.*?)</\1>", block)}
        title, link = f.get("title", ""), f.get("link", "")
        if not title or not re.match(r"https://(?:www\.)?cgibs\.gov\.br/", link):
            continue
        if not _RELEVANT_RE.search(title) or _INTERNAL_RE.search(title):
            continue
        out.append(_record("cgibs:noticia-" + link.rstrip("/").rsplit("/", 1)[-1][:120], "Comunicado", title,
                           f.get("description", ""), f.get("dc:date", "")[:10] or None, link))
    return out


def fetch_recent(lookback_days: int = 30, *, fetcher: Callable[[str], str] | None = None,
                 today: dt.date | None = None) -> list[dict[str, Any]]:
    """Resolutions and notices of the last ``lookback_days``, newest first. Raises when the
    resolutions page no longer has a single act (a redesign must not read as "no news")."""
    get = fetcher or _get
    LAST_WARNING.clear()
    page = get(RESOLUCOES_URL)
    acts = parse_resolucoes(page)
    if not acts:
        raise RuntimeError("CGIBS resolutions page has no act: layout changed?")
    try:
        acts += parse_rss(get(RSS_URL))
    except Exception as exc:  # the resolutions still count
        print(f"Warning: CGIBS notices feed failed: {exc}")
        LAST_WARNING.append(f"notices feed failed: {exc}"[:200])
    cutoff = ((today or dt.date.today()) - dt.timedelta(days=lookback_days)).isoformat()
    return sorted((a for a in acts if a["date"] and a["date"] >= cutoff), key=lambda a: a["date"], reverse=True)
