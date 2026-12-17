"""Per-user usage since Reset usage (ADR 0007)."""

import asyncio
import hashlib
import json
from pathlib import Path

from app import ssm_api, store

# Serialize live counter snapshots with resets and changes to sing-box membership.
counter_lock = asyncio.Lock()
SSM_CACHE = Path("/sing-box/cache/ssm-cache.json")


def boot_log_size() -> int:
    try:
        return SSM_CACHE.with_name("ssm-boots").stat().st_size
    except FileNotFoundError:
        return 0


def _next_boot(offset: int) -> str:
    try:
        with SSM_CACHE.with_name("ssm-boots").open("rb") as boots:
            boots.seek(offset)
            return boots.readline(65).decode("ascii").strip()
    except FileNotFoundError:
        return ""


def save_resets(rows: list[dict], boot_offset: int) -> None:
    """Pair one stats snapshot with one checkpoint and commit all baselines together."""
    try:
        snapshot = SSM_CACHE.read_bytes()
        cache = json.loads(snapshot)["endpoints"]["/"]
    except FileNotFoundError:
        snapshot, cache = b"", {}  # fresh volume or an upstream without a cache
    except (OSError, ValueError, KeyError) as exc:
        raise ssm_api.SsmUnavailable("Cannot read the ssm-api traffic checkpoint") from exc
    if boot_log_size() != boot_offset:
        raise ssm_api.SsmUnavailable("sing-box restarted during reset; retry")
    checkpoint = hashlib.sha256(snapshot).hexdigest()
    baselines = []
    for row in rows:
        name = row["username"]
        up, down = row.get("uplinkBytes", 0), row.get("downlinkBytes", 0)
        cached_up = min(up, cache.get("user_uplink", {}).get(name, 0))
        cached_down = min(down, cache.get("user_downlink", {}).get(name, 0))
        pending = (up, down) != (cached_up, cached_down)
        baselines.append(store.UsageBaseline(
            name=name, uplink=up, downlink=down,
            cached_uplink=cached_up, cached_downlink=cached_down,
            checkpoint=checkpoint if pending else None, boot_offset=boot_offset,
        ))
    store.save_usage_baselines(baselines)


def _adjust(row: dict, baseline: store.UsageBaseline | None) -> dict:
    if baseline is None:
        return row
    up, down = row.get("uplinkBytes", 0), row.get("downlinkBytes", 0)
    restored = _next_boot(baseline.boot_offset) if baseline.checkpoint else ""
    rewind = up < baseline.uplink or down < baseline.downlink
    if rewind or (restored and restored == baseline.checkpoint):
        # The first boot since reset identifies exactly which checkpoint survived the crash.
        baseline.uplink = min(up, baseline.cached_uplink)
        baseline.downlink = min(down, baseline.cached_downlink)
    if rewind or restored:
        baseline.checkpoint = None
        store.save_usage_baselines([baseline])
    return {**row, "uplinkBytes": up - baseline.uplink, "downlinkBytes": down - baseline.downlink}


async def get_user(username: str) -> dict | None:
    async with counter_lock:
        row = await ssm_api.client.get_user(username)
        if row is None:
            return None
        return _adjust(row, store.usage_baseline(username))


async def stats() -> list[dict]:
    async with counter_lock:
        rows, users = await asyncio.gather(ssm_api.client.stats(), ssm_api.client.list_users())
        baselines = store.usage_baselines()
        keys = {u["username"]: u.get("uPSK") for u in users}
        result = []
        for row in rows:
            name = row["username"]
            if name in keys:
                row["uPSK"] = keys[name]
            result.append(_adjust(row, baselines.get(name)))
        return result
