import select
import socket as s
import struct
import sys


def addr(ip, port):
    return b"\1" + s.inet_aton(ip) + struct.pack("!H", port)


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
                data = c.recv(128)
                if data:
                    c.sendall(floor + data)
                c.close()
            else:
                data, peer = sock.recvfrom(128)
                sock.sendto(floor + data, peer)
            print(floor, peer, sock.getsockname(), data, flush=True)


def probe(ip, port, proxy, udp):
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
        c.sendall(b" TCP")
        return c.recv(128)
    u = s.socket(type=s.SOCK_DGRAM)
    u.sendto(
        (b"\0\0\0" + addr(ip, port) if proxy else b"") + b" UDP",
        relay if proxy else dst,
    )
    data, peer = u.recvfrom(128)
    if proxy:
        assert data[:10] == b"\0\0\0" + addr(ip, port), data
        return data[10:]
    assert peer == dst, peer
    return data


if sys.argv[1] in ("upstairs", "site2", "site3"):
    service(sys.argv[1].encode())
else:
    s.setdefaulttimeout(2.5)
    for proxy in (True, False):
        for udp in (False, True):
            try:
                result = probe(sys.argv[1], int(sys.argv[2]), proxy, udp)
            except (OSError, AssertionError) as e:
                result = repr(e)
            print(
                "SOCKS" if proxy else "OS",
                "UDP" if udp else "TCP",
                *sys.argv[1:],
                result,
                flush=True,
            )
