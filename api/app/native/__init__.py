"""Monitoring and targeted control client for the private sing-box 1.14.2 service (API v4)."""

import asyncio
import json
import logging
import os
import re
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import grpc.aio
from google.protobuf.empty_pb2 import Empty

from .started_service_pb2 import (
    CloseConnectionRequest,
    ConnectionEvents,
    Status,
    SubscribeConnectionsRequest,
    SubscribeStatusRequest,
)
from .started_service_pb2_grpc import StartedServiceStub

_reported_version: tuple[str, int] | None = None
CONNECTION_INTERVAL = 2  # seconds
MAX_MESSAGE_BYTES = 1 << 20


def _record_version(core: str, api: int) -> None:
    global _reported_version
    # Only log a bounded release number. Peer-provided text can contain credentials.
    if not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", core):
        core = "unknown"
    if _reported_version != (core, api):
        logging.getLogger(__name__).info("sing-box core %s, API %d", core, api)
        _reported_version = core, api


class InstanceChanged(ConnectionError):
    """The current connection subscription no longer identifies this instance."""


class Misconfigured(Exception):
    """The local settings are invalid or the service rejected the credential."""


class Incompatible(Exception):
    """The server does not speak the pinned status protocol."""


def _secret_path() -> Path:
    return Path(os.getenv("APP_INTERNAL_SING_BOX_SECRET_FILE", "/sing-box/sing-box-api.secret"))


def control_ready() -> bool:
    """Only the restricted proxy publishes the current boot offset. Older peers advance past it."""
    cache = _secret_path().parent / "cache"
    try:
        size = (cache / "ssm-boots").stat().st_size
        return size > 0 and size % 65 == 0 and (cache / "ssm-control-boot").read_bytes() == f"{size}\n".encode()
    except OSError:
        return False


def _credential() -> str:
    path = _secret_path()
    info = path.lstat()
    if (info.st_mode != stat.S_IFREG | 0o600 or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_size != 64):
        raise ValueError("Invalid credential file")
    secret = path.read_text(encoding="ascii")
    if not re.fullmatch("[0-9a-f]{64}", secret):
        raise ValueError("Invalid credential")
    return secret


@asynccontextmanager
async def _service() -> AsyncIterator[tuple[StartedServiceStub, tuple[tuple[str, str], ...], int]]:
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
            f"{host}:{port}", options=(
                ("grpc.enable_http_proxy", 0),
                ("grpc.max_receive_message_length", MAX_MESSAGE_BYTES),
                # Keep transport flow control bounded even on a fast local link.
                ("grpc.http2.bdp_probe", 0),
                ("grpc.http2.lookahead_bytes", 0),
            )
        ) as channel:
            client = StartedServiceStub(channel)
            version = await client.GetVersion(Empty(), metadata=metadata, timeout=2)
            _record_version(version.version, version.apiVersion)
            if version.apiVersion != 4:
                raise Incompatible
            started = await client.GetStartedAt(Empty(), metadata=metadata, timeout=2)
            yield client, metadata, started.startedAt
    except grpc.aio.AioRpcError as error:
        if error.code() in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED):
            raise Misconfigured from None
        if error.code() == grpc.StatusCode.UNIMPLEMENTED:
            raise Incompatible from None
        raise


@asynccontextmanager
async def status_stream() -> AsyncIterator[tuple[int, AsyncIterator[Status]]]:
    async with _service() as (client, metadata, started):
        request = SubscribeStatusRequest(interval=2_000_000_000)  # Go time.Duration in nanoseconds
        yield started, client.SubscribeStatus(request, metadata=metadata)


def _managed_inbound() -> str:
    try:
        tag = json.loads(_secret_path().with_suffix(".inbound").read_text())
    except (OSError, ValueError):
        raise Misconfigured from None
    if not isinstance(tag, str) or not tag:
        raise Misconfigured
    return tag


@dataclass(frozen=True)
class ConnectionStream:
    started: int
    inbound: str
    frames: AsyncIterator[ConnectionEvents]
    verify_instance: Callable[[], Awaitable[None]]
    close_connection: Callable[[str], Awaitable[str | None]]


@asynccontextmanager
async def connection_stream() -> AsyncIterator[ConnectionStream]:
    async with _service() as (client, metadata, started):
        inbound = await asyncio.to_thread(_managed_inbound)

        async def verify_instance() -> None:
            current = await client.GetStartedAt(Empty(), metadata=metadata, timeout=2)
            if started <= 0 or current.startedAt != started:
                raise InstanceChanged

        async def close_connection(key: str) -> str | None:
            try:
                await client.CloseConnection(CloseConnectionRequest(id=key), metadata=metadata, timeout=2)
            except grpc.aio.AioRpcError as error:
                return error.code().name.lower()
            return None

        request = SubscribeConnectionsRequest(interval=CONNECTION_INTERVAL * 1_000_000_000)
        stream = client.SubscribeConnections(request, metadata=metadata)
        try:
            yield ConnectionStream(started, inbound, aiter(stream), verify_instance, close_connection)
        finally:
            stream.cancel()
