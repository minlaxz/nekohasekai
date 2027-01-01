# Roll back a sing-box and FastAPI release

A release is **two image index digests**, one per service. Each index covers Linux amd64 and arm64. The workflows publish to GHCR and Docker Hub, keep `neko` and `neko-api` (or `neko-dev` and `neko-api-dev`) and add `<tag>-<commit>-<run ID>-<attempt>`. Even a rebuild of one commit can pick up new base images. Use the immutable `repository@sha256:…` references from the build summaries. When only one workflow runs, carry forward the unchanged service's digest from the tested pair.

Keep the pair with the deployment records outside Actions. Cleanup expires runs and artifacts. These instructions use the default Compose project, a Linux host, [crane](https://github.com/google/go-containerregistry/tree/main/cmd/crane) and jq. Run from the deployment directory with permission to read the Docker-owned files. Stop on any error.

## Capture and protect the deployed pair

Before pulling anything, identify the images of the **running containers**. Resolving a floating tag now can give a different build.

```sh
for service in sing-box sing-box-api; do
  id=$(docker inspect -f '{{.Image}}' "$(docker compose ps -q "$service")")
  echo "$service $id"
  docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$id"
done
docker compose exec -T sing-box-api alembic current
```

Choose each GHCR index from the corresponding output. If Docker only knows a platform digest, find the parent index in the build summary or via `crane digest REPOSITORY:BUILD_TAG`. Set `server` and `api` to the full candidate references. Depending on Docker's image store, the printed ID can be the index, platform manifest or image configuration digest. Match **one** of these per service, using the deployed architecture.

```sh
platform=linux/amd64  # or linux/arm64
for ref in "$server" "$api"; do
  echo "${ref##*@}"
  crane digest --platform "$platform" "$ref"
  crane manifest --platform "$platform" "$ref" | jq -er .config.digest
done
```

If there is no match, keep the running images and resolve the discrepancy first. On a release workstation logged into GHCR with package write access, use the verified references. Designate the tested rollback pair **before** advancing either tag.

```sh
umask 077
backup=$(mktemp -d "$HOME/neko-backup.XXXXXXXX")
sh scripts/image-pair.sh --retain "$server" "$api" > "$backup/pair.yaml"
```

The script checks both platform manifests for each index, adds a `rollback-<digest hex>` tag to each and checks it resolves to the supplied digest. Shared images keep the same protection across releases. The scheduled GHCR cleanup on the default branch must include the `rollback-*` exclusion before relying on it. It protects these indexes and their children independently of the four-version limit. Normal build tags can age out. Keep the protected tags while any deployment needs them. Docker Hub has separate retention rules.

Store the generated Compose override on the deployment host with the backup. No registry write credentials are needed there. After the convenient tags advance and again after cleanup, set `server` and `api` from the saved file, then verify on a machine with registry read access.

```sh
sh scripts/image-pair.sh "$server" "$api" > "$backup/check.yaml" &&
  cmp "$backup/pair.yaml" "$backup/check.yaml"
docker compose -f docker-compose.yaml -f "$backup/pair.yaml" config --images
docker compose -f docker-compose.yaml -f "$backup/pair.yaml" pull
```

For a candidate release, run the same script without `--retain` with its two digests and a **new** output path. Keep the old pair until the candidate passes the release checks.

## Take a consistent backup

Freeze writes and traffic. Stop FastAPI first, then stop sing-box gracefully so it flushes SSM counters. Check for a clean exit. This interrupts proxy connections. Use the same project name, bind paths and volume on recovery.

```sh
cp .env docker-compose.yaml "$backup/"
docker compose exec -T sing-box-api alembic current > "$backup/revision.txt"
docker compose stop sing-box-api
docker compose stop -t 60 sing-box
docker compose ps -a
cp -a ./data "$backup/data"
docker compose run --rm --no-deps -T --entrypoint tar sing-box -C /sing-box -cf - . > "$backup/config.tar"
tar -tf "$backup/config.tar" >/dev/null
sqlite3 -readonly "$backup/data/users.db" 'PRAGMA integrity_check;'
```

Expect `ok`. Save any Compose overrides too. Protect the backup off-host like a password. The whole volume includes hidden Init markers, Server config, Client template, SSM-only identities, counters, boot checkpoints, caches and any management secrets. The complete data directory includes SQLite journals, reset baselines, Mesh and WARP settings. A CSV export omits state. For a live SQLite-only copy use SQLite's `.backup` command. It cannot synchronize the volume with the database.

## Recover one or both services

Prefer keeping current data. Before reverting, save a separate current snapshot and the **newer** API digest, stop both services as above and pull the target pair. Keep the old Compose and environment values available for compatibility. Preserve current secrets and the original volume mapping. Never run `down -v`, remove the volume or clear the SSM cache for a rollback.

**Check the schema before starting the old API.** Its startup runs `alembic upgrade head`. An older image cannot handle a revision it doesn't know. Compare the current revision with the old image's head. These commands assume the default database path. Use the deployed path for a custom store.

```sh
docker run --rm "$api" alembic heads
docker run --rm -v "$PWD/data:/data" "$newer_api" alembic current
```

If both match, skip the downgrade. If the database is ahead, read the intervening migrations. Test on a copy first. Set `target` to the old API's exact revision. Use the **newer** API containing the downgrade steps, with the web server stopped.

```sh
trial=$(mktemp -d)
cp -a ./data "$trial/data"
docker run --rm -v "$trial/data:/data" "$newer_api" alembic downgrade "$target"
docker run --rm -v "$trial/data:/data" "$api" alembic current
sqlite3 -readonly "$trial/data/users.db" 'PRAGMA integrity_check;'
```

Keep the private parent directory intact. Verify users, credentials, reset baselines and settings on the copy, then remove the trial directory and its contents. Going from `0010` to `0009` drops local loopback settings. Going from `0009` to `0008` drops saved client log levels. Going from `0008` to `0007` drops Last activity timestamps. Going from `0007` to `0006` drops identity references and username reuse warnings. Restart sing-box before relying on attribution after a downgrade and re-upgrade. Going from `0006` to `0005` drops Mesh host aliases. If acceptable, run the tested downgrade against `"$PWD/data:/data"` in place of `"$trial/data:/data"` and verify again. Never use `alembic stamp` to bypass missing migrations.

If a downgrade is unsafe, stay on the newer image or restore the matched pre-upgrade snapshot. Restoring loses changes since the snapshot, including revocations and traffic. With both services stopped, move the current data directory aside and copy back the saved directory with `cp -a`. Restore the matching configuration archive into the existing volume after moving its current contents, including hidden files, to safe storage. Avoid mixing newer files or journals with the backup. Recheck access decisions before admitting clients.

Use the saved pair for both services, or generate an override with the unaffected service's current digest for a one-image rollback. Run only the lines for the services being recovered if their peers are still running.

```sh
export COMPOSE_FILE="docker-compose.yaml:$backup/pair.yaml"
docker compose config --images
docker compose up -d --no-deps sing-box
docker compose up -d --no-deps sing-box-api
docker compose exec -T sing-box-api alembic current
```

Keep using the selected override for future Compose commands until intentionally switching releases. A fresh shell needs the same `COMPOSE_FILE`.

## Verify before reopening traffic

- Compare the running images with the saved pair. Check the actual merged server settings and listeners. For the shipped images, inspect without printing passwords.

  ```sh
  docker compose exec -T sing-box sh -ec '
    dir=$(mktemp -d /dev/shm/check.XXXXXX)
    trap "rm -rf $dir" EXIT
    sing-box merge -C /sing-box/server "$dir/server.json" >/dev/null
    jq "{clash: .experimental.clash_api.external_controller,
         services: [.services[]? | {type, listen, listen_port}],
         multiplex: [.inbounds[] | select(.type == \"shadowsocks\") | .multiplex.enabled]}" "$dir/server.json"
    netstat -lnt
  '
  docker compose ps
  ```

- The merged persistent files show what a legacy image can restore. Check the running configuration too if Init stages a copy. Look for Clash on 7777, SSM on 8888, the native API on 9091 and any custom listeners. Only ShadowTLS should be published on the host. Check Caddy and proxy-client isolation separately. Older builds may lack the private-address protections, restore Clash or enable Shadowsocks multiplexing. Keep traffic blocked until management access is isolated. Recheck multiplexing with the intended clients before relying on disconnect behavior.
- An older server can ignore `SING_BOX_DISABLE_MULTIPLEX`. For an image that stages a config, read the managed inbound's `multiplex.enabled` from `/dev/shm/sing-box.*/server.json` without printing credentials. For older images that run the persistent config, use the merged settings above. Verify that a real multiplexing client is rejected before enabling connection control. [Transport test and gate](upgrade.md#shadowsocks-multiplexing-for-the-control-release)
- Compare authenticated admin Usage against raw SSM counters and reset baselines. Confirm SSM-only users, disabled users, PSKs, Mesh routing and WARP settings. Fetch a profile with an existing credential and test TCP and UDP-over-TCP. Keep secrets out of logs and release notes.

## Disposable drill

Run `sh scripts/image-pair.test.sh` with crane and jq. It creates a loopback registry, retains a pair, moves the server tag independently, then moves the API tag and resolves the original digests and both architectures again. It also deletes a platform manifest and checks that verification fails.

For the data drill on 2026-12-24, the following GHCR indexes were resolved for both Linux platforms. They identify the test inputs. Operators designate their own retained pair.

| Service | Release digest (SHA-256) | Development digest (SHA-256) |
|---|---|---|
| sing-box | `508ba4b4754a521fa8669260115a15dba074e68dc544f643fe70bda86e9c8988` | `cc99dd0653bcbe6634f647b39b53a94a4d4e6dd0558d3e6494d8cdf7753c67af` |
| FastAPI | `74d9d38a58b939929969fc18dc1c3452d19831d6142a3a4abf0cf4ce5c861dfc` | `f7bd1e944b86ea4f8edeb52d08689a85f1a35120839c2e2dcea68d5d35b5fd73` |

The drill copied all four indexes by digest to a loopback registry with `crane copy`. It retained the release pair with `--retain`, moved each local release tag to its development image in turn and checked that both rollback tags still resolved to the original digests. The recovered override matched the saved file byte for byte. The rollback used fresh exports of those retained digests. No public tags were changed for the drill.

The host lacked a Docker daemon. The drill used `crane export --platform linux/amd64` and ran the images' entrypoints, sing-box binaries (1.14.10 and 1.14.11), Python runtimes, Alembic and FastAPI directly with loopback listeners and disposable directories. Compose resolved the override separately.

1. Start the release pair with a stored user, Mesh and WARP settings and an SSM-only user. Seed raw upload/download of 700/1100 bytes and a 100/300 reset baseline for the stored user, 50/80 for the other. Save SQLite with its backup API and copy the stopped volume.
2. Upgrade sing-box, upgrade FastAPI, revert sing-box, then revert FastAPI. Repeat in reverse order, starting FastAPI first. Reuse the same directories. SSM answered before FastAPI started in the first sequence. The API served the sign-in form before sing-box started in the second. All nine boots returned 600/800 and 50/80 through the authenticated admin endpoint. Raw SSM users and counters, credentials, SQLite rows, server files and client outbounds matched. The boot log grew by one record per start. Clash listened and server multiplexing was enabled on the legacy configuration.
3. Both API images used revision `0006`. Separately downgrade the disposable database to `0005` with the development API. Credentials and reset baselines survived, aliases were removed. Restore the matched backups and restart the release pair. The original rows, aliases and counters returned and SQLite integrity passed.
