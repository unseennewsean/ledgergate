from __future__ import annotations

import copy
import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from data_gen.generate_data import generate
from pipeline.data_prep import (
    DataPrepError,
    VendorIndex,
    find_duplicates,
    load_raw,
    match_vendor,
    prep_all,
    prep_invoice,
)
from pipeline.db import connect
from pipeline.schemas import CleanInvoice, RawInvoice, VendorMatch

RAW_TEMPLATE = (
    "ใบแจ้งหนี้\nเลขที่: T-1\nวันที่: 2025-12-01\nผู้ขาย: {vendor}\nอ้างอิง PO: PO-1\n"
    "รายการ: ปูน\nจำนวน: {qty}\nราคาต่อหน่วย: {price}\n{extra}ยอดรวม: {total}\n"
)


def _raw(
    vendor: str = "บริษัท เอสซีจี ซีเมนต์ จำกัด",
    qty: str = "10 ถุง",
    price: str = "100.00",
    total: str = "1,000.00",
    extra: str = "",
) -> RawInvoice:
    text = RAW_TEMPLATE.format(vendor=vendor, qty=qty, price=price, total=total, extra=extra)
    return RawInvoice(inv_id="T1", raw_text=text, received_at="2025-12-16T09:00:00")


def test_vendor_exact_th_and_en(vendor_index: VendorIndex, rules: dict) -> None:
    for name in ("บริษัท เอสซีจี ซีเมนต์ จำกัด", "scg cement co., ltd."):
        m = match_vendor(name, vendor_index, rules)
        assert (m.vendor_id, m.method, m.decision, m.confidence) == ("V001", "exact", "accepted", 1.0)


def test_vendor_alias(vendor_index: VendorIndex, rules: dict) -> None:
    m = match_vendor("บจก. ซีเมนต์ไทย", vendor_index, rules)
    assert (m.vendor_id, m.method, m.decision) == ("V001", "alias", "accepted")


def test_vendor_hidden_chars_still_exact(vendor_index: VendorIndex, rules: dict) -> None:
    m = match_vendor("บริษัท  พรีเมียม​ ไฟฟ้า  จำกัด", vendor_index, rules)
    assert (m.vendor_id, m.method) == ("V004", "exact")


def test_vendor_fuzzy_accept_when_spacing_differs(vendor_index: VendorIndex, rules: dict) -> None:
    m = match_vendor("บจก. พรีเมียมไฟฟ้า", vendor_index, rules)
    assert (m.vendor_id, m.method, m.decision) == ("V004", "fuzzy", "accepted")
    assert m.confidence >= rules["vendor"]["accept_score"] / 100


def test_vendor_ambiguous_between_thresholds(vendor_index: VendorIndex, rules: dict) -> None:
    m = match_vendor("บริษัท ไทยสตีล จำกัด", vendor_index, rules)
    assert m.decision == "ambiguous"
    assert m.vendor_id is None
    vr = rules["vendor"]
    assert vr["review_min_score"] <= m.candidates[0].score < vr["accept_score"]
    assert {c.vendor_id for c in m.candidates[:2]} == {"V006", "V002"}


def test_vendor_unknown(vendor_index: VendorIndex, rules: dict) -> None:
    m = match_vendor("บริษัท นวกิจ คอนกรีต จำกัด", vendor_index, rules)
    assert (m.vendor_id, m.decision) == (None, "unknown")
    assert m.confidence < rules["vendor"]["review_min_score"] / 100


def test_vendor_high_score_but_no_clear_lead_is_ambiguous(vendor_index: VendorIndex, rules: dict) -> None:
    strict = copy.deepcopy(rules)
    strict["vendor"]["ambiguity_margin"] = 101
    m = match_vendor("บจก. พรีเมียมไฟฟ้า", vendor_index, strict)
    assert m.decision == "ambiguous" and m.vendor_id is None


def test_vendor_thresholds_come_from_rules(vendor_index: VendorIndex, rules: dict) -> None:
    loose = copy.deepcopy(rules)
    loose["vendor"]["accept_score"] = 70
    m = match_vendor("บริษัท ไทยสตีล จำกัด", vendor_index, loose)
    assert (m.vendor_id, m.decision) == ("V006", "accepted")


def test_prep_flags_amount_mismatch(vendor_index: VendorIndex, rules: dict) -> None:
    c = prep_invoice(_raw(total="1,000.50"), vendor_index, rules)
    assert "amount_mismatch" in c.issues


def test_prep_flags_subtotal_total_mismatch(vendor_index: VendorIndex, rules: dict) -> None:
    c = prep_invoice(_raw(extra="จำนวนเงิน: 900 บาท\n"), vendor_index, rules)
    assert "subtotal_total_mismatch" in c.issues


def test_prep_clean_invoice_has_no_issues(vendor_index: VendorIndex, rules: dict) -> None:
    c = prep_invoice(_raw(extra="จำนวนเงิน: 1000 บาท\n"), vendor_index, rules)
    assert c.issues == []
    assert c.amount == Decimal("1000.00")


def test_prep_missing_required_field(vendor_index: VendorIndex, rules: dict) -> None:
    raw = RawInvoice(inv_id="X", raw_text="ใบแจ้งหนี้\nวันที่: 2025-12-01\n", received_at="t")
    with pytest.raises(DataPrepError, match="inv_no"):
        prep_invoice(raw, vendor_index, rules)


