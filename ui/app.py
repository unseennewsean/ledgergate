"""ledgergate UI — หน้าเดียว: แถบสถานะ + Run Workflow / Human Review Queue / Metrics & Audit

ตัวเลขทุกตัวบนหน้านี้ query จาก SQLite หรืออ่านจาก eval/results_latest.json
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

import pandas as pd
import streamlit as st

from agents.llm_provider import LiveWithReplayFallback, LLMProvider, build_provider
from pipeline.config import PROJECT_ROOT, load_rules
from pipeline.data_prep import parse_raw
from pipeline.db import connect, init_schema
from pipeline.review import record_human_action
from pipeline.run import run_batch, run_single
from pipeline.schemas import InvoiceState

EVAL_PATH = PROJECT_ROOT / "eval" / "results_latest.json"
NODE_KIND = {
    "intake": "Deterministic",
    "data_prep": "Deterministic",
    "sql_match": "Deterministic",
    "note_triage": "LLM",
    "policy_gate": "Deterministic",
    "exception_explainer": "LLM",
    "enqueue": "Deterministic",
}
MODE_LABEL = {"DET": "DET", "LLM_LIVE": "LLM LIVE", "LLM_REPLAY": "LLM REPLAY"}
STATUS_TEXT = {
    "DRAFT_READY": "DRAFT_READY — ผ่านทุก rule รอคนอนุมัติ",
    "NEEDS_REVIEW": "NEEDS_REVIEW — ต้องให้คนตรวจ",
    "REJECT_DUPLICATE": "REJECT_DUPLICATE — ใบซ้ำ",
}
RAW_FIELDS = [
    ("inv_no", "เลขที่"),
    ("date", "วันที่"),
    ("vendor", "ผู้ขาย"),
    ("po", "PO"),
    ("item", "รายการ"),
    ("qty", "จำนวน"),
    ("unit_price", "ราคาต่อหน่วย"),
    ("subtotal", "จำนวนเงิน"),
    ("total", "ยอดรวม"),
    ("note", "หมายเหตุ"),
]
LINEAGE_FIELD = {
    "inv_no": "inv_no",
    "date": "inv_date",
    "vendor": "vendor",
    "po": "po_no",
    "item": "item",
    "qty": "qty",
    "unit_price": "unit_price",
    "total": "amount",
    "subtotal": "amount",
}


def db() -> sqlite3.Connection:
    conn = connect()
    init_schema(conn)
    return conn


def q(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> pd.DataFrame:
    return pd.read_sql_query(sql, conn, params=params)


def show_hidden(s: str | None) -> str:
    """ทำให้อักขระที่มองไม่เห็นปรากฏบนจอ เพื่อให้เห็นว่า Data Prep ลบอะไรไป"""
    if s is None:
        return ""
    out = s.replace("​", "[ZWSP]").replace("‌", "[ZWNJ]").replace("‍", "[ZWJ]").replace("﻿", "[BOM]").replace(" ", "[NBSP]")
    while "  " in out:
        out = out.replace("  ", " ␣")
    return out


def provider_for(mode: str) -> tuple[LLMProvider, str, str | None]:
    model = os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct")
    if mode == "replay":
        return build_provider("replay"), "REPLAY CACHE", None
    p = build_provider("live")
    if isinstance(p, LiveWithReplayFallback) and p.degraded:
        return p, "REPLAY CACHE (live ใช้ไม่ได้)", p.degraded_reason
    return p, f"LIVE LLM: {model}", None


def explanation_of(raw_json: str | None) -> dict[str, Any]:
    return json.loads(raw_json) if raw_json else {}


def rerun(conn: sqlite3.Connection) -> None:
    # st.rerun() โยน exception ออกจากสคริปต์ทันที จึงต้องปิด connection ก่อน
    conn.close()
    st.rerun()


def pct(n: int, d: int) -> str:
    return f"{n / d * 100:.1f}%" if d else "—"


st.set_page_config(page_title="ledgergate", layout="wide")
st.markdown(
    "<style>.block-container{padding-top:1.2rem} div[data-testid='stMetricValue']{font-size:1.4rem}</style>",
    unsafe_allow_html=True,
)
rules = load_rules()
conn = db()

st.title("ledgergate")
st.caption("ตรวจใบแจ้งหนี้เทียบ PO/GR — Deterministic first, LLM second, คนอนุมัติเสมอ (ไม่มีการโพสต์บัญชี)")

mode_choice = st.radio(
    "โหมด LLM",
    ["replay", "live"],
    horizontal=True,
    key="mode",
    help="live = เรียก Ollama จริง, replay = อ่าน cache ที่บันทึกจาก live run",
)
provider, mode_label, degraded_reason = provider_for(mode_choice)
n_docs = conn.execute("SELECT COUNT(*) FROM incoming_invoices").fetchone()[0]
n_queue = conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0]
last_run = conn.execute(
    "SELECT run_id FROM agent_audit_logs WHERE run_id IS NOT NULL ORDER BY id DESC LIMIT 1"
).fetchone()

with st.container(border=True, key="status_bar"):
    st.markdown(
        f"**โหมดรันจริง:** `{mode_label}` · **เอกสารทั้งหมด:** {n_docs} · **อยู่ในคิว:** {n_queue}  \n"
        f"**rules.yaml:** price tolerance ±{rules['matching']['price_tolerance_pct']}% · "
        f"qty tolerance เทียบ GR {rules['matching']['qty_tolerance']} · "
        f"vendor accept/review {rules['vendor']['accept_score']}/{rules['vendor']['review_min_score']} · "
        f"dup edit distance ≤ {rules['duplicate']['max_inv_no_edit_distance']} · "
        f"LLM retry ≤ {rules['llm']['max_attempts']}"
    )
    st.caption(f"last run_id: {last_run[0] if last_run else '—'}")
if degraded_reason:
    st.warning(f"เรียก live ไม่ได้ ({degraded_reason}) จึงใช้ replay cache แทน")

tab_run, tab_queue, tab_metrics = st.tabs(["Run Workflow", "Human Review Queue", "Metrics & Audit"])

with tab_run:
    inv_ids = [r[0] for r in conn.execute("SELECT inv_id FROM incoming_invoices ORDER BY received_at, inv_id")]
    c1, c2, c3 = st.columns([2, 1, 1])
    selected = c1.selectbox("เลือกเคส", inv_ids, key="run_inv") if inv_ids else None
    run_one = c2.button("Run เคสนี้", width="stretch", disabled=not inv_ids, key="btn_run_one")
    run_all = c3.button("Run Batch ทั้งชุด", width="stretch", disabled=not inv_ids, key="btn_run_all")
    st.caption("Run Batch ล้างคิวเดิม (รวมการกดของคน) แล้วรันใหม่ทุกใบตามลำดับเวลารับเอกสาร; audit log ไม่ถูกลบ")

    states: dict[str, InvoiceState] = st.session_state.setdefault("states", {})
    if run_one and selected:
        with st.spinner(f"กำลังรัน {selected} ({mode_label})"):
            _, s = run_single(conn, rules, provider, selected)
        states[selected] = s
        rerun(conn)
    if run_all:
        with st.spinner(f"กำลังรันทั้งชุด ({mode_label})"):
            _, all_states = run_batch(conn, rules, provider)
        states.clear()
        states.update({s.raw.inv_id: s for s in all_states})
        rerun(conn)

    state = states.get(selected) if selected else None
    if state is None:
        st.info("ยังไม่มีผลของเคสนี้ในหน้าจอนี้ กด Run เคสนี้ หรือ Run Batch")
    else:
        c = state.clean
        m = state.match_result
        st.subheader(f"{state.raw.inv_id} → {STATUS_TEXT[state.status or 'NEEDS_REVIEW']}")

        with st.container():
            st.markdown("**Before vs After Data Prep** (ค่าดิบแสดงอักขระที่มองไม่เห็นเป็น [ZWSP] / [NBSP] / ␣)")
            parsed = state.parsed or parse_raw(state.raw.raw_text)
            lineage_by_field: dict[str, list[str]] = {}
            for e in c.lineage if c else []:
                lineage_by_field.setdefault(e.field, []).append(e.rule)
            clean_vals: dict[str, str] = {}
            if c:
                clean_vals = {
                    "inv_no": c.inv_no_norm,
                    "date": c.inv_date.isoformat(),
                    "vendor": f"{c.vendor_name_clean} → {c.vendor_match.vendor_id or 'ไม่ระบุ'} "
                    f"({c.vendor_match.method}/{c.vendor_match.decision}, conf {c.vendor_match.confidence})",
                    "po": c.po_no or "(ไม่มี)",
                    "item": c.item,
                    "qty": f"{c.qty} {c.unit}",
                    "unit_price": str(c.unit_price),
                    "total": str(c.amount),
                    "subtotal": str(c.amount),
                    "note": c.note or "",
                }
            rows = []
            for key, label in RAW_FIELDS:
                raw_v = getattr(parsed, key)
                if raw_v is None:
                    continue
                tags = lineage_by_field.get(LINEAGE_FIELD.get(key, key), [])
                if key == "vendor":
                    tags = tags + lineage_by_field.get("vendor_id", [])
                rows.append(
                    {
                        "ฟิลด์": label,
                        "ค่าดิบ": show_hidden(raw_v),
                        "ค่าหลัง clean": clean_vals.get(key, ""),
                        "tag การแก้": ", ".join(dict.fromkeys(tags)),
                    }
                )
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            if c and c.issues:
                st.caption(f"issues จาก data prep: {', '.join(c.issues)}")

        left, right = st.columns([3, 2])
        with left:
            st.markdown("**ผลตัดสินใจ + เหตุผล**")
            gate = next((t for t in state.trace if t.node == "policy_gate"), None)
            st.write(f"สถานะ: `{state.status}` · rule ที่ทำให้หยุด: `{gate.rule_triggered if gate else '-'}`")
            st.write("flags: " + (", ".join(f"`{f.code}` ({f.source})" for f in state.flags) or "ไม่มี"))
            if m is not None and m.duplicate_of:
                st.write(f"ซ้ำกับ `{m.duplicate_of}`")
            e = state.explanation
            if e:
                st.markdown(f"เหตุผล (`{e.source}` · urgency `{e.urgency}` · action ที่แนะนำ `{e.recommended_action}`)")
                st.write(e.summary_th)
                for ev in e.evidence:
                    st.markdown(f"- {ev}")
        with right:
            st.markdown("**เทียบใบแจ้งหนี้ / PO / GR** (SQL + Decimal)")
            if m is not None and m.po_found:
                cmp = pd.DataFrame(
                    [
                        {
                            "รายการ": "จำนวน",
                            "ใบแจ้งหนี้": f"{m.billed_qty} {c.unit if c else ''}",
                            "PO": f"{m.po_qty} {m.po_unit}",
                            "GR": f"{m.gr_qty} ({', '.join(m.gr_nos) or 'ไม่มี GR'})",
                        },
                        {
                            "รายการ": "ราคาต่อหน่วย",
                            "ใบแจ้งหนี้": str(m.billed_unit_price),
                            "PO": str(m.po_unit_price),
                            "GR": f"ส่วนต่าง {m.price_variance_pct}%",
                        },
                        {
                            "รายการ": "ยอดรวม",
                            "ใบแจ้งหนี้": str(m.billed_amount),
                            "PO": "",
                            "GR": f"ตามของที่รับ {m.amount_for_received_qty}"
                            if m.amount_for_received_qty is not None
                            else "",
                        },
                    ]
                )
                st.dataframe(cmp, hide_index=True, width="stretch")
            else:
                st.write("ไม่พบ PO ที่อ้างอิง จึงเทียบไม่ได้" if m is not None else "ยังไม่ถึงขั้นเทียบ PO/GR")

        st.markdown("**Agent Step Trace**")
        trace_df = pd.DataFrame(
            [
                {
                    "#": i,
                    "node": t.node,
                    "ประเภท": NODE_KIND.get(t.node, "?"),
                    "โหมดที่รันจริง": MODE_LABEL[t.mode],
                    "rule_triggered": t.rule_triggered,
                    "latency (ms)": t.latency_ms,
                    "หมายเหตุ": t.note,
                }
                for i, t in enumerate(state.trace, 1)
            ]
        )
        st.dataframe(trace_df, hide_index=True, width="stretch")
        with st.expander("ข้อความดิบของเอกสาร (untrusted)"):
            st.code(show_hidden(state.raw.raw_text), language=None)

with tab_queue:
    queue = q(
        conn,
        """
        SELECT r.inv_id, r.status, c.inv_no_norm AS inv_no, c.vendor_id, c.po_no, c.amount,
               r.explanation, r.human_action, r.human_ts
        FROM review_queue r LEFT JOIN invoices_clean c ON c.inv_id = r.inv_id
        ORDER BY CASE r.status WHEN 'NEEDS_REVIEW' THEN 0 WHEN 'REJECT_DUPLICATE' THEN 1 ELSE 2 END, r.inv_id""",
    )
    if queue.empty:
        st.info("คิวว่าง กด Run Batch ในแท็บ Run Workflow ก่อน")
    else:
        status_filter = st.multiselect(
            "กรองสถานะ",
            ["NEEDS_REVIEW", "REJECT_DUPLICATE", "DRAFT_READY"],
            default=["NEEDS_REVIEW", "REJECT_DUPLICATE", "DRAFT_READY"],
            key="qfilter",
        )
        view = queue[queue["status"].isin(status_filter)].copy()
        exps = view["explanation"].map(explanation_of)
        view["urgency"] = exps.map(lambda x: x.get("urgency", ""))
        view["action ที่แนะนำ"] = exps.map(lambda x: x.get("recommended_action", ""))
        view["คนตัดสิน"] = view["human_action"].fillna("— รอ —")
        st.dataframe(
            view[
                [
                    "inv_id",
                    "status",
                    "inv_no",
                    "vendor_id",
                    "po_no",
                    "amount",
                    "urgency",
                    "action ที่แนะนำ",
                    "คนตัดสิน",
                    "human_ts",
                ]
            ],
            hide_index=True,
            width="stretch",
        )
        st.caption("ทุกสถานะรวม DRAFT_READY ต้องผ่านคน การกดปุ่มแค่บันทึกการตัดสินใจ ไม่มีการโพสต์ลงบัญชี")

        options = view["inv_id"].tolist()
        if options:
            pick = st.selectbox("เลือกใบที่จะตัดสิน", options, key="q_inv")
            row = queue[queue["inv_id"] == pick].iloc[0]
            ex = explanation_of(row["explanation"])
            st.write(f"`{pick}` · `{row['status']}` · {ex.get('summary_th', '')}")
            for ev in ex.get("evidence", []):
                st.markdown(f"- {ev}")
            comment = st.text_input("ความเห็นผู้ตรวจ (ไม่บังคับ)", key="q_comment")
            b1, b2, b3 = st.columns(3)
            action = None
            if b1.button("Approve", width="stretch", key="btn_approve"):
                action = "APPROVE"
            if b2.button("Hold", width="stretch", key="btn_hold"):
                action = "HOLD"
            if b3.button("Return", width="stretch", key="btn_return"):
                action = "RETURN"
            if action:
                record_human_action(conn, pick, action, comment)
                st.session_state["last_action"] = f"บันทึก {action} สำหรับ {pick} แล้ว (เขียนลง agent_audit_logs)"
                rerun(conn)
            if st.session_state.get("last_action"):
                st.success(st.session_state["last_action"])
            st.markdown("**audit log ของใบนี้ (ล่าสุดก่อน)**")
            st.dataframe(
                q(
                    conn,
                    """SELECT id, ts, node, mode, rule_triggered, ROUND(latency_ms, 2) AS latency_ms
                                    FROM agent_audit_logs WHERE inv_id = ? ORDER BY id DESC LIMIT 12""",
                    (pick,),
                ),
                hide_index=True,
                width="stretch",
            )

with tab_metrics:
    counts = dict(conn.execute("SELECT status, COUNT(*) FROM review_queue GROUP BY status").fetchall())
    total = sum(counts.values())
    decided = conn.execute("SELECT COUNT(*) FROM review_queue WHERE human_action IS NOT NULL").fetchone()[0]
    st.markdown("**ผลการคัดแยกในคิวปัจจุบัน** (จาก review_queue)")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Auto-draft % (DRAFT_READY)", pct(counts.get("DRAFT_READY", 0), total))
    m2.metric(
        "Flagged % (REVIEW + REJECT)", pct(counts.get("NEEDS_REVIEW", 0) + counts.get("REJECT_DUPLICATE", 0), total)
    )
    m3.metric("ใบในคิว", total)
    m4.metric("คนตัดสินแล้ว", f"{decided} / {total}")

    st.markdown("**ผลเทียบ ground truth** (จาก eval/results_latest.json)")
    if EVAL_PATH.exists():
        ev = json.loads(EVAL_PATH.read_text(encoding="utf-8"))
        st.caption(f"eval run: {ev.get('generated_at', '?')} · mode: {ev.get('mode', '?')}")
        e1, e2, e3, e4 = st.columns(4)
        e1.metric("False Auto-Pass", ev.get("false_auto_pass_rate_display", "—"))
        e2.metric("Routing accuracy", ev.get("routing_accuracy_display", "—"))
        e3.metric("Exception recall", ev.get("exception_recall_display", "—"))
        e4.metric("Field exact-match", ev.get("field_exact_match_display", "—"))
        with st.expander("ผล eval ทั้งหมด (JSON)"):
            st.json(ev)
    else:
        st.info(
            "ยังไม่มี eval/results_latest.json — ต้องรัน `python -m eval.eval` (เฟส D) "
            "จึงจะแสดง False Auto-Pass / routing accuracy ได้ หน้านี้ไม่คำนวณหรือใส่ตัวเลขแทน"
        )

    runs = [
        r[0]
        for r in conn.execute(
            "SELECT run_id FROM agent_audit_logs WHERE run_id IS NOT NULL GROUP BY run_id ORDER BY MAX(id) DESC"
        )
    ]
    st.markdown("**Latency** (จาก agent_audit_logs)")
    if runs:
        run_pick = st.selectbox("run_id", runs, key="m_run")
        lat_mode = q(
            conn,
            """SELECT mode, COUNT(*) AS calls, ROUND(AVG(latency_ms), 2) AS avg_ms,
                                     ROUND(MAX(latency_ms), 2) AS max_ms
                              FROM agent_audit_logs WHERE run_id = ? GROUP BY mode ORDER BY mode""",
            (run_pick,),
        )
        lat_node = q(
            conn,
            """SELECT node, mode, COUNT(*) AS calls, ROUND(AVG(latency_ms), 2) AS avg_ms
                              FROM agent_audit_logs WHERE run_id = ? GROUP BY node, mode ORDER BY avg_ms DESC""",
            (run_pick,),
        )
        fails = conn.execute(
            "SELECT COUNT(*) FROM agent_audit_logs WHERE run_id = ? AND rule_triggered = 'llm_failed'", (run_pick,)
        ).fetchone()[0]
        l1, l2 = st.columns(2)
        l1.dataframe(lat_mode, hide_index=True, width="stretch")
        l2.dataframe(lat_node, hide_index=True, width="stretch")
        st.caption(f"LLM node ที่ล้มแล้วใช้ template แทนในรันนี้: {fails}")
    else:
        st.info("ยังไม่มี run ใน audit log")

    st.markdown("**Audit log ย้อนหลัง**")
    f1, f2, f3 = st.columns(3)
    f_inv = f1.text_input("inv_id", key="a_inv")
    f_node = f2.selectbox(
        "node",
        ["(ทั้งหมด)"] + [r[0] for r in conn.execute("SELECT DISTINCT node FROM agent_audit_logs ORDER BY node")],
        key="a_node",
    )
    f_mode = f3.selectbox("mode", ["(ทั้งหมด)", "DET", "LLM_LIVE", "LLM_REPLAY"], key="a_mode")
    where, params = ["1=1"], []
    if f_inv.strip():
        where.append("inv_id = ?")
        params.append(f_inv.strip().upper())
    if f_node != "(ทั้งหมด)":
        where.append("node = ?")
        params.append(f_node)
    if f_mode != "(ทั้งหมด)":
        where.append("mode = ?")
        params.append(f_mode)
    total_logs = conn.execute("SELECT COUNT(*) FROM agent_audit_logs").fetchone()[0]
    st.caption(f"ทั้งหมด {total_logs} แถว · แสดง 200 แถวล่าสุดตามตัวกรอง")
    st.dataframe(
        q(
            conn,
            f"""SELECT id, ts, run_id, inv_id, node, mode, rule_triggered,
                                    ROUND(latency_ms, 2) AS latency_ms, substr(input_hash, 1, 12) AS input_hash
                             FROM agent_audit_logs WHERE {" AND ".join(where)} ORDER BY id DESC LIMIT 200""",
            tuple(params),
        ),
        hide_index=True,
        width="stretch",
    )

conn.close()
