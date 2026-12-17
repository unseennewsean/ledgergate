"""LLM adapter: live (Ollama) / replay (cache จาก live run จริง)

- cache key = sha256(prompt_version + system + user) ตาม SPEC §8
- ไฟล์ cache เขียนได้จาก OllamaProvider(record=True) เท่านั้น ไม่มีฟังก์ชันอื่นเขียน cache
- live ล้ม → เตือน แล้วสลับไป replay; replay ไม่มี key → โยน ReplayMiss ให้ node ใช้ template
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Literal, Protocol
from collections.abc import Callable

import requests

from pipeline.audit import sha256_of
from pipeline.config import PROJECT_ROOT

LLMMode = Literal["LLM_LIVE", "LLM_REPLAY"]


class LLMError(RuntimeError):
    pass


class LLMUnavailable(LLMError):
    pass


class ReplayMiss(LLMError):
    pass


class LLMBadOutput(LLMError):
    pass


class LLMDisabled(LLMError):
    pass


class LLMResponse:
    def __init__(self, data: dict[str, Any], mode: LLMMode, cache_key: str, latency_ms: float) -> None:
        self.data = data
        self.mode = mode
        self.cache_key = cache_key
        self.latency_ms = latency_ms


class LLMProvider(Protocol):
    name: str

    def complete_json(self, prompt_version: str, system: str, user: str) -> LLMResponse: ...


def cache_key(prompt_version: str, system: str, user: str) -> str:
    return sha256_of(f"{prompt_version}\n{system}\n{user}")


def warn(msg: str) -> None:
    print(f"⚠️  {msg}", file=sys.stderr)


class OllamaProvider:
    name = "ollama"

    def __init__(self, host: str, model: str, timeout_s: float, record_dir: Path | None = None) -> None:
        self.host = host.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.record_dir = record_dir

    def health(self) -> tuple[bool, str]:
        try:
            r = requests.get(f"{self.host}/api/tags", timeout=3)
            r.raise_for_status()
            names = {m.get("name") for m in r.json().get("models", [])}
            if self.model not in names:
                return False, f"Ollama ทำงานอยู่แต่ไม่มีโมเดล {self.model} (ลอง `ollama pull {self.model}`)"
            return True, "ok"
        except requests.RequestException as e:
            return False, f"ต่อ Ollama ที่ {self.host} ไม่ได้: {type(e).__name__}"

    def complete_json(self, prompt_version: str, system: str, user: str) -> LLMResponse:
        key = cache_key(prompt_version, system, user)
        t0 = time.perf_counter()
        try:
            r = requests.post(
                f"{self.host}/api/chat",
                json={
                    "model": self.model,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    "format": "json",
                    "stream": False,
                    "options": {"temperature": 0, "seed": 0},
                },
                timeout=self.timeout_s,
            )
            r.raise_for_status()
        except requests.RequestException as e:
            raise LLMUnavailable(f"ollama: {type(e).__name__}: {e}") from e
        latency = (time.perf_counter() - t0) * 1000
        content = r.json().get("message", {}).get("content", "")
        try:
            data = json.loads(content)
        except json.JSONDecodeError as e:
            raise LLMBadOutput(f"ollama ตอบไม่ใช่ JSON: {content[:200]!r}") from e
        if not isinstance(data, dict):
            raise LLMBadOutput("ollama ตอบ JSON ที่ไม่ใช่ object")
        if self.record_dir is not None:
            self._record(key, prompt_version, system, user, content, data, latency)
        return LLMResponse(data, "LLM_LIVE", key, latency)

    def _record(
        self, key: str, prompt_version: str, system: str, user: str, content: str, data: dict[str, Any], latency: float
    ) -> None:
        assert self.record_dir is not None
        self.record_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "key": key,
            "provenance": "live",
            "provider": self.name,
            "model": self.model,
            "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "prompt_version": prompt_version,
            "request_sha256": {"system": sha256_of(system), "user": sha256_of(user)},
            "live_latency_ms": round(latency, 1),
            "response_raw": content,
            "response": data,
        }
        (self.record_dir / f"{key}.json").write_text(
            json.dumps(entry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


class ReplayProvider:
    name = "replay"

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir

    def complete_json(self, prompt_version: str, system: str, user: str) -> LLMResponse:
        key = cache_key(prompt_version, system, user)
        t0 = time.perf_counter()
        path = self.cache_dir / f"{key}.json"
        if not path.exists():
            raise ReplayMiss(f"ไม่มี replay cache สำหรับ key {key[:12]}…")
        entry = json.loads(path.read_text(encoding="utf-8"))
        if entry.get("provenance") != "live" or entry.get("key") != key:
            raise ReplayMiss(f"cache {key[:12]}… ไม่ได้มาจาก live run")
        return LLMResponse(entry["response"], "LLM_REPLAY", key, (time.perf_counter() - t0) * 1000)


class DisabledProvider:
    """ปิด LLM ทั้งหมด ใช้วัดผลโหมด regex-only"""

    name = "disabled"

    def complete_json(self, prompt_version: str, system: str, user: str) -> LLMResponse:
        raise LLMDisabled("LLM ถูกปิด")


class LiveWithReplayFallback:
    """เรียก live ก่อน ถ้าล้มครั้งแรกให้เตือนแล้วใช้ replay ตลอดรันที่เหลือ (ไม่รอ timeout ซ้ำทุกใบ)"""

    name = "ollama+replay"

    def __init__(self, live: OllamaProvider, replay: ReplayProvider) -> None:
        self.live = live
        self.replay = replay
        self.degraded = False
        self.degraded_reason = ""

    def degrade(self, reason: str) -> None:
        if not self.degraded:
            warn(f"LIVE ใช้ไม่ได้ ({reason}) → สลับเป็น REPLAY")
        self.degraded = True
        self.degraded_reason = reason

    def complete_json(self, prompt_version: str, system: str, user: str) -> LLMResponse:
        if not self.degraded:
            try:
                return self.live.complete_json(prompt_version, system, user)
            except LLMUnavailable as e:
                self.degrade(str(e))
        return self.replay.complete_json(prompt_version, system, user)


def replay_dir() -> Path:
    p = Path(os.getenv("REPLAY_CACHE_DIR", "data/replay_cache"))
    return p if p.is_absolute() else PROJECT_ROOT / p


def _ollama(record: bool) -> OllamaProvider:
    return OllamaProvider(
        host=os.getenv("OLLAMA_HOST", "http://localhost:11434"),
        model=os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct"),
        timeout_s=float(os.getenv("OLLAMA_TIMEOUT_S", "60")),
        record_dir=replay_dir() if record else None,
    )


# เพิ่ม provider ใหม่ได้ที่นี่โดยไม่ต้องแตะ node
PROVIDERS: dict[str, Callable[[bool], OllamaProvider]] = {"ollama": _ollama}


def build_provider(mode: str, record_cache: bool = False) -> LLMProvider:
    if mode == "replay":
        if record_cache:
            raise ValueError("--record-cache ใช้ได้กับ --mode live เท่านั้น")
        return ReplayProvider(replay_dir())
    if mode != "live":
        raise ValueError(f"mode ต้องเป็น live หรือ replay ไม่ใช่ {mode!r}")
    name = os.getenv("LLM_PROVIDER", "ollama")
    if name not in PROVIDERS:
        raise ValueError(f"ไม่รู้จัก LLM_PROVIDER={name!r} (มี: {', '.join(PROVIDERS)})")
    live = PROVIDERS[name](record_cache)
    ok, reason = live.health()
    if record_cache:
        if not ok:
            raise LLMUnavailable(f"--record-cache ต้องใช้ live ที่ทำงานจริง: {reason}")
        return live
    wrapped = LiveWithReplayFallback(live, ReplayProvider(replay_dir()))
    if not ok:
        wrapped.degrade(reason)
    return wrapped


def provider_label(p: LLMProvider) -> str:
    if isinstance(p, LiveWithReplayFallback):
        return "REPLAY (live ล้ม)" if p.degraded else "LIVE"
    if isinstance(p, ReplayProvider):
        return "REPLAY"
    if isinstance(p, OllamaProvider):
        return "LIVE (recording)" if p.record_dir else "LIVE"
    if isinstance(p, DisabledProvider):
        return "LLM OFF (regex-only)"
    return p.name


class CallOutcome:
    def __init__(self) -> None:
        self.value: Any = None
        self.mode: LLMMode | None = None
        self.attempts: list[dict[str, Any]] = []
        self.latency_ms: float = 0.0
        self.error: str | None = None

    @property
    def ok(self) -> bool:
        return self.value is not None


def call_validated(
    provider: LLMProvider,
    prompt_version: str,
    system: str,
    user: str,
    validate: Callable[[dict[str, Any]], Any],
    max_attempts: int,
) -> CallOutcome:
    """เรียก LLM ไม่เกิน max_attempts ครั้ง ผ่าน validate ได้จึงนับว่าสำเร็จ ไม่ raise ออกไป"""
    out = CallOutcome()
    for attempt in range(1, max_attempts + 1):
        rec: dict[str, Any] = {
            "attempt": attempt,
            "provider": provider.name,
            "cache_key": cache_key(prompt_version, system, user),
        }
        t0 = time.perf_counter()
        try:
            resp = provider.complete_json(prompt_version, system, user)
            out.mode = resp.mode
            out.value = validate(resp.data)
            rec.update(ok=True, mode=resp.mode)
            out.latency_ms += (time.perf_counter() - t0) * 1000
            out.attempts.append(rec)
            out.error = None
            return out
        except LLMDisabled as e:
            out.error = f"llm_disabled: {e}"
            rec.update(ok=False, error=out.error)
            out.attempts.append(rec)
            return out
        except ReplayMiss as e:
            out.mode = "LLM_REPLAY"
            out.error = f"replay_miss: {e}"
            rec.update(ok=False, error=out.error)
            out.latency_ms += (time.perf_counter() - t0) * 1000
            out.attempts.append(rec)
            return out
        except Exception as e:  # noqa: BLE001 — LLM ล้มแบบไหนก็ต้องไม่ทำให้ pipeline crash
            out.error = f"{type(e).__name__}: {e}"[:300]
            rec.update(ok=False, error=out.error)
            out.latency_ms += (time.perf_counter() - t0) * 1000
            out.attempts.append(rec)
    return out
