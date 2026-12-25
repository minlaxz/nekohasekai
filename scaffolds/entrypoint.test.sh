#!/bin/sh
# Runs entrypoint.sh against temp dirs with `sing-box run` stubbed.
# Set SING_BOX or add sing-box to PATH for real config merging and validation.
# Asserts: once-only seed + deploy values persist; non-outbounds client files refresh from the
# image defaults on every start (#14); ShadowTLS as the sole transport without Hysteria2
# settings; SS-2022 on a fresh volume and on a volume configured
# before #24: method, server PSK on both sides, cache reset (#24).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
real=$(command -v "${SING_BOX:-sing-box}" || true)
if [ -n "${SING_BOX:-}" ] && [ -z "$real" ]; then echo "Missing $SING_BOX" >&2; exit 1; fi
if [ -n "$real" ]; then real=$(realpath "$real"); fi
unset SING_BOX_LOG_LEVEL SING_BOX_API_ENABLED SING_BOX_API_PORT SING_BOX_DISABLE_MULTIPLEX

sspw=AAAAAAAAAAAAAAAAAAAAAA==  # 16 zero bytes: a well-formed SS-2022 server PSK
mkdir -p "$tmp/bin" "$tmp/defaults"
export real
cat > "$tmp/bin/sing-box" <<'EOF'
#!/bin/sh
set -eu
if [ "$1" = run ]; then
    [ "$PWD" = "$SING_BOX_ROOT" ]
    [ "$2" = -C ] && [ "$3" != "$SING_BOX_ROOT/server" ] || exit 1
    cp "$3"/*.json "$SING_BOX_ROOT/ran.json"
    exit 0
fi
[ -z "$real" ] || exec "$real" "$@"
# The fixtures have one file per section. Only the real binary tests merging and validation.
case "$1" in
    check) exit 0 ;;
    merge) jq -s 'add' "$3"/*.json > "$4"; exit ;;
esac
echo "entrypoint.test: unexpected sing-box command: $*" >&2
exit 1
EOF
chmod +x "$tmp/bin/sing-box"
for d in cache server client; do cp -R "$here/$d" "$tmp/defaults/$d"; done

run() { # run <root> <shadowsocks port>
    PATH="$tmp/bin:$PATH" SING_BOX_ROOT="$1" SING_BOX_DEFAULTS="$tmp/defaults" TMPDIR="$tmp" \
    SHADOWSOCKS_PORT="$2" SHADOWSOCKS_PASSWORD="${SHADOWSOCKS_PASSWORD-$sspw}" \
    SHADOWTLS_PORT=2222 SHADOWTLS_SNI=x.org SHADOWTLS_PASSWORD=pw \
    PUBLIC_IP=1.2.3.4 \
    sh "$here/entrypoint.sh" >/dev/null
}
is() { # is <file> <jq filter> <want>
    got=$(jq -c "$2" "$1" | tr -d '"')
    [ "$got" = "$3" ] || { echo "entrypoint.test: FAIL $1: $2 = $got, want $3" >&2; exit 1; }
}
no() { # no <grep -E pattern> <file>...
    if grep -Eq "$@"; then echo "entrypoint.test: FAIL found $1" >&2; exit 1; fi
}
ob() { echo ".outbounds[] | select(.tag == \"$1\")"; }
# SS-2022 state both sides must agree on (#24)
ss2022_ok() { # ss2022_ok <root>
    srv="$1/server/inbounds.json"; cli="$1/client/outbounds.json"
    is "$srv" '.inbounds[0] | [.tag, .method, .password, .managed]' "[shadowsocks,2022-blake3-aes-128-gcm,$sspw,true]"
    is "$cli" '[.outbounds[] | select(.type == "shadowsocks") | [.method, .password]] | unique' "[[2022-blake3-aes-128-gcm,$sspw]]"
    is "$1/cache/ssm-cache.json" '.endpoints["/"] | [.users, .user_uplink, .global_uplink]' '[{},{},0]'
    no xchacha20 "$srv" "$cli"
}
protected() {
    is "$1/ran.json" '.experimental | has("clash_api")' false
    is "$1/ran.json" '.experimental.cache_file | [.enabled,.path,.store_dns]' '[true,cache.db,true]'
    is "$1/ran.json" '[.route.rules[] | select(.inbound == "shadowsocks") | .action]' '[resolve,reject,route-options]'
    is "$1/ran.json" '.route.rules[1].ip_is_private' true
    is "$1/ran.json" '.route.rules[2].udp_connect' true
}
# Retirement must not require any Hysteria2 deploy values.
unset HYSTERIA2_PORT HYSTERIA2_PASSWORD HYSTERIA2_OBFS_PASSWORD

# ---- fresh volume ----
root="$tmp/root"; out="$root/client/outbounds.json"
if (SHADOWSOCKS_PASSWORD='' run "$tmp/nopw" 1111) 2>"$tmp/err"; then echo "entrypoint.test: FAIL start without SHADOWSOCKS_PASSWORD" >&2; exit 1; fi
grep -q "SHADOWSOCKS_PASSWORD is required" "$tmp/err" || { echo "entrypoint.test: FAIL wrong error: $(cat "$tmp/err")" >&2; exit 1; }

if (SHADOWSOCKS_PASSWORD=short run "$tmp/badpw" 1111) 2>"$tmp/err"; then echo "entrypoint.test: FAIL start with a short SHADOWSOCKS_PASSWORD" >&2; exit 1; fi
grep -q "16 base64-encoded bytes" "$tmp/err" || { echo "entrypoint.test: FAIL wrong error: $(cat "$tmp/err")" >&2; exit 1; }

run "$root" 1111
protected "$root"
secret="$root/sing-box-api.secret"
[ "$(stat -c %a "$secret")" = 600 ]
[ "$(wc -c < "$secret")" -eq 64 ] && grep -Eq '^[a-f0-9]{64}$' "$secret"
cp "$secret" "$tmp/first-secret"
is "$root/ran.json" '.log | [.level, .timestamp]' '[warn,true]'
is "$root/ran.json" '.inbounds | map(.listen_port)' '[1111,2222]'
is "$root/ran.json" '.services | map(select(.type == "ssm-api").cache_path)' '[cache/ssm-cache.json]'
is "$root/ran.json" '.services | map(.type)' '[ssm-api,api]'
is "$root/ran.json" '.inbounds[0].multiplex.enabled' false
[ "$(cat "$root/cache/ssm-control-boot")" = 65 ]
is "$root/ran.json" '.experimental.cache_file.path' cache.db
digest=$(sha256sum < "$root/cache/ssm-cache.json")
[ "$(cat "$root/cache/ssm-boots")" = "${digest%% *}" ]
is "$out" "$(ob shadowtls) | [.server, .server_port, .tls.server_name, .password]" '[1.2.3.4,2222,x.org,pw]'
is "$out" '[.outbounds[].tag]' '[shadowsocks-uot,shadowtls,direct,All Outbounds,Remote DNS Detour]'
is "$root/server/inbounds.json" '.inbounds[0] | [.tag, .listen]' '[shadowsocks,127.0.0.1]'
is "$root/server/route.json" '.route.rules[0]' '{inbound:shadowsocks,ip_is_private:true,action:reject}'
is "$root/server/inbounds.json" '[.inbounds[].tag]' '[shadowsocks,shadowtls]'
is "$out" "$(ob 'All Outbounds') | .outbounds" '[direct,shadowsocks-uot]'
is "$out" "$(ob 'Remote DNS Detour') | [.outbounds, .default, .interrupt_exist_connections]" '[[direct,shadowsocks-uot],direct,true]'
is "$root/client/dns.json" '.dns.servers[] | select(.tag == "dns-resolver").detour' shadowsocks-uot
is "$root/client/http_clients.json" '.http_clients[] | select(.tag == "proxy").detour' shadowsocks-uot
is "$out" "$(ob shadowsocks-uot) | [.detour, .udp_over_tcp.enabled]" '[shadowtls,true]'
no hysteria2 "$root/server/inbounds.json" "$root/server/route.json" "$out"
ss2022_ok "$root"
cmp "$root/client/experimental.json" "$here/client/experimental.json"
cp "$root/server/inbounds.json" "$tmp/in1"; cp "$root/server/route.json" "$tmp/route1"

# image update: new route.json + new outbounds.json in defaults
jq '.marker = "v2"' "$tmp/defaults/client/route.json" > "$tmp/r" && mv "$tmp/r" "$tmp/defaults/client/route.json"
jq '.marker = "v2" | .outbounds += [{type: "selector", tag: "NEW", outbounds: ["direct"]}]' "$tmp/defaults/client/outbounds.json" > "$tmp/o" && mv "$tmp/o" "$tmp/defaults/client/outbounds.json"
n=$(jq '.outbounds | length' "$out")

run "$root" 9999
is "$root/client/route.json" '.marker' v2      # refreshed from image
is "$out" '.marker' null                       # not overwritten
is "$out" "$(ob shadowtls) | .server_port" 2222  # deploy value survives
is "$out" '.outbounds[-1].tag' NEW             # new outbound appended by tag
is "$out" '.outbounds | length' $((n + 1))
cp "$out" "$tmp/out2"
run "$root" 9999
[ "$(wc -l < "$root/cache/ssm-boots")" -eq 3 ]
cmp "$out" "$tmp/out2"                         # idempotent
cmp "$root/server/inbounds.json" "$tmp/in1"    # same password, same port
cmp "$root/server/route.json" "$tmp/route1"
protected "$root"
ss2022_ok "$root"
cmp "$secret" "$tmp/first-secret"
SING_BOX_API_ENABLED=true run "$root" 9999
is "$root/ran.json" '.services[1] | [.type, .listen, .listen_port, .dashboard]' '[api,0.0.0.0,9091,false]'
jq -e --rawfile key "$secret" '.services[1].secret == $key' "$root/ran.json" >/dev/null
if grep -rFq -f "$secret" "$root/client" "$root/server"; then echo "secret leaked" >&2; exit 1; fi
[ -f "$root/server/.configured" ]

# Restrict only the staged SSM inbound, including during monitoring opt-out.
gated="$tmp/gated"
SING_BOX_DISABLE_MULTIPLEX=true run "$gated" 1111
[ "$(cat "$gated/cache/ssm-control-boot")" = 65 ]
is "$gated/ran.json" '.inbounds[0].multiplex.enabled' false
is "$gated/server/inbounds.json" '.inbounds[0].multiplex.enabled' true
cmp "$gated/client/experimental.json" "$here/client/experimental.json"
jq '.inbounds[0].multiplex.padding = true
    | .inbounds += [.inbounds[0] | .tag = "custom-ss" | .listen_port = 3333 | .managed = false]' \
    "$gated/server/inbounds.json" > "$tmp/gated-inbounds"
cp "$tmp/gated-inbounds" "$gated/server/inbounds.json"
SING_BOX_API_ENABLED=false SING_BOX_DISABLE_MULTIPLEX=true run "$gated" 1111
is "$gated/ran.json" '.inbounds | map(select(.type == "shadowsocks") | .multiplex.enabled)' '[false,true]'
is "$gated/ran.json" '.inbounds[0].multiplex.padding' true
cmp "$tmp/gated-inbounds" "$gated/server/inbounds.json"
SING_BOX_API_ENABLED=false SING_BOX_DISABLE_MULTIPLEX=false run "$gated" 1111
is "$gated/ran.json" '.inbounds | map(select(.type == "shadowsocks") | .multiplex.enabled)' '[true,true]'
jq '.services += [.services[0] | .tag = "ssm-secondary" | .listen_port = 8889 | .cache_path = "cache/secondary.json"]' \
    "$here/server/services.json" > "$gated/server/services.json"
SING_BOX_API_ENABLED=true SING_BOX_DISABLE_MULTIPLEX=true run "$gated" 1111 2>"$tmp/err"
grep -q 'native API disabled (cannot verify proxy isolation)' "$tmp/err"
is "$gated/ran.json" '.services | map(.type)' '[ssm-api,ssm-api]'
is "$gated/ran.json" '.inbounds | map(select(.type == "shadowsocks") | .multiplex.enabled)' '[false,true]'

# A valid custom SSM mapping without a managed root keeps the proxy available.
jq '.services[0].servers = {"/custom": "shadowsocks"}' "$here/server/services.json" > "$gated/server/services.json"
run "$gated" 1111 2>"$tmp/err"
grep -q 'cannot identify managed inbound' "$tmp/err"
[ ! -f "$gated/sing-box-api.inbound" ]
[ "$(cat "$gated/cache/ssm-control-boot")" != "$(stat -c %s "$gated/cache/ssm-boots")" ]
protected "$gated"

# Rotation publishes a new inode without running Init or changing the active configuration.
cp -R "$root/cache" "$tmp/before-rotation"
old_inode=$(stat -c %i "$secret")
SING_BOX_ROOT="$root" sh "$here/entrypoint.sh" rotate-api-secret >"$tmp/rotation" 2>&1
[ ! -s "$tmp/rotation" ]
[ "$(stat -c %i "$secret")" != "$old_inode" ]
[ "$(stat -c %a:%h:%s "$secret")" = 600:1:64 ]
if cmp -s "$secret" "$tmp/first-secret"; then echo "rotation reused key" >&2; exit 1; fi
diff -r "$tmp/before-rotation" "$root/cache"
jq -e --rawfile key "$tmp/first-secret" '.services[1].secret == $key' "$root/ran.json" >/dev/null
SING_BOX_API_ENABLED=true run "$root" 9999
jq -e --rawfile key "$secret" '.services[1].secret == $key' "$root/ran.json" >/dev/null

# The deployed transport can differ from what Compose publishes today.
off="$tmp/conflict"
SING_BOX_API_ENABLED=true run "$off" 1111
if cmp -s "$secret" "$off/sing-box-api.secret"; then echo "reused key across volumes" >&2; exit 1; fi
expect_disabled() {
    SING_BOX_API_ENABLED=true SING_BOX_API_PORT="$1" run "$off" 9999 2>"$tmp/err"
    grep -q 'warning: native API disabled' "$tmp/err"
    protected "$off"
    is "$off/ran.json" '[.services[].type]' '[ssm-api]'
}
# The old controller and its UI must disappear even on fallback and opt-out.
jq '.experimental.clash_api = {external_controller:"0.0.0.0:7777",external_ui:"ui",
    external_ui_download_url:"https://unused.invalid/ui.zip"}' "$off/server/experimental.json" > "$tmp/legacy"
cp "$tmp/legacy" "$off/server/experimental.json"
SING_BOX_API_ENABLED=false run "$off" 9999
protected "$off"
is "$off/ran.json" '[.services[].type]' '[ssm-api]'
cmp "$tmp/legacy" "$off/server/experimental.json"
for port in 1111 2222 8888 0 65536 1.5 bad; do expect_disabled "$port"; done
jq '.inbounds[1].listen_port = 3333' "$off/server/inbounds.json" > "$tmp/in"
mv "$tmp/in" "$off/server/inbounds.json"
expect_disabled 3333
expect_disabled 2222
jq '.services += [{type:"api", listen:"127.0.0.1", listen_port:9092}]' "$here/server/services.json" > "$off/server/services.json"
expect_disabled 9091
# A stale optional certificate must not make the protected proxy fail its check.
jq '.services[1].tls = {enabled:true, certificate_path:"missing.pem"}' "$off/server/services.json" > "$tmp/services"
mv "$tmp/services" "$off/server/services.json"
expect_disabled 9091
SING_BOX_API_ENABLED=false run "$off" 9999
is "$off/ran.json" '[.services[].type]' '[ssm-api]'
is "$off/server/services.json" '[.services[].type]' '[ssm-api,api]'
jq '.services[0].tag = "native-api"' "$here/server/services.json" > "$off/server/services.json"
expect_disabled 9091
jq '.services[0].listen = "127.0.0.1"' "$here/server/services.json" > "$off/server/services.json"
SING_BOX_API_ENABLED=true run "$off" 9999
is "$off/ran.json" '.services[1].listen' 127.0.0.1
chmod 644 "$off/sing-box-api.secret"
expect_disabled 9091
chmod 600 "$off/sing-box-api.secret"
jq '.inbounds += [{type:"socks", listen:"127.0.0.1", listen_port:4444}]' "$off/server/inbounds.json" > "$tmp/in"
mv "$tmp/in" "$off/server/inbounds.json"
expect_disabled 9091

# ---- existing SS-2022 deployment with the former debug default ----
echo '{"log":{"level":"debug","timestamp":true,"disabled":false}}' > "$root/server/log.json"
cp -R "$root/server" "$tmp/persisted"
SING_BOX_LOG_LEVEL=debug run "$root" 9999
is "$root/ran.json" '.log.level' debug
run "$root" 9999
is "$root/ran.json" '.log.level' warn
diff -r "$tmp/persisted" "$root/server"
cmp "$root/client/experimental.json" "$here/client/experimental.json"
if [ -n "$real" ]; then
    # An invalid deployed log level must fail before the runtime override or boot record.
    echo '{"log":{"level":"broken"}}' > "$root/server/log.json"
    if run "$root" 9999 2>"$tmp/err"; then echo "accepted broken Server config" >&2; exit 1; fi
    grep -q 'broken' "$tmp/err"
    [ "$(wc -l < "$root/cache/ssm-boots")" -eq 7 ]
fi

# ---- SS-2022 upgrade for an older ShadowTLS-only volume (#24) ----
old="$tmp/old"; out="$old/client/outbounds.json"
for d in cache server client; do mkdir -p "$old"; cp -R "$here/$d" "$old/$d"; touch "$old/$d/.initialized"; done
touch "$old/server/.configured"
is "$here/server/inbounds.json" '[.inbounds[].tag]' '[shadowsocks,shadowtls]'  # scaffold shows the full shape
is "$here/server/route.json" '[.route.rules[].inbound]' '[shadowsocks]'
jq 'del(.inbounds[0].password)
    | .inbounds[0].method = "xchacha20-ietf-poly1305" | .inbounds[0].listen_port = 5555 | .inbounds[1].listen_port = 6666 | .inbounds[1].handshake.server = "old.org"
    | .inbounds[1].users = [{name: "shadowtls", password: "oldpw"}]' "$here/server/inbounds.json" > "$old/server/inbounds.json"
jq 'del(.route.rules)' "$here/server/route.json" > "$old/server/route.json"
no hysteria2 "$old/server/inbounds.json" "$old/server/route.json"
jq '(.outbounds[] | select(.type == "shadowsocks")).method = "xchacha20-ietf-poly1305"
    | (.outbounds[] | select(.tag == "shadowtls")) |= (.server_port = 6666 | .tls.server_name = "old.org" | .password = "oldpw")' \
    "$here/client/outbounds.json" > "$out"
no hysteria2 "$out"
jq '.endpoints["/"] |= (.users = {alice: "a"} | .user_uplink = {alice: 7} | .global_uplink = 7)' \
    "$here/cache/ssm-cache.json" > "$old/cache/ssm-cache.json"

unchanged() {
    is "$old/server/inbounds.json" '.inbounds[:2] | [.[0].listen_port, .[1].listen_port, .[1].handshake.server, .[1].users[0].password]' '[5555,6666,old.org,oldpw]'
    is "$out" "$(ob shadowtls) | [.server, .server_port, .tls.server_name, .password]" '[1.2.3.4,6666,old.org,oldpw]'
}
run "$old" 9999
protected "$old"
unchanged
ss2022_ok "$old"
for f in server/inbounds.json server/route.json client/outbounds.json; do cp "$old/$f" "$tmp/$(basename "$f").old"; done
run "$old" 9999; run "$old" 9999
for f in server/inbounds.json server/route.json client/outbounds.json; do cmp "$old/$f" "$tmp/$(basename "$f").old"; done
unchanged

echo "entrypoint.test: ok${real:+ (real sing-box)}"
