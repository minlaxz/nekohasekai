# Context: nekohasekai

Single bounded context. Glossary of domain terms as used in this repo. Mechanics live in `docs/` and `docs/adr/`.

## Deployment

- **Server config** — the persistent sing-box config directory (`server/`). Init seeds it on first start and runs a protected temporary copy on every start.
- **Client template** — the sing-box client config directory (`client/`) that every Profile config is built from. Init fills in Deploy values; per-user values are filled by the API.
- **Init** — the container entrypoint. Seeds Server config and Client template into the volume and writes Deploy values once; Public IP is refreshed on every start.
- **Template refresh** — the every-start step of Init that copies every Client template file except `outbounds.json` from the image into the volume, so routine upgrades need only `pull` + `up -d` (`docs/upgrade.md`).
- **Deploy values** — values that differ per VPS: Shadowsocks port, Server PSK, ShadowTLS port, SNI, ShadowTLS password, Public IP. All but Public IP come from `.env`.
- **Public IP** — the VPS's internet-facing IPv4 address. Auto-detected on every start; `PUBLIC_IP` overrides.

## Transport

- **Transport** — the way a client reaches the VPS: ShadowTLS over TCP, carrying Shadowsocks for both TCP and UDP. Holds only shared secrets, never a per-user identity. Shadowsocks is never exposed on the internet by itself.
- **SNI** — the TLS server name the ShadowTLS handshake imitates. Same value on server (`handshake.server`) and client (`tls.server_name`).
- **ShadowTLS password** — the one handshake secret shared by all clients.
- **Server PSK** — the SS-2022 identity PSK of the Shadowsocks inbound (`SHADOWSOCKS_PASSWORD`, 16 bytes). Shared by all clients; not the user's PSK.
- **Shadowsocks UOT** — the `shadowsocks-uot` outbound: Shadowsocks over ShadowTLS with UDP-over-TCP.
- **URL test** — the client group named `<SHADOWTLS_PORT>-DD/MM` on each profile fetch in Myanmar time (MMT, UTC+06:30). It tests `direct` and `shadowsocks-uot`. Either may win, so it does not guarantee traffic goes through the proxy.
- **DNS Detour** — the admin-only client selector for reaching the remote DNS service, over `direct` and `shadowsocks-uot`. Defaults to `direct`.
- **Hysteria2 transport** — retired UDP (QUIC) Transport, with its own shared passwords and a self-signed certificate. Kept in docs for a possible return (ADR 0001, ADR 0005, issue #65).

## Users

- **ssm-api** — the sing-box service that holds the Managed users the Shadowsocks inbound accepts, and counts their traffic. Keeps both across restarts. A mirror of the User records, not their source: the API adds and removes users to match the store. Not "upstream", not "in memory".
- **Managed user** — one Shadowsocks identity held by ssm-api; the only per-user identity. Called SSM user in the admin UI. Added or removed with no sing-box restart.
- **User record** — the authoritative entry for a **Managed user**, including their name, **PSK**, **Admin flag**, optional client log level, local loopback setting, Mesh and WARP settings, **Expiry**, Disabled flag, **Last fetch** and **Last activity**.
- **SSM-only user** — a **Managed user** who can authenticate through **ssm-api** but has no **User record**, for example while awaiting **User import**.
- **Identity mismatch** — a **User record** and a live Shadowsocks identity share a username but have different credentials.
- **Users file** — retired. `users.json`, the store of User records before ADR 0006.
- **User import** — the admin adding User records from CSV. Add-only and all-or-nothing (`docs/api.md`). The CSV excludes the Mesh key and Mesh routing defaults (ADR 0009).
- **User export** — the admin downloading users in the **User import** format. The file contains plaintext credentials and must be protected like `.env`.
- **Admin credential** — the single username/password pair that gates every admin route. Unset means the admin surface is closed, not open.
- **Admin flag** — a setting on a **User record** that grants Full mode and DNS Detour in the next **Profile config** and protects against manual **Disconnect**, disable and deletion. **Expiry** still applies. Dashboard access requires the separate **Admin credential**.
- **PSK** — the user's Shadowsocks password (`k`): 20 base64 characters plus `==`. Must be unique: SS-2022 identifies a user by key, so two Managed users with one PSK are one user to sing-box (last name wins, stats merge, Expiry on one does nothing).
- **SSM key** — the SS-2022 user key ssm-api holds, derived from the PSK by the API, never stored (ADR 0002).
- **Client key** — the 16-byte key a Profile config carries, derived from the SSM key; written as `<Server PSK>:<Client key>` (ADR 0002).
- **Access** — permission for a **Managed user** to authenticate to Shadowsocks. The dashboard's Active label describes this permission, even when the user has no **Open connections**.
- **Expiry** — the UTC instant when a **Managed user** loses **Access**. None means never.
- **Quota** — the traffic allowance in bytes. Each Managed user has the same allowance and uses it independently.
- **Usage** — the sum of one Managed user's uploaded and downloaded bytes since counting began or their most recent reset.
- **Reset usage** — the administrator starts a fresh count of uploaded and downloaded bytes for one Managed user with live traffic counters, including a user marked as admin. Existing connections stay open and their subsequent traffic counts toward the fresh allowance.
- **Reset all usage** — a single **Reset usage** for everyone with live counters, including admins and users awaiting **User import**. **Disabled users** and **Expired users** are excluded.
- **Trial period** — the 3 days added on top of the months chosen at create. 0 months means Trial period only.
- **Renewal** — pushing Expiry forward by whole months, with no Trial period. Does not enable a Disabled user.
- **Expired user** — a **Managed user** past **Expiry**, no longer eligible for a **Profile config** or new Shadowsocks authentication. Enforcement can lag and existing tunnels may survive. The **User record** and **PSK** are kept for **Renewal**. A **Mesh key** stays valid.
- **Disabled user** — a Managed user switched off by the admin. Same effect as Expired, independent of Expiry: back only when neither holds.
- **Deleted user** — a Managed user removed from ssm-api and from the store. Permanent: a re-create issues a new PSK that devices must re-import.
- **Last fetch** — the last time `/c` delivered a user's Profile config. Not a measure of activity: clients re-fetch only on their own update interval.

## Live monitoring

- **sing-box status** — the traffic rates, memory use, service uptime and connection counts of one running sing-box instance. These measurements cover only that instance on the VPS.
- **Open connections** — connections the instance currently tracks as open, including idle ones. One device can have many, and several can share an authenticated tunnel.
- **Cumulative sessions** — counts of TCP and UDP sessions started during the lifetime of the current session counters. They include sessions that have since closed.
- **Current speed** — upload and download rates from the proxy client's perspective over a recent interval. These rates are separate from **Usage**.
- **Last activity** — the approximate time of the most recent observed increase in a **Managed user**'s uploaded or downloaded bytes, including background traffic. Opening an idle connection, **Last fetch** and **Reset usage** alone do not count.
- **Ambiguous attribution** — an observation cannot be reliably linked to one **Managed user**. For example, a tunnel opened before a username was reused can carry traffic under that name after the new account is created.
- **Disconnect** — a one-time attempt to close a **Managed user**'s observed **Open connections**. It leaves **Access** unchanged, so an authorized user can reconnect immediately.
- **Access revocation** — withdrawal of permission to authenticate again. An already authenticated tunnel may still carry traffic after revocation.
- **Authentication enforcement** — whether the server applies the current **Access** decision to new Shadowsocks authentication attempts.
- **Connection termination** — the outcome of an attempt to end existing **Open connections**. The disappearance of the targeted connections alone cannot establish that every underlying tunnel closed.

## Profile

- **Profile config** — the full sing-box client config `/c` returns for one user, built from the Client template plus per-user values.
- **Profile import** — the `/i` page that wraps a Profile config URL in a `sing-box://import-remote-profile` link.
- **Import link** — a personal link to **Profile import** that contains the **Managed user**'s name and **PSK**. Anyone with the link can fetch the **Profile config** while the user has access.
- **Help page** — the `/help` page listing every Profile config query param and its default. Visible only with a valid `j`/`k`.
- **User rule set** — a rule-set file the user hosts and passes by URL (`r4`); its domains are proxied in Partial mode.
- **User IP list** — single IPv4 addresses the user passes (`rr.ip_cidr`), proxied in Partial mode. Earlier rules such as **Mesh** routes and the Myanmar direct rule still win.
- **Mesh** — the headscale tailnet users' devices join. A separate deployment; the VPS is not in the Mesh path.
- **Mesh key** — a per-user headscale pre-auth key that lets the Profile config join the Mesh. Without one, the API omits Mesh sections unless the profile requests IPv4 host aliases, in which case it rejects the fetch (`docs/users.md`).
- **Mesh routing defaults** — routing choices an administrator saves for a **Managed user**. A device can override them for a single **Profile config** without changing the saved settings for itself or any other device.
- **Mesh hostname** — the name a device requests when it joins the **Mesh**. Devices belonging to one **Managed user** can have different names.
- **Advertised route** — a subnet a device offers to other devices on the **Mesh**. Peers that accept the route can reach that subnet through the advertising device.
- **Site ID** — a number the operator assigns to distinguish networks with overlapping IPv4 addresses. Routers serving the same network can share a Site ID.
- **4via6 destination** — an IPv6 address that combines a **Site ID** with a host's IPv4 address. It identifies which copy of that address to reach over the **Mesh**.
- **IPv4 host alias** — an unused private IPv4 address that stands for one **4via6 destination** on a calling device. The original IPv4 address keeps its usual routing.
- **Exit node** — a device that offers internet access to other devices on the **Mesh**. A device can use an exit node or offer to be one.
- **WARP key** — an optional pair consisting of a Cloudflare WARP private key and the account's single IPv6 address. The address can be written bare or with `/128` (`docs/users.md`).
- **WARP rule set** — a rule-set file passed by URL (`r6`) listing WARP domains. Turns WARP on only for a user with a WARP key; otherwise ignored.
