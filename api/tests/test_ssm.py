import asyncio
import base64
import json
import os
import subprocess
import sys
from datetime import timedelta
from functools import partial
from html import unescape
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.main import app  # noqa: E402
from app import lifecycle, main, store  # noqa: E402
from app import ssm_api  # noqa: E402
from app.routes import ssm  # noqa: E402
from app.utils import MeshValidationError, ssm_key  # noqa: E402

ADMIN = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
JSON = {**ADMIN, "Accept": "application/json"}
HTML = {**ADMIN, "Accept": "text/html,*/*;q=0.8"}
ALICE_PROFILE = {"j": "alice", "k": "a" * 20 + "==", "dp": "/q"}


@pytest.fixture
def client(monkeypatch, user_store, fake_ssm):
    store.add(name="alice", password="a" * 20 + "==")
    monkeypatch.setattr(ssm, "APP_HOST", "vpn.example")
    monkeypatch.setenv("APP_ADMIN_PASSWORD", "secret")
    monkeypatch.delenv("APP_ADMIN_USER", raising=False)

    fake_ssm.users["alice"] = {"username": "alice", "uPSK": ssm_key("a" * 20 + "==")}
    c = TestClient(app)
    c.ssm = fake_ssm
    return c


@pytest.fixture
def mesh_client(client, monkeypatch):
    template = main.load_template(Path(__file__).resolve().parents[2] / "scaffolds/client")
    monkeypatch.setattr(main, "load_template", lambda: template)
    monkeypatch.setattr(lifecycle, "load_template", lambda: template)
    monkeypatch.setattr(main, "build_profile", partial(main.build_profile, control_url="https://hs.example"))
    return client


ALIASES = ["7,192.168.0.101,10.254.7.101", "4,192.168.0.101,10.254.4.101"]


def _live(client, *names):
    for name in names:
        client.ssm.users[name] = {"username": name, "uPSK": name[0] * 24}


def _store_names(client):
    return [u["name"] for u in store.records()]


# --- auth -------------------------------------------------------------------


def test_no_credentials_is_401(client):
    assert client.post("/ssm/create", data={"username": "bob"}).status_code == 401
    assert client.get("/ssm/form").status_code == 401


def test_wrong_password_is_401(client):
    bad = {"Authorization": "Basic " + base64.b64encode(b"admin:nope").decode()}
    assert client.get("/ssm/form", headers=bad).status_code == 401


def test_unset_password_fails_closed(client, monkeypatch):
    monkeypatch.delenv("APP_ADMIN_PASSWORD")
    assert client.get("/ssm/form", headers=ADMIN).status_code == 401


def test_form_page_with_credentials(client):
    r = client.get("/ssm/form", headers=ADMIN)
    assert r.status_code == 200
    assert 'name="username"' in r.text and 'name="months"' in r.text
    assert "custom_upsk" not in r.text and "platform" not in r.text


# --- create -----------------------------------------------------------------


def test_create_json(client):
    r = client.post("/ssm/create", data={"username": "bob"}, headers=JSON)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["username"] == "bob"
    assert len(body["uPSK"]) == 22 and body["uPSK"].endswith("==")
    assert body["import_url"] == f"https://vpn.example/i?j=bob&k={body['uPSK']}"
    assert body["config_url"] == f"https://vpn.example/c?j=bob&k={body['uPSK']}"
    assert "bob" in client.ssm.users and "bob" in _store_names(client)
    # ssm-api gets the SS-2022 key; the file and the user keep `k` (#24)
    assert client.ssm.users["bob"]["uPSK"] == ssm_key(body["uPSK"])
    assert store.get("bob")["password"] == body["uPSK"]


def test_create_html_for_browser(client):
    r = client.post("/ssm/create", data={"username": "bob"}, headers=HTML)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "https://vpn.example/c?j=bob&amp;k=" in r.text


def test_create_duplicate_is_409(client):
    r = client.post("/ssm/create", data={"username": "alice"}, headers=JSON)
    assert r.status_code == 409
    assert _store_names(client) == ["alice"]


@pytest.mark.parametrize("name", ["", "-bob", "bob!", "b" * 33, "a b"])
def test_create_bad_username_is_400(client, name):
    r = client.post("/ssm/create", data={"username": name}, headers=JSON)
    assert r.status_code == 400
    assert name not in client.ssm.users


@pytest.mark.parametrize("name", ["HP_HM", "kma-km-ios", "r1", "x" * 32])
def test_create_accepts_existing_name_shapes(client, name):
    assert client.post("/ssm/create", data={"username": name}, headers=JSON).status_code == 200


def test_create_with_ssm_api_down_is_502(client, monkeypatch):
    async def down(username, upsk):
        raise ssm_api.SsmUnavailable("ssm-api is down")

    monkeypatch.setattr(client.ssm, "add_user", down)
    assert client.post("/ssm/create", data={"username": "bob"}, headers=JSON).status_code == 502
    assert _store_names(client) == ["alice"]  # so the admin can create bob again


# --- delete -----------------------------------------------------------------


def test_delete(client):
    r = client.post("/ssm/delete", data={"username": "alice"}, headers=JSON)
    assert r.status_code == 200
    assert r.json() == {
        "deleted": "alice", "authentication": "removed",
        "termination": {"result": "unavailable", "targets": 0, "remaining": None, "new": None},
    }
    assert "alice" not in client.ssm.users and _store_names(client) == []


@pytest.mark.parametrize("stored", [True, False])
def test_delete_marks_a_changed_credential_during_removal_as_disputed(client, monkeypatch, stored):
    if not stored:
        store.delete("alice")
    original = activity_row(client)["identity_ref"]

    async def replace(name):
        client.ssm.users[name] = {"username": name, "uPSK": "x" * 24}

    monkeypatch.setattr(client.ssm, "remove_user", replace)
    form = {"username": "alice", "identity_ref": original}
    reply = client.post("/ssm/delete", headers=JSON, data=form)
    assert reply.status_code == 409 and reply.json()["authentication"] == "mismatch"
    assert reply.json()["deleted"] is None and reply.json()["termination"]["result"] == "not_attempted"
    assert client.ssm.users["alice"]["uPSK"] == "x" * 24
    _live(client, "alice")
    row = activity_row(client)
    assert row["ambiguous"]
    assert (row["identity_ref"] == original) is stored


def test_delete_unknown_is_404(client):
    assert client.post("/ssm/delete", data={"username": "ghost"}, headers=JSON).status_code == 404


# --- stats ------------------------------------------------------------------


def test_stats_json(client, monkeypatch):
    client.ssm.stats_rows = [{"username": "alice", "downlinkBytes": 1}]
    r = client.get("/ssm/server/v1/users", headers=JSON)
    result = r.json()
    assert result["users"][0].pop("identity_ref")
    assert result == {"users": [{
        "username": "alice", "identity": "Matched", "ambiguous": False, "downlinkBytes": 1, "uPSK": ssm_key("a" * 20 + "=="), "downlinkBytesHuman": "1 B",
        "expires_at": None, "expired": False, "disabled": False, "last_fetch": None, "last_activity": None,
    }]}
    r = client.get("/ssm/server/v1/users", headers=HTML)
    assert r.headers["content-type"].startswith("text/html")


def test_dashboard_import_links_use_stored_psks(client, frozen):
    store.update("alice", admin=True)
    _add_entry(client, "old", expires_at="2026-01-01T00:00:00+00:00")
    _add_entry(client, "bob", disabled=True)
    _live(client, "live-only")
    client.ssm.stats_rows = [{"username": "alice"}, {"username": "live-only", "uPSK": "live-key"}]
    response = client.get("/ssm/server/v1/users", headers=HTML)
    assert response.headers["cache-control"] == "no-store"
    html = response.text
    for name in ("alice", "old", "bob"):
        psk = name[0] * 20 + "=="
        assert f'data-import-url="https://vpn.example/i?j={name}&amp;k={psk}"' in html
        assert f"<summary>View PSK</summary><code>{psk}</code>" in html
    assert ssm_key("a" * 20 + "==") not in html
    assert "live-key" not in html
    assert 'disabled title="No stored user record"' in html
    assert html.count("data-import-url=") == 3


def test_dashboard_import_link_preserves_base64_characters(client, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "APP_HOST", "vpn.example")
    psk = "+/" * 10 + "=="
    store.update("alice", password=psk)
    client.ssm.users["alice"]["uPSK"] = ssm_key(psk)
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    link = unescape(html.split('data-import-url="')[1].split('"')[0])
    page = client.get(link)
    deep_link = unescape(page.text.split('href="')[1].split('"')[0])
    config = urlsplit(parse_qs(urlsplit(deep_link).query)["url"][0])
    assert (config.scheme, config.netloc, config.path) == ("https", "vpn.example", "/c")
    assert parse_qs(config.query) == {"j": ["alice"], "k": [psk]}


def test_dashboard_does_not_copy_without_public_host(client, monkeypatch):
    monkeypatch.setattr(ssm, "APP_HOST", "")
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    assert 'disabled title="Public host unavailable"' in html
    assert "data-import-url=" not in html


@pytest.mark.parametrize("kind", ["regular", "admin", "ssm-only"])
def test_reset_usage(mesh_client, monkeypatch, frozen, kind):
    from app import utils

    client = mesh_client
    if kind == "admin":
        store.update("alice", admin=True)
    elif kind == "ssm-only":
        store.delete("alice")
    monkeypatch.setattr(utils, "APP_DEFAULT_QUOTA_IN_BYTES", 10)
    alice = client.ssm.users["alice"]
    alice.update(uplinkBytes=20, downlinkBytes=80, tcpSessions=3)
    _live(client, "bob")
    client.ssm.stats_rows = [alice, {"username": "bob", "downlinkBytes": 9}]
    action = "/ssm/reset-usage"
    form = {"username": "alice"}

    assert client.get("/help", params=ALICE_PROFILE).status_code == 404
    assert client.post(action, data=form).status_code == 401
    assert "Reset usage for alice?" in client.get("/ssm/server/v1/users", headers=HTML).text
    response = client.post(action, data=form, headers=HTML, follow_redirects=False)
    assert response.status_code == 303
    page = response.headers["location"]
    assert page == "/ssm/server/v1/users"
    bob, row = TestClient(app).get(page, headers=JSON).json()["users"]
    assert bob["downlinkBytes"] == 9
    assert row["uplinkBytesHuman"] == row["downlinkBytesHuman"] == "0 B"
    assert row["tcpSessions"] == 3
    assert (alice["uplinkBytes"], alice["downlinkBytes"]) == (20, 80)

    alice.update(uplinkBytes=22, downlinkBytes=88)
    row = client.get(page, headers=JSON).json()["users"][1]
    assert (row["uplinkBytes"], row["downlinkBytes"]) == (2, 8)
    assert client.get("/help", params=ALICE_PROFILE).status_code == 200
    assert client.get("/c", params=ALICE_PROFILE).status_code == 200
    monkeypatch.setattr(lifecycle, "now", lambda: frozen + timedelta(seconds=1))
    alice["uplinkBytes"] += 1
    _assert_profile_denied(client, ALICE_PROFILE)
    assert activity_row(client)["last_fetch"] == (None if kind == "ssm-only" else frozen.isoformat())
    assert client.post(action, data=form, headers=JSON).json() == form
    assert client.get("/help", params=ALICE_PROFILE).status_code == 200


