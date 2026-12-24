"""Approximate Last activity from consecutive non-clearing SSM snapshots."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from app import identity, ssm_api, store, usage

INTERVAL = 60
# Allow scheduling jitter while excluding a missed minute.
MAX_GAP = timedelta(seconds=INTERVAL * 1.5)
logger = logging.getLogger(__name__)


class LastActivity:
    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self._boot = -1
        self._sampled_at: datetime | None = None
        self._counters: dict[tuple[str, object | None], tuple[int, int]] = {}
        self._pending: dict[str, store.ActivityUpdate] = {}
        self._transient: dict[str, str] = {}

    def view(self, row: dict, entry: dict) -> str | None:
        if row["identity"] == "Identity mismatch":
            return None
        ref = row["identity_ref"]
        if row["identity"] == "SSM-only":
            return None if row["ambiguous"] else self._transient.get(ref)
        if ref != entry.get("identity_ref"):
            return None
        pending = self._pending.get(ref)
        stored = entry.get("last_activity")
        return pending.at if pending and (not stored or pending.at > stored) else stored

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
            revision = (identity.counter_revision, store.ambiguity_revision)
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
            if boot != usage.confirmed_boot() or revision != (identity.counter_revision, store.ambiguity_revision):
                return

            now = self._now().astimezone(UTC)
            if boot != self._boot or self._sampled_at is None or not timedelta(0) <= now - self._sampled_at <= MAX_GAP:
                previous.clear()
            self._boot, self._sampled_at = boot, now
            at = now.isoformat()

            records = {entry["name"]: entry for entry in store.records()}
            if before_live != live:
                # A dispute seen only at the start can leave surviving flows behind.
                identity.resolve(records, before_live, boot)
            users_by_name = identity.resolve(records, live, boot)
            managed_refs = {entry["identity_ref"] for entry in records.values()}
            self._pending = {ref: value for ref, value in self._pending.items() if ref in managed_refs}
            transient_refs = {info["identity_ref"] for info in users_by_name.values() if info["identity"] == "SSM-only"}
            self._transient = {ref: value for ref, value in self._transient.items() if ref in transient_refs}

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
                if managed:
                    latest = self.view(info, records[name])
                    if latest is None or at > latest:
                        self._pending[ref] = store.ActivityUpdate(name, ref, at)
                elif at > self._transient.get(ref, ""):
                    self._transient[ref] = at
