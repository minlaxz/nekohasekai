"""Live instance status through the admin HTTP surface."""

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, Queue
from threading import Event

import grpc
import pytest
from fastapi.testclient import TestClient
from google.protobuf.empty_pb2 import Empty as EmptyReply

from app import auth, main
from app.main import app
from app.native import started_service_pb2 as pb
from app.native import started_service_pb2_grpc as rpc

STATUS = "/ssm/status"
ADMIN = ("admin", "secret")
ORIGIN = "https://vpn.example"


@pytest.fixture(autouse=True)
def opt_out(monkeypatch):
    monkeypatch.setenv("SING_BOX_API_ENABLED", "false")
    monkeypatch.setenv("SING_BOX_USER_ACTIVITY_ENABLED", "false")


@pytest.fixture
def browser(monkeypatch, user_store, fake_ssm):
    monkeypatch.setenv("APP_HOST", "vpn.example")
    monkeypatch.setenv("APP_ADMIN_PASSWORD", "secret")
    monkeypatch.delenv("APP_ADMIN_USER", raising=False)
    user_store.add(name="alice", password="a" * 20 + "==", admin=True)
    with TestClient(app, base_url=ORIGIN) as client:
        yield client


def test_status_requires_admin_and_same_origin_even_for_allowed_cors_origins(browser, monkeypatch):
    assert browser.get(STATUS).status_code == 401
    assert browser.get(STATUS, auth=("alice", "a" * 20 + "==")).status_code == 401
    assert browser.get(STATUS, auth=ADMIN, headers={"Origin": "http://localhost:8080"}).status_code == 403
    assert browser.get(STATUS, auth=ADMIN, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    automation = browser.get(STATUS, auth=ADMIN)
    assert automation.status_code == 200
    assert automation.headers["cache-control"] == "no-store"
    assert automation.json() == {
        "availability": "Disabled", "observed_at": None, "open_connections": None,
        "memory_bytes": None, "uptime_seconds": None,
        "user_connections": {"availability": "Disabled", "observed_at": None, "counts": {}, "rates": {},
                             "complete": False, "last_activity": {}, "traffic_after_revocation": [], "disconnect_tokens": {}},
        "upload_bytes_per_second": None, "download_bytes_per_second": None,
    }

    browser.post("/ssm/login", headers={"Origin": ORIGIN},
                 data={"username": "admin", "password": "secret"}, follow_redirects=False)
    assert browser.get(STATUS, headers={"Origin": "http://localhost:8080"}).status_code == 403
    assert browser.get(STATUS).status_code == 403
    headers = {"Sec-Fetch-Site": "same-origin"}
    assert browser.get(STATUS, headers=headers).json() == automation.json()
    expires = auth.time.time() + auth.SESSION_SECONDS + 1
    monkeypatch.setattr(auth.time, "time", lambda: expires)
    assert browser.get(STATUS, headers=headers).status_code == 401


@pytest.mark.parametrize("headers", [
    {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
    {"Origin": "https://elsewhere.example", "Sec-Fetch-Site": "same-origin"},
])
def test_admin_session_rejects_conflicting_origin_evidence(browser, headers):
    login = browser.post("/ssm/login", headers={"Origin": ORIGIN},
                         data={"username": "admin", "password": "secret"}, follow_redirects=False)
    assert login.status_code == 303
    assert browser.get(STATUS, headers=headers).status_code == 403
    assert browser.post("/ssm/logout", headers=headers, follow_redirects=False).status_code == 403
    # A rejected logout must leave the original session intact.
    assert browser.get(STATUS, headers={"Origin": ORIGIN}).status_code == 200


class NativeService(rpc.StartedServiceServicer):
    """Control the native client through the pinned RPCs on a loopback peer."""

    def __init__(self):
        self.started = int(time.time() * 1000) - 75_000
        self.version = 4
        self.core = "1.14.2"
        self.supports_status = True
        self.error = None
        self.secret = "a" * 64
        self.attempts = Queue()
        self.frames = Queue()
        self.batches = Queue()
        self.closes = Queue()
        self.close_errors = {}
        self.close_gate = Event()
        self.close_gate.set()
        self.probe_started = Event()
        self.probe_gate = Event()
        self.probe_gate.set()
        self.connection_subscriptions = 0
        self.connections_closed = Event()
        self.subscriptions = 0
        self.closed = Event()

    def GetVersion(self, request, context):
        self.attempts.put(time.monotonic())
        if dict(context.invocation_metadata()).get("authorization") != f"Bearer {self.secret}":
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "invalid authorization")
        if self.error:
            context.abort(grpc.StatusCode.UNAVAILABLE, self.error)
        return pb.Version(apiVersion=self.version, version=self.core)

    def GetStartedAt(self, request, context):
        self.probe_started.set()
        self.probe_gate.wait(3)
        return pb.StartedAt(startedAt=self.started)

    def CloseConnection(self, request, context):
        assert dict(context.invocation_metadata())["authorization"] == f"Bearer {self.secret}"
        assert context.time_remaining() <= 2.1
        self.closes.put(request.id)
        self.close_gate.wait(3)
        if request.id in self.close_errors:
            context.abort(self.close_errors[request.id], "private-native-error")
        return EmptyReply()

    def SubscribeConnections(self, request, context):
        self.connection_subscriptions += 1
        context.add_callback(self.connections_closed.set)
        while context.is_active():
            try:
                batch = self.batches.get_nowait()
            except Empty:
                time.sleep(0.01)
                continue
            if batch is None:
                return
            yield batch

    def SubscribeStatus(self, request, context):
        if not self.supports_status:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, "unknown method")
        self.subscriptions += 1
        context.add_callback(self.closed.set)
        while context.is_active():
            frame = self.frames.get()
            if frame is None:
                return
            yield frame


@pytest.fixture
def native(monkeypatch, tmp_path):
    peer = NativeService()
    with ThreadPoolExecutor(max_workers=14) as pool:
        server = grpc.server(pool)
        rpc.add_StartedServiceServicer_to_server(peer, server)
        port = server.add_insecure_port("127.0.0.1:0")
        secret = tmp_path / "sing-box-api.secret"
        secret.write_text("a" * 64)
        secret.chmod(0o600)
        monkeypatch.delenv("SING_BOX_API_ENABLED")
        monkeypatch.setenv("SING_BOX_API_PORT", str(port))
        monkeypatch.setenv("APP_INTERNAL_SING_BOX_HOST", "127.0.0.1")
        monkeypatch.setenv("APP_INTERNAL_SING_BOX_SECRET_FILE", str(secret))
        server.start()
        try:
            yield peer
        finally:
            server.stop(0).wait()
            for _ in range(peer.connection_subscriptions):
                peer.batches.put(None)
            for _ in range(peer.subscriptions):
                peer.frames.put(None)


def wait_for_snapshot(browser, availability, *, after=None, users=False):
    deadline = time.monotonic() + 4
    while True:
        result = browser.get(STATUS, auth=ADMIN).raise_for_status().json()
        if users:
            result = result["user_connections"]
        if result["availability"] == availability and (after is None or result["observed_at"] != after):
            return result
        assert time.monotonic() < deadline, result
        time.sleep(0.01)


def test_tabs_share_one_observation_independent_of_accounting(native, browser, fake_ssm):
    assert native.subscriptions == 0
    fake_ssm.down = True
    assert browser.get(STATUS, auth=ADMIN).json()["availability"] == "Connecting"
    native.frames.put(pb.Status(connectionsIn=7, connectionsOut=11, memory=12345678,
                                trafficAvailable=True, uplinkTotal=99999))
    first = wait_for_snapshot(browser, "Live")
    observed = datetime.fromisoformat(first["observed_at"])
    assert observed.tzinfo == UTC
    assert first == {
        "availability": "Live", "observed_at": first["observed_at"], "open_connections": 7,
        "upload_bytes_per_second": None, "download_bytes_per_second": None,
        "user_connections": {"availability": "Disabled", "observed_at": None, "counts": {}, "rates": {},
                             "complete": False, "last_activity": {}, "traffic_after_revocation": [], "disconnect_tokens": {}},
        "memory_bytes": 12345678, "uptime_seconds": int(observed.timestamp() - native.started / 1000),
    }
    assert browser.get(STATUS, auth=ADMIN).json() == first
    assert native.subscriptions == 1


def test_unsupported_api_leaves_accounting_available(native, browser, fake_ssm):
    native.version = 5
    fake_ssm.stats_rows = [{"username": "alice", "tcpSessions": 3, "udpSessions": 2, "downlinkBytes": 1024}]
    result = wait_for_snapshot(browser, "Incompatible")
    assert result["observed_at"] is None
    assert native.subscriptions == 0
    page = browser.get(auth.OVERVIEW, auth=ADMIN, headers={"Accept": "text/html"})
    assert page.status_code == 200
    assert "3 TCP &middot; 2 UDP" in page.text and "1.00 <em>KB</em>" in page.text
    assert page.text.index("sing-box status") < page.text.index("Total traffic")
    for label in ("Pause updates", "Download", "Upload", "Last 60 seconds",
                  "Open connections", "packet flows", "Process RSS", "Service uptime", "Cumulative sessions"):
        assert label in page.text


@pytest.mark.parametrize("tracking, expected", [(False, None), (True, 0)])
def test_missing_readings_are_distinct_from_zero_connections(native, browser, tracking, expected):
    native.started = 0
    native.frames.put(pb.Status(trafficAvailable=tracking))
    sample = wait_for_snapshot(browser, "Live")
    assert sample["open_connections"] == expected
    assert sample["memory_bytes"] is None
    assert sample["uptime_seconds"] is None


def test_idle_stream_stops_even_when_the_peer_stalls(native, browser, monkeypatch):
    from app import status

    monkeypatch.setattr(status, "IDLE_SECONDS", 0.25)
    native.frames.put(pb.Status(memory=1234))
    wait_for_snapshot(browser, "Live")
    assert native.closed.wait(2)
    assert browser.get(STATUS, auth=ADMIN).json()["availability"] == "Connecting"


