# Live status qualification

[Issue 142](https://github.com/minlaxz/nekohasekai/issues/142) covers read-only instance status. [The parent specification](https://github.com/minlaxz/nekohasekai/issues/135) defines the workloads and provisional budgets. Per-user observations and connection control have separate release checks.

## Reproduce the drill

Run **Qualify live status** from GitHub Actions on the commit being evaluated. The two jobs build the Dockerfiles on native Ubuntu 24.04 amd64 and arm64 runners. They extract the candidate's sing-box binary for the offline transport tests and load generator. The reference images are the two release indexes from the [rollback drill](rollback.md#disposable-drill). The workflow reads public images and writes no registry tags.

The runner provides Docker with the systemd cgroup driver and cgroup v2. A parent slice limits the two services together to 2 GiB RAM and 2 GiB swap. Each service has its Compose reservation, RAM and swap limits. This models the stack's budget on larger hosts. It does not simulate contention from unrelated VPS processes. The client, handshake, echo service and measurement process run outside the slice. Use a disposable runner. The drill needs root to inspect cgroups and seed Docker-owned files.

- Init and transport checks use fresh and previously configured volumes, a local TLS handshake, DNS fixtures, TCP and UDP-over-TCP. They test private destinations, native authentication, missing and malformed keys, port conflicts, repeated starts, fallback, outage, rotation and recovery. Separate 1 MiB uploads and downloads over two seconds should each read about 512 KiB/s.
- The upgrade drill starts with a saved SS-2022 volume missing the private-address rule. It replaces one running service at a time in each order and returns to the original digests. The original SQLite revision is `0006`. Check for 600/800 bytes after the 100/300 reset baseline and 700/1100 for the SSM-only user. Mesh, WARP and the baseline must survive. No database downgrade is needed for this pair.
- Each load trial starts with a fresh copy of the same fixture. The previous deployment keeps its controller. Both use warning-level console logs. A local rule sends the synthetic public destination to the echo server. The proxy client uses the Shadowsocks and ShadowTLS outbounds from authenticated profiles. Each connection must echo data before it counts. One flow per connected user exchanges 1 KiB each way every second.
- Normal load uses 50 stored users, 15 connected and 500 open flows. Measure idle before connections, then replace 50 flows per second without viewers, hold 500 with one viewer and reconnect all 500 twice. Stress uses 200 stored users, 50 connected, 2,000 flows and five viewers. Viewers issue authenticated snapshot requests every two seconds. The previous API has no snapshot endpoint. It receives no extra requests.
- Record the largest sampled Docker working set (cgroup memory minus inactive file cache), total charged memory and swap separately in MiB. CPU is the change in cgroup usage divided by elapsed time as a percentage of one core. Latency is the nearest-rank p95 of completed HTTP reads. Idle lasts ten seconds and each other window lasts twenty seconds. These are short trials. Include the architecture and run ID when comparing results.

## What stays in memory

The pinned [attached service](https://github.com/SagerNet/sing-box/blob/v1.14.2/daemon/attached_service.go) keeps up to 3,000 log entries. The [platform writer](https://github.com/SagerNet/sing-box/blob/v1.14.2/log/observable.go) can receive more detail than the console at `warn`. The [traffic manager](https://github.com/SagerNet/sing-box/blob/v1.14.2/common/trafficcontrol/manager.go) retains metadata for the last 1,000 closed flows, including destination information. These are entry limits, with variable byte cost. They apply even with no viewer. The churn window exercises both buffers before opening the first viewer. Container measurements include these costs. The delta also includes core and configuration differences. FastAPI reads only aggregate status and never subscribes to logs or connection events.

## Check the dashboard

From `api/`, install the requirements, pytest and Playwright with system Chromium on PATH. Run `pytest -q tests/test_status.py tests/test_status_chromium.py` to exercise authentication, shared subscriptions, gaps and chart expiry, pause, tab visibility, stale readings, retries and expired sessions. For the running-stack check, follow [the upgrade procedure](upgrade.md#private-native-api) on a disposable installation.

1. Sign in and open a second tab. Wait for two observations. An idle instance should settle at 0 B/s. Start a known transfer through the profile. Check its direction and the graph. Compare memory with the sing-box process's `VmRSS` in `/proc`, and uptime with time since the listener started.
2. At 320 px and desktop width, expand a record with Enter and select a file for import without submitting it. Check that focus, selection and the expanded record survive a poll. Pause with the keyboard. The other visible tab should continue updating. Resume and verify that only `/ssm/status` is polled.
3. Restart the server with the [rotation procedure](upgrade.md#rotate-the-native-credential). Watch the same page recover with a new uptime and a gap in the plotted rates. Sign out in the second tab. Check that the first tab requests sign-in and stops polling.

## Memory investigation

The provisional 110 MiB per-container goal needs more headroom for sing-box at 500 ShadowTLS connections. To separate transport costs from native tracking, we also ran the pinned Linux amd64 server locally with `GODEBUG=gctrace=1`, in two fresh processes without Clash. Repeat the 500-flow churn window once with monitoring off and once with it on, without any status requests. Inspect the server's last GC line during churn. Keep debug output local.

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
