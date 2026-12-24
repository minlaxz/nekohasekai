"""Offline ShadowTLS smoke test. Requires sing-box, jq, curl and openssl."""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST = "127.0.0.1"
USER = {"username": "alice", "uPSK": "AQEBAQEBAQEBAQEBAQEBAQ=="}


@contextmanager
def running(args, port, **options):
    with tempfile.TemporaryFile() as log, subprocess.Popen(args, stderr=log, **options) as process:
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError(f"{args[0]} exited during startup")
                with socket.socket() as sock:
                    if sock.connect_ex((HOST, port)) == 0:
                        break
                time.sleep(0.05)
            else:
                raise TimeoutError(args[0])
            yield
        except Exception:
            log.seek(0)
            print(log.read().decode(errors="replace"))
            raise
        finally:
            process.terminate()
            process.wait(timeout=5)


def ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind((HOST, 0))
        return [sock.getsockname()[1] for sock in sockets]


def check_proxy(root, socks, ssm):
    def request(host):
        return subprocess.run(["curl", "-s", "--max-time", "4", "--noproxy", "",
                               "--socks5-hostname", f"{HOST}:{socks}",
                               f"http://{host}:{ssm}/server/v1/"], check=False, capture_output=True)

    ss_out, tls_out = json.loads((root / "client/outbounds.json").read_text())["outbounds"][:2]
    ss_out["password"] += ":" + USER["uPSK"]
    tls_out["tls"]["insecure"] = True
    client = root / "probe.json"
    client.write_text(json.dumps({
        "log": {"level": "warn"},
        "inbounds": [{"type": "socks", "listen": HOST, "listen_port": socks}],
        "outbounds": [ss_out, tls_out],
    }))
    with running(["sing-box", "run", "-c", client], socks):
        for host in ("1.1.1.1", "public.test"):
            assert json.loads(request(host).stdout)["apiVersion"] == "v1"
        for host in (HOST, "0.0.0.0", "172.18.0.2", "10.1.2.3", "192.168.1.2",
                     "[::1]", "[::ffff:127.0.0.1]", "[fd00::2]", "[fe80::1]", "loopback.test", "docker.test",
                     "ula.test", "mixed.test"):
            response = request(host)
            assert response.returncode in (52, 56) and not response.stdout, (host, response)
        assert json.loads(request("public.test").stdout)["apiVersion"] == "v1"


@contextmanager
def edit(path):
    config = json.loads(path.read_text())
    yield config
    path.write_text(json.dumps(config))


def make_legacy(server):
    # No private-address rule, old logging default and an operator-chosen inbound tag.
    (server / "route.json").write_text('{"route":{"final":"direct-out"}}')
    (server / "log.json").write_text('{"log":{"level":"debug"}}')
    with edit(server / "inbounds.json") as config:
        ss, tls = config["inbounds"]
        ss["tag"] = tls["detour"] = "renamed"
    with edit(server / "services.json") as config:
        config["services"][0]["servers"]["/"] = "renamed"
    with edit(server / "00-operator.json") as config:
        config["route"]["rules"][0]["inbound"] = "renamed"


def exercise(tmp, legacy, handshake):
    ss, tls, ssm, clash, socks = ports(5)
    defaults = tmp / "defaults"
    root = tmp / "volume"
    root.mkdir()
    for name in ("cache", "server", "client"):
        shutil.copytree(HERE / name, defaults / name)
    server = defaults / "server"

    # Only loopback listeners. A local TLS handshake and static DNS keep the test offline.
    with edit(server / "inbounds.json") as config:
        config["inbounds"][1].update(listen=HOST, handshake={"server_port": handshake})
    with edit(server / "services.json") as config:
        config["services"][0].update(listen=HOST, listen_port=ssm)
    with edit(server / "experimental.json") as config:
        config["experimental"]["clash_api"] = {"external_controller": f"{HOST}:{clash}"}
    names = {"docker.test": "172.18.0.2", "loopback.test": HOST, "ula.test": "fd00::2",
             "mixed.test": ["1.1.1.1", HOST], "public.test": "1.1.1.1"}
    (server / "dns.json").write_text(json.dumps({
        "dns": {"servers": [{"type": "hosts", "predefined": names}]}
    }))
    # Send every allowed request to a known live HTTP endpoint. Even unroutable
    # test addresses would succeed if the isolation rules failed or ran too late.
    (server / "00-operator.json").write_text(json.dumps({"route": {"rules": [{
        "inbound": "shadowsocks", "outbound": "direct-out", "override_address": HOST,
        "override_port": ssm,
    }]}}))

    env = dict(os.environ, TMPDIR=str(tmp), SING_BOX_ROOT=str(root), SING_BOX_DEFAULTS=str(defaults),
               PUBLIC_IP=HOST, SHADOWSOCKS_PORT=str(ss), SHADOWTLS_PORT=str(tls),
               SHADOWSOCKS_PASSWORD="AAAAAAAAAAAAAAAAAAAAAA==", SHADOWTLS_SNI=HOST,
               SHADOWTLS_PASSWORD="test")
    users = f"http://{HOST}:{ssm}/server/v1/users"
    curl = ["curl", "-fsS", "--max-time", "5", "--noproxy", "*"]
    cache = root / "cache/ssm-cache.json"
    saved = None
    for boot in range(3 if legacy else 2):
        if boot:
            if legacy and boot == 1:
                make_legacy(root / "server")
            before = {p: p.read_bytes() for p in (root / "server").glob("*.json")}
            digest = hashlib.sha256(cache.read_bytes()).hexdigest()
            env.update(SHADOWTLS_PASSWORD="changed", SHADOWSOCKS_PORT="1", SHADOWTLS_PORT="2")
        with running(["sh", HERE / "entrypoint.sh"], ssm, env=env):
            if not boot:
                subprocess.run([*curl, users, "--json", json.dumps(USER)], check=True)
            else:
                assert all(p.read_bytes() == data for p, data in before.items())
                boots = (root / "cache/ssm-boots").read_text().splitlines()
                assert len(boots) == boot + 1 and boots[-1] == digest
                assert json.loads(subprocess.check_output([*curl, users + "/alice"])) == saved
            check_proxy(root, socks, ssm)
            saved = json.loads(subprocess.check_output([*curl, users + "/alice"]))
            assert saved["uplinkBytes"] > 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        binary = os.getenv("SING_BOX") or shutil.which("sing-box")
        if not binary:
            raise SystemExit("Set SING_BOX to a sing-box executable or put it on PATH")
        (base / "sing-box").symlink_to(Path(binary).resolve())
        os.environ["PATH"] = f"{base}:{os.environ['PATH']}"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj",
                        "/CN=localhost", "-keyout", base / "key", "-out", base / "cert"],
                       check=True, stderr=subprocess.DEVNULL)
        (handshake,) = ports(1)
        with running(["openssl", "s_server", "-accept", f"{HOST}:{handshake}", "-quiet",
                      "-key", base / "key", "-cert", base / "cert", "-www"], handshake):
            for legacy in (False, True):
                tmp = base / ("legacy" if legacy else "fresh")
                tmp.mkdir()
                exercise(tmp, legacy, handshake)
                print(f"isolation.test: {tmp.name} ok")
