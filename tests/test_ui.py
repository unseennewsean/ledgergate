"""คลิกทุกปุ่มใน UI แบบ headless แล้วตรวจว่าไม่มี exception และผลลง DB จริง"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from data_gen.generate_data import generate
from pipeline.config import PROJECT_ROOT

APP = str(PROJECT_ROOT / "ui" / "app.py")


@pytest.fixture()
def app_db(tmp_path: Path, monkeypatch) -> Path:
    db_file = tmp_path / "ui.db"
    generate(db_file, tmp_path)
    monkeypatch.setenv("LEDGERGATE_DB_PATH", str(db_file))
    return db_file


def _no_errors(at: AppTest) -> None:
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]


def test_ui_full_click_through(app_db: Path) -> None:
    at = AppTest.from_file(APP, default_timeout=60).run()
    _no_errors(at)
    bar = " ".join(m.value for m in at.markdown)
    assert "`REPLAY CACHE`" in bar and "**เอกสารทั้งหมด:** 15" in bar and "±1.0%" in bar

    at.button(key="btn_run_all").click().run()
    _no_errors(at)
    at.selectbox(key="run_inv").select("D10").run()
    _no_errors(at)
    assert any("NEEDS_REVIEW" in h.value for h in at.subheader)
    assert len(at.dataframe) >= 3

    at.selectbox(key="run_inv").select("D09").run()
    at.button(key="btn_run_one").click().run()
    _no_errors(at)
    assert any("REJECT_DUPLICATE" in h.value for h in at.subheader)

    for inv, btn, action in [
        ("D10", "btn_hold", "HOLD"),
        ("D01", "btn_approve", "APPROVE"),
        ("D08", "btn_return", "RETURN"),
    ]:
        at.selectbox(key="q_inv").select(inv).run()
        at.text_input(key="q_comment").input("ทดสอบ").run()
        at.button(key=btn).click().run()
        _no_errors(at)
        conn = sqlite3.connect(app_db)
        assert conn.execute("SELECT human_action FROM review_queue WHERE inv_id=?", (inv,)).fetchone()[0] == action
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM agent_audit_logs WHERE node='human_review' AND inv_id=?", (inv,)
            ).fetchone()[0]
            == 1
        )
        conn.close()

    at.multiselect(key="qfilter").set_value(["NEEDS_REVIEW"]).run()
    _no_errors(at)
    at.text_input(key="a_inv").input("D15").run()
    at.selectbox(key="a_node").select("policy_gate").run()
    at.selectbox(key="a_mode").select("DET").run()
    _no_errors(at)
    assert any(m.label == "คนตัดสินแล้ว" and m.value == "3 / 15" for m in at.metric)


def test_ui_live_mode_does_not_crash_when_ollama_down(app_db: Path, monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.radio(key="mode").set_value("live").run()
    _no_errors(at)
    assert any("REPLAY CACHE (live" in m.value for m in at.markdown)
    assert at.warning
    at.button(key="btn_run_all").click().run()
    _no_errors(at)
