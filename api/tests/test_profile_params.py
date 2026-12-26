import logging
import os
import secrets
import sys
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import main  # noqa: E402
from app.utils import MeshValidationError  # noqa: E402


@pytest.fixture
def seen(monkeypatch, user_store):
    """build_profile kwargs of the last `/c` request."""
    user_store.add(name="alice", password="a" * 20 + "==")
    seen = {}

    def build_profile(template, user, **kwargs):
        seen.clear()
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(main, "verify_user", lambda j, k, **_: {})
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
    monkeypatch.setattr(main, "verify_user", lambda j, k, **_: user)
    monkeypatch.setattr(main, "build_profile", partial(
        main.build_profile, control_url="https://hs.example",
        fetch_rules=lambda url: {"domain_suffix": ["example.org"]},
    ))

    def fetch(query=""):
        response = get(query)
        assert response.status_code == 200, response.text
        return response.json()

    return fetch, user


@pytest.mark.parametrize("selector", ["Remote DNS Detour", "DNS Detour"])
def test_dd_cannot_reintroduce_admin_selector(profile, selector):
    fetch, user = profile
    config = fetch(f"dd={selector}")
    resolver = next(s for s in config["dns"]["servers"] if s["tag"] == "dns-resolver")
    assert resolver["detour"] == "DNS Detour"
    user["admin"] = False
    assert get(f"dd={selector}").status_code == 400
    servers = fetch("dd=direct")["dns"]["servers"]
    assert next(s for s in servers if s["tag"] == "dns-resolver")["detour"] == "direct"


@pytest.mark.parametrize("rd", ["", "proxy", "direct"])
def test_rule_download_client(profile, rd):
    fetch, _ = profile
    config = fetch(f"rd={rd}" if rd else "")
    assert config["route"]["default_http_client"] == (rd or "proxy")


def test_rule_download_rejects_outbound_name(profile):
    response = get("rd=shadowsocks-uot")
    assert response.status_code == 400
    assert "rd: unknown HTTP client" in response.json()["detail"]


@pytest.mark.parametrize("field, reason", [
    ("ts.accept_routes", "boolean"), ("ts.ephemeral", "boolean"),
    ("rr.ip_cidr", "IPv4"), ("rd", "HTTP client"),
])
def test_profile_validation_omits_raw_query_values(profile, caplog, field, reason):
    caplog.set_level(logging.INFO)
    # The test client's own access log includes the entire URL.
    caplog.set_level(logging.WARNING, logger="httpx")
    response = get(f"{field}=private-query-value")
    assert response.status_code == 400
    assert field in response.text and reason in response.text
    assert "private-query-value" not in response.text + caplog.text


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


VIA = "ts.via=2,192.168.0.101,10.254.2.101"
OTHER_SITE = "ts.via=3,192.168.0.101,10.254.3.101"


