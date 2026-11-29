"""#397 M1: historical COSIF panel parser (both charts, both header layouts)."""
from __future__ import annotations

import io
import zipfile

from src.ingest import bcb_balancete as live
from src.ingest import cosif_history as ch

NEW_HEAD = ("Balancete\nData de geracao\nFonte\n"
            "#DATA_BASE;DOCUMENTO;CNPJ;AGENCIA;NOME_INSTITUICAO;COD_CONGL;NOME_CONGL;TAXONOMIA;CONTA;NOME_CONTA;SALDO\n")


def _zip(text: str, name: str = "x.CSV") -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr(name, text.encode("latin-1"))
    return b.getvalue()


def _row(ym, doc, cnpj, conta, saldo, name="BCO X", tax="BANCO MULTIPLO"):
    return f"{ym};{doc};{cnpj};;{name};;;{tax};{conta};NOME;{saldo}\n"


def test_cosif8_lines_assets_exclude_memorandum_and_pdd_sums():
    text = NEW_HEAD + "".join([
        _row(201012, 4010, "00000000", "10000007", "666982387366,46"),
        _row(201012, 4010, "00000000", "20000004", "31351518242,86"),
        _row(201012, 4010, "00000000", "39999993", "2871706543648,00"),   # includes compensação
        _row(201012, 4010, "00000000", "16000001", "272080892569,00"),
        _row(201012, 4010, "00000000", "16900008", "-15742632682,63"),
        _row(201012, 4010, "00000000", "18900006", "-1477490444,96"),
        _row(201012, 4010, "00000000", "60000002", "46145965071,95"),
        _row(201012, 4016, "00000000", "16000001", "1,00"),                # half-year balance: ignored
    ])
    [r] = ch.parse(ch.read_csv(_zip(text)), source="t")
    assert r["chart"] == "cosif8" and r["ym"] == 201012
    assert r["ativo_total"] == round((666982387366.46 + 31351518242.86) / 1000, 3)
    assert r["pdd"] == round((15742632682.63 + 1477490444.96) / 1000, 3)      # positive magnitude
    assert r["credito"] == 272080892.569                                     # not the 4016 value


def test_cosif10_uses_the_live_map_and_leaves_the_pdd_stock_empty():
    assert ch.CHARTS["cosif10"]["credito"] == {live.LINE_CODES["credito"]}
    text = NEW_HEAD + "".join([
        _row(202606, 4010, "00000000", "1600000007", "885144512972,04"),
        _row(202606, 4010, "00000000", "1899900004", "-4753817939,00"),     # outros créditos only
        _row(202606, 4010, "00000000", "8199200005", "-140845704303,43"),
        _row(202606, 4010, "00000000", "1000000009", "2380735804252,21"),
        _row(202606, 4010, "00000000", "2000000008", "80351109985,56"),
    ])
    [r] = ch.parse(ch.read_csv(_zip(text)), source="t")
    assert r["chart"] == "cosif10" and r["pdd"] is None
    assert r["provision_expense_ytd"] == 140845704.303
    assert r["ativo_total"] == round((2380735804252.21 + 80351109985.56) / 1000, 3)


def test_pre_2010_layout_with_zero_padded_codes():
    text = ("Balancete Patrimonial (Código documento 4010)\nData\n"
            "DATA;CNPJ;NOME INSTITUICAO;ATRIBUTO;DOCUMENTO;CONTA;NOME CONTA;SALDO\n"
            "200906;00000000;BCO DO BRASIL S.A.     ;L;4010;0016000001;OPERACOES DE CREDITO; 0000186373905520,00\n"
            "200906;00000000;BCO DO BRASIL S.A.     ;L;4010;0060000002;PATRIMONIO LIQUIDO; 0000029733553009,00\n")
    [r] = ch.parse(ch.read_csv(_zip(text)), source="t")
    assert r["chart"] == "cosif8" and r["credito"] == 186373905.52 and r["patrimonio_liquido"] == 29733553.009
    assert r["name"] == "BCO DO BRASIL S.A."


def test_one_row_per_institution_month_and_missing_lines_are_none():
    text = NEW_HEAD + _row(201812, 4010, "11111111", "60000002", "1000,00") + \
        _row(201812, 4010, "22222222", "16000001", "2000,00")
    rows = {r["cnpj8"]: r for r in ch.parse(ch.read_csv(_zip(text)), source="t")}
    assert set(rows) == {"11111111", "22222222"}
    assert rows["11111111"]["credito"] is None and rows["11111111"]["patrimonio_liquido"] == 1.0


def test_urls_and_calendars():
    assert ch.bulk_url(202211, "Bancos").endswith("/Bancos/202211BANCOS.ZIP")
    assert ch.bulk_url(202212, "Sociedades").endswith("/Sociedades/202212SOCIEDADES.csv.zip")
    assert ch.INDIVIDUAL_URL.format(ym=201803, cnpj8="12345678").endswith("/201803/4010/201803-4010-12345678.ZIP")
    assert ch.quarter_months(201002, 201012) == [201003, 201006, 201009, 201012]
    assert len(ch.months(201001, 201012)) == 12


def test_cooperatives_are_active_or_failing_singulars_only():
    cad = [{"CodInst": "11111111", "Tcb": "B3S", "Situacao": "A"},
           {"CodInst": "22222222", "Tcb": "B3S", "Situacao": "I"},      # inactive: not fetched
           {"CodInst": "33333333", "Tcb": "B3S", "Situacao": "LE"},     # under liquidation: kept
           {"CodInst": "44444444", "Tcb": "B3C", "Situacao": "A"},      # central cooperative
           {"CodInst": "C0080312", "Tcb": "B3S", "Situacao": "A"},      # conglomerate code
           {"CodInst": "55555555", "Tcb": "B1", "Situacao": "A"}]
    assert ch.cooperatives(cad) == ["11111111", "33333333"]


def test_per_institution_new_chart_codes_are_8_digits_and_chart_follows_the_month():
    head = ("Balancete/Balanco Geral (DataBase:  202506 Documento: 4010 Instituição: 33923798)\nData\nFonte\n"
            "#DATA_BASE;DOCUMENTO;CNPJ;AGENCIA;NOME_INSTITUICAO;COD_CONGL;NOME_CONGL;TAXONOMIA;CONTA;NOME_CONTA;SALDO;"
            "REALIZAVEL_ATE_3M;REALIZAVEL_APOS_3M\n")
    text = head + "".join(f"202506;4010;33923798;;BANCO MASTER;;;BANCOS COMERCIAIS;{c};N;{v};;\n" for c, v in (
        ("10000000", "67322414166,67"), ("20000000", "2005868342,13"), ("16000000", "9360432438,70"),
        ("60000000", "5162510452,40"), ("81992000", "-2748698914,17"), ("16000001", "1,00")))
    [r] = ch.parse(ch.read_csv(_zip(text)), source="individual")
    assert r["chart"] == "cosif10" and r["credito"] == 9360432.439          # 16000001 is an old-chart code
    assert r["ativo_total"] == round((67322414166.67 + 2005868342.13) / 1000, 3)
    assert r["provision_expense_ytd"] == 2748698.914
    assert ch.chart_for(202412) == "cosif8" and ch.chart_for(202501) == "cosif10"
