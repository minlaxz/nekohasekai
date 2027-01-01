# nekohasekai

Self-hosted [sing-box](https://github.com/SagerNet/sing-box) server plus a small API that hands out per-user client profiles. Built to get around Myanmar internet restrictions. Clients reach it through ShadowTLS v3 (TCP), carrying Shadowsocks for both TCP and UDP. Shadowsocks itself is never exposed on the internet.

The repository name comes from the author of sing-box. Please consider supporting the original project ❤️

## Layout

| Path | What it is | Image |
|---|---|---|
| `scaffolds/` | sing-box server: config templates, client templates, init entrypoint | `ghcr.io/minlaxz/nekohasekai:neko` |
| `api/` | FastAPI service: profile generation, user management, stats | `ghcr.io/minlaxz/nekohasekai:neko-api` |
| `rules/` | Routing rule generation from OONI data, published on the [`route-rules`](https://github.com/minlaxz/nekohasekai/tree/route-rules) branch | |
| `docker-compose.yaml` | Runs both, optionally behind Caddy | |
| `CONTEXT.md` | Glossary of domain terms | |

GitHub Actions builds development images on relevant pushes to `dev` and release images on relevant pushes to `master`.

## How it works

- **Server** runs two inbounds: Shadowsocks (loopback only; per-user PSK, managed by sing-box's ssm-api) and ShadowTLS v3 (one shared handshake password, detours into Shadowsocks). ShadowTLS is transport only. All user identity lives in Shadowsocks.
- **Client profile** (`/c`) is built from `scaffolds/client/*.json`. The API applies each user's [client log level](docs/users.md#client-log-level), [local loopback setting](docs/users.md#local-loopback), DNS settings, routing and credentials. `/i` wraps that into a `sing-box://import-remote-profile` link.
- **First start** seeds the config volume from the image and writes ports, SNI, and the ShadowTLS password once. Every start re-detects the public IPv4 and writes it into the client template.
- **Users** live in the API's SQLite store (`./data/users.db` on the host). The API mirrors them into ssm-api at startup and every minute (expired and disabled users out, live users in). The admin changes them through the dashboard and `/ssm/*`. CSV transfers include plaintext PSKs and WARP keys but omit client log levels, local loopback settings, Mesh settings, Last fetch and Last activity. [Back up the database](docs/upgrade.md#csv-compatibility-and-backups) to keep complete User records.

Client profiles keep the `shadowsocks-uot` outbound for Shadowsocks over ShadowTLS with UDP-over-TCP. The URL test compares `direct` and `shadowsocks-uot`. Its name combines `SHADOWTLS_PORT` and the date of the profile fetch in Myanmar time (MMT, UTC+06:30), for example `8896-26/12`. Remote DNS uses the direct path by default. Only profiles with the Admin flag include the **DNS Detour** selector to switch it to `shadowsocks-uot`. Proxied routes, rule-set downloads, Mesh and WARP still use `shadowsocks-uot` directly.

## Deploy

Install Docker with the Compose plugin. The default limits target a VPS with 2 GB of RAM and 2 GB of host swap. FastAPI can use up to 256 MiB of RAM and sing-box up to 512 MiB, leaving room for the OS, Docker and Caddy. Each container can also use up to its RAM limit in swap when the host supports swap accounting. Compose does not create host swap.

```sh
git clone https://github.com/minlaxz/nekohasekai.git && cd nekohasekai
cp .env.sample .env
docker network create caddy-net
```

Edit `.env`:

| Variable | Required | Meaning |
|---|---|---|
| `SHADOWSOCKS_PORT` | yes | Shadowsocks inbound, loopback only, not published |
| `SHADOWSOCKS_PASSWORD` | yes | SS-2022 server PSK, exactly 16 bytes: `openssl rand -base64 16` |
| `SHADOWTLS_PORT` | yes | ShadowTLS inbound, published TCP |
| `SHADOWTLS_SNI` | yes | Domain the handshake imitates, e.g. `mozilla.org` |
| `SHADOWTLS_PASSWORD` | yes | Shared handshake password |
| `PUBLIC_IP` | no | Skips auto-detection |
| `SING_BOX_LOG_LEVEL` | no | Server logging defaults to `warn`. See [troubleshooting](docs/upgrade.md#server-configuration-and-logging) |
| `SING_BOX_API_ENABLED` | no | [Live status](docs/upgrade.md#private-native-api) defaults to on. Set `false` to opt out. See [measurements](docs/phase1.md) |
| `SING_BOX_API_PORT` | no | Private gRPC port, default `9091`. Leave it unpublished |
| `SING_BOX_USER_ACTIVITY_ENABLED` | no | Per-user activity defaults to on. Set `false` to opt out. [Phase 2 guide](docs/phase2.md) |
| `SING_BOX_CONTROL_ENABLED` | no | [Disconnect and automatic termination](docs/phase3.md) default to on with both monitoring features and the restricted proxy. Set `false` to opt out |
| `SING_BOX_DISABLE_MULTIPLEX` | no | Defaults to `true`. [Check custom clients before upgrading](docs/phase3.md#before-upgrading). Setting `false` restores the saved setting and prevents control |
| `APP_HOST` | yes | Public hostname of the API, used in import links and Caddy |
| `APP_ADMIN_PASSWORD` | yes | Admin password for dashboard sign-in and HTTP Basic. Unset disables admin access |
| `APP_ADMIN_USER` | no | Admin username, default `admin` |
| `APP_CORS_ORIGINS` | no | Extra browser origins allowed to call the API, comma-separated |
| `APP_DEFAULT_*` | no | Defaults for `/c` query parameters |

The server and ShadowTLS passwords are shared by every client (per-user auth is the Shadowsocks PSK). Generate `SHADOWSOCKS_PASSWORD` with `openssl rand -base64 16` and `SHADOWTLS_PASSWORD` with:

```sh
openssl rand -base64 32
```

`docker compose up` refuses to start sing-box while any of the five required transport values is empty.

Then:

```sh
docker compose pull
docker compose up -d                       # sing-box + API; TLS ingress is the separate caddy-ingress deployment
docker compose logs sing-box | grep entrypoint
```

Expect `configured ports ...` on first start and `public ip x.x.x.x` on every start.

The user store starts empty. Add users with the create form at `/ssm/form`, or import a CSV on the stats page (see [User import](docs/api.md#user-import)). `example-users.csv` shows the format.

Before upgrading, [save the exact image pair and a consistent backup](docs/rollback.md). See the [upgrade guide](docs/upgrade.md) for image updates and one-time migrations.

## Users

User records, Expiry, Mesh key and WARP key: [docs/users.md](docs/users.md). Admin routes, User import and User export: [docs/api.md](docs/api.md).

## Develop

No Docker needed for the fast loop:

```sh
# API
cd api && APP_INTERNAL_DB_PATH=/tmp/users.db uv run --with-requirements requirements.txt \
  sh -c 'alembic upgrade head && uvicorn app.main:app --reload'

# Entrypoint, against a scratch dir with a stubbed sing-box
SING_BOX_ROOT=/path/to/scratch SHADOWSOCKS_PORT=1 SHADOWSOCKS_PASSWORD=$(openssl rand -base64 16) SHADOWTLS_PORT=2 \
  SHADOWTLS_SNI=x SHADOWTLS_PASSWORD=y \
  PUBLIC_IP=1.2.3.4 sh scaffolds/entrypoint.sh

# Init tests. Omit SING_BOX to use a stub if sing-box is unavailable.
SING_BOX=/path/to/sing-box sh scaffolds/entrypoint.test.sh
# Native authentication, fallback, profile delivery, TCP and UDP (sing-box 1.14.2, uv, jq, curl, openssl)
SING_BOX=/path/to/sing-box uv run --with-requirements api/requirements.txt scaffolds/isolation.test.py
# Add --with playwright before pytest to include dashboard tests with chromium on PATH.
cd api && uv run --with-requirements requirements.txt --with pytest pytest -q tests
```

Validate the persistent Server config inside the image with `sing-box check -C /sing-box/server`. Init also checks the [temporary configuration](docs/upgrade.md#server-configuration-and-logging) used by the running proxy.

### Pull request flows

Choose the flow by the scope of the change. Both flows release through a pull request (PR) from `dev` to `master`, the repository’s default branch.

1. **Large changes** such as a dashboard redesign or a database migration need a separate review before they reach `dev`. Create a `feat/<name>` branch from `dev`, commit and push the changes, then open and merge a PR from `feat/<name>` to `dev`. Next, open and merge a PR from `dev` to `master`.
2. **Small changes** such as adding a copy button to an existing user row can go straight to `dev`. Commit and push the changes to `dev`, then open and merge a PR from `dev` to `master`.

The release PR includes everything on `dev` that has yet to reach `master`. Check the full diff before merging.

## VPS tuning

Swap for low-memory hosts:

```sh
fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=10' | sudo tee -a /etc/sysctl.conf && sudo sysctl -p
```

BBR congestion control:

```sh
echo net.core.default_qdisc=fq | sudo tee -a /etc/sysctl.conf
echo net.ipv4.tcp_congestion_control=bbr | sudo tee -a /etc/sysctl.conf
sudo sysctl -p
```
