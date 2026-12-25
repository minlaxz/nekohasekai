"""Disposable Docker drill on a dedicated Linux runner. See docs/phase1.md."""

import asyncio
import json
import math
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import httpx

REPO = "ghcr.io/minlaxz/nekohasekai@sha256:"
OLD = (REPO + "508ba4b4754a521fa8669260115a15dba074e68dc544f643fe70bda86e9c8988",
       REPO + "74d9d38a58b939929969fc18dc1c3452d19831d6142a3a4abf0cf4ce5c861dfc")
NEW = ("candidate-server", "candidate-api")
SERVER, API = 0, 1
HOST = "127.0.0.1"
MIB = 1 << 20
# Public 16-byte zero key for the disposable, isolated SS-2022 fixtures.
TEST_PSK = "AAAAAAAAAAAAAAAAAAAAAA=="


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def key(i):
    return f"{i:020d}=="


def seed(root, count, gateway, *, api_image=OLD[API]):
    """Old SS-2022 volume with no private guard and a local stand-in for the Internet."""
    volume = root / "volume"
    data = root / "data"
    data.mkdir(parents=True)
    docker("run", "--rm", "-v", f"{data}:/data", api_image, "alembic", "upgrade", "head")
    with sqlite3.connect(data / "users.db") as db:
        db.executemany("INSERT INTO users(name,password,admin,disabled) VALUES (?,?,0,0)",
                       [(f"user{i}", key(i)) for i in range(count)])
        db.execute("""UPDATE users SET ts_auth_key='mesh', ts_advertise_routes='10.0.0.0/24',
                   ts_via='["1,10.0.0.1,10.0.0.2"]', warp_key='warp', warp_ipv6='fd00::1'
                   WHERE name='user0'""")
        db.execute("""INSERT INTO usage_baselines
                   (name,uplink,downlink,cached_uplink,cached_downlink,boot_offset)
                   VALUES ('user0',100,300,100,300,0)""")
    for name in ("server", "client", "cache"):
        shutil.copytree(Path("scaffolds") / name, volume / name)
        (volume / name / ".initialized").touch()
    server = volume / "server"
    (server / ".ss2022").touch()
    inbound = json.loads((server / "inbounds.json").read_text())
    inbound["inbounds"][0]["password"] = TEST_PSK
    client = volume / "client/outbounds.json"
    config = json.loads(client.read_text())
    config["outbounds"][0]["password"] = TEST_PSK
    client.write_text(json.dumps(config))
    inbound["inbounds"][1]["handshake"]["server_port"] = 14443
    (server / "inbounds.json").write_text(json.dumps(inbound))
    (server / "experimental.json").write_text(json.dumps({"experimental": {
        "clash_api": {"external_controller": "0.0.0.0:7777"},
        "cache_file": {"enabled": True, "path": "cache.db", "store_dns": True},
    }}))
    (server / "route.json").write_text(json.dumps({"route": {"rules": [{
        "inbound": "shadowsocks", "ip_cidr": "1.1.1.1/32", "port": 18080,
        "outbound": "direct-out", "override_address": gateway, "override_port": 18080,
    }], "final": "direct-out"}}))
    cache = volume / "cache/ssm-cache.json"
    config = json.loads(cache.read_text())
    endpoint = config["endpoints"]["/"]
    for i in range(count + 1):
        name = f"user{i}" if i < count else "legacy"
        endpoint["users"][name] = key(i)[:-2] + key(i)[:4]
        endpoint["user_uplink"][name] = 700
        endpoint["user_downlink"][name] = 1100
    cache.write_text(json.dumps(config))


def listening(ip, port):
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((ip, port)) == 0


