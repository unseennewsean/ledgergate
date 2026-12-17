from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, UTC
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel

Mode = Literal["DET", "LLM_LIVE", "LLM_REPLAY"]


def _default(o: Any) -> Any:
    if isinstance(o, BaseModel):
        return o.model_dump(mode="json")
    if isinstance(o, Decimal):
        return str(o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    raise TypeError(f"not JSON serializable: {type(o)}")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, default=_default, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_of(obj: Any) -> str:
    data = obj if isinstance(obj, str) else canonical_json(obj)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class AuditLogger:
    def __init__(self, conn: sqlite3.Connection, run_id: str | None = None) -> None:
        self.conn = conn
        self.run_id = run_id

    def log(
        self,
        *,
        inv_id: str | None,
        node: str,
        mode: Mode,
        node_input: Any,
        rule_triggered: str | None,
        output: Any,
        latency_ms: float,
    ) -> str:
        input_hash = sha256_of(node_input)
        self.conn.execute(
            """INSERT INTO agent_audit_logs
               (run_id, inv_id, node, mode, input_hash, rule_triggered, output_json, latency_ms, ts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                self.run_id,
                inv_id,
                node,
                mode,
                input_hash,
                rule_triggered,
                canonical_json(output),
                round(latency_ms, 3),
                datetime.now(UTC).isoformat(timespec="milliseconds"),
            ),
        )
        self.conn.commit()
        return input_hash