def test_stalled_stream_does_not_keep_showing_live_values(native, browser, monkeypatch):
    from app import status

    monkeypatch.setattr(status, "STALE_SECONDS", 0.1)
    monkeypatch.setattr(status, "FRAME_TIMEOUT", 0.5)
    native.frames.put(pb.Status(memory=1234))
    live = wait_for_snapshot(browser, "Live")
    stale = wait_for_snapshot(browser, "Stale")
    assert stale["memory_bytes"] is None
    lost = wait_for_snapshot(browser, "Unavailable")
    assert lost["observed_at"] == live["observed_at"]
    assert lost["memory_bytes"] is None


def test_native_errors_stay_private(native, browser, caplog):
    native.error = "private-peer:9091 authorization Bearer " + "a" * 64
    result = wait_for_snapshot(browser, "Unavailable")
    for sensitive in ("private-peer", "9091", "a" * 64):
        assert sensitive not in str(result) + caplog.text


@pytest.fixture
def traffic(native, browser, monkeypatch):
    now = 100.0
    observed = None
    monkeypatch.setattr("app.status.monotonic", lambda: now)

    def sample(up, down, *, elapsed=2, available=True):
        nonlocal now, observed
        now += elapsed
        native.frames.put(pb.Status(trafficAvailable=available, uplinkTotal=up, downlinkTotal=down,
                                    uplink=9876, downlink=5432))
        result = wait_for_snapshot(browser, "Live", after=observed)
        observed = result["observed_at"]
        return result["upload_bytes_per_second"], result["download_bytes_per_second"]

    return sample


def test_client_rates_use_elapsed_time_and_preserve_idle_zero(traffic):
    assert traffic(100, 200) == (None, None)
    assert traffic(350, 1200, elapsed=2.5) == (100, 400)
    assert traffic(350, 1200) == (0, 0)


@pytest.mark.parametrize("up, down, elapsed", [(99, 500, 2), (500, 99, 2), (500, 500, 4)])
def test_either_counter_decrease_or_missed_frame_resets_both_rates(traffic, up, down, elapsed):
    assert traffic(100, 100) == (None, None)
    assert traffic(up, down, elapsed=elapsed) == (None, None)
    assert traffic(up + 40, down + 10) == (20, 5)


def test_missing_traffic_breaks_the_pair(traffic):
    assert traffic(100, 100) == (None, None)
    assert traffic(110, 140, available=False) == (None, None)
    assert traffic(150, 220) == (None, None)
    assert traffic(150, 221) == (0, 0.5)


def test_new_subscription_after_restart_starts_without_rates(native, traffic, monkeypatch):
    monkeypatch.setattr("app.status.IDLE_SECONDS", 0.25)
    assert traffic(100, 100) == (None, None)
    assert traffic(200, 300) == (50, 100)
    assert native.closed.wait(2)
    native.frames.put(None)  # Release the old stream's blocked producer.
    native.started += 60_000
    assert traffic(400, 500) == (None, None)
    assert traffic(420, 600) == (10, 50)


@pytest.mark.parametrize("problem", ["missing", "malformed", "permissions", "rejected", "port"])
def test_invalid_configuration_is_distinct_from_an_outage(native, browser, tmp_path, monkeypatch, caplog, problem):
    secret = tmp_path / "sing-box-api.secret"
    if problem == "missing":
        secret.unlink()
    elif problem == "malformed":
        secret.write_text("x" * 64)
    elif problem == "permissions":
        secret.chmod(0o644)
    elif problem == "rejected":
        native.secret = "b" * 64
    else:
        monkeypatch.setenv("SING_BOX_API_PORT", "99999")
    result = wait_for_snapshot(browser, "Misconfigured")
    assert result["observed_at"] is None
    assert native.subscriptions == 0
    assert "a" * 64 not in str(result) + caplog.text


def test_api_v4_requires_the_status_rpc_and_records_only_safe_version_info(native, browser, caplog):
    native.supports_status = False
    native.core = "1.14.3"
    with caplog.at_level(logging.INFO):
        result = wait_for_snapshot(browser, "Incompatible")
    assert "1.14.3" in caplog.text
    assert "1.14.3" not in str(result)
    assert result["open_connections"] is None


def test_terminated_stream_reconnects_with_new_credential_and_instance(native, browser, tmp_path):
    native.frames.put(pb.Status(trafficAvailable=True, uplinkTotal=100, connectionsIn=4))
    live = wait_for_snapshot(browser, "Live")
    native.frames.put(None)
    lost = wait_for_snapshot(browser, "Unavailable")
    assert lost["observed_at"] == live["observed_at"]
    assert lost["open_connections"] is None
    native.secret = "b" * 64
    (tmp_path / "sing-box-api.secret").write_text(native.secret)
    native.started = int(time.time() * 1000)
    native.frames.put(pb.Status(trafficAvailable=True, uplinkTotal=300, connectionsIn=1))
    restored = wait_for_snapshot(browser, "Live", after=live["observed_at"])
    assert restored["open_connections"] == 1
    assert restored["upload_bytes_per_second"] is restored["download_bytes_per_second"] is None
    assert 0 <= restored["uptime_seconds"] < 4
    assert native.subscriptions == 2


def test_first_frame_can_stall_and_recover_without_an_observation(native, browser, monkeypatch):
    monkeypatch.setattr("app.status.STALE_SECONDS", 0.1)
    monkeypatch.setattr("app.status.FRAME_TIMEOUT", 0.5)
    assert browser.get(STATUS, auth=ADMIN).json()["availability"] == "Connecting"
    assert wait_for_snapshot(browser, "Stale")["observed_at"] is None
    assert wait_for_snapshot(browser, "Unavailable")["observed_at"] is None
    assert native.closed.wait(1)
    native.frames.put(None)
    native.frames.put(pb.Status(memory=1234))
    assert wait_for_snapshot(browser, "Live")["memory_bytes"] == 1234


@pytest.mark.parametrize("fault", ["Incompatible", "Misconfigured"])
def test_repaired_peer_recovers_without_restarting_fastapi(native, browser, monkeypatch, caplog, fault):
    monkeypatch.setattr("app.status.SLOW_RETRY_SECONDS", 0.3)
    native.core = "private-peer " + native.secret
    if fault == "Incompatible":
        native.version = 5
    else:
        native.secret = "c" * 64
    with caplog.at_level(logging.INFO, logger="app.native"):
        wait_for_snapshot(browser, fault)
        native.secret = "a" * 64
        native.version = 4
        native.core = "1.14.4"
        native.frames.put(pb.Status(memory=5678))
        assert wait_for_snapshot(browser, "Live")["memory_bytes"] == 5678
    assert "private-peer" not in caplog.text and native.secret not in caplog.text
    assert native.subscriptions == 1


def test_proxy_starting_late_does_not_block_account_operations(native, browser, monkeypatch):
    native.error = "not ready"
    wait_for_snapshot(browser, "Unavailable")
    template = main.load_template(str(Path(__file__).resolve().parents[2] / "scaffolds/client"))
    monkeypatch.setattr(main, "load_template", lambda: template)
    created = browser.post("/ssm/create", data={"username": "bob"}, auth=ADMIN).raise_for_status().json()
    profile = browser.get("/c", params={"j": "bob", "k": created["uPSK"], "dp": "/q"})
    assert profile.status_code == 200
    assert native.secret not in profile.text
    assert browser.post("/ssm/disable", data={"username": "bob"}, auth=ADMIN).status_code == 200
    native.error = None
    native.frames.put(pb.Status(memory=5678))
    assert wait_for_snapshot(browser, "Live")["memory_bytes"] == 5678


def test_transient_outage_backs_off_without_repeated_warnings(native, browser, caplog):
    native.error = "not ready"
    wait_for_snapshot(browser, "Unavailable")
    first = native.attempts.get(timeout=1)
    second = native.attempts.get(timeout=2)
    third = native.attempts.get(timeout=3)
    assert 0.8 <= second - first < 1.6
    assert 1.6 <= third - second < 3
    assert browser.get(STATUS, auth=ADMIN).json()["availability"] == "Unavailable"
    assert caplog.text.count("Live sing-box status") == 1


def test_repaired_peer_with_silent_stream_no_longer_reports_a_bad_credential(native, browser, monkeypatch):
    monkeypatch.setattr("app.status.SLOW_RETRY_SECONDS", 0.25)
    monkeypatch.setattr("app.status.STALE_SECONDS", 0.15)
    native.secret = "b" * 64
    wait_for_snapshot(browser, "Misconfigured")
    native.secret = "a" * 64
    wait_for_snapshot(browser, "Connecting")
    assert wait_for_snapshot(browser, "Stale")["observed_at"] is None
    native.frames.put(pb.Status(memory=5678))
    assert wait_for_snapshot(browser, "Live")["memory_bytes"] == 5678


@pytest.fixture
def connections(native, tmp_path, monkeypatch):
    monkeypatch.delenv("SING_BOX_USER_ACTIVITY_ENABLED")
    (tmp_path / "sing-box-api.inbound").write_text('"shadowsocks"')
    return native


def directory(browser):
    rows = browser.get(auth.OVERVIEW, auth=ADMIN).raise_for_status().json()["users"]
    return {row["username"]: row["identity_ref"] for row in rows}


def wait_for_users(browser, state="Live", *, after=None):
    return wait_for_snapshot(browser, state, after=after, users=True)


def opened(key, name="alice", inbound="shadowsocks", kind="shadowsocks", closed=0):
    return pb.ConnectionEvent(id=key, connection=pb.Connection(
        id=key, inbound=inbound, inboundType=kind, user=name, closedAt=closed))


