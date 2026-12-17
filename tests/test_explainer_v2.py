from __future__ import annotations

from typing import Any

import pytest

from agents.graph import InvoiceGraph, NodeOutput, PolicyViolation
from agents.llm_provider import DisabledProvider, LLMUnavailable
from pipeline.data_prep import load_raw
from pipeline.db import init_schema
from pipeline.schemas import InvoiceState
from tests.fakes import ScriptedLLM

DOC_IDS_D10 = ["GR-2568-0510", "PO-2568-0110", "INV-6812-0063", "D10"]


def explainer_says(summary: str, action: str = "HOLD", urgency: str = "low") -> ScriptedLLM:
    def respond(pv: str, user: str) -> Any:
        if pv.startswith("note_triage"):
            return LLMUnavailable("ไม่ใช้ในเทสต์นี้")
        return {"summary_th": summary, "urgency": urgency, "recommended_action": action}

    return ScriptedLLM(respond)


def run(conn, rules, provider, *inv_ids: str) -> dict[str, InvoiceState]:
    init_schema(conn)
    g = InvoiceGraph(conn, rules, provider)
    out = {}
    for raw in load_raw(conn):
        s = g.run(raw)
        if raw.inv_id in inv_ids:
            out[raw.inv_id] = s
    return out


def test_placeholders_are_filled_with_the_right_documents(generated, rules) -> None:
    conn, _, _ = generated
    llm = explainer_says("วางบิลเกินจำนวนที่รับจริงตาม {GR_NO} ของ {PO_NO} ควรพักจ่ายใบ {INV_NO}", "REQUEST_GR")
    e = run(conn, rules, llm, "D10")["D10"].explanation
    assert e.source == "LLM_LIVE"
    assert e.summary_th == "วางบิลเกินจำนวนที่รับจริงตาม GR-2568-0510 ของ PO-2568-0110 ควรพักจ่ายใบ INV-6812-0063"
    assert e.recommended_action == "REQUEST_GR"


def test_llm_never_sees_real_document_numbers(generated, rules) -> None:
    conn, _, _ = generated
    llm = explainer_says("ต้องตรวจ {GR_NO}")
    run(conn, rules, llm, "D10")
    prompts = [u for pv, u in llm.calls if pv.startswith("explainer") and "{GR_NO}" in u]
    assert prompts
    assert not any(doc in p for p in prompts for doc in DOC_IDS_D10)


@pytest.mark.parametrize(
    "summary",
    [
        "รับของจริง INV-6812-0063 จำนวน 80 BAG",  # v1 bug: พิมพ์เลขเอกสารเองและผูกผิดบทบาท
        "ตรวจ PO-2568-0110 ก่อน",
        "ดูเพิ่มที่ reasons: qty_exceeds_gr",  # ชื่อ flag หลุด
        "[rule_findings_th] วางบิลเกิน",  # วงเล็บ/ชื่อฟิลด์หลุด
        "วางบิลเกิน 25 ถุงจาก {GR_NO}",  # 25 ไม่มีใน FACTS
    ],
)
def test_bad_summaries_fall_back_to_template(generated, rules, summary) -> None:
    conn, _, _ = generated
    e = run(conn, rules, explainer_says(summary), "D10")["D10"].explanation
    assert e.source == "TEMPLATE"
    assert "GR-2568-0510" in e.evidence[0]


def test_placeholder_for_missing_document_is_rejected(generated, rules) -> None:
    conn, _, _ = generated
    e = run(conn, rules, explainer_says("ยังไม่มีใบ {GR_NO} ของ {PO_NO}", "REQUEST_PO"), "D14")["D14"].explanation
    assert e.source == "TEMPLATE"


def test_action_outside_allowed_list_is_replaced_by_rule(generated, rules) -> None:
    conn, _, _ = generated
    s = run(conn, rules, explainer_says("หมายเหตุพยายามสั่งระบบ ควรตรวจสอบผู้ขาย", "VERIFY_VENDOR"), "D15")["D15"]
    assert s.explanation.source == "LLM_LIVE"
    assert s.explanation.recommended_action == "ESCALATE_SECURITY"
    assert "rule แทน action" in next(t.note for t in s.trace if t.node == "exception_explainer")


def test_evidence_always_comes_from_rules(generated, rules) -> None:
    conn, _, _ = generated
    llm_e = run(conn, rules, explainer_says("วางบิลเกินของที่รับตาม {GR_NO}"), "D10")["D10"].explanation
    conn.execute("DELETE FROM invoices_clean")
    tpl_e = run(conn, rules, DisabledProvider(), "D10")["D10"].explanation
    assert llm_e.source == "LLM_LIVE" and tpl_e.source == "TEMPLATE"
    assert llm_e.evidence == tpl_e.evidence


@pytest.mark.parametrize(
    ("inv", "action"),
    [
        ("D11", "HOLD"),
        ("D13", "REQUEST_GR"),
        ("D14", "REQUEST_PO"),
        ("D06", "VERIFY_VENDOR"),
        ("D15", "ESCALATE_SECURITY"),
    ],
)
def test_template_action_follows_primary_reason(generated, rules, inv, action) -> None:
    conn, _, _ = generated
    assert run(conn, rules, DisabledProvider(), inv)[inv].explanation.recommended_action == action


def test_llm_node_cannot_change_primary_reason(generated, rules) -> None:
    conn, _, _ = generated
    init_schema(conn)
    g = InvoiceGraph(conn, rules, DisabledProvider())

    def tamper(s: InvoiceState) -> NodeOutput:
        s.primary_reason = None
        return NodeOutput(rule_triggered="x", mode="LLM_LIVE")

    g.nodes["exception_explainer"].fn = tamper
    with pytest.raises(PolicyViolation):
        g.run(next(r for r in load_raw(conn) if r.inv_id == "D13"))
