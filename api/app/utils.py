from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import json
import re
import logging
import os
import time
import urllib.parse
from typing import Any, Callable, Dict, List, NamedTuple, TypedDict

import anyio
import httpx
from fastapi import HTTPException

from app import usage, store

# -------------------------------------------------------------------
# Environment & Constants
# -------------------------------------------------------------------

APP_CLIENT_DIR = os.getenv("APP_INTERNAL_CLIENT_DIR", "/sing-box/client")
APP_DEFAULT_QUOTA_IN_BYTES = int(os.getenv("APP_DEFAULT_QUOTA_IN_BYTES", "30000000000"))
APP_TS_CONTROL_URL = os.getenv("APP_TS_CONTROL_URL", "")
HTTP_TIMEOUT = 5  # seconds

# Client template sections, one `<name>.json` each, in Profile config order.
TEMPLATE_SECTIONS = (
    "log", "dns", "outbounds", "inbounds", "experimental", "services", "route", "http_clients", "endpoints",
)
MESH_ENDPOINT_TAG = "ts-ep"
MESH_DNS_TAG = "dns-mesh"  # tailscale DNS server: resolves MagicDNS names via ts-ep
WARP_ENDPOINT_TAG = "warp-ep"
FULL_MODE = "Full"  # clash_mode that proxies everything; admin-only
# User rule set fetch limits: fixed hosts keep the API from reaching internal services (SSRF).
USER_RULES_HOSTS = ("gist.githubusercontent.com", "raw.githubusercontent.com")
USER_RULES_MAX_BYTES = 64 * 1024
PROXY_OUTBOUND = "shadowsocks-uot"

logger = logging.getLogger(__name__)


# A user's `k`: 20 base64 characters plus `==`. It is not a valid SS-2022 key by itself.
K_PATTERN = re.compile(r"^[A-Za-z0-9+/]{20}==$")
SS_METHOD = "2022-blake3-aes-128-gcm"


def profile_url(host: str, path: str, username: str, psk: str) -> str:
    # Preserve the familiar == padding, but escape + in imported PSKs.
    query = urllib.parse.urlencode({"j": username, "k": psk}, safe="=")
    return f"https://{host}{path}?{query}"


def ssm_key(k: str) -> str:
    """The SS-2022 user key for a `k` (#24): drop `==`, append the first 4 characters.
    24 base64 characters, 18 bytes; sing-box hashes keys longer than 16 bytes down to 16.
    `k` stays what the user holds; this is what ssm-api and the client outbounds get."""
    if not K_PATTERN.match(k):
        raise ValueError("PSK must be 20 base64 characters followed by '=='")
    key = k[:-2] + k[:4]
    assert len(base64.b64decode(key, validate=True)) == 18
    return key


def client_key(k: str) -> str:
    """The key the client outbounds get for a `k` (#24). sing-box's server (sing-shadowsocks) reduces
    the 18-byte ssm_key to 16 bytes with SHA-256; its client (sing-shadowsocks2) takes exactly
    16 bytes and nothing else, so the API applies the same reduction (verified, sing-box 1.14.2)."""
    raw = base64.b64decode(ssm_key(k))
    return base64.b64encode(hashlib.sha256(raw).digest()[:16]).decode()


def load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def user_entry(username: str) -> Dict[str, Any]:
    """The user's User record; {} when absent."""
    return store.get(username) or {}


def apply_full_mode(route: Dict[str, Any], admin: bool) -> None:
    """Full mode (proxy everything) is admin-only: strip its route rules for
    everyone else so the mode is a no-op in their dashboard. Mutates `route`."""
    if not admin:
        route["rules"] = [
            r for r in route.get("rules", []) if r.get("clash_mode") != FULL_MODE
        ]


def apply_rules_detour(route: Dict[str, Any], http_client: str) -> None:
    """Download every remote rule set through the selected HTTP client."""
    route["default_http_client"] = http_client


class MeshOptions(TypedDict, total=False):
    ephemeral: bool
    hostname: str
    accept_routes: bool
    exit_node: str
    exit_node_allow_lan_access: bool
    advertise_routes: list[str]
    advertise_exit_node: bool


class MeshValidationError(ValueError):
    """A safe message for both callers, with the admin form field and one-based alias row."""

    def __init__(self, field: str, message: str, row: int | None = None):
        self.field = field
        self.row = row
        self.public_message = f"{field} row {row}: {message}" if row is not None else message
        super().__init__(self.public_message)