def test_directory_estimates_each_users_speed_from_new_bytes(connections, browser, fake_ssm):
    fake_ssm.users["guest"] = {"username": "guest", "uPSK": "b" * 24}
    refs = directory(browser)
    alice, guest = refs["alice"], refs["guest"]
    existing = opened("existing")
    existing.connection.uplinkTotal = 1000
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[existing, opened("history", closed=1)]))
    first = wait_for_users(browser)
    assert first["rates"] == {alice: None, guest: None}

    upload = pb.ConnectionEvent(id="existing", type=pb.CONNECTION_EVENT_UPDATE, uplinkDelta=800)
    close = pb.ConnectionEvent(id="existing", type=pb.CONNECTION_EVENT_CLOSED)
    close.connection.uplinkTotal = 2000
    close.connection.downlinkTotal = 400
    quick = opened("quick", "guest")
    quick.connection.downlinkTotal = 600
    guest_close = pb.ConnectionEvent(id="quick", type=pb.CONNECTION_EVENT_CLOSED, downlinkDelta=400)
    history = opened("history")
    history.connection.uplinkTotal = 9000
    connections.batches.put(pb.ConnectionEvents(events=[upload, upload]))
    connections.batches.put(pb.ConnectionEvents(events=[history, quick, guest_close, guest_close, close]))
    connections.batches.put(pb.ConnectionEvents(events=[quick, guest_close]))
    second = wait_for_users(browser, after=first["observed_at"])
    assert second["counts"] == {alice: 0, guest: 0}
    assert second["rates"][alice]["upload_bytes_per_second"] == pytest.approx(500, rel=0.15)
    assert second["rates"][alice]["download_bytes_per_second"] == pytest.approx(200, rel=0.15)
    assert second["rates"][guest]["upload_bytes_per_second"] == 0
    assert second["rates"][guest]["download_bytes_per_second"] == pytest.approx(500, rel=0.15)

    quiet = wait_for_users(browser, after=second["observed_at"])
    assert quiet["rates"][alice] == quiet["rates"][guest] == {
        "upload_bytes_per_second": 0, "download_bytes_per_second": 0,
    }


@pytest.mark.parametrize("revoke", ["disable", "expiry"])
def test_surviving_bytes_update_activity_and_warn_only_after_revocation(
        connections, browser, fake_ssm, user_store, revoke):
    browser.post("/ssm/create", auth=ADMIN, data={"username": "bob"}).raise_for_status()
    fake_ssm.stats_rows = [{"username": "bob", "uplinkBytes": 250, "downlinkBytes": 70}]
    ref = directory(browser)["bob"]
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor", "bob"), opened("ended", "bob")]))
    first = wait_for_users(browser)
    assert ref not in first["last_activity"]
    update = pb.ConnectionEvent(id="survivor", type=pb.CONNECTION_EVENT_UPDATE, uplinkDelta=1000)
    connections.batches.put(pb.ConnectionEvents(events=[update]))
    active = wait_for_users(browser, after=first["observed_at"])
    original = active["last_activity"][ref]
    assert active["traffic_after_revocation"] == []
    assert user_store.get("bob")["last_activity"] is None  # scheduled persistence, not one write per sample
    rows = browser.get(auth.OVERVIEW, auth=ADMIN).raise_for_status().json()["users"]
    bob = next(row for row in rows if row["username"] == "bob")
    assert bob["last_activity"] == original and bob["uplinkBytes"] == 250

    closed_at = int(time.time() * 1000) - 1
    browser.post(f"/ssm/{revoke}", auth=ADMIN, data={
        "username": "bob", "expires_at": "2000-01-01T00:00:00Z",
    }).raise_for_status()
    assert "bob" not in fake_ssm.users
    # The upstream tick after revocation may still report bytes from before it.
    connections.batches.put(pb.ConnectionEvents(events=[update]))
    overlap = wait_for_users(browser, after=active["observed_at"])
    assert overlap["counts"][ref] == 2 and overlap["last_activity"][ref] > original
    assert overlap["traffic_after_revocation"] == []
    idle = wait_for_users(browser, after=overlap["observed_at"])
    assert idle["rates"][ref]["upload_bytes_per_second"] == 0
    assert idle["last_activity"][ref] == overlap["last_activity"][ref]
    assert idle["traffic_after_revocation"] == []

    delayed = opened("ended", "bob", closed=closed_at)
    delayed.connection.uplinkTotal = 500
    connections.batches.put(pb.ConnectionEvents(events=[delayed]))
    closed = wait_for_users(browser, after=idle["observed_at"])
    assert closed["counts"][ref] == 1 and closed["rates"][ref]["upload_bytes_per_second"] > 0
    assert closed["traffic_after_revocation"] == []
    assert closed["last_activity"][ref] == idle["last_activity"][ref]

    connections.batches.put(pb.ConnectionEvents(events=[update]))
    surviving = wait_for_users(browser, after=closed["observed_at"])
    assert surviving["rates"][ref]["upload_bytes_per_second"] > 0
    assert surviving["last_activity"][ref] > idle["last_activity"][ref]
    assert surviving["traffic_after_revocation"] == [ref]
    endpoint, fields = ("enable", {}) if revoke == "disable" else ("renew", {"months": 1})
    browser.post(f"/ssm/{endpoint}", auth=ADMIN, data={"username": "bob", **fields}).raise_for_status()
    restored = wait_for_users(browser, after=surviving["observed_at"])
    assert restored["last_activity"][ref] == surviving["last_activity"][ref]
    assert restored["traffic_after_revocation"] == []


def test_first_publication_keeps_activity_from_a_closed_flow(connections, browser, fake_ssm, monkeypatch):
    ref = directory(browser)["alice"]
    list_users = fake_ssm.list_users
    reading, release = Event(), Event()

    async def delayed_membership():
        reading.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return await list_users()

    monkeypatch.setattr(fake_ssm, "list_users", delayed_membership)
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("fast")]))
    wait_for_users(browser, "Connecting")
    try:
        assert reading.wait(2)
        close = opened("fast", closed=int(time.time() * 1000))
        close.type = pb.CONNECTION_EVENT_CLOSED
        close.connection.uplinkTotal = 2048
        connections.batches.put(pb.ConnectionEvents(events=[close]))
        time.sleep(0.15)  # let the native stream deliver the close while membership is blocked
    finally:
        release.set()
    first = wait_for_users(browser)
    assert first["counts"] == {ref: 0} and first["rates"] == {ref: None}
    assert first["last_activity"].keys() == {ref}


def test_directory_counts_only_open_authenticated_connections(connections, browser, fake_ssm, caplog):
    fake_ssm.users["Alice"] = {"username": "Alice", "uPSK": "b" * 24}
    refs = directory(browser)
    assert connections.connection_subscriptions == 0
    assert wait_for_users(browser, "Connecting")["counts"] == {}
    private = opened("private-flow")
    # Wire fields 6, 7, 8 and 22 from the pinned native Connection. The reduced
    # client schema deliberately leaves these metadata fields unknown.
    private.connection.MergeFromString(
        b"\x32\x09192.0.2.1\x3a\x09192.0.2.2\x42\x0cprivate.test\xb2\x01\x0b\x22\x09/bin/test"
    )
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[
        private, opened("private-flow"), opened("other-case", "Alice"),
        opened("second", "Alice"), opened("unknown", "ALICE"), opened("closed", closed=123), opened("closed"),
        opened("ignored", inbound="secondary"), opened("wrong-type", kind="mixed"),
    ]))
    first = wait_for_users(browser)
    assert first == {"availability": "Live", "observed_at": first["observed_at"],
                     "counts": {refs["alice"]: 1, refs["Alice"]: 2},
                     "rates": {refs["alice"]: None, refs["Alice"]: None},
                     "complete": True, "last_activity": {}, "traffic_after_revocation": [], "disconnect_tokens": {}}
    assert first["observed_at"]
    response = browser.get(STATUS, auth=ADMIN).text
    for value in ("private-flow", "192.0.2.", "private.test", "/bin/test", "b" * 24):
        assert value not in response + caplog.text
    assert wait_for_users(browser) == first
    assert connections.connection_subscriptions == 1


def test_idle_connections_are_live_then_closes_and_resets_replace_counts(connections, browser, monkeypatch):
    monkeypatch.setattr("app.status.STALE_SECONDS", 2.5)
    ref = directory(browser)["alice"]
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("one"), opened("two")]))
    first = wait_for_users(browser)
    assert first["counts"] == {ref: 2}
    # No status frames or connection events. Only instance liveness advances.
    second = wait_for_users(browser, after=first["observed_at"])
    assert second["counts"] == first["counts"]
    closed = pb.ConnectionEvent(id="one", type=pb.CONNECTION_EVENT_CLOSED)
    connections.batches.put(pb.ConnectionEvents(events=[
        closed, closed, pb.ConnectionEvent(id="missing", type=pb.CONNECTION_EVENT_UPDATE),
        pb.ConnectionEvent(id="one", type=pb.CONNECTION_EVENT_UPDATE),
        opened("three"), pb.ConnectionEvent(id="three", closedAt=123),
    ]))
    third = wait_for_users(browser, after=second["observed_at"])
    assert third["complete"] is False  # Missing close totals leave the byte observation incomplete.
    assert third["counts"] == {ref: 1}
    assert browser.get(STATUS, auth=ADMIN).json()["availability"] == "Stale"
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("two", closed=999)]))
    assert wait_for_users(browser, after=third["observed_at"])["counts"] == {ref: 0}


def test_connections_survive_revocation_but_never_follow_a_reused_name(
        connections, browser, user_store, fake_ssm):
    user_store.add(name="expired", password="e" * 20 + "==", expires_at="2000-01-01T00:00:00+00:00")
    for name in ("disabled", "reused"):
        browser.post("/ssm/create", auth=ADMIN, data={"username": name}).raise_for_status()
    fake_ssm.users["alice"]["uPSK"] = "conflicting-key"
    user_store.add(name="missing", password="m" * 20 + "==")
    old = directory(browser)
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("flow-" + n, n) for n in old]))
    first = wait_for_users(browser)
    assert first["counts"] == {old["expired"]: 1, old["disabled"]: 1, old["reused"]: 1,
                               old["alice"]: None, old["missing"]: None}
    browser.post("/ssm/disable", auth=ADMIN, data={"username": "disabled"}).raise_for_status()
    browser.post("/ssm/delete", auth=ADMIN, data={"username": "reused"}).raise_for_status()
    browser.post("/ssm/create", auth=ADMIN, data={"username": "reused"}).raise_for_status()
    refs = directory(browser)
    assert refs["reused"] != old["reused"]
    second = wait_for_users(browser, after=first["observed_at"])
    assert second["counts"][refs["disabled"]] == 1
    assert second["counts"][refs["reused"]] is None and old["reused"] not in second["counts"]
    assert second["rates"][refs["reused"]] is None and old["reused"] not in second["rates"]
    assert refs["reused"] not in second["last_activity"] and old["reused"] not in second["last_activity"]
    fake_ssm.down = True
    assert wait_for_users(browser, "Unavailable")["counts"] == {}


