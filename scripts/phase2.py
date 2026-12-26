"""Qualify per-user observations using disposable volumes and the pinned proxy."""

import asyncio
import csv
import shutil
import sqlite3
import tempfile
import time
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path

import httpx
from phase1 import (
    API,
    NEW,
    REPO,
    SERVER,
    connect,
    container,
    docker,
    echo,
    handshake,
    key,
    profiles_for,
    proxy_client,
    sample,
    seed,
    test_network,
)

PHASE1 = (REPO + "49d406e7b4e15e63816b5023c4aee9b07ad77c5aba164046bcfced53262e1ec3",
          REPO + "c171502605159f4c550796650fe35ab8e135702eb1ec5a5300dfca1ce812358d")
DIRECTORY = "/ssm/server/v1/users"
ADMIN = ("admin", "test")


def database_state(path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert tables <= {"alembic_version", "users", "usage_baselines", "admin_sessions", "ambiguous_names"}
        fields = [row[1] for row in db.execute("PRAGMA table_info(users)")]
        assert [field for field in fields if "activity" in field] in ([], ["last_activity"])
        saved_fields = [field for field in fields if field not in ("last_activity", "identity_ref", "log_level")]
        user = db.execute("SELECT * FROM users WHERE name='user0'").fetchone()
        if "log_level" in fields:
            assert user[fields.index("log_level")] is None
        return ({field: value for field, value in zip(fields, user) if field in saved_fields},
                db.execute("SELECT * FROM usage_baselines ORDER BY name").fetchall())


async def wait_until(read, predicate, label, timeout=20):
    deadline = time.monotonic() + timeout
    while True:
        data = await read()
        if predicate(data):
            return data
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {label}")
        await asyncio.sleep(0.2 if timeout <= 20 else 1)


async def directory(admin):
    reply = (await admin.get(DIRECTORY)).raise_for_status().json()
    return {row["username"]: row for row in reply["users"]}


async def verify_users(admin, peer):
    rows = await directory(admin)
    assert set(rows) == {"user0", "user1", "user2", "legacy"}
    assert rows["user0"]["last_fetch"] == "2026-01-01T12:00:00+00:00"
    for name, upload, download in (("user0", 600, 800), ("legacy", 700, 1100)):
        assert (rows[name]["uplinkBytes"], rows[name]["downlinkBytes"]) == (upload, download)
    for name, index in (("user1", 1), ("legacy", 3)):
        (await admin.get("/c", params={"j": name, "k": key(index)})).raise_for_status()
    live = (await admin.get(f"http://{peer}:8888/server/v1/users/user0", auth=None)).raise_for_status().json()
    assert live["uPSK"] == key(0)[:-2] + key(0)[:4]
    assert (live["uplinkBytes"], live["downlinkBytes"]) == (700, 1100)


async def observe_without_viewer(root, peer, admin, db):
    # Directory reads expose the background result without requesting a native subscription.
    rows = await directory(admin)
    fetched = rows["user1"]["last_fetch"]
    assert rows["user1"]["last_activity"] is rows["user2"]["last_activity"] is None
    with proxy_client(root, peer, await profiles_for(admin, 1)):
        await asyncio.sleep(1)
        _, writer = await connect(0, 1)
        writer.close()
        await writer.wait_closed()
    observed = await wait_until(lambda: directory(admin), lambda rows: rows["user1"]["last_activity"],
                                "background Last activity", timeout=75)
    at = observed["user1"]["last_activity"]
    assert fetched <= observed["user1"]["last_fetch"] < at
    assert datetime.fromisoformat(at).tzinfo == UTC
    assert observed["user2"]["last_activity"] is None

    async def saved():
        with closing(sqlite3.connect(db)) as connection:
            return connection.execute("SELECT name, last_activity FROM users WHERE last_activity IS NOT NULL").fetchall()

    await wait_until(saved, lambda rows: rows == [("user1", at)], "batched Last activity", timeout=75)
    csv_reply = (await admin.get("/ssm/export")).raise_for_status()
    assert "last_activity" not in (csv.DictReader(csv_reply.text.splitlines()).fieldnames or [])
    assert at not in csv_reply.text
    assert not (await status(admin))["user_connections"]["disconnect_tokens"]
    print("verified background observation, one stored timestamp, private CSV and gated control")
    return at


def save_backup(root, db):
    backup = root / "backup"
    shutil.copytree(root / "volume", backup / "volume")
    with closing(sqlite3.connect(db)) as conn, closing(sqlite3.connect(backup / "users.db")) as copy:
        conn.backup(copy)
    assert database_state(backup / "users.db") == database_state(db)


def restore_backup(root, db):
    backup = root / "backup"
    shutil.rmtree(root / "volume")
    shutil.copytree(backup / "volume", root / "volume")
    shutil.rmtree(root / "data")
    (root / "data").mkdir()
    shutil.copy2(backup / "users.db", db)


def seed_upgrade(root, gateway, api_image, revision):
    seed(root, 3, gateway, api_image=api_image)
    db = root / "data/users.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE users SET last_fetch='2026-01-01T12:00:00+00:00' WHERE name='user0'")
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)
    return db


