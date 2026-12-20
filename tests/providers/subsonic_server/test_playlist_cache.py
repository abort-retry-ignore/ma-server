"""Unit tests for the playlist cache warmer: only human playlists, paced and resumable."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.media_items import Track

from music_assistant.providers.subsonic_server import playlist_cache
from music_assistant.providers.subsonic_server.constants import (
    PLAYLIST_CACHE_SCAN_PAUSE,
    PLAYLIST_CACHE_TRACK_PAUSE,
    PLAYLIST_CACHE_USER,
)
from music_assistant.providers.subsonic_server.playlist_cache import (
    PlaylistCacheWarmer,
    is_human_playlist,
)
from music_assistant.providers.subsonic_server.responses import SubsonicError

APPLE = "apple_music--test"
YOUTUBE = "ytmusic--test"


def _row(
    name: str,
    *,
    domain: str = "apple_music",
    owner: str = "me",
    editable: bool = True,
    item_id: int = 1,
) -> dict[str, Any]:
    """
    Return a playlist row as PlaylistBook.rows() produces it.

    :param name: The playlist name.
    :param domain: The provider domain.
    :param owner: The curator.
    :param editable: Whether the playlist can be edited.
    :param item_id: The library playlist id.
    """
    return {
        "item_id": item_id,
        "name": name,
        "owner": owner,
        "is_editable": editable,
        "provider_domain": domain,
    }


def _item(
    item_id: str,
    name: str,
    *,
    provider: str = APPLE,
    mappings: list[tuple[str, str]] | None = None,
) -> SimpleNamespace:
    """
    Return a playlist item.

    :param item_id: The provider item id.
    :param name: The track name.
    :param provider: The provider of the item.
    :param mappings: (domain, item id) provider mappings, for library items.
    """
    return SimpleNamespace(
        item_id=item_id,
        name=name,
        provider=provider,
        provider_mappings=[
            SimpleNamespace(provider_domain=domain, item_id=mapped_id)
            for domain, mapped_id in (mappings or [])
        ],
    )


def test_is_human_playlist() -> None:
    """Made or shared playlists count; canned service lists and MA's generated ones do not."""
    assert is_human_playlist(_row("Mine"))
    assert is_human_playlist(_row("Mobile MA", domain="builtin"))
    assert is_human_playlist(_row("Shared", owner="A Friend", editable=False))
    assert is_human_playlist(
        _row("Shared on YouTube", domain="ytmusic", owner="Some Channel", editable=False)
    )
    assert not is_human_playlist(_row("Replay 2015", owner="Apple Music for Sam", editable=False))
    assert not is_human_playlist(_row("Favourite Songs", owner="me", editable=False))
    assert not is_human_playlist(
        _row("Liked Music", domain="ytmusic", owner="YouTube Music", editable=False)
    )
    assert not is_human_playlist(_row("500 Random tracks", domain="builtin", editable=False))


class _LocalTrack:
    """Stand-in for a library track that already has a file."""


class _FakeCatalog:
    """The pieces of AppleCatalog the warmer uses, with the saves recorded."""

    def __init__(self, cached: set[str] | None = None, blocked: set[str] | None = None) -> None:
        """
        Initialize.

        :param cached: Catalogue ids the audio cache already holds.
        :param blocked: Catalogue ids blocked as the wrong song.
        """
        self.saved: list[tuple[str, str]] = []
        self.noted: list[tuple[str, Any]] = []
        self.cached = cached or set()
        self.blocked = blocked or set()
        self.audio_cache = SimpleNamespace(lookup_clear=self._lookup_clear)
        self.provider = SimpleNamespace()
        self.youtube: Any | None = SimpleNamespace(
            _audio_cache=SimpleNamespace(lookup=self._lookup_youtube, note_track=self._note_youtube)
        )

    async def _lookup_clear(self, item_id: str) -> str | None:
        """
        Return a file for a cached Apple Music track.

        :param item_id: The Apple Music id.
        """
        return f"/cache/{item_id}.m4a" if item_id in self.cached else None

    async def _lookup_youtube(self, item_id: str) -> tuple[str, str] | None:
        """
        Return a file for a cached YouTube Music track.

        :param item_id: The YouTube Music id.
        """
        return (f"/cache/{item_id}.m4a", "m4a") if item_id in self.cached else None

    def _note_youtube(self, item_id: str, track: Any) -> None:
        """
        Record the details a YouTube Music track is noted with before its download.

        :param item_id: The YouTube Music id.
        :param track: The track as the playlist listed it.
        """
        self.noted.append((item_id, track))

    def _streams(self) -> Any:
        """Return the object holding the Apple Music audio cache."""
        return self

    def is_blocked(self, item_id: str) -> bool:
        """
        Return whether a track is blocked.

        :param item_id: The catalogue id.
        """
        return item_id in self.blocked

    async def ensure_file(self, item_id: str, user_id: str) -> str:
        """
        Record a save and return its file.

        :param item_id: The catalogue id.
        :param user_id: The user the save runs as.
        """
        self.saved.append((item_id, user_id))
        return f"/cache/{item_id}.m4a"

    @staticmethod
    def _is_domain(provider: str, domain: str) -> bool:
        """Return whether a provider id belongs to a domain."""
        return provider == domain or provider.startswith(f"{domain}--")


