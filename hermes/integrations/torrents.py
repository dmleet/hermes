"""What the pipeline needs from a torrent client, independent of which client it is.

``submit`` and ``observer`` talk to this interface; ``integrations/deluge.py`` and
``integrations/qbittorrent.py`` implement it, chosen per instance by
``policy.torrents.instances.<name>.type``. A status is reduced to the few
facts the observer acts on, so no client's state names leak into the services.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import httpx

from hermes.integrations import HealthResult


class TorrentClientError(Exception):
    """The client answered but refused or failed the call (a transport failure is an
    ``httpx.HTTPError`` instead; ``CLIENT_ERRORS`` catches both)."""


CLIENT_ERRORS = (httpx.HTTPError, TorrentClientError)


class Phase(StrEnum):
    ACTIVE = "active"  # transferring: downloading, or seeding once complete
    WAITING = "waiting"  # held back by the client: queued or paused
    BUSY = "busy"  # checking, allocating or moving files; wait for it to settle
    ERROR = "error"  # the client reports an error (often storage; a recheck can clear it)


@dataclass(frozen=True)
class TorrentStatus:
    name: str
    phase: Phase
    complete: bool  # every wanted byte is on disk
    total_done: int
    total_wanted: int
    save_path: str  # the directory the torrent's files are in now
    content_path: str  # the torrent's root folder, or its single file, under save_path
    num_seeds: int


@dataclass(frozen=True)
class TorrentFile:
    path: str  # relative to the save path, the torrent's root folder first when it has one
    size: int
    wanted: bool  # False when a human deselected it in the client


@dataclass(frozen=True)
class InboxTorrent:
    """A torrent a human put in the inbox category, as the take-over needs it. Built from
    the client's row by name; nothing else of the row is kept (it carries the tracker URL
    and a magnet link, both with the account's passkey)."""

    infohash: str
    name: str
    save_path: str  # where it ends up (its final directory)
    download_path: str  # where it downloads first, or "" when it downloads in place
    root_path: str  # its root folder, or "" when its files sit loose (no root folder)
    auto_tmm: bool  # automatically managed: a category change moves its files
    has_metadata: bool  # False for a magnet that has not fetched its file list yet
    complete: bool
    total_done: int
    total_wanted: int


class InboxClient(Protocol):
    """What the inbox needs beyond ``TorrentClient``: qBittorrent only, chosen by
    ``inbox_category`` (the config rejects it on any other client)."""

    async def inbox(self, category: str) -> list[InboxTorrent]: ...

    async def files(self, infohash: str) -> list[TorrentFile]: ...

    async def category_save_paths(self) -> dict[str, str]:
        """Each category's save path, resolved the way the client resolves it for an
        automatically managed torrent: empty means ``<default save path>/<name>``, and a
        relative path is under the default save path."""
        ...

    async def set_category(self, infohash: str, category: str) -> None: ...


class TorrentClient(Protocol):
    name: str  # the health check's name, e.g. "deluge:a"
    kind: str  # what events call it, e.g. "Deluge"

    async def add_torrent(
        self, data: bytes, *, filename: str, download_path: str, completed_path: str, label: str
    ) -> str:
        """Add a .torrent that downloads into ``download_path`` and moves to
        ``completed_path`` when finished; returns its infohash. A torrent the client already
        holds is adopted, not an error. ``label`` goes on with the add where the client
        allows it; ``set_label`` afterwards is still called."""
        ...

    async def ensure_label(self, label: str) -> None: ...

    async def set_label(self, infohash: str, label: str) -> None: ...

    async def statuses(self, infohashes: list[str]) -> dict[str, TorrentStatus]:
        """Status by lower-case infohash; a torrent the client does not report is absent."""
        ...

    async def find_at(self, locations: list[str]) -> dict[str, TorrentStatus]:
        """Torrents whose save path is one of ``locations``, by lower-case infohash."""
        ...

    async def health(self) -> HealthResult: ...

    async def aclose(self) -> None: ...
