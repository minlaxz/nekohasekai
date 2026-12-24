"""Aggregate open managed flows without retaining native connection details."""

import asyncio
import os
from collections import Counter
from datetime import UTC, datetime
from time import monotonic

from app import identity, lifecycle, native, ssm_api, store, usage
from app.native import started_service_pb2 as pb
from app.status import LiveFeed, UserConnections


def enabled() -> bool:
    return os.getenv("SING_BOX_USER_ACTIVITY_ENABLED") == "true"


def apply_batch(flows: dict[str, str], inbound: str, batch: pb.ConnectionEvents) -> None:
    if batch.reset:
        flows.clear()
    for event in batch.events:
        conn = event.connection
        if event.type == pb.CONNECTION_EVENT_CLOSED or event.closedAt or conn.closedAt:
            flows.pop(event.id, None)
        elif (event.type == pb.CONNECTION_EVENT_NEW and event.id and conn.user
              and conn.inbound == inbound and conn.inboundType == "shadowsocks"):
            flows[event.id] = conn.user
    # grpc.aio can hold the last yielded message until the next (possibly much later) event.
    batch.Clear()


class LiveConnections(LiveFeed[UserConnections]):
    def __init__(self) -> None:
        super().__init__(UserConnections, "connections")
        self._instance: int | None = None
        self._unowned: set[str] = set()

    def view(self) -> UserConnections:
        return super().view() if enabled() else UserConnections("Disabled")

    async def _subscribe(self) -> None:
        flows: dict[str, str] = {}
        boot = usage.confirmed_boot()
        async with native.connection_stream() as (started, inbound, frames, verify):
            if self._instance != started:
                self._unowned.clear()
                self._instance = started
            self._snapshot = UserConnections("Connecting", self._snapshot.observed_at)
            self._received = monotonic()
            async with asyncio.timeout(5):
                first = await anext(frames)
                if not first.reset:
                    raise ConnectionError
                apply_batch(flows, inbound, first)

            async def receive() -> None:
                async for batch in frames:
                    apply_batch(flows, inbound, batch)
                raise ConnectionError  # EOF invalidates the whole set, even during an SSM read.

            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(receive())
                    while True:
                        # The stream emits no heartbeat. Recheck the instance even under continuous traffic.
                        await verify()
                        await self._publish(flows, boot)
                        await asyncio.sleep(2)
            except ExceptionGroup as errors:
                # Preserve the RPC failure category for the shared retry policy.
                raise errors.exceptions[0] from None

    async def _publish(self, flows: dict[str, str], boot: int) -> None:
        async with usage.counter_lock:
            live = {u["username"]: u for u in await ssm_api.client.list_users()}
            if boot != usage.confirmed_boot():
                raise ConnectionError
            records = {u["name"]: u for u in store.records()}
            users = identity.resolve(records, live, boot)
            totals = Counter(flows.values())
            # A name observed before it existed in either directory cannot acquire
            # an owner on a later read. Keep the doubt across same-instance gaps.
            self._unowned.intersection_update(totals)
            self._unowned.update(totals.keys() - users.keys())
            counts: dict[str, int | None] = {}
            now = lifecycle.now()
            for name, info in users.items():
                # A revoked user can still own open flows after removal from SSM.
                revoked = name in records and lifecycle.is_out(records[name], now)
                disputed = info["ambiguous"] or name in self._unowned
                trusted = not disputed and (identity.has_live_identity(info) or revoked)
                counts[info["identity_ref"]] = totals[name] if trusted else None
            self._snapshot = UserConnections("Live", datetime.now(UTC), counts)
            self._received = monotonic()