def test_restart_requires_a_new_reset_and_connection_failure_does_not_hide_status(connections, browser):
    ref = directory(browser)["alice"]
    connections.frames.put(pb.Status(memory=3456))
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("old")]))
    live = wait_for_users(browser)
    connections.started += 5000
    lost = wait_for_users(browser, "Unavailable")
    assert lost["counts"] == lost["rates"] == {} and lost["observed_at"] == live["observed_at"]
    assert wait_for_snapshot(browser, "Live")["memory_bytes"] == 3456
    assert connections.connections_closed.wait(1)
    wait_for_users(browser, "Connecting")
    connections.batches.put(pb.ConnectionEvents(events=[opened("partial")]))
    assert wait_for_users(browser, "Unavailable")["counts"] == {}
    wait_for_users(browser, "Connecting")
    history = opened("old", closed=1)
    history.connection.uplinkTotal = 2 ** 20
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[history]))
    recovered = wait_for_users(browser)
    assert recovered["counts"] == {ref: 0} and recovered["rates"] == {ref: None}
    quiet = wait_for_users(browser, after=recovered["observed_at"])
    assert quiet["rates"][ref]["upload_bytes_per_second"] == 0 and quiet["last_activity"] == {}


def test_unowned_connection_cannot_move_to_a_new_record(connections, user_store, monkeypatch):
    monkeypatch.setenv("APP_ADMIN_PASSWORD", "secret")
    monkeypatch.delenv("APP_ADMIN_USER", raising=False)
    with TestClient(app) as browser:
        connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("orphan", "later")]))
        before = wait_for_users(browser)
        browser.post("/ssm/create", auth=ADMIN, data={"username": "later"}).raise_for_status()
        ref = directory(browser)["later"]
        assert wait_for_users(browser, after=before["observed_at"])["counts"][ref] is None
    # Restart FastAPI while the same proxy and tunnel survive.
    with TestClient(app) as browser:
        wait_for_users(browser, "Connecting")
        connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("orphan", "later")]))
        assert wait_for_users(browser)["counts"][ref] is None


def test_silent_subscription_ends_after_last_viewer(connections, browser, monkeypatch):
    monkeypatch.setattr("app.status.IDLE_SECONDS", 0.25)
    connections.batches.put(pb.ConnectionEvents(reset=True))
    wait_for_users(browser)
    assert connections.connections_closed.wait(2)
    assert browser.get(STATUS, auth=ADMIN).json()["user_connections"]["availability"] == "Connecting"


@pytest.mark.parametrize("operation", ["create", "import"])
def test_new_flow_before_creation_is_not_assigned_between_snapshots(connections, browser, operation):
    connections.batches.put(pb.ConnectionEvents(reset=True))
    first = wait_for_users(browser)
    connections.batches.put(pb.ConnectionEvents(events=[opened("survivor", "later")]))
    time.sleep(0.15)  # deliver the native event inside the two-second observation interval
    if operation == "create":
        browser.post("/ssm/create", auth=ADMIN, data={"username": "later"}).raise_for_status()
    else:
        csv = "name,password,admin,expires_at,disabled,warp_key,warp_ipv6\n"
        csv += f"later,{'b' * 20}==,false,,false,,\n"
        browser.post("/ssm/import", auth=ADMIN, files={"file": ("users.csv", csv)}).raise_for_status()
    ref = directory(browser)["later"]
    sample = wait_for_users(browser, after=first["observed_at"])
    assert sample["counts"][ref] is None


def test_dispute_detected_by_directory_immediately_withholds_cached_count(connections, browser, fake_ssm):
    ref = directory(browser)["alice"]
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor")]))
    assert wait_for_users(browser)["counts"][ref] == 1
    fake_ssm.users["alice"]["uPSK"] = "disputed"
    page = browser.get(auth.OVERVIEW, auth=ADMIN, headers={"Accept": "text/html"}).text
    assert "Identity mismatch" in page
    sample = browser.get(STATUS, auth=ADMIN).json()["user_connections"]
    assert sample["counts"].get(ref) is None
    assert f'data-connections-for="{ref}"' not in page


def test_full_stress_reset_then_one_extra_flow_sheds_only_user_detail(connections, browser):
    ref = directory(browser)["alice"]
    connections.frames.put(pb.Status(memory=1234, trafficAvailable=True, connectionsIn=2000))
    history = [opened(f"closed-{i}", closed=1) for i in range(1000)]
    flows = [opened(str(i)) for i in range(2000)]
    connections.batches.put(pb.ConnectionEvents(reset=True, events=history + flows))
    full = wait_for_users(browser)
    assert full["counts"] == {ref: 2000}
    assert full["complete"] is True
    connections.batches.put(pb.ConnectionEvents(events=[opened("overflow")]))
    assert connections.connections_closed.wait(1)
    with ThreadPoolExecutor(max_workers=5) as tabs:
        snapshots = list(tabs.map(lambda _: browser.get(STATUS, auth=ADMIN).json(), range(5)))
    for sample in snapshots:
        assert sample["availability"] == "Live" and sample["memory_bytes"] == 1234
        lost = sample["user_connections"]
        assert lost["availability"] == "Unavailable" and lost["observed_at"] == full["observed_at"]
        assert lost["complete"] is False
        assert lost["counts"] == lost["rates"] == {}
    assert connections.connection_subscriptions == connections.subscriptions == 1
    connections.started += 5000
    connections.batches.put(pb.ConnectionEvents(reset=True, events=flows[:500] + history))
    recovered = wait_for_users(browser)
    assert recovered["counts"] == {ref: 500} and recovered["rates"] == {ref: None}
    assert recovered["complete"] is True
    assert connections.connection_subscriptions == 2 and connections.subscriptions == 1


@pytest.mark.parametrize("fault", ["history", "bytes", "missing-id", "update", "missing-flow", "missing-owner", "missing-tag", "negative"])
def test_reject_incomplete_or_oversized_reset_before_publication(connections, browser, fault):
    events = [opened("valid")]
    if fault == "history":
        events.extend(opened(f"old-{i}", closed=1) for i in range(3000))
    elif fault == "bytes":
        events.append(opened("large", inbound="x" * (1 << 20)))
    elif fault == "missing-id":
        events.append(opened(""))
    elif fault == "update":
        events.append(pb.ConnectionEvent(id="partial", type=pb.CONNECTION_EVENT_UPDATE))
    elif fault == "missing-tag":
        events.append(opened("untagged", inbound=""))
    elif fault == "missing-owner":
        events.append(opened("unattributed", name=""))
    elif fault == "negative":
        events[0].connection.uplinkTotal = -1
    else:
        events.append(pb.ConnectionEvent(id="missing"))
    connections.batches.put(pb.ConnectionEvents(reset=True, events=events))
    wait_for_users(browser, "Connecting")
    assert connections.connections_closed.wait(1)
    sample = wait_for_users(browser, "Unavailable")
    assert sample["observed_at"] is None and sample["counts"] == sample["rates"] == {}


def test_churn_sheds_pending_deltas_even_when_few_flows_stay_open(connections, browser):
    ref = directory(browser)["alice"]
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("steady")]))
    live = wait_for_users(browser)
    for base in range(0, 2048, 256):
        events = []
        for i in range(base, base + 256):
            events.extend([opened(str(i)), pb.ConnectionEvent(
                id=str(i), type=pb.CONNECTION_EVENT_CLOSED, uplinkDelta=100)])
        connections.batches.put(pb.ConnectionEvents(events=events))
    connections.batches.put(pb.ConnectionEvents(events=[opened("extra")]))
    assert connections.connections_closed.wait(1)
    lost = wait_for_users(browser, "Unavailable")
    assert lost["observed_at"] == live["observed_at"] and not lost["counts"]
    connections.batches.put(pb.ConnectionEvents(reset=True))
    recovered = wait_for_users(browser)
    assert recovered["counts"] == {ref: 0} and recovered["last_activity"] == {}


def test_stalled_observation_cannot_block_profiles_quota_reset_or_reconciliation(
        connections, browser, fake_ssm, monkeypatch):
    from app import utils

    template = main.load_template(str(Path(__file__).resolve().parents[2] / "scaffolds/client"))
    monkeypatch.setattr(main, "load_template", lambda: template)
    monkeypatch.setattr(utils, "APP_DEFAULT_QUOTA_IN_BYTES", 10)
    alice = fake_ssm.users["alice"]
    alice.update(uplinkBytes=11, downlinkBytes=0)
    fake_ssm.stats_rows = [alice]
    params = {"j": "alice", "k": "a" * 20 + "==", "dp": "/q"}
    browser.post("/ssm/create", auth=ADMIN, data={"username": "bob"}).raise_for_status()
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("first")]))
    first = wait_for_users(browser)
    stalled = Event()
    release = Event()
    list_users = fake_ssm.list_users

    async def delay_one_read():
        rows = await list_users()
        if not stalled.is_set():
            stalled.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        return rows

    monkeypatch.setattr(fake_ssm, "list_users", delay_one_read)
    assert stalled.wait(3)

    def account_operations():
        assert browser.get("/c", params=params).status_code == 400
        browser.post("/ssm/reset-usage", auth=ADMIN, data={"username": "alice"}).raise_for_status()
        assert browser.get("/c", params=params).status_code == 200
        browser.post("/ssm/disable", auth=ADMIN, data={"username": "bob"}).raise_for_status()
        assert "bob" not in fake_ssm.users

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            worker.submit(account_operations).result(timeout=1)
        finally:
            release.set()
    # Membership changed while the old list was in flight. Never publish it.
    lost = wait_for_users(browser, "Unavailable")
    assert lost["observed_at"] == first["observed_at"] and not lost["counts"]


