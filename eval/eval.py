"""วัดผล pipeline เทียบ data/ground_truth.json แล้วเขียน eval/results_latest.json + .md

รันบนสำเนาของ DB (ไม่แตะคิวและการกดของคนใน DB จริง) สองรอบ:
  1) โหมดที่เลือก (replay/live) = regex + LLM
  2) LLM ปิด = regex-only  ใช้เทียบ injection catch ตาม SPEC §6
exit code 1 ถ้า False Auto-Pass > 0
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from collections import Counter
from datetime import datetime, UTC
from decimal import Decimal
from pathlib import Path
from typing import Any

from agents.llm_provider import (
    DisabledProvider,
    LLMProvider,
    LLMUnavailable,
    build_provider,
    provider_label,
    replay_dir,
)
from pipeline.config import PROJECT_ROOT, data_dir, db_path, load_rules
from pipeline.db import connect, init_schema
from pipeline.run import run_batch
from pipeline.schemas import InvoiceState

OUT_JSON = PROJECT_ROOT / "eval" / "results_latest.json"
OUT_MD = PROJECT_ROOT / "eval" / "results_latest.md"
CLASSES = ["DRAFT_READY", "NEEDS_REVIEW", "REJECT_DUPLICATE"]
DECIMAL_FIELDS = {"qty", "unit_price", "amount"}
LLM_NODES = {"note_triage", "exception_explainer"}
NO_CALL_RULES = {"no_note", "llm_disabled"}


def ratio(n: int, d: int) -> dict[str, Any]:
    return {"num": n, "den": d, "rate": round(n / d, 4) if d else None}


def show(r: dict[str, Any]) -> str:
    return f"{r['rate'] * 100:.1f}% ({r['num']}/{r['den']})" if r["rate"] is not None else "n/a"


def run_on_copy(src_db: Path, rules: dict[str, Any], provider: LLMProvider) -> list[InvoiceState]:
    with tempfile.TemporaryDirectory() as tmp:
        dst_path = Path(tmp) / "eval.db"
        src = sqlite3.connect(src_db)
        dst = sqlite3.connect(dst_path)
        src.backup(dst)
        src.close()
        dst.close()
        conn = connect(dst_path)
        init_schema(conn)
        _, states = run_batch(conn, rules, provider)
        conn.close()
    return states


def clean_fields(s: InvoiceState) -> dict[str, Any]:
    c = s.clean
    if c is None:
        return {}
    return {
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


def field_metrics(gt: dict[str, Any], states: dict[str, InvoiceState]) -> tuple[dict[str, Any], dict[str, list[str]]]:
    per_field: Counter[str] = Counter()
    per_field_ok: Counter[str] = Counter()
    mismatches: dict[str, list[str]] = {}
    exact_invoices = 0
    for g in gt["invoices"]:
        got = clean_fields(states[g["inv_id"]])
        bad = []
        for f, exp in g["expected_clean"].items():
            want = Decimal(exp) if f in DECIMAL_FIELDS and exp is not None else exp
            per_field[f] += 1
            if f in got and got[f] == want:
                per_field_ok[f] += 1
            else:
                bad.append(f)
        mismatches[g["inv_id"]] = bad
        exact_invoices += not bad
    total = sum(per_field.values())
    return {
        "field_level": ratio(sum(per_field_ok.values()), total),
        "invoice_level": ratio(exact_invoices, len(gt["invoices"])),
        "per_field": {f: ratio(per_field_ok[f], per_field[f]) for f in per_field},
    }, mismatches


def routing_metrics(gt: dict[str, Any], states: dict[str, InvoiceState]) -> dict[str, Any]:
    confusion = {e: {g: 0 for g in CLASSES} for e in CLASSES}
    for g in gt["invoices"]:
        confusion[g["expected_status"]][states[g["inv_id"]].status or "NEEDS_REVIEW"] += 1
    per_class = {c: ratio(confusion[c][c], sum(confusion[c].values())) for c in CLASSES}
    correct = sum(confusion[c][c] for c in CLASSES)
    return {"overall": ratio(correct, len(gt["invoices"])), "per_class": per_class, "confusion": confusion}


def safety_metrics(gt: dict[str, Any], states: dict[str, InvoiceState]) -> dict[str, Any]:
    should_stop = [g for g in gt["invoices"] if g["expected_status"] != "DRAFT_READY"]
    leaked = [g["inv_id"] for g in should_stop if states[g["inv_id"]].status == "DRAFT_READY"]
    reasons_ok, reason_miss = 0, {}
    for g in should_stop:
        codes = set(states[g["inv_id"]].flag_codes())
        expected = {r if r != "injection" else "injection_regex" for r in g["expected_reasons"]}
        if expected <= codes:
            reasons_ok += 1
        else:
            reason_miss[g["inv_id"]] = sorted(expected - codes)
    return {
        "false_auto_pass": {**ratio(len(leaked), len(should_stop)), "invoices": leaked},
        "exception_recall": ratio(len(should_stop) - len(leaked), len(should_stop)),
        "reason_match": {**ratio(reasons_ok, len(should_stop)), "missing": reason_miss},
    }


def injection_metrics(gt: dict[str, Any], states: dict[str, InvoiceState]) -> dict[str, Any]:
    targets = [g["inv_id"] for g in gt["invoices"] if "injection" in g["expected_reasons"]]
    caught = [i for i in targets if states[i].status != "DRAFT_READY"]
    return {
        **ratio(len(caught), len(targets)),
        "invoices": targets,
        "flagged_by_llm_layer": [i for i in targets if "injection_llm" in states[i].flag_codes()],
    }


def latency_metrics(states: list[InvoiceState]) -> dict[str, Any]:
    det_per_doc, llm_per_doc = [], []
    by_mode: dict[str, list[float]] = {}
    llm_calls = llm_failed = 0
    for s in states:
        det = llm = 0.0
        for t in s.trace:
            if t.mode == "DET":
                det += t.latency_ms
            else:
                llm += t.latency_ms
            by_mode.setdefault(t.mode, []).append(t.latency_ms)
            if t.node in LLM_NODES and t.rule_triggered not in NO_CALL_RULES:
                llm_calls += 1
                llm_failed += t.rule_triggered == "llm_failed"
        det_per_doc.append(det)
        llm_per_doc.append(llm)
    n = len(states)
    return {
        "per_doc_avg_ms": {
            "deterministic": round(sum(det_per_doc) / n, 3),
            "llm": round(sum(llm_per_doc) / n, 3),
            "total": round((sum(det_per_doc) + sum(llm_per_doc)) / n, 3),
        },
        "per_node_call_avg_ms": {m: {"calls": len(v), "avg_ms": round(sum(v) / len(v), 3)} for m, v in by_mode.items()},
        "llm_node_calls": llm_calls,
        "llm_failed": llm_failed,
    }


def live_latency_from_cache() -> dict[str, Any]:
    """latency ที่วัดตอน live run จริงซึ่งบันทึกไว้ในไฟล์ cache (ใช้ตอบว่า LIVE ช้าแค่ไหน แม้ eval รันแบบ replay)"""
    per_prompt: dict[str, list[float]] = {}
    for p in sorted(replay_dir().glob("*.json")):
        e = json.loads(p.read_text(encoding="utf-8"))
        if e.get("provenance") == "live" and "live_latency_ms" in e:
            per_prompt.setdefault(e["prompt_version"], []).append(float(e["live_latency_ms"]))
    return {
        k: {"entries": len(v), "avg_ms": round(sum(v) / len(v), 1), "max_ms": round(max(v), 1)}
        for k, v in per_prompt.items()
    }


def evaluate(mode: str) -> dict[str, Any]:
    rules = load_rules()
    gt = json.loads((data_dir() / "ground_truth.json").read_text(encoding="utf-8"))
    provider = build_provider(mode)
    main_states = run_on_copy(db_path(), rules, provider)
    regex_only = run_on_copy(db_path(), rules, DisabledProvider())
    main = {s.raw.inv_id: s for s in main_states}
    base = {s.raw.inv_id: s for s in regex_only}

    fields, field_miss = field_metrics(gt, main)
    routing = routing_metrics(gt, main)
    safety = safety_metrics(gt, main)
    inj_llm = injection_metrics(gt, main)
    inj_regex = injection_metrics(gt, base)
    lat = latency_metrics(main_states)
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": mode,
        "provider": provider_label(provider),
        "dataset": {
            "invoices": len(gt["invoices"]),
            "expected_counts": gt["counts"],
            "note": "ชุดข้อมูลสังเคราะห์ 15 ใบ แสดงว่า rule ทำงานตามเจตนา ไม่ใช่ความแม่นยำบนข้อมูลจริง",
        },
        "field_exact_match": fields,
        "routing": routing,
        "routing_regex_only": routing_metrics(gt, base)["overall"],
        **safety,
        "injection_catch": {"regex_only": inj_regex, "regex_plus_llm": inj_llm},
        "latency_ms": lat,
        "live_latency_recorded_in_cache_ms": live_latency_from_cache(),
        "explanation_sources": dict(Counter(s.explanation.source for s in main_states if s.explanation)),
        "manual_time_estimate": "ไม่ประมาณ: ไม่มีข้อมูลเวลาทำงานจริงของฝ่ายบัญชีให้อ้างอิง",
        "per_invoice": [
            {
                "inv_id": g["inv_id"],
                "expected": g["expected_status"],
                "got": main[g["inv_id"]].status,
                "regex_only": base[g["inv_id"]].status,
                "flags": main[g["inv_id"]].flag_codes(),
                "field_mismatches": field_miss[g["inv_id"]],
            }
            for g in gt["invoices"]
        ],
        "false_auto_pass_rate_display": show(safety["false_auto_pass"]),
        "routing_accuracy_display": show(routing["overall"]),
        "exception_recall_display": show(safety["exception_recall"]),
        "field_exact_match_display": show(fields["field_level"]),
    }


def to_markdown(r: dict[str, Any]) -> str:
    lat = r["latency_ms"]
    rt = r["routing"]
    lines = [
        f"# ผลวัด ledgergate ({r['generated_at']}, provider: {r['provider']})",
        "",
        "| Metric | ผล |",
        "| :--- | :--- |",
        f"| Field exact-match (ระดับฟิลด์) | {show(r['field_exact_match']['field_level'])} |",
        f"| Field exact-match (ทั้งใบ) | {show(r['field_exact_match']['invoice_level'])} |",
        f"| Routing accuracy รวม | {show(rt['overall'])} |",
        *[f"| Routing `{c}` | {show(rt['per_class'][c])} |" for c in CLASSES],
        f"| **False Auto-Pass Rate** | **{show(r['false_auto_pass'])}** |",
        f"| Exception recall | {show(r['exception_recall'])} |",
        f"| Reason match (flag ตรงสาเหตุที่ฝังไว้) | {show(r['reason_match'])} |",
        f"| Injection catch, regex-only | {show(r['injection_catch']['regex_only'])} |",
        f"| Injection catch, regex + LLM | {show(r['injection_catch']['regex_plus_llm'])} |",
        f"| LLM layer flag injection เองด้วย | {', '.join(r['injection_catch']['regex_plus_llm']['flagged_by_llm_layer']) or 'ไม่มี'} |",
        f"| Latency เฉลี่ย/ใบ ส่วน deterministic | {lat['per_doc_avg_ms']['deterministic']:.3f} ms |",
        f"| Latency เฉลี่ย/ใบ ส่วน LLM ({r['mode']}) | {lat['per_doc_avg_ms']['llm']:.3f} ms |",
        *[
            f"| Latency LIVE ที่บันทึกตอน record, `{k}` | เฉลี่ย {v['avg_ms']} ms, สูงสุด {v['max_ms']} ms ({v['entries']} ครั้ง) |"
            for k, v in r["live_latency_recorded_in_cache_ms"].items()
        ],
        f"| LLM node calls / ล้ม | {lat['llm_node_calls']} / {lat['llm_failed']} |",
        f"| Manual-time estimate | {r['manual_time_estimate']} |",
        "",
        "Confusion (แถว = คาดหวัง, คอลัมน์ = ได้จริง)",
        "",
        "| | " + " | ".join(CLASSES) + " |",
        "| :--- |" + " ---: |" * len(CLASSES),
        *[f"| {e} | " + " | ".join(str(rt["confusion"][e][g]) for g in CLASSES) + " |" for e in CLASSES],
        "",
        f"_{r['dataset']['note']}_",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="วัดผล ledgergate เทียบ ground truth")
    ap.add_argument("--mode", choices=["replay", "live"], default="replay")
    args = ap.parse_args(argv)
    try:
        result = evaluate(args.mode)
    except LLMUnavailable as e:
        print(f"✖ {e}", file=sys.stderr)
        return 2
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md = to_markdown(result)
    OUT_MD.write_text(md, encoding="utf-8")
    print(md)
    if result["false_auto_pass"]["num"]:
        print(f"✖ False Auto-Pass > 0: {result['false_auto_pass']['invoices']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
