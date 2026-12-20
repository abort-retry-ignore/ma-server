"""
Keep the tracks of the human playlists cached, slowly, one at a time.

Songs are otherwise saved when a client asks to play them, so the first play waits on a
download. This background task fills the cache for whole playlists and the favourites ahead of
time instead. Only playlists a person made or that someone shared are cached, plus the tracks
the library has favourited; the services' own canned playlists (Apple Music's mixes and
essentials, YouTube Music's liked songs) and MA's generated smart playlists are left alone.
Reads and downloads are paced and a failed track is followed by a longer pause, to stay inside
the services' rate limits. Progress, failures and a summary show up on MA's background task.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.helpers import create_uri
from music_assistant_models.media_items import Track

from music_assistant.constants import DB_TABLE_FAVORITES
from music_assistant.controllers.tasks import (
    report_current_task_failure,
    set_current_task_report,
    update_current_task_progress_from_index,
    update_current_task_progress_text,
)

from .apple import YOUTUBE_MARK, is_icloud_id, is_youtube_id
from .constants import (
    APPLE_DOMAIN,
    PLAYLIST_CACHE_FAILED_PAUSE,
    PLAYLIST_CACHE_SCAN_PAUSE,
    PLAYLIST_CACHE_TRACK_PAUSE,
    PLAYLIST_CACHE_USER,
    YOUTUBE_DOMAIN,
)
from .index import IndexedTrack
from .playlists import BUILTIN
from .responses import SubsonicError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .server import SubsonicServer

# owner names of the lists the services generated themselves
CANNED_OWNERS = ("Apple Music", "YouTube Music")


def is_human_playlist(row: Mapping[str, Any]) -> bool:
    """
    Return whether a playlist was made by a person, not generated or curated by a service.

    Playlists made in MA count, but the smart playlists MA generates do not. A playlist
    someone shared counts as well; a service's own list (Apple Music's mixes and essentials,
    YouTube Music's liked songs) and Apple's special library lists do not.

    :param row: The playlist's database row.
    """
    editable = bool(row["is_editable"])
    if row["provider_domain"] == BUILTIN:
        return editable
    if editable:
        return True
    owner = str(row["owner"] or "")
    return not owner.startswith(CANNED_OWNERS) and owner != "me"


@dataclass
class _Work:
    """One track of a human playlist that the audio cache is missing."""

    catalogue_id: str
    name: str
    # the track as the playlist listed it, for a cache that can't look it up itself
    track: Track | None = None


class PlaylistCacheWarmer:
    """Fills the audio cache for the tracks of the human playlists, at a careful pace."""

    def __init__(self, server: SubsonicServer) -> None:
        """
        Initialize the warmer.

        :param server: The Subsonic server.
        """
        self.server = server
        self.mass = server.mass
        self.logger = server.logger
        self._apple_streams: Any | None = None
        self._youtube_cache: Any | None = None

    async def run(self) -> None:
        """Cache the tracks of the human playlists and the favourites the audio cache is missing."""
        self._apple_streams, self._youtube_cache = self._caches()
        if self._apple_streams is None and self._youtube_cache is None:
            self.logger.warning("Playlist cache: no audio cache is configured, nothing to do")
            return
        playlists = [row for row in await self.server.playlists.rows() if is_human_playlist(row)]
        self.logger.info("Playlist cache: checking %s human playlists", len(playlists))
        self.server.defer_index_rebuilds = True
        try:
            work = await self._scan(playlists)
            await self._scan_favourites(work)
            saved, failed = await self._download(work)
        finally:
            self.server.resume_index_rebuilds()
        self._finish(len(playlists), len(work), saved, failed)

    async def _scan(self, playlists: list[Mapping[str, Any]]) -> dict[str, _Work]:
        """
        Return the tracks the cache is missing, keyed by catalogue id, in playlist order.

        :param playlists: The human playlists to read.
        """
        work: dict[str, _Work] = {}
        for number, row in enumerate(playlists, start=1):
            update_current_task_progress_from_index(
                number, len(playlists), f"Reading {row['name']}"
            )
            try:
                for item in await self.mass.music.playlists.tracks(
                    str(row["item_id"]), "library", force_refresh=False, limit=None
                ):
                    if (entry := await self._work_for(item)) is not None:
                        work.setdefault(entry.catalogue_id, entry)
            except MusicAssistantError as err:
                self.logger.warning("Playlist cache: could not read %s: %s", row["name"], err)
                report_current_task_failure(f"Could not read playlist {row['name']}: {err}")
            await asyncio.sleep(PLAYLIST_CACHE_SCAN_PAUSE)
        self.logger.info("Playlist cache: %s tracks to cache", len(work))
        return work

    async def _scan_favourites(self, work: dict[str, _Work]) -> None:
        """
        Add the favourite tracks the cache is missing to the work list.

        :param work: The tracks to cache so far, keyed by catalogue id.
        """
        update_current_task_progress_text("Reading favourites")
        rows = await self.mass.music.database.get_rows_from_query(
            "SELECT t.item_id AS db_id, t.name AS name, pm.provider_domain AS provider_domain, "
            "pm.provider_item_id AS item_id FROM tracks t JOIN provider_mappings pm "
            "ON pm.item_id = t.item_id AND pm.media_type = 'track' "
            f"WHERE EXISTS (SELECT 1 FROM {DB_TABLE_FAVORITES} f "
            "WHERE f.media_type = 'track' AND f.item_id = t.item_id AND f.favorite = 1) "
            "AND pm.provider_domain IN (:apple, :youtube) "
            "ORDER BY t.item_id, pm.provider_domain",
            {"apple": APPLE_DOMAIN, "youtube": YOUTUBE_DOMAIN},
            limit=0,
        )
        seen: set[int] = set()
        for row in rows:
            if (db_id := int(row["db_id"])) in seen:
                continue
            seen.add(db_id)
            if (entry := await self._favourite_work(row)) is not None:
                work.setdefault(entry.catalogue_id, entry)
        self.logger.info("Playlist cache: %s tracks to cache after favourites", len(work))

    async def _download(self, work: dict[str, _Work]) -> tuple[int, int]:
        """
        Cache the tracks one at a time, apart from each other, counting what happened.

        :param work: The tracks to cache, keyed by catalogue id.
        """
        saved = failed = 0
        total = len(work)
        for number, entry in enumerate(work.values(), start=1):
            update_current_task_progress_from_index(number, total, f"Caching {entry.name}")
            if await self._is_cached(entry.catalogue_id):
                continue
            if (
                entry.track is not None
                and self._youtube_cache is not None
                and is_youtube_id(entry.catalogue_id)
            ):
                # a track that is only on a playlist is in neither the library nor MA's cache
                self._youtube_cache.note_track(entry.catalogue_id[len(YOUTUBE_MARK) :], entry.track)
            try:
                await self.server.catalog.ensure_file(entry.catalogue_id, PLAYLIST_CACHE_USER)
                saved += 1
            except (MusicAssistantError, SubsonicError) as err:
                failed += 1
                self.logger.warning("Playlist cache: could not cache %s: %s", entry.name, err)
                report_current_task_failure(f"Could not cache {entry.name}: {err}")
                await asyncio.sleep(PLAYLIST_CACHE_FAILED_PAUSE)
                continue
            await asyncio.sleep(PLAYLIST_CACHE_TRACK_PAUSE)
        self.logger.info("Playlist cache: %s tracks saved, %s failed", saved, failed)
        return saved, failed

    async def _work_for(self, item: Any) -> _Work | None:
        """
        Return the cache work for one playlist item, or None when it needs none.

        :param item: The playlist item from MA.
        """
        if isinstance(self.server.playlists._playable(item), IndexedTrack):
            # a file already plays it, so there is nothing to cache
            return None
        catalogue_id = self._catalogue_id(item)
        if catalogue_id is None or is_icloud_id(catalogue_id):
            return None
        if self.server.catalog.is_blocked(catalogue_id) or await self._is_cached(catalogue_id):
            return None
        return _Work(
            catalogue_id,
            str(getattr(item, "name", "") or catalogue_id),
            item if isinstance(item, Track) else None,
        )

    async def _favourite_work(self, row: Mapping[str, Any]) -> _Work | None:
        """
        Return the cache work for one favourite library track, or None when it needs none.

        :param row: A favourite track joined with one of its service mappings.
        """
        if self._has_file(int(row["db_id"])):
            return None
        if str(row["provider_domain"]) == APPLE_DOMAIN:
            if self._apple_streams is None:
                return None
            catalogue_id = str(row["item_id"])
        else:
            if self._youtube_cache is None:
                return None
            catalogue_id = f"{YOUTUBE_MARK}{row['item_id']}"
        if is_icloud_id(catalogue_id) or self.server.catalog.is_blocked(catalogue_id):
            return None
        if await self._is_cached(catalogue_id):
            return None
        return _Work(catalogue_id, str(row["name"] or catalogue_id))

    def _has_file(self, db_id: int) -> bool:
        """
        Return whether a library track already has a file in a Subsonic music folder.

        :param db_id: The library track's database id.
        """
        uri = create_uri(MediaType.TRACK, "library", str(db_id))
        return self.server.index.track_by_uri.get(uri) is not None

    def _catalogue_id(self, item: Any) -> str | None:
        """
        Return the Apple Music or YouTube Music id of a playlist item, if it can be cached.

        :param item: The playlist item from MA.
        """
        catalog = self.server.catalog
        provider = str(getattr(item, "provider", "") or "")
        item_id = str(getattr(item, "item_id", "") or "")
        if (
            item_id
            and self._apple_streams is not None
            and catalog._is_domain(provider, APPLE_DOMAIN)
        ):
            return item_id
        if (
            item_id
            and self._youtube_cache is not None
            and catalog._is_domain(provider, YOUTUBE_DOMAIN)
        ):
            return f"{YOUTUBE_MARK}{item_id}"
        apple_id = youtube_id = None
        for mapping in getattr(item, "provider_mappings", ()):
            if mapping.provider_domain == APPLE_DOMAIN and self._apple_streams is not None:
                apple_id = apple_id or str(mapping.item_id)
            elif mapping.provider_domain == YOUTUBE_DOMAIN and self._youtube_cache is not None:
                youtube_id = youtube_id or str(mapping.item_id)
        if apple_id is not None:
            return apple_id
        if youtube_id is not None:
            return f"{YOUTUBE_MARK}{youtube_id}"
        return None

    async def _is_cached(self, catalogue_id: str) -> bool:
        """
        Return whether the audio cache already holds a complete file of a track.

        :param catalogue_id: The Apple Music or YouTube Music id of the track.
        """
        if is_youtube_id(catalogue_id):
            if self._youtube_cache is None:
                return False
            return await self._youtube_cache.lookup(catalogue_id[len(YOUTUBE_MARK) :]) is not None
        if self._apple_streams is None:
            return False
        return await self._apple_streams.audio_cache.lookup_clear(catalogue_id) is not None

    def _caches(self) -> tuple[Any | None, Any | None]:
        """Return the Apple Music stream cache and the YouTube Music cache, when configured."""
        apple = None
        with contextlib.suppress(SubsonicError):
            apple = self.server.catalog._streams()
        provider = self.server.catalog.youtube
        youtube = getattr(provider, "_audio_cache", None) if provider is not None else None
        return apple, youtube

    def _finish(self, playlists: int, wanted: int, saved: int, failed: int) -> None:
        """
        Log the result of a run and put a summary on the background task.

        :param playlists: How many playlists were checked.
        :param wanted: How many tracks were missing from the cache.
        :param saved: How many tracks were saved.
        :param failed: How many tracks could not be saved.
        """
        summary = (
            f"Checked {playlists} human playlists and the favourites. {wanted} tracks were "
            f"missing from the cache: {saved} saved, {failed} failed."
        )
        self.logger.info("Playlist cache: %s", summary)
        set_current_task_report(f"### Playlist cache\n\n{summary}\n")
