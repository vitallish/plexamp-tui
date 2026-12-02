"""MPRIS: tamp on the desktop's media controls and media keys (Linux), through the session bus.

It drives tamp's own queue (so Previous and Next work, on a remote player too), and tells the
desktop only what's on screen: no server address and no token; the cover is a local file."""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import time
from pathlib import Path
from typing import Any, Protocol

from tamp.dbus import INTERFACE, MEMBER, PATH, Connection, DBusError, Message, Variant
from tamp.models import Playback, Track
from tamp.queue import Queue

NAME = "org.mpris.MediaPlayer2.tamp"
OBJECT = "/org/mpris/MediaPlayer2"
ROOT, PLAYER = "org.mpris.MediaPlayer2", "org.mpris.MediaPlayer2.Player"
PROPERTIES = "org.freedesktop.DBus.Properties"
OPTIONAL = ("org.mpris.MediaPlayer2.TrackList", "org.mpris.MediaPlayer2.Playlists")  # not offered
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"
JUMP_MS = 1500  # a position this far from where playing on would be is a seek
WRITABLE = {"Volume": "d", "Rate": "d"}

_XML = f"""<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
 <interface name="{ROOT}">
  <method name="Raise"/><method name="Quit"/>
  {{root}}
 </interface>
 <interface name="{PLAYER}">
  <method name="Next"/><method name="Previous"/><method name="Pause"/><method name="PlayPause"/>
  <method name="Stop"/><method name="Play"/>
  <method name="Seek"><arg name="Offset" type="x" direction="in"/></method>
  <method name="SetPosition"><arg name="TrackId" type="o" direction="in"/>
   <arg name="Position" type="x" direction="in"/></method>
  <signal name="Seeked"><arg name="Position" type="x"/></signal>
  {{player}}
 </interface>
 <interface name="{PROPERTIES}">
  <method name="Get"><arg type="s" direction="in"/><arg type="s" direction="in"/>
   <arg type="v" direction="out"/></method>
  <method name="GetAll"><arg type="s" direction="in"/><arg type="a{{{{sv}}}}" direction="out"/></method>
  <method name="Set"><arg type="s" direction="in"/><arg type="s" direction="in"/>
   <arg type="v" direction="in"/></method>
  <signal name="PropertiesChanged"><arg type="s"/><arg type="a{{{{sv}}}}"/><arg type="as"/></signal>
 </interface>
</node>"""


class Controls(Protocol):
    """What the media keys can do: tamp's own player, or a stand-in in tests."""

    async def toggle(self) -> None: ...
    async def next(self) -> None: ...
    async def prev(self) -> None: ...
    async def stop(self) -> None: ...
    async def seek(self, position_ms: int) -> None: ...
    async def volume_by(self, delta: int) -> None: ...


def available() -> bool:
    return sys.platform.startswith("linux") and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))


def track_path(track: Track) -> str:
    return "/org/tamp/track/" + track.id.encode().hex()


def metadata(track: Track | None, duration_ms: int, art_url: str) -> dict[str, Variant]:
    if track is None:
        return {"mpris:trackid": Variant("o", NO_TRACK)}
    data = {
        "mpris:trackid": Variant("o", track_path(track)),
        "mpris:length": Variant("x", (duration_ms or track.duration_ms) * 1000),
        "xesam:title": Variant("s", track.title),
        "xesam:artist": Variant("as", [track.artist]),
        "xesam:album": Variant("s", track.album),
    }
    if track.index is not None:
        data["xesam:trackNumber"] = Variant("i", track.index)
    if art_url:
        data["mpris:artUrl"] = Variant("s", art_url)
    return data


