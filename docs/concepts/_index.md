# Concepts

Teaching notes, one term per file, no repo specifics. Written for someone
who has never met the term. Read in order; each file assumes the ones above it.

Built over time. Add a line when a new file lands.

1. [inbound-tls](inbound-tls.md) — what TLS protects on a sing-box listener and what can leak without it.
2. [tun-inbound](tun-inbound.md) — how a TUN turns any app's traffic into a sing-box connection; stacks, loop avoidance, DNS, hop lists.
3. [magicdns](magicdns.md) — how tailnet devices get DNS names from a local resolver; ephemeral name collisions, what headscale changes.
4. [outbound-tls](outbound-tls.md) — the client half: how a sing-box outbound verifies the server and shapes its ClientHello; `insecure`, SNI, `utls`, `reality`.
5. [hysteria2](hysteria2.md) — a QUIC proxy dressed as an HTTP/3 site; every inbound field, Brutal vs BBR, obfs vs masquerade.
6. [fake-handshake-stall](fake-handshake-stall.md) — why a TUN IPv6 address with no IPv6 path makes sites hang instead of falling back to IPv4; Happy Eyeballs, DNS blocking limits.
7. [sing-box-route-matching](sing-box-route-matching.md) — how `route.rules` are walked: one pass, final vs non-final actions, what a rule sees before and after `sniff`/`resolve`, `route.final`.
8. [tailscale-endpoint](tailscale-endpoint.md) — how a device joins a tailnet, gets a name and keeps its identity across restarts.
9. [subnet-router](subnet-router.md) — how to reach a device behind a peer and why advertising, approving, accepting and allowing a route are separate decisions.
10. [exit-node](exit-node.md) — how a peer can carry internet traffic and what happens to local devices when you select it.
11. [4via6](4via6.md) — how to reach two devices with the same IPv4 address on different networks, decode a site ID, and choose an optional IPv4 alias.
12. [ipv4-host-alias](ipv4-host-alias.md) — how sing-box uses a private DNS lookup and five route rules to take an IPv4 connection to the right site.
13. [bridge-outbound](bridge-outbound.md) — how sing-box can forward IP packets and let an app and a printer handle one TCP connection end to end.
14. [sing-box-api](sing-box-api.md) — how to watch live connections and why closing a connection differs from removing a Shadowsocks user.

For a worked example using these Mesh concepts, follow the [Mesh routing walkthrough](../mesh-routing.md).
