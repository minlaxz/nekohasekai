# sing-box route matching: how `route.rules` pick an outbound

Applies to: sing-box 1.11+ (rule actions), checked against 1.14.

Assumes you have read [tun-inbound](tun-inbound.md), especially
"DNS: the special guest" and "Reverse mapping".

## One idea

sing-box reads `route.rules` **once, top to bottom**. The first matching rule
with a **final** action decides. A matching rule with a **non-final** action
does its job and passes the connection to the **next** rule. It never goes back
to the top.

```
 connection
     │
     ▼
 rule 1 ── no match ──▶ rule 2 ── match, non-final (sniff) ──▶ rule 3 ── match, final ──▶ DONE
                                    │                                       (outbound chosen)
                                    └── adds facts (protocol, domain)
                                        that only rules 3, 4, ... can see

 no rule matched with a final action ──▶ route.final (or the first outbound)
```

So order is not style. A rule can only use facts that some rule **above** it
already found.

## Final and non-final actions

Every rule has an action. If it names an `outbound` and no action, the action
is `route`.

| action          | what it does                                          | stops the walk? |
|-----------------|-------------------------------------------------------|-----------------|
| `route`         | send to this outbound                                 | yes             |
| `reject`        | refuse with RST/ICMP (`default`) or drop (`drop`)     | yes             |
| `hijack-dns`    | hand the connection to the sing-box DNS module        | yes             |
| `bypass`        | like `route` (1.13+)                                  | only if it names an outbound |
| `sniff`         | peek at the first bytes; learn protocol and domain    | **no**          |
| `resolve`       | look up the domain; learn its IP addresses            | **no**          |
| `route-options` | change settings (timeouts, address override, ...)     | **no**          |

A rule with no matchers matches everything. That is why this rule works on
every connection:

```json
{ "action": "sniff" }
```

## Inside one rule: AND across groups, OR within a group

A plain rule groups its fields. Fields in the same group are ORed. Groups are
ANDed.

```
 ( domain | domain_suffix | domain_keyword | domain_regex | ip_cidr | ip_is_private | rule_set )
   AND ( port | port_range )
   AND ( source_ip_cidr | ... )
   AND ( source_port | ... )
   AND every other field (network, inbound, protocol, clash_mode, ...)
```

Example: `{"domain_suffix": "example.com", "ip_cidr": "10.0.0.0/8", "port": 443}`
means "(example.com **or** 10.0.0.0/8) **and** port 443".

To get any other shape, use a logical rule:

```json
{
  "type": "logical",
  "mode": "and",
  "rules": [ { "network": "tcp" }, { "domain_suffix": "example.com" } ],
  "outbound": "proxy"
}
```

- `mode` is `and` or `or`.
- `invert: true` flips the result of the rule it sits on.
- Sub-rules carry no action. Only the outer rule acts.

## What a rule can see, and when

Each matcher reads one field of the connection's metadata. Some fields exist
from the start. Others are empty until an action fills them.

```
                         before sniff                 after sniff
                         ------------                 -----------
 destination IP          yes (TUN always has one)     yes, unchanged
 destination port        yes                          yes
 network (tcp/udp)       yes                          yes
 inbound, source, ...    yes                          yes
 protocol (tls, dns...)  EMPTY                        yes, if recognised
 domain                  only from:                   yes, from TLS SNI /
                           - SOCKS/HTTP inbound         HTTP Host / QUIC SNI
                           - fake-ip lookup
                           - reverse mapping
```

