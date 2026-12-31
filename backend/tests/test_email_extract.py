"""Synthetic mail and in-memory workbooks; never touch supplier inboxes."""
from datetime import date
from io import BytesIO
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
import pytest

from backend.app import email_extract as parser


def xlsx(rows, headers=None, *, transform=None):
    book = Workbook()
    sheet = book.active
    sheet.title = "Stock list"
    sheet.append(headers or ["Description", "IMPA", "Availability", "Unit Price", "Currency", "UOM", "Restock Date", "Quantity"])
    for row in rows:
        sheet.append(row)
    if transform:
        transform(book)
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def test_body_explicit_code_keeps_leading_zero_and_extracts_claims():
    parsed = parser.extract_message("IMPA 010101 - out of stock; restock 2026-10-20; USD 5/EA; qty: 24")
    assert not parsed["issues"]
    observation = parsed["observations"][0]
    assert observation["impa_code"] == "010101"
    assert observation["product_description"] is None
    assert observation["result"] == "Out of stock"
    assert observation["restock_date"] == "2026-10-20"
    assert observation["actual_price"] == 5
    assert observation["currency"] == "USD"
    assert observation["unit"] == "EA"
    assert observation["quantity"] == 24
    assert observation["source_locator"] == "body:line:1"
    assert observation["confidence"] == "high"


@pytest.mark.parametrize("text", ["UPO-123456 is out of stock", "UPO123456, restock 2026-10-20", "Description: UPO-123456; in stock", "Product: UPO-123 is out of stock", "Product: The UPO-123 is out of stock", "Item number: 150101; in stock", "SKU: 150101; in stock"])
def test_po_and_generic_code_only_messages_are_skipped(text):
    assert parser.extract_message(text)["observations"] == []


@pytest.mark.parametrize("impa", ["1501017", "15010", "15010A", "150101A", "ABC150101"])
def test_invalid_impa_is_not_a_product(impa):
    assert parser.extract_message(f"IMPA {impa} - out of stock")["observations"] == []


@pytest.mark.parametrize("status, expected", [("don't stock", "Doesn’t carry"), ("We do not carry this", "Doesn’t carry"), ("doesn’t stock", "Doesn’t carry"), ("out of stock", "Out of stock"), ("backordered", "Out of stock"), ("temporarily unavailable", "Out of stock"), ("we can special source", "Can source"), ("in stock", "Has it / Quoted")])
def test_temporary_unavailability_is_not_noncarry(status, expected):
    observation = parser.extract_message(f"Product: dust pan; {status}")["observations"][0]
    assert observation["result"] == expected


def test_price_or_invoice_is_not_proof_of_inventory_or_purchase():
    for text in ("IMPA 150101; USD 5/EA", "Product: dust pan\nInvoice unit price: USD 5/EA"):
        observation = parser.extract_message(text)["observations"][0]
        assert observation["actual_price"] == 5
        assert observation["result"] is None


@pytest.mark.parametrize("text", ["next Friday", "10/20", "10/11/2026", "TBC", "2026-02-30"])
def test_unknown_restock_has_no_inferred_year_or_locale(text):
    observation = parser.extract_message(f"IMPA 150101; out of stock; restock: {text}")["observations"][0]
    assert observation["restock_date"] is None
    assert observation["restock_text"] == text
    assert observation["confidence"] == "review"


def test_explicit_english_year_and_tentative_date_are_retained():
    observation = parser.extract_message("IMPA 150101; restock: expected October 20, 2026")["observations"][0]
    assert observation["restock_date"] == "2026-10-20"
    assert observation["confidence"] == "review"
    assert observation["result"] is None


def test_no_packaging_or_dollar_currency_guess():
    observation = parser.extract_message("Product: SS 316 pan 12 in\nPrice: $12.00")["observations"][0]
    assert observation["product_description"] == "SS 316 pan 12 in"
    assert observation["actual_price"] == 12
    assert observation["currency"] is None
    assert observation["unit"] is None
    assert observation["quantity"] is None
    assert observation["confidence"] == "review"


