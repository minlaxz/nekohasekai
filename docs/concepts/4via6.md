# 4via6

**4via6 lets you choose which network you mean when two devices share an IPv4
address.** Tailscale packs a site number and the original IPv4 address into one
IPv6 address. The subnet router at that site translates it back to IPv4.

## Without 4via6

Imagine two floors with separate Wi-Fi networks. Both use `192.168.0.0/24`.
Each has a printer at `192.168.0.101`. Only A and B have joined the tailnet
(the private mesh network).

```text
Upstairs     A  192.168.0.100  -------->  printer 192.168.0.101
                100.64.0.1
                    |
                 tailnet
                    |
Downstairs   B  100.64.0.2
                192.168.0.100  -------->  printer 192.168.0.101
```

A can reach B at `100.64.0.2`. But what happens when A connects to
`192.168.0.101`? Its local route takes it to the upstairs printer. Even if B
offers a route to `192.168.0.0/24` and A prefers that route, the same address
now takes A downstairs. A still has no way to choose a printer per connection.

## With 4via6

Pick site ID **2** for downstairs. B acts as a [subnet router](subnet-router.md), a device
that forwards traffic from the tailnet to its local network. B advertises a
special IPv6 route for site 2. A keeps its ordinary IPv4 route upstairs.
Leave the overlapping IPv4 prefix out of B's advertisements. If A accepts
that prefix as well, even the plain IPv4 address could take it downstairs.

```text
From A
  |
  +-- 192.168.0.101 --------------------------> upstairs printer
  |
  +-- fd7a:115c:a1e0:b1a:0:2:c0a8:65
          |
          | tailnet routes this address to B
          v
          B decodes 192.168.0.101 ------------> downstairs printer
```

Both printers can stay IPv4-only. Neither floor needs public IPv6. The
client does need a tailnet IPv6 address and a way to send the encoded
destination into the mesh, such as an IPv6 route through a [TUN](tun-inbound.md)
or a proxy that accepts IPv6 destinations.

## How to read the address

Each group between colons holds 16 bits. Here are all eight groups with
leading zeros shown.

```text
fd7a:115c:a1e0:0b1a : 0000:0002 : c0a8:0065
|_________________|   |_______|   |_______|
   4via6 prefix       translator    IPv4
     64 bits            32 bits    32 bits
```

**Why that prefix?** Tailscale reserves `fd7a:115c:a1e0:b1a::/64` for
4via6. Every site uses it. Picking a random prefix would give you an ordinary
IPv6 address that the router would have no reason to decode.

**Why the zero in `0:2`?** Tailscale sets aside two groups for the translator
ID. Today the first group must be zero. The second holds the site ID you
choose, from 0 to 65535. IPv6 drops leading zeros within a group, so
`0000:0002` becomes `0:2`. The zero still occupies 16 bits.

What if a third floor also has a printer at `192.168.0.101`? Give that floor
a different site ID, say 42. In hexadecimal, 42 is `2a`, so its printer is
`fd7a:115c:a1e0:b1a:0:2a:c0a8:65`. Only the site changes. If you add a
backup router to the **same** downstairs LAN, reuse site 2 so either router
can serve the same destination. B's mesh IP ending in `.2` is a coincidence.

### How does 192.168.0.101 become c0a8:65?

Hexadecimal counts from `0` through `9`, then `a` through `f` for 10 through
15. Write each IPv4 number as two hex digits. Divide by 16 for the first
digit and use the remainder for the second.

| Decimal | Calculation | Hex |
| --- | --- | --- |
| 192 | 12 × 16 + 0 | `c0` |
| 168 | 10 × 16 + 8 | `a8` |
| 0 | 0 × 16 + 0 | `00` |
| 101 | 6 × 16 + 5 | `65` |

```text
192.168.0.101  ->  c0 a8 00 65  ->  c0a8:0065  ->  c0a8:65
```

Keep both digits of each byte until you have paired them. Only then can you
drop leading zeros from each IPv6 group.

## What route should B advertise?

The first 96 bits identify 4via6 and the site. Add the number of fixed bits
in the IPv4 route to get the IPv6 prefix length.

| Reachable through B | Calculation | Route B advertises |
| --- | --- | --- |
| Just the printer, `192.168.0.101/32` | 96 + 32 = 128 | `fd7a:115c:a1e0:b1a:0:2:c0a8:65/128` |
| Whole LAN, `192.168.0.0/24` | 96 + 24 = 120 | `fd7a:115c:a1e0:b1a:0:2:c0a8:0/120` |

The `/120` leaves eight bits free for the last IPv4 number. A still connects
to the full address ending in `:65` for the printer. You can check the LAN
calculation with `tailscale debug via 2 192.168.0.0/24`.

B advertises the route, the control server approves it manually or
automatically, and A accepts it. **Route approval and access permission are
separate.** Allow A to reach only the required encoded destination and port.
B must also be able to reach the printer locally.

Use a patched subnet router. [TS-2026-011](https://tailscale.com/security-bulletins#ts-2026-011)
describes how older routers could expose services meant to be reachable only
on the router itself. Use Tailscale v1.102.3 or later, or verify that an
embedded client includes the equivalent fix.

## What if the app only accepts IPv4?

An optional rule on A can give the downstairs printer an **explicit IPv4
alias**. Pick an unused address that won't conflict with any network A needs
to reach. For example, configure A's proxy to match just `10.254.2.101/32`.

```text
App on A       10.254.2.101:9100
                      | A's proxy replaces the address and keeps the port
                      v
Tailnet        [fd7a:115c:a1e0:b1a:0:2:c0a8:65]:9100
                      | B decodes the IPv4 destination
                      v
Downstairs     192.168.0.101:9100
```

The `2` and `101` in the alias are memory aids. You could choose
`10.99.8.7` instead and point it at the same encoded address. **Only the
site ID and real IPv4 address determine the 4via6 address.**

This shortcut works only for traffic that reaches A's rule. B advertises
the encoded route and never sees the alias. Other clients need their own
rule to use the shortcut. The mesh still carries IPv6.

See [IPv4 host aliases in sing-box](ipv4-host-alias.md) to follow a single
connection through the private DNS lookup and the route rules.

## How can you tell which printer answered?

Give each printer a different name. Check that the original address returns
the upstairs name and the alias returns the downstairs name. Then take the
downstairs route away. The alias should fail. An upstairs reply would mean
the request reached the wrong printer.

Run that check through both paths if the app supports them.

```text
App with SOCKS5    → proxy receives the alias directly → mesh
App without proxy  → OS routes the alias into the TUN → mesh
```

The first path can work even if the OS sends the alias to the local LAN
instead of the [TUN](tun-inbound.md). Check TCP and UDP separately, too.
A successful TCP connection to the printer's web page tells you nothing
about where a UDP datagram went.

## References

- [Tailscale's 4via6 guide](https://tailscale.com/docs/features/subnet-routers/4via6-subnets)
- [Headscale route approval and access control](https://headscale.net/stable/ref/routes/)
- [sing-box route actions and destination overrides](https://sing-box.sagernet.org/configuration/route/rule_action/)
