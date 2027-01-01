import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.diff.engine import DynamoDbState, DynamoDbValueState, detect_moves
from src.ingest import lambda_port


@pytest.fixture(autouse=True)
def _auto_stub_external_sources(monkeypatch):
    """Keep lambda tests off live juros/ofertas APIs unless a test overrides."""
    monkeypatch.setattr(lambda_port.bcb_juros, "fetch_daily", lambda **kwargs: [])
    monkeypatch.setattr(
        lambda_port.bcb_juros,
        "filter_rates",
        lambda rows, institutions=None, modalities=None: rows,
    )
    monkeypatch.setattr(lambda_port.bcb_juros, "for_moves", lambda rows: rows)
    monkeypatch.setattr(lambda_port.cvm_ofertas, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.sec_filings, "fetch_filings", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.cvm_inf_diario, "fetch_latest", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.cvm_inf_diario, "for_moves", lambda rows: rows)
    monkeypatch.setattr(lambda_port.bcb_macro, "fetch_selic", lambda *a, **k: None)
    monkeypatch.setattr(lambda_port.bcb_macro, "fetch_focus", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.cvm_fiagro, "fetch_fiagro", lambda **kwargs: [])


class FakeStateTable:
    """In-memory stand-in for the DynamoDB state table, keyed like the real one."""

    def __init__(self):
        self.items: dict[tuple[str, str], dict] = {}

    def get_item(self, Key):
        item = self.items.get((Key["source"], Key["id"]))
        return {"Item": item} if item else {}

    def put_item(self, Item):
        self.items[(Item["source"], Item["id"])] = Item


def _stub_juros(monkeypatch, rows=None):
    monkeypatch.setattr(lambda_port.bcb_juros, "fetch_daily", lambda **kwargs: rows or [])
    monkeypatch.setattr(
        lambda_port.bcb_juros,
        "filter_rates",
        lambda rows, institutions=None, modalities=None: rows,
    )
    monkeypatch.setattr(lambda_port.bcb_juros, "for_moves", lambda rows: rows)
    monkeypatch.setattr(
        lambda_port.bcb_juros,
        "DEFAULT_MODALITY_FILTERS",
        ["Cartão de crédito - rotativo"],
    )


def _stub_core_ingesters(monkeypatch):
    """Stub sources that every handler test must not hit live."""
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda anomes=None, resource=None, top=10000: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])
    monkeypatch.setattr(lambda_port.datajud, "fetch_recuperacao_judicial", lambda *a, **k: [])
    _stub_juros(monkeypatch)


def test_lambda_handler_returns_digest_payload_when_ingesters_fail(monkeypatch):
    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    _stub_core_ingesters(monkeypatch)

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["regulatory"]["count"] == 0
    assert payload["competitor"]["count"] == 0
    assert payload["market"]["count"] == 0
    assert payload["new_entrants"]["count"] == 0
    assert payload["pix_moves"]["move_count"] == 0
    assert payload["juros_moves"]["move_count"] == 0
    assert payload["ofertas"]["count"] == 0
    assert payload["ofertas"]["new_count"] == 0
    assert payload["sec_filings"]["count"] == 0
    assert payload["sec_filings"]["new_count"] == 0
    assert payload["inf_diario_moves"]["funds_tracked"] == 0
    assert payload["inf_diario_moves"]["move_count"] == 0
    assert payload["fiagro_moves"]["funds_tracked"] == 0
    assert payload["fiagro_moves"]["move_count"] == 0


def test_lambda_handler_passes_watchlist_config_to_ingesters(monkeypatch):
    captured = {}

    def fake_fetch_recent(days=7, types=None):
        captured["days"] = days
        return []

    def fake_fetch_funds(watchlist_admins=None):
        captured["watchlist_admins"] = watchlist_admins
        return []

    def fake_by_institution(rows, watchlist_ispb=None):
        captured["watchlist_ispb"] = watchlist_ispb
        return []

    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", fake_fetch_recent)
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", fake_fetch_funds)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", fake_by_institution)
    monkeypatch.setenv("ONCA_LOOKBACK_DAYS", "14")
    monkeypatch.setenv("ONCA_COMPETITORS", "ITAU,BTG PACTUAL")
    monkeypatch.setenv("ONCA_COMPETITOR_ISPB", "18236120,60701190")

    lambda_port.lambda_handler({}, None)

    assert captured["days"] == 14
    assert captured["watchlist_admins"] == ["ITAU", "BTG PACTUAL"]
    assert captured["watchlist_ispb"] == ["18236120", "60701190"]


def test_lambda_handler_resolves_institution_names_in_market_share(monkeypatch):
    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(
        lambda_port.bcb_ifdata,
        "fetch_institutions",
        lambda base_date=None: [{"CodInst": "00068987", "NomeColuna": "Ativo Total", "Saldo": 100.0}],
    )
    monkeypatch.setattr(
        lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {"00068987": "Banco Exemplo"}
    )
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    response = lambda_port.lambda_handler({}, None)

    payload = json.loads(response["body"])
    assert payload["market"]["items"] == [{"institution": "Banco Exemplo", "value": 100.0, "share_pct": 100.0}]


def test_lambda_handler_continues_when_normativos_fetch_raises(monkeypatch):
    def broken_fetch_recent(days=7, types=None):
        raise RuntimeError("BCB search page is down")

    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", broken_fetch_recent)
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["regulatory"]["count"] == 0
    assert payload["regulatory"]["items"] == []


def test_lambda_handler_continues_when_cvm_funds_fetch_raises(monkeypatch):
    def broken_fetch_funds(watchlist_admins=None):
        raise RuntimeError("CVM CSV endpoint timed out")

    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", broken_fetch_funds)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["competitor"]["count"] == 0
    assert payload["competitor"]["items"] == []