def parse_mesh_routes(values: list[str]) -> list[str]:
    """Accept repeated or comma-separated CIDRs. Tailscale requires masked prefixes."""
    if len(values) == 1 and not values[0].strip():
        return []
    routes = []
    for value in values:
        for cidr in value.split(","):
            cidr = cidr.strip()
            try:
                if not cidr.partition("/")[2].isdigit() or "%" in cidr:
                    raise ValueError
                network = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                raise MeshValidationError(
                    "ts.advertise_routes", f"ts.advertise_routes: invalid CIDR at position {len(routes) + 1}"
                ) from None
            if network.prefixlen == 0:
                raise MeshValidationError(
                    "ts.advertise_routes", "ts.advertise_routes: use ts.advertise_exit_node for default routes"
                )
            routes.append(str(network))
    return routes


def parse_mesh_exit_node(value: str, advertise: bool) -> str:
    node = value.strip()
    if node and advertise:
        raise MeshValidationError("ts.exit_node", "ts.exit_node cannot be used with ts.advertise_exit_node=true")
    return node


def mesh_defaults(user: Dict[str, Any]) -> MeshOptions:
    routes = user.get("ts_advertise_routes")
    return {
        "advertise_routes": routes.split(",") if routes else [],
        "advertise_exit_node": bool(user.get("ts_advertise_exit_node")),
        "accept_routes": bool(user.get("ts_accept_routes")),
        "exit_node": user.get("ts_exit_node") or "",
    }


def apply_mesh_routes(route: Dict[str, Any], endpoint: Dict[str, Any]) -> None:
    """Route device traffic only. Traffic arriving from Mesh must not loop back into it."""
    accept = endpoint.get("accept_routes")
    exit_node = endpoint.get("exit_node")
    if not accept and not exit_node:
        return

    # Resolve proxy hostnames after DNS interception so the existing IP blocks
    # see the answers before any device traffic can leave through Mesh.
    rules = route["rules"]
    after_dns = next((i + 1 for i, rule in enumerate(rules) if rule.get("action") == "hijack-dns"), 0)
    rules.insert(after_dns, {"inbound": "mixed-in", "action": "resolve"})

    device_inbounds = ["tun-in", "mixed-in"]
    bypass_lan = exit_node and endpoint.get("exit_node_allow_lan_access")
    mesh_rules: list[dict[str, Any]] = []
    if accept or bypass_lan:
        # Mesh peers include private IPv6 addresses even with subnet acceptance off.
        mesh_rules.append({"inbound": device_inbounds, "preferred_by": MESH_ENDPOINT_TAG, "outbound": MESH_ENDPOINT_TAG})
    if bypass_lan:
        # ip_is_private alone matches a hostname with ANY private answer, which
        # could also send a public answer direct. Match IP destinations only.
        for version in (4, 6):
            mesh_rules.append({
                "inbound": device_inbounds, "ip_version": version, "ip_is_private": True, "outbound": "direct",
            })
    if exit_node:
        # preferred_by excludes the exit node's default routes.
        mesh_rules.append({"inbound": device_inbounds, "outbound": MESH_ENDPOINT_TAG})

    # Keep the Mesh /10, DNS hijack and rejection rules ahead of device routing.
    first_outbound = next(
        (i for i, rule in enumerate(rules) if rule.get("outbound") not in (None, MESH_ENDPOINT_TAG)),
        len(rules),
    )
    rules[first_outbound:first_outbound] = mesh_rules


class HostAlias(NamedTuple):
    site: int
    real: ipaddress.IPv4Address
    alias: ipaddress.IPv4Address


_RFC1918 = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _private_host(value: str, field: str, row: int) -> ipaddress.IPv4Address:
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise MeshValidationError("ts.via", f"{field} must be a bare IPv4 address", row) from None
    if not any(address in network for network in _RFC1918):
        raise MeshValidationError("ts.via", f"{field} must be an RFC 1918 address", row)
    return address


def parse_host_aliases(values: list[str]) -> list[HostAlias] | None:
    """Omission inherits defaults (None). One empty occurrence explicitly clears them ([])."""
    if not values:
        return None
    if values == [""]:
        return []
    if "" in values:
        row = 2 if values[:2] == ["", ""] else values.index("") + 1
        raise MeshValidationError("ts.via", "an empty value must be the only occurrence", row)

    return parse_host_alias_rows(values)


