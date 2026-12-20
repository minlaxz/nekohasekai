"""Check the generated-profile lab's service replies, route decisions and receiver counts."""

import re
import sys
from pathlib import Path

log = re.sub(r"\x1b\[[0-9;]*m", "", Path("console.log").read_text())
two_sites = sys.argv[1] == "markers"
local, site2, site3 = "192.168.0.101", "10.254.2.101", "10.254.3.101"
destinations = {site2: "fd7a:115c:a1e0:b1a:0:2:c0a8:65", site3: "fd7a:115c:a1e0:b1a:0:3:c0a8:65"}
assert f"{local} dev lo" in log
for ip in ([site2, site3] if two_sites else [site2]):
    assert re.search(rf"^{re.escape(ip)} .*dev labtun ", log, re.M), ip

stages = [
    ("local", local, "upstairs"),
    ("unapproved", site2, None),
    ("approved", site2, "site2"),
]
if two_sites:
    stages.append(("other-site", site3, "site3"))
stages.append(("withdrawn", site2, None))
if two_sites:
    stages.append(("still-up", site3, "site3"))
stages.append(("restored", site2, "site2"))

counts = {"site2": 0, "site3": 0, "upstairs": 0}
groups = re.split("^=== ", log, flags=re.M)[1:]
for (stage, ip, marker), group in zip(stages, groups, strict=True):
    assert group.splitlines()[0] == stage, stage
    replies = re.findall(r"^(SOCKS|OS) (TCP|UDP) (\S+) (\d+) (.*)$", group, re.M)
    paths = [(path, protocol) for path in ("SOCKS", "OS") for protocol in ("TCP", "UDP")]
    for (path, protocol), reply in zip(paths, replies, strict=True):
        assert reply[:4] == (path, protocol, ip, "8081"), (stage, reply)
        if marker:
            assert reply[4] == f"b'{marker} {protocol}'", (stage, reply)
            counts[marker] += 1
        else:
            assert reply[4].startswith(("ConnectionRefusedError", "TimeoutError")), (stage, reply)
    if not marker:
        rejects = [line for line in group.splitlines() if "=> reject" in line]
        assert len(rejects) >= 4 and "outbound" not in group, stage
        assert all(destinations[ip] + "/128" in line for line in rejects), stage
    elif ip != local:
        dials = re.findall(r"outbound (?:packet )?connection to (.*)$", group, re.M)
        assert dials == [f"[{destinations[ip]}]:8081"] * 4, (stage, dials)
        assert group.count("preferred_by=ts-ep => route(ts-ep)") >= 4, stage
        assert not re.search(r"outbound/|=> route\((?!ts-ep)", group), stage
    received = re.findall(r"(\d+) /(?:service[23]|local)", group)
    assert list(map(int, received)) == list(counts.values()), (stage, received)

for site in ("site2", "site3"):
    lan = rf"^b'{site}' \('192\.168\.0\.100', \d+\) \('192\.168\.0\.101', 8081\)"
    assert len(re.findall(lan, log, re.M)) == counts[site], site
print(f"Verified {len(stages) * 4} attempts and service counts {counts}")
