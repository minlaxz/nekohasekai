# /// script
# dependencies = ["grpcio==1.78.0", "protobuf==6.33.5", "fastapi[standard]", "httpx", "apscheduler", "sqlmodel", "alembic"]
# ///
"""Offline ShadowTLS and native API smoke test. Requires sing-box, jq, curl and openssl."""

import base64
import hashlib
import http.client
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import grpc
import httpx

HERE = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PSK = "nj75pm4nlaslo8xm8xtK=="
USER = {"username": "alice", "uPSK": "nj75pm4nlaslo8xm8xtKnj75"}


def log_contents(log):
    return os.pread(log.fileno(), log.tell(), 0)


@contextmanager
def running(args, port, *, wait_for=b"", also_listening=(), **options):
    def listening(required_port):
        with socket.socket() as sock:
            return sock.connect_ex((HOST, required_port)) == 0

    with tempfile.TemporaryFile() as log, subprocess.Popen(args, stdout=log, stderr=log, **options) as process:
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError(f"{args[0]} exited during startup")
                if wait_for in log_contents(log) and all(listening(required) for required in (port, *also_listening)):
                    break
                time.sleep(0.05)
            else:
                raise TimeoutError(args[0])
            yield log, process
        except Exception:
            log.seek(0)
            print(log.read().decode(errors="replace"))
            raise
        finally:
            process.terminate()
            process.wait(timeout=5)


def ports(count, kind=socket.SOCK_STREAM):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket(type=kind)) for _ in range(count)]
        for sock in sockets:
            sock.bind((HOST, 0))
        return [sock.getsockname()[1] for sock in sockets]


def check_udp(public_port, private_port, target_port):
    # The operator route maps allowed datagrams to a local echo socket.
    with socket.socket(type=socket.SOCK_DGRAM) as echo, socket.socket(type=socket.SOCK_DGRAM) as client:
        echo.bind((HOST, target_port))
        echo.settimeout(3)
        client.settimeout(3)
        client.sendto(b"public", (HOST, public_port))
        data, addr = echo.recvfrom(32)
        assert data == b"public"
        echo.sendto(b"reply", addr)
        assert client.recv(32) == b"reply"
        client.sendto(b"private", (HOST, private_port))
        readable, _, _ = select.select([echo], [], [], 0.5)
        assert not readable, "private UDP destination reached the echo server"


def check_api(port, *, accepted, rejected):
    with grpc.insecure_channel(f"{HOST}:{port}") as channel:
        version = channel.unary_unary("/daemon.StartedService/GetVersion")
        for metadata in ((), (("authorization", f"Bearer {rejected}"),)):
            try:
                version(b"", metadata=metadata, timeout=3, wait_for_ready=True)
            except grpc.RpcError as error:
                assert isinstance(error, grpc.Call)
                assert error.code() == grpc.StatusCode.UNAUTHENTICATED, error.code()
            else:
                raise AssertionError("accepted missing or invalid bearer")
        response = version(b"", metadata=(("authorization", f"Bearer {accepted}"),), timeout=3)
        # Version { string version = 1; int32 apiVersion = 2; } on the pinned release.
        assert response == b"\x0a\x061.14.2\x10\x04", response
    with closing(http.client.HTTPConnection(HOST, port, timeout=3)) as client:
        client.request("GET", "/")
        assert client.getresponse().status == 404


def next_status(admin, after=None, *, state="Live", timeout=5):
    deadline = time.monotonic() + timeout
    while True:
        sample = admin.get("/ssm/status").raise_for_status().json()
        if sample["availability"] == state and (after is None or sample["observed_at"] != after):
            return sample
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {state}, last state {sample['availability']}")
        time.sleep(0.1)


def stall_and_rotate(admin, server, env):
    # Freeze only this test's private proxy process group, keeping FastAPI responsive.
    os.killpg(server.pid, signal.SIGSTOP)
    try:
        stale = next_status(admin, state="Stale", timeout=9)
        assert stale["observed_at"] and stale["memory_bytes"] is None
        lost = next_status(admin, state="Unavailable", timeout=27)
        assert lost["observed_at"] == stale["observed_at"]
        assert lost["open_connections"] is lost["download_bytes_per_second"] is None
        users = lost["user_connections"]
        assert users["availability"] in ("Stale", "Unavailable", "Connecting")
        assert users["counts"] == users["rates"] == {}
        previous = stale["user_connections"]["last_activity"]
        assert all(at <= previous.get(ref, "") for ref, at in users["last_activity"].items())
        rotate(env)
    finally:
        os.killpg(server.pid, signal.SIGCONT)
    # The old listener still has the original key. The next handshake uses the new one.
    rejected = next_status(admin, state="Misconfigured")
    assert rejected["observed_at"] == lost["observed_at"]


def rotate(env):
    result = subprocess.run(["sh", HERE / "entrypoint.sh", "rotate-api-secret"],
                            env=env, capture_output=True, check=True)
    assert not result.stdout and not result.stderr


def check_unsupported_peer(admin, port):
    # A gRPC peer without StartedService in place of the disabled native listener.
    with ThreadPoolExecutor(max_workers=1) as pool:
        peer = grpc.server(pool)
        assert peer.add_insecure_port(f"{HOST}:{port}") == port
        peer.start()
        try:
            next_status(admin, state="Incompatible", timeout=10)
        finally:
            peer.stop(0).wait()


