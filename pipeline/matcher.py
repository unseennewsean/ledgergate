"""SQL Match + Dup + Variance (DET)

SQL ใช้ดึงแถว PO/GR; ตัวเลขแปลงเป็น Decimal แล้วคำนวณใน Python
ไม่ SUM ใน SQLite เพราะจะกลายเป็น float
"""

from __future__ import annotations

import sqlite3
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from pipeline.data_prep import find_duplicates
from pipeline.schemas import CleanInvoice, MatchResult

PCT_Q = Decimal("0.01")


def _pick_po_line(rows: list[sqlite3.Row], item: str) -> sqlite3.Row:
    for r in rows:
        if r["item"] == item:
            return r
    return rows[0]


def match_invoice(conn: sqlite3.Connection, clean: CleanInvoice, rules: dict[str, Any]) -> MatchResult:
    m = rules["matching"]
    money_q = Decimal(str(rules["money"]["quantum"]))
    price_tol = Decimal(str(m["price_tolerance_pct"]))
    qty_tol = Decimal(str(m["qty_tolerance"]))

    res = MatchResult(
        billed_qty=clean.qty,
        billed_unit_price=clean.unit_price,
        billed_amount=clean.amount,
    )
    reasons: list[str] = []

    dups = find_duplicates(conn, rules, inv_id=clean.inv_id)
    if dups:
        res.duplicate_of = dups[0].duplicate_of
        reasons.append("duplicate")

    if clean.vendor_match.decision == "unknown":
        reasons.append("vendor_unknown")
    elif clean.vendor_match.decision == "ambiguous":
        reasons.append("vendor_ambiguous")
    reasons.extend(i for i in clean.issues if i not in reasons)

    if clean.po_no is None:
        reasons.append("no_po")
        res.reasons = reasons
        return res

    po_rows = conn.execute(
        "SELECT po_no, line_no, vendor_id, item, unit, qty, unit_price FROM purchase_orders "
        "WHERE po_no = ? ORDER BY line_no",
        (clean.po_no,),
    ).fetchall()
    if not po_rows:
        reasons.append("no_po")
        res.reasons = reasons
        return res

    po = _pick_po_line(po_rows, clean.item)
    res.po_found = True
    res.po_line_no = po["line_no"]
    res.po_vendor_id = po["vendor_id"]
    res.po_unit = po["unit"]
    res.po_qty = Decimal(po["qty"])
    res.po_unit_price = Decimal(po["unit_price"])

    if clean.vendor_match.vendor_id and clean.vendor_match.vendor_id != po["vendor_id"]:
        reasons.append("vendor_mismatch_po")
    if clean.unit != po["unit"]:
        reasons.append("unit_mismatch")

    gr_rows = conn.execute(
        "SELECT gr_no, qty_received FROM goods_receipts WHERE po_no = ? AND line_no = ? ORDER BY gr_no",
        (po["po_no"], po["line_no"]),
    ).fetchall()
    res.gr_nos = [r["gr_no"] for r in gr_rows]
    res.gr_qty = sum((Decimal(r["qty_received"]) for r in gr_rows), Decimal("0"))

    variance = (clean.unit_price - res.po_unit_price) / res.po_unit_price * Decimal("100")
    res.price_variance_pct = variance.quantize(PCT_Q, rounding=ROUND_HALF_UP)
    # เทียบด้วยค่ายังไม่ปัดเศษ กันกรณี 1.004% ถูกปัดเป็น 1.00 แล้วหลุดเกณฑ์
    if abs(variance) > price_tol:
        reasons.append("price_variance")

    if clean.qty > res.po_qty + qty_tol:
        reasons.append("qty_exceeds_po")

    if not gr_rows:
        reasons.append("no_gr")
    else:
        res.qty_over_gr = clean.qty - res.gr_qty
        res.amount_for_received_qty = (min(clean.qty, res.gr_qty) * clean.unit_price).quantize(
            money_q, rounding=ROUND_HALF_UP
        )
        if res.qty_over_gr > qty_tol:
            reasons.append("qty_exceeds_gr")

    res.reasons = reasons
    return res
