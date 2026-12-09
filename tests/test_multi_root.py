from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import ListView, Static

import vlcq.cli
from vlcq.cli import _resolve_paths, main
from vlcq.database import Database
from vlcq.paths import PathError, canonical_roots, is_beneath, root_for, validate_video
from vlcq.queue import QueueService
from vlcq.tui import VLCQApp


def _library(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    tv = tmp_path / "plex-tv"
    movies = tmp_path / "plex-movies"
    episode = tv / "Show" / "e01.mkv"
    movie = movies / "Film (2020)" / "film.mkv"
    episode.parent.mkdir(parents=True)
    movie.parent.mkdir(parents=True)
    episode.write_bytes(b"episode")
    movie.write_bytes(b"movie")
    return tv.resolve(), movies.resolve(), episode.resolve(), movie.resolve()


def test_path_helpers_confine_to_any_root(tmp_path: Path) -> None:
    tv, movies, episode, movie = _library(tmp_path)
    outside = tmp_path / "other.mkv"
    outside.write_bytes(b"x")
    roots = canonical_roots([tv, movies, tv])
    assert roots == (tv, movies)
    assert is_beneath(movie, roots) and is_beneath(episode, roots)
    assert not is_beneath(outside.resolve(), roots)
    assert root_for(movie, roots) == movies
    assert root_for(outside.resolve(), roots) is None
    assert validate_video(movie, roots) == movie
    with pytest.raises(PathError, match="outside"):
        validate_video(outside, roots)
    with pytest.raises(PathError, match="contain"):
        canonical_roots([tv, tv / "Show"])


def test_extra_roots_persist_with_the_queue(tmp_path: Path) -> None:
    tv, movies, episode, movie = _library(tmp_path)
    db = Database(tmp_path / "db.sqlite3")
    queue = QueueService(db)
    queue.open(tv)
    queue.add([episode])
    queue.open(tv, [movies])
    # Adding a root keeps the same queue and its entries.
    assert [entry.path for entry in queue.entries()] == [episode]
    assert queue.roots == (tv, movies)
    queue.add([movie])
    assert [entry.path for entry in queue.entries()] == [episode, movie]
    assert db.history_for(movie, root=queue.roots) is not None
    assert db.history_for(movie, root=tv) is None

    # Reopening without saying which extras keeps the saved ones.
    reopened = QueueService(db)
    assert reopened.roots == (tv, movies)
    reopened.open(tv)
    assert reopened.roots == (tv, movies)

    # Explicitly opening a single root drops them.
    reopened.open(tv, ())
    assert reopened.roots == (tv,)  # type: ignore[comparison-overlap]
    with pytest.raises(PathError, match="outside"):
        reopened.add([movie])
    db.close()


def test_missing_extra_root_is_skipped_but_kept(tmp_path: Path) -> None:
    tv, movies, _episode, _movie = _library(tmp_path)
    db = Database(tmp_path / "db.sqlite3")
    QueueService(db).open(tv, [movies])
    parked = tmp_path / "parked"
    movies.rename(parked)
    assert QueueService(db).roots == (tv,)
    parked.rename(movies)
    assert QueueService(db).roots == (tv, movies)
    db.close()


def test_resolve_paths_accepts_several_folders(tmp_path: Path) -> None:
    tv, movies, _episode, movie = _library(tmp_path)
    assert _resolve_paths([tv, movies]) == (tv, (movies,), [])
    assert _resolve_paths([tv]) == (tv, (), [])
    root, extras, selected = _resolve_paths([movie], tv, (movies,))
    assert (root, extras, selected) == (tv, None, [movie])
    with pytest.raises(PathError):
        _resolve_paths([tv, movie])


def test_cli_play_with_two_folders_is_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tv, movies, _episode, _movie = _library(tmp_path)
    db_path = tmp_path / "db.sqlite3"
    observed: list[tuple[Path, ...]] = []

    class FakeApp:
        def __init__(self, *, root: Path, database: Database, no_vlc: bool, autoplay: bool) -> None:
            observed.append(database.get_roots())

        def run(self) -> None:
            pass

    monkeypatch.setattr(vlcq.cli, "VLCQApp", FakeApp)
    assert main(["--database", str(db_path), "play", str(tv), str(movies), "--no-vlc"]) == 0
    assert main(["--database", str(db_path)]) == 0
    assert observed == [(tv, movies), (tv, movies)]


@pytest.mark.asyncio
async def test_tui_shows_each_root_as_a_top_level_folder(tmp_path: Path) -> None:
    tv, movies, _episode, movie = _library(tmp_path)
    db = Database(tmp_path / "db.sqlite3")
    app = VLCQApp(root=tv, database=db, extra_roots=[movies], no_vlc=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        paths = [entry.path for entry in app.browser_entries]
        assert paths == [tv, tv / "Show", movies, movies / "Film (2020)"]
        assert [app._entry_depth(path) for path in paths] == [0, 1, 0, 1]
        assert "plex-tv + plex-movies" in str(app.query_one("#files-title", Static).renderable)

        # A movie folder expands and its video can be queued like any other.
        browser = app.query_one("#browser", ListView)
        browser.index = 3
        await app._open_browser_folder(movies / "Film (2020)")
        await pilot.pause()
        await pilot.pause()
        assert movie in [entry.path for entry in app.browser_entries]
        app.queue.add([movie])
        assert [entry.path for entry in app.queue.entries()] == [movie]

        # Collapsing a root row hides its contents.
        await app._open_browser_folder(movies)
        await pilot.pause()
        assert [entry.path for entry in app.browser_entries] == [tv, tv / "Show", movies]

        # Search spans every root.
        app.search_query = "film"
        await app.refresh_browser()
        await pilot.pause()
        assert movie in [entry.path for entry in app.browser_entries]
        assert movies in [entry.path for entry in app.browser_entries]
    db.close()
