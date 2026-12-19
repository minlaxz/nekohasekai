import os
import sys
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import main  # noqa: E402


@pytest.fixture
def seen(monkeypatch, user_store):
    """build_profile kwargs of the last `/c` request."""
    user_store.add(name="alice", password="a" * 20 + "==")
    seen = {}

    def build_profile(template, user, **kwargs):
        seen.clear()
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(main, "verify_user", lambda j, k: None)
    monkeypatch.setattr(main, "load_template", dict)
    monkeypatch.setattr(main, "build_profile", build_profile)
    return seen


def get(query):
    return TestClient(main.app).get(f"/c?j=alice&k={'a' * 20}==&dp=/q&{query}")


def test_r4_is_the_user_rule_set(seen):
    assert get("r4=https://x/r.json&r6=https://x/r6.json").status_code == 200
    assert seen["rules_url"] == "https://x/r.json"
    assert seen["rules_v6_url"] == "https://x/r6.json"


def test_old_r_fails_loudly(seen):
    r = get("r=https://x/r.json")
    assert r.status_code == 400
    assert "r4" in r.text
    assert not seen


def test_rr_ip_cidr_is_the_user_ip_list(seen):
    assert get("rr.ip_cidr=1.2.3.4,1.2.3.5").status_code == 200
    assert seen["user_ips"] == "1.2.3.4,1.2.3.5"


def test_rr_ip_cidr_repeated_params_combine(seen):
    assert get("rr.ip_cidr=1.2.3.4&rr.ip_cidr=1.2.3.5").status_code == 200
    assert seen["user_ips"] == "1.2.3.4,1.2.3.5"


def test_rr_ip_cidr_absent_or_empty_means_no_ips(seen):
    assert get("").status_code == 200
    assert seen["user_ips"] == ""
    assert get("rr.ip_cidr=").status_code == 200
    assert seen["user_ips"] == ""


@pytest.mark.parametrize("query", ["rr.port=443", "rr.ip_cdir=1.2.3.4"])
def test_unknown_rr_param_fails_loudly(seen, query):
    r = get(query)
    assert r.status_code == 400
    assert query.split("=")[0] in r.text
    assert not seen


def test_dv_is_gone_and_ignored(seen):
    assert get("dv=6").status_code == 200
    assert "dns_version" not in seen


@pytest.fixture
def profile(monkeypatch):
    """Exercise /c against the real client template, without external services."""
    template = main.load_template(Path(__file__).resolve().parents[2] / "scaffolds/client")
    user = {"ts_auth_key": "tskey-test", "admin": True}
    monkeypatch.setattr(main, "load_template", lambda: template)
    monkeypatch.setattr(main, "user_entry", lambda j: user)
    monkeypatch.setattr(main, "verify_user", lambda j, k: None)
    monkeypatch.setattr(main.lifecycle, "record_fetch", lambda j: None)
    monkeypatch.setattr(main, "build_profile", partial(
        main.build_profile, control_url="https://hs.example",
        fetch_rules=lambda url: {"domain_suffix": ["example.org"]},
    ))

    def fetch(query=""):
        response = get(query)
        assert response.status_code == 200, response.text
        return response.json()

    return fetch, user


@pytest.mark.parametrize("rd", ["", "proxy", "direct"])
def test_rule_download_client(profile, rd):
    fetch, _ = profile
    config = fetch(f"rd={rd}" if rd else "")
    assert config["route"]["default_http_client"] == (rd or "proxy")


def test_rule_download_rejects_outbound_name(profile):
    response = get("rd=shadowsocks-uot")
    assert response.status_code == 400
    assert "rd: no HTTP client tagged" in response.json()["detail"]


def test_mesh_defaults_and_advertisements(profile):
    fetch, _ = profile
    default = fetch()
    ep = default["endpoints"][0]
    assert ep["hostname"] == "alice" and "exit_node" not in ep
    assert ep["advertise_routes"] == []
    for name in ("ephemeral", "accept_routes", "exit_node_allow_lan_access", "advertise_exit_node"):
        assert ep[name] is False

    config = fetch("ts.ephemeral=true&ts.hostname=laptop&ts.advertise_exit_node=true"
                   "&ts.advertise_routes=192.168.1.1/24,10.0.0.0/8&ts.advertise_routes=fd00::1/64")
    ep = config["endpoints"][0]
    assert ep["hostname"] == "laptop" and ep["auth_key"] == "tskey-test"
    assert ep["ephemeral"] is True and ep["advertise_exit_node"] is True
    assert ep["advertise_routes"] == ["192.168.1.0/24", "10.0.0.0/8", "fd00::/64"]
    assert config["route"] == default["route"]
    assert fetch("ts.hostname=&ts.exit_node=&ts.advertise_routes=&ts.ephemeral=false") == default


