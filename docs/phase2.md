# Per-user activity qualification

Per-user activity remains opt-in. The [qualification run](#results-2026-12-24) passed the functional checks on both architectures and missed the provisional normal sing-box memory target. Use disposable volumes and the [Phase 1 release pair](phase1.md#published-images) as the starting point. The workload and provisional budgets are defined in [#135](https://github.com/minlaxz/nekohasekai/issues/135).

## Enable and check the preview

1. [Retain the current image pair and make a consistent backup](rollback.md#take-a-consistent-backup). Recreate sing-box and FastAPI with both updated images. FastAPI applies migrations at startup, including `0008` for Last activity. With one older image, check that profiles and SSM still work before updating its peer.
2. Keep `SING_BOX_API_ENABLED=true`. Set `SING_BOX_USER_ACTIVITY_ENABLED=true` in `.env` and run `docker compose up -d --no-deps sing-box-api`. Sign in to the Network overview and wait for the independent User activity indicator to report **Live**. Open connections and current speeds update there. Choose a filter or sort and select **Apply directory view** to update the results.
3. Open a flow from each of two profiles. Upload through one and download through the other. Under Current speed, expect activity in the corresponding direction. An idle connection can have zero speed. A new, incomplete or disputed reading shows a dash. Short flows can fall between samples. **Last activity** is an approximate observation time, including background connectivity checks. **Last fetch** records profile delivery. Traffic that bypasses the proxy is invisible. [Directory fields](api.md#open-connections-by-user).
4. Delete the `SING_BOX_USER_ACTIVITY_ENABLED` setting and recreate FastAPI to turn off per-user activity. Instance status stays available. For image rollback, stop FastAPI, take a fresh backup and downgrade SQLite using the newer API image before starting an older image. Downgrading below `0008` drops Last activity. Downgrading below `0007` also drops identity references and ambiguity warnings. A restored backup may lose changes since it was taken. Follow the [rollback procedure](rollback.md#recover-one-or-both-services).

| Symptom | Check |
| --- | --- |
| Instance is Live, directory is Disabled | Check the activity flag in `.env` and recreate FastAPI. |
| Instance is Live, directory is Misconfigured | Check that both images are current and Init wrote `sing-box-api.inbound`. Recreate the updated proxy if the file is missing. |
| Instance is Live, directory is Unavailable | Allow a complete new snapshot. Check for [overload](monitoring-overload.md) or failed SSM access. The directory withholds counts and rates while incomplete snapshots are discarded. |
| Identity mismatch or ambiguous row | Check the stored and live credentials privately. A reused name can stay ambiguous until a verified later proxy boot. Do not rotate a live user's credential solely to clear the warning. |
| Last activity is missing or older than expected | Allow two successful raw SSM samples and one additional minute to flush to SQLite. Gaps, counter drops and identity changes require a new baseline. |

Connection control remains gated. Existing Access changes still affect authentication and a surviving transfer can continue. The **Traffic after revocation** filter finds reliably attributed bytes observed after revocation.

## Run the checks

- Run **Qualify per-user activity** on the candidate commit in GitHub Actions. It builds the candidate on native Linux amd64 and arm64 runners and logs the pinned version. The pinned binary exercises the real ShadowTLS profiles, open and idle flows, separate transfer directions, short flows, revocation, credential disputes, immediate name reuse and SSM-only import. It checks the aggregate snapshot, CSV, SQLite and FastAPI logs for the fixture destination and native bearer. Sing-box retains its own transient metadata as described in the [Phase 1 notes](phase1.md#what-stays-in-memory).
- The amd64 job opens the running directory in Chromium. It checks the Open connections and Traffic after revocation filters, Last activity order and the missing speeds on a disputed row. The [automated dashboard tests](../api/tests/test_status_chromium.py) also check pause behavior and applying a filter or sort on demand.
- The container drill starts from the immutable Phase 1 pair. It checks both image orders, observes actual proxy traffic without a snapshot reader, waits for SQLite to persist one timestamp, restarts FastAPI, downgrades with the candidate API and restores the saved database and proxy volume. It checks the persisted User record, Mesh and WARP settings, Last fetch, Usage baselines, raw counters and credentials, including the SSM-only profile. It also verifies native and legacy listener behavior and existing multiplexing settings after rollback.
- Use the normal workload with per-user activity turned off and on, keeping the candidate images and the one instance viewer identical. Run idle for 70 seconds to include the 60-second background check. Use 50 stored users, 15 connected and 500 flows for the 20-second churn, active and reconnect windows. Run stress with 200 stored users, 50 connected, 2,000 flows and five viewers. Open a 2,001st flow to check bounded degradation, quota, profile delivery, Usage reset and reconciliation. Close the extra flow and time recovery to a complete snapshot.
- Compare cgroup working set, charged memory, swap, CPU and authenticated request p95 on each runner. The parent slice allows the two containers 2 GiB RAM and 2 GiB swap together with the Compose service limits. The client and fixtures run outside the slice. Check for zero swap through the normal windows and compare incremental cost against #135. Review the absolute memory peak as well. Phase 1 exceeded the provisional 110 MiB server target during churn on both architectures. [Phase 1 results](phase1.md#default-on-results-2026-12-24).

CSV remains a credential-bearing backup and omits Last activity. The authenticated directory retains its existing accounting and credential fields. The aggregate snapshot carries activity timestamps and measurements keyed by the directory identity reference. It excludes connection IDs, peer and destination details, and credentials.

## Results, 2026-12-24

[Run 51658102938](https://github.com/minlaxz/nekohasekai/actions/runs/51658102938) tested `57482ce` with Linux amd64 and arm64 and sing-box 1.14.2. Both jobs passed the pinned-proxy checks, both image orders, downgrade and restoration from the retained pair and database backup. Traffic observed without a viewer produced one stored UTC timestamp that survived an API restart. The amd64 browser verified the open-connection and post-revocation filters, Last activity ordering and the withheld speeds on a disputed row.

The table reports peak container working sets, combined CPU as a percentage of one core, snapshot p95 and the sum of the sampled swap peaks. Parentheses show the difference between activity on and off in the four normal windows. Stress, overload and recovery ran with activity on.

| Linux | Window | sing-box MiB (Δ) | FastAPI MiB (Δ) | CPU % (Δ) | p95 ms | Swap MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| amd64 | Idle | 10.34 (−0.12) | 83.16 (−0.73) | 0.16 (+0.03) | — | 0 |
| amd64 | Churn | 207.84 (−0.57) | 82.94 (−0.71) | 6.92 (+0.09) | — | 0 |
| amd64 | Active | 209.56 (+0.89) | 84.94 (−1.10) | 1.04 (+0.66) | 2.55 | 0 |
| amd64 | Reconnect | 275.50 (+0.99) | 85.14 (−1.16) | 9.44 (+2.54) | 2.65 | 0 |
| amd64 | Stress | 287.92 | 88.70 | 1.62 | 9.81 | 0 |
| amd64 | Overload | 290.49 | 89.73 | 1.55 | 6.30 | 0 |
| amd64 | Recovery | 292.75 | 89.87 | 1.59 | 7.90 | 0 |
| arm64 | Idle | 10.62 (+0.38) | 83.02 (−0.31) | 0.18 (+0.03) | — | 0 |
| arm64 | Churn | 213.78 (+3.88) | 83.01 (−0.08) | 7.30 (−1.56) | — | 0 |
| arm64 | Active | 218.11 (+8.16) | 85.19 (−0.58) | 1.27 (+0.84) | 2.96 | 0 |
| arm64 | Reconnect | 288.92 (+8.70) | 85.17 (−0.58) | 10.64 (+3.04) | 2.97 | 0 |
| arm64 | Stress | 281.88 | 88.58 | 1.75 | 8.53 | 0 |
| arm64 | Overload | 284.61 | 90.11 | 1.59 | 5.82 | 0 |
| arm64 | Recovery | 286.31 | 90.59 | 1.75 | 7.91 | 0 |

At 2,001 flows the instance stayed live, the directory withheld counts and rates, and transfers, profile delivery, quota checks, Usage reset and SSM reconciliation worked. After closing the extra flow, full attribution recovered in 3.01 seconds on amd64 and 4.02 seconds on arm64. All measured snapshot p95 values were below 10 ms. The normal incremental CPU and memory measurements were within the provisional budgets, with no sampled swap on either container.

The highest normal sing-box working set was 275.50 MiB on amd64 and 288.92 MiB on arm64. With per-user activity off those reconnect peaks were 274.51 and 280.22 MiB. Both exceeded the 110 MiB goal and fit the 512 MiB container cap. The [Phase 1 heap investigation](phase1.md#memory-investigation) identifies proxy connection turnover as a source of the pre-existing working set. The isolated runs remove the shared-host swap pressure from the [earlier amd64 process drill](monitoring-overload.md#local-results-2026-12-24). Default activation remains pending in [#149](https://github.com/minlaxz/nekohasekai/issues/149) because the absolute normal memory target is still unmet.
