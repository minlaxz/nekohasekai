"""Fetch throwaway /c profiles, check both variants, and stage the non-WARP one for QEMU."""

import json
import logging
from functools import partial
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "api"))
from app import main  # noqa: E402

logging.disable(logging.INFO)  # Keep URLs with credentials out of lab logs.
template = main.load_template(ROOT / "scaffolds/client")
for outbound in template["outbounds"]:
    if outbound["type"] == "shadowsocks":
        outbound["password"] = "AAAAAAAAAAAAAAAAAAAAAA=="
    if outbound["type"] == "shadowtls":
        outbound.update(server="192.0.2.1", server_port=443, password="dummy")
        outbound["tls"]["server_name"] = "example.org"

main.load_template = lambda: template
main.verify_user = lambda j, k: None
main.lifecycle.record_fetch = lambda j: None
main.user_entry = lambda j: {
    "ts_auth_key": "AUTHKEY", "admin": True,
    "warp_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=", "warp_ipv6": "fd00:abcd::2/128",
}
main.build_profile = partial(
    main.build_profile, control_url="http://172.28.0.1:8080",
    fetch_rules=lambda url: {"domain_suffix": ["warp.example.org"]},
)
client = TestClient(main.app)
for warp in (True, False):
    response = client.get(
        "/c?j=upstairs&k=aaaaaaaaaaaaaaaaaaaa==&ll=debug&dp=/&dh=dns.example.org"
        "&dd=shadowsocks-uot&dr=1.1.1.1&df=dns-remote"
        "&ts.accept_routes=true&ts.via=2,192.168.0.101,10.254.2.101"
        + ("&ts.via=3,192.168.0.101,10.254.3.101" if sys.argv[1:] == ["markers"] else "")
        + ("&r6=https://example.org/warp" if warp else "")
    )
    response.raise_for_status()
    profile = response.json()
    Path("profile.json").write_text(json.dumps(profile))
    subprocess.run(["vm/bin/sing-box", "check", "-c", "profile.json"], check=True)
    print(f"Generated /c profile passed sing-box check (WARP={warp})")

# Keep the generated route and DNS rules intact. No external NIC or VPS.
# Headscale owns 9090. Suppress unrelated external URL-test probes in fallback logs.
profile["experimental"]["clash_api"]["external_controller"] = "127.0.0.1:9091"
profile["outbounds"] = [ob for ob in profile["outbounds"] if ob["type"] != "urltest"]
profile["inbounds"][0].update(interface_name="labtun", route_address=["10.254.0.0/16"])
profile["endpoints"][0].pop("detour")
profile["endpoints"][0]["state_directory"] = "/up"
profile["route"]["rule_set"] = [
    {"type": "inline", "tag": rs["tag"], "rules": [{"domain": ["unused.invalid"]}]}
    for rs in profile["route"]["rule_set"]
]
Path("vm/base.json").write_text(json.dumps(profile))
