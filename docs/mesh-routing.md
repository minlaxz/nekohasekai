# Mesh routing with two devices

Start with the destination. A is upstairs, B is downstairs, and a printer
sits on each floor. A and B run sing-box. The printers only speak IPv4.

| What do you want to reach from A? | What changes? |
| --- | --- |
| [B itself](#1-join-the-mesh) | Join both devices to the Mesh. |
| [The printer on a different subnet](#2-reach-a-printer-behind-b) | B advertises a route and A accepts it. |
| [The internet through B](#3-use-b-for-internet-access) | B offers to be an exit node and A selects it. |
| [The printer when both floors use the same subnet](#4-keep-both-printers-reachable) | Replace B's IPv4 advertisement with a site-specific 4via6 route. |
| [The same printer from an IPv4-only app](#what-if-the-printer-app-only-takes-an-ipv4-address) | Give the remote printer an IPv4 host alias on A. |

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

The API uses `ts.*` parameters to configure the
[Tailscale endpoint](concepts/tailscale-endpoint.md) and client rules.
`ts.via` adds only routing and DNS rules. For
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
Headscale. Without a Mesh key, a profile with aliases fails with HTTP 400.
Other valid Mesh options have no effect without a key.

| Query parameter | Initial value | Who sets it and why? |
| --- | --- | --- |
| `ts.hostname` | Username | Each device can request a distinct name. |
| `ts.ephemeral` | `false` | Use `true` for a temporary device that can be removed after it goes offline. Keep B persistent. |
| `ts.advertise_routes` | `[]` | B offers one or more reachable networks or hosts. |
| `ts.accept_routes` | `false` | A uses eligible routes from peers. |
| `ts.via` | `[]` | A repeats this parameter to map private IPv4 aliases to remote hosts. |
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

The profile rejects alias traffic to TCP and UDP port 53 before DNS
interception. The existing Mesh range (`100.64.0.0/10`), other DNS handling
and explicit blocks keep their priority. For remaining traffic from the
TUN or mixed proxy, sing-box takes the first applicable path.

```text
IPv4 host alias?                          yes -> Mesh to encoded host or fail
    | no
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

Choose an unused private IPv4 address on A for each remote host. For
example, give the downstairs printer the alias `10.254.2.101`. Point the
app at that address. The original `192.168.0.101` keeps its usual routing.
As in the [Linux prototype](research/4via6-sing-box-headscale.md#8-ipv4-host-alias-prototype),
sing-box matches just the alias `/32` and uses a private lookup to reach
`fd7a:115c:a1e0:b1a:0:2:c0a8:65` through Mesh while preserving the port.
B keeps the same 4via6 advertisement. Never advertise the alias.

For a diagram of how `route.rules` calls `local-map` and what happens if
the route disappears, see [IPv4 host aliases in sing-box](concepts/ipv4-host-alias.md).

Mesh IPv6, route approval and access policy still apply. A can use an
IPv4-only TUN without WARP. The API cannot check route availability, peer
health or policy at fetch time. If sing-box captures a new connection to
an alias, it must reach the mapped host over Mesh or fail.

#### Save aliases for a user

Under **Mesh routing**, turn on **Accept routes** and clear **Use exit node**.
Add a row with **Site ID** `2`, **Real IPv4** `192.168.0.101` and **Alias IPv4**
`10.254.2.101`. Add, edit or remove rows as needed. **Save Mesh routing**
saves the entire list and the other routing settings together. Saving zero
rows clears the list. If a field shows an error, all saved values stay unchanged.
Hostname, ephemeral mode and exit node LAN access stay device-specific.

The collapsed user row shows Mesh key presence, enabled switches, the
selected exit node and counts for advertised routes and aliases. Expand
the row to see individual entries. Only saved settings appear here.
An override in a device URL never changes the summary.

You can save defaults before adding a Mesh key. Clearing the key leaves
the defaults saved but inactive. If aliases remain, the dashboard warns
that requests inheriting them fail with HTTP 400. Restore the key or clear
the aliases. Clearing a key does not revoke enrolled devices in Headscale.

Only [admin actions](adr/0009-admin-only-mesh-settings.md) save Mesh settings.
No profile query parameter is written to the database. Successful fetches
update **Last fetch**. Rejected requests leave it unchanged. CSV import
and export exclude the Mesh key and every Mesh routing default. The CSV header is
`name,password,admin,expires_at,disabled,warp_key,warp_ipv6`. Older files
containing Mesh columns fail with HTTP 400 and list the columns to
remove. Use a database backup to preserve Mesh settings.

#### Override aliases for one fetch

Check the Help page for saved defaults. To override them, repeat `ts.via`
once per host in the order `site ID,real IPv4,alias IPv4`. This example
reaches two sites that use the same IPv4 address.

```text
&ts.accept_routes=true&ts.via=2,192.168.0.101,10.254.2.101&ts.via=3,192.168.0.101,10.254.3.101
```

| Device URL | Aliases in this profile |
| --- | --- |
| Omit `ts.via` | Inherit all saved aliases, including on existing import links. |
| Supply one or more mappings | Use only those mappings in request order for this fetch. |
| Supply a single `ts.via=` | Clear the list for this fetch only. |
| Repeat an empty value or mix it with a mapping | Reject the whole request with HTTP 400. |

- Use a decimal site ID from 0 through 65535 and two bare IPv4 addresses
  from `10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`.
- Each alias must be unique, even if two entries are identical. Different
  aliases may point to the same destination. To reach another host on the
  same site, repeat the Site ID with the new real IPv4 and an unused alias.
  An alias cannot equal any mapping's real IPv4 address.
- Avoid the TUN subnet, WARP interface address, User IP list and the calling
  device's own advertised IPv4 networks. A known conflict or malformed
  mapping rejects the whole request. Check LAN addresses and routes from
  other peers yourself. The API cannot see them.
- A profile with aliases requires a Mesh key, route acceptance and no
  selected exit node. Saved acceptance counts unless you pass
  `ts.accept_routes=false`. Clear a saved exit node with `&ts.exit_node=`.
  A device can still advertise itself as an exit node.
- TCP and UDP port 53 and TCP ports 853 and 5222 are blocked for aliases.
  Other allowed TCP and UDP connections keep the port the app requested.
- The alias applies when sing-box receives the IPv4 address through TUN or
  the mixed proxy. A hostname handed to the proxy does not select an alias
  through DNS. If the app resolves the name first, sing-box sees the IP.
  Explicit blocks stay in force. Alias routing takes priority over accepted
  routes, LAN bypass, Tor, WARP, regional direct rules and proxy modes.

#### Verify alias routing

For a single-host check, append
`&ts.accept_routes=true&ts.via=2,192.168.0.101,10.254.2.101` on A.
Try the service on both IPv4 addresses, then withdraw the downstairs
route and check that only the alias fails. The [generated-profile smoke
check](https://github.com/minlaxz/nekohasekai/blob/19d951cb78263d6ae194f2ebabe59c671f49b112/docs/research/4via6-alias-lab/README.md#smoke-check-with-a-generated-profile)
reproduced this sequence in a disposable Linux VM.

For both sites, use the [two-site URL](#override-aliases-for-one-fetch).
The [three-service check](https://github.com/minlaxz/nekohasekai/blob/19d951cb78263d6ae194f2ebabe59c671f49b112/docs/research/4via6-alias-lab/README.md#three-services-in-one-generated-profile)
verifies that the original address returns `upstairs`, `10.254.2.101` returns
`site2` and `10.254.3.101` returns `site3`. It also checks that site 3 keeps
answering while site 2's route is withdrawn.

The isolated prototype demonstrated [the routing decision](adr/0008-mesh-host-aliases.md)
on Linux. Repeat the following checks on generated profiles with a patched
router in a dual-stack Mesh. Test TCP and UDP through both SOCKS5 and TUN.
Check the port and the UDP reply source. Use distinct responses for the local service and each
remote site sharing its IPv4 address. Verify the local response with local
routing intact and each remote response through its alias, including with
Full mode or WARP enabled. Check the router's direct LAN egress.

Repeat with a withdrawn or unapproved route, offline peer, denied port and
missing Mesh IPv6. Check outbound logs or captures as well as the app's
result. A timeout alone cannot prove traffic stayed inside Mesh. When
withdrawing site 2, check that site 3 still works. After restoring approval,
verify that only new requests reach site 2.

Test overrides against a saved profile. Fetch with
replacement aliases, clear them on a second request, then omit the option.
The last response and admin overview must still show the original defaults.
Check that rejected requests also leave saved settings unchanged.
