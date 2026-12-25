"""Approximate Last activity from live bytes and non-clearing SSM snapshots."""

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from app import identity, ssm_api, store, usage

INTERVAL = 60
# Allow scheduling jitter while excluding a missed minute.
MAX_GAP = timedelta(seconds=INTERVAL * 1.5)
logger = logging.getLogger(__name__)


def enabled() -> bool:
    return os.getenv("SING_BOX_USER_ACTIVITY_ENABLED", "true") == "true"


class LastActivity:
    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self._boot = -1
        self._sampled_at: datetime | None = None
        self._counters: dict[tuple[str, object | None], tuple[int, int]] = {}
        self._pending: dict[str, store.ActivityUpdate] = {}
        self._latest: dict[str, str] = {}
        self._visible: set[str] = set()
        self._revision = store.ambiguity_revision

    def view(self, row: dict, entry: dict) -> str | None:
        if row["identity"] == "Identity mismatch":
            return None
        ref = row["identity_ref"]
        if row["identity"] == "SSM-only":
            return None if row["ambiguous"] else self._latest.get(ref)
        if ref != entry.get("identity_ref"):
            return None
        latest = self._latest.get(ref)
        stored = entry.get("last_activity")
        return latest if latest and (not stored or latest > stored) else stored

    def forget(self, ref: str) -> None:
        self._pending.pop(ref, None)
        self._latest.pop(ref, None)
        self._visible.discard(ref)
        self._counters = {key: value for key, value in self._counters.items() if key[0] != ref}

    def reconcile(self, records: dict[str, dict], users: dict[str, dict]) -> None:
        managed = {entry["identity_ref"] for entry in records.values()}
        known = {info["identity_ref"] for info in users.values()}
        self._pending = {ref: value for ref, value in self._pending.items() if ref in managed}
        self._latest = {ref: value for ref, value in self._latest.items() if ref in known}
        self._visible = {info["identity_ref"] for info in users.values()
                         if info["identity"] != "Identity mismatch"
                         and (info["identity"] != "SSM-only" or not info["ambiguous"])}
        self._revision = store.ambiguity_revision

    def snapshot(self) -> dict[str, str]:
        if self._revision != store.ambiguity_revision:
            return {}
        return {ref: at for ref, at in self._latest.items() if ref in self._visible}

    def record(self, row: dict, entry: dict | None, observed: datetime) -> None:
        at = observed.astimezone(UTC).isoformat()
        if at <= (self.view(row, entry or {}) or ""):
            return
        ref = row["identity_ref"]
        self._latest[ref] = at
        if entry is not None:
            self._pending[ref] = store.ActivityUpdate(entry["name"], ref, at)

    def flush(self) -> None:
        if not self._pending:
            return
        try:
            store.save_activity(self._pending.values())
        except SQLAlchemyError:
            logger.warning("Could not save Last activity")
        else:
            self._pending.clear()

    async def observe(self) -> None:
        async with usage.counter_lock:
            self.flush()
            # Invalidate the previous baseline if this observation fails or is cancelled.
            previous, self._counters = self._counters, {}
            revision = identity.membership_revision()
        boot = usage.confirmed_boot()
        if boot < 0:
            return
        try:
            # SSM stats omit credentials. Bracket that read with membership checks.
            # Keep these network calls outside the lock used by profiles and resets.
            async with asyncio.timeout(ssm_api.HTTP_TIMEOUT):
                before_live = {user["username"]: dict(user) for user in await ssm_api.client.list_users()}
                counters = {row["username"]: row for row in await ssm_api.client.stats()}
                live = {user["username"]: user for user in await ssm_api.client.list_users()}
        except (ssm_api.SsmUnavailable, TimeoutError, KeyError, TypeError, ValueError):
            return

        async with usage.counter_lock:
            if boot != usage.confirmed_boot() or revision != identity.membership_revision():
                return

            now = self._now().astimezone(UTC)
            if boot != self._boot or self._sampled_at is None or not timedelta(0) <= now - self._sampled_at <= MAX_GAP:
                previous.clear()
            self._boot, self._sampled_at = boot, now
            records = {entry["name"]: entry for entry in store.records()}
            if before_live != live:
                # A dispute seen only at the start can leave surviving flows behind.
                identity.resolve(records, before_live, boot)
            users_by_name = identity.resolve(records, live, boot)
            self.reconcile(records, users_by_name)

            for name, info in users_by_name.items():
                if info["ambiguous"] or not identity.has_live_identity(info) or name not in counters:
                    continue
                live_key = live[name].get("uPSK")
                if not live_key or live_key != before_live.get(name, {}).get("uPSK"):
                    continue
                row = counters[name]
                up, down = row.get("uplinkBytes"), row.get("downlinkBytes")
                if type(up) is not int or type(down) is not int or min(up, down) < 0:
                    continue
                ref = info["identity_ref"]
                managed = name in records
                key = (ref, identity.counter_generation(name) if managed else None)
                self._counters[key] = (up, down)
                before = previous.get(key)
                if before is None:
                    continue
                before_up, before_down = before
                if up < before_up or down < before_down or (up, down) == before:
                    continue
                self.record(info, records.get(name), now)
