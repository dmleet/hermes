"""What every pipeline stage needs: the policy and the clients. The one place to keep
files is ``art_dir``, for album art thumbnails; Hermes stores no torrent files
(docs/plan.md 5.7, decision log 2026-09-07)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from hermes.config import Policy
from hermes.integrations.beets import BeetsClient
from hermes.integrations.coverart import CoverArtClient
from hermes.integrations.listenbrainz import ListenBrainzClient
from hermes.integrations.musicbrainz import MusicBrainzClient
from hermes.integrations.navidrome import NavidromeClient
from hermes.integrations.prowlarr import ProwlarrClient
from hermes.integrations.torrents import TorrentClient


@dataclass
class Context:
    policy: Policy
    musicbrainz: MusicBrainzClient
    beets: BeetsClient
    prowlarr: ProwlarrClient | None = None
    # Keyed by instance name (policy.torrents.instances), the name a GrabAttempt records.
    torrent_clients: dict[str, TorrentClient] = field(default_factory=dict)
    navidrome: NavidromeClient | None = None
    listenbrainz: ListenBrainzClient | None = None
    coverart: CoverArtClient | None = None
    art_dir: Path | None = None  # <data dir>/art, where fetched covers live
    # Acquisitions imported since Navidrome was last asked to scan; the importer asks once
    # the import queue drains (a scan during an import reads half-written files). None
    # until the first tick derives it from the events, so a restart loses nothing.
    navidrome_scan_owed: list[int] | None = None
    # When the importer first saw the running Navidrome scan it is waiting on; a scan that
    # never ends holds imports only so long (importer.SCAN_HOLD_LIMIT).
    navidrome_scanning_since: datetime | None = None

    def client_for(self, instance: str) -> TorrentClient:
        try:
            return self.torrent_clients[instance]
        except KeyError as exc:
            raise KeyError(f"torrent client instance {instance!r} is not configured") from exc

    def client_kind(self, instance: str) -> str:
        """Which client an instance is, for messages, e.g. "qBittorrent"."""
        client = self.torrent_clients.get(instance)
        return client.kind if client else "the torrent client"

    def client_label(self, instance: str) -> str:
        """How events name an instance: its client and its name, e.g. "Deluge a"."""
        client = self.torrent_clients.get(instance)
        return f"{client.kind if client else 'torrent client'} {instance}"
