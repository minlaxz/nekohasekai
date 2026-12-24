#!/bin/sh
# Emit a Compose override only after both multi-platform images resolve.
set -eu
retain=false
if [ "${1:-}" = --retain ]; then
    retain=true
    shift
fi
if [ "$#" -ne 2 ]; then
    echo "usage: $0 [--retain] SERVER@sha256:... API@sha256:..." >&2
    exit 2
fi

for ref do
    if ! jq -en --arg ref "$ref" '$ref | test("^[a-z0-9._:-]+(/[a-z0-9._-]+)+@sha256:[a-f0-9]{64}\\z")' >/dev/null; then
        echo "Expected a repository and immutable index digest (repository@sha256:...)" >&2
        exit 2
    fi
    repo=${ref%@*}
    index=$(crane manifest "$ref")
    for arch in amd64 arm64; do
        child=$(printf '%s\n' "$index" | jq -er --arg arch "$arch" '
            .manifests[] | select(.platform.os == "linux" and .platform.architecture == $arch) | .digest')
        crane manifest "$repo@$child" >/dev/null
    done
done

if "$retain"; then
    for ref do
        tag="rollback-${ref##*@sha256:}"
        crane tag "$ref" "$tag" >&2
        [ "$(crane digest "${ref%@*}:$tag")" = "${ref##*@}" ]
    done
fi

printf 'services:\n  sing-box:\n    image: %s\n  sing-box-api:\n    image: %s\n' "$1" "$2"
