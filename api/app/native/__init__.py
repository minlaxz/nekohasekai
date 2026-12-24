"""Read-only client for the private sing-box 1.14.2 service (API v4)."""

import asyncio
import os
import re
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import grpc.aio
from google.protobuf.empty_pb2 import Empty

from .started_service_pb2 import Status, SubscribeStatusRequest
from .started_service_pb2_grpc import StartedServiceStub


class Incompatible(Exception):
    """The server does not speak the pinned status protocol."""


def _credential() -> str:
    path = Path(os.getenv("APP_INTERNAL_SING_BOX_SECRET_FILE", "/sing-box/sing-box-api.secret"))
    info = path.lstat()
    if (info.st_mode != stat.S_IFREG | 0o600 or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_size != 64):
        raise ValueError("Invalid credential file")
    secret = path.read_text(encoding="ascii")
    if not re.fullmatch("[0-9a-f]{64}", secret):
        raise ValueError("Invalid credential")
    return secret


async def status_frames() -> AsyncIterator[tuple[int, Status]]:
    host = os.getenv("APP_INTERNAL_SING_BOX_HOST", "sing-box")
    port = int(os.getenv("SING_BOX_API_PORT") or "9091")
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    secret = await asyncio.to_thread(_credential)
    metadata = (("authorization", f"Bearer {secret}"),)
    async with grpc.aio.insecure_channel(
        f"{host}:{port}", options=(("grpc.enable_http_proxy", 0),)
    ) as channel:
        client = StartedServiceStub(channel)
        version = await client.GetVersion(Empty(), metadata=metadata, timeout=2)
        if version.apiVersion != 4:
            raise Incompatible
        started = await client.GetStartedAt(Empty(), metadata=metadata, timeout=2)
        request = SubscribeStatusRequest(interval=2_000_000_000)  # Go time.Duration in nanoseconds
        async for frame in client.SubscribeStatus(request, metadata=metadata):
            yield started.startedAt, frame
