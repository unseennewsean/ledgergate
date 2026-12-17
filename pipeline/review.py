"""บันทึกการตัดสินใจของคนใน Review Queue

ไม่มีการโพสต์บัญชีหรือส่งต่อ ERP ใด ๆ แค่บันทึกว่าใครกดอะไรเมื่อไร
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, UTC
from typing import Literal

from pipeline.audit import AuditLogger

HumanAction = Literal["APPROVE", "HOLD", "RETURN"]


def record_human_action(conn: sqlite3.Connection, inv_id: str, action: HumanAction, comment: str = "") -> None:
    t0 = time.perf_counter()
    row = conn.execute("SELECT status FROM review_queue WHERE inv_id = ?", (inv_id,)).fetchone()
    if row is None:
        raise KeyError(f"ไม่พบ {inv_id} ใน review_queue")
    ts = datetime.now(UTC).isoformat(timespec="seconds")
    conn.execute("UPDATE review_queue SET human_action = ?, human_ts = ? WHERE inv_id = ?", (action, ts, inv_id))
    conn.commit()
    AuditLogger(conn).log(
        inv_id=inv_id,
        node="human_review",
        mode="DET",
        node_input={"inv_id": inv_id, "action": action, "comment": comment},
        rule_triggered=f"human:{action}",
        output={"status_at_review": row["status"], "action": action, "comment": comment, "posted_to_ledger": False},
        latency_ms=(time.perf_counter() - t0) * 1000,
    )
