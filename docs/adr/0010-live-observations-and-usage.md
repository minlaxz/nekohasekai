# Separate live sing-box observations from access and usage accounting

SQLite remains the source of truth for User records. FastAPI will continue to reconcile Shadowsocks access through ssm-api ([ADR 0003](0003-expiry-in-api-not-sing-box.md)). Usage and quota checks will continue to use ssm-api counters adjusted by the SQLite reset baselines ([ADR 0007](0007-per-user-usage-reset.md)).

The native sing-box API will supply live observations and targeted connection control. A missed observation, a service restart or an idle connection makes live data unsuitable for accounting or deciding who has access. A monitoring outage must leave profile delivery, user management, reconciliation and usage resets working independently.

## Last activity

An administrator opening the dashboard should see evidence of recent traffic even if nobody was watching. Keeping a connection subscription open continuously would process every user's connection metadata around the clock. Instead, compare raw ssm-api byte counters once a minute and also use positive byte changes observed during live monitoring. A first sample, a gap, a restart, a counter decrease or a change of identity establishes a fresh baseline. This can miss traffic during an outage. Reset usage changes the accounting baseline only.

Keep one approximate UTC timestamp per User record. Batch updates once a minute and accept losing the latest unflushed observations in a crash. Preserve the timestamp through access changes and usage resets, exclude it from CSV transfers and discard it on deletion. For SSM-only users, keep observations in memory only.

## Consequences

- Show instance metrics and per-user aggregates. FastAPI may use connection IDs and authenticated identities internally. Discard unnecessary connection metadata immediately. Keep raw events, addresses, domains and browsing history from the native API out of dashboard responses, FastAPI logs and persistent storage.
- Active describes access. Open connections can be idle, and background checks can generate traffic. Neither establishes human presence or a device count.
- Match the Shadowsocks inbound and exact authenticated username. Check for mismatches between stored and live credentials. A reused name can also refer to a surviving tunnel. Withhold disputed observations and targeted control until attribution is reliable.
- Manual Disconnect targets one confirmed user's observed connections once and preserves access. The Admin flag protects against manual Disconnect, disable and deletion. Expiry still applies.
- For disable, expiry and deletion, report the stored decision, SSM enforcement and observed termination separately. Preserve revocation when native control fails. Use bounded retries only while the original revocation and identity remain valid. Never close unrelated connections to compensate for incomplete visibility.
- After a FastAPI restart, check for surviving connections belonging to disabled and expired users even if ssm-api has already removed them. Pending retries for deleted users are lost. An unknown username could belong to a legitimate SSM-only user, so it cannot authorize a disconnect.
- For stored users, check credentials and access against the User record as well as ssm-api before serving `/c` or `/help`. Otherwise a delayed removal can allow a revoked user to fetch a profile, and a same-name credential mismatch can expose another user's settings. Preserve the existing SSM-only migration path.
- A successful close request alone cannot prove termination. Check whether the targeted IDs remain visible on the same instance and report any new connections separately. This qualifies the connection guarantee in ADR 0003.
