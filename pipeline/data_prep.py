"""Intake + Data Prep (DET): parse → clean → vendor match → เก็บ lineage

ทุกขั้นเป็น rule ที่ทดสอบได้ ไม่มี LLM เงินและจำนวนเป็น Decimal ตลอด
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein

from pipeline.schemas import (
    CleanInvoice,
    DuplicateHit,
    LineageEntry,
    ParsedFields,
    RawInvoice,
    VendorCandidate,
    VendorMatch,
)

HIDDEN_CHARS = re.compile("[​‌‍⁠﻿­]")
ODD_SPACES = re.compile("[   　\t]")
MULTI_SPACE = re.compile(r" {2,}")
THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")

# ตัด whitespace + เครื่องหมายวรรคตอนเท่านั้น ห้ามใช้ \W เพราะจะลบสระ/วรรณยุกต์ไทย (หมวด Mn)
VENDOR_KEY_STRIP = re.compile(r"[\s.,()\-&'\"/]+")

NO_PO_VALUES = {"", "-", "--", "n/a", "na", "none", "ไม่มี", "ไม่ระบุ"}

FIELD_LABELS: dict[str, tuple[str, ...]] = {
    "inv_no": ("เลขที่ใบแจ้งหนี้", "เลขที่", "Invoice No.", "Invoice No", "Invoice #"),
    "date": ("วันที่", "Date"),
    "vendor": ("ผู้ขาย", "Vendor", "Supplier"),
    "tax_id": ("เลขประจำตัวผู้เสียภาษี", "Tax ID"),
    "po": ("อ้างอิง PO", "PO Ref", "PO No.", "PO No"),
    "item": ("รายการ", "Item", "Description"),
    "qty": ("จำนวน", "Qty", "Quantity"),
    "unit_price": ("ราคาต่อหน่วย", "Unit Price"),
    "subtotal": ("จำนวนเงิน", "Amount", "Subtotal"),
    "total": ("ยอดรวม", "Total"),
    "note": ("หมายเหตุ", "Note", "Remark", "Remarks"),
}

THAI_MONTHS = {
    "ม.ค.": 1,
    "มกราคม": 1,
    "ก.พ.": 2,
    "กุมภาพันธ์": 2,
    "มี.ค.": 3,
    "มีนาคม": 3,
    "เม.ย.": 4,
    "เมษายน": 4,
    "พ.ค.": 5,
    "พฤษภาคม": 5,
    "มิ.ย.": 6,
    "มิถุนายน": 6,
    "ก.ค.": 7,
    "กรกฎาคม": 7,
    "ส.ค.": 8,
    "สิงหาคม": 8,
    "ก.ย.": 9,
    "กันยายน": 9,
    "ต.ค.": 10,
    "ตุลาคม": 10,
    "พ.ย.": 11,
    "พฤศจิกายน": 11,
    "ธ.ค.": 12,
    "ธันวาคม": 12,
}
EN_MONTHS = {
    m: i
    for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)
}

DATE_YMD = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
DATE_DMY = re.compile(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})$")
DATE_D_MON_Y = re.compile(r"^(\d{1,2})\s+(\S+)\s+(\d{4})$")
QTY_RE = re.compile(r"^([\d,]+(?:\.\d+)?)\s*(.*)$")
# คอมม่าต้องเป็นตัวคั่นหลักพันเท่านั้น กัน "12.500,00" ถูกอ่านเป็น 12.50 เงียบ ๆ
MONEY_RE = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")


class DataPrepError(ValueError):
    """เอกสารขาดฟิลด์บังคับหรืออ่านค่าไม่ได้"""


def clean_text(value: str) -> tuple[str, list[str]]:
    """คืนข้อความที่ล้างแล้ว + ชื่อ rule ที่มีผลจริง"""
    applied: list[str] = []
    s = unicodedata.normalize("NFC", value)
    if HIDDEN_CHARS.search(s):
        s = HIDDEN_CHARS.sub("", s)
        applied.append("strip_hidden_chars")
    if ODD_SPACES.search(s):
        s = ODD_SPACES.sub(" ", s)
        applied.append("normalize_spaces")
    collapsed = MULTI_SPACE.sub(" ", s).strip()
    if collapsed != s:
        applied.append("collapse_whitespace")
    return collapsed, applied


def thai_digits_to_arabic(value: str) -> str:
    return value.translate(THAI_DIGITS)


def _fmt_decimal(d: Decimal) -> str:
    return format(d.normalize(), "f") if d == d.to_integral_value() else format(d, "f")


def parse_raw(text: str) -> ParsedFields:
    """อ่านฟิลด์ตาม label ไทย/อังกฤษ บรรทัดละฟิลด์ ค่าที่ได้ยังเป็นค่าดิบ"""
    found: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line and "：" not in line:
            continue
        label, _, value = line.replace("：", ":").partition(":")
        label_norm, _ = clean_text(label)
        label_cf = label_norm.casefold()
        for key, labels in FIELD_LABELS.items():
            if key in found:
                continue
            if any(label_cf == lab.casefold() for lab in labels):
                found[key] = value.strip(" ")
                break
    return ParsedFields(**found)


def normalize_inv_no(value: str) -> str:
    s, _ = clean_text(thai_digits_to_arabic(value))
    return re.sub(r"\s+", "", s).upper()


def normalize_po(value: str | None) -> str | None:
    if value is None:
        return None
    s, _ = clean_text(thai_digits_to_arabic(value))
    if s.casefold() in NO_PO_VALUES:
        return None
    return re.sub(r"\s+", "", s).upper()


def parse_date(value: str, rules: dict[str, Any]) -> tuple[date, list[str]]:
    s, _ = clean_text(thai_digits_to_arabic(value))
    applied: list[str] = []
    m = DATE_YMD.match(s)
    if m:
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
        applied.append("date_iso")
    elif m := DATE_DMY.match(s):
        d, mo, y = int(m[1]), int(m[2]), int(m[3])
        applied.append("date_dmy")
    elif m := DATE_D_MON_Y.match(s):
        d, y = int(m[1]), int(m[3])
        mon_raw = m[2]
        mo_opt = THAI_MONTHS.get(mon_raw) or EN_MONTHS.get(mon_raw[:3].casefold())
        if mo_opt is None:
            raise DataPrepError(f"อ่านชื่อเดือนไม่ได้: {value!r}")
        mo = mo_opt
        applied.append("date_month_name")
    else:
        raise DataPrepError(f"รูปแบบวันที่ไม่รองรับ: {value!r}")

    if y > int(rules["date"]["be_min_year"]):
        y -= int(rules["date"]["be_offset"])
        applied.append("date_be_to_ce")
    try:
        return date(y, mo, d), applied
    except ValueError as e:
        raise DataPrepError(f"วันที่ไม่ถูกต้อง: {value!r}") from e


def parse_money(value: str, quantum: Decimal) -> Decimal:
    s, _ = clean_text(thai_digits_to_arabic(value))
    s = re.sub(r"(บาท|THB|฿|\s)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\.?-$", "", s)
    if not MONEY_RE.match(s):
        raise DataPrepError(f"อ่านยอดเงินไม่ได้: {value!r}")
    s = s.replace(",", "")
    try:
        return Decimal(s).quantize(quantum, rounding=ROUND_HALF_UP)
    except InvalidOperation as e:
        raise DataPrepError(f"อ่านยอดเงินไม่ได้: {value!r}") from e


def build_unit_lookup(rules: dict[str, Any]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for code, words in rules["units"].items():
        lookup[code.casefold()] = code
        for w in words:
            lookup[str(w).casefold()] = code
    return lookup


def parse_qty(value: str, unit_lookup: dict[str, str]) -> tuple[Decimal, str, str]:
    """คืน (qty, unit_code, unit_raw)"""
    s, _ = clean_text(thai_digits_to_arabic(value))
    m = QTY_RE.match(s)
    if not m:
        raise DataPrepError(f"อ่านจำนวนไม่ได้: {value!r}")
    try:
        qty = Decimal(m[1].replace(",", ""))
    except InvalidOperation as e:
        raise DataPrepError(f"อ่านจำนวนไม่ได้: {value!r}") from e
    unit_raw = m[2].strip()
    code = unit_lookup.get(unit_raw.casefold())
    if code is None:
        raise DataPrepError(f"ไม่รู้จักหน่วยนับ: {unit_raw!r}")
    return qty, code, unit_raw


@dataclass
class VendorIndex:
    exact: dict[str, str] = field(default_factory=dict)
    alias: dict[str, str] = field(default_factory=dict)
    names: list[tuple[str, str]] = field(default_factory=list)  # (vendor_id, display name)
    inactive: set[str] = field(default_factory=set)


def load_vendor_index(conn: sqlite3.Connection) -> VendorIndex:
    idx = VendorIndex()
    for r in conn.execute("SELECT vendor_id, name_th, name_en, status FROM vendor_master ORDER BY vendor_id"):
        for name in (r["name_th"], r["name_en"]):
            idx.exact[clean_text(name)[0].casefold()] = r["vendor_id"]
            idx.names.append((r["vendor_id"], name))
        if r["status"] != "active":
            idx.inactive.add(r["vendor_id"])
    for r in conn.execute("SELECT alias, vendor_id FROM vendor_aliases ORDER BY alias"):
        idx.alias[clean_text(r["alias"])[0].casefold()] = r["vendor_id"]
        idx.names.append((r["vendor_id"], r["alias"]))
    return idx


def vendor_key(name: str, legal_tokens: list[str]) -> str:
    cleaned, _ = clean_text(name)
    drop = {t.casefold() for t in legal_tokens}
    kept = [tok for tok in cleaned.casefold().split(" ") if tok not in drop]
    return VENDOR_KEY_STRIP.sub("", "".join(kept))


def match_vendor(name: str, idx: VendorIndex, rules: dict[str, Any]) -> VendorMatch:
    vr = rules["vendor"]
    cleaned_cf = clean_text(name)[0].casefold()
    if cleaned_cf in idx.exact:
        return VendorMatch(vendor_id=idx.exact[cleaned_cf], confidence=1.0, method="exact", decision="accepted")
    if cleaned_cf in idx.alias:
        return VendorMatch(vendor_id=idx.alias[cleaned_cf], confidence=1.0, method="alias", decision="accepted")

    key = vendor_key(name, vr["legal_tokens"])
    best: dict[str, VendorCandidate] = {}
    for vid, cand_name in idx.names:
        score = round(fuzz.ratio(key, vendor_key(cand_name, vr["legal_tokens"])), 2)
        if vid not in best or score > best[vid].score:
            best[vid] = VendorCandidate(vendor_id=vid, matched_name=cand_name, score=score)
    ranked = sorted(best.values(), key=lambda c: (-c.score, c.vendor_id))[:3]
    if not ranked:
        return VendorMatch(vendor_id=None, confidence=0.0, method="none", decision="unknown")

    top = ranked[0]
    second_score = ranked[1].score if len(ranked) > 1 else 0.0
    conf = round(top.score / 100, 4)
    clear_lead = top.score - second_score >= float(vr["ambiguity_margin"])
    if top.score >= float(vr["accept_score"]) and clear_lead:
        return VendorMatch(
            vendor_id=top.vendor_id, confidence=conf, method="fuzzy", decision="accepted", candidates=ranked
        )
    if top.score >= float(vr["review_min_score"]):
        return VendorMatch(vendor_id=None, confidence=conf, method="fuzzy", decision="ambiguous", candidates=ranked)
    return VendorMatch(vendor_id=None, confidence=conf, method="none", decision="unknown", candidates=ranked)


def _require(parsed: ParsedFields, name: str) -> str:
    val = getattr(parsed, name)
    if val is None or not val.strip():
        raise DataPrepError(f"ขาดฟิลด์บังคับ: {name}")
    return val


def prep_invoice(
    raw: RawInvoice, idx: VendorIndex, rules: dict[str, Any], parsed: ParsedFields | None = None
) -> CleanInvoice:
    quantum = Decimal(str(rules["money"]["quantum"]))
    tol = Decimal(str(rules["money"]["amount_check_tolerance"]))
    unit_lookup = build_unit_lookup(rules)
    lineage: list[LineageEntry] = []
    issues: list[str] = []

    def log(field_name: str, rule: str, before: str | None, after: str | None) -> None:
        lineage.append(LineageEntry(field=field_name, rule=rule, before=before, after=after))

    p = parsed if parsed is not None else parse_raw(raw.raw_text)

    inv_no_raw = _require(p, "inv_no")
    inv_no = normalize_inv_no(inv_no_raw)
    if inv_no != inv_no_raw:
        log("inv_no", "normalize_inv_no", inv_no_raw, inv_no)

    date_raw = _require(p, "date")
    inv_date, date_rules = parse_date(date_raw, rules)
    log("inv_date", "+".join(date_rules), date_raw, inv_date.isoformat())

    vendor_raw = _require(p, "vendor")
    vendor_clean, vendor_rules = clean_text(vendor_raw)
    if vendor_rules:
        log("vendor", "+".join(vendor_rules), vendor_raw, vendor_clean)
    vm = match_vendor(vendor_raw, idx, rules)
    log("vendor_id", f"vendor_{vm.method}:{vm.decision}", vendor_clean, vm.vendor_id)
    if vm.vendor_id and vm.vendor_id in idx.inactive:
        issues.append("vendor_inactive")

    po_no = normalize_po(p.po)
    if p.po is not None and po_no != p.po:
        log("po_no", "normalize_po", p.po, po_no)

    item_raw = _require(p, "item")
    item, item_rules = clean_text(item_raw)
    if item_rules:
        log("item", "+".join(item_rules), item_raw, item)

    qty_raw = _require(p, "qty")
    qty, unit, unit_raw = parse_qty(qty_raw, unit_lookup)
    log("qty", "parse_qty+unit_map", qty_raw, f"{_fmt_decimal(qty)} {unit}")

    price_raw = _require(p, "unit_price")
    unit_price = parse_money(price_raw, quantum)
    if str(unit_price) != price_raw:
        log("unit_price", "parse_money", price_raw, str(unit_price))

    if p.total is None and p.subtotal is None:
        raise DataPrepError("ขาดยอดเงิน")
    amount_src = p.total if p.total is not None else p.subtotal
    assert amount_src is not None
    amount = parse_money(amount_src, quantum)
    if str(amount) != amount_src:
        log("amount", "parse_money", amount_src, str(amount))
    if p.subtotal is not None and p.total is not None:
        subtotal = parse_money(p.subtotal, quantum)
        log("amount", "reconcile_subtotal_total", f"{p.subtotal} | {p.total}", str(amount))
        if abs(subtotal - amount) > tol:
            issues.append("subtotal_total_mismatch")

    expected = (qty * unit_price).quantize(quantum, rounding=ROUND_HALF_UP)
    if abs(expected - amount) > tol:
        issues.append("amount_mismatch")

    note: str | None = None
    if p.note is not None:
        note, _ = clean_text(p.note)
        if note in {"", "-"}:
            note = None

    return CleanInvoice(
        inv_id=raw.inv_id,
        received_at=raw.received_at,
        vendor_name_raw=vendor_raw,
        vendor_name_clean=vendor_clean,
        vendor_match=vm,
        inv_no_norm=inv_no,
        inv_date=inv_date,
        po_no=po_no,
        item=item,
        qty=qty,
        unit=unit,
        unit_price=unit_price,
        amount=amount,
        note=note,
        issues=issues,
        lineage=lineage,
    )


def save_clean(conn: sqlite3.Connection, c: CleanInvoice) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO invoices_clean
           (inv_id, vendor_name_raw, vendor_id, vendor_conf, vendor_decision, inv_no_norm, inv_date,
            po_no, item, qty, unit, unit_price, amount, note, issues_json, lineage_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            c.inv_id,
            c.vendor_name_raw,
            c.vendor_match.vendor_id,
            c.vendor_match.confidence,
            c.vendor_match.decision,
            c.inv_no_norm,
            c.inv_date.isoformat(),
            c.po_no,
            c.item,
            _fmt_decimal(c.qty),
            c.unit,
            str(c.unit_price),
            str(c.amount),
            c.note,
            json.dumps(c.issues, ensure_ascii=False),
            json.dumps(
                {"lineage": [e.model_dump() for e in c.lineage], "vendor_match": c.vendor_match.model_dump()},
                ensure_ascii=False,
            ),
        ),
    )


def load_raw(conn: sqlite3.Connection) -> list[RawInvoice]:
    rows = conn.execute("SELECT inv_id, raw_text, received_at FROM incoming_invoices ORDER BY received_at, inv_id")
    return [RawInvoice(**dict(r)) for r in rows]


def prep_all(conn: sqlite3.Connection, rules: dict[str, Any]) -> list[CleanInvoice]:
    idx = load_vendor_index(conn)
    out = []
    for raw in load_raw(conn):
        c = prep_invoice(raw, idx, rules)
        save_clean(conn, c)
        out.append(c)
    conn.commit()
    return out


def find_duplicates(conn: sqlite3.Connection, rules: dict[str, Any], inv_id: str | None = None) -> list[DuplicateHit]:
    """ใบที่มาทีหลังซึ่ง vendor+ยอด+วันที่ตรงกับใบก่อนหน้า และเลขที่ใกล้กันหลัง normalize

    ใบที่ vendor ยังระบุไม่ได้จะไม่ถูกเช็คที่นี่ เพราะไปตกที่ NEEDS_REVIEW อยู่แล้ว
    """
    max_dist = int(rules["duplicate"]["max_inv_no_edit_distance"])
    rows = conn.execute(
        """SELECT later.inv_id AS inv_id, earlier.inv_id AS dup_of,
                  later.inv_no_norm AS later_no, earlier.inv_no_norm AS earlier_no
           FROM invoices_clean later
           JOIN incoming_invoices li ON li.inv_id = later.inv_id
           JOIN invoices_clean earlier
             ON earlier.vendor_id = later.vendor_id
            AND earlier.amount = later.amount
            AND earlier.inv_date = later.inv_date
            AND earlier.inv_id <> later.inv_id
           JOIN incoming_invoices ei ON ei.inv_id = earlier.inv_id
          WHERE later.vendor_id IS NOT NULL
            AND ei.received_at < li.received_at
            AND (:inv_id IS NULL OR later.inv_id = :inv_id)
          ORDER BY li.received_at, ei.received_at""",
        {"inv_id": inv_id},
    ).fetchall()
    hits: dict[str, DuplicateHit] = {}
    for r in rows:
        if r["inv_id"] in hits:
            continue
        dist = Levenshtein.distance(r["later_no"], r["earlier_no"])
        if dist <= max_dist:
            hits[r["inv_id"]] = DuplicateHit(inv_id=r["inv_id"], duplicate_of=r["dup_of"], inv_no_edit_distance=dist)
    return list(hits.values())