@contextmanager
def container(image, root, gateway, server, *, mode="default", activity=False, quota=30_000_000_000,
              check_runtime=False, control=False):
    memory = 512 if server else 256
    env = {"SHADOWSOCKS_PORT": "8895", "SHADOWTLS_PORT": "8896", "SHADOWTLS_SNI": gateway,
           "SHADOWSOCKS_PASSWORD": TEST_PSK, "SHADOWTLS_PASSWORD": "test",
           "PUBLIC_IP": "127.0.0.1"} if server else {
               "APP_ADMIN_PASSWORD": "test", "APP_DEFAULT_DNS_PATH": "/",
               "APP_INTERNAL_SSM_UPSTREAM": "http://sing-box:8888"}
    env["SING_BOX_DISABLE_MULTIPLEX" if server else "SING_BOX_CONTROL_ENABLED"] = str(control).lower()
    if mode == "disabled":
        env["SING_BOX_API_ENABLED"] = "false"
    if mode == "conflict":
        env["SING_BOX_API_PORT"] = "8895"
    if not server:
        if activity is not None:
            env["SING_BOX_USER_ACTIVITY_ENABLED"] = str(activity).lower()
        env["APP_DEFAULT_QUOTA_IN_BYTES"] = str(quota)
    options = ["--network", "phase1", "--cgroup-parent", "phase1.slice", "-m", f"{memory}m",
               "--memory-reservation", f"{memory // 2}m", "--memory-swap", f"{memory * 2}m",
               "-v", f"{root}/volume:/sing-box" + ("" if server else ":ro")]
    options += ["--network-alias", "sing-box"] if server else ["-v", f"{root}/data:/data"]
    for name, value in env.items():
        options += ["-e", f"{name}={value}"]
    cid = docker("run", "-d", *options, image)
    try:
        info = json.loads(docker("inspect", cid))[0]
        ip = info["NetworkSettings"]["Networks"]["phase1"]["IPAddress"]
        assert not info["HostConfig"]["PortBindings"]
        deadline = time.monotonic() + 20
        while not listening(ip, 8888 if server else 8000):
            if docker("inspect", "-f", "{{.State.Running}}", cid) != "true":
                raise RuntimeError(f"{image} exited during startup")
            if time.monotonic() >= deadline:
                raise TimeoutError(image)
            time.sleep(0.2)
        path = Path(f"/proc/{info['State']['Pid']}/cgroup").read_text().strip().split("::")[1]
        assert path.startswith("/phase1.slice/")
        if image == OLD[SERVER]:
            # The legacy entrypoint runs the persistent directory directly.
            merged = docker("exec", cid, "sh", "-ec", """
                sing-box merge -C /sing-box/server /dev/shm/check.json >/dev/null
                jq -c '[.inbounds[] | select(.type == "shadowsocks") | .multiplex.enabled]' /dev/shm/check.json
                rm /dev/shm/check.json
            """)
            assert json.loads(merged) == [True]
        if check_runtime:
            assert listening(ip, 9091) and not listening(ip, 7777)
            multiplex = docker("exec", cid, "sh", "-ec", """
                jq -cs '[.[].inbounds[] | select(.type == "shadowsocks") | .multiplex.enabled]' \
                    /dev/shm/sing-box.*/server.json
            """)
            assert json.loads(multiplex) == [not control]
        yield ip, Path("/sys/fs/cgroup" + path)
    finally:
        docker("stop", "-t", "30", cid)
        code = docker("inspect", "-f", "{{.State.ExitCode}}", cid)
        docker("rm", cid)
        if sys.exc_info()[0] is None and code not in ("0", "143"):
            raise RuntimeError(f"{image} stopped with exit code {code}")


def verify(admin, ip, pair, mode="default"):
    users = admin.get("/ssm/server/v1/users").raise_for_status().json()["users"]
    rows = {row["username"]: row for row in users}
    assert set(rows) == {"user0", "user1", "user2", "legacy"}
    for name, upload, download in (("user0", 600, 800), ("legacy", 700, 1100)):
        assert (rows[name]["uplinkBytes"], rows[name]["downlinkBytes"]) == (upload, download)
    for name, password in (("user1", key(1)), ("legacy", key(3))):
        assert admin.get("/c", params={"j": name, "k": password}).status_code == 200
    native = pair[SERVER] == NEW[SERVER] and mode == "default"
    assert listening(ip, 9091) == native
    assert listening(ip, 7777) == (pair[SERVER] == OLD[SERVER])
    if pair[API] == NEW[API]:
        assert admin.get("/ssm/status", auth=None).status_code == 401
        assert admin.get("/ssm/status", headers={"Origin": "https://other.test"}).status_code == 403
        expected = {"Live"} if native else {"Unavailable", "Misconfigured"}
        if mode == "disabled":
            expected = {"Disabled"}
        state = None
        # A peer upgraded after a credential failure can take a minute to retry.
        for _ in range(650):
            state = admin.get("/ssm/status").raise_for_status().json()["availability"]
            if state in expected:
                break
            time.sleep(0.1)
        else:
            raise AssertionError(state)
    print("verified", *(("new" if image in NEW else "old") for image in pair), mode)


