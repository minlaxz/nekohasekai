# Access the native sing-box API through a private FastAPI client

The [native service](https://sing-box.sagernet.org/en/docs/configuration/service/api/) uses one bearer secret for observation and control. FastAPI will hold that authority and expose only the admin operations needed for [live monitoring and targeted disconnects](0010-live-observations-and-usage.md). A generic RPC proxy or a direct browser connection would give callers unnecessary control over the instance.

## Trust boundary

Keep the listener on the trusted, single-host Docker network, with no published port, Caddy route or official dashboard. Verify isolation from proxy clients, including destinations reached through DNS. Crossing hosts requires TLS. Init will generate and persist a dedicated random 32-byte secret in the shared volume. FastAPI reads it through its read-only mount. Provide explicit rotation and never start the listener without authentication.

Require the Admin credential, restrict browser requests to the dashboard origin and prevent response caching. Retain HTTP Basic for automation without a browser origin. Allow only `GetVersion`, `GetStartedAt`, `SubscribeStatus`, `SubscribeConnections` and, in the control phase, `CloseConnection`.

## Deployment

Pin a tested sing-box release and matching protobuf definitions. One FastAPI worker will use generated Python bindings with `grpc.aio` and share at most one subscription of each kind across all viewers. This bounds the number of upstream subscriptions as administrators open more tabs. Verify the cost under load on the 2 GB VPS before rollout. Normal operation should fit in RAM without relying on swap.

Enable the integration by default with an explicit opt-out. Init will stage a complete temporary copy of the deployed Server config at every boot. An additive fragment alone cannot reliably remove existing settings. Preserve unrelated settings, the persistent files and the working directory used by the SSM cache. Apply management isolation to legacy volumes too.

Validate both configuration and listener startup. A configuration check alone cannot catch a port collision. If the optional service alone prevents startup, warn and run the protected configuration without that listener. Keep the same isolation, logging and transport changes when operators opt out. Surface unrelated server configuration failures.

After validating native monitoring, retire the server-side Clash controller and its UI download. There is no operator dependency on them. Preserve the cache settings and client-side Clash configuration.

Disable multiplexing on the server's managed Shadowsocks inbound after verifying the shipped TCP and UDP-over-TCP profiles. The native API tracks individual streams. An authenticated multiplexed tunnel can survive closing those streams and can potentially carry new ones after access revocation. Independently configured clients that require multiplexing may need to change. Keep termination best effort even with multiplexing disabled.

## Recovery

Generate the credential on first setup or explicit rotation. If an established credential disappears or is malformed, leave the listener off and warn. Rotate atomically and restart sing-box. FastAPI reloads the credential on reconnect, checks API compatibility and rebuilds observations before restoring control. A quiet connection stream can be healthy. Use periodic status and stream errors to distinguish inactivity from an outage.

Support either image upgrade order. Retain immutable references to a tested image pair and back up SQLite before migrating. The previous FastAPI image may not recognize a newer Alembic revision. Test downgrading with the newer image before switching back, including preservation of credentials and usage baselines. An older server image may restore legacy listener and multiplexing settings from the persistent config. Verify these after rollback.
