#!/usr/bin/env bash
set -euo pipefail

echo "\`$TAG-$BUILD\`" >> "$GITHUB_STEP_SUMMARY"
for repo in "$REGISTRY/$IMAGE_NAME" "docker.io/$IMAGE_NAME"; do
  docker buildx imagetools inspect "$repo@$DIGEST" --raw | jq -er -f scripts/image-platforms.jq
  echo "- \`$repo@$DIGEST\`" >> "$GITHUB_STEP_SUMMARY"
done