def test_reset_all_usage_includes_admins_and_live_users_awaiting_import(client, frozen):
    _add_entry(client, "root", admin=True)
    _add_entry(client, "old", expires_at="2026-01-01T00:00:00+00:00")
    _add_entry(client, "bob", disabled=True)
    _add_entry(client, "waiting")
    alice = client.ssm.users["alice"]
    alice.update(uplinkBytes=20, downlinkBytes=30, tcpSessions=2)
    _live(client, "root", "live", "old", "bob")
    client.ssm.stats_rows = [
        alice, {"username": "root", "uplinkBytes": 25}, {"username": "live", "downlinkBytes": 10},
        {"username": "old", "downlinkBytes": 50}, {"username": "bob", "downlinkBytes": 15},
    ]
    before = store.records()
    action = "/ssm/reset-all-usage"
    page = client.get("/ssm/server/v1/users", headers=HTML).text
    assert page.index("Renew user") < page.index("Reset all usage") < page.index("Import or export CSV")
    assert "confirm('Reset upload and download usage for all live users" in page
    assert client.post(action, headers=JSON).json() == {"reset": 3}
    assert set(store.usage_baselines()) == {"alice", "root", "live"}
    assert store.records() == before
    alice["uplinkBytes"] += 3
    rows = {r["username"]: r for r in client.get("/ssm/server/v1/users", headers=JSON).json()["users"]}
    assert rows["alice"]["tcpSessions"] == 2
    assert (rows["alice"]["uplinkBytes"], rows["alice"]["downlinkBytes"]) == (3, 0)
    assert rows["root"]["uplinkBytes"] == rows["live"]["downlinkBytes"] == 0
    assert rows["old"]["downlinkBytes"] == 50 and rows["bob"]["downlinkBytes"] == 15
    response = client.post(action, headers=HTML, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/ssm/server/v1/users"
    assert store.usage_baseline("alice").uplink == 23


def test_reset_all_usage_empty_and_unavailable(client):
    assert client.post("/ssm/reset-all-usage", headers=JSON).json() == {"reset": 0}
    client.ssm.down = True
    assert client.post("/ssm/reset-all-usage", headers=JSON).status_code == 502
    assert not store.usage_baselines()


def test_bulk_reset_rolls_back_on_write_failure(client):
    from sqlalchemy.exc import IntegrityError

    _live(client, "bob")
    client.ssm.stats_rows = [{"username": "alice", "downlinkBytes": 5}, {"username": "bob", "uplinkBytes": 3}]
    with store.engine.begin() as db:
        db.exec_driver_sql("""
            CREATE TRIGGER fail_second BEFORE INSERT ON usage_baselines WHEN NEW.name = 'bob'
            BEGIN SELECT RAISE(ABORT, 'failed second write'); END
        """)
    with pytest.raises(IntegrityError, match="failed second write"):
        client.post("/ssm/reset-all-usage", headers=JSON)
    assert not store.usage_baselines()


def test_reset_requires_live_user_and_new_counters_after_enable(client):
    form = {"username": "alice"}
    client.ssm.users["alice"].update(uplinkBytes=20, downlinkBytes=80)
    client.ssm.stats_rows = [client.ssm.users["alice"]]
    assert client.post("/ssm/reset-usage", data=form, headers=JSON).status_code == 200
    client.ssm.down = True
    assert client.post("/ssm/reset-usage", data=form, headers=JSON).status_code == 502
    client.ssm.down = False
    assert client.post("/ssm/disable", data=form, headers=JSON).status_code == 200
    assert "/ssm/reset-usage" not in client.get("/ssm/server/v1/users", headers=HTML).text
    assert client.post("/ssm/reset-usage", data=form, headers=JSON).status_code == 404
    assert client.post("/ssm/enable", data=form, headers=JSON).status_code == 200
    client.ssm.stats_rows = [{"username": "alice", "uplinkBytes": 21, "downlinkBytes": 5}]
    row = client.get("/ssm/server/v1/users", headers=JSON).json()["users"][0]
    assert (row["uplinkBytes"], row["downlinkBytes"]) == (21, 5)


def test_last_fetch_kept_in_user_record(mesh_client, frozen):
    client = mesh_client
    client.ssm.stats_rows = [{"username": "alice", "downlinkBytes": 0}]
    assert not hasattr(ssm, "LAST_FETCH")

    def last_fetch():
        return store.get("alice")["last_fetch"]

    assert client.get("/c?j=alice&k=bad&dp=/q").status_code == 400
    assert client.get("/i", params=ALICE_PROFILE).status_code == 200
    assert last_fetch() is None
    assert client.get("/c", params=ALICE_PROFILE).status_code == 200
    assert last_fetch() == frozen.isoformat()
    assert ssm._ago(frozen.isoformat()) == "just now" and ssm._ago(None) == "never"

    # Restart: the stats page reads it back from the database, not process memory.
    rows = TestClient(app).get("/ssm/server/v1/users", headers=JSON).json()["users"]
    assert rows[0]["last_fetch"] == frozen.isoformat()

    assert client.post("/ssm/delete", data={"username": "alice"}, headers=JSON).status_code == 200
    assert client.post("/ssm/create", data={"username": "alice"}, headers=JSON).status_code == 200
    assert last_fetch() is None


@pytest.fixture
def activity_clock(monkeypatch, tmp_path, frozen):
    from app import usage

    monkeypatch.setattr(usage, "SSM_CACHE", tmp_path / "ssm-cache.json")
    monkeypatch.delenv("SING_BOX_USER_ACTIVITY_ENABLED", raising=False)
    monkeypatch.setenv("SING_BOX_API_ENABLED", "false")
    boots = tmp_path / "ssm-boots"
    boots.write_text("a" * 64 + "\n")

    class MinuteScheduler:
        def __init__(self):
            self.jobs = []

        def add_job(self, job, trigger, *, seconds, next_run_time=None):
            assert trigger == "interval" and seconds == 60
            self.jobs.append(job)

        def start(self):
            clock.jobs = self.jobs

        def shutdown(self):
            pass

    class Clock:
        at = frozen

        def tick(self, browser, *, ssm_down=False):
            self.at += timedelta(minutes=1)
            for job in self.jobs:
                try:
                    browser.portal.call(job)
                except ssm_api.SsmUnavailable:
                    if not ssm_down:
                        raise

    clock = Clock()
    monkeypatch.setattr(main, "AsyncIOScheduler", MinuteScheduler)
    monkeypatch.setattr(lifecycle, "now", lambda: clock.at)
    return clock, boots


def activity_row(browser, username="alice"):
    response = browser.get("/ssm/server/v1/users", headers=JSON)
    response.raise_for_status()
    return next(row for row in response.json()["users"] if row["username"] == username)


def test_background_activity_appears_on_dashboard_and_survives_worker_restart(mesh_client, activity_clock):
    clock, _ = activity_clock
    counters = {"username": "alice", "uplinkBytes": 100, "downlinkBytes": 200}
    mesh_client.ssm.stats_rows = [counters]
    with mesh_client as browser:
        clock.tick(browser)  # Baseline with no dashboard request or native connection subscription.
        counters["downlinkBytes"] += 1
        clock.tick(browser)
        observed = clock.at.isoformat()
        row = activity_row(browser)
        assert row["last_activity"] == observed
        status = browser.get("/ssm/status", headers=ADMIN).raise_for_status().json()["user_connections"]
        assert status["availability"] == "Disabled"
        assert status["last_activity"] == {row["identity_ref"]: observed}
        page = browser.get("/ssm/server/v1/users", headers=HTML)
        assert f'<time datetime="{observed}">just now</time>' in page.text
        assert "Last activity" in page.text and "Last fetch" in page.text
        assert store.get("alice")["last_activity"] is None
        cross_origin = browser.get("/ssm/server/v1/users", headers={**JSON, "Origin": "https://elsewhere.example"})
        assert cross_origin.json()["users"][0]["last_activity"] is None

        # Only the profile delivery timestamp changes on a profile request.
        clock.tick(browser)
        browser.get("/c", params=ALICE_PROFILE).raise_for_status()
        row = activity_row(browser)
        assert row["last_fetch"] == clock.at.isoformat() and row["last_activity"] == observed
        assert store.get("alice")["last_activity"] == observed

        counters["downlinkBytes"] += 1
        clock.tick(browser)
        observed = clock.at.isoformat()
        assert activity_row(browser)["last_activity"] == observed

    counters["uplinkBytes"] += 100  # Bytes across a worker restart establish a new baseline.
    with mesh_client as browser:
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == observed
        assert activity_row(browser)["uplinkBytes"] == 200


@pytest.mark.parametrize("gap", ["outage", "missed minute", "restart", "counter drop", "missing stats", "disappearance"])
def test_activity_requires_consecutive_trustworthy_samples(client, activity_clock, gap):
    clock, boots = activity_clock
    counters = {"username": "alice", "uplinkBytes": 100, "downlinkBytes": 200, "tcpSessions": 1}
    client.ssm.stats_rows = [counters]
    with client as browser:
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] is None
        counters["uplinkBytes"] += 1
        clock.tick(browser)
        first = clock.at.isoformat()
        assert activity_row(browser)["last_activity"] == first

        if gap == "outage":
            client.ssm.down = True
            clock.tick(browser, ssm_down=True)
            client.ssm.down = False
        elif gap == "missed minute":
            clock.at += timedelta(minutes=1)
        elif gap == "restart":
            with boots.open("a") as log:
                log.write("b" * 64 + "\n")
        elif gap == "counter drop":
            counters["downlinkBytes"] = 100
        elif gap == "missing stats":
            client.ssm.stats_rows = []
            clock.tick(browser)
            client.ssm.stats_rows = [counters]
        elif gap == "disappearance":
            del client.ssm.users["alice"]
            clock.tick(browser)  # Reconcile re-adds the still-active User record.

        counters["uplinkBytes"] += 500
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == first
        counters["tcpSessions"] += 1
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == first
        counters["downlinkBytes"] += 1
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == clock.at.isoformat()


def test_activity_survives_access_changes_and_usage_resets(client, activity_clock):
    clock, _ = activity_clock
    client.ssm.stats_rows = [counters := {"username": "alice", "uplinkBytes": 100, "downlinkBytes": 1}]
    with client as browser:
        clock.tick(browser)
        counters["uplinkBytes"] += 10
        clock.tick(browser)
        observed = clock.at.isoformat()
        browser.post("/ssm/reset-usage", data={"username": "alice"}, headers=JSON).raise_for_status()
        clock.tick(browser)
        row = activity_row(browser)
        assert row["last_activity"] == observed and row["uplinkBytes"] == 0
        for action, fields in [("disable", {}), ("renew", {"months": 1}), ("enable", {})]:
            browser.post(f"/ssm/{action}", data={"username": "alice", **fields}, headers=JSON).raise_for_status()
            assert activity_row(browser)["last_activity"] == observed

        # The re-added identity may surpass its old counters before the next tick.
        counters["uplinkBytes"] += 500
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == observed
        counters["uplinkBytes"] += 1
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == clock.at.isoformat()


def test_activity_stays_with_its_identity_and_out_of_csv(client, activity_clock):
    clock, _ = activity_clock
    _live(client, "guest")
    alice = {"username": "alice", "uplinkBytes": 10, "downlinkBytes": 100}
    guest = {"username": "guest", "uplinkBytes": 1, "downlinkBytes": 10}
    client.ssm.stats_rows = [alice, guest]
    with client as browser:
        clock.tick(browser)
        alice["uplinkBytes"] += 1
        guest["downlinkBytes"] += 5
        clock.tick(browser)
        observed = clock.at.isoformat()
        assert activity_row(browser, "alice")["last_activity"] == observed
        assert activity_row(browser, "guest")["last_activity"] == observed

        csv = browser.get("/ssm/export", headers=ADMIN).text
        assert "guest" not in csv and "last_activity" not in csv and observed not in csv
        browser.post("/ssm/delete", data={"username": "alice"}, headers=JSON).raise_for_status()
        # Re-import the same username and PSK while an observation awaits its scheduled write.
        browser.post("/ssm/import", headers=JSON, files={"file": ("users.csv", csv)}).raise_for_status()
        alice["uplinkBytes"] += 1000
        clock.tick(browser)
        assert activity_row(browser, "alice")["last_activity"] is None

    with client as browser:
        assert activity_row(browser, "alice")["last_activity"] is None
        assert activity_row(browser, "guest")["last_activity"] is None


def test_disputed_raw_counters_do_not_update_last_activity(client, activity_clock):
    clock, boots = activity_clock
    client.ssm.stats_rows = [counters := {"username": "alice", "uplinkBytes": 10, "downlinkBytes": 100}]
    key = client.ssm.users["alice"]["uPSK"]
    with client as browser:
        clock.tick(browser)
        counters["uplinkBytes"] += 1
        clock.tick(browser)
        observed = clock.at.isoformat()
        client.ssm.users["alice"]["uPSK"] = "b" * 24
        counters["uplinkBytes"] += 1000
        clock.tick(browser)
        disputed = activity_row(browser)
        assert disputed["identity"] == "Identity mismatch" and disputed["last_activity"] is None

        client.ssm.users["alice"]["uPSK"] = key
        counters["uplinkBytes"] += 1000
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == observed
        boots.write_text(boots.read_text() + "b" * 64 + "\n")
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == observed
        counters["uplinkBytes"] += 1
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] == clock.at.isoformat()


def test_credential_change_during_a_raw_sample_does_not_stamp_the_old_identity(client, activity_clock, monkeypatch):
    clock, _ = activity_clock
    client.ssm.stats_rows = [counters := {"username": "alice", "uplinkBytes": 10, "downlinkBytes": 100}]
    with client as browser:
        clock.tick(browser)
        stats = client.ssm.stats

        async def replacement_stats():
            client.ssm.users["alice"]["uPSK"] = "b" * 24
            counters["uplinkBytes"] += 100
            return await stats()

        monkeypatch.setattr(client.ssm, "stats", replacement_stats)
        clock.tick(browser)
        monkeypatch.setattr(client.ssm, "stats", stats)
        assert activity_row(browser)["identity"] == "Identity mismatch"
    assert store.get("alice")["last_activity"] is None


def test_slow_background_stats_leave_profile_delivery_available(mesh_client, activity_clock, monkeypatch):
    clock, _ = activity_clock
    with mesh_client as browser:
        started = asyncio.Event()
        release = asyncio.Event()
        stats = mesh_client.ssm.stats

        async def slow_stats():
            started.set()
            await release.wait()
            return await stats()

        monkeypatch.setattr(mesh_client.ssm, "stats", slow_stats)
        tick = Thread(target=clock.tick, args=(browser,))
        tick.start()
        try:
            browser.portal.start_task_soon(started.wait).result(timeout=2)
            delivery = browser.portal.start_task_soon(
                lifecycle.profile_record, "alice", "a" * 20 + "==", 1000,
            )
            assert delivery.result(timeout=2)["name"] == "alice"
        finally:
            browser.portal.call(release.set)
            tick.join(timeout=5)
        assert not tick.is_alive()


def test_background_activity_respects_opt_out(client, activity_clock, monkeypatch):
    clock, _ = activity_clock
    monkeypatch.setenv("SING_BOX_USER_ACTIVITY_ENABLED", "false")
    client.ssm.stats_rows = [counters := {"username": "alice", "uplinkBytes": 10, "downlinkBytes": 100}]
    with client as browser:
        clock.tick(browser)
        counters["uplinkBytes"] += 1
        clock.tick(browser)
        assert activity_row(browser)["last_activity"] is None
        assert "activity-note" not in browser.get("/ssm/server/v1/users", headers=HTML).text
    assert store.get("alice")["last_activity"] is None


# --- expiry -----------------------------------------------------------------


def _entry(client, name):
    return store.get(name)


def _set_expiry(client, name, expires_at):
    store.update(name, expires_at=expires_at)


def _add_entry(client, name, **extra):
    store.add(name=name, password=name[0] * 20 + "==", **extra)


def test_create_html_shows_expiry(client, frozen):
    r = client.post("/ssm/create", data={"username": "bob", "months": 1}, headers=HTML)
    assert "2026-11-08T12:00:00+00:00" in r.text


