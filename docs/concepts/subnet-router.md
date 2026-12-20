# Subnet router

A **subnet router** is a tailnet node that offers a path to other devices
on a network it can reach. Those devices can keep running ordinary IPv4
or IPv6, even if they have no Tailscale software.

## What if the printer can't join the tailnet?

A is on `192.168.0.0/24`. B and the printer are on `192.168.1.0/24`.
A can already reach B at its [tailnet address](tailscale-endpoint.md).

```text
Without a subnet route
  A  ===== tailnet =====> B (100.64.0.2)          works
  A  ---- 192.168.1.101 -> no path to B's LAN     fails

With B serving 192.168.1.0/24
  A  ===== tailnet =====> B (192.168.1.100) ----> printer (192.168.1.101)
  A  ---- other traffic -> usual routes
```

A connects to **192.168.1.101**. It keeps the printer's destination address
and uses B to get there. A needs no advertisement of its own for replies.

## How much of the network should B offer?

A route uses CIDR notation. The number after the slash counts the bits that
must match, starting from the left. An IPv4 address has 32 bits.

| B advertises | What matches | When to choose it |
| --- | --- | --- |
| `192.168.1.101/32` | Only the printer | A needs one device |
| `192.168.1.0/24` | All addresses starting with `192.168.1.` | A needs several devices |

A `/24` fixes the first three bytes. Writing `192.168.1.101/24` still
describes the whole network once the host bits are cleared. Use the
network address `192.168.1.0/24` when configuring a router directly.

## How does the route become usable?

1. **Advertise.** B lists the prefix in `advertise_routes`. This tells
   the control server that B offers a path to those addresses.
2. **Approve.** An administrator or an automatic approval rule lets B
   serve that route. A device cannot claim an arbitrary network just by
   listing it.
3. **Accept.** A enables `accept_routes` to use the available subnet routes.
   This switch can bring in routes from multiple routers. Check the full list.
4. **Allow.** The tailnet access policy must permit A to reach the destination
   and port. A route to a whole LAN can coexist with permission to use only
   the printer on TCP port 9100.

If A can reach B but printing fails, first try the printer from B. Then check
that B is serving the approved route, A is using it and policy permits the
printer service. A successful ping to B only tests the first hop.

## What if both floors use 192.168.0.0/24?

A route for `192.168.0.101/32` through B can take precedence over A's local
`/24`. That helps if only the downstairs printer matters. If both printers
have that address, A still has only one number to dial. [4via6](4via6.md)
gives the remote printer a separate address while keeping the local one.

For traffic to arbitrary internet destinations, see [exit nodes](exit-node.md).

## References

- [Tailscale subnet routers](https://tailscale.com/docs/features/subnet-routers)
- [Headscale route approval](https://headscale.net/stable/ref/routes/)
