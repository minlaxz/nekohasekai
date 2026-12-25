"""Bind exact Shadowsocks usernames to their authenticated identity."""

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from weakref import WeakValueDictionary

from app import store

K_PATTERN = re.compile(r"^[A-Za-z0-9+/]{20}==$")


def ssm_key(k: str) -> str:
    """The SS-2022 user key for a `k` (#24): drop `==`, append the first 4 characters.
    24 base64 characters, 18 bytes; sing-box hashes keys longer than 16 bytes down to 16.
    The user keeps `k`. Client outbounds use the reduced key below."""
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


def matches_live(entry: dict, live: dict) -> bool:
    """A missing or malformed key is never evidence of a match."""
    try:
        return live["username"] == entry["name"] and live.get("uPSK") == ssm_key(entry["password"])
    except ValueError:
        return False


def disputes(records: dict[str, dict], live: dict[str, dict]) -> set[str]:
    return {name for name in records.keys() & live.keys() if not matches_live(records[name], live[name])}


# Only the current SSM-only set is retained. Never store a live credential.
# A fresh random reference prevents an A -> B -> A transition reviving an old form.
_secret = secrets.token_bytes(32)
_transient: dict[str, tuple[bytes, str]] = {}
# NEW can arrive between directory snapshots. Check these authenticated names
# before admitting a new owner, even when the next full poll hasn't run yet.
_pending: dict[str, int] = {}
# A rejected frame may contain more names than we can retain. Until a complete
# reset, a newly admitted name may already have a surviving flow on this boot.
_gap_boot: int | None = None
# A User record keeps its identity through disable and enable. Its SSM counters do not.
_counter_generations: dict[str, object] = {}
counter_revision = 0


# Only live deletion attempts hold the event strongly. No history or restart
# recovery by name, even for a replacement that disappears before the retry.
_deletions: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()


def watch_reuse(name: str, cancelled: asyncio.Event) -> None:
    cancel_deletion(name)
    _deletions[name] = cancelled


def cancel_deletion(name: str) -> None:
    if pending := _deletions.pop(name, None):
        pending.set()


def membership_revision() -> tuple[int, int]:
    return counter_revision, store.ambiguity_revision


def counter_generation(name: str) -> object:
    return _counter_generations.setdefault(name, object())


def invalidate_counter_generation(name: str, *, changing_membership: bool = False) -> None:
    global counter_revision
    previous = _counter_generations.pop(name, None)
    if previous is not None or changing_membership:
        counter_revision += 1


def note_connection(name: str, boot: int) -> None:
    # Failed subscriptions can accumulate names before the next SSM resolution.
    # Never evict a pending identity to make room for a new observation.
    if len(_pending) >= 4_096 and name not in _pending:
        raise ConnectionError
    _pending[name] = boot


def connection_gap(boot: int | None) -> None:
    global _gap_boot
    _gap_boot = boot


def uncertain_owner(boot: int) -> bool:
    return _gap_boot is not None and (_gap_boot < 0 or boot <= _gap_boot)


def _may_survive(name: str, boot: int) -> bool:
    previous = _pending.get(name)
    return previous is not None and (previous < 0 or boot <= previous)


def forget(name: str) -> None:
    _transient.pop(name, None)


def transient_ref(name: str) -> str | None:
    current = _transient.get(name)
    return current[1] if current else None


def observe(name: str, live: dict | None, boot: int) -> bool:
    """Called under the membership lock. Return whether a known identity changed."""
    previous = _transient.get(name)
    if not live:
        forget(name)
        return previous is not None or _may_survive(name, boot)
    cancel_deletion(name)
    fingerprint = hmac.digest(_secret, (live.get("uPSK") or "").encode(), "sha256")
    if previous and previous[0] == fingerprint:
        return False
    _transient[name] = (fingerprint, secrets.token_hex(16))
    return previous is not None


def has_live_identity(info: dict) -> bool:
    return info["identity"] in ("Matched", "SSM-only")


def resolve(records: dict[str, dict], live: dict[str, dict], boot: int,
            *, imported: Iterable[str] = ()) -> dict[str, dict]:
    """Resolve one SSM snapshot. Only references from the same generation can own an observation."""
    disputed = disputes(records, live)
    for name in _counter_generations.keys() - ((records.keys() & live.keys()) - disputed):
        invalidate_counter_generation(name)
    # A matching SSM-only import has an existing owner. An unknown name
    # with a surviving flow needs the same boot marker as a deleted user.
    pending = {name for name in _pending if _may_survive(name, boot)}
    admissions = set(imported)
    if uncertain_owner(boot):
        pending.update(admissions)
    changed = pending - live.keys() - (records.keys() - admissions)
    for name in _transient.keys() | live.keys():
        if name in records:
            # A matching import changes the reference but keeps the same live user.
            if name in _transient and observe(name, live.get(name), boot):
                changed.add(name)
            forget(name)
        elif observe(name, live.get(name), boot):
            changed.add(name)
    changes = store.reconcile_ambiguity(disputed | changed, boot)
    _pending.clear()
    result = {}
    for name in dict.fromkeys([*live, *records]):
        change = changes.get(name)
        if name in records:
            ref = records[name]["identity_ref"]
            state = "Matched" if name in live else "Missing from SSM"
            if name in disputed:
                state = "Identity mismatch"
        else:
            ref = transient_ref(name)
            state = "SSM-only"
        result[name] = {"username": name, "identity_ref": ref, "identity": state, "ambiguous": change is not None}
    return result


def known_refs(records: Iterable[dict]) -> set[str]:
    """Include already observed SSM-only users when queuing a name-only bulk reset."""
    return {u["identity_ref"] for u in records} | {ref for _, ref in _transient.values()}


def directory_ref(rows: Iterable[dict]) -> str:
    """Bind a bulk reset to the identities displayed, independent of traffic order."""
    refs = sorted(row["identity_ref"] for row in rows)
    return hashlib.sha256(",".join(refs).encode()).hexdigest()
