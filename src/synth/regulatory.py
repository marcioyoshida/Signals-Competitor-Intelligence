"""Wave 1 (ADR 003) — the Regulatory-lifecycle / deadline axis: what's due, who's hit.

The subject here is a **policy instrument** (an Instrução Normativa, a Resolução, the
Regulamento do Pix), not a competitor — the sector-wide rulebook that acts on every
entity at once. Where thematic narrates what competitors are *doing*, this narrates
what the *regulator* is imposing and when it comes due.

Design (per ADR 003 — "instrument thread + deadline extraction"; deterministic floor,
LLM extraction deferred to v2):
- **Instrument thread, no LLM.** Regexes lift instrument references (IN BCB, Resolução
  BCB/CMN/CVM, Circular, Regulamento/Manual do Pix) out of the regulatory narratives
  and thread them by a stable instrument key. Comunicados (backward-looking auction /
  rate notices) are **excluded by default** — precision-first (opt in with
  `ONCA_REG_INCLUDE_COMUNICADOS`).
- **Best-effort deadline.** A future pt-BR date co-occurring with a deadline cue
  ("a partir de", "até", "entra em vigor", "vigência", "prazo") within the horizon is
  attached as the instrument's deadline; absent one, the card still tracks the change.
- **Affected domain, not per-entity compliance (yet).** A keyword taxonomy infers the
  affected domain/cohort (Pagamentos/PIX, Crédito & portabilidade, Câmbio, …). The
  per-entity "who hasn't complied" map is the harder enabler — deferred to v2.
- **Grounded inference.** Cites the regulator's `exibenormativo` links; the instrument
  ref + date are sourced, only the affected/urgency read is labeled inference
  (`is_inference` / `mode="derived"` / `axis="regulatory"`).
- **SWOT feeder (ADR 004).** A new/changed rule is an external **Threat** (compliance
  burden) on competitors → `swot_hint` dimension "T".
- **No feedback loop.** `regulatory` is a derived axis (excluded from feature-store
  activity).
- **Change-tuned emit-on-change.** An instrument re-fires only when its signature
  (version / deadline) changes or the cooldown lapses; a deadline that passes or an
  instrument that drops out of the window is retracted same-day.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import unicodedata
from typing import Any

import boto3

from src.ingest import reg_documents
from src.synth import feature_store, reg_change
from src.synth.synthesize import run_at_now, run_date_today

AXIS = "regulatory"

# --- Nomination gate (env-overridable) -------------------------------------
RECENCY_DAYS = 21        # an instrument referenced within this window is "current"
COOLDOWN_DAYS = 14       # unchanged instrument re-fires only after this
DEADLINE_HORIZON = 365   # only future deadlines within this many days are attached
ALERT_WITHIN = 30        # a deadline this near flips the card to an alert


def _f(env: str, default: float) -> float:
    try:
        return float(os.environ.get(env, default))
    except (TypeError, ValueError):
        return float(default)


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFKD", str(text or ""))
    t = "".join(c for c in t if not unicodedata.combining(c))
    return t.lower()


def _days_between(a: str, b: str) -> int | None:
    try:
        return (feature_store._parse(a) - feature_store._parse(b)).days
    except Exception:
        return None


# --- Instrument extraction --------------------------------------------------
# Numbers may carry a pt-BR thousands separator ("5.333"); _num strips it so
# "Resolução CMN 5.333" threads as one instrument. Match the WHOLE digit run (with any
# internal dots) — an ordered `\d{1,3}` first alternative used to win on an UNdotted
# 4–5 digit number and truncate it ("5304" -> "530"); news text omits the dot, so that
# silently mis-threaded. `\d[\d.]*\d` takes the full run; `_num` strips the dots.
_NUM = r"(\d[\d.]*\d|\d)"

_INSTRUMENTS = [
    ("in-bcb", "Instrução Normativa BCB {n}", re.compile(r"instrucao normativa\s*bcb\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("res-bcb", "Resolução BCB {n}", re.compile(r"resolucao\s+bcb\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("res-cmn", "Resolução CMN {n}", re.compile(r"resolucao\s+cmn\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("res-cvm", "Resolução CVM {n}", re.compile(r"resolucao\s+cvm\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    # #71 — insurance regulator: CNSP resolutions + SUSEP circulars thread like BCB acts,
    # so insurance normativos (already fetched via the DOU organ filter) get the full
    # reg-lifecycle + change-record + "Mudança regulatória" treatment.
    ("res-cnsp", "Resolução CNSP {n}", re.compile(r"resolucao\s+cnsp\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("circ-susep", "Circular SUSEP {n}", re.compile(r"circular\s+susep\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    # #198: SUSEP/PREVIC/CNPC/ANS normative acts (the DOU topic scopes of #189 fetch them)
    ("res-susep", "Resolução SUSEP {n}", re.compile(r"resolucao\s+susep\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("port-previc", "Portaria PREVIC {n}", re.compile(r"portaria\s+previc\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("res-previc", "Resolução PREVIC {n}", re.compile(r"resolucao\s+previc\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("res-cnpc", "Resolução CNPC {n}", re.compile(r"resolucao\s+cnpc\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("rn-ans", "Resolução Normativa ANS {n}",
     re.compile(r"resolucao\s+normativa\s+ans\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("circ", "Circular BCB {n}", re.compile(r"circular\s+(?:bcb\s+)?" + _NUM)),
]
# #198: laws are threaded only as an act's OWN instrument (act intake), never as a mention in
# a narrative — "Lei nº 8.668" is cited by half the fund corpus and is not news.
_OWN_ONLY_INSTRUMENTS = [
    ("lc", "Lei Complementar {n}", re.compile(r"^lei\s+complementar\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
    ("lei", "Lei {n}", re.compile(r"^lei\s*(?:n[o]?\s*)?[:\s]*" + _NUM)),
]
_PIX_REGULAMENTO = re.compile(r"(manual de padroes[^.]{0,40}pix|regulamento do pix)")
_PIX_VERSION = re.compile(r"vers[aã]o\s*([\d.]+)")
_COMUNICADO = re.compile(r"comunicado[s]?\s*(\d{4,6})")

# How many chars around an instrument mention bind its deadline/domain — so a date
# or topic elsewhere in a dense multi-instrument card does not attach to every ref.
_CONTEXT_WINDOW = 220


def _num(raw: str) -> str:
    return raw.replace(".", "").strip()

_DEADLINE_CUE = re.compile(
    r"(a partir de|ate\s+\d|ate\s+o dia|entra em vigor|entrar[aã] em vigor|"
    # #378: "médio/longo/curto prazo" is market talk, not an obligation deadline
    r"vig[êe]ncia|(?<!curto )(?<!medio )(?<!longo )prazo|passa a valer|obrigatori)"
)
_DATE_NUM = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")
_MONTHS = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4, "maio": 5, "junho": 6,
    "julho": 7, "agosto": 8, "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
}
# #378: acts write the first of the month as an ordinal — "1º de janeiro de 2027" — which
# _norm turns into "1o de janeiro"; the bare-digit pattern never matched it.
_DATE_TXT = re.compile(r"(\d{1,2})o?\s+de\s+(" + "|".join(_MONTHS) + r")\s+de\s+(\d{4})")

# Affected-domain taxonomy (accent-free keyword -> domain label).
_DOMAINS = [
    # #434 — first: a split payment rule also says "arranjo de pagamento", and an IBS/CBS rule "crédito".
    ("Split payment", [r"split payment", r"recolhimento na liquidacao financeira"]),
    ("Tributos & documentos fiscais", [r"\bibs\b.{0,12}\bcbs\b", r"\bcbs\b.{0,12}\bibs\b", r"\bcgibs\b",
                                       r"imposto sobre bens e servicos", r"documentos? fisca\w+ eletronicos?",
                                       r"notas? fisca\w+ (?:de servicos? )?eletronicas?"]),
    ("Pagamentos / PIX", [r"\bpix\b", r"iniciacao do pix", r"regulamento do pix", r"arranjo de pagament"]),
    # Before the generic "Crédito" so securitização/recebíveis classify precisely.
    ("Securitização & crédito", [r"securitiz", r"\bfidc\b", r"\bcri\b", r"\bcra\b",
                                 r"recebiveis", r"registradora", r"direitos credit",
                                 r"cedula de credito"]),
    ("Crédito & portabilidade", [r"\bcredito\b", r"emprestimo", r"portabilidade", r"consignad"]),
    ("Câmbio & mercado aberto", [r"\bcambio\b", r"\bswap\b", r"compromissad", r"oferta publica", r"\bofpub\b", r"leilao"]),
    ("Open Finance", [r"open finance", r"open banking", r"compartilhamento de dados"]),
    # Before "Seguros & previdência" so CLOSED pension (EFPC/PREVIC) splits from open
    # (previdência aberta = SUSEP/insurance).
    ("Previdência complementar", [r"previdencia complementar", r"\befpc\b", r"\bprevic\b",
                                  r"entidade[s]? fechada", r"fundo de pensao", r"fundos de pensao"]),
    # #71 — insurance/pension rules classify precisely instead of the catch-all.
    ("Seguros & previdência", [r"\bseguro", r"seguradora", r"resseguro", r"previdenc",
                               r"capitalizac", r"\bsusep\b"]),
    ("Autorizações & governança", [r"orgaos estatutarios", r"autorizada a funcionar", r"cancelamento da autorizacao", r"eleit"]),
]
_DOMAIN_PATS = [(label, [re.compile(p) for p in pats]) for label, pats in _DOMAINS]


def _mentions(text: str, *, include_comunicados: bool,
              own_only: bool = False) -> list[tuple[str, str, int, int]]:
    """Every instrument mention as (key, display_label, start, end) on normalized text.
    ``own_only`` adds the patterns valid only for an act's own name (laws, #198)."""
    out: list[tuple[str, str, int, int]] = []
    for prefix, disp_t, rx in _INSTRUMENTS + (_OWN_ONLY_INSTRUMENTS if own_only else []):
        for m in rx.finditer(text):
            num = _num(m.group(1))
            out.append((f"{prefix}-{num}", disp_t.format(n=num), m.start(), m.end()))
    for m in _PIX_REGULAMENTO.finditer(text):
        vm = _PIX_VERSION.search(text)
        ver = vm.group(1) if vm else None
        disp = "Regulamento do Pix" + (f" (v{ver})" if ver else "")
        out.append(("regulamento-pix", disp, m.start(), m.end()))
    if include_comunicados:
        for m in _COMUNICADO.finditer(text):
            out.append((f"comunicado-{m.group(1)}", f"Comunicado BCB {m.group(1)}",
                        m.start(), m.end()))
    return out


