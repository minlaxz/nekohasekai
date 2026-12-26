"""Managed user lifecycle: the rules for changing User records and keeping ssm-api in line with them.
Knows nothing about HTTP; main.py maps the domain errors below to responses."""

import asyncio
import base64
import calendar
import csv
import io
import ipaddress
import logging
import re
import secrets
import string
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app import identity, ssm_api, store, usage
from app.utils import (
    load_template, mesh_defaults, parse_host_alias_rows, parse_mesh_exit_node, parse_mesh_routes,
    ssm_key, validate_host_aliases,
)

USERNAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$"
# Whole calendar months of access, (least, most).
CREATE_MONTHS = (0, 6)
RENEW_MONTHS = (1, 6)
TRIAL_DAYS = 3  # added on create, not on Renewal


# --- Domain errors ----------------------------------------------------------------


class UserNotFound(Exception):
    def __init__(self, username: str):
        super().__init__(f"User '{username}' not found")


class RemovalPending(Exception):
    """SSM still lists the user after accepting removal."""


class IdentityMismatch(Exception):
    def __init__(self):
        super().__init__("Identity mismatch")


class StaleIdentity(Exception):
    def __init__(self):
        super().__init__("Identity changed. Refresh the directory and try again.")


class MembershipChanged(StaleIdentity):
    """A concurrent write invalidated the probe, possibly for an unrelated user."""


class UserExists(Exception):
    def __init__(self, username: str):
        super().__init__(f"User '{username}' already exists")


class AdminEntry(Exception):
    def __init__(self, username: str):
        super().__init__(f"User '{username}' is an admin entry")


class InvalidField(Exception):
    def __init__(self, field: str, msg: str):
        super().__init__(f"{field}: {msg}")
        self.field, self.msg = field, msg


class ImportRejected(Exception):
    def __init__(self, errors: List[str]):
        super().__init__("; ".join(errors))
        self.errors = errors  # `row N: reason`, the header is row 1


# --- Clock and Expiry -------------------------------------------------------------


def now() -> datetime:
    """The one clock of the lifecycle; tests freeze it."""
    return datetime.now(timezone.utc)


def add_months(dt: datetime, months: int) -> datetime:
    """Calendar months; the day clamps to the target month (Jan 31 + 1 = Feb 28)."""
    month0 = dt.month - 1 + months
    year, month = dt.year + month0 // 12, month0 % 12 + 1
    return dt.replace(year=year, month=month, day=min(dt.day, calendar.monthrange(year, month)[1]))


