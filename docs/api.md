# API

Base URL: `https://<APP_HOST>`. No public schema: `/docs`, `/redoc` and `/openapi.json` are off. This file is the reference.

Two surfaces:

| Surface | Routes | Auth |
|---|---|---|
| Profile | `GET /c`, `GET /i` | per-user: `j` username + `k` PSK |
| Admin | `POST /ssm/disconnect`, `POST /ssm/create`, `POST /ssm/renew`, `POST /ssm/expiry`, `POST /ssm/log-level`, `POST /ssm/local-loopback`, `POST /ssm/mesh`, `POST /ssm/mesh-routing`, `POST /ssm/warp`, `POST /ssm/admin`, `POST /ssm/reset-usage`, `POST /ssm/reset-all-usage`, `POST /ssm/disable`, `POST /ssm/enable`, `POST /ssm/delete`, `GET /ssm/server/v1/users`, `GET /ssm/status` | HTTP Basic: `APP_ADMIN_USER` (default `admin`) / `APP_ADMIN_PASSWORD` |

Terms (`CONTEXT.md`): a **Managed user** is one Shadowsocks identity; the **PSK** is their password; the **Admin credential** gates every admin route. The PSK is what users hold and what `k` carries; ssm-api itself holds the derived **SSM key** (so the raw ssm-api proxy and stats show `uPSK` in that form, not `k`). **Expiry** ends profile and help access immediately. [Shadowsocks enforcement can lag](users.md#password-expiry-disabled).

## Admin routes

Disconnect takes a JSON body. Other admin POST routes take form-encoded bodies (`application/x-www-form-urlencoded`) and answer in JSON when the request carries `Accept: application/json`. A browser form submit (`Accept: text/html`) gets an HTML page instead. Most errors return JSON with a `message` or `detail` field. Disable and Expiry can also return a structured enforcement report or HTML on a 409 or 502 after saving the access decision.

Open `/ssm/server/v1/users` over HTTPS to sign in to the dashboard. The sign-in form uses the same Admin credential as HTTP Basic. A successful sign-in sets a secure, HTTP-only cookie scoped to `/ssm`. Sessions expire after eight hours. Signing out revokes the session, and changing the configured credential invalidates existing sessions.

API clients continue to use HTTP Basic. An unauthenticated API request receives `401` with `WWW-Authenticate: Basic`. With `Accept: text/html`, protected pages return a sign-in form. An unset `APP_ADMIN_PASSWORD` closes admin access.

Browser-facing origins other than `https://<APP_HOST>` must be listed in `APP_CORS_ORIGINS` (comma-separated) or the browser blocks the call before it reaches auth.

### Create a Managed user

```
POST /ssm/create
username=<name>
months=<0..6>        # optional, default 0
```

`username`: 1 to 32 characters, letters, digits, `-`, `_`; must start with a letter or digit. The PSK is generated server-side. `months`: whole calendar months of access; the 3-day Trial period is added on top, so `0` is trial only. `expires_at` is ISO 8601, UTC.

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' https://$APP_HOST/ssm/create
```

```json
{
  "username": "alice",
  "uPSK": "k3j9x0q2m8n1p5r7t4w6==",
  "expires_at": "2026-10-08T12:00:00+00:00",
  "import_url": "https://vpn.example/i?j=alice&k=k3j9x0q2m8n1p5r7t4w6==",
  "config_url": "https://vpn.example/c?j=alice&k=k3j9x0q2m8n1p5r7t4w6=="
}
```

| Status | Meaning |
|---|---|
| 200 | Created. Takes effect immediately, no sing-box restart. |
| 400 | Username fails the rule above, or `months` outside 0 to 6. |
| 409 | Username already exists. To rotate a PSK: delete, then create. |
| 502 | ssm-api unreachable. |

Hand `import_url` to the user. Opening it on a device with sing-box installed imports the profile.

### Renew a Managed user

```
POST /ssm/renew
username=<name>
months=<1..6>
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' -d 'months=1' https://$APP_HOST/ssm/renew
```

`200 {"username": "alice", "expires_at": "..."}`. Expiry moves forward by `months` calendar months from the current Expiry, or from now if the user is already expired or has none. No Trial period. An Expired user is back in ssm-api before the response returns, with the same PSK, so devices reconnect without re-importing. `400` bad `months`, `404` if the name has no User record.

### Set a Managed user's Expiry

```
POST /ssm/expiry
username=<name>
expires_at=<ISO 8601 | empty>
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' -d 'expires_at=2026-12-31T00:00' https://$APP_HOST/ssm/expiry
```

Use the dashboard origin for browser requests. HTTP Basic automation can omit Origin. Include the directory's `identity_ref` to reject a replaced user. The API treats a missing time zone as UTC. An invalid instant returns 400 and a missing User record returns 404.

A future instant returns `200 {"username": "alice", "expires_at": "2026-12-31T00:00:00+00:00"}`. An empty value removes Expiry and returns `"expires_at": null`. Both redirect browser forms to the overview and restore access with the same PSK unless the user is Disabled.

An instant at or before the current time applies immediately, even to an admin. The browser shows an enforcement report. JSON includes the stored Expiry and the same [authentication and termination results as disable](#disable-or-enable-a-managed-user).

```json
{"username":"alice","expires_at":"2020-01-01T00:00:00+00:00","disabled":false,"authentication":"removed","termination":{"result":"gone","targets":1,"remaining":0,"new":0}}
```

When offered, post `username` and `retry` to `/ssm/expiry` to check that decision again. A retry cannot overwrite a later renewal. A superseded retry returns 409. For scheduled Expiry and startup checks, see the [application logs](upgrade.md#test-manual-disconnect).

### Set a Managed user's Mesh key

```
POST /ssm/mesh
username=<name>
ts_auth_key=<headscale pre-auth key | empty>
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' --data-urlencode 'ts_auth_key=<key>' \
  https://$APP_HOST/ssm/mesh
```

`200 {"username": "alice", "ts_auth_key": "<key>"}`. Spaces at the ends are trimmed; empty clears the Mesh key (`null`). The check is loose because headscale's key format changes between versions: only whitespace inside the key is refused. Key changes preserve all routing defaults. Clearing the key does not revoke enrolled devices in Headscale. Without a key, a fetch with inherited or explicit aliases returns `400`. Restore the key, remove the saved aliases, or append `&ts.via=` for one fetch without Mesh. Admin entries allowed. A browser form submit (the stats page has one per row with a User record) is answered with `303` to `/ssm/server/v1/users`. `400` whitespace inside the key, `404` if the name has no User record.

### Set a Managed user's Mesh routing defaults

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' -d 'ts.accept_routes=true' \
  -d 'ts.advertise_routes=192.168.1.0/24,fd00::/64' \
  -d 'ts.via=2,192.168.0.101,10.254.2.101' \
  -d 'ts.via=3,192.168.0.101,10.254.3.101' \
  https://$APP_HOST/ssm/mesh-routing
```

`POST /ssm/mesh-routing` replaces all routing defaults for one user. Submit one `ts.via` field per alias in the desired order. Omit `ts.via` to clear all saved aliases. Each submitted row must be complete. Omitted switches become `false`, blank switches are invalid and omitted text fields become empty. Sending only `username` resets routing. Hostname, ephemeral mode and exit node LAN access remain device-specific.

Aliases require `ts.accept_routes=true` and an empty `ts.exit_node`. The server checks [alias and route conflicts](#mesh-options) when saving and again after applying device overrides. You can prepare defaults without a Mesh key. They remain inactive until you set one, and inheriting aliases without a key returns HTTP 400.

A successful JSON response includes the saved rows in order.

```json
{
  "username": "alice",
  "accept_routes": true,
  "advertise_routes": ["192.168.1.0/24", "fd00::/64"],
  "advertise_exit_node": false,
  "exit_node": "",
  "via": ["2,192.168.0.101,10.254.2.101", "3,192.168.0.101,10.254.3.101"]
}
```

HTML submissions redirect to the dashboard with `303`. Invalid input returns `400` and leaves every saved field unchanged. The JSON error includes `message` and `field`. For an invalid alias, `field` is `ts.via` and `row` is its one-based position. A missing user returns `404`.

### Set a Managed user's WARP key

```
POST /ssm/warp
username=<name>
warp_key=<base64 WireGuard private key | empty>
warp_ipv6=<IPv6 address, bare or /128 | empty>
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' --data-urlencode 'warp_key=<PrivateKey>' -d 'warp_ipv6=2606:4700:110:8000::1' \
  https://$APP_HOST/ssm/warp
```

`200 {"username": "alice", "warp_key": "<PrivateKey>", "warp_ipv6": "2606:4700:110:8000::1/128"}`. Both or neither: both empty clears the WARP key (`null`, `null`). `warp_key` must be base64 of exactly 32 bytes; `warp_ipv6` must be an IPv6 address, stored with `/128` added when bare. The user's next Profile config fetch uses it; no restart. Admin entries allowed. A browser form submit (the stats page has one per row with a User record) is answered with `303` to `/ssm/server/v1/users`. `400` only one of the two, bad key, bad address or a prefix other than `/128`; `404` if the name has no User record.

### Set local loopback

```
POST /ssm/local-loopback
username=alice
local_loopback=true|false
```

The response is `200 {"username": "alice", "local_loopback": true}` or a `303` redirect to the dashboard. When enabled, the next profile fetch sets `loopback_address` to `10.7.0.1` on the client TUN inbound. [Local loopback](users.md#local-loopback) defaults to off. The API omits the field when off.

### Set or clear the client log level

```
POST /ssm/log-level
username=<name>
log_level=fatal|error|warn|info|debug|trace|<empty>
```

The response is `200 {"username": "alice", "log_level": "info"}` or a `303` redirect to the dashboard. An empty value clears the setting and returns `null` for the level. The next profile fetch uses the deployment default. Invalid levels return `400` and a missing User record returns `404`.

### Set or clear the Admin flag

```
POST /ssm/admin
username=<name>
admin=true|false
```

The response is `200 {"username": "alice", "admin": true}` or a `303` redirect to the dashboard. Repeating the same request leaves the flag unchanged. The API returns `404` for a missing User record and `400` for an invalid flag or an attempt to promote a Disabled user.

The flag controls Full mode and the DNS Detour selector on the next Profile config fetch. While set, it blocks manual Disconnect, disable and delete. Expiry and quota still apply. Dashboard access always requires the separate Admin credential.

### Disable or enable a Managed user

```
POST /ssm/disable
POST /ssm/enable
username=<name>
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' https://$APP_HOST/ssm/disable
```

Browser requests to disable must come from the dashboard origin, even with HTTP Basic. Automation can omit Origin. Disable saves the decision before reconciling SSM. The User record, PSK and Expiry are kept. Renewal leaves the user disabled. A browser form shows each outcome separately. A JSON client receives a report like this one.

```json
{"username":"alice","disabled":true,"authentication":"removed","termination":{"result":"gone","targets":2,"remaining":0,"new":0}}
```

- `removed` (200) means the API verified that SSM no longer lists this user. With [connection control enabled](upgrade.md#test-manual-disconnect), it then checks for surviving connections even without a dashboard viewer. See [Disconnect results](#disconnect-user) for the termination counts. The HTTP status describes authentication enforcement. Termination can still be `unavailable` or `unverified`.
- `pending` (502) means SSM still lists the user. `uncertain` (502) means the API could not verify removal. `mismatch` (409) means the live credentials disagree. In all three cases the saved decision stands and termination is `not_attempted`. A cached profile may still authenticate. Check disputed credentials before retrying.
- Include the directory's `identity_ref` to reject a replaced account. Unknown users return 404 and the Admin flag blocks disable with 403.

When the report contains `retry`, post its opaque value as a form field with the username to retry that disable decision. The browser's **Retry enforcement** form does this automatically. A superseded retry returns 409. Sending a fresh disable without `retry` can disable a restored user again. If the report includes `superseded: true`, a later change occurred while termination was in progress. Check the directory for the current policy.

Automatic close attempts can retry after about 5, 15 and 60 seconds. At most 200 users can be awaiting retries at once. An ordinary sweep does not restart an exhausted sequence. FastAPI skips automatic retries when it cannot identify the original sing-box instance from its start time or boot checkpoint. Manual Disconnect never schedules retries.

Enable returns `200 {"username":"alice","disabled":false}` or redirects the browser to the overview. It restores the same PSK unless the user is Expired.

### Delete a Managed user

```
POST /ssm/delete
username=<name>
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -d 'username=alice' https://$APP_HOST/ssm/delete
```

Include the directory's `identity_ref` to reject a stale request. Browser requests must come from the dashboard origin. The browser shows a report even after the row disappears. A successful request returns 200 with the deleted name, the SSM outcome and a separate [termination result](#disconnect-user).

```json
{"deleted":"alice","authentication":"removed","termination":{"result":"gone","targets":1,"remaining":0,"new":0}}
```

Deletion works for stored and SSM-only users. FastAPI verifies removal from SSM before discarding the User record, Usage baseline and Last activity. A new account can immediately reuse the name. If SSM still lists the user (`pending`) or removal cannot be verified (`uncertain`), the response is 502 with `deleted: null` and `termination.result: "not_attempted"`. The User record is kept. Check the current directory before submitting another deletion. The Admin flag blocks deletion with 403, unknown users return 404 and stale references or disputed credentials return 409.

With [connection control enabled](upgrade.md#test-manual-disconnect), FastAPI tries to end surviving connections for the original identity. A successful deletion stands even if termination is unavailable or unverified. Ambiguous ownership yields `stale`. Only IDs from the initial complete observation qualify for the bounded automatic retries. FastAPI stops retrying if the name is reused or sing-box changes instance. Without that first observation there is no safe target to retry. If reuse interrupts the request, the report includes `superseded: true`. Restarting FastAPI discards pending deletion retries. An unknown name never triggers a close.

### User export

```
GET /ssm/export
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -o users.csv https://$APP_HOST/ssm/export
```

`200` downloads `users.csv` with `Cache-Control: no-store`. The first row is always the same seven columns.

```csv
name,password,admin,expires_at,disabled,warp_key,warp_ipv6
```

Each User record has one row, sorted by name. Booleans are `true` or `false`. An empty cell means unset. The file contains **PSKs and WARP keys in plain text**. It omits client log levels, local loopback settings, Last fetch, Last activity, Mesh keys and all Mesh routing defaults, including IPv4 host aliases. [Back up the database](upgrade.md#csv-compatibility-and-backups) to keep those settings.

### User import

```
POST /ssm/import
file=<CSV in the export shape>   (multipart/form-data)
```

```sh
curl -u admin:$APP_ADMIN_PASSWORD -H 'Accept: application/json' \
  -F 'file=@users.csv' https://$APP_HOST/ssm/import
```

Use the seven [User export](#user-export) fields shown in [example-users.csv](../example-users.csv). Even blank Mesh columns reject the entire file with HTTP 400 before the store or ssm-api changes. Each appears in the response, for example `{"detail":["row 1: remove Mesh column 'ts_auth_key'","row 1: remove Mesh column 'ts_via'"]}`. [Remove the obsolete columns](upgrade.md#csv-compatibility-and-backups) and retry. Imported users start without Mesh settings. Set them separately with authenticated `POST /ssm/mesh` and `POST /ssm/mesh-routing`.

`200 {"added": ["alice", "bob"]}`. Add-only and all-or-nothing. Every row is checked first: unknown, missing or repeated column, wrong number of cells, bad username, bad PSK, bad `expires_at`, `admin` / `disabled` not `true`, `false` or empty, a WARP key that `/ssm/warp` would reject, a name or PSK that repeats an earlier row or already exists in the store. Any failure adds nothing and returns `400 {"detail": ["row 2: bad username '-x'", "row 4: name 'alice' already exists"]}` with every bad row (the header is row 1). On success all rows are added in one transaction, and live users are in ssm-api before the response returns; Expired and Disabled users stay out. A browser form submit (the stats page has one) is answered with `303` to `/ssm/server/v1/users`. To change an existing user through import, delete them first.

Import can adopt an existing SSM-only account. With the same username and a different key, the record is saved but reconciliation leaves the live account untouched, even for an expired or disabled row. Check the directory for **Identity mismatch** after importing.

A row with both `admin=true` and `disabled=true` rejects the entire import. For a legacy record with both flags, enable the user or remove the Admin flag before exporting it for reimport.

### Live sing-box status

`GET /ssm/status` returns the latest instance sample with `Cache-Control: no-store`. Browser reads require the dashboard origin even if `APP_CORS_ORIGINS` lists other origins. HTTP Basic clients can omit the browser origin.

```json
{"availability":"Live","observed_at":"2026-12-24T12:01:02Z","open_connections":7,"memory_bytes":52428800,"uptime_seconds":75,"upload_bytes_per_second":512.0,"download_bytes_per_second":2048.0,"user_connections":{"availability":"Disabled","complete":false,"observed_at":null,"counts":{},"rates":{},"last_activity":{},"traffic_after_revocation":[],"disconnect_tokens":{}}}
```

Open connections counts tracked inbound connections, including packet flows. Memory is the Linux process RSS. Uptime starts when sing-box attaches the service. Missing readings are `null`. The UTC timestamp identifies the last successful observation and stays `null` until the first sample.

Upload and download are bytes per second from the client's perspective. The worker divides the change in each native byte total by elapsed monotonic time. A gap over three seconds, a new subscription or instance, missing traffic or a decrease in either total resets both rates to `null` until two consecutive valid readings are available. Zero means a measured idle direction.

The overview polls every two seconds while visible. **Pause updates** freezes the display. Resuming fetches the latest observation immediately. Each tab keeps only the last 60 seconds of samples, leaves gaps for missed observations and starts empty on reload.

The first read starts one shared two-second subscription when [monitoring is enabled](upgrade.md#private-native-api). The worker stops monitoring 30 seconds after the last read. The browser can keep polling through failures. Only `Live` responses include measurements. Other states keep the last successful `observed_at` and clear all measurements to `null`.

| `availability` | Meaning |
| --- | --- |
| `Disabled` | The operator left monitoring off. |
| `Connecting` | The worker is waiting for its first sample. |
| `Live` | A recent sample is available. |
| `Stale` | Six seconds have passed without an expected frame. |
| `Unavailable` | The stream ended, the service could not be reached or no frame arrived for 30 seconds. |
| `Incompatible` | The peer reports an unsupported API version or lacks a required RPC. |
| `Misconfigured` | Check the native service settings, credential file, ownership and permissions. The listener may have rejected the credential. |

Known failures appear immediately. The worker retries transient failures with jittered exponential delays from about one second to 30 seconds. Configuration and compatibility errors retry every 48–60 seconds. Each attempt rereads the credential, checks API version 4 and calls `GetStartedAt` and `SubscribeStatus` before publishing live data. FastAPI logs the numeric core and API versions when they change. A native outage leaves Cumulative sessions from ssm-api, Usage and access decisions unchanged.

### Open connections by user

When per-user activity is enabled, the same status response includes a separate observation for the directory. This `user_connections` value shows one open flow, a verified zero and a count withheld because attribution is uncertain. [Phase 2 configuration](phase2.md#activate-and-verify)

```json
{
  "availability": "Live",
  "complete": true,
  "observed_at": "2026-12-24T12:01:04Z",
  "counts": {"ref1": 1, "ref2": 0, "ref3": null},
  "rates": {
    "ref1": {"upload_bytes_per_second": 512.0, "download_bytes_per_second": 2048.0},
    "ref2": {"upload_bytes_per_second": 0.0, "download_bytes_per_second": 0.0},
    "ref3": null
  },
  "last_activity": {"ref1": "2026-12-24T12:01:03Z"},
  "traffic_after_revocation": ["ref1"],
  "disconnect_tokens": {}
}
```

Keys are opaque `identity_ref` values from the directory, abbreviated here. Ignore missing references and refresh the directory after an account change. A dash means no trustworthy count. Counts require the managed Shadowsocks inbound, an exact username and an undisputed identity. SSM-only users qualify. Disabled and expired users can retain open flows after removal from SSM. An idle flow counts. Opening a connection says nothing about human presence, device count or Last fetch.

Visible tabs share one connection subscription. FastAPI waits up to five seconds for a complete reset on each connection, excludes closed history and discards the old set on failure. Every two seconds it verifies the instance start time and rechecks SSM membership independently of the status stream. No connection events are required while idle. The timestamp records the latest successful check. Outside `Live`, counts, rates and revocation warnings are empty. Pausing or leaving the dashboard also stops these reads after the shared 30-second grace period.

When the [collector limits](monitoring-overload.md) are exceeded, the directory reports `Unavailable` and then `Connecting` while it rebuilds. Instance status can stay live. Treat `complete: false` or a missing flag as unsafe for control. If a final byte count is missing, the directory shows **Incomplete**. It keeps the known open count and withholds the affected speed. A complete observation still requires fresh instance and identity checks before a Disconnect.

`rates` gives approximate client upload and download bytes per second, including final increments where available. `null` means a trusted interval is unavailable. `last_activity` includes timestamps observed since FastAPI started and can advance from background SSM samples during a native outage. The directory read also includes timestamps persisted before startup. `traffic_after_revocation` lists users with bytes observed during their current revocation on the current connection subscription.

FastAPI tracks open IDs, authenticated names and byte baselines in memory. It discards destination, address and process data. Only aggregates reach the browser. See [upstream retention](phase1.md) for sing-box's own buffers. These observations never change Usage, quota or Access.

### Disconnect user

[Connection control](phase3.md) defaults to on with a compatible, restricted proxy and both monitoring features enabled. The manual API action leaves Access, credentials, settings, Usage and quota unchanged. An authorized user can reconnect immediately. Admin-marked users are protected. An unambiguous SSM-only user is eligible.

Use the Admin credential and the dashboard origin for browser actions. Basic automation can omit Origin. Read the username and `identity_ref` from the directory and the corresponding count and single-use `disconnect_tokens[identity_ref]` from the same live, complete `GET /ssm/status` observation. The map is empty when control is disabled. Send only these three JSON fields to `POST /ssm/disconnect`. The response uses `Cache-Control: no-store`.

```json
{"username":"alice","identity_ref":"ref1","token":"opaque-confirmation"}
```

The worker rejects changed identities, changed targets, replays and observations six seconds old or older. It admits one operation at a time without a waiting list, with at most eight concurrent closes. Each unary native call has two seconds. Initial checks and verification each have up to five seconds within ten seconds total.

| Result | Meaning |
| --- | --- |
| `no_targets` | No open connections were observed for this user. |
| `gone` | All original targets were absent at verification. |
| `partial` or `failed` | Some or all original targets remained open. |
| `unverified` | A close was attempted but the worker could not verify the outcome. |
| `unavailable` (503) | Control is disabled or unreachable. |
| `stale` (409), `protected` (403), `busy` (429) | The worker rejected the action. |

`targets` counts the original set. `remaining` counts original connections still observed and `new` counts other connections observed for that identity. Both are null without verification. No automatic retry follows a manual action. Check the latest observation and confirm again to target a new set.

### Traffic stats

The dashboard administrator can select **Reset usage** on any live user's row, including an admin entry. The confirmation names the user. The dashboard and quota check then count uploaded and downloaded bytes from that reset. Active connections keep transferring and their subsequent bytes count immediately.

`POST /ssm/reset-usage` takes the form field `username`. It returns `200 {"username": "alice"}` for a JSON client or redirects a browser to the stats page with `303`. An unknown, expired, or disabled username returns `404`. An unavailable ssm-api returns `502`.

`POST /ssm/reset-all-usage` accepts an optional `directory_ref` from the dashboard. It returns `409` if the directory has changed. It applies the same reset to every live user with counters, including admins and users awaiting import. It skips disabled, expired and disputed users. The API takes one traffic snapshot and saves all resets in one transaction. It returns the number of users reset, for example `200 {"reset": 3}`, or redirects a browser to the dashboard with `303`. If ssm-api is unavailable, the request returns `502` and usage stays unchanged.

```
GET /ssm/server/v1/users
```

`{"users": [...]}` sorted by download bytes, descending. Each entry includes the user’s upload and download bytes since their last reset, other ssm-api traffic counters, and their `uPSK`, `expires_at` (`null` = never), `expired` and `disabled`. The HTML overview summarizes traffic, sessions and access. Select a traffic bar or expand a user to inspect the counters and PSK, edit expiry, keys and Mesh routing, or manage access. Mesh and WARP keys are masked. The directory also offers CSV import and export. Stored users absent from ssm-api appear without traffic fields.

`last_fetch` is the UTC time of the last successful Profile config delivery. `last_activity` is the approximate UTC observation time of the latest trustworthy increase in proxy bytes from the native stream or raw SSM counters. FastAPI samples SSM every 60 seconds independently of dashboard requests and persists timestamps only for stored users. Both fields are `null` when a timestamp is unavailable. Last activity is on by default and is available to same-origin browsers and HTTP Basic automation without an Origin header. [Last activity](users.md#last-activity)

The `identity` field distinguishes **Matched**, **SSM-only**, **Missing from SSM** (expected live), **Inactive** (absent as intended) and **Identity mismatch**. Matching uses the exact username and derived SSM key. A mismatch hides both credentials and traffic in the directory. Access changes, deletion and individual resets return `409` for disputed live identities. Check the original credentials and resolve the conflict explicitly. The API never rotates a conflicting key or removes that live user during a sweep. CSV export remains a plaintext backup of stored records.

For a delayed single-user action, send the row’s opaque `identity_ref` form field along with the username. Dashboard forms do this automatically. After deletion and recreation or adoption of an SSM-only user, stale references return `409`. Refresh the directory and confirm the target again. A name-only API request targets the current identity when the operation begins. The dashboard also binds Reset all usage to the displayed directory.

Names can be reused immediately. A row with `ambiguous: true` may have tunnels belonging to a previous identity. Do not attribute those connections to the current user. The warning survives API restarts and elapsed time. A later sing-box boot recorded by Init and a successful SSM read clear the warning if credentials agree. Usage still comes from SSM counters.

## Profile routes

No admin credential. Identity is the `j`/`k` pair from the create response.

Both `/c` and `/help` check the live SSM credential and Usage before rendering and again before delivery. Usage at the quota is allowed. Stored users must also have matching credentials in SQLite and be enabled and unexpired, even while SSM removal is pending. If the record changes ownership during rendering, retry with a fresh request. SSM-only users awaiting import can fetch without Mesh, WARP, Full mode or the DNS Detour selector.

Failed authorization, including an SSM outage, returns a generic HTTP 400 for `/c` and the usual HTTP 404 for `/help`. Only a successful `/c` delivery updates Last fetch on a stored record.

- `GET /c?j=<name>&k=<psk>` returns the full sing-box Profile config as JSON. The API checks `k` against ssm-api. Append optional settings to this URL.
- `GET /i?j=<name>&k=<psk>` returns an HTML page with a `sing-box://import-remote-profile` link to `/c`. It forwards only `j` and `k` and links to `/help`.
- `GET /help?j=<name>&k=<psk>` lists each `/c` parameter and its default. A wrong pair gets the same 404 as an unknown path. Add new parameters here and in `api/templates/help.html`. The test in `api/tests/test_help.py` checks coverage.

### Profile options

| Parameter | Meaning |
| --- | --- |
| `ll` | A nonempty client log level overrides the saved user setting. Users without a saved level inherit `APP_DEFAULT_LOG_LEVEL`, then the client template. |
| `dh`, `dn`, `dp` | DoH host or IP, TLS server name when using an IP, and path prefix. The API appends the username to the path. |
| `dr`, `dd`, `df` | Resolver IP, resolver detour and final DNS server |
| `r4` | User rule set URL. Only `domain_suffix`, `domain_keyword` and `domain_regex` are supported. A bad or unreachable file fails the request. |
| `r6` | WARP rule set URL in the same format as `r4`. Enables WARP for users with a WARP key. Ignored without a key. |
| `rr.ip_cidr` | User IP list of comma-separated bare IPv4 addresses, each proxied in Partial mode as a `/32`. A prefix length, IPv6 or any other `rr.*` field returns HTTP 400. |
| `rd` | Download remote rule sets through the `proxy` HTTP client (default) or `direct`. The `proxy` client uses the `shadowsocks-uot` outbound. Try `direct` if a download fails. |

The old `r` parameter returns HTTP 400 because it was renamed to `r4`. The API ignores `dv`, `p` and `v`.

### Mesh options

Follow the [Mesh routing walkthrough](mesh-routing.md) to choose options for each device, from a peer connection to two LANs with identical addresses.

These options configure the [sing-box Tailscale endpoint](https://sing-box.sagernet.org/en/docs/configuration/endpoint/tailscale/) and client rules for one Profile config. Without a [Mesh key](users.md#mesh-key), a nonempty `ts.via` returns HTTP 400 and other valid options have no effect. The API keeps the key and control URL under server control.

The table shows initial defaults. [Saved routing defaults](#set-a-managed-users-mesh-routing-defaults) apply when a parameter is missing. An explicit `false`, `ts.exit_node=` or `ts.advertise_routes=` clears that setting for this fetch. Choosing an exit node in the URL turns off saved exit-node advertising for that device. Advertising one in the URL overrides a saved exit node.

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `ts.ephemeral` | boolean | `false` | Register a temporary device that the Mesh can remove after it goes offline. |
| `ts.hostname` | string | Username | Request this device name on the Mesh. |
| `ts.accept_routes` | boolean | `false` | Use subnets advertised by other Mesh devices. |
| `ts.via` | string array | `[]` | Repeat once per IPv4 host alias. Supply one complete `Site ID,real IPv4,alias IPv4` tuple per occurrence. |
| `ts.exit_node` | string | Omitted | Send device traffic through this exit node by name or IP. |
| `ts.exit_node_allow_lan_access` | boolean | `false` | With an exit node, send remaining private IPs directly, including private networks beyond the local LAN. |
| `ts.advertise_routes` | string array | `[]` | Offer these IPv4 or IPv6 subnets to other Mesh devices. |
| `ts.advertise_exit_node` | boolean | `false` | Offer this device as an exit node. |

Use `true` or `false` for switches. Repeat `ts.advertise_routes` or separate CIDRs with commas. The API clears host bits so Tailscale accepts the network prefixes. For example, the second URL produces `"advertise_routes": ["192.168.1.0/24", "10.0.0.0/8"]`.

```text
/c?j=alice&k=<psk>&ts.hostname=laptop&ts.accept_routes=true&ts.exit_node=gateway&ts.exit_node_allow_lan_access=true
/c?j=alice&k=<psk>&ts.advertise_routes=192.168.1.1/24,10.0.0.0/8
```

Unknown `ts.*` names, invalid booleans or CIDRs, and advertising a default route (`/0`) return HTTP 400. Use `ts.advertise_exit_node=true` to advertise default routes. Selecting and advertising an exit node together also returns HTTP 400.

**IPv4 host aliases.** Append the following to the calling device’s URL to reach two copies of `192.168.0.101` through TUN or the mixed proxy.

```text
&ts.accept_routes=true&ts.via=2,192.168.0.101,10.254.2.101&ts.via=3,192.168.0.101,10.254.3.101
```

Dial `10.254.2.101` for Site 2 or `10.254.3.101` for Site 3, using the original service port. The real IP keeps its usual routing.

- Omit `ts.via` to inherit the saved aliases on existing import links. The authenticated Help page shows them. One or more mappings replace the entire list in request order for this fetch.
- Use exactly one `ts.via=` to clear the list for this fetch. Repeated empty values and mixtures of empty and nonempty values are invalid.
- A bad row or conflicting setting rejects the entire request with HTTP 400. The error identifies the row and field or the conflict. No profile options are saved. Only successful deliveries update Last fetch.

Use a decimal Site ID from 0 through 65535 and bare RFC 1918 addresses. Each alias must be unique and differ from every real IPv4 in the list. Multiple aliases may reach one destination. A site may have multiple real hosts. The API rejects conflicts with the TUN subnet, WARP interface address, `rr.ip_cidr` or the device’s own advertised networks. Check the device’s local LAN and other peers’ routes for conflicts before assigning aliases. The API cannot see them. A mapping requires a Mesh key, enabled `ts.accept_routes` (saved or explicit) and no selected exit node. Use `ts.exit_node=` to clear a saved selection for this fetch. The device may advertise itself as an exit node.

[Configure the remote router](mesh-routing.md#4-keep-both-printers-reachable) to advertise the encoded destination, approve the route and grant access to the service port. Mesh IPv6 is required even with IPv4-only TUN. The API cannot verify route availability. Only literal TCP and UDP connections to the alias use the private lookup. Proxy hostnames retain ordinary routing. Captured alias requests use the original port through Mesh or fail, including when the route disappears.

**Routing priority.** Alias port 53 is rejected before DNS interception. The existing Mesh range (`100.64.0.0/10`), ordinary DNS handling and explicit blocks (including TCP 853 and 5222) precede the alias mapping, which runs before general Mesh routing. For TUN and mixed proxy traffic, Mesh peers and accepted routes take priority, followed by the optional private IP bypass and then the selected exit node. The exit node takes precedence over Tor, WARP, Myanmar direct and Full or Partial mode rules. Advertising alone leaves this device’s routing unchanged. IPv6 capture and AAAA responses still follow the [existing WARP and DNS settings](users.md#profile-dns).

For LAN access through SOCKS or HTTP, supply a private IP address. Names passed to the proxy stay on Mesh because a name can resolve to both public and private addresses. This prevents a public connection from bypassing the exit node.

## Integration flow

1. Admin frontend calls `POST /ssm/create` with the Admin credential.
2. Show or send `import_url` to the end user.
3. The user's sing-box fetches `/c` through that link; nothing else to do.
4. Access ends at `expires_at` on its own; the user keeps the same link. To extend by months: `POST /ssm/renew`; to set an exact date or clear it: `POST /ssm/expiry`.
5. To revoke for good: `POST /ssm/delete`.