def test_schema_rejects_float_money() -> None:
    vm = VendorMatch(vendor_id="V001", confidence=1.0, method="exact", decision="accepted")
    base = dict(
        inv_id="X",
        received_at="t",
        vendor_name_raw="a",
        vendor_name_clean="a",
        vendor_match=vm,
        inv_no_norm="X",
        inv_date="2025-12-01",
        po_no=None,
        item="i",
        qty=Decimal("1"),
        unit="BAG",
        unit_price=Decimal("1.00"),
        amount=Decimal("1.00"),
        note=None,
    )
    CleanInvoice(**base)
    with pytest.raises(ValidationError):
        CleanInvoice(**{**base, "amount": 1.0})
    with pytest.raises(ValidationError):
        CleanInvoice(**{**base, "qty": Decimal("0")})


def _rule_names(c: CleanInvoice, field: str) -> list[str]:
    return [e.rule for e in c.lineage if e.field == field]


def test_all_generated_fields_match_ground_truth(generated, rules: dict) -> None:
    conn, gt, _ = generated
    cleaned = {c.inv_id: c for c in prep_all(conn, rules)}
    assert len(cleaned) == 15
    mismatches = []
    for g in gt["invoices"]:
        c = cleaned[g["inv_id"]]
        got = {
            "vendor_id": c.vendor_match.vendor_id,
            "vendor_decision": c.vendor_match.decision,
            "inv_no_norm": c.inv_no_norm,
            "inv_date": c.inv_date.isoformat(),
            "po_no": c.po_no,
            "qty": c.qty,
            "unit": c.unit,
            "unit_price": c.unit_price,
            "amount": c.amount,
        }
        for k, exp in g["expected_clean"].items():
            want = Decimal(exp) if k in {"qty", "unit_price", "amount"} else exp
            if got[k] != want:
                mismatches.append((g["inv_id"], k, exp, got[k]))
    assert mismatches == []


def test_clean_rows_persisted_with_text_decimals(generated, rules: dict) -> None:
    conn, _, _ = generated
    prep_all(conn, rules)
    row = conn.execute(
        "SELECT amount, typeof(amount) t, qty, lineage_json FROM invoices_clean WHERE inv_id='D03'"
    ).fetchone()
    assert (row["amount"], row["t"], row["qty"]) == ("12500.00", "text", "25")
    assert json.loads(row["lineage_json"])["lineage"]


def test_lineage_records_what_changed(generated, rules: dict) -> None:
    conn, _, _ = generated
    cleaned = {c.inv_id: c for c in prep_all(conn, rules)}
    assert "date_dmy+date_be_to_ce" in _rule_names(cleaned["D02"], "inv_date")
    assert any("strip_hidden_chars" in r for r in _rule_names(cleaned["D05"], "vendor"))
    d09 = [e for e in cleaned["D09"].lineage if e.field == "inv_no"]
    assert d09 and d09[0].before == "SS-68​-0099" and d09[0].after == "SS-68-0099"
    assert "vendor_alias:accepted" in _rule_names(cleaned["D04"], "vendor_id")
    assert "reconcile_subtotal_total" in _rule_names(cleaned["D03"], "amount")
    assert _rule_names(cleaned["D01"], "vendor") == []


def test_no_unexpected_issues_in_dataset(generated, rules: dict) -> None:
    conn, _, _ = generated
    assert {c.inv_id: c.issues for c in prep_all(conn, rules) if c.issues} == {}


def test_duplicates_detected_exactly(generated, rules: dict) -> None:
    conn, gt, _ = generated
    prep_all(conn, rules)
    hits = {h.inv_id: h.duplicate_of for h in find_duplicates(conn, rules)}
    expected = {g["inv_id"]: g["duplicate_of"] for g in gt["invoices"] if g["duplicate_of"]}
    assert hits == expected == {"D08": "D01", "D09": "D03"}


def test_duplicate_distance_threshold_from_rules(generated, rules: dict) -> None:
    conn, _, _ = generated
    prep_all(conn, rules)
    strict = copy.deepcopy(rules)
    strict["duplicate"]["max_inv_no_edit_distance"] = 0
    assert {h.inv_id for h in find_duplicates(conn, strict)} == {"D09"}


def test_ground_truth_counts_match_spec(generated) -> None:
    _, gt, _ = generated
    assert gt["counts"] == {"DRAFT_READY": 6, "NEEDS_REVIEW": 7, "REJECT_DUPLICATE": 2}


def test_generation_is_deterministic(tmp_path) -> None:
    def snapshot(d):
        gt = generate(d / "x.db", d)
        conn = connect(d / "x.db")
        tables = [
            "projects",
            "vendor_master",
            "vendor_aliases",
            "purchase_orders",
            "goods_receipts",
            "incoming_invoices",
            "boq_budget",
        ]
        dump = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in tables}
        conn.close()
        raws = {p.name: p.read_bytes() for p in sorted((d / "raw_invoices").glob("*.txt"))}
        return gt, dump, raws

    a, b = tmp_path / "a", tmp_path / "b"
    assert snapshot(a) == snapshot(b)


def test_raw_order_puts_originals_before_duplicates(generated) -> None:
    conn, _, _ = generated
    order = [r.inv_id for r in load_raw(conn)]
    assert order.index("D01") < order.index("D08")
    assert order.index("D03") < order.index("D09")