def test_mesh_routing_precedes_proxy_and_warp_without_changing_dns_or_tun(profile):
    fetch, user = profile
    user.update(warp_key="key", warp_ipv6="2606:4700::1/128")
    default = fetch("r6=https://example.org")
    config = fetch("r6=https://example.org&ts.accept_routes=true&ts.exit_node=gateway&ts.exit_node_allow_lan_access=true")
    ep = config["endpoints"][0]
    assert ep["accept_routes"] is True and ep["exit_node"] == "gateway" and ep["exit_node_allow_lan_access"] is True
    assert config["dns"] == default["dns"] and config["inbounds"] == default["inbounds"]
    before = default["route"]["rules"]
    reject = next(i for i, r in enumerate(before) if r.get("action") == "reject")
    assert before[reject - 1]["action"] == "hijack-dns"
    device = ["tun-in", "mixed-in"]
    assert config["route"]["rules"] == before[:reject] + [
        {"inbound": "mixed-in", "action": "resolve"},
        before[reject],
        {"inbound": device, "preferred_by": "ts-ep", "outbound": "ts-ep"},
        {"inbound": device, "ip_version": 4, "ip_is_private": True, "outbound": "direct"},
        {"inbound": device, "ip_version": 6, "ip_is_private": True, "outbound": "direct"},
        {"inbound": device, "outbound": "ts-ep"},
    ] + before[reject + 1:]


def test_exit_lan_bypass_keeps_mesh_peers_first_even_without_subnet_acceptance(profile):
    fetch, _ = profile
    config = fetch("ts.exit_node=gateway&ts.exit_node_allow_lan_access=true")
    assert config["endpoints"][0]["accept_routes"] is False
    rules = [r for r in config["route"]["rules"] if r.get("inbound") == ["tun-in", "mixed-in"]]
    assert rules[0]["preferred_by"] == rules[0]["outbound"] == "ts-ep"
    assert [r["ip_version"] for r in rules if r.get("ip_is_private")] == [4, 6]
    assert rules[-1]["outbound"] == "ts-ep"


def test_mesh_accept_and_exit_are_independent(profile):
    fetch, _ = profile
    accepted = fetch("ts.accept_routes=true")
    exiting = fetch("ts.exit_node=100.64.0.7")
    assert [r for r in accepted["route"]["rules"] if r.get("inbound") == ["tun-in", "mixed-in"]] == [
        {"inbound": ["tun-in", "mixed-in"], "preferred_by": "ts-ep", "outbound": "ts-ep"}
    ]
    assert [r for r in exiting["route"]["rules"] if r.get("inbound")] == [
        {"inbound": "mixed-in", "action": "resolve"},
        {"inbound": ["tun-in", "mixed-in"], "outbound": "ts-ep"}
    ]
    assert exiting["inbounds"] == fetch()["inbounds"]


def test_mesh_url_overrides_saved_defaults_for_one_device(profile):
    fetch, user = profile
    original = fetch()
    user.update(ts_accept_routes=True, ts_advertise_routes="10.0.0.0/8", ts_advertise_exit_node=True)
    saved = fetch()
    assert saved["endpoints"][0]["advertise_routes"] == ["10.0.0.0/8"]
    assert saved["endpoints"][0]["advertise_exit_node"] is True
    assert fetch("ts.accept_routes=false&ts.advertise_routes=&ts.advertise_exit_node=false") == original
    ep = fetch("ts.exit_node=gateway&ts.advertise_routes=fd00::/64")["endpoints"][0]
    assert ep["accept_routes"] and ep["advertise_routes"] == ["fd00::/64"]
    assert ep["exit_node"] == "gateway" and not ep["advertise_exit_node"]
    assert fetch() == saved

    user.update(ts_advertise_exit_node=False, ts_exit_node="gateway")
    assert fetch()["endpoints"][0]["exit_node"] == "gateway"
    assert "exit_node" not in fetch("ts.exit_node=")["endpoints"][0]
    assert fetch("ts.advertise_exit_node=true") == saved


def test_mesh_options_do_nothing_without_a_key(profile):
    fetch, user = profile
    user.clear()
    assert fetch("ts.accept_routes=true&ts.exit_node=gateway&ts.hostname=phone") == fetch()


@pytest.mark.parametrize("query", [
    "ts.auth_key=secret", "ts.accept_routes=typo", "ts.ephemeral=2", "ts.advertise_routes=10.0.0.1",
    "ts.advertise_routes=192.168.1.0/33", "ts.advertise_routes=10.0.0.0/8,",
    "ts.advertise_routes=0.0.0.0/0", "ts.advertise_routes=::/0",
    "ts.exit_node=foo&ts.advertise_exit_node=true",
])
def test_invalid_mesh_options_fail_loudly(seen, query):
    response = get(query)
    assert response.status_code == 400
    assert query.split("=")[0] in response.text
    assert not seen
