# Bridge outbound

The sing-box `bridge` outbound forwards IP packets through a network
interface. It works at the network layer (L3) and supports TCP, UDP and
ICMP. The name can be confusing if you know Ethernet bridges. This one
routes IP packets. It does not join two LANs or carry Ethernet broadcasts.

## Who opens the TCP connection?

Imagine printing from a laptop while a [TUN](tun-inbound.md) captures its
traffic. Both paths below use the laptop's Wi-Fi.

```text
With direct
  app -- TCP connection 1 --> sing-box -- TCP connection 2 --> printer

With bridge
  app ---------------- one TCP connection ------------------> printer
                TUN -> sing-box -> Wi-Fi
```

With `direct`, sing-box opens a socket to the printer and copies data
between the two connections. With `bridge`, the laptop's TCP stack sends
the opening packet through sing-box to the printer. The printer answers
that handshake. This matters when you want the two ends to handle TCP
retries and congestion control themselves. A router can still translate
addresses along the way.

A [subnet router](subnet-router.md) can do the same thing for packets
arriving from a Tailscale or WireGuard peer. The peer still needs a route
and permission to reach the printer. The bridge handles the last hop.

## When can sing-box choose the bridge?

Before establishing a connection, sing-box checks its
[route rules](sing-box-route-matching.md). This early check is called
**pre-match**. The first TCP packet contains the destination IP and port.
The TLS handshake that might reveal a website's name comes later.

```text
  first TCP packet
      |
      +-- known printer IP and port? --> bridge can forward the packet
      |
      +-- need to sniff TLS? ---------> pre-match ends
                                        use a socket-based outbound
```

For example, add this entry to `outbounds` to use the default network
interface. Set `interface` if traffic must leave through a specific one.

```json
{ "type": "bridge", "tag": "bridge-out" }
```

Place this rule in `route.rules` before TCP sniffing and after any blocks
that must take priority. Here `tun-in` is the tag of the TUN inbound and
the printer accepts Internet Printing Protocol on TCP port 631.

```json
{
  "inbound": "tun-in",
  "network": "tcp",
  "ip_cidr": "192.168.1.101/32",
  "port": 631,
  "preferred_by": "bridge-out",
  "action": "route",
  "outbound": "bridge-out"
}
```

For a bridge, `preferred_by` matches only during pre-match and excludes
the machine's own addresses, including loopback. A different device on
the same LAN is eligible. Keep the destination filter because
`preferred_by` alone would also match public destinations.

Keep a fallback such as `direct` for ordinary connections. A SOCKS or HTTP
proxy hands sing-box a connection at the transport layer (L4). The bridge
rejects those connections. It also adds no encryption or remote exit.

## Where does it work?

The bridge requires sing-box 1.14.0 or later and elevated privileges.
It supports Linux, Windows, macOS, rooted Android and jailbroken iOS.
The macOS graphical client requires the standalone version with the
Helper Service.

See the sing-box guides to [Bridge](https://sing-box.sagernet.org/en/docs/configuration/outbound/bridge/)
and [Pre-match](https://sing-box.sagernet.org/en/docs/configuration/shared/pre-match/).