async def upgrade(root, gateway, order):
    db = seed_upgrade(root, gateway, PHASE1[API], "0006")
    original = database_state(db)
    save_backup(root, db)

    with ExitStack() as stack:
        slots = [stack.enter_context(ExitStack()) for _ in PHASE1]
        peers = [slots[i].enter_context(container(image, root, gateway, i == SERVER, check_runtime=i == SERVER))[0]
                 for i, image in enumerate(PHASE1)]

        def replace(index, image):
            slots[index].close()
            peers[index], _ = slots[index].enter_context(container(
                image, root, gateway, index == SERVER, activity=None, check_runtime=index == SERVER,
            ))

        def admin_client():
            return httpx.AsyncClient(base_url=f"http://{peers[API]}:8000", auth=ADMIN, trust_env=False)

        async with admin_client() as admin:
            await verify_users(admin, peers[SERVER])

        for index in order:
            replace(index, NEW[index])
            async with admin_client() as admin:
                await verify_users(admin, peers[SERVER])
                if index == API and order[0] == API:
                    mixed = await wait_until(
                        lambda: status(admin),
                        lambda snapshot: (snapshot["availability"] == "Live"
                                          and snapshot["user_connections"]["availability"] == "Misconfigured"),
                        "instance status with the Phase 1 proxy",
                    )
                    assert mixed["user_connections"]["counts"] == mixed["user_connections"]["rates"] == {}
            assert database_state(db) == original

        async with admin_client() as admin:
            await wait_until(lambda: status(admin), lambda snapshot: counted(snapshot, 0),
                             "per-user activity after both upgrades", timeout=75)

        if order[0] == SERVER:
            # Restart only FastAPI for a clean background baseline with no dashboard polls.
            replace(API, NEW[API])
            async with admin_client() as admin:
                at = await observe_without_viewer(root, peers[SERVER], admin, db)
            replace(API, NEW[API])
            async with admin_client() as admin:
                assert (await directory(admin))["user1"]["last_activity"] == at

        slots[API].close()
        docker("run", "--rm", "-v", f"{root}/data:/data", NEW[API], "alembic", "downgrade", "0006")
        assert database_state(db) == original
        with closing(sqlite3.connect(db)) as conn:
            assert "last_activity" not in {row[1] for row in conn.execute("PRAGMA table_info(users)")}

        replace(API, PHASE1[API])
        replace(SERVER, PHASE1[SERVER])
        async with admin_client() as admin:
            await verify_users(admin, peers[SERVER])
    assert database_state(db) == original

    restore_backup(root, db)
    with (container(PHASE1[SERVER], root, gateway, True, check_runtime=True) as (server, _),
          container(PHASE1[API], root, gateway, False) as (api, _)):
        async with httpx.AsyncClient(base_url=f"http://{api}:8000", auth=ADMIN, trust_env=False) as admin:
            await verify_users(admin, server)
    assert database_state(db) == original
    print("verified", "server-first" if order[0] == SERVER else "API-first", "upgrade, downgrade and backup restore")


async def status(admin):
    response = (await admin.get("/ssm/status")).raise_for_status()
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def counted(snapshot, total):
    users = snapshot["user_connections"]
    return (snapshot["availability"] == users["availability"] == "Live"
            and users["complete"] and snapshot["open_connections"] == total
            and sum(count or 0 for count in users["counts"].values()) == total)


