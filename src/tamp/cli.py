"""`tamp` command line: the player, plus small commands for tmux and scripts."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import TYPE_CHECKING

from tamp import __version__, config

if TYPE_CHECKING:
    from tamp.install import Install
    from tamp.update import Release


class _Version(argparse.Action):
    """--version, worked out only when asked for: a git install also names its revision."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, **kwargs) -> None:
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        from tamp import install

        print(install.version_line())
        parser.exit()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tamp",
        description="A Plex music player for the terminal: play here, or control and follow Plexamp elsewhere.",
    )
    parser.add_argument("--version", action=_Version, help="show the version and exit")
    parser.add_argument("--demo", action="store_true", help="an offline demo library (no Plex needed)")
    parser.add_argument(
        "--private",
        action="store_true",
        help="report nothing to Plex: no history, no play counts, no remote control of this tamp",
    )
    parser.add_argument(
        "--hide-names", action="store_true", help="keep account, server and device names off screen"
    )
    parser.add_argument(
        "--art",
        choices=("auto", "kitty", "blocks"),
        help="album art: real images or pixel art (default: album_art in config.json, or auto)",
    )
    sub = parser.add_subparsers(dest="command")
    status = sub.add_parser("status", help="what's playing, one line (for tmux)")
    status.add_argument("--json", action="store_true", help="everything as JSON")
    status.add_argument("--width", type=int, default=50)
    status.add_argument("--tmux", action="store_true", help="pad for a tmux status bar (nothing when idle)")
    for name, text in (
        ("toggle", "play / pause"),
        ("next", "next track"),
        ("prev", "previous track"),
        ("stop", "stop"),
    ):
        sub.add_parser(name, help=f"{text} in the running tamp")
    _control_parsers(sub)
    sub.add_parser("logout", help="forget your Plex sign-in")
    update = sub.add_parser("update", help="check for a newer release now, and install it")
    which = update.add_mutually_exclusive_group()
    which.add_argument(
        "--check",
        action="store_true",
        help="only say: exit 0 when up to date, 10 when a newer release is out",
    )
    which.add_argument("--to", metavar="vX.Y.Z", help="install this release, newer or older (to roll back)")
    args = parser.parse_args(argv)

    if args.command == "status":
        from tamp import status

        text = status.as_json() if args.json else status.line(args.width)
        if args.tmux and text:  # tmux reads #[…] and #(…) in status-right: a title mustn't
            text = text.replace("#", "##") + "  "
        print(text)
        return 0
    if args.command in ("toggle", "next", "prev", "stop"):
        from tamp.mpv import send

        try:
            from tamp.mpv import short_socket

            socket = config.MPV_SOCKET.with_name("mpv-demo.sock") if args.demo else config.MPV_SOCKET
            asyncio.run(send(short_socket(socket), "script-message", "tamp", args.command))
        except OSError:
            print("tamp isn't running", file=sys.stderr)
            return 1
        return 0
    if args.command in CONTROL:
        return _control(args)
    if args.command == "update":
        return _update(check_only=args.check, to=args.to)
    if args.command == "logout":
        config.save(config.signed_out(config.load()))
        print("signed out")
        return 0

    from tamp import kitty
    from tamp.app import TampApp

    images, _why = kitty.detect(args.art or config.load().album_art)
    app = TampApp(demo=args.demo, private=args.private, hide_names=args.hide_names, images=images)
    app.run()
    return app.return_code or 0


CONTROL = (
    "now",
    "queue",
    "messages",
    "search",
    "list",
    "play",
    "radio",
    "adventure",
    "seek",
    "volume",
    "press",
)


