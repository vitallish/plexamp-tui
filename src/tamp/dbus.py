"""Just enough of the D-Bus wire protocol to offer an object on the session bus (see mpris.py):
the EXTERNAL handshake, messages in and out, and the value types MPRIS uses."""

from __future__ import annotations

import asyncio
import contextlib
import os
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

CALL, RETURN, ERROR, SIGNAL = 1, 2, 3, 4
NO_REPLY = 1
# header fields: code → signature
PATH, INTERFACE, MEMBER, ERROR_NAME, REPLY_SERIAL, DESTINATION, SENDER, SIGNATURE = range(1, 9)
_HEADER = {
    PATH: "o", INTERFACE: "s", MEMBER: "s", ERROR_NAME: "s",
    REPLY_SERIAL: "u", DESTINATION: "s", SENDER: "s", SIGNATURE: "g",
}  # fmt: skip
_FIXED = {"y": "B", "n": "h", "q": "H", "i": "i", "u": "I", "x": "q", "t": "Q", "d": "d", "b": "I"}
MAX_MESSAGE = 1 << 20  # nothing sent to a media player comes near 1 MiB


class DBusError(RuntimeError):
    def __init__(self, name: str, message: str) -> None:
        super().__init__(message)
        self.name = name


@dataclass(frozen=True)
class Variant:
    signature: str
    value: Any


@dataclass(frozen=True)
class Message:
    kind: int
    fields: dict[int, Any]
    body: list[Any] = field(default_factory=list)
    signature: str = ""
    flags: int = 0
    serial: int = 0


def split_signature(signature: str) -> list[str]:
    """The complete types in a signature: "sa{sv}as" → ["s", "a{sv}", "as"]."""
    types, i = [], 0
    while i < len(signature):
        start = i
        while signature[i] == "a":
            i += 1
        if signature[i] in "({":
            depth = 0
            while True:
                depth += {"(": 1, "{": 1, ")": -1, "}": -1}.get(signature[i], 0)
                i += 1
                if depth == 0:
                    break
        else:
            i += 1
        types.append(signature[start:i])
    return types


def _alignment(t: str) -> int:
    if t[0] in "({":
        return 8
    if t[0] in "gvy":
        return 1
    if t[0] in "soa":
        return 4
    return struct.calcsize(_FIXED[t[0]])


class Writer:
    def __init__(self) -> None:
        self.data = bytearray()

    def pad(self, n: int) -> None:
        self.data += bytes(-len(self.data) % n)

    def write(self, t: str, value: Any) -> None:
        self.pad(_alignment(t))
        if t in _FIXED:
            self.data += struct.pack("<" + _FIXED[t], value)
        elif t in "so":
            raw = value.encode()
            self.data += struct.pack("<I", len(raw)) + raw + b"\0"
        elif t == "g":
            raw = value.encode()
            self.data += bytes([len(raw)]) + raw + b"\0"
        elif t == "v":
            self.write("g", value.signature)
            self.write(value.signature, value.value)
        elif t[0] == "a":
            at = len(self.data)
            self.data += bytes(4)
            self.pad(_alignment(t[1:]))
            start = len(self.data)
            for item in value.items() if t[1] == "{" else value:
                self.write(t[1:], item)
            struct.pack_into("<I", self.data, at, len(self.data) - start)
        else:  # a struct or a dict entry
            for part, item in zip(split_signature(t[1:-1]), value, strict=True):
                self.write(part, item)


class Reader:
    def __init__(self, data: bytes, endian: str = "<") -> None:
        self.data, self.endian, self.at = data, endian, 0

    def pad(self, n: int) -> None:
        self.at += -self.at % n

    def _unpack(self, code: str) -> Any:
        (value,) = struct.unpack_from(self.endian + code, self.data, self.at)
        self.at += struct.calcsize(code)
        return value

    def read(self, t: str) -> Any:
        self.pad(_alignment(t))
        if t in _FIXED:
            value = self._unpack(_FIXED[t])
            return bool(value) if t == "b" else value
        if t in "sog":
            size = self._unpack("B" if t == "g" else "I")
            raw = self.data[self.at : self.at + size]
            self.at += size + 1
            return raw.decode()
        if t == "v":
            signature = self.read("g")
            return Variant(signature, self.read(signature))
        if t[0] == "a":
            size = self._unpack("I")
            self.pad(_alignment(t[1:]))
            end, items = self.at + size, []
            while self.at < end:
                items.append(self.read(t[1:]))
            return dict(items) if t[1] == "{" else items
        return tuple(self.read(part) for part in split_signature(t[1:-1]))


def encode(message: Message) -> bytes:
    body = Writer()
    for t, value in zip(split_signature(message.signature), message.body, strict=True):
        body.write(t, value)
    fields = {**message.fields, **({SIGNATURE: message.signature} if message.signature else {})}
    head = Writer()
    for t, value in zip(
        "yyyyuu", (0x6C, message.kind, message.flags, 1, len(body.data), message.serial), strict=True
    ):
        head.write(t, value)  # 0x6C: "l", little-endian
    head.write("a(yv)", [(code, Variant(_HEADER[code], v)) for code, v in fields.items()])
    head.pad(8)
    return bytes(head.data + body.data)


