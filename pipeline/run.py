"""CLI: รัน pipeline ทุกใบตามลำดับเวลารับเอกสาร

python -m pipeline.run --mode replay
python -m pipeline.run --mode live --record-cache
python -m pipeline.run --mode replay --show D09 D10 D15
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from typing import Any

from agents.graph import InvoiceGraph
from agents.llm_provider import LLMUnavailable, build_provider, provider_label
from pipeline.config import load_rules
from agents.llm_provider import LLMProvider
from pipeline.data_prep import load_raw, load_vendor_index, prep_invoice, save_clean
from pipeline.db import connect, init_schema
from pipeline.schemas import InvoiceState

MODE_TAG = {"DET": "DET       ", "LLM_LIVE": "LLM·LIVE  ", "LLM_REPLAY": "LLM·REPLAY"}


def print_trace(s: InvoiceState) -> None:
    c, m = s.clean, s.match_result
    print(f"\n{'═' * 78}\n {s.raw.inv_id}  →  {s.status}")
    print("─" * 78)
    if c is not None:
        print(f" vendor   : {c.vendor_name_raw!r}")
        print(
            f"            → {c.vendor_match.vendor_id} ({c.vendor_match.method}/{c.vendor_match.decision}, "
            f"conf {c.vendor_match.confidence})"
        )
        print(f" inv_no   : {c.inv_no_norm}   date {c.inv_date}   PO {c.po_no}")
        print(f" billed   : {c.qty} {c.unit} × {c.unit_price} = {c.amount}")
    if m is not None and m.po_found:
        print(
            f" PO/GR    : PO qty {m.po_qty} @ {m.po_unit_price} | GR {', '.join(m.gr_nos) or '—'} qty {m.gr_qty}"
            f" | price var {m.price_variance_pct}%"
        )
    for e in c.lineage if c else []:
        if e.field in ("inv_no", "vendor") or "be_to_ce" in e.rule:
            print(f" lineage  : [{e.rule}] {e.field}: {e.before!r} → {e.after!r}")
    print(f" flags    : {[f'{f.code}({f.source})' for f in s.flags] or '—'}")
    print(" trace:")
    for i, t in enumerate(s.trace, 1):
        print(f"   {i}. [{MODE_TAG[t.mode]}] {t.node:<20} {t.latency_ms:>8.2f} ms  rule={t.rule_triggered}")
        if t.note:
            print(f"      {'':<12}{t.note}")
    if s.explanation:
        e = s.explanation
        print(f" explanation [{e.source}] urgency={e.urgency} action={e.recommended_action}")
        print(f"   {e.summary_th}")
        for ev in e.evidence[1:] if e.source == "TEMPLATE" else e.evidence:
            print(f"   • {ev}")


def run_batch(conn: sqlite3.Connection, rules: dict[str, Any], provider: LLMProvider) -> tuple[str, list[InvoiceState]]:
    # ตารางผลลัพธ์เป็นของที่สร้างใหม่ได้ทุกรอบ; audit log เก็บต่อท้ายไม่ลบ
    conn.execute("DELETE FROM review_queue")
    conn.execute("DELETE FROM invoices_clean")
    conn.commit()
    graph = InvoiceGraph(conn, rules, provider)
    return graph.run_id, [graph.run(raw) for raw in load_raw(conn)]


def run_single(
    conn: sqlite3.Connection, rules: dict[str, Any], provider: LLMProvider, inv_id: str
) -> tuple[str, InvoiceState]:
    """รันใบเดียว; ใบที่มาก่อนหน้าต้องมีใน invoices_clean ไม่งั้นตรวจซ้ำไม่เจอ จึง prep (DET) ให้ก่อน"""
    raws = load_raw(conn)
    target = next(r for r in raws if r.inv_id == inv_id)
    have = {r[0] for r in conn.execute("SELECT inv_id FROM invoices_clean")}
    idx = load_vendor_index(conn)
    for r in raws:
        if r.received_at < target.received_at and r.inv_id not in have:
            try:
                save_clean(conn, prep_invoice(r, idx, rules))
            except ValueError:
                continue
    conn.commit()
    graph = InvoiceGraph(conn, rules, provider)
    return graph.run_id, graph.run(target)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ledgergate pipeline")
    ap.add_argument("--mode", choices=["live", "replay"], default="replay")
    ap.add_argument("--record-cache", action="store_true", help="บันทึก replay cache จาก live run จริง")
    ap.add_argument("--show", nargs="*", default=[], help="inv_id ที่จะพิมพ์ trace เต็ม")
    args = ap.parse_args(argv)

    rules: dict[str, Any] = load_rules()
    conn = connect()
    init_schema(conn)
    try:
        provider = build_provider(args.mode, args.record_cache)
    except (LLMUnavailable, ValueError) as e:
        print(f"✖ {e}", file=sys.stderr)
        return 2

    run_id, states = run_batch(conn, rules, provider)

    print(f"\nrun_id={run_id}   LLM mode: {provider_label(provider)}")
    print(f"{'inv':<5}{'status':<18}{'gate rule':<34}{'explanation'}")
    for s in states:
        gate = next(t for t in s.trace if t.node == "policy_gate")
        src = s.explanation.source if s.explanation else "-"
        print(f"{s.raw.inv_id:<5}{s.status:<18}{gate.rule_triggered or '':<34}{src}")
    counts: dict[str, int] = {}
    for s in states:
        assert s.status is not None
        counts[s.status] = counts.get(s.status, 0) + 1
    print(f"counts: {dict(sorted(counts.items()))}")
    llm_failed = conn.execute(
        "SELECT COUNT(*) FROM agent_audit_logs WHERE run_id = ? AND rule_triggered = 'llm_failed'", (run_id,)
    ).fetchone()[0]
    if llm_failed:
        print(f"⚠️  LLM node ล้ม {llm_failed} ครั้งในรอบนี้ → ใช้ template จาก rule แทน (ดู agent_audit_logs)")

    for s in states:
        if s.raw.inv_id in set(args.show):
            print_trace(s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
