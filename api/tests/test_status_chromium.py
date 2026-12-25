"""Optional dashboard checks with Playwright and system Chromium."""

import shutil
from pathlib import Path

import pytest
from app import auth
from app.main import app
from fastapi.testclient import TestClient

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def dashboard(user_store, fake_ssm, monkeypatch, request, restricted_proxy):
    chromium = shutil.which("chromium")
    if not chromium:
        pytest.skip("requires chromium")
    monkeypatch.setenv("APP_ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("SING_BOX_CONTROL_ENABLED", "true")
    monkeypatch.delenv("SING_BOX_USER_ACTIVITY_ENABLED", raising=False)
    monkeypatch.setenv("APP_ADMIN_USER", "admin")
    user_store.add(name="alice", password="a" * 20 + "==")
    fake_ssm.stats_rows = [{"username": "alice", "downlinkBytes": 1024}]
    if getattr(request, "param", False):
        for name in ("bob", "carol"):
            user_store.add(name=name, password=name[0] * 20 + "==")
            fake_ssm.stats_rows.append({"username": name, "downlinkBytes": 0})
    with TestClient(app) as client:
        html = client.get(auth.OVERVIEW, auth=("admin", "secret"), headers={"Accept": "text/html"}).text

    with playwright.sync_playwright() as toolkit:
        browser = toolkit.chromium.launch(executable_path=chromium)
        page = browser.new_page(viewport={"width": 320, "height": 800})
        assets = Path(__file__).resolve().parents[1] / "static/admin"
        page.route("**/ssm/assets/*", lambda route: route.fulfill(path=assets / route.request.url.split("/")[-1]))
        page.route("**/users", lambda route: route.fulfill(body=html, content_type="text/html"))
        page.clock.install()
        page.clock.pause_at(page.evaluate("Date.now() + 1000"))
        page.add_init_script("""
          window.requests = 0;
          window.fetch = async (url, options) => {
            if (url !== "/ssm/status") throw Error(url);
            requests++;
            if (window.latency) await new Promise(resolve => setTimeout(resolve, latency));
            if (window.failure) return new Response(null, {status: failure});
            if (window.outage) return Response.json(outage);
            const ref = document.querySelector("[data-connections-for]")?.dataset.connectionsFor;
            return Response.json({
              user_connections: window.users || {
                availability: "Live", observed_at: new Date().toISOString(), counts: {[ref]: 0}
              },
              availability: "Live", observed_at: new Date().toISOString(),
              download_bytes_per_second: window.gap ? null : 2048,
              upload_bytes_per_second: window.gap ? null : 0
            });
          };
        """)
        page.goto("https://vpn.example" + auth.OVERVIEW)
        yield page
        browser.close()


def test_live_chart_keeps_edits_and_shows_gaps(dashboard):
    page = dashboard
    assert page.locator("#download-rate").text_content() == "2.00 KB/s"
    assert page.locator("#upload-rate").text_content() == "0 B/s"
    page.locator("details.user > summary").press("Enter")
    edit = page.locator("input[name=ts_auth_key]")
    edit.fill("unfinished")
    page.clock.run_for(2000)
    page.evaluate("window.gap = true")
    page.clock.run_for(2000)
    assert page.locator("#download-rate").text_content() == "—"
    page.evaluate("window.gap = false")
    page.clock.run_for(4000)
    for line in page.locator(".traffic-plot path").all():
        assert line.get_attribute("d").count("M") == 2
    assert edit.is_visible() and edit.input_value() == "unfinished"
    assert edit.evaluate("e => e === document.activeElement")
    assert page.locator(".bar").count() == 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.clock.run_for(62000)
    assert page.locator("#download-line").get_attribute("d").count("M") == 1
    page.reload()
    assert "L" not in page.locator("#download-line").get_attribute("d")


def test_pause_resume_backoff_and_expiry(dashboard):
    page = dashboard
    page.get_by_role("button", name="Pause updates").press("Enter")
    page.clock.run_for(6000)
    assert page.evaluate("requests") == 1
    page.get_by_role("button", name="Resume updates").press("Enter")
    # Let the resumed snapshot render before fast-forwarding the next request.
    playwright.expect(page.locator("#availability")).to_have_text("Live")
    assert page.evaluate("requests") == 2
    page.evaluate("window.failure = 503")
    page.clock.run_for(5000)
    assert page.evaluate("requests") == 3
    page.evaluate("window.failure = 401")
    page.clock.run_for(30000)
    assert page.evaluate("requests") == 4
    assert page.locator("#availability").text_content() == "Sign in required"


def test_hidden_tab_suspends_even_during_a_slow_request(dashboard):
    page = dashboard
    page.evaluate("window.latency = 4000")
    page.clock.run_for(5000)
    assert page.evaluate("requests") == 2
    page.evaluate("""
      Object.defineProperty(document, "hidden", {get: () => window.hide});
      window.hide = true;
      document.dispatchEvent(new Event("visibilitychange"));
    """)
    page.clock.run_for(10000)
    assert page.evaluate("requests") == 2
    page.evaluate('window.hide = false; document.dispatchEvent(new Event("visibilitychange"))')
    assert page.evaluate("requests") == 3


def test_polling_cadence_includes_network_time(dashboard):
    dashboard.evaluate("window.latency = 200")
    dashboard.clock.run_for(6300)
    assert dashboard.evaluate("requests") == 4


def test_native_outage_keeps_last_observation_and_recovers_in_place(dashboard):
    page = dashboard
    observed = page.locator("#observed-at")
    last = observed.get_attribute("datetime")
    assert last
    for state in ("Stale", "Unavailable", "Misconfigured", "Incompatible"):
        page.evaluate("sample => window.outage = sample", {"availability": state, "observed_at": last})
        page.clock.run_for(2000)
        assert page.locator("#availability").text_content() == state
        assert observed.get_attribute("datetime") == last
        assert page.locator("#upload-rate").text_content() == "—"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("window.outage = null")
    page.clock.run_for(2000)
    assert page.locator("#availability").text_content() == "Live"
    assert observed.get_attribute("datetime") != last
    assert page.locator("#download-rate").text_content() == "2.00 KB/s"
    assert page.locator("#download-line").get_attribute("d").count("M") == 2


def test_directory_refresh_is_bound_to_the_displayed_identity(dashboard):
    page = dashboard
    cell = page.locator("[data-connections-for]")
    assert cell.count() == 1
    assert cell.text_content() == "0"
    page.evaluate("""() => {
      const ref = document.querySelector("[data-connections-for]").dataset.connectionsFor;
      window.users = {availability: "Live", complete: false, counts: {[ref]: 2}};
    }""")
    page.clock.run_for(2000)
    assert page.locator("#users-availability").text_content() == "Incomplete"
    assert cell.text_content() == "2"
    observed = page.locator("#users-observed-at")
    last = observed.get_attribute("datetime")
    assert last
    page.evaluate("window.users = {availability: 'Live', counts: {replacement: 3}}")
    page.clock.run_for(2000)
    assert cell.text_content() == "—"
    page.evaluate("window.users = {availability: 'Unavailable', counts: {}}")
    page.clock.run_for(2000)
    assert page.locator("#availability").text_content() == "Live"
    assert page.locator("#users-availability").text_content() == "Unavailable"
    assert observed.get_attribute("datetime") == last
    page.get_by_role("button", name="Pause updates").press("Enter")
    assert page.locator("#users-availability").text_content() == "Paused"


def test_live_user_fields_render_without_replacing_a_row(dashboard):
    page = dashboard
    page.locator("details.user > summary").press("Enter")
    edit = page.locator("input[name=ts_auth_key]")
    edit.fill("unfinished")
    page.evaluate("""() => {
      const ref = document.querySelector('[data-connections-for]').dataset.connectionsFor;
      window.at = new Date().toISOString();
      window.users = {availability: 'Live', counts: {[ref]: 1}, last_activity: {[ref]: at},
        traffic_after_revocation: [ref],
        rates: {[ref]: {upload_bytes_per_second: 1024, download_bytes_per_second: 0}}};
    }""")
    page.clock.run_for(2000)
    assert page.locator("[data-upload-rate]").text_content() == "1.00 KB/s"
    assert page.locator("[data-download-rate]").text_content() == "0 B/s"
    assert page.locator("[data-activity-for] time").get_attribute("datetime") == page.evaluate("window.at")
    assert page.locator("[data-revocation-for]").is_visible()
    assert edit.is_visible() and edit.input_value() == "unfinished"
    for width in (320, 721, 1280):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    page.evaluate("window.users = {availability: 'Unavailable'}")
    page.clock.run_for(2000)
    assert page.locator("[data-upload-rate]").text_content() == "—"
    assert page.locator("[data-activity-for] time").get_attribute("datetime") == page.evaluate("window.at")
    assert not page.locator("[data-revocation-for]").is_visible()

    page.evaluate("""() => {
      const ref = document.querySelector('[data-activity-for]').dataset.activityFor;
      window.at = new Date().toISOString();
      window.outage = {availability: 'Disabled',
        user_connections: {availability: 'Disabled', last_activity: {[ref]: at}}};
    }""")
    page.clock.run_for(2000)
    assert page.locator("[data-activity-for] time").get_attribute("datetime") == page.evaluate("window.at")
    assert not page.locator(".traffic-plot").is_visible()
    assert page.get_by_role("button", name="Pause updates").is_visible()


@pytest.mark.parametrize("dashboard", [True], indirect=True)
def test_directory_view_filter_and_sort_are_applied_only_on_request(dashboard):
    page = dashboard
    page.evaluate("""() => {
      const rows = [...document.querySelectorAll('.user')];
      const refs = rows.map(row => row.querySelector('[data-connections-for]').dataset.connectionsFor);
      window.users = {availability: 'Live', counts: {[refs[0]]: 1, [refs[1]]: 2, [refs[2]]: 0},
        rates: {[refs[0]]: {upload_bytes_per_second: 0, download_bytes_per_second: 0},
                [refs[1]]: {upload_bytes_per_second: 20, download_bytes_per_second: 1},
                [refs[2]]: {upload_bytes_per_second: 0, download_bytes_per_second: 0}},
        traffic_after_revocation: [refs[1]]};
    }""")
    page.clock.run_for(2000)
    page.get_by_label("Filter users").select_option("open")
    page.get_by_label("Sort users").select_option("upload")
    page.get_by_role("button", name="Apply directory view").click()
    visible = page.locator("details.user:visible .identity b")
    assert visible.all_text_contents() == ["bob", "alice"]
    page.locator("details.user:visible > summary").first.press("Enter")
    edit = page.locator("details.user:visible input[name=ts_auth_key]").first
    edit.fill("unfinished")
    page.evaluate("document.getElementById('apply-directory').click()")
    assert edit.evaluate("e => e === document.activeElement")
    page.evaluate("window.users = {availability: 'Unavailable'}")
    page.clock.run_for(2000)
    assert visible.all_text_contents() == ["bob", "alice"]
    assert edit.input_value() == "unfinished" and edit.evaluate("e => e === document.activeElement")
    page.get_by_role("button", name="Apply directory view").click()
    assert visible.count() == 0
    assert "unavailable or disputed" in page.locator("#directory-empty").text_content()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("dashboard", [True], indirect=True)
def test_directory_view_filters_sorts_and_pause(dashboard):
    page = dashboard
    page.evaluate("""() => {
      const rows = [...document.querySelectorAll('.user')];
      const refs = rows.map(row => row.querySelector('[data-connections-for]').dataset.connectionsFor);
      window.refs = refs;
      window.users = {availability: 'Live', counts: {[refs[0]]: 1, [refs[1]]: 1},
        rates: {[refs[0]]: {upload_bytes_per_second: 0, download_bytes_per_second: 0},
                [refs[1]]: {upload_bytes_per_second: 0, download_bytes_per_second: 50}},
        last_activity: {[refs[0]]: '2026-01-01T00:00:00Z', [refs[1]]: '2026-02-01T00:00:00Z'},
        traffic_after_revocation: [refs[1]]};
    }""")
    page.clock.run_for(2000)
    visible = page.locator("details.user:visible .identity b")
    apply = page.get_by_role("button", name="Apply directory view")
    filters = page.get_by_label("Filter users")
    sort = page.get_by_label("Sort users")
    filters.select_option("transferring")
    apply.click()
    assert visible.all_text_contents() == ["bob"]
    filters.select_option("revoked")
    apply.click()
    assert visible.all_text_contents() == ["bob"]
    filters.select_option("all")
    sort.select_option("download")
    apply.click()
    assert visible.all_text_contents() == ["bob", "alice", "carol"]
    sort.select_option("activity")
    apply.click()
    assert visible.all_text_contents() == ["bob", "alice", "carol"]
    sort.select_option("default")
    apply.click()
    assert visible.all_text_contents() == ["alice", "bob", "carol"]
    page.get_by_role("button", name="Pause updates").click()
    page.evaluate("window.users = {availability: 'Unavailable'}")
    page.clock.run_for(6000)
    filters.select_option("open")
    apply.click()
    assert visible.all_text_contents() == ["alice", "bob"]
    page.get_by_role("button", name="Resume updates").click()
    playwright.expect(page.locator("#users-availability")).to_have_text("Unavailable")
    assert visible.all_text_contents() == ["alice", "bob"]
    apply.click()
    assert visible.count() == 0


def test_disconnect_confirms_once_and_reports_only_verified_outcomes(dashboard):
    page = dashboard
    page.locator("details.user > summary").press("Enter")
    button = page.get_by_role("button", name="Disconnect user")
    assert button.count() == 1
    assert button.is_disabled()
    page.evaluate("""() => {
        const ref = document.querySelector("[data-connections-for]").dataset.connectionsFor;
        window.users = {availability: "Live", complete: true, counts: {[ref]: 2}, disconnect_tokens: {[ref]: "once"}};
        window.actions = [];
        window.confirm = text => { window.question = text; return true; };
        const poll = window.fetch;
        window.fetch = (url, options) => {
          if (url !== "/ssm/disconnect") return poll(url, options);
          actions.push([options.method, JSON.parse(options.body)]);
          return new Promise(resolve => window.reply = () => resolve(Response.json(
            {result: "partial", targets: 2, remaining: 1, new: 3}
          )));
        };
    }""")
    page.clock.run_for(2000)
    button.press("Enter")
    question = page.evaluate("question")
    assert "alice" in question and "2" in question and "reconnect" in question
    page.clock.run_for(2000)
    assert button.is_disabled()
    page.evaluate("reply()")
    assert page.evaluate("actions") == [["POST", {"username": "alice", "token": "once",
                                                  "identity_ref": page.locator("[data-connections-for]").get_attribute(
                                                      "data-connections-for")}]]
    outcome = page.locator(".user-detail").get_by_text("1 of 2 original")
    assert "3 new" in outcome.text_content(timeout=1000)
    assert button.is_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
