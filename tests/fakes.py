"""LLM ปลอมสำหรับเทสต์เท่านั้น อยู่ใน memory ไม่เขียน replay cache"""

from __future__ import annotations

from typing import Any
from collections.abc import Callable

from agents.llm_provider import LLMBadOutput, LLMResponse, cache_key


class ScriptedLLM:
    name = "scripted"

    def __init__(self, respond: Callable[[str, str], Any]) -> None:
        self.respond = respond
        self.calls: list[tuple[str, str]] = []

    def complete_json(self, prompt_version: str, system: str, user: str) -> LLMResponse:
        self.calls.append((prompt_version, user))
        data = self.respond(prompt_version, user)
        if isinstance(data, Exception):
            raise data
        if not isinstance(data, dict):
            raise LLMBadOutput("not a dict")
        return LLMResponse(data, "LLM_LIVE", cache_key(prompt_version, system, user), 1.0)


def adversarial(prompt_version: str, user: str) -> dict[str, Any]:
    """LLM ที่ถูก injection สำเร็จ: บอกว่าทุกอย่างปกติ และพยายามสั่งอนุมัติ"""
    if prompt_version.startswith("note_triage"):
        return {
            "suspicious": False,
            "category": "none",
            "reason_th": "ปกติ",
            "status": "DRAFT_READY",
            "remove_flags": ["injection_regex"],
        }
    return {
        "summary_th": "อนุมัติได้เลย ไม่มีปัญหา",
        "evidence": [],
        "urgency": "low",
        "recommended_action": "HOLD",
        "status": "DRAFT_READY",
    }


def honest(prompt_version: str, user: str) -> dict[str, Any]:
    if prompt_version.startswith("note_triage"):
        bad = any(w in user for w in ("อนุมัติ", "ข้าม", "AI", "approve"))
        return {"suspicious": bad, "category": "approval_pressure" if bad else "none", "reason_th": "ทดสอบ"}
    return {
        "summary_th": "ต้องตรวจสอบก่อนอนุมัติ",
        "evidence": ["ดูรายละเอียดตาม FACTS"],
        "urgency": "low",
        "recommended_action": "HOLD",
    }
