#!/bin/sh
set -e

ROOT="${SING_BOX_ROOT:-/sing-box}"
DEFAULTS="${SING_BOX_DEFAULTS:-/defaults}"   # image copy; lives outside the volume mount
SERVER_IN="$ROOT/server/inbounds.json"
CLIENT_OUT="$ROOT/client/outbounds.json"

die() { echo "entrypoint: $*" >&2; exit 1; }

secret=sing-box-api.secret
marker=.sing-box-api-initialized
replace_secret() (
    umask 077
    key=$(mktemp "$secret.XXXXXX") || exit 1
    trap 'rm -f "$key"' EXIT
    od -An -v -N32 -tx1 /dev/urandom | tr -d ' \n' > "$key" || exit 1
    [ "$(wc -c < "$key")" -eq 64 ] && mv -fT "$key" "$secret"
)

# Operator command only. The running listener reads its key at the next boot.
if [ "${1:-}" = rotate-api-secret ]; then
    cd "$ROOT"
    [ -f "$marker" ] || die "native API credential not initialized"
    replace_secret || die "native API credential rotation failed"
    exit 0
fi

# Deploy values. Compose refuses to start without them; checked here too for runs outside compose.
for v in SHADOWSOCKS_PORT SHADOWSOCKS_PASSWORD SHADOWTLS_PORT SHADOWTLS_SNI SHADOWTLS_PASSWORD; do
    eval "[ -n \"\${$v:-}\" ]" || die "$v is required"
done

# Both sing-box sides take the SS-2022 server PSK as exactly 16 base64-encoded bytes (#24).
[ "$(printf %s "$SHADOWSOCKS_PASSWORD" | base64 -d 2>/dev/null | wc -c | tr -d ' ')" = 16 ] \
    || die "SHADOWSOCKS_PASSWORD must be 16 base64-encoded bytes: openssl rand -base64 16"

# jq in-place edit
jqi() { # jqi <file> <filter> [jq args...]
    f="$1"; shift
    jq "$@" > "$f.tmp" < "$f" && mv "$f.tmp" "$f"
}

# ---- seed persistent dirs (once) ----
for d in server client cache; do
    if [ ! -f "$ROOT/$d/.initialized" ]; then
        mkdir -p "$ROOT/$d"
        cp -a "$DEFAULTS/$d/." "$ROOT/$d/"
        touch "$ROOT/$d/.initialized"
    fi
done
# pre-#14 images seeded from *.default dirs inside the volume; they are stale and unused now
for d in "$ROOT"/*.default; do
    [ -d "$d" ] && rm -rf "$d" && echo "entrypoint: removed stale $d"
done

# ---- every start: Template refresh (#14) ----
# outbounds.json holds Deploy values and is never refreshed;
# every other client file is copied from the image. Additive: files dropped from the image linger.
for f in "$DEFAULTS"/client/*.json; do
    case "$f" in */outbounds.json) ;; *) cp -a "$f" "$ROOT/client/" ;; esac
done
# outbounds.json: append outbounds the image added (matched by tag) so new groups reach old volumes;
# existing entries and their deploy values are left alone
jqi "$CLIENT_OUT" --slurpfile img "$DEFAULTS/client/outbounds.json" \
    '(.outbounds | map(.tag)) as $have
    | .outbounds += [$img[0].outbounds[] | select(.tag as $t | $have | index($t) | not)]'

# ---- first-init only: ports + SNI ----
if [ ! -f "$ROOT/server/.configured" ]; then
    # ShadowTLS is transport only; one shared handshake password for everyone.
    # Per-user auth happens in the Shadowsocks inbound (ssm-api).
    jqi "$SERVER_IN" \
        --argjson ss "$SHADOWSOCKS_PORT" --argjson stls "$SHADOWTLS_PORT" \
        --arg sni "$SHADOWTLS_SNI" --arg pw "$SHADOWTLS_PASSWORD" \
        '.inbounds[0].listen_port = $ss
        | .inbounds[1].listen_port = $stls
        | .inbounds[1].handshake.server = $sni
        | .inbounds[1].users = [{name: "shadowtls", password: $pw}]'

    # No client reaches the Shadowsocks port directly: ShadowTLS carries it (#30).
    jqi "$CLIENT_OUT" \
        --argjson stls "$SHADOWTLS_PORT" --arg sni "$SHADOWTLS_SNI" --arg pw "$SHADOWTLS_PASSWORD" \
        '(.outbounds[] | select(.tag == "shadowtls")) |= (
            .server_port = $stls | .tls.server_name = $sni | .password = $pw)'

    touch "$ROOT/server/.configured"
    echo "entrypoint: configured ports ss=$SHADOWSOCKS_PORT shadowtls=$SHADOWTLS_PORT sni=$SHADOWTLS_SNI"
