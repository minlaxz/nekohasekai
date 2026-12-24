# Per-user monitoring under load

The [Phase 2 preview](api.md#open-connections-by-user) shares one connection stream across visible tabs. The limits protect FastAPI and leave the proxy free to accept more connections. They do not limit the number of proxy users or transfers.

| Limit | Reason |
| --- | --- |
| 2,000 open managed flows | Covers the [stress workload](https://github.com/minlaxz/nekohasekai/issues/135) and four times the normal count. |
| 3,000 entries per reset | The pinned service can append 1,000 recently closed entries marked NEW. They consume space but contribute no open connections or fresh traffic. |
| 1 MiB per incoming RPC message | Reject oversized messages in gRPC before decoding. Variable native metadata can hit this limit before the entry cap. |
| 4,096 events and 2 MiB of protobuf data between publications | Allows a full tick of 2,000 updates plus 1,000 closes and replacements. Charge duplicates, history and replacement resets. Empty frames cost one event. |
| 64 characters per ID, 256 per tracked username, 4,096 pending names | Bounds retained strings and pending ownership checks across retries. The server uses UUIDs and the dashboard accepts names up to 32 characters. |

FastAPI reads one message at a time with transport flow control and no application queue. It clears decoded messages after processing. Only two successive sets of recently closed IDs are needed for deduplication. The event budget also bounds temporary byte changes while publication waits. Pending names survive a failed read to guard against immediate reuse until SSM resolution or evidence of a later boot.

If a frame is rejected, FastAPI cannot safely enumerate every possible previous owner. Until a successful rebuild, a new name admitted through creation or import without an existing SSM identity receives the same ambiguity protection as a reused name. An established ambiguity warning requires a verified later boot to clear. Other users can recover on the same boot.

A broken stream, malformed reset, exceeded limit or failed verification invalidates the user snapshot. FastAPI discards the window and waits for a new complete reset. Transient retries use 80–100% of 1, 2, 4, 8, 16 and then 30 seconds. A brief successful reset cannot restart the sequence. Six seconds of observations restores the initial delay. Membership and instance checks share a two-second deadline per publication. Neither network read holds the Usage lock. Changes in membership or boot during verification invalidate the read. The status stream and background Last activity checks run independently.

## Reproduce the checks

Run `python -m pytest -q tests/test_status.py` from `api/`. The loopback native peer exercises the exact reset boundary with 1,000 closed rows, invalid frames, 2,048 short flows followed by an extra event, five simultaneous readers, a delayed SSM read, repeated overload and a restart. Check for empty counts and rates while unavailable, a retained observation time and no inherited speed on recovery.

Run the [Phase 2 qualification workflow](phase2.md#run-the-checks) for the isolated running check on both supported architectures. It uses disposable volumes and the loopback echo and TLS fixtures. The normal comparison uses the same candidate images and toggles `SING_BOX_USER_ACTIVITY_ENABLED`. It loads the HTML directory before the first poll. Each connected user sends and receives 1 KiB per second. Viewers poll every two seconds.

1. Use 50 stored users, 15 connected, 500 flows and one viewer. The qualification workflow measures idle for 70 seconds to include background sampling, then runs three 20-second windows. Replace 50 flows per second without viewers, open the dashboard at steady load and reconnect all 500 twice with the viewer still polling.
2. Use 200 stored users, 50 connected, 2,000 flows and five viewers for 20 seconds. Both fixtures also retain the idle SSM-only migration user. Check that per-user counts sum to the instance count.
3. Keep the transfers running and open a 2,001st flow through the first profile. Hold it for 10 seconds. Check for live instance status and empty user counts. With a 20,000-byte quota, check that the first profile is refused, reset its Usage, disable and re-enable an idle user and verify removal and restoration directly in SSM. Fetch the first profile again.
4. Close only the extra flow. Wait for a complete observation of all 2,000 flows, record recovery time and check that the original transfers still echo for the next 18 seconds.

## Local results, 2026-12-24

Linux amd64, sing-box 1.14.2, Python 3.12 and one Uvicorn worker on a shared host with 1.9 GiB usable RAM and 2 GiB swap. The services, client and load generator ran directly on this host. Values are sampled process peaks from Linux `/proc`, CPU as a percentage of one core over each window and nearest-rank authenticated snapshot p95. Each pair lists sing-box first and FastAPI second.

| Window | Peak RSS MiB | Peak swap MiB | CPU % | p95 ms |
| --- | ---: | ---: | ---: | ---: |
| Idle, preview off | 52.80 / 94.73 | 0 / 0 | 0 / 0.20 | — |
| Idle, preview on | 53.64 / 95.46 | 0 / 0 | 0 / 0.20 | — |
| Churn, off | 195.51 / 94.73 | 2.62 / 15.32 | 8.15 / 0.20 | — |
| Churn, on | 208.79 / 95.46 | 0 / 0 | 8.50 / 0.15 | — |
| Active, off | 206.21 / 91.72 | 3.19 / 2.23 | 0.25 / 0.40 | 9.60 |
| Active, on | 212.79 / 98.98 | 0.05 / 0.67 | 0.35 / 1.15 | 10.63 |
| Reconnect, off | 281.89 / 90.08 | 7.60 / 40.95 | 7.80 / 0.30 | 6.75 |
| Reconnect, on | 278.36 / 96.35 | 3.26 / 27.57 | 8.25 / 2.50 | 11.06 |
| Stress, on | 247.38 / 60.21 | 27.21 / 37.34 | 0.75 / 1.65 | 124.87 |
| Overload, on | 222.28 / 58.59 | 64.33 / 39.81 | 0.70 / 0.90 | 24.84 |
| Recovery, on | 191.79 / 61.28 | 223.96 / 40.30 | 0.72 / 1.89 | 50.87 |

Transfers echoed throughout. At 2,001 the instance stayed live while user detail became unavailable. Quota denial, reset, reconciliation and subsequent profile delivery all passed. The next complete snapshot restored the sum to 2,000. All sampled p95 values were below 200 ms.

The host already used over 1 GiB of swap. Normal operation missed the no-swap goal and the server exceeded 110 MiB with either setting. Churn increased server RSS by 13.28 MiB against a provisional 10 MiB incremental budget. Peak anonymous resident memory in that window rose by 3.32 MiB. File residency, swapping and proxy allocation during turnover affect the comparison. See the [earlier heap investigation](phase1.md#memory-investigation). These short process measurements cannot establish container budgets or qualify either architecture for rollout. Keep the preview opt-in and repeat with isolated cgroups before release.
