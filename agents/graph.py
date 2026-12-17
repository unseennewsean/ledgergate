"""State graph แบบ explicit: แต่ละ node เป็นเมธอดหนึ่งตัว เส้นทางอยู่ใน next_node()

  intake → data_prep → sql_match → note_triage → policy_gate ─┬─ NEEDS_REVIEW → exception_explainer → enqueue
                                                             └─ อื่น ๆ ──────────────────────────────→ enqueue

ตัว graph บังคับกติกาความปลอดภัยเอง (ไม่พึ่งความระวังของแต่ละ node):
  1) flag เพิ่มได้อย่างเดียว ลบหรือแก้ flag เดิมไม่ได้
  2) มีแค่ policy_gate ที่ตั้ง status ได้
  3) node LLM เพิ่มได้เฉพาะ flag ที่ source="LLM"
ทุก node เขียน agent_audit_logs หนึ่งแถว
"""

from __future__ import annotations

import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Callable

from agents.exception_explainer import explain, template_explanation
from agents.llm_provider import CallOutcome, DisabledProvider, LiveWithReplayFallback, LLMProvider, ReplayProvider
from agents.note_triage import triage_note
from pipeline.audit import AuditLogger, Mode, canonical_json
from pipeline.data_prep import (
    DataPrepError,
    VendorIndex,
    clean_text,
    load_vendor_index,
    parse_raw,
    prep_invoice,
    save_clean,
)
from pipeline.gate import decide
from pipeline.matcher import match_invoice
from pipeline.schemas import Flag, InvoiceState, RawInvoice, TraceEntry

END = "__end__"


class PolicyViolation(RuntimeError):
    """node พยายามทำสิ่งที่ graph ไม่อนุญาต (ลด flag / ตั้ง status เอง)"""


@dataclass
class NodeOutput:
    rule_triggered: str | None
    output: dict[str, Any] = field(default_factory=dict)
    mode: Mode = "DET"
    note: str = ""


@dataclass
class NodeSpec:
    name: str
    kind: str  # "DET" | "LLM"
    fn: Callable[[InvoiceState], NodeOutput]
    input_of: Callable[[InvoiceState], Any]


def provider_mode(p: LLMProvider) -> Mode:
    if isinstance(p, DisabledProvider):
        return "DET"
    if isinstance(p, ReplayProvider):
        return "LLM_REPLAY"
    if isinstance(p, LiveWithReplayFallback) and p.degraded:
        return "LLM_REPLAY"
    return "LLM_LIVE"


def failure_rule(out: CallOutcome) -> str:
    return "llm_disabled" if (out.error or "").startswith("llm_disabled") else "llm_failed"


