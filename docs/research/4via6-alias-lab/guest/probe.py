import select
import socket as s
import struct
import sys


def addr(ip, port):
    try:
        address = b"\1" + s.inet_aton(ip)
    except OSError:
        address = b"\3" + bytes([len(ip)]) + ip.encode()
    return address + struct.pack("!H", port)


def service(floor):
    listeners = []
    for p in [8081, 8082]:
        for proto in [s.SOCK_STREAM, s.SOCK_DGRAM]:
            sock = s.socket(type=proto)
            sock.setsockopt(s.SOL_SOCKET, s.SO_REUSEADDR, 1)
            sock.bind(("192.168.0.101", p))
            if proto == s.SOCK_STREAM:
                sock.listen()
            listeners.append(sock)
    while True:
        for sock in select.select(listeners, [], [])[0]:
            if sock.type == s.SOCK_STREAM:
                c, peer = sock.accept()
                if "matrix" in sys.argv:
                    print("accept", floor, peer, sock.getsockname(), flush=True)
                data = c.recv(128)
                if data:
                    c.sendall(floor + data)
                c.close()
            else:
                data, peer = sock.recvfrom(128)
                sock.sendto(floor + data, peer)
            print(floor, peer, sock.getsockname(), data, flush=True)


def probe(ip, port, proxy, udp, suffix=b""):
    relay = ("127.0.0.1", 2080)
    dst = (ip, port)
    ctrl = None
    if proxy:
        ctrl = s.create_connection(relay)
        ctrl.sendall(b"\5\1\0")
        assert ctrl.recv(2) == b"\5\0"
        ctrl.sendall(
            b"\5" + (b"\3\0" + addr("0.0.0.0", 0) if udp else b"\1\0" + addr(ip, port))
        )
        r = ctrl.recv(10, s.MSG_WAITALL)
        if r[:2] != b"\5\0":
            raise ConnectionRefusedError("SOCKS refused request")
        if r[3] == 4:
            ctrl.recv(12, s.MSG_WAITALL)
        relay = (s.inet_ntoa(r[4:8]), int.from_bytes(r[8:10], "big"))
    if not udp:
        c = ctrl or s.create_connection(dst)
        c.sendall(b" TCP" + suffix)
        return c.recv(128)
    u = s.socket(type=s.SOCK_DGRAM)
    u.sendto(
        (b"\0\0\0" + addr(ip, port) if proxy else b"") + b" UDP" + suffix,
        relay if proxy else dst,
    )
    data, peer = u.recvfrom(128)
    if proxy:
        assert data[:10] == b"\0\0\0" + addr(ip, port), data
        return data[10:]
    assert peer == dst, peer
    return data


def attempt(ip, port, proxy, udp, stage=None):
    path = "SOCKS" if proxy else "OS"
    protocol = "UDP" if udp else "TCP"
    suffix = b""
    if stage:
        name = f"{stage}-{path}-{protocol}"
        with open("/a.log", "a") as log:
            print("BEGIN", name, file=log)
        suffix = b" " + name.encode()
    try:
        result = probe(ip, port, proxy, udp, suffix)
    except (OSError, AssertionError) as e:
        result = repr(e)
    print(path, protocol, ip, port, result, flush=True)


def dns_query(name, qtype):
    # A standard recursive query to an unrelated address captured by labtun.
    question = b"".join(bytes([len(label)]) + label.encode() for label in name.split("."))
    question += struct.pack("!BHH", 0, 1 if qtype == "A" else 28, 1)
    query = struct.pack("!6H", 123, 0x0100, 1, 0, 0, 0) + question
    with s.socket(type=s.SOCK_DGRAM) as sock:
        sock.connect(("10.254.0.53", 53))
        sock.send(query)
        reply = sock.recv(4096)
    ident, flags, questions, answers, _, _ = struct.unpack("!6H", reply[:12])
    assert ident == 123 and flags & 0x8000 and questions == 1
    assert reply[12:len(query)] == question
    if flags & 15 == 3:
        assert answers == 0
        result = "NXDOMAIN"
    else:
        assert flags & 15 == 0 and answers == 1 and qtype == "A"
        result = s.inet_ntoa(reply[-4:])
    print("DNS", name, qtype, result, flush=True)


def controls():
    for port in (853, 5222):
        for proxy in (True, False):
            attempt("10.254.2.101", port, proxy, False, f"block{port}")
    attempt("collision.example.org", 8081, True, False, "collision")
    attempt("local.example.org", 8082, True, False, "unrelated")
    with open("/a.log", "a") as log:
        print("BEGIN lookups", file=log)
    for site in (2, 3):
        for qtype in ("A", "AAAA"):
            dns_query(f"site{site}-c0a80065.alias.invalid", qtype)
    for name in ("local.example.org", "collision.example.org"):
        dns_query(name, "A")


if sys.argv[1] in ("upstairs", "site2", "site3"):
    service(sys.argv[1].encode())
elif sys.argv[1] == "controls":
    s.setdefaulttimeout(2.5)
    controls()
else:
    s.setdefaulttimeout(2.5)
    stage = sys.argv[3] if len(sys.argv) > 3 else None
    for proxy in (True, False):
        for udp in (False, True):
            attempt(sys.argv[1], int(sys.argv[2]), proxy, udp, stage)
