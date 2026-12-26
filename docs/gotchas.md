### SHADOWTLS SNI must be matched
- see at server.inbounds[1].handshake.server and client.outbounds[3].tls.server_name

### Others
[tunnelvision](https://sing-box.sagernet.org/manual/misc/tunnelvision/)
- enable includeAllNetworks under Settings - Packet Tunnel
- change TUN stack to `gvisor` see client.inbounds[0].stack

### Full mode is admin-only
- `clash_mode: Full` rules in client route.json are stripped by the API for users without `admin: true` (see `apply_full_mode`). Mesh (`ts-ep`) rules are stripped the same way for users without `ts_auth_key`, and WARP (`warp-ep`) rules, plus the DNS rule giving WARP domains AAAA answers, for users without `warp_key` or fetching without `r6`. The DNS rule is matched to the route rule by its `domain_suffix` list: keep both lists identical (both are `[]` in the template; `r6` fills them, and without `r6` the API strips both, since an empty rule matches everything).

### DNS: when NextDNS gets blocked
- Remote DoH goes direct by default. Admins can switch **DNS Detour** to `shadowsocks-uot` if a network blocks NextDNS. The selector interrupts open connections so the change takes effect immediately. NextDNS and CDNs then see the VPS IP. The DoH path still identifies the user. Regular profiles have no selector.
- The bootstrap resolver uses `APP_DEFAULT_DNS_DETOUR` (default `shadowsocks-uot`). The `dd` URL option controls that resolver separately.
- Symptom (2026-09-15, cellular and wifi at once): every site dead, Slack/Telegram stuck connecting, yet urltest and direct outbounds healthy. Log is silent, no error line:
  ```
  inbound/tun[tun-in]: inbound DNS packet from 10.10.10.1:63715
  dns: exchange example.com. IN A
  <no "dns: exchanged ..." reply, client retries every 2-4 s>
  ```
  `ping 1.1.1.1` pongs, `ping example.com` says bad address. Quick check from a Mac on the same network, below the TUN:
  `curl --interface en0 --resolve dns.nextdns.io:443:45.90.28.243 https://dns.nextdns.io/dns-query?name=example.com -H 'accept: application/dns-json'`

### TUN on macOS CLI: LAN resolver bypasses the tunnel
- sing-tun never installs the TUN DNS address (`10.10.10.2`, address+1) as system resolver on macOS CLI. If the system resolver is a LAN address (`192.168.x.1` from DHCP), the directly-connected `/24` beats the TUN's `/1` routes and DNS leaves via en0: neither the auto hijack nor the `port: 53` rule sees it.
- A public resolver (`1.1.1.1`, `8.8.8.8`) is fine: it matches the TUN routes and the `port: 53` rule hijacks it. Check: `scutil --dns | grep nameserver` and `route -n get <resolver>` must say `utun`.
- Fix if it says `en0`: `networksetup -setdnsservers Wi-Fi 10.10.10.2` (or any public IP). Graphical clients (SFM/SFI/SFA) and Windows/Linux install DNS themselves. Detail: `docs/research/sing-box-tun-inbound.md` §9.
