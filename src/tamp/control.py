"""The control socket: shell commands that drive a running tamp and get an answer back.

One JSON object per line each way, over a unix socket in tamp's own 0700 directory. Only your
user can reach it, and it's there only while tamp runs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from textual import events
from textual.keys import _character_to_key

from tamp import config
from tamp.errors import describe, redact
from tamp.models import Album, Artist, Playlist, Track
from tamp.mpv import private_dir, short_socket

if TYPE_CHECKING:
    from tamp.app import TampApp

MAX_LINE = 1 << 20
TIMEOUT_S = 60  # a big library can take a while to answer
KINDS = ("auto", "track", "album", "artist", "playlist", "mix", "station")


class Refused(RuntimeError):
    """A command that can't be done; the text goes to the shell."""


def socket_path(demo: bool) -> Path:
    return short_socket(config.STATE_DIR / ("control-demo.sock" if demo else "control.sock"))


def parse_seek(text: str, position_ms: int) -> int:
    """`+10` and `-10` are seconds from here; `90` and `1:30` are places in the track."""
    found = re.fullmatch(r"([+-]?)(?:(\d+):)?(\d+)", text)
    if not found:
        raise Refused(f"seek to where? {text!r} isn't +10, -10, 90 or 1:30")
    sign, minutes, seconds = found.groups()
    ms = (int(minutes or 0) * 60 + int(seconds)) * 1000
    return max(0, position_ms + (ms if sign == "+" else -ms)) if sign else ms


def parse_volume(text: str, volume: int) -> int:
    if not re.fullmatch(r"[+-]?\d+", text):
        raise Refused(f"what volume? {text!r} isn't 40, +5 or -5")
    wanted = volume + int(text) if text[0] in "+-" else int(text)
    return min(100, max(0, wanted))


def best(items: list, query: str) -> Any:
    """The item whose title matches best: exactly, then from the start, then anywhere."""
    wanted = query.casefold()
    for test in (str.__eq__, str.startswith, str.__contains__):
        for item in items:
            if test(item.title.casefold(), wanted):
                return item
    return None


def described(item: Any) -> dict[str, Any]:
    if isinstance(item, Track):
        return {
            "kind": "track",
            "id": item.id,
            "title": item.title,
            "artist": item.artist,
            "album": item.album,
        }
    if isinstance(item, Album):
        return {"kind": "album", "id": item.id, "title": item.title, "artist": item.artist, "year": item.year}
    if isinstance(item, Artist):
        return {"kind": "artist", "id": item.id, "title": item.title}
    kind = "station" if item.radio else ("mix" if is_mix(item) else "playlist")
    return {"kind": kind, "id": item.id, "title": item.title}


def is_mix(playlist: Playlist) -> bool:
    """A hub's mix is a library filter, not a playlist of its own."""
    return playlist.id.startswith("/library/sections/") and not playlist.radio