@pytest.mark.parametrize("months", [-1, 7, "x"])
def test_create_months_out_of_range_is_400(client, months):
    r = client.post("/ssm/create", data={"username": "bob", "months": months}, headers=JSON)
    assert r.status_code == 400
    assert "bob" not in client.ssm.users


def test_renew_json(client, frozen):
    r = client.post("/ssm/renew", data={"username": "alice", "months": 1}, headers=JSON)
    assert r.status_code == 200, r.text
    assert r.json() == {"username": "alice", "expires_at": "2026-11-05T12:00:00+00:00"}


def test_renew_html_for_browser(client, frozen):
    r = client.post("/ssm/renew", data={"username": "alice", "months": 1}, headers=HTML)
    assert r.status_code == 200 and "2026-11-05T12:00:00+00:00" in r.text


@pytest.mark.parametrize("months", [0, 7, ""])
def test_renew_months_out_of_range_is_400(client, months):
    r = client.post("/ssm/renew", data={"username": "alice", "months": months}, headers=JSON)
    assert r.status_code == 400
    assert _entry(client, "alice")["expires_at"] is None


def test_stats_lists_expired_users(client, monkeypatch, frozen):
    _set_expiry(client, "alice", "2026-12-01T00:00:00+00:00")
    _add_entry(client, "old", expires_at="2026-01-01T00:00:00+00:00")

    client.ssm.stats_rows = [{"username": "alice", "downlinkBytes": 1}]
    rows = client.get("/ssm/server/v1/users", headers=JSON).json()["users"]
    for row in rows:
        assert row.pop("identity_ref")
    assert rows == [
        {"username": "alice", "identity": "Matched", "ambiguous": False, "downlinkBytes": 1, "uPSK": ssm_key("a" * 20 + "=="), "downlinkBytesHuman": "1 B",
         "expires_at": "2026-12-01T00:00:00+00:00", "expired": False, "disabled": False, "last_fetch": None, "last_activity": None},
        {"username": "old", "identity": "Inactive", "ambiguous": False, "uPSK": "o" * 20 + "==", "expires_at": "2026-01-01T00:00:00+00:00", "expired": True,
         "disabled": False, "last_fetch": None, "last_activity": None},
    ]
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    assert "old" in html and html.count('class="pill expired"') == 1
    assert 'action="/ssm/expiry"' in html and 'value="2026-12-01T00:00"' in html


def test_store_refuses_duplicate_psk(client):
    # SS-2022 identifies a user by key: two User records with one PSK would be one user to sing-box
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        store.add(name="alice-mac", password="a" * 20 + "==")
    assert _store_names(client) == ["alice"]


# --- set expiry -------------------------------------------------------------


def test_set_expiry_json(client, frozen):
    r = client.post("/ssm/expiry", data={"username": "alice", "expires_at": "2026-01-01T00:00"}, headers=JSON)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "username": "alice", "expires_at": "2026-01-01T00:00:00+00:00", "disabled": False,
        "authentication": "removed",
        "termination": {"result": "unavailable", "targets": 0, "remaining": None, "new": None},
    }