@pytest.mark.parametrize("warp", [False, True])
@pytest.mark.parametrize("query, aliases, destinations", [
    (VIA, ["10.254.2.101/32"], ["fd7a:115c:a1e0:b1a:0:2:c0a8:65"]),
    (OTHER_SITE + "&" + VIA, ["10.254.3.101/32", "10.254.2.101/32"],
     ["fd7a:115c:a1e0:b1a:0:3:c0a8:65", "fd7a:115c:a1e0:b1a:0:2:c0a8:65"]),
])
def test_alias_routes_literal_device_traffic_only_through_its_mesh_route(profile, warp, query, aliases, destinations):
    fetch, user = profile
    user.update(warp_key="key", warp_ipv6="2606:4700::1/128")
    params = "ts.accept_routes=true" + ("&r6=https://example.org" if warp else "")
    baseline = fetch(params)
    config = fetch(f"{params}&{query}")
    assert config["inbounds"] == baseline["inbounds"]
    assert config["endpoints"] == baseline["endpoints"]
    assert config["endpoints"][0]["advertise_routes"] == []

    rules = config["route"]["rules"]
    device = {"inbound": ["tun-in", "mixed-in"], "ip_version": 4, "network": ["tcp", "udp"]}
    mapped = {**device, "ip_cidr": [ip + "/128" for ip in destinations]}
    hijack = rules.index({"port": 53, "action": "hijack-dns"})
    assert rules[hijack - 1] == {**device, "ip_cidr": aliases, "port": 53, "action": "reject"}
    start = next(i for i, r in enumerate(rules) if r.get("action") == "route-options")
    assert hijack < start
    assert rules[start - 1]["action"] == "reject"
    assert {"network": "tcp", "port": [5222, 853]} in rules[start - 1]["rules"]
    hosts = {}
    for i, (alias, destination) in enumerate(zip(aliases, destinations, strict=True)):
        rule = rules[start + i]
        label = rule["override_address"]
        assert label.endswith(".alias.invalid") and label not in hosts
        assert rule == {**device, "ip_cidr": [alias], "action": "route-options", "override_address": label}
        hosts[label] = [destination]

    lookup = start + len(aliases)
    assert rules[lookup:lookup + 3] == [
        {**device, "action": "resolve", "server": "local-map", "strategy": "ipv6_only", "disable_cache": True},
        {**mapped, "preferred_by": "ts-ep", "outbound": "ts-ep"},
        {**mapped, "action": "reject"},
    ]
    assert rules[lookup + 3]["preferred_by"] == "ts-ep"
    assert all(r.get("outbound") in (None, "ts-ep") for r in rules[:start])
    assert rules[:hijack - 1] + rules[hijack:start] + rules[lookup + 3:] == baseline["route"]["rules"]
    dns = config["dns"]
    assert dns["servers"] == baseline["dns"]["servers"] + [{
        "type": "hosts", "tag": "local-map", "predefined": hosts,
    }]
    assert dns["rules"] == [
        {"domain_suffix": ["alias.invalid"], "action": "predefined", "rcode": "NXDOMAIN"},
        *baseline["dns"]["rules"],
    ]


@pytest.mark.parametrize("query, message", [
    ("ts.via=bad", "ts.via row 1: expected Site ID, real IPv4, alias IPv4"),
    (VIA, "ts.via requires ts.accept_routes=true"),
])
def test_profile_returns_only_public_mesh_message(profile, monkeypatch, query, message):
    monkeypatch.setattr(MeshValidationError, "__str__", lambda self: "private diagnostics")
    response = get(query)
    assert response.status_code == 400
    assert response.json() == {"detail": message}


def test_invalid_aliases_take_precedence_over_missing_control_url(profile, monkeypatch):
    _, user = profile
    monkeypatch.setattr(main, "build_profile", partial(main.build_profile, control_url=""))
    response = get(VIA)
    assert response.status_code == 400 and "ts.accept_routes" in response.text
    user.update(ts_accept_routes=True, ts_exit_node="gateway")
    response = get(VIA)
    assert response.status_code == 400 and "ts.exit_node" in response.text
    user.update(ts_via=[VIA.removeprefix("ts.via=")], ts_exit_node="")
    for query, field in [
        ("ts.accept_routes=false", "ts.accept_routes"),
        ("ts.exit_node=gateway", "ts.exit_node"),
        ("rr.ip_cidr=10.254.2.101", "rr.ip_cidr"),
    ]:
        response = get(query)
        assert response.status_code == 400 and field in response.text
    for query in ("", "ts.via="):
        response = get(query)
        assert response.status_code == 500 and "APP_TS_CONTROL_URL" in response.text


def test_alias_requires_effective_mesh_key_route_acceptance_and_no_selected_exit(profile):
    fetch, user = profile
    for options, conflict in [
        ("", "ts.accept_routes"),
        ("&ts.accept_routes=true&ts.exit_node=gateway", "ts.exit_node"),
    ]:
        response = get(VIA + options)
        assert response.status_code == 400
        assert "ts.via" in response.text and conflict in response.text

    user.update(ts_accept_routes=True, ts_exit_node="gateway")
    response = get(VIA)
    assert response.status_code == 400 and "ts.exit_node" in response.text
    assert "exit_node" not in fetch(VIA + "&ts.exit_node=")["endpoints"][0]
    assert fetch(VIA + "&ts.advertise_exit_node=true")["endpoints"][0]["advertise_exit_node"]
    response = get(VIA + "&ts.exit_node=&ts.accept_routes=false")
    assert response.status_code == 400 and "ts.accept_routes" in response.text

    user.clear()
    response = get(VIA + "&ts.accept_routes=true")
    assert response.status_code == 400 and "Mesh key" in response.text
    assert fetch("ts.via=") == fetch()