def _instant(value: str) -> datetime:
    """ISO 8601, zone kept, no zone = UTC; ValueError when unparsable."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # typed or hand-edited without zone


def parse_expiry(value: str) -> Optional[str]:
    """An Expiry as stored: an ISO 8601 instant, or None (never) for empty."""
    value = value.strip()
    if not value:
        return None
    try:
        return _instant(value).isoformat()
    except ValueError:
        raise InvalidField("expires_at", "must be ISO 8601, e.g. 2026-12-31T00:00 (UTC when no zone is given)") from None


def _expiry_of(entry: Dict[str, Any]) -> Optional[datetime]:
    at = entry.get("expires_at")
    return _instant(at) if at else None


def is_expired(entry: Dict[str, Any], at: datetime) -> bool:
    expiry = _expiry_of(entry)
    return expiry is not None and expiry <= at


def is_out(entry: Dict[str, Any], at: datetime) -> bool:
    """Kept out of ssm-api: Expired or Disabled."""
    return bool(entry.get("disabled")) or is_expired(entry, at)


_revoked_since: dict[str, tuple[str, datetime]] = {}


def revocation_started(entry: dict, at: datetime) -> datetime | None:
    """When the current revocation took effect, for classifying live observations."""
    if not is_out(entry, at):
        return None
    change = _revoked_since.get(entry["name"])
    if change and change[0] == entry["identity_ref"]:
        return change[1]
    # Records already disabled at startup predate every observation in this worker.
    return datetime.min.replace(tzinfo=timezone.utc) if entry["disabled"] else _expiry_of(entry)


# --- Create and delete -----------------------------------------------------------


def new_psk() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(20)) + "=="


async def _exists(username: str) -> bool:
    """In the store, or only in ssm-api."""
    if store.get(username) is not None:
        return True
    boot = usage.confirmed_boot()
    if username in await _ssm_usernames():
        return True
    if identity.observe(username, None, boot) or identity.uncertain_owner(boot):
        store.reconcile_ambiguity({username}, boot)
    return False


async def _add_live(username: str, key: str) -> None:
    # Clear before adding so a restart between the two operations is safe to retry.
    store.forget_usage_baseline(username)
    identity.invalidate_counter_generation(username, changing_membership=True)
    await ssm_api.client.add_user(username, key)


async def _remove_live(username: str) -> None:
    identity.invalidate_counter_generation(username, changing_membership=True)
    await ssm_api.client.remove_user(username)


def _check_ref(entry: dict | None, ref: str | None) -> None:
    if ref is not None and (not entry or entry["identity_ref"] != ref):
        raise StaleIdentity()


@asynccontextmanager
async def _target(username: str, ref: str | None):
    """Bind even a name-only operation before waiting behind a delete/import."""
    before = (store.get(username) or {}).get("identity_ref") or identity.transient_ref(username)
    async with usage.counter_lock:
        entry = store.get(username)
        current = (entry or {}).get("identity_ref") or identity.transient_ref(username)
        if before != current:
            raise StaleIdentity()
        if entry:
            _check_ref(entry, ref)
        yield entry


async def _checked_live(username: str, entry: dict | None, ref: str | None = None) -> dict | None:
    boot = usage.confirmed_boot()
    live = await ssm_api.client.get_user(username)
    if live and live.get("username") != username:
        raise IdentityMismatch()
    if not entry:
        if identity.observe(username, live, boot):
            store.reconcile_ambiguity({username}, boot)
        if ref is not None and identity.transient_ref(username) != ref:
            raise StaleIdentity()
    if live and entry and not identity.matches_live(entry, live):
        identity.invalidate_counter_generation(username)
        store.reconcile_ambiguity({username}, boot)
        raise IdentityMismatch()
    if not live:
        identity.invalidate_counter_generation(username)
    return live


@dataclass(frozen=True)
class ProfileDelivery:
    identity_ref: str | None  # None for a profile prepared without a stored record.
    mark_fetch: bool


async def profile_record(username: str, psk: str, quota: int, delivery: ProfileDelivery | None = None) -> dict:
    """Return only the settings verified with the live credential. SSM-only users have none."""
    async with _target(username, None) as entry:
        live = await _checked_live(username, entry)
        if not live or live.get("uPSK") != ssm_key(psk):
            raise UserNotFound(username)
        if entry and is_out(entry, now()):
            raise UserNotFound(username)
        if usage.used_bytes(live) > quota:
            raise UserNotFound(username)
        if delivery is not None:
            # Rule downloads run outside the lock. Even a same-key reimport
            # must not receive a profile built for the previous User record.
            if delivery.identity_ref != (entry or {}).get("identity_ref"):
                raise StaleIdentity()
            if delivery.mark_fetch and entry:
                record_fetch(entry)
        return entry or {}


async def check_disconnect(username: str, ref: str, decision: "Revocation | Deletion | None" = None) -> tuple[int, int]:
    async with _target(username, ref) as entry:
        if isinstance(decision, Deletion):
            confirm_revoked(decision)
            if await ssm_api.client.get_user(username) is not None:
                decision.cancelled.set()
                raise StaleIdentity()
            return identity.membership_revision()
        if entry and entry["admin"] and not decision:
            raise AdminEntry(username)
        live = await _checked_live(username, entry, ref)
        if decision:
            confirm_revoked(decision)
            if live is not None:
                raise StaleIdentity()
        if not live and not (entry and is_out(entry, now())):
            raise StaleIdentity()
        return identity.membership_revision()


def confirm_disconnect(username: str, ref: str, revision: tuple[int, int],
                       decision: "Revocation | Deletion | None" = None) -> None:
    """Reject changes during the native instance probe without waiting on another writer."""
    if usage.counter_lock.locked() or revision != identity.membership_revision():
        raise MembershipChanged()
    if decision:
        confirm_revoked(decision)
        return
    entry = store.get(username)
    if entry and entry["admin"]:
        raise AdminEntry(username)
    if (entry["identity_ref"] if entry else identity.transient_ref(username)) != ref:
        raise StaleIdentity()


async def reset_usage(username: str, ref: str | None = None) -> None:
    async with _target(username, ref) as entry:
        boot_offset = usage.boot_log_size()
        if (entry and is_out(entry, now())) or not await _checked_live(username, entry, ref):
            raise UserNotFound(username)
        rows = await ssm_api.client.stats()
        for row in rows:
            if row["username"] == username:
                usage.save_resets([row], boot_offset)
                return
        raise UserNotFound(username)


async def reset_all_usage(directory_ref: str | None = None) -> int:
    """Reset everyone eligible for the individual action, including live users awaiting import."""
    if directory_ref is None:
        before = identity.known_refs(store.records())
    async with usage.counter_lock:
        boot_offset = usage.boot_log_size()
        boot = usage.confirmed_boot()
        rows = await ssm_api.client.stats()
        users = {u["username"]: u for u in await ssm_api.client.list_users()}
        records = {u["name"]: u for u in store.records()}
        identities = identity.resolve(records, users, boot)
        if directory_ref is None:
            if not before.issubset(identity.known_refs(records.values())):
                raise StaleIdentity()
        elif directory_ref != identity.directory_ref(identities.values()):
            raise StaleIdentity()
        at = now()
        eligible = {name for name, info in identities.items()
                    if identity.has_live_identity(info) and not is_out(records.get(name, {}), at)}
        live = [row for row in rows if row["username"] in eligible]
        if live:
            usage.save_resets(live, boot_offset)
        return len(live)


async def create(username: str, months: int) -> Dict[str, Any]:
    """Generates the PSK; Expiry is now plus `months` plus the Trial period. Returns the User record."""
    async with usage.counter_lock:
        if await _exists(username):
            raise UserExists(username)
        psk = new_psk()  # what the user holds; ssm-api gets the derived SS-2022 key (#24)
        expires_at = (add_months(now(), months) + timedelta(days=TRIAL_DAYS)).isoformat()
        # Record first: a failure in between must not leave an ssm-api user with no Expiry.
        store.add(name=username, password=psk, expires_at=expires_at)
        identity.cancel_deletion(username)
        try:
            await _add_live(username, ssm_key(psk))
        except ssm_api.SsmUnavailable:
            store.delete(username)  # the admin never saw this PSK
            raise
        return _get(username)  # UserNotFound when deleted meanwhile


@dataclass(frozen=True)
class Deletion:
    name: str
    ref: str
    boot: int
    stored: bool
    attributable: bool
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    reason = "delete"
    authentication = "removed"


async def delete(username: str, ref: str | None = None) -> Deletion:
    """Also deletes a user who is in ssm-api but has no User record. ssm-api first: when it fails, the record is kept."""
    async with _target(username, ref) as entry:
        if entry is not None and entry.get("admin"):
            raise AdminEntry(username)
        boot = usage.confirmed_boot()
        live = await _checked_live(username, entry, ref)
        if not live and not entry:
            raise UserNotFound(username)
        original = entry["identity_ref"] if entry else identity.transient_ref(username)
        assert original is not None
        # Check ownership before retiring the name. Its ambiguity marker protects
        # future owners, but does not by itself authorize any close.
        original_key = live.get("uPSK") if live else None
        trusted = bool(original_key) or bool(entry and is_out(entry, now()))
        attributable = trusted and username not in store.reconcile_ambiguity(set(), boot)
        if live:
            await _remove_live(username)
            remaining = await ssm_api.client.get_user(username)
            if remaining is not None:
                if remaining.get("uPSK") != original_key:
                    if not entry:
                        identity.observe(username, remaining, boot)
                    store.reconcile_ambiguity({username}, usage.confirmed_boot())
                    raise IdentityMismatch()
                raise RemovalPending()
        # A boot during removal can leave flows from the newer instance too.
        # Mark that boot ambiguous but keep the attempt pinned to the original.
        store.delete(username, boot_offset=usage.confirmed_boot())
        identity.forget(username)
        _revoked_since.pop(username, None)
        _cancel_revocation(username)
        decision = Deletion(username, original, boot, entry is not None, attributable)
        identity.watch_reuse(username, decision.cancelled)
        return decision


# --- Renewal, Expiry, disable and enable -----------------------------------------
# Each writes the User record, then runs Reconcile, and returns the updated record.


def _get(username: str) -> Dict[str, Any]:
    entry = store.get(username)
    if entry is None:
        raise UserNotFound(username)
    return entry


def _update(username: str, *, ref: str | None = None, **fields: Any) -> Dict[str, Any]:
    if ref is not None:
        _check_ref(store.get(username), ref)
    entry = store.update(username, **fields)
    if entry is None:  # missing, or deleted since it was read
        raise UserNotFound(username)
    return entry


async def renew(username: str, months: int, ref: str | None = None) -> Dict[str, Any]:
    """Counts from the current Expiry, or from now when Expired or never expiring. No Trial period; does not enable."""
    async with _target(username, ref):
        at = now()
        previous = _get(username)
        current = _expiry_of(previous)
        start = current if current is not None and current > at else at
        return await _set_access(previous, at, expires_at=add_months(start, months).isoformat())


async def _set_access(previous: Dict[str, Any], at: datetime, **fields: Any) -> Dict[str, Any]:
    username = previous["name"]
    restoring = is_out(previous, at) and not is_out({**previous, **fields}, at)
    try:
        live = await _checked_live(username, previous)
    except ssm_api.SsmUnavailable:
        # Keep the access decision for the next sweep. Restoration must first
        # retire any old live counters, as in the normal renewal path.
        if not restoring:
            _save_access(previous, fields)
        raise
    if live and restoring:
        # The last sweep may not yet have removed the expired or disabled identity.
        await _remove_live(username)
    entry = _save_access(previous, fields)
    await _reconcile()
    return entry


def _save_access(previous: dict, fields: dict) -> dict:
    name = previous["name"]
    entry = _update(name, **fields)
    at = now()
    if is_out(entry, at):
        # The other reason can still deny access. Retain the spent retry budget
        # until access returns, but stop attempts for a superseded decision.
        decision = _revocations.get(name)
        if decision and not decision.applies_to(entry, at):
            decision.cancelled.set()
        _revoked_since[name] = (entry["identity_ref"], revocation_started(previous, at) or at)
    else:
        _cancel_revocation(name)
        _revoked_since.pop(name, None)
    return entry


async def set_expiry(username: str, value: str, ref: str | None = None,
                     retry: str | None = None) -> "dict[str, Any] | Revocation":
    """A retry must never write a past expiry over a later renewal."""
    expires_at = parse_expiry(value)
    async with _target(username, ref):
        previous = _get(username)
        at = now()
        if retry is not None:
            _check_retry(previous, retry, "expiry")
            expires_at = previous["expires_at"]
        if expires_at and _instant(expires_at) <= at:
            return await _revoke(previous, {"expires_at": expires_at}, "expiry")
        return await _set_access(previous, at, expires_at=expires_at)


async def set_admin(username: str, admin: bool, ref: str | None = None) -> Dict[str, Any]:
    """Serialize with disable and delete so their protection checks stay valid."""
    async with _target(username, ref):
        if admin and _get(username)["disabled"]:
            raise InvalidField("admin", "enable the user before making them an admin")
        return _update(username, admin=admin)


Reason = Literal["disable", "expiry"]
Authentication = Literal["removed", "pending", "uncertain", "mismatch"]
_revocations: dict[str, "Revocation"] = {}


@dataclass(frozen=True)
class Revocation:
    name: str
    ref: str
    token: str
    boot: int
    authentication: Authentication
    reason: Reason
    disabled: bool
    expires_at: str | None
    expired: bool
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)

    def applies_to(self, entry: dict, at: datetime) -> bool:
        if self.cancelled.is_set() or entry["identity_ref"] != self.ref:
            return False
        if self.reason == "disable":
            return bool(entry["disabled"])
        return self.expires_at == entry["expires_at"] and is_expired(entry, at)


def _cancel_revocation(name: str) -> None:
    previous = _revocations.pop(name, None)
    if previous:
        previous.cancelled.set()


def confirm_revoked(decision: Revocation | Deletion) -> None:
    entry = store.get(decision.name)
    if usage.confirmed_boot() != decision.boot:
        raise StaleIdentity()
    if isinstance(decision, Deletion):
        if entry or identity.transient_ref(decision.name) or decision.cancelled.is_set():
            raise StaleIdentity()
    elif not entry or not decision.applies_to(entry, now()):
        raise StaleIdentity()


def _check_retry(entry: dict, token: str, reason: Reason) -> None:
    current = _revocations.get(entry["name"])
    if (not current or current.token != token or current.reason != reason
            or not current.applies_to(entry, now()) or current.boot != usage.confirmed_boot()):
        raise StaleIdentity()


async def disable(username: str, ref: str | None = None, retry: str | None = None) -> Revocation:
    async with _target(username, ref):
        previous = _get(username)
        if previous["admin"]:
            raise AdminEntry(username)
        if retry is not None:
            _check_retry(previous, retry, "disable")
        return await _revoke(previous, {"disabled": True}, "disable")


async def _revoke(previous: dict, fields: dict, reason: Reason) -> Revocation:
    """Commit policy first. A sweep error alone says nothing about this user's removal."""
    entry = _save_access(previous, fields)
    boot = usage.confirmed_boot()
    try:
        await _reconcile()
    except ssm_api.SsmUnavailable:
        pass  # The failed operation may even have succeeded in SSM.
    return await _check_removal(entry, boot, reason)