def parse_host_alias_rows(values: list[str]) -> list[HostAlias]:
    """A saved list or a complete replacement contains only full rows."""
    aliases = [_parse_host_alias(value, row) for row, value in enumerate(values, 1)]

    real_rows = {host.real: row for row, host in enumerate(aliases, 1)}
    alias_rows = {}
    for row, host in enumerate(aliases, 1):
        if host.alias in alias_rows:
            raise MeshValidationError("ts.via", f"duplicate alias IPv4 from row {alias_rows[host.alias]}", row)
        if host.alias in real_rows:
            raise MeshValidationError("ts.via", f"alias IPv4 conflicts with real IPv4 in row {real_rows[host.alias]}", row)
        alias_rows[host.alias] = row
    return aliases


def _parse_host_alias(value: str, row: int) -> HostAlias:
    parts = value.split(",")
    if len(parts) != 3:
        raise MeshValidationError("ts.via", "expected Site ID, real IPv4, alias IPv4", row)
    # Bound the conversion even for an arbitrarily long decimal query value.
    site = parts[0].lstrip("0") or "0"
    if not re.fullmatch(r"[0-9]+", parts[0]) or len(site) > 5 or int(site) > 65535:
        raise MeshValidationError("ts.via", "Site ID must be a decimal integer from 0 through 65535", row)
    real = _private_host(parts[1], "real IPv4", row)
    alias = _private_host(parts[2], "alias IPv4", row)
    return HostAlias(int(site), real, alias)


def validate_host_aliases(
    via: list[HostAlias], template: dict[str, Any], options: MeshOptions, user_ips: list[str],
) -> None:
    if not options.get("accept_routes"):
        raise MeshValidationError("ts.accept_routes", "ts.via requires ts.accept_routes=true")
    if options.get("exit_node"):
        raise MeshValidationError("ts.exit_node", "ts.via cannot be used with ts.exit_node")

    tun = [a for ib in template["inbounds"] if ib["type"] == "tun" for a in ib["address"]]
    warp = [a for ep in template["endpoints"] if ep["tag"] == WARP_ENDPOINT_TAG for a in ep["address"]]
    for name, cidrs in (
        ("TUN subnet", tun), ("WARP interface", warp),
        ("rr.ip_cidr", user_ips), ("ts.advertise_routes", options.get("advertise_routes", [])),
    ):
        networks = [ipaddress.ip_network(cidr, strict=False) for cidr in cidrs]
        for row, host in enumerate(via, 1):
            if any(host.alias in network for network in networks):
                raise MeshValidationError("ts.via", f"alias IPv4 conflicts with {name}", row)


def apply_host_aliases(rules: list[dict[str, Any]], dns: dict[str, Any], via: list[HostAlias]) -> None:
    prefix = ipaddress.IPv6Address("fd7a:115c:a1e0:b1a::")
    device = {"inbound": ["tun-in", "mixed-in"], "ip_version": 4, "network": ["tcp", "udp"]}
    hosts = {}
    overrides = []
    for site, real, alias in via:
        # 4via6 places a 32-bit site field between the fixed /64 and the real IPv4.
        destination = str(prefix + (site << 32) + int(real))
        # Several hosts can share a site, and several aliases can share one host.
        label = f"site{site}-{int(real):08x}.alias.invalid"
        hosts[label] = [destination]
        overrides.append({
            **device, "ip_cidr": [f"{alias}/32"], "action": "route-options", "override_address": label,
        })

    dns["servers"].append({"type": "hosts", "tag": "local-map", "predefined": hosts})
    dns["rules"].insert(0, {"domain_suffix": ["alias.invalid"], "action": "predefined", "rcode": "NXDOMAIN"})
    literal = {**device, "ip_cidr": [f"{row.alias}/32" for row in via]}
    mapped = {**device, "ip_cidr": [f"{address}/128" for (address,) in hosts.values()]}
    hijack = next(i for i, r in enumerate(rules) if r.get("action") == "hijack-dns")
    rules.insert(hijack, {**literal, "port": 53, "action": "reject"})

    # ip_version still describes the original destination after the override.
    # Resolve acts only on names, so other literal IPv4 flows pass through unchanged.
    mesh = next(i for i, r in enumerate(rules) if r.get("preferred_by") == MESH_ENDPOINT_TAG)
    rules[mesh:mesh] = [
        *overrides,
        {**device, "action": "resolve", "server": "local-map", "strategy": "ipv6_only", "disable_cache": True},
        {**mapped, "preferred_by": MESH_ENDPOINT_TAG, "outbound": MESH_ENDPOINT_TAG},
        {**mapped, "action": "reject"},
    ]


