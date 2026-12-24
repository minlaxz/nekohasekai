from google.protobuf import empty_pb2 as _empty_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class Version(_message.Message):
    __slots__ = ("version", "apiVersion")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    APIVERSION_FIELD_NUMBER: _ClassVar[int]
    version: str
    apiVersion: int
    def __init__(self, version: _Optional[str] = ..., apiVersion: _Optional[int] = ...) -> None: ...

class SubscribeStatusRequest(_message.Message):
    __slots__ = ("interval",)
    INTERVAL_FIELD_NUMBER: _ClassVar[int]
    interval: int
    def __init__(self, interval: _Optional[int] = ...) -> None: ...

class Status(_message.Message):
    __slots__ = ("memory", "goroutines", "connectionsIn", "connectionsOut", "trafficAvailable", "uplink", "downlink", "uplinkTotal", "downlinkTotal")
    MEMORY_FIELD_NUMBER: _ClassVar[int]
    GOROUTINES_FIELD_NUMBER: _ClassVar[int]
    CONNECTIONSIN_FIELD_NUMBER: _ClassVar[int]
    CONNECTIONSOUT_FIELD_NUMBER: _ClassVar[int]
    TRAFFICAVAILABLE_FIELD_NUMBER: _ClassVar[int]
    UPLINK_FIELD_NUMBER: _ClassVar[int]
    DOWNLINK_FIELD_NUMBER: _ClassVar[int]
    UPLINKTOTAL_FIELD_NUMBER: _ClassVar[int]
    DOWNLINKTOTAL_FIELD_NUMBER: _ClassVar[int]
    memory: int
    goroutines: int
    connectionsIn: int
    connectionsOut: int
    trafficAvailable: bool
    uplink: int
    downlink: int
    uplinkTotal: int
    downlinkTotal: int
    def __init__(self, memory: _Optional[int] = ..., goroutines: _Optional[int] = ..., connectionsIn: _Optional[int] = ..., connectionsOut: _Optional[int] = ..., trafficAvailable: bool = ..., uplink: _Optional[int] = ..., downlink: _Optional[int] = ..., uplinkTotal: _Optional[int] = ..., downlinkTotal: _Optional[int] = ...) -> None: ...

class StartedAt(_message.Message):
    __slots__ = ("startedAt",)
    STARTEDAT_FIELD_NUMBER: _ClassVar[int]
    startedAt: int
    def __init__(self, startedAt: _Optional[int] = ...) -> None: ...