def drill(root, gateway):
    seed(root, 3, gateway)

    def records():
        with sqlite3.connect(root / "data/users.db") as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            return (db.execute("SELECT * FROM users WHERE name='user0'").fetchone(),
                    db.execute("SELECT * FROM usage_baselines").fetchall())

    original = records()
    for order in ((SERVER, API), (API, SERVER)):
        pair: list[str] = list(OLD)
        with ExitStack() as stack:
            services = [stack.enter_context(ExitStack()) for _ in pair]
            peers = {}
            for target in (OLD, NEW, OLD):
                for index in order:
                    services[index].close()
                    pair[index] = target[index]
                    ip, _ = services[index].enter_context(container(pair[index], root, gateway, index == SERVER))
                    peers[index] = ip
                    if len(peers) == 2:
                        with httpx.Client(base_url=f"http://{peers[API]}:8000", auth=("admin", "test")) as admin:
                            verify(admin, peers[SERVER], pair)
                        assert records() == original
    for mode in ("disabled", "conflict", "default"):
        with (container(NEW[SERVER], root, gateway, True, mode=mode) as (ip, _),
              container(NEW[API], root, gateway, False, mode=mode) as (api, _),
              httpx.Client(base_url=f"http://{api}:8000", auth=("admin", "test")) as admin):
            verify(admin, ip, NEW, mode)
            assert records() == original


async def echo(reader, writer):
    try:
        while data := await reader.read(8192):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()


def cpu(group):
    return int(dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())["usage_usec"])


def memory(group):
    info = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    current = int((group / "memory.current").read_text())
    swap = int((group / "memory.swap.current").read_text())
    return [(current - int(info["inactive_file"])) / MIB, current / MIB, swap / MIB]


async def connect(i, online):
    reader, writer = await asyncio.open_connection(HOST, 20000 + i % online)
    writer.write(b"x")
    assert await asyncio.wait_for(reader.readexactly(1), 10) == b"x"
    return reader, writer


async def sample(name, groups, admin, flows, online, tabs, seconds=20, *, check=None):
    peaks = [[0., 0., 0.] for _ in groups]
    latency = []
    before = list(map(cpu, groups))
    start = time.monotonic()

    async def poll():
        sent = time.monotonic()
        status = (await admin.get("/ssm/status")).raise_for_status().json()
        latency.append(1000 * (time.monotonic() - sent))
        if name in ("active", "stress") and sent - start >= 6:
            assert status["availability"] == "Live" and status["open_connections"] == len(flows), name
        if check is not None:
            assert check(status), f"Unexpected status during {name}"

    async def transfer(flow):
        reader, writer = flow
        writer.write(b"x" * 1024)
        assert await asyncio.wait_for(reader.readexactly(1024), 5) == b"x" * 1024

    for tick in range(seconds):
        if tabs and tick % 2 == 0:
            await asyncio.gather(*(poll() for _ in range(tabs)))
        # Replace 50/s or reconnect all 500 twice in bursts.
        if name == "churn" or (name == "reconnect" and tick % 10 == 0):
            for batch in range(1 if name == "churn" else 10):
                indices = [((tick + batch) * 50 + i) % len(flows) for i in range(50)]
                for i in indices:
                    flows[i][1].close()
                for i, flow in zip(indices, await asyncio.gather(*(connect(i, online) for i in indices))):
                    flows[i] = flow
        if flows:
            await asyncio.gather(*(transfer(flow) for flow in flows[:online]))
        for index, group in enumerate(groups):
            peaks[index] = list(map(max, peaks[index], memory(group)))
        await asyncio.sleep(max(0, start + tick + 1 - time.monotonic()))
    elapsed = time.monotonic() - start
    cores = [(cpu(group) - initial) / elapsed / 10000 for group, initial in zip(groups, before)]
    p95 = sorted(latency)[math.ceil(0.95 * len(latency)) - 1] if latency else None
    print(name, "server then API [working MiB, charged MiB, swap MiB]", [[round(v, 2) for v in p] for p in peaks],
          "CPU %", [round(v, 2) for v in cores], "p95 ms", round(p95, 2) if p95 else "-", "seconds", round(elapsed, 1))


