# Exit node

An **exit node** is a tailnet device that can send another device's internet
traffic out through its own connection. A website sees the public IP of the
exit node's network.

## What if a website only allows your home IP?

A is a laptop at a cafe. B is a machine at home. A can already reach a
printer through B's [subnet route](subnet-router.md). The website's public
address falls outside that route.

```text
Without an exit node
  A ==== tailnet ====> B ----> home printer
  A ---- cafe internet ------> website sees the cafe's public IP

With B selected as the exit node
  A ==== tailnet ====> B ----> home printer via its subnet route
  A ==== tailnet ====> B ----> website sees the home's public IP
```

The second path depends on B staying online and having a working internet
connection. It also uses B's bandwidth. Choose a machine you trust, and
keep using HTTPS for the connection from your app to the website.

## Who chooses the path?

- B sets `advertise_exit_node` to `true`. This offers the default routes
  (`0.0.0.0/0` and `::/0`) to the tailnet. A default route can match any
  destination in its address family.
- An administrator approves B as an exit node and allows A to use it.
- A sets `exit_node` to B's tailnet name or IP. Only clients that select
  B use it for internet access.

A can select B for internet access and accept a specific subnet route
from C. Traffic for C's network follows that more specific route. In a
proxy such as sing-box, the routing rules also have to send the app's
traffic to the [Tailscale endpoint](tailscale-endpoint.md).

## What happens to the cafe printer?

If A must also reach a printer on the cafe Wi-Fi, enable
`exit_node_allow_lan_access` and make sure the client's routing rules let
local traffic go directly. Otherwise the printer may become unreachable
while the exit node is selected.

```text
A --> cafe printer IP  --> direct over Wi-Fi, if local access is allowed
A --> website          --> tailnet --> B --> internet
```

Consider which local networks you trust. A proxy rule that sends every
private IP directly can also reach private networks beyond the current Wi-Fi.
If both printers have the same address, a LAN bypass alone cannot choose
between them. Use [4via6](4via6.md) to give one a distinct destination.

See [Tailscale exit nodes](https://tailscale.com/docs/features/exit-nodes)
and [Headscale route management](https://headscale.net/stable/ref/routes/).
