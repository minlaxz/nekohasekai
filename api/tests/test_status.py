"""Live instance status through the admin HTTP surface."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from queue import Queue
from threading import Event

import grpc
import pytest
from fastapi.testclient import TestClient

from app import auth
from app.main import app
from app.native import started_service_pb2 as pb
from app.native import started_service_pb2_grpc as rpc

STATUS = "/ssm/status"
ADMIN = ("admin", "secret")
ORIGIN = "https://vpn.example"


@pytest.fixture(autouse=True)
def opt_out(monkeypatch):
    monkeypatch.delenv("SING_BOX_API_ENABLED", raising=False)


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


class NativeService(rpc.StartedServiceServicer):
    """Control the native client through the three RPCs on a loopback peer."""

    def __init__(self):
        self.started = int(time.time() * 1000) - 75_000
        self.version = 4
        self.error = None
        self.frames = Queue()
        self.subscriptions = 0
        self.closed = Event()

    def GetVersion(self, request, context):
        if self.error:
            context.abort(grpc.StatusCode.UNAVAILABLE, self.error)
        return pb.Version(apiVersion=self.version, version="1.14.2")

    def GetStartedAt(self, request, context):
        return pb.StartedAt(startedAt=self.started)

    def SubscribeStatus(self, request, context):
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
    with ThreadPoolExecutor(max_workers=4) as pool:
        server = grpc.server(pool)
        rpc.add_StartedServiceServicer_to_server(peer, server)
        port = server.add_insecure_port("127.0.0.1:0")
        secret = tmp_path / "sing-box-api.secret"
        secret.write_text("a" * 64)
        secret.chmod(0o600)
        monkeypatch.setenv("SING_BOX_API_ENABLED", "true")
        monkeypatch.setenv("SING_BOX_API_PORT", str(port))
        monkeypatch.setenv("APP_INTERNAL_SING_BOX_HOST", "127.0.0.1")
        monkeypatch.setenv("APP_INTERNAL_SING_BOX_SECRET_FILE", str(secret))
        server.start()
        try:
            yield peer
        finally:
            server.stop(0).wait()
            for _ in range(peer.subscriptions):
                peer.frames.put(None)


def wait_for_snapshot(browser, availability, *, after=None):
    deadline = time.monotonic() + 3
    while True:
        result = browser.get(STATUS, auth=ADMIN).json()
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
