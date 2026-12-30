"""Real album art: what is sent to the terminal, the cells that show it, and when it's used."""

import base64
import io
import re

from PIL import Image
from rich.cells import cell_len

from tamp import kitty
from tamp.app import TampApp
from tamp.kitty import MARKS, PLACEHOLDER, KittyArt
from tamp.ui.nowplaying import PlayerScreen


def png(size: int = 300) -> bytes:
    out = io.BytesIO()
    Image.effect_noise((size, size), 90).convert("RGB").save(out, "PNG")
    return out.getvalue()


def test_the_marks_are_kittys() -> None:
    assert len(MARKS) == len(set(MARKS)) == 120
    assert [hex(ord(m)) for m in MARKS[:6]] == ["0x305", "0x30d", "0x30e", "0x310", "0x312", "0x33d"]
    assert hex(ord(MARKS[-1])) == "0x822"


def test_an_image_is_sent_once_in_chunks_and_drawn_as_cells(monkeypatch) -> None:
    monkeypatch.setattr(kitty, "cell_ratio", lambda: 2.0)
    sent: list[str] = []
    art = KittyArt(sent.append, in_tmux=False)
    data = png()
    text = art.render(data, 20, 10)
    art.render(data, 20, 10)
    assert len(sent) == 1
    parts = re.findall("\x1b_G([^;]*);([^\x1b]*)\x1b\\\\", sent[0])
    assert all(len(p) <= kitty.CHUNK for _, p in parts) and len(parts) > 1
    assert [("m=1" in c) for c, _ in parts] == [True] * (len(parts) - 1) + [False]
    image = Image.open(io.BytesIO(base64.b64decode("".join(p for _, p in parts))))
    assert image.size == (300, 300)
    image_id = int(re.search(r"i=(\d+)", parts[0][0])[1])
    assert "U=1" in parts[0][0] and "c=20,r=10" in parts[0][0]
    lines = text.plain.split("\n")
    assert len(lines) == 10 and all(cell_len(line) == 20 for line in lines)
    assert lines[3].startswith(PLACEHOLDER + MARKS[3] + MARKS[0])
    red, green, blue = text.style.color.triplet
    assert red << 16 | green << 8 | blue == image_id


def test_a_cover_is_square_on_screen_whatever_the_cells() -> None:
    assert kitty.fit_square(34, 17, 2.0) == (34, 17)
    assert kitty.fit_square(34, 17, 2.43) == (34, 14)  # limited by width
    assert kitty.fit_square(198, 35, 2.43) == (85, 35)  # limited by height
    assert kitty.fit_square(500, 200, 2.0) == (120, 60)  # the marks run out


def test_tmux_gets_it_wrapped() -> None:
    sent: list[str] = []
    KittyArt(sent.append, in_tmux=True).render(png(20), 4, 2)
    assert sent[0].startswith("\x1bPtmux;\x1b\x1b_G") and sent[0].endswith("\x1b\x1b\\\x1b\\")


def test_old_images_are_deleted_and_resend_repeats_the_rest() -> None:
    sent: list[str] = []
    art = KittyArt(sent.append, in_tmux=False)
    for size in range(10, 10 + kitty.KEEP + 1):
        art.render(png(size), 4, 2)
    assert sum("a=d" in s for s in sent) == 1
    sent.clear()
    art.resend()
    assert len(sent) == kitty.KEEP
    sent.clear()
    art.clear()
    assert len(sent) == kitty.KEEP and all("a=d,d=I" in s for s in sent)


def test_a_corrupt_image_shows_nothing() -> None:
    sent: list[str] = []
    assert KittyArt(sent.append, False).render(b"nope", 4, 2).plain == "" and not sent


def test_detecting() -> None:
    def tmux(term="xterm-kitty", passthrough="on", features="RGB,title"):
        def run(*args):
            if args[0] == "show-options":
                return passthrough
            return features if "termfeatures" in args[-1] else term

        return run

    inside = {"TMUX": "x", "TMUX_PANE": "%1", "TERM": "screen-256color"}
    assert kitty.detect("auto", {"TERM": "xterm-kitty"})[0]
    assert not kitty.detect("auto", {"TERM": "xterm-256color"})[0]
    assert not kitty.detect("blocks", {"TERM": "xterm-kitty"})[0]
    assert kitty.detect("kitty", {})[0]
    assert kitty.detect("auto", inside, tmux())[0]
    assert not kitty.detect("auto", inside, tmux(term="foot"))[0]
    assert "allow-passthrough" in kitty.detect("auto", inside, tmux(passthrough="off"))[1]
    assert "truecolor" in kitty.detect("auto", inside, tmux(features="title"))[1]


async def test_big_art_takes_the_whole_window() -> None:
    app = TampApp(demo=True)
    async with app.run_test(size=(200, 50)) as pilot:
        await pilot.pause(0.5)
        await app.push_screen(PlayerScreen())
        await pilot.pause()
        screen = app.screen
        before, width = screen.art_size(), screen.query_one("#fp-left").outer_size.width
        await pilot.press("A")
        await pilot.pause(0.1)
        assert screen.art_size() > before and not screen.query_one("#fp-lyrics").display
        assert not screen.query_one("#fp-below").display and not screen.query_one("#fp-edge").display
        assert screen.query_one("#fp-left").outer_size.width > 150  # not the half it had
        await pilot.press("A")
        await pilot.pause(0.1)
        assert screen.art_size() == before and screen.query_one("#fp-lyrics").display
        assert screen.query_one("#fp-left").outer_size.width == width