def check_status(admin, transfer, target):
    # Send 1 MiB in each direction in separate two-second sampling windows.
    payload = b"x" * (1 << 20)

    overview = admin.get("/ssm/server/v1/users", headers={"Accept": "text/html"}).raise_for_status()
    assert "sing-box status" in overview.text and "Cumulative sessions" in overview.text
    # Independent startup may have produced a sample before the UDP flow opened.
    previous = next_status(admin)
    sample = next_status(admin, previous["observed_at"])
    assert sample["memory_bytes"] > 0 and 0 <= sample["uptime_seconds"] < 120, sample
    assert sample["open_connections"] > 0, sample  # UDP echo flow is still tracked

    def check_received(receiver, previous, active, idle):
        with receiver.makefile("rb") as stream:
            assert stream.read(len(payload)) == payload
        current = next_status(admin, previous["observed_at"])
        assert 450_000 < current[f"{active}_bytes_per_second"] < 600_000, current
        assert current[f"{idle}_bytes_per_second"] < 1000, current
        return current

    with socket.create_server((HOST, target)) as listener, socket.create_connection((HOST, transfer), 3) as client:
        listener.settimeout(3)
        client.sendall(payload)
        with listener.accept()[0] as peer:
            peer.settimeout(3)
            upload = check_received(peer, sample, "upload", "download")
            peer.sendall(payload)
            check_received(client, upload, "download", "upload")


def probe_config(profile, socks, transfer, target):
    ss, tls = profile["outbounds"][:2]
    tls["tls"]["insecure"] = True  # local self-signed handshake
    return {
        "log": {"level": "warn"},
        "inbounds": [
            {"type": "socks", "listen": HOST, "listen_port": socks},
            {"type": "direct", "network": "tcp", "listen": HOST, "listen_port": transfer,
             "override_address": "1.1.1.1", "override_port": target},
        ],
        "outbounds": [ss, tls],
    }


def exchange_tcp(client, listener, payload):
    client.sendall(payload)
    with listener.accept()[0] as peer, peer.makefile("rb") as incoming, client.makefile("rb") as reply:
        peer.settimeout(3)
        assert incoming.read(len(payload)) == payload
        peer.sendall(payload[::-1])
        assert reply.read(len(payload)) == payload[::-1]


def check_udp_control(root, admin, target):
    """Exercise independent UDP-over-TCP associations before opening the TCP probes."""
    names = ("dan", "eve")
    with ExitStack() as stack:
        peer = stack.enter_context(socket.socket(type=socket.SOCK_DGRAM))
        peer.bind((HOST, target))
        peer.settimeout(4)
        clients = []
        for name, port in zip(names, ports(2, socket.SOCK_DGRAM)):
            user = admin.post("/ssm/create", data={"username": name}).raise_for_status().json()
            profile = admin.get("/c", params={"j": name, "k": user["uPSK"]}).raise_for_status().json()
            socks, = ports(1)
            config = probe_config(profile, socks, port, target)
            assert config["outbounds"][0]["udp_over_tcp"] == {"enabled": True, "version": 2}
            config["inbounds"][1]["network"] = "udp"
            path = root / f"{name}.json"
            path.write_text(json.dumps(config))
            stack.enter_context(running(["sing-box", "run", "-c", path], socks))
            client = stack.enter_context(socket.socket(type=socket.SOCK_DGRAM))
            client.settimeout(4)
            client.connect((HOST, port))
            clients.append(client)

        def exchange(sock, payload):
            sock.send(payload)
            data, address = peer.recvfrom(2048)
            assert data == payload
            peer.sendto(data[::-1], address)
            assert sock.recv(2048) == data[::-1]
            return address

        dan, eve = clients
        sources = [exchange(sock, b"start") for sock in clients]
        assert sources[0] != sources[1]
        rows = admin.get("/ssm/server/v1/users").raise_for_status().json()["users"]
        refs = {row["username"]: row["identity_ref"] for row in rows}
        next_status(admin)
        for tick in range(60):
            for index, sock in enumerate(clients):
                assert exchange(sock, f"{index}-{tick}".encode() * 256) == sources[index]
            time.sleep(0.1)
        sample = admin.get("/ssm/status").raise_for_status().json()["user_connections"]
        assert sample["complete"] and all(sample["counts"][refs[name]] == 1 for name in names)
        ref = refs["dan"]
        result = admin.post("/ssm/disconnect", timeout=12, json={
            "username": "dan", "identity_ref": ref, "token": sample["disconnect_tokens"][ref],
        }).raise_for_status().json()
        assert result == {"result": "gone", "targets": 1, "remaining": 0, "new": 0}, result
        # Probe the original return paths. Sending from Dan first could open a new tunnel.
        peer.sendto(b"old tunnel", sources[0])
        assert exchange(eve, b"uninterrupted") == sources[1]
        assert not select.select([dan], [], [], 1)[0]
        with socket.socket(type=socket.SOCK_DGRAM) as fresh:
            fresh.connect(dan.getpeername())
            fresh.settimeout(4)
            exchange(fresh, b"authorized reconnect")
            deadline = time.monotonic() + 7
            while True:
                sample = admin.get("/ssm/status").raise_for_status().json()["user_connections"]
                if sample["counts"].get(ref) == 1 and ref in sample["disconnect_tokens"]:
                    break
                assert time.monotonic() < deadline
                time.sleep(0.1)
            disabled = admin.post("/ssm/disable", data={"username": "dan"}, timeout=16).raise_for_status().json()
        assert disabled["authentication"] == "removed" and disabled["termination"]["result"] == "gone"
        with socket.socket(type=socket.SOCK_DGRAM) as denied:
            denied.sendto(b"cached profile", dan.getpeername())
            assert not select.select([peer], [], [], 1)[0]
        assert exchange(eve, b"still open") == sources[1]
    for name in names:
        admin.post("/ssm/delete", data={"username": name}, timeout=16).raise_for_status()
    print("UDP-over-TCP isolation, reconnect, disable and cached-profile denial passed")