def test_multiple_explicit_items_do_not_share_following_status():
    rows = parser.extract_message("IMPA 150101; out of stock\nIMPA 150102; in stock\nProduct: dust pan\nIMPA: 150103; don't stock")["observations"]
    assert [(r["impa_code"], r["result"]) for r in rows] == [("150101", "Out of stock"), ("150102", "Has it / Quoted"), ("150103", "Doesn’t carry")]
    assert rows[1]["product_description"] is None
    assert rows[2]["product_description"] == "dust pan"


def test_contradictory_claim_requires_review_and_multicode_claim_is_skipped():
    parsed = parser.extract_message("IMPA 150101; IMPA 150102; out of stock; in stock")
    assert parsed["observations"] == []
    assert any("multiple IMPA" in issue for issue in parsed["issues"])
    observation = parser.extract_message("IMPA 150101; out of stock; in stock")["observations"][0]
    assert observation["result"] is None
    assert observation["confidence"] == "review"


def test_po_only_followup_line_cannot_supply_a_previous_impa_claim():
    parsed = parser.extract_message("IMPA 001234\nUPO-123 is out of stock\nrestock: 2026-10-20")
    assert len(parsed["observations"]) == 1
    observation = parsed["observations"][0]
    assert observation["result"] is None
    assert observation["restock_date"] is None
    assert "UPO-123" not in observation["evidence_text"]


def test_impa_no_and_currency_without_space():
    observation = parser.extract_message("IMPA No. 150101; USD5/EA")["observations"][0]
    assert observation["actual_price"] == 5
    assert observation["currency"] == "USD"


def test_negated_stock_statement_and_multiple_restock_dates():
    observation = parser.extract_message("IMPA 150101; not out of stock; restock 2026-10-20 or 2026-11-01")["observations"][0]
    assert observation["result"] is None
    assert observation["restock_date"] is None
    assert observation["confidence"] == "review"


def test_utf8_tsv_attachment():
    parsed = parser.extract_attachment(b"IMPA\tStatus\n010101\tin stock\n", "vendor.tsv")
    assert parsed["observations"][0]["impa_code"] == "010101"


@pytest.mark.parametrize("suffix", ["\nOn Tuesday, Sender wrote:\nIMPA 150102; in stock", "\n-----Original Message-----\nIMPA 150102; in stock", "\nBest regards,\nIMPA 150102; in stock", "\n> IMPA 150102; in stock"])
def test_replies_and_signatures_are_not_new_claims(suffix):
    rows = parser.extract_message("IMPA 150101; out of stock" + suffix)["observations"]
    assert len(rows) == 1
    assert rows[0]["result"] == "Out of stock"


def test_html_quotes_scripts_and_forward_content_are_ignored():
    body = "<div>IMPA 150101; out of stock</div><script>IMPA 150102; in stock</script><blockquote>IMPA 150103; in stock</blockquote><div id='divRplyFwdMsg'>From: older</div><p>IMPA 150104; in stock</p>"
    rows = parser.extract_message(body, content_type="text/html")["observations"]
    assert len(rows) == 1
    assert rows[0]["impa_code"] == "150101"


def test_xlsx_sheet_row_provenance_and_explicit_typed_date():
    data = xlsx([["dust pan 12 in", "150101", "out of stock", 5, "USD", "EA", date(2026, 10, 20), 24]])
    observation = parser.extract_attachment(data, "vendor.xlsx")["observations"][0]
    assert observation["restock_date"] == "2026-10-20"
    assert observation["source_locator"] == "attachment:vendor.xlsx:sheet:Stock list:row:2"
    assert observation["actual_price"] == 5
    assert observation["quantity"] == 24
    assert observation["confidence"] == "high"


def test_xlsx_numeric_impa_only_restores_explicit_six_digit_format():
    data = xlsx([[None, 10101, "in stock"], [None, 10101, "in stock"], [None, 150101, "in stock"]], transform=lambda book: setattr(book.active["B2"], "number_format", "000000"))
    parsed = parser.extract_attachment(data, "vendor.xlsx")
    assert [r["impa_code"] for r in parsed["observations"]] == ["010101", "150101"]
    assert any("row:3: skipped" in issue for issue in parsed["issues"])


