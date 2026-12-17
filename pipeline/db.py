from __future__ import annotations

import sqlite3
from pathlib import Path

from pipeline.config import db_path

# เงินและจำนวนเก็บเป็น TEXT ของ Decimal เพื่อไม่ให้ SQLite แปลงเป็น float
SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vendor_master (
    vendor_id TEXT PRIMARY KEY,
    name_th TEXT NOT NULL,
    name_en TEXT NOT NULL,
    tax_id TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vendor_aliases (
    alias TEXT PRIMARY KEY,
    vendor_id TEXT NOT NULL REFERENCES vendor_master(vendor_id)
);
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_no TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    vendor_id TEXT NOT NULL REFERENCES vendor_master(vendor_id),
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    item TEXT NOT NULL,
    unit TEXT NOT NULL,
    qty TEXT NOT NULL,
    unit_price TEXT NOT NULL,
    PRIMARY KEY (po_no, line_no)
);
CREATE TABLE IF NOT EXISTS goods_receipts (
    gr_no TEXT PRIMARY KEY,
    po_no TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    qty_received TEXT NOT NULL,
    received_date TEXT NOT NULL,
    FOREIGN KEY (po_no, line_no) REFERENCES purchase_orders(po_no, line_no)
);
CREATE TABLE IF NOT EXISTS boq_budget (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    boq_code TEXT NOT NULL,
    item TEXT NOT NULL,
    unit TEXT NOT NULL,
    budget_qty TEXT NOT NULL,
    budget_amount TEXT NOT NULL,
    PRIMARY KEY (project_id, boq_code)
);
CREATE TABLE IF NOT EXISTS incoming_invoices (
    inv_id TEXT PRIMARY KEY,
    raw_text TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices_clean (
    inv_id TEXT PRIMARY KEY REFERENCES incoming_invoices(inv_id),
    vendor_name_raw TEXT,
    vendor_id TEXT,
    vendor_conf REAL NOT NULL,
    vendor_decision TEXT NOT NULL,
    inv_no_norm TEXT NOT NULL,
    inv_date TEXT NOT NULL,
    po_no TEXT,
    item TEXT NOT NULL,
    qty TEXT NOT NULL,
    unit TEXT NOT NULL,
    unit_price TEXT NOT NULL,
    amount TEXT NOT NULL,
    note TEXT,
    issues_json TEXT NOT NULL,
    lineage_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    inv_id TEXT,
    node TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('DET', 'LLM_LIVE', 'LLM_REPLAY')),
    input_hash TEXT NOT NULL,
    rule_triggered TEXT,
    output_json TEXT,
    latency_ms REAL NOT NULL,
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_queue (
    inv_id TEXT PRIMARY KEY REFERENCES incoming_invoices(inv_id),
    status TEXT NOT NULL CHECK (status IN ('DRAFT_READY', 'NEEDS_REVIEW', 'REJECT_DUPLICATE')),
    explanation TEXT,
    human_action TEXT CHECK (human_action IN ('APPROVE', 'HOLD', 'RETURN')),
    human_ts TEXT
);
CREATE INDEX IF NOT EXISTS idx_clean_dup ON invoices_clean(vendor_id, amount, inv_date);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_audit_logs)")}
    if "run_id" not in cols:
        conn.execute("ALTER TABLE agent_audit_logs ADD COLUMN run_id TEXT")
    conn.commit()