def check_multiplex(root, profile, target, *, expect_acceptance):
    socks, transfer = ports(2)
    config = probe_config(profile, socks, transfer, target)
    # sing-box forbids combining outbound multiplexing and UDP-over-TCP.
    outbound = config["outbounds"][0].copy()
    del outbound["udp_over_tcp"]
    outbound["multiplex"] = {"enabled": True, "protocol": "smux", "max_connections": 1, "min_streams": 8}
    config["outbounds"][0] = outbound
    probe = root / "multiplex-probe.json"
    probe.write_text(json.dumps(config))
    with (running(["sing-box", "run", "-c", probe], socks),
          socket.create_server((HOST, target)) as listener,
          socket.create_connection((HOST, transfer), 3) as first):
        listener.settimeout(3)
        if expect_acceptance:
            exchange_tcp(first, listener, b"first multiplexed stream")
            with socket.create_connection((HOST, transfer), 3) as second:
                exchange_tcp(second, listener, b"second multiplexed stream")
        else:
            first.sendall(b"unexpected multiplexed stream")
            # The destination must never see a stream from this client.
            ready, _, _ = select.select([listener, first], [], [], 3)
            assert ready == [first], "multiplexed stream reached the destination or was not rejected"
            try:
                assert not first.recv(1), "multiplexed client received a response"
            except ConnectionResetError:
                pass


def open_directory(stack, admin):
    if os.getenv("PHASE2_BROWSER") != "1":
        return None
    from playwright.sync_api import sync_playwright

    playwright = stack.enter_context(sync_playwright())
    browser = playwright.chromium.launch(executable_path=shutil.which("chromium"))
    stack.callback(browser.close)
    authorization = base64.b64encode(b"admin:test").decode()
    page = browser.new_page(extra_http_headers={"Authorization": f"Basic {authorization}"})
    response = page.goto(str(admin.base_url.join("/ssm/server/v1/users")))
    assert response is not None and response.ok
    return page


def check_directory_view(page, filter_name, names, sort="default"):
    from playwright.sync_api import expect

    page.get_by_label("Filter users").select_option(filter_name)
    page.get_by_label("Sort users").select_option(sort)
    page.get_by_role("button", name="Apply directory view").click()
    expect(page.locator("details.user:visible .identity b")).to_have_text(names)