def test_brief_resets_do_not_defeat_backoff_under_repeated_overload(connections, browser, monkeypatch):
    monkeypatch.setattr("app.status.RETRY_RESET_SECONDS", 0.1)
    for _ in range(2):
        wait_for_users(browser, "Connecting")
        time.sleep(0.15)  # Waiting for the first reset is not healthy observation time.
        connections.batches.put(pb.ConnectionEvents(reset=True))
        wait_for_users(browser)
        connections.batches.put(pb.ConnectionEvents(events=[opened("old", closed=1)] * 4097))
        wait_for_users(browser, "Unavailable")
    failed = time.monotonic()
    connections.batches.put(pb.ConnectionEvents(reset=True))
    wait_for_users(browser)
    assert time.monotonic() - failed >= 1.5
    assert connections.connection_subscriptions == 3


def test_overflow_invalidates_snapshot_before_slow_membership_read_finishes(
        connections, browser, fake_ssm, monkeypatch):
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("active")]))
    live = wait_for_users(browser)
    reading, cancelling, release = Event(), Event(), Event()

    async def slow_read():
        reading.set()
        try:
            await asyncio.sleep(10)
        finally:
            cancelling.set()
            while not release.is_set():
                await asyncio.sleep(0.01)

    monkeypatch.setattr(fake_ssm, "list_users", slow_read)
    try:
        assert reading.wait(3)
        # Each frame fits individually. The third exceeds 2 MiB before publication.
        batch = pb.ConnectionEvents(events=[opened("ignored", inbound="x" * 800_000)])
        for _ in range(3):
            connections.batches.put(batch)
        assert cancelling.wait(1)
        lost = browser.get(STATUS, auth=ADMIN).json()["user_connections"]
        assert lost["availability"] == "Unavailable" and lost["observed_at"] == live["observed_at"]
        assert not lost["complete"] and not lost["counts"]
    finally:
        release.set()


def test_pending_names_from_overload_do_not_follow_a_verified_restart(
        connections, browser, tmp_path, monkeypatch):
    monkeypatch.setattr("app.usage.SSM_CACHE", tmp_path / "ssm-cache.json")
    boots = tmp_path / "ssm-boots"
    boots.write_text("a" * 64 + "\n")
    connections.batches.put(pb.ConnectionEvents(reset=True))
    wait_for_users(browser)
    connections.batches.put(pb.ConnectionEvents(events=[opened("orphan", "later")]))
    connections.batches.put(pb.ConnectionEvents(events=[opened("old", closed=1)] * 4097))
    assert connections.connections_closed.wait(1)
    connections.started += 5000
    boots.write_text(("a" * 64 + "\n") * 2)
    browser.post("/ssm/create", auth=ADMIN, data={"username": "later"}).raise_for_status()
    ref = directory(browser)["later"]
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[opened("new", "later")]))
    assert wait_for_users(browser)["counts"][ref] == 1


@pytest.mark.parametrize("operation", ["create", "import"])
def test_rejected_reset_cannot_assign_a_surviving_flow_to_a_new_owner(connections, browser, operation):
    survivor = opened("orphan", "later")
    events = [survivor] + [opened(str(i)) for i in range(2000)]
    connections.batches.put(pb.ConnectionEvents(reset=True, events=events))
    wait_for_users(browser, "Unavailable")
    if operation == "create":
        browser.post("/ssm/create", auth=ADMIN, data={"username": "later"}).raise_for_status()
    else:
        csv = "name,password,admin,expires_at,disabled,warp_key,warp_ipv6\n"
        csv += f"later,{'b' * 20}==,false,,false,,\n"
        browser.post("/ssm/import", auth=ADMIN, files={"file": ("users.csv", csv)}).raise_for_status()
    refs = directory(browser)
    connections.batches.put(pb.ConnectionEvents(reset=True, events=[survivor, opened("ok")]))
    assert wait_for_users(browser)["counts"] == {refs["later"]: None, refs["alice"]: 1}


DISCONNECT = "/ssm/disconnect"


@pytest.fixture
def control(connections, monkeypatch, fake_ssm, restricted_proxy):
    monkeypatch.delenv("SING_BOX_CONTROL_ENABLED", raising=False)
    fake_ssm.users["bob"] = {"username": "bob", "uPSK": "b" * 24}
    return connections


def confirmation(browser, name="bob"):
    ref = directory(browser)[name]
    sample = wait_for_users(browser)
    return {"username": name, "identity_ref": ref, "token": sample["disconnect_tokens"][ref]}


def test_rollback_to_multiplexing_proxy_withholds_control_but_keeps_activity(control, browser, tmp_path):
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    action = confirmation(browser)
    with (tmp_path / "cache/ssm-boots").open("a") as boots:
        boots.write("b" * 64 + "\n")
    assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 503
    after = wait_for_users(browser)
    assert after["counts"][action["identity_ref"]] == 1
    assert after["disconnect_tokens"] == {} and control.closes.empty()


@pytest.mark.parametrize("setting", ["SING_BOX_API_ENABLED", "SING_BOX_USER_ACTIVITY_ENABLED", "SING_BOX_CONTROL_ENABLED"])
def test_monitoring_opt_out_withholds_control(control, browser, monkeypatch, setting):
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("target", "bob")]))
    action = confirmation(browser)
    monkeypatch.setenv(setting, "false")
    assert "Disconnect user" not in browser.get(auth.OVERVIEW, auth=ADMIN, headers={"Accept": "text/html"}).text
    assert not browser.get(STATUS, auth=ADMIN).json()["user_connections"]["disconnect_tokens"]
    assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 503
    assert control.closes.empty()


def test_disconnect_requires_admin_and_current_confirmation_even_without_targets(control, browser, monkeypatch):
    control.batches.put(pb.ConnectionEvents(reset=True))
    action = confirmation(browser)
    assert browser.post(DISCONNECT, json=action).status_code == 401
    assert browser.post(DISCONNECT, auth=ADMIN, json=action, headers={"Origin": "https://other.test"}).status_code == 403
    assert browser.post(DISCONNECT, auth=ADMIN, json={**action, "ids": ["private-id"]}).status_code == 400
    assert browser.post(DISCONNECT + "?ids=private-id", auth=ADMIN, json=action).status_code == 400
    result = browser.post(DISCONNECT, auth=ADMIN, json=action)
    assert result.headers["cache-control"] == "no-store"
    assert result.raise_for_status().json() == {"result": "no_targets", "targets": 0, "remaining": 0, "new": 0}
    assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 409
    monkeypatch.setenv("SING_BOX_CONTROL_ENABLED", "false")
    assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 503


def test_disconnect_freezes_targets_and_verifies_reconnect_without_chasing_it(control, browser, fake_ssm, caplog):
    caplog.set_level(logging.INFO)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[
        opened("private-target", "bob"), opened("untouched"), opened("other-inbound", "bob", "other"),
    ]))
    action = confirmation(browser)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, DISCONNECT, auth=ADMIN, json=action)
        assert control.closes.get(timeout=1) == "private-target"
        assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 429
        control.batches.put(pb.ConnectionEvents(events=[
            pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id="private-target", connection=pb.Connection()),
            opened("private-new", "bob"),
        ]))
        reply = pending.result(timeout=4).raise_for_status()
    assert reply.json() == {"result": "gone", "targets": 1, "remaining": 0, "new": 1}
    assert control.closes.empty()
    assert directory(browser)["bob"] == action["identity_ref"]
    assert fake_ssm.users["bob"]["uPSK"] == "b" * 24
    assert "reason=manual targets=1 result=gone" in caplog.text
    for value in ("private-target", "private-new", action["token"], "b" * 24):
        assert value not in reply.text + caplog.text


@pytest.mark.parametrize("fault, expected", [
    ("protected", 403), ("disputed", 409), ("replaced", 409), ("restart", 409), ("outage", 503), ("old", 409),
])
def test_disconnect_rechecks_the_confirmed_identity_and_instance(
    control, browser, user_store, fake_ssm, monkeypatch, fault, expected,
):
    user_store.add(name="bob", password="b" * 20 + "==")
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("target", "bob")]))
    action = confirmation(browser)
    assert directory(browser)["alice"] not in wait_for_users(browser)["disconnect_tokens"]
    if fault == "protected":
        browser.post("/ssm/admin", auth=ADMIN, data={"username": "bob", "admin": "true"}).raise_for_status()
    elif fault == "disputed":
        fake_ssm.users["bob"]["uPSK"] = "c" * 24
    elif fault == "replaced":
        browser.post("/ssm/delete", auth=ADMIN, data={"username": "bob"}).raise_for_status()
        assert control.closes.get(timeout=1) == "target"  # deletion, before the stale manual action
        browser.post("/ssm/create", auth=ADMIN, data={"username": "bob"}).raise_for_status()
    elif fault == "restart":
        control.started += 1
    elif fault == "outage":
        fake_ssm.down = True
    else:
        monkeypatch.setattr("app.disconnect.monotonic", lambda: time.monotonic() + 7)
    response = browser.post(DISCONNECT, auth=ADMIN, json=action)
    assert response.status_code == expected
    assert response.headers["cache-control"] == "no-store"
    assert control.closes.empty()


@pytest.mark.parametrize("fault, result", [("success", "failed"), ("missing", "failed"),
                                           ("unavailable", "unavailable"), ("lost", "unverified")])
def test_disconnect_needs_positive_verification(control, browser, fault, result, caplog, monkeypatch):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.05,))
    caplog.set_level(logging.INFO)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("target", "bob")]))
    if fault in ("missing", "unavailable"):
        control.close_errors["target"] = grpc.StatusCode.NOT_FOUND if fault == "missing" else grpc.StatusCode.UNAVAILABLE
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, DISCONNECT, auth=ADMIN, json=confirmation(browser))
        assert control.closes.get(timeout=1) == "target"
        if fault == "lost":
            control.batches.put(None)
        response = pending.result(timeout=6)
    assert response.json()["result"] == result
    assert response.json()["remaining"] == (None if fault == "lost" else 1)
    assert "private-native-error" not in caplog.text + response.text
    if fault == "missing":
        assert "error=not_found" in caplog.text
        with pytest.raises(Empty):
            control.closes.get(timeout=0.25)


