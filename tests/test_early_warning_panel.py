"""#397 M4: the early-warning panel — gated per allowlisted tenant, scoped, worded as a statistical
band, never carrying a CNPJ or the raw BCB name, and never entering the shared feed.json."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.dashboard import early_warning_panel as ewp  # noqa: E402
from src.dashboard import feed_api  # noqa: E402
from src.ml import ew_job  # noqa: E402

LIVE = {"ONCA_EARLY_WARNING_LIVE": "1", "ONCA_EARLY_WARNING_TENANTS": "qa-internal-admin, other"}


def _doc():
    rec = lambda band, rs, p, cnpj: {"cnpj8": cnpj, "name": "BANCO RAW NAME S.A.", "segment": "bank",
                                     "probability_12m": p, "model_score": p, "rank_share": rs, "band": band,
                                     "drivers": [{"driver": "Basileia ratio", "contribution": 0.4},
                                                 {"driver": "1-year change in assets", "contribution": 0.1}]}
    return {"schema": ew_job.SCHEMA, "base_month": 202606, "horizon_months": 12,
            "model_version": "ew-gbm-test", "feature_version": "ew-features-v1",
            "generated_at": "2026-12-07T07:00:00+00:00", "scored_institutions": 891,
            "note": "Statistical risk band ... it is not a statement about any institution.",
            "evaluation": {"window": "2016-2025", "events": 20, "recall_top5_events": 0.9, "pr_auc_lift": 103.5,
                           "ci95": {"recall_top5_events": [0.75, 1.0], "pr_auc_lift": [20.1, 300.2]}},
            "records": {"bank-a": rec("watch", 0.10, 0.004, "11111111"),
                        "bank-b": rec("elevated", 0.01, 0.05, "22222222"),
                        "bank-c": rec("baseline", 0.60, 0.0001, "33333333"),
                        "out-of-scope": rec("elevated", 0.02, 0.04, "44444444")}}


def _scoped():
    return {"entity_attrs": {"bank-a": {"label": "Banco A", "industries": ["banking"]},
                             "bank-b": {"label": "Banco B", "industries": ["banking"]},
                             "bank-c": {"label": "Banco C", "industries": ["banking"]}},
            "executive": {"risk": {"by_industry": {"__all__": {"n_grave": 0}, "banking": {"n_grave": 0},
                                                   "fintech": {"n_grave": 0}},
                                   "panels": {"solvency": []}}}}


def test_gate_needs_the_switch_an_allowlisted_tenant_and_a_full_tier():
    assert ewp.enabled_for("qa-internal-admin", "sovereign", LIVE)
    assert ewp.enabled_for("other", "saas", LIVE)
    assert not ewp.enabled_for("qa-internal-admin", "sovereign", {**LIVE, "ONCA_EARLY_WARNING_LIVE": "0"})
    assert not ewp.enabled_for("acme", "saas", LIVE)                      # not allowlisted
    assert not ewp.enabled_for("qa-internal-admin", "entry", LIVE)        # entry tier never
    assert not ewp.enabled_for(None, "group", LIVE)                       # Cognito group, no tenant
    assert not ewp.enabled_for("qa-internal-admin", "saas", {})           # default: off


def test_panel_is_scoped_ranked_and_lists_only_elevated_and_watch():
    p = ewp.panel(_doc(), _scoped())
    assert [r["entity"] for r in p["rows"]] == ["bank-b", "bank-a"]
    assert p["counts"] == {"elevated": 1, "watch": 1, "baseline": 1}
    assert p["rows"][0]["label"] == "Banco B" and p["rows"][0]["band_label"] == "Elevada"
    assert p["rows"][0]["drivers"] == ["índice de Basileia", "variação em 1 ano: ativo total"]
    assert p["evaluation"]["recall_top5_events_ci95"] == [0.75, 1.0]
    assert p["model_version"] == "ew-gbm-test" and p["base_month"] == 202606


def test_panel_never_carries_a_cnpj_the_raw_bcb_name_or_out_of_scope_rows():
    text = json.dumps(ewp.panel(_doc(), _scoped()), ensure_ascii=False)
    for leak in ("11111111", "22222222", "44444444", "BANCO RAW NAME", "out-of-scope", "cnpj"):
        assert leak not in text, leak


def test_wording_is_a_statistical_band_never_a_statement():
    p = ewp.panel(_doc(), _scoped())
    assert "Não é uma afirmação sobre nenhuma instituição" in p["wording"]
    assert "not a statement about any institution" in p["model_note"]
    for word in ("insolvente", "quebra", "falência iminente", "fraude"):
        assert word not in (p["wording"] + p["title"]).lower()


def test_attach_adds_a_separate_count_never_the_grave_hero():
    s = _scoped()
    assert ewp.attach(s, _doc())
    risk = s["executive"]["risk"]
    assert risk["panels"]["early_warning"]["rows"]
    assert risk["by_industry"]["__all__"] == {"n_grave": 0, "n_ew_elevated": 1}
    assert risk["by_industry"]["fintech"]["n_ew_elevated"] == 0


def test_nothing_attached_for_a_bad_doc_or_an_empty_scope():
    assert ewp.panel({"schema": "other"}, _scoped()) is None
    assert ewp.panel(_doc(), {"entity_attrs": {"x": {}}}) is None
    s = {"entity_attrs": {}, "executive": {"officers": [], "cso": {}}}     # entry stub
    assert not ewp.attach(s, _doc()) and "risk" not in s["executive"]


def test_no_shared_feed_path_ever_reads_the_scores():
    # feed.json feeds the public entry/sample copies, MCP, push and the board pack.
    for rel in ("src/dashboard/feed_builder.py", "src/dashboard/mcp_server.py", "src/dashboard/push.py",
                "src/board/handler.py", "src/board/pack.py", "src/synth/executive.py", "src/dashboard/agent_ask.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "risk/early_warning" not in src and "early_warning_panel" not in src, rel
    assert ewp.LATEST_KEY == ew_job.LATEST_KEY


# ---- GET /api/feed end to end (fake S3) ------------------------------------------------------

class _Body:
    def __init__(self, b):
        self.b = b

    def read(self):
        return self.b


class _S3:
    def __init__(self, feed, doc):
        self.objs = {("site", "feed.json"): feed, ("digests", ewp.LATEST_KEY): doc}

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objs:
            raise KeyError(Key)
        return {"ETag": f'"{Bucket}-{Key}"'}

    def get_object(self, Bucket, Key):
        return {"Body": _Body(json.dumps(self.objs[(Bucket, Key)]).encode())}


def _call(monkeypatch, tenant, tier, env, doc=None):
    import boto3

    import src.dashboard.tenant_config as tc
    monkeypatch.setattr(tc, "get_tenant_config", lambda t: {"tier": tier, "modules": ["banking"]})
    for k in ("ONCA_EARLY_WARNING_LIVE", "ONCA_EARLY_WARNING_TENANTS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"ONCA_SITE_BUCKET": "site", "ONCA_DIGESTS_BUCKET": "digests", **env}.items():
        monkeypatch.setenv(k, v)
    feed = {"entity_attrs": _scoped()["entity_attrs"], "groups": {}}
    s3 = _S3(feed, doc if doc is not None else _doc())
    if doc is False:
        del s3.objs[("digests", ewp.LATEST_KEY)]
    monkeypatch.setattr(boto3, "client", lambda name: s3)
    r = feed_api.lambda_handler({"requestContext": {"authorizer": {"jwt": {"claims": {
        "sub": "u", "custom:tenant": tenant}}}}}, None)
    assert r["statusCode"] == 200, r
    return r, json.loads(r["body"])


def _ew(body):
    return (((body.get("executive") or {}).get("risk") or {}).get("panels") or {}).get("early_warning")


def test_api_attaches_only_for_the_allowlisted_tenant(monkeypatch):
    r_on, on = _call(monkeypatch, "qa-internal-admin", "sovereign", LIVE)
    assert _ew(on) and [x["entity"] for x in _ew(on)["rows"]] == ["bank-b", "bank-a"]
    r_off, off = _call(monkeypatch, "acme", "saas", LIVE)
    assert _ew(off) is None and "22222222" not in r_off["body"]
    _, dark = _call(monkeypatch, "qa-internal-admin", "sovereign", {})
    assert _ew(dark) is None


def _call_group(monkeypatch, tenant_claim, env):
    """A Cognito-group user: no tenant row, modules from industry groups (the owner's `operator`)."""
    import boto3

    import src.dashboard.tenant_config as tc
    monkeypatch.setattr(tc, "get_tenant_config", lambda t: None)
    for k in ("ONCA_EARLY_WARNING_LIVE", "ONCA_EARLY_WARNING_TENANTS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"ONCA_SITE_BUCKET": "site", "ONCA_DIGESTS_BUCKET": "digests", **env}.items():
        monkeypatch.setenv(k, v)
    s3 = _S3({"entity_attrs": _scoped()["entity_attrs"], "groups": {}}, _doc())
    monkeypatch.setattr(boto3, "client", lambda name: s3)
    claims = {"sub": "u", "cognito:groups": "banking"}
    if tenant_claim:
        claims["custom:tenant"] = tenant_claim
    r = feed_api.lambda_handler({"requestContext": {"authorizer": {"jwt": {"claims": claims}}}}, None)
    assert r["statusCode"] == 200, r
    return json.loads(r["body"])


def test_a_group_user_qualifies_only_through_an_allowlisted_tenant_claim(monkeypatch):
    env = {**LIVE, "ONCA_EARLY_WARNING_TENANTS": "qa-internal-admin,operator"}
    assert _ew(_call_group(monkeypatch, "operator", env))
    assert _ew(_call_group(monkeypatch, None, env)) is None            # plain industry-group user
    assert _ew(_call_group(monkeypatch, "someone-else", env)) is None  # claim not allowlisted
    assert _ew(_call_group(monkeypatch, "operator", {})) is None       # kill switch off


def test_api_etag_changes_with_the_scores_and_missing_scores_do_not_break_the_feed(monkeypatch):
    r1, _ = _call(monkeypatch, "qa-internal-admin", "sovereign", LIVE)
    r2, _ = _call(monkeypatch, "qa-internal-admin", "sovereign", {})
    assert r1["headers"]["etag"] != r2["headers"]["etag"]
    _, body = _call(monkeypatch, "qa-internal-admin", "sovereign", LIVE, doc=False)
    assert _ew(body) is None


def test_job_evaluation_block_comes_from_the_served_metrics():
    m = {"models": {"hist_gbm_serving": {"test_2016_2025": {
        "events": 20, "recall_top5_events": 0.9, "pr_auc_lift": 103.47,
        "ci95": {"recall_top5_events": [0.75, 1.0], "pr_auc_lift": [20.0, 300.0], "pr_auc": [0.02, 0.27]}}}}}
    ev = ew_job.evaluation(m)
    assert ev["window"] == "2016-2025" and ev["ci95"] == {"recall_top5_events": [0.75, 1.0], "pr_auc_lift": [20.0, 300.0]}
    assert ew_job.evaluation(None) is None


def test_copy_is_portuguese_and_month_is_readable():
    """#404: no raw YYYYMM code and no English balance-sheet line names on the band."""
    assert ewp.month_label(202606) == "jun/2026" and ewp.month_label("2026") is None
    assert ewp.driver_pt("1-year change in credit") == "variação em 1 ano: carteira de crédito"
    assert ewp.driver_pt("1-quarter change in equity") == "variação no trimestre: patrimônio líquido"
