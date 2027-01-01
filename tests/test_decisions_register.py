"""#425 — the decision register: list, detail, export; only what people recorded leaves Onça."""
import base64
import re
import datetime as dt
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.dashboard import decisions_api as api
from src.dashboard import decisions_register as reg
from src.dashboard import pdf_lite
from src.synth import decision_log as dl
from tests.test_tenant_decisions import Table

AGENT_TEXT = "RECOMENDACAO-DO-AGENTE ampliar a carteira consignada"
BRIEF_TEXT = "DIVERGENCIA-DO-BRIEFING"
TODAY = dt.date.today().isoformat()


def _pdf_text(b: bytes) -> str:
    from pypdf import PdfReader

    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(b)).pages)


@pytest.fixture
def tbl(monkeypatch):
    t = Table()
    monkeypatch.setattr(dl._er, "_table", lambda table=None: table or t)
    monkeypatch.setattr(dl._er, "_log", lambda *a, **k: None)
    return t


def _dec(tenant="acme", actor="u1", officer="board", **k):
    base = dict(officer=officer, recommendation=AGENT_TEXT, verdict="aprovado", actor=actor,
                tenant=tenant, rationale="Margem acima do mínimo; revisar no próximo trimestre.",
                question="Como responder à queda de margem em consignado?",
                context_id=None, sources=[{"source": "BCB IF.data", "as_of": "2026-09-30",
                                           "url": "https://www3.bcb.gov.br/ifdata/", "text": "NÃO GUARDAR"}])
    base.update(k)
    return dl.record_decision(**base)


# --- the record -------------------------------------------------------------------------
def test_new_decisions_carry_review_date_question_author_and_clean_sources(tbl):
    d = _dec()
    created = dt.datetime.fromisoformat(d["created_at"].replace("Z", "+00:00")).date()
    assert d["review_at"] == (created + dt.timedelta(days=90)).isoformat()
    assert d["question"].startswith("Como responder")
    assert d["recommendation_by"] == "agent"
    assert d["sources"] == [{"source": "BCB IF.data", "as_of": "2026-09-30", "url": "https://www3.bcb.gov.br/ifdata/"}]
    with pytest.raises(ValueError):
        _dec(recommendation_by="robot")
    bad = _dec(context_id="traj-x2", sources=[{"source": "x", "url": "javascript:alert(1)"}])
    assert bad["sources"] == [{"source": "x", "as_of": None, "url": None}]


def test_legacy_decisions_get_the_review_date_on_read():
    d = {"created_at": "2026-01-10T12:00:00+00:00", "outcome": "pendente"}
    assert dl.review_date(d) == "2026-04-10"
    assert reg.status_of(d, "2026-04-11") == "vencida"
    assert reg.status_of(d, "2026-04-10") == "aberta"
    assert reg.status_of({**d, "outcome": "favoravel"}, "2027-01-01") == "concluida"


def test_board_wording_counts_as_written_by_a_person():
    assert reg.decided_by({"recommendation_by": "person"}) == "person"
    assert reg.decided_by({"rationale": "Modificada a partir da opção opt-2 do briefing."}) == "person"
    assert reg.decided_by({"rationale": "ok"}) == "agent"


# --- labels -----------------------------------------------------------------------------
def test_every_part_is_labelled_and_the_viewer_sees_voce(tbl):
    d = _dec()
    r = reg.row(d, tenant="acme", viewer="u1", today=TODAY)
    assert r["recorded_by"] == "você"
    assert r["decided_text"] == {"text": AGENT_TEXT, "by": "agent"}
    assert r["by"]["verdict"] == r["by"]["rationale"] == r["by"]["outcome"] == "person"
    other = reg.row(d, tenant="acme", viewer="u2", today=TODAY)["recorded_by"]
    assert other.startswith("membro ") and other == reg.member_label("u1", tenant="acme")
    # the code differs per company, so it can't be matched across tenants
    assert reg.member_label("u1", tenant="acme") != reg.member_label("u1", tenant="beta")


