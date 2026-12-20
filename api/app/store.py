"""User store (ADR 0006): the only reader and writer of User records. One transaction per write.
Records go in and out as plain dicts with every field present (None / False when not set)."""

import os
from typing import Any, Dict, List, Optional

from sqlmodel import Field, Session, SQLModel, create_engine, select
from sqlalchemy import JSON, delete as sql_delete

APP_DB_PATH = os.getenv("APP_INTERNAL_DB_PATH", "/data/users.db")
DB_URL = f"sqlite:///{APP_DB_PATH}"


class User(SQLModel, table=True):
    __tablename__ = "users"

    name: str = Field(primary_key=True)
    password: str = Field(unique=True)  # the PSK `k`; SS-2022 identifies a user by key
    admin: bool = False
    # ISO 8601 instant as given, zone kept; a SQLite DateTime would drop the zone.
    expires_at: Optional[str] = None
    disabled: bool = False
    ts_auth_key: Optional[str] = None  # Mesh key
    ts_advertise_routes: Optional[str] = None  # comma-separated network prefixes
    ts_advertise_exit_node: bool = False
    ts_accept_routes: bool = False
    ts_exit_node: Optional[str] = None
    ts_via: list[str] = Field(default_factory=list, sa_type=JSON)  # ordered Site ID,real IPv4,alias IPv4 tuples
    warp_key: Optional[str] = None
    warp_ipv6: Optional[str] = None
    last_fetch: Optional[str] = None  # ISO UTC instant of the last Profile config delivered by /c


class UsageBaseline(SQLModel, table=True):
    __tablename__ = "usage_baselines"

    name: str = Field(primary_key=True)  # live ssm-api users can exist before User import
    uplink: int
    downlink: int
    cached_uplink: int
    cached_downlink: int
    checkpoint: Optional[str] = None
    boot_offset: int


# check_same_thread: async routes use it on the event loop, sync routes (/c) from the threadpool.
engine = create_engine(DB_URL, connect_args={"check_same_thread": False})


def _session() -> Session:
    return Session(engine, expire_on_commit=False)


def get(name: str) -> Optional[Dict[str, Any]]:
    with _session() as s:
        u = s.get(User, name)
        return u.model_dump() if u else None


def records() -> List[Dict[str, Any]]:
    with _session() as s:
        return [u.model_dump() for u in s.exec(select(User).order_by(User.name))]


def usage_baseline(name: str) -> Optional[UsageBaseline]:
    with _session() as s:
        return s.get(UsageBaseline, name)


def usage_baselines() -> Dict[str, UsageBaseline]:
    with _session() as s:
        return {b.name: b for b in s.exec(select(UsageBaseline))}


def save_usage_baselines(baselines: list[UsageBaseline]) -> None:
    with _session() as s:
        for baseline in baselines:
            s.merge(baseline)
        s.commit()


def _delete_baseline(session: Session, name: str) -> None:
    session.execute(sql_delete(UsageBaseline).where(UsageBaseline.name == name))


def forget_usage_baseline(name: str) -> None:
    with _session() as s:
        _delete_baseline(s, name)
        s.commit()


def add(**fields: Any) -> None:
    with _session() as s:
        s.add(User(**fields))
        s.commit()


def add_many(rows: List[Dict[str, Any]]) -> None:
    """All rows or none: one transaction."""
    with _session() as s:
        s.add_all(User(**r) for r in rows)
        s.commit()


def update(name: str, **fields: Any) -> Optional[Dict[str, Any]]:
    """Set `fields` on the User record; None when there is no such record."""
    with _session() as s:
        u = s.get(User, name)
        if u is None:
            return None
        for k, v in fields.items():
            setattr(u, k, v)
        s.add(u)
        s.commit()
        return u.model_dump()


def delete(name: str) -> None:
    with _session() as s:
        _delete_baseline(s, name)
        u = s.get(User, name)
        if u is not None:
            s.delete(u)
        s.commit()


class AdminSession(SQLModel, table=True):
    __tablename__ = "admin_sessions"

    digest: str = Field(primary_key=True)
    expires: int


def start_session(digest: str, now: int, expires: int) -> None:
    with _session() as s:
        s.execute(sql_delete(AdminSession).where(AdminSession.expires <= now))
        s.add(AdminSession(digest=digest, expires=expires))
        s.commit()


def session_valid(digest: str, now: int) -> bool:
    with _session() as s:
        session = s.get(AdminSession, digest)
        return session is not None and session.expires > now


def end_session(digest: str) -> None:
    with _session() as s:
        s.execute(sql_delete(AdminSession).where(AdminSession.digest == digest))
        s.commit()
