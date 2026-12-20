"""#335 BCB bank-fee tables as dated snapshots."""
from src.ingest import tarifas_history as th

EMAP = {"quarters": [202403, 202606], "roots": {
    "60701190": [{"from": 202403, "to": 202606, "group_entity_id": "itau", "entity_id": "itau"}]}}


def fake_get(url):
    if "ListaInstituicoesDeGrupoConsolidado" in url:
        return {"value": [{"Cnpj": "60701190", "Nome": "ITAÚ UNIBANCO S.A."}]}
    if "ListaTarifasPorInstituicaoFinanceira" in url:
        if "%27F%27" in url:
            return {"value": [{"CodigoServico": "1101", "Servico": "Cadastro", "Unidade": "Por cliente",
                               "DataVigencia": "2012-08-01", "ValorMaximo": 30.0, "TipoValor": "Real",
                               "Periodicidade": "Por evento"}]}
        raise RuntimeError("boom")
    if "ListaValoresServicoBancario" in url:
        return {"value": [{"CodigoServico": "1101", "NomeServico": "Cadastro", "ValorMinimo": 0.0,
                           "ValorMedio": 2915.73, "ValorMaximo": 99999.99}]}
    raise AssertionError(url)


def test_url_quotes_odata_parameters():
    u = th._url(th.BASE, "ListaTarifasPorInstituicaoFinanceira", {"PessoaFisicaOuJuridica": "F", "CNPJ": "60701190"})
    assert "(PessoaFisicaOuJuridica=@PessoaFisicaOuJuridica,CNPJ=@CNPJ)" in u
    assert "@CNPJ=%2760701190%27" in u and u.endswith("$format=json&$top=100000")


def test_snapshot_attributes_records_failures_and_flags_placeholder_maximums():
    s = th.snapshot("2026-11-16", EMAP, groups=["03"], get=fake_get, pause=0)
    inst = s["institutions"]["60701190"]
    assert inst["entity_id"] == "itau" and inst["groups"] == ["03"]
    assert inst["F"][0] == {"code": "1101", "service": "Cadastro", "unit": "Por cliente", "since": "2012-08-01",
                            "max": 30.0, "value_type": "Real", "periodicity": "Por evento"}
    assert inst["J"] is None and s["failed"] == 1
    assert s["market"]["03"]["F"][0]["placeholder_max"] is True
    assert th.is_placeholder(99999.99) and not th.is_placeholder(30.0) and not th.is_placeholder(None)


def test_changes_between_snapshots():
    def snap(fees):
        return {"institutions": {"60701190": {"entity_id": "itau", "F": fees, "J": []}}}
    a = snap([{"code": "1101", "service": "Cadastro", "max": 30.0, "since": "2012-08-01"},
              {"code": "1201", "service": "2a via", "max": 9.4, "since": "2024-03-01"}])
    b = snap([{"code": "1101", "service": "Cadastro", "max": 35.0, "since": "2026-11-01"},
              {"code": "1301", "service": "Saque", "max": 2.5, "since": "2026-11-01"}])
    ch = {c["code"]: c for c in th.changes(a, b)}
    assert ch["1101"]["kind"] == "changed" and (ch["1101"]["from"], ch["1101"]["to"]) == (30.0, 35.0)
    assert ch["1201"]["kind"] == "withdrawn" and ch["1301"]["kind"] == "new"
    assert th.changes(a, a) == []


# --- #395: monthly scheduled snapshot ------------------------------------------------------

def test_parallel_snapshot_equals_serial():
    serial = th.snapshot("2026-11-16", EMAP, groups=["03"], get=fake_get, pause=0)
    parallel = th.snapshot("2026-11-16", EMAP, groups=["03"], get=fake_get, pause=0, workers=3)
    assert serial == parallel and serial["calls"] == 2


def test_a_failed_table_is_unknown_not_withdrawn():
    old = {"institutions": {"60701190": {"F": [{"code": "1101", "max": 30.0, "since": "2012-08-01"}], "J": []}}}
    new = {"institutions": {"60701190": {"F": None, "J": []}}}
    assert th.changes(old, new) == [] and th.changes(new, old) == []


