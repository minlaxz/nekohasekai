"""Qualify connection control on a disposable Linux Docker host. See docs/phase3.md."""

import asyncio
import sqlite3
import sys
import tempfile
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from phase1 import (
    API,
    NEW,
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
from phase2 import (
    ADMIN,
    counted,
    database_state,
    directory,
    measure,
    restore_backup,
    save_backup,
    status,
    verify_users,
    wait_until,
)

# Phase 2 release, 5e5192d. Both releases use schema 0008.
PHASE2 = Path(__file__).with_name("phase2-images.txt").read_text().splitlines()


async def intervention(groups, admin, flows, online, tabs, control):
    """Replace the last user's flows once while all other users exchange data."""
    name = f"user{online}"
    ref = (await directory(admin))[name]["identity_ref"]
    indices = range(online - 1, len(flows), online)

    async def replace():
        snapshot = await status(admin)
        users = snapshot["user_connections"]
        assert counted(snapshot, len(flows)) and users["counts"][ref] == len(indices)
        if control:
            report = (await admin.post("/ssm/disconnect", json={
                "username": name, "identity_ref": ref, "token": users["disconnect_tokens"][ref],
            })).raise_for_status().json()
            assert report == {"result": "gone", "targets": len(indices), "remaining": 0, "new": 0}, report
            for i in indices:
                try:
                    assert not await asyncio.wait_for(flows[i][0].read(1), 3)
                except ConnectionResetError:
                    pass
        else:
            assert not users["disconnect_tokens"]
        for i in indices:
            flows[i][1].close()
        for i, flow in zip(indices, await asyncio.gather(*(connect(i, online) for i in indices))):
            flows[i] = flow
        after = (await status(admin))["user_connections"]["observed_at"]
        await wait_until(lambda: status(admin),
                         lambda s: counted(s, len(flows)) and s["user_connections"]["observed_at"] != after
                         and s["user_connections"]["counts"].get(ref) == len(indices), "authorized reconnect")
        print("verified", len(indices), "target sockets replaced with", len(flows) - len(indices), "others open")

    await asyncio.gather(sample("control", groups, admin, flows, online - 1, tabs), replace())


async def expire_without_viewer(root, server, admin):
    # Start on a fresh API worker. No /ssm/status request before the scheduled sweep.
    with proxy_client(root, server, await profiles_for(admin, 2)):
        await asyncio.sleep(1)
        reader, writer = await connect(0, 2)
        other, survivor = await connect(1, 2)
        try:
            expiry = datetime.now(UTC) + timedelta(seconds=2)
            (await admin.post("/ssm/expiry", data={"username": "user1", "expires_at": expiry.isoformat()})).raise_for_status()
            await asyncio.sleep(3)
            for path, code in (("/c", 400), ("/help", 404)):
                assert (await admin.get(path, params={"j": "user1", "k": key(1)})).status_code == code
            # SSM still accepts the established socket until enforcement.
            writer.write(b"before sweep")
            assert await asyncio.wait_for(reader.readexactly(12), 3) == b"before sweep"
            async with asyncio.timeout(75):
                while True:
                    try:
                        writer.write(b"x")
                        data = await reader.read(1)
                    except ConnectionError:
                        break
                    if not data:
                        break
                    assert data == b"x"
                    await asyncio.sleep(0.25)
            assert (await admin.get(f"http://{server}:8888/server/v1/users/user1", auth=None)).status_code == 404
            survivor.write(b"still open")
            assert await asyncio.wait_for(other.readexactly(10), 3) == b"still open"
            (await admin.post("/ssm/renew", data={"username": "user1", "months": 1})).raise_for_status()
            print("verified scheduled expiry without a viewer and isolation of the other transfer")
        finally:
            writer.close()
            survivor.close()


async def upgrade(root, gateway, order):
    seed(root, 3, gateway, api_image=PHASE2[API])
    db = root / "data/users.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE users SET last_fetch='2026-01-01T12:00:00+00:00' WHERE name='user0'")
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0008",)
    # Back up a gracefully stopped, initialized deployment, including the native credential.
    secret = root / "volume/sing-box-api.secret"
    with (container(PHASE2[SERVER], root, gateway, True, check_runtime=True) as (server, _),
          container(PHASE2[API], root, gateway, False, activity=None) as (api, _)):
        async with httpx.AsyncClient(base_url=f"http://{api}:8000", auth=ADMIN, trust_env=False) as admin:
            await verify_users(admin, server)
            await wait_until(lambda: status(admin), lambda s: counted(s, 0), "Phase 2 native observations")
    credential = secret.read_bytes()
    original = database_state(db)
    save_backup(root, db)

    with ExitStack() as stack:
        slots = [stack.enter_context(ExitStack()) for _ in PHASE2]
        peers = ["", ""]

        def replace(index, pair):
            slots[index].close()
            peers[index], _ = slots[index].enter_context(container(
                pair[index], root, gateway, index == SERVER, activity=None,
                check_runtime=index == SERVER, control=pair == NEW,
            ))

        def client():
            return httpx.AsyncClient(base_url=f"http://{peers[API]}:8000", auth=ADMIN, trust_env=False)

        for index in order:
            replace(index, PHASE2)
        async with client() as admin:
            await verify_users(admin, peers[SERVER])
        for index in order:
            replace(index, NEW)
            async with client() as admin:
                await verify_users(admin, peers[SERVER])
                if index == API and order[0] == API:
                    mixed = await wait_until(lambda: status(admin), lambda s: counted(s, 0), "Phase 2 proxy")
                    assert not mixed["user_connections"]["disconnect_tokens"]
            assert database_state(db) == original and secret.read_bytes() == credential

        async with client() as admin:
            if order[0] == SERVER:
                await expire_without_viewer(root, peers[SERVER], admin)
            await wait_until(lambda: status(admin), lambda s: counted(s, 0) and s["user_connections"]["disconnect_tokens"],
                             "control after both upgrades", timeout=75)
        slots[API].close()
        # Exercise an actual downgrade below Last activity, then let Phase 2 migrate back up.
        docker("run", "--rm", "-v", f"{root}/data:/data", NEW[API], "alembic", "downgrade", "0006")
        assert database_state(db) == original
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0006",)
        replace(API, PHASE2)
        replace(SERVER, PHASE2)
        async with client() as admin:
            await verify_users(admin, peers[SERVER])
        assert database_state(db) == original

    restore_backup(root, db)
    with (container(PHASE2[SERVER], root, gateway, True, check_runtime=True) as (server, _),
          container(PHASE2[API], root, gateway, False, activity=None) as (api, _)):
        async with httpx.AsyncClient(base_url=f"http://{api}:8000", auth=ADMIN, trust_env=False) as admin:
            await verify_users(admin, server)
            await wait_until(lambda: status(admin), lambda s: counted(s, 0), "restored Phase 2 native observations")
    assert database_state(db) == original and secret.read_bytes() == credential
    print("verified", "server-first" if order[0] == SERVER else "API-first", "upgrade, downgrade and backup restore")


async def qualify(root, gateway, drill):
    async with await asyncio.start_server(echo, gateway, 18080, backlog=512):
        if drill == "upgrade":
            for order in ((SERVER, API), (API, SERVER)):
                await upgrade(Path(tempfile.mkdtemp(dir=root)), gateway, order)
        else:
            assert drill == "resources"
            for control, stress in ((False, False), (True, False), (True, True)):
                print("connection control", control)
                await measure(Path(tempfile.mkdtemp(dir=root)), gateway, enabled=True, stress=stress,
                              control=control, intervention=intervention, api_image=PHASE2[API])


if __name__ == "__main__":
    with test_network() as gateway, tempfile.TemporaryDirectory() as workspace:
        root = Path(workspace)
        with handshake(root, gateway):
            asyncio.run(qualify(root, gateway, sys.argv[1]))
