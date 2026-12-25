"""Ingest trade-press headlines about competitors — qualitative "why" signal.

Legal posture: consume a **syndication feed** (Google News RSS), keeping only
headline + publisher + link. We never scrape or reproduce article bodies (many
outlets are paywalled) — the citation is the link back to the publisher. Google
News RSS aggregates all Brazilian outlets (Valor, Brazil Journal, NeoFeed,
InfoMoney, Exame, …) for one query, so no per-outlet feed maintenance.

Schema verified live 2026-08-16: RSS item.{title, link, pubDate (RFC822),
source (publisher)}. News is lower-authority than official filings, so the
`news` lens carries a lower strategic weight; every item still links to its
source, consistent with the cited-intel positioning.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable

import requests


def _fold(s: str) -> str:
    """Uppercase, accent-stripped form for robust phrase matching."""
    nfkd = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(c for c in nfkd if not unicodedata.combining(c)).upper()

RSS_URL = "https://news.google.com/rss/search"
DEFAULT_LOOKBACK_DAYS = 14
DEFAULT_HL, DEFAULT_GL, DEFAULT_CEID = "pt-BR", "BR", "BR:pt-419"

# Named outlets pulled directly (fuller coverage + direct publisher links, better
# citations than Google News redirects). Filtered to headlines naming a
# watchlisted competitor. (publisher, feed_url) — verified live 2026-08-16.
OUTLET_FEEDS: list[tuple[str, str]] = [
    ("Valor Econômico", "https://pox.globo.com/rss/valor/financas/"),
    ("Valor Econômico", "https://pox.globo.com/rss/valor/empresas/"),
    ("Money Times", "https://www.moneytimes.com.br/feed/"),
    ("Money Times", "https://www.moneytimes.com.br/tag/mercados/feed/"),
    # Mainstream financial press — previously reachable only through the Google
    # News aggregate, which yields redirect URLs instead of publisher links and
    # caps recall at the top 10 per query term. Verified live 2026-09-16.
    #
    # Exame: the *section* feed, deliberately — the site-wide one is general
    # interest (today's top item was an Oscars story). 25 items deep. NB it emits
    # ISO-8601 in <pubDate>, which is why `_iso` carries an ISO fallback.
    ("Exame", "https://exame.com/invest/feed/"),
    # InfoMoney: site-wide feed only. Its section feeds (/mercados/, /negocios/,
    # /economia/, /onde-investir/) all return HTTP 200 with ZERO items — empty
    # shells, re-probed 2026-09-16, don't retry them. So this one is low-yield:
    # 10 items deep and mostly general interest (lottery results, football), and
    # at 3 pipeline runs/day most of InfoMoney's output never lands inside that
    # window. Google News stays the primary route for this publisher; the direct
    # feed only upgrades citation quality on the subset it happens to catch.
    ("InfoMoney", "https://www.infomoney.com.br/feed/"),
    # Insurance trade press — the domain's real signal lives in specialist outlets,
    # so the news-dependent insurers (not separately B3-listed: SulAmérica,
    # Bradesco Seguros, Icatu) get corroborating distinct publishers here. Canonical
    # (post-redirect) feed URLs so no 301 hop is needed.
    ("CQCS", "https://cqcs.com.br/feed/"),
    ("Revista Apólice", "https://revistaapolice.com.br/feed/"),
    ("Revista Cobertura", "https://www.revistacobertura.com.br/feed/"),
    ("Sonho Seguro", "https://www.sonhoseguro.com.br/feed/"),
    # VC / PE / startup trade press — private-markets firms (Pátria, Vinci, Kinea,
    # Kaszek, Monashees, Igah) are private/foreign-listed with no CVM filing, so
    # their signal is episodic news; these outlets carry funding rounds and fund
    # closes, giving those entities distinct-publisher corroboration when news breaks.
    ("Brazil Journal", "https://braziljournal.com/feed/"),
    ("NeoFeed", "https://neofeed.com.br/feed/"),
    ("Startups", "https://startups.com.br/feed/"),
    ("Startupi", "https://startupi.com.br/feed/"),
    # Crypto & digital-assets trade press — the crypto module is news-only (BR
    # exchanges/asset managers don't file CVM material facts), so distinct-publisher
    # corroboration comes from these specialist outlets. Verified live 2026-08-19.
    ("Livecoins", "https://livecoins.com.br/feed/"),
    ("CriptoFácil", "https://www.criptofacil.com/feed/"),
    ("Cointelegraph Brasil", "https://cointelegraph.com.br/rss"),
    # Betting / iGaming trade press — the regulated bet operators (Betano, bet365,
    # Superbet, …) are news-only; this specialist outlet plus mainstream sports
    # coverage (via Google News) gives distinct-publisher corroboration. Verified
    # live 2026-08-19.
    ("iGaming Brazil", "https://igamingbrazil.com/feed/"),
    # Fundos Imobiliários / FIAGRO trade press — FII/FIAGRO news is ticker-centric
    # and abundant here; gives distinct-publisher corroboration for the fund
    # tickers. Verified live 2026-08-19.
    ("Funds Explorer", "https://www.fundsexplorer.com.br/feed"),
]

# Ambiguous single-word brands (Stone, Nubank, Inter) pull band/stadium/culture
# noise. Require a finance-context term in the headline to keep it business news.
FINANCE_TERMS = frozenset({
    "banco", "fintech", "pagament", "pix", "credito", "crédito", "emprest",
    "emprést", "lucro", "prejuíz", "prejuiz", "resultado", "receita", "ação",
    "ações", "acoes", "bolsa", "b3", "aquisi", "fusão", "fusao", "ipo", "oferta",
    "cvm", "juros", "cartão", "cartao", "investiment", "seguro", "balanço",
    "balanco", "dividend", "valuation", "preço-alvo", "preco-alvo",
    # Verb/agent forms of investir. "investiment" (the noun) alone dropped real
    # funding signals ("Nomad investe R$ 100M..."). Deliberately NOT the bare stem
    # "investi" — that is also a prefix of "investigação/investigar", the same
    # word-sense collision #135 is about. These five forms cover investe/investem/
    # investir/investiram/investiu/investindo/investidor(es) and none of them is a
    # prefix of an investiga* form.
    "investe", "investir", "investiu", "investind", "investidor",
    # NOT bare "capital" (#135): it fires on the CAPITAL CITY sense, which is
    # routine in BR press — "Maceió vira capital nordestina da inovação" was the
    # one false positive found when measuring the live watchlist, attributing a
    # tech-event headline to the bank Neon. The financial senses are collocations,
    # and they keep the real hits ("R$ 100 bi em capital segurado").
    "capital de giro", "capital social", "capital segurado", "capital semente",
    "capital próprio", "capital proprio", "capital estrangeiro", "capital aberto",
    "abertura de capital", "aumento de capital", "mercado de capitais",
    "fraude", "golpe", "aporte", "rodada", "funding", "ceo", "cfo", "expansã",
    "expansao", "digital", "unicórnio", "unicornio", "financeir", "títulos",
    "titulos", "debênture", "debenture", "fundo", "susep", "cade", "bacen",
    # Crypto & digital-assets context — a "Mercado Bitcoin"/"Binance" headline
    # otherwise fails the finance gate (none of the above tokens appear). Stems
    # cover cripto/criptoativo/criptomoeda; the rest are single distinctive words.
    "cripto", "bitcoin", "blockchain", "token", "exchange", "stablecoin",
    "ethereum", "web3", "corretora", "custódia", "custodia", "tokeniza",
    # Consórcio context — likewise, an "Ademicon"/"Embracon" headline needs a
    # sector cue to pass. Stems: consorci(o/ado/os), contemplad(o/os/ção).
    "consorci", "consórci", "contemplad", "carta de créd", "carta de cred",
    # Betting / iGaming context — a "Betano"/"Superbet" headline (sponsorship,
    # GGR, SPA authorisation, market share) needs a sector cue. "aposta" stem
    # covers aposta(s)/apostador; the rest are distinctive single words.
    "aposta", "cassino", "casino", "igaming", "sportsbook", "loteria",
    "bookmaker", "bet.br", "ggr",
    # Fund context (FII / FIAGRO) — a "MXRF11"/"KNRI11" headline needs a sector
    # cue. "imobili" covers imobiliário/-a/-os; "rendiment" the monthly yield;
    # "cota"/"cotista"; "alugu" aluguel/aluguéis. "fii"/"fiagro" standalone.
    "fii", "fiagro", "cota", "rendiment", "imobili", "alugu",
    # Acquiring / maquininhas context — a "Cielo"/"Getnet"/"Rede" headline about
    # merchant acquiring needs a sector cue beyond the generic "pagament"/"cartão".
    # "adquir" covers adquirência/adquirente; "credenciad" credenciadora; MDR/TPV
    # are the industry's KPIs.
    "adquir", "maquininha", "credenciad", "mdr", "tpv",
})

# Terms are word-STEM prefixes ("pagament" -> "pagamentos"), matched at a word
# start only. Anchoring the left boundary stops a term matching mid-word — e.g.
# "ação" (share) must NOT match inside "celebração" (celebration), the exact
# false positive that let a music headline through.
_FINANCE_RE = re.compile(
    r"(?<![0-9a-zà-ÿ])(?:" + "|".join(re.escape(k) for k in FINANCE_TERMS) + r")"
)


def _has_finance_context(text: str) -> bool:
    return bool(_FINANCE_RE.search((text or "").lower()))


# #434: the same gate for the tax-software companies only. "Imposto" or "nota fiscal" next to a
# bank is a how-to for its customers; next to Omie or Synchro it is the business.
TAX_TERMS = ("tribut", "fiscal", "fiscais", "imposto", "contáb", "contab", "contador", "software", "erp",
             "ibs", "cbs", "nf-e", "nfs-e", "split payment", "startup", "compra", "inteligência artificial")
_TAX_RE = re.compile(r"(?<![0-9a-zà-ÿ])(?:" + "|".join(re.escape(k) for k in TAX_TERMS) + r")")


def _in_context(title: str, term: str, tax_terms: frozenset[str]) -> bool:
    """Business news about ``term``: a finance word, or a tax word for a tax-software company."""
    return _has_finance_context(title) or (
        term.lower() in tax_terms and bool(_TAX_RE.search(re.sub(re.escape(term), " ", title or "", flags=re.I).lower())))


def _phrase_match(term_folded: str, title_folded: str) -> bool:
    """Whole-phrase match: `term_folded` must occur in `title_folded` with a
    non-alphanumeric (or string-edge) boundary on both sides.

    Plain substring containment lets a short name swallow a longer word it's a
    prefix of — e.g. the entity "Invest" matching inside "INVESTIMENTOS", a
    routine word in Brazilian financial press. `_fold()` already strips accents
    to plain ASCII, so a simple `.isalnum()` boundary check (no regex needed)
    is exact here, unlike `_FINANCE_RE`'s accent-aware character class.
    """
    if not term_folded:
        return False
    start = 0
    n = len(term_folded)
    while True:
        idx = title_folded.find(term_folded, start)
        if idx == -1:
            return False
        before_ok = idx == 0 or not title_folded[idx - 1].isalnum()
        after = idx + n
        after_ok = after == len(title_folded) or not title_folded[after].isalnum()
        if before_ok and after_ok:
            return True
        start = idx + 1


def _excluded(term: str, title_folded: str, excludes: dict[str, list[str]] | None) -> bool:
    """True if a curated disqualifying phrase for ``term`` appears in the headline.

    #135 mode 2 (homonyms): word boundaries can't separate two real things sharing a
    whole-word brand, so the registry curates the phrases that mean "not this entity"
    (e.g. "NEON 2026", an innovation event, vs. Neon the bank). Substring (not
    word-bounded) on purpose — an exclusion is a deliberate, curated veto, so the
    broader reading is the safe one here.
    """
    if not excludes:
        return False
    key = (term or "").lower()
    phrases = excludes.get(key)
    if phrases is None:  # tolerate un-normalized keys: a silently-skipped veto ships
        phrases = next(  # a wrong attribution, which is the failure this guards against
            (v for k, v in excludes.items() if str(k).lower() == key), None
        )
    for phrase in phrases or []:
        pf = _fold(phrase)
        if pf and pf in title_folded:
            return True
    return False


def fetch_news(
    terms: Iterable[str],
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    *,
    max_per_term: int = 10,
    require_finance_context: bool = True,
    include_outlets: bool = True,
    excludes: dict[str, list[str]] | None = None,
    outlet_feeds: list[tuple[str, str]] | None = None,
    today: dt.date | None = None,
    fetcher: Callable[[str], bytes] | None = None,
    outlet_fetcher: Callable[[str], bytes] | None = None,
    pause_sec: float = 0.3,
    max_terms: int = 80,
    sector_queries: dict[str, list[str]] | None = None,
    sector_vocab: dict[str, list[str]] | None = None,
    sector_fetcher: Callable[[str], bytes] | None = None,
    direct_sink: list[dict[str, Any]] | None = None,
    tax_terms: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Recent headlines mentioning a competitor in the title (higher precision).

    ``tax_terms`` (#434): the search terms of tax-software companies, whose headlines may pass the
    business-news gate on a tax word (``TAX_TERMS``) as well as a finance one.

    ``direct_sink`` (a list) receives every parsed outlet-feed item, matched or not, so a caller
    that fetches sector news separately can run :func:`prefer_direct_links` over it too.

    #176: ``sector_queries`` ({industry: [queries]}) ALSO runs the per-industry topic queries
    (:func:`fetch_sector_news`) — OUTSIDE ``max_terms`` — and merges them in with
    :func:`merge_sector_news`. (The Lambda news slice calls the two halves separately so each
    gets its own wall-clock budget.)"""
    today = today or dt.date.today()
    cutoff = today - dt.timedelta(days=lookback_days)
    fetch = fetcher or _fetch_rss
    tax = frozenset(str(t).strip().lower() for t in tax_terms)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Full deduped set drives the (cheap, bounded) outlet-feed matching so EVERY
    # tracked entity gets outlet coverage; the expensive one-HTTP-per-term Google
    # News loop is capped at max_terms (registry-scale safety, budget-bounded).
    uniq_all = [t for t in dict.fromkeys(str(t).strip() for t in terms) if t]
    uniq = uniq_all[:max_terms]
    for term in uniq:
        term_f = _fold(term)
        kept = 0
        for rec in _parse(fetch(term), term):
            if kept >= max_per_term:
                break
            date = _parse_date(rec.get("date"))
            if not date or date < cutoff:
                continue
            title = rec.get("title") or ""
            # precision: the competitor must appear in the headline as a phrase
            # (full brand, accent-folded, word-bounded) — not just a shared
            # generic token, and not as a prefix swallowed by a longer word.
            title_f = _fold(title)
            if term_f and not _phrase_match(term_f, title_f):
                continue
            if _excluded(term, title_f, excludes):
                continue
            # and it must be business news (drops band/stadium/culture noise)
            if require_finance_context and not _in_context(title, term, tax):
                continue
            if rec["id"] in seen:
                continue
            seen.add(rec["id"])
            out.append(rec)
            kept += 1
        if pause_sec:
            time.sleep(pause_sec)

    # Named outlets pulled directly, filtered to headlines naming a competitor.
    if include_outlets:
        ofetch = outlet_fetcher or _fetch_url
        term_folded = {t: _fold(t) for t in uniq_all}
        direct_all: list[dict[str, Any]] = []
        for publisher, feed_url in (outlet_feeds if outlet_feeds is not None else OUTLET_FEEDS):
            for rec in _parse_feed(ofetch(feed_url), publisher):
                direct_all.append(rec)
                title_f = _fold(rec.get("title") or "")
                matched = next(
                    (
                        t
                        for t, tf in term_folded.items()
                        if tf
                        and _phrase_match(tf, title_f)
                        and not _excluded(t, title_f, excludes)
                    ),
                    None,
                )
                if not matched:
                    continue
                date = _parse_date(rec.get("date"))
                if not date or date < cutoff:
                    continue
                if require_finance_context and not _in_context(rec.get("title") or "", matched, tax):
                    continue
                if rec["id"] in seen:
                    continue
                rec["company"] = matched
                rec["name"] = matched
                seen.add(rec["id"])
                out.append(rec)
        # the same headline via Google News (kept first, above) gets the direct link — before,
        # an outlet item with the same id was skipped as seen and the redirect won
        prefer_direct_links(out, direct_all)
        if direct_sink is not None:
            direct_sink.extend(direct_all)

    for rec in out:
        rec.setdefault("query_kind", "entity")
    out.sort(key=lambda r: r.get("date") or "", reverse=True)
    if sector_queries:
        sector = fetch_sector_news(sector_queries, sector_vocab, lookback_days=lookback_days,
                                   today=today, fetcher=sector_fetcher, pause_sec=pause_sec)
        if include_outlets:
            prefer_direct_links(sector, direct_all)
        out = merge_sector_news(out, sector)
    return out


