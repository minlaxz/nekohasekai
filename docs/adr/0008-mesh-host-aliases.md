# Route IPv4 host aliases only through Mesh

As specified in [#123](https://github.com/minlaxz/nekohasekai/issues/123) for [#122](https://github.com/minlaxz/nekohasekai/issues/122), an administrator can save IPv4 host aliases with a user's Mesh routing defaults so existing import links can receive them. Devices sharing a Managed user can have different LANs. Each device can therefore replace or clear the entire alias list in its `/c` URL to avoid local conflicts. The admin overview shows saved settings only.

Each alias selects one 4via6 destination. Forcing the original IPv4 address through a direct route would override the device's existing routing policy. Matching a proxy hostname just because one DNS answer equals an alias could redirect a request for an unrelated service.

When a profile requests aliases, the API must reject the whole request with HTTP 400 if the Mesh key is missing, route acceptance is off or an exit node is selected. A saved `true` counts and an explicit `ts.accept_routes=false` overrides it. Silently dropping an alias could send traffic to an unrelated host, and silently enabling acceptance could bring in routes from every eligible Mesh peer. A selected exit node could supply a default route when a site's route disappears. Advertising an exit node does not select one.

Removing a Mesh key leaves saved aliases in place. The administrator can clear the key independently of routing defaults. A profile request that still includes those aliases must fail instead of silently reverting to ordinary routing. Clearing the key does not revoke a device already enrolled in Headscale.

Once sing-box captures a connection to an alias, it must reach the intended Mesh destination or fail. Direct, Shadowsocks, WARP and exit nodes must never serve as fallbacks.

The [Linux prototype](../research/4via6-sing-box-headscale.md#8-ipv4-host-alias-prototype) verified TCP and UDP through both TUN and SOCKS5. A private lookup inside sing-box lets the IPv4 flow reach the userspace stack before dialing the IPv6 destination. A literal IPv6 override risks an in-place rewrite of an IPv4 packet.

The client resolves a private `.invalid` label through a dedicated, uncached IPv6-only hosts lookup. Ordinary DNS queries for these labels receive NXDOMAIN. The route requires the original IPv4 family, the mapped `/128` and a preferred Mesh route. Rejecting a missing route immediately prevents a pending connection from unexpectedly reaching the host when approval returns. [Verify generated profiles](../mesh-routing.md#verify-alias-routing) on the target network. Mobile support needs separate verification.