# --- the export allow-list (owner, 2026-12-27) ---------------------------------------------
_AGENT_KEYS = {"decided_text", "recommendation", "board_pack", "options", "dissents", "by", "run_id"}


def test_export_fields_never_include_agent_written_parts():
    assert not _AGENT_KEYS & set(reg.EXPORT_FIELDS)
    assert set(reg.PERSON_FIELDS) - {"verdict", "outcome"} <= set(reg.EXPORT_FIELDS)


def test_pdf_and_csv_hold_what_people_recorded_and_not_the_agents_text(tbl):
    d = _dec()
    r = reg.row(d, tenant="acme", viewer="u1", today=TODAY)
    r["decided_text"]["text"] += " " + BRIEF_TEXT            # whatever an agent wrote, anywhere
    rec = reg.for_export(r, tenant="acme", raw=d)
    sha = reg.content_hash([rec])
    pdf = _pdf_text(reg.to_pdf([rec], export_id="EXP-T", sha=sha, scope="decisão x"))
    csv = reg.to_csv([rec])
    for out in (pdf, csv, json.dumps(rec, ensure_ascii=False)):
        assert "RECOMENDACAO-DO-AGENTE" not in out and BRIEF_TEXT not in out
        assert "você" not in out
    assert "Fundamentação" in pdf and "Margem acima do mínimo" in pdf
    assert "Como responder à queda de margem" in pdf and sha in pdf.replace("\n", "")
    assert "www3.bcb.gov.br/ifdata" in pdf and "NÃO GUARDAR" not in pdf
    assert "u1" not in csv and "você" not in csv


def test_a_board_that_rewrote_the_option_has_its_text_exported(tbl):
    d = _dec(recommendation="Reduzir o prazo médio para 60 meses", recommendation_by="person")
    rec = reg.for_export(reg.row(d, tenant="acme", viewer="u1", today=TODAY), tenant="acme", raw=d)
    assert rec["person_text"] == "Reduzir o prazo médio para 60 meses"
    assert "Reduzir o prazo médio" in _pdf_text(reg.to_pdf([rec], export_id="E", sha="0" * 64, scope="s"))


def test_hash_is_stable_and_csv_cells_cannot_run_as_formulas(tbl):
    d = _dec(rationale="=HYPERLINK(\"http://x\")")
    rec = reg.for_export(reg.row(d, tenant="acme", viewer=None, today=TODAY), tenant="acme", raw=d)
    assert reg.content_hash([rec]) == reg.content_hash([json.loads(json.dumps(rec))])
    assert reg.content_hash([rec]) != reg.content_hash([{**rec, "rationale": "x"}])
    assert "'=HYPERLINK" in reg.to_csv([rec])


def test_long_registers_paginate_and_every_page_has_the_footer():
    rec = {k: None for k in reg.EXPORT_FIELDS}
    rec.update(decision_id="a" * 16, created_at="2026-12-01T10:00:00+00:00", board_name="Risco",
               verdict_label="Aprovada", rationale="texto longo " * 60, recorded_by="membro ABC123",
               status_label="em aberto", review_at="2027-03-01", sources=[])
    pdf = reg.to_pdf([dict(rec, decision_id=f"{i:016x}") for i in range(12)], export_id="EXP-L",
                     sha="f" * 64, scope="todas")
    from pypdf import PdfReader

    pages = PdfReader(io.BytesIO(pdf)).pages
    assert len(pages) > 2
    assert all("EXP-L" in p.extract_text() and "página" in p.extract_text() for p in pages)


def test_wrap_never_exceeds_the_line():
    for ln in pdf_lite.wrap("palavra " * 40 + "https://exemplo.gov.br/" + "x" * 300, 200):
        assert pdf_lite.text_width(ln, pdf_lite.BODY) <= 200