async def _check_removal(entry: dict, boot: int, reason: Reason) -> Revocation:
    name = entry["name"]
    _cancel_revocation(name)
    authentication: Authentication
    try:
        live = await _checked_live(name, entry)
        authentication = "removed" if live is None else "pending"
    except ssm_api.SsmUnavailable:
        authentication = "uncertain"
    except IdentityMismatch:
        authentication = "mismatch"
    decision = Revocation(name, entry["identity_ref"], secrets.token_hex(16), boot, authentication,
                          reason, entry["disabled"], entry["expires_at"], is_expired(entry, now()))
    _revocations[name] = decision
    return decision


async def enable(username: str, ref: str | None = None) -> Dict[str, Any]:
    """Back into ssm-api, unless Expired."""
    async with _target(username, ref):
        return await _set_access(_get(username), now(), disabled=False)


# --- Client profile settings -----------------------------------------------------
# These do not affect access. Admin entries allowed.

LOG_LEVELS = ("fatal", "error", "warn", "info", "debug", "trace")


def set_log_level(username: str, level: str, ref: str | None = None) -> Dict[str, Any]:
    if level and level not in LOG_LEVELS:
        raise InvalidField("log_level", "expected an empty value or one of " + ", ".join(LOG_LEVELS))
    return _update(username, ref=ref, log_level=level or None)