# --- #176 sector topic queries -----------------------------------------------------------------
# Entity-name queries can't see a sector-wide measure that names no operator: MP 1.394 (the
# 2026-09-25 online-betting ban) reached Onça only by accident, as side-notes on B3/Caixa/Serasa
# searches. Per covered industry, a few topic queries (registry.INDUSTRY_TOPICS.news_queries)
# fetch the sector's own headlines, tagged to the INDUSTRY (query_kind "sector"), never an entity.

def fetch_sector_news(
    queries: dict[str, list[str]],
    vocab: dict[str, list[str]] | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    *,
    max_per_query: int = 15,
    max_queries_per_industry: int = 3,
    today: dt.date | None = None,
    fetcher: Callable[[str], bytes] | None = None,
    pause_sec: float = 0.3,
) -> list[dict[str, Any]]:
    """Headlines from the per-industry topic queries ({industry: [query, …]}).

    Each kept item carries ``query_kind: "sector"``, ``industries: [slug, …]``, ``sector_query``
    and NO entity (``company``/``name`` None). Precision: the headline must contain a term of
    that industry's vocabulary (``vocab``, default the registry's — the same one the #175 act
    classifier uses), so a loose Google match ("apostas" in a Mega-Sena story for an
    "apostas regulamentação" query) is dropped. The same headline from several industries'
    queries is one item with the union of their industries."""
    from src.ingest import federal_acts  # the shared vocabulary matcher (no I/O)

    today = today or dt.date.today()
    cutoff = today - dt.timedelta(days=lookback_days)
    fetch = fetcher or _fetch_rss_query
    patterns = federal_acts.vocabulary_patterns(vocab)
    by_key: dict[str, dict[str, Any]] = {}
    for industry, qs in (queries or {}).items():
        rx = patterns.get(industry)
        for q in [str(x).strip() for x in (qs or []) if str(x).strip()][:max_queries_per_industry]:
            kept = 0
            content = fetch(q)
            for rec in _parse(content, q):
                if kept >= max_per_query:
                    break
                date = _parse_date(rec.get("date"))
                if not date or date < cutoff:
                    continue
                if rx is not None and not rx.search(federal_acts.fold(rec.get("title"))):
                    continue
                key = _title_key(rec.get("title"))
                prev = by_key.get(key) or by_key.get(rec["id"])
                if prev is not None:
                    if industry not in prev["industries"]:
                        prev["industries"].append(industry)
                    continue
                rec.update(company=None, name=None, query_kind="sector", industries=[industry],
                           sector_query=q)
                by_key[key] = rec
                by_key[rec["id"]] = rec
                kept += 1
            if pause_sec and content:  # politeness pause after a real response only
                time.sleep(pause_sec)
    out = list({id(r): r for r in by_key.values()}.values())
    out.sort(key=lambda r: r.get("date") or "", reverse=True)
    return out


