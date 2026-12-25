"""Entity resolution helpers for multi-source fusion (payments/fintech focus)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache as _lru_cache
from typing import Any

# Canonical entity id → aliases (uppercased substrings / tickers).
# Used to fuse SEC, CVM, BCB signals that use different labels.
ENTITY_ALIASES: dict[str, list[str]] = {
    "nubank": ["NUBANK", "NU PAGAMENTOS", "NU HOLDINGS", "NU INVEST", " NU ", "TICKER:NU"],
    # "STONE " (trailing space) matches Stone IP/SCFI/SCD without catching the
    # unrelated "BANCO STONEX" / "STONEX DTVM" (StoneX Group).
    "stone": ["STONECO", "STONE ", "STNE", "TICKER:STNE"],
    "pagseguro": ["PAGSEGURO", "PAGBANK", "PAGS", "TICKER:PAGS"],
    "inter": ["INTER&CO", "INTER CO", "BANCO INTER", "INTR", "TICKER:INTR"],
    "xp": ["XP INC", "XP INVESTIMENTOS", "XP INVEST", "TICKER:XP", "BCO XP"],
    "itau": ["ITAU", "ITAÚ", "ITAU UNIBANCO", "ITAU BBA", "INTRAG"],
    "btg": ["BTG PACTUAL", "BTG"],
    "bradesco": ["BRADESCO", "BRADESCARD"],
    "santander": ["SANTANDER"],
    "bb": ["BANCO DO BRASIL", "BANCO DO BRA", " BB "],
    "caixa": ["CAIXA ECONOMICA", "CAIXA ECONÔMICA", "CAIXA"],
    "picpay": ["PICPAY"],
    "mercado_pago": ["MERCADO PAGO", "MERCADO CRÉDITO", "MERCADO CREDITO"],
    "c6": ["BCO C6", "BANCO C6", "C6 BANK"],
    "original": ["BANCO ORIGINAL"],
    "neon": ["NEON PAGAMENTOS", "NEON FINANCEIRA", "NEON CORRETORA", "NEON "],
    # Private fintechs (legal names verified live against the BCB registry).
    "creditas": ["CREDITAS"],
    "recargapay": ["RECARGAPAY", "RECARGA PAY"],
    # Brand InfinitePay; legal entity CloudWalk.
    "infinitepay": ["INFINITEPAY", "INFINITE PAY", "CLOUDWALK", "CLOUD WALK"],
    # Nomad has no BCB footprint (US-facing) — matches via CVM/news only.
    "nomad": ["NOMAD"],
    # Closed pension funds (EFPCs) — PREVIC-regulated; the largest, unambiguous ones.
    "previ": ["PREVI", "CAIXA DE PREVIDENCIA DOS FUNCIONARIOS DO BANCO DO BRASIL"],
    "petros": ["PETROS", "FUNDACAO PETROBRAS DE SEGURIDADE SOCIAL"],
    "funcef": ["FUNCEF", "FUNDACAO DOS ECONOMIARIOS FEDERAIS"],
    "valia": ["VALIA", "FUNDACAO VALE DO RIO DOCE DE SEGURIDADE SOCIAL"],
    # Securitizadoras (CRI/CRA) — distinctive legal names to avoid brand collisions.
    "opea_sec": ["OPEA SECURITIZADORA", "GAIA SECURITIZADORA"],
    "true_sec": ["TRUE SECURITIZADORA"],
    "virgo_sec": ["VIRGO SECURITIZADORA", "ISEC SECURITIZADORA"],
    # Receivables registradora (credit registration infrastructure).
    "cerc": ["CERC", "CENTRAL DE RECEBIVEIS"],
    # Major insurers (SUSEP/CNSP-regulated) — distinctive brand phrases.
    "bradesco_seguros": ["BRADESCO SEGUROS", "BRADESCO SAUDE", "BRADESCO VIDA E PREVIDENCIA"],
    "sulamerica": ["SULAMERICA", "SUL AMERICA", "SUL AMÉRICA"],
    "caixa_seguradora": ["CAIXA SEGURADORA", "CAIXA VIDA E PREVIDENCIA", "CAIXA SEGUROS"],
    "mapfre": ["MAPFRE"],
    "tokio_marine": ["TOKIO MARINE"],
    "zurich_seguros": ["ZURICH SEGUROS", "ZURICH MINAS BRASIL", "ZURICH SANTANDER"],
    "allianz_seguros": ["ALLIANZ"],
}

# Curated entity -> industry module(s) (ADR 002 Phase B). Entities can span
# several; kept deliberately small and human-assigned (the trusted classification
# auto-tagging cannot infer). Slugs must exist in entity_registry.INDUSTRIES.
ENTITY_INDUSTRIES: dict[str, list[str]] = {
    "itau": ["banking"], "bb": ["banking"], "bradesco": ["banking"],
    "santander": ["banking"], "caixa": ["banking"], "c6": ["banking"],
    "original": ["banking"],
    "nubank": ["banking", "fintech"], "inter": ["banking", "fintech"],
    "btg": ["investment-banking", "asset-management"],
    "xp": ["asset-management", "investment-banking"],
    "stone": ["fintech"], "pagseguro": ["fintech"], "mercado_pago": ["fintech"],
    "picpay": ["fintech"], "neon": ["fintech"], "creditas": ["fintech"],
    "recargapay": ["fintech"], "infinitepay": ["fintech"], "nomad": ["fintech"],
    # Closed pension funds (EFPCs) — institutional; major asset allocators.
    "previ": ["closed-pension", "asset-management"],
    "petros": ["closed-pension", "asset-management"],
    "funcef": ["closed-pension", "asset-management"],
    "valia": ["closed-pension", "asset-management"],
    # Securitization & credit.
    "opea_sec": ["securitization"], "true_sec": ["securitization"], "virgo_sec": ["securitization"],
    "cerc": ["securitization", "financial-data-analytics"],
    # Insurers (#71).
    "bradesco_seguros": ["insurance"], "sulamerica": ["insurance"],
    "caixa_seguradora": ["insurance"], "mapfre": ["insurance"], "tokio_marine": ["insurance"],
    "zurich_seguros": ["insurance"], "allianz_seguros": ["insurance"],
}


def _alias_map() -> dict[str, list[str]]:
    """Effective {entity_id: aliases} — the DynamoDB registry when configured
    (so new entities resolve with no code deploy), else the built-in seed."""
    if os.environ.get("ONCA_ENTITIES_TABLE"):
        try:
            from src.synth import entity_registry

            registry = entity_registry.load_alias_map()
            if registry:
                return registry
        except Exception as exc:  # pragma: no cover - graceful fallback
            print(f"Warning: entities registry unavailable, using built-in aliases: {exc}")
    return ENTITY_ALIASES


def _canonical_ids() -> dict[str, str]:
    """{merged twin: surviving id} from the registry's ``canonical_id`` (#377). Empty when
    the registry is not configured or unavailable — resolution then behaves as before."""
    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        return {}
    try:
        from src.synth import entity_registry

        return entity_registry.load_canonical_map()
    except Exception as exc:  # pragma: no cover - graceful fallback
        print(f"Warning: canonical map unavailable: {exc}")
        return {}


def canonical_ids(ids: Any) -> list[str]:
    """Fold entity ids onto their surviving ids, order-stable and de-duplicated.

    #377 — a registry merge (``itau-unibanco`` -> ``itau``) leaves the twin's alias and CNPJ
    rows in place, so the alias scan and the CNPJ map still answer with the twin. Without
    this fold every narrative those rows match is minted under the twin, the framework
    drafters (which group by narrative entity) write a second set of theses for it, and
    /exec draws one institution twice in the same grid."""
    canon = _canonical_ids()
    out = [canon.get(e, e) for e in (ids or []) if e]
    return list(dict.fromkeys(out))


def resolve_by_cnpj(cnpj: Any) -> str | None:
    """Entity id owning this CNPJ root, or None. Exact evidence — no fuzziness involved.

    #149 — COSIF's monthly balancete names institutions ``BCO DO BRASIL S.A.``,
    ``BCO SAFRA S.A.``, ``BCO PINE S.A.``; the alias map carries ``BANCO DO BRASIL`` and the
    entity's own brand. The abbreviation alone left **106 of 169** institutions unresolved,
    Banco do Brasil among them. The same CSV carries each institution's CNPJ, which resolves
    72 of those 106 with no matching risk at all.

    Returns None when the registry is unavailable, so callers fall back to the name path
    rather than silently dropping everything.

    ADR 016 addendum (2026-09-22) Decision 4 step 3: this is a resolve-by-known-id
    lookup — CNPJ root in, one entity id out — so it's the one function in this
    module that seams cleanly onto a Sovereign-plane remote `/resolve` call (see
    `src.synth.resolver`). `ONCA_RESOLUTION_MODE=remote` routes here through the
    tenant's local encounter cache + a signed call to the vendor; unset/`registry`
    (the default) is the exact bulk-map lookup this function has always done —
    unchanged, so every existing SaaS/vendor caller sees no behavior change.
    """
    root = "".join(c for c in str(cnpj or "") if c.isdigit())[:8]
    if len(root) != 8:
        return None
    from src.synth import resolver

    if resolver.mode() == resolver.REMOTE:
        result = resolver.resolve_known_id(cnpj_root=root)
        # the /resolve contract carries the survivor; prefer it over a merged twin (#377)
        return (result.get("canonical_id") or result["entity_id"]) if result else None

    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        return None
    try:
        from src.synth import entity_registry

        eid = entity_registry.load_cnpj_root_map().get(root)
        # #377: the CNPJ usually sits on the discovered twin, not the curated survivor
        return entity_registry.load_canonical_map().get(eid, eid) if eid else None
    except Exception as exc:  # pragma: no cover - graceful fallback
        print(f"Warning: cnpj root map unavailable: {exc}")
        return None


def _trust_map() -> dict[str, bool]:
    """{entity_id: trusted-for-free-text-bare-token}. Registry entities are trusted
    iff curated or news_safe; the built-in seed (returned empty here) defaults to
    trusted in resolve_entities since it is all curated."""
    if os.environ.get("ONCA_ENTITIES_TABLE"):
        try:
            from src.synth import entity_registry

            return entity_registry.load_trust_map()
        except Exception as exc:  # pragma: no cover - graceful fallback
            print(f"Warning: entities trust map unavailable: {exc}")
    return {}


def _vehicle_ids() -> frozenset[str]:
    """FII/FIAGRO fund entities from the registry (#416); empty without a registry (the
    built-in seed holds no funds)."""
    if os.environ.get("ONCA_ENTITIES_TABLE"):
        try:
            from src.synth import entity_registry

            return entity_registry.load_vehicle_ids()
        except Exception as exc:  # pragma: no cover - graceful fallback
            print(f"Warning: fund vehicle map unavailable: {exc}")
    return frozenset()


# #430: sources whose records are one issuer's own filing, keyed by that issuer's CNPJ in `cnpj`.
_ISSUER_FILING_SOURCES: frozenset[str] = frozenset({"CVM-FATORELEVANTE"})


def _cnpj_roots_by_entity() -> dict[str, frozenset[str]]:
    """{surviving entity id: its uncontested CNPJ roots} (#430); empty without a registry."""
    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        return {}
    try:
        from src.synth import entity_registry

        roots = entity_registry.load_cnpj_root_map()
        canon = entity_registry.load_canonical_map()
    except Exception as exc:  # pragma: no cover - graceful fallback
        print(f"Warning: cnpj root map unavailable: {exc}")
        return {}
    key = (id(roots), len(roots), id(canon))
    if _ROOTS_BY_ENTITY[0] != key:
        out: dict[str, set[str]] = {}
        for root, eid in roots.items():
            out.setdefault(canon.get(eid, eid), set()).add(root)
        _ROOTS_BY_ENTITY[:] = [key, {e: frozenset(r) for e, r in out.items()}]
    return _ROOTS_BY_ENTITY[1]


_ROOTS_BY_ENTITY: list[Any] = [None, {}]


def _group_parents(entity_id: str) -> list[str]:
    """The registry parents above an entity, nearest first (ADR 017); empty without a registry."""
    if not os.environ.get("ONCA_ENTITIES_TABLE"):
        return []
    try:
        from src.synth import entity_registry

        up = {c: p for p, kids in entity_registry.load_subentities().items() for c, _ in kids}
    except Exception as exc:  # pragma: no cover - graceful fallback
        print(f"Warning: corporate group map unavailable: {exc}")
        return []
    out: list[str] = []
    cur = entity_id
    while len(out) < 4:
        cur = up.get(cur) or up.get(next(iter(canonical_ids([cur])), cur))
        if not cur or cur in out or cur == entity_id:
            break
        out.append(cur)
    return out


def _filing_issuer(item: dict[str, Any]) -> tuple[str | None, str | None]:
    """(entity that holds the filer's CNPJ, the filer's CNPJ root) for an issuer's own filing.

    #430: a CVM material fact names its issuer and carries the issuer's CNPJ. A legal name holding
    a sector word ("... Seguros S.A.") matched an unrelated brand that uses the word; the CNPJ says
    who filed. (None, None) for every other kind of record."""
    if str(item.get("source") or "").upper() not in _ISSUER_FILING_SOURCES:
        return None, None
    root = "".join(c for c in str(item.get("cnpj") or "") if c.isdigit())[:8]
    if len(root) != 8:
        return None, None
    return resolve_by_cnpj(root), root


def _attribution_role_map() -> dict[str, str]:
    """{entity_id: attribution_role} — the registry when configured, else the
    curated seed (so operator/data_provider/regulator entities are subject-bound
    even before a backfill and in tests). See entity_registry.ATTRIBUTION_ROLE."""
    from src.synth import entity_registry
    if os.environ.get("ONCA_ENTITIES_TABLE"):
        try:
            roles = entity_registry.load_attribution_roles()
            if roles:
                return roles
        except Exception as exc:  # pragma: no cover - graceful fallback
            print(f"Warning: attribution-role map unavailable, using seed: {exc}")
    return dict(entity_registry.ATTRIBUTION_ROLE)


# Roles whose entities are habitually the actor/venue/source of OTHER companies'
# news — attribute a narrative to them only when they are its subject (issue #33).
_OBSERVER_ROLES: frozenset[str] = frozenset({"operator", "data_provider", "regulator"})

# Investment banks are constantly named in OTHERS' news as the analyst/underwriter/
# advisor, not the subject (issue #38): "segundo o JP Morgan", "IPO coordenado pela
# X", "escolheu a X para liderar", "assessorada pela X", "conforme ... pelo X". This
# cue matches immediately BEFORE the entity mention (mirrors _SOURCE_CUE's `\s+$`).
_ADVISOR_CUE = re.compile(
    r"(?:ESCOLH\w*|CONTRAT\w*|SELECION\w*|MANDAT\w*|ASSESSOR\w*|RECOMEND\w*|"
    r"COORDENAD\w*|LIDERAD\w*|CONFORME|SEGUNDO|DE ACORDO COM|PEL[AO])"
    r"(?:\s+(?:A|O|AS|OS|PEL[AO]|D[AEO]S?))*\s+$"
)

# Action-on-another-party verb stems (uppercase blob, accents retained). When an
# observer-role entity is immediately followed by one of these, it is the ACTOR of
# the event, not its subject ("B3 EXCLUI Braskema...", "CVM MULTA a corretora").
# Deliberately conservative — genuine self-news verbs (LANÇA/ANUNCIA/REGISTRA) are
# excluded so an operator's own story survives.
_ACTOR_VERB = re.compile(
    r"\s+(?:EXCLU|RETIR|REMOV|SUSPEND|REBAIX|NOTIFIC|PROCESS|ACION|SANCION|MULT|"
    r"INVESTIG|DESENQUADR|INTIM|AUTU|FISCALIZ|PENALIZ|DELIST|EXPULS|ADVERT|PUNE|"
    r"PUNI|BARR|APLICA MULTA|VETA|VET[AO])\w*"
)


def _entity_actor_only(aliases: list[str], blob: str) -> bool:
    """True iff every whole-word mention of the entity is immediately FOLLOWED by
    an action-on-another-party verb (so it is the actor, not the story's subject)."""
    matched = False
    for alias in aliases:
        token = str(alias).upper().strip()
        if not token or token.startswith("TICKER:"):
            continue
        anchored = re.compile(rf"(?<!{_WORD}){re.escape(token)}(?!{_WORD})")
        for m in anchored.finditer(blob):
            matched = True
            if not _ACTOR_VERB.match(blob[m.end():]):
                return False  # a subject-position mention exists → keep the entity
    return matched


# #276: a short letters+digit alias (B3, C6) is also how products are named — "BYD testa o
# Denza B3" clustered into B3 the exchange. In free text such a mention counts only after a
# function word / punctuation / start ("A B3", "na B3", "ações da B3", "Ibovespa e B3"), never
# right after another content word ("Denza B3"), which is a model code.
_MODEL_CODE_ALIAS = re.compile(r"^[A-Z]{1,2}\d{1,2}$")
_ENTITY_LEAD_WORDS = frozenset({
    "A", "À", "AS", "O", "OS", "NA", "NO", "NAS", "NOS", "DA", "DO", "DAS", "DOS", "PELA", "PELO",
    "COM", "PARA", "E", "OU", "EM", "SOBRE", "ENTRE", "QUE", "COMO", "ATÉ", "APÓS", "VIA", "DE",
    "BOLSA", "AÇÕES", "ACOES", "PAPÉIS", "PAPEIS", "LISTADA", "LISTADAS", "LISTAGEM", "IPO", "ÍNDICE",
    "INDICE", "IBOVESPA", "MERCADO", "PREGÃO", "PREGAO", "CEO", "PRESIDENTE", "DIRETOR", "DIRETORA",
    "BANCO", "SEGUNDO", "CONFORME", "JUNTO", "INFORMOU", "DIZ", "AFIRMA",
})


def _model_code_only(aliases: list[str], blob: str) -> bool:
    """True iff the entity matched only through a short letters+digit alias and EVERY mention
    of it follows a content word (a product/model code, "DENZA B3")."""
    codes = [a.upper().strip() for a in aliases if _MODEL_CODE_ALIAS.match(a.upper().strip())]
    if not codes:
        return False
    others = [a for a in aliases if a.upper().strip() not in codes and not a.upper().startswith("TICKER:")]
    if any(_word_match(a.upper().strip(), blob) for a in others):
        return False  # a distinctive alias (B3SA3, BRASIL BOLSA BALCAO) also names it
    seen = False
    for code in codes:
        for m in _word_re(code).finditer(blob):
            seen = True
            before = re.findall(rf"{_WORD}+|[^\s]", blob[:m.start()][-40:])
            prev = before[-1] if before else ""
            if not prev or not re.match(_WORD, prev) or prev in _ENTITY_LEAD_WORDS:
                return False  # start / punctuation / function word → the entity itself
    return seen


def _ambiguous_tokens() -> frozenset[str]:
    """Bare tokens that are common words (resolve only in structured sources).

    Registry-backed (per-entity ``ambiguous`` flag) when the table is configured,
    else the built-in AMBIGUOUS_TOKENS seed. Data, not code — API-editable."""
    if os.environ.get("ONCA_ENTITIES_TABLE"):
        try:
            from src.synth import entity_registry

            toks = entity_registry.load_ambiguous_tokens()
            if toks:
                return frozenset(toks)
        except Exception as exc:  # pragma: no cover - graceful fallback
            print(f"Warning: ambiguous-token map unavailable, using built-in: {exc}")
    return AMBIGUOUS_TOKENS


def signal_blob(item: dict[str, Any]) -> str:
    parts = [
        str(item.get(k) or "")
        for k in (
            "subject",
            "doc_type",
            "title",
            "institution",
            "name",
            "company",
            "issuer",
            "leader",
            "admin",
            "manager",
            "fund_name",
            "modality",
            "security",
            "ticker",
            "segment",
            "entity_type",
        )
    ]
    ticker = item.get("ticker")
    if ticker:
        parts.append(f"TICKER:{str(ticker).upper()}")
    return " ".join(parts).upper()


def known_parents(item: dict[str, Any]) -> list[str]:
    """Known-competitor entities behind an entrant, from its QSA controllers.

    Links a quietly-registered fintech to its parent when a controller/sócio is
    a known player — e.g. a new SCD controlled by "NU HOLDINGS" → ``nubank``.
    Excludes a match that is really the entrant's own name (avoids self-links).
    """
    controllers = item.get("controllers") or item.get("controller") or []
    if isinstance(controllers, str):
        controllers = [controllers]
    ctrl = " " + " ".join(str(c) for c in controllers).upper() + " "
    if not ctrl.strip():
        return []
    own_name = str(item.get("name") or "").upper()
    parents: list[str] = []
    for entity_id, aliases in _alias_map().items():
        for alias in aliases:
            token = alias.upper()
            if token.startswith("TICKER:"):
                continue
            if token in ctrl and token not in own_name:
                parents.append(entity_id)
                break
    return parents


# Acquiring stems (uppercase, accent-folded not needed — matched as substrings on
# the already-uppercased blob). Distinctive to merchant acquiring, so they gate the
# ambiguous "Rede" (=network) without catching card *issuing* ("cartão").
_ACQ_TERMS = ("ADQUIR", "MAQUININHA", "CREDENCIAD", "MDR", "TPV")

# Bank-owned acquiring subsidiaries. A parent-bank signal that is specifically about
# its acquiring arm also surfaces under the subsidiary, so the Adquirência module
# captures the parent's acquiring-segment activity (the only channel for Rede, which
# is delisted, internal to Itaú, and can't resolve on its own). Attach only when the
# parent is present AND a distinctive subsidiary name appears; for an ambiguous name
# ("Rede" = network) also require an acquiring term, so "rede de agências" (branch
# network) never false-matches. This is resolution *logic* (like known_parents), kept
# in code; the parent/child identities live in the registry.
ACQUIRING_SUBSIDIARIES: dict[str, dict[str, tuple[str, ...]]] = {
    "cielo": {"parents": ("bradesco", "bb"), "names": ("CIELO",), "ambiguous_names": ()},
    "getnet": {"parents": ("santander",), "names": ("GETNET",), "ambiguous_names": ()},
    "rede": {"parents": ("itau",), "names": ("REDECARD",), "ambiguous_names": ("REDE",)},
}


def _word_present(token: str, blob: str) -> bool:
    return re.search(r"(?<![0-9A-ZÀ-Ÿ])" + re.escape(token) + r"(?![0-9A-ZÀ-Ÿ])", blob) is not None


def acquiring_cross_refs(item: dict[str, Any], found: list[str]) -> list[str]:
    """Bank-owned acquiring subsidiaries to attach when a parent's signal is about
    its acquiring arm. Returns subsidiaries not already in ``found``."""
    blob = " " + signal_blob(item) + " "
    has_term = any(t in blob for t in _ACQ_TERMS)
    out: list[str] = []
    for sub, cfg in ACQUIRING_SUBSIDIARIES.items():
        if sub in found or not any(p in found for p in cfg["parents"]):
            continue
        hit = any(_word_present(n, blob) for n in cfg["names"])
        if not hit and has_term:
            hit = any(_word_present(n, blob) for n in cfg.get("ambiguous_names", ()))
        if hit:
            out.append(sub)
    return out


# Line-of-business cues (issue #47): free-text news about a conglomerate's LOWER-tier
# line ("Itaú lança novo consórcio", "FIAGRO da Bradesco") resolves only to the tier-1
# parent. When a resolved parent has exactly ONE sub-entity in the cued industry, attach
# it so the story ALSO surfaces under that lower-industry line (ADR 017). Ambiguous cues
# (a bank with many FIAGRO funds + a generic "FIAGRO" mention) attach nothing.
_LOB_CUES: dict[str, "re.Pattern[str]"] = {
    "consorcio": re.compile(r"CONS[ÓO]RCIO"),
    "agri-funds": re.compile(r"FIAGRO|FUNDOS? DO AGRO"),
    "real-estate-funds": re.compile(r"(?<![0-9A-ZÀ-Ÿ])FIIS?(?![0-9A-ZÀ-Ÿ])|FUNDOS? IMOBILI[ÁA]RIO"),
}


_FUND_FILING_IDS = ("cvm-oferta:", "cvm-inf:", "cvm:fund:", "cvm:fiagro:")


def _subentity_map() -> dict[str, list[tuple[str, frozenset[str]]]]:
    """{parent_id: [(child_id, industries)]} — the registry when configured, else {}
    (the built-in seed carries no sub-entities)."""
    from src.synth import entity_registry
    if os.environ.get("ONCA_ENTITIES_TABLE"):
        try:
            return entity_registry.load_subentities()
        except Exception as exc:  # pragma: no cover - graceful fallback
            print(f"Warning: sub-entity map unavailable: {exc}")
    return {}


def line_of_business_cross_refs(item: dict[str, Any], found: list[str]) -> list[str]:
    """Sub-entities to attach when a resolved parent's news is about a specific lower-tier
    line. Attaches only an UNAMBIGUOUS line (exactly one child in the cued industry)."""
    submap = _subentity_map()
    # #428: a fund filing is about the fund. "MEZZUS RECEBÍVEIS DE CONSÓRCIO", administered by
    # Itaú, says nothing about Itaú Consórcio.
    if not submap or str(item.get("id") or "").startswith(_FUND_FILING_IDS):
        return []
    blob = " " + signal_blob(item) + " "
    out: list[str] = []
    for parent in list(found):
        kids = submap.get(parent)
        if not kids:
            continue
        for industry, cue in _LOB_CUES.items():
            if not cue.search(blob):
                continue
            in_industry = [c for c, inds in kids if industry in inds]
            if len(in_industry) == 1:
                child = in_industry[0]
                if child not in found and child not in out:
                    out.append(child)
    return out


# Bare single-token aliases that are also common words / surnames / too-short —
# they collide with unrelated free text ("Stone" vs "Rolling Stone", "caixa" =
# cashbox, "nu" = nude in pt, "nomad"/"neon" everyday words). Each of these
# entities ALSO has a distinctive multi-token or ticker alias, so gating the bare
# token barely costs recall. (Nomad's only alias is the bare word — it is the one
# entity that loses free-text recall; add a distinctive alias if that matters.)
AMBIGUOUS_TOKENS: frozenset[str] = frozenset(
    # PREVI/VALIA (verb forms of prever/valer), CERC (short), TRUE (English) are common
    # words — untrustworthy as a bare token in free-text (NEWS/DOU) without more context.
    {"STONE", "NEON", "NOMAD", "NU", "BB", "CAIXA", "XP", "PREVI", "VALIA", "CERC", "TRUE"}
)

# Sources whose entity mentions are FREE TEXT (headlines), where a bare ambiguous
# token is untrustworthy. Keyed on `source` because DOU carries kind="regulatory"
# like BCB, yet its body is prose. Everything else is treated as a structured
# identity source (the field itself asserts "this is a company").
_FREE_TEXT_SOURCES: frozenset[str] = frozenset({"NEWS", "DOU"})

# Word chars for boundary tests: letters (incl. pt accents), digits, underscore.
_WORD = r"[0-9A-Za-zÁÉÍÓÚÂÊÔÃÕÇÀÜáéíóúâêôãõçàü_]"
_TOK = re.compile(_WORD + r"+")

# Prefilter index for resolve_entities: {entity_id: (token_set, has_ticker_alias)}.
# A word/phrase alias can only match a blob if all its tokens appear in the blob
# (whole-word/boundary match in _word_match), so an entity sharing NO token with
# the blob cannot match — we skip _match_kinds for it. Entities with a TICKER:
# alias are never skipped (the nospace ticker path can match without a clean
# token). This turns resolve_entities from O(all entities) into O(candidates),
# which matters as discovery keeps growing the registry. Exact (superset filter),
# guarded by ONCA_RESOLVE_PREFILTER.
_ENT_TOK_CACHE: dict[str, tuple[frozenset[str], bool]] = {}
_ENT_TOK_SRC: int | None = None


def _entity_token_index() -> dict[str, tuple[frozenset[str], bool]]:
    """Cached per-entity token sets, rebuilt when the alias map object changes."""
    global _ENT_TOK_SRC, _ENT_TOK_CACHE
    amap = _alias_map()
    if _ENT_TOK_SRC != id(amap):
        cache: dict[str, tuple[frozenset[str], bool]] = {}
        for eid, aliases in amap.items():
            toks: set[str] = set()
            has_ticker = False
            for a in aliases:
                au = str(a).upper()
                if au.startswith("TICKER:"):
                    has_ticker = True
                    toks.update(_TOK.findall(au.split(":", 1)[1]))
                else:
                    toks.update(_TOK.findall(au))
            cache[eid] = (frozenset(toks), has_ticker)
        _ENT_TOK_CACHE = cache
        _ENT_TOK_SRC = id(amap)
    return _ENT_TOK_CACHE


@_lru_cache(maxsize=65536)
def _word_re(token: str) -> "re.Pattern[str]":
    """Compiled boundary-anchored matcher for one alias token.

    #150 — the pattern used to be built and handed to ``re.search`` on every call, leaning on
    the ``re`` module's internal cache. That cache holds 512 entries; the registry now has
    11,289 entities carrying tens of thousands of distinct aliases, so it thrashed completely
    and **every alias recompiled its pattern on every resolve**. Profiling one
    ``resolve_entities`` call: 7,795 ``re._compile`` calls of which 5,791 were real
    compilations, 2.536s of 2.854s total — 89% of the work was the regex compiler.

    Compiled patterns are pure functions of the token, so caching them changes no behaviour.
    """
    return re.compile(rf"(?<!{_WORD}){re.escape(token)}(?!{_WORD})")


def _word_match(token: str, blob: str) -> bool:
    """Whole-word (boundary-anchored) match of an uppercase token/phrase — so
    STONE does not match STONEX/LIMESTONE, and ação does not match celebração."""
    return _word_re(token).search(blob) is not None


def _match_kinds(
    aliases: list[str],
    blob: str,
    blob_nospace: str,
    trusted: bool = True,
    ambiguous_tokens: frozenset[str] | set[str] = AMBIGUOUS_TOKENS,
) -> set[str]:
    """Classify how an entity's aliases hit the blob:
    'strong'  — the item's own ticker field (TICKER:XXX) is present (authoritative);
    'distinct'— a distinctive alias (multi-token, or a curated non-common token);
    'ambiguous'— a bare token that needs structured context.

    ``trusted`` is False for entities no human has vouched for (auto-created, not
    yet news_safe): their bare single-token brand is treated as ambiguous, so a
    new common-word-brand fintech can't false-match in free text before review.
    ``ambiguous_tokens`` is the set of common-word bare tokens; registry-backed
    (per-entity ``ambiguous`` flag) when configured, else the built-in seed.
    """
    kinds: set[str] = set()
    for alias in aliases:
        token = alias.upper().strip()
        if not token:
            continue
        if token.startswith("TICKER:"):
            sym = token.split(":", 1)[1]
            if token.replace(" ", "") in blob_nospace:
                kinds.add("strong")  # from item.ticker — unambiguous
            elif _word_match(sym, blob):
                kinds.add("ambiguous" if sym in ambiguous_tokens else "distinct")
            continue
        if _word_match(token, blob):
            if " " in token:
                kinds.add("distinct")  # multi-token names are always distinctive
            elif trusted and token not in ambiguous_tokens:
                kinds.add("distinct")
            else:
                kinds.add("ambiguous")
    return kinds


# Cited-source constructions (pt-BR): when an entity is named only as the SOURCE
# of a figure — "segundo a Serasa", "dados da Economatica", "levantamento da X" —
# it is not the subject of the story. Data-vendor/bureau names (Serasa, Boa Vista,
# Economatica, Quod) are constantly cited this way in market/credit news, so a raw
# match mis-frames them as the subject. The cue is matched immediately BEFORE the
# entity mention; if every mention is source-cued, the entity is dropped.
_SOURCE_CUE = re.compile(
    r"(?:SEGUNDO|CONFORME|DE ACORDO COM|DADOS|LEVANTAMENTO|PESQUISA|ESTUDO|"
    r"MONITOR|BOLETIM|PAINEL|[IÍ]NDICE|RELAT[OÓ]RIO|C[AÁ]LCULO|N[UÚ]MEROS)"
    # Optional reporting verb between the cue and the source name — the common
    # "conforme APONTA a Serasa" / "segundo MOSTROU a X" form. Stems cover the
    # conjugations (aponta/apontou/apontam, indica/indicou, …).
    r"(?:\s+(?:APONT|APUR|INDIC|MOSTR|REVEL|ESTIM|CALCUL|INFORM|DIVULG|REGISTR|"
    r"PROJET|CONSTAT|SINALIZ|AFER|DETECT|IDENTIFIC)\w*)?"
    r"(?:\s+D[AEO]S?| COM| POR| SOBRE)?"
    r"(?:\s+(?:A|O|AS|OS))?"
    r"\s+$"
)


def _source_attribution_only(token: str, blob: str) -> bool:
    """True iff every whole-word occurrence of ``token`` in ``blob`` is immediately
    preceded by a cited-source cue (so the entity is the source, not the subject)."""
    anchored = re.compile(rf"(?<!{_WORD}){re.escape(token)}(?!{_WORD})")
    any_occ = False
    for m in anchored.finditer(blob):
        any_occ = True
        before = blob[: m.start()]
        if not _SOURCE_CUE.search(before) or _DATA_IS_NEWS.search(before):
            return False  # a subject-position mention exists → keep the entity
    return any_occ


def _entity_source_only(aliases: list[str], blob: str) -> bool:
    """True iff the entity matches the blob only in cited-source position."""
    matched = False
    for alias in aliases:
        token = alias.upper().strip()
        if not token or token.startswith("TICKER:"):
            continue
        if _word_match(token, blob):
            matched = True
            if not _source_attribution_only(token, blob):
                return False
    return matched


# #431: the same source position after the statement: "…, diz Cielo", "…, aponta a Serasa",
# "…, diz economista da G5 Partners". The inverted verb after a comma is what makes it a citation;
# "Cielo diz que…" has the company in front and stays its subject. A chief executive or director
# speaks FOR the company ("diz CEO do Bradesco"), so that form is not listed.
_SAID = (
    r"(?:DIZ|DIZEM|DISSE|AFIRMA|APONTA|MOSTRA|INFORMA|REVELA|REPORTA|PREV[EÊ]|AVALIA|ESTIMA|PROJETA|"
    r"CALCULA|INDICA|ALERTA|V[EÊ]|DESTACA)M?"
)
_TAIL_SOURCE_CUE = re.compile(
    rf"(?:[,;:]\s+{_SAID}|\b(?:SEGUNDO|CONFORME|DE ACORDO COM))"
    r"(?:\s+(?:A|O|AS|OS|UM|UMA|NOVO|NOVA))?"
    r"(?:\s+(?:REPORTAGEM|ESTUDO|PESQUISA|LEVANTAMENTO|RELAT[OÓ]RIO|DADOS|FONTES|AG[EÊ]NCIA|"
    r"(?:ECONOMISTA|ANALISTA|ESTRATEGISTA|GESTOR|GESTORA)S?(?:-CHEFE)?)(?:\s+D[AEO]S?| [AÀ])?)?"
    r"\s+$"
)
# "Pesquisa do Mercado Pago aponta…": the study is the company's, the finding is not about it.
_STUDY_CUE = re.compile(r"\b(?:ESTUDO|PESQUISA|LEVANTAMENTO|RELAT[OÓ]RIO|[IÍ]NDICE)\s+D[AEO]S?\s+$")
# "incidente envolvendo dados da Neon", "inflou números do Banco Master": the data is the news,
# so "dados da X" is not a citation there.
_DATA_IS_NEWS = re.compile(
    r"\b(?:VAZ(?:A|O)\w*|EXP(?:OST|OSI|[OÕ]E)\w*|INCIDENTE|INVA[DS]\w*|HACKE\w*|ROUB\w*|INFL(?:A|OU)\w*|ENVOLVENDO)\b"
    r"(?:(?!\b(?:SEGUNDO|CONFORME|MOSTRA\w*|APONTA\w*)\b)[^,;:])*\b(?:DADOS|N[UÚ]MEROS)\s+D[AEO]S?\s+$"
)
# "… — Bloomberg News", "… | Cripto Zion na Binance Square": the outlet's signature.
_TAIL_OUTLET = re.compile(r"\s+(?:NEWS|L[IÍ]NEA|SQUARE|RESEARCH)\b[\s.…]*$")


def _texts(item: dict[str, Any]) -> list[str]:
    """The item's distinct headlines, upper-cased (``signal_blob`` runs them together)."""
    return list(dict.fromkeys(
        t for t in (str(item.get(k) or "").upper().strip() for k in ("title", "subject")) if t
    ))


def _mentions_of(aliases: list[str], text: str) -> list[tuple[int, int]]:
    """Spans of the longest alias at each place the entity is named in ``text``."""
    spans: list[tuple[int, int]] = []
    for token in sorted({a.upper().strip() for a in aliases}, key=len, reverse=True):
        if not token or token.startswith("TICKER:"):
            continue
        for m in _word_re(token).finditer(text):
            if not any(a <= m.start() < b for a, b in spans):
                spans.append((m.start(), m.end()))
    return spans


def _tail_source_only(aliases: list[str], texts: list[str]) -> bool:
    """True iff every mention of the entity is the source cited after the statement."""
    seen = False
    for text in texts:
        for start, end in _mentions_of(aliases, text):
            seen = True
            before = text[:start]
            if not (_STUDY_CUE.search(before) or _TAIL_SOURCE_CUE.search(before) or _TAIL_OUTLET.match(text[end:])):
                return False
    return seen


# #431: names that a company shares with something else. One flag could only say "always" (Cielo:
# a crypto wallet tracker became the acquirer) or "never" (Neon: a leak at the bank had no company).
# In the press such a name counts when the words around it agree:
#   * the word just before is not part of another name ("Sean Stone", "Gemini 4 Neon"),
#   * nothing says it is the other thing (``other``), and
#   * the headline carries a second clue (``_BRAND_CLUE``, or the brand's own ``clue``).
_BRAND_CLUE = re.compile(
    r"\b(?:PIX|BANCOS?|BANC[AÁ]RI[AO]S?|BANCO CENTRAL|BC|FINTECHS?|CONTAS?|CART[AÃ]O|CART[OÕ]ES|CR[EÉ]DITO|"
    r"MAQUININHAS?|ADQUIRENTES?|ADQUIR[EÊ]NCIA|PAGAMENTOS?|EMPR[EÉ]STIMOS?|CONSIGNADO|CORRETORAS?|SEGUROS?|"
    r"SEGURADORAS?|CVM|SUSEP|PREVIC|LUCRO|PREJU[IÍ]ZO|DEB[EÊ]NTURES?|BANQUEIROS?|BALAN[CÇ]OS?|XP INC|VAREJ\w+|RECEB[IÍ]VE\w+|TRANSA[CÇ][AÃOÕ]\w+|CASHBACK|APORTE|VALUATION|TRIMESTRE|TRI|SEMESTRE|"
    r"S[EÉ]RIE [A-H]|CLIENTES?|LOJISTAS?|MICROEMPRESAS?|CNPJ|BRASIL|S[AÃ]O PAULO|RIO DE JANEIRO|B3|FUNDOS?|"
    r"NUBANK|ITA[UÚ]|BRADESCO|SANTANDER|BTG|PAGBANK|PAGSEGURO|SAFRA|MERCADO PAGO)\b|R\$"
)
_BRAND_LEAD = _ENTITY_LEAD_WORDS | frozenset({
    "FINTECH", "DIGITAL", "ADQUIRENTE", "CORRETORA", "SEGURADORA", "INSURTECH", "GRUPO", "CONTA", "CARTÃO",
    "CARTAO", "CLIENTES", "CLIENTE", "NEM", "SE", "MAS", "ENQUANTO", "CONTRA", "SEM", "AO", "AOS", "ÀS",
})
# What a house says about ANOTHER company: "XP vê recuperação lenta no BB".
_HOUSE_VIEW = (
    r"(?:V[EÊ]|ELEVA|CORTA|REBAIXA|MANT[EÉ]M|RECOMENDA|PREFERE|CALCULA|AVALIA|PROJETA|ESTIMA|DIZ|INICIA|"
    r"REITERA|REDUZ|REVISA|ESPERA|PREV[EÊ]|APONTA|DESTACA|LISTA|INDICA|ALERTA|MELHORA|RETIRA|TROCA|INCLUI|"
    r"SOBE|AUMENTA|ATUALIZA|ACREDITA|TEM RECOMENDA)\w*"
)


@dataclass(frozen=True)
class _SharedBrand:
    name: str
    other: str = ""  # regex, tested on the whole headline
    after: str = ""  # regex, tested right after the name
    clue: str = ""   # regex that replaces _BRAND_CLUE


# #434: these four names are also other companies and plain words; tax or accounting must be in view.
_TAX_CLUE = (r"\b(?:TRIBUT\w+|FISCA(?:L|IS)|IMPOSTOS?|CONT[AÁ]B\w+|CONTADOR\w*|NOTAS? FISCA(?:L|IS)|NFS?-?E|ERP|"
             r"SOFTWARES?|IBS|CBS|SPLIT PAYMENT|SPED|TOTVS|THOMSON REUTERS|OMIE|CONTA ?AZUL)\b")

_SHARED_BRANDS: dict[str, _SharedBrand] = {
    "synchro": _SharedBrand("SYNCHRO", clue=_TAX_CLUE),
    "nibo": _SharedBrand("NIBO", clue=_TAX_CLUE),
    "iob": _SharedBrand("IOB", clue=_TAX_CLUE),
    "questor": _SharedBrand("QUESTOR", clue=_TAX_CLUE),
    "cielo": _SharedBrand("CIELO", other=r"\b(?:CRIPTO|TRADING|ODINBOT|ANDROID|PIXEL|WALLETS?)\b", after=r"\s+FINANCE\b"),
    "neon": _SharedBrand("NEON", other=r"\b(?:GEMINI|GOOGLE|ALPHABET|TOKENS|EVANGELION|HOLDINGS)\b"),
    "stone": _SharedBrand("STONE", after=r"\s+(?:UP|AGE|MINERALS|SOBER|ISLAND)\b"),
    "xp": _SharedBrand("XP", after=rf"\s+(?:MALLS?|LOG|CR[EÉ]DITO|{_HOUSE_VIEW})\b"),
    "nomad": _SharedBrand("NOMAD", other=r"\bDIGITAL NOMADS?\b", after=rf"\s+(?:ANALISA|{_HOUSE_VIEW})\b"),
    "genial": _SharedBrand("GENIAL", after=r"\s+(?:ANALISA|V[EÊ]|ELEVA|CORTA|REBAIXA|RECOMENDA|PROJETA)\b"),
    "previ": _SharedBrand("PREVI"),
    "pier_seguros": _SharedBrand("PIER"),
    "bmg": _SharedBrand("BMG", other=r"\b(?:M[UÚ]SICA|GRAVADORA|MUSIC)\b"),
    "bb": _SharedBrand("BB", after=r"[-\s]+(?:BI|SEGURIDADE|ASSET|INVESTIMENTOS|PREVID[EÊ]NCIA|CREAM|KING)\b"),
    "caixa": _SharedBrand(
        "CAIXA",
        other=r"\b(?:FLUXO|GERA[CÇ][AÃ]O|POSI[CÇ][AÃ]O|RESERVAS?|QUEIMA|SALDO|LIVRO|REFOR[CÇ]\w+|EM) (?:DE |O |DO |NO )?CAIXA\b",
        after=r"\s+(?:SEGURIDADE|ASSET|POR A[CÇ][AÃ]O|LIVRE|L[IÍ]QUIDO|ELETR[OÔ]NICO|E EQUIVALENTES?|DOIS|2|D[AEO]S?)\b",
    ),
    # Its own product, not the newsroom every outlet quotes.
    "bloomberg": _SharedBrand(
        "BLOOMBERG", after=r"\s+(?:NEWS|L[IÍ]NEA|PHILANTHROPIES|OPINION|DIZ)\b",
        clue=r"\bTERMINAL\b|\bBLOOMBERG (?:INTELLIGENCE )?(?:ADICIONA|LAN[CÇ]A|COMPRA|ADQUIRE|ANUNCIA|INTEGRA|"
             r"AMPLIA|FECHA|CONTRATA|NOMEIA|DEMITE|VENDE|EXPANDE)\b",
    ),
}


def _shared_brand_named(brand: _SharedBrand, item: dict[str, Any]) -> bool:
    """True iff a press headline uses the shared name for this company."""
    clue = re.compile(brand.clue) if brand.clue else _BRAND_CLUE
    for key in ("title", "subject"):
        raw = str(item.get(key) or "")
        text = raw.upper()
        # Upper-casing can change the length of a few foreign letters; then case cannot be checked.
        same = len(raw) == len(text)
        if brand.other and re.search(brand.other, text):
            continue
        for m in _word_re(brand.name).finditer(text):
            if same and raw[m.start():m.end()].islower():
                continue  # "melhora de caixa": the common word
            if brand.after and re.match(brand.after, text[m.end():]):
                continue
            prev = re.findall(rf"{_WORD}+|[^\s]", text[:m.start()][-40:])[-1:]
            if prev and re.match(_WORD, prev[0]) and prev[0] not in _BRAND_LEAD:
                continue
            if prev and prev[0] == "-" and text[:m.start()].endswith("-"):
                continue  # "Neo-Neon"
            if brand.clue or re.match(r"\s+INC\b", text[m.end():]):
                around = text
            else:
                around = text[:m.start()] + " " + text[m.end():]
            if clue.search(around):
                return True
    return False


def _entity_advisor_only(aliases: list[str], blob: str) -> bool:
    """True iff every mention of the entity sits in an advisor/analyst/underwriter
    construction (``_ADVISOR_CUE`` immediately before it) — i.e. the bank is the
    advisor, not the subject. Any subject-position mention → False (keep it)."""
    matched = False
    for alias in aliases:
        token = alias.upper().strip()
        if not token or token.startswith("TICKER:"):
            continue
        starts = [
            m.start()
            for m in re.finditer(rf"(?<!{_WORD}){re.escape(token)}(?!{_WORD})", blob)
        ]
        if not starts:
            continue
        matched = True
        if not all(_ADVISOR_CUE.search(blob[:s]) for s in starts):
            return False  # a subject-position mention exists → keep the entity
    return matched


def resolve_entities(item: dict[str, Any]) -> list[str]:
    """Return canonical entity ids matched in an item (may be multiple).

    Identity is established by anchored, context-gated matches (not raw
    substrings): a strong identifier (ticker) or a distinctive alias resolves
    anywhere; a bare *ambiguous* common-word token resolves only in a structured
    identity source — never from a free-text headline (so "Rolling Stone" music
    news does not cluster into Stone the acquirer). A free-text match that is only
    a cited data source ("segundo a Serasa") is likewise dropped. Also links
    QSA-controller parents so a new fintech clusters into a known player's narrative.

    ADR 016 addendum (2026-09-22) Decision 4 step 3: this does NOT seam onto the
    Sovereign-plane resolver — it scans the FULL curated alias corpus
    (`_alias_map()`) against free text, and `/resolve`'s response deliberately
    withholds the alias set, so there is nothing safe to cache and match against
    remotely. In remote mode this degrades to "no free-text entity attribution"
    rather than either crashing synth or silently shipping the alias corpus to
    resolve it locally — see `resolver.guard_free_text_resolution_unavailable`.
    """
    from src.synth import resolver

    # #430: a filing whose CNPJ belongs to a registry company is that company's (and its group
    # parent's), before (and instead of) any name matching. Works in remote mode too: a CNPJ is a known id.
    filer, filer_root = _filing_issuer(item)
    if filer:
        # a subsidiary's own filing also counts for the group it belongs to
        return canonical_ids([filer, *_group_parents(filer)])
    filer_roots = _cnpj_roots_by_entity() if filer_root else {}

    if resolver.guard_free_text_resolution_unavailable():
        print(
            "Warning: free-text entity resolution (resolve_entities) has no "
            "Sovereign-plane equivalent under the current /resolve contract "
            "(it withholds the alias set by design) — narratives will resolve "
            "only entities found by a known id (CNPJ/ticker/name) elsewhere in "
            "the item. See ADR 016 addendum, Decision 4 step 3."
        )
    if resolver.mode() == resolver.REMOTE:
        return []

    blob = f" {signal_blob(item)} "
    blob_nospace = blob.replace(" ", "")
    free_text = str(item.get("source") or "").upper() in _FREE_TEXT_SOURCES
    news = str(item.get("source") or "").upper() == "NEWS"
    texts = _texts(item) if free_text else []
    # #274: a normative act's subject is prose too ("leilões de Swap Cambial Tradicional"), even
    # though its source tag ("BCB", "CVM") is shared with structured datasets (IF.data, funds).
    # Treated as structured, it let UNVETTED discovery entities' bare words — SWAP, PRAZO and
    # Bravo's alias TRADICIONAL — claim BCB communiqués as their alert cards. Curated entities
    # keep resolving by their bare name in acts ("Nomad autorizada").
    reg_act = item.get("kind") == "regulatory" or item.get("_lens") == "regulatory"
    trust = _trust_map()
    ambig = _ambiguous_tokens()
    roles = _attribution_role_map()
    # O(candidates) prefilter: skip entities that share no token with the blob
    # (they cannot word-match any alias). Ticker-alias entities are never skipped.
    prefilter = os.environ.get("ONCA_RESOLVE_PREFILTER", "true").lower() in ("1", "true", "yes")
    blob_words = frozenset(_TOK.findall(blob)) if prefilter else frozenset()
    tok_index = _entity_token_index() if prefilter else {}
    vehicles = _vehicle_ids()
    # #416: a CVM offer names its issuer by CNPJ. That is exact evidence, so it binds first, and
    # no OTHER fund may claim the offer by name.
    issuer = resolve_by_cnpj(item.get("issuer_cnpj")) if item.get("issuer_cnpj") else None
    found: list[str] = [issuer] if issuer else []
    for entity_id, aliases in _alias_map().items():
        if prefilter:
            toks, has_ticker = tok_index.get(entity_id, (frozenset(), True))
            if not has_ticker and toks.isdisjoint(blob_words):
                continue
        # Default trusted=True: the built-in seed is all curated, and a registry
        # entity absent from the trust map shouldn't be silently muted.
        trusted = trust.get(entity_id, True)
        kinds = _match_kinds(
            aliases, blob, blob_nospace,
            trusted=trusted, ambiguous_tokens=ambig,
        )
        if not kinds:
            continue
        # #430: the filer's CNPJ is unknown, so its name may match, but never a company that is
        # registered under a different CNPJ.
        if filer_root:
            own = filer_roots.get(canonical_ids([entity_id])[0]) if filer_roots else None
            if own and filer_root not in own:
                continue
        # #431: a name shared with something else needs a second clue in the press. Only the bare
        # name is in question: "Neon Pagamentos", "StoneCo" or a ticker still say who it is.
        brand = _SHARED_BRANDS.get(entity_id) if news else None
        if brand and "strong" not in kinds:
            rest = [a for a in aliases if a.upper().strip() != brand.name]
            if "distinct" not in _match_kinds(rest, blob, blob_nospace, trusted=trusted, ambiguous_tokens=ambig):
                if not _shared_brand_named(brand, item):
                    continue
                kinds = {"distinct"}
        if entity_id in vehicles:
            # #416: discovery gave funds one loose word of their name as an alias (IMOBILIARIO,
            # PRIME, HIGH), and in a structured source that word claimed other funds' offers.
            # An unvetted fund needs its ticker or a multi-word name.
            if not trusted and kinds == {"ambiguous"}:
                continue
            # Nor may it claim another issuer's offer because it carries the name of the manager
            # both share (OPEA GESTORA DE RECURSOS), even when that issuer is not in the registry.
            if item.get("issuer_cnpj") and entity_id != issuer and "strong" not in kinds:
                continue
        resolve = ("strong" in kinds or "distinct" in kinds) or not (free_text or (reg_act and not trusted))
        if not resolve:
            continue  # ambiguous token in free text → dropped (precision over recall)
        # Source-attribution guard: a free-text distinct match that appears only as
        # a cited data source is not the story's subject. A strong ticker id (a
        # structured assertion) is exempt.
        if free_text and "strong" not in kinds and _entity_source_only(aliases, blob):
            continue
        if free_text and "strong" not in kinds and _tail_source_only(aliases, texts):
            continue  # #431: "…, aponta Serasa", "… — Bloomberg News"
        if free_text and "strong" not in kinds and _model_code_only(aliases, blob):
            continue  # #276: "Denza B3" is a car, not the exchange
        # Attribution-role guard (issue #33): operator/data_provider/regulator
        # entities are named in others' news as the actor/venue/source. Attribute
        # to them only in a genuine subject position — drop a match that is ONLY a
        # cited source or ONLY the actor of an action on another party. A strong
        # ticker match (its own filing) is exempt: that story is structurally its.
        role = roles.get(entity_id, "competitor")
        if (
            "strong" not in kinds
            and role in _OBSERVER_ROLES
            and (_entity_source_only(aliases, blob) or _entity_actor_only(aliases, blob))
        ):
            continue
        # Advisor guard (issue #38): an investment bank named only as the analyst/
        # underwriter/advisor of someone else's story is not its subject. Strong
        # (ticker) or genuine subject-position mentions still resolve.
        if (
            "strong" not in kinds
            and role == "advisor"
            and (_entity_source_only(aliases, blob) or _entity_advisor_only(aliases, blob))
        ):
            continue
        if entity_id not in found:
            found.append(entity_id)
    # #377: fold merged twins BEFORE the id-keyed cross-refs below, so "Itaú Unibanco …
    # consórcio" reaches itau-consorcio through the survivor `itau`.
    found = canonical_ids(found)
    for parent in known_parents(item):
        if parent not in found:
            found.append(parent)
    # A parent bank's acquiring-segment signal also surfaces under its acquiring
    # subsidiary (the only channel for Rede; corroboration for Cielo/Getnet).
    for sub in acquiring_cross_refs(item, found):
        found.append(sub)
    # A conglomerate's news about a lower-tier line surfaces under that line's sub-entity
    # (issue #47): "Itaú ... consórcio" → itau-consorcio, so it reaches the consórcio view.
    for sub in line_of_business_cross_refs(item, found):
        found.append(sub)
    # #377: a merged twin's aliases still match — report the surviving id, once.
    return canonical_ids(found)


def primary_entity(item: dict[str, Any]) -> str | None:
    ents = resolve_entities(item)
    return ents[0] if ents else None


# ADR 011 §2 — B3 ticker shapes: 4 uppercase letters + a valid B3 suffix
# (ON 3, PN 4/5/6, UNIT 11, BDR 31–35). Restricting the suffix (not any digit)
# keeps precision — a random "ABCD9" is not a B3 ticker. Used by the entity-
# discovery scan to harvest tickers from text and map them to issuers.
B3_TICKER_RE = re.compile(r"\b([A-Z]{4}(?:3|4|5|6|11|31|32|33|34|35))\b")


def detect_b3_tickers(text: str) -> list[str]:
    """Distinct B3 ticker-shaped tokens found in ``text`` (order-stable)."""
    return list(dict.fromkeys(B3_TICKER_RE.findall(text or "")))


def tokens_for_match(item: dict[str, Any], min_len: int = 4) -> set[str]:
    """Generic tokens for soft matching when no alias hits."""
    blob = signal_blob(item)
    stop = {
        "FUNDO",
        "INVESTIMENTO",
        "CLASSE",
        "COTA",
        "BANCO",
        "PREFIXADO",
        "CREDITO",
        "CRÉDITO",
        "RENDA",
        "FIXA",
        "TOTAL",
        "LIMITADA",
        "RESP",
        "PRIVADO",
        "PUBLICO",
        "PÚBLICO",
    }
    toks = {
        t
        for t in re.split(r"[^A-Z0-9ÁÉÍÓÚÂÊÔÃÕÇ]+", blob)
        if len(t) >= min_len and t not in stop
    }
    return toks
