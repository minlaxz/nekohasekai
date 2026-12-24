#!/usr/bin/env bash
set -euo pipefail

echo "\`$TAG-$BUILD\`" >> "$GITHUB_STEP_SUMMARY"
for repo in "$REGISTRY/$IMAGE_NAME" "docker.io/$IMAGE_NAME"; do
  docker buildx imagetools inspect "$repo@$DIGEST" --raw | jq -e '
    [.manifests[].platform | select(.os == "linux") | .architecture]
    | contains(["amd64", "arm64"])'
  echo "- \`$repo@$DIGEST\`" >> "$GITHUB_STEP_SUMMARY"
done