@pytest.mark.parametrize("value, field", [
    ("2,10.0.0.1", "Site ID, real IPv4, alias IPv4"),
    ("2,10.0.0.1,10.0.0.2,10.0.0.3", "Site ID, real IPv4, alias IPv4"),
    *[(f"{site},10.0.0.1,10.0.0.2", "Site ID") for site in ("", "-1", "65536", "0xff", "2.0", "%2B2", "９")],
    *[(f"2,{ip},10.0.0.2", "real IPv4") for ip in (
        "", "10.0.0.1/32", "172.32.0.1", "192.169.0.1", "192.0.2.1", "127.0.0.1", "10.0.0.1:80",
    )],
    *[(f"2,10.0.0.1,{ip}", "alias IPv4") for ip in (
        "", "10.0.0.1", "alice.example", "fd00::1", "10.0.0.2/32", "172.15.255.255", "100.64.0.1", "tskey-test",
    )],
])
def test_malformed_alias_identifies_field_without_echoing_credentials(profile, value, field):
    response = get("ts.accept_routes=true&ts.via=" + value)
    assert response.status_code == 400
    assert "ts.via" in response.text and field in response.text
    assert "tskey-test" not in response.text and "a" * 20 not in response.text


@pytest.mark.parametrize("alias, extra, conflict", [
    ("10.10.10.0", "", "TUN"), ("10.10.10.3", "", "TUN"),
    ("172.16.0.2", "", "WARP"),
    ("10.254.2.101", "&rr.ip_cidr=10.0.0.1&rr.ip_cidr=10.254.2.101", "rr.ip_cidr"),
    ("10.254.2.101", "&ts.advertise_routes=fd00::/64,10.254.2.8/24", "ts.advertise_routes"),
])
def test_alias_conflicts_with_known_addresses(profile, alias, extra, conflict):
    response = get(f"ts.accept_routes=true&{OTHER_SITE}&ts.via=2,192.168.0.101,{alias}{extra}")
    assert response.status_code == 400
    assert "ts.via row 2" in response.text and conflict in response.text


@pytest.mark.parametrize("site, real, expected", [
    ("0", "10.0.0.0", "fd7a:115c:a1e0:b1a::a00:0"),
    ("65535", "172.31.255.255", "fd7a:115c:a1e0:b1a:0:ffff:ac1f:ffff"),
    ("00002", "192.168.0.101", "fd7a:115c:a1e0:b1a:0:2:c0a8:65"),
])
def test_4via6_destination_depends_on_site_and_real_host_only(profile, site, real, expected):
    fetch, _ = profile
    for alias in ("10.255.255.255", "172.16.0.0", "192.168.255.255"):
        config = fetch(f"ts.accept_routes=true&ts.via={site},{real},{alias}")
        hosts = next(s for s in config["dns"]["servers"] if s["tag"] == "local-map")
        assert list(hosts["predefined"].values()) == [[expected]]