def check_user_connections(root, admin, transfer, target, ssm, api_started):
    # Alice is SSM-only and already has a UDP flow. Bob has a stored record.
    users = f"http://{HOST}:{ssm}/server/v1/users"
    created = admin.post("/ssm/create", data={"username": "bob"}).raise_for_status().json()
    profile = admin.get("/c", params={"j": "bob", "k": created["uPSK"]}).raise_for_status().json()
    rows = admin.get("/ssm/server/v1/users").raise_for_status().json()["users"]
    refs = {row["username"]: row["identity_ref"] for row in rows}
    assert set(refs) == {"alice", "bob"}

    def expect(alice, bob, condition=lambda sample: True):
        deadline = time.monotonic() + 7
        while True:
            snapshot = admin.get("/ssm/status").raise_for_status().json()["user_connections"]
            if (snapshot["availability"] == "Live"
                    and snapshot["counts"] == {refs["alice"]: alice, refs["bob"]: bob}
                    and condition(snapshot)):
                return snapshot
            if time.monotonic() >= deadline:
                raise AssertionError((alice, bob, snapshot["availability"], list(snapshot["counts"].values())))
            time.sleep(0.1)

    def rate(sample, name, direction):
        return (sample["rates"].get(refs[name]) or {}).get(f"{direction}_bytes_per_second")

    port, ready = ports(2)
    client = root / "bob.json"
    client.write_text(json.dumps(probe_config(profile, ready, port, target)))
    with running(["sing-box", "run", "-c", client], ready), socket.create_server((HOST, target)) as listener:
        listener.settimeout(4)
        expect(1, 0)
        with ExitStack() as stack:
            def connect(proxy):
                sock = stack.enter_context(socket.create_connection((HOST, proxy), 4))
                sock.sendall(b"x")
                peer = stack.enter_context(listener.accept()[0])
                peer.settimeout(4)
                assert peer.recv(1) == b"x"
                return sock, peer

            def expect_closed(sock):
                try:
                    assert not sock.recv(1)
                except ConnectionResetError:
                    pass

            alice, alice_peer = connect(transfer)
            bob, bob_peer = connect(port)
            expect(2, 1, lambda sample: all(sample["rates"].values()))
            page = open_directory(stack, admin)
            if page is not None:
                page.wait_for_function("[...document.querySelectorAll('[data-connections-for]')].every(e => +e.textContent > 0)")
                check_directory_view(page, "open", ["alice", "bob"])
            payload = b"t" * (1 << 16)
            alice.sendall(payload)
            bob_peer.sendall(payload)
            assert alice_peer.makefile("rb").read(len(payload)) == payload
            assert bob.makefile("rb").read(len(payload)) == payload
            active = expect(2, 1, lambda sample: (rate(sample, "alice", "upload") or 0) > 1000
                            and (rate(sample, "bob", "download") or 0) > 1000)
            assert rate(active, "alice", "download") < 1000 and rate(active, "bob", "upload") < 1000
            assert not active["traffic_after_revocation"]
            assert all(ref in active["last_activity"] for ref in refs.values())
            assert all(marker not in json.dumps(active) for marker in (PSK, created["uPSK"], "1.1.1.1"))

            # Changing settings, renewing and resetting Usage must preserve both sockets.
            for path, fields in (("renew", {"months": 1}), ("reset-usage", {}),
                                 ("mesh", {"ts_auth_key": "test-key"}), ("mesh", {"ts_auth_key": ""}),
                                 ("admin", {"admin": "true"})):
                admin.post("/ssm/" + path, data={"username": "bob", **fields}).raise_for_status()
            for path in ("disable", "delete"):
                assert admin.post("/ssm/" + path, data={"username": "bob"}).status_code == 403
            assert admin.post("/ssm/disconnect", json={
                "username": "bob", "identity_ref": refs["bob"], "token": active["disconnect_tokens"][refs["bob"]],
            }).status_code in (403, 409)
            admin.post("/ssm/admin", data={"username": "bob", "admin": "false"}).raise_for_status()
            bob.sendall(payload)
            assert bob_peer.makefile("rb").read(len(payload)) == payload
            active = expect(2, 1, lambda sample: sample["observed_at"] != active["observed_at"]
                            and refs["bob"] in sample["disconnect_tokens"])

            # A manual close interrupts Bob's TCP transfer once. Alice's original
            # socket must still carry data and Bob must be able to reconnect.
            rejected = admin.post("/ssm/disconnect?ids=private-test-id", json={})
            assert rejected.status_code == 400
            result = admin.post("/ssm/disconnect", timeout=12, json={
                "username": "bob", "identity_ref": refs["bob"], "token": active["disconnect_tokens"][refs["bob"]],
            }).raise_for_status().json()
            assert result == {"result": "gone", "targets": 1, "remaining": 0, "new": 0}, result
            expect_closed(bob)
            bob, bob_peer = connect(port)
            for client, peer in ((alice, alice_peer), (bob, bob_peer)):
                client.sendall(payload)
                assert peer.makefile("rb").read(len(payload)) == payload
            expect(2, 1)

            # Close a real flow immediately after sending its final bytes.
            short, short_peer = connect(transfer)
            expect(3, 1)
            short.sendall(payload)
            short.close()
            assert short_peer.makefile("rb").read(len(payload)) == payload
            short_peer.close()
            after_close = expect(2, 1, lambda sample: (rate(sample, "alice", "upload") or 0) > 1000)
            assert after_close["last_activity"][refs["alice"]] > active["last_activity"][refs["alice"]]

            # This flow can open and close entirely within one publication interval.
            rapid, rapid_peer = connect(transfer)
            rapid.sendall(payload)
            rapid.close()
            assert rapid_peer.makefile("rb").read(len(payload)) == payload
            rapid_peer.close()
            expect(2, 1, lambda sample: sample["observed_at"] != after_close["observed_at"])

            disabled = admin.post("/ssm/disable", timeout=16, data={
                "username": "bob", "identity_ref": refs["bob"],
            }).raise_for_status().json()
            assert disabled["disabled"] and disabled["authentication"] == "removed"
            assert disabled["termination"] == {"result": "gone", "targets": 1, "remaining": 0, "new": 0}
            expect_closed(bob)
            alice.sendall(payload)
            assert alice_peer.makefile("rb").read(len(payload)) == payload
            expect(2, 0)
            assert admin.get("/help", params={"j": "bob", "k": created["uPSK"]}).status_code == 404
            admin.post("/ssm/enable", data={"username": "bob"}).raise_for_status()
            bob, bob_peer = connect(port)
            expect(2, 1)
            expired = admin.post("/ssm/expiry", timeout=16, data={
                "username": "bob", "identity_ref": refs["bob"], "expires_at": "2020-01-01",
            }).raise_for_status().json()
            assert expired["authentication"] == "removed" and not expired["disabled"]
            assert expired["termination"] == {"result": "gone", "targets": 1, "remaining": 0, "new": 0}
            expect_closed(bob)
            with socket.create_connection((HOST, port), 4) as denied:
                denied.sendall(b"cached profile")
                ready, _, _ = select.select([listener, denied], [], [], 4)
                assert ready == [denied], "expired credential reached the destination or was not rejected"
                expect_closed(denied)
            alice.sendall(payload)
            assert alice_peer.makefile("rb").read(len(payload)) == payload
            admin.post("/ssm/renew", data={"username": "bob", "months": 1}).raise_for_status()
            bob, bob_peer = connect(port)
            reconnected = expect(2, 1)

            # Observe Phase 2 traffic between natural expiry and the next minute sweep.
            # Leave time for several publications and the optional browser checks.
            until_sweep = 60 - (time.monotonic() - api_started) % 60
            if until_sweep < 20:
                time.sleep(until_sweep + 1)
            expiry = datetime.now(UTC) + timedelta(seconds=1)
            admin.post("/ssm/expiry", data={"username": "bob", "expires_at": expiry.isoformat()}).raise_for_status()
            time.sleep(1)
            after_expiry = expect(2, 1, lambda sample: sample["observed_at"] != reconnected["observed_at"])
            idle = expect(2, 1, lambda sample: sample["observed_at"] != after_expiry["observed_at"]
                          and rate(sample, "bob", "upload") == 0)
            assert not idle["traffic_after_revocation"]
            bob.sendall(payload)
            assert bob_peer.makefile("rb").read(len(payload)) == payload
            alice.close()
            alice_peer.close()
            surviving = expect(1, 1, lambda sample: sample["traffic_after_revocation"] == [refs["bob"]])
            assert surviving["last_activity"][refs["bob"]] > active["last_activity"][refs["bob"]]
            if page is not None:
                page.locator(f'[data-revocation-for="{refs["bob"]}"]').wait_for()
                check_directory_view(page, "revoked", ["bob"])
                check_directory_view(page, "all", ["bob", "alice"], sort="activity")

            admin.post("/ssm/renew", data={"username": "bob", "months": 1}).raise_for_status()
            admin.post("/ssm/enable", data={"username": "bob"}).raise_for_status()
            restored, restored_peer = connect(port)
            ready = expect(1, 2, lambda sample: not sample["traffic_after_revocation"])
            assert ready["last_activity"][refs["bob"]] >= surviving["last_activity"][refs["bob"]]
            restored.sendall(payload)
            assert restored_peer.makefile("rb").read(len(payload)) == payload
            expect(1, 2, lambda sample: (rate(sample, "bob", "upload") or 0) > 1000)
            restored.close()
            restored_peer.close()
            expect(1, 1)
            # Deletion must interrupt the original transfer and allow immediate
            # reuse, while Bob's existing socket continues to carry traffic.
            def create_client():
                user = admin.post("/ssm/create", data={"username": "carol"}).raise_for_status().json()
                params = {"j": "carol", "k": user["uPSK"]}
                config = admin.get("/c", params=params).raise_for_status().json()
                socks, proxy = ports(2)
                path = root / f"carol-{proxy}.json"
                path.write_text(json.dumps(probe_config(config, socks, proxy, target)))
                stack.enter_context(running(["sing-box", "run", "-c", path], socks))
                return proxy

            original_port = create_client()
            original, original_peer = connect(original_port)
            original.sendall(payload)
            assert original_peer.makefile("rb").read(len(payload)) == payload
            rows = admin.get("/ssm/server/v1/users").raise_for_status().json()["users"]
            carol = next(row["identity_ref"] for row in rows if row["username"] == "carol")
            deadline = time.monotonic() + 7
            while True:
                sample = admin.get("/ssm/status").raise_for_status().json()["user_connections"]
                if sample["counts"].get(carol) == 1:
                    break
                assert time.monotonic() < deadline
                time.sleep(0.1)
            form = {"username": "carol", "identity_ref": carol}
            deleted = admin.post("/ssm/delete", timeout=16, data=form).raise_for_status().json()
            assert deleted["deleted"] == "carol" and deleted["authentication"] == "removed"
            assert deleted["termination"] == {"result": "gone", "targets": 1, "remaining": 0, "new": 0}
            expect_closed(original)
            replacement, replacement_peer = connect(create_client())
            with socket.create_connection((HOST, original_port), 4) as denied:
                denied.sendall(b"deleted credential")
                ready, _, _ = select.select([listener, denied], [], [], 4)
                assert ready == [denied]
                expect_closed(denied)
            for sender, receiver in ((replacement, replacement_peer), (bob, bob_peer)):
                sender.sendall(payload)
                assert receiver.makefile("rb").read(len(payload)) == payload
            replacement.close()
            replacement_peer.close()
            ambiguous = admin.post("/ssm/delete", data={"username": "carol"}).raise_for_status().json()
            assert ambiguous["termination"]["result"] == "stale"

            # A conflicting live key must suppress even the surviving transfer.
            with httpx.Client(trust_env=False) as live:
                live.delete(users + "/bob").raise_for_status()
                live.post(users, json={"username": "bob", "uPSK": "b" * 24}).raise_for_status()
                disputed = expect(1, None)
                assert disputed["rates"][refs["bob"]] is None and refs["bob"] not in disputed["last_activity"]
                if page is not None:
                    assert page.reload().ok
                    row = page.locator("details.user").filter(has=page.locator(".identity b", has_text="bob"))
                    row.get_by_text("Identity mismatch").wait_for()
                    assert row.locator("[data-upload-rate]").text_content() == "—"
                    assert row.locator("[data-download-rate]").text_content() == "—"
                live.delete(users + "/bob").raise_for_status()

            old_ref = refs["bob"]
            admin.post("/ssm/delete", data={"username": "bob"}).raise_for_status()
            admin.post("/ssm/create", data={"username": "bob"}).raise_for_status()
            rows = admin.get("/ssm/server/v1/users").raise_for_status().json()["users"]
            replacement = next(row for row in rows if row["username"] == "bob")
            refs["bob"] = replacement["identity_ref"]
            assert refs["bob"] != old_ref and replacement["ambiguous"] and replacement["last_activity"] is None
            bob.sendall(payload)
            assert bob_peer.makefile("rb").read(len(payload)) == payload
            rebuilt = expect(1, None)
            assert old_ref not in rebuilt["counts"] and refs["bob"] not in rebuilt["last_activity"]
            assert (admin.post("/ssm/disable", data={"username": "bob", "identity_ref": old_ref}).status_code == 409)
    admin.post("/ssm/delete", data={"username": "bob"}).raise_for_status()

    # Adopt a matching SSM-only user without rotating its credentials or importing Last activity.
    credential = "m" * 20 + "=="
    with httpx.Client(trust_env=False) as live:
        live.post(users, json={"username": "migrating", "uPSK": "m" * 24}).raise_for_status()
    rows = admin.get("/ssm/server/v1/users").raise_for_status().json()["users"]
    legacy = next(row for row in rows if row["username"] == "migrating")
    assert legacy["identity"] == "SSM-only"
    csv = f"name,password,admin,expires_at,disabled,warp_key,warp_ipv6\nmigrating,{credential},false,,false,,\n"
    admin.post("/ssm/import", files={"file": ("users.csv", csv)}).raise_for_status()
    rows = admin.get("/ssm/server/v1/users").raise_for_status().json()["users"]
    adopted = next(row for row in rows if row["username"] == "migrating")
    assert adopted["identity"] == "Matched" and adopted["identity_ref"] != legacy["identity_ref"]
    assert adopted["last_activity"] is None
    admin.get("/c", params={"j": "migrating", "k": credential}).raise_for_status()
    admin.post("/ssm/delete", data={"username": "migrating"}).raise_for_status()