def test_lost_close_reply_is_verified_without_repeating_the_disconnect(control, browser, caplog):
    caplog.set_level(logging.INFO)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("private-id", "bob"), opened("other")]))
    control.close_errors["private-id"] = grpc.StatusCode.DEADLINE_EXCEEDED
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, DISCONNECT, auth=ADMIN, json=confirmation(browser))
        assert control.closes.get(timeout=1) == "private-id"
        control.batches.put(pb.ConnectionEvents(events=[
            pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id="private-id", connection=pb.Connection()),
        ]))
        response = pending.result(timeout=4).raise_for_status()
    assert response.json() == {"result": "gone", "targets": 1, "remaining": 0, "new": 0}
    assert control.closes.empty()
    assert "result=gone remaining=0 new=0 error=deadline_exceeded" in caplog.text
    for value in ("private-id", "private-native-error"):
        assert value not in caplog.text + response.text


def test_disconnect_bounds_closes_and_allows_usage_reads_while_rpc_is_delayed(control, browser):
    control.close_gate.clear()
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened(str(i), "bob") for i in range(10)]))
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, DISCONNECT, auth=ADMIN, json=confirmation(browser))
        first = [control.closes.get(timeout=1) for _ in range(8)]
        try:
            assert "bob" in pool.submit(directory, browser).result(timeout=1)
            assert control.closes.empty()
            control.batches.put(pb.ConnectionEvents(events=[
                pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id=first[0], connection=pb.Connection()),
            ]))
        finally:
            control.close_gate.set()
        result = pending.result(timeout=4).raise_for_status().json()
    assert result == {"result": "partial", "targets": 10, "remaining": 9, "new": 0}
    assert set(first + [control.closes.get(timeout=1) for _ in range(2)]) == {str(i) for i in range(10)}


def test_disconnect_rejects_changed_targets_even_when_count_is_unchanged(control, browser):
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    action = confirmation(browser)
    before = wait_for_users(browser)
    control.batches.put(pb.ConnectionEvents(events=[
        pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id="original", connection=pb.Connection()),
        opened("replacement", "bob"),
    ]))
    after = wait_for_users(browser, after=before["observed_at"])
    assert before["counts"] == after["counts"]
    assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 409
    assert control.closes.empty()


def test_disconnect_session_is_same_origin_and_dashboard_has_no_control(control, browser, monkeypatch):
    control.batches.put(pb.ConnectionEvents(reset=True))
    action = confirmation(browser)
    browser.post("/ssm/login", headers={"Origin": ORIGIN},
                 data={"username": "admin", "password": "secret"}, follow_redirects=False)
    html = browser.get(auth.OVERVIEW, headers={"Accept": "text/html"}).text
    assert "Disconnect user" not in html
    assert "data-disconnect-for" not in html
    for headers in ({}, {"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "same-site"}):
        response = browser.post(DISCONNECT, json=action, headers=headers)
        assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    assert browser.post(DISCONNECT, headers={"Origin": ORIGIN}, json=action).status_code == 200
    monkeypatch.setenv("SING_BOX_CONTROL_ENABLED", "false")
    assert "Disconnect user" not in browser.get(auth.OVERVIEW, headers={"Accept": "text/html"}).text


def test_disconnect_does_not_log_untrusted_request_values(control, browser, caplog):
    caplog.set_level(logging.INFO)
    control.batches.put(pb.ConnectionEvents(reset=True))
    action = confirmation(browser)
    response = browser.post(DISCONNECT, auth=ADMIN, json={**action, "username": "private-request-value"})
    assert response.status_code == 409
    invalid = browser.post(DISCONNECT, auth=ADMIN, json={**action, "ids": ["private-request-value"]})
    assert invalid.status_code == 400
    assert "private-request-value" not in caplog.text + invalid.text + response.text


@pytest.mark.parametrize("read", ["profile", "directory"])
def test_disconnect_cannot_reuse_confirmation_after_resolved_credential_dispute(
    control, browser, fake_ssm, user_store, read,
):
    user_store.add(name="bob", password="b" * 20 + "==")
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor", "bob")]))
    action = confirmation(browser)
    previous = wait_for_users(browser)
    fake_ssm.users["bob"]["uPSK"] = "c" * 24
    if read == "profile":
        assert browser.get("/help", params={"j": "bob", "k": "b" * 20 + "=="}).status_code == 404
    else:
        disputed = wait_for_users(browser, after=previous["observed_at"])
        assert disputed["counts"][action["identity_ref"]] is None
        previous = disputed
    fake_ssm.users["bob"]["uPSK"] = "b" * 24
    recovered = wait_for_users(browser, after=previous["observed_at"])
    assert recovered["counts"][action["identity_ref"]] is None
    assert action["identity_ref"] not in recovered["disconnect_tokens"]
    assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 409
    assert control.closes.empty()


def test_disconnect_rechecks_instance_after_waiting_for_ssm(control, browser, fake_ssm, monkeypatch):
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    action = confirmation(browser)

    async def restart_before_reply(username):
        control.started += 1
        return fake_ssm.users[username]

    monkeypatch.setattr(fake_ssm, "get_user", restart_before_reply)
    assert browser.post(DISCONNECT, auth=ADMIN, json=action).status_code == 409
    assert control.closes.empty()


def test_disconnect_honors_admin_protection_added_during_native_probe(control, browser, user_store):
    user_store.add(name="bob", password="b" * 20 + "==")
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    action = confirmation(browser)
    control.probe_started.clear()
    control.probe_gate.clear()
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, DISCONNECT, auth=ADMIN, json=action)
        try:
            assert control.probe_started.wait(1)
            protect = pool.submit(browser.post, "/ssm/admin", auth=ADMIN, data={"username": "bob", "admin": "true"})
            protect.result(timeout=1).raise_for_status()
        finally:
            control.probe_gate.set()
        assert pending.result(timeout=1).status_code == 403
    assert control.closes.empty()


def test_disable_without_viewers_verifies_removal_despite_partial_sweep(
    control, browser, fake_ssm, user_store, monkeypatch, caplog,
):
    caplog.set_level(logging.INFO)
    user_store.add(name="bob", password="b" * 20 + "==")
    user_store.add(name="carol", password="c" * 20 + "==")

    async def fail_add(name, key):
        from app.ssm_api import SsmUnavailable
        raise SsmUnavailable("private-ssm-error")

    monkeypatch.setattr(fake_ssm, "add_user", fail_add)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[
        opened("private-target", "bob"), opened("untouched"), opened("private-other", "bob", "other"),
    ]))
    form = {"username": "bob", "identity_ref": directory(browser)["bob"]}
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, "/ssm/disable", data=form, auth=ADMIN)
        assert control.closes.get(timeout=2) == "private-target"
        assert "bob" not in fake_ssm.users
        control.batches.put(pb.ConnectionEvents(events=[
            pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id="private-target", connection=pb.Connection()),
        ]))
        reply = pending.result(timeout=4).raise_for_status()
    assert reply.json() == {
        "username": "bob", "disabled": True, "authentication": "removed",
        "termination": {"result": "gone", "targets": 1, "remaining": 0, "new": 0},
    }
    assert control.connections_closed.wait(1) and control.closes.empty()
    assert "reason=disable targets=1 result=gone" in caplog.text
    for value in ("private-target", "private-other", "private-ssm-error", "b" * 24):
        assert value not in reply.text + caplog.text
    control.batches.put(pb.ConnectionEvents(reset=True))
    again = browser.post("/ssm/disable", data=form, auth=ADMIN).raise_for_status().json()
    assert again["termination"]["result"] == "no_targets"
    assert control.closes.empty()


def test_disable_reuses_live_feed_and_retries_only_survivors_without_blocking_access(
    control, browser, fake_ssm, user_store, monkeypatch, caplog,
):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.15,), raising=False)
    user_store.add(name="bob", password="b" * 20 + "==")
    fake_ssm.stats_rows = [{"username": "alice", "uplinkBytes": 100}]
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor", "bob"), opened("unrelated")]))
    wait_for_users(browser)
    control.close_gate.clear()
    control.close_errors["survivor"] = grpc.StatusCode.UNAVAILABLE
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, "/ssm/disable", auth=ADMIN, data={"username": "bob"})
        assert control.closes.get(timeout=1) == "survivor"
        try:
            assert "alice" in pool.submit(directory, browser).result(timeout=1)
            profile = pool.submit(browser.get, "/help", params={"j": "alice", "k": "a" * 20 + "=="})
            assert profile.result(timeout=1).status_code == 200
            reset = pool.submit(browser.post, "/ssm/reset-usage", auth=ADMIN, data={"username": "alice"})
            assert reset.result(timeout=1).status_code == 200
        finally:
            control.close_gate.set()
        reply = pending.result(timeout=4).raise_for_status()
    assert reply.json()["termination"] == {"result": "unavailable", "targets": 1, "remaining": 1, "new": 0}
    assert "private-native-error" not in reply.text + caplog.text
    assert control.closes.get(timeout=1) == "survivor"
    assert control.connection_subscriptions == 1 and not control.connections_closed.is_set()
    assert "bob" not in fake_ssm.users


@pytest.mark.parametrize("change", ["enable", "replace", "restart"])
def test_disable_retry_cannot_cross_policy_identity_or_instance_change(
    control, browser, user_store, fake_ssm, monkeypatch, change,
):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.5,))
    user_store.add(name="bob", password="b" * 20 + "==")
    form = {"username": "bob"}
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    reply = browser.post("/ssm/disable", data=form, auth=ADMIN).raise_for_status()
    assert reply.json()["termination"]["result"] == "failed"
    assert control.closes.get(timeout=1) == "original"
    assert control.connections_closed.wait(1)
    control.connections_closed.clear()
    if change == "enable":
        browser.post("/ssm/enable", data=form, auth=ADMIN).raise_for_status()
    elif change == "replace":
        control.batches.put(pb.ConnectionEvents(reset=True))
        deleted = browser.post("/ssm/delete", data=form, auth=ADMIN).raise_for_status()
        assert deleted.json()["termination"]["result"] == "no_targets"
        assert control.connections_closed.wait(1)
        control.connections_closed.clear()
        browser.post("/ssm/create", data={**form, "months": 1}, auth=ADMIN).raise_for_status()
    else:
        control.started += 1
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("replacement", "bob")]))
    if change == "restart":
        assert control.connections_closed.wait(2)
    else:
        assert "bob" in fake_ssm.users
        assert not control.connections_closed.wait(0.8)
        assert control.connection_subscriptions == (2 if change == "replace" else 1)
    assert control.closes.empty()