def test_alias_list_and_other_overrides_are_isolated_between_fetches_and_users(monkeypatch, user_store, fake_ssm, frozen):
    from app.utils import ssm_key

    psk = "a" * 20 + "=="
    user_store.add(name="alice", password=psk, ts_auth_key="test-key", ts_accept_routes=True,
                   ts_advertise_routes="10.254.0.0/16")
    fake_ssm.users["alice"] = {"username": "alice", "uPSK": ssm_key(psk)}
    bob_psk = main.lifecycle.new_psk()
    dummy_mesh_key = f"test-only-{secrets.token_hex(8)}"
    user_store.add(name="bob", password=bob_psk, ts_auth_key=dummy_mesh_key, ts_accept_routes=True)
    fake_ssm.users["bob"] = {"username": "bob", "uPSK": ssm_key(bob_psk)}
    template = main.load_template(Path(__file__).resolve().parents[2] / "scaffolds/client")
    monkeypatch.setattr(main, "load_template", lambda: template)
    monkeypatch.setattr(main, "build_profile", partial(main.build_profile, control_url="https://hs.example"))
    original = user_store.get("alice")
    query = f"{VIA}&{OTHER_SITE}&ts.hostname=phone&ll=trace&dh=override.example&rr.ip_cidr=10.9.8.7"
    duplicate = get(f"{query}&{VIA}&ts.advertise_routes=")
    assert duplicate.status_code == 400 and "row 3" in duplicate.text
    assert user_store.get("alice") == original
    rejected = get(query)
    assert rejected.status_code == 400 and "ts.advertise_routes" in rejected.text
    assert user_store.get("alice") == original

    delivered = get(query + "&ts.advertise_routes=")
    assert delivered.status_code == 200
    assert delivered.json()["endpoints"][0]["hostname"] == "phone"
    assert "10.254.2.101/32" in delivered.text and "10.254.3.101/32" in delivered.text
    assert "10.9.8.7/32" in delivered.text and "override.example" in delivered.text
    assert user_store.get("alice") == {**original, "last_fetch": frozen.isoformat()}

    bob = TestClient(main.app).get(f"/c?j=bob&k={bob_psk}&dp=/q")
    assert bob.status_code == 200 and bob.json()["endpoints"][0]["auth_key"] == dummy_mesh_key
    assert "local-map" not in bob.text and "phone" not in bob.text and "test-key" not in bob.text

    replacement = get(OTHER_SITE + "&ts.advertise_routes=")
    assert replacement.status_code == 200 and "10.254.3.101/32" in replacement.text
    assert "10.254.2.101" not in replacement.text and "fd7a:115c:a1e0:b1a:0:2:c0a8:65" not in replacement.text
    fresh = get("")
    assert fresh.status_code == 200 and fresh.json() == get("ts.via=").json()
    assert fresh.json()["endpoints"][0]["advertise_routes"] == ["10.254.0.0/16"]
    for value in ("phone", "override.example", "10.9.8.7", "local-map", "alias.invalid", "10.254.2.101", "10.254.3.101"):
        assert value not in fresh.text


def test_aliases_at_one_site_can_select_different_hosts_or_share_a_destination(profile):
    fetch, _ = profile
    config = fetch(f"ts.accept_routes=true&{VIA}&ts.via=2,192.168.0.102,10.254.2.102"
                   "&ts.via=2,192.168.0.101,10.254.2.201")
    hosts = next(s["predefined"] for s in config["dns"]["servers"] if s["tag"] == "local-map")
    overrides = [r for r in config["route"]["rules"] if r.get("action") == "route-options"]
    assert [(r["ip_cidr"], hosts[r["override_address"]]) for r in overrides] == [
        (["10.254.2.101/32"], ["fd7a:115c:a1e0:b1a:0:2:c0a8:65"]),
        (["10.254.2.102/32"], ["fd7a:115c:a1e0:b1a:0:2:c0a8:66"]),
        (["10.254.2.201/32"], ["fd7a:115c:a1e0:b1a:0:2:c0a8:65"]),
    ]


@pytest.mark.parametrize("query, row, field", [
    ("ts.via=&ts.via=", 2, "empty"),
    ("ts.via=&" + VIA, 1, "empty"),
    (VIA + "&ts.via=", 2, "empty"),
    (VIA + "&ts.via=3,10.0.0.1", 2, "Site ID, real IPv4, alias IPv4"),
    (VIA + "&ts.via=65536,10.0.0.1,10.0.0.2", 2, "Site ID"),
    (VIA + "&ts.via=3,tskey-test,10.0.0.2", 2, "real IPv4"),
    (VIA + "&" + OTHER_SITE + "&ts.via=4,10.0.0.1,10.0.0.2:80", 3, "alias IPv4"),
])
def test_bad_alias_row_rejects_whole_profile_without_echoing_inputs(profile, query, row, field):
    response = get("ts.accept_routes=true&" + query)
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert f"ts.via row {row}" in detail and field in detail
    assert "tskey-test" not in response.text and "a" * 20 not in response.text
    assert "10.254.2.101" not in response.text and "endpoints" not in response.json()


@pytest.mark.parametrize("second, conflict", [
    (VIA, "alias IPv4"),
    ("ts.via=3,192.168.0.102,10.254.2.101", "alias IPv4"),
    ("ts.via=3,192.168.0.102,192.168.0.101", "real IPv4"),
    ("ts.via=3,10.254.2.101,10.254.3.101", "real IPv4"),
])
def test_alias_collisions_identify_both_rows_in_either_order(profile, second, conflict):
    response = get(f"ts.accept_routes=true&{VIA}&{second}")
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "ts.via" in detail and "row 1" in detail and "row 2" in detail
    assert "alias IPv4" in detail and conflict in detail
