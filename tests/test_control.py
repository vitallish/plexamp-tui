"""Shell commands against a running demo app, over the real control socket."""

import asyncio
import stat

import pytest

from tamp import cli, control
from tamp.app import TampApp
from tamp.control import Refused, best, parse_seek, parse_volume
from tamp.models import Playlist


def test_seek_and_volume_arguments() -> None:
    assert [parse_seek(t, 60_000) for t in ("+10", "-10", "-90", "90", "1:30")] == [
        70_000, 50_000, 0, 90_000, 90_000,
    ]  # fmt: skip
    assert [parse_volume(t, 50) for t in ("40", "+5", "-5", "+99")] == [40, 55, 45, 100]
    for parse in (parse_seek, parse_volume):
        with pytest.raises(Refused):
            parse("soon", 0)


def test_the_best_match_is_exact_then_a_prefix_then_anywhere() -> None:
    items = [Playlist(id=t, title=t, count=0) for t in ("My Jazz", "Jazzy", "Jazz")]
    assert best(items, "jazz").title == "Jazz"
    assert best(items[:2], "jazz").title == "Jazzy"
    assert best(items[:1], "jazz").title == "My Jazz"
    assert best(items, "polka") is None


@pytest.fixture
async def app(monkeypatch):
    app = TampApp(demo=True)

    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.pause(0.5)
        if app.control._server is None:  # no mpv here: the socket alone
            await app.control.start()
        played = []

        async def play(tracks, start=0, source=""):
            played.append((tracks, source))
            app.player.queue = app.player.queue.play(tracks, start, source)

        monkeypatch.setattr(app.player, "play", play)
        app.played = played
        yield app


async def ask(command, *args):
    return await control.request(command, list(args), demo=True)


async def test_playing_by_title(app) -> None:
    album = app.library._albums[0]
    reply = await ask("play", "album", album.title)
    assert reply["ok"] and reply["data"]["source"] == album.title
    assert (await ask("queue"))["data"][0]["playing"] is True
    station = (await ask("list", "station"))["data"][0]["title"]
    assert (await ask("play", "auto", station))["data"]["source"] == f"Radio · {station}"


async def test_an_adventure_and_radio(app) -> None:
    a, b = app.library._all_tracks()[:2]
    reply = await ask("adventure", a.title, b.title)
    assert reply["data"]["source"] == f"Sonic Adventure · {a.title} → {b.title}"
    assert [t.id for t in app.played[-1][0]][:: len(app.played[-1][0]) - 1] == [a.id, b.id]
    assert (await ask("radio"))["ok"]


async def test_what_cannot_be_done_is_said(app) -> None:
    for request in (("play", "album", "zzzz"), ("list", "polka"), ("nope",), ("play",)):
        reply = await ask(*request)
        assert not reply["ok"] and reply["error"]


async def test_now_messages_and_keys(app) -> None:
    app.notify("hello there")
    assert (await ask("messages"))["data"][-1] == "hello there"
    assert (await ask("now"))["data"]["screen"] == "MainScreen"
    await ask("press", "?")
    await asyncio.sleep(0.2)
    assert (await ask("now"))["data"]["screen"] == "HelpScreen"
    await ask("press", "escape")
    await asyncio.sleep(0.2)
    assert control.lines("now", (await ask("now"))["data"])


async def test_the_socket_is_private_and_bad_requests_are_dropped(app) -> None:
    path = control.socket_path(demo=True)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    for junk in (b"not json\n", b"[]\n", b'"x"\n', b"{}\n"):
        reader, writer = await asyncio.open_unix_connection(str(path))
        writer.write(junk)
        assert await reader.read() == b""
        writer.close()
    assert (await ask("now"))["ok"]


def test_without_a_running_tamp_the_command_says_so(capsys) -> None:
    assert cli.main(["--demo", "now"]) == 1
    assert "isn't running" in capsys.readouterr().err
