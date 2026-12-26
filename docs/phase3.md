# Connection control qualification

[Issue #156](https://github.com/minlaxz/nekohasekai/issues/156) covers manual Disconnect and automatic termination after disable, Expiry and deletion. The [parent specification](https://github.com/minlaxz/nekohasekai/issues/135) defines the release checks.

**Release decision, 2026-12-25** — Enable manual Disconnect and automatic termination by default on the qualified pair. Both native runs passed the isolation and recovery checks. The existing proxy memory exception remains. Allow about 285 MiB during normal reconnects in this workload and keep headroom for stress. [Measurements and limits](#qualification-results)

Set `SING_BOX_CONTROL_ENABLED=false` and recreate FastAPI to opt out of both actions. The multiplex restriction stays in place. [Upgrade and opt-out steps](upgrade.md#test-manual-disconnect)

## Before upgrading

- Use Linux amd64 or arm64, the paired images with sing-box **1.14.2** (native API **4**), one FastAPI worker and the private shared volume. The generated bindings use grpcio 1.78.0 and protobuf 6.33.5. Other core versions have no qualification here.
- Check custom clients first. Turn off Shadowsocks multiplexing and test TCP and UDP separately. The shipped profiles use ShadowTLS and UDP-over-TCP v2. A genuine smux client worked on the older configuration and failed to reach the destination with the restriction active. An authenticated multiplexed tunnel can outlive its visible streams.
- [Save both image digests and back up the database and volume together](rollback.md#take-a-consistent-backup). Update Compose as well as the images. Recreating the proxy interrupts transfers. Check the [private listeners and credentials](upgrade.md#private-native-api) before admitting traffic.
- Either image can start first. A Phase 2 peer keeps control unavailable. On each restricted start Init records the current byte length of the SSM boot log in `cache/ssm-control-boot`. An older proxy advances the log without updating this file. A missing or stale marker keeps the dashboard read-only for connection control. Check the running image pair and recreate the restricted proxy. Never copy or edit the marker to force control.
- With both status indicators **Live**, use two disposable profiles. Confirm the name and count on one expanded row, select **Disconnect user** and check that only the selected transfer stops. Confirm the same profile can reconnect. The Admin flag prevents manual Disconnect, disable and deletion. Expiry still applies.

## Interpreting a report

Read all three outcomes before deciding whether to retry. An HTTP success alone cannot establish that a user is offline.

| Check | What to do |
| --- | --- |
| Stored policy | Disable and a past Expiry are saved before enforcement. A failed SSM removal during deletion keeps the User record. Reload the directory after a lost response or a superseded decision. |
| Shadowsocks authentication | `removed` means absence from SSM was verified. For `pending` or `uncertain` after disable or Expiry, check SSM and allow reconciliation. A cached profile may still authenticate. For `mismatch`, compare the identity privately before taking further action. |
| Original connections | `no_targets` means none were observed. `gone` means all original targets disappeared from a fresh observation on the same instance. Check `new` separately. A reconnect can already be carrying traffic. |
| Survivors | `partial` or `failed` means some or all targets remained. Check **Traffic after revocation** and the latest counts. A missing observation cannot establish inactivity. |
| Unknown outcome | `unverified` means a close was attempted without conclusive verification. `unavailable` can indicate opt-out, overload, a mixed pair or a native outage. `not_attempted` means authentication enforcement was unconfirmed. Check the two health indicators and the application logs. |
| Rejected request | For `busy`, wait for the other operation to finish. For `stale`, refresh and verify identity, access and the latest observation. Resolve ambiguity before retrying. Keep protected accounts marked Admin unless interruption is intentional. |

**Manual Disconnect** targets one snapshot once. It preserves credentials, settings, Access and Usage. Confirm a fresh observation before another attempt, especially after a timeout. A new attempt can interrupt a reconnect. Never replay an old confirmation.

**Automatic termination** follows verified authentication removal. The startup and 60-second reconciliation checks work without a viewer. Outages can delay enforcement. Use **Retry enforcement** on the original disable or Expiry report when offered. A fresh disable could undo a restoration. Bounded retries after about 5, 15 and 60 seconds stop on restoration, identity change or instance replacement. At most 200 users can wait for retries. FastAPI startup checks stored Disabled and Expired users again. Deletion retries require original observed targets and are lost at restart. A failed deletion saves no pending delete. Reconciliation can re-add an active stored user and leaves SSM-only accounts alone. Reload the directory and verify the original identity reference before explicitly retrying deletion. If access must stop while troubleshooting, disable the verified stored account first.

Revocation can leave an established transfer alive. Even with multiplexing off, a vanished tracked connection cannot prove all underlying traffic stopped. Revoke enrolled Mesh devices separately in Headscale. Renewal, enable, Usage resets, Admin or Mesh edits and exceeding quota do not trigger a close.

Inspect the rotated FastAPI log for UTC time, username, reason, aggregate counts, outcome and error category. The shared Admin credential cannot identify an individual operator. Keep credentials and raw events out of incident reports. [HTTP outcomes](api.md#disconnect-user) · [Upstream in-memory retention](phase1.md#what-stays-in-memory)

## Reproduce the checks

Run [Qualify connection control](../.github/workflows/phase3.yml) on a candidate commit. Release PRs from this repository's `dev` to `master` also run the checks when either Dockerfile, the API requirements or the API build exclusions change. Each native Ubuntu 24.04 architecture runs two jobs on disposable hosts.

- The upgrade job uses the extracted binary for [Init](../scaffolds/entrypoint.test.sh) and [transport](../scaffolds/isolation.test.py) checks. It exercises TCP and UDP-over-TCP in separate two-user trials, confirms an unchanged peer and authorized reconnect, tests smux before and after restriction, verifies Admin protection, disable, past Expiry, deletion, immediate reuse, SSM-only import and audit privacy, and exercises opt-out, fallback and credential rotation.
- The [container drill](../scripts/phase3.py) starts with the retained Phase 2 pair from `5e5192d`. It verifies profiles, SSM-only access, credentials, Last fetch, Mesh, WARP, raw counters and Usage baselines in both upgrade orders. With no status reader, a future Expiry denies profile and help before the next sweep interrupts the transfer. The other socket must still exchange data.
- The qualified Phase 2 and Phase 3 releases both used schema `0008`. For the downgrade test only, the newer API downgrades to `0006` and Phase 2 migrates forward. The drill also restores the SQLite backup and volume independently. Expect no server Clash listener on 7777, a private native listener on 9091 and restored server multiplexing on Phase 2. Earlier images may bring Clash back. [Verify the effective configuration before reopening traffic](rollback.md#verify-before-reopening-traffic). Rolling back from a newer API with per-user log levels to Phase 2 requires [downgrading to `0008`](rollback.md), which drops saved log levels. Going below `0008` loses Last activity and below `0007` loses identity references and reuse warnings.
- Run `python -m pytest -q` in `api/` with the requirements, pytest, Playwright and system Chromium installed. The [HTTP tests](../api/tests/test_status.py) use a controllable gRPC peer and SSM fixture for missing IDs, partial closure, lost verification, stale and reset observations, SSM outages, bounded retries, cancellation, protected accounts, privacy and startup recovery. These fault injections complement the real transfers.
- The resource job compares the same candidate with both control and the multiplex restriction off and on. Per-user activity stays on. The [Phase 2 workloads](phase2.md#run-the-checks) add a 20-second window replacing one user's sockets during concurrent transfers and polling. The baseline closes those sockets from the client. With control on, the API must report every target gone, each original socket must close and authorized replacements must restore the count. Stress adds a 2,001st flow to check shedding, withheld controls and recovery.

### Retained Phase 2 images

When dispatched on this repository's `dev` branch, the retention job verifies both platforms and applies the [cleanup exclusions](rollback.md#capture-and-protect-the-deployed-pair) using `rollback-<digest>` tags. It leaves the channel tags unchanged.

| Service | Multi-platform image |
| --- | --- |
| [sing-box](https://github.com/minlaxz/nekohasekai/actions/runs/51718331729) | `ghcr.io/minlaxz/nekohasekai@sha256:b06f416504bfbc72ecf7b351c94ddb94e5fde1a8a0027220861edf8d82b05c6b` |
| [FastAPI](https://github.com/minlaxz/nekohasekai/actions/runs/51718331751) | `ghcr.io/minlaxz/nekohasekai@sha256:8898dec24c845ce254d453a4691f4f100e983da6e06ccff4575d9e0b898105b5` |

## Qualification results

[Run 51748899501](https://github.com/minlaxz/nekohasekai/actions/runs/51748899501) tested `dab3d57` on 2026-12-25. Both Linux architectures passed the transport checks, scheduled expiry without a viewer, upgrade orders, downgrade and restore. The resource jobs closed and replaced 33 of 500 sockets under normal load and 40 of 2,000 under stress. The other users kept transferring. At 2,001 flows the API withheld unsafe control while profile delivery, quota checks, Usage reset and SSM reconciliation remained available. After closing the extra flow, complete observations recovered in 3.01 seconds on amd64 and 2.01 seconds on arm64.

[Run 51749791195](https://github.com/minlaxz/nekohasekai/actions/runs/51749791195) repeated the checks at `370cfde` after the rollback review. All five jobs passed. Both architectures verified the initialized Phase 2 backup, native credential continuity and live status and activity after restore in both upgrade orders. The registry job verified both rollback tags against their original digests. Reconnect checks now require a fresh snapshot with the selected user's restored count. Overload recovery took 2.01 seconds on amd64 and 3.02 seconds on arm64.

The table uses this second run and shows peak cgroup working sets, combined CPU as a percentage of one core, authenticated status p95 and the sum of the sampled swap peaks. Parentheses show the change from the same workload with control and the multiplex restriction off. The jobs also log charged memory and CPU per container. The [2 GiB RAM and 2 GiB swap slice](phase1.md#reproduce-the-drill) covers both containers. Clients and fixtures run outside it.

| Linux | Window | sing-box MiB (Δ) | FastAPI MiB (Δ) | CPU % (Δ) | p95 ms | Swap MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| amd64 | Idle | 10.60 (+0.14) | 83.56 (-0.12) | 0.13 (+0.00) | — | 0 |
| amd64 | Churn | 206.80 (-0.11) | 83.56 (-0.12) | 9.08 (-0.01) | — | 0 |
| amd64 | Active | 208.36 (-0.08) | 85.57 (-0.25) | 1.19 (+0.01) | 3.26 | 0 |
| amd64 | Control | 213.68 (+1.15) | 85.79 (-0.28) | 2.34 (+0.44) | 15.01 | 0 |
| amd64 | Reconnect | 278.08 (+0.62) | 85.85 (-0.19) | 12.00 (-0.09) | 2.97 | 0 |
| amd64 | Stress | 297.65 | 88.50 | 2.81 | 10.81 | 0 |
| amd64 | Stress control | 299.77 | 88.66 | 2.91 | 13.3 | 0 |
| amd64 | Overload | 302.07 | 92.19 | 1.30 | 8.7 | 0 |
| amd64 | Recovery | 303.47 | 92.43 | 2.05 | 11.96 | 0 |
| arm64 | Idle | 10.52 (-0.02) | 83.39 (-0.31) | 0.18 (+0.00) | — | 0 |
| arm64 | Churn | 211.01 (-3.66) | 83.16 (-0.54) | 7.93 (+0.07) | — | 0 |
| arm64 | Active | 212.46 (-3.57) | 85.13 (+0.01) | 1.22 (+0.03) | 3.16 | 0 |
| arm64 | Control | 214.56 (-6.17) | 85.35 (-0.01) | 2.33 (+0.57) | 15.43 | 0 |
| arm64 | Reconnect | 284.37 (+5.91) | 85.40 (-0.20) | 11.21 (-0.28) | 3.08 | 0 |
| arm64 | Stress | 293.04 | 88.35 | 2.24 | 9.47 | 0 |
| arm64 | Stress control | 295.22 | 88.21 | 2.95 | 9.18 | 0 |
| arm64 | Overload | 298.20 | 91.76 | 1.20 | 6.27 | 0 |
| arm64 | Recovery | 300.71 | 92.38 | 1.96 | 9.28 | 0 |

Both runs met the incremental CPU and memory targets and stayed below 200 ms p95 with no sampled swap. **The proxy exceeded the provisional 110 MiB working-set target.** In the first run its reconnect peaks with control off were 282.58 MiB on amd64 and 277.96 MiB on arm64. With control on, those peaks were 283.23 and 274.33 MiB. The second run's largest normal increase was 5.91 MiB on arm64. This matches the [Phase 1 heap investigation](phase1.md#memory-investigation) and [Phase 2 reconnect measurements](phase2.md#results-2026-12-24). Keep the existing 512 MiB proxy and 256 MiB API RAM caps. Check free memory on the actual host before rollout, especially on a [shared VPS](monitoring-overload.md#local-results-2026-12-24).

The native jobs used explicit switches to qualify control before release. The default-on change in `e313aee` passed 553 API and browser tests, local amd64 fresh and legacy proxy trials, and Init checks with the amd64 and emulated arm64 binaries. Compose resolved the default restriction and explicit opt-outs. The loopback image-pair drill also passed.