class Mpris:
    def __init__(self, controls: Controls, art_dir: Path) -> None:
        self.controls = controls
        self.art_dir = art_dir
        self.state, self.queue = Playback(), Queue()
        self._bus: Connection | None = None
        self._sent: dict[str, Variant] = {}
        self._seen = (None, 0, True, time.monotonic())  # track id, position, paused, when
        self._art: Path | None = None
        self._art_for = ""

    async def start(self) -> str:
        """Join the session bus; returns the name we got there (a second tamp gets its own)."""
        bus = Connection(self._handle)
        try:
            await bus.open(os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""))
            name = NAME
            self._sent = self._player()
            if not await bus.request_name(name):
                name = f"{NAME}.instance{os.getpid()}"
                await bus.request_name(name)
        except BaseException:
            await bus.close()
            raise
        self._bus = bus
        self.update(self.state, self.queue)
        return name

    async def close(self) -> None:
        if self._bus is not None:
            await self._bus.close()
            self._bus = None
        self._drop_art()

    # ── what tamp tells the desktop ──
    def update(self, state: Playback, queue: Queue) -> None:
        self.state, self.queue = state, queue
        if self._bus is None:
            return
        now = self._player()
        changed = {k: v for k, v in now.items() if k != "Position" and v != self._sent.get(k)}
        if changed:
            self._sent = now
            self._bus.signal(OBJECT, PROPERTIES, "PropertiesChanged", "sa{sv}as", PLAYER, changed, [])
        track_id, position, paused, at = self._seen
        expected = position if paused else position + (time.monotonic() - at) * 1000
        current = state.track.id if state.track else None
        self._seen = (current, state.position_ms, state.paused, time.monotonic())
        if current is not None and current == track_id and abs(state.position_ms - expected) > JUMP_MS:
            self._bus.signal(OBJECT, PLAYER, "Seeked", "x", state.position_ms * 1000)

    def set_art(self, track: Track, image: bytes | None) -> None:
        """The playing track's cover, as a file the desktop can open."""
        self._drop_art()
        if image is not None:
            kind = "png" if image.startswith(b"\x89PNG") else "jpg"
            name = hashlib.sha1(f"{os.getpid()}{track.thumb}".encode()).hexdigest()
            path = self.art_dir / f"mpris-{name}.{kind}"
            with contextlib.suppress(OSError):
                self.art_dir.mkdir(parents=True, exist_ok=True)
                path.write_bytes(image)
                self._art, self._art_for = path, track.id
        self.update(self.state, self.queue)

    def _drop_art(self) -> None:
        if self._art is not None:
            self._art.unlink(missing_ok=True)
        self._art, self._art_for = None, ""

    def _player(self) -> dict[str, Variant]:
        s, q = self.state, self.queue
        track = s.track or q.track
        status = "Stopped" if s.track is None else ("Paused" if s.paused else "Playing")
        art = self._art.as_uri() if self._art and track and track.id == self._art_for else ""
        more = q.current + 1 < len(q.tracks) or (q.repeat == "all" and bool(q.tracks))
        return {
            "PlaybackStatus": Variant("s", status),
            "Metadata": Variant("a{sv}", metadata(track, s.duration_ms, art)),
            "Position": Variant("x", s.position_ms * 1000),
            "Volume": Variant("d", s.volume / 100),
            "Rate": Variant("d", 1.0),
            "MinimumRate": Variant("d", 1.0),
            "MaximumRate": Variant("d", 1.0),
            "CanGoNext": Variant("b", more),
            "CanGoPrevious": Variant("b", track is not None),
            "CanPlay": Variant("b", track is not None),
            "CanPause": Variant("b", track is not None),
            "CanSeek": Variant("b", s.track is not None),
            "CanControl": Variant("b", True),
        }

    @staticmethod
    def _root() -> dict[str, Variant]:
        return {
            "Identity": Variant("s", "tamp"),
            "CanQuit": Variant("b", False),
            "CanRaise": Variant("b", False),
            "HasTrackList": Variant("b", False),
            "SupportedUriSchemes": Variant("as", []),
            "SupportedMimeTypes": Variant("as", []),
        }

    # ── what the desktop asks of tamp ──
    async def _handle(self, call: Message) -> tuple[str, list[Any]]:
        interface, member = call.fields.get(INTERFACE), call.fields.get(MEMBER)
        if member == "Ping" and interface == "org.freedesktop.DBus.Peer":
            return "", []
        if member == "Introspect":
            return "s", [self._introspect(call.fields.get(PATH, ""))]
        if call.fields.get(PATH) != OBJECT:
            raise DBusError("org.freedesktop.DBus.Error.UnknownObject", "no such object")
        if interface == PROPERTIES:
            return await self._properties(str(member), call.body)
        if interface in (PLAYER, None) and await self._command(str(member), call.body):
            return "", []
        if interface == ROOT and member in ("Raise", "Quit"):
            return "", []  # allowed to do nothing: CanRaise and CanQuit are false
        raise DBusError("org.freedesktop.DBus.Error.UnknownMethod", f"no method {member}")

    async def _properties(self, member: str, args: list[Any]) -> tuple[str, list[Any]]:
        groups = {ROOT: self._root, PLAYER: self._player}
        if member == "GetAll" and args[0] in OPTIONAL:
            return "a{sv}", [{}]  # playerctld asks every player, and complains about an error
        if args[0] not in groups:
            raise DBusError("org.freedesktop.DBus.Error.UnknownInterface", f"no interface {args[0]}")
        values = groups[args[0]]()
        if member == "GetAll":
            return "a{sv}", [values]
        name = args[1]
        if name not in values:
            raise DBusError("org.freedesktop.DBus.Error.UnknownProperty", f"no property {name}")
        if member == "Get":
            return "v", [values[name]]
        if member != "Set" or name not in WRITABLE:
            raise DBusError("org.freedesktop.DBus.Error.PropertyReadOnly", f"{name} is read-only")
        if name == "Volume":
            wanted = round(max(0.0, min(1.0, float(args[2].value))) * 100)
            await self.controls.volume_by(wanted - self.state.volume)
        return "", []  # Rate can only be 1, so setting it changes nothing

    async def _command(self, member: str, args: list[Any]) -> bool:
        c, s = self.controls, self.state
        playing = s.track is not None and not s.paused
        if member == "PlayPause":
            await c.toggle()
        elif member in ("Play", "Pause"):
            if playing == (member == "Pause"):
                await c.toggle()
        elif member == "Next":
            await c.next()
        elif member == "Previous":
            await c.prev()
        elif member == "Stop":
            await c.stop()
        elif member == "Seek":
            await self._seek_by(args[0] // 1000)
        elif member == "SetPosition":
            length = s.track and (s.duration_ms or s.track.duration_ms)
            # a stale track id or a position outside the track is ignored, as the spec asks
            if s.track and args[0] == track_path(s.track) and 0 <= args[1] // 1000 <= length:
                await c.seek(args[1] // 1000)
        else:
            return False
        return True

    async def _seek_by(self, offset_ms: int) -> None:
        s = self.state
        if s.track is None:
            return
        target = s.position_ms + offset_ms
        if target > (s.duration_ms or s.track.duration_ms):
            await self.controls.next()  # past the end means the next track
        else:
            await self.controls.seek(max(0, target))

    def _introspect(self, path: str) -> str:
        if path != OBJECT:
            inside = OBJECT if path == "/" else OBJECT.removeprefix(path.rstrip("/"))
            child = inside.strip("/").split("/")[0] if OBJECT.startswith(path) else ""
            return f'<node><node name="{child}"/></node>' if child else "<node/>"

        def listed(values: dict[str, Variant]) -> str:
            return "".join(
                f'<property name="{k}" type="{v.signature}" '
                f'access="{"readwrite" if k in WRITABLE else "read"}"/>'
                for k, v in values.items()
            )

        return _XML.format(root=listed(self._root()), player=listed(self._player()))