class InvoiceGraph:
    def __init__(
        self, conn: sqlite3.Connection, rules: dict[str, Any], provider: LLMProvider, run_id: str | None = None
    ) -> None:
        self.conn = conn
        self.rules = rules
        self.provider = provider
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.audit = AuditLogger(conn, self.run_id)
        self.vendor_index: VendorIndex = load_vendor_index(conn)
        self.injection_res = [re.compile(p, re.IGNORECASE) for p in rules["injection"]["patterns"]]
        self.nodes: dict[str, NodeSpec] = {
            "intake": NodeSpec("intake", "DET", self.intake, lambda s: s.raw.raw_text),
            "data_prep": NodeSpec("data_prep", "DET", self.data_prep, lambda s: s.parsed),
            "sql_match": NodeSpec("sql_match", "DET", self.sql_match, lambda s: s.clean),
            "note_triage": NodeSpec(
                "note_triage", "LLM", self.note_triage, lambda s: s.parsed.note if s.parsed else None
            ),
            "policy_gate": NodeSpec("policy_gate", "DET", self.policy_gate, lambda s: s.flag_codes()),
            "exception_explainer": NodeSpec(
                "exception_explainer",
                "LLM",
                self.exception_explainer,
                lambda s: [s.status, s.flag_codes(), s.match_result],
            ),
            "enqueue": NodeSpec("enqueue", "DET", self.enqueue, lambda s: [s.status, s.explanation]),
        }

    def next_node(self, current: str, s: InvoiceState) -> str:
        if current == "intake":
            return "data_prep"
        if current == "data_prep":
            return "sql_match" if s.clean is not None else "note_triage"
        if current == "sql_match":
            return "note_triage"
        if current == "note_triage":
            return "policy_gate"
        if current == "policy_gate":
            return "exception_explainer" if s.status in self.rules["llm"]["explain_statuses"] else "enqueue"
        if current == "exception_explainer":
            return "enqueue"
        return END

    def run(self, raw: RawInvoice) -> InvoiceState:
        state = InvoiceState(raw=raw)
        current = "intake"
        while current != END:
            spec = self.nodes[current]
            before_flags = [f.model_copy() for f in state.flags]
            before_status = (state.status, state.primary_reason)
            node_input = spec.input_of(state)
            t0 = time.perf_counter()
            out = spec.fn(state)
            latency = (time.perf_counter() - t0) * 1000
            self._enforce(spec, before_flags, before_status, state)
            nxt = self.next_node(current, state)
            self.audit.log(
                inv_id=raw.inv_id,
                node=current,
                mode=out.mode,
                node_input=node_input,
                rule_triggered=out.rule_triggered,
                output={**out.output, "next": nxt},
                latency_ms=latency,
            )
            state.trace.append(
                TraceEntry(
                    node=current,
                    mode=out.mode,
                    rule_triggered=out.rule_triggered,
                    latency_ms=round(latency, 2),
                    note=out.note,
                )
            )
            current = nxt
        return state

    @staticmethod
    def _enforce(
        spec: NodeSpec, before_flags: list[Flag], before_status: tuple[str | None, str | None], s: InvoiceState
    ) -> None:
        if s.flags[: len(before_flags)] != before_flags:
            raise PolicyViolation(f"{spec.name} ลบหรือแก้ flag เดิม")
        if spec.name != "policy_gate" and (s.status, s.primary_reason) != before_status:
            raise PolicyViolation(f"{spec.name} พยายามเปลี่ยน status (ทำได้เฉพาะ policy_gate)")
        if spec.kind == "LLM" and any(f.source != "LLM" for f in s.flags[len(before_flags) :]):
            raise PolicyViolation(f"{spec.name} เป็น node LLM แต่เพิ่ม flag ที่ไม่ใช่ source=LLM")

    @staticmethod
    def _add_flag(s: InvoiceState, code: str, source: str, detail: str = "") -> None:
        if code not in s.flag_codes():
            s.flags.append(Flag(code=code, source=source, detail=detail))  # type: ignore[arg-type]

    def intake(self, s: InvoiceState) -> NodeOutput:
        s.parsed = parse_raw(s.raw.raw_text)
        # ล้างอักขระซ่อนก่อน กันการแทรก zero-width ระหว่างคำเพื่อหลบ regex
        scan_text, _ = clean_text(s.raw.raw_text)
        hits = [rx.pattern for rx in self.injection_res if rx.search(scan_text)]
        if hits:
            self._add_flag(s, "injection_regex", "DET", f"patterns: {hits}")
        filled = [k for k, v in s.parsed.model_dump().items() if v is not None]
        return NodeOutput(
            rule_triggered=f"injection_regex:{hits[0]}" if hits else "parsed",
            output={"fields_found": filled, "injection_patterns": hits},
            note=f"{len(filled)} ฟิลด์" + (f", injection regex {len(hits)} pattern" if hits else ""),
        )

    def data_prep(self, s: InvoiceState) -> NodeOutput:
        try:
            s.clean = prep_invoice(s.raw, self.vendor_index, self.rules, parsed=s.parsed)
        except DataPrepError as e:
            self._add_flag(s, "parse_error", "DET", str(e))
            return NodeOutput(rule_triggered="parse_error", output={"error": str(e)}, note=str(e))
        save_clean(self.conn, s.clean)
        self.conn.commit()
        s.vendor_match = s.clean.vendor_match
        rules_hit = list(dict.fromkeys(e.rule for e in s.clean.lineage if e.before != e.after))
        vm = s.clean.vendor_match
        return NodeOutput(
            rule_triggered=",".join(rules_hit) or "no_change",
            output={"lineage": [e.model_dump() for e in s.clean.lineage], "issues": s.clean.issues},
            note=f"vendor {vm.method}:{vm.decision} conf={vm.confidence}, แก้ {len(s.clean.lineage)} จุด",
        )

    def sql_match(self, s: InvoiceState) -> NodeOutput:
        assert s.clean is not None
        m = match_invoice(self.conn, s.clean, self.rules)
        s.match_result = m
        for r in m.reasons:
            self._add_flag(s, r, "DET")
        bits = []
        if m.duplicate_of:
            bits.append(f"ซ้ำกับ {m.duplicate_of}")
        if m.po_found:
            bits.append(
                f"PO qty {m.po_qty} @ {m.po_unit_price}, GR {m.gr_nos or '-'} qty {m.gr_qty}, "
                f"ราคาต่าง {m.price_variance_pct}%"
            )
        return NodeOutput(
            rule_triggered=",".join(m.reasons) or "matched",
            output={
                "tool_calls": ["sql:find_duplicates", "sql:purchase_orders", "sql:goods_receipts"],
                "match_result": m.model_dump(mode="json"),
            },
            note="; ".join(bits),
        )

    def note_triage(self, s: InvoiceState) -> NodeOutput:
        note = s.clean.note if s.clean else (s.parsed.note if s.parsed else None)
        if not note:
            return NodeOutput(rule_triggered="no_note", note="ไม่มีหมายเหตุ ไม่เรียก LLM")
        verdict, out = triage_note(self.provider, note, self.rules)
        mode: Mode = out.mode or provider_mode(self.provider)
        payload = {"attempts": out.attempts, "verdict": verdict.model_dump() if verdict else None}
        if verdict is None:
            if self.rules["llm"]["note_triage_fail_closed"]:
                self._add_flag(s, "injection_llm", "LLM", "fail-closed: LLM ล้ม")
            rule = failure_rule(out)
            return NodeOutput(
                rule_triggered=rule,
                output={**payload, "error": out.error},
                mode=mode,
                note=f"{rule} ({out.error}) → regex ชั้น 1 ยังมีผล",
            )
        if verdict.suspicious:
            self._add_flag(s, "injection_llm", "LLM", f"{verdict.category}: {verdict.reason_th}")
            return NodeOutput(
                rule_triggered=f"injection_llm:{verdict.category}", output=payload, mode=mode, note=verdict.reason_th
            )
        return NodeOutput(rule_triggered="note_ok", output=payload, mode=mode, note="หมายเหตุปกติ (ไม่ลด flag เดิม)")

    def policy_gate(self, s: InvoiceState) -> NodeOutput:
        d = decide(s.flag_codes(), self.rules)
        s.status = d.status
        s.gate_reasons = d.reasons
        s.primary_reason = d.rule_triggered.split(":", 1)[1] if ":" in d.rule_triggered else None
        return NodeOutput(rule_triggered=d.rule_triggered, output=d.model_dump(), note=d.status)

    def exception_explainer(self, s: InvoiceState) -> NodeOutput:
        exp, out, facts, checks = explain(self.provider, s, self.rules)
        s.explanation = exp
        mode: Mode = out.mode or provider_mode(self.provider)
        rule = "llm_ok" if out.ok else failure_rule(out)
        return NodeOutput(
            rule_triggered=rule,
            output={
                "facts_sent": facts,
                "attempts": out.attempts,
                "error": out.error,
                "checks": checks,
                "explanation": exp.model_dump(),
            },
            mode=mode,
            note=f"{exp.source} urgency={exp.urgency} action={exp.recommended_action}"
            + (" (rule แทน action ที่ LLM เสนอ)" if checks.get("action_overridden") else "")
            + ("" if out.ok else f" (fallback template: {out.error})"),
        )

    def enqueue(self, s: InvoiceState) -> NodeOutput:
        assert s.status is not None
        if s.explanation is None:
            s.explanation = template_explanation(s, s.status, self.rules)
        self.conn.execute(
            """INSERT OR REPLACE INTO review_queue (inv_id, status, explanation, human_action, human_ts)
               VALUES (?, ?, ?, NULL, NULL)""",
            (s.raw.inv_id, s.status, canonical_json(s.explanation)),
        )
        self.conn.commit()
        return NodeOutput(
            rule_triggered="queued_for_human", output={"status": s.status, "posted_to_ledger": False}, note="รอคนตัดสิน"
        )