def parse_warp_key(key: str, ipv6: str) -> tuple[Optional[str], Optional[str]]:
    """The WARP key as stored: both set, or both None to clear."""
    key, ipv6 = key.strip(), ipv6.strip()
    if not key and not ipv6:
        return None, None
    if not key or not ipv6:
        raise InvalidField("warp_key" if not key else "warp_ipv6", "set both warp_key and warp_ipv6, or neither")
    bad_key = InvalidField("warp_key", "must be a WireGuard private key: base64 of 32 bytes")
    try:
        if len(base64.b64decode(key, validate=True)) != 32:
            raise bad_key
    except ValueError:
        raise bad_key from None
    bad_ipv6 = InvalidField("warp_ipv6", "must be an IPv6 address, bare or /128")
    try:
        iface = ipaddress.IPv6Interface(ipv6)  # a bare address is /128
    except ValueError:
        raise bad_ipv6 from None
    if iface.network.prefixlen != 128 or iface.scope_id:  # a %zone would reach the sing-box endpoint
        raise bad_ipv6
    return key, str(iface)


def set_warp_key(username: str, key: str, ipv6: str, ref: str | None = None) -> Dict[str, Any]:
    """Both empty clears the WARP key."""
    warp_key, warp_ipv6 = parse_warp_key(key, ipv6)
    return _update(username, ref=ref, warp_key=warp_key, warp_ipv6=warp_ipv6)


