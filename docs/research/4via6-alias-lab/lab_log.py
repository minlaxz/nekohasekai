"""Shared addresses and console formats for the generated-profile lab."""

import re
from pathlib import Path

LOCAL = "192.168.0.101"
ROUTER = "192.168.0.100"
SITE2 = "10.254.2.101"
SITE3 = "10.254.3.101"
ENCODED = {SITE2: "fd7a:115c:a1e0:b1a:0:2:c0a8:65", SITE3: "fd7a:115c:a1e0:b1a:0:3:c0a8:65"}
PATHS = [(path, protocol) for path in ("SOCKS", "OS") for protocol in ("TCP", "UDP")]


def read_log(aliases):
    log = re.sub(r"\x1b\[[0-9;]*m", "", Path("console.log").read_text())
    assert f"{LOCAL} dev lo" in log
    for ip in aliases:
        assert re.search(rf"^{re.escape(ip)} .*dev labtun ", log, re.M), ip
    return log


def parse_replies(text):
    return re.findall(r"^(SOCKS|OS) (TCP|UDP) (\S+) (\d+) (.*)$", text, re.M)
