from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from pipeline.data_prep import (
    DataPrepError,
    build_unit_lookup,
    clean_text,
    normalize_inv_no,
    normalize_po,
    parse_date,
    parse_money,
    parse_qty,
    parse_raw,
    thai_digits_to_arabic,
)

Q = Decimal("0.01")


def test_clean_text_removes_hidden_chars_and_collapses_spaces() -> None:
    out, applied = clean_text("บริษัท  พรีเมียม​ ไฟฟ้า  จำกัด ")
    assert out == "บริษัท พรีเมียม ไฟฟ้า จำกัด"
    assert applied == ["strip_hidden_chars", "normalize_spaces", "collapse_whitespace"]


def test_clean_text_keeps_thai_marks() -> None:
    out, applied = clean_text("บริษัท ไทยสตีล จำกัด")
    assert out == "บริษัท ไทยสตีล จำกัด"
    assert applied == []


def test_thai_digits() -> None:
    assert thai_digits_to_arabic("๒๕๖๘") == "2568"


@pytest.mark.parametrize(
    ("raw", "expected", "be"),
    [
        ("2025-12-01", date(2025, 12, 1), False),
        ("15/12/2568", date(2025, 12, 15), True),
        ("09/12/2025", date(2025, 12, 9), False),
        ("05 ธ.ค. 2568", date(2025, 12, 5), True),
        ("5 ธันวาคม 2568", date(2025, 12, 5), True),
        ("12 Dec 2025", date(2025, 12, 12), False),
        ("2568-12-15", date(2025, 12, 15), True),
        ("๑๕/๑๒/๒๕๖๘", date(2025, 12, 15), True),
        ("15.12.2025", date(2025, 12, 15), False),
    ],
)
def test_parse_date(raw: str, expected: date, be: bool, rules: dict) -> None:
    d, applied = parse_date(raw, rules)
    assert d == expected
    assert ("date_be_to_ce" in applied) is be


@pytest.mark.parametrize("raw", ["31/02/2568", "2025/12", "15 Foo 2025", "tomorrow"])
def test_parse_date_rejects_bad(raw: str, rules: dict) -> None:
    with pytest.raises(DataPrepError):
        parse_date(raw, rules)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12500 บาท", "12500.00"),
        ("12,500.00", "12500.00"),
        ("฿12,500", "12500.00"),
        ("13,500.-", "13500.00"),
        ("THB 1,234.5", "1234.50"),
        ("49,000.00 บาท", "49000.00"),
        ("500", "500.00"),
    ],
)
def test_parse_money(raw: str, expected: str) -> None:
    v = parse_money(raw, Q)
    assert isinstance(v, Decimal)
    assert v == Decimal(expected)
    assert str(v) == expected


@pytest.mark.parametrize("raw", ["abc", "12.500,00", "", "1.2.3"])
def test_parse_money_rejects_bad(raw: str) -> None:
    with pytest.raises(DataPrepError):
        parse_money(raw, Q)


def test_money_has_no_float_drift() -> None:
    assert parse_money("0.10", Q) + parse_money("0.20", Q) == Decimal("0.30")


@pytest.mark.parametrize(
    ("raw", "qty", "unit"),
    [
        ("200 ถุง", "200", "BAG"),
        ("100 bags", "100", "BAG"),
        ("๒ tons", "2", "TON"),
        ("3 ตัน", "3", "TON"),
        ("25 ลบ.ม.", "25", "M3"),
        ("25 m3", "25", "M3"),
        ("10 ลูกบาศก์เมตร", "10", "M3"),
        ("30 ม้วน", "30", "ROLL"),
        ("1,000 เส้น", "1000", "PCS"),
        ("2.5 ตัน", "2.5", "TON"),
        ("20 ชุด", "20", "SET"),
    ],
)
def test_parse_qty_units_th_en(raw: str, qty: str, unit: str, rules: dict) -> None:
    q, code, _ = parse_qty(raw, build_unit_lookup(rules))
    assert q == Decimal(qty)
    assert code == unit


def test_parse_qty_unknown_unit(rules: dict) -> None:
    with pytest.raises(DataPrepError):
        parse_qty("5 กระสอบ", build_unit_lookup(rules))


def test_normalize_inv_no_strips_zero_width() -> None:
    assert normalize_inv_no("SS-68​-0099") == normalize_inv_no("SS-68-0099") == "SS-68-0099"
    assert normalize_inv_no(" inv - 001 ") == "INV-001"


@pytest.mark.parametrize(
    ("raw", "expected"), [("-", None), ("ไม่มี", None), ("", None), (None, None), (" po-2568-0101 ", "PO-2568-0101")]
)
def test_normalize_po(raw: str | None, expected: str | None) -> None:
    assert normalize_po(raw) == expected


def test_parse_raw_th_labels_do_not_confuse_qty_with_amount() -> None:
    text = "เลขที่: A-1\nจำนวน: 25 ลบ.ม.\nจำนวนเงิน: 12500 บาท\nยอดรวม: 12,500.00\n"
    p = parse_raw(text)
    assert p.inv_no == "A-1"
    assert p.qty == "25 ลบ.ม."
    assert p.subtotal == "12500 บาท"
    assert p.total == "12,500.00"


def test_parse_raw_en_labels() -> None:
    text = "INVOICE\nInvoice No: X-9\nDate: 12 Dec 2025\nVendor: Foo Co., Ltd.\nQty: 5 pcs\nNote: hi: there\n"
    p = parse_raw(text)
    assert (p.inv_no, p.date, p.vendor, p.qty) == ("X-9", "12 Dec 2025", "Foo Co., Ltd.", "5 pcs")
    assert p.note == "hi: there"
