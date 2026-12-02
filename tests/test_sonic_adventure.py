"""A Sonic Adventure: pick a start in one track's menu, the end in another's, and the path plays."""

from types import SimpleNamespace

from tamp.demo import DemoLibrary
from tamp.ui.browser import Entry
from tamp.ui.commands import Commands, menu_items


class Screen(Commands):
    def __init__(self, library) -> None:
        self.played: list = []
        self.said: list[str] = []
        self.tamp = SimpleNamespace(library=library, player=self)

    async def play(self, tracks, start, source="") -> None:
        self.played.append((tracks, source))

    def notify(self, message, **_kwargs) -> None:
        self.said.append(message)


LIBRARY = DemoLibrary()
A, B = LIBRARY._all_tracks()[:2]


def choices(track, adventure_from=None) -> list[str]:
    return [c for c, _, _ in menu_items(Entry("track", track), "album", False, adventure_from)]


def test_the_menu_offers_an_end_only_once_there_is_a_start() -> None:
    assert "adventure_start" in choices(A) and "adventure_end" not in choices(A)
    assert "adventure_end" in choices(B, adventure_from=A)
    assert "adventure_end" not in choices(A, adventure_from=A)  # not from a track to itself


async def test_from_start_to_end_plays_the_path() -> None:
    screen = Screen(LIBRARY)
    await screen.menu_chose("adventure_start", Entry("track", A), 0)
    assert screen.adventure_from == A and not screen.played
    await screen.menu_chose("adventure_end", Entry("track", B), 1)
    ((tracks, source),) = screen.played
    assert (tracks[0], tracks[-1]) == (A, B) and len(tracks) > 2
    assert source == f"Sonic Adventure · {A.title} → {B.title}"
    assert screen.adventure_from is None


async def test_a_server_that_refuses_is_a_message_and_keeps_the_start() -> None:
    def refuse(_start, _end):
        raise RuntimeError("no sonic analysis")

    screen = Screen(SimpleNamespace(sonic_adventure=refuse))
    screen.adventure_from = A
    await screen.menu_chose("adventure_end", Entry("track", B), 0)
    assert not screen.played and "no sonic analysis" in screen.said[0] and screen.adventure_from == A