def test_disable_refuses_admin_cross_origin_and_disputed_control(control, browser, user_store, fake_ssm):
    user_store.add(name="bob", password="b" * 20 + "==")
    form = {"username": "bob"}
    rejected = browser.post("/ssm/disable", auth=ADMIN, data={"username": "alice"})
    assert rejected.status_code == 403 and rejected.headers["cache-control"] == "no-store"
    assert browser.post("/ssm/disable", auth=ADMIN, data=form, headers={"Origin": "https://other.test"}).status_code == 403
    assert "alice" in fake_ssm.users and "bob" in fake_ssm.users
    fake_ssm.users["bob"]["uPSK"] = "x" * 24
    reply = browser.post("/ssm/disable", auth=ADMIN, data=form)
    assert reply.status_code == 409 and reply.json()["authentication"] == "mismatch"
    assert reply.json()["termination"]["result"] == "not_attempted"
    assert fake_ssm.users["bob"]["uPSK"] == "x" * 24
    assert control.connection_subscriptions == 0 and control.closes.empty()


def test_disable_uses_current_survivors_when_one_closes_during_probe(control, browser, user_store, monkeypatch):
    monkeypatch.setattr("app.status.IDLE_SECONDS", 0.6)
    user_store.add(name="bob", password="b" * 20 + "==")
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("ended", "bob"), opened("remaining", "bob")]))
    wait_for_users(browser)
    control.probe_started.clear()
    control.probe_gate.clear()
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, "/ssm/disable", auth=ADMIN, data={"username": "bob"})
        try:
            assert control.probe_started.wait(1)
            control.batches.put(pb.ConnectionEvents(events=[
                pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id="ended", connection=pb.Connection()),
            ]))
            time.sleep(0.15)
        finally:
            control.probe_gate.set()
        assert control.closes.get(timeout=1) == "remaining"
        assert control.closes.empty()
        browser.post("/ssm/enable", auth=ADMIN, data={"username": "bob"}).raise_for_status()
        reply = pending.result(timeout=4).raise_for_status().json()
        assert reply["superseded"] and "retry" not in reply
    # The viewer expired during verification. Control must not renew the viewer's lease.
    assert control.connections_closed.wait(0.3)


def test_expiry_at_boundary_interrupts_admin_without_viewer(control, browser, fake_ssm, frozen, caplog):
    caplog.set_level(logging.INFO)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("private-flow"), opened("other", "bob")]))
    form = {"username": "alice", "expires_at": frozen.isoformat()}
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, "/ssm/expiry", data=form, auth=ADMIN)
        assert control.closes.get(timeout=2) == "private-flow"
        assert "alice" not in fake_ssm.users
        control.batches.put(pb.ConnectionEvents(events=[
            pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id="private-flow", connection=pb.Connection()),
        ]))
        reply = pending.result(timeout=4).raise_for_status()
    assert reply.headers["cache-control"] == "no-store"
    assert reply.json() == {
        **form, "disabled": False, "authentication": "removed",
        "termination": {"result": "gone", "targets": 1, "remaining": 0, "new": 0},
    }
    assert control.connections_closed.wait(1) and control.closes.empty()
    assert "reason=expiry targets=1 result=gone" in caplog.text
    assert "private-flow" not in caplog.text + reply.text


def test_startup_rechecks_absent_users_and_partial_sweep_together(
    control, user_store, fake_ssm, frozen, monkeypatch, caplog,
):
    from app.ssm_api import SsmUnavailable

    caplog.set_level(logging.INFO)
    monkeypatch.setenv("APP_ADMIN_PASSWORD", "secret")
    monkeypatch.setattr("app.native.CONNECTION_INTERVAL", 1)
    user_store.add(name="alice", password="a" * 20 + "==", admin=True, expires_at=frozen.isoformat())
    user_store.add(name="bob", password="b" * 20 + "==", disabled=True)
    user_store.add(name="carol", password="c" * 20 + "==", expires_at="2025-01-01")
    fake_ssm.users["carol"] = {"username": "carol", "uPSK": "c" * 24}
    fake_ssm.users["guest"] = {"username": "guest", "uPSK": "g" * 24}
    remove = fake_ssm.remove_user

    async def partial(name):
        if name == "bob":
            raise SsmUnavailable("private-ssm-error")
        await remove(name)

    monkeypatch.setattr(fake_ssm, "remove_user", partial)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[
        opened("absent"), opened("pending", "bob"), opened("removed", "carol"),
        opened("unknown", "missing"), opened("unmanaged", "guest"),
    ]))
    with TestClient(app, base_url=ORIGIN) as client:
        assert {control.closes.get(timeout=2), control.closes.get(timeout=2)} == {"absent", "removed"}
        assert control.connections_closed.wait(2)
        assert control.connection_subscriptions == 1 and control.closes.empty()
        assert set(fake_ssm.users) == {"bob", "guest"}
        assert 'user="bob" reason=disable targets=0 result=not_attempted' in caplog.text
        assert "private-ssm-error" not in caplog.text
        assert "missing" not in directory(client)

    # A new FastAPI worker has no pending job history. SSM no longer lists any of the three.
    fake_ssm.users.pop("bob")
    control.connections_closed.clear()
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("surviving", "bob")]))
    with TestClient(app, base_url=ORIGIN):
        assert control.closes.get(timeout=2) == "surviving"
        assert control.connections_closed.wait(2)
        assert control.connection_subscriptions == 2 and control.closes.empty()


def test_scheduled_expiry_does_not_restart_exhausted_retries(
    control, user_store, fake_ssm, frozen, monkeypatch,
):
    from datetime import timedelta

    monkeypatch.setenv("APP_ADMIN_PASSWORD", "secret")
    monkeypatch.setattr(main, "SWEEP_SECONDS", 0.2)
    monkeypatch.setattr("app.native.CONNECTION_INTERVAL", 1)
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.1, 0.2, 0.3))
    expiry = frozen + timedelta(seconds=1)
    user_store.add(name="bob", password="b" * 20 + "==", expires_at=expiry.isoformat())
    user_store.add(name="alice", password="a" * 20 + "==", expires_at=(expiry + timedelta(seconds=1)).isoformat())
    with TestClient(app, base_url=ORIGIN) as client:
        assert not control.connections_closed.wait(0.3) and "bob" in fake_ssm.users
        monkeypatch.setattr(main.lifecycle, "now", lambda: expiry)
        for _ in range(4):
            control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor", "bob")]))
            assert control.closes.get(timeout=2) == "survivor"
            assert control.connections_closed.wait(2)
            control.connections_closed.clear()
        assert "bob" not in fake_ssm.users
        # Prove a subsequent sweep ran by crossing a second account's boundary.
        control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor", "bob"), opened("second")]))
        monkeypatch.setattr(main.lifecycle, "now", lambda: expiry + timedelta(seconds=1))
        assert control.closes.get(timeout=2) == "second"
        client.post("/ssm/renew", auth=ADMIN, data={"username": "alice", "months": 1}).raise_for_status()
        assert control.connections_closed.wait(2)
        assert "alice" in fake_ssm.users and control.closes.empty()
        assert control.connection_subscriptions == 5


def test_renewal_supersedes_expiry_retry_and_restores_same_user(control, browser, fake_ssm, frozen, monkeypatch):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.4,))
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor")]))
    form = {"username": "alice", "expires_at": frozen.isoformat()}
    response = browser.post("/ssm/expiry", auth=ADMIN, data=form).raise_for_status().json()
    assert response["termination"]["result"] == "failed"
    assert control.closes.get(timeout=1) == "survivor"
    browser.post("/ssm/renew", auth=ADMIN, data={"username": "alice", "months": 1}).raise_for_status()
    assert browser.post("/ssm/expiry", auth=ADMIN, data={**form, "retry": response["retry"]}).status_code == 409
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("renewed")]))
    time.sleep(0.6)
    assert control.connection_subscriptions == 1 and control.closes.empty() and "alice" in fake_ssm.users


@pytest.fixture
def frequent_sweeps(monkeypatch):
    monkeypatch.setattr(main, "SWEEP_SECONDS", 0.3)


@pytest.mark.parametrize("change", ["enable", "renew"])
@pytest.mark.usefixtures("frequent_sweeps")
def test_revocation_retry_stops_when_only_the_other_reason_remains(
    control, browser, user_store, fake_ssm, frozen, monkeypatch, change,
):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.4,))
    user_store.add(name="bob", password="b" * 20 + "==", disabled=change == "renew",
                   expires_at=frozen.isoformat() if change == "enable" else None)
    form = {"username": "bob"}
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    action = "disable" if change == "enable" else "expiry"
    report = browser.post(f"/ssm/{action}", auth=ADMIN, data={**form, "expires_at": frozen.isoformat()}).json()
    assert report["termination"]["result"] == "failed"
    assert control.closes.get(timeout=1) == "original"
    browser.post(f"/ssm/{change}", auth=ADMIN, data={**form, "months": 1}).raise_for_status()
    assert "bob" not in fake_ssm.users
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("obsolete", "bob")]))
    with pytest.raises(Empty):
        control.closes.get(timeout=0.7)
    assert control.connection_subscriptions == 1


def test_expiry_retry_skips_observation_after_known_boot_change(control, browser, frozen, monkeypatch, tmp_path):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.4,))
    boots = tmp_path / "cache/ssm-boots"
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original")]))
    form = {"username": "alice", "expires_at": frozen.isoformat()}
    reply = browser.post("/ssm/expiry", auth=ADMIN, data=form).raise_for_status()
    assert reply.json()["termination"]["result"] == "failed"
    assert control.closes.get(timeout=1) == "original"
    boots.write_text(("a" * 64 + "\n") * 2)
    time.sleep(0.7)
    assert control.connection_subscriptions == 1 and control.closes.empty()


def test_expiry_rechecks_after_unrelated_membership_change(control, browser, frozen, monkeypatch):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.1,))
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("target"), opened("untouched", "bob")]))
    wait_for_users(browser)
    control.probe_started.clear()
    control.probe_gate.clear()
    with ThreadPoolExecutor() as pool:
        form = {"username": "alice", "expires_at": frozen.isoformat()}
        pending = pool.submit(browser.post, "/ssm/expiry", auth=ADMIN, data=form)
        try:
            assert control.probe_started.wait(1)
            browser.post("/ssm/create", auth=ADMIN, data={"username": "carol"}).raise_for_status()
        finally:
            control.probe_gate.set()
        pending.result(timeout=3).raise_for_status()
    assert control.closes.get(timeout=1) == "target"
    assert control.closes.empty()