def profile_server(tmp, root, ssm, fastapi_port, native_port):
    api = HERE.parent / "api"
    env = dict(os.environ, APP_INTERNAL_CLIENT_DIR=str(root / "client"),
               APP_INTERNAL_DB_PATH=str(tmp / "users.db"), APP_INTERNAL_SSM_UPSTREAM=f"http://{HOST}:{ssm}",
               SING_BOX_API_ENABLED="true", SING_BOX_API_PORT=str(native_port), APP_INTERNAL_SING_BOX_HOST=HOST,
               APP_INTERNAL_SSM_CACHE_PATH=str(root / "cache/ssm-cache.json"),
               APP_INTERNAL_SING_BOX_SECRET_FILE=str(root / "sing-box-api.secret"),
               APP_HOST="localhost", APP_ADMIN_PASSWORD="test", APP_DEFAULT_DNS_PATH="/", NO_PROXY=HOST)
    env.pop("SING_BOX_USER_ACTIVITY_ENABLED", None)
    env.pop("SING_BOX_CONTROL_ENABLED", None)
    subprocess.run(["alembic", "upgrade", "head"], cwd=api, env=env, check=True)
    return running(["uvicorn", "app.main:app", "--host", HOST, "--port", str(fastapi_port)],
                   fastapi_port, cwd=api, env=env)