def test_generic_xlsx_item_code_is_not_impa():
    parsed = parser.extract_attachment(xlsx([["150101", "in stock"]], ["Item code", "Availability"]), "vendor.xlsx")
    assert not parsed["observations"]
    assert any("generic item codes" in issue for issue in parsed["issues"])


def test_xlsx_purchase_order_only_row_skipped():
    parsed = parser.extract_attachment(xlsx([["UPO-123456", None, "out of stock"]]), "vendor.xlsx")
    assert not parsed["observations"]


def test_formulas_and_cached_values_are_not_trusted():
    data = xlsx([["dust pan", None, "in stock", "=5+1", "USD", "EA", "=TODAY()"]])
    observation = parser.extract_attachment(data, "vendor.xlsx")["observations"][0]
    assert observation["actual_price"] is None
    assert observation["restock_date"] is None
    assert observation["confidence"] == "review"
    assert any("Formula" in issue for issue in observation["issues"])


def test_xlsx_open_is_readonly_and_external_links_disabled():
    data = xlsx([["dust pan", None, "in stock"]])
    with patch.object(parser.openpyxl, "load_workbook", wraps=parser.openpyxl.load_workbook) as loader:
        parser.extract_attachment(data, "vendor.xlsx")
    assert loader.call_args.kwargs == {"read_only": True, "data_only": False, "keep_links": False}


def test_csv_plain_rows_and_formula_like_values():
    data = b"IMPA,Description,Status,Unit Price,Currency,UOM\n010101,dust pan,out of stock,5,USD,EA\n150102,mop,in stock,=5+5,USD,EA\n"
    parsed = parser.extract_attachment(data, "vendor.csv")
    assert parsed["observations"][0]["impa_code"] == "010101"
    assert parsed["observations"][1]["actual_price"] is None
    assert parsed["observations"][1]["confidence"] == "review"


def test_duplicate_headers_are_not_silently_overwritten():
    data = xlsx([["dust pan", "mop", "in stock"]], ["Description", "Item description", "Status"])
    parsed = parser.extract_attachment(data, "vendor.xlsx")
    assert not parsed["observations"]
    assert parsed["issues"]


@pytest.mark.parametrize("data,name", [(b"not excel", "x.xlsx"), (b"", "x.xlsx"), (b"old binary", "x.xls"), (b"macros", "x.xlsm"), (b"\xff\xfe", "x.csv")])
def test_malformed_unsupported_or_non_utf8_files_fail_closed(data, name):
    parsed = parser.extract_attachment(data, name)
    assert not parsed["observations"]
    assert parsed["issues"]


def test_xml_entities_and_expansion_are_rejected():
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", '<!DOCTYPE x [<!ENTITY a "abc">]><x>&a;</x>')
    assert not parser.extract_attachment(output.getvalue(), "vendor.xlsx")["observations"]


def test_strict_size_dimensions_and_cell_limits(monkeypatch):
    data = xlsx([["dust pan", None, "in stock"], ["mop", None, "in stock"]])
    monkeypatch.setattr(parser, "MAX_ROWS", 2)
    assert not parser.extract_attachment(data, "vendor.xlsx")["observations"]
    monkeypatch.setattr(parser, "MAX_ATTACHMENT_BYTES", 10)
    assert not parser.extract_attachment(data, "vendor.xlsx")["observations"]
    monkeypatch.setattr(parser, "MAX_BODY_CHARS", 5)
    assert not parser.extract_message("IMPA 150101; in stock")["observations"]


def test_hidden_worksheet_not_ingested():
    def hidden(book):
        sheet = book.create_sheet("Internal")
        sheet.append(["Description", "Status"])
        sheet.append(["hidden product", "in stock"])
        sheet.sheet_state = "hidden"
    parsed = parser.extract_attachment(xlsx([["dust pan", None, "in stock"]], transform=hidden), "vendor.xlsx")
    assert len(parsed["observations"]) == 1
    assert any("Hidden worksheet" in issue for issue in parsed["issues"])
