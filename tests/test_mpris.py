"""MPRIS, over a private bus of its own (never the desktop's), plus the D-Bus encoding."""

import asyncio
import shutil
import subprocess
from dataclasses import replace

import pytest

from tamp import dbus, mpris
from tamp.dbus import DESTINATION, INTERFACE, MEMBER, PATH, Connection, DBusError, Message, Variant
from tamp.models import Playback, Track
from tamp.queue import Queue

A = Track("1", "Song A", "Artist", "Album", 200_000, index=1, thumb="/thumb")
B = Track("2", "Song B", "Artist", "Album", 100_000)
QUEUE = Queue().play([A, B], 0, "Album")
PLAYING = Playback(track=A, position_ms=10_000, duration_ms=200_000, paused=False, volume=80, index=0)


async def test_messages_survive_a_round_trip() -> None:
    body = ["é", {"k": Variant("as", ["a", "b"]), "x": Variant("x", -5)}, [1.5], True, ("o", 7)]
    fields = {PATH: "/a", MEMBER: "M"}
    sent = Message(dbus.CALL, fields, body, "sa{sv}adb(su)", serial=3)
    stream = asyncio.StreamReader()
    stream.feed_data(dbus.encode(sent))
    got = await dbus.read_message(stream)
    assert got.body == body and got.serial == 3
    assert got.fields == {**fields, dbus.SIGNATURE: sent.signature}


def test_signatures_split_and_addresses_parse() -> None:
    assert dbus.split_signature("sa{sv}aas(ii)u") == ["s", "a{sv}", "aas", "(ii)", "u"]
    address = "tcp:host=x;unix:path=/run/user/1%20/bus,guid=1;unix:abstract=/tmp/b"
    assert dbus.unix_paths(address) == ["/run/user/1 /bus", "\0/tmp/b"]


class Controls:
    def __init__(self) -> None:
        self.did: list = []

    async def toggle(self) -> None:
        self.did.append("toggle")

    async def next(self) -> None:
        self.did.append("next")

    async def prev(self) -> None:
        self.did.append("prev")

    async def stop(self) -> None:
        self.did.append("stop")

    async def seek(self, position_ms: int) -> None:
        self.did.append(("seek", position_ms))

    async def volume_by(self, delta: int) -> None:
        self.did.append(("volume", delta))


class Client(Connection):
    """Calls methods on tamp and collects its signals."""

    def __init__(self) -> None:
        super().__init__(self._refuse)
        self.signals: list[tuple[str, list]] = []

    async def _refuse(self, _call):
        raise DBusError("x", "none")

    async def call(self, name, interface, member, signature="", *args):
        fields = {PATH: mpris.OBJECT, DESTINATION: name, INTERFACE: interface, MEMBER: member}
        future = asyncio.get_running_loop().create_future()
        self._pending[self._serial + 1] = future
        self._send(Message(dbus.CALL, fields, list(args), signature))
        return await asyncio.wait_for(future, 5)

    async def get(self, name, prop):
        return (await self.call(name, mpris.PROPERTIES, "Get", "ss", mpris.PLAYER, prop))[0].value


@pytest.fixture
def bus(monkeypatch):
    if shutil.which("dbus-daemon") is None:
        pytest.skip("no dbus-daemon")
    daemon = subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--print-address"], stdout=subprocess.PIPE, text=True
    )
    address = daemon.stdout.readline().strip()
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", address)
    yield address
    daemon.terminate()
    daemon.wait()
    daemon.stdout.close()


@pytest.fixture
async def desk(bus, tmp_path):
    controls = Controls()
    service = mpris.Mpris(controls, tmp_path)
    name = await service.start()
    service.update(PLAYING, QUEUE)
    client = Client()
    await client.open(bus)
    yield service, name, client, controls
    await client.close()
    await service.close()