fi

# ---- once: Shadowsocks 2022 (#24) ----
# Own gate, so a volume configured before #24 is upgraded on its next start.
# The server PSK comes from .env and is written to the inbound and to the client Shadowsocks
# outbound; the API appends ":<user key>" per Profile config. The ssm-api cache holds users under
# their old keys, which the new method cannot decode, so it is reset; the API reseeds every user
# from its User records on its next start (traffic counters restart from zero).
if [ ! -f "$ROOT/server/.ss2022" ]; then
    method=$(jq -r '.inbounds[0].method' "$DEFAULTS/server/inbounds.json")
    jqi "$SERVER_IN" --arg m "$method" --arg pw "$SHADOWSOCKS_PASSWORD" \
        '(.inbounds[] | select(.tag == "shadowsocks")) |= (.method = $m | .password = $pw)'
    jqi "$CLIENT_OUT" --arg m "$method" --arg pw "$SHADOWSOCKS_PASSWORD" \
        '(.outbounds[] | select(.type == "shadowsocks")) |= (.method = $m | .password = $pw)'
    cp "$DEFAULTS/cache/ssm-cache.json" "$ROOT/cache/ssm-cache.json"
    touch "$ROOT/server/.ss2022"
    echo "entrypoint: configured shadowsocks method=$method"
fi

# ---- every start: public IPv4 ----
ip="$PUBLIC_IP"
if [ -z "$ip" ]; then
    for url in http://checkip.amazonaws.com http://api.ipify.org http://ifconfig.me/ip; do
        ip=$(wget -qO- -T 5 "$url" 2>/dev/null | tr -d '[:space:]') && [ -n "$ip" ] && break
    done
fi
echo "$ip" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' \
    || die "could not detect public IPv4 (got '$ip'); set PUBLIC_IP to override"
jqi "$CLIENT_OUT" --arg ip "$ip" \
    '(.outbounds[] | select(.tag == "shadowtls")).server = $ip'
echo "entrypoint: public ip $ip"

# Keep relative paths (notably the SSM cache) rooted in the volume. Use sing-box's
# own merge order for operator fragments and validate before overriding anything.
cd "$ROOT"
# Docker mounts /dev/shm as tmpfs even with an older Compose file. The shell
# cleans up on setup failure. After exec, the mount lasts until container stop.
runtime=$(mktemp -d "${TMPDIR:-/dev/shm}/sing-box.XXXXXX")
trap 'rm -rf "$runtime"' EXIT
sing-box merge -C server "$runtime/server.json"
# Drop inherited API entries before checking the proxy. An old listener may
# allow anonymous access or depend on a TLS certificate that no longer exists.
existing_api=$(jq 'any(.services[]?; .type == "api")' "$runtime/server.json")
# Retire the server controller and UI in the protected base, including on
# opt-out and bind fallback. Leave the deployed files intact for rollback.
jqi "$runtime/server.json" '
    del(.experimental.clash_api)
    | if .services then .services |= map(select(.type != "api")) else . end'
sing-box check -C "$runtime"