The big trap is the domain on a TUN inbound. A TUN sees IP packets. It never
receives a hostname. Before `sniff`, a domain rule can only match if sing-box
already knows the name for that IP: from fake-ip, or from reverse mapping (it
answered the app's DNS query earlier, and the answer is still fresh).

### With `sniff` above the domain rules

```
 app ──▶ TUN: connect 142.250.1.1:443, sends TLS ClientHello "www.google.com"
             │
 rule 1: { action: sniff }           domain := "www.google.com"
             │
 rule 2: domain_suffix google.com ──▶ proxy      ◀── matches
```

### With `sniff` below the domain rules

```
 app ──▶ TUN: connect 142.250.1.1:443
             │
 rule 1: domain_suffix google.com    domain is empty (reverse map missed) ──▶ no match
             │
 rule 2: { action: sniff }           domain := "www.google.com"   (too late)
             │
 (no more rules) ──▶ route.final = direct     ◀── wrong outbound, no error
```

Consequences:

- Nothing fails loudly. The connection works, through the wrong outbound.
- It is flaky. It works when reverse mapping hits (the app asked sing-box for
  DNS a moment ago) and breaks when it misses (OS DNS cache, app's own DoH,
  expired TTL).

## `ip_cidr` has the mirror problem

`ip_cidr` reads the destination IP. On a TUN that is always present, so
`ip_cidr` rules work anywhere, even above `sniff`.

On a SOCKS or HTTP inbound (or after fake-ip), the destination is a **domain**.
Then `ip_cidr` has nothing to compare and returns false, until a `resolve`
rule above it has looked up the addresses.

```
 SOCKS client: CONNECT example.com:443
     │
 rule: ip_cidr 93.184.0.0/16 ──▶ x   no IP yet, no match
     │
 rule: { action: resolve }           addresses := [93.184.215.14]
     │
 rule: ip_cidr 93.184.0.0/16 ──▶ x   matches now
```

On a TUN without fake-ip, `resolve` skips the lookup while the destination
is still an IP. An earlier `route-options` rule can replace that IP with a
name. See [IPv4 host aliases](ipv4-host-alias.md) for an example.

## `port: 53` vs `protocol: dns`

Both look like "this is DNS". They read different fields.

| matcher         | reads                 | works before `sniff`? |
|-----------------|-----------------------|-----------------------|
| `port: 53`      | destination port      | yes                   |
| `protocol: dns` | sniffed protocol      | no, empty until sniff |

```
 bad:   { protocol: dns, action: hijack-dns }   ◀── above sniff, never matches
        { action: sniff }

 good:  { port: 53, action: hijack-dns }        ◀── matches at once
        { action: sniff }

 good:  { action: sniff }
        { type: logical, mode: or,
          rules: [ {protocol: dns}, {port: 53} ],
          action: hijack-dns }                  ◀── also catches DNS on odd ports
```

DNS sent to the TUN's own resolver address does not reach `route.rules` at
all. The TUN marks it as DNS and sing-box hijacks it before the walk starts
(see [tun-inbound](tun-inbound.md)). A `hijack-dns` rule is for DNS that apps
send to other servers, like a hard-coded `8.8.8.8:53`.

## When `sniff` finds nothing

Sniffing waits for the client's first bytes, up to a timeout (default
`300ms`). If the timeout ends, or the bytes are not a known protocol, sniff
records the error and the walk **continues** with protocol and domain still
empty.

```
 { action: sniff, timeout: "50ms" }   slow app sends ClientHello at 80 ms
        │
        ▼
 domain empty ──▶ domain rules miss ──▶ route.final
```

So a short timeout trades correctness for speed. The cost shows up as
"some app sometimes goes direct".

Sniffing is also skipped for server-speaks-first ports (SMTP, IMAP, POP3),
because the client sends nothing first.

## `route.final`: where the walk ends

If no rule with a final action matched, sing-box uses `route.final`. If that
is empty, it uses the **first outbound** in the config.

```
 route.final set?   ──▶ yes ──▶ that outbound
        │
        no ──▶ first outbound in "outbounds"   ◀── easy to change by accident
                                                   when you reorder outbounds
```

Set `route.final` explicitly. Then reordering `outbounds` cannot move your
default traffic.

## `dns.rules` work the same way

After `hijack-dns`, the DNS module walks `dns.rules` with the same model: top
to bottom, first final action wins, non-final actions continue. `dns.final`
(or the first DNS server) is the fallback.

```
 connection ──▶ route.rules ──▶ hijack-dns ──▶ dns.rules ──▶ DNS server
                                                  │
                                                  └── answer stored in reverse mapping
                                                      ──▶ later connections to that IP
                                                          may see a domain before sniff
```

## Ordering recipe

A safe default order, top to bottom:

```
 1. IP/port rules that need no sniff      port 53 ─▶ hijack-dns, ip_cidr ─▶ X,
                                          reject/drop of known-bad IPs
                                          (cheaper: no sniff wait for these)
 2. { action: sniff }                     fills protocol and domain
 3. (resolve, for a destination name)     fills IPs for later ip_cidr rules
 4. protocol / domain / rule_set rules    now see real values
 5. route.final                           explicit, never left empty
```

When two rules can both match one connection, the higher one wins. Put the
more specific rule higher. Example: a rule for one IP inside a range must sit
above the rule for the whole range.

## Mental model to keep

- One pass, top to bottom, no restart.
- Final actions decide. Non-final actions add facts for the rules below them.
- A rule sees only what was known when the walk reached it.
- On a TUN, domains appear after `sniff`. IPs are there from the start.
- On SOCKS/HTTP, domains are there from the start. IPs appear after `resolve`.
- A misplaced rule does not error. It silently falls to `route.final`.
