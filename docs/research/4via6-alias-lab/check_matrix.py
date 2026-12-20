"""Verify serial application probes against the guest's decision and receiver logs."""

from collections import Counter
import re
import sys

from lab_log import ENCODED, LOCAL, PATHS, ROUTER, SITE2, SITE3, parse_replies, read_log

mode = sys.argv[1]
ipv4only = mode == "matrix-ipv4only"
log = read_log(ENCODED)
for address in ENCODED.values():
    assert any(row.count(address + "/128") == 3 for row in log.splitlines()), address

# Before each fresh socket the guest writes a delimiter into the append-only
# sing-box log. Keep duplicate dials and decisions between groups visible.
results, decisions = log.split("=== decisions\n")
decisions, receivers = decisions.split("=== receivers\n")
startup, *blocks = decisions.split("BEGIN ")
assert not re.search(r"outbound/|outbound (packet )?connection|=> route\(", startup), startup
# A TCP refusal can reach the caller before the endpoint logs its error.
# Group subsequent events by the first appearance of the connection ID.
by_connection = {}
attempts = {}
for block in blocks:
    name, _, lines = block.partition("\n")
    assert name not in attempts, name
    attempts[name] = []
    for line in lines.splitlines():
        match = re.search(r"(?:DEBUG|INFO|WARN|ERROR) \[(\d+) ", line)
        owner = by_connection.setdefault(match[1], name) if match else name
        attempts[owner].append(line)
traces = iter(attempts.items())
replies = iter(parse_replies(results))
expected = []
counts = Counter()


def trace(name):
    key, lines = next(traces)
    assert key == name, (key, name)
    return "\n".join(lines)


def check(stage, ip, port, path, protocol, outcome):
    name = f"{stage}-{path}-{protocol}"
    lines = trace(name)
    reply = next(replies)
    assert reply[:4] == (path, protocol, ip, str(port)), (name, reply)
    if outcome in ("Refused", "Timeout"):
        error = "ConnectionRefusedError" if outcome == "Refused" else "TimeoutError"
        assert reply[4].startswith(error + "("), (name, reply)
    else:
        payload = f" {protocol} {name}"
        assert reply[4] == f"b'{outcome}{payload}'", (name, reply)
        source = LOCAL if outcome == "upstairs" else ROUTER
        endpoints = f"b'{outcome}' ('{source}', *) ('{LOCAL}', {port})"
        if protocol == "TCP":
            expected.append("accept " + endpoints)
        expected.append(f"{endpoints} b'{payload}'")
    return lines


stages = [
    ("local", LOCAL, 8081, "upstairs"),
    ("unapproved", SITE2, 8081, "reject"),
    ("approved", SITE2, 8081, "site2"),
    ("other-site", SITE3, 8081, "site3"),
]
if not ipv4only:
    stages += [
        ("denied", SITE2, 8082, "Timeout"),
        ("dns", SITE2, 53, "reject"),
        ("withdrawn", SITE2, 8081, "reject"),
        ("still-up", SITE3, 8081, "site3"),
        ("restored", SITE2, 8081, "site2"),
        ("offline", SITE2, 8081, "Timeout"),
    ]


def matrix_attempt(stage, ip, port, target, path, protocol):
    missing = ipv4only and target in ("site2", "site3")
    outcome = target
    if target == "reject" or missing:
        outcome = "Refused" if protocol == "TCP" else "Timeout"
    lines = check(stage, ip, port, path, protocol, outcome)
    counts[outcome] += 1
    routes = set(re.findall(r"=> route\(([^)]+)\)", lines))
    if ip == LOCAL:
        if path == "SOCKS":
            assert routes == {"direct"} and "outbound/direct[direct]" in lines, lines
        else:
            assert not routes and "outbound" not in lines, lines
    elif target == "reject":
        reason = "port=53" if port == 53 else ENCODED[ip] + "/128"
        assert any(reason in line and "=> reject" in line for line in lines.splitlines()), lines
        assert not routes and "outbound" not in lines and "hijack-dns" not in lines, lines
    else:
        assert routes == {"ts-ep"} and "preferred_by=ts-ep => route(ts-ep)" in lines, lines
        assert not re.search(r"(?:endpoint|outbound)/(?!tailscale\[ts-ep\])", lines), lines
        kind = "packet connection" if protocol == "UDP" else "connection"
        dials = re.findall(r"INFO \[(\d+) [^]]+\] endpoint/tailscale\[ts-ep\]: outbound (.*)$", lines, re.M)
        assert len(dials) == 1, lines
        connection, dial = dials[0]
        assert dial == f"{kind} to [{ENCODED[ip]}]:{port}", lines
        error = rf"ERROR \[{connection} .*missing Tailscale IPv6 address"
        assert bool(re.search(error, lines)) == missing, (connection, lines)
    return outcome


def verify():
    for stage, ip, port, target in stages:
        outcomes = [
            matrix_attempt(stage, ip, port, target, path, protocol)
            for path, protocol in PATHS
        ]
        print(stage, *outcomes)
        if stage == "restored":
            controls()
    assert next(replies, None) is None and next(traces, None) is None
    # Ignore only the ephemeral port. Extra accepts (including empty TCP
    # connections), duplicates and late payloads must all fail the comparison.
    actual = receivers.split("Lab finished")[0].strip().splitlines()
    actual = [re.sub(r"', \d+\) \(", "', *) (", line, count=1) for line in actual]
    extra = Counter(actual) - Counter(expected)
    missing = Counter(expected) - Counter(actual)
    assert not extra and not missing, (extra, missing)
    print(f"Verified {counts.total()} matrix attempts {dict(counts)}")


def controls():
    for port in (853, 5222):
        for path, result in (("SOCKS", "Refused"), ("OS", "Timeout")):
            lines = check(f"block{port}", SITE2, port, path, "TCP", result)
            assert "=> reject(drop)" in lines and "outbound" not in lines, lines
            assert "=> route" not in lines, lines

    lines = check("collision", "collision.example.org", 8081, "SOCKS", "TCP", "Timeout")
    assert f"lookup succeed for collision.example.org: {SITE2}" in lines, lines
    assert "ts-ep" not in lines and "route-options" not in lines, lines
    if mode == "matrix-full":
        assert "clash_mode=Full => route(shadowsocks-uot)" in lines, lines
    else:
        assert "outbound/direct[direct]: outbound connection to collision.example.org:8081" in lines, lines

    lines = check("unrelated", "local.example.org", 8082, "SOCKS", "TCP", "upstairs")
    assert f"lookup succeed for local.example.org: {LOCAL}" in lines, lines
    assert "=> route(direct)" in lines, lines
    assert trace("lookups").count("=> hijack-dns") >= 6
    for site in (2, 3):
        for qtype in ("A", "AAAA"):
            assert f"DNS site{site}-c0a80065.alias.invalid {qtype} NXDOMAIN" in results
    assert f"DNS local.example.org A {LOCAL}" in results
    assert f"DNS collision.example.org A {SITE2}" in results
    print("Verified TCP blocks, proxy hostnames and six intercepted DNS queries")


verify()