def check_proxy(root, socks, ssm, profile, target, *, native_port, admin, api_started):
    def request(host, port=ssm):
        return subprocess.run(["curl", "-s", "--max-time", "4", "--noproxy", "",
                               "--socks5-hostname", f"{HOST}:{socks}",
                               f"http://{host}:{port}/server/v1/"], check=False, capture_output=True)

    public_port, private_port = ports(2, socket.SOCK_DGRAM)
    transfer, controller = ports(2)
    experimental = profile["experimental"]
    clash = experimental["clash_api"]
    assert clash["external_controller"] == "127.0.0.1:9090" and clash["default_mode"] == "Partial"
    assert experimental["cache_file"] == {"enabled": True, "path": "cache.db", "store_dns": True}
    clash["external_controller"] = f"{HOST}:{controller}"
    udp = {"type": "direct", "network": "udp", "listen": HOST, "override_port": ssm}
    client = root / "probe.json"
    config = probe_config(profile, socks, transfer, target)
    config["inbounds"].extend([
        dict(udp, listen_port=public_port, override_address="1.1.1.1"),
        dict(udp, listen_port=private_port, override_address="10.1.2.3"),
    ])
    config["experimental"] = experimental
    config["route"] = {"rules": [{"clash_mode": "Partial", "outbound": config["outbounds"][0]["tag"]}]}
    client.write_text(json.dumps(config))
    with running(["sing-box", "run", "-c", client], socks, also_listening=(controller,), cwd=root / "client"):
        with httpx.Client(base_url=f"http://{HOST}:{controller}", trust_env=False) as control:
            assert control.get("/configs").raise_for_status().json()["mode"] == "Partial"
        assert (root / "client/cache.db").is_file()
        check_udp(public_port, private_port, ssm)
        with socket.create_server((HOST, target)) as listener, socket.create_connection((HOST, transfer), 3) as tcp:
            listener.settimeout(3)
            exchange_tcp(tcp, listener, b"independent Shadowsocks TCP transfer")
        if admin:
            check_status(admin, transfer, target)
            check_user_connections(root, admin, transfer, target, ssm, api_started)
        for host in ("1.1.1.1", "public.test"):
            assert json.loads(request(host).stdout)["apiVersion"] == "v1"
        for host in (HOST, "0.0.0.0", "172.18.0.2", "10.1.2.3", "192.168.1.2",
                     "[::1]", "[::ffff:127.0.0.1]", "[fd00::2]", "[fe80::1]", "loopback.test", "docker.test",
                     "ula.test", "mixed.test"):
            response = request(host)
            assert response.returncode in (52, 56) and not response.stdout, (host, response)
        if native_port:
            for host in (HOST, "loopback.test"):
                response = request(host, native_port)
                assert response.returncode in (52, 56) and not response.stdout, (host, response)
        assert json.loads(request("public.test").stdout)["apiVersion"] == "v1"