def test_lambda_handler_continues_when_ifdata_base_date_lookup_raises(monkeypatch):
    def broken_latest_base_date():
        raise RuntimeError("Could not determine an IF.data base date")

    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", broken_latest_base_date)
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["market"]["count"] == 0
    assert payload["market"]["items"] == []


def test_lambda_handler_continues_when_institution_names_lookup_raises(monkeypatch):
    def broken_fetch_institution_names(base_date):
        raise RuntimeError("IfDataCadastro endpoint timed out")

    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(
        lambda_port.bcb_ifdata,
        "fetch_institutions",
        lambda base_date=None: [{"CodInst": "00068987", "NomeColuna": "Ativo Total", "Saldo": 100.0}],
    )
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", broken_fetch_institution_names)
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["market"]["count"] == 0
    assert payload["market"]["items"] == []


def test_lambda_handler_continues_when_all_ingesters_raise(monkeypatch):
    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(
        lambda_port.bcb_normativos,
        "fetch_recent",
        lambda days=7, types=None: (_ for _ in ()).throw(RuntimeError("normativos down")),
    )
    monkeypatch.setattr(
        lambda_port.cvm_fundos,
        "fetch_funds",
        lambda watchlist_admins=None: (_ for _ in ()).throw(RuntimeError("cvm down")),
    )
    monkeypatch.setattr(
        lambda_port.bcb_ifdata,
        "latest_base_date",
        lambda: (_ for _ in ()).throw(RuntimeError("ifdata down")),
    )
    monkeypatch.setattr(
        lambda_port.bcb_autorizacoes,
        "fetch_authorized",
        lambda: (_ for _ in ()).throw(RuntimeError("auth down")),
    )
    monkeypatch.setattr(
        lambda_port.bcb_pix,
        "fetch_recent",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("pix down")),
    )

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["regulatory"]["count"] == 0
    assert payload["competitor"]["count"] == 0
    assert payload["market"]["count"] == 0
    assert payload["new_entrants"]["count"] == 0
    assert payload["pix_moves"]["move_count"] == 0


def test_lambda_handler_continues_when_s3_upload_fails(monkeypatch, capsys):
    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    _stub_core_ingesters(monkeypatch)
    monkeypatch.setenv("ONCA_DIGESTS_BUCKET", "test-bucket")

    class BrokenS3Client:
        def put_object(self, **kwargs):
            raise RuntimeError("upload failed")

    monkeypatch.setattr(lambda_port.boto3, "client", lambda *args, **kwargs: BrokenS3Client())

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["source"] == "lambda_port"
    # Regression guard (2026-09-08): a stray local `import boto3` inside a gated block
    # elsewhere in this giant function once made Python treat `boto3` as LOCAL to the whole
    # `lambda_handler` (compile-time scoping, independent of whether that block ever ran) —
    # so the S3 upload failed with an UnboundLocalError that LOOKED identical from the outside
    # (200 status, unaffected payload) to this test's intended "graceful degradation on a real
    # S3 error" scenario, silently passing for the wrong reason. Assert the actual failure
    # reason to close that blind spot — this must be BrokenS3Client's RuntimeError, not a
    # scoping bug masquerading as one.
    assert "Warning: S3 upload failed: upload failed" in capsys.readouterr().out


def test_lambda_handler_reports_only_new_normativos_across_two_runs(monkeypatch):
    # There's no real second daily snapshot yet, so mock two successive
    # fetch_recent results against one persistent fake state table to prove
    # the diff wiring: doc A and B are "seen" on day 1, only C is new on day 2.
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    doc_a = {"id": "bcb:a", "subject": "Resolução A"}
    doc_b = {"id": "bcb:b", "subject": "Resolução B"}
    doc_c = {"id": "bcb:c", "subject": "Resolução C"}

    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [doc_a, doc_b])
    day_one = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_one["regulatory"]["count"] == 2
    assert day_one["regulatory"]["new_count"] == 2
    assert day_one["regulatory"]["items"] == [{**doc_a, "is_new": True}, {**doc_b, "is_new": True}]

    monkeypatch.setattr(
        lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [doc_a, doc_b, doc_c]
    )
    day_two = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_two["regulatory"]["count"] == 3
    assert day_two["regulatory"]["new_count"] == 1
    assert day_two["regulatory"]["items"] == [{**doc_c, "is_new": True}]


def test_lambda_handler_treats_all_as_new_when_diff_state_unavailable(monkeypatch):
    class BrokenState:
        def __init__(self, source):
            self.source = source

        def load(self):
            raise RuntimeError("DynamoDB table unreachable")

    monkeypatch.setattr(lambda_port, "DynamoDbState", BrokenState)
    monkeypatch.setattr(
        lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [{"id": "bcb:a"}]
    )
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["regulatory"]["count"] == 1
    assert payload["regulatory"]["new_count"] == 1


def test_autorizacoes_first_run_seeds_silently(monkeypatch):
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    entity_a = {"id": "bcb-auth:1", "name": "Fintech A", "kind": "competitor", "source": "BCB-Autorizacoes"}
    entity_b = {"id": "bcb-auth:2", "name": "Fintech B", "kind": "competitor", "source": "BCB-Autorizacoes"}

    monkeypatch.setattr(
        lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [entity_a, entity_b]
    )
    day_one = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_one["new_entrants"]["count"] == 2
    assert day_one["new_entrants"]["new_count"] == 0
    assert day_one["new_entrants"]["items"] == []

    entity_c = {"id": "bcb-auth:3", "name": "Fintech C", "kind": "competitor", "source": "BCB-Autorizacoes"}
    monkeypatch.setattr(
        lambda_port.bcb_autorizacoes,
        "fetch_authorized",
        lambda: [entity_a, entity_b, entity_c],
    )
    day_two = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_two["new_entrants"]["count"] == 3
    assert day_two["new_entrants"]["new_count"] == 1
    assert day_two["new_entrants"]["items"] == [{**entity_c, "is_new": True}]


