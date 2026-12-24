"""Bind exact Shadowsocks usernames to their authenticated identity."""

import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable

from app import store

K_PATTERN = re.compile(r"^[A-Za-z0-9+/]{20}==$")


def ssm_key(k: str) -> str:
    """The SS-2022 user key for a `k` (#24): drop `==`, append the first 4 characters.
    24 base64 characters, 18 bytes; sing-box hashes keys longer than 16 bytes down to 16.
    `k` stays what the user holds; this is what ssm-api and the client outbounds get."""
    if not K_PATTERN.match(k):
        raise ValueError("PSK must be 20 base64 characters followed by '=='")
    key = k[:-2] + k[:4]
    assert len(base64.b64decode(key, validate=True)) == 18
    return key


def matches_live(entry: dict, live: dict) -> bool:
    """A missing or malformed key is never evidence of a match."""
    try:
        return live["username"] == entry["name"] and live.get("uPSK") == ssm_key(entry["password"])
    except ValueError:
        return False


def disputes(records: dict[str, dict], live: dict[str, dict]) -> set[str]:
    return {name for name in records.keys() & live.keys() if not matches_live(records[name], live[name])}


# SSM-only identities have no User record. References expire on API restart.
_secret = secrets.token_bytes(32)


def live_ref(live: dict, change: store.AmbiguousName | None, boot: int) -> str:
    parts = (str(boot), live["username"], live.get("uPSK") or "", change.revision if change else "")
    return hmac.new(_secret, "\0".join(parts).encode(), "sha256").hexdigest()


def resolve(records: dict[str, dict], live: dict[str, dict], boot: int) -> dict[str, dict]:
    """Resolve one SSM snapshot. Only references from the same generation can own an observation."""
    disputed = disputes(records, live)
    changes = store.ambiguous_names(disputed, boot)
    result = {}
    for name in dict.fromkeys([*live, *records]):
        change = changes.get(name)
        if name in records:
            ref = records[name]["identity_ref"]
            state = "Matched" if name in live else "Missing from SSM"
            if name in disputed:
                state = "Identity mismatch"
        else:
            ref = live_ref(live[name], change, boot)
            state = "SSM-only"
        result[name] = {"username": name, "identity_ref": ref, "identity": state, "ambiguous": change is not None}
    return result


def directory_ref(rows: Iterable[dict]) -> str:
    """Bind a bulk reset to the identities displayed, independent of traffic order."""
    refs = sorted(row["identity_ref"] for row in rows)
    return hashlib.sha256(",".join(refs).encode()).hexdigest()
