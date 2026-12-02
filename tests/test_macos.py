"""The macOS media keys, against a fake helper process (so they also run on Linux)."""

import asyncio
import json
import sys
from dataclasses import replace

import pytest

from tamp import macos
from tamp.models import Playback, Track
from tamp.queue import Queue

A = Track("1", "Song A", "Artist", "Album", 200_000, index=1, thumb="/thumb")
B = Track("2", "Song B", "Artist", "Album", 100_000)
QUEUE = Queue().play([A, B], 0, "Album")
PLAYING = Playback(track=A, position_ms=10_000, duration_ms=200_000, paused=False, volume=80, index=0)

# Says it is ready, sends the requests it was given, then writes down every line tamp sends it.
FAKE = """
import json, sys
log, requests = sys.argv[1], json.loads(sys.argv[2])
print(json.dumps({"ready": True}), flush=True)
for r in requests:
    print(json.dumps(r), flush=True)
for line in sys.stdin:
    open(log, "a").write(line)
"""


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


def media(tmp_path, requests=(), controls=None):
    command = [sys.executable, "-c", FAKE, str(tmp_path / "log"), json.dumps(list(requests))]
    return macos.MacMedia(controls or Controls(), tmp_path, command)


def sent(tmp_path) -> list[dict]:
    log = tmp_path / "log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


async def until(check, seconds=5):
    for _ in range(seconds * 50):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("never happened")


async def test_the_keys_drive_tamps_own_player(tmp_path) -> None:
    controls = Controls()
    requests = [{"do": "next"}, {"do": "prev"}, {"do": "toggle"}, {"do": "seek", "ms": 30_000}]
    service = media(tmp_path, requests, controls)
    service.state, service.queue = PLAYING, QUEUE
    await service.start()
    await until(lambda: len(controls.did) == 4)
    assert controls.did == ["next", "prev", "toggle", ("seek", 30_000)]
    await service.close()


async def test_play_and_pause_only_change_what_needs_changing(tmp_path) -> None:
    controls = Controls()
    service = media(tmp_path, [{"do": "play"}, {"do": "pause"}, {"do": "next"}], controls)
    service.state, service.queue = PLAYING, QUEUE  # already playing: play does nothing, pause toggles
    await service.start()
    await until(lambda: len(controls.did) == 2)
    assert controls.did == ["toggle", "next"]
    await service.close()


async def test_a_bad_request_or_seek_outside_the_track_is_ignored(tmp_path) -> None:
    controls = Controls()
    service = media(
        tmp_path, [{"do": "seek", "ms": 999_999}, {"do": "seek"}, {"do": "dance"}, {"do": "next"}], controls
    )
    service.state, service.queue = PLAYING, QUEUE
    await service.start()
    await until(lambda: controls.did == ["next"])
    await service.close()


async def test_what_macos_is_told(tmp_path) -> None:
    service = media(tmp_path)
    await service.start()
    service.update(PLAYING, QUEUE)
    service.update(replace(PLAYING, position_ms=11_000), QUEUE)  # just time passing: nothing to say
    service.update(replace(PLAYING, position_ms=11_000, paused=True), QUEUE)
    service.update(replace(PLAYING, track=None), Queue())
    await until(lambda: len(sent(tmp_path)) == 3)
    playing, paused, stopped = sent(tmp_path)
    assert stopped == {}  # clears the display
    assert playing == {
        "title": "Song A", "artist": "Artist", "album": "Album", "duration": 200_000,
        "position": 10_000, "playing": True, "art": "", "can_next": True,
    }  # fmt: skip
    assert paused["playing"] is False and paused["position"] == 11_000
    await service.close()


async def test_a_seek_is_told_but_playing_on_is_not(tmp_path) -> None:
    service = media(tmp_path)
    await service.start()
    service.update(PLAYING, QUEUE)
    service.update(replace(PLAYING, position_ms=60_000), QUEUE)
    await until(lambda: len(sent(tmp_path)) == 2)
    assert [m["position"] for m in sent(tmp_path)] == [10_000, 60_000]
    await service.close()


async def test_the_cover_is_a_local_file_that_goes_away(tmp_path) -> None:
    service = media(tmp_path)
    await service.start()
    service.update(PLAYING, QUEUE)
    service.set_art(A, b"\x89PNG....")
    await until(lambda: len(sent(tmp_path)) == 2)
    path = sent(tmp_path)[-1]["art"]
    assert path.startswith(str(tmp_path)) and path.endswith(".png")
    assert "thumb" not in json.dumps(sent(tmp_path))  # nothing that points at the server
    service.set_art(B, None)
    assert not list(tmp_path.glob("macos-*"))
    await service.close()


async def test_no_helper_means_no_media_keys(tmp_path) -> None:
    service = macos.MacMedia(Controls(), tmp_path, [sys.executable, "-c", "raise SystemExit(1)"])
    with pytest.raises(RuntimeError):
        await service.start()
    service.update(PLAYING, QUEUE)  # and nothing breaks afterwards
    await service.close()
