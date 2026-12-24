# What inbound TLS protects in sing-box

An inbound is a listener that accepts connections from clients. Some services
also accept connections, including the Shadowsocks management API (`ssm-api`).
When the listener supports `tls`, enabling it encrypts the connection between
the client and sing-box.

```
client ── inbound TLS ──▶ sing-box ── outbound connection ──▶ destination
```

For a proxy, the outbound connection has its own [TLS settings](outbound-tls.md).
For a management service, the request ends at sing-box.

## Example with `ssm-api`

The management API can add and remove Shadowsocks users. The following
`services` entry assumes a Shadowsocks inbound tagged `shadowsocks` with
`managed` enabled.

### Without TLS

```
admin client ── HTTP over loopback ──▶ ssm-api on 127.0.0.1:8888
```

```json
{
  "type": "ssm-api",
  "listen": "127.0.0.1",
  "listen_port": 8888,
  "servers": { "/": "shadowsocks" }
}
```

Loopback keeps requests on the same host. Anyone who can reach this listener
can manage users. Sending the same HTTP requests across an untrusted network
would also expose user keys to anyone who can read the traffic.

### With TLS

```
admin client ── HTTPS over a private network ──▶ ssm-api with TLS
```

For a remote client, bind the listener to a private address, restrict access
to trusted clients and add this field to the service.

```json
{
  "tls": {
    "enabled": true,
    "certificate_path": "/etc/sing-box/server.crt",
    "key_path": "/etc/sing-box/server.key"
  }
}
```

The client must trust the certificate and verify the server name. This
protects requests in transit. To control who can make requests, use a firewall,
mutual TLS or an authenticating reverse proxy.

### When a reverse proxy handles TLS

```
admin client ── HTTPS ──▶ authenticating reverse proxy ── HTTP over loopback ──▶ ssm-api
```

If the proxy runs on the same host, keep the loopback listener from the first
example. Only the proxy needs a server certificate.

## What each listener exposes without TLS

| Listener    | Auth material on wire       | Without `tls`                                      | Notes                                                        |
|-------------|-----------------------------|----------------------------------------------------|--------------------------------------------------------------|
| `ssm-api`   | user keys in API requests and responses | exposed keys and management traffic | Restrict access even with TLS enabled. |
| `trojan`    | SHA224(password) in header  | password hash replay + all traffic cleartext        | protocol *designed* to look like HTTPS; `tls` effectively required, no `tls` = not trojan anymore |
| `naive`     | user:pass (HTTP basic)      | credentials cleartext; real naive clients cannot connect | naive is HTTP/2 CONNECT over TLS. sing-box only *rejects* a missing `tls` for the QUIC network; over TCP it starts, for use behind a TLS-terminating front |
| `vmess`     | none plain (UUID never sent; header AEAD only with `alter_id: 0`) | fingerprintable; payload is cleartext if the client chose `security: none` or `zero` | `tls` optional, recommended. vmess encrypts the payload only when the client's `security` says so |
| `vless`     | UUID in clear               | UUID replay + all traffic cleartext                | no built-in encryption; needs `tls` or `reality`             |
| `hysteria2` | password                    | not runnable                                        | QUIC = TLS 1.3 by design; `tls` mandatory                    |
| `tuic`      | uuid + password             | not runnable                                        | QUIC; `tls` mandatory                                        |
| `anytls`    | password                    | password + traffic cleartext                        | TLS is the protocol by design. The inbound docs do not mark `tls` Required (the *outbound* does), so sing-box starts without it; only sane behind a TLS-terminating front |
| `shadowsocks` | none (AEAD cipher)        | fine                                                | encrypts itself; no `tls` field at all                       |
| `http` / `mixed` | user:pass              | credentials + traffic cleartext                    | LAN / loopback only without `tls`. The `mixed` docs page omits the field, but the source accepts it (shared options struct with `http`) |
| `socks`     | user:pass                   | credentials + traffic cleartext                    | no `tls` field at all; LAN / loopback only                   |

### How listeners handle TLS

```
                 ┌───────────────────────────┐
  tls optional   │ ssm-api  vmess  http      │  runs without it, unsafe outside private nets
                 │ mixed                     │
                 ├───────────────────────────┤
  tls required   │ hysteria  hysteria2  tuic │  docs mark ==Required==; QUIC cannot run without it
  by sing-box    │                           │
                 ├───────────────────────────┤
  tls required   │ trojan  naive  anytls     │  sing-box starts without it, but the protocol
  by the protocol│ (vless+tls)               │  assumes TLS: clients fail or everything leaks
                 ├───────────────────────────┤
  no tls field   │ shadowsocks  socks        │  own crypto (shadowsocks) or none (socks)
                 │ shadowtls    wireguard    │
                 └───────────────────────────┘
```

## Inbound fields at a glance

| Field | Since | Meaning |
|---|---|---|
| `enabled`, `server_name`, `alpn`, `min_version`, `max_version`, `cipher_suites` | - | same meaning as on the client side |
| `certificate`(`_path`), `key`(`_path`) | - | the cert and private key this server presents; `*_path` files are reloaded when modified |
| `curve_preferences` | 1.13.0 | allowed key exchanges |
| `client_authentication` | 1.13.0 | mutual TLS: `no` (default), `request`, `require-any`, `verify-if-given`, `require-and-verify` |
| `client_certificate`(`_path`), `client_certificate_public_key_sha256` | 1.13.0 | which client certs to accept; one is required for the two `verify` modes |
| `kernel_tx` / `kernel_rx` | 1.13.0 | kernel TLS, Linux 5.1+, TLS 1.3 only; docs advise against `kernel_rx` |
| `handshake_timeout` | 1.14.0 | default `15s` |
| `certificate_provider` | 1.14.0 | tag of a shared certificate provider, or an inline one; replaces `acme` |
| `acme` | deprecated 1.14.0 | removal planned for 1.16.0 |
| `ech` | - | server side holds `key` / `key_path` |
| `reality` | - | server side holds `handshake`, `private_key`, `short_id[]`, `max_time_difference` |

Client-only fields (`insecure`, `utls`, `disable_sni`, ...) are in [outbound-tls](outbound-tls.md).

## When TLS is optional for the protocol

```
Is the listener reachable from a network you don't own?
├─ no  (127.0.0.1, tailscale, wireguard)  → omit tls
└─ yes
   ├─ something in front terminates TLS (Caddy, nginx, CDN) → omit tls, bind 127.0.0.1
   └─ sing-box is the edge                                   → tls.enabled = true
        ├─ have domain, port 80/443 open → certificate_provider (1.14.0+), acme before that
        └─ otherwise                     → certificate_path + key_path
```

## References

- [SSM API service](https://sing-box.sagernet.org/en/docs/configuration/service/ssm-api/)
- Shared TLS fields: https://sing-box.sagernet.org/configuration/shared/tls/
- Listen fields: https://sing-box.sagernet.org/configuration/shared/listen/
- Certificate provider (since 1.14.0): https://sing-box.sagernet.org/configuration/shared/certificate-provider/
- Inbound pages (per-protocol `tls` and Required markers): https://sing-box.sagernet.org/configuration/inbound/
- Source, which inbounds embed TLS options (`socks` does not, `mixed` does): https://github.com/SagerNet/sing-box/blob/testing/option/simple.go
- Trojan protocol (`hex(SHA224(password))`): https://trojan-gfw.github.io/trojan/protocol