@contextmanager
def proxy_client(root, ip, profiles):
    client: dict[str, Any] = {"log": {"level": "warn"}, "inbounds": [], "outbounds": [], "route": {"rules": []}}
    for i, profile in enumerate(profiles):
        ss, tls = profile["outbounds"][:2]
        if not i:
            tls["server"] = ip
            tls["tls"]["insecure"] = True
            client["outbounds"].append(tls)
        tag = f"probe{i}"
        ss["tag"] = tag
        client["outbounds"].append(ss)
        client["inbounds"].append({"type": "direct", "network": "tcp", "listen": HOST,
                                   "listen_port": 20000 + i, "tag": tag,
                                   "override_address": "1.1.1.1", "override_port": 18080})
        client["route"]["rules"].append({"inbound": tag, "outbound": tag})
    path = root / "client.json"
    path.write_text(json.dumps(client))
    with subprocess.Popen(["sing-box", "run", "-c", path]) as proc:
        try:
            yield
        finally:
            proc.terminate()


async def profiles_for(admin, online):
    return [(await admin.get("/c", params={"j": f"user{i}", "k": key(i)})).raise_for_status().json()
            for i in range(1, online + 1)]


async def bench(root, gateway, pair, stress):
    count, online, total, tabs = (200, 50, 2000, 5) if stress else (50, 15, 500, 1)
    if pair == OLD:
        tabs = 0
    print("candidate" if pair == NEW else "baseline", count, online, total, tabs)
    seed(root, count, gateway)
    with container(pair[SERVER], root, gateway, True) as (ip, server), \
            container(pair[API], root, gateway, False) as (api, backend):
        async with httpx.AsyncClient(base_url=f"http://{api}:8000", auth=("admin", "test")) as admin:
            groups = [server, backend]
            with proxy_client(root, ip, await profiles_for(admin, online)):
                flows: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
                try:
                    await asyncio.sleep(1)
                    if not stress:
                        await sample("idle", groups, admin, flows, online, 0, 10)
                    for base in range(0, total, 25):
                        flows.extend(await asyncio.gather(*(connect(base + i, online) for i in range(25))))
                    await asyncio.sleep(3)
                    print("after opening", total, "flows, server MiB", memory(server))
                    if stress:
                        await sample("stress", groups, admin, flows, online, tabs)
                    else:
                        await sample("churn", groups, admin, flows, online, 0)
                        await sample("active", groups, admin, flows, online, tabs)
                        await sample("reconnect", groups, admin, flows, online, tabs)
                    (await admin.get("/ssm/server/v1/users")).raise_for_status()
                finally:
                    for _, writer in flows:
                        writer.close()


@contextmanager
def handshake(tmp, gateway):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                    "-keyout", tmp / "key", "-out", tmp / "cert"], check=True, stderr=subprocess.DEVNULL)
    with subprocess.Popen(["openssl", "s_server", "-accept", f"{gateway}:14443", "-quiet",
                           "-key", tmp / "key", "-cert", tmp / "cert", "-www"], stderr=subprocess.DEVNULL) as tls:
        try:
            yield
        finally:
            tls.terminate()


@contextmanager
def test_network():
    docker("network", "create", "--internal", "phase1")
    try:
        yield docker("network", "inspect", "phase1", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    finally:
        docker("network", "rm", "phase1")


def main(tmp, gateway):
    drill(tmp / "drill", gateway)

    async def measure():
        async with await asyncio.start_server(echo, gateway, 18080, backlog=512):
            for stress in (True, False):
                for pair in (OLD, NEW):
                    await bench(Path(tempfile.mkdtemp(dir=tmp)), gateway, pair, stress)

    with handshake(tmp, gateway):
        asyncio.run(measure())


if __name__ == "__main__":
    with test_network() as bridge, tempfile.TemporaryDirectory() as directory:
        main(Path(directory), bridge)