@pytest.mark.parametrize("stored", [True, False])
def test_delete_verifies_only_original_connections_without_a_viewer(
    control, browser, fake_ssm, user_store, caplog, stored,
):
    caplog.set_level(logging.INFO)
    if stored:
        user_store.add(name="bob", password="b" * 20 + "==")
    form = {"username": "bob", "identity_ref": directory(browser)["bob"]}
    control.batches.put(pb.ConnectionEvents(reset=True, events=[
        opened("private-target", "bob"), opened("untouched"), opened("private-other", "bob", "other"),
    ]))
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, "/ssm/delete", data=form, auth=ADMIN)
        assert control.closes.get(timeout=2) == "private-target"
        assert "bob" not in fake_ssm.users and "bob" not in directory(browser)
        control.batches.put(pb.ConnectionEvents(events=[
            pb.ConnectionEvent(type=pb.CONNECTION_EVENT_CLOSED, id="private-target", connection=pb.Connection()),
        ]))
        reply = pending.result(timeout=4).raise_for_status()
    assert reply.headers["cache-control"] == "no-store"
    assert reply.json() == {
        "deleted": "bob", "authentication": "removed",
        "termination": {"result": "gone", "targets": 1, "remaining": 0, "new": 0},
    }
    assert control.connections_closed.wait(1) and control.closes.empty()
    assert "reason=delete targets=1 result=gone" in caplog.text
    for value in ("private-target", "private-other", "b" * 24, form["identity_ref"]):
        assert value not in reply.text + caplog.text


def test_name_reuse_during_delayed_observation_revokes_deletion_authority(
    control, browser, fake_ssm, user_store, monkeypatch,
):
    user_store.add(name="bob", password="b" * 20 + "==")
    old = directory(browser)["bob"]
    reading, release, removed = Event(), Event(), Event()
    list_users, remove_user = fake_ssm.list_users, fake_ssm.remove_user

    async def delayed_snapshot():
        rows = await list_users()
        if not reading.is_set():
            reading.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        return rows

    async def remove(name):
        await remove_user(name)
        removed.set()

    monkeypatch.setattr(fake_ssm, "list_users", delayed_snapshot)
    monkeypatch.setattr(fake_ssm, "remove_user", remove)
    survivor = opened("survivor", "bob")
    control.batches.put(pb.ConnectionEvents(reset=True, events=[survivor]))
    wait_for_users(browser, "Connecting")
    with ThreadPoolExecutor() as pool:
        try:
            assert reading.wait(2)
            pending = pool.submit(browser.post, "/ssm/delete", auth=ADMIN,
                                  data={"username": "bob", "identity_ref": old})
            assert removed.wait(1)
            browser.post("/ssm/create", auth=ADMIN, data={"username": "bob"}).raise_for_status()
            new = directory(browser)["bob"]
            assert new != old
        finally:
            release.set()
        assert pending.result(timeout=3).raise_for_status().json()["superseded"]

    control.batches.put(pb.ConnectionEvents(reset=True, events=[survivor]))
    control.batches.put(pb.ConnectionEvents(events=[
        pb.ConnectionEvent(id="survivor", type=pb.CONNECTION_EVENT_UPDATE, uplinkDelta=100),
    ]))
    sample = wait_for_users(browser)
    assert old not in sample["counts"] and sample["counts"][new] is None
    assert new not in sample["last_activity"] and new not in sample["disconnect_tokens"]
    assert control.closes.empty()


@pytest.mark.parametrize("reuse", ["create", "import", "ssm", "other_create", "restart"])
def test_delete_retry_cannot_cross_name_reuse_or_restart(control, browser, fake_ssm, monkeypatch, reuse):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.5,))
    monkeypatch.setattr("app.native.CONNECTION_INTERVAL", 1)
    form = {"username": "bob"}
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    reply = browser.post("/ssm/delete", data=form, auth=ADMIN).raise_for_status()
    assert reply.json()["termination"]["result"] == "failed"
    assert control.closes.get(timeout=1) == "original"
    assert control.connections_closed.wait(1)
    control.connections_closed.clear()
    if reuse == "create":
        browser.post("/ssm/create", auth=ADMIN, data=form).raise_for_status()
    elif reuse == "import":
        csv = f"name,password,admin,expires_at,disabled,warp_key,warp_ipv6\nbob,{'b' * 20}==,true,,false,,\n"
        browser.post("/ssm/import", auth=ADMIN, files={"file": ("users.csv", csv)}).raise_for_status()
    elif reuse in ("ssm", "other_create"):
        fake_ssm.users["bob"] = {"username": "bob", "uPSK": "x" * 24}
        if reuse == "ssm":
            assert "bob" in directory(browser)
        else:
            browser.post("/ssm/create", auth=ADMIN, data={"username": "carol"}).raise_for_status()
        del fake_ssm.users["bob"]
        assert "bob" not in directory(browser)
    else:
        control.started += 1
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("replacement", "bob")]))
    if reuse == "restart":
        assert control.connections_closed.wait(2)
    else:
        assert not control.connections_closed.wait(0.8)
        assert control.connection_subscriptions == 1
    assert control.closes.empty()


def test_delete_retries_survivors_on_a_shared_subscription(control, browser, monkeypatch):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (1.3,))
    monkeypatch.setattr("app.native.CONNECTION_INTERVAL", 1)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob"), opened("other")]))
    ref = directory(browser)["bob"]
    assert wait_for_users(browser)["counts"][ref] == 1
    reply = browser.post("/ssm/delete", auth=ADMIN, data={"username": "bob"}).raise_for_status()
    assert reply.json()["termination"] == {"result": "failed", "targets": 1, "remaining": 1, "new": 0}
    assert control.closes.get(timeout=1) == "original"
    assert ref not in wait_for_users(browser)["disconnect_tokens"]
    assert control.closes.get(timeout=4) == "original"
    assert control.closes.empty() and control.connection_subscriptions == 1


def test_import_during_delete_stops_later_batches_and_protects_the_new_admin(
    control, browser, monkeypatch, fake_ssm,
):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.1,))
    monkeypatch.setattr("app.native.CONNECTION_INTERVAL", 1)
    form = {"username": "bob", "identity_ref": directory(browser)["bob"]}
    flows = [opened(str(i), "bob") for i in range(9)]
    control.batches.put(pb.ConnectionEvents(reset=True, events=flows))
    assert wait_for_users(browser)["counts"][form["identity_ref"]] == 9
    control.close_gate.clear()
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(browser.post, "/ssm/delete", auth=ADMIN, data=form)
        try:
            first = {control.closes.get(timeout=2) for _ in range(8)}
            assert first <= {str(i) for i in range(9)}
            csv = f"name,password,admin,expires_at,disabled,warp_key,warp_ipv6\nbob,{'b' * 20}==,false,,false,,\n"
            browser.post("/ssm/import", auth=ADMIN, files={"file": ("users.csv", csv)}).raise_for_status()
            browser.post("/ssm/admin", auth=ADMIN, data={"username": "bob", "admin": "true"}).raise_for_status()
            control.batches.put(pb.ConnectionEvents(events=[opened("replacement", "bob")]))
        finally:
            control.close_gate.set()
        report = pending.result(timeout=3).raise_for_status().json()
    assert report["superseded"] and report["termination"]["result"] == "unverified"
    assert browser.post("/ssm/delete", auth=ADMIN, data=form).status_code == 409
    assert browser.post("/ssm/delete", auth=ADMIN, data={"username": "bob"}).status_code == 403
    assert fake_ssm.users["bob"]["uPSK"] == "b" * 24
    ref = directory(browser)["bob"]
    sample = wait_for_users(browser, after=wait_for_users(browser)["observed_at"])
    assert sample["counts"][ref] is None and ref not in sample["last_activity"]
    assert control.closes.empty()


def test_delete_preserves_success_during_native_outage_and_never_recovers_by_name(
    control, user_store, monkeypatch, caplog,
):
    monkeypatch.setenv("APP_ADMIN_PASSWORD", "secret")
    monkeypatch.setattr("app.native.CONNECTION_INTERVAL", 1)
    user_store.add(name="bob", password="b" * 20 + "==")
    control.error = "private-native-outage"
    with TestClient(app, base_url=ORIGIN) as client:
        reply = client.post("/ssm/delete", auth=ADMIN, data={"username": "bob"}).raise_for_status()
        assert reply.json()["deleted"] == "bob" and reply.json()["authentication"] == "removed"
        assert reply.json()["termination"]["result"] == "unavailable"
        assert "private-native-outage" not in reply.text + caplog.text

    control.error = None
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("survivor", "bob")]))
    with TestClient(app, base_url=ORIGIN) as client:
        assert "bob" not in directory(client)
        assert wait_for_users(client)["counts"] == {}
        assert control.closes.empty()


def test_delete_retry_only_closes_original_ids_after_a_gap(control, browser, fake_ssm, monkeypatch):
    monkeypatch.setattr("app.disconnect.RETRY_SECONDS", (0.4,))
    monkeypatch.setattr("app.native.CONNECTION_INTERVAL", 1)
    control.batches.put(pb.ConnectionEvents(reset=True, events=[opened("original", "bob")]))
    reply = browser.post("/ssm/delete", auth=ADMIN, data={"username": "bob"}).raise_for_status()
    assert reply.json()["termination"]["result"] == "failed"
    assert control.closes.get(timeout=1) == "original"
    assert control.connections_closed.wait(1)
    control.connections_closed.clear()

    # SSM can admit and remove another owner between observations. Its new flow
    # can survive alongside the original even though the directory is empty.
    assert "bob" not in fake_ssm.users
    control.batches.put(pb.ConnectionEvents(reset=True, events=[
        opened("original", "bob"), opened("later", "bob"), opened("unrelated"),
    ]))
    assert control.connections_closed.wait(3)
    assert control.closes.get(timeout=1) == "original" and control.closes.empty()
