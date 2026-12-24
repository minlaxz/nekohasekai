"""Read-only client for the private sing-box 1.14.2 service (API v4)."""

import asyncio
import logging
import os
import re
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import grpc.aio
from google.protobuf.empty_pb2 import Empty

from .started_service_pb2 import Status, SubscribeStatusRequest
from .started_service_pb2_grpc import StartedServiceStub

_reported_version: tuple[str, int] | None = None


def _record_version(core: str, api: int) -> None:
    global _reported_version
    # Only log a bounded release number. Peer-provided text can contain credentials.
    if not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", core):
        core = "unknown"
    if _reported_version != (core, api):
        logging.getLogger(__name__).info("sing-box core %s, API %d", core, api)
        _reported_version = core, api


class Misconfigured(Exception):
    """The local settings are invalid or the service rejected the credential."""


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


@asynccontextmanager
async def status_stream() -> AsyncIterator[tuple[int, AsyncIterator[Status]]]:
    host = os.getenv("APP_INTERNAL_SING_BOX_HOST", "sing-box")
    port = os.getenv("SING_BOX_API_PORT") or "9091"
    if not host or not re.fullmatch("[1-9][0-9]{0,4}", port) or int(port) > 65535:
        raise Misconfigured
    try:
        secret = await asyncio.to_thread(_credential)
    except (OSError, ValueError):
        raise Misconfigured from None
    metadata = (("authorization", f"Bearer {secret}"),)
    try:
        async with grpc.aio.insecure_channel(
            f"{host}:{port}", options=(("grpc.enable_http_proxy", 0),)
        ) as channel:
            client = StartedServiceStub(channel)
            version = await client.GetVersion(Empty(), metadata=metadata, timeout=2)
            _record_version(version.version, version.apiVersion)
            if version.apiVersion != 4:
                raise Incompatible
            started = await client.GetStartedAt(Empty(), metadata=metadata, timeout=2)
            request = SubscribeStatusRequest(interval=2_000_000_000)  # Go time.Duration in nanoseconds
            yield started.startedAt, client.SubscribeStatus(request, metadata=metadata)
    except grpc.aio.AioRpcError as error:
        if error.code() in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED):
            raise Misconfigured from None
        if error.code() == grpc.StatusCode.UNIMPLEMENTED:
            raise Incompatible from None
        raise
