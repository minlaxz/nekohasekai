# 4via6 with sing-box and Headscale on two identical LANs

Research note, 2026-12-19. Source review and isolated network tests for [nekohasekai `dev` at `b2aa9a0`](https://github.com/minlaxz/nekohasekai/tree/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee). On 2026-12-20 we added a [separate Linux lab with all 96 IPv4 alias attempts](https://github.com/minlaxz/nekohasekai/blob/19d951cb78263d6ae194f2ebabe59c671f49b112/docs/research/4via6-alias-lab/README.md).

- **sing-box v1.14.2** pins **SagerNet/tailscale v1.102.1-sing-box-1.14-mod.5** and **sing-tun `ddaa4ca25e3b`** ([go.mod](https://github.com/SagerNet/sing-box/blob/v1.14.2/go.mod#L58-L62)). The fork supplies the endpoint's embedded Tailscale client. The repo's [Dockerfile](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/scaffolds/Dockerfile#L1) follows `latest` and does not identify either device's binary.
- **Headscale v0.29.3** is the [repo reference](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/docs/concepts/magicdns.md?plain=1#L151-L152). The Mesh is [deployed separately](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/CONTEXT.md?plain=1#L58-L59). Its running version, policy, IP allocation and installed clients are **unverified**.
- Official Tailscale docs fetched 2026-12-19. §5 compares the stable releases available that day. Section 6 records the lab results. Section 7 describes how to verify the physical LANs.

## Short answer

**Keep `192.168.0.101` for upstairs. Use `[fd7a:115c:a1e0:b1a:0:2:c0a8:65]` in URLs for downstairs.** Give B site ID 2 and advertise only its encoded IPv6 route. A accepts that route. Neither LAN needs renumbering, public IPv6 or an exit node. Only B needs to advertise for this direction.

**TCP and UDP worked through the SOCKS5 proxy on A** with dual-stack Mesh addresses. The generated profile can do this without WARP. The IPv4-only Mesh test failed even with a serving route. The automatic `-via-2` hostname also failed. Dialing the IPv6 literal from an ordinary app requires IPv6 capture on A. The [IPv4 alias prototype](#8-ipv4-host-alias-prototype) worked with IPv4 capture and a Mesh IPv6 address.

**Production recommendation.** Keep sing-box on A. Use a current official Tailscale subnet router on B with the [TS-2026-011 fix](https://tailscale.com/security-bulletins#ts-2026-011), or verify the equivalent protection in B's exact build first. The sing-box 1.14.2 router tested here lacked the expected destination protection. For access to just one service, advertise the mapped host `fd7a:115c:a1e0:b1a:0:2:c0a8:65/128` and grant only the required port. The wider `/120` below explains the whole-subnet option.

## 1. Which address selects which floor?

```text
A upstairs    Mesh 100.64.0.1    LAN 192.168.0.100/24
  ├─ 192.168.0.101 ───────────────────────────────> upstairs .101
  └─ fd7a:115c:a1e0:b1a:0:2:c0a8:65
          │  Mesh IPv6, site 2
          ▼
B downstairs  Mesh 100.64.0.2    LAN 192.168.0.100/24
  └─ new IPv4 connection to 192.168.0.101 ───────> downstairs .101
```

The floors are physically separate. An ordinary route to `192.168.0.0/24` cannot select between the two copies. Advertising the same prefix twice gives redundant routers for one destination. The [Tailscale 4via6 guide](https://tailscale.com/docs/features/subnet-routers/4via6-subnets) assigns a distinct site ID per overlapping network. Reuse an ID for redundant routers to the **same** LAN only. The site ID is an operator choice, independent of the node ID and the last octet of B's Mesh IP. The guide dates router support to Tailscale v1.24 and limits advertisements before v1.58 to IDs 0–255. See §5 for the security minimum.

| Component | Example |
| --- | --- |
| Fixed 64 bits | `fd7a:115c:a1e0:b1a::/64` |
| 32-bit translator field | `0:2` for site 2. Valid IDs are 0–65535. |
| IPv4 subnet | `192.168.0.0/24` → `c0a8:0`, prefix length 64 + 32 + 24 = 120 |
| Route B advertises | `fd7a:115c:a1e0:b1a:0:2:c0a8:0/120` |
| IPv4 host | `192.168.0.101` → bytes `c0 a8 00 65` → `c0a8:65` |

Reproduce the calculation with the official CLI's `tailscale debug via 2 192.168.0.0/24`. The fork's [MapVia and UnmapVia](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/tsaddr/tsaddr.go#L298-L322) pack and read the low 32 bits. Its [CLI validation](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/netutil/routes.go#L16-L61) checks the site ID and minimum /96. The repo's [CIDR parser](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/api/app/utils.py#L110-L126) masks host bits and rejects default routes but does no site validation. Supply the encoded network explicitly.

## 2. Configure the two profiles and Headscale

The following is the sing-box lab setup. For the recommended production alternative, use the [official subnet-router setup](https://tailscale.com/docs/features/subnet-routers/4via6-subnets) on B with the same encoded route and the existing Headscale control server. The `ts.*` parameters apply only to the generated sing-box profiles.

Append these query strings to the respective existing raw `/c?j=…&k=…` URLs. Keep the full URLs private. Both devices need a Mesh key and the correct control URL. Use distinct node state on A and B.

```text
A  &ts.hostname=upstairs&ts.accept_routes=true
B  &ts.hostname=downstairs&ts.advertise_routes=fd7a:115c:a1e0:b1a:0:2:c0a8:0/120
```

To advertise only the downstairs .101, replace `fd7a:115c:a1e0:b1a:0:2:c0a8:0/120` with `fd7a:115c:a1e0:b1a:0:2:c0a8:65/128` in B's advertisement, the approval command and any auto-approval rule. A uses the same destination IP in either case.

At this revision [`api/app/main.py`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/api/app/main.py#L204-L210) sets [per-profile options](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/api/app/main.py#L233-L248). [`apply_mesh` in `api/app/utils.py`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/api/app/utils.py#L167-L196) removes Mesh for users without a key. The [defaults in `scaffolds/client/endpoints.json`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/scaffolds/client/endpoints.json#L3-L18) are `accept_routes: false`, `advertise_routes: []` and `system_interface: false`. Check that B's generated `ts-ep.advertise_routes` contains the /120 and no overlapping native IPv4 route. Check all other routers too. A accepts **all** eligible advertised subnets. A competing IPv4 route covering .101 could take its local traffic.

**Check node addresses.** Run `headscale nodes list` and record both nodes' actual Mesh IPv6 addresses. The two `100.64.0.x` addresses alone tell us nothing about IPv6. A's userspace dial binds its own Mesh IPv6 or returns `missing Tailscale IPv6 address` ([TCP and UDP](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/endpoint.go#L771-L811), [packet listener](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/endpoint.go#L823-L848)). Use a dual-stack Mesh for this test. B's LAN service can stay IPv4-only. Headscale's [example](https://github.com/juanfont/headscale/blob/v0.29.3/config-example.yaml#L60-L78) uses `prefixes.v6: fd7a:115c:a1e0::/48`. Leave the 4via6 range for routes. For existing nodes review [`headscale nodes backfillips`](https://github.com/juanfont/headscale/blob/v0.29.3/cmd/headscale/cli/nodes.go#L271-L288) carefully, as it can add or remove addresses across the deployment.

**Approve B's route.** sing-box [sets RouteAll and AdvertiseRoutes](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/endpoint.go#L587-L614). The fork [reports Hostinfo.RoutableIPs](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/ipn/ipnlocal/local.go#L6608-L6614). Headscale [intersects announced and approved prefixes](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/types/node.go#L594-L628). On an isolated B with no other required approvals, use the [Headscale CLI](https://github.com/juanfont/headscale/blob/v0.29.3/docs/ref/routes.md?plain=1#L38-L65) with B's actual numeric ID.

```sh
headscale nodes list-routes
headscale nodes approve-routes --identifier "$B_ID" --routes fd7a:115c:a1e0:b1a:0:2:c0a8:0/120
headscale nodes list-routes
```

Look for the /120 under Available, Approved and Serving (Primary) while B is online. The command [replaces the approved list](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/state/state.go#L999-L1025). Include any other routes B must keep. Skip manual approval if it is already approved.

**Treat auto-approval and access as separate decisions.** For example, with authorized tags already assigned exclusively to the respective nodes, these are fragments to merge into a reviewed policy. The first entry is optional. The grant allows the downstairs HTTP test only, assuming no broader existing permission.

```json
{
  "autoApprovers": {
    "routes": {
      "fd7a:115c:a1e0:b1a:0:2:c0a8:0/120": ["tag:downstairs"]
    }
  },
  "grants": [
    {
      "src": ["tag:upstairs"],
      "dst": ["fd7a:115c:a1e0:b1a:0:2:c0a8:65/128"],
      "ip": ["tcp:8080"]
    }
  ]
}
```

- A hostname does not confer a tag. Check [tag ownership and grant syntax](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/v2/test_test.go#L373-L385) and which devices actually carry each tag. [Auto-approvers](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/v2/types.go#L1244-L1255) can be users, groups or tags. Headscale checks [exact and covering prefixes](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/v2/policy.go#L1084-L1109). An IPv4 auto-approver for `192.168.0.0/24` cannot match this IPv6 route. Audit broader IPv6 entries including `::/0`. [Existing approvals persist](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/policy.go#L53-L84) after an auto-approver is removed. Review them explicitly.
- The grant targets the **encoded IPv6 host**. Allowing access to B's node IP or the raw IPv4 host alone misses that destination. [Tags](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/v2/types.go#L584-L599) include [both assigned addresses](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/types/node.go#L354-L366). A [literal source prefix](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/v2/types.go#L727-L742) such as `100.64.0.1/32` does not include A's IPv6 source. Headscale's [global filter allows all traffic when both ACLs and grants are absent](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/v2/policy.go#L248-L253). Auto-approval alone provides no isolation.
- Headscale [selects routes per viewer](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/state/state.go#L1236-L1267) using [policy overlap](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/types/node.go#L434-L445). A grant for .101 can make the /120 visible while the packet filter still limits the service. Check **B's `AllowedIPs` in A's network map** for the /120. Headscale [combines addresses with selected routes](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/types/node.go#L1271-L1284) and [emits them separately from Addresses](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/types/node.go#L1326-L1331). Its [4via6 regression test](https://github.com/juanfont/headscale/blob/v0.29.3/hscontrol/policy/v2/issue_3267_test.go#L39-L114) exercises policy compilation and route inclusion for a `via` grant. That optional steering feature is separate from address translation. The test sends no packets.

## 3. Follow the connection through sing-box

**A chooses the outbound.** The fork [builds peer routes from AllowedIPs](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/routemanager/routemanager.go#L397-L431). Its [eligibility check](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/routemanager/routemanager.go#L822-L839) requires `RouteAll` for this /120. [PeerForIP](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/ipn/ipnlocal/resolve.go#L155-L195) tries an exact node address and then longest-prefix match. [sing-box's preferred_by](https://github.com/SagerNet/sing-box/blob/v1.14.2/route/rule/rule_item_preferred_by.go#L44-L74) calls [PreferredAddress](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/endpoint.go#L963-L969), which needs a started endpoint, a non-self peer and a route longer than /0. An explicit sing-box route to `ts-ep` cannot create the missing peer route. WARP's [`allowed_ips`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/scaffolds/client/endpoints.json#L26-L36) belong to a separate WireGuard endpoint.

[`apply_mesh_routes`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/api/app/utils.py#L129-L164) inserts the following rule when A accepts subnets.

```json
{"inbound":["tun-in","mixed-in"],"preferred_by":"ts-ep","outbound":"ts-ep"}
```

The [/10, DNS hijack and blocks in `scaffolds/client/route.json`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/scaffolds/client/route.json#L188-L228) stay ahead of it, with a resolve action for mixed traffic after DNS interception. The /10 covers neither LAN nor the encoded IPv6. Port 53 is intercepted and TCP 5222 and 853 are blocked. The Mesh match precedes the optional LAN bypass, exit node, Tor, general IPv6 → WARP and mode rules. [Routing stops on a terminal match](https://github.com/SagerNet/sing-box/blob/v1.14.2/route/route.go#L682-L695). If B's route is missing, later rules may send the literal to WARP or another outbound. Do not assume failure is confined to the Mesh.

**A must receive the packet first.** The [inbounds in `scaffolds/client/inbounds.json`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/scaffolds/client/inbounds.json#L3-L19) are an OS TUN and a mixed proxy on `127.0.0.1:2080`. Without **both** a WARP key and `r6`, [profile generation](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/api/app/utils.py#L432-L444) [strips the TUN's IPv6 address](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/api/app/utils.py#L223-L228). [sing-tun builds IPv6 auto-routes only with a v6 address](https://github.com/SagerNet/sing-tun/blob/ddaa4ca25e3b/tun_rules.go#L161-L196). A literal skips DNS but still needs OS capture for ordinary apps. The mixed proxy can accept an IPv6 destination over IPv4 loopback without that capture. 4via6 itself works independently of WARP. For a custom transparent profile retain a TUN IPv6 address and ensure the OS sends the /120 into it. The [TUN packet path](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/port.go#L21-L30) also [needs an IPv6 endpoint address](https://github.com/SagerNet/sing-tun/blob/ddaa4ca25e3b/flow_dispatch.go#L378-L392).

**B translates and chooses its own outbound.** With `system_interface: false`, [tsnet processes subnets in userspace](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/tsnet/tsnet.go#L891-L910). For a non-local 4via6 destination [netstack checks ShouldHandleViaIP](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/wgengine/netstack/netstack.go#L1277-L1285) against [B's advertised 4via6 prefixes](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/ipn/ipnlocal/local.go#L4576-L4579). The fork passes the destination to [TCP](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/wgengine/netstack/netstack.go#L1646-L1659) and [UDP](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/wgengine/netstack/netstack.go#L1961-L1974) handlers. sing-box [installs those handlers](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/endpoint.go#L410-L477) and [calls UnmapVia for both](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/endpoint.go#L889-L938), preserving the original destination for UDP replies. B's router sees inbound `ts-ep` and destination `192.168.0.101:8080`.

The device-only Mesh rule skips that inbound. Verify [the remaining rules and final direct](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/scaffolds/client/route.json#L229-L294) on **both** floors. Full mode where enabled, or a matching proxy rule, can divert a captured local request on A or the translated request on B. In a custom config, a narrow direct rule for B's `ts-ep` → `192.168.0.101/32` before those proxy rules can pin LAN egress. The profile options alone do not add it.

With [direct egress](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/direct/outbound.go#L149-L179), expect the downstairs host to see B's LAN source, normally `192.168.0.100`. B must be able to open that service from sing-box's network namespace. This is [userspace forwarding](https://tailscale.com/docs/reference/kernel-vs-userspace-routers). The OS TUN on A and a system Tailscale interface on B are independent. The kernel forwarding instructions for a [conventional subnet router](https://tailscale.com/docs/features/subnet-routers) do not implement this proxy path. Test TCP and UDP separately. [Ping has special handling](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/wgengine/netstack/netstack.go#L1445-L1478). Do not infer support for arbitrary IP protocols, broadcast discovery or connections initiated back from the LAN.

## 4. Why start with the literal?

The official guide gives `192-168-0-101-via-2` with MagicDNS enabled. The fork's [full resolver](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/dns/resolver/tsdns.go#L741-L755) [synthesizes an AAAA answer](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/dns/resolver/tsdns.go#L847-L896) and an empty A answer. It accepts the bare label and certain `ts.net` or `tailscale.net` suffixes. Appending a custom Headscale base domain can prevent a match. Synthesis alone says nothing about route availability.

There are two independent obstacles here.

1. The [rules in `scaffolds/client/dns.json`](https://github.com/minlaxz/nekohasekai/blob/b2aa9a0f5eebac24c067a1946d7ac0b51e827fee/scaffolds/client/dns.json#L26-L49) normally answer AAAA with empty `NOERROR` before `preferred_by: dns-mesh`. The earlier WARP domain exception uses remote DNS.
2. sing-box's [Tailscale DNS transport](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/dns_transport.go#L327-L355) expands search domains and [checks hosts and resolvers](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/dns_transport.go#L369-L440). The fork's [live host lookup](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/ipn/ipnlocal/node_backend.go#L1198-L1223) uses node names. This path does not call `resolveViaDomain`. Moving the Mesh DNS rule up alone does not implement synthesis.

Use the literal first. For a friendly name, test an explicit AAAA mapping with a matching exception ahead of the block. Keep it separate from the upstairs IPv4 name.

## 5. Stable releases and deployment cautions

- [sing-box v1.14.10](https://github.com/SagerNet/sing-box/blob/v1.14.10/go.mod#L59) still pins a fork based on v1.102.1 at [`c303525bc0f0`](https://github.com/SagerNet/tailscale/blob/c303525bc0f0/net/routemanager/routemanager.go#L397-L431). It retains [route preferences](https://github.com/SagerNet/sing-box/blob/v1.14.10/protocol/tailscale/endpoint.go#L658-L668), [unmapping and peer selection](https://github.com/SagerNet/sing-box/blob/v1.14.10/protocol/tailscale/endpoint.go#L932-L1006) and [its own DNS lookup](https://github.com/SagerNet/sing-box/blob/v1.14.10/protocol/tailscale/dns_transport.go#L460-L521).
- [TS-2026-011](https://tailscale.com/security-bulletins#ts-2026-011) and the official 4via6 guide require attention to host-scoped IPv4 destinations. Tailscale recommends **v1.102.3 or later** for routers. Upstream [v1.106.7 checks destinations](https://github.com/tailscale/tailscale/blob/v1.106.7/wgengine/netstack/netstack.go#L1652-L1675). The [upstream guard](https://github.com/tailscale/tailscale/blob/v1.102.3/wgengine/netstack/netstack.go#L1444-L1453) was absent from the [pinned fork](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/wgengine/netstack/netstack.go#L1543-L1555) and the [stable sing-box dependency](https://github.com/SagerNet/tailscale/blob/c303525bc0f0/wgengine/netstack/netstack.go#L1544-L1556). The 1.14.2 lab build allowed a host-scoped destination in an isolated test. I did not test 1.14.10 at runtime or establish whether it has an equivalent safeguard elsewhere. Use a current patched official router or verify the exact build before deployment. Keep advertisements and grants narrow.
- [Headscale v0.29.8](https://github.com/juanfont/headscale/blob/v0.29.8/hscontrol/state/state.go#L1481-L1485) filters single-address node routes but [explicitly exempts 4via6](https://github.com/juanfont/headscale/blob/v0.29.8/hscontrol/types/config.go#L402-L415). Its [auto-approval check](https://github.com/juanfont/headscale/blob/v0.29.8/hscontrol/policy/v2/policy.go#L1238-L1264) still considers covering prefixes. Its [release notes](https://github.com/juanfont/headscale/blob/v0.29.8/CHANGELOG.md?plain=1#L3-L10) also flag a mixed-client compatibility fix for Tailscale v1.106 and older peers.
- A **route** for just .101 would be the encoded /128. The fork [classifies single Tailscale IPs differently](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/routemanager/routemanager.go#L422-L431) because the [ULA includes 4via6](https://github.com/SagerNet/tailscale/blob/v1.102.1-sing-box-1.14-mod.5/net/tsaddr/tsaddr.go#L70-L99). Do not extrapolate `RouteAll` behavior from /120 to /128. The example limits the **grant** to /128 and advertises /120.

## 6. Lab results

On 2026-12-19 I ran [Headscale 0.29.3](https://github.com/juanfont/headscale/releases/tag/v0.29.3) and two [sing-box 1.14.2](https://github.com/SagerNet/sing-box/releases/tag/v1.14.2) processes on one Linux host. These are first-hand results for the [profile code at b2aa9a0](https://github.com/minlaxz/nekohasekai/tree/b2aa9a0). I did not connect to a deployed Headscale instance.

- Both raw profiles produced by `/c` passed `sing-box check`. Neither had a WARP key or IPv6 TUN address. For the live run I retained the generated Tailscale settings, Mesh rules, DNS interception, explicit blocks and mixed inbound. Each process had separate state, loopback ports and a direct connection to the test control server with embedded DERP. I removed the TUN, external rule downloads, Clash controller and unrelated outbounds, replaced external DNS with a local test resolver, and rejected unmatched traffic.
- The test control server assigned A `100.64.0.1` and `fd7a:115c:a1e0::1`, B `100.64.0.2` and `fd7a:115c:a1e0::2`. A used SOCKS5 at `127.0.0.1:36201` with route acceptance enabled. Two different local services represented the two floors. Each process redirected its final connection to `192.168.0.101:36210` to a different loopback listener. B's log showed the decoded IPv4 destination **before** that redirect.
- This exercises route advertisement, approval, actual Mesh transport, address translation and return traffic. The physical LAN hop, OS TUN capture, production control-plane detour, mobile clients, and ICMP remain untested.

| Experiment | Observed result |
| --- | --- |
| B advertised site 2's `/120` before approval | Available on Headscale. A did not match `preferred_by` for the mapped address and the lab fallback rejected it. |
| Approved `fd7a:115c:a1e0:b1a:0:2:c0a8:0/120` | HTTP over TCP and UDP echo returned `upstairs` for `192.168.0.101` and `downstairs` for `fd7a:115c:a1e0:b1a:0:2:c0a8:65`. |
| Replaced the advertised and approved subnet with just `fd7a:115c:a1e0:b1a:0:2:c0a8:65/128` | The same TCP and UDP tests passed. Headscale showed only that host under Serving (Primary). |
| Restricted Headscale policy to the test client's Mesh IPv6 and the mapped host on port 36210 | `headscale policy check` passed. TCP and UDP still reached the downstairs service with this policy loaded. |
| Separate control server allocating only IPv4 | The route was approved and serving. A selected `ts-ep` but the TCP dial failed with [`missing Tailscale IPv6 address`](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/endpoint.go#L779-L801). |
| SOCKS5 hostname `192-168-0-101-via-2` | The profile suppressed AAAA. In a second run without that suppression, `dns-mesh` still returned NXDOMAIN. A separate UDP test to Quad100 timed out, so it did not establish whether Quad100 can synthesize the name here. |

Relevant sing-box log excerpts, with timestamps and connection IDs removed:

```text
A  inbound=[tun-in mixed-in] preferred_by=ts-ep => route(ts-ep)
A  outbound connection to [fd7a:115c:a1e0:b1a:0:2:c0a8:65]:36210
B  inbound connection from [fd7a:115c:a1e0::1]:25122
B  inbound connection to 192.168.0.101:36210
B  inbound packet connection to 192.168.0.101:36210
```

The following was the entire allow rule in the isolated policy. Use the actual address and service port in your network. Preserve existing policy and review any wider grants.

```json
{"action":"accept","src":["fd7a:115c:a1e0::1/128"],"dst":["fd7a:115c:a1e0:b1a:0:2:c0a8:65/128:36210"]}
```

### Optional experiment for an IPv4-only app

I also tested a single, unused IPv4 alias on A using a temporary [route override](https://github.com/SagerNet/sing-box/blob/v1.14.2/docs/configuration/route/rule_action.md#L139-L168) after explicit blocks and before ordinary routing. During this test, the approved mapped subnet was active. Through the mixed inbound, both TCP and UDP to `10.254.2.101` returned `downstairs`. This rule is **not generated by the API**. It maps one host, requires an unused local alias, and still needs a Mesh IPv6 address.

```json
{
  "inbound": ["tun-in", "mixed-in"],
  "ip_cidr": ["10.254.2.101/32"],
  "action": "route",
  "override_address": "fd7a:115c:a1e0:b1a:0:2:c0a8:65",
  "outbound": "ts-ep"
}
```

### Why the alias needs a separate TUN test

Source review, 2026-12-20. In sing-box 1.14.2, the [Tailscale endpoint](https://github.com/SagerNet/sing-box/blob/v1.14.2/protocol/tailscale/port.go#L21-L30) requests packet forwarding. For an IP override, [the router](https://github.com/SagerNet/sing-box/blob/v1.14.2/route/route.go#L499-L525) can pass the new IPv6 destination to that path. The pinned sing-tun [selects the source address family from the incoming packet](https://github.com/SagerNet/sing-tun/blob/ddaa4ca25e3b/flow_dispatch.go#L378-L438) and [rewrites the existing IPv4 header in place](https://github.com/SagerNet/sing-tun/blob/ddaa4ca25e3b/flow_rewrite.go#L20-L45). That path appears unable to turn the IPv4 packet into IPv6. This is a source finding. The lab above did not exercise it.

The [follow-up prototype](#8-ipv4-host-alias-prototype) tested a different path through TUN with application proxies disabled. A successful request to the literal IPv6 address skips the address-family change and cannot establish that the alias works.

## 7. Verification on the two physical LANs

1. Record `sing-box version` on each device, including [build tags](https://github.com/SagerNet/sing-box/blob/v1.14.2/release/DEFAULT_BUILD_TAGS#L1), and `headscale version`. Inspect sanitized generated profiles and run `sing-box check` on each. A config check cannot prove route delivery.
2. Run distinguishable HTTP services on each .101 at TCP 8080. Confirm each floor can fetch its local marker before enabling the route. Verify B's approval, A's peer route, IPv6 assignments and policy as above.
3. From A, compare the two responses. Clear proxy bypass for the explicit SOCKS test. Expect `upstairs` first and `downstairs` second.

   ```sh
   curl --noproxy '*' --max-time 5 http://192.168.0.101:8080/
   curl --noproxy '' --socks5 127.0.0.1:2080 --max-time 5 \
     'http://[fd7a:115c:a1e0:b1a:0:2:c0a8:65]:8080/'
   ```

4. Correlate A's `ts-ep` selection, B's translated inbound and direct outbound, and the downstairs service log. With IPv6 TUN capture confirmed, repeat the IPv6 request with `--noproxy '*'` and no SOCKS option. Compare DNS answers separately. Test UDP only with an allowed UDP service and corresponding grant.
5. In the lab, withdraw B's /120 or disable A's acceptance, allow maps to converge and open fresh connections. The downstairs marker must disappear while the upstairs marker remains. Check a denied port and a different site ID too. Restore the route and repeat after reconnect. If the proxy works and transparent access fails, inspect OS IPv6 routing before changing Headscale.

## 8. IPv4 host alias prototype

**2026-12-20, [#122](https://github.com/minlaxz/nekohasekai/issues/122).** An IPv4-only application reached two remote copies of `192.168.0.101` through distinct aliases on Linux. TCP and UDP both worked through the OS TUN and through SOCKS5. The [original prototype](https://github.com/minlaxz/nekohasekai/tree/314de054211f4c21a1d49c9624e5787afc5e7dc1/docs/research/4via6-alias-lab) used hand-built profiles because the API at that revision rejected `ts.via`. The API now accepts repeated `ts.via` parameters and generates client rules. See the [96-attempt repeat with generated profiles](4via6-alias-lab/generated-matrix.md).

### Configuration that worked

1. Match device traffic to the alias as a literal IPv4 /32. Reject alias port 53 before DNS interception and retain the existing TCP blocks. Use `route-options` to replace the address with an internal lookup label such as `site2.alias.invalid`, preserving the port.
2. Use an explicit `resolve` action with a dedicated `hosts` server, IPv6-only lookup and caching disabled. Each label has one fixed 4via6 destination. Ordinary DNS requests for these labels are configured to receive NXDOMAIN. The app needs no hostname, public DNS entry or IPv6 support.
3. Match the original IPv4 version and the resolved /128. Route through `ts-ep` when `preferred_by` matches. Immediately reject the same set of destinations otherwise, ahead of normal device routing. Keep the ban on selected exit nodes. A route preference alone cannot prove reachability or authorization.

The [sing-box 1.14.2 router](https://github.com/SagerNet/sing-box/blob/v1.14.2/route/route.go#L498-L525) defers packet forwarding for a non-fake domain. [Resolve](https://github.com/SagerNet/sing-box/blob/v1.14.2/route/route.go#L898-L922) attaches addresses while retaining the label. This lets the userspace stack accept an IPv4 flow and the Mesh endpoint open a separate IPv6 connection. The risky literal IPv6 packet rewrite in section 6 was excluded from the TUN experiment.

An earlier variant sent the private label straight to the endpoint without checking route preference. After approval returned, the remote service logged empty TCP connections from earlier attempts that had already timed out. With the explicit check and reject in place, the service saw only the expected payloads during the withdrawal and recovery sequence.

### What ran

QEMU booted Linux 6.12.117 with no external network interface. The client ran sing-box 1.14.2 with a gVisor TUN and a mixed inbound. Two official Tailscale 1.106.6 userspace routers in separate namespaces each served a distinct 4via6 /128 through Headscale 0.29.8. Each router reached its own LAN service across a virtual Ethernet pair. Both services saw their own router's `192.168.0.100` source. The local service ran on loopback. Linux routed the alias range through TUN. The local address used its existing local route.

An earlier run with Headscale 0.29.3 showed serving routes and peer discovery but the peer handshake timed out. The same client and router versions worked with 0.29.8, consistent with its [mixed-version compatibility fix](https://github.com/juanfont/headscale/blob/v0.29.8/CHANGELOG.md?plain=1#L3-L10). This is a tested combination, not a minimum version claim.

| Fresh connections over both transports and both app paths | Observation |
| --- | --- |
| Original address, port 8081 | Upstairs replied in all four cases. |
| `10.254.2.101` and `10.254.3.101`, port 8081 | Site 2 and site 3 each returned their own marker. UDP replies preserved the alias and port. |
| Site 2 before approval and after approval was withdrawn | Explicit rejection. Site 3 still worked during withdrawal. Restoring approval restored all four site 2 paths. |
| Port 8082 with a listening service and no grant | No reply or service request. |
| Alias port 53 | Rejected before DNS interception. |
| Site 2 router link down | No reply or additional service request. |
| Separate IPv4-only Mesh with both /128s approved | Both aliases failed with `missing Tailscale IPv6 address`. The local service still worked. |

The third run repeated the dual-stack scenarios with Full mode, a WireGuard endpoint in the WARP rule position and a tagged direct outbound standing in for the proxy. The WireGuard peer pointed at an unused loopback port. Neither the WARP rule nor the fallback outbound was selected.

Across three boots, 24 scenarios produced 96 connection attempts. Each dual-stack run recorded eight requests at each remote service and four at the local one. The IPv4-only run recorded only the four local requests. No run logged a fallback connection. These observations concern new connections in the isolated profiles. Existing sessions, production profiles, live WARP, physical LANs and mobile platforms still need separate verification.

The [archived lab walkthrough](https://github.com/minlaxz/nekohasekai/blob/19d951cb78263d6ae194f2ebabe59c671f49b112/docs/research/4via6-alias-lab/README.md) follows one request through approval and withdrawal, lists [every attempt](https://github.com/minlaxz/nekohasekai/blob/19d951cb78263d6ae194f2ebabe59c671f49b112/docs/research/4via6-alias-lab/README.md#all-96-results) and includes [instructions to reproduce all three boots](https://github.com/minlaxz/nekohasekai/blob/19d951cb78263d6ae194f2ebabe59c671f49b112/docs/research/4via6-alias-lab/README.md#run-the-lab).