def test_pix_moves_detected_across_two_runs(monkeypatch):
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [{"raw": True}])
    monkeypatch.setenv("ONCA_PIX_MOVE_THRESHOLD_PCT", "10.0")

    month_one = [{"ispb": "111", "institution": "Bank A", "tx_value": 100.0, "tx_count": 10}]
    month_two = [{"ispb": "111", "institution": "Bank A", "tx_value": 150.0, "tx_count": 15}]

    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: month_one)
    day_one = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_one["pix_moves"]["institutions_tracked"] == 1
    assert day_one["pix_moves"]["move_count"] == 0  # baseline seed

    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: month_two)
    day_two = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_two["pix_moves"]["move_count"] == 1
    move = day_two["pix_moves"]["items"][0]
    assert move["ispb"] == "111"
    assert move["pct_change"] == 50.0
    assert move["prev_value"] == 100.0


def test_fiagro_pl_moves_detected_across_two_runs(monkeypatch):
    """Month-over-month FIAGRO PL move flows end-to-end into the digest (task b)."""
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    _stub_core_ingesters(monkeypatch)

    # FIAGRO moves are attributed to exactly one entity by CNPJ (structured id);
    # stub the registry lookup so this stays hermetic (no live AWS) and the fund
    # resolves to a single entity id.
    from src.synth import entity_registry as _er
    monkeypatch.setattr(
        _er, "resolve_by_cnpj",
        lambda cnpj, table=None: "grow11" if "11111111" in str(cnpj) else None,
    )

    def _fund(pl):
        return {
            "id": "cvm:fiagro:11111111000100",
            "cnpj": "11111111000100",
            "fund_name": "GROWER FIAGRO",
            "ticker": "GROW11",
            "admin": "ADMIN X",
            "manager": "GESTORA Y",
            "pl": pl,
            "cotistas": 50,
            "registered": "2020-01-01",
            "url": "https://dados.cvm.gov.br/dataset/fiagro-doc-inf_mensal",
            "yyyymm": "202607",
            "as_of": "2026-07-01",
            "industry": "agri-funds",
        }

    monkeypatch.setattr(lambda_port.cvm_fiagro, "fetch_fiagro", lambda **kwargs: [_fund(100_000_000.0)])
    month_one = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert month_one["fiagro_moves"]["funds_tracked"] == 1
    assert month_one["fiagro_moves"]["move_count"] == 0  # baseline seed

    monkeypatch.setattr(lambda_port.cvm_fiagro, "fetch_fiagro", lambda **kwargs: [_fund(140_000_000.0)])
    month_two = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert month_two["fiagro_moves"]["pl_move_count"] == 1
    move = month_two["fiagro_moves"]["items"][0]
    assert move["cnpj"] == "11111111000100"
    assert move["pct_change"] == 40.0
    assert move["prev_value"] == 100_000_000.0
    assert move["is_new"] is True
    # Attributed to exactly the one CNPJ-resolved entity (no free-text fan-out).
    assert move["_entities"] == ["grow11"]


def test_fiagro_signal_can_be_disabled(monkeypatch):
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    _stub_core_ingesters(monkeypatch)
    monkeypatch.setenv("ONCA_FIAGRO_SIGNAL", "false")

    def _boom(**kwargs):
        raise AssertionError("fetch_fiagro must not run when ONCA_FIAGRO_SIGNAL=false")

    monkeypatch.setattr(lambda_port.cvm_fiagro, "fetch_fiagro", _boom)
    payload = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert payload["fiagro_moves"]["funds_tracked"] == 0
    assert payload["fiagro_moves"]["move_count"] == 0


