"""#394: the registry gap the BCB histories expose, measured per conglomerate leader, and a
reviewed plan that closes it.

The #330 dated map attributes a CNPJ root to its **group** through the conglomerate leader's
root. So the gap is counted per leader root (at each row's own date), not per filer: one
leader root attached to the right entity attributes every member of that group, at every
date it led it, and nothing outside those dates.

The plan (``config/registry_cnpj_roots.json``) has three kinds of action, all owner-reviewed:

- ``attach``: roots for an entity that already exists (``entity_registry.add_cnpj_roots``,
  which never takes a root another entity owns);
- ``approve_reviews``: pending ``discovery`` reviews from the BCB authorisations producer,
  held at the #67 prominence gate, whose profile owns the root;
- ``create``: entities for institutions with no registry entity and no review;
- ``aliases``: the ranking's conglomerate label for an existing entity ("YAMAHA MOTOR").

Every function here is pure. ``scripts/registry_gap.py`` does the I/O.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Iterable, Mapping

from src.ingest import bcb_entity_history as eh
from src.ingest import reclamacoes_history as rh

# Words that never identify an institution on their own (legal forms, "bank", places).
_GENERIC = frozenset("""
s a sa s/a ltda bco banco bank banque cfi scfi sccmepp scd ip financeira financiadora
credito financiamento financiamentos investimento investimentos e de do da dos das del la
brasil brasileiro brasileiros sociedade instituicao pagamento pagamentos multiplo
arrendamento mercantil companhia cia hipotecaria em liquidacao extrajudicial
""".split())


def tokens(name: Any) -> list[str]:
    """Distinctive lower-case ASCII tokens of an institution name."""
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    return [t for t in re.split(r"[^a-z0-9]+", s) if t and t not in _GENERIC and len(t) > 1]


def leader_at(emap: Mapping[str, Any], root: str, as_of: Any) -> str:
    """The root a row is attributed through at ``as_of``: its conglomerate leader, else itself."""
    iv = eh.interval_at(emap, root, as_of)
    return (iv or {}).get("leader") or root


def complaint_root(row: Mapping[str, Any], emap: Mapping[str, Any],
                   leaders: Mapping[str, str]) -> str | None:
    """The leader root a complaint-ranking row hangs on, or None (a conglomerate name that is
    not in that quarter's register)."""
    if row.get("kind") == "instituicao" and row.get("cnpj8"):
        return leader_at(emap, row["cnpj8"], row["as_of"])
    return rh.leader_for(leaders, row.get("name"))


def measure(emap: Mapping[str, Any], rate_points: Iterable[tuple[str, str]],
            complaint_rows: Iterable[Mapping[str, Any]],
            leaders_for: Callable[[str], Mapping[str, str]],
            resolve_name: Callable[[str], list[str]] | None = None,
            industries_of: Callable[[str], Iterable[str]] | None = None) -> dict[str, Any]:
    """Unattributed shares and the gap per leader root, with the attribution rules the
    #334/#335 builders use (group level; a conglomerate row falls back to a unique name hit)."""
    gap: dict[str, dict[str, Any]] = {}

    def hit(key: str, kind: str, name: Any) -> None:
        g = gap.setdefault(key, {"rates": 0, "complaints": 0, "names": []})
        g[kind] += 1
        n = str(name or "").strip()
        if n and n not in g["names"] and len(g["names"]) < 4:
            g["names"].append(n)

    rates = rates_un = 0
    for root, as_of in rate_points:
        rates += 1
        if eh.entity_at(emap, root, as_of):
            continue
        rates_un += 1
        iv = eh.interval_at(emap, root, as_of) or {}
        hit(leader_at(emap, root, as_of), "rates", iv.get("name"))
    comps = comps_un = 0
    for r in complaint_rows:
        comps += 1
        lead = complaint_root(r, emap, leaders_for(r["as_of"]))
        if lead and eh.entity_at(emap, lead, r["as_of"]):
            continue
        if r.get("kind") != "instituicao" or not r.get("cnpj8"):
            if resolve_name and rh.resolve_unique(r.get("name"), resolve_name, industries_of):
                continue
        comps_un += 1
        hit(lead or f"name:{rh.name_key(r.get('name'))}", "complaints", r.get("name"))
    return {"rates": rates, "rates_unattributed": rates_un,
            "complaints": comps, "complaints_unattributed": comps_un,
            "rate_share": round(rates_un / rates, 4) if rates else 0.0,
            "complaint_share": round(comps_un / comps, 4) if comps else 0.0,
            "gap": dict(sorted(gap.items(), key=lambda kv: -(kv[1]["rates"] + 50 * kv[1]["complaints"])))}


# --- the reviewed plan -------------------------------------------------------------------

def _root8(v: Any) -> str:
    s = "".join(c for c in str(v or "") if c.isdigit())
    return s[:8] if len(s) >= 8 else ""


def plan_roots(plan: Mapping[str, Any], reviews: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """{root: entity_id} the plan would add. ``reviews``: review_id -> its discovery profile."""
    out: dict[str, str] = {}
    for eid, roots in (plan.get("attach") or {}).items():
        for r in roots:
            out[_root8(r)] = eid
    for rid in plan.get("approve_reviews") or []:
        prof = reviews.get(rid) or {}
        for r in prof.get("cnpj_roots") or []:
            out[_root8(r)] = str(prof.get("entity_id"))
    for c in plan.get("create") or []:
        for r in c.get("cnpj_roots") or []:
            out[_root8(r)] = c["entity_id"]
    return out


def plan_aliases(plan: Mapping[str, Any], reviews: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """{entity_id: names} the plan writes: a new entity's display name and aliases, and the
    names the ``aliases`` section adds to an existing entity."""
    out: dict[str, list[str]] = {eid: list(names) for eid, names in (plan.get("aliases") or {}).items()}
    for rid in plan.get("approve_reviews") or []:
        prof = reviews.get(rid) or {}
        if prof.get("entity_id"):
            out[str(prof["entity_id"])] = [prof.get("display_name") or "", *(prof.get("aliases") or [])]
    for c in plan.get("create") or []:
        out[str(c.get("entity_id"))] = [c.get("display_name") or "", *(c.get("aliases") or [])]
    return {k: [a for a in v if str(a).strip()] for k, v in out.items()}


def validate(plan: Mapping[str, Any], reviews: Mapping[str, Mapping[str, Any]],
             root_owner: Mapping[str, str], entity_ids: Iterable[str],
             alias_owner: Mapping[str, str] | None = None,
             normalize: Callable[[str], str] | None = None) -> list[str]:
    """Every reason the plan must not be applied. Empty means it is safe to apply.

    The done-bar of #394 says no root may move between existing entities, so a root another
    entity already owns is an error here, not merely a refusal at write time. A curated create
    would also take over an ALIAS# key another entity holds (put_entity only guards automated
    writes), so an alias already owned elsewhere is an error too."""
    errs: list[str] = []
    known = set(entity_ids)
    seen: dict[str, str] = {}
    if alias_owner is not None and normalize is not None:
        mine: dict[str, str] = {}
        for eid, names in plan_aliases(plan, reviews).items():
            for a in names:
                na = normalize(a)
                owner = alias_owner.get(na) or mine.get(na)
                if owner and owner != eid:
                    errs.append(f"{eid}: alias {a!r} is held by {owner}")
                mine.setdefault(na, eid)

    def claim(root: str, eid: str, where: str) -> None:
        if len(root) != 8:
            errs.append(f"{where}: bad root {root!r}")
            return
        if root in seen and seen[root] != eid:
            errs.append(f"{where}: root {root} planned for both {seen[root]} and {eid}")
        seen[root] = eid
        owner = root_owner.get(root)
        if owner and owner != eid:
            errs.append(f"{where}: root {root} is owned by {owner}, never moved to {eid}")

    for eid in plan.get("aliases") or {}:
        if eid not in known:
            errs.append(f"aliases: no entity {eid}")
    for eid, roots in (plan.get("attach") or {}).items():
        if eid not in known:
            errs.append(f"attach: no entity {eid}")
        for r in roots:
            claim(_root8(r), eid, f"attach {eid}")
    for rid in plan.get("approve_reviews") or []:
        prof = reviews.get(rid)
        if not prof:
            errs.append(f"approve_reviews: {rid} is not a pending discovery review")
            continue
        eid = str(prof.get("entity_id") or "")
        if eid in known:
            errs.append(f"approve_reviews: {rid} would create {eid}, which exists (attach instead)")
        for r in prof.get("cnpj_roots") or []:
            claim(_root8(r), eid, f"review {rid}")
    for c in plan.get("create") or []:
        eid = str(c.get("entity_id") or "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", eid):
            errs.append(f"create: bad entity_id {eid!r}")
        if eid in known:
            errs.append(f"create: {eid} exists (attach instead)")
        if not c.get("display_name") or not c.get("industries"):
            errs.append(f"create {eid}: display_name and industries are required")
        for r in c.get("cnpj_roots") or []:
            claim(_root8(r), eid, f"create {eid}")
    return errs
