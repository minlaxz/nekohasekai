# Upgrade

Before pulling, [record and protect the running image pair and back up both stores](rollback.md). The rollback guide covers independent builds, schema downgrades and legacy listener checks.

**Before upgrading, disable Shadowsocks multiplexing in custom clients.** The updated server rejects multiplexed streams by default. The shipped TCP and UDP-over-TCP profiles remain compatible. [Connection control and rollback checks](phase3.md#before-upgrading)

For ShadowTLS installations, keep the existing volume. Run `git pull` first to pick up Compose changes, including support for the optional server logging setting. For image-only updates, run

```sh
docker compose pull && docker compose up -d
```

On every start, Init refreshes the client template from the image. It keeps `client/outbounds.json`, `server/` and `cache/` in the volume. New outbound tags are appended to `outbounds.json` without replacing existing entries.

## Client profile changes

Keep the volume for the client log level and outbound name update. The API migrates SQLite to `0010` on startup. [Local loopback](users.md#local-loopback) starts off for every user. Existing users inherit `APP_DEFAULT_LOG_LEVEL` until you save a level for them. Refresh client profiles to see the dated URL test and the admin-only **DNS Detour** selector. The API assigns these names at fetch time, so the stored template keeps its original tags.

After editing `.env`, run `docker compose up -d` to recreate affected containers. A restart alone keeps the old environment. For a client logging change alone, `docker compose up -d sing-box-api` is enough. Avoid `docker compose down -v` for routine updates. It deletes the shared config volume, including cached users, counters and the native API credential. [Ports, SNI and transport passwords](#changing-ports-sni-or-passwords) are written during initialization and need separate handling.

## Server configuration and logging

On each start, Init merges the deployed `/sing-box/server` directory with sing-box, removes any existing native API entries from the copy and checks the proxy configuration before and after applying protections. Fix configuration errors in the persistent directory. The temporary copy contains credentials. It lives in a private directory on Docker's in-memory `/dev/shm` mount and disappears when the container stops. The working directory stays `/sing-box` so the SSM cache, boot checkpoints and relative file paths still work.

The running proxy resolves names and rejects private, loopback and link-local destinations before operator routes on each Shadowsocks inbound. This includes Docker service names with private addresses and names with a mix of public and private answers. UDP flows stay connected to the checked destination. Avoid operator rules that redirect allowed traffic to internal services.

Existing SS-2022 installations retain SSM-only users and counters, including volumes without the private-address rule. If you still use the older Shadowsocks cipher, review the [one-time SS-2022 migration](adr/0002-ss2022-derive-keys-from-psk.md) before upgrading. It resets the incompatible cache, so counters restart and users held only in SSM need to be imported into the API first.

Server logging defaults to `warn`, including on older volumes that still specify `debug`. To troubleshoot, set `SING_BOX_LOG_LEVEL=debug` in `.env` and run

```sh
docker compose up -d sing-box
docker compose logs -f sing-box
```

Debug logs can contain usernames and destinations. Restore `SING_BOX_LOG_LEVEL=warn` and run `docker compose up -d sing-box` again when finished. Each change briefly interrupts proxy connections. Client logging uses the [per-user settings and URL overrides](users.md#client-log-level).

## Private native API

Instance status, per-user activity and connection control default to on with sing-box 1.14.2 (API version 4) and the updated FastAPI image. [Phase 3 release evidence](phase3.md#qualification-results) · [Phase 1 measurements](phase1.md) · [Phase 2 measurements](phase2.md#results-2026-12-24)

1. [Retain the running pair and take a consistent backup](rollback.md). Keep the volume and SQLite store. The API automatically applies migrations for identity references, ambiguity warnings and Last activity. Check that only ShadowTLS is published and remove any custom management port mappings or reverse proxy rules.
2. Update Compose and compare `.env` with the sample. Choose both images from the same tested release. For the development channel use `NEKO_IMAGE_TAG=neko-dev` and `NEKO_API_IMAGE_TAG=neko-api-dev`. Remove a previous `SING_BOX_API_ENABLED=false` to activate monitoring or keep it for opt-out. Leave `SING_BOX_API_PORT=9091` unless the port is in use.
3. Recreate both services. This briefly interrupts proxy connections. Either upgrade order works. A mixed pair continues to serve profiles and SSM. An older dashboard has no status row. A newer dashboard can report **Misconfigured** or **Unavailable** until the new proxy is running.

```sh
docker compose pull sing-box sing-box-api
docker compose up -d sing-box sing-box-api
docker compose exec -T sing-box netstat -lnt
docker compose ps
```

Expect private SSM on 8888, the native listener on 9091 when enabled and no Clash listener on 7777. Init removes the server controller and UI download from the running configuration even on legacy volumes, opt-out and fallback. It keeps cache settings, client Clash on loopback port 9090 and client routing modes. Existing server files and downloaded UI files remain on disk. [Rollback](rollback.md#verify-before-reopening-traffic) can reactivate the old controller.

To turn off native monitoring, set `SING_BOX_API_ENABLED=false` in `.env` and run `docker compose up -d sing-box sing-box-api`. Expect **Disabled** and no native listener. Background Last activity still uses SSM counters. To turn it off as well, set `SING_BOX_USER_ACTIVITY_ENABLED=false` and recreate FastAPI. To re-enable a feature, remove its setting and recreate the affected services. Changing the native API port requires recreating both services. A port or key problem can leave the proxy running with monitoring unavailable. Check the listener and Init warnings before assuming a dashboard problem.

Sign in at `https://<APP_HOST>/ssm/server/v1/users`. Look for **Live** and an advancing observation time in **sing-box status**. A dash indicates a missing reading. The [status endpoint](api.md#live-sing-box-status) uses one FastAPI worker and reads the credential from the existing read-only mount.

Use the Phase 2 guide to verify per-user Open connections, Current speed and Last activity after upgrading. [Activation and troubleshooting](phase2.md#activate-and-verify)

Use only the trusted single-host Compose network. The native listener shares the ssm-api listen address. It has no host port, Caddy route or native dashboard. **TLS is required across hosts.** This setup uses plaintext gRPC inside the private network and does not support remote access. Keep untrusted containers off that network.

On first setup or upgrade, even with monitoring disabled, Init generates 32 random bytes. It writes 64 lowercase hexadecimal characters without a newline to `/sing-box/sing-box-api.secret` (mode `0600`). FastAPI has read-only access through the existing volume. The bearer grants control of sing-box. Keep it out of environment variables, URLs, logs and profiles. Back up the whole volume including `.sing-box-api-initialized`. If the established file disappears or fails validation, restore the original file with its owner and permissions from a trusted backup and restart sing-box. Keep the marker intact.

Check `docker compose logs sing-box | grep entrypoint` for warnings. Init suppresses existing native API entries in the temporary copy, including during opt-out. Remove conflicting entries or the reserved service tag `native-api` from the persistent configuration before enabling. Choose a port distinct from both the saved listeners and the current published ShadowTLS port. Custom inbounds, endpoints, outbounds or destination rewrites can prevent Init from verifying isolation. It leaves the native service off in that case. If only the native listener fails to bind, Init retries the protected proxy without it. Other startup failures remain fatal.

### Rotate the native credential

Use the server image with the `rotate-api-secret` command. Schedule a brief interruption to proxy connections and ssm-api while sing-box restarts. Keep the dashboard open with updates running. From the Compose directory run

```sh
docker compose exec -T sing-box /entrypoint.sh rotate-api-secret &&
  docker compose restart sing-box
```

The command creates a private file in the same volume and atomically renames it over the old credential. It prints neither key. This also repairs a missing or invalid file on an initialized volume. The running listener still accepts the old key until restart. If the restart fails, retry the restart immediately and check the container logs. After restart only the new key works. User credentials, SSM counters and Usage baselines stay in place.

FastAPI stays running. The next connection reads the replacement file and refreshes the service start time. Look for **Live** with an advancing time and a new uptime. Rates need two samples. A reconnect between rotation and restart can briefly show **Misconfigured**. Allow up to a minute for another attempt. If it persists, check Init warnings and [status diagnostics](api.md#live-sing-box-status). Never paste a key into a probe or log.

To verify the procedure offline, run `SING_BOX=/path/to/sing-box uv run --with-requirements api/requirements.txt scaffolds/isolation.test.py` from the repository root with the pinned Linux binary. The test uses disposable volumes and local listeners. It pauses the proxy to check stale and unavailable readings, verifies rejection of the old credential after restart and waits for the same FastAPI process to recover. It also checks authentication, an unsupported gRPC peer, packet flows, separate 1 MiB transfers, SSM users and counters, profile delivery, ShadowTLS traffic and fallback after a collision or credential loss.

## Shadowsocks multiplexing for the control release

`SING_BOX_DISABLE_MULTIPLEX` defaults to `true`. Update Compose before recreating the server. An earlier Compose file can explicitly pass `false`, leaving connection control unavailable. Recreation briefly interrupts proxy connections. Init disables multiplexing on the managed Shadowsocks inbound in the staged Server config on both fresh and existing volumes. It applies the restriction with `SING_BOX_API_ENABLED=false` and when the optional native listener falls back. The persistent Server config and client Clash controller retain their settings.

The shipped Profile config uses Shadowsocks over ShadowTLS for TCP and UDP-over-TCP v2. In the [transport test](../scaffolds/isolation.test.py), both transfers completed independently in both directions before and after the restriction with sing-box 1.14.2. A separate sing-box client using smux carried TCP before the change. With the restriction active, its stream closed or reset before reaching the destination, including during monitoring opt-out and listener fallback. Custom clients that enable multiplexing on this outbound must disable it and verify their TCP and UDP paths before upgrading. Use the shipped profile for UDP-over-TCP.

If Init cannot identify the managed inbound, check that ssm-api's `/` endpoint maps to one Shadowsocks inbound. Control remains unavailable without this mapping. To restore the persisted multiplex setting for a custom client, first turn off control as described below. Set `SING_BOX_DISABLE_MULTIPLEX=false` and run `docker compose up -d --no-deps sing-box`. Recheck client compatibility before reverting this override.

<a id="test-manual-disconnect"></a>

## Test automatic connection termination

[Disconnect user](api.md#disconnect-user) and termination after disable, Expiry or [deletion](api.md#delete-a-managed-user) default to on. Leave native monitoring and per-user activity enabled. Confirm that the running proxy has the multiplex restriction. With two test profiles transferring, disable one non-admin user and verify that the other transfer continues. Re-enable the user and verify that the selected profile can reconnect. Review the [outcome and retry guide](phase3.md#interpreting-a-report) before acting on a partial result.

To turn off manual and automatic connection control, set `SING_BOX_CONTROL_ENABLED=false` in `.env` and run `docker compose up -d --no-deps sing-box-api`. Do this before rolling back the proxy or restoring multiplexing. This opt-out preserves the server restriction, monitoring and normal authentication enforcement. Remove the override and recreate FastAPI to restore control after verifying the running pair.

The existing Compose log rotation covers manual and automatic attempts. The application records UTC time, confirmed username, reason (`manual`, `disable`, `expiry` or `delete`), aggregate counts, outcome and error category. Unconfirmed names are omitted from the audit data. The shared Admin credential cannot identify an individual operator.

## CSV compatibility and backups

Upgrading an existing SQLite store keeps Mesh settings. No CSV import is needed. To preserve complete User records, including Mesh keys, routing defaults and IPv4 host aliases, back up `./data/users.db` with SQLite's backup command or stop `sing-box-api` before copying `./data/`. Protect the backup like `.env`.

[User export](api.md#user-export) omits client log levels, local loopback settings, Mesh settings, Last fetch and Last activity. This supersedes the statement in [ADR 0006](adr/0006-sqlite-user-store-csv-import.md) that it exports every secret. CSV files still contain **PSKs and WARP keys in plain text**.

To import an older export, edit a copy with a CSV-aware tool. Delete whole columns, including the header and all cells, even when blank.

- For eight columns, remove `ts_auth_key`.
- For twelve columns, also remove `ts_advertise_routes`, `ts_advertise_exit_node`, `ts_accept_routes` and `ts_exit_node`.

Remove any alias columns as well. Check that the seven remaining columns match [example-users.csv](../example-users.csv). Import adds new users only. Sign in to the dashboard after import, expand each user and restore their settings with **Set Mesh key** and **Save Mesh routing**.

## Moving from `users.json` to the user store

[ADR 0006](adr/0006-sqlite-user-store-csv-import.md): the API no longer reads `users.json`. Convert it once, then import it:

```sh
git pull                                   # new docker-compose.yaml: mounts ./data, drops users.json
python3 scripts/users_json_to_csv.py users.json > users.csv
docker compose pull && docker compose up -d
```

Open the stats page `https://<APP_HOST>/ssm/server/v1/users`, choose `users.csv` under Import users and submit. If any row is bad, nothing is added and the response lists each `row N: reason`. Fix those rows in `users.csv` and import again. Until the import, existing users keep connecting (ssm-api still holds them), but `/c` serves them no Mesh, WARP or Full mode.

The converter skips Mesh settings. Re-enter them through the dashboard as described above and verify the result before deleting `users.json` and `users.csv`. Both files hold every PSK in plain text.

## Retiring Hysteria2 from an existing deployment

Use the updated Compose file and rebuild the config volume once after pulling images that include the retirement:

```sh
git pull
docker compose pull
docker compose down -v
docker compose up -d
```

This resets generated configs, cached users, and traffic counters. The host's `.env` and `./data/` survive; the API restores every user in its store, but users held only in the old cache are lost. Keep the same ShadowTLS and Shadowsocks values in `.env`. Remove the unused `HYSTERIA2_*` values and close the old UDP port in the VPS firewall. Clients pinned to Hysteria2 must switch to ShadowTLS or refresh their profile. Without the volume rebuild, persistent server and client configs retain the old transport entries.

Hysteria2 was retired because the operator observed delayed or failed connections when first opening the VPN and lower stability than ShadowTLS. The cause is still unknown; follow-up is tracked in [issue #65](https://github.com/minlaxz/nekohasekai/issues/65). All Hysteria2 docs and research are retained, including the [previous deployment instructions](research/hysteria2-deployment-before-retirement.md), for a possible return later.

## Legacy outbound naming cleanup

This rebuild applies to older templates that still have the `Proxy` and `All` groups. Skip it if your template already has `All Outbounds` and no `Proxy` group.

[Issue #67](https://github.com/minlaxz/nekohasekai/issues/67): set `APP_DEFAULT_DNS_DETOUR=shadowsocks-uot` in the existing `.env`, and change any profile URL using `dd=Proxy` to `dd=shadowsocks-uot`. The `Proxy` group is removed and `All` is now `All Outbounds`. Rebuild the config volume with the procedure above, then refresh cached client profiles. If deploying both the Hysteria2 retirement and naming cleanup together, rebuild once using images containing both changes. Init only appends outbound tags to existing volumes; without the rebuild, the old groups and Remote DNS Detour options remain.

## Changing ports, SNI or passwords

Ports, SNI, the Server PSK, and the ShadowTLS password are written once. To change them, remove the volume:

```sh
docker compose down && docker volume rm sing-box_sing-box-configs && docker compose up -d
```