def test_sec_filings_first_run_seeds_silently(monkeypatch):
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])
    monkeypatch.setattr(lambda_port.cvm_ofertas, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setenv("ONCA_SEC_TICKERS", "STNE,NU")

    f1 = {
        "id": "sec:1:acc-a",
        "source": "SEC-EDGAR",
        "kind": "competitor",
        "ticker": "STNE",
        "form": "6-K",
        "company": "StoneCo",
        "filed": "2026-06-01",
        "url": "https://www.sec.gov/Archives/edgar/data/1/a.htm",
    }
    f2 = {**f1, "id": "sec:1:acc-b", "form": "20-F"}

    # Avoid live SEC Archives fetches in unit tests.
    monkeypatch.setattr(
        lambda_port.sec_filings,
        "enrich_with_content",
        lambda rows, **kw: rows,
    )
    monkeypatch.setattr(lambda_port.sec_filings, "fetch_filings", lambda *a, **k: [f1, f2])
    day_one = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_one["sec_filings"]["count"] == 2
    assert day_one["sec_filings"]["new_count"] == 0

    f3 = {**f1, "id": "sec:1:acc-c", "form": "6-K"}
    monkeypatch.setattr(lambda_port.sec_filings, "fetch_filings", lambda *a, **k: [f1, f2, f3])
    day_two = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_two["sec_filings"]["count"] == 3
    assert day_two["sec_filings"]["new_count"] == 1
    assert day_two["sec_filings"]["items"] == [{**f3, "is_new": True}]


def test_sec_new_filings_get_primary_content_before_corpus(monkeypatch):
    """New SEC rows must be content-enriched so raw_writer stores body, not just URL."""
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    _stub_core_ingesters(monkeypatch)
    monkeypatch.setenv("ONCA_SEC_TICKERS", "NU")
    monkeypatch.setenv("ONCA_RAW_BUCKET", "onca-raw-test")

    seed = {
        "id": "sec:1:acc-a",
        "source": "SEC-EDGAR",
        "kind": "competitor",
        "ticker": "NU",
        "form": "6-K",
        "company": "Nu Holdings",
        "filed": "2026-06-01",
        "url": "https://www.sec.gov/Archives/edgar/data/1/a.htm",
        "text": None,
    }
    monkeypatch.setattr(lambda_port.sec_filings, "fetch_filings", lambda *a, **k: [seed])
    # Seed baseline (no content needed)
    monkeypatch.setattr(
        lambda_port.sec_filings,
        "enrich_with_content",
        lambda rows, **kw: rows,
    )
    lambda_port.lambda_handler({}, None)

    new_row = {
        **seed,
        "id": "sec:1:acc-b",
        "filed": "2026-07-20",
        "url": "https://www.sec.gov/Archives/edgar/data/1/b.htm",
    }
    monkeypatch.setattr(lambda_port.sec_filings, "fetch_filings", lambda *a, **k: [seed, new_row])

    enriched_ids: list[str] = []

    def fake_enrich(rows, **kw):
        for r in rows:
            r["text"] = "Nu active customers and TPV for the month."
            r["subject"] = "Nu active customers and TPV for the month."
            r["content_chars"] = len(r["text"])
            enriched_ids.append(r["id"])
        return rows

    monkeypatch.setattr(lambda_port.sec_filings, "enrich_with_content", fake_enrich)

    written_docs: list[dict] = []

    def fake_write(bucket, docs):
        written_docs.extend(docs)
        return [f"{d['source']}/{d['id']}.txt" for d in docs]

    monkeypatch.setattr(lambda_port.raw_writer, "write_raw_documents", fake_write)

    day_two = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_two["sec_filings"]["new_count"] == 1
    assert "sec:1:acc-b" in enriched_ids
    assert len(written_docs) == 1
    assert written_docs[0]["id"] == "sec:1:acc-b"
    assert "TPV" in (written_docs[0].get("text") or "")
    # Digest items should carry subject/text excerpt (not null).
    item = day_two["sec_filings"]["items"][0]
    assert item["is_new"] is True
    assert "TPV" in (item.get("text") or "")


def test_ofertas_first_run_seeds_silently(monkeypatch):
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    o1 = {
        "id": "cvm-oferta:r160:1",
        "source": "CVM-Ofertas",
        "kind": "competitor",
        "issuer": "ACME",
        "security": "Debêntures",
        "event_date": "2026-07-01",
        "url": "https://dados.cvm.gov.br/dataset/oferta-distrib",
    }
    o2 = {**o1, "id": "cvm-oferta:r160:2", "issuer": "BETA"}

    monkeypatch.setattr(lambda_port.cvm_ofertas, "fetch_recent", lambda **kwargs: [o1, o2])
    day_one = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_one["ofertas"]["count"] == 2
    assert day_one["ofertas"]["new_count"] == 0

    o3 = {**o1, "id": "cvm-oferta:r160:3", "issuer": "GAMA"}
    monkeypatch.setattr(lambda_port.cvm_ofertas, "fetch_recent", lambda **kwargs: [o1, o2, o3])
    day_two = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert day_two["ofertas"]["count"] == 3
    assert day_two["ofertas"]["new_count"] == 1
    assert day_two["ofertas"]["items"] == [{**o3, "is_new": True}]


def test_juros_moves_detected_across_two_runs(monkeypatch):
    fake_table = FakeStateTable()
    monkeypatch.setattr(lambda_port, "DynamoDbState", lambda source: DynamoDbState(source, table=fake_table))
    monkeypatch.setattr(
        lambda_port, "DynamoDbValueState", lambda source: DynamoDbValueState(source, table=fake_table)
    )
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])
    monkeypatch.setenv("ONCA_JUROS_MOVE_THRESHOLD_PCT", "10.0")
    monkeypatch.setenv("ONCA_JUROS_USE_DEFAULT_MODALITIES", "false")

    day1 = [
        {
            "move_key": "123|Cartão rotativo",
            "rate_year": 200.0,
            "institution": "Bank A",
            "modality": "Cartão rotativo",
            "cnpj8": "123",
        }
    ]
    day2 = [
        {
            "move_key": "123|Cartão rotativo",
            "rate_year": 250.0,
            "institution": "Bank A",
            "modality": "Cartão rotativo",
            "cnpj8": "123",
        }
    ]

    monkeypatch.setattr(lambda_port.bcb_juros, "fetch_daily", lambda **kwargs: day1)
    monkeypatch.setattr(
        lambda_port.bcb_juros, "filter_rates", lambda rows, institutions=None, modalities=None: rows
    )
    monkeypatch.setattr(lambda_port.bcb_juros, "for_moves", lambda rows: rows)

    first = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert first["juros_moves"]["series_tracked"] == 1
    assert first["juros_moves"]["move_count"] == 0

    monkeypatch.setattr(lambda_port.bcb_juros, "fetch_daily", lambda **kwargs: day2)
    second = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert second["juros_moves"]["move_count"] == 1
    move = second["juros_moves"]["items"][0]
    assert move["pct_change"] == 25.0
    assert move["prev_value"] == 200.0


def test_autorizacoes_state_failure_does_not_flood_new_entrants(monkeypatch):
    class BrokenState:
        def __init__(self, source):
            self.source = source
            self.seen = set()

        def load(self):
            raise RuntimeError("DynamoDB table unreachable")

    monkeypatch.setattr(lambda_port, "DynamoDbState", BrokenState)
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(
        lambda_port.bcb_autorizacoes,
        "fetch_authorized",
        lambda: [{"id": f"bcb-auth:{i}"} for i in range(100)],
    )
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])

    payload = json.loads(lambda_port.lambda_handler({}, None)["body"])
    assert payload["new_entrants"]["count"] == 100
    assert payload["new_entrants"]["new_count"] == 0