# --- filters ------------------------------------------------------------------------------
def test_filters_by_board_period_status_and_accent_free_text():
    rows = [reg.row({"decision_id": "1", "officer": "risk", "created_at": "2026-11-02T00:00:00+00:00",
                     "rationale": "Exposição à liquidação"}, tenant="t", viewer=None, today="2026-12-27"),
            reg.row({"decision_id": "2", "officer": "cso", "created_at": "2026-12-20T00:00:00+00:00",
                     "rationale": "outro", "outcome": "neutro"}, tenant="t", viewer=None, today="2026-12-27")]
    ids = lambda **f: [r["decision_id"] for r in rows if reg.matches(r, **f)]
    assert ids(board="risk") == ["1"]
    assert ids(frm="2026-12-01") == ["2"] and ids(to="2026-11-30") == ["1"]
    assert ids(status="concluida") == ["2"] and ids(status="aberta") == ["1"]
    assert ids(q="exposicao LIQUIDACAO") == ["1"]


# --- the API: tenant boundary, plans, journal ---------------------------------------------
def _ev(tenant="acme", sub="u1", path="/api/me/decisions", **qs):
    claims = {"sub": sub}
    if tenant:
        claims["custom:tenant"] = tenant
    return {"rawPath": path, "queryStringParameters": qs or None,
            "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}


@pytest.fixture
def live(tbl, monkeypatch):
    """Two companies, two decisions each; journal and history recorded in memory."""
    from src.dashboard import tenant_config

    monkeypatch.setattr(tenant_config, "get_tenant_config", lambda t, **k: {"tier": "saas"})
    monkeypatch.setattr(dl, "list_tenant_decisions", lambda t, **k: [
        dict(i) for i in tbl.items.values() if i.get("dec_tenant") == t])
    seen = {"history": [], "journal": []}
    monkeypatch.setattr(dl, "decision_history", lambda did, **k: seen["history"].append(did) or [])
    monkeypatch.setattr(api, "_journal", lambda subj, by, det: seen["journal"].append((subj, by, det)) or True)
    mine = [_dec(context_id=f"traj-a{i}") for i in range(2)]
    theirs = [_dec(tenant="beta", actor="v1", context_id=f"traj-b{i}") for i in range(2)]
    return {"mine": mine, "theirs": theirs, **seen}


def test_list_shows_only_the_callers_company(live):
    out = json.loads(api.lambda_handler(_ev(), None)["body"])
    assert {d["decision_id"] for d in out["decisions"]} == {d["decision_id"] for d in live["mine"]}
    assert out["counts"]["aberta"] == 2


def test_another_companys_decision_is_not_found_and_its_journal_is_never_read(live):
    foreign = live["theirs"][0]["decision_id"]
    assert api.lambda_handler(_ev(id=foreign), None)["statusCode"] == 404
    r = api.lambda_handler(_ev(path="/api/me/decisions/export", id=foreign, format="pdf"), None)
    assert r["statusCode"] == 404
    assert live["history"] == [] and live["journal"] == []


def test_detail_reads_history_after_the_tenant_check(live):
    did = live["mine"][0]["decision_id"]
    out = json.loads(api.lambda_handler(_ev(id=did), None)["body"])
    assert out["decision"]["decided_text"]["by"] == "agent" and live["history"] == [did]


@pytest.mark.parametrize("ev,code", [(_ev(tenant=None), 403), (_ev(tenant="ind-0123456789abcdef"), 403),
                                     (_ev(status="x"), 400), (_ev(id="../x"), 400), (_ev(**{"from": "12/01"}), 400)])
def test_refusals(live, ev, code):
    assert api.lambda_handler(ev, None)["statusCode"] == code


def test_entry_plan_has_no_register(live, monkeypatch):
    from src.dashboard import tenant_config

    monkeypatch.setattr(tenant_config, "get_tenant_config", lambda t, **k: {"tier": "entry"})
    assert api.lambda_handler(_ev(), None)["statusCode"] == 403


def test_export_is_journaled_with_its_hash_and_headers(live):
    r = api.lambda_handler(_ev(path="/api/me/decisions/export", format="pdf"), None)
    assert r["statusCode"] == 200 and r["isBase64Encoded"]
    pdf = base64.b64decode(r["body"])
    assert pdf.startswith(b"%PDF-1.4") and "RECOMENDACAO-DO-AGENTE" not in _pdf_text(pdf)
    (subj, by, det), = live["journal"]
    assert subj == "DECISIONS#acme" and by.startswith("membro ") and "u1" not in json.dumps(det)
    assert det["sha256"] == r["headers"]["x-onca-content-sha256"] and det["n"] == 2
    assert det["export_id"] == r["headers"]["x-onca-export-id"]


def test_csv_export_of_one_decision(live):
    did = live["mine"][1]["decision_id"]
    r = api.lambda_handler(_ev(path="/api/me/decisions/export", format="csv", id=did), None)
    assert r["statusCode"] == 200 and did in r["body"] and "RECOMENDACAO" not in r["body"]
    assert live["journal"][0][0] == f"DECISION#{did}"


def test_an_export_that_cannot_be_journaled_is_not_handed_out(live, monkeypatch):
    monkeypatch.setattr(api, "_journal", lambda *a: False)
    assert api.lambda_handler(_ev(path="/api/me/decisions/export"), None)["statusCode"] == 503


def test_board_decision_keeps_question_and_sources_from_the_run(monkeypatch):
    """decide_board_brief hands the run's question, its cited sources and who wrote the text."""
    from src.dashboard import act_api

    src = Path(act_api.__file__).read_text(encoding="utf-8")
    fn = src[src.index("def _act_decide_board_brief"):src.index("def ", src.index("def _act_decide_board_brief") + 10)]
    assert 'question=run.get("task")' in fn and 'sources=run.get("cited_facts")' in fn
    assert 'recommendation_by="person" if choice == "modificar" else "agent"' in fn


# --- the Decisões view in /exec ------------------------------------------------------------
HTML = (Path(__file__).resolve().parents[1] / "src/dashboard/site/v3/index.html").read_text(encoding="utf-8")


def test_view_tab_route_and_individual_plan_door():
    assert '<a href="#decisoes" data-view="decisoes">Decisões</a>' in HTML
    assert 'if (VIEW === "decisoes") { renderDecisoes(el); return; }' in HTML
    assert 'body.is-ind #viewTabs a[data-view="decisoes"]' in HTML
    assert '(v === "conselho" || v === "decisoes") && isInd()' in HTML


def test_view_reads_only_the_register_api_and_builds_no_export_itself():
    fn = HTML[HTML.index("const DECS = "):HTML.index("// --- #168 decisions from the phone")]
    paths = set(re.findall(r'"(/api/[a-z/]+)', fn))
    assert paths == {"/api/me/decisions", "/api/me/decisions/export"}
    assert "jsPDF" not in fn and "new Blob(" not in fn        # the file comes from the server


def test_view_escapes_every_value_it_shows():
    fn = HTML[HTML.index("function decDetail"):HTML.index("function renderDecisoes")]
    assert fn.count("U.esc(") >= 20
    for field in ("d.question", "d.person_text", "d.rationale", "d.outcome_note", "dt.text"):
        assert f"U.esc({field})" in fn


def test_row_grid_outranks_the_shared_row_style():
    # .hoje-rec (display:block) is declared later; a bare .dc-row lost to it and the row ran on one line.
    assert ".hoje-rec.dc-row { display:grid;" in HTML
    assert not re.search(r"(?m)^\s*\.dc-row \{ display:grid", HTML)


def test_history_and_sources_speak_plainly():
    fn = HTML[HTML.index("function dcSources"):HTML.index("function renderDecisoes")]
    assert "U.esc(h.field)" not in fn                         # no raw field names such as board_adopted
    assert "U.fmtDate(s.as_of)" in fn
    assert '<div class="dc-agent cs-doc">' in fn              # the board pack sits in the agents' box


def test_narrow_phone_tab_padding_comes_after_the_base_rule():
    # Four view tabs clipped the brand to "ON" at 390px: the narrow rule sat before the 15px base rule.
    base = HTML.index('#viewTabs a { min-height:44px; padding:0 15px;')
    narrow = HTML.index("@media (max-width: 480px) { #viewTabs a { padding:0 8px; font-size:13.5px; } }")   # #452
    assert narrow > base