async def test_what_the_desktop_sees(desk) -> None:
    service, name, client, _ = desk
    assert name == mpris.NAME
    assert await client.get(name, "PlaybackStatus") == "Playing"
    data = await client.get(name, "Metadata")
    assert data["xesam:title"].value == "Song A" and data["mpris:length"].value == 200_000_000
    assert (await client.get(name, "CanGoNext"), await client.get(name, "Volume")) == (True, 0.8)
    service.update(replace(PLAYING, track=None), Queue())
    assert await client.get(name, "PlaybackStatus") == "Stopped"
    assert (await client.get(name, "Metadata"))["mpris:trackid"].value == mpris.NO_TRACK


async def test_media_keys_drive_tamps_own_transport(desk) -> None:
    _, name, client, controls = desk
    for member in ("PlayPause", "Next", "Previous", "Stop", "Play", "Pause"):
        await client.call(name, mpris.PLAYER, member)
    assert controls.did == ["toggle", "next", "prev", "stop", "toggle"]  # Play while playing: nothing


async def test_optional_interfaces_are_empty_not_errors(desk) -> None:
    _, name, client, _ = desk  # playerctld asks for TrackList when tamp appears
    for interface in mpris.OPTIONAL:
        assert await client.call(name, mpris.PROPERTIES, "GetAll", "s", interface) == [{}]


async def test_seeking(desk) -> None:
    _, name, client, controls = desk
    await client.call(name, mpris.PLAYER, "Seek", "x", 5_000_000)
    await client.call(name, mpris.PLAYER, "Seek", "x", -60_000_000)  # before the start: the start
    await client.call(name, mpris.PLAYER, "Seek", "x", 500_000_000)  # past the end: the next track
    path = mpris.track_path(A)
    await client.call(name, mpris.PLAYER, "SetPosition", "ox", path, 42_000_000)
    await client.call(name, mpris.PLAYER, "SetPosition", "ox", mpris.track_path(B), 1_000_000)  # stale
    await client.call(name, mpris.PLAYER, "SetPosition", "ox", path, 900_000_000)  # outside
    assert controls.did == [("seek", 15_000), ("seek", 0), "next", ("seek", 42_000)]


async def test_volume_is_writable_and_the_rest_is_not(desk) -> None:
    _, name, client, controls = desk
    await client.call(name, mpris.PROPERTIES, "Set", "ssv", mpris.PLAYER, "Volume", Variant("d", 0.5))
    assert controls.did == [("volume", -30)]
    with pytest.raises(DBusError, match="read-only"):
        await client.call(name, mpris.PROPERTIES, "Set", "ssv", mpris.PLAYER, "CanSeek", Variant("b", True))
    with pytest.raises(DBusError, match="no method"):
        await client.call(name, mpris.PLAYER, "Explode")


async def test_changes_and_seeks_are_announced_but_ticks_are_not(desk, monkeypatch) -> None:
    service, _, _, _ = desk
    said = []
    monkeypatch.setattr(service._bus, "signal", lambda _p, _i, member, _s, *args: said.append((member, args)))
    service.update(replace(PLAYING, position_ms=10_050), QUEUE)  # a tick
    assert said == []
    service.update(replace(PLAYING, position_ms=90_000), QUEUE)
    assert said == [("Seeked", (90_000_000,))]
    service.update(replace(PLAYING, position_ms=90_000, paused=True), QUEUE)
    member, (_, changed, _) = said[-1]
    assert member == "PropertiesChanged" and list(changed) == ["PlaybackStatus"]


async def test_the_cover_is_a_local_file_and_goes_away(desk, tmp_path) -> None:
    service, name, client, _ = desk
    service.set_art(A, b"\x89PNG data")
    url = (await client.get(name, "Metadata"))["mpris:artUrl"].value
    assert url.startswith("file://") and len(list(tmp_path.iterdir())) == 1
    await service.close()
    assert list(tmp_path.iterdir()) == []


async def test_a_second_tamp_gets_its_own_name(desk, tmp_path) -> None:
    second = mpris.Mpris(Controls(), tmp_path)
    assert (await second.start()).startswith(mpris.NAME + ".instance")
    await second.close()


async def test_no_bus_is_an_error_the_app_can_skip(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    with pytest.raises(OSError):
        await mpris.Mpris(Controls(), tmp_path).start()
