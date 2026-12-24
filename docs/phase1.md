# Live status qualification

[Issue 142](https://github.com/minlaxz/nekohasekai/issues/142) covers read-only instance status. [The parent specification](https://github.com/minlaxz/nekohasekai/issues/135) defines the workloads and provisional budgets. Per-user observations and connection control have separate release checks.

The [default-on checks](#default-on-results-2026-12-24) passed within the existing deployment limits. Allow for **about 280 MiB of server memory during reconnects** in this workload. A [busy 2 GB host](#shared-2-gb-vps-check) missed the provisional latency and swap targets. Check spare RAM before following the [upgrade guide](upgrade.md#private-native-api).

## Reproduce the drill

Run **Qualify live status** from GitHub Actions on the commit being evaluated. The two jobs build the Dockerfiles on native Ubuntu 24.04 amd64 and arm64 runners. They extract the candidate's sing-box binary for the offline transport tests and load generator. The reference images are the two release indexes from the [rollback drill](rollback.md#disposable-drill). The workflow reads public images and writes no registry tags.

The runner provides Docker with the systemd cgroup driver and cgroup v2. A parent slice limits the two services together to 2 GiB RAM and 2 GiB swap. Each service has its Compose reservation, RAM and swap limits. This models the stack's budget on larger hosts. It does not simulate contention from unrelated VPS processes. The client, handshake, echo service and measurement process run outside the slice. Use a disposable runner. The drill needs root to inspect cgroups and seed Docker-owned files.

- Init and transport checks use fresh and previously configured volumes, a local TLS handshake, DNS fixtures, TCP and UDP-over-TCP. They test private destinations, native authentication, missing and malformed keys, port conflicts, repeated starts, fallback, outage, rotation and recovery. Separate 1 MiB uploads and downloads over two seconds should each read about 512 KiB/s.
- The upgrade drill starts with a saved SS-2022 volume missing the private-address rule. It replaces one running service at a time in each order and returns to the original digests. The original SQLite revision is `0006`. Check for 600/800 bytes after the 100/300 reset baseline and 700/1100 for the SSM-only user. Mesh, WARP and the baseline must survive. No database downgrade is needed for this pair.
- Each load trial starts with a fresh copy of the same fixture. The previous deployment keeps its controller. Both use warning-level console logs. A local rule sends the synthetic public destination to the echo server. The proxy client uses the Shadowsocks and ShadowTLS outbounds from authenticated profiles. Each connection must echo data before it counts. One flow per connected user exchanges 1 KiB each way every second.
- Normal load uses 50 stored users, 15 connected and 500 open flows. Measure idle before connections, then replace 50 flows per second without viewers, hold 500 with one viewer and reconnect all 500 twice. Stress uses 200 stored users, 50 connected, 2,000 flows and five viewers. Viewers issue authenticated snapshot requests every two seconds. The previous API has no snapshot endpoint. It receives no extra requests.
- Record the largest sampled Docker working set (cgroup memory minus inactive file cache), total charged memory and swap separately in MiB. CPU is the change in cgroup usage divided by elapsed time as a percentage of one core. Latency is the nearest-rank p95 of completed HTTP reads. Idle lasts ten seconds and each other window lasts twenty seconds. These are short trials. Include the architecture and run ID when comparing results.

## What stays in memory

The pinned [attached service](https://github.com/SagerNet/sing-box/blob/v1.14.2/daemon/attached_service.go) keeps up to 3,000 log entries. The [platform writer](https://github.com/SagerNet/sing-box/blob/v1.14.2/log/observable.go) can receive more detail than the console at `warn`. The [traffic manager](https://github.com/SagerNet/sing-box/blob/v1.14.2/common/trafficcontrol/manager.go) retains metadata for the last 1,000 closed flows, including destination information. These are entry limits, with variable byte cost. They apply even with no viewer. The churn window exercises both buffers before opening the first viewer. Container measurements include these costs. The delta also includes core and configuration differences. The Phase 1 measurements cover aggregate status alone, with no log or connection subscriptions. The optional [Phase 2 preview](api.md#open-connections-by-user) adds a separate connection subscription.

## Check the dashboard

From `api/`, install the requirements, pytest and Playwright with system Chromium on PATH. Run `pytest -q tests/test_status.py tests/test_status_chromium.py` to exercise authentication, shared subscriptions, gaps and chart expiry, pause, tab visibility, stale readings, retries and expired sessions. For the running-stack check, follow [the upgrade procedure](upgrade.md#private-native-api) on a disposable installation.

1. Sign in and open a second tab. Wait for two observations. An idle instance should settle at 0 B/s. Start a known transfer through the profile. Check its direction and the graph. Compare memory with the sing-box process's `VmRSS` in `/proc`, and uptime with time since the listener started.
2. At 320 px and desktop width, expand a record with Enter and select a file for import without submitting it. Check that focus, selection and the expanded record survive a poll. Pause with the keyboard. The other visible tab should continue updating. Resume and verify that only `/ssm/status` is polled.
3. Restart the server with the [rotation procedure](upgrade.md#rotate-the-native-credential). Watch the same page recover with a new uptime and a gap in the plotted rates. Sign out in the second tab. Check that the first tab requests sign-in and stops polling.

## Memory investigation

At 500 ShadowTLS connections, turnover took sing-box above the provisional 110 MiB per-container goal. To separate transport costs from native tracking, we also ran the pinned Linux amd64 server locally with `GODEBUG=gctrace=1`, in two fresh processes without Clash. Repeat the 500-flow churn window once with monitoring off and once with it on, without any status requests. Inspect the server's last GC line during churn. Keep debug output local.

With monitoring off, Go reported 180 → 181 → 88 MiB of heap and 9 MiB of stacks at the last collection. With monitoring on it reported 181 → 183 → 88 MiB and 9 MiB of stacks. The three heap numbers are at collection start, at collection end and live after marking. The same large working set occurs without either controller. The difference in the two live heaps was below the resolution of this check. This does not imply zero retention cost. The running proxy needs space for both active connections and temporary allocations during turnover. Do not size it for 110 MiB or use the dashboard RSS as the container limit.

## Opt-in results, 2026-12-24

[Run 51639131685](https://github.com/minlaxz/nekohasekai/actions/runs/51639131685) passed on both architectures at `fe59225` with `opt_in=true`, before removing server Clash. The reference server ran 1.14.10. The candidate ran 1.14.2, API v4, with Python 3.12, FastAPI 0.128.1, grpcio 1.78.0 and protobuf 6.33.5. The tables show candidate peak working sets and combined CPU, with differences from the reference in parentheses. Swap sums the two sampled peaks.

| Linux | Window | sing-box MiB (Δ) | FastAPI MiB (Δ) | CPU % (Δ) | p95 ms | Swap MiB |
|---|---|---:|---:|---:|---:|---:|
| amd64 | stress | 292.82 (+6.92) | 83.54 (+5.16) | 0.96 (+0.38) | 9.5 | 0.0 |
| amd64 | idle | 10.21 (+0.66) | 82.14 (+3.57) | 0.12 (+0.01) | - | 0.0 |
| amd64 | churn | 203.95 (-3.00) | 81.72 (+3.76) | 9.80 (+0.16) | - | 0.0 |
| amd64 | active | 204.29 (-2.99) | 83.02 (+5.06) | 0.52 (+0.24) | 4.06 | 0.0 |
| amd64 | reconnect | 279.20 (-1.25) | 83.33 (+4.87) | 9.69 (+0.36) | 2.63 | 0.0 |
| arm64 | stress | 280.07 (+9.82) | 83.25 (+4.95) | 0.78 (+0.37) | 7.48 | 0.0 |
| arm64 | idle | 10.19 (+0.59) | 82.26 (+3.97) | 0.13 (+0.01) | - | 0.0 |
| arm64 | churn | 212.97 (+2.74) | 81.94 (+3.93) | 8.30 (-0.02) | - | 0.0 |
| arm64 | active | 212.95 (+2.80) | 82.84 (+5.03) | 0.47 (+0.23) | 3.96 | 0.0 |
| arm64 | reconnect | 277.89 (-5.44) | 83.14 (+4.84) | 8.09 (-0.06) | 2.8 | 0.0 |

Before turnover, 500 open connections used 69.68 MiB on amd64 and 71.74 MiB on arm64. After churn, both the reference and the candidate exceeded the 110 MiB goal. The [memory investigation](#memory-investigation) and the paired measurements support proceeding within the existing 512 MiB server cap. In this run normal incremental memory stayed below 10 MiB for sing-box and 25 MiB for FastAPI. An [earlier trial](https://github.com/minlaxz/nekohasekai/actions/runs/51638410789) measured +10.10 MiB on amd64 reconnect and exhausted the load generator's file descriptors during stress. We raised only the generator's descriptor limit. Treat small differences between GC cycles as variable. The normal CPU increments stayed below one percentage point closed and five visible. Snapshot p95 stayed under 200 ms. No container swap was observed.

## Final client and dashboard checks

On Linux amd64 we ran Chromium against a real FastAPI session with both enable flags omitted. Two tabs received live readings. At widths of 320, 375, 768, 970 and 1280 px there was no horizontal overflow. Keyboard expansion, the unfinished file selection and focus survived an update. Pausing one tab left the other running. Resume refreshed immediately. A sample at 19 seconds reported 11,321,344 bytes, matching Linux `VmRSS` and the displayed 10.80 MB. After rotation and a restart the same page recovered with lower uptime and separate chart segments. It retained the edit without fetching the users page again. Signing out in one tab stopped polling in the other. The automated Chromium tests also cover hidden tabs, expiry and the rolling 60-second window.

We verified routing with the client controller as follows. Use only disposable profiles and local fixtures.

1. Fetch a regular profile and an Admin-flagged profile. Only the latter contains the Full rule. Keep the generated Shadowsocks and ShadowTLS outbounds, the controller and the cache settings. Use a private temporary client working directory distinct from the server's. Expect a client `cache.db`.
2. To avoid remote rule downloads, take the generated Full and Partial rules in order. Supply their rule-set tags as inline sets matching `1.1.1.1/32`. Use a final reject rule to distinguish unmatched traffic. Use the local SOCKS inlet, TLS handshake and SSM echo route from `scaffolds/isolation.test.py`. Its server resolves `public.test` to the test IP. Send hostnames through SOCKS without local resolution.
3. Read `GET /configs` on the loopback client controller. In Partial mode the test IP reached the local SSM probe and the unmatched hostname was rejected. Send `PATCH /configs` with `{"mode":"Full"}`. The same hostname now returned the SSM v1 response through the proxy. Switching back to Partial rejected it again. The server controller stayed closed throughout.

## Shared 2 GB VPS check

We also replayed the normal workload on a Linux amd64 host with 1.9 GiB usable RAM and 2 GiB swap. It had no Docker daemon. We ran the release image's 1.14.10 binary and Init with the previous API source (`0d8823b`), then the candidate 1.14.2 binary and Init with the new API. Both used the same Python environment, one Uvicorn worker, disposable directories and loopback addresses. We sampled the two processes through `/proc`. The generator and other resident applications shared this machine. It already had over 1 GiB in swap before the drill.

| Window | Server RSS MiB, old → new | API RSS MiB, old → new | Server swap MiB, old → new | API swap MiB, old → new | Total CPU %, old → new | Snapshot p95 ms |
|---|---:|---:|---:|---:|---:|---:|
| Idle | 49.06 → 52.86 | 83.24 → 94.02 | 0 → 0 | 0 → 0 | 0.10 → 0.20 | — |
| Churn | 195.04 → 231.19 | 81.51 → 94.02 | 3.08 → 2.58 | 62.45 → 64.38 | 8.35 → 8.60 | — |
| Active | 195.04 → 232.52 | 6.23 → 38.54 | 3.30 → 23.05 | 62.50 → 59.23 | 0.30 → 0.95 | 257.11 |
| Reconnect | 270.79 → 264.21 | 28.80 → 42.92 | 57.05 → 46.77 | 62.57 → 48.93 | 11.70 → 11.65 | 218.13 |

The shared host missed the no-swap and 200 ms goals. The previous API was mostly paged out when idle during traffic. Changing file residency also affected RSS. Peak anonymous resident memory during churn was 189.41 → 188.20 MiB for sing-box and 63.84 → 66.89 MiB for FastAPI. The RSS differences alone do not measure incremental container cost. Leave RAM for other workloads and check actual swap activity (`vmstat 1`) and authenticated snapshot latency before rollout. If this pressure persists, free capacity or keep monitoring disabled. Opt-out alone cannot eliminate proxy memory pressure.

In a second run on the same host we requested the authenticated HTML overview before the first snapshot, as a browser would. Active p95 was 6.92 ms and reconnect p95 was 25.46 ms. FastAPI had at most 3.59 MiB swapped during that active window versus 59.23 MiB in the first run. These short samples are sensitive to host pressure and page residency. They do not establish a latency guarantee.

## Default-on results, 2026-12-24

[Run 51640107343](https://github.com/minlaxz/nekohasekai/actions/runs/51640107343) passed both native jobs at `387e4d7`. The new pair ran with the environment switch omitted. Both upgrade orders returned to the original image digests. The new server left 7777 closed through activation, explicit opt-out, collision and subsequent recovery. Only the old server brought the controller back. The offline transport, authentication, rotation, isolation and initialization tests passed again on both architectures.

| Linux | Window | sing-box MiB (Δ) | FastAPI MiB (Δ) | CPU % (Δ) | p95 ms | Swap MiB |
|---|---|---:|---:|---:|---:|---:|
| amd64 | stress | 264.11 (-5.65) | 83.60 (+4.82) | 0.76 (+0.32) | 8.17 | 0.0 |
| amd64 | idle | 10.26 (+0.64) | 82.33 (+3.64) | 0.13 (+0.00) | - | 0.0 |
| amd64 | churn | 206.29 (-2.48) | 81.72 (+3.29) | 6.95 (-0.06) | - | 0.0 |
| amd64 | active | 206.55 (-2.68) | 82.97 (+4.76) | 0.45 (+0.22) | 3.3 | 0.0 |
| amd64 | reconnect | 277.88 (+2.61) | 83.34 (+5.13) | 7.23 (+0.37) | 2.44 | 0.0 |
| arm64 | stress | 261.68 (-37.33) | 83.45 (+5.19) | 0.74 (+0.36) | 7.07 | 0.0 |
| arm64 | idle | 10.02 (+0.38) | 81.80 (+3.50) | 0.13 (+0.00) | - | 0.0 |
| arm64 | churn | 208.87 (-0.91) | 81.54 (+3.49) | 8.27 (+0.53) | - | 0.0 |
| arm64 | active | 209.14 (-0.68) | 82.89 (+4.84) | 0.47 (+0.24) | 3.71 | 0.0 |
| arm64 | reconnect | 274.99 (-5.71) | 83.16 (+4.87) | 8.16 (+0.38) | 2.72 | 0.0 |

At 500 connections before churn, the server used 76.67 MiB on amd64 and 77.86 MiB on arm64. With churn and reconnects, the 110 MiB server goal was again exceeded on both versions. In this paired run, the largest normal increases were 2.61 MiB for sing-box, 5.13 MiB for FastAPI, 0.53 percentage points of CPU without a viewer and 0.38 with a viewer. Both services stayed within their configured caps. Both handled 2,000 connections, delivered authenticated snapshots to five pollers and returned the user directory after stress. No changes to reservations or limits were needed.

[Repeat run 51640465405](https://github.com/minlaxz/nekohasekai/actions/runs/51640465405) at `81583b8` added checks that the original SSM-only key still fetched a profile after every transition and that rollback restored the legacy multiplex setting in both orders. Both architectures passed. The runtime was unchanged. Snapshot p95 peaked at 7.90 ms with no container swap. The amd64 reconnect peak was 279.46 MiB versus 269.09 MiB on the reference, **+10.37 MiB** against a provisional +10 MiB goal. In the first default-on run, the candidate peak was 1.58 MiB lower but the reference peak was 275.27 MiB. The paired difference is sensitive to collection timing. Budget for the observed absolute peak and remeasure on the deployment host.

### Published images

The workflow built locally from the same commit as the [server build](https://github.com/minlaxz/nekohasekai/actions/runs/51640109525) and [API build](https://github.com/minlaxz/nekohasekai/actions/runs/51640109425). We verified that both published indexes resolve for both platforms using `scripts/image-pair.sh`. Local qualification builds and independently published images can differ in base layers. Follow the [retention and backup procedure](rollback.md) for the actual running pair before switching.

| GHCR repository | Service | Index digest |
|---|---|---|
| `ghcr.io/minlaxz/nekohasekai` | sing-box | `sha256:49d406e7b4e15e63816b5023c4aee9b07ad77c5aba164046bcfced53262e1ec3` |
| `ghcr.io/minlaxz/nekohasekai` | FastAPI | `sha256:c171502605159f4c550796650fe35ab8e135702eb1ec5a5300dfca1ce812358d` |