class _FakeServer:
    """A Subsonic server reduced to what the warmer touches."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        tracks: dict[int, list[Any]],
        catalog: _FakeCatalog,
        local: set[str] | None = None,
        favourites: list[dict[str, Any]] | None = None,
    ) -> None:
        """
        Initialize.

        :param rows: The playlists the book returns.
        :param tracks: Playlist id -> items, as MA returns them.
        :param catalog: The catalogue fake.
        :param local: Item ids that already have a local file.
        :param favourites: Rows the favourite track query returns.
        """
        self.logger = logging.getLogger("test_playlist_cache")
        self.catalog = catalog
        self.read: list[int] = []
        self.defer_index_rebuilds = False
        self.deferred = False
        self.resumed = 0
        self._rows = rows
        self._tracks = tracks
        self._local = local or set()
        self._favourites = favourites or []
        self.index = SimpleNamespace(track_by_uri={})
        self.playlists = SimpleNamespace(rows=self._get_rows, _playable=self._playable)
        self.mass = SimpleNamespace(
            music=SimpleNamespace(
                playlists=SimpleNamespace(tracks=self._get_tracks),
                database=SimpleNamespace(get_rows_from_query=self._get_favourites),
            )
        )

    async def _get_rows(self) -> list[dict[str, Any]]:
        """Return the playlists of the book."""
        return self._rows

    async def _get_favourites(
        self, sql: str, params: dict[str, Any], limit: int = 0
    ) -> list[dict[str, Any]]:
        """Return the favourite track rows."""
        return self._favourites

    async def _get_tracks(
        self, item_id: str, provider: str, force_refresh: bool = False, **_kwargs: Any
    ) -> list[Any]:
        """Return the items of one playlist and remember that it was read."""
        self.read.append(int(item_id))
        return self._tracks.get(int(item_id), [])

    def _playable(self, item: Any) -> Any:
        """
        Return the local track of an item, like PlaylistBook._playable does.

        :param item: The playlist item.
        """
        return _LocalTrack() if item.item_id in self._local else None

    def resume_index_rebuilds(self) -> None:
        """Note that a batch of index changes finished."""
        self.deferred = self.defer_index_rebuilds
        self.resumed += 1


@pytest.fixture
def fake_sleep(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """
    Replace the warmer's sleep so pacing is verified without waiting.

    :param monkeypatch: pytest monkeypatch.
    """
    sleeps = AsyncMock()
    monkeypatch.setattr(playlist_cache, "asyncio", SimpleNamespace(sleep=sleeps))
    monkeypatch.setattr(playlist_cache, "IndexedTrack", _LocalTrack)
    return sleeps


def _slept(sleeps: AsyncMock) -> list[float]:
    """
    Return the delays the warmer slept for.

    :param sleeps: The mocked sleep.
    """
    return [call.args[0] for call in sleeps.await_args_list if call.args]


async def test_warmer_caches_only_human_playlist_tracks(
    fake_sleep: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Human playlists are read and their missing tracks cached, paced and deduplicated."""
    progress: list[tuple[int, int, str | None]] = []
    failures: list[str] = []
    reports: list[str] = []
    monkeypatch.setattr(
        playlist_cache,
        "update_current_task_progress_from_index",
        lambda current, total, text=None: progress.append((current, total, text)),
    )
    monkeypatch.setattr(playlist_cache, "report_current_task_failure", failures.append)
    monkeypatch.setattr(playlist_cache, "set_current_task_report", reports.append)
    catalog = _FakeCatalog(cached={"cached"}, blocked={"blocked"})
    rows = [
        _row("Mine", item_id=1),
        _row("Replay 2015", owner="Apple Music for Sam", editable=False, item_id=2),
        _row("500 Random tracks", domain="builtin", editable=False, item_id=3),
        _row("Shared", owner="A Friend", editable=False, item_id=4),
        _row(
            "Shared on YouTube", domain="ytmusic", owner="Some Channel", editable=False, item_id=5
        ),
    ]
    tracks = {
        1: [
            _item("apple", "First"),
            _item("local", "Already a file"),
            _item("blocked", "Wrong song"),
            _item("i.icloud", "Only in iCloud"),
            _item("cached", "Already cached"),
            _item(
                "library",
                "In the library",
                provider="library",
                mappings=[("apple_music", "mapped")],
            ),
        ],
        4: [_item("apple", "First"), _item("second", "Second")],
        5: [_item("yt", "On YouTube", provider=YOUTUBE)],
    }
    server = _FakeServer(rows, tracks, catalog, local={"local"})
    await PlaylistCacheWarmer(server).run()  # type: ignore[arg-type]

    # canned and MA-generated playlists are never even read
    assert server.read == [1, 4, 5]
    assert catalog.saved == [
        ("apple", PLAYLIST_CACHE_USER),
        ("mapped", PLAYLIST_CACHE_USER),
        ("second", PLAYLIST_CACHE_USER),
        ("y.yt", PLAYLIST_CACHE_USER),
    ]
    # reading is paced once per playlist, downloads once per saved track
    slept = _slept(fake_sleep)
    assert slept.count(PLAYLIST_CACHE_SCAN_PAUSE) == 3
    assert slept.count(PLAYLIST_CACHE_TRACK_PAUSE) == 4
    # progress moves through a reading phase and a caching phase, and a summary is reported
    assert (3, 3, "Reading Shared on YouTube") in progress
    assert (4, 4, "Caching On YouTube") in progress
    assert failures == []
    assert len(reports) == 1
    assert "4 saved, 0 failed" in reports[0]
    # index rebuilds are held back for the whole batch and one is scheduled at the end
    assert server.resumed == 1
    assert server.deferred is True