class FakeBedrockAgentClient:
    def __init__(self):
        self.ingestion_jobs = []

    def start_ingestion_job(self, knowledgeBaseId, dataSourceId):
        self.ingestion_jobs.append((knowledgeBaseId, dataSourceId))


def _stub_all_ingesters(monkeypatch, normativos=None, funds=None, entrants=None):
    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", lambda days=7, types=None: normativos or [])
    monkeypatch.setattr(lambda_port.cvm_fundos, "fetch_funds", lambda watchlist_admins=None: funds or [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "latest_base_date", lambda: 202603)
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institutions", lambda base_date=None: [])
    monkeypatch.setattr(lambda_port.bcb_ifdata, "fetch_institution_names", lambda base_date: {})
    monkeypatch.setattr(lambda_port.bcb_autorizacoes, "fetch_authorized", lambda: entrants or [])
    monkeypatch.setattr(lambda_port.bcb_pix, "fetch_recent", lambda **kwargs: [])
    monkeypatch.setattr(lambda_port.bcb_pix, "by_institution", lambda rows, watchlist_ispb=None: [])
    _stub_juros(monkeypatch)


def test_lambda_handler_writes_new_docs_and_triggers_kb_sync(monkeypatch):
    doc = {"id": "bcb:a", "source": "BCB", "kind": "regulatory", "subject": "x"}
    _stub_all_ingesters(monkeypatch, normativos=[doc])
    monkeypatch.setenv("ONCA_RAW_BUCKET", "onca-raw-test")
    monkeypatch.setenv("ONCA_KB_ID", "kb-123")
    monkeypatch.setenv("ONCA_KB_DATA_SOURCE_ID", "ds-456")

    captured = {}

    def fake_write_raw_documents(bucket, docs):
        captured["bucket"] = bucket
        captured["docs"] = docs
        return [f"BCB/{d['id']}.txt" for d in docs]

    monkeypatch.setattr(lambda_port.raw_writer, "write_raw_documents", fake_write_raw_documents)

    fake_bedrock = FakeBedrockAgentClient()
    monkeypatch.setattr(lambda_port.boto3, "client", lambda *args, **kwargs: fake_bedrock)

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    assert captured["bucket"] == "onca-raw-test"
    assert captured["docs"] == [doc]
    assert fake_bedrock.ingestion_jobs == [("kb-123", "ds-456")]


def test_lambda_handler_writes_new_entrants_to_corpus(monkeypatch):
    entrant = {
        "id": "bcb-auth:99",
        "source": "BCB-Autorizacoes",
        "kind": "competitor",
        "name": "New IP",
        "cnpj": "123",
    }
    _stub_all_ingesters(monkeypatch, entrants=[entrant])
    monkeypatch.setenv("ONCA_RAW_BUCKET", "onca-raw-test")
    monkeypatch.setenv("ONCA_KB_ID", "kb-123")
    monkeypatch.setenv("ONCA_KB_DATA_SOURCE_ID", "ds-456")

    captured = {}

    def fake_write_raw_documents(bucket, docs):
        captured["docs"] = docs
        return [f"{d['source']}/{d['id']}.txt" for d in docs]

    monkeypatch.setattr(lambda_port.raw_writer, "write_raw_documents", fake_write_raw_documents)
    fake_bedrock = FakeBedrockAgentClient()
    monkeypatch.setattr(lambda_port.boto3, "client", lambda *args, **kwargs: fake_bedrock)

    lambda_port.lambda_handler({}, None)

    assert captured["docs"] == [entrant]
    assert fake_bedrock.ingestion_jobs == [("kb-123", "ds-456")]


def test_lambda_handler_skips_kb_sync_when_no_new_docs(monkeypatch):
    _stub_all_ingesters(monkeypatch)
    monkeypatch.setenv("ONCA_RAW_BUCKET", "onca-raw-test")
    monkeypatch.setenv("ONCA_KB_ID", "kb-123")
    monkeypatch.setenv("ONCA_KB_DATA_SOURCE_ID", "ds-456")

    calls = []
    monkeypatch.setattr(lambda_port.raw_writer, "write_raw_documents", lambda bucket, docs: calls.append(docs) or [])

    fake_bedrock = FakeBedrockAgentClient()
    monkeypatch.setattr(lambda_port.boto3, "client", lambda *args, **kwargs: fake_bedrock)

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    assert calls == [[]]
    assert fake_bedrock.ingestion_jobs == []


def test_lambda_handler_skips_corpus_write_when_raw_bucket_not_configured(monkeypatch):
    doc = {"id": "bcb:a", "source": "BCB", "kind": "regulatory", "subject": "x"}
    _stub_all_ingesters(monkeypatch, normativos=[doc])

    called = []
    monkeypatch.setattr(lambda_port.raw_writer, "write_raw_documents", lambda bucket, docs: called.append(1) or [])

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    assert called == []


def test_lambda_handler_continues_when_raw_corpus_write_fails(monkeypatch):
    doc = {"id": "bcb:a", "source": "BCB", "kind": "regulatory", "subject": "x"}
    _stub_all_ingesters(monkeypatch, normativos=[doc])
    monkeypatch.setenv("ONCA_RAW_BUCKET", "onca-raw-test")

    def broken_write(bucket, docs):
        raise RuntimeError("S3 write failed")

    monkeypatch.setattr(lambda_port.raw_writer, "write_raw_documents", broken_write)

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    assert payload["regulatory"]["new_count"] == 1


def test_lambda_handler_continues_when_kb_sync_fails(monkeypatch):
    doc = {"id": "bcb:a", "source": "BCB", "kind": "regulatory", "subject": "x"}
    _stub_all_ingesters(monkeypatch, normativos=[doc])
    monkeypatch.setenv("ONCA_RAW_BUCKET", "onca-raw-test")
    monkeypatch.setenv("ONCA_KB_ID", "kb-123")
    monkeypatch.setenv("ONCA_KB_DATA_SOURCE_ID", "ds-456")
    monkeypatch.setattr(lambda_port.raw_writer, "write_raw_documents", lambda bucket, docs: ["BCB/bcb:a.txt"])

    class BrokenBedrockClient:
        def start_ingestion_job(self, **kwargs):
            raise RuntimeError("KB sync failed")

    monkeypatch.setattr(lambda_port.boto3, "client", lambda *args, **kwargs: BrokenBedrockClient())

    response = lambda_port.lambda_handler({}, None)

    assert response["statusCode"] == 200


def test_detect_moves_with_dynamodb_value_state():
    fake = FakeStateTable()
    state = DynamoDbValueState("bcb_pix", table=fake)
    items_v1 = [{"ispb": "1", "tx_value": 10.0}]
    assert detect_moves("bcb_pix", items_v1, "ispb", "tx_value", min_pct=10, state=state) == []

    state2 = DynamoDbValueState("bcb_pix", table=fake)
    items_v2 = [{"ispb": "1", "tx_value": 20.0}]
    moves = detect_moves("bcb_pix", items_v2, "ispb", "tx_value", min_pct=10, state=state2)
    assert len(moves) == 1
    assert moves[0]["pct_change"] == 100.0


def test_source_budget_skips_when_deadline_passed():
    import time as _t

    with pytest.raises(lambda_port._SourceBudgetExceeded):
        with lambda_port._source_budget("x", deadline=_t.monotonic() - 1, per_source=90):
            pass  # pragma: no cover - budget raises on entry


def test_source_budget_caps_a_slow_call():
    import time as _t

    started = _t.monotonic()
    with pytest.raises(lambda_port._SourceBudgetExceeded):
        with lambda_port._source_budget("slow", deadline=_t.monotonic() + 60, per_source=1):
            _t.sleep(5)
    # SIGALRM should have fired near the 1s cap, well before the 5s sleep.
    assert _t.monotonic() - started < 3


def test_source_budget_rearms_when_the_kill_is_swallowed(monkeypatch):
    """SIGALRM is one-shot: a source whose inner loop swallows the budget exception
    (a best-effort ``except Exception``, or botocore re-wrapping it as a retryable
    HTTPClientError) used to run completely unbounded to the 900s Lambda ceiling.
    The alarm must RE-ARM so the next fire kills it anyway."""
    import time as _t

    monkeypatch.setenv("ONCA_SOURCE_BUDGET_REARM_SEC", "1")
    swallowed = 0
    started = _t.monotonic()
    with pytest.raises(lambda_port._SourceBudgetExceeded):
        with lambda_port._source_budget("greedy", deadline=_t.monotonic() + 60, per_source=1):
            for _ in range(40):
                try:
                    _t.sleep(0.5)
                except lambda_port._SourceBudgetExceeded:
                    swallowed += 1
                    if swallowed >= 2:
                        raise  # stop swallowing; prove it kept firing
    assert swallowed >= 2
    assert _t.monotonic() - started < 10  # nowhere near the 20s of sleeps


def test_handler_degrades_when_a_source_exceeds_its_budget(monkeypatch):
    import time as _t

    def _slow_normativos(days=7, types=None):
        _t.sleep(5)
        return [{"id": "should-not-appear"}]

    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    _stub_core_ingesters(monkeypatch)
    monkeypatch.setattr(lambda_port.bcb_normativos, "fetch_recent", _slow_normativos)
    monkeypatch.setenv("ONCA_SOURCE_TIMEOUT_SEC", "1")

    started = _t.monotonic()
    response = lambda_port.lambda_handler({}, None)
    elapsed = _t.monotonic() - started

    assert response["statusCode"] == 200
    payload = json.loads(response["body"])
    # normativos was cut by its budget -> empty, not the slow-return sentinel.
    assert payload["regulatory"]["count"] == 0
    assert elapsed < 4  # cut at ~1s, did not wait the full 5s


def test_lambda_handler_news_mode_writes_news_slice(monkeypatch):
    """mode=news -> only trade-press runs; slice written to lambda-digests/news/."""
    monkeypatch.setattr(
        lambda_port.trade_press, "fetch_news",
        lambda terms, **k: [{"id": "news:1", "company": "Binance", "title": "Binance x", "publisher": "P"}],
    )
    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setenv("ONCA_NEWS_WATCHLIST", "Binance")
    monkeypatch.setenv("ONCA_NEWS_USE_REGISTRY", "false")
    monkeypatch.setenv("ONCA_DIGESTS_BUCKET", "b")
    puts = []

    class _S3:
        def put_object(self, **kw):
            puts.append(kw)

    monkeypatch.setattr(lambda_port.boto3, "client", lambda name: _S3())

    class _Ctx:
        aws_request_id = "req-news"

    resp = lambda_port.lambda_handler({"mode": "news"}, _Ctx())
    body = json.loads(resp["body"])
    assert body["source"] == "news_ingest"
    assert body["news"]["count"] == 1 and body["news"]["new_count"] == 1
    # Deferred commit (#23): the slice carries every fetched id so synth can
    # commit the exact set it consumed (fetch here marks nothing seen).
    assert body["news"]["fetched_ids"] == ["news:1"]
    assert puts and puts[0]["Key"] == "lambda-digests/news/req-news.json"


def test_lambda_handler_structured_mode_skips_news(monkeypatch):
    """mode=structured -> news is NOT fetched; the news slice is empty (the
    parallel news branch supplies it, overlaid at synth time)."""
    monkeypatch.setattr(lambda_port, "_new_since_last_run", lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    _stub_core_ingesters(monkeypatch)

    def _boom(*a, **k):
        raise AssertionError("news must not be fetched in structured mode")

    monkeypatch.setattr(lambda_port.trade_press, "fetch_news", _boom)
    monkeypatch.setenv("ONCA_NEWS_WATCHLIST", "Binance")  # would trigger news if it ran

    resp = lambda_port.lambda_handler({"mode": "structured"}, None)
    body = json.loads(resp["body"])
    assert body["source"] == "lambda_port"
    assert body["news"] == {"count": 0, "new_count": 0, "items": [], "context": [], "fetched_ids": []}


def test_lambda_handler_vertical_gates_lens_sections(monkeypatch):
    # ADR 019 Phase 3: under a sectorial vertical, FS-only lens sections are dropped from the
    # digest while sector-agnostic ({all}) ones survive; non-lens sections are untouched.
    monkeypatch.setenv("ONCA_VERTICAL", "retail")
    monkeypatch.setattr(lambda_port, "_new_since_last_run",
                        lambda source, docs, seed_if_empty=False, commit=True: docs)
    monkeypatch.setattr(lambda_port, "_moves_since_last_run", lambda *a, **k: [])
    monkeypatch.setattr(lambda_port.cade, "fetch_atos", lambda **k: [])   # keep off live DOU
    monkeypatch.setattr(lambda_port.cade, "map_to_entities", lambda atos, **k: [])
    _stub_core_ingesters(monkeypatch)

    body = json.loads(lambda_port.lambda_handler({"mode": "structured"}, None)["body"])
    for fs in ("regulatory", "competitor", "ofertas", "dou", "pix_moves", "fatos",
               "sec_filings", "market", "fiagro_moves"):
        assert fs not in body, f"FS lens section {fs} should be gated out under 'retail'"
    for agnostic in ("sanctions", "cade", "contracts"):
        assert agnostic in body, f"sector-agnostic section {agnostic} should survive"
    assert "macro" in body and body["source"] == "lambda_port"   # non-lens sections untouched


def test_lambda_handler_never_shadows_a_module_level_import_with_a_local_one():
    """Regression guard (2026-09-08): a nested `import boto3` inside one gated block made
    Python treat `boto3` as LOCAL to the whole `lambda_handler` (compile-time, function-wide
    scoping — independent of whether that block ever runs at runtime), silently breaking the
    unrelated final digest S3 upload in production for days before being caught. Statically
    scan for the general form of this mistake: any name that is BOTH a module-level import in
    lambda_port AND a local-import target (`import X` / `from Y import X`) somewhere inside
    lambda_handler's body is a live landmine, regardless of which branch it sits in."""
    import ast
    import inspect

    src = inspect.getsource(lambda_port.lambda_handler)
    tree = ast.parse("if True:\n" + "".join("    " + l + "\n" for l in src.splitlines()))
    local_import_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_import_names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local_import_names.add(alias.asname or alias.name)

    module_level_names = {
        name for name, val in vars(lambda_port).items()
        if inspect.ismodule(val) and not name.startswith("_")
    }
    shadowed = local_import_names & module_level_names
    assert not shadowed, (
        f"{shadowed} are imported at module scope in lambda_port AND re-imported locally "
        "inside lambda_handler — Python's function-wide scoping will make that name "
        "UnboundLocalError-prone for every bare reference earlier in the function, "
        "regardless of whether the local-import branch executes. Use the module-level name "
        "directly instead of re-importing it locally."
    )


def test_news_mode_persists_its_telemetry(monkeypatch):
    """The news branch returned before ever reaching `merge_and_publish`, so every run
    was recorded into the in-process ledger and thrown away with the invocation. Trade
    press showed "11 days stale" on the Fontes tab while fetching fine 3x/day — the
    ingester was healthy and the MONITORING was broken."""
    from src.ingest import source_health as sh

    published = {}

    def fake_publish(bucket, *, s3=None, shard=None):
        published["bucket"], published["shard"] = bucket, shard
        published["ledger"] = sh.ledger()
        return "s3://x"

    monkeypatch.setenv("ONCA_DIGESTS_BUCKET", "b")
    monkeypatch.setattr(sh, "merge_and_publish", fake_publish)
    def fake_slice(ctx):
        sh.record("Trade press", ok=True)   # what _source_budget does around the fetch
        return {"count": 1, "new_count": 1, "items": [], "context": [], "fetched_ids": ["a"]}

    monkeypatch.setattr(lambda_port, "_news_slice", fake_slice)
    monkeypatch.setattr(lambda_port.boto3, "client", lambda *a, **k: _NoopS3())

    resp = lambda_port.lambda_handler({"mode": "news"}, None)

    assert resp["statusCode"] == 200
    assert published["bucket"] == "b"
    # written to its OWN shard — the structured branch runs in parallel on the same store
    assert published["shard"] == "news"
    # and the run actually reached the store instead of dying with the invocation
    assert "Trade press" in published["ledger"]
    assert published["ledger"]["Trade press"]["last_ok"]


class _NoopS3:
    def put_object(self, **kw):
        return {}


def test_large_digest_returns_s3_pointer_not_inline_body():
    # 2026-09-27: a >256 KB result failed the SFN task (States.DataLimitExceeded) after the
    # seen-state was committed, so the retry's digest had 0 new acts.
    big = {"source": "lambda_port", "dou": {"count": 3, "new_count": 3, "items": ["x" * 300_000]}}
    body = json.loads(lambda_port._response_body(big, "lambda-digests/r.json"))
    assert body == {"source": "lambda_port", "digest_key": "lambda-digests/r.json", "inline": False,
                    "counts": {"dou": {"count": 3, "new_count": 3}}}
    # no S3 copy → the body is the only copy, keep it whole; small bodies stay inline
    assert json.loads(lambda_port._response_body(big, None)) == big
    small = {"source": "lambda_port"}
    assert json.loads(lambda_port._response_body(small, "k")) == small


class _Sfn:
    def __init__(self, running):
        self.running = running

    def list_executions(self, **kw):
        assert kw["statusFilter"] == "RUNNING"
        return {"executions": self.running}


def test_concurrency_guard_skips_the_later_of_two_overlapping_runs():
    # #196: 2026-09-27 — a manual run and the 15:30 UTC schedule overlapped; synth read the
    # other run's 0-new digest. The LATER execution must skip; the earlier one proceeds.
    import datetime as _dt
    t0, t1 = _dt.datetime(2026, 9, 27, 15, 25), _dt.datetime(2026, 9, 27, 15, 30)
    manual = {"executionArn": "arn:exec:manual", "startDate": t0}
    sched = {"executionArn": "arn:exec:sched", "startDate": t1}
    ev = {"mode": "guard", "state_machine": "arn:sm"}
    later = lambda_port.concurrency_guard({**ev, "execution": "arn:exec:sched"}, _Sfn([sched, manual]))
    assert later == {"busy": True, "blocking": "arn:exec:manual"}
    earlier = lambda_port.concurrency_guard({**ev, "execution": "arn:exec:manual"}, _Sfn([sched, manual]))
    assert earlier == {"busy": False, "blocking": None}
    alone = lambda_port.concurrency_guard({**ev, "execution": "arn:exec:manual"}, _Sfn([manual]))
    assert alone["busy"] is False
    # no execution context (local / direct invoke) → never blocks
    assert lambda_port.concurrency_guard({"mode": "guard"}, _Sfn([sched]))["busy"] is False


def test_guard_mode_dispatches_before_any_ingest(monkeypatch):
    monkeypatch.setattr(lambda_port, "concurrency_guard", lambda ev: {"busy": True, "blocking": "x"})
    assert lambda_port.lambda_handler({"mode": "guard"}, None) == {"busy": True, "blocking": "x"}


def test_dou_saturation_bands_by_missing_days(monkeypatch):
    # #199: ≤ 3 unfetched days → warning; more → error
    from src.ingest import dou as _dou
    from src.ingest import source_health as sh

    sh.reset()
    monkeypatch.setattr(_dou, "LAST_STATS", {"queries": 1, "pages": 4, "split": [{"term": "BB"}],
                                             "saturated": [{"term": "BB", "missing_days": 3}]})
    lambda_port._dou_with_stats([])
    rec = sh.ledger()["DOU saturation"]
    assert rec["last_error"] is None and "BB" in rec["last_warning"]
    assert rec["metrics"]["missing_days"] == {"BB": 3} and rec["metrics"]["split_terms"] == ["BB"]
    sh.reset()
    monkeypatch.setattr(_dou, "LAST_STATS", {"saturated": [{"term": "BB", "missing_days": 9}]})
    lambda_port._dou_with_stats([])
    assert sh.ledger()["DOU saturation"]["last_error"] == "1 saturated: BB"


def test_a_partial_dou_run_is_a_warning_on_its_health_row(monkeypatch):
    """#436: the DOU stopped at its budget → "Diário Oficial" is ok with a warning, not ok-silent
    and not failed; the next run with no partial clears it."""
    from src.ingest import dou as _dou
    from src.ingest import source_health as sh
    import time as _time

    sh.reset()
    monkeypatch.setattr(_dou, "LAST_STATS", {"partial": "budget", "skipped_terms": 12})
    with lambda_port._source_budget(lambda_port.DOU_HEALTH_LABEL, _time.monotonic() + 60, 30):
        lambda_port._dou_with_stats([{"id": "a"}, {"id": "b"}])
    rec = sh.ledger()[lambda_port.DOU_HEALTH_LABEL]
    assert rec["last_error"] is None
    assert rec["last_warning"] == "partial (budget): 2 acts kept, 12 term(s) not searched"
    monkeypatch.setattr(_dou, "LAST_STATS", {})
    with lambda_port._source_budget(lambda_port.DOU_HEALTH_LABEL, _time.monotonic() + 60, 30):
        lambda_port._dou_with_stats([])
    assert sh.ledger()[lambda_port.DOU_HEALTH_LABEL]["last_warning"] is None


def test_the_dou_stops_before_its_budget_with_room_to_finish(monkeypatch):
    monkeypatch.setattr(lambda_port.time, "monotonic", lambda: 1000.0)
    assert lambda_port._stop_before(5000.0, 180, margin=20) == 1160.0     # per-source cap first
    assert lambda_port._stop_before(1100.0, 180, margin=20) == 1080.0     # ingest deadline first
    assert lambda_port._stop_before(1010.0, 180, margin=20) == 1000.0     # never in the past


def test_the_dou_fetch_is_given_a_deadline():
    src = (Path(__file__).resolve().parents[1] / "src/ingest/lambda_port.py").read_text()
    call = src[src.index('"dou": lambda: (_dou_with_stats(dou.fetch_dou('):][:500]
    assert "deadline=_stop_before(deadline, per_source)" in call


def test_the_dou_health_label_is_the_sources_label():
    from src.ingest import registry
    assert next(s for s in registry.SOURCES if s.id == "dou").label == lambda_port.DOU_HEALTH_LABEL