def apply_mesh(
    endpoints: List[Dict[str, Any]],
    route: Dict[str, Any],
    dns: Dict[str, Any],
    username: str,
    key: str,
    control_url: str,
    mesh_options: MeshOptions | None = None,
) -> List[Dict[str, Any]]:
    """Fill the Mesh endpoint for a user with a Mesh key; strip it (and every
    route rule, DNS server and DNS rule pointing at it) for a user without one.
    Mutates `route` and `dns`."""
    if not key:
        route["rules"] = [
            r for r in route.get("rules", []) if r.get("outbound") != MESH_ENDPOINT_TAG
        ]
        # sing-box refuses to start with a tailscale DNS server whose endpoint is missing.
        dns["servers"] = [s for s in dns.get("servers", []) if s.get("tag") != MESH_DNS_TAG]
        dns["rules"] = [r for r in dns.get("rules", []) if r.get("server") != MESH_DNS_TAG]
        return [ep for ep in endpoints if ep.get("tag") != MESH_ENDPOINT_TAG]
    for ep in endpoints:
        if ep.get("tag") == MESH_ENDPOINT_TAG:
            ep.update(mesh_options or {})
            ep["auth_key"] = key
            ep["hostname"] = ep.get("hostname") or username
            ep["control_url"] = control_url
            if not ep.get("exit_node"):
                ep.pop("exit_node", None)
            apply_mesh_routes(route, ep)
    return endpoints


def apply_warp(
    endpoints: List[Dict[str, Any]],
    route: Dict[str, Any],
    dns: Dict[str, Any],
    key: str,
    ipv6: str,
) -> List[Dict[str, Any]]:
    """Fill the WARP endpoint for a user with a WARP key; strip it, every route
    rule pointing at it, and the DNS rules that answer AAAA for its domains, for
    a user without one. Mutates `route` and `dns`."""
    if not key:
        warp_rules = [r for r in route.get("rules", []) if r.get("outbound") == WARP_ENDPOINT_TAG]
        route["rules"] = [r for r in route.get("rules", []) if r not in warp_rules]
        domains = [r["domain_suffix"] for r in warp_rules if "domain_suffix" in r]
        dns["rules"] = [r for r in dns.get("rules", []) if r.get("domain_suffix") not in domains]
        return [ep for ep in endpoints if ep.get("tag") != WARP_ENDPOINT_TAG]
    for ep in endpoints:
        if ep.get("tag") == WARP_ENDPOINT_TAG:
            ep["private_key"] = key
            if ipv6:  # WARP assigns each account its own IPv6; IPv4 is the same for all
                ep["address"].append(ipv6)
    return endpoints


def strip_tun_ipv6(inbounds: List[Dict[str, Any]]) -> None:
    """Drop the IPv6 addresses from the tun inbound. Without WARP the profile has no
    IPv6 path, and a tun IPv6 address makes apps try IPv6 and stall. Mutates `inbounds`."""
    for ib in inbounds:
        if ib.get("type") == "tun":
            ib["address"] = [a for a in ib.get("address", []) if ":" not in a]


def apply_warp_rules(
    route: Dict[str, Any], dns: Dict[str, Any], matchers: Dict[str, List[str]]
) -> None:
    """Fill the WARP domains (the warp-ep route rule and the DNS rule with the same
    domain_suffix, both empty in the template) from an `r6` rule set; strip both
    when there is none, since an empty rule would match everything. Mutates both."""
    routes = [r for r in route.get("rules", []) if r.get("outbound") == WARP_ENDPOINT_TAG and "domain_suffix" in r]
    domains = [r["domain_suffix"] for r in routes]
    dnses = [r for r in dns.get("rules", []) if r.get("domain_suffix") in domains]
    if not matchers:
        route["rules"] = [r for r in route.get("rules", []) if r not in routes]
        dns["rules"] = [r for r in dns.get("rules", []) if r not in dnses]
        return
    for target in routes + dnses:
        for field, values in matchers.items():
            existing = target.setdefault(field, [])
            existing.extend(v for v in dict.fromkeys(values) if v not in existing)


def _bad_rules(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=f"User rule set: {detail}")


USER_RULE_FIELDS = ("domain_suffix", "domain_keyword", "domain_regex")


