from google.protobuf import empty_pb2 as _empty_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ConnectionEventType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    CONNECTION_EVENT_NEW: _ClassVar[ConnectionEventType]
    CONNECTION_EVENT_UPDATE: _ClassVar[ConnectionEventType]
    CONNECTION_EVENT_CLOSED: _ClassVar[ConnectionEventType]
CONNECTION_EVENT_NEW: ConnectionEventType
CONNECTION_EVENT_UPDATE: ConnectionEventType
CONNECTION_EVENT_CLOSED: ConnectionEventType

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

class CloseConnectionRequest(_message.Message):
    __slots__ = ("id",)
    ID_FIELD_NUMBER: _ClassVar[int]
    id: str
    def __init__(self, id: _Optional[str] = ...) -> None: ...

class SubscribeConnectionsRequest(_message.Message):
    __slots__ = ("interval",)
    INTERVAL_FIELD_NUMBER: _ClassVar[int]
    interval: int
    def __init__(self, interval: _Optional[int] = ...) -> None: ...

class ConnectionEvent(_message.Message):
    __slots__ = ("type", "id", "connection", "uplinkDelta", "downlinkDelta", "closedAt")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    ID_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_FIELD_NUMBER: _ClassVar[int]
    UPLINKDELTA_FIELD_NUMBER: _ClassVar[int]
    DOWNLINKDELTA_FIELD_NUMBER: _ClassVar[int]
    CLOSEDAT_FIELD_NUMBER: _ClassVar[int]
    type: ConnectionEventType
    id: str
    connection: Connection
    uplinkDelta: int
    downlinkDelta: int
    closedAt: int
    def __init__(self, type: _Optional[_Union[ConnectionEventType, str]] = ..., id: _Optional[str] = ..., connection: _Optional[_Union[Connection, _Mapping]] = ..., uplinkDelta: _Optional[int] = ..., downlinkDelta: _Optional[int] = ..., closedAt: _Optional[int] = ...) -> None: ...

class ConnectionEvents(_message.Message):
    __slots__ = ("events", "reset")
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    RESET_FIELD_NUMBER: _ClassVar[int]
    events: _containers.RepeatedCompositeFieldContainer[ConnectionEvent]
    reset: bool
    def __init__(self, events: _Optional[_Iterable[_Union[ConnectionEvent, _Mapping]]] = ..., reset: bool = ...) -> None: ...

class Connection(_message.Message):
    __slots__ = ("id", "inbound", "inboundType", "user", "closedAt", "uplinkTotal", "downlinkTotal")
    ID_FIELD_NUMBER: _ClassVar[int]
    INBOUND_FIELD_NUMBER: _ClassVar[int]
    INBOUNDTYPE_FIELD_NUMBER: _ClassVar[int]
    USER_FIELD_NUMBER: _ClassVar[int]
    CLOSEDAT_FIELD_NUMBER: _ClassVar[int]
    UPLINKTOTAL_FIELD_NUMBER: _ClassVar[int]
    DOWNLINKTOTAL_FIELD_NUMBER: _ClassVar[int]
    id: str
    inbound: str
    inboundType: str
    user: str
    closedAt: int
    uplinkTotal: int
    downlinkTotal: int
    def __init__(self, id: _Optional[str] = ..., inbound: _Optional[str] = ..., inboundType: _Optional[str] = ..., user: _Optional[str] = ..., closedAt: _Optional[int] = ..., uplinkTotal: _Optional[int] = ..., downlinkTotal: _Optional[int] = ...) -> None: ...
