import sqlite3
from pathlib import Path

import pytest

from sqlagent.data.build_db import SCHEMA_PATH
from sqlagent.db import ReadOnlyDatabase
from sqlagent.guard import SQLGuard
from sqlagent.semantic import Catalog

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def mini_db_path(tmp_path_factory) -> Path:
    """실제 스키마 + 소형 함정 데이터로 만든 테스트 DB."""
    path = tmp_path_factory.mktemp("db") / "mini.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.executescript((FIXTURES / "mini_data.sql").read_text(encoding="utf-8"))
    conn.commit()
    conn.close()
    return path


@pytest.fixture(scope="session")
def catalog() -> Catalog:
    return Catalog.load()


@pytest.fixture(scope="session")
def guard(mini_db_path, catalog) -> SQLGuard:
    return SQLGuard(ReadOnlyDatabase(mini_db_path).column_types(), catalog)
