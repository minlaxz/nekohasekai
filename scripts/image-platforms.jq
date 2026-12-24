# Ignore BuildKit attestations and require both Linux images.
("amd64", "arm64") as $arch |
first(.manifests[] | select(.platform.os == "linux" and .platform.architecture == $arch) | .digest)
// error("Missing linux/\($arch) manifest")
