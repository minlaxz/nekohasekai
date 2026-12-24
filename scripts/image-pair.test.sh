#!/bin/sh
# Offline release drill using an in-memory OCI registry (crane, jq).
set -eu
cd "$(dirname "$0")"
tmp=$(mktemp -d)
crane registry serve --address 127.0.0.1:0 >"$tmp/registry.log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; rm -rf "$tmp"' EXIT
for _ in $(seq 1 50); do
    port=$(awk '/serving on port/ {print $NF; exit}' "$tmp/registry.log")
    [ -z "$port" ] || break
    sleep 0.1
done
repo="127.0.0.1:${port:?registry failed to start}/test"
tar -cf "$tmp/empty.tar" -T /dev/null
crane append -f "$tmp/empty.tar" -t "$repo:base" >/dev/null
publish() {
    for arch in amd64 arm64; do
        crane mutate "$repo:base" --set-platform "linux/$arch" -l "version=$2" -t "$repo:$arch"
    done
    crane index append -m "$repo:amd64" -m "$repo:arm64" -t "$repo:$1"
}
publish neko server1 >>"$tmp/build.log" 2>&1
publish neko-api api1 >>"$tmp/build.log" 2>&1
server=$(crane digest "$repo:neko")
api=$(crane digest "$repo:neko-api")
sh image-pair.sh --retain "$repo@$server" "$repo@$api" >"$tmp/saved.yaml"

# Only the server advances. The next pair can reuse the old API.
publish neko server2 >>"$tmp/build.log" 2>&1
next=$(crane digest "$repo:neko")
[ "$server" != "$next" ]
sh image-pair.sh "$repo@$next" "$repo@$api" >"$tmp/next.yaml"
grep -Fq "$repo@$next" "$tmp/next.yaml"
grep -Fq "$repo@$api" "$tmp/next.yaml"

publish neko-api api2 >>"$tmp/build.log" 2>&1
[ "$api" != "$(crane digest "$repo:neko-api")" ]
for digest in "$server" "$api"; do
    [ "$(crane digest "$repo:rollback-${digest#sha256:}")" = "$digest" ]
done
sh image-pair.sh "$repo@$server" "$repo@$api" >"$tmp/recovered.yaml"
cmp "$tmp/saved.yaml" "$tmp/recovered.yaml"
if sh image-pair.sh "$repo:neko" "$repo:neko-api" >"$tmp/invalid.yaml" 2>/dev/null; then
    echo "accepted a floating tag" >&2
    exit 1
fi
[ ! -s "$tmp/invalid.yaml" ]
# An index can survive while cleanup has broken one architecture.
arm=$(crane digest --platform linux/arm64 "$repo@$server")
crane delete "$repo@$arm"
if sh image-pair.sh "$repo@$server" "$repo@$api" >"$tmp/broken.yaml" 2>/dev/null; then
    echo "accepted an index with a missing arm64 manifest" >&2
    exit 1
fi
[ ! -s "$tmp/broken.yaml" ]
echo "image-pair.test: ok"
