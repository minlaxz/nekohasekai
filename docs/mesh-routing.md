# Mesh routing with two devices

Start with the destination. A is upstairs, B is downstairs, and a printer
sits on each floor. A and B run sing-box. The printers only speak IPv4.

| What do you want to reach from A? | What changes? |
| --- | --- |
| [B itself](#1-join-the-mesh) | Join both devices to the Mesh. |
| [The printer on a different subnet](#2-reach-a-printer-behind-b) | B advertises a route and A accepts it. |
| [The internet through B](#3-use-b-for-internet-access) | B offers to be an exit node and A selects it. |
| [The printer when both floors use the same subnet](#4-keep-both-printers-reachable) | Replace B's IPv4 advertisement with a site-specific 4via6 route. |

These are separate choices. You can skip the exit node entirely for either
printer setup.

## 1. Join the Mesh

Each user needs a [Mesh key](users.md#mesh-key). Give each device its own
sing-box state. Start with the raw profile URL for each device,
`/c?j=<username>&k=<psk>`. Keep the URL private. Append the part beginning
with `&` from the matching line, then refresh that device's profile.

```text
A  &ts.hostname=upstairs
B  &ts.hostname=downstairs
```

The API turns each `ts.*` query parameter into a setting on the
[Tailscale endpoint](concepts/tailscale-endpoint.md) in the downloaded
profile. It also adds routing rules when the device needs them. For
example, appending `&ts.accept_routes=true` on A produces these endpoint
fields, shown without credentials or unrelated settings.

```json
{
  "type": "tailscale",
  "tag": "ts-ep",
  "hostname": "upstairs",
  "accept_routes": true
}
```

The URL changes the profile for this fetch. It cannot approve a route in
Headscale. Without a Mesh key, valid Mesh options have no effect.

| Query parameter | Initial value | Who sets it and why? |
| --- | --- | --- |
| `ts.hostname` | Username | Each device can request a distinct name. |
| `ts.ephemeral` | `false` | Use `true` for a temporary device that can be removed after it goes offline. Keep B persistent. |
| `ts.advertise_routes` | `[]` | B offers one or more reachable networks or hosts. |
| `ts.accept_routes` | `false` | A uses eligible routes from peers. |
| `ts.advertise_exit_node` | `false` | B offers internet access. |
| `ts.exit_node` | Omitted | A selects an exit node by name or IP. |
| `ts.exit_node_allow_lan_access` | `false` | A keeps direct access to other private IPs while using an exit node. |

The examples assume no [saved routing defaults](users.md#mesh-routing).
Each example gives the complete suffix for that scenario. **Replace the
previous suffix** when switching scenarios. If A and B share a user, saved
defaults apply to both. Keep device-specific roles in their own URLs.
Use an explicit `false` for a saved switch, `&ts.advertise_routes=` for an
empty list or `&ts.exit_node=` to clear a saved exit node for one fetch.
See the [API reference](api.md#mesh-options) for validation and precedence.

Run `headscale nodes list` to find the actual Mesh addresses. Suppose A
gets `100.64.0.1` and B gets `100.64.0.2`. A can now try an allowed service
on B at `100.64.0.2`. The printer has its own IP, so reaching it takes a route.

## 2. Reach a printer behind B

First give the floors different networks. A uses `192.168.0.100/24` and B
uses `192.168.1.100/24`. Confirm that B can reach its printer locally.

```text
A  &ts.hostname=upstairs&ts.accept_routes=true
B  &ts.hostname=downstairs&ts.advertise_routes=192.168.1.0/24
```

```text
A connects to 192.168.1.101
    -> accepted route 192.168.1.0/24
    -> Mesh to B
    -> B connects to 192.168.1.101 on its LAN
```

Check `headscale nodes list-routes`. Approve B's advertised prefix if needed
and confirm B is serving it. Separately, allow A to reach the printer's IP
and service port in the access policy. See [Headscale route management](https://headscale.net/stable/ref/routes/).
Only B needs to advertise for this direction.

If you need only the printer, use `&ts.advertise_routes=192.168.1.101/32`.
The API normalizes `192.168.1.101/24` to `192.168.1.0/24`, which offers the
whole LAN. For multiple networks, repeat the parameter or separate prefixes
with commas. The [subnet router guide](concepts/subnet-router.md) explains
how the prefix length changes what A can reach.

## 3. Use B for internet access

For internet access alone, use these settings and approve B as an
[exit node](concepts/exit-node.md) in Headscale. Allow A to use it.

```text
A  &ts.hostname=upstairs&ts.exit_node=100.64.0.2&ts.exit_node_allow_lan_access=true
B  &ts.hostname=downstairs&ts.advertise_exit_node=true
```

The LAN option lets A reach its upstairs printer directly. It covers **all
remaining private IPs**, including private networks beyond the current Wi-Fi.
For SOCKS or HTTP proxy requests, use the literal private IP. A hostname
passed to the proxy stays on Mesh because it could also have public answers.

To combine this with step 2, add `&ts.accept_routes=true` on A and
`&ts.advertise_routes=192.168.1.0/24` on B. A private address on that
accepted subnet still goes through B. Selecting an exit node alone does
not enable subnet acceptance.

### Which route wins?

The profile keeps the existing Mesh range (`100.64.0.0/10`), DNS handling
and explicit blocks first. For remaining traffic from the TUN or mixed
proxy, sing-box takes the first applicable path.

```text
Mesh peer or accepted subnet?             yes -> Mesh to that peer or router
    | no
Exit selected, LAN access on, private IP? yes -> direct
    | no
Exit selected?                            yes -> Mesh to exit node
    | no
Usual Tor, WARP, Myanmar direct and Full or Partial rules
```

The sing-box route rule with `"preferred_by": "ts-ep"` looks for a specific
Mesh route when subnet acceptance or the LAN bypass is enabled. The
exit node's default route is a separate fallback. Restricting these rules
to device traffic keeps connections arriving from Mesh from looping back
into it. Advertising alone leaves B's own traffic on its usual routes.

## 4. Keep both printers reachable

Now both floors use `192.168.0.0/24`. Both printers are `192.168.0.101`.
To keep the ordinary IPv4 address upstairs, remove any competing Mesh
advertisement covering it. A accepts eligible routes from **all** peers.

Choose site ID 2 for downstairs. [4via6](concepts/4via6.md) combines that
ID with the real IPv4 destination. The choice of 2 is independent of B's
Mesh IP. Use a patched router on B. [TS-2026-011](https://tailscale.com/security-bulletins#ts-2026-011)
requires Tailscale v1.102.3 or later or an equivalent fix in the embedded
client. The sing-box 1.14.2 build tested in the lab lacked this protection.
Use a patched official Tailscale router on B or verify the fix in B's
specific build. The B line below applies to sing-box. On an official
router, advertise the same prefix using the
[Tailscale instructions](https://tailscale.com/docs/features/subnet-routers/4via6-subnets).

```text
A  &ts.hostname=upstairs&ts.accept_routes=true
B  &ts.hostname=downstairs&ts.advertise_routes=fd7a:115c:a1e0:b1a:0:2:c0a8:0/120
```

Approve the new IPv6 prefix on B and grant A access to the encoded printer
address and required port. To offer only the printer, advertise and approve
`fd7a:115c:a1e0:b1a:0:2:c0a8:65/128` instead. A uses the same destination
in both cases.

```text
From A, with local IPv4 routing intact
  192.168.0.101                     -> upstairs printer
  fd7a:115c:a1e0:b1a:0:2:c0a8:65   -> Mesh -> B -> downstairs 192.168.0.101
```

If A's Full mode or another rule sends the local printer through a proxy,
check the direct path upstairs separately. The encoded route only decides
where to send the downstairs connection.

Check that Headscale assigned Mesh IPv6 addresses. A can use the encoded
address through the local SOCKS proxy even without public IPv6. For a
printer with an HTTP page on port 80, compare these requests on A.

```sh
curl --noproxy '*' 'http://192.168.0.101/'
curl --noproxy '' --socks5 127.0.0.1:2080 'http://[fd7a:115c:a1e0:b1a:0:2:c0a8:65]/'
```

Check which printer responds. The first command bypasses application proxy
settings, but an active TUN can still capture it. If the second works and
a direct IPv6 request fails, check IPv6 capture on A. The Mesh options
leave the [WARP and DNS settings](users.md#warp-key) unchanged. The profile
only adds IPv6 to the TUN with WARP enabled and normally suppresses AAAA
answers outside WARP domains. A literal IPv6 address skips DNS.

### What if the printer app only takes an IPv4 address?

[Issue #122](https://github.com/minlaxz/nekohasekai/issues/122) proposes
an explicit alias on A for each remote host. For example, choose an unused
`10.254.2.101` on A. A local rule would match just that `/32`, replace the
destination with `fd7a:115c:a1e0:b1a:0:2:c0a8:65`, keep the port and send
the connection through Mesh. B would keep the same 4via6 advertisement.

The proposed alias is a convenience for the app. Mesh IPv6, route approval
and access policy still apply. **The API does not support `ts.via` yet.**
Adding it to a profile URL returns HTTP 400.
