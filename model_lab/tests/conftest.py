"""Unit tests use in-memory fixtures. Real services are exercised by scripts/e2e_*.sh."""

import sys
from importlib.util import find_spec
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def isolate_databases(monkeypatch):
    def reject_connection(*args, **kwargs):
        pytest.fail("Unit tests must replace MySQL and Redis access with an isolated fixture")

    # Patch the connection boundary so an already imported repository cannot bypass the guard.
    if find_spec("pymysql") is not None:
        import pymysql
        monkeypatch.setattr(pymysql.connections.Connection, "connect", reject_connection)
    if find_spec("redis") is not None:
        import redis
        monkeypatch.setattr(redis.connection.Connection, "_connect", reject_connection)
