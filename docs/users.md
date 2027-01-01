# Users

Each User record holds `name`, `password` (the PSK), `admin`, local loopback setting, optional client log level, Expiry, Disabled flag, Mesh key, Mesh routing defaults and WARP key. [Back up the SQLite store](upgrade.md#csv-compatibility-and-backups) at `./data/users.db` to preserve all settings.

**Import or export CSV** transfers [seven fields](api.md#user-export), including PSKs and WARP keys in plain text. It excludes client log levels, local loopback settings, Mesh settings, Last fetch and Last activity. Remove Mesh columns from older files before import. After import, expand each user and use **Set Mesh key** and **Save Mesh routing** to restore their Mesh settings.

Every admin route (create, renew, Expiry, client log level, local loopback, Mesh key, Mesh routing, WARP key, Admin flag, disable, enable, delete, User export, User import, Reset usage, Reset all usage, stats) is in [api.md](api.md). Sign in at `/ssm/server/v1/users` with `APP_ADMIN_USER` and `APP_ADMIN_PASSWORD`. API clients use those same credentials with HTTP Basic. Every change made through the dashboard or `/ssm/*` takes effect immediately. No restart needed.

- Import link: `https://<APP_HOST>/i?j=<name>&k=<password>`
- Raw profile: `https://<APP_HOST>/c?j=<name>&k=<password>`
- Help page for end users: `https://<APP_HOST>/help?j=<name>&k=<password>`

In **Managed users**, select **Copy import link** at the right end of the user’s row. A checkmark confirms the copy. If the browser blocks clipboard access, a prompt lets you copy the link manually. Share it only with that user because it contains their PSK.

The button works for expired and disabled users, who can fetch their profile once access resumes. Copying requires a stored User record and a configured `APP_HOST`.

## Client log level

Expand a user and select `fatal`, `error`, `warn`, `info`, `debug` or `trace` under **Client log level**. Click **Save log level**. Devices pick up the change on their next profile refresh. Choose **Default** to follow `APP_DEFAULT_LOG_LEVEL` again. A device can override either setting by adding a nonempty `ll` to its profile URL, for example `&ll=debug`. Its help page shows the default for that user.

## Local loopback

In **Managed users**, expand a user, set **Local loopback** to **On** and click **Save loopback**. All devices using that profile pick up the change on their next refresh. The setting defaults to **Off** for new, imported and existing users.

On sing-box 1.12 or later, [`loopback_address`](https://sing-box.sagernet.org/en/docs/configuration/inbound/tun/#loopback_address) sends TCP connections to `10.7.0.1` back to the originating device on the same port. This supports apps such as SideStore while keeping the usual proxy routes. Leave it off if a device needs to reach a real host at that address.

If you use `10.7.0.1` as a Mesh alias, change the alias before enabling loopback. A device that still requests this alias through `ts.via` will get HTTP 400 on refresh.

## Admin flag

Expand a user and choose **Make admin** or **Remove admin**. The **Admin** badge marks users who receive Full mode and the **DNS Detour** selector on their next profile fetch. They cannot be disabled or deleted while the flag is set. Enable a disabled user before making them an admin. Dashboard sign-in always uses the separate Admin credential, even if no user has the Admin flag.

## Last activity

Last activity defaults to on. The directory shows the approximate time FastAPI last observed an increase in a user's proxy upload or download bytes. It uses live observations while the dashboard is open and compares raw SSM counters every minute even when the dashboard is closed. Background connectivity checks count. Last fetch records profile delivery separately. An idle connection or a Usage reset alone leaves Last activity unchanged. Traffic that bypasses the VPS is invisible. [Phase 2 configuration](phase2.md#activate-and-verify)

**Current speed** shows estimated upload and download per second in the same row. A dash means a trustworthy speed is unavailable. The stream can miss short flows. **Traffic after revocation** appears when the current subscription has observed new bytes from a reliably attributed disabled or expired user. The observation window must start after revocation, so the warning can lag a transfer.

A missed observation, counter decrease, sing-box restart or account change starts a fresh comparison. FastAPI uses the Init boot log to confirm that counters belong to the same sing-box instance. One UTC timestamp per User record is saved in SQLite in a batch roughly once a minute. A crash can lose the latest unflushed minute. Renewal, disable, enable and Usage resets preserve the timestamp. Deletion removes it. SSM-only activity lasts in memory until the identity disappears or FastAPI restarts.

Use the updated proxy image to track `SIGHUP` reloads in the boot log. On an older proxy image, restart the container to reload sing-box and establish a new baseline.

## Reset usage

Choose **Reset usage** in one user’s row or **Reset all usage** beside **Renew user**. Confirm to start a fresh upload and download count for the dashboard and quota. The bulk action includes all live users with counters, including admins and users awaiting import. It skips disabled and expired users. Connections stay open, and the next bytes transferred count toward the new allowance. Expiry stays the same.

## Password, Expiry, Disabled

Passwords must be unique per user; a shared one makes sing-box treat the entries as one user.

At Expiry (`expires_at`, ISO 8601, no zone = UTC), the API immediately refuses profile and help requests. It keeps the record, name and password. No Expiry means never. Created users get the months chosen at create plus a 3-day Trial period. Renewal extends Expiry and keeps the same link.

Disabling a user blocks both requests regardless of Expiry. Renewal leaves a disabled user disabled. Use `/ssm/enable` to restore access once the user has a valid Expiry or no Expiry.

Expiry applies at the saved instant, including for users with the Admin flag. A cached profile can still authenticate until ssm-api removes the user. FastAPI reconciles access at startup and every 60 seconds. Disabling a user or setting Expiry to the present or past triggers an immediate check. FastAPI or SSM outages can delay removal beyond the next sweep. Existing transfers can survive removal, especially when native control is unavailable. Revoking Shadowsocks access leaves Mesh enrollment intact. Revoke enrolled devices separately in Headscale.

After **Disable user** or setting an Expiry that has already arrived, check stored access, Shadowsocks authentication and connection termination separately. **Retry enforcement** checks that the decision still applies to the original account. With [Phase 3 control enabled](upgrade.md#test-manual-disconnect), FastAPI attempts to close attributable connections after verifying SSM removal. It can retry after about 5, 15 and 60 seconds while the same decision, user and sing-box instance still apply. After a FastAPI restart, it checks stored Disabled and Expired users again, including those already absent from SSM. These checks share an observation even with the dashboard closed. Ordinary sweeps do not restart exhausted retries. Manual Disconnect remains a single attempt. Even a verified result describes only the connections observed at that time.

Use the eye icon inside a Mesh or WARP key field to reveal or hide just that key.

## Mesh key

`ts_auth_key`: a reusable headscale pre-auth key for that user. Mint it by hand:

```sh
headscale preauthkeys create --user alice --reusable --expiration 1y
```

A user with a Mesh key gets the `ts-ep` Tailscale endpoint and a route to `100.64.0.0/10`. The hostname defaults to the username. The server sets `control_url` from `APP_TS_CONTROL_URL`. Set, change or clear the key by expanding the user on the dashboard or with `POST /ssm/mesh`. Setting, replacing or clearing the key preserves routing defaults. Clearing the key does not revoke devices already enrolled in Headscale.

Without a key, routing defaults are inactive. Requests that inherit IPv4 host aliases return **HTTP 400**. Restore the key or remove the aliases and save. For one fetch, append `&ts.via=` to receive a profile without Mesh.

### Mesh routing

See the [Mesh routing walkthrough](mesh-routing.md) for examples with two devices, an exit node and overlapping subnets.

In **Managed users**, each row shows whether a Mesh key is set, the enabled switches, any selected exit node and counts of saved routes and aliases. Expand a user to inspect each advertised route and IPv4 host alias. Device URL overrides leave this summary and the editor unchanged.

Under **Mesh routing**, enter comma-separated IPv4 or IPv6 subnets under **Advertise routes**. Check **Accept routes** to use subnets offered by other devices. To send traffic through a peer, enter its name or IP under **Use exit node**. To offer this device as an exit node, leave that field empty and check **Advertise as exit node**.

For [overlapping LANs](mesh-routing.md#save-aliases-for-a-user), enable **Accept routes**, leave **Use exit node** blank and select **Add alias**. Enter the remote **Site ID** (for example, `2`), **Real IPv4** (`192.168.0.101`) and an unused **Alias IPv4** (`10.254.2.101`). Check each device’s LAN and peer routes for conflicts. Edit a row in place or choose **Remove alias**. Removing the last row clears the list when you save.

Choose **Save Mesh routing** to apply all changes together. You can prepare defaults before setting a Mesh key. If a field shows an error, correct it and save again. The previous settings stay in effect until the save succeeds. Existing import links pick up the defaults on refresh.

The authenticated Help page shows your saved aliases. To replace the entire list for one fetch, append `&ts.via=2,192.168.0.101,10.254.2.101` and repeat `ts.via` for each additional mapping. To use an exit node instead of saved aliases, append `&ts.via=&ts.exit_node=gateway`. Neither choice changes other devices’ profiles.

To override a default on one device, append [Mesh options](api.md#mesh-options) to its raw `/c` URL. For example, `&ts.hostname=laptop&ts.accept_routes=true` names the device and lets it use subnets advertised by peers. Selecting an exit node with `&ts.exit_node=gateway` sends device traffic through that peer ahead of the usual direct, proxy and WARP rules. Add `&ts.exit_node_allow_lan_access=true` to reach other private IPs directly. Headscale may require approval before peers can use advertised routes or exit nodes.

## WARP key

`warp_key` and `warp_ipv6`: the `PrivateKey` and the IPv6 `Address` of a Cloudflare WARP account, e.g. from `wgcf register && wgcf generate`.

A user with a WARP key who fetches with a WARP rule set (`r6`) gets the `warp-ep` WireGuard endpoint (dialed through `shadowsocks-uot`, since WireGuard and Cloudflare are blocked locally). DNS answers AAAA queries empty except for the WARP domains listed in that rule set (same format and hosts as `r4`, e.g. `ip6only.me`, `test-ipv6.com`). Their DNS rule sits before the AAAA block. WARP rules send IPv6 connections and traffic to those domains to `warp-ep` unless an earlier rule, including a Mesh route, matches. Without `r6` or without a key, no WARP endpoint and none of these rules.

Set both fields or clear both in the dashboard or through `POST /ssm/warp`. Enter a bare IPv6 address or include `/128`. The dashboard shows format errors under the field. The server checks the address again and stores it with `/128`. The user's next `/c` fetch uses it.

## Profile DNS

The [DNS parameters](api.md#profile-options) on `/c` fall back to their `APP_DEFAULT_*` values. DNS answers no AAAA (a `query_type: AAAA` rule returns empty `NOERROR`; sing-box 1.14 deprecates the DNS rule `strategy`), except WARP domains (see WARP key). Proxy server names resolve `ipv4_only` through `route.default_domain_resolver`.