async def read_message(stream: asyncio.StreamReader) -> Message:
    start = await stream.readexactly(16)
    endian = "<" if start[0] == 0x6C else ">"
    body_size, serial, fields_size = struct.unpack_from(endian + "III", start, 4)
    padded = fields_size + (-fields_size % 8)
    if body_size + padded > MAX_MESSAGE:
        raise DBusError("org.freedesktop.DBus.Error.LimitsExceeded", "message too large")
    head = Reader(start + await stream.readexactly(padded), endian)
    head.at = 12
    fields = {code: v.value for code, v in head.read("a(yv)")}
    body = Reader(await stream.readexactly(body_size), endian)
    signature = fields.get(SIGNATURE, "")
    values = [body.read(t) for t in split_signature(signature)]
    return Message(start[1], fields, values, signature, start[2], serial)


def unix_paths(address: str) -> list[str]:
    """The unix sockets in DBUS_SESSION_BUS_ADDRESS (abstract ones start with a NUL)."""
    paths = []
    for part in address.split(";"):
        if not part.startswith("unix:"):
            continue
        options = dict(kv.split("=", 1) for kv in part[5:].split(",") if "=" in kv)
        if "path" in options:
            paths.append(unquote(options["path"]))
        elif "abstract" in options:
            paths.append("\0" + unquote(options["abstract"]))
    return paths


Handler = Callable[[Message], Awaitable[tuple[str, list[Any]]]]


class Connection:
    """A session-bus connection. Method calls go to `handler`, which returns (signature, values)
    or raises DBusError."""

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self._calls: set[asyncio.Task] = set()
        self._serial = 0
        self._pending: dict[int, asyncio.Future] = {}

    async def open(self, address: str) -> None:
        error: OSError = ConnectionRefusedError("no session bus")
        for path in unix_paths(address):
            try:
                reader, self._writer = await asyncio.open_unix_connection(path)
                break
            except OSError as e:
                error = e
        else:
            raise error
        uid = str(os.getuid()).encode().hex()
        self._writer.write(f"\0AUTH EXTERNAL {uid}\r\n".encode())
        if not (await reader.readline()).startswith(b"OK"):
            raise ConnectionRefusedError("the session bus refused the sign-in")
        self._writer.write(b"BEGIN\r\n")
        self._task = asyncio.create_task(self._read(reader))
        await self.bus("Hello")

    async def bus(self, member: str, signature: str = "", *args: Any) -> list[Any]:
        """Call the bus itself."""
        name = "org.freedesktop.DBus"
        fields = {PATH: "/org/freedesktop/DBus", DESTINATION: name, INTERFACE: name, MEMBER: member}
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[self._serial + 1] = future
        self._send(Message(CALL, fields, list(args), signature))
        return await asyncio.wait_for(future, 5)

    async def request_name(self, name: str) -> bool:
        """Own this name; False if someone else does (we don't queue for it)."""
        return (await self.bus("RequestName", "su", name, 4))[0] in (1, 4)

    def signal(self, path: str, interface: str, member: str, signature: str, *args: Any) -> None:
        fields = {PATH: path, INTERFACE: interface, MEMBER: member}
        self._send(Message(SIGNAL, fields, list(args), signature))

    def _send(self, message: Message) -> None:
        if self._writer is None or self._writer.is_closing():
            return
        self._serial += 1
        self._writer.write(
            encode(
                Message(
                    message.kind, message.fields, message.body, message.signature, message.flags, self._serial
                )
            )
        )

    async def _read(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                message = await read_message(reader)
                if message.kind == CALL:
                    task = asyncio.create_task(self._answer(message))
                    self._calls.add(task)
                    task.add_done_callback(self._calls.discard)
                elif future := self._pending.pop(message.fields.get(REPLY_SERIAL, 0), None):
                    if message.kind == ERROR and not future.done():
                        text = str(message.body[0]) if message.body else "error"
                        future.set_exception(DBusError(message.fields.get(ERROR_NAME, ""), text))
                    elif not future.done():
                        future.set_result(message.body)
        except (OSError, EOFError, ValueError, IndexError, KeyError, struct.error, DBusError):
            pass  # the bus went away, or sent something we can't follow: music plays on without it
        finally:
            if self._writer is not None:
                self._writer.close()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionResetError("the session bus went away"))

    async def _answer(self, call: Message) -> None:
        fields: dict[int, Any] = {REPLY_SERIAL: call.serial}
        if SENDER in call.fields:
            fields[DESTINATION] = call.fields[SENDER]
        try:
            signature, values = await self.handler(call)
            reply = Message(RETURN, fields, values, signature)
        except DBusError as e:
            reply = Message(ERROR, {**fields, ERROR_NAME: e.name}, [str(e)], "s")
        except Exception:  # a bad argument: an error for the caller, never for us
            name = "org.freedesktop.DBus.Error.Failed"
            reply = Message(ERROR, {**fields, ERROR_NAME: name}, ["failed"], "s")
        if not call.flags & NO_REPLY:
            self._send(reply)

    async def close(self) -> None:
        for task in (self._task, *self._calls):
            if task is not None:
                task.cancel()
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
