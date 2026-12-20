# Tailscale endpoint

A **Tailscale endpoint** lets sing-box join a private network called a
*tailnet*. Each device that joins is a *node*. A node gets a tailnet address
that its peers can use even when its Wi-Fi address changes.

## What if both laptops have the same address?

A is upstairs and B is downstairs. The floors have separate Wi-Fi networks.
Each Wi-Fi router happened to give its laptop the same local address.

```text
Without the tailnet
  A connects to 192.168.0.100  --->  A itself
                                     B is on a different LAN

With the tailnet
  A (100.64.0.1)  ===== encrypted connection =====>  B (100.64.0.2)
  192.168.0.100                                     192.168.0.100
```

A can now address B directly. B must still run a service reachable over the
tailnet, and the access policy must allow A to use it. A printer plugged into
B's network has yet to join the tailnet. Reaching it takes another step.

## Who does what?

- **The control server** (Tailscale or Headscale) registers nodes, assigns
  addresses and tells peers which routes and connections they can use.
- **The endpoint** stores the node's identity and carries traffic to peers.
  Peers try a direct encrypted connection and can use a relay when needed.
- **A sing-box route rule** decides which connections enter that endpoint.
  For example, a [TUN](tun-inbound.md) can capture a browser connection,
  then a rule can send it to the endpoint based on the destination IP.

A working login tells you that the control server recognizes the node.
A successful connection to a service also tests routing and permissions.

## What should survive a restart?

`hostname` requests a readable name. Give A and B distinct names such as
`upstairs` and `downstairs`. [MagicDNS](magicdns.md) can turn those names
into addresses. Each node keeps its own local state, including its keys.
Copying the same state to both devices would make them share an identity.

```text
Persistent node, state kept   --> restart --> resumes its existing identity
Ephemeral node, removed       --> rejoin  --> registers a new identity
```

Set `ephemeral` to `true` for a disposable machine the server can remove
after it goes offline. For a router other people rely on, keep the state
and leave `ephemeral` off. A new registration may need fresh route approval.

## Which destination do you want?

| A wants to reach | What to use |
| --- | --- |
| A service on B | B's tailnet IP or a working MagicDNS name |
| A device behind B | A [subnet router](subnet-router.md) on B |
| Internet sites using B's public IP | B as an [exit node](exit-node.md) |
| One of two printers sharing an IPv4 address | A site-specific [4via6](4via6.md) address |

See the [sing-box Tailscale endpoint fields](https://sing-box.sagernet.org/en/docs/configuration/endpoint/tailscale/)
and [Tailscale's explanation of peer connections](https://tailscale.com/how-it-works).
