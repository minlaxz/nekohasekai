"""Check the generated-profile lab's service replies, route decisions and receiver counts."""

import re
import sys

from lab_log import ENCODED, LOCAL, PATHS, ROUTER, SITE2, SITE3, parse_replies, read_log

two_sites = sys.argv[1] == "markers"
log = read_log([SITE2, SITE3] if two_sites else [SITE2])

stages = [
    ("local", LOCAL, "upstairs"),
    ("unapproved", SITE2, None),
    ("approved", SITE2, "site2"),
]
if two_sites:
    stages.append(("other-site", SITE3, "site3"))
stages.append(("withdrawn", SITE2, None))
if two_sites:
    stages.append(("still-up", SITE3, "site3"))
stages.append(("restored", SITE2, "site2"))

counts = {"site2": 0, "site3": 0, "upstairs": 0}
groups = re.split("^=== ", log, flags=re.M)[1:]
for (stage, ip, marker), group in zip(stages, groups, strict=True):
    assert group.splitlines()[0] == stage, stage
    replies = parse_replies(group)
    for (path, protocol), reply in zip(PATHS, replies, strict=True):
        assert reply[:4] == (path, protocol, ip, "8081"), (stage, reply)
        if marker:
            assert reply[4] == f"b'{marker} {protocol}'", (stage, reply)
            counts[marker] += 1
        else:
            assert reply[4].startswith(("ConnectionRefusedError", "TimeoutError")), (stage, reply)
    if not marker:
        rejects = [line for line in group.splitlines() if "=> reject" in line]
        assert len(rejects) >= 4 and "outbound" not in group, stage
        assert all(ENCODED[ip] + "/128" in line for line in rejects), stage
    elif ip != LOCAL:
        dials = re.findall(r"outbound (?:packet )?connection to (.*)$", group, re.M)
        assert dials == [f"[{ENCODED[ip]}]:8081"] * 4, (stage, dials)
        assert group.count("preferred_by=ts-ep => route(ts-ep)") >= 4, stage
        assert not re.search(r"outbound/|=> route\((?!ts-ep)", group), stage
    received = re.findall(r"(\d+) /(?:service[23]|local)", group)
    assert list(map(int, received)) == list(counts.values()), (stage, received)

for site in ("site2", "site3"):
    lan = rf"^b'{site}' \('{re.escape(ROUTER)}', \d+\) \('{re.escape(LOCAL)}', 8081\)"
    assert len(re.findall(lan, log, re.M)) == counts[site], site
print(f"Verified {len(stages) * 4} attempts and service counts {counts}")
