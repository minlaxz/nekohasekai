"""Add Full mode and an offline WireGuard endpoint to test route precedence."""

import base64
import json
import os

with open("/base.json") as file:
    profile = json.load(file)
profile["experimental"] = {
    "clash_api": {"default_mode": "Full", "external_controller": "127.0.0.1:9091"}
}
profile["inbounds"][0]["address"].append("fdfe:dcba:9876::1/126")
profile["endpoints"].append(
    {
        "type": "wireguard",
        "tag": "warp-ep",
        "mtu": 1280,
        "address": ["172.16.0.2/32", "fd00:abcd::2/128"],
        "private_key": base64.b64encode(os.urandom(32)).decode(),
        "peers": [
            {
                "address": "127.0.0.1",
                "port": 2408,
                "public_key": "bmXOC+F1FxEMF9dyiK2H5/1SUtzH0JuVo51h2wPfgyo=",
                "allowed_ips": ["0.0.0.0/0", "::/0"],
            }
        ],
    }
)
profile["route"]["rules"][-1:-1] = [
    {"ip_version": 6, "outbound": "warp-ep"},
    {"clash_mode": "Full", "outbound": "fallback-canary"},
]
with open("/base.json", "w") as file:
    json.dump(profile, file, indent=2)
