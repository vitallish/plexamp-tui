"""The home page's "Released on this day" row: which albums, and where it goes."""

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from tamp import config, library
from tamp.library import PlexLibrary, anniversaries

TODAY = date(2026, 12, 2)


class Section:
    type, key, title = "artist", 3, "Music"

    def __init__(self, released=(), hubs=(), fail=False) -> None:
        self.released, self._hubs, self.fail, self.searches = released, hubs, fail, []

    def hubs(self, **_):
        return self._hubs

    def search(self, **kwargs):
        self.searches.append(kwargs)
        if self.fail:
            raise RuntimeError("no such filter")
        return [album(d) for d in self.released]


def album(released: str | None):
    return SimpleNamespace(
        type="album", ratingKey=released, title=str(released), parentTitle="a", thumb=None, leafCount=9,
        year=int(released[:4]) if released else None,
        originallyAvailableAt=datetime.fromisoformat(released) if released else None,
    )  # fmt: skip


def hub(title: str, context: str):
    return SimpleNamespace(title=title, type="album", context=context, _partialItems=[album("1999-05-05")])


def lib(section: Section, **settings) -> PlexLibrary:
    server = SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]), friendlyName="s")
    return PlexLibrary(server, cfg=config.Config(**settings))


def titles(albums) -> list[str]:
    return [a.title for a in albums]


def test_default_years_are_every_one_to_ten_then_every_five() -> None:
    assert config.Config().on_this_day_years[:13] == (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 20, 25)


def test_only_the_exact_day_in_the_chosen_years() -> None:
    # the server's bounds let the neighbouring days through
    section = Section(["2016-12-02", "2016-12-03", "2016-12-01", "2013-12-02", None])
    assert titles(lib(section).released_on_this_day(TODAY)) == ["2016-12-02"]  # 2013: 13 years back


def test_a_window_takes_the_days_either_side() -> None:
    section = Section(["2016-12-05", "2016-11-29", "2016-12-06"])
    found = lib(section, on_this_day_window=3).released_on_this_day(TODAY)
    assert titles(found) == ["2016-12-05", "2016-11-29"]


def test_a_window_reaches_across_new_year() -> None:
    found = lib(Section(["2015-12-31", "2016-01-01"]), on_this_day_window=3)
    assert titles(found.released_on_this_day(date(2026, 1, 2))) == ["2015-12-31"]


def test_january_first_means_the_day_is_unknown() -> None:
    assert lib(Section(["2016-01-01"])).released_on_this_day(date(2026, 1, 1)) == []


def test_no_years_asks_the_server_nothing() -> None:
    section = Section(["2016-12-02"])
    assert lib(section, on_this_day_years=()).released_on_this_day(TODAY) == [] and not section.searches


def test_leap_days_and_years_before_the_first_are_skipped() -> None:
    assert anniversaries(date(2028, 2, 29), (1, 4, 3000)) == [date(2024, 2, 29)]


@pytest.mark.parametrize(
    ("contexts", "position"),
    [(("hub.x", "hub.music.recent.added", "hub.y"), 2), (("hub.x", "hub.y"), 2), (("hub.x",), 1)],
)
def test_it_follows_recently_added_or_comes_last(monkeypatch, contexts, position) -> None:
    monkeypatch.setattr(library, "date", SimpleNamespace(today=lambda: TODAY))
    section = Section(["2016-12-02"], [hub(c, c) for c in contexts])
    assert [h.title for h in lib(section).home()].index("Released on this day") == position


@pytest.mark.parametrize("section", [Section([], [hub("h", "x")]), Section([], [hub("h", "x")], fail=True)])
def test_nothing_found_or_a_failure_leaves_home_as_it_was(section) -> None:
    assert [h.title for h in lib(section).home()] == ["h"]


def test_years_from_the_config_file_keep_only_the_usable_ones(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    config.CONFIG_FILE.write_text('{"on_this_day_years": [5, "x", true, -1, 25], "on_this_day_window": 2}')
    loaded = config.load()
    assert loaded.on_this_day_years == (5, 25) and loaded.on_this_day_window == 2
