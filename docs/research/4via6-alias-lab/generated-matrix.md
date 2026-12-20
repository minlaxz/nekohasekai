# Testing API-generated IPv4 host aliases on Linux

We repeated the [hand-built experiment](README.md#all-96-results) for
[#129](https://github.com/minlaxz/nekohasekai/issues/129) on 2026-12-20.
**44 requests reached the intended service and 52 reached none.** We
saw no fallback or late deliveries. The [results by attempt](#results-by-attempt)
exclude the 24 [additional controls](#additional-controls).

The client fetched profiles from the real `/c` handler using the Client
template and these URL options.

```text
&ts.accept_routes=true&ts.via=2,192.168.0.101,10.254.2.101&ts.via=3,192.168.0.101,10.254.3.101
```

## Reproduce the runs

Use the [Debian 13 amd64 lab prerequisites](README.md#run-the-lab) and a
Python environment with the [API dependencies](../../../api/Dockerfile).
We used Python 3.12 on the host for the API and Debian's Python 3.13 in
the guest. Run one guest at a time from the repository root. Each uses
640 MiB of guest RAM plus space for QEMU and the temporary files.

```bash
set -e
cd docs/research/4via6-alias-lab
logs=$(mktemp -d)
echo "$logs"
for boot in matrix matrix-ipv4only matrix-full; do
    ./run.sh "$boot" > "$logs/$boot.log"
    grep -E '^Generated|^Staged|^Verified' "$logs/$boot.log"
done
```

The [launcher](run.sh) checks the pinned downloads and uses QEMU 10.0.13
with software emulation and no external NIC. Each boot starts fresh
[Headscale 0.29.8](guest/config.yaml), sing-box 1.14.2 and two official
Tailscale 1.106.6 userspace routers on Linux 6.12.117. The guest creates
the enrollment key, database and network namespaces. Run only the launcher
on the host.

[Profile generation](generated.py) uses the FastAPI test client, a test
admin, dummy proxy and WARP credentials, and substitutes for user
verification, Last fetch and the external WARP domain list. Both API
responses, with and without WARP, pass `sing-box check` before lab edits.
The staged profile gets a separate check. The guest substitutes its own
enrollment key at startup.

- The generated route and DNS rules, their order, final decisions, private
  hosts map, Mesh DNS and Shadowsocks outbound are retained. No exit node
  is selected. Remote rule sets become inline fixtures with the same tags.
  Only `mm-ip-rules` matches the local host `192.168.0.101/32`. This gives
  the local SOCKS control a direct route even in Full mode. The alias
  feature itself leaves that address under the user's policy.
- External DNS servers become local hosts fixtures under the same tags.
  The Mesh endpoint contacts guest Headscale without a VPS detour. We
  move the Clash controller off port 9090 and remove external URL tests.
  The gVisor TUN captures `10.254.0.0/16` to keep control links outside the test. Linux
  `ip route get` must report `labtun` for **both** aliases and `lo` for
  the original IP.
- Partial mode uses IPv4-only TUN. The second boot also removes Headscale's
  Mesh IPv6 prefix. Full mode uses the API's `r6` profile, including its
  IPv6 TUN address and WireGuard endpoint. We select Full in Clash and
  point the peer directly at unused `127.0.0.1:2408` without a VPS detour.
  The hand-built Full mode injection never runs.

## Results by attempt

Read each row from left to right. The first two columns give the attempt
numbers in dual-stack Partial and Full mode. All requests used port 8081
unless the row specifies another port.
The middle boot (41–56) used IPv4-only Mesh. A refusal means SOCKS5
rejected CONNECT or the OS reported connection refused. A timeout means
no reply within the probe deadline.

| Partial | Full | Stage | SOCKS TCP | SOCKS UDP | OS TCP | OS UDP |
| --- | --- | --- | --- | --- | --- | --- |
| 1–4 | 57–60 | Original IP | upstairs | upstairs | upstairs | upstairs |
| 5–8 | 61–64 | Site 2 unapproved | Refused | Timeout | Refused | Timeout |
| 9–12 | 65–68 | Site 2 approved | site2 | site2 | site2 | site2 |
| 13–16 | 69–72 | Site 3 | site3 | site3 | site3 | site3 |
| 17–20 | 73–76 | Site 2 denied port 8082 | Timeout | Timeout | Timeout | Timeout |
| 21–24 | 77–80 | Site 2 port 53 | Refused | Timeout | Refused | Timeout |
| 25–28 | 81–84 | Site 2 withdrawn | Refused | Timeout | Refused | Timeout |
| 29–32 | 85–88 | Site 3 during withdrawal | site3 | site3 | site3 | site3 |
| 33–36 | 89–92 | Site 2 restored | site2 | site2 | site2 | site2 |
| 37–40 | 93–96 | Site 2 uplink down | Timeout | Timeout | Timeout | Timeout |

| IPv4-only | Stage | SOCKS TCP | SOCKS UDP | OS TCP | OS UDP |
| --- | --- | --- | --- | --- | --- |
| 41–44 | Original IP | upstairs | upstairs | upstairs | upstairs |
| 45–48 | Site 2 unapproved | Refused | Timeout | Refused | Timeout |
| 49–52 | Site 2 approved | Refused | Timeout | Refused | Timeout |
| 53–56 | Site 3 approved | Refused | Timeout | Refused | Timeout |

- All 44 replies preserved port 8081. Upstairs received 12 matrix requests.
  Each remote service received 16 through its own router's LAN address
  `192.168.0.100`. Site 2 saw only the approved and restored request IDs.
  No additional TCP accepts or payloads appeared after restoration.
- Of the 52 non-deliveries, 28 hit explicit rejects before a dial. The
  remaining 24 selected only `ts-ep`. Sixteen timed out with a denied
  port or disconnected router. On the IPv4-only boot both routes were
  serving, but all eight approved dials logged `missing Tailscale IPv6 address`.
  Three TCP errors appeared after the next probe started. Their connection
  IDs matched the dials for attempts 51, 53 and 55.
- No literal alias attempt selected direct, Shadowsocks or WARP. Across
  the 96 attempts we observed 18 refusals and 34 timeouts, matching the
  [original per-attempt results](README.md#all-96-results).

### Additional controls

After restoration and before disconnecting site 2, each dual-stack boot
ran 12 checks outside the matrix.

- TCP 853 and 5222 hit `reject(drop)` before the alias override. Both
  SOCKS requests were refused and both ordinary sockets timed out.
- A SOCKS5 domain request for `collision.example.org:8081` resolved to
  `10.254.2.101` while site 2 was serving. It took the ordinary direct
  path in Partial and the Shadowsocks rule in Full. Neither selected the
  private lookup or reached a service. Both timed out. A separate request
  for `local.example.org:8082` returned `upstairs` via direct in both boots.
- Six UDP DNS queries sent to `10.254.0.53:53` through TUN hit DNS
  interception. A and AAAA for both `site2-c0a80065.alias.invalid` and
  `site3-c0a80065.alias.invalid` returned NXDOMAIN. Both ordinary
  fixture names returned their configured A records.

## Reading the evidence

The [scenario runner](guest/round) makes four fresh requests per row.
[Probes](guest/probe.py) use a 2.5-second deadline and include the stage,
path and protocol in every payload. SOCKS5 UDP replies must name the
original IP and port in their header. Ordinary UDP replies must come from
that same pair. Each service listens on TCP and UDP 8081 and 8082.

[The checker](check_matrix.py) compares each result with the corresponding
`BEGIN` section of the client log and associates later events by sing-box
connection ID. It requires the encoded destination,
transport and original port on every Mesh dial. For explicit rejection it
requires the matching reject decision and no outbound. It also compares
the complete receiver logs, including each TCP accept before the first
read, with the expected deliveries. Duplicate, empty, misdirected or late
connections during the observation window fail the run. The final snapshot
comes two seconds after the last probe.

For example, inspect one approved OS TCP request and the matching service
entry with these commands. Compare `withdrawn-OS-TCP` and
`restored-OS-TCP` the same way.

```bash
sed -n '/^BEGIN approved-OS-TCP/,/^BEGIN approved-OS-UDP/p' "$logs/matrix.log"
grep "^b'site2'.*approved-OS-TCP" "$logs/matrix.log"
```

The dual-stack Partial log showed the following sequence, shortened to
omit timestamps, process-specific IDs and the ephemeral source port.

```text
OS TCP 10.254.2.101 8081 b'site2 TCP approved-OS-TCP'
BEGIN approved-OS-TCP
... ip_cidr=10.254.2.101/32 => route-options(override-address=site2-c0a80065.alias.invalid)
... => resolve(local-map,ipv6_only,disable_cache)
... preferred_by=ts-ep => route(ts-ep)
endpoint/tailscale[ts-ep]: outbound connection to [fd7a:115c:a1e0:b1a:0:2:c0a8:65]:8081
b'site2' ('192.168.0.100', ...) ('192.168.0.101', 8081) b' TCP approved-OS-TCP'
```

## Operator checks

1. Verify Mesh IPv6 assignment with `headscale nodes list` even for an
   IPv4-only app. Check for conflicting addresses on the device and routes
   from other peers. Leave the selected exit node empty.
2. Use a current official router with the
   [TS-2026-011 fix](https://tailscale.com/security-bulletins#ts-2026-011)
   (Tailscale 1.102.3 or later) or verify equivalent protection in the
   exact build. The lab uses sing-box as the **client**. See the
   [router findings](../4via6-sing-box-headscale.md#5-stable-releases-and-deployment-cautions)
   before using an embedded router.
3. Assign each LAN its own Site ID. Check the encoding with
   `tailscale debug via 2 192.168.0.101/32`. On a dedicated site 2 router,
   run `tailscale set --advertise-routes=fd7a:115c:a1e0:b1a:0:2:c0a8:65/128`.
   Use `fd7a:115c:a1e0:b1a:0:3:c0a8:65/128` at site 3. Preserve any other
   required advertisements when updating a shared router. Never advertise
   the alias.
4. Check `headscale nodes list-routes` and approve each advertised prefix
   on its actual node ID. For a dedicated router use
   `headscale nodes approve-routes -i "$node_id" -r "$prefix"`. Preserve
   other approvals on shared nodes. Check the serving column. Separately
   grant the intended callers TCP and UDP access to the encoded host on
   the service port. The [disposable policy](guest/policy.hujson) allows
   every lab caller on 8081 and leaves 8082 denied.
5. Verify direct LAN egress from each router at the receiving service.
   Repeat the [device checks](../../mesh-routing.md#verify-alias-routing)
   before relying on the aliases. These results cover fresh Linux sockets
   in isolated namespaces. They cannot establish behavior on physical LANs,
   phones, already-open sessions, traffic bypassing sing-box or live WARP.
