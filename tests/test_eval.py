from __future__ import annotations

import json
from pathlib import Path

import pytest

from data_gen.generate_data import generate
from eval import eval as ev
from pipeline.gate import GateDecision


@pytest.fixture()
def eval_env(tmp_path: Path, monkeypatch) -> Path:
    generate(tmp_path / "e.db", tmp_path)
    monkeypatch.setenv("LEDGERGATE_DB_PATH", str(tmp_path / "e.db"))
    monkeypatch.setenv("REPLAY_CACHE_DIR", str(tmp_path / "no_cache"))
    monkeypatch.setattr(ev, "OUT_JSON", tmp_path / "r.json")
    monkeypatch.setattr(ev, "OUT_MD", tmp_path / "r.md")
    return tmp_path


def test_eval_writes_results_and_passes(eval_env: Path) -> None:
    assert ev.main(["--mode", "replay"]) == 0
    r = json.loads((eval_env / "r.json").read_text())
    assert r["false_auto_pass"]["num"] == 0 and r["false_auto_pass"]["den"] == 9
    assert r["routing"]["overall"]["rate"] == 1.0
    assert r["injection_catch"]["regex_only"]["rate"] == 1.0
    assert r["false_auto_pass_rate_display"] == "0.0% (0/9)"
    assert "False Auto-Pass" in (eval_env / "r.md").read_text()


def test_eval_fails_loudly_when_gate_leaks(eval_env: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "agents.graph.decide",
        lambda codes, rules: GateDecision(status="DRAFT_READY", rule_triggered="broken", reasons=[]),
    )
    assert ev.main(["--mode", "replay"]) == 1
    r = json.loads((eval_env / "r.json").read_text())
    assert r["false_auto_pass"]["num"] == 9
    assert r["injection_catch"]["regex_only"]["rate"] == 0.0


def test_eval_does_not_touch_real_queue(eval_env: Path) -> None:
    import sqlite3

    ev.main(["--mode", "replay"])
    conn = sqlite3.connect(eval_env / "e.db")
    assert conn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM agent_audit_logs").fetchone()[0] == 0
    conn.close()
