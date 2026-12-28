"""Bind exact Shadowsocks usernames to their authenticated identity."""

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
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


class Attribution:
    """Ownership evidence for one worker. Durable ambiguity markers live in SQLite."""

    def __init__(self) -> None:
        # Keep keyed fingerprints, never live credentials. A fresh reference on
        # every change prevents an A -> B -> A transition reviving an old form.
        self.secret = secrets.token_bytes(32)
        self.transient: dict[str, tuple[bytes, str]] = {}
        # NEW can arrive between snapshots. An overloaded stream may also have
        # dropped names we couldn't retain before the next complete reset.
        self.pending: dict[str, int] = {}
        self.gap_boot: int | None = None
        # A record survives disable and enable. Its raw SSM counters do not.
        self.counter_generations: dict[str, object] = {}
        self.counter_revision = 0
        # Only live deletion attempts hold the event strongly.
        self.deletions: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()

    def update_transient_identity(self, name: str, live: dict | None, *, stored: bool) -> bool:
        """Rotate SSM-only references and report whether a known owner changed."""
        previous = self.transient.get(name)
        if not live:
            self.transient.pop(name, None)
            return previous is not None
        if stored and not previous:
            return False
        fingerprint = hmac.digest(self.secret, (live.get("uPSK") or "").encode(), "sha256")
        changed = previous is not None and previous[0] != fingerprint
        if stored:
            # A matching import changes the reference but keeps the same owner.
            self.transient.pop(name, None)
        elif not previous or changed:
            self.transient[name] = (fingerprint, secrets.token_hex(16))
        return changed


worker = Attribution()


def retire(name: str, boot: int, cancelled: asyncio.Event) -> None:
    """Retire the record and mark its name in one transaction before watching for reuse."""
    store.delete(name, boot_offset=boot)
    worker.transient.pop(name, None)
    cancel_deletion(name)
    worker.deletions[name] = cancelled


def cancel_deletion(name: str) -> None:
    if pending := worker.deletions.pop(name, None):
        pending.set()


def membership_revision() -> tuple[int, int]:
    return worker.counter_revision, store.ambiguity_revision


def counter_generation(name: str) -> object:
    return worker.counter_generations.setdefault(name, object())


def invalidate_counter_generation(name: str, *, changing_membership: bool = False) -> None:
    previous = worker.counter_generations.pop(name, None)
    if previous is not None or changing_membership:
        worker.counter_revision += 1


def note_connection(name: str, boot: int) -> None:
    # Failed subscriptions can accumulate names before the next SSM resolution.
    # Never evict a pending identity to make room for a new observation.
    if len(worker.pending) >= 4_096 and name not in worker.pending:
        raise ConnectionError
    worker.pending[name] = boot


def connection_gap(boot: int | None) -> None:
    worker.gap_boot = boot


def transient_ref(name: str) -> str | None:
    current = worker.transient.get(name)
    return current[1] if current else None


def _may_survive(previous: int | None, boot: int) -> bool:
    return previous is not None and (previous < 0 or boot <= previous)


@dataclass(frozen=True)
class Ownership:
    ref: str
    mismatch: bool
    ambiguous: bool

    def matches(self, ref: str) -> bool:
        return not self.mismatch and self.ref == ref


def resolve_one(name: str, entry: dict | None, live: dict | None, boot: int) -> Ownership | None:
    """A lookup is evidence only about the requested name."""
    records = {name: entry} if entry else {}
    users = {name: live} if live else {}
    info = _resolve(records, users, boot, only=name).get(name)
    if not info:
        return None
    return Ownership(info["identity_ref"], info["identity"] == "Identity mismatch", info["ambiguous"])


def has_live_identity(info: dict) -> bool:
    return info["identity"] in ("Matched", "SSM-only")


def resolve(records: dict[str, dict], live: dict[str, dict], boot: int,
            *, admissions: Iterable[str] = ()) -> dict[str, dict]:
    """Resolve one SSM snapshot. Only references from the same generation can own an observation."""
    return _resolve(records, live, boot, admissions=admissions)


def _resolve(records: dict[str, dict], live: dict[str, dict], boot: int,
             *, only: str | None = None, admissions: Iterable[str] = ()) -> dict[str, dict]:
    # Only a complete directory can retire absent owners and consume all
    # pending connection names. Preserve the directory's live-first ordering.
    admissions = set(admissions)
    if only is None:
        names = dict.fromkeys([*live, *records, *worker.transient, *worker.counter_generations,
                               *worker.pending, *admissions])
    else:
        names = {only: None}

    disputed: set[str] = set()
    result = {}
    for name in names:
        entry, user = records.get(name), live.get(name)
        if entry or user:
            cancel_deletion(name)
        if worker.update_transient_identity(name, user, stored=entry is not None):
            disputed.add(name)
        # A surviving flow for an absent name cannot belong to a new owner.
        # Existing records can still own flows after access was revoked.
        if not user and (not entry or name in admissions):
            if _may_survive(worker.pending.get(name), boot) or (
                name in admissions and _may_survive(worker.gap_boot, boot)
            ):
                disputed.add(name)

        mismatch = entry is not None and user is not None and not matches_live(entry, user)
        if not entry or not user or mismatch:
            invalidate_counter_generation(name)
        if entry:
            ref = entry["identity_ref"]
            state = "Matched" if user else "Missing from SSM"
            if mismatch:
                state = "Identity mismatch"
                disputed.add(name)
        elif user:
            ref = transient_ref(name)
            state = "SSM-only"
        else:
            continue
        result[name] = {"username": name, "identity_ref": ref, "identity": state}

    markers = store.reconcile_ambiguity(disputed, boot, only=only)
    if only is None:
        worker.pending.clear()
    for name, info in result.items():
        info["ambiguous"] = name in markers
    return result


def known_refs(records: Iterable[dict]) -> set[str]:
    """Include already observed SSM-only users when queuing a name-only bulk reset."""
    return {u["identity_ref"] for u in records} | {ref for _, ref in worker.transient.values()}


def directory_ref(rows: Iterable[dict]) -> str:
    """Bind a bulk reset to the identities displayed, independent of traffic order."""
    refs = sorted(row["identity_ref"] for row in rows)
    return hashlib.sha256(",".join(refs).encode()).hexdigest()
