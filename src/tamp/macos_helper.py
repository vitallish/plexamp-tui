"""The macOS end of the media keys: runs as its own process (``python -m tamp.macos_helper``).

Apple's now-playing APIs want a thread that runs a Cocoa run loop, and a crash here must never stop
the music, so tamp (macos.py) starts this process and talks to it in JSON lines: tamp writes what is
playing to our stdin, and we write what the keys and Control Center ask for to our stdout."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from typing import Any


def emit(**message: Any) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read_lines(lines: queue.Queue) -> None:
    for line in sys.stdin:
        try:
            lines.put(json.loads(line))
        except ValueError:
            continue
    lines.put(None)  # tamp is gone (or closed us): stop


def main() -> None:
    import MediaPlayer as mp
    from AppKit import NSImage
    from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop

    center = mp.MPRemoteCommandCenter.sharedCommandCenter()
    info = mp.MPNowPlayingInfoCenter.defaultCenter()
    ok = mp.MPRemoteCommandHandlerStatusSuccess

    def send(action: str, **extra: Any):
        def handler(event) -> int:
            emit(
                do=action, **(extra | ({"ms": int(event.positionTime() * 1000)} if action == "seek" else {}))
            )
            return ok

        return handler

    handlers = [  # kept alive here: pyobjc doesn't hold on to them
        (center.togglePlayPauseCommand(), send("toggle")),
        (center.playCommand(), send("play")),
        (center.pauseCommand(), send("pause")),
        (center.nextTrackCommand(), send("next")),
        (center.previousTrackCommand(), send("prev")),
        (center.stopCommand(), send("stop")),
        (center.changePlaybackPositionCommand(), send("seek")),
    ]
    for command, handler in handlers:
        command.setEnabled_(True)
        command.addTargetWithHandler_(handler)
    # we don't offer these, so macOS shouldn't show them
    for command in (center.skipForwardCommand(), center.skipBackwardCommand(), center.seekForwardCommand()):
        command.setEnabled_(False)

    lines: queue.Queue = queue.Queue()
    threading.Thread(target=read_lines, args=(lines,), daemon=True).start()
    emit(ready=True)

    cover = {"path": "", "artwork": None}

    def artwork(path: str):
        if path != cover["path"]:
            image = NSImage.alloc().initWithContentsOfFile_(path) if path else None
            cover["path"] = path
            cover["artwork"] = (
                mp.MPMediaItemArtwork.alloc().initWithBoundsSize_requestHandler_(
                    image.size(), lambda _size: image
                )
                if image is not None
                else None
            )
        return cover["artwork"]

    def show(now: dict[str, Any]) -> None:
        if not now.get("title"):
            info.setNowPlayingInfo_(None)
            info.setPlaybackState_(mp.MPNowPlayingPlaybackStateStopped)
            return
        playing = bool(now.get("playing"))
        values = {
            mp.MPMediaItemPropertyTitle: now["title"],
            mp.MPMediaItemPropertyArtist: now.get("artist", ""),
            mp.MPMediaItemPropertyAlbumTitle: now.get("album", ""),
            mp.MPMediaItemPropertyPlaybackDuration: now.get("duration", 0) / 1000,
            mp.MPNowPlayingInfoPropertyElapsedPlaybackTime: now.get("position", 0) / 1000,
            mp.MPNowPlayingInfoPropertyPlaybackRate: 1.0 if playing else 0.0,
        }
        art = artwork(now.get("art", ""))
        if art is not None:
            values[mp.MPMediaItemPropertyArtwork] = art
        info.setNowPlayingInfo_(values)
        info.setPlaybackState_(
            mp.MPNowPlayingPlaybackStatePlaying if playing else mp.MPNowPlayingPlaybackStatePaused
        )
        center.nextTrackCommand().setEnabled_(bool(now.get("can_next")))
        center.previousTrackCommand().setEnabled_(True)
        center.changePlaybackPositionCommand().setEnabled_(True)

    while True:
        loop = NSRunLoop.currentRunLoop()
        loop.runMode_beforeDate_(NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.1))
        while True:
            try:
                message = lines.get_nowait()
            except queue.Empty:
                break
            if message is None:
                return
            show(message)
        time.sleep(0)


if __name__ == "__main__":
    main()
