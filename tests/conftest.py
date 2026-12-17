from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from data_gen.generate_data import generate
from pipeline.config import load_rules
from pipeline.data_prep import VendorIndex, load_vendor_index
from pipeline.db import connect


@pytest.fixture(scope="session")
def rules() -> dict[str, Any]:
    return load_rules()


@pytest.fixture()
def generated(tmp_path: Path) -> tuple[sqlite3.Connection, dict[str, Any], Path]:
    db_file = tmp_path / "test.db"
    gt = generate(db_file, tmp_path)
    conn = connect(db_file)
    yield conn, gt, tmp_path
    conn.close()


@pytest.fixture()
def vendor_index(generated: tuple[sqlite3.Connection, dict[str, Any], Path]) -> VendorIndex:
    return load_vendor_index(generated[0])