def test_an_institution_missing_from_one_month_is_a_list_move_not_withdrawn_fees():
    fee = [{"code": "1101", "service": "Cadastro", "max": 30.0, "since": "2012-08-01"}]
    old = {"institutions": {"11111111": {"entity_id": "a", "F": fee, "J": []},
                            "22222222": {"entity_id": "b", "F": fee, "J": []}}}
    new = {"institutions": {"11111111": {"entity_id": "a", "F": fee, "J": []},
                            "33333333": {"entity_id": None, "F": fee, "J": []}}}
    assert th.changes(old, new) == []                      # 2222 left, 3333 joined: not queried
    assert th.list_moves(old, new) == {"left": [{"cnpj8": "22222222", "entity_id": "b"}],
                                       "joined": [{"cnpj8": "33333333", "entity_id": None}]}
    doc = th.changes_doc("2026-12-16", "prev", old, new)
    assert doc["schema"] == "onca/tarifas-changes/v2" and len(doc["left_list"]) == len(doc["joined_list"]) == 1


class FakeS3:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})

    def put_object(self, Bucket, Key, Body, **kw):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        import io
        if Key not in self.objects:
            raise KeyError("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}

    def get_paginator(self, _name):
        s3 = self

        class P:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k} for k in sorted(s3.objects) if k.startswith(Prefix)]}]
        return P()


def _snap(day, fee):
    return {"date": day, "failed": 0, "calls": 2,
            "institutions": {"60701190": {"entity_id": "itau", "F": [{"code": "1101", "service": "Cadastro",
                                                                          "max": fee, "since": "2012-08-01"}], "J": []}}}


def test_run_monthly_writes_snapshot_changes_and_status():
    import gzip
    import json
    s3 = FakeS3()
    th.put_json(s3, "b", th.snapshot_key("2026-11-16"), _snap("2026-11-16", 30.0))
    st = th.run_monthly(s3, "b", day="2026-12-16", log=lambda _m: None,
                        snap_fn=lambda day, emap, **kw: _snap(day, 35.0))
    assert th.snapshot_key("2026-12-16") in s3.objects
    ch = json.loads(gzip.decompress(s3.objects["board_history/tarifas_changes/2026-12-16.json.gz"]))
    assert ch["previous"] == th.snapshot_key("2026-11-16") and ch["changes"][0]["kind"] == "changed"
    # the changes file lives outside the snapshot prefix, so it is never read as a snapshot
    assert th.latest_snapshot_key(s3, "b") == th.snapshot_key("2026-12-16")
    assert st == json.loads(s3.objects[th.STATUS_KEY])
    assert st["date"] == "2026-12-16" and st["changes"] == 1 and st["changes_by_kind"] == {"changed": 1}
    assert st["failed_share"] == 0 and st["institutions"] == 1 and st["attributed"] == 1


def test_status_only_rebuilds_from_the_stored_snapshot_without_calls():
    s3 = FakeS3()
    th.put_json(s3, "b", th.snapshot_key("2026-11-16"), _snap("2026-11-16", 30.0))
    def boom(*a, **k):
        raise AssertionError("no Olinda calls in status_only")
    st = th.run_monthly(s3, "b", status_only=True, log=lambda _m: None, snap_fn=boom)
    assert st["date"] == "2026-11-16" and st["previous"] is None and st["changes"] is None


def test_status_only_rewrites_the_latest_changes_file_from_stored_snapshots():
    import gzip
    import json
    s3 = FakeS3()
    th.put_json(s3, "b", th.snapshot_key("2026-11-16"), _snap("2026-11-16", 30.0))
    gone = _snap("2026-11-16", 30.0)["institutions"]["60701190"]
    dec = _snap("2026-12-16", 35.0)
    old = _snap("2026-11-16", 30.0)
    old["institutions"]["99999999"] = gone                      # in November only
    th.put_json(s3, "b", th.snapshot_key("2026-11-16"), old)
    th.put_json(s3, "b", th.snapshot_key("2026-12-16"), dec)
    th.put_json(s3, "b", "board_history/tarifas_changes/2026-12-16.json.gz", {"changes": ["stale"]})
    st = th.run_monthly(s3, "b", status_only=True, log=lambda _m: None,
                        snap_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no calls")))
    ch = json.loads(gzip.decompress(s3.objects["board_history/tarifas_changes/2026-12-16.json.gz"]))
    assert [c["kind"] for c in ch["changes"]] == ["changed"] and ch["left_list"][0]["cnpj8"] == "99999999"
    assert st["changes"] == 1 and st["left_list"] == 1 and st["joined_list"] == 0


def test_dry_run_fetches_but_writes_nothing():
    s3 = FakeS3()
    seen = {}
    def snap(day, emap, **kw):
        seen.update(kw)
        return _snap(day, 30.0)
    st = th.run_monthly(s3, "b", day="2026-12-14", dry_run=True, groups=["13"], log=lambda _m: None, snap_fn=snap)
    assert s3.objects == {} and st["dry_run"] is True and seen["groups"] == ["13"]