def test_set_expiry_html_redirects_to_stats(client, frozen):
    r = client.post(
        "/ssm/expiry",
        data={"username": "alice", "expires_at": "2027-01-01T00:00"},
        headers=HTML,
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/ssm/server/v1/users"
    assert _entry(client, "alice")["expires_at"] == "2027-01-01T00:00:00+00:00"


@pytest.mark.parametrize("action,data", [
    ("/ssm/admin", {"username": "alice", "admin": "true"}),
    ("/ssm/log-level", {"username": "alice", "log_level": "debug"}),
    ("/ssm/local-loopback", {"username": "alice", "local_loopback": "true"}),
    ("/ssm/reset-all-usage", {}),
])
def test_admin_actions_require_auth_and_same_origin(client, action, data):
    assert client.post(action, data=data).status_code == 401
    assert client.post(action, data=data, headers={**HTML, "origin": "https://other.example"}).status_code == 403


def test_dashboard_local_loopback_is_opt_in(client):
    action = "/ssm/local-loopback"
    page = "/ssm/server/v1/users"
    data = {"username": "alice", "identity_ref": store.get("alice")["identity_ref"]}
    html = client.get(page, headers=HTML).text
    assert f'action="{action}"' in html
    assert '<option value="false" selected>Off</option>' in html
    saved = client.post(action, data={**data, "local_loopback": "true"}, headers=HTML, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"] == page
    assert '<option value="true" selected>On</option>' in client.get(page, headers=HTML).text
    cleared = client.post(action, data={**data, "local_loopback": "false"}, headers=JSON)
    assert cleared.json() == {"username": "alice", "local_loopback": False}


def test_local_loopback_only_changes_the_selected_users_tun(mesh_client, monkeypatch, frozen):
    # The URL test tag changes at midnight in Myanmar.
    monkeypatch.setattr("time.time", frozen.timestamp)
    client = mesh_client
    _add_entry(client, "bob")
    _live(client, "bob")
    bob = {**ALICE_PROFILE, "j": "bob", "k": "b" * 20 + "=="}
    before = client.get("/c", params=ALICE_PROFILE).json()
    assert all("loopback_address" not in inbound for inbound in before["inbounds"])
    action = "/ssm/local-loopback"
    data = {"username": "alice", "local_loopback": "true"}
    client.post(action, data=data, headers=JSON).raise_for_status()
    enabled = client.get("/c", params=ALICE_PROFILE).json()
    tun = next(inbound for inbound in enabled["inbounds"] if inbound["type"] == "tun")
    assert tun.pop("loopback_address") == "10.7.0.1"
    assert enabled == before
    assert client.get("/c", params=bob).json()["inbounds"] == before["inbounds"]
    client.post(action, data={**data, "local_loopback": "false"}, headers=JSON).raise_for_status()
    assert client.get("/c", params=ALICE_PROFILE).json() == before


def test_local_loopback_and_mesh_alias_cannot_claim_the_same_address(mesh_client):
    client = mesh_client
    _set_mesh(client, "key").raise_for_status()
    alias = {"ts.accept_routes": "true", "ts.via": "7,192.168.0.101,10.7.0.1"}
    loopback = {"username": "alice", "local_loopback": "true"}
    client.post("/ssm/local-loopback", data=loopback, headers=JSON).raise_for_status()
    conflict = client.get("/c", params={**ALICE_PROFILE, **alias})
    assert conflict.status_code == 400 and "loopback" in conflict.text
    routing = {"username": "alice", **alias}
    saved = client.post("/ssm/mesh-routing", data=routing, headers=JSON)
    assert saved.status_code == 400 and saved.json()["field"] == "ts.via"
    client.post("/ssm/local-loopback", data={**loopback, "local_loopback": "false"}, headers=JSON).raise_for_status()
    client.post("/ssm/mesh-routing", data=routing, headers=JSON).raise_for_status()
    rejected = client.post("/ssm/local-loopback", data=loopback, headers=JSON)
    assert rejected.status_code == 400 and "10.7.0.1" in rejected.text
    client.get("/c", params=ALICE_PROFILE).raise_for_status()


def test_dashboard_log_level_and_profile_precedence(mesh_client, monkeypatch):
    client = mesh_client
    monkeypatch.setenv("APP_DEFAULT_LOG_LEVEL", "error")
    action = "/ssm/log-level"
    data = {"username": "alice", "identity_ref": store.get("alice")["identity_ref"]}

    def level(**params):
        return client.get("/c", params={**ALICE_PROFILE, **params}).json()["log"]["level"]

    assert level() == "error"
    saved = client.post(action, data={**data, "log_level": "debug"}, headers=HTML, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"] == "/ssm/server/v1/users"
    html = client.get(saved.headers["location"], headers=HTML).text
    assert 'action="/ssm/log-level"' in html and '<option value="debug" selected>' in html
    assert "Default (error)" in html
    select = html.split('<select name="log_level">')[1].split('</select>')[0]
    assert [option.split('"')[0] for option in select.split('<option value="')[1:]] == [
        "", "fatal", "error", "warn", "info", "debug", "trace",
    ]
    assert level() == level(ll="") == "debug"
    assert level(ll="fatal") == "fatal"
    assert level(ll="trace") == "trace"
    assert level() == "debug"
    _add_entry(client, "bob")
    _live(client, "bob")
    assert level(j="bob", k="b" * 20 + "==") == "error"
    help_page = client.get("/help", params=ALICE_PROFILE).text
    assert "<td>debug</td>" in next(line for line in help_page.splitlines() if "<code>ll</code>" in line)
    fatal = client.post(action, data={**data, "log_level": "fatal"}, headers=JSON)
    assert fatal.json() == {"username": "alice", "log_level": "fatal"}
    assert level() == "fatal"
    assert level(ll="warn") == "warn"
    cleared = client.post(action, data={**data, "log_level": ""}, headers=JSON)
    assert cleared.json() == {"username": "alice", "log_level": None}
    assert level() == "error"


def test_invalid_log_level_and_stale_user_leave_default_unchanged(client):
    before = store.get("alice")
    for values, status in [
        ({"log_level": "verbose"}, 400),
        ({"log_level": "warn", "identity_ref": "old"}, 409),
        ({"username": "missing", "log_level": "info"}, 404),
    ]:
        response = client.post("/ssm/log-level", data={"username": "alice", **values}, headers=JSON)
        assert response.status_code == status
    assert store.get("alice") == before


def test_admin_flag_and_protections_follow_dashboard_changes(client):
    before = store.get("alice")
    action = "/ssm/admin"
    page = "/ssm/server/v1/users"
    assert "Make admin" in client.get(page, headers=HTML).text
    for _ in range(2):
        response = client.post(action, data={"username": "alice", "admin": "true"}, headers=JSON)
        assert response.json() == {"username": "alice", "admin": True}
    assert store.get("alice") == {**before, "admin": True}
    html = client.get(page, headers=HTML).text
    assert '<span class="pill admin">Admin</span>' in html and "Remove admin" in html
    for path in ("/ssm/disable", "/ssm/delete"):
        assert path not in html
        assert client.post(path, data={"username": "alice"}, headers=JSON).status_code == 403
    response = client.post(action, data={"username": "alice", "admin": "false"}, headers=HTML, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == page
    assert store.get("alice") == before
    assert client.post("/ssm/disable", data={"username": "alice"}, headers=JSON).status_code == 200


def test_admin_flag_requires_an_enabled_record_and_explicit_state(client):
    store.update("alice", disabled=True)
    client.ssm.stats_rows = [{"username": "live"}]
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    assert 'action="/ssm/admin"' not in html
    for user, state, status in [("alice", "true", 400), ("live", "true", 404), ("alice", "unknown", 400)]:
        assert client.post("/ssm/admin", data={"username": user, "admin": state}, headers=JSON).status_code == status
    assert not store.get("alice")["admin"]
    store.update("alice", admin=True)  # A disabled admin imported before the new CSV rule.
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    assert "Enable user" in html and "Remove admin" in html


# --- disable / enable -------------------------------------------------------


@pytest.mark.parametrize("path,disabled", [("/ssm/disable", True), ("/ssm/enable", False)])
def test_disable_enable_json(client, frozen, path, disabled):
    r = client.post(path, data={"username": "alice"}, headers=JSON)
    assert r.status_code == 200, r.text
    if disabled:
        assert r.headers["cache-control"] == "no-store"
        assert r.json() == {
            "username": "alice", "disabled": True, "authentication": "removed",
            "termination": {"result": "unavailable", "targets": 0, "remaining": None, "new": None},
        }
    else:
        assert r.json() == {"username": "alice", "disabled": False}


@pytest.mark.parametrize("path", ["/ssm/disable", "/ssm/delete"])
def test_admin_entry_is_403(client, path):
    _add_entry(client, "root", admin=True)
    client.ssm.users["root"] = {"username": "root"}
    assert client.post(path, data={"username": "root"}, headers=JSON).status_code == 403
    assert "root" in client.ssm.users and "root" in _store_names(client)


def test_disable_html_reports_saved_policy_and_rejects_retry_after_enable(client, frozen):
    form = {"username": "alice"}
    client.ssm.down = True
    reply = client.post("/ssm/disable", data=form, headers=HTML)
    assert reply.status_code == 502 and reply.headers["cache-control"] == "no-store"
    assert "Disabled" in reply.text and "Could not verify" in reply.text
    assert "Termination" in reply.text and "No attempt" in reply.text
    assert "Mesh enrollment" in reply.text
    assert "Retry enforcement" in reply.text
    retry = reply.text.split('name="retry" value="')[1].split('"')[0]
    client.ssm.down = False
    client.post("/ssm/enable", data=form, headers=JSON).raise_for_status()
    assert client.post("/ssm/disable", data={**form, "retry": retry}, headers=JSON).status_code == 409
    assert not activity_row(client)["disabled"] and "alice" in client.ssm.users


def test_delete_html_keeps_the_outcome_after_the_row_disappears(client):
    reply = client.post("/ssm/delete", data={"username": "alice"}, headers=HTML).raise_for_status()
    assert reply.headers["cache-control"] == "no-store"
    assert "Deleted alice" in reply.text and "Removal verified in SSM" in reply.text
    assert "Connection control unavailable" in reply.text and "Retry enforcement" not in reply.text
    assert "alice" not in _store_names(client)


@pytest.mark.parametrize("outcome", ["error", "still_present"])
def test_delete_requires_verified_removal_and_sanitizes_failure(client, monkeypatch, caplog, outcome):
    async def unsuccessful(name):
        if outcome == "error":
            raise ssm_api.SsmUnavailable("private-ssm-error")

    monkeypatch.setattr(client.ssm, "remove_user", unsuccessful)
    reply = client.post("/ssm/delete", data={"username": "alice"}, headers=JSON)
    assert reply.status_code == 502 and reply.headers["cache-control"] == "no-store"
    assert reply.json()["deleted"] is None
    assert reply.json()["authentication"] == ("pending" if outcome == "still_present" else "uncertain")
    assert reply.json()["termination"]["result"] == "not_attempted"
    assert "private-ssm-error" not in reply.text + caplog.text
    assert "alice" in _store_names(client) and "alice" in client.ssm.users


def test_enable_html_redirects_to_stats(client, frozen):
    r = client.post("/ssm/enable", data={"username": "alice"}, headers=HTML, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ssm/server/v1/users"


def test_stats_lists_disabled_users_with_buttons(client, monkeypatch, frozen):
    _add_entry(client, "bob", disabled=True)
    _add_entry(client, "root", admin=True)

    _live(client, "root", "stranger")
    client.ssm.stats_rows = [{"username": "alice"}, {"username": "root"}, {"username": "stranger"}]
    rows = client.get("/ssm/server/v1/users", headers=JSON).json()["users"]
    assert [(r["username"], r["disabled"]) for r in rows] == [
        ("alice", False), ("root", False), ("stranger", False), ("bob", True)
    ]
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    assert 'class="pill disabled"' in html
    assert html.count('action="/ssm/disable"') == 1  # alice; not root (admin), not stranger (memory only)
    assert html.count('action="/ssm/enable"') == 1  # bob
    assert html.count('action="/ssm/delete"') == 3  # alice, stranger, bob; not root
    assert "confirm(" in html


# --- domain error bodies ------------------------------------------------------


def _bad_field_body(field, msg):
    detail = {"loc": ["body", field], "msg": msg, "type": "value_error.invalid"}
    return {"message": f"1 validation error:\n  {detail!r}"}


@pytest.mark.parametrize(
    "path,data,status,body",
    [
        ("/ssm/renew", {"username": "ghost", "months": 1}, 404,
         {"message": "The resource you are looking for is not found."}),
        ("/ssm/create", {"username": "alice"}, 409, {"detail": "User 'alice' already exists"}),
        ("/ssm/disable", {"username": "root"}, 403, {"detail": "User 'root' is an admin entry"}),
        ("/ssm/expiry", {"username": "alice", "expires_at": "tomorrow"}, 400,
         _bad_field_body("expires_at", "must be ISO 8601, e.g. 2026-12-31T00:00 (UTC when no zone is given)")),
        ("/ssm/mesh", {"username": "alice", "ts_auth_key": "a b"}, 400,
         _bad_field_body("ts_auth_key", "must not contain whitespace")),
    ],
)
def test_lifecycle_errors_keep_their_http_bodies(client, path, data, status, body):
    _add_entry(client, "root", admin=True)
    r = client.post(path, data=data, headers=JSON)
    assert (r.status_code, r.json()) == (status, body)


def test_import_rejected_keeps_its_http_body(client):
    r = client.post("/ssm/import", files={"file": ("u.csv", "name,password\n")}, headers=JSON)
    assert r.status_code == 400
    assert r.json() == {"detail": [f"row 1: missing column '{c}'" for c in lifecycle.CSV_FIELDS[2:]]}


# --- User export ------------------------------------------------------------


def test_export_needs_admin(client):
    assert client.get("/ssm/export").status_code == 401


def test_export_is_a_csv_download(client):
    r = client.get("/ssm/export", headers=ADMIN)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["content-disposition"] == 'attachment; filename="users.csv"'
    assert r.headers["cache-control"] == "no-store"
    assert r.text == lifecycle.export_csv()


def test_dashboard_links_export(client, monkeypatch):
    client.ssm.stats_rows = []
    assert 'href="/ssm/export"' in client.get("/ssm/server/v1/users", headers=HTML).text


# --- User import ------------------------------------------------------------

HEADER = "name,password,admin,expires_at,disabled,warp_key,warp_ipv6"
BOB = f"bob,{'b' * 20}==,false,,false,,"


def _import(client, *lines, headers=JSON):
    body = "\n".join(lines) + "\n"
    return client.post(
        "/ssm/import", files={"file": ("users.csv", body, "text/csv")}, headers=headers, follow_redirects=False
    )


def test_csv_round_trip_keeps_credentials_and_access_without_mesh_or_last_fetch(mesh_client, frozen):
    client = mesh_client
    store.update(
        "alice", admin=True, warp_key=WG_KEY, warp_ipv6="2606::1/128", last_fetch=frozen.isoformat(),
        ts_auth_key="private-mesh-key",
    )
    data = {"username": "alice", "ts.advertise_routes": "10.1.0.0/16,fd00::/64",
            "ts.advertise_exit_node": "true", "ts.accept_routes": "true", "ts.via": ALIASES}
    assert client.post("/ssm/mesh-routing", data=data, headers=JSON).status_code == 200
    assert store.get("alice")["ts_via"] == ALIASES
    _add_entry(client, "bob", disabled=True, expires_at="2027-01-01T00:00:00+00:00", ts_exit_node="gateway")
    exported = client.get("/ssm/export", headers=ADMIN)
    assert exported.status_code == 200
    assert exported.text.splitlines() == [
        HEADER,
        f"alice,{'a' * 20}==,true,,false,{WG_KEY},2606::1/128",
        f"bob,{'b' * 20}==,false,2027-01-01T00:00:00+00:00,true,,",
    ]

    store.delete("alice")
    store.delete("bob")
    client.ssm.users.clear()
    response = _import(client, exported.text)
    assert (response.status_code, response.json()) == (200, {"added": ["alice", "bob"]})
    assert set(client.ssm.users) == {"alice"}
    assert client.get("/ssm/export", headers=ADMIN).text == exported.text
    for user in store.records():
        assert user["last_fetch"] is None
        assert not any(value for key, value in user.items() if key.startswith("ts_"))


def test_import_answers_the_added_names(client):
    r = _import(client, HEADER, BOB)
    assert (r.status_code, r.json()) == (200, {"added": ["bob"]})
    assert "bob" in client.ssm.users


@pytest.mark.parametrize(
    "columns,secret",
    [
        (["ts_auth_key"], ""),
        (
            ["ts_auth_key", "ts_advertise_routes", "ts_advertise_exit_node", "ts_accept_routes", "ts_exit_node"],
            "do-not-echo-this-key",
        ),
        (["ts_via", "ts.via", "via", "ts_accept_routes"], ""),
    ],
)
def test_import_reports_every_mesh_column_before_adding_users(client, columns, secret):
    store.update("alice", ts_auth_key="saved-key", ts_accept_routes=True)
    before = store.records()
    live = client.ssm.users.copy()
    header = ",".join([
        "name", "password", "admin", "expires_at", "disabled", columns[0], "warp_key", "warp_ipv6", *columns[1:],
    ])
    row = f"bob,{'b' * 20}==,false,,false,{secret},," + "," * (len(columns) - 1)
    response = _import(client, header, row)
    assert response.status_code == 400
    assert response.json() == {"detail": [f"row 1: remove Mesh column '{column}'" for column in columns]}
    assert store.records() == before
    assert client.ssm.users == live


@pytest.mark.parametrize("body", ["name,password\n".encode("utf-16"), b"\xff\xfe bad"])
def test_import_not_utf8_is_a_row_1_error(client, body):
    r = client.post("/ssm/import", files={"file": ("u.csv", body)}, headers=JSON)
    assert (r.status_code, r.json()) == (400, {"detail": ["row 1: file is not UTF-8 text"]})


def test_import_allows_a_bom(client):
    body = ("\ufeff" + HEADER + "\n" + BOB + "\n").encode()
    r = client.post("/ssm/import", files={"file": ("u.csv", body)}, headers=JSON)
    assert r.json() == {"added": ["bob"]}


def test_import_needs_admin(client):
    assert _import(client, HEADER, BOB, headers={}).status_code == 401


def test_import_html_redirects_to_stats(client):
    r = _import(client, HEADER, BOB, headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/ssm/server/v1/users"


def test_dashboard_has_import_form(client, monkeypatch):
    client.ssm.stats_rows = []
    text = client.get("/ssm/server/v1/users", headers=HTML).text
    assert 'action="/ssm/import"' in text and 'enctype="multipart/form-data"' in text
    assert "PSKs and WARP keys in plain text" in text
    assert "Remove all Mesh columns" in text


# --- users.json conversion (ADR 0006) ---------------------------------------

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "users_json_to_csv.py")
# The retired example-users.json: optional keys left out, as hand-written files have them.
OLD_USERS = {
    "users": [
        {
            "name": "user1",
            "password": "exampleuser1key00000==",
            "admin": False,
            "expires_at": "2026-10-08T12:00:00+00:00",
            "warp_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
            "warp_ipv6": "2606:4700:110:8000::1/128",
        },
        {"name": "user2", "password": "exampleadminkey00000==", "admin": True},
        {"name": "user3", "password": "exampleuser3key00000==", "admin": False, "ts_auth_key": "ts-auth-key-for-user3"},
        {"name": "user4", "password": "exampleuser4key00000==", "disabled": True},
    ]
}


def test_users_json_round_trips_through_import_and_export(client, tmp_path):
    path = tmp_path / "users.json"
    path.write_text(json.dumps(OLD_USERS))
    converted = subprocess.run([sys.executable, "-I", SCRIPT, str(path)], capture_output=True, text=True, check=True).stdout
    store.delete("alice")
    r = client.post("/ssm/import", files={"file": ("users.csv", converted, "text/csv")}, headers=JSON)
    assert r.json() == {"added": ["user1", "user2", "user3", "user4"]}
    assert client.get("/ssm/export", headers=ADMIN).text == converted
    assert converted.splitlines() == [
        HEADER,
        "user1,exampleuser1key00000==,false,2026-10-08T12:00:00+00:00,false,AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=,2606:4700:110:8000::1/128",
        "user2,exampleadminkey00000==,true,,false,,",
        "user3,exampleuser3key00000==,false,,false,,",
        "user4,exampleuser4key00000==,false,,true,,",
    ]


def test_example_users_csv_imports(client):
    path = os.path.join(os.path.dirname(__file__), "..", "..", "example-users.csv")
    with open(path) as f:
        example = f.read()
    assert example.splitlines()[0] == HEADER
    r = _import(client, example)
    assert r.status_code == 200, r.text
    assert r.json() == {"added": ["user1", "user2", "user3"]}


# --- WARP key ---------------------------------------------------------------

WG_KEY = base64.b64encode(bytes(range(32))).decode()


def _set_warp(client, key, ipv6, username="alice", headers=JSON, **kw):
    return client.post("/ssm/warp", data={"username": username, "warp_key": key, "warp_ipv6": ipv6}, headers=headers, **kw)


def _profile(**kwargs):
    """alice's next Profile config, built from her User record and the real Client template."""
    from app import utils

    return utils.build_profile(
        utils.load_template(os.path.join(os.path.dirname(__file__), "..", "..", "scaffolds", "client")),
        store.get("alice"),
        username="alice", psk="a" * 20 + "==", log_level="warn",
        dns_host="1.1.1.1", dns_sni="", dns_path="/", dns_detour="shadowsocks-uot",
        dns_final="dns-remote", dns_resolver="1.1.1.1", **kwargs,
    )


def _profile_has_warp():
    """Whether alice's next Profile config, with a WARP rule set (r6) asked for, has WARP on."""
    config = _profile(rules_v6_url="https://x/r6.json", fetch_rules=lambda url: {"domain_suffix": ["ip6only.me"]})
    return "warp-ep" in json.dumps(config)


def test_set_warp_reaches_next_profile_config(client):
    r = _set_warp(client, WG_KEY, "2606:4700:110:8000::1")
    assert r.status_code == 200, r.text
    assert r.json() == {"username": "alice", "warp_key": WG_KEY, "warp_ipv6": "2606:4700:110:8000::1/128"}
    assert _profile_has_warp()


def test_clear_warp_drops_it_from_next_profile_config(client):
    store.update("alice", warp_key=WG_KEY, warp_ipv6="2606:4700::1/128")
    r = _set_warp(client, "", "")
    assert r.json() == {"username": "alice", "warp_key": None, "warp_ipv6": None}
    assert not _profile_has_warp()


@pytest.mark.parametrize("key,ipv6,field", [("wk=", "2606:4700::1", "warp_key"), (WG_KEY, "2606:4700::1/64", "warp_ipv6")])
def test_set_warp_bad_value_is_400_naming_the_field(client, key, ipv6, field):
    r = _set_warp(client, key, ipv6)
    assert r.status_code == 400 and field in r.text


def test_set_warp_unknown_is_404(client):
    assert _set_warp(client, WG_KEY, "2606:4700::1", username="ghost").status_code == 404


def test_set_warp_needs_admin_and_allows_admin_entries(client):
    _add_entry(client, "root", admin=True)
    assert client.post("/ssm/warp", data={"username": "root", "warp_key": WG_KEY, "warp_ipv6": "2606:4700::1"}).status_code == 401
    assert _set_warp(client, WG_KEY, "2606:4700::1", username="root").status_code == 200


def test_set_warp_html_redirects_to_stats(client):
    r = _set_warp(client, WG_KEY, "2606:4700::1", headers=HTML, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ssm/server/v1/users"


def test_stats_page_shows_prefilled_warp_form(client, monkeypatch):
    store.update("alice", warp_key=WG_KEY, warp_ipv6="2606:4700::1/128")
    _add_entry(client, "bob")

    _live(client, "bob", "stranger")
    client.ssm.stats_rows = [{"username": "alice"}, {"username": "bob"}, {"username": "stranger"}]
    json_rows = client.get("/ssm/server/v1/users", headers=JSON).json()["users"]
    assert all("warp_key" not in r for r in json_rows)  # stats JSON unchanged
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    assert 'type="password" autocomplete="off" name="warp_key"' in html
    assert 'aria-label="Show WARP key"' in html and 'aria-label="Show Mesh key"' in html
    assert 'aria-describedby="warp-error-1"' in html and 'id="warp-error-1" role="alert"' in html
    assert html.count('action="/ssm/warp"') == 2  # alice, bob; not stranger (no User record)
    assert f'value="{WG_KEY}"' in html and 'value="2606:4700::1/128"' in html
    assert "no stored user record" in html


# --- Mesh key ---------------------------------------------------------------


def _set_mesh(client, key, username="alice", headers=JSON, **kw):
    return client.post("/ssm/mesh", data={"username": username, "ts_auth_key": key}, headers=headers, **kw)


def _profile_has_mesh():
    """Whether alice's next Profile config joins the Mesh (ts-ep, its route rule and DNS server)."""
    return "ts-ep" in json.dumps(_profile(control_url="https://hs.example"))


def test_set_mesh_reaches_next_profile_config(client):
    r = _set_mesh(client, "  test-mesh-key  ")
    assert r.status_code == 200, r.text
    assert r.json() == {"username": "alice", "ts_auth_key": "test-mesh-key"}
    assert _profile_has_mesh()


def test_clear_mesh_drops_it_from_next_profile_config(client):
    store.update("alice", ts_auth_key="test-mesh-key")
    r = _set_mesh(client, "  ")
    assert r.json() == {"username": "alice", "ts_auth_key": None}
    assert not _profile_has_mesh()


def test_set_mesh_bad_key_is_400_naming_the_field(client):
    r = _set_mesh(client, "hskey auth")
    assert r.status_code == 400 and "ts_auth_key" in r.text


def test_set_mesh_unknown_is_404(client):
    assert _set_mesh(client, "test-mesh-key", username="ghost").status_code == 404


def test_set_mesh_needs_admin_and_allows_admin_entries(client):
    _add_entry(client, "root", admin=True)
    assert client.post("/ssm/mesh", data={"username": "root", "ts_auth_key": "k"}).status_code == 401
    assert _set_mesh(client, "k", username="root").status_code == 200


def test_set_mesh_html_redirects_to_stats(client):
    r = _set_mesh(client, "k", headers=HTML, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ssm/server/v1/users"


def test_stats_page_shows_mesh_form_above_warp_form(client, monkeypatch):
    store.update("alice", ts_auth_key="test-mesh-key")
    _add_entry(client, "bob")

    _live(client, "bob", "stranger")
    client.ssm.stats_rows = [{"username": "alice"}, {"username": "bob"}, {"username": "stranger"}]
    json_rows = client.get("/ssm/server/v1/users", headers=JSON).json()["users"]
    assert all("ts_auth_key" not in r for r in json_rows)  # stats JSON unchanged
    html = client.get("/ssm/server/v1/users", headers=HTML).text
    assert html.count('action="/ssm/mesh"') == 2  # alice, bob; not stranger (no User record)
    assert 'value="test-mesh-key"' in html
    assert html.index('action="/ssm/mesh"') < html.index('action="/ssm/warp"')
    assert "no stored user record" in html


def _dashboard_users(client):
    response = client.get("/ssm/server/v1/users", headers=HTML)
    assert response.status_code == 200
    users = {}
    for row in response.text.split('<details class="user"')[1:]:
        summary, detail = row.split("</summary>", 1)
        name = summary.split("<b>", 1)[1].split("</b>", 1)[0]
        users[name] = summary, detail.rsplit("</details>", 1)[0]
    return users


def test_collapsed_mesh_summary_distinguishes_saved_settings_from_live_only_users(mesh_client):
    client = mesh_client
    _live(client, "live-only")
    client.ssm.stats_rows = [{"username": "live-only"}]
    _add_entry(client, "bob")
    assert _set_mesh(client, "private-alice-key").status_code == 200
    data = {"username": "alice", "ts.advertise_routes": "10.1.0.0/16,fd00::/64",
            "ts.accept_routes": "true", "ts.advertise_exit_node": "true", "ts.via": ALIASES}
    assert client.post("/ssm/mesh-routing", data=data, headers=JSON).status_code == 200
    assert client.post("/ssm/mesh-routing", data={"username": "bob", "ts.exit_node": "office"},
                       headers=JSON).status_code == 200

    users = _dashboard_users(client)
    alice, bob, live = (users[name][0] for name in ("alice", "bob", "live-only"))
    assert "Mesh key set" in alice and "private-alice-key" not in alice
    assert "Accept routes" in alice and "Advertise as exit node" in alice
    assert "Advertised routes 2" in alice and "IPv4 host aliases 2" in alice
    assert "office" not in alice and "inactive" not in alice
    assert "No Mesh key" in bob and "inactive" in bob and "Use exit node office" in bob
    assert "Accept routes" not in bob and "Advertise as exit node" not in bob
    assert "Advertised routes 0" in bob and "IPv4 host aliases 0" in bob
    assert "Mesh unavailable" in live
    assert all(label not in live for label in ("Mesh key", "Advertised routes", "IPv4 host aliases"))


def test_expanded_mesh_shows_saved_routes_and_mappings_through_key_changes(mesh_client):
    client = mesh_client
    data = {"username": "alice", "ts.advertise_routes": "10.1.0.9/16,fd00::1/64",
            "ts.accept_routes": "true", "ts.via": ALIASES}
    assert client.post("/ssm/mesh-routing", data=data, headers=JSON).status_code == 200
    for key in ("", "private-key", "replacement-key", ""):
        assert _set_mesh(client, key).status_code == 200
        summary, detail = _dashboard_users(client)["alice"]
        saved = detail.split("<form", 1)[0]
        assert saved.index("10.1.0.0/16") < saved.index("fd00::/64")
        assert saved.index("Site ID") < saved.index("Real IPv4") < saved.index("Alias IPv4")
        first = "<td>7</td><td>192.168.0.101</td><td>10.254.7.101</td>"
        second = "<td>4</td><td>192.168.0.101</td><td>10.254.4.101</td>"
        assert saved.index(first) < saved.index(second)
        assert "IPv4 host aliases 2" in summary
        if key:
            assert "Mesh key set" in summary and key not in summary + saved
            assert "HTTP 400" not in summary + detail
        else:
            assert "inactive" in summary and "HTTP 400" in summary
            assert "restore the Mesh key or remove all aliases" in detail


def test_dashboard_save_refreshes_only_saved_mesh_values(mesh_client):
    action = "/ssm/mesh-routing"
    headers = {**JSON, "X-Mesh-Fragments": "1"}
    assert _set_mesh(mesh_client, "private-test-key").status_code == 200
    data = {"username": "alice", "ts.accept_routes": "true", "ts.via": ALIASES,
            "ts.advertise_routes": "10.7.1.6/24", "ts.advertise_exit_node": "true"}
    result = mesh_client.post(action, data=data, headers=headers).json()
    assert result["via"] == ALIASES
    assert "IPv4 host aliases 2" in result["summary_html"] and "Advertise as exit node" in result["summary_html"]
    assert "10.7.1.0/24" in result["saved_html"] and "10.254.4.101" in result["saved_html"]
    assert "private-test-key" not in str(result)

    data = {"username": "alice", "ts.exit_node": "<office>"}
    result = mesh_client.post(action, data=data, headers=headers).json()
    assert "Use exit node &lt;office&gt;" in result["summary_html"] and "Accept routes" not in result["summary_html"]
    assert "IPv4 host aliases 0" in result["summary_html"] and "10.254.4.101" not in result["saved_html"]
    summary, detail = _dashboard_users(mesh_client)["alice"]
    assert result["summary_html"] in summary and result["saved_html"] in detail


def test_save_edit_and_clear_ordered_aliases_without_a_key(mesh_client):
    action = "/ssm/mesh-routing"
    data = {"username": "alice", "ts.accept_routes": "true", "ts.advertise_routes": "10.7.1.6/24",
            "ts.advertise_exit_node": "true"}
    files = [(k, (None, v)) for k, v in data.items()] + [("ts.via", (None, row)) for row in ALIASES]
    response = mesh_client.post(action, files=files, headers=JSON)
    assert response.json() == {
        "username": "alice", "accept_routes": True, "advertise_routes": ["10.7.1.0/24"],
        "advertise_exit_node": True, "exit_node": "", "via": ALIASES,
    }
    assert store.get("alice")["ts_via"] == ALIASES
    edited = "8,10.1.1.1,10.254.8.1"
    response = mesh_client.post(action, data={**data, "ts.via": edited}, headers=HTML, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/ssm/server/v1/users"
    assert store.get("alice")["ts_via"] == [edited]
    summary, detail = _dashboard_users(mesh_client)["alice"]
    assert "IPv4 host aliases 1" in summary and "Advertised routes 1" in summary
    assert "10.254.8.1" in detail.split("<form", 1)[0] and "10.254.7.101" not in detail
    rejected = {"username": "alice", "ts.exit_node": "office", "ts.via": ALIASES}
    assert mesh_client.post(action, data=rejected, headers=JSON).status_code == 400
    summary, detail = _dashboard_users(mesh_client)["alice"]
    assert "IPv4 host aliases 1" in summary and "office" not in summary
    assert "10.254.8.1" in detail.split("<form", 1)[0] and f'value="{edited}"' in detail
    assert mesh_client.post(action, data=data, headers=JSON).json()["via"] == []
    assert store.get("alice")["ts_via"] == []
    summary, detail = _dashboard_users(mesh_client)["alice"]
    assert "IPv4 host aliases 0" in summary and "Advertised routes 1" in summary
    assert "10.254.8.1" not in detail and "10.7.1.0/24" in detail.split("<form", 1)[0]


def test_mesh_routing_defaults_reach_dashboard_and_next_profile(client):
    action = "/ssm/mesh-routing"
    page = "/ssm/server/v1/users"
    _add_entry(client, "bob")
    before = store.get("bob")
    data = {
        "username": "alice", "ts.advertise_routes": "192.168.1.9/24, fd00::1/64",
        "ts.advertise_exit_node": "true", "ts.accept_routes": "true", "ts.exit_node": "",
    }
    response = client.post(action, files={k: (None, v) for k, v in data.items()}, headers=JSON)
    assert response.json() == {
        "username": "alice", "advertise_routes": ["192.168.1.0/24", "fd00::/64"],
        "advertise_exit_node": True, "accept_routes": True, "exit_node": "", "via": [],
    }
    assert not _profile_has_mesh()
    _set_mesh(client, "test-mesh-key")
    config = _profile(control_url="https://hs.example")
    endpoint = config["endpoints"][0]
    assert endpoint["advertise_routes"] == ["192.168.1.0/24", "fd00::/64"]
    assert endpoint["advertise_exit_node"] and endpoint["accept_routes"]
    assert any(r.get("preferred_by") == "ts-ep" for r in config["route"]["rules"])
    html = client.get(page, headers=HTML).text
    assert html.count(f'action="{action}"') == 2
    assert '<button class="primary">Save Mesh routing</button>' in html
    assert 'name="ts.advertise_routes" value="192.168.1.0/24,fd00::/64"' in html
    for field in ("ts.accept_routes", "ts.advertise_exit_node"):
        assert html.count(f'name="{field}" value="true" checked') == 1

    response = client.post(action, data={"username": "alice", "ts.exit_node": " gateway "},
                           headers=HTML, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == page
    assert 'name="ts.exit_node" value="gateway"' in client.get(page, headers=HTML).text
    assert "<td>gateway</td>" in client.get(f"/help?j=alice&k={'a' * 20}==").text
    ep = _profile(control_url="https://hs.example")["endpoints"][0]
    assert ep["exit_node"] == "gateway" and not ep["advertise_exit_node"]
    assert ep["advertise_routes"] == [] and not ep["accept_routes"]
    client.post(action, data={"username": "alice", "ts.exit_node": "", "ts.advertise_routes": ""}, headers=JSON)
    assert "exit_node" not in _profile(control_url="https://hs.example")["endpoints"][0]
    assert store.get("bob") == before


@pytest.mark.parametrize("fields", [
    {"ts.advertise_routes": "10.0.0.0/8,invalid"},
    {"ts.advertise_routes": "::/0"},
    {"ts.advertise_exit_node": "true", "ts.exit_node": "gateway"},
    {"ts.accept_routes": "typo"},
    {"ts.accept_route": "true"},
    {"ts.accept_routes": ""},
    {"ts.advertise_exit_node": ""},
    {"ts.auth_key": "unexpected"},
])
def test_mesh_routing_rejects_invalid_edits_atomically(client, fields):
    before = store.update("alice", ts_exit_node="old", ts_accept_routes=True)
    response = client.post("/ssm/mesh-routing", data={"username": "alice", **fields}, headers=JSON)
    assert response.status_code == 400
    assert any(field in response.json()["message"] for field in fields)
    assert response.json()["field"] in fields and response.json().get("row") is None
    assert store.get("alice") == before


def test_mesh_routing_schema_describes_repeated_form_fields():
    operation = app.openapi()["paths"]["/ssm/mesh-routing"]["post"]
    body = operation["requestBody"]
    schema = body["content"]["application/x-www-form-urlencoded"]["schema"]
    assert body["required"] and schema["required"] == ["username"]
    fields = schema["properties"]
    assert fields["ts.accept_routes"]["type"] == fields["ts.advertise_exit_node"]["type"] == "boolean"
    assert fields["ts.exit_node"]["type"] == "string"
    for name in ("ts.via", "ts.advertise_routes"):
        assert fields[name]["type"] == "array" and fields[name]["items"]["type"] == "string"


def test_mesh_routing_accepts_repeated_routes_and_omitted_checkboxes(client):
    data = {"username": "alice", "ts.advertise_routes": ["10.1.2.3/8", "fd00::1/64"], "ts.accept_routes": "true"}
    response = client.post("/ssm/mesh-routing", data=data, headers=JSON)
    assert response.json() == {
        "username": "alice", "advertise_routes": ["10.0.0.0/8", "fd00::/64"],
        "advertise_exit_node": False, "accept_routes": True, "exit_node": "", "via": [],
    }


def test_mesh_routing_requires_admin_same_origin_and_record(mesh_client):
    client = mesh_client
    action = "/ssm/mesh-routing"
    data = {"username": "alice", "ts.accept_routes": "true", "ts.via": ALIASES}
    assert client.post(action, data=data).status_code == 401
    assert client.post(action, data=data, headers={**HTML, "origin": "https://other.example"}).status_code == 403
    assert client.post(action, data={**data, "username": "missing"}, headers=JSON).status_code == 404
    assert not store.get("alice")["ts_accept_routes"]


@pytest.mark.parametrize("changes, problem", [
    ({"ts.accept_routes": "false"}, "ts.accept_routes"),
    ({"ts.exit_node": "gateway"}, "ts.exit_node"),
    ({"ts.advertise_routes": "10.254.4.8/24"}, "ts.advertise_routes"),
    ({"ts.advertise_routes": "192.168.1.0/24,private-secret"}, "ts.advertise_routes"),
    ({"ts.via": [""]}, "row 1"),
    ({"ts.via": [ALIASES[0], ""]}, "row 2: expected Site ID, real IPv4, alias IPv4"),
    ({"ts.via": [ALIASES[0], "2,private-secret,10.1.1.1"]}, "real IPv4"),
    ({"ts.via": [ALIASES[0], ALIASES[0]]}, "duplicate"),
    ({"ts.via": ["2,10.0.0.1,10.10.10.3"]}, "TUN"),
    ({"ts.via": ["2,10.0.0.1,172.16.0.2"]}, "WARP"),
    ({"ts.accept_routes": ["", "true"]}, "ts.accept_routes"),
    ({"ts.advertise_exit_node": ""}, "ts.advertise_exit_node"),
    ({"ts.auth_key": "private-secret"}, "ts.auth_key"),
    ({"ts.hostname": "device"}, "ts.hostname"),
    ({"ts.ephemeral": "true"}, "ts.ephemeral"),
    ({"ts.exit_node_allow_lan_access": "true"}, "ts.exit_node_allow_lan_access"),
])
def test_bad_alias_edit_preserves_all_routing_defaults(mesh_client, changes, problem):
    data = {"username": "alice", "ts.accept_routes": "true", "ts.via": ALIASES}
    action = "/ssm/mesh-routing"
    assert mesh_client.post(action, data={**data, "ts.via": ALIASES[0]}, headers=JSON).status_code == 200
    before = store.get("alice")
    response = mesh_client.post(action, data={**data, "ts.advertise_routes": "192.168.11.1/24", **changes},
                                headers=JSON)
    assert response.status_code == 400
    assert problem in response.json()["message"] and "private-secret" not in response.text
    assert store.get("alice") == before


@pytest.mark.parametrize("changes, field, row", [
    ({"ts.accept_routes": "false"}, "ts.accept_routes", None),
    ({"ts.exit_node": "gateway"}, "ts.exit_node", None),
    ({"ts.via": [ALIASES[0], "bad"]}, "ts.via", 2),
    ({"ts.via": [ALIASES[0], ALIASES[0]]}, "ts.via", 2),
    ({"ts.via": ["2,10.0.0.1,10.0.0.1"]}, "ts.via", 1),
    ({"ts.advertise_routes": "10.254.4.0/24"}, "ts.via", 2),
])
def test_mesh_edit_identifies_inline_error_target(mesh_client, changes, field, row):
    data = {"username": "alice", "ts.accept_routes": "true", "ts.via": ALIASES, **changes}
    response = mesh_client.post("/ssm/mesh-routing", data=data, headers=JSON)
    assert response.status_code == 400
    error = response.json()
    assert error["message"] and error["field"] == field and error.get("row") == row


def test_mesh_edit_returns_only_public_validation_message(mesh_client, monkeypatch):
    monkeypatch.setattr(MeshValidationError, "__str__", lambda self: "private diagnostics")
    data = {"username": "alice", "ts.via": [ALIASES[0], "bad"]}
    response = mesh_client.post("/ssm/mesh-routing", data=data, headers=JSON)
    assert response.status_code == 400
    assert response.json() == {
        "message": "ts.via row 2: expected Site ID, real IPv4, alias IPv4",
        "field": "ts.via",
        "row": 2,
    }


def test_mesh_edit_identifies_non_text_alias_in_multipart_form(mesh_client):
    files = [("username", (None, "alice")), ("ts.via", (None, ALIASES[0])), ("ts.via", ("file", b"private"))]
    response = mesh_client.post("/ssm/mesh-routing", files=files, headers=JSON)
    assert response.status_code == 400 and "private" not in response.text
    assert response.json()["field"] == "ts.via" and response.json()["row"] == 2


def test_saved_aliases_follow_key_rotation_and_removal(mesh_client, frozen):
    data = {"username": "alice", "ts.accept_routes": "true", "ts.via": ALIASES}
    assert mesh_client.post("/ssm/mesh-routing", data=data, headers=JSON).status_code == 200
    url = f"/c?j=alice&k={'a' * 20}==&dp=/q"
    for key in ("", "key-one", "key-two", "", "restored"):
        assert _set_mesh(mesh_client, key).status_code == 200
        before = store.get("alice")
        assert before["ts_via"] == ALIASES
        response = mesh_client.get(url)
        if key:
            assert response.status_code == 200
            endpoint = response.json()["endpoints"][0]
            assert endpoint["auth_key"] == key and "via" not in endpoint
            assert "fd7a:115c:a1e0:b1a:0:7:c0a8:65" in response.text
            assert "fd7a:115c:a1e0:b1a:0:4:c0a8:65" in response.text
        else:
            assert response.status_code == 400 and "Mesh key" in response.text
            assert store.get("alice") == before
            cleared = mesh_client.get(url + "&ts.via=")
            assert cleared.status_code == 200 and "ts-ep" not in cleared.text and "local-map" not in cleared.text
        assert store.get("alice") == {**before, "last_fetch": frozen.isoformat()}


def test_device_overrides_never_change_saved_aliases_or_help(mesh_client, frozen, monkeypatch):
    client = mesh_client
    bob = client.post("/ssm/create", data={"username": "bob"}, headers=JSON).json()
    assert _set_mesh(client, "bob-key", "bob").status_code == 200
    assert client.post("/ssm/mesh-routing", data={"username": "bob", "ts.exit_node": "office"},
                       headers=JSON).status_code == 200
    assert _set_mesh(client, "alice-key").status_code == 200
    data = {"username": "alice", "ts.accept_routes": "true", "ts.via": ALIASES}
    assert client.post("/ssm/mesh-routing", data=data, headers=JSON).status_code == 200
    saved = store.get("alice")
    other = store.get("bob")
    credentials = f"?j=alice&k={saved['password']}"
    url = "/c" + credentials + "&dp=/q"
    device = url + "&ts.hostname=phone&ts.ephemeral=true&dh=phone.example&rr.ip_cidr=10.11.12.13"
    override = "&ts.via=5,10.0.0.1,10.254.5.1&ts.via=2,10.0.0.2,10.254.2.2"

    def check_dashboard():
        users = _dashboard_users(client)
        summary, detail = users["alice"]
        assert "Accept routes" in summary and "IPv4 host aliases 2" in summary
        assert "Advertised routes 0" in summary and "Use exit node" not in summary
        assert "10.254.7.101" in detail.split("<form", 1)[0]
        assert all(f'name="ts.via" value="{row}"' in detail for row in ALIASES)
        assert 'name="ts.accept_routes" value="true" checked' in detail
        assert 'name="ts.exit_node" value=""' in detail
        summary, detail = users["bob"]
        assert "Use exit node office" in summary and "IPv4 host aliases 0" in summary
        assert 'name="ts.exit_node" value="office"' in detail and "10.254.7.101" not in detail
        for summary, detail in users.values():
            for value in ("phone", "gateway", "10.11.12.13", "10.254.5.1", "10.254.2.2", "10.254.4.0/24",
                          "ts.ephemeral", "ts.exit_node_allow_lan_access"):
                assert value not in summary + detail

    check_dashboard()
    replacement = client.get(device + override)
    assert replacement.status_code == 200
    assert replacement.text.index("10.254.5.1/32") < replacement.text.index("10.254.2.2/32")
    assert "10.254.7.101" not in replacement.text and "10.254.4.101" not in replacement.text
    assert "phone.example" in replacement.text and "10.11.12.13/32" in replacement.text
    assert store.get("alice") == {**saved, "last_fetch": frozen.isoformat()}
    check_dashboard()

    monkeypatch.setattr(lifecycle, "now", lambda: frozen.replace(minute=1))
    clear = client.get(device + "&ts.via=&ts.accept_routes=false&ts.exit_node=gateway&ts.exit_node_allow_lan_access=true")
    assert clear.status_code == 200 and clear.json()["endpoints"][0]["exit_node"] == "gateway"
    assert "local-map" not in clear.text and "alias.invalid" not in clear.text
    after_clear = {**saved, "last_fetch": frozen.replace(minute=1).isoformat()}
    assert store.get("alice") == after_clear
    check_dashboard()
    monkeypatch.setattr(lifecycle, "now", lambda: frozen.replace(minute=2))
    for conflict in ("ts.accept_routes=false", "ts.exit_node=gateway", "ts.advertise_routes=10.254.4.0/24",
                     "rr.ip_cidr=10.254.7.101", "ts.via=invalid", "ts.auth_key=wrong"):
        rejected = client.get(device + "&" + conflict)
        assert rejected.status_code == 400 and conflict.split("=")[0] in rejected.text
        assert store.get("alice") == after_clear
    check_dashboard()

    assert "ts.via" not in client.get("/i" + credentials + override).text
    help_page = client.get("/help" + credentials + override).text
    assert help_page.index(ALIASES[0]) < help_page.index(ALIASES[1])
    assert "10.254.5.1" not in help_page and "alice-key" not in help_page
    assert store.get("alice") == after_clear
    assert store.get("bob") == other
    for name in ("phone", "laptop"):
        fresh = client.get(url + "&ts.hostname=" + name)
        assert fresh.status_code == 200 and fresh.json()["endpoints"][0]["hostname"] == name
        assert fresh.text.index("10.254.7.101/32") < fresh.text.index("10.254.4.101/32")
        assert all(value not in fresh.text for value in ("phone.example", "10.11.12.13", "10.254.5.1", "10.254.2.2"))
    assert store.get("alice") == {**saved, "last_fetch": frozen.replace(minute=2).isoformat()}
    response = client.get(bob["config_url"] + "&dp=/q")
    assert response.status_code == 200 and "bob-key" in response.text and "local-map" not in response.text
    assert store.get("bob") == {**other, "last_fetch": frozen.replace(minute=2).isoformat()}


def test_mesh_editor_reloads_alias_rows_and_warns_before_inheriting_without_a_key(mesh_client):
    action = "/ssm/mesh-routing"
    page = "/ssm/server/v1/users"
    data = {"username": "alice", "ts.accept_routes": "true"}
    assert mesh_client.post(action, data={**data, "ts.via": ALIASES}, headers=JSON).status_code == 200
    html = mesh_client.get(page, headers=HTML).text
    editor = html.split(f'action="{action}"')[1].split("</form>")[0]
    assert "Add alias" in editor and "Remove alias" in editor
    assert all(label in editor for label in ("Site ID", "Real IPv4", "Alias IPv4"))
    # With scripts blocked, only the complete saved tuples submit with the other defaults.
    assert "JavaScript" in editor
    saved_rows = editor.split("<template>")[0].split('class="alias-row"')[1:]
    assert len(saved_rows) == 2
    for row in saved_rows:
        assert "disabled" not in row.split("<input", 1)[1].split(">")[0]
        assert all("disabled" in control.split(">")[0] for control in row.split("<input")[2:])
    assert editor.index(f'name="ts.via" value="{ALIASES[0]}"') < editor.index(f'name="ts.via" value="{ALIASES[1]}"')
    for value in ("7", "4", "192.168.0.101", "10.254.7.101", "10.254.4.101"):
        assert f'value="{value}"' in editor
    assert editor.count('role="alert"') >= 5  # switches, exit, routes and both rows
    assert "inactive" in editor and "HTTP 400" in editor and "restore the Mesh key" in editor
    assert "does not revoke" in html
    help_page = mesh_client.get(f"/help?j=alice&k={'a' * 20}==").text
    assert "inactive" in help_page and "restore the Mesh key" in help_page
    assert _set_mesh(mesh_client, "key").status_code == 200
    keyed = mesh_client.get(page, headers=HTML).text
    assert "HTTP 400" not in keyed and ALIASES[0] in keyed
    assert mesh_client.post(action, data=data, headers=JSON).status_code == 200
    cleared = mesh_client.get(page, headers=HTML).text
    assert all(row not in cleared for row in ALIASES)


def test_reset_live_name_and_browser_origin(client, monkeypatch):
    monkeypatch.setattr(ssm, "APP_HOST", "")
    name = "alice.smith"
    _live(client, "alice.smith")
    client.ssm.stats_rows = [{"username": name, "uplinkBytes": 10, "downlinkBytes": 30}]
    form = {"username": name}
    page = client.get("/ssm/server/v1/users", headers=HTML)
    assert f"Reset usage for {name}?" in page.text
    response = client.post("/ssm/reset-usage", data=form, headers={**HTML, "origin": "https://other.example"})
    assert response.status_code == 403 and store.usage_baseline(name) is None
    response = client.post("/ssm/reset-usage", data=form, headers={**JSON, "origin": "http://testserver"})
    assert response.status_code == 200
    assert store.usage_baseline(name).downlink == 30


def test_reset_from_dashboard_behind_https_proxy(client):
    client.ssm.stats_rows = [{"username": "alice", "uplinkBytes": 10, "downlinkBytes": 30}]
    response = client.post(
        "/ssm/reset-usage",
        data={"username": "alice"},
        headers={**HTML, "host": "vpn.example", "origin": "https://vpn.example", "sec-fetch-site": "same-origin"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert store.usage_baseline("alice").downlink == 30


@pytest.mark.parametrize("origin,site", [
    ("http://vpn.example", "same-origin"),
    ("https://other.example", "cross-site"),
    ("https://vpn.example", "same-site"),
])
def test_proxied_reset_rejects_foreign_origin_or_site(client, origin, site):
    response = client.post("/ssm/reset-usage", data={"username": "alice"}, headers={
        **HTML, "host": "vpn.example", "origin": origin, "sec-fetch-site": site,
    })
    assert response.status_code == 403
    assert store.usage_baseline("alice") is None


@pytest.mark.parametrize("restored_checkpoint", [True, False])
def test_usage_after_restart_with_an_unflushed_reset(client, tmp_path, monkeypatch, restored_checkpoint):
    import hashlib
    from app import usage

    cache_path = tmp_path / "ssm-cache.json"
    monkeypatch.setattr(usage, "SSM_CACHE", cache_path)
    cache_path.write_text(json.dumps({"endpoints": {"/": {"user_uplink": {"alice": 20}}}}))
    alice = client.ssm.users["alice"]
    alice.update(uplinkBytes=100, downlinkBytes=0)
    client.ssm.stats_rows = [alice]
    assert client.post("/ssm/reset-usage", data={"username": "alice"}, headers=JSON).status_code == 200
    if not restored_checkpoint:
        cache_path.write_text(json.dumps({"endpoints": {"/": {"user_uplink": {"alice": 101}}}}))
    digest = hashlib.sha256(cache_path.read_bytes()).hexdigest()
    (tmp_path / "ssm-boots").write_text(digest + "\n")
    # The first read may happen after the counter already overtook the reset snapshot.
    alice["uplinkBytes"] = 125
    rows = client.get("/ssm/server/v1/users", headers=JSON).json()["users"]
    assert rows[0]["uplinkBytes"] == (105 if restored_checkpoint else 25)
    assert store.usage_baseline("alice").checkpoint is None


def test_browser_sign_in_and_sign_out(client, monkeypatch):
    from app import auth

    browser = TestClient(app, base_url="https://vpn.example")
    monkeypatch.setenv("APP_HOST", "vpn.example")
    headers = {"Accept": "text/html", "Origin": "https://vpn.example"}
    form = {"username": "admin", "password": "secret", "destination": "/ssm/form"}
    page = browser.get("/ssm/form", headers=headers)
    assert page.status_code == 401 and "www-authenticate" not in page.headers
    assert 'name="destination" value="/ssm/form"' in page.text
    assert browser.get("/ssm/form").headers["www-authenticate"] == "Basic"
    bad = browser.post("/ssm/login", headers=headers, data={**form, "password": "wrong"})
    assert bad.status_code == 401 and "set-cookie" not in bad.headers
    signed_in = browser.post("/ssm/login", headers=headers, data=form, follow_redirects=False)
    assert signed_in.headers["location"] == "/ssm/form"
    cookie = signed_in.headers["set-cookie"].lower()
    assert all(flag in cookie for flag in ("secure", "httponly", "samesite=strict", "path=/ssm"))
    token = browser.cookies[auth.COOKIE]
    assert browser.get("/ssm/form", headers=headers).status_code == 200
    mutation = browser.post("/ssm/create", headers={**headers, "Origin": "https://other.example"},
                            data={"username": "blocked"})
    assert mutation.status_code == 403 and "blocked" not in _store_names(client)
    assert browser.post("/ssm/create", data={"username": "blocked"}).status_code == 403
    assert browser.post("/ssm/create", headers=headers, data={"username": "permitted"}).status_code == 200
    assert browser.post("/ssm/logout", headers=headers, follow_redirects=False).status_code == 303
    assert browser.get("/ssm/form", headers={"Cookie": f"{auth.COOKIE}={token}"}).status_code == 401


def test_session_lifetime_and_credential_rotation(client, monkeypatch):
    from app import auth

    browser = TestClient(app, base_url="https://vpn.example")
    headers = {"Origin": "https://vpn.example"}
    form = {"username": "admin", "password": "secret", "destination": "https://other.example"}
    signed_in = browser.post("/ssm/login", headers=headers, data=form, follow_redirects=False)
    assert signed_in.headers["location"] == "/ssm/server/v1/users"
    with monkeypatch.context() as patch:
        patch.setenv("APP_ADMIN_PASSWORD", "rotated")
        assert browser.get("/ssm/form").status_code == 401
        patch.delenv("APP_ADMIN_PASSWORD")
        assert browser.get("/ssm/form").status_code == 401
    now = auth.time.time()
    monkeypatch.setattr(auth.time, "time", lambda: now + auth.SESSION_SECONDS + 1)
    assert browser.get("/ssm/form").status_code == 401


def test_overview_summarizes_and_links_to_highest_total_user(client):
    _live(client, "bob")
    client.ssm.stats_rows = [
        {"username": "alice", "downlinkBytes": 400, "tcpSessions": 3},
        {"username": "bob", "uplinkBytes": 750, "udpSessions": 2},
    ]
    page = client.get("/ssm/server/v1/users", headers=HTML)
    assert page.status_code == 200
    assert "Network overview" in page.text and "1.12 <em>KB</em>" in page.text
    assert "3 TCP &middot; 2 UDP" in page.text
    assert page.text.index('href="#user-2"') < page.text.index('href="#user-1"')
    client.ssm.stats_rows = []
    no_traffic = client.get("/ssm/server/v1/users", headers=HTML).text
    assert "alice" in no_traffic and "Traffic will appear here" in no_traffic
    assert "/ssm/reset-usage" not in no_traffic
    store.delete("alice")
    client.ssm.users.clear()
    assert "No managed users yet" in client.get("/ssm/server/v1/users", headers=HTML).text


def test_conflicting_import_warns_without_credentials_or_traffic(client, frozen):
    live = ssm_key("x" * 20 + "==")
    client.ssm.users["bob"] = {"username": "bob", "uPSK": live}
    client.ssm.stats_rows = [{"username": "bob", "downlinkBytes": 555, "uPSK": live}]
    assert _import(client, HEADER, BOB).status_code == 200
    page = "/ssm/server/v1/users"
    for headers in (HTML, JSON):
        response = client.get(page, headers=headers)
        assert "Identity mismatch" in response.text
        assert all(secret not in response.text for secret in (live, "b" * 20 + "==", ssm_key("b" * 20 + "==")))
        assert "555 B" not in response.text
    bob = next(row for row in response.json()["users"] if row["username"] == "bob")
    assert "downlinkBytes" not in bob and "uPSK" not in bob
    assert client.ssm.users["bob"]["uPSK"] == live


def test_directory_uses_exact_live_names_even_without_stats(client, frozen):
    client.ssm.users["Alice"] = {"username": "Alice", "uPSK": "legacy-key"}
    _add_entry(client, "missing")
    _add_entry(client, "inactive", disabled=True)
    rows = client.get("/ssm/server/v1/users", headers=JSON).json()["users"]
    assert {u["username"]: u["identity"] for u in rows} == {
        "alice": "Matched", "Alice": "SSM-only", "missing": "Missing from SSM", "inactive": "Inactive",
    }
    users = _dashboard_users(client)
    assert "SSM-only" in users["Alice"][0] and "Missing from SSM" in users["missing"][0]
    assert "SSM-only" not in users["inactive"][0]
    assert "Alice," not in client.get("/ssm/export", headers=ADMIN).text


def _assert_profile_denied(client, params):
    profile = client.get("/c", params=params)
    assert profile.status_code == 400
    assert profile.json() == {"detail": "User verification failed or quota exceeded."}
    help_page = client.get("/help", params=params)
    assert help_page.status_code == 404
    assert help_page.json() == client.get("/no-such-page").json()


def test_expiry_before_sweep_and_renewal_of_admin_profile(mesh_client, monkeypatch, frozen):
    client = mesh_client
    expiry = frozen + timedelta(seconds=1)
    store.update("alice", admin=True, expires_at=expiry.isoformat(), ts_auth_key="private-mesh")
    client.get("/c", params=ALICE_PROFILE).raise_for_status()
    monkeypatch.setattr(lifecycle, "now", lambda: expiry)
    _assert_profile_denied(client, ALICE_PROFILE)
    row = activity_row(client)
    assert row["identity"] == "Matched" and row["expired"] and row["last_fetch"] == frozen.isoformat()

    client.post("/ssm/renew", data={"username": "alice", "months": 1}, headers=JSON).raise_for_status()
    client.get("/help", params=ALICE_PROFILE).raise_for_status()
    assert activity_row(client)["last_fetch"] == frozen.isoformat()
    profile = client.get("/c", params=ALICE_PROFILE).raise_for_status()
    assert "private-mesh" in profile.text and '"Full"' in profile.text
    assert activity_row(client)["last_fetch"] == expiry.isoformat()


def test_failed_ssm_removal_and_renewal_leave_disabled_profile_blocked(mesh_client, monkeypatch, frozen):
    client = mesh_client
    form = {"username": "alice"}

    async def fail_removal(username):
        raise ssm_api.SsmUnavailable("removal failed")

    with monkeypatch.context() as patch:
        patch.setattr(client.ssm, "remove_user", fail_removal)
        reply = client.post("/ssm/disable", data=form, headers=JSON)
        assert reply.status_code == 502
        assert reply.json()["disabled"] and reply.json()["authentication"] == "pending"
        assert reply.json()["termination"]["result"] == "not_attempted"
        _assert_profile_denied(client, ALICE_PROFILE)
        row = activity_row(client)
        assert row["identity"] == "Matched" and row["disabled"] and row["last_fetch"] is None
    client.post("/ssm/renew", data={**form, "months": 1}, headers=JSON).raise_for_status()
    _assert_profile_denied(client, ALICE_PROFILE)
    assert activity_row(client)["disabled"]


def test_ssm_outage_denies_both_responses_without_stamping_fetch(mesh_client):
    mesh_client.ssm.down = True
    _assert_profile_denied(mesh_client, ALICE_PROFILE)
    mesh_client.ssm.down = False
    assert activity_row(mesh_client)["last_fetch"] is None


def test_ssm_only_profile_uses_stored_settings_only_after_matching_import(mesh_client, frozen):
    client = mesh_client
    _live(client, "bob")
    params = {"j": "bob", "k": "b" * 20 + "==", "dp": "/q"}
    client.get("/help", params=params).raise_for_status()
    profile = client.get("/c", params=params).raise_for_status()
    assert all(value not in profile.text for value in ('"Full"', "ts-ep", "warp-ep"))
    row = activity_row(client, "bob")
    assert row["identity"] == "SSM-only" and row["last_fetch"] is None
    _import(client, HEADER, f"bob,{params['k']},true,,false,,").raise_for_status()
    assert '"Full"' in client.get("/c", params=params).raise_for_status().text
    assert activity_row(client, "bob")["last_fetch"] == frozen.isoformat()


@pytest.mark.parametrize("options", [{}, {"ts.via": ALIASES[0]}], ids=["profile", "mesh-validation-error"])
def test_profile_in_progress_cannot_outlive_same_key_reimport(mesh_client, monkeypatch, frozen, options):
    client = mesh_client
    psk = ALICE_PROFILE["k"]
    store.update("alice", ts_auth_key="old-mesh-key")

    def download_rules(url):
        client.post("/ssm/delete", data={"username": "alice"}, headers=JSON).raise_for_status()
        _import(client, HEADER, f"alice,{psk},false,,false,,").raise_for_status()
        return {"domain_suffix": ["example.org"]}

    monkeypatch.setattr(main, "build_profile", partial(main.build_profile, fetch_rules=download_rules))
    response = client.get("/c", params={**ALICE_PROFILE, **options, "r4": "https://raw.githubusercontent.com/rules.json"})
    assert response.status_code == 400
    assert response.json() == {"detail": "User verification failed or quota exceeded."}
    assert activity_row(client)["last_fetch"] is None
    fresh = client.get("/c", params=ALICE_PROFILE)
    assert fresh.status_code == 200 and "old-mesh-key" not in fresh.text
    assert activity_row(client)["last_fetch"] == frozen.isoformat()


def test_unrenderable_profile_does_not_advance_last_fetch(mesh_client, monkeypatch):
    # A remote rule set can contain an escaped surrogate that JSON loads but UTF-8 cannot encode.
    def download_rules(url):
        return {"domain_suffix": ["\ud800"]}

    monkeypatch.setattr(main, "build_profile", partial(main.build_profile, fetch_rules=download_rules))
    params = {**ALICE_PROFILE, "r4": "https://raw.githubusercontent.com/rules.json"}
    response = TestClient(app, raise_server_exceptions=False).get("/c", params=params)
    assert response.status_code == 500
    assert activity_row(mesh_client)["last_fetch"] is None


def test_help_expires_while_rendering(client, monkeypatch, frozen):
    from jinja2 import FunctionLoader

    expiry = frozen + timedelta(seconds=1)
    store.update("alice", expires_at=expiry.isoformat(), ts_exit_node="private-gateway")

    def load_help(name):
        monkeypatch.setattr(lifecycle, "now", lambda: expiry)
        return Path("templates", name).read_text()

    monkeypatch.setattr(main.templates.env, "loader", FunctionLoader(load_help))
    monkeypatch.setattr(main.templates.env, "cache", None)
    response = client.get("/help", params={"j": "alice", "k": "a" * 20 + "=="})
    assert response.status_code == 404
    assert response.json() == client.get("/no-such-page").json()


def test_disputed_import_refuses_both_keys_without_revealing_settings(mesh_client):
    client = mesh_client
    _live(client, "bob")
    stored = "x" * 20 + "=="
    _import(client, HEADER, f"bob,{stored},true,,false,{WG_KEY},2606::1/128").raise_for_status()
    store.update("bob", ts_auth_key="private-mesh", ts_exit_node="private-gateway")
    for key in ("b" * 20 + "==", stored):
        _assert_profile_denied(client, {"j": "bob", "k": key, "dp": "/q", "r6": "https://example.org/rules"})
    row = activity_row(client, "bob")
    assert row["identity"] == "Identity mismatch" and row["last_fetch"] is None


def test_old_actions_rejected_after_same_key_reimport(client, frozen, monkeypatch):
    page = "/ssm/server/v1/users"
    form = {"username": "alice"}
    original = client.get(page, headers=JSON).json()["users"][0]
    stale = {**form, "identity_ref": original["identity_ref"]}
    assert f'name="identity_ref" value="{stale["identity_ref"]}"' in _dashboard_users(client)["alice"][1]
    assert client.post("/ssm/delete", data=stale, headers=JSON).status_code == 200
    admin = f"alice,{'a' * 20}==,true,,false,,"
    assert _import(client, HEADER, admin).status_code == 200
    for action, fields in (("admin", {"admin": "false"}), ("expiry", {"expires_at": "2020-01-01"}),
                           ("disable", {}), ("delete", {}), ("mesh", {"ts_auth_key": "stale"}),
                           ("mesh-routing", {}), ("warp", {}), ("renew", {"months": 1}), ("reset-usage", {})):
        result = client.post("/ssm/" + action, data={**stale, **fields}, headers=JSON)
        assert result.status_code == 409, (action, result.text)
    monkeypatch.setattr(lifecycle, "now", lambda: frozen.replace(year=2030))
    replacement = client.get(page, headers=JSON).json()["users"][0]
    assert replacement["identity_ref"] != stale["identity_ref"]
    assert replacement["ambiguous"] is True
    assert "Username reused" in _dashboard_users(client)["alice"][0]
    assert admin in client.get("/ssm/export", headers=ADMIN).text
    assert "alice" in client.ssm.users


def test_dispute_remains_ambiguous_until_a_new_proxy_boot(client, tmp_path, monkeypatch):
    from app import usage

    monkeypatch.setattr(usage, "SSM_CACHE", tmp_path / "ssm-cache.json")
    page = "/ssm/server/v1/users"
    client.ssm.users["alice"]["uPSK"] = "x" * 24
    row = client.get(page, headers=JSON).json()["users"][0]
    assert row["ambiguous"] and row["identity"] == "Identity mismatch"
    client.ssm.users["alice"]["uPSK"] = "a" * 24
    row = TestClient(app).get(page, headers=JSON).json()["users"][0]
    assert row["ambiguous"] and row["identity"] == "Matched"
    boots = tmp_path / "ssm-boots"
    boots.write_text("e" * 64 + "\n")  # First readable checkpoint may be from the same boot.
    assert client.get(page, headers=JSON).json()["users"][0]["ambiguous"]
    boots.write_text(boots.read_text() + "f" * 64 + "\n")
    assert not client.get(page, headers=JSON).json()["users"][0]["ambiguous"]


def test_ssm_only_form_cannot_delete_a_matching_import(client):
    _live(client, "bob")
    page = "/ssm/server/v1/users"
    before = next(u for u in client.get(page, headers=JSON).json()["users"] if u["username"] == "bob")
    assert _import(client, HEADER, BOB).status_code == 200
    stale = {"username": "bob", "identity_ref": before["identity_ref"]}
    assert client.post("/ssm/delete", headers=JSON, data=stale).status_code == 409
    after = next(u for u in client.get(page, headers=JSON).json()["users"] if u["username"] == "bob")
    assert after["identity"] == "Matched" and not after["ambiguous"]
    assert client.get("/help", params={"j": "bob", "k": "b" * 20 + "=="}).status_code == 200


def test_renewal_form_targets_the_displayed_record(client):
    page = client.get("/ssm/form", headers=HTML)
    ref = client.get("/ssm/server/v1/users", headers=JSON).json()["users"][0]["identity_ref"]
    assert f'<option value="{ref}">alice</option>' in page.text
    data = {"identity_ref": ref, "months": 1}
    assert client.post("/ssm/renew", headers=HTML, data=data).status_code == 200
    assert client.post("/ssm/delete", headers=JSON, data={"username": "alice"}).status_code == 200
    assert client.post("/ssm/create", headers=JSON, data={"username": "alice"}).status_code == 200
    assert client.post("/ssm/renew", headers=HTML, data=data).status_code == 409


def test_bulk_reset_from_an_old_dashboard_does_not_reset_a_replacement(client):
    import re

    html = client.get("/ssm/server/v1/users", headers=HTML).text
    ref = re.search(r'name="directory_ref" value="([^"]+)"', html)[1]
    assert client.post("/ssm/reset-all-usage", headers=JSON, data={"directory_ref": ref}).status_code == 200
    assert client.post("/ssm/delete", headers=JSON, data={"username": "alice"}).status_code == 200
    assert client.post("/ssm/create", headers=JSON, data={"username": "alice"}).status_code == 200
    client.ssm.stats_rows = [{"username": "alice", "downlinkBytes": 300}]
    assert client.post("/ssm/reset-all-usage", headers=JSON, data={"directory_ref": ref}).status_code == 409
    row = client.get("/ssm/server/v1/users", headers=JSON).json()["users"][0]
    assert row["downlinkBytes"] == 300 and row["ambiguous"]


def test_failed_ssm_check_does_not_lose_disable_policy(mesh_client):
    mesh_client.ssm.down = True
    form = {"username": "alice"}
    reply = mesh_client.post("/ssm/disable", headers=JSON, data=form)
    assert reply.status_code == 502
    assert reply.json()["disabled"] and reply.json()["authentication"] == "uncertain"
    assert reply.json()["termination"]["result"] == "not_attempted"
    mesh_client.ssm.down = False
    assert mesh_client.get("/c", params=ALICE_PROFILE).status_code == 400
    assert mesh_client.get("/help", params=ALICE_PROFILE).status_code == 404
    assert mesh_client.get("/ssm/server/v1/users", headers=JSON).json()["users"][0]["disabled"]


@pytest.fixture
def proxy_boot(tmp_path, monkeypatch):
    monkeypatch.setattr("app.usage.SSM_CACHE", tmp_path / "ssm-cache.json")

    def append_checkpoint():
        with (tmp_path / "ssm-boots").open("a") as boots:
            boots.write("a" * 64 + "\n")

    return append_checkpoint


@pytest.mark.parametrize("read", ["help", "create", "directory"])
def test_identity_mismatch_during_restart_stays_ambiguous_on_the_new_boot(client, proxy_boot, monkeypatch, read):
    proxy_boot()
    client.ssm.users["alice"]["uPSK"] = "x" * 24
    method = "get_user" if read == "help" else "list_users"
    fetch = getattr(client.ssm, method)

    async def restart_during_read(*args):
        proxy_boot()
        return await fetch(*args)

    with monkeypatch.context() as patch:
        patch.setattr(client.ssm, method, restart_during_read)
        if read == "help":
            assert client.get("/help", params=ALICE_PROFILE).status_code == 404
        elif read == "create":
            client.post("/ssm/create", headers=JSON, data={"username": "bob"}).raise_for_status()
        else:
            assert activity_row(client)["identity"] == "Identity mismatch"

    _live(client, "alice")
    assert activity_row(client)["ambiguous"]
    proxy_boot()
    assert not activity_row(client)["ambiguous"]


def test_help_page_establishes_the_first_verified_boot_after_identity_mismatch(client, proxy_boot):
    client.ssm.users["alice"]["uPSK"] = "x" * 24
    assert client.get("/help", params=ALICE_PROFILE).status_code == 404
    client.ssm.users["alice"]["uPSK"] = "a" * 24
    proxy_boot()
    assert client.get("/help", params=ALICE_PROFILE).status_code == 200
    proxy_boot()
    assert not activity_row(client)["ambiguous"]


@pytest.mark.parametrize("lookup", ["Help page mismatch", "delete"])
def test_single_user_lookup_leaves_other_owners_and_boot_markers_alone(client, proxy_boot, lookup):
    _add_entry(client, "bob")
    _live(client, "bob", "carol")
    client.ssm.users["alice"]["uPSK"] = "x" * 24
    assert activity_row(client)["ambiguous"]
    carol = activity_row(client, "carol")["identity_ref"]
    _live(client, "alice")

    proxy_boot()
    if lookup == "Help page mismatch":
        client.ssm.users["bob"]["uPSK"] = "x" * 24
        assert client.get("/help", params={"j": "bob", "k": "b" * 20 + "=="}).status_code == 404
    else:
        client.post("/ssm/delete", headers=JSON, data={"username": "bob"}).raise_for_status()
    proxy_boot()
    assert activity_row(client)["ambiguous"]
    assert activity_row(client, "carol")["identity_ref"] == carol


def test_create_remembers_an_identity_mismatch_seen_only_in_its_directory_read(client):
    client.ssm.users["alice"]["uPSK"] = "x" * 24
    client.post("/ssm/create", headers=JSON, data={"username": "bob"}).raise_for_status()
    _live(client, "alice")
    row = activity_row(client)
    assert row["identity"] == "Matched" and row["ambiguous"]


def test_profile_check_alone_can_observe_a_dispute(client):
    client.ssm.users["alice"]["uPSK"] = "x" * 24
    assert client.get("/help", params={"j": "alice", "k": "a" * 20 + "=="}).status_code == 404
    client.ssm.users["alice"]["uPSK"] = "a" * 24
    row = client.get("/ssm/server/v1/users", headers=JSON).json()["users"][0]
    assert row["identity"] == "Matched" and row["ambiguous"]


def test_reset_refuses_a_restart_during_live_identity_check(client, monkeypatch, tmp_path):
    from app import usage

    monkeypatch.setattr(usage, "SSM_CACHE", tmp_path / "ssm-cache.json")
    client.ssm.stats_rows = [{"username": "alice", "uplinkBytes": 80}]

    async def restarted(name):
        (tmp_path / "ssm-boots").write_text("a" * 64 + "\n")
        return client.ssm.users[name]

    monkeypatch.setattr(client.ssm, "get_user", restarted)
    assert client.post("/ssm/reset-usage", headers=JSON, data={"username": "alice"}).status_code == 502
    assert client.get("/ssm/server/v1/users", headers=JSON).json()["users"][0]["uplinkBytes"] == 80


@pytest.mark.parametrize("intervening", ["changed", "absent"])
def test_ssm_only_replacement_invalidates_even_a_returning_key(client, intervening):
    page = "/ssm/server/v1/users"

    def bob():
        return next(row for row in client.get(page, headers=JSON).json()["users"] if row["username"] == "bob")

    _live(client, "bob")
    old = bob()["identity_ref"]
    if intervening == "changed":
        client.ssm.users["bob"]["uPSK"] = "x" * 24
    else:
        del client.ssm.users["bob"]
    assert client.get(page, headers=JSON).status_code == 200
    _live(client, "bob")
    current = bob()
    assert current["ambiguous"] and current["identity_ref"] != old
    data = {"username": "bob", "identity_ref": old}
    assert client.post("/ssm/delete", headers=JSON, data=data).status_code == 409
    assert "bob" in client.ssm.users


@pytest.mark.parametrize("body", [b"{}", b"null", b"not JSON"])
def test_disable_needs_positive_ssm_absence_and_binds_json_retry(client, monkeypatch, body):
    import httpx

    def ssm(request):
        return httpx.Response(200, content=body)

    with monkeypatch.context() as patch:
        real = httpx.AsyncClient
        patch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(ssm), **kw))
        patch.setattr(ssm_api, "client", ssm_api.HttpSsm("http://ssm"))
        reply = client.post("/ssm/disable", headers=JSON, data={"username": "alice"})
        assert reply.status_code == 502
        assert reply.json()["disabled"] and reply.json()["authentication"] == "uncertain"
        assert reply.json()["termination"]["result"] == "not_attempted"
    form = {"username": "alice", "retry": reply.json()["retry"]}
    assert client.post("/ssm/disable", headers=JSON, data=form).json()["authentication"] == "removed"
    stale = client.post("/ssm/disable", headers=JSON, data=form)
    assert stale.status_code == 409 and stale.headers["cache-control"] == "no-store"


def test_expiry_report_preserves_policy_during_outage_and_rejects_cross_origin_retry(client, frozen):
    form = {"username": "alice", "expires_at": "2020-01-01"}
    client.ssm.down = True
    reply = client.post("/ssm/expiry", data=form, headers=HTML)
    assert reply.status_code == 502 and reply.headers["cache-control"] == "no-store"
    assert "Expired" in reply.text and "Could not verify" in reply.text and "No attempt" in reply.text
    assert 'action="/ssm/expiry"' in reply.text and "ssm-api is down" not in reply.text
    retry = reply.text.split('name="retry" value="')[1].split('"')[0]
    client.ssm.down = False
    assert activity_row(client)["expired"]
    data = {"username": "alice", "retry": retry}
    assert client.post("/ssm/expiry", data=data, headers={**JSON, "Origin": "https://other.test"}).status_code == 403
    result = client.post("/ssm/expiry", data=data, headers=JSON).raise_for_status().json()
    assert result["authentication"] == "removed" and result["expires_at"] == "2020-01-01T00:00:00+00:00"
    assert "alice" not in client.ssm.users