class Control:
    def __init__(self, app: TampApp) -> None:
        self.app = app
        self.messages: deque[str] = deque(maxlen=20)  # what tamp said on screen
        self._server: asyncio.Server | None = None
        self._path = socket_path(app.demo)

    async def start(self) -> None:
        private_dir(self._path.parent)
        with contextlib.suppress(FileNotFoundError):
            self._path.unlink()  # left by a tamp that died: the mpv socket says none is running
        self._server = await asyncio.start_unix_server(self._client, str(self._path), limit=MAX_LINE)
        os.chmod(self._path, 0o600)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
            with contextlib.suppress(FileNotFoundError):
                self._path.unlink()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 5))
            reply = await self.answer(str(request["command"]), list(request.get("args", [])))
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # not a request, or the shell went away
        finally:
            writer.close()

    async def answer(self, command: str, args: list[str]) -> dict[str, Any]:
        handler = getattr(self, f"do_{command}", None)
        if handler is None:
            return {"ok": False, "error": f"this tamp has no {command!r} command"}
        try:
            return {"ok": True, "data": await handler(*args)}
        except Refused as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:  # network, a player that refuses: the same words as on screen
            return {"ok": False, "error": redact(describe(e))}

    # ── looking ──
    async def do_now(self) -> dict[str, Any]:
        p = self.app.player
        track = p.state.track or p.queue.track
        return {
            "state": "stopped" if p.state.track is None else ("paused" if p.state.paused else "playing"),
            "track": described(track) if track else None,
            "position_ms": p.state.position_ms,
            "duration_ms": p.state.duration_ms or (track.duration_ms if track else 0),
            "volume": p.state.volume,
            "repeat": p.queue.repeat,
            "source": p.queue.source,
            "index": p.queue.current,
            "queue_length": len(p.queue.tracks),
            "device": self.app.device_name,
            "screen": type(self.app.screen).__name__,
        }

    async def do_queue(self) -> list[dict[str, Any]]:
        q = self.app.player.queue
        return [{**described(t), "playing": i == q.current} for i, t in enumerate(q.tracks)]

    async def do_messages(self) -> list[str]:
        return list(self.messages)

    async def do_search(self, query: str) -> list[dict[str, Any]]:
        found = await asyncio.to_thread(self.app.library.search, query)
        return [described(i) for i in (*found.artists, *found.albums, *found.tracks, *found.playlists)]

    async def do_list(self, kind: str) -> list[dict[str, Any]]:
        return [described(i) for i in await self._collection(kind)]

    async def _collection(self, kind: str) -> list[Playlist]:
        lib = self.app.library
        if kind == "station":
            return await asyncio.to_thread(lib.stations)
        if kind == "playlist":
            return await asyncio.to_thread(lib.playlists)
        if kind != "mix":
            raise Refused(f"no list of {kind!r}")
        hubs = await asyncio.to_thread(lib.home)
        return [i for h in hubs if h.kind == "playlist" for i in h.items if is_mix(i)]

    # ── playing ──
    async def _find(self, kind: str, query: str) -> Any:
        if kind not in KINDS:
            raise Refused(f"no such kind: {kind}")
        if kind in ("mix", "station", "playlist"):
            found = best(await self._collection(kind), query)
        else:
            results = await asyncio.to_thread(self.app.library.search, query)
            groups = {"track": results.tracks, "album": results.albums, "artist": results.artists}
            items = list(groups[kind]) if kind != "auto" else [i for g in groups.values() for i in g]
            found = best(items, query) or (items[0] if items else None)
            if kind == "auto" and (found is None or found.title.casefold() != query.casefold()):
                for named in ("mix", "station", "playlist"):  # one by that name beats a near match
                    hit = best(await self._collection(named), query)
                    if hit and (found is None or hit.title.casefold() == query.casefold()):
                        found = hit
                        break
        if found is None:
            raise Refused(f"nothing found for {query!r}" + ("" if kind == "auto" else f" ({kind})"))
        return found

    async def _track(self, query: str) -> Track:
        return await self._find("track", query)

    async def _play(self, fn: Any, *args: Any, source: str) -> dict[str, Any]:
        tracks = await asyncio.to_thread(fn, *args)
        if not tracks:
            raise Refused(f"{source}: nothing to play")
        await self.app.player.play(tracks, 0, source=source)
        return {"source": source, "tracks": len(tracks), "first": described(tracks[0])}

    async def do_play(self, kind: str, query: str) -> dict[str, Any]:
        lib, item = self.app.library, await self._find(kind, query)
        if isinstance(item, Track):
            return await self._play(lambda: [item], source=item.title)
        if isinstance(item, Album):
            return await self._play(lib.tracks, item, source=item.title)
        if isinstance(item, Artist):
            return await self._play(lib.artist_tracks, item, source=item.title)
        if item.radio:
            return await self._play(lib.station_tracks, item, source=f"Radio · {item.title}")
        return await self._play(lib.playlist_tracks, item, source=item.title)

    async def do_radio(self, query: str = "") -> dict[str, Any]:
        track = await self._track(query) if query else self.app.now_track
        if track is None:
            raise Refused("nothing is playing: radio like what?")
        return await self._play(self.app.library.similar, track, source=f"Radio · like {track.title}")

    async def do_adventure(self, start: str, end: str) -> dict[str, Any]:
        a, b = await self._track(start), await self._track(end)
        source = f"Sonic Adventure · {a.title} → {b.title}"
        return await self._play(self.app.library.sonic_adventure, a, b, source=source)

    async def do_seek(self, to: str) -> dict[str, Any]:
        player = self.app.player
        if player.state.track is None:
            raise Refused("nothing is playing")
        position = parse_seek(to, player.state.position_ms)
        await player.seek(position)
        return {"position_ms": position}

    async def do_volume(self, to: str = "") -> dict[str, Any]:
        player = self.app.player
        wanted = parse_volume(to, player.state.volume) if to else player.state.volume
        if to:
            await player.volume_by(wanted - player.state.volume)
        return {"volume": wanted}

    async def do_press(self, *keys: str) -> dict[str, Any]:
        for key in keys:
            name = _character_to_key(key) if len(key) == 1 else key  # "?" is question_mark
            event = events.Key(name, key if len(key) == 1 else None)
            event.set_sender(self.app)
            self.app._driver.send_message(event)  # the way keys you type arrive
            await asyncio.sleep(0.05)
        return {"pressed": list(keys)}


async def request(command: str, args: list[str], demo: bool) -> dict[str, Any]:
    """One command to a running tamp. OSError when none is running."""
    reader, writer = await asyncio.open_unix_connection(str(socket_path(demo)), limit=MAX_LINE * 16)
    try:
        writer.write((json.dumps({"command": command, "args": args}) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), TIMEOUT_S)
    finally:
        writer.close()
    return json.loads(line) if line else {"ok": False, "error": "tamp closed the connection"}


def lines(command: str, data: Any) -> list[str]:
    """A reply as text for people (--json prints the data itself)."""
    if command == "now":
        if not data["track"]:
            return ["nothing playing"]
        clock = "{}:{:02d}".format
        at, of = (clock(*divmod(data[k] // 1000, 60)) for k in ("position_ms", "duration_ms"))
        t = data["track"]
        return [
            f"{data['state']}: {t['title']} · {t['artist']} · {t['album']}",
            f"{at} / {of} · volume {data['volume']} · repeat {data['repeat']} · on {data['device']}",
            f"{data['index'] + 1} of {data['queue_length']} · {data['source']} · screen {data['screen']}",
        ]
    if command == "messages":
        return data
    if isinstance(data, list):
        out = []
        for item in data:
            mark = "▶ " if item.get("playing") else ("  " if command == "queue" else "")
            by = f" · {item['artist']}" if item.get("artist") else ""
            kind = "" if command in ("queue", "list") else f"{item['kind']:9}"
            out.append(f"{mark}{kind}{item['title']}{by}")
        return out
    if "source" in data:
        return [f"{data['source']}: {data['tracks']} tracks, starting with {data['first']['title']}"]
    if "position_ms" in data:
        return ["{}:{:02d}".format(*divmod(data["position_ms"] // 1000, 60))]
    if "volume" in data:
        return [str(data["volume"])]
    return []