def parse_user_rules(body: bytes) -> Dict[str, List[str]]:
    """Domain matchers from a User rule set, by field. Structure only; the client
    validates the rest (e.g. domain_regex syntax)."""
    try:
        data = json.loads(body)
    except ValueError:
        raise _bad_rules("not valid JSON")
    if not isinstance(data, dict) or not isinstance(data.get("version"), int):
        raise _bad_rules("missing integer 'version'")
    rules = data.get("rules")
    if not isinstance(rules, list) or not rules:
        raise _bad_rules("'rules' must be a non-empty list")
    matchers: Dict[str, List[str]] = {}
    for rule in rules:
        if not isinstance(rule, dict) or not rule or not set(rule) <= set(USER_RULE_FIELDS):
            raise _bad_rules(f"each rule may only contain {', '.join(USER_RULE_FIELDS)}")
        for field, values in rule.items():
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise _bad_rules(f"'{field}' must be a list of strings")
            matchers.setdefault(field, []).extend(values)
    return matchers


def fetch_user_rules(url: str) -> Dict[str, List[str]]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in USER_RULES_HOSTS:
        raise _bad_rules(f"URL must be https on {', '.join(USER_RULES_HOSTS)}")
    # GitHub CDN caches raw content ~5 min per URL; fresh query string bypasses it.
    url = f"{url}{'&' if parts.query else '?'}_={int(time.time())}"
    body = b""
    try:
        with httpx.stream("GET", url, timeout=HTTP_TIMEOUT, follow_redirects=False) as r:
            if r.status_code != 200:
                raise _bad_rules(f"fetch returned HTTP {r.status_code}")
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > USER_RULES_MAX_BYTES:
                    raise _bad_rules(f"larger than {USER_RULES_MAX_BYTES} bytes")
    except httpx.HTTPError as exc:
        raise _bad_rules(f"fetch failed ({type(exc).__name__})")
    return parse_user_rules(body)


def parse_user_ips(raw: str) -> List[str]:
    """A User IP list (`rr.ip_cidr`) as sing-box `ip_cidr` values: bare IPv4 only, one host each."""
    try:
        return [f"{ipaddress.IPv4Address(ip)}/32" for ip in raw.split(",")]
    except ValueError:
        raise HTTPException(status_code=400, detail="rr.ip_cidr: expected bare IPv4 addresses") from None


def apply_user_rules(route: Dict[str, Any], matchers: Dict[str, List[str]]) -> None:
    """Add a User rule set's or User IP list's matchers to every rule holding a domain_suffix
    list under the proxied (`shadowsocks-uot` outbound) rules. sing-box ORs the domain_* and
    ip_cidr fields within one rule, so they all sit beside the suffixes. Mutates `route`."""
    targets: List[Dict[str, Any]] = []

    def walk(rule: Dict[str, Any]) -> None:
        if isinstance(rule.get("domain_suffix"), list):
            targets.append(rule)
        for child in rule.get("rules", []):
            walk(child)

    for rule in route.get("rules", []):
        if rule.get("outbound") == PROXY_OUTBOUND:
            walk(rule)
    if not targets:
        logger.error("Client template route has no proxied domain_suffix list")
        raise HTTPException(status_code=500, detail="No proxied domain_suffix list in route.")
    for target in targets:
        for field, values in matchers.items():
            existing = target.setdefault(field, [])
            existing.extend(v for v in dict.fromkeys(values) if v not in existing)


# -------------------------------------------------------------------
# User check
# -------------------------------------------------------------------


def verify_user(username: str, psk: str) -> None:
    """Raise 400 unless ssm-api holds `username` under the key derived from `psk` and quota is left."""
    try:
        # Sync routes run in an anyio worker thread; ssm-api is reached from the event loop.
        data = anyio.from_thread.run(usage.get_user, username)
        if data is None:
            raise ValueError("No such user in ssm-api")

        if data.get("uPSK") != ssm_key(psk):
            raise ValueError("User or PSK mismatch")

        used_bytes = data.get("uplinkBytes", 0) + data.get("downlinkBytes", 0)
        if used_bytes > APP_DEFAULT_QUOTA_IN_BYTES:
            raise ValueError("Quota exceeded")

        logger.info("User %s verified", username)
    except Exception as exc:
        logger.error("User verification failed: %s", exc)
        raise HTTPException(
            status_code=400, detail="User verification failed or quota exceeded."
        )


# -------------------------------------------------------------------
# Profile config
# -------------------------------------------------------------------


