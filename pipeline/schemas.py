from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

VendorDecision = Literal["accepted", "ambiguous", "unknown"]
VendorMethod = Literal["exact", "alias", "fuzzy", "none"]
Status = Literal["DRAFT_READY", "NEEDS_REVIEW", "REJECT_DUPLICATE"]


class RawInvoice(BaseModel):
    model_config = ConfigDict(frozen=True)

    inv_id: str
    raw_text: str
    received_at: str


class ParsedFields(BaseModel):
    """ค่าดิบตามที่อ่านได้จากเอกสาร ยังไม่ clean"""

    inv_no: str | None = None
    date: str | None = None
    vendor: str | None = None
    tax_id: str | None = None
    po: str | None = None
    item: str | None = None
    qty: str | None = None
    unit_price: str | None = None
    subtotal: str | None = None
    total: str | None = None
    note: str | None = None


class LineageEntry(BaseModel):
    field: str
    rule: str
    before: str | None
    after: str | None


class VendorCandidate(BaseModel):
    vendor_id: str
    matched_name: str
    score: float = Field(ge=0, le=100)


class VendorMatch(BaseModel):
    vendor_id: str | None
    confidence: float = Field(ge=0, le=1)
    method: VendorMethod
    decision: VendorDecision
    candidates: list[VendorCandidate] = Field(default_factory=list)


class CleanInvoice(BaseModel):
    inv_id: str
    received_at: str
    vendor_name_raw: str | None
    vendor_name_clean: str | None
    vendor_match: VendorMatch
    inv_no_norm: str
    inv_date: date
    po_no: str | None
    item: str
    qty: Decimal
    unit: str
    unit_price: Decimal
    amount: Decimal
    note: str | None
    issues: list[str] = Field(default_factory=list)
    lineage: list[LineageEntry] = Field(default_factory=list)

    @field_validator("qty", "unit_price", "amount", mode="before")
    @classmethod
    def _no_float(cls, v: object) -> object:
        if isinstance(v, float):
            raise ValueError("ห้ามใช้ float กับเงิน/จำนวน")
        return v

    @field_validator("qty")
    @classmethod
    def _qty_positive(cls, v: Decimal) -> Decimal:
        if v <= 0:
            raise ValueError("qty ต้องมากกว่า 0")
        return v

    @field_validator("unit_price", "amount")
    @classmethod
    def _money_non_negative(cls, v: Decimal) -> Decimal:
        if v < 0:
            raise ValueError("เงินต้องไม่ติดลบ")
        return v


class DuplicateHit(BaseModel):
    inv_id: str
    duplicate_of: str
    inv_no_edit_distance: int


class Flag(BaseModel):
    code: str
    source: Literal["DET", "LLM"]
    detail: str = ""


class MatchResult(BaseModel):
    """ผลเทียบ PO/GR ตัวเลขทั้งหมดคำนวณด้วย Decimal จากค่าที่ query ด้วย SQL"""

    duplicate_of: str | None = None
    po_found: bool = False
    po_line_no: int | None = None
    po_vendor_id: str | None = None
    po_unit: str | None = None
    po_qty: Decimal | None = None
    po_unit_price: Decimal | None = None
    gr_nos: list[str] = Field(default_factory=list)
    gr_qty: Decimal = Decimal("0")
    billed_qty: Decimal | None = None
    billed_unit_price: Decimal | None = None
    billed_amount: Decimal | None = None
    price_variance_pct: Decimal | None = None
    qty_over_gr: Decimal | None = None
    amount_for_received_qty: Decimal | None = None
    reasons: list[str] = Field(default_factory=list)


Urgency = Literal["low", "medium", "high"]
RecommendedAction = Literal[
    "NONE", "HOLD", "RETURN_TO_VENDOR", "VERIFY_VENDOR", "REQUEST_GR", "REQUEST_PO", "ESCALATE_SECURITY"
]


class Explanation(BaseModel):
    summary_th: str
    evidence: list[str] = Field(default_factory=list)
    urgency: Urgency
    recommended_action: RecommendedAction
    source: Literal["LLM_LIVE", "LLM_REPLAY", "TEMPLATE"]


class TraceEntry(BaseModel):
    node: str
    mode: Literal["DET", "LLM_LIVE", "LLM_REPLAY"]
    rule_triggered: str | None
    latency_ms: float
    note: str = ""


class InvoiceState(BaseModel):
    raw: RawInvoice
    parsed: ParsedFields | None = None
    clean: CleanInvoice | None = None
    vendor_match: VendorMatch | None = None
    match_result: MatchResult | None = None
    flags: list[Flag] = Field(default_factory=list)
    status: Status | None = None
    gate_reasons: list[str] = Field(default_factory=list)
    primary_reason: str | None = None
    explanation: Explanation | None = None
    trace: list[TraceEntry] = Field(default_factory=list)

    def flag_codes(self) -> list[str]:
        return [f.code for f in self.flags]
