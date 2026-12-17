"""Policy Gate (DET) — ที่เดียวที่กำหนดสถานะสุดท้าย

รับแค่รายการ flag code; LLM ทำได้แค่เพิ่ม flag ก่อนถึงที่นี่ จึงทำให้สถานะผ่านง่ายขึ้นไม่ได้
"""

from __future__ import annotations

from typing import Any
from collections.abc import Iterable

from pydantic import BaseModel

from pipeline.schemas import Status


class GateDecision(BaseModel):
    status: Status
    rule_triggered: str
    reasons: list[str]


def decide(flag_codes: Iterable[str], rules: dict[str, Any]) -> GateDecision:
    codes = list(dict.fromkeys(flag_codes))
    g = rules["gate"]
    known: set[str] = set()
    for group, status in g["order"]:
        members = set(g["groups"][group])
        known |= members
        hit = [c for c in codes if c in members]
        if hit:
            return GateDecision(status=status, rule_triggered=f"{group}:{hit[0]}", reasons=codes)
    unknown = [c for c in codes if c not in known]
    if unknown:
        return GateDecision(status="NEEDS_REVIEW", rule_triggered=f"unknown_flag:{unknown[0]}", reasons=codes)
    return GateDecision(status="DRAFT_READY", rule_triggered="all_rules_passed", reasons=[])
