from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env")


def _resolve(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else PROJECT_ROOT / p


def db_path() -> Path:
    return _resolve(os.getenv("LEDGERGATE_DB_PATH", "data/ledgergate.db"))


def rules_path() -> Path:
    return _resolve(os.getenv("LEDGERGATE_RULES_PATH", "configs/rules.yaml"))


def data_dir() -> Path:
    return db_path().parent


@lru_cache(maxsize=4)
def _load_rules(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_rules(path: Path | None = None) -> dict[str, Any]:
    return _load_rules(str(path or rules_path()))
