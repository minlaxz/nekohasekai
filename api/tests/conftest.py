import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import identity, lifecycle, ssm_api, store  # noqa: E402

NOW = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def frozen(monkeypatch):
    """Lifecycle time stands still at NOW."""
    monkeypatch.setattr(lifecycle, "now", lambda: NOW)
    return NOW


class InMemorySsm:
    """ssm-api for tests. Seed `users` and `stats_rows`; set `down` to make every call fail."""

    def __init__(self):
        self.users = {}  # username -> {"username", "uPSK"}, as ssm-api lists them
        self.stats_rows = []
        self.down = False

    def _check(self):
        if self.down:
            raise ssm_api.SsmUnavailable("ssm-api is down")

    async def list_users(self):
        self._check()
        return list(self.users.values())

    async def get_user(self, username):
        self._check()
        return self.users.get(username)

    async def add_user(self, username, upsk):
        self._check()
        self.users[username] = {"username": username, "uPSK": upsk}

    async def remove_user(self, username):
        self._check()
        self.users.pop(username, None)

    async def stats(self):
        self._check()
        return [dict(row) for row in self.stats_rows]


@pytest.fixture(autouse=True)
def fake_ssm(monkeypatch):
    """Every test talks to an in-memory ssm-api, never the network."""
    monkeypatch.setattr(identity, "_transient", {})
    monkeypatch.setattr(identity, "_pending", {})
    monkeypatch.setattr(identity, "_gap_boot", None)
    monkeypatch.setattr(identity, "_counter_generations", {})
    monkeypatch.setattr(identity, "counter_revision", 0)
    fake = InMemorySsm()
    monkeypatch.setattr(ssm_api, "client", fake)
    return fake


@pytest.fixture
def user_store(monkeypatch, tmp_path):
    """An empty user store on a temporary SQLite file, schema built by the Alembic migrations."""
    from alembic import command
    from alembic.config import Config
    from sqlmodel import create_engine

    url = f"sqlite:///{tmp_path / 'users.db'}"
    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    monkeypatch.setattr(store, "engine", create_engine(url))
    return store


@pytest.fixture
def restricted_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_INTERNAL_SING_BOX_SECRET_FILE", str(tmp_path / "sing-box-api.secret"))
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "ssm-boots").write_text("a" * 64 + "\n")
    (cache / "ssm-control-boot").write_text("65\n")