def _control_parsers(sub) -> None:
    """Commands a running tamp answers (control.py)."""

    def add(name: str, text: str) -> argparse.ArgumentParser:
        parser = sub.add_parser(name, help=f"{text} (in the running tamp)")
        parser.add_argument("--json", action="store_true", help="the answer as JSON")
        return parser

    add("now", "everything about what's playing")
    add("queue", "the queue")
    add("messages", "the last messages tamp showed on screen")
    add("search", "search the library").add_argument("query")
    add("list", "your mixes, stations or playlists").add_argument(
        "kind", choices=("mix", "station", "playlist")
    )
    play = add("play", "play the best match for a title")
    play.add_argument(
        "-t",
        "--type",
        default="auto",
        choices=("auto", "track", "album", "artist", "playlist", "mix", "station"),
        help="what to look for",
    )
    play.add_argument("query")
    add("radio", "similar tracks, from a title or what's playing").add_argument(
        "query", nargs="?", default=""
    )
    adventure = add("adventure", "a Sonic Adventure from one track to another")
    adventure.add_argument("start")
    adventure.add_argument("end")
    seek = add("seek", "seek: 90, 1:30, +10 or -10 (seconds)")
    seek.add_argument("to")
    volume = add("volume", "show or set the volume: 40, +5 or -5")
    volume.add_argument("to", nargs="?", default="")
    press = add("press", "press keys, such as: press F A escape")
    press.add_argument("keys", nargs="+")


def _control(args: argparse.Namespace) -> int:
    from tamp import control

    given = {
        "search": lambda: [args.query],
        "list": lambda: [args.kind],
        "play": lambda: [args.type, args.query],
        "radio": lambda: [args.query],
        "adventure": lambda: [args.start, args.end],
        "seek": lambda: [args.to],
        "volume": lambda: [args.to],
        "press": lambda: args.keys,
    }
    values = given[args.command]() if args.command in given else []
    try:
        reply = asyncio.run(control.request(args.command, values, args.demo))
    except TimeoutError:
        print("tamp didn't answer in time", file=sys.stderr)
        return 1
    except OSError:
        print("tamp isn't running", file=sys.stderr)
        return 1
    if not reply.get("ok"):
        print(reply.get("error", "failed"), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(reply["data"], ensure_ascii=False))
    else:
        for line in control.lines(args.command, reply["data"]):
            print(line)
    return 0


UPDATE_AVAILABLE = 10  # `tamp update --check`: a newer release is out


def _update(check_only: bool, to: str | None) -> int:
    from tamp import install, update
    from tamp.errors import describe

    here = install.detect()
    if here.kind == install.DEV:
        print(f"tamp {__version__} is a dev install (editable, or run from a checkout): update it with git")
        return 0
    if to is not None:
        release = update.Release.named(to)
        if release is None:
            print(f"tamp update --to: {to!r} isn't a release; give one like v0.2.0", file=sys.stderr)
            return 2
        return _install(here, release, done="Installed")
    try:
        release = update.check(force=True)
    except Exception as e:  # offline, rate-limited, GitHub down
        print(f"couldn't check for a newer tamp: {describe(e)}", file=sys.stderr)
        return 1
    if release is None or not update.is_newer(release.version):
        latest = f"the latest release is {release.version}" if release else "there's no release yet"
        print(f"tamp {__version__} is up to date ({latest})")
        return 0
    print(f"plexamp-tui {release.version} is out (you have {__version__}).")
    if here.kind != install.UV:
        print(f"tamp was installed with {here.kind}; to update, run:\n  {_command(here, release)}")
        return UPDATE_AVAILABLE
    if check_only:
        print("`tamp update` installs it.")
        return UPDATE_AVAILABLE
    return _install(here, release, done="Updated to")


def _install(here: Install, release: Release, done: str) -> int:
    from tamp import install

    if here.kind != install.UV:
        print(
            f"tamp was installed with {here.kind}; to install {release.tag}, run:\n  {_command(here, release)}"
        )
        return 1
    try:
        code = install.run(here, release)
    except install.UpdateFailed as e:
        print(f"couldn't install {release.tag}: {e}", file=sys.stderr)
        return 1
    if code != 0:
        print(f"couldn't install {release.tag} (uv said why, above)", file=sys.stderr)
        return 1
    print(f"{done} {release.version}: restart tamp if it's running.")
    return 0


def _command(here: Install, release: Release) -> str:
    import shlex

    from tamp import install

    return shlex.join(install.command(here, release))