def merge_sector_news(entity_items: list[dict[str, Any]],
                      sector_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entity-query items + sector-query items, deduplicated by id / URL / normalized title.

    On a duplicate the ENTITY item is kept (its entity binding is the more specific fact) and
    gains the sector item's ``industries``; its ``query_kind`` stays "entity". Returns a new
    list, most recent first."""
    out = list(entity_items or [])
    index: dict[str, dict[str, Any]] = {}
    for r in out:
        for k in _dedup_keys(r):
            index.setdefault(k, r)
    for s in sector_items or []:
        hit = next((index[k] for k in _dedup_keys(s) if k in index), None)
        if hit is not None:
            inds = list(hit.get("industries") or [])
            hit["industries"] = inds + [i for i in (s.get("industries") or []) if i not in inds]
            continue
        out.append(s)
        for k in _dedup_keys(s):
            index.setdefault(k, s)
    out.sort(key=lambda r: r.get("date") or "", reverse=True)
    return out


# --- #354 distress sweep -----------------------------------------------------------------------
# `fetch_news` keeps an outlet item only when its headline names a TRACKED term, so "Grupo Euro17
# pede recuperação judicial" (NeoFeed, 2026-10-22) was fetched and discarded: Euro17 was parked
# in the review queue. The sweep re-reads EVERY fetched headline (the outlet `direct_sink`) plus a
# few distress topic queries and keeps the ones that classify as distress, whatever they name.
# Resolution (tracked entity / BCB register / review queue) happens later, in synth's distress
# watch, under the same defamation guards as the tracked store.
DISTRESS_QUERIES = (
    "pede recuperação judicial",
    "recuperação judicial financeira OR securitizadora OR fintech OR banco",
    "liquidação extrajudicial Banco Central",
    "falência decretada financeira OR banco OR securitizadora",
)
# A low-radar event is often noticed late (Euro17: published 2026-10-22, aged out of the 14-day
# news window before the sweep shipped). Distress records dedup by evidence id, so re-reading a
# month of headlines inflates nothing.
DISTRESS_LOOKBACK_DAYS = 30
DISTRESS_SWEEP_MAX = 60  # ~250 B/row compact; the news task result stays well under 256 KB
# NO company/name: a query item carries the QUERY text there ("liquidação extrajudicial Banco
# Central"), which a resolver could read as an entity. The distress watch resolves from the title.
_SWEEP_FIELDS = ("id", "title", "url", "date", "source", "publisher")


def distress_sweep(
    candidates: Iterable[dict[str, Any]],
    *,
    known: Iterable[dict[str, Any]] = (),
    lookback_days: int = DISTRESS_LOOKBACK_DAYS,
    today: dt.date | None = None,
    max_items: int = DISTRESS_SWEEP_MAX,
) -> list[dict[str, Any]]:
    """Distress-classified headlines among ``candidates`` that are not already in ``known``
    (the entity/sector items, which the distress miner reads anyway). Compact rows, newest
    first, ``query_kind: "distress"``; capped (the news task result shares Step Functions'
    256 KB limit)."""
    from src.synth.distress import classify_distress  # pure, stdlib-only

    today = today or dt.date.today()
    cutoff = today - dt.timedelta(days=lookback_days)
    have: set[str] = set()
    for r in known or []:
        have.update(_dedup_keys(r))
    out: list[dict[str, Any]] = []
    for r in candidates or []:
        kind = classify_distress(r.get("title") or "")
        if not kind:
            continue
        date = _parse_date(r.get("date"))
        if not date or date < cutoff:
            continue
        keys = _dedup_keys(r)
        if any(k in have for k in keys):
            continue
        have.update(keys)
        row = {k: r.get(k) for k in _SWEEP_FIELDS if r.get(k) is not None}
        row.update(query_kind="distress", distress_kind=kind)
        out.append(row)
    out.sort(key=lambda r: r.get("date") or "", reverse=True)
    return out[:max_items]


def fetch_distress_queries(
    queries: Iterable[str] = DISTRESS_QUERIES,
    *,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    today: dt.date | None = None,
    fetcher: Callable[[str], bytes] | None = None,
    pause_sec: float = 0.3,
) -> list[dict[str, Any]]:
    """Google News items for the distress topic queries (unfiltered — the sweep classifies)."""
    fetch = fetcher or _fetch_rss_query
    out: list[dict[str, Any]] = []
    for q in queries:
        content = fetch(q)
        out.extend(_parse(content, q) if content else [])
        if pause_sec and content:
            time.sleep(pause_sec)
    return out


def _title_key(title: Any) -> str:
    return "t:" + re.sub(r"[^A-Z0-9]+", "", _fold(title or ""))


def _dedup_keys(rec: dict[str, Any]) -> list[str]:
    keys = []
    if rec.get("id"):
        keys.append("i:" + str(rec["id"]))
    url = str(rec.get("url") or "").strip()
    if url:
        keys.append("u:" + re.sub(r"^https?://(www\.)?", "", url.split("#")[0]).rstrip("/").lower())
    tk = _title_key(rec.get("title"))
    if len(tk) > 12:  # a near-empty title is not an identity
        keys.append(tk)
    return keys


def _fetch_rss_query(query: str) -> bytes:
    """Google News RSS for a free-form topic query (NOT phrase-quoted, unlike entity names)."""
    try:
        resp = requests.get(
            RSS_URL,
            params={"q": query, "hl": DEFAULT_HL, "gl": DEFAULT_GL, "ceid": DEFAULT_CEID},
            timeout=25,
            headers={"User-Agent": "Onca-CI/1.0 (competitive-intelligence)"},
        )
        return resp.content if resp.status_code == 200 else b""
    except Exception as exc:  # pragma: no cover - upstream best-effort
        print(f"Warning: sector news fetch failed for {query}: {exc}")
        return b""


def _fetch_rss(term: str) -> bytes:
    try:
        resp = requests.get(
            RSS_URL,
            params={"q": f'"{term}"', "hl": DEFAULT_HL, "gl": DEFAULT_GL, "ceid": DEFAULT_CEID},
            timeout=25,
            headers={"User-Agent": "Onca-CI/1.0 (competitive-intelligence)"},
        )
        return resp.content if resp.status_code == 200 else b""
    except Exception as exc:  # pragma: no cover - upstream best-effort
        print(f"Warning: news fetch failed for {term}: {exc}")
        return b""


def _fetch_url(url: str) -> bytes:
    try:
        resp = requests.get(url, timeout=25, headers={"User-Agent": "Onca-CI/1.0 (competitive-intelligence)"})
        return resp.content if resp.status_code == 200 else b""
    except Exception as exc:  # pragma: no cover - upstream best-effort
        print(f"Warning: outlet feed failed for {url}: {exc}")
        return b""


def _parse_feed(content: bytes, publisher: str) -> list[dict[str, Any]]:
    """Parse a standard outlet RSS feed (fixed publisher, direct link)."""
    if not content:
        return []
    try:
        root = ET.fromstring(content)
    except Exception:  # pragma: no cover - feed fragility
        return []
    out: list[dict[str, Any]] = []
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        sig = re.sub(r"[^a-z0-9]+", "", f"{title}|{publisher}".lower())
        out.append(
            {
                "id": "news:" + hashlib.sha1(sig.encode()).hexdigest()[:16],
                "source": "News",
                "kind": "competitor",
                "publisher": publisher,
                "title": title,
                "subject": title,
                "company": None,  # set by the caller once a term matches the title
                "name": None,
                "date": _iso(it.findtext("pubDate")),
                "url": link,  # direct publisher URL
            }
        )
    return out


def _parse(content: bytes, term: str) -> list[dict[str, Any]]:
    if not content:
        return []
    try:
        root = ET.fromstring(content)
    except Exception:  # pragma: no cover - feed fragility
        return []
    out: list[dict[str, Any]] = []
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        src_el = it.find("source")
        publisher = (src_el.text.strip() if src_el is not None and src_el.text else None)
        publisher_url = (src_el.get("url") or "").strip() if src_el is not None else ""
        # Google News often appends " - Publisher" to the title; trim it.
        if publisher and title.endswith(f" - {publisher}"):
            title = title[: -(len(publisher) + 3)].strip()
        # Stable id from headline + publisher (link carries volatile tracking).
        sig = re.sub(r"[^a-z0-9]+", "", f"{title}|{publisher or ''}".lower())
        out.append(
            {
                "id": "news:" + hashlib.sha1(sig.encode()).hexdigest()[:16],
                "source": "News",
                "kind": "competitor",
                "publisher": publisher or "imprensa",
                "title": title,
                "subject": title,
                "company": term,  # matched term drives entity resolution
                "name": term,
                "date": _iso(it.findtext("pubDate")),
                "url": link,
                "via": "google_news",
                **({"publisher_url": publisher_url} if publisher_url.startswith("http") else {}),
            }
        )
    return out


def prefer_direct_links(items: list[dict[str, Any]], direct: list[dict[str, Any]]) -> int:
    """Swap a Google News redirect for the publisher's own link when a direct outlet feed
    carries the same headline. Google News ids are opaque since 2024 (no offline decode) and
    resolving them means calling an undocumented Google endpoint, which we don't. The item
    keeps its id (the seen-set key) and entity binding. Returns how many were upgraded."""
    by_title = {}
    for d in direct or []:
        tk = _title_key(d.get("title"))
        if len(tk) > 12 and d.get("url"):
            by_title.setdefault(tk, d)
    n = 0
    for it in items or []:
        if it.get("via") != "google_news":
            continue
        d = by_title.get(_title_key(it.get("title")))
        if d is None:
            continue
        it["url"], it["publisher"] = d["url"], d.get("publisher") or it.get("publisher")
        it.pop("via", None)
        n += 1
    return n


def _iso(pubdate: Any) -> str:
    """Normalize a feed's pubDate to ISO ``YYYY-MM-DD``.

    RSS nominally mandates RFC-822 and 16 of the 17 outlet feeds comply, but Exame
    emits ISO-8601 in ``<pubDate>``. ``parsedate_to_datetime`` rejects that, and an
    empty return here is indistinguishable from "no date" downstream — the item is
    dropped by the cutoff check in ``fetch_news`` with no error. Falling back keeps
    a whole publisher from vanishing silently.
    """
    s = str(pubdate or "").strip()
    if not s:
        return ""
    try:
        return parsedate_to_datetime(s).date().isoformat()
    except Exception:
        pass
    try:
        return dt.datetime.fromisoformat(s).date().isoformat()
    except ValueError:
        return ""


def _parse_date(value: Any) -> dt.date | None:
    s = (str(value) if value is not None else "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return dt.date.fromisoformat(s[:10])
        except ValueError:
            return None
    return None


def inspect(terms: list[str] | None = None, lookback_days: int = 14) -> None:
    news = fetch_news(terms or ["BTG Pactual", "Nubank"], lookback_days=lookback_days)
    print(f"fetch_news: {len(news)} headlines")
    for r in news[:15]:
        print(f"  [{r['date']}] {r['publisher'][:22]:22} {r['title'][:60]}")


if __name__ == "__main__":
    import sys

    inspect(sys.argv[1:] or None)
