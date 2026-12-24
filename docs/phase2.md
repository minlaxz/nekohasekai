# Per-user activity qualification

Per-user activity is opt-in while [Phase 2 qualification](https://github.com/minlaxz/nekohasekai/issues/149) is in progress. Use disposable volumes and the [Phase 1 release pair](phase1.md#published-images) as the starting point. The workload and provisional budgets are defined in [#135](https://github.com/minlaxz/nekohasekai/issues/135).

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

## Results

The [earlier amd64 process drill](monitoring-overload.md#local-results-2026-12-24) verified isolation during overload and recovery at 2,000 flows. Its shared host was under memory pressure and used swap. Use the container runs for per-architecture qualification.
