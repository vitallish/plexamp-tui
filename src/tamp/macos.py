"""Media keys and Control Center's now playing on macOS.

The keys and the display belong to a helper process (macos_helper.py) that owns a Cocoa run loop.
It drives tamp's own queue, like mpris.py does on Linux (so Previous and Next work, on a remote
player too), and it is told only what is on screen: no server address and no token; the cover is a
local file. If the helper can't start, tamp does without it."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from tamp.models import Playback, Track
from tamp.mpris import JUMP_MS, Controls
from tamp.queue import Queue

START_TIMEOUT = 10  # seconds for the helper to say it is ready


def available() -> bool:
    return sys.platform == "darwin"


class MacMedia:
    """The same surface as mpris.Mpris, so the app starts either one."""

    def __init__(self, controls: Controls, art_dir: Path, command: list[str] | None = None) -> None:
        self.controls = controls
        self.art_dir = art_dir
        self.command = command or [sys.executable, "-m", "tamp.macos_helper"]
        self.state, self.queue = Playback(), Queue()
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._sent: dict[str, Any] = {}
        self._seen = (None, 0, True, time.monotonic())  # track id, position, paused, when
        self._art: Path | None = None
        self._art_for = ""

    async def start(self) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            first = await asyncio.wait_for(proc.stdout.readline(), START_TIMEOUT)
            if not first or not json.loads(first).get("ready"):
                raise RuntimeError("the media key helper did not start")
        except BaseException:
            self._stop(proc)
            raise
        self._proc = proc
        self._reader = asyncio.create_task(self._listen(proc))
        self.update(self.state, self.queue)
        return "macOS"

    async def close(self) -> None:
        proc, self._proc = self._proc, None
        if self._reader is not None:
            self._reader.cancel()
            self._reader = None
        if proc is not None:
            self._stop(proc)
        self._drop_art()

    @staticmethod
    def _stop(proc: asyncio.subprocess.Process) -> None:
        with contextlib.suppress(Exception):
            if proc.stdin:
                proc.stdin.close()  # the helper stops when its input ends
            if proc.returncode is None:
                proc.kill()

    # ── what tamp tells macOS ──
    def update(self, state: Playback, queue: Queue) -> None:
        self.state, self.queue = state, queue
        if self._proc is None:
            return
        now = self._now()
        track_id, position, paused, at = self._seen
        expected = position if paused else position + (time.monotonic() - at) * 1000
        current = state.track.id if state.track else None
        self._seen = (current, state.position_ms, state.paused, time.monotonic())
        jumped = current is not None and current == track_id and abs(state.position_ms - expected) > JUMP_MS
        # position moves on its own once playing, so only a change in the rest, or a seek, is news
        if jumped or {k: v for k, v in now.items() if k != "position"} != {
            k: v for k, v in self._sent.items() if k != "position"
        }:
            self._sent = now
            self._write(now)

    def set_art(self, track: Track, image: bytes | None) -> None:
        """The playing track's cover, as a file macOS can open."""
        self._drop_art()
        if image is not None:
            kind = "png" if image.startswith(b"\x89PNG") else "jpg"
            name = hashlib.sha1(f"{os.getpid()}{track.thumb}".encode()).hexdigest()
            path = self.art_dir / f"macos-{name}.{kind}"
            with contextlib.suppress(OSError):
                self.art_dir.mkdir(parents=True, exist_ok=True)
                path.write_bytes(image)
                self._art, self._art_for = path, track.id
        self.update(self.state, self.queue)

    def _drop_art(self) -> None:
        if self._art is not None:
            self._art.unlink(missing_ok=True)
        self._art, self._art_for = None, ""

    def _now(self) -> dict[str, Any]:
        s, q = self.state, self.queue
        track = s.track or q.track
        if s.track is None or track is None:
            return {}  # nothing playing: the helper clears the display
        more = q.current + 1 < len(q.tracks) or (q.repeat == "all" and bool(q.tracks))
        art = str(self._art) if self._art and track.id == self._art_for else ""
        return {
            "title": track.title,
            "artist": track.artist,
            "album": track.album,
            "duration": s.duration_ms or track.duration_ms,
            "position": s.position_ms,
            "playing": not s.paused,
            "art": art,
            "can_next": more,
        }

    def _write(self, now: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            self._proc.stdin.write((json.dumps(now) + "\n").encode())

    # ── what the keys and Control Center ask of tamp ──
    async def _listen(self, proc: asyncio.subprocess.Process) -> None:
        while line := await proc.stdout.readline():
            with contextlib.suppress(Exception):  # one bad request must not end the others
                await self._do(json.loads(line))

    async def _do(self, request: dict[str, Any]) -> None:
        c, s = self.controls, self.state
        playing = s.track is not None and not s.paused
        match request.get("do"):
            case "toggle":
                await c.toggle()
            case "play" | "pause" as what:
                if playing == (what == "pause"):
                    await c.toggle()
            case "next":
                await c.next()
            case "prev":
                await c.prev()
            case "stop":
                await c.stop()
            case "seek":
                length = s.track and (s.duration_ms or s.track.duration_ms)
                if s.track and 0 <= request["ms"] <= length:
                    await c.seek(request["ms"])
