FROM ghcr.io/sagernet/sing-box:v1.14.2@sha256:afbffd294c5eb3519cc7b4587299ef189bb0a2ca2f667cb6301fdb6b9bce9558

RUN apk add --no-cache jq

WORKDIR /sing-box

# Kept outside /sing-box so the volume mount never hides them (#14).
COPY cache /defaults/cache
COPY server /defaults/server
COPY client /defaults/client

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