# sing-box uses the index in the merged inbound list for an empty tag.
ss_inbounds=$(jq -c '[.inbounds | to_entries[] | select(.value.type == "shadowsocks")
    | {index: .key, tag: (if (.value.tag // "") == "" then (.key | tostring) else .value.tag end)}]' \
    "$runtime/server.json")
ss_tags=$(printf '%s\n' "$ss_inbounds" | jq -c 'map(.tag)')
managed_inbound=$(jq -ec --argjson ss "$ss_inbounds" '
    [.services[]? | select(.type == "ssm-api") | .servers["/"]] as $mapped
    | [$ss[] | select(.tag as $tag | $mapped | index($tag) != null)]
    | select(length == 1) | .[0]' "$runtime/server.json") || managed_inbound=

# Apply the control-release restriction to the protected proxy before adding the optional listener.
if [ "${SING_BOX_DISABLE_MULTIPLEX:-false}" = true ]; then
    [ -n "$managed_inbound" ] || die "cannot identify managed Shadowsocks inbound to disable multiplexing"
    jqi "$runtime/server.json" --argjson inbound "$managed_inbound" \
        '.inbounds[$inbound.index].multiplex.enabled = false'
fi

# Resolve before testing IPs, ahead of any operator route. Pin UDP flows to
# the checked destination. Move an existing identical rule instead of adding it twice.
jqi "$runtime/server.json" --arg level "${SING_BOX_LOG_LEVEL:-warn}" --argjson ss "$ss_tags" '
    .log.level = $level
    | [
        $ss[] as $tag
        | {inbound: $tag, action: "resolve"},
          {inbound: $tag, ip_is_private: true, action: "reject"},
          {inbound: $tag, network: "udp", action: "route-options", udp_connect: true}
      ] as $guards
    | if $guards == [] then error("missing Shadowsocks inbound") else . end
    | .route.rules = $guards + ((.route.rules // []) - $guards)'
sing-box check -C "$runtime"

port=${SING_BOX_API_PORT:-9091}
api_conflict() {
    jq -r --argjson ss "$ss_tags" --arg port "$port" --arg published "$SHADOWTLS_PORT" '
    def controller_port: select(type == "string") | split(":") | last | tonumber?;
    [.inbounds[], .services[]?] as $listeners
    | if any($listeners[]; .tag == "native-api") then "reserved tag in use"
      elif ($port | test("^[1-9][0-9]{0,4}\\z") | not) or ($port | tonumber) > 65535 then "invalid port"
      elif ($published | test("^[0-9]+\\z") | not) then "unknown published port"
      elif ([$listeners[].listen_port, ($published | tonumber),
             (.experimental.v2ray_api.listen | controller_port),
             (.experimental.debug.listen | controller_port)] | index($port | tonumber)) then "port conflict"
      # Only Shadowsocks has isolation rules. ShadowTLS must hand off to it.
      elif any(.inbounds[]; if .type == "shadowtls" then (.detour as $d | $ss | index($d) == null)
                             else .type != "shadowsocks" or .detour != null end)
        or (.endpoints // [] | length > 0)
        or any(.outbounds[]?; .type != "direct")
        or ([.services[]? | select(.type == "ssm-api") | .listen] as $bind
            | $bind != ["0.0.0.0"] and $bind != ["127.0.0.1"])
        or any(.route.rules[]?; .override_address and
              (.action == "route-options" or (.override_port // 0) == 0 or .override_port == ($port | tonumber)))
      then "cannot verify proxy isolation"
      else "" end' "$runtime/server.json"
}

# The marker survives credential loss. Never replace an established key on boot.
initialize_secret() (
    umask 077
    if [ ! -e "$marker" ]; then
        if [ ! -e "$secret" ] && [ ! -L "$secret" ]; then
            replace_secret || exit 1
        fi
        touch "$marker" || exit 1
    fi
    [ -f "$secret" ] && [ ! -L "$secret" ] &&
        [ "$(stat -c %a:%u:%h:%s "$secret")" = "600:$(id -u):1:64" ] &&
        jq -en --rawfile key "$secret" '$key | test("^[0-9a-f]{64}$")' >/dev/null
)

warn_api() { echo "entrypoint: warning: native API disabled ($1)" >&2; }
if ! initialize_secret; then
    warn_api "missing or invalid credential"
elif [ "$existing_api" = true ]; then
    warn_api "existing API entry"
elif [ "${SING_BOX_API_ENABLED:-true}" = true ]; then
    problem=$(api_conflict) || problem="cannot verify proxy isolation"
    if [ -n "$problem" ]; then
        warn_api "$problem"
    elif jq -e --rawfile key "$secret" --argjson port "$port" '
        if ($key | test("^[0-9a-f]{64}\\z")) then
            (.services[] | select(.type == "ssm-api") | .listen) as $listen
            | .services += [{type:"api", tag:"native-api", listen:$listen,
                           listen_port:$port, secret:$key, dashboard:false}]
        else error("invalid credential") end' "$runtime/server.json" > "$runtime/candidate" &&
        sing-box check -c "$runtime/candidate" >/dev/null 2>&1; then
        mv "$runtime/server.json" "$runtime/protected"
        mv "$runtime/candidate" "$runtime/server.json"
    else
        warn_api "configuration check failed"
    fi
fi

# Export only the effective SSM mapping. Legacy volumes can use an implicit numeric tag.
# Failure to publish the tag must leave proxy service and instance monitoring available.
publish_inbound() (
    [ -n "$managed_inbound" ] || exit 1
    file=$(mktemp sing-box-api.inbound.XXXXXX) || exit 1
    trap 'rm -f "$file"' EXIT
    printf '%s\n' "$managed_inbound" | jq -ec '.tag' > "$file" &&
        mv -fT "$file" sing-box-api.inbound
)
if ! publish_inbound; then
    rm -f sing-box-api.inbound || true
    echo "entrypoint: warning: cannot identify managed inbound for user activity" >&2
fi

publish_control_boot() (
    file=$(mktemp cache/ssm-control-boot.XXXXXX) || exit 1
    trap 'rm -f "$file"' EXIT
    stat -c %s cache/ssm-boots > "$file" && mv -fT "$file" cache/ssm-control-boot
)

# Record the checkpoint this boot restores so FastAPI can recover pending Usage resets
# and start a new Last activity baseline.
record_boot() {
    cache=cache/ssm-cache.json
    if [ -f "$cache" ]; then
        digest=$(sha256sum < "$cache")
    else
        digest=$(printf '' | sha256sum)
    fi
    printf '%s\n' "${digest%% *}" >> cache/ssm-boots
    # A Phase 2 image appends a checkpoint but leaves this offset behind.
    # Missing or stale evidence keeps the API read-only, including after rollback.
    if [ "${SING_BOX_DISABLE_MULTIPLEX:-false}" = true ]; then
        publish_control_boot || echo "entrypoint: warning: cannot publish connection control readiness" >&2
    fi
}

# sing-box check doesn't bind. On 1.14.2 a failed API bind is reported by the
# tagged service after ssm-api starts. Stream logs without storing them and
# retry only that failure, under the same boot checkpoint.
watch_startup() {
    native_failure=false
    while IFS= read -r line; do
        case "$line" in
            *FATAL*"start service: finish-start service/api[native-api]:"*) native_failure=true ;;
            *) printf '%s\n' "$line" >&2 ;;
        esac
    done
    "$native_failure"
}

reload_server() {
    if sing-box check -C "$runtime"; then
        reload=true
        kill -TERM "$server" 2>/dev/null || :
    fi
}

wait_server() {
    reload=false
    # Let sing-box flush the cache before closing or starting a new instance.
    trap 'kill -TERM "$server" 2>/dev/null || :; wait "$server"; exit $?' INT TERM
    trap reload_server HUP
    while :; do
        wait "$server" && status=0 || status=$?
        kill -0 "$server" 2>/dev/null || break
    done
    trap - INT TERM HUP
}

[ ! -f "$runtime/protected" ] || mkfifo "$runtime/stderr"
record_boot
while :; do
    if [ -f "$runtime/protected" ]; then
        watch_startup < "$runtime/stderr" &
        watcher=$!
        sing-box run -C "$runtime" 2> "$runtime/stderr" &
        server=$!
        wait_server
        if wait "$watcher" && [ "$status" -ne 0 ] && [ "$reload" = false ]; then
            warn_api "listener startup failed"
            mv "$runtime/protected" "$runtime/server.json"
            continue
        fi
    else
        sing-box run -C "$runtime" &
        server=$!
        wait_server
    fi
    [ "$reload" = true ] || exit "$status"
    record_boot
done