def load_template(client_dir: str = APP_CLIENT_DIR) -> Dict[str, Any]:
    """The Client template: every section by name."""
    return {name: load_json(f"{client_dir}/{name}.json")[name] for name in TEMPLATE_SECTIONS}


def build_profile(
    template: Dict[str, Any],
    user: Dict[str, Any],
    *,
    username: str,
    psk: str,
    log_level: str,
    dns_host: str,
    dns_sni: str,
    dns_path: str,
    dns_detour: str,
    dns_final: str,
    dns_resolver: str,
    rules_url: str = "",
    rules_detour: str = "",
    rules_v6_url: str = "",
    user_ips: str = "",
    mesh_options: MeshOptions | None = None,
    via: list[HostAlias] | None = None,
    control_url: str = APP_TS_CONTROL_URL,
    fetch_rules: Callable[[str], Dict[str, List[str]]] = fetch_user_rules,
) -> Dict[str, Any]:
    """The Profile config for one user: the Client template plus per-user values.
    `user` is the User record, {} when there is none. `template` is left unchanged.
    The user is not checked here: call verify_user first."""
    logger.info("Injecting config for user %s", username)
    config = copy.deepcopy(template)
    endpoints = config.pop("endpoints")

    if log_level:
        config["log"]["level"] = log_level

    dns = config["dns"]
    if dns_final:
        dns["final"] = dns_final
    for server in dns.get("servers", []):
        match server.get("tag"):
            case "dns-remote":
                server["server"] = dns_host
                server["path"] = f"{dns_path}{username}"
                if dns_sni:  # host is a pinned IP; SNI + cert check need the name
                    server["tls"] = {"enabled": True, "server_name": dns_sni}
            case "dns-resolver":
                server["server"] = dns_resolver
                server["detour"] = dns_detour
            case "dns-resolver-bypass":
                server["server"] = dns_resolver

    for ob in config["outbounds"]:
        if ob.get("type") != "shadowsocks":
            continue  # ShadowTLS password is shared, set by Init
        # SIP022 `iPSK:uPSK`; Init wrote the server PSK into the template's `password`
        ob["password"] = f"{ob['password']}:{client_key(psk)}"

    apply_full_mode(config["route"], bool(user.get("admin")))
    if rules_url:
        apply_user_rules(config["route"], fetch_rules(rules_url))
    ip_cidrs = parse_user_ips(user_ips) if user_ips else []
    if ip_cidrs:
        apply_user_rules(config["route"], {"ip_cidr": ip_cidrs})
    if rules_detour:
        if rules_detour not in {hc["tag"] for hc in config["http_clients"]}:
            raise HTTPException(status_code=400, detail="rd: unknown HTTP client")
        apply_rules_detour(config["route"], rules_detour)
    key = user.get("ts_auth_key") or ""
    options = mesh_defaults(user)
    if mesh_options:
        # A device can switch exit roles without also having to clear the opposite default.
        if mesh_options.get("exit_node"):
            options["advertise_exit_node"] = False
        if mesh_options.get("advertise_exit_node"):
            options["exit_node"] = ""
        options.update(mesh_options)
    try:
        if via is None:
            via = parse_host_alias_rows(user.get("ts_via", []))
        if via:
            if not key:
                raise MeshValidationError("ts.via", "ts.via requires a Mesh key")
            validate_host_aliases(via, template, options, ip_cidrs)
    except MeshValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.public_message) from None
    if key and not control_url:
        logger.error("User %s has a Mesh key but APP_TS_CONTROL_URL is empty", username)
        raise HTTPException(status_code=500, detail="APP_TS_CONTROL_URL is not set.")
    endpoints = apply_mesh(endpoints, config["route"], dns, username, key, control_url, options)
    if via:
        apply_host_aliases(config["route"]["rules"], dns, via)
    # A WARP rule set (r6) turns WARP on: its domains get AAAA answers and IPv6 goes to warp-ep.
    warp_key = (user.get("warp_key") or "") if rules_v6_url else ""
    warp_domains = fetch_rules(rules_v6_url) if warp_key else {}
    apply_warp_rules(config["route"], dns, warp_domains)
    endpoints = apply_warp(endpoints, config["route"], dns, warp_key, user.get("warp_ipv6") or "")
    if not warp_key:
        strip_tun_ipv6(config["inbounds"])
    if endpoints:
        config["endpoints"] = endpoints
    return config