@pytest.mark.usefixtures("fake_sleep")
async def test_warmer_gives_the_youtube_cache_the_playlist_track() -> None:
    """A YouTube track only on a playlist reaches the cache with the details the playlist has."""
    catalog = _FakeCatalog()
    on_youtube = Track(item_id="yt", provider=YOUTUBE, name="On YouTube", provider_mappings=set())
    on_apple = Track(item_id="apple", provider=APPLE, name="On Apple", provider_mappings=set())
    rows = [_row("Shared on YouTube", domain="ytmusic", owner="Some Channel", editable=False)]
    server = _FakeServer(rows, {1: [on_youtube, on_apple]}, catalog)
    await PlaylistCacheWarmer(server).run()  # type: ignore[arg-type]

    assert catalog.saved == [("y.yt", PLAYLIST_CACHE_USER), ("apple", PLAYLIST_CACHE_USER)]
    assert catalog.noted == [("yt", on_youtube)]


async def test_warmer_caches_favourites(fake_sleep: AsyncMock) -> None:
    """Favourite library tracks are cached too; local, cached, blocked and iCloud ones are not."""
    catalog = _FakeCatalog(cached={"fcached"}, blocked={"fblocked"})
    favourites = [
        {"db_id": 1, "name": "Not cached", "provider_domain": "apple_music", "item_id": "fapple"},
        {"db_id": 2, "name": "Has a file", "provider_domain": "apple_music", "item_id": "flocal"},
        {"db_id": 3, "name": "Cached", "provider_domain": "apple_music", "item_id": "fcached"},
        {"db_id": 4, "name": "Blocked", "provider_domain": "apple_music", "item_id": "fblocked"},
        {"db_id": 5, "name": "iCloud", "provider_domain": "apple_music", "item_id": "i.only"},
        {"db_id": 6, "name": "YouTube fav", "provider_domain": "ytmusic", "item_id": "fyt"},
        {"db_id": 7, "name": "Apple wins", "provider_domain": "apple_music", "item_id": "fboth"},
        {"db_id": 7, "name": "Apple wins", "provider_domain": "ytmusic", "item_id": "fbothyt"},
    ]
    server = _FakeServer([], {}, catalog, favourites=favourites)
    server.index.track_by_uri["library://track/2"] = 99
    await PlaylistCacheWarmer(server).run()  # type: ignore[arg-type]

    assert catalog.saved == [
        ("fapple", PLAYLIST_CACHE_USER),
        ("y.fyt", PLAYLIST_CACHE_USER),
        ("fboth", PLAYLIST_CACHE_USER),
    ]
    assert _slept(fake_sleep).count(PLAYLIST_CACHE_TRACK_PAUSE) == 3


async def test_warmer_reports_a_failed_track_and_pauses_longer(
    fake_sleep: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing track is reported and followed by the longer pause, and the run continues."""
    failures: list[str] = []
    monkeypatch.setattr(playlist_cache, "report_current_task_failure", failures.append)
    catalog = _FakeCatalog()
    ensure = AsyncMock(side_effect=[MusicAssistantError("Apple Music: nope"), "/cache/good.m4a"])
    monkeypatch.setattr(catalog, "ensure_file", ensure)
    server = _FakeServer(
        [_row("Mine", item_id=1)],
        {1: [_item("bad", "Fails"), _item("good", "Works")]},
        catalog,
    )
    await PlaylistCacheWarmer(server).run()  # type: ignore[arg-type]

    assert len(failures) == 1
    assert "Fails" in failures[0]
    assert ensure.await_count == 2
    assert _slept(fake_sleep).count(PLAYLIST_CACHE_TRACK_PAUSE) == 1


async def test_warmer_stops_without_a_cache() -> None:
    """Without an audio cache the task does nothing at all, instead of downloading nothing."""

    def _no_cache() -> Any:
        raise SubsonicError(0, "Apple Music songs can't be saved on this server")

    server = SimpleNamespace(
        logger=logging.getLogger("test_playlist_cache"),
        mass=SimpleNamespace(),
        catalog=SimpleNamespace(_streams=_no_cache, youtube=None),
    )
    await PlaylistCacheWarmer(server).run()  # type: ignore[arg-type]