async def overload(admin, groups, flows, online, tabs, server):
    _, writer = await connect(0, online)
    try:
        def no_user_detail(snapshot):
            users = snapshot["user_connections"]
            return (snapshot["availability"] == "Live" and snapshot["open_connections"] == len(flows) + 1
                    and users["availability"] in ("Unavailable", "Connecting") and not users["complete"]
                    and users["counts"] == users["rates"] == users["disconnect_tokens"] == {})

        await wait_until(lambda: status(admin), no_user_detail, "load shedding")
        await sample("overload", groups, admin, flows, online, tabs, 10, check=no_user_detail)
        user = {"j": "user1", "k": key(1)}
        row = (await directory(admin))["user1"]
        assert row["uplinkBytes"] + row["downlinkBytes"] > 20_000
        assert row["identity"] == "Matched" and not row["disabled"] and not row["expired"]
        assert (await admin.get("/c", params=user)).status_code == 400
        (await admin.post("/ssm/reset-usage", data={"username": "user1"})).raise_for_status()
        for action, expected in (("disable", 404), ("enable", 200)):
            (await admin.post(f"/ssm/{action}", data={"username": "user60"})).raise_for_status()
            assert (await admin.get(f"http://{server}:8888/server/v1/users/user60", auth=None)).status_code == expected
        (await admin.get("/c", params=user)).raise_for_status()
    finally:
        writer.close()
        await writer.wait_closed()
    start = time.monotonic()
    await wait_until(lambda: status(admin), lambda snapshot: counted(snapshot, len(flows)), "overload recovery", timeout=40)
    print(f"complete user snapshot recovered in {time.monotonic() - start:.2f} seconds")
    await sample("recovery", groups, admin, flows, online, tabs, 18,
                 check=lambda snapshot: counted(snapshot, len(flows)))


async def measure(root, gateway, *, enabled, stress, control=False, intervention=None, api_image=PHASE1[API]):
    count, online, total, tabs = (200, 50, 2000, 5) if stress else (50, 15, 500, 1)
    seed(root, count, gateway, api_image=api_image)
    print(f"activity={'on' if enabled else 'off'} users={count} online={online} flows={total} tabs={tabs}")
    with (container(NEW[SERVER], root, gateway, True, control=control) as (server, server_group),
          container(NEW[API], root, gateway, False, activity=None if enabled else False, control=control,
                    quota=20_000 if stress else 30_000_000_000)
          as (api, api_group)):
        async with httpx.AsyncClient(base_url=f"http://{api}:8000", auth=ADMIN, trust_env=False, timeout=20) as admin:
            groups = [server_group, api_group]
            with proxy_client(root, server, await profiles_for(admin, online)):
                flows: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
                try:
                    await asyncio.sleep(1)
                    if not stress:
                        await sample("idle", groups, admin, flows, online, 0, 70)
                    for base in range(0, total, 25):
                        flows.extend(await asyncio.gather(*(connect(i, online) for i in range(base, base + 25))))
                    if not stress:
                        await sample("churn", groups, admin, flows, online, 0)
                    overview = await admin.get(DIRECTORY, headers={"Accept": "text/html"})
                    assert ("Filter users" in overview.raise_for_status().text) == enabled
                    await sample("stress" if stress else "active", groups, admin, flows, online, tabs)
                    if enabled:
                        await wait_until(lambda: status(admin), lambda snapshot: counted(snapshot, total), "per-user counts")
                    else:
                        assert (await status(admin))["user_connections"]["availability"] == "Disabled"
                    if intervention:
                        await intervention(groups, admin, flows, online, tabs, control)
                    if stress:
                        await overload(admin, groups, flows, online, tabs, server)
                    else:
                        await sample("reconnect", groups, admin, flows, online, tabs)
                finally:
                    for _, writer in flows:
                        writer.close()


async def qualify(root, gateway):
    async with await asyncio.start_server(echo, gateway, 18080, backlog=512):
        for order in ((SERVER, API), (API, SERVER)):
            await upgrade(Path(tempfile.mkdtemp(dir=root)), gateway, order)
        for enabled, stress in ((False, False), (True, False), (True, True)):
            await measure(Path(tempfile.mkdtemp(dir=root)), gateway, enabled=enabled, stress=stress)


if __name__ == "__main__":
    with test_network() as gateway, tempfile.TemporaryDirectory() as workspace:
        root = Path(workspace)
        with handshake(root, gateway):
            asyncio.run(qualify(root, gateway))