@contextmanager
def edit(path):
    config = json.loads(path.read_text())
    yield config
    path.write_text(json.dumps(config))


def make_legacy(server):
    # No private-address rule, old logging default and sing-box's implicit tag
    # for an untagged Shadowsocks inbound in the second position.
    (server / "route.json").write_text('{"route":{"final":"direct-out"}}')
    (server / "log.json").write_text('{"log":{"level":"debug"}}')
    with edit(server / "inbounds.json") as config:
        ss, tls = config["inbounds"]
        del ss["tag"]
        tls["detour"] = "1"
        config["inbounds"] = [tls, ss]
    with edit(server / "services.json") as config:
        config["services"][0]["servers"]["/"] = "1"
    with edit(server / "00-operator.json") as config:
        for rule in config["route"]["rules"]:
            rule["inbound"] = "1"


def exercise(tmp, legacy, handshake_port):
    ss, tls, ssm, clash, socks, native, fastapi, target = ports(8)
    defaults = tmp / "defaults"
    root = tmp / "volume"
    root.mkdir()
    for name in ("cache", "server", "client"):
        shutil.copytree(HERE / name, defaults / name)
    server = defaults / "server"

    # Only loopback listeners. A local TLS handshake and static DNS keep the test offline.
    with edit(server / "inbounds.json") as config:
        config["inbounds"][1].update(listen=HOST, handshake={"server_port": handshake_port})
    with edit(server / "services.json") as config:
        config["services"][0].update(listen=HOST, listen_port=ssm)
    with edit(server / "experimental.json") as config:
        config["experimental"]["clash_api"] = {"external_controller": f"{HOST}:{clash}"}
    names = {"docker.test": "172.18.0.2", "loopback.test": HOST, "ula.test": "fd00::2",
             "mixed.test": ["1.1.1.1", HOST], "public.test": "1.1.1.1"}
    (server / "dns.json").write_text(json.dumps({
        "dns": {"servers": [{"type": "hosts", "predefined": names}]}
    }))
    # Route SSM probes and transfer tests to local listeners. Even unroutable
    # test addresses would succeed if the isolation rules failed or ran too late.
    (server / "00-operator.json").write_text(json.dumps({"route": {"rules": [{
        "inbound": "shadowsocks", "outbound": "direct-out", "override_address": HOST,
        "port": port, "override_port": port,
    } for port in (ssm, target)]}}))

    env = dict(os.environ, TMPDIR=str(tmp), SING_BOX_ROOT=str(root), SING_BOX_DEFAULTS=str(defaults),
               PUBLIC_IP=HOST, SHADOWSOCKS_PORT=str(ss), SHADOWTLS_PORT=str(tls),
               SHADOWSOCKS_PASSWORD="AAAAAAAAAAAAAAAAAAAAAA==", SHADOWTLS_SNI=HOST,
               SHADOWTLS_PASSWORD="test")
    users = f"http://{HOST}:{ssm}/server/v1/users"
    curl = ["curl", "-fsS", "--max-time", "5", "--noproxy", "*"]
    cache = root / "cache/ssm-cache.json"
    secret_file = root / "sing-box-api.secret"
    secret = None
    saved = None
    # Scenario, native service requested, expected fallback warning.
    scenarios = [("enabled", True, b""), ("repeat", True, b"")]
    if legacy:
        scenarios.insert(0, ("before-upgrade", False, b""))
    else:
        scenarios.extend([
            ("disabled", False, b""),
            ("collision", True, b"listener startup failed"),
            ("malformed", True, b"missing or invalid credential"),
            ("missing", True, b"missing or invalid credential"),
        ])
    old_secret = None
    with (profile_server(tmp, root, ssm, fastapi, native) as (api_log, _),
          httpx.Client(base_url=f"http://{HOST}:{fastapi}", auth=("admin", "test"), trust_env=False) as admin):
        api_started = time.monotonic()
        for boot, (scenario, enabled, warning) in enumerate(scenarios):
            if scenario == "enabled" and legacy:
                # Poll with a valid credential while the proxy is still stopped.
                assert next_status(admin, state="Unavailable")["observed_at"] is None
                make_legacy(root / "server")
                # A pre-upgrade volume has no native credentials or initialization marker.
                secret_file.unlink()
                (root / ".sing-box-api-initialized").unlink()
            before = {p: p.read_bytes() for p in (root / "server").glob("*.json")}
            digest = hashlib.sha256(cache.read_bytes()).hexdigest() if boot else None
            if boot:
                env.update(SHADOWTLS_PASSWORD="changed", SHADOWSOCKS_PORT="1", SHADOWTLS_PORT="2")
            if scenario == "malformed":
                secret_file.write_text("x" * 64)
            if scenario == "missing":
                secret_file.unlink()
            env["SING_BOX_API_ENABLED"] = "true" if enabled else "false"
            restricted = scenario != "before-upgrade"
            if restricted:
                env.pop("SING_BOX_DISABLE_MULTIPLEX", None)
            else:
                env["SING_BOX_DISABLE_MULTIPLEX"] = "false"
            live = enabled and not warning
            with ExitStack() as stack:
                env["SING_BOX_API_PORT"] = str(native)
                if scenario == "collision":
                    # The previous peer may still have connections in TIME_WAIT.
                    blocker = stack.enter_context(socket.socket())
                    blocker.bind((HOST, 0))
                    env["SING_BOX_API_PORT"] = str(blocker.getsockname()[1])
                # On a real bind failure 1.14.2 briefly opens SSM before reporting the failure.
                log, server_process = stack.enter_context(running(
                    ["sh", HERE / "entrypoint.sh"], ssm, wait_for=warning, env=env, start_new_session=True))
                with socket.socket() as sock:
                    assert sock.connect_ex((HOST, clash)) != 0, "legacy server controller still listening"
                if scenario == "enabled":
                    secret = secret_file.read_text()
                if live:
                    assert secret_file.read_text() == secret
                    check_api(native, accepted=secret, rejected=old_secret or "wrong")
                    if scenario == "repeat" or legacy:
                        restored = next_status(admin, timeout=65)
                        assert restored["upload_bytes_per_second"] is restored["download_bytes_per_second"] is None
                        assert 0 <= restored["uptime_seconds"] < 65
                else:
                    with socket.socket() as sock:
                        assert sock.connect_ex((HOST, int(env["SING_BOX_API_PORT"]))) != 0
                if scenario == "disabled":
                    check_unsupported_peer(admin, native)
                if scenario == "missing":
                    assert not secret_file.exists()
                if scenario == "malformed":
                    assert secret_file.read_text() == "x" * 64
                if not boot:
                    subprocess.run([*curl, users, "--json", json.dumps(USER)], check=True)
                else:
                    assert all(p.read_bytes() == data for p, data in before.items())
                    boots = (root / "cache/ssm-boots").read_text().splitlines()
                    assert len(boots) == boot + 1 and boots[-1] == digest
                    assert json.loads(subprocess.check_output([*curl, users + "/alice"])) == saved
                profile = subprocess.check_output([*curl, f"http://{HOST}:{fastapi}/c?j=alice&k={PSK}"])
                if scenario == "enabled" and not legacy:
                    check_udp_control(root, admin, target)
                check_proxy(root, socks, ssm, json.loads(profile), target, native_port=native if live else None,
                            admin=admin if scenario == "enabled" else None, api_started=api_started)
                check_multiplex(root, json.loads(profile), target, expect_acceptance=not restricted)
                saved = json.loads(subprocess.check_output([*curl, users + "/alice"]))
                assert saved["uplinkBytes"] > 0
                if scenario == "enabled":
                    audit = log_contents(api_log)
                    assert b'reason=manual targets=1 result=gone' in audit
                    assert b'reason=disable targets=1 result=gone' in audit
                    assert b'reason=expiry targets=1 result=gone' in audit and b"/ssm/expiry" not in audit
                    assert b"/ssm/disconnect" not in audit and b"/ssm/disable" not in audit and b"private-test-id" not in audit
                    assert f"http://{HOST}:{ssm}/server/v1/users/bob".encode() not in audit
                    old_secret = secret
                    if legacy:
                        rotate(env)
                    else:
                        stall_and_rotate(admin, server_process, env)
                    secret = secret_file.read_text()
                    assert secret != old_secret
                    check_api(native, accepted=old_secret, rejected=secret)
                logs = log_contents(log)
                snapshot = admin.get("/ssm/status").raise_for_status().content
                csv = admin.get("/ssm/export").raise_for_status().content
                stored = (tmp / "users.db").read_bytes()
                for key in (secret, old_secret):
                    if key:
                        assert key.encode() not in profile + logs + log_contents(api_log) + snapshot + csv + stored
                assert b"1.1.1.1" not in snapshot + csv + stored + log_contents(api_log)
                assert (b"warning: native API disabled" in logs) == bool(warning)
                if scenario == scenarios[-1][0]:
                    # A reload must record the flushed checkpoint before the new server accepts requests.
                    # The final scenario exercises fallback on a fresh volume and native on a legacy one.
                    boot_log = root / "cache/ssm-boots"
                    server_process.send_signal(signal.SIGHUP)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        boots = boot_log.read_text().splitlines()
                        if len(boots) == boot + 2:
                            response = subprocess.run([*curl, users + "/alice"], check=False, capture_output=True)
                            if response.returncode == 0:
                                assert json.loads(response.stdout) == saved
                                assert boots[-1] == hashlib.sha256(cache.read_bytes()).hexdigest()
                                break
                        time.sleep(0.05)
                    else:
                        raise AssertionError("sing-box did not reload with a new SSM checkpoint")
            if scenario == "repeat" or (legacy and scenario == "enabled"):
                next_status(admin, state="Unavailable")

    if legacy:
        # A mandatory listener failing to start must still fail the container.
        # Reuse the port after the transfer clients close, even with sockets in TIME_WAIT.
        with socket.create_server((HOST, tls)):
            result = subprocess.run(["sh", HERE / "entrypoint.sh"], env=env, check=False, capture_output=True, timeout=5)
            assert result.returncode != 0 and b"address already in use" in result.stderr
            assert b"native API disabled" not in result.stderr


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
        (handshake_port,) = ports(1)
        with running(["openssl", "s_server", "-accept", f"{HOST}:{handshake_port}", "-quiet",
                      "-key", base / "key", "-cert", base / "cert", "-www"], handshake_port):
            for legacy in (False, True):
                tmp = base / ("legacy" if legacy else "fresh")
                tmp.mkdir()
                exercise(tmp, legacy, handshake_port)
                print(f"isolation.test: {tmp.name} ok")
