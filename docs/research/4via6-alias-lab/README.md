# How we tested 4via6 aliases in 96 attempts

For the API-generated profiles, see the [96-attempt repeat and additional controls](generated-matrix.md). The original runs below used hand-built profiles.

On 2026-12-20 we tested [#122](https://github.com/minlaxz/nekohasekai/issues/122)
with three services that all answer at `192.168.0.101:8081`. The app had to
reach the right service by IPv4, even as we changed which routes it could use.

**44 requests returned the intended service's marker.** We expected the
other 52 to fail. None of those 52 reached a service. Across all three
runs, sing-box logged zero connections through the fallback outbound.

[See all 96 results](#all-96-results) · [Run the lab](#run-the-lab) ·
[Why the alias needs a private lookup](../4via6-sing-box-headscale.md#8-ipv4-host-alias-prototype)

## What ran where

One QEMU guest ran Linux 6.12.117 without an external network card. The
client and Headscale shared the main network namespace. Each router and
each remote service had a separate namespace, so the two LANs could use
the same IP addresses. Virtual Ethernet pairs connected them.

```text
What the app dials       Where the request goes                  Who answers

192.168.0.101  ───────── local loopback ───────────────────────── upstairs
10.254.2.101   ─┐                         ┌─ router 2 ── LAN 2 ── site2
                ├─ sing-box ── 4via6 ─────┤
10.254.3.101   ─┘                         └─ router 3 ── LAN 3 ── site3
                                             .100                 .101
```

The client used sing-box 1.14.2 with route acceptance enabled. Each router
ran official Tailscale 1.106.6 in userspace mode. [Headscale 0.29.8](guest/config.yaml)
assigned Mesh addresses and controlled two host routes.

| Alias on the client | Router | Advertised host route | Service behind that router |
| --- | --- | --- | --- |
| `10.254.2.101` | Site 2 | `fd7a:115c:a1e0:b1a:0:2:c0a8:65/128` | `192.168.0.101` |
| `10.254.3.101` | Site 3 | `fd7a:115c:a1e0:b1a:0:3:c0a8:65/128` | `192.168.0.101` |

Both remote services listened on TCP and UDP ports 8081 and 8082.
[Access policy](guest/policy.hujson) allowed only 8081 on the two encoded
hosts. That gave us a listening service on a denied port. Route approval
was independent of this permission.

## What counts as one attempt

One attempt is one fresh application request. We counted each UDP exchange
once, including its SOCKS5 setup when applicable. We excluded enrollment,
peer handshakes, retransmissions and earlier exploratory runs.

We ran 10 scenarios with dual-stack Mesh, 4 with IPv4-only Mesh and 10
in Full mode. **24 scenarios × 4 requests = 96 attempts.** For each
scenario, [the probe](guest/probe.py) made four requests in this order,
with a 2.5-second socket timeout.

| Column | What the app did | What the probe checked |
| --- | --- | --- |
| SOCKS TCP | Used SOCKS5 CONNECT through `127.0.0.1:2080` | Sent ` TCP` and read the service marker and payload. |
| SOCKS UDP | Used SOCKS5 UDP ASSOCIATE, then sent a datagram to the relay | Checked the reply header for the original IP and port, then read the marker and ` UDP`. |
| OS TCP | Opened a normal TCP socket to the destination | Read the same marker and payload without configuring a proxy. |
| OS UDP | Sent one datagram from a normal UDP socket | Checked the reply's source IP and port and read the marker and payload. |

**The OS columns exercise TUN for aliases only.** The [client profile](guest/base.json)
captured `10.254.0.0/16` on the gVisor interface `labtun`. The guest printed
`ip route get 10.254.2.101` to confirm the path. The ordinary socket to
`192.168.0.101` stayed on loopback. The local SOCKS control used a direct rule.

## Follow one request

Attempt 11 was the first OS TCP request after approval. The app dialed
`10.254.2.101:8081`. Linux sent it to `labtun`. sing-box looked up the
internal label `site2.alias.invalid` in its own hosts map, found the
preferred Mesh route and dialed the encoded IPv6 address. Router 2 opened
an IPv4 connection to its LAN service, which replied `site2 TCP`.

```text
OS TCP 10.254.2.101 8081 b'site2 TCP'
```

Compare attempt 27. Same app, IP, port and transport. This time we had
withdrawn site 2's route approval. The client's sing-box log showed an
explicit rejection, the app saw a refusal, and site 2's request count
stayed at four. Attempts 29–32 still reached site 3. That control rules
out a general Mesh outage as the explanation.

```text
OS TCP 10.254.2.101 8081 ConnectionRefusedError(111, 'Connection refused')
```

## All 96 results

Read each row left to right. Each result cell represents one attempt.
`upstairs`, `site2` and `site3` identify the service that echoed the payload.
**Refused** means the SOCKS request failed or the OS reported connection
refused. **Timeout** means the probe received no reply before its deadline.

[The scenario script](guest/round) starts each boot with site 3 approved
and site 2 only advertised. It waits four seconds after changing approval
and three after bringing down the router link. All requests use port
8081 unless the row specifies another port.

### Dual-stack Mesh · 40 attempts

| Attempts | Step | Destination | SOCKS TCP | SOCKS UDP | OS TCP | OS UDP |
| --- | --- | --- | --- | --- | --- | --- |
| 1–4 | Local control | `192.168.0.101:8081` | upstairs | upstairs | upstairs | upstairs |
| 5–8 | Site 2 unapproved | `10.254.2.101:8081` | Refused | Timeout | Refused | Timeout |
| 9–12 | Approve site 2 | `10.254.2.101:8081` | site2 | site2 | site2 | site2 |
| 13–16 | Use site 3 | `10.254.3.101:8081` | site3 | site3 | site3 | site3 |
| 17–20 | Denied port | `10.254.2.101:8082` | Timeout | Timeout | Timeout | Timeout |
| 21–24 | DNS port | `10.254.2.101:53` | Refused | Timeout | Refused | Timeout |
| 25–28 | Withdraw site 2 | `10.254.2.101:8081` | Refused | Timeout | Refused | Timeout |
| 29–32 | Site 3 still approved | `10.254.3.101:8081` | site3 | site3 | site3 | site3 |
| 33–36 | Restore site 2 | `10.254.2.101:8081` | site2 | site2 | site2 | site2 |
| 37–40 | Site 2 link down | `10.254.2.101:8081` | Timeout | Timeout | Timeout | Timeout |

### IPv4-only Mesh · 16 attempts

This boot omitted the Mesh IPv6 prefix. Both routes were approved and serving by attempt 49. The endpoint logged `missing Tailscale IPv6 address`. We stopped after checking both sites.

| Attempts | Step | Destination | SOCKS TCP | SOCKS UDP | OS TCP | OS UDP |
| --- | --- | --- | --- | --- | --- | --- |
| 41–44 | Local control | `192.168.0.101:8081` | upstairs | upstairs | upstairs | upstairs |
| 45–48 | Site 2 unapproved | `10.254.2.101:8081` | Refused | Timeout | Refused | Timeout |
| 49–52 | Approve site 2 | `10.254.2.101:8081` | Refused | Timeout | Refused | Timeout |
| 53–56 | Use site 3 | `10.254.3.101:8081` | Refused | Timeout | Refused | Timeout |

### Full mode and offline WireGuard · 40 attempts

The [Full mode variant](guest/full.py) added an IPv6 TUN address and an offline WireGuard endpoint in the WARP rule position. A tagged direct outbound stood in for the proxy. This exercised rule selection without contacting Cloudflare.

| Attempts | Step | Destination | SOCKS TCP | SOCKS UDP | OS TCP | OS UDP |
| --- | --- | --- | --- | --- | --- | --- |
| 57–60 | Local control | `192.168.0.101:8081` | upstairs | upstairs | upstairs | upstairs |
| 61–64 | Site 2 unapproved | `10.254.2.101:8081` | Refused | Timeout | Refused | Timeout |
| 65–68 | Approve site 2 | `10.254.2.101:8081` | site2 | site2 | site2 | site2 |
| 69–72 | Use site 3 | `10.254.3.101:8081` | site3 | site3 | site3 | site3 |
| 73–76 | Denied port | `10.254.2.101:8082` | Timeout | Timeout | Timeout | Timeout |
| 77–80 | DNS port | `10.254.2.101:53` | Refused | Timeout | Refused | Timeout |
| 81–84 | Withdraw site 2 | `10.254.2.101:8081` | Refused | Timeout | Refused | Timeout |
| 85–88 | Site 3 still approved | `10.254.3.101:8081` | site3 | site3 | site3 | site3 |
| 89–92 | Restore site 2 | `10.254.2.101:8081` | site2 | site2 | site2 | site2 |
| 93–96 | Site 2 link down | `10.254.2.101:8081` | Timeout | Timeout | Timeout | Timeout |

## How we checked failures

A timeout alone cannot show where the request went. After each group of
four, the runner printed the selected sing-box routes and cumulative service
log counts. The remote listeners also logged the peer, destination and
payload. For example, this line shows router 2's LAN address reaching its
own service on the original port.

```text
b'site2' ('192.168.0.100', 53638) ('192.168.0.101', 8081) b' TCP'
```

- **No approval or withdrawn approval.** The matching destination had no
  preferred Mesh route. The explicit reject rule ran before ordinary routing.
- **Denied port or disconnected router.** The client selected Mesh, but
  neither remote service recorded a new request.
- **Port 53.** The alias-specific rejection ran before DNS interception.
  The probe used the same payload as on the other ports.
- **Missing Mesh IPv6.** Headscale showed the routes as serving. The client
  could not open an IPv6 connection to either encoded address.

The last routing rule sent unmatched traffic to a distinct direct outbound
called `fallback-canary`. The runner counted its log entries separately
from the intentional direct connection to the local service. Full mode
also counted selections of `warp-ep`.

| Boot | Upstairs | Site 2 | Site 3 | Refused | Timed out | Fallback log entries |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Dual stack | 4 | 8 | 8 | 6 | 14 | 0 |
| IPv4 only | 4 | 0 | 0 | 6 | 6 | 0 |
| Full mode | 4 | 8 | 8 | 6 | 14 | 0 |
| **Total** | **12** | **16** | **16** | **18** | **34** | **0** |

These are observations from new connections in hand-built profiles.
The fallback count covers the instrumented outbound. The lab cannot
establish what a particular phone, physical LAN, live WARP connection
or already-open session will do. For the API, see the separate
[generated-profile matrix](generated-matrix.md).

## Run the lab

Use a Debian 13 amd64 host with Bash, Python 3.13, iproute2, curl,
binutils, xz-utils and standard Debian tools. Allow about 2 GB of free
disk space and several minutes per boot. The [launcher](run.sh) downloads
and checks pinned packages, including QEMU and the guest kernel. It caches
downloads under `$XDG_CACHE_HOME/alias122` or `~/.cache/alias122`.
It needs no root privileges, KVM, host TUN or deployed Mesh credentials.

From the repository root, run the three boots in sequence. Use only the
launcher on the host. Files in [guest](guest/) configure the disposable VM.

```bash
cd docs/research/4via6-alias-lab
logs=$(mktemp -d)
echo "Saving lab output in $logs"
./run.sh > "$logs/dual.log"
./run.sh ipv4only > "$logs/ipv4.log"
./run.sh full > "$logs/full.log"
```

Each boot creates fresh keys and a database in guest RAM. The guest uses
a local HTTP relay on its isolated links. Keep those settings in the lab.
The runner removes the temporary VM after shutdown. The original dual-stack
boot disconnected the client end of site 2's virtual link. The runner now
disconnects the router end, as in the Full mode boot.

Check the following lines in the saved output. Each log should end with
`Lab finished` and the shutdown message. The probe counts should be 40, 16
and 40. A completed run means the probes ran. Compare the actual replies,
route decisions and service counts with the tables above.

```bash
for boot in dual ipv4 full; do
    file="$logs/$boot.log"
    echo "$boot"
    grep -cE '^(SOCKS|OS) (TCP|UDP) ' "$file"
    grep -A1 -E '^(WireGuard route selections|Fallback attempts)' "$file"
done
sed -n '/^=== approved/,/^=== other-site/p' "$logs/dual.log"
```

To find an individual attempt, number the probe lines across the three
logs in table order. For example, compare lines 11 and 27.

```bash
awk '/^(SOCKS|OS) (TCP|UDP) / { print ++n, $0 }' \
    "$logs/dual.log" "$logs/ipv4.log" "$logs/full.log"
```

Approval changes take time to propagate. If a repeat run differs, first
check the serving prefixes, the route selected by the client, and whether
the expected receiver logged a request. A slow boot or route update can
also cause a timeout.

## Smoke check with a generated profile

This separate [#125](https://github.com/minlaxz/nekohasekai/issues/125)
check exercises one alias through the real `/c` handler and Client template.
Use the [lab prerequisites](#run-the-lab) above. Activate a Python environment
with the dependencies from [the API image](../../../api/Dockerfile) so
`python3` can run the API on the host. From the repository root, run

```bash
log=$(mktemp)
docs/research/4via6-alias-lab/run.sh smoke > "$log"
grep -E '^Generated|^===|^(SOCKS|OS) |^Lab finished' "$log"
```

[The generator](generated.py) supplies test credentials, a fake user and a
local WARP rule set. The pinned sing-box binary checks both responses before
any lab edits. The guest runs the non-WARP profile with fresh Headscale
credentials. It captures only the lab alias subnet, contacts Headscale
without the VPS detour, uses inline fixtures under the remote rule-set tags,
moves the Clash controller off Headscale's port and disables external
URL tests. The generated routing rules, final outbound, DNS servers and
DNS rules stay intact.

On 2026-12-20, all 20 attempts matched the table below. The eight requests
without approval hit the explicit reject rule. No outbound dial or new
receiver entry appeared for those requests.

[The checker](check_markers.py) verifies all 20 attempts in the log. The route to `10.254.2.101` should use
`labtun` and the route to `192.168.0.101` should use loopback. Each group
includes TCP and UDP through SOCKS5 and ordinary sockets. The probe checks
the UDP reply address and port. Compare the cumulative counts after each
group with the actual route selections and receiver logs.

| Step | Four expected results | Site 2 | Site 3 | Local |
| --- | --- | ---: | ---: | ---: |
| Local control | `upstairs` | 0 | 0 | 4 |
| Site 2 unapproved | Reject, no service replies | 0 | 0 | 4 |
| Approved | `site2` | 4 | 0 | 4 |
| Withdrawn | Reject, no service replies | 4 | 0 | 4 |
| Restored | `site2` | 8 | 0 | 4 |

In the withdrawn group, look for explicit rejects on the encoded
`/128` and no outbound dials. Site 2 should see only router 2's
`192.168.0.100` connecting to `192.168.0.101:8081`.

## Three services in one generated profile

For [#126](https://github.com/minlaxz/nekohasekai/issues/126), use the same
host and Python environment as the [smoke check](#smoke-check-with-a-generated-profile).
Run one guest at a time. From the repository root, run

```bash
log=$(mktemp)
docs/research/4via6-alias-lab/run.sh markers > "$log"
grep -E '^Generated|^===|^(SOCKS|OS) |^Verified' "$log"
```

The generator adds `&ts.via=3,192.168.0.101,10.254.3.101` after the Site 2
mapping. Both WARP variants must pass `sing-box check` before the guest
boots the non-WARP profile. The checker requires Linux to route both aliases
through `labtun` and the original address through loopback. It checks the
reply marker on each of the four paths, the route decisions, cumulative
receiver counts and each remote service’s LAN source and destination port.

| Step | Destination on port 8081 | Expected on all four paths |
| --- | --- | --- |
| Local control | `192.168.0.101` | `upstairs` |
| Site 2 unapproved | `10.254.2.101` | Reject, no dial |
| Approve Site 2 | `10.254.2.101` | `site2` |
| Switch to Site 3 | `10.254.3.101` | `site3` |
| Withdraw Site 2 | `10.254.2.101` | Reject, no dial |
| Site 3 still approved | `10.254.3.101` | `site3` |
| Restore Site 2 | `10.254.2.101` | `site2` |

On 2026-12-20 all 28 attempts matched these results. The local service
received four requests and each remote service received eight. The eight
rejected attempts produced no outbound dials or additional service requests.
These results are separate from the 96 attempts with hand-built profiles.