def set_mesh_key(username: str, key: str, ref: str | None = None) -> Dict[str, Any]:
    """Trimmed at the ends; empty clears the Mesh key."""
    key = key.strip()
    if any(c.isspace() for c in key):  # loose on purpose: headscale's key format changes between versions
        raise InvalidField("ts_auth_key", "must not contain whitespace")
    return _update(username, ref=ref, ts_auth_key=key or None)


class MeshRouting(BaseModel):
    advertise_routes: list[str] = Field(default_factory=list)
    advertise_exit_node: bool = False
    accept_routes: bool = False
    exit_node: str = ""
    via: list[str] = Field(default_factory=list)

    def record_fields(self) -> Dict[str, Any]:
        return {
            "ts_advertise_routes": ",".join(parse_mesh_routes(self.advertise_routes)) or None,
            "ts_advertise_exit_node": self.advertise_exit_node,
            "ts_accept_routes": self.accept_routes,
            "ts_via": self.via,
            "ts_exit_node": parse_mesh_exit_node(self.exit_node, self.advertise_exit_node) or None,
        }


def set_mesh_routing(username: str, routing: MeshRouting, ref: str | None = None) -> Dict[str, Any]:
    fields = routing.record_fields()
    aliases = parse_host_alias_rows(routing.via)
    if aliases:
        validate_host_aliases(aliases, load_template(), mesh_defaults(fields), [])
    return _update(username, ref=ref, **fields)


