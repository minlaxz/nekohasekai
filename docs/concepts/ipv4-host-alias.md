# IPv4 host aliases in sing-box

An **IPv4 host alias** is an unused private address you choose on your
device to reach a particular host on a remote network.

Imagine you're on your phone (Node B) and want the login page of a router
at site 1. Node A is the [subnet router](subnet-router.md) at that site.
The login page lives on a separate device at `192.168.0.1`.

```text
Without an alias
  192.168.0.1  ---> usual route, which might lead to your local router

With an alias on the phone
  192.168.0.1  ---> same usual route
  10.10.20.1   ---> sing-box ---> Mesh ---> Node A ---> 192.168.0.1
                                                       at site 1
```

Only the phone needs to know the alias. **Node A advertises the
[4via6](4via6.md) route** for site 1, such as
`fd7a:115c:a1e0:b1a:0:1:c0a8:0/120` for the whole LAN. If A advertises
only `192.168.0.0/24`, the original address can work while the alias fails.
The phone needs a Mesh IPv6 address and must accept the approved 4via6
route. Neither LAN needs public IPv6.

## Follow one login through five route rules

Open `http://10.10.20.1/`. The browser connects to TCP port 80. These are
the five alias rules in the order sing-box checks them, with unrelated
rules left out. They cover IPv4 TCP and UDP connections from the
[TUN](tun-inbound.md) (`tun-in`) or the mixed proxy (`mixed-in`).

```text
Node B receives 10.10.20.1:80
  |
  1  Is the destination port 53? ---- yes ---> reject, stop
  |  no
  v
  2  route-options matches 10.10.20.1/32
  |  override_address = site1-c0a80001.alias.invalid
  v
  3  resolve ---------------------------> local-map in dns.servers
  |  <---------------------------------- fd7a:115c:a1e0:b1a:0:1:c0a8:1
  v
  4  Does ts-ep have a route to that IPv6 address?
  |                                    |
  |  no                                | yes
  v                                    v
  5  reject, stop                      outbound = ts-ep, stop checking rules
                                       |
                                       v
                                     Node A decodes the destination
                                       |
                                       v
                                     192.168.0.1:80
```

**Rule 1** rejects traffic to `10.10.20.1:53` before the general
`hijack-dns` rule can send it to sing-box's own resolver. The internal
lookup in rule 3 never opens a connection to that port.

**Why does DNS get involved when you typed an IP address?** Rule 2 gives
the alias a private name. Rule 3 looks up that name so sing-box can open
an IPv6 connection over the Mesh while the browser keeps its IPv4
connection. Both rules preserve port 80 and let the next rule run. These
are [non-final actions](sing-box-route-matching.md).

**Rules 4 and 5** both match the exact resolved address (`/128`). Rule 4
also checks `preferred_by: ts-ep`. If the phone has a matching peer route,
`outbound: ts-ep` selects Tailscale. Otherwise rule 5 rejects the connection
before it can fall through to a direct connection or another proxy.

If Node A loses access to the login page **after** rule 4 selects Tailscale,
the request can still fail. Rule 5 never runs in that case. A route tells
you where to send traffic. Access policy and the service itself still
determine whether you get a reply.

## How can a name return NXDOMAIN and still work?

Look for the same tag in two places. The `hosts` entry in `dns.servers`
stores the answer. The `resolve` action in `route.rules` explicitly picks
that server. Here are the relevant fields from each.

```json
{
  "type": "hosts",
  "tag": "local-map",
  "predefined": {
    "site1-c0a80001.alias.invalid": ["fd7a:115c:a1e0:b1a:0:1:c0a8:1"]
  }
}
```

```json
{
  "inbound": ["tun-in", "mixed-in"],
  "ip_version": 4,
  "network": ["tcp", "udp"],
  "action": "resolve",
  "server": "local-map",
  "strategy": "ipv6_only",
  "disable_cache": true
}
```

`ip_version: 4` describes the **original connection** from the phone.
`ipv6_only` asks for an **IPv6 answer**. By naming `local-map` directly,
this lookup skips ordinary DNS rule selection. `disable_cache` also skips
the DNS cache for this lookup.

```text
                 site1-c0a80001.alias.invalid
                       /               \
             An app asks              Rule 3 asks
                   |                        |
               dns.rules                local-map
                   |                        |
           suffix alias.invalid         hosts entry
                   |                        |
                NXDOMAIN              4via6 address
```

For ordinary queries, sing-box checks these example DNS rules in order.

```text
Name ends in alias.invalid?  yes ---> NXDOMAIN, keep the name private
  | no
IPv6 query (AAAA)?           yes ---> NOERROR with an empty answer
  | no
Preferred by dns-mesh?       yes ---> send the query to dns-mesh
  | no
  v
Use the default DNS server (dns-remote)
```

`NXDOMAIN` says the name doesn't exist. An empty `NOERROR` answer to an
AAAA query leaves the app free to ask for an IPv4 address (an A record).
Suppressing AAAA answers is a choice in this example. The alias works
independently of that choice.

The two `preferred_by` checks ask different questions.

| Where | What does sing-box check? | What happens on a match? |
| --- | --- | --- |
| `dns.rules` | Does `dns-mesh` handle this **name**, such as a [MagicDNS](magicdns.md) hostname? | Send the DNS query to `dns-mesh`. |
| `route.rules` | Does `ts-ep` have a peer route covering this **IP address**? | Send the connection through `ts-ep`. |

## Why doesn't every website use local-map?

Rule 3 looks broad because it has no `ip_cidr` filter. But `resolve` only
looks up a name. Compare two connections arriving through the phone's TUN.

```text
Browser opens example.com            Browser opens 10.10.20.1
  | ordinary DNS lookup                | already an IP
  v                                    v
TUN receives a website IP            TUN receives 10.10.20.1
  | rule 2 leaves it alone             | rule 2 supplies the private name
  v                                    v
Rule 3 sees an IP and skips lookup   Rule 3 asks local-map for IPv6
  |                                    |
  v                                    v
Usual routing rules                  Mesh route or reject
```

The order matters. Put `resolve` before `override_address` and it sees only
the original IPv4 address. The later rules would never get the 4via6
address they need to match.
