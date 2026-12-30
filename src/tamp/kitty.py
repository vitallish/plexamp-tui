"""Real album art through the kitty graphics protocol (kitty, Ghostty), also inside tmux.

The image is sent once, then drawn with Unicode placeholders: ordinary text cells whose colour names
the image and whose combining marks name the row and column. So Textual and tmux move, cover and
clear it like any other text."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import io
import os
import struct
import subprocess
import sys
import termios
from collections import OrderedDict
from collections.abc import Callable, Mapping

from PIL import Image
from rich.style import Style
from rich.text import Text

MODES = ("auto", "kitty", "blocks")
TERMINALS = ("xterm-kitty", "xterm-ghostty")
PLACEHOLDER = "\U0010eeee"
PIXELS = 1000  # the longest side sent: sharp at any size a terminal has room for
CHUNK = 4096
KEEP = 4  # images left in the terminal: the side panel's and the full-screen player's, and the last ones


def _marks(table: str) -> tuple[str, ...]:
    out: list[str] = []
    for part in table.split():
        first, _, last = part.partition("-")
        out += [chr(c) for c in range(int(first, 16), int(last or first, 16) + 1)]
    return tuple(out)


# the combining marks for 0, 1, 2…, in kitty's order (its rowcolumn-diacritics.txt, the first 120)
MARKS = _marks(
    """
    305 30D-30E 310 312 33D-33F 346 34A-34C 350-352 357 35B 363-36F 483-487 592-595 597-599
    59C-5A1 5A8-5A9 5AB-5AC 5AF 5C4 610-617 657-65B 65D-65E 6D6-6DC 6DF-6E2 6E4 6E7-6E8
    6EB-6EC 730 732-733 735-736 73A 73D 73F-741 743 745 747 749-74A 7EB-7F1 7F3 816-819
    81B-822
    """
)


def _tmux(*args: str) -> str:
    try:
        done = subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def detect(
    mode: str = "auto", env: Mapping[str, str] = os.environ, tmux: Callable[..., str] = _tmux
) -> tuple[bool, str]:
    """Whether to draw real images, and why. Asks tmux, never the terminal: an answer from that
    would land among the keys you type."""
    if mode == "blocks":
        return False, "album art: pixel art, as chosen"
    if mode == "kitty":
        return True, "album art: kitty graphics, as chosen"
    if not env.get("TMUX"):
        term = env.get("TERM", "")
        return term in TERMINALS, f"album art: the terminal is {term or 'unknown'}"
    pane = ("-t", env["TMUX_PANE"]) if env.get("TMUX_PANE") else ()
    term = tmux("display-message", "-p", *pane, "#{client_termname}")
    if term not in TERMINALS:
        return False, f"album art: tmux runs in {term or 'an unknown terminal'}"
    if tmux("show-options", "-gqv", "allow-passthrough") not in ("on", "all"):
        return False, "album art: tmux needs `set -g allow-passthrough on`"
    if "RGB" not in tmux("display-message", "-p", *pane, "#{client_termfeatures}").split(","):
        return False, "album art: tmux needs truecolor (`set -as terminal-features ',xterm-kitty:RGB'`)"
    return True, f"album art: kitty graphics ({term}, through tmux)"


def visible(env: Mapping[str, str] = os.environ, tmux: Callable[..., str] = _tmux) -> str:
    """Who can see this tmux pane, "" for nobody. tmux drops images sent while it's hidden."""
    fields = "#{?#{&&:#{window_active},#{session_attached}},#{client_tty} #{client_pid},}"
    return tmux("display-message", "-p", "-t", env.get("TMUX_PANE", ""), fields)


def cell_ratio() -> float:
    """How many times taller than wide a cell is. Pixel sizes aren't always known (some ssh and
    tmux setups): then the usual 2."""
    try:
        size = fcntl.ioctl(sys.__stdout__.fileno(), termios.TIOCGWINSZ, bytes(8))
        rows, cols, width, height = struct.unpack("HHHH", size)
        ratio = (height / rows) / (width / cols)
    except (OSError, ValueError, AttributeError, ZeroDivisionError):
        return 2.0
    return ratio if 1.2 <= ratio <= 3.5 else 2.0


def fit_square(width: int, height: int, ratio: float) -> tuple[int, int]:
    """The (columns, rows) nearest to a square that fit, so a cover has no gap around it."""
    rows = min(height, len(MARKS), max(1, round(min(width, len(MARKS)) / ratio)))
    return min(width, len(MARKS), round(rows * ratio)), rows


def _wrap(sequence: str, in_tmux: bool) -> str:
    if not in_tmux:
        return sequence
    return "\x1bPtmux;" + sequence.replace("\x1b", "\x1b\x1b") + "\x1b\\"


def placeholder(image_id: int, cols: int, rows: int) -> Text:
    style = Style(color=f"rgb({image_id >> 16},{image_id >> 8 & 255},{image_id & 255})")
    lines = ("".join(PLACEHOLDER + MARKS[r] + MARKS[c] for c in range(cols)) for r in range(rows))
    return Text("\n".join(lines), style=style, no_wrap=True)


class KittyArt:
    """Sends images through `write` and hands back the text that shows them."""

    def __init__(self, write: Callable[[str], None], in_tmux: bool) -> None:
        self.write = write
        self.in_tmux = in_tmux
        self._sent: OrderedDict[int, str] = OrderedDict()  # image id → what sent it
        self._salt = os.urandom(8)  # two tamps in one terminal mustn't share ids

    def render(self, data: bytes, width: int, height: int) -> Text:
        """At most `width` x `height` cells."""
        cols, rows = fit_square(width, height, cell_ratio())
        digest = hashlib.sha1(self._salt + data + f"{cols}x{rows}".encode()).digest()
        image_id = int.from_bytes(digest[:3], "big") | 0x010101
        if image_id not in self._sent:
            try:
                image = Image.open(io.BytesIO(data)).convert("RGB")
            except Exception:  # corrupt or unsupported image: show nothing rather than crash
                return Text()
            image.thumbnail((PIXELS, PIXELS), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.save(out, "PNG", compress_level=1)
            self._sent[image_id] = self._sequence(image_id, cols, rows, out.getvalue())
            self.write(self._sent[image_id])
        self._sent.move_to_end(image_id)
        while len(self._sent) > KEEP:
            self._delete(self._sent.popitem(last=False)[0])
        return placeholder(image_id, cols, rows)

    def _sequence(self, image_id: int, cols: int, rows: int, png: bytes) -> str:
        payload = base64.standard_b64encode(png).decode()
        chunks = [payload[i : i + CHUNK] for i in range(0, len(payload), CHUNK)]
        out = []
        for n, chunk in enumerate(chunks):
            more = int(n + 1 < len(chunks))
            first = f"a=T,U=1,f=100,t=d,i={image_id},c={cols},r={rows}," if n == 0 else ""
            out.append(_wrap(f"\x1b_G{first}q=2,m={more};{chunk}\x1b\\", self.in_tmux))
        return "".join(out)

    def resend(self) -> None:
        """The terminal may have missed them (a hidden tmux pane) or be another one (reattached)."""
        for sequence in self._sent.values():
            self.write(sequence)

    def clear(self) -> None:
        for image_id in self._sent:
            self._delete(image_id)
        self._sent.clear()

    def _delete(self, image_id: int) -> None:
        self.write(_wrap(f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\", self.in_tmux))