def instruments_in(narrative: dict[str, Any], *, include_comunicados: bool = False) -> dict[str, str]:
    """{instrument_key: display_label} referenced by this narrative."""
    text = _norm(narrative.get("narrative") or "")
    found: dict[str, str] = {}
    for key, disp, _s, _e in _mentions(text, include_comunicados=include_comunicados):
        if len(disp) > len(found.get(key, "")):
            found[key] = disp
    return found


def own_instrument(ref: Any) -> str | None:
    """The instrument key an act IS, from its own name ("RESOLUÇÃO BCB Nº 589, DE …" /
    "Resolução BCB 589") — the first instrument mention in it, or None."""
    ms = _mentions(_norm(str(ref or "")).strip(), include_comunicados=True, own_only=True)
    return min(ms, key=lambda m: m[2])[0] if ms else None


def _acts_by_instrument(narrative: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """#195: {instrument key: the ingest-time federal_acts call of the source act that IS that
    instrument} for this narrative (``source_acts``, written by synthesize)."""
    out: dict[str, dict[str, Any]] = {}
    for a in narrative.get("source_acts") or []:
        key = own_instrument(a.get("ref")) if isinstance(a, dict) else None
        if key and key not in out:
            out[key] = a
    return out


def _domain_of(text: str) -> str:
    t = _norm(text)
    for label, pats in _DOMAIN_PATS:
        if any(p.search(t) for p in pats):
            return label
    return "Setor financeiro"


def _future_deadline(text: str, as_of: str, horizon: int) -> str | None:
    """Nearest future date co-occurring with a deadline cue, within the horizon."""
    t = _norm(text)
    if not _DEADLINE_CUE.search(t):
        return None
    try:
        as_of_d = feature_store._parse(as_of)
    except Exception:
        return None
    cands: list[dt.date] = []
    for d, m, y in _DATE_NUM.findall(t):
        try:
            cands.append(dt.date(int(y), int(m), int(d)))
        except ValueError:
            continue
    for d, mon, y in _DATE_TXT.findall(t):
        try:
            cands.append(dt.date(int(y), _MONTHS[mon], int(d)))
        except (ValueError, KeyError):
            continue
    future = sorted(x for x in cands if 0 < (x - as_of_d).days <= horizon)
    return future[0].isoformat() if future else None


# #378: the act's OWN text (regdocs/, ADR 009 Phase B) is where effective dates live —
# "Esta Resolução entra em vigor em 1º de janeiro de 2027", "produz efeitos a partir de…".
# A narrative is a few-sentence summary and almost never carries them (11-10: 7 of 2,445
# activity narratives in 60 days had a full date; 10 of 58 act texts had a future one).
_ACT_DEADLINE_CUE = re.compile(
    r"(entra(?:ra|rao|m)? em vigor|produz(?:ira|irao|em)? efeitos|vigencia|a partir de|"
    r"prazo (?:de|para|maximo|final)|ate o dia)"
)
_ACT_CUE_SPAN = 160


def _cue_text(win: str, date_end: int) -> str:
    """The cue sentence: from the trigger through the matched date, stopped at the next
    sentence end — not a fixed window (RN ANS 683's ran into the annex table header)."""
    tail = re.search(r"[.;:](?:\s|$)", win[date_end:])
    cut = date_end + tail.start() + 1 if tail else len(win)
    return re.sub(r"\s+", " ", win[:cut]).strip()[:_ACT_CUE_SPAN]


def act_deadline(text: str, as_of: str, horizon: int = DEADLINE_HORIZON) -> dict[str, Any] | None:
    """Nearest future date (within ``horizon`` days) that follows an effective-date cue in
    an act's own text: {"date", "cue"} or None. Pure, deterministic, no LLM."""
    t = _norm(text or "")
    try:
        as_of_d = feature_store._parse(as_of)
    except Exception:
        return None
    best: tuple[dt.date, str] | None = None
    for m in _ACT_DEADLINE_CUE.finditer(t):
        win = t[m.start(): m.end() + _ACT_CUE_SPAN]
        found: list[tuple[dt.date, int]] = []
        for dm in _DATE_TXT.finditer(win):
            d, mon, y = dm.groups()[:3]
            try:
                found.append((dt.date(int(y), _MONTHS[mon], int(d)), dm.end()))
            except (ValueError, KeyError):
                continue
        for dm in _DATE_NUM.finditer(win):
            d, mo, y = dm.groups()[:3]
            try:
                found.append((dt.date(int(y), int(mo), int(d)), dm.end()))
            except ValueError:
                continue
        for x, end in found:
            if 0 < (x - as_of_d).days <= horizon and (best is None or x < best[0]):
                best = (x, _cue_text(win, end))
    return {"date": best[0].isoformat(), "cue": best[1]} if best else None


def act_deadlines_from_index(index: dict[str, Any] | None, bucket: str, s3: Any, *,
                             as_of: str, horizon: int = DEADLINE_HORIZON,
                             max_docs: int = 120) -> dict[str, dict[str, Any]]:
    """{instrument key: {"date", "cue", "source"}} from the latest stored text of each
    regdocs instrument. Best-effort: an unreadable text just yields no act deadline."""
    out: dict[str, dict[str, Any]] = {}
    for key, rec in list((index or {}).items())[:max_docs]:
        vs = [v for v in (rec or {}).get("versions") or [] if v.get("key")]
        if not vs:
            continue
        v = vs[-1]
        try:
            text = s3.get_object(Bucket=bucket, Key=v["key"])["Body"].read().decode("utf-8", "replace")
        except Exception as exc:  # pragma: no cover - best-effort
            print(f"Warning: regdoc text {key} unreadable: {exc}")
            continue
        ad = act_deadline(text, as_of, horizon)
        if ad:
            out[key] = {**ad, "source": "BCB" if (v.get("source") == "bcb") else "DOU"}
    return out


# --- Lifecycle stages (Wave 2: the full regulatory-lifecycle thread) --------
# An instrument moves proposal → publication → in-force → enforcement. Each mention
# is classified by cue precedence (enforcement > in-force > consultation > default
# publication). Data-gated today (our ingestion captures BCB notices sporadically,
# not each instrument's full pipeline), so lifecycles are few until richer regulatory
# ingestion lands — but stage classification adds a "where in the lifecycle" read now.
REG_LIFECYCLE_PREFIX = "reg_lifecycle/"
REG_LIFECYCLE_INDEX_KEY = "reg_lifecycle/index.json"
STAGE_ORDER = ["consulta", "publicacao", "vigencia", "fiscalizacao"]
STAGE_LABELS = {
    "consulta": "Consulta pública", "publicacao": "Publicação",
    "vigencia": "Vigência / prazo", "fiscalizacao": "Fiscalização",
}
_STAGE_CUES = [
    ("fiscalizacao", [r"fiscaliza", r"autuac", r"penalidade", r"descumprimento",
                      r"\bsancao\b", r"multa por", r"punic", r"irregularidad"]),
    ("vigencia", [r"entra em vigor", r"entrar[aã] em vigor", r"vig[eê]ncia",
                  r"a partir de", r"passa a valer", r"\bprazo\b", r"obrigatori"]),
    ("consulta", [r"consulta publica", r"audiencia publica", r"\bminuta\b",
                  r"proposta de", r"edital de consulta", r"tomada de subsidios",
                  r"em discussao", r"em consulta"]),
]
_STAGE_PATS = [(s, [re.compile(p) for p in pats]) for s, pats in _STAGE_CUES]


def stage_of(ctx: str) -> str:
    """Classify a mention's context window into a lifecycle stage (default publicação)."""
    t = _norm(ctx)
    for stage, pats in _STAGE_PATS:
        if any(p.search(t) for p in pats):
            return stage
    return "publicacao"


def prior_instruments(narratives: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Most-recent prior regulatory card per instrument: {key: {run_date, signature}}."""
    out: dict[str, dict[str, Any]] = {}
    for n in narratives:
        if not isinstance(n, dict) or n.get("axis") != AXIS:
            continue
        key = n.get("instrument")
        rd = feature_store._date_of(n)
        if not key or not rd:
            continue
        prev = out.get(key)
        if prev is None or rd > prev["run_date"]:
            out[key] = {"run_date": rd, "signature": n.get("signature")}
    return out


def _score(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def threads(narratives: list[dict[str, Any]], *, as_of: str, recency: int,
            include_comunicados: bool, horizon: int,
            act_deadlines: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Aggregate recent regulatory activity into per-instrument threads.

    #378: ``act_deadlines`` ({instrument: {date, cue, source}}, from the act's own text) wins
    over the date regex on the narrative summaries; ``deadline_source`` says which one."""
    groups: dict[str, dict[str, Any]] = {}
    for n in narratives:
        if not feature_store.is_activity_narrative(n):
            continue
        d = feature_store._date_of(n)
        if not d:
            continue
        gap = _days_between(as_of, d)
        if gap is None or gap < 0 or gap > recency:
            continue
        raw = n.get("narrative") or ""
        norm = _norm(raw)
        if n.get("act_intake"):
            # #198: an act thread is about the act itself — not every instrument it cites
            own = n.get("instrument_key")
            mentions = [m for m in _mentions(norm, include_comunicados=True, own_only=True)
                        if m[0] == own][:1]
        else:
            mentions = _mentions(norm, include_comunicados=include_comunicados)
        acts = _acts_by_instrument(n)
        seen_here: set[str] = set()
        for key, disp, start, end in mentions:
            # Bind deadline/domain to a window AROUND this mention, so a date or topic
            # elsewhere in a dense multi-instrument card can't attach to every ref.
            ctx = norm[max(0, start - _CONTEXT_WINDOW): end + _CONTEXT_WINDOW]
            g = groups.setdefault(
                key, {"label": disp, "cards": [], "latest": "", "deadline": None,
                      "domain": None, "mentions": [],
                      "record_industries": [], "compliance_tags": []}
            )
            # #195: the act's own federal_acts call wins over the narrative regex (a fused card
            # about BCB 589 + two Comunicados reads "Câmbio"; the act itself is crypto)
            act = acts.get(key)
            if act is not None:
                for fld, src in (("record_industries", "industries"), ("compliance_tags", "compliance_tags")):
                    g[fld] += [i for i in (act.get(src) or []) if i and i not in g[fld]]
            if len(disp) > len(g["label"]):
                g["label"] = disp
            if key not in seen_here:  # count a card once per instrument
                g["cards"].append(n)
                seen_here.add(key)
            local_domain = _domain_of(ctx)
            if d >= g["latest"] and (g["domain"] is None or local_domain != "Setor financeiro"):
                g["latest"] = d
                g["domain"] = local_domain
            dl = _future_deadline(ctx, as_of, horizon)
            if dl and (g["deadline"] is None or dl < g["deadline"]):
                g["deadline"] = dl
            # Lifecycle timeline material (Wave 2): stage of this mention + its evidence.
            g["mentions"].append({
                # wider than the 220-char display snippet so the amending clause (often
                # mid-text) survives for reg_change parsing (ADR-009 Phase A).
                "date": d, "stage": stage_of(ctx), "summary": raw.strip()[:600],
                "citations": [c for c in (n.get("citations") or []) if isinstance(c, dict)],
            })
    for key, g in groups.items():
        ad = (act_deadlines or {}).get(key)
        if ad and ad.get("date"):
            g["deadline"], g["deadline_source"], g["deadline_cue"] = ad["date"], "ato", ad.get("cue")
        else:
            g["deadline_source"] = "narrativa" if g.get("deadline") else None
            g["deadline_cue"] = None
    for g in groups.values():
        if not g["latest"]:
            g["latest"] = max((feature_store._date_of(c) for c in g["cards"]), default="")
        if g["domain"] is None:
            g["domain"] = "Setor financeiro"
    return groups


def nominate(
    narratives: list[dict[str, Any]],
    *,
    as_of: str | None = None,
    cooldown_days: int | None = None,
    act_deadlines: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Pure gate: recent narratives -> regulatory-instrument candidates (no I/O)."""
    as_of = as_of or run_date_today()
    cooldown_days = int(
        cooldown_days if cooldown_days is not None
        else _f("ONCA_REG_COOLDOWN_DAYS", COOLDOWN_DAYS)
    )
    recency = int(_f("ONCA_REG_RECENCY_DAYS", RECENCY_DAYS))
    horizon = int(_f("ONCA_REG_DEADLINE_HORIZON", DEADLINE_HORIZON))
    include_com = bool(int(_f("ONCA_REG_INCLUDE_COMUNICADOS", 0)))

    groups = threads(narratives, as_of=as_of, recency=recency,
                     include_comunicados=include_com, horizon=horizon,
                     act_deadlines=act_deadlines)
    prior = prior_instruments(narratives)

    out: list[dict[str, Any]] = []
    for key, g in groups.items():
        signature = f"{g['label']}|{g['deadline'] or ''}"
        prev = prior.get(key)
        if prev is not None and prev.get("signature") == signature:
            gap = _days_between(as_of, prev["run_date"])
            if gap is not None and gap < cooldown_days:
                continue  # unchanged instrument within cooldown

        dtd = _days_between(g["deadline"], as_of) if g["deadline"] else None
        drivers = sorted(
            g["cards"],
            key=lambda n: (_score(n.get("threat_score")), feature_store._date_of(n)),
            reverse=True,
        )[:3]
        domain, industries, ind_source = resolve_scope(
            g["domain"], g.get("record_industries"), g.get("compliance_tags"))
        out.append(
            {
                "instrument": key,
                "label": g["label"],
                "domain": domain,
                "industries": industries,
                "industries_source": ind_source,
                "compliance_tags": list(g.get("compliance_tags") or []),
                "deadline": g["deadline"],
                "days_to_deadline": dtd,
                "deadline_source": g.get("deadline_source"),
                "deadline_cue": g.get("deadline_cue"),
                "mentions": len(g["cards"]),
                "latest": g["latest"],
                "signature": signature,
                "drivers": drivers,
            }
        )
    # Nearest deadline first, then most-mentioned.
    out.sort(key=lambda c: (
        c["days_to_deadline"] if c["days_to_deadline"] is not None else 10**6,
        -c["mentions"],
    ))
    return out


def _reg_score(cand: dict[str, Any]) -> float:
    """Context-tier; a nearer deadline raises urgency (capped)."""
    dtd = cand.get("days_to_deadline")
    if dtd is None:
        return 0.25
    if dtd <= ALERT_WITHIN:
        return round(min(0.7, 0.7 - 0.3 * (dtd / ALERT_WITHIN)), 3)
    return round(min(0.5, 0.25 + 0.25 * max(0.0, 1 - dtd / 180)), 3)


def swot_hint(cand: dict[str, Any]) -> dict[str, Any]:
    """ADR 004: a new/changed rule is an external Threat (compliance burden)."""
    return {"dimension": "T", "sign": "-", "instrument": cand["instrument"],
            "domain": cand["domain"]}


def _agg_citations(drivers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for d in drivers:
        for c in d.get("citations") or []:
            if not isinstance(c, dict):
                continue
            key = c.get("url") or c.get("id") or json.dumps(c, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            out.append(c)
    return out


# --- Instrument NEXUS (#51): a card's links + affected cohort must be ABOUT the
#     instrument it names. A single DOU/news item references many instruments, so
#     _agg_citations alone dumps a grab-bag (a "Resolução CMN 5304" card citing 5336,
#     5337, an unrelated Comunicado and CVM downloads). We (a) synthesize the
#     regulator's canonical page for the instrument as the authoritative checking
#     link, (b) keep only source citations that actually reference the instrument,
#     and (c) tag the affected FS industries so the card scopes and names its cohort.

# Instrument key prefix -> (regulator, BCB "exibenormativo" `tipo`). Confirmed live:
# .../exibenormativo?tipo=Resolução+CMN&numero=5337 is the canonical BCB norm page.
_INSTRUMENT_TIPO = {
    "in-bcb": ("bcb", "Instrução Normativa BCB"),
    "res-bcb": ("bcb", "Resolução BCB"),
    "res-cmn": ("bcb", "Resolução CMN"),
    "circ": ("bcb", "Circular"),
    "comunicado": ("bcb", "Comunicado"),
}
_CVM_RESOL_URL = "https://conteudo.cvm.gov.br/legislacao/resolucoes/resol"
_CVM_RESOL_PAGE = re.compile(r"cvm\.gov\.br/legislacao/resolucoes/resol(\d+)\.html")

# Affected-domain -> FS industry taxonomy slugs (the cohort a sector rule acts on).
# Industry-level nexus is deterministic; per-ENTITY compliance blast-radius is #28.
_DOMAIN_INDUSTRIES = {
    "Pagamentos / PIX": ["acquiring", "fintech", "banking"],
    "Crédito & portabilidade": ["banking", "fintech", "consorcio"],
    "Câmbio & mercado aberto": ["banking", "investment-banking"],
    "Open Finance": ["banking", "fintech", "acquiring"],
    "Securitização & crédito": ["securitization", "fintech", "banking", "real-estate-funds"],
    "Previdência complementar": ["closed-pension", "asset-management"],
    "Seguros & previdência": ["insurance"],                                        # #71
    # #434: split payment moves the tax at settlement, so it binds whoever settles the payment too.
    "Split payment": ["tax-accounting-tech", "banking", "acquiring", "fintech"],
    "Tributos & documentos fiscais": ["tax-accounting-tech"],
    "Autorizações & governança": ["banking", "fintech", "insurance", "investment-banking", "consorcio"],
    "Setor financeiro": ["banking", "fintech", "insurance"],
}
#: #195: an AML/CFT rule (compliance tag "aml", no industry) binds every supervised institution:
#: DISPLAY cohort = the supervised FS set; SCOPING is recall-first (whole universe), like the
#: catch-all — see industries_for_domain.
AML_DOMAIN = "PLD/FT & compliance"
_DOMAIN_INDUSTRIES[AML_DOMAIN] = ["banking", "fintech", "investment-banking", "consorcio",
                                  "acquiring", "crypto", "insurance", "betting"]
_CATCH_ALL_DOMAINS = ("Setor financeiro", AML_DOMAIN)

_INDUSTRY_PT = {
    "acquiring": "Adquirência", "fintech": "Fintechs", "banking": "Bancos",
    "insurance": "Seguros", "investment-banking": "Banco de investimento",
    "consorcio": "Consórcios",
    # #195: every taxonomy slug, now that a card's cohort can come from the act itself
    "crypto": "Cripto", "betting": "Apostas", "closed-pension": "Previdência fechada",
    "securitization": "Securitização & crédito", "asset-management": "Gestoras",
    "real-estate-funds": "FIIs", "agri-funds": "Fiagro", "advisory": "Consultoria",
    "wealth-management": "Gestão de patrimônio", "private-markets": "Private equity / FIP",
    "financial-data-analytics": "Infraestrutura de mercado",
    "tax-accounting-tech": "Tecnologia fiscal e contábil",
}
# #195: the affected-domain label of a card whose cohort comes from the act's own classification
_INDUSTRY_DOMAIN = {
    "banking": "Bancos", "fintech": "Pagamentos & fintechs", "acquiring": "Adquirência",
    "crypto": "Ativos virtuais (PSAV)", "betting": "Apostas de quota fixa",
    "insurance": "Seguros & previdência", "closed-pension": "Previdência complementar",
    "securitization": "Securitização & crédito", "consorcio": "Consórcios",
    "asset-management": "Fundos & gestão de recursos", "real-estate-funds": "Fundos imobiliários",
    "agri-funds": "Fiagro", "investment-banking": "Intermediação (DTVM/corretoras)",
    "advisory": "Consultoria de valores mobiliários", "wealth-management": "Gestão de patrimônio",
    "private-markets": "Private equity / FIP", "financial-data-analytics": "Infraestrutura de mercado",
    "tax-accounting-tech": "Tributos & documentos fiscais",
}


def _industries_for(domain: str) -> list[str]:
    """The PRECISE affected cohort for DISPLAY (narrative + chips) — the domain's mapped
    verticals; unknown → the core FS set."""
    return list(_DOMAIN_INDUSTRIES.get(domain) or _DOMAIN_INDUSTRIES["Setor financeiro"])


def resolve_scope(domain: str | None, record_industries: Any = None,
                  compliance_tags: Any = None) -> tuple[str, list[str], str]:
    """#195 — ONE industry classifier. ``(domain, industries, industries_source)`` for a card:
    the underlying act's ingest-time ``federal_acts`` industries when it carries any
    (source "federal_acts"); else an AML compliance tag → the cross-industry PLD/FT domain
    ("compliance"); else the legacy regex domain over the narrative ("domain")."""
    inds = [str(i) for i in dict.fromkeys(record_industries or []) if i]
    if inds:
        labels = list(dict.fromkeys(_INDUSTRY_DOMAIN.get(i, i) for i in inds))
        return " · ".join(labels[:3]), inds, "federal_acts"
    if "aml" in (compliance_tags or []):
        return AML_DOMAIN, _industries_for(AML_DOMAIN), "compliance"
    domain = domain or "Setor financeiro"
    return domain, _industries_for(domain), "domain"


def industries_for_domain(domain: str, universe: Any = None) -> list[str]:
    """SCOPING industries for an entity-less regulatory card (#70). A specific domain scopes
    to its mapped verticals; the catch-all `Setor financeiro` / an unknown domain scopes to
    the WHOLE licensed universe — recall-first, so a sector-wide rule never vanishes from any
    tenant's Radar Regulatório. Intersected with the live universe so a stale map can't invent
    a slug. Scopes VISIBILITY only; the displayed cohort stays `affected_industries` (precise).
    """
    uni = None if universe is None else [str(u).strip().lower() for u in universe if u]
    mapped = _DOMAIN_INDUSTRIES.get(domain)
    if mapped is None or domain in _CATCH_ALL_DOMAINS:         # catch-all / AML / unknown → all
        return list(uni) if uni else list(_DOMAIN_INDUSTRIES["Setor financeiro"])
    if uni is not None:
        keep = set(uni)
        return [i for i in mapped if i in keep]
    return list(mapped)


def _instrument_number(instrument_key: str) -> str | None:
    m = re.search(r"(\d+)$", instrument_key or "")
    return m.group(1) if m else None


def canonical_link(instrument_key: str, label: str) -> dict[str, Any] | None:
    """The regulator's own page for this instrument — built deterministically from
    (tipo, número), so it is ALWAYS about the named instrument. The checking-link
    nexus. Returns None for instrument types without a stable canonical URL."""
    from urllib.parse import quote

    num = _instrument_number(instrument_key)
    if not num:
        return None
    prefix = instrument_key.rsplit("-", 1)[0]
    if prefix == "res-cvm":
        # #380: CVM's own page per resolution, number zero-padded to 3 (resol001.html); an
        # unknown number is HTTP 410 there, so a mis-keyed act never lands on another rule.
        return {"url": f"{_CVM_RESOL_URL}{int(num):03d}.html", "source": "CVM",
                "title": f"{label} — norma oficial (CVM)", "canonical": True}
    info = _INSTRUMENT_TIPO.get(prefix)
    if not info:
        return None
    _reg, tipo = info
    url = ("https://www.bcb.gov.br/estabilidadefinanceira/exibenormativo?"
           f"tipo={quote(tipo)}&numero={num}")
    return {"url": url, "source": "BCB", "title": f"{label} — norma oficial (BCB)",
            "canonical": True}


def _cite_matches_instrument(c: dict[str, Any], num: str) -> bool:
    """True when a citation genuinely references the instrument number — an exact
    `numero=<n>` (strongest), else the number as a standalone token on a regulator
    host (gov.br). Opaque links (Google News RSS) carry no number and are dropped."""
    if not num:
        return False
    blob = " ".join(str(c.get(f, "")) for f in ("url", "title", "text", "id")).lower()
    m = re.search(r"numero=(\d+)", blob)
    if m:
        return m.group(1) == num
    m = _CVM_RESOL_PAGE.search(blob)  # CVM pads to 3 digits: resol050.html IS CVM 50
    if m:
        return int(m.group(1)) == int(num)
    # #380: digit lookarounds, not \b — a CVM page is `resol248.html` (no word boundary between
    # "l" and "2"), so \b never matched it and every CVM card fell back to a driver's grab-bag.
    if "gov.br" in blob and _num_pattern(num).search(blob):
        return True
    return False


def _num_pattern(num: str) -> "re.Pattern[str]":
    """The instrument number as a standalone digit run (pt-BR thousands dot optional)."""
    core = re.escape(num) if len(num) < 4 else re.escape(num[:-3]) + r"\.?" + num[-3:]
    return re.compile(rf"(?<!\d){core}(?!\d)")


# A regulator's own site only publishes its own acts: a CVM page is never a BCB/CMN act and
# vice versa, so a number match across hosts (res-bcb-248 vs resol248.html) is a stranger.
_HOST_REGULATORS = (("cvm.gov.br", ("cvm",)), ("bcb.gov.br", ("bcb", "cmn")),
                    ("susep.gov.br", ("susep", "cnsp")), ("ans.gov.br", ("ans",)))


def _host_mismatch(c: dict[str, Any], instrument_key: str) -> bool:
    url = str(c.get("url") or c.get("id") or "").lower()
    regs = set((instrument_key or "").rsplit("-", 1)[0].split("-"))
    if not regs.intersection(o for _h, owns in _HOST_REGULATORS for o in owns):
        return False  # comunicado-…, lei-…: no issuer in the key, nothing to cross-check
    for host, owns in _HOST_REGULATORS:
        if host in url:
            return not regs.intersection(owns)
    return False


def _names_instrument(text: str, instrument_key: str) -> bool:
    """The same type+number matcher nomination uses — so "CVM 248" never names res-bcb-248
    and a stray "103 operadoras" never names res-susep-103."""
    return any(m[0] == instrument_key
               for m in _mentions(_norm(text), include_comunicados=True, own_only=True))


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-ZÁÉÍÓÚÂÊÔÃÕÇ\"“(])")


def _clip(text: str, limit: int) -> str:
    """At most ``limit`` chars, cut at a word boundary with "…" — never mid-word."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"


def _lead_for(instrument_key: str, drivers: list[dict[str, Any]], limit: int = 220) -> str:
    """#380: the card's lead must be ABOUT the instrument. A roundup driver ("foram publicadas
    diversas normas… A PORTARIA MF Nº 3.127…") names it only mid-text, so its first 220 chars
    described another act. Prefer the act's own intake card, then the first sentence in any
    driver that names the instrument; else no lead (never a stranger's)."""
    for d in drivers:
        if d.get("act_intake") and d.get("instrument_key") == instrument_key:
            own = (d.get("narrative") or "").strip()
            if own:
                return _clip(own, limit)
    for d in drivers:
        for sent in _SENTENCE_SPLIT.split((d.get("narrative") or "").strip()):
            if _names_instrument(sent, instrument_key):
                return _clip(sent, limit)
    return ""


def _instrument_citations(instrument_key: str, label: str,
                          drivers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Instrument-scoped citations: the canonical regulator page first, then only the
    source links that actually reference the instrument. Never the whole grab-bag."""
    num = _instrument_number(instrument_key)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Any two BCB `exibenormativo` links with the same `numero=` are the SAME norm page
    # regardless of `tipo`/encoding — so the canonical page and a source's own link to it
    # collapse. Other links dedup on the normalized URL.
    def _dedup_key(u: Any) -> str:
        s = str(u or "").lower()
        m = re.search(r"exibenormativo\?.*numero=(\d+)", s)
        if m:
            return f"bcb-normativo:{m.group(1)}"
        # www.cvm.gov.br (http) redirects to conteudo.cvm.gov.br — one page, one citation
        m = _CVM_RESOL_PAGE.search(s)
        return f"cvm-resol:{int(m.group(1))}" if m else s.replace("+", "%20")
    canon = canonical_link(instrument_key, label)
    if canon:
        out.append(canon)
        seen.add(_dedup_key(canon["url"]))
    for c in _agg_citations(drivers):
        if not _cite_matches_instrument(c, num) or _host_mismatch(c, instrument_key):
            continue
        u = c.get("url") or c.get("id")
        if _dedup_key(u) in seen:
            continue
        seen.add(_dedup_key(u))
        out.append(c)
    if out or not drivers:
        return out
    # #380: no canonical page and no link names the act. Cite the sources of the driver that
    # actually names it (that text is the evidence), minus regulator-site links — a gov.br page
    # that didn't match above is another act's page. Only if that leaves nothing, keep that
    # driver's sources as provenance (no uncited cards), never a roundup's first-driver bag.
    def _text(d: dict[str, Any]) -> str:
        return str(d.get("narrative") or d.get("summary") or "")
    naming = next((d for d in drivers if _names_instrument(_text(d), instrument_key)), drivers[0])
    own = _agg_citations([naming])
    news = [c for c in own if "gov.br" not in str(c.get("url") or c.get("id") or "").lower()]
    return news or own


# An ANS rule binds the health-plan operators ANS registers. The ANS IGR store (#140) already
# resolves those operators to registry entities by CNPJ (via ANS cadop, never by name), so an
# ANS instrument card names exactly those — the exposed tracked operators, not a per-entity
# compliance finding. Other regulators' rules stay entity-less (sector-wide, #70).
ANS_INSTRUMENT_PREFIXES = ("rn-ans-",)


def ans_operators(index: dict[str, Any] | None) -> list[dict[str, Any]]:
    """[{entity, company, beneficiaries}] from the ANS IGR index, largest book first."""
    out = []
    for r in ((index or {}).get("records") or {}).values():
        # Autogestão = an employer's self-managed staff plan (Caixa's resolves to the bank
        # itself): not a market operator, and linking it would scope the card onto banking
        if isinstance(r, dict) and r.get("entity") and not _norm(r.get("modalidade") or "").startswith("autogest"):
            out.append({"entity": r["entity"], "company": r.get("company") or r["entity"],
                        "beneficiaries": r.get("beneficiaries") or 0})
    return sorted(out, key=lambda o: (-int(o["beneficiaries"] or 0), o["entity"]))


def exposed_for(instrument: str, operators: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return list(operators or []) if instrument.startswith(ANS_INSTRUMENT_PREFIXES) else []


def _exposed_sentence(exposed: list[dict[str, Any]] | None) -> str:
    if not exposed:
        return ""
    names = ", ".join(o["company"] for o in exposed)
    return (f" Operadoras de saúde acompanhadas sob regulação da ANS: {names} "
            "(registro ANS → CNPJ; exposição, não avaliação de conformidade).")


def build_narrative(cand: dict[str, Any], *, change_record: dict[str, Any] | None = None,
                    consolidated: dict[str, Any] | None = None) -> dict[str, Any]:
    """Heuristic pt-BR regulatory-radar card — sourced instrument, labeled inference."""
    label = cand["label"]
    domain = cand["domain"]
    dtd = cand.get("days_to_deadline")
    deadline = cand.get("deadline")
    score = _reg_score(cand)
    is_alert = bool(deadline and dtd is not None and dtd <= ALERT_WITHIN)
    drivers = cand.get("drivers") or []
    citations = _instrument_citations(cand["instrument"], label, drivers)
    # #195: the act's own classification when the candidate carries it (nominate); a legacy
    # candidate (no "industries_source") keeps the regex-domain cohort
    industries = list(cand.get("industries") or _industries_for(domain))
    ind_source = cand.get("industries_source") or "domain"
    source_ids: list[str] = []
    for d in drivers:
        source_ids.extend(d.get("source_ids") or [])

    head = f"Radar regulatório — {label}."
    lead = _lead_for(cand["instrument"], drivers)
    if lead:
        head += f" {lead}" + ("" if lead.endswith((".", "…", "!", "?")) else ".")
    if deadline:
        try:
            dd = feature_store._parse(deadline).strftime("%d/%m/%Y")
        except Exception:
            dd = deadline
        head += f" Prazo: vence em {dd}" + (f" (faltam {dtd} dias)" if dtd is not None else "")
        head += _deadline_basis(cand) + "."
    ind_pt = ", ".join(_INDUSTRY_PT.get(s, s) for s in industries)
    head += f" Afeta: {domain} (exposição provável: {ind_pt})."
    head += _exposed_sentence(cand.get("exposed"))
    # ADR 009 Phase A: enumerate the act's own declared changes (amends/revokes/…).
    changes = reg_change.parse_changes(
        " ".join((d.get("narrative") or "") for d in drivers)[:3000],
        self_key=cand["instrument"])
    if changes:
        head += f" Mudanças: {reg_change.summarize_changes(changes)}."
    head += consolidated_sentence(consolidated)
    tail = (
        " Instrumento e data extraídos da fonte reguladora; o domínio afetado e a "
        "urgência são inferência (não uma avaliação de conformidade por entidade)."
    )

    return {
        "id": f"regulatory-{cand['instrument']}",
        "kind": "regulatory_lifecycle",
        "axis": AXIS,
        "subject_type": "instrument",
        "instrument": cand["instrument"],
        "instrument_label": label,
        "domain": domain,
        "industries": industries,
        # #70: precise cohort for DISPLAY (chips); `industries` is overridden recall-first at feed-build for scoping.
        "affected_industries": industries,
        # #195: "federal_acts" (the act's ingest-time call) | "compliance" (AML) | "domain" (regex)
        "industries_source": ind_source,
        "compliance_tags": list(cand.get("compliance_tags") or []),
        "changes": changes,
        "n_changes": len(changes),
        # ADR 009 §3: the LLM change-record (rated), when drafted (radar cards too).
        "change_record": change_record,
        # #294: the regulator's consolidated text (version, amendments, diff), when tracked.
        "consolidated": consolidated,
        "deadline": deadline,
        "days_to_deadline": dtd,
        # #378: "ato" = the act's own text (regdocs) · "narrativa" = the summary regex
        "deadline_source": cand.get("deadline_source"),
        "deadline_cue": cand.get("deadline_cue"),
        "signature": cand["signature"],
        "entity": None,
        "entities": [o["entity"] for o in cand.get("exposed") or []],
        "lenses": ["regulatory"],
        "is_alert": is_alert,
        "is_inference": True,
        "threat_score": score,
        "threat_factors": {
            "days_to_deadline": dtd,
            "mentions": cand["mentions"],
            "has_deadline": bool(deadline),
        },
        "threat_score_note": "estimated_v1_regulatory",
        "swot_hint": swot_hint(cand),
        "narrative": head + tail,
        "citations": citations,
        "source_ids": source_ids,
        "mode": "derived",
        "run_date": run_date_today(),
        "run_at": run_at_now(),
        "as_of": run_date_today(),
        "data_as_of": {"latest_reference": cand["latest"], "deadline": deadline},
    }


# --- Full regulatory-lifecycle thread (Wave 2) ------------------------------
def build_lifecycles(
    narratives: list[dict[str, Any]], *, as_of: str | None = None, window: int = 90,
    act_deadlines: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-instrument lifecycle thread: stage progression over time (deterministic)."""
    as_of = as_of or run_date_today()
    horizon = int(_f("ONCA_REG_DEADLINE_HORIZON", DEADLINE_HORIZON))
    include_com = bool(int(_f("ONCA_REG_INCLUDE_COMUNICADOS", 0)))
    min_dates = int(_f("ONCA_REG_LIFECYCLE_MIN_DATES", 2))

    groups = threads(narratives, as_of=as_of, recency=window,
                     include_comunicados=include_com, horizon=horizon,
                     act_deadlines=act_deadlines)
    out: dict[str, dict[str, Any]] = {}
    for key, g in groups.items():
        # one timeline entry per (date, stage)
        seen: set[tuple[str, str]] = set()
        timeline: list[dict[str, Any]] = []
        for m in sorted(g.get("mentions") or [], key=lambda x: x["date"]):
            k = (m["date"], m["stage"])
            if k in seen:
                continue
            seen.add(k)
            timeline.append(m)
        dates = {m["date"] for m in timeline}
        if len(dates) < min_dates:
            continue  # a lifecycle needs a real multi-date arc (data-gated today)

        stages_seen = [s for s in STAGE_ORDER if any(m["stage"] == s for m in timeline)]
        current = stages_seen[-1] if stages_seen else "publicacao"
        deadline = g.get("deadline")
        dtd = _days_between(deadline, as_of) if deadline else None
        if (dtd is not None and dtd < 0) or current == "fiscalizacao":
            status = "resolved"
        elif len(stages_seen) >= 2:
            status = "developing"
        else:
            status = "open"
        domain, industries, ind_source = resolve_scope(
            g["domain"], g.get("record_industries"), g.get("compliance_tags"))
        out[key] = {
            "instrument": key, "label": g["label"], "domain": domain,
            "industries": industries, "industries_source": ind_source,
            "compliance_tags": list(g.get("compliance_tags") or []),
            "deadline": deadline, "days_to_deadline": dtd,
            "deadline_source": g.get("deadline_source"), "deadline_cue": g.get("deadline_cue"),
            "stages_seen": stages_seen, "current_stage": current, "status": status,
            "first_seen": min(dates), "last_updated": max(dates),
            "n_dates": len(dates), "timeline": timeline,
        }
    return out


def regdoc_targets(narratives: list[dict[str, Any]], *, as_of: str | None = None,
                   window: int = 90) -> list[dict[str, Any]]:
    """ADR 009 Phase B input: [{instrument_key, label, url}] for tracked instruments,
    preferring an in.gov.br DOU citation (full text) among the instrument's cards."""
    as_of = as_of or run_date_today()
    horizon = int(_f("ONCA_REG_DEADLINE_HORIZON", DEADLINE_HORIZON))
    include_com = bool(int(_f("ONCA_REG_INCLUDE_COMUNICADOS", 0)))
    groups = threads(narratives, as_of=as_of, recency=window,
                     include_comunicados=include_com, horizon=horizon)
    out: list[dict[str, Any]] = []
    for key, g in groups.items():
        num = _instrument_number(key)
        # DOU slugs write the number with the pt-BR thousands dot ("5.336"), so match the
        # number with an optional separator, bounded by non-digits.
        num_pat = None
        if num:
            core = num if len(num) < 4 else num[:-3] + r"\.?" + num[-3:]
            num_pat = re.compile(rf"(?<!\d){core}(?!\d)")
        dou_url = None
        for m in g.get("mentions") or []:
            for c in m.get("citations") or []:
                u = c.get("url") if isinstance(c, dict) else None
                if not u or "in.gov.br" not in str(u):
                    continue
                # Scope to THIS instrument: a thread aggregates cards that may cite other
                # acts' DOU pages — require the instrument number in the URL slug, else we'd
                # store the wrong document (nexus, cf. #51).
                if num_pat and num_pat.search(str(u)):
                    dou_url = u
                    break
            if dou_url:
                break
        # #294: an instrument BCB's API serves is fetched there (consolidated text), so it
        # is a target even when no card cites its DOU page.
        if dou_url or reg_documents.bcb_target(key):
            out.append({"instrument_key": key, "label": g.get("label"), "url": dou_url})
    return out


#: A stored two-version diff is shown on the card for this long after it was found.
CONSOLIDATED_DIFF_DAYS = 30


def consolidated_for(instrument_key: str, index: dict[str, Any] | None, *,
                     as_of: str | None = None) -> dict[str, Any] | None:
    """#294: what the regulator's consolidated text says about this instrument, for its card.

    {source, versao, url, revoked, fetched, amendments (latest 3, newest first), diff} or
    None. The amendments are BCB's own `Atualizacoes` (sourced, not inference); `diff` is
    the regdocs section diff between the two latest BCB versions, when found recently."""
    rec = (index or {}).get(instrument_key) or {}
    bcb = rec.get("bcb") or {}
    if not bcb:
        return None
    as_of = as_of or run_date_today()
    diff = None
    for v in reversed(rec.get("versions") or []):
        if (v.get("source") or "dou") != "bcb":
            continue
        d = v.get("diff")
        age = _days_between(as_of, v.get("fetched") or "")
        # a re-layout of the same text (0 units changed) is not a change to report
        real = d and (d.get("added") or d.get("removed") or d.get("modified"))
        if real and age is not None and 0 <= age <= CONSOLIDATED_DIFF_DAYS:
            diff = {"summary": d.get("summary"), "found": v.get("fetched"),
                    "added": d.get("added"), "removed": d.get("removed"),
                    "modified": d.get("modified")}
        break                       # only the latest BCB version counts
    amendments = list(reversed((bcb.get("amendments") or [])[-3:]))
    if not amendments and not diff and not bcb.get("revoked"):
        return None
    return {"source": "BCB", "versao": bcb.get("versao"), "url": bcb.get("url"),
            "revoked": bool(bcb.get("revoked")), "fetched": bcb.get("fetched"),
            "amendments": amendments, "diff": diff}


def consolidated_sentence(c: dict[str, Any] | None) -> str:
    """One narrative sentence for the card (and for the agent that grounds on it)."""
    if not c:
        return ""
    ver = f", versão {c['versao']}" if c.get("versao") else ""
    out = f" Texto consolidado (BCB{ver})"
    if c.get("revoked"):
        out += ": norma revogada ou cancelada"
    elif c.get("amendments"):
        a = c["amendments"][0]
        out += f": última alteração pela {a['act']} — {a['detail'][:200]}"
    out += "."
    if c.get("diff") and c["diff"].get("summary"):
        out += f" Diferença para a versão anterior arquivada: {c['diff']['summary'][:240]}."
    return out


def _deadline_basis(c: dict[str, Any]) -> str:
    """#378: where the deadline came from, said on the card (sourced vs. inferred)."""
    if c.get("deadline_source") == "ato":
        return ", data do texto do próprio ato"
    if c.get("deadline_source") == "narrativa":
        return ", data citada na cobertura (confirmar no ato)"
    return ""


def build_lifecycle_card(lc: dict[str, Any]) -> dict[str, Any]:
    """A feed-ready card for one instrument's lifecycle thread (grounded, labeled)."""
    def _fmt(d: str) -> str:
        try:
            return feature_store._parse(d).strftime("%d/%m")
        except Exception:
            return d

    score = _reg_score({"days_to_deadline": lc["days_to_deadline"]})
    dtd, deadline = lc["days_to_deadline"], lc["deadline"]
    alert = bool(deadline and dtd is not None and 0 <= dtd <= ALERT_WITHIN)
    arc = " → ".join(
        f"{STAGE_LABELS[s]} ({_fmt(next(m['date'] for m in lc['timeline'] if m['stage'] == s))})"
        for s in lc["stages_seen"]
    )
    industries = list(lc.get("industries") or _industries_for(lc["domain"]))  # #195
    ind_pt = ", ".join(_INDUSTRY_PT.get(s, s) for s in industries)
    changes = reg_change.parse_changes(
        " ".join((m.get("summary") or "") for m in lc.get("timeline") or [])[:3000],
        self_key=lc["instrument"])
    head = f"Ciclo regulatório: {lc['label']} — estágio atual {STAGE_LABELS[lc['current_stage']]}."
    if arc:
        head += f" Progressão: {arc}."
    if deadline:
        head += f" Prazo: vence em {_fmt(deadline)}" + (f" (faltam {dtd} dias)" if dtd is not None else "")
        head += _deadline_basis(lc) + "."
    head += f" Afeta: {lc['domain']} (exposição provável: {ind_pt})."
    head += _exposed_sentence(lc.get("exposed"))
    if changes:
        head += f" Mudanças: {reg_change.summarize_changes(changes)}."
    head += consolidated_sentence(lc.get("consolidated"))
    tail = (" Ciclo derivado do encadeamento de menções ao instrumento na fonte "
            "reguladora — estágio e urgência são inferência; cada menção cita a fonte.")

    citations = _instrument_citations(lc["instrument"], lc["label"], list(reversed(lc["timeline"])))
    return {
        "id": f"reg-lifecycle-{lc['instrument']}",
        "kind": "regulatory_lifecycle",
        "axis": "regulatory_lifecycle",
        "subject_type": "instrument",
        "instrument": lc["instrument"],
        "instrument_label": lc["label"],
        "domain": lc["domain"],
        "industries": industries,
        # #70: precise cohort for DISPLAY (chips); `industries` is overridden recall-first at feed-build for scoping.
        "affected_industries": industries,
        "industries_source": lc.get("industries_source") or "domain",  # #195
        "compliance_tags": list(lc.get("compliance_tags") or []),
        "changes": changes,
        "n_changes": len(changes),
        # ADR 009 §3: the LLM change-record (rated impact/blast/difficulty), when drafted.
        "change_record": lc.get("change_record"),
        "consolidated": lc.get("consolidated"),          # #294
        "deadline": deadline,
        "days_to_deadline": dtd,
        "deadline_source": lc.get("deadline_source"),  # #378
        "deadline_cue": lc.get("deadline_cue"),
        "status": lc["status"],
        "current_stage": lc["current_stage"],
        "stages_seen": lc["stages_seen"],
        "n_developments": lc["n_dates"],
        "entity": None,
        "entities": [o["entity"] for o in lc.get("exposed") or []],
        "lenses": ["regulatory"],
        "is_alert": alert,
        "is_inference": True,
        "threat_score": score,
        "threat_factors": {"current_stage": lc["current_stage"],
                           "stages": len(lc["stages_seen"]), "n_dates": lc["n_dates"]},
        "threat_score_note": "estimated_v1_reg_lifecycle",
        "swot_hint": {"dimension": "T", "sign": "-", "instrument": lc["instrument"],
                      "domain": lc["domain"]},
        "narrative": head + tail,
        "citations": citations,
        "source_ids": [],
        "mode": "derived",
        "run_date": lc["last_updated"],
        "run_at": run_at_now(),
        "as_of": lc["last_updated"],
        "data_as_of": {"first_seen": lc["first_seen"], "last_updated": lc["last_updated"]},
    }


def publish_lifecycles(lifecycles: dict[str, dict[str, Any]], bucket: str, *,
                       s3: Any | None = None, as_of: str | None = None) -> int:
    """Overwrite reg_lifecycle/{id}.json (full) + reg_lifecycle/index.json (feed cards)."""
    import datetime as _dt
    s3 = s3 or boto3.client("s3")
    as_of = as_of or run_date_today()
    cards = []
    for key, lc in lifecycles.items():
        s3.put_object(
            Bucket=bucket, Key=f"{REG_LIFECYCLE_PREFIX}{key}.json",
            Body=json.dumps(lc, ensure_ascii=False, indent=2).encode("utf-8"),
            ContentType="application/json", CacheControl="no-cache",
        )
        cards.append(build_lifecycle_card(lc))
    cards.sort(key=lambda c: (c["run_date"], c["threat_score"]), reverse=True)
    s3.put_object(
        Bucket=bucket, Key=REG_LIFECYCLE_INDEX_KEY,
        Body=json.dumps({
            "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "as_of": as_of, "cards": cards,
        }, ensure_ascii=False).encode("utf-8"),
        ContentType="application/json", CacheControl="no-cache",
    )
    return len(cards)


# --- #198: direct intake of classified official acts ---------------------------------------
# Instrument threads used to come only out of entity narratives, so a sector-wide act that
# names no company (Res. Susep 96, Portaria Previc 728, LC 237) never became a card. Official
# acts classified at ingest (federal_acts: severity + industries) are kept in a durable store,
# accumulated across runs like sector_events (a digest only holds one run), and each one
# becomes an "act-intake" pseudo-narrative that threads ONLY its own instrument.
REG_ACTS_KEY = "reg_acts/index.json"
ACT_INTAKE_SEVERITIES = ("medium", "high", "critical")
_SEV_SCORE = {"medium": 0.4, "high": 0.6, "critical": 0.8}
_ACT_FIELDS = ("id", "source", "organ", "doc_type", "title", "subject", "date", "url",
               "industries", "compliance_tags", "severity", "severity_reason")


def _digest_items(digest: dict[str, Any] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key, section in (digest or {}).items():
        if key == "news" or not isinstance(section, dict):
            continue
        for it in ((section.get("items") or []) + (section.get("context") or [])
                   + (section.get("acts") or [])):   # "official_acts" (#198)
            if isinstance(it, dict):
                out.append(it)
    return out


def acts_from_digest(digest: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Official acts worth a radar card: ``kind=regulatory``, severity ≥ medium, classified
    to ≥1 industry or a compliance tag, and named as a known instrument."""
    out: dict[str, dict[str, Any]] = {}
    for it in _digest_items(digest):
        if it.get("kind") != "regulatory" or it.get("query_kind") == "sector":
            continue
        if str(it.get("severity") or "").lower() not in ACT_INTAKE_SEVERITIES:
            continue
        if not (it.get("industries") or it.get("compliance_tags")):
            continue
        key = own_instrument(it.get("title"))
        if not key or not it.get("id"):
            continue
        rec = {f: it.get(f) for f in _ACT_FIELDS if it.get(f) is not None}
        rec["text"] = str(it.get("text") or "")[:1500]
        rec["instrument_key"] = key
        out.setdefault(str(it["id"]), rec)
    return list(out.values())


def merge_acts(store: dict[str, Any] | None, acts: list[dict[str, Any]], *, as_of: str,
               window: int) -> dict[str, Any]:
    """Fold this run's acts into the store (first-seen kept); drop acts older than ``window``."""
    known = dict((store or {}).get("acts") or {})
    for a in acts:
        prev = known.get(a["id"])
        known[a["id"]] = {**a, "first_seen": (prev or {}).get("first_seen") or as_of}
    keep = {}
    for i, a in known.items():
        gap = _days_between(as_of, str(a.get("date") or a.get("first_seen") or "")[:10])
        if gap is not None and 0 <= gap <= window:
            keep[i] = a
    return {"as_of": as_of, "acts": keep}


def act_narratives(store: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Pseudo-narratives for :func:`threads` — one per stored act, dated by publication."""
    out: list[dict[str, Any]] = []
    for a in ((store or {}).get("acts") or {}).values():
        title = str(a.get("title") or "").strip()
        body = str(a.get("text") or "")
        if body.upper().startswith(title.upper()):
            body = body[len(title):].strip()
        date = str(a.get("date") or a.get("first_seen") or "")[:10]
        out.append({
            "id": f"act-{a['id']}",
            "act_intake": True,
            "instrument_key": a.get("instrument_key"),
            "narrative": f"{title}. {body}".strip(),
            "run_date": date,
            "threat_score": _SEV_SCORE.get(str(a.get("severity") or "").lower(), 0.4),
            "severity": a.get("severity"),
            "citations": ([{"url": a["url"], "title": title, "source": a.get("source") or "DOU"}]
                          if a.get("url") else []),
            "source_ids": [a["id"]],
            "source_acts": [{"ref": title, "industries": a.get("industries") or [],
                             "compliance_tags": a.get("compliance_tags") or [],
                             "severity": a.get("severity")}],
        })
    return out


def load_acts(bucket: str, s3: Any) -> dict[str, Any]:
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=REG_ACTS_KEY)["Body"].read())
    except Exception as exc:
        if "NoSuchKey" not in str(exc) and "Not Found" not in str(exc):
            print(f"Warning: reg_acts store unreadable, not overwriting: {exc}")
            return {"unreadable": True}
        return {}


def update_acts(bucket: str, s3: Any, *, as_of: str, window: int) -> dict[str, Any]:
    """Load the store, fold in the latest digest's acts, publish. Never overwrites an
    unreadable store (a transient read error must not wipe the accumulated acts)."""
    from src.synth import digest_io

    store = load_acts(bucket, s3)
    if store.get("unreadable"):
        return {}
    digest = digest_io.load_latest_digest_from_s3(bucket)
    store = merge_acts(store, acts_from_digest(digest), as_of=as_of, window=window)
    try:
        s3.put_object(Bucket=bucket, Key=REG_ACTS_KEY, ContentType="application/json",
                      Body=json.dumps(store, ensure_ascii=False).encode("utf-8"))
    except Exception as exc:  # pragma: no cover
        print(f"Warning: reg_acts publish failed: {exc}")
    return store


def _sync_regdocs(recent: list[dict[str, Any]], digests_bucket: str, s3: Any, *,
                  run_date: str, window_days: int) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """ADR 009 Phase B (#294): fetch + version the full text of the tracked instruments into
    regdocs/ BEFORE the cards are built, so each card can carry what the regulator's
    consolidated text says — and (#378) the act's own effective date. BCB/CMN norms come from
    BCB's API, the rest from DOU. No LLM. Content-hash-cached and time-boxed, so steady-state
    runs only write changed docs. Returns (report | None, index)."""
    regdocs = None
    regdoc_index: dict[str, Any] = {}
    if os.environ.get("ONCA_REGDOCS", "false").lower() in ("1", "true", "yes"):
        try:
            bucket = os.environ.get("ONCA_RAW_BUCKET") or digests_bucket
            targets = regdoc_targets(recent, as_of=run_date, window=window_days)
            regdocs = reg_documents.sync_documents(
                targets, bucket, s3=s3, as_of=run_date,
                budget_s=_f("ONCA_REGDOCS_BUDGET_S", 120))
            regdoc_index = regdocs.pop("index", {}) or {}
            print(f"regdocs: targets={regdocs['targets']} stored={len(regdocs['stored'])} "
                  f"unchanged={regdocs['unchanged']} skipped={regdocs['skipped']} "
                  f"deferred={regdocs['deferred']} errors={len(regdocs['errors'])}")
            for e in regdocs["errors"][:5]:
                print(f"regdocs error {e['key']}: {e['error']}")
        except Exception as exc:  # pragma: no cover - best-effort, never blocks
            print(f"Warning: regdocs sync failed: {exc}")
    return regdocs, regdoc_index


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Load recent history, emit regulatory-instrument radar narratives."""
    digests_bucket = os.environ.get("ONCA_DIGESTS_BUCKET")
    if not digests_bucket:
        return {"statusCode": 200, "body": json.dumps({"status": "no_digests_bucket"})}

    window_days = int(_f("ONCA_REG_WINDOW_DAYS", _f("ONCA_FEATURE_WINDOW_DAYS", 90)))
    s3 = boto3.client("s3")
    run_date = run_date_today()

    recent = feature_store.load_history(digests_bucket, window_days, s3=s3)
    # #198: + one pseudo-narrative per classified official act (sector-wide, entity-less)
    acts_store = update_acts(digests_bucket, s3, as_of=run_date,
                             window=int(_f("ONCA_REG_RECENCY_DAYS", RECENCY_DAYS)))
    recent = recent + act_narratives(acts_store)
    regdocs, regdoc_index = _sync_regdocs(recent, digests_bucket, s3, run_date=run_date,
                                          window_days=window_days)
    # #378: effective dates from each tracked act's own text (regdocs) — the CRO calendar.
    act_dl: dict[str, dict[str, Any]] = {}
    if regdoc_index:
        try:
            act_dl = act_deadlines_from_index(
                regdoc_index, os.environ.get("ONCA_RAW_BUCKET") or digests_bucket, s3,
                as_of=run_date, horizon=int(_f("ONCA_REG_DEADLINE_HORIZON", DEADLINE_HORIZON)))
            print(f"act deadlines: {len(act_dl)} of {len(regdoc_index)} tracked acts")
        except Exception as exc:  # pragma: no cover - best-effort, never blocks
            print(f"Warning: act deadlines failed: {exc}")
    cands = nominate(recent, as_of=run_date, act_deadlines=act_dl)
    # ANS rules → the tracked health-plan operators (CNPJ-resolved by the ANS IGR store)
    ans_ops: list[dict[str, Any]] = []
    try:
        from src.ingest import ans_igr

        ans_ops = ans_operators(ans_igr.load_index(digests_bucket, s3=s3))
    except Exception as exc:  # pragma: no cover - best-effort, never blocks
        print(f"Warning: ANS operators unavailable: {exc}")
    for cand in cands:
        cand["exposed"] = exposed_for(cand["instrument"], ans_ops)

    # ADR 009 §3: rate changes with a bounded LLM (labeled inference). Gated OFF by default
    # (Bedrock cost). One shared budget across radar cards + lifecycles; the concrete
    # blast-radius n_entities comes from the registry industry counts, not the model.
    llm_on = os.environ.get("ONCA_REG_LLM", "false").lower() in ("1", "true", "yes")
    llm_budget = int(_f("ONCA_REG_LLM_MAX", 20))
    ind_counts: dict[str, int] = {}
    n_records = 0
    if llm_on:
        try:
            from src.synth import feature_store as _fs

            for inds in _fs.load_industry_map().values():
                for i in inds:
                    ind_counts[i] = ind_counts.get(i, 0) + 1
        except Exception as exc:  # pragma: no cover
            print(f"Warning: industry counts unavailable, §3 off: {exc}")
            llm_on = False

    def _consolidated(instrument: str) -> dict[str, Any] | None:
        return consolidated_for(instrument, regdoc_index, as_of=run_date) if regdoc_index else None

    keys: list[str] = []
    fired = {c["instrument"] for c in cands}
    for cand in cands:
        rec = None
        if llm_on and n_records < llm_budget:
            try:
                from src.synth import reg_change_record

                changes = reg_change.parse_changes(
                    " ".join((d.get("narrative") or "") for d in cand.get("drivers") or [])[:3000],
                    self_key=cand["instrument"])
                rec = reg_change_record.record_for(
                    cand.get("label", ""), cand.get("domain", ""), changes, ind_counts,
                    effective_date=cand.get("deadline"), industries=cand.get("industries"))
                if rec:
                    n_records += 1
            except Exception as exc:  # pragma: no cover
                print(f"Warning: radar change-record failed: {exc}")
        key = _write(build_narrative(cand, change_record=rec,
                                     consolidated=_consolidated(cand["instrument"])),
                     digests_bucket, s3)
        if key:
            keys.append(key)

    # Same-day retraction: a regulatory card written today whose instrument no longer
    # clears the RAW gate (dropped out of the window) is invalidated.
    recency = int(_f("ONCA_REG_RECENCY_DAYS", RECENCY_DAYS))
    horizon = int(_f("ONCA_REG_DEADLINE_HORIZON", DEADLINE_HORIZON))
    include_com = bool(int(_f("ONCA_REG_INCLUDE_COMUNICADOS", 0)))
    qualifying = set(threads(recent, as_of=run_date, recency=recency,
                             include_comunicados=include_com, horizon=horizon,
                             act_deadlines=act_dl).keys())
    retracted = _retract_same_day(digests_bucket, s3, run_date, qualifying)

    # Wave 2: the full regulatory-lifecycle thread — stage progression per instrument.
    n_lifecycles = 0
    try:
        lifecycles = build_lifecycles(recent, as_of=run_date, window=window_days,
                                      act_deadlines=act_dl)
        # §3 continues on the lifecycles with the REMAINING shared budget (radar cards drew
        # from it first).
        if llm_on and n_records < llm_budget:
            try:
                from src.synth import reg_change_record

                n_records += reg_change_record.enrich_lifecycles(
                    lifecycles, industry_counts=ind_counts,
                    max_records=llm_budget - n_records)
            except Exception as exc:  # pragma: no cover - best-effort
                print(f"Warning: reg change-record drafting failed: {exc}")
        if llm_on:
            print(f"reg change-records: drafted={n_records}")
        for key_, lc in lifecycles.items():
            lc["consolidated"] = _consolidated(key_)
            lc["exposed"] = exposed_for(key_, ans_ops)
        n_lifecycles = publish_lifecycles(lifecycles, digests_bucket, s3=s3, as_of=run_date)
    except Exception as exc:  # pragma: no cover - best-effort
        print(f"Warning: regulatory lifecycle publish failed: {exc}")

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "status": "ok",
                "as_of": run_date,
                "window_days": window_days,
                "nominated": len(cands),
                "emitted": len(keys),
                "lifecycles": n_lifecycles,
                "change_records": n_records,
                "act_deadlines": len(act_dl),  # #378
                "regdocs": ({"stored": len(regdocs["stored"]), "unchanged": regdocs["unchanged"],
                             "skipped": regdocs["skipped"], "deferred": regdocs["deferred"],
                             "errors": len(regdocs["errors"]),
                             "with_consolidated": sum(1 for k in regdoc_index
                                                      if consolidated_for(k, regdoc_index, as_of=run_date))}
                            if regdocs else None),
                "instruments": [
                    f"{c['instrument']}"
                    + (f"@{c['deadline']}" if c["deadline"] else "")
                    for c in cands
                ],
                "keys": keys,
                "retracted": sorted(retracted),
            }
        ),
    }


def _retract_same_day(bucket: str, s3: Any, run_date: str, qualifying: set[str]) -> list[str]:
    """Delete same-day regulatory cards for instruments that fell out of the window."""
    prefix = f"{feature_store.NARRATIVES_PREFIX}{run_date}/regulatory-"
    out: list[str] = []
    try:
        resp = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
    except Exception as exc:  # pragma: no cover - best-effort
        print(f"Warning: list regulatory cards failed: {exc}")
        return out
    for obj in resp.get("Contents") or []:
        key = obj["Key"]
        inst = key[len(prefix):].removesuffix(".json")
        if inst in qualifying:
            continue
        try:
            s3.delete_object(Bucket=bucket, Key=key)
            out.append(inst)
        except Exception as exc:  # pragma: no cover - best-effort
            print(f"Warning: retract regulatory card {key} failed: {exc}")
    return out


def _write(narrative: dict[str, Any], bucket: str, s3: Any) -> str | None:
    date = str(narrative.get("run_date") or narrative.get("as_of") or "unknown")[:10]
    key = f"{feature_store.NARRATIVES_PREFIX}{date}/{narrative['id']}.json"
    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(narrative, ensure_ascii=False, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
        return key
    except Exception as exc:  # pragma: no cover - write is best-effort
        print(f"Warning: write regulatory narrative failed: {exc}")
        return None