# --- User import and User export --------------------------------------------------
# Client log level, Mesh settings, Last fetch and Last activity stay in the user store.

CSV_FIELDS = ["name", "password", "admin", "expires_at", "disabled", "warp_key", "warp_ipv6"]


def _csv_cell(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return "" if v is None else str(v)


def export_csv() -> str:
    """Every User record, booleans as true/false, empty for none."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_FIELDS)
    for u in store.records():
        w.writerow([_csv_cell(u[f]) for f in CSV_FIELDS])
    return buf.getvalue()


def _parse_bool(value: str, column: str) -> bool:
    if value not in ("true", "false", ""):  # empty = false, for hand-made files
        raise ValueError(f"bad {column} '{value}', use true or false")
    return value == "true"


def _parse_row(row: Dict[str, str]) -> Dict[str, Any]:
    """One CSV row as a User record; ValueError says what is wrong."""
    if not re.fullmatch(USERNAME_PATTERN, row["name"]):
        raise ValueError(f"bad username '{row['name']}'")
    try:
        ssm_key(row["password"])
    except ValueError:
        raise ValueError("bad PSK") from None  # the value is a secret: not echoed
    try:
        expires_at = parse_expiry(row["expires_at"])
    except InvalidField:
        raise ValueError(f"bad Expiry '{row['expires_at'].strip()}'") from None  # not the generic `bad <field>:` form: the 400 body is fixed
    try:
        warp_key, warp_ipv6 = parse_warp_key(row["warp_key"], row["warp_ipv6"])
    except InvalidField as exc:
        raise ValueError(f"bad {exc.field}: {exc.msg}") from None
    admin = _parse_bool(row["admin"], "admin")
    disabled = _parse_bool(row["disabled"], "disabled")
    if admin and disabled:
        raise ValueError("an admin cannot be disabled")
    return {
        "name": row["name"],
        "password": row["password"],
        "admin": admin,
        "expires_at": expires_at,
        "disabled": disabled,
        "warp_key": warp_key,
        "warp_ipv6": warp_ipv6,
    }


def _parse_csv(text: str) -> tuple[List[Dict[str, Any]], List[str]]:
    """User records and `row N: reason` errors; the header is row 1."""
    reader = csv.DictReader(io.StringIO(text))
    header = reader.fieldnames or []
    errors = []
    for column in header:
        if column.startswith(("ts_", "ts.", "mesh_")) or column == "via":
            errors.append(f"row 1: remove Mesh column '{column}'")
        elif column not in CSV_FIELDS:
            errors.append(f"row 1: unknown column '{column}'")
    errors += [f"row 1: missing column '{c}'" for c in CSV_FIELDS if c not in header]
    errors += [f"row 1: repeated column '{c}'" for c in CSV_FIELDS if header.count(c) > 1]
    if errors:
        return [], errors
    # Store only, not ssm-api: on upgrade ssm-api already holds every user being imported (ADR 0006).
    existing = store.records()
    name_taken = {u["name"]: "already exists" for u in existing}
    psk_taken = {u["password"]: "already exists" for u in existing}
    rows = []
    for n, raw in enumerate(reader, start=2):
        name, psk = raw["name"], raw["password"]
        try:
            if None in raw or None in raw.values():
                raise ValueError(f"wrong number of cells, expected {len(header)}")
            if name in name_taken:
                raise ValueError(f"name '{name}' {name_taken[name]}")
            if psk in psk_taken:
                raise ValueError(f"PSK {psk_taken[psk]}")
            rows.append(_parse_row(raw))
        except ValueError as exc:
            errors.append(f"row {n}: {exc}")
        name_taken.setdefault(name, f"repeats row {n}")
        psk_taken.setdefault(psk, f"repeats row {n}")
    return rows, errors


async def import_csv(text: str) -> List[str]:
    """Add-only and all-or-nothing: every row is checked first, then all are added in one transaction
    and Reconcile runs. Returns the added names."""
    async with usage.counter_lock:
        rows, errors = _parse_csv(text)
        if errors:
            raise ImportRejected(errors)
        store.add_many(rows)
        imported = {r["name"] for r in rows}
        for name in imported:
            identity.cancel_deletion(name)
        await _reconcile(imported=imported)
    return [r["name"] for r in rows]


# --- Last fetch -------------------------------------------------------------------


def record_fetch(entry: dict) -> None:
    if entry:
        store.record_fetch(entry["name"], entry["identity_ref"], now().isoformat())


# --- Reconcile --------------------------------------------------------------------


async def _ssm_usernames() -> set[str]:
    names = {u["username"] for u in await ssm_api.client.list_users()}
    # Creation reads the whole directory without resolving it. Even a brief
    # reappearance of another name invalidates its pending deletion.
    for name in names:
        identity.cancel_deletion(name)
    return names


async def reconcile(*, startup: bool = False) -> list[Revocation]:
    """Check stored revocations once per worker, even if SSM has already removed them."""
    async with usage.counter_lock:
        if startup:
            _revocations.clear()
            _revoked_since.clear()
        boot = usage.confirmed_boot()
        at = now()
        try:
            await _reconcile()
        except ssm_api.SsmUnavailable:
            logging.getLogger(__name__).warning("Reconciliation incomplete: SSM unavailable")
        decisions = []
        for entry in store.records():
            name = entry["name"]
            if not is_out(entry, at):
                _cancel_revocation(name)
                continue
            current = _revocations.get(name)
            # Once absence was verified, only the bounded native retries remain.
            # A later sweep can finish SSM removal but cannot renew that budget.
            if current and current.ref == entry["identity_ref"] and current.authentication == "removed":
                continue
            reason: Reason = "disable" if entry["disabled"] else "expiry"
            decisions.append(await _check_removal(entry, boot, reason))
        return decisions


async def _reconcile(*, imported: set[str] | None = None) -> None:
    at = now()
    users = {u["name"]: u for u in store.records()}
    boot = usage.confirmed_boot()
    existing = {u["username"]: u for u in await ssm_api.client.list_users()}
    identities = identity.resolve(users, existing, boot, imported=imported or ())
    failure = None
    added, removed = [], []
    for u in users.values():
        if identities[u["name"]]["identity"] == "Identity mismatch":
            continue
        try:
            if is_out(u, at):
                if u["name"] in existing:
                    await _remove_live(u["name"])
                    removed.append(u["name"])
            elif u["name"] not in existing:
                try:
                    key = ssm_key(u["password"])
                except ValueError as exc:  # ssm-api keeps a user whose key fails to apply: never post it
                    logging.error(f"reconcile: skipping {u['name']}: {exc}")
                    continue
                await _add_live(u["name"], key)
                added.append(u["name"])
        except ssm_api.SsmUnavailable as exc:
            failure = exc  # Continue reconciling independent users before reporting the failure.
    if added or removed:
        logging.info(f"reconcile: added {added}, removed {removed}")
    if failure:
        raise failure
