"""Inbox: torrents a human added to the client's inbox category (docs/plan.md, 2026-12-12).

A browser extension can add a torrent to qBittorrent with a category but not a tag, so a
second category, ``torrents.instances.<name>.inbox_category`` (e.g. ``hermes-in``, saving to
the same folder as ``category``), is where a human puts torrents for Hermes. Each tick:

- a torrent there that no attempt holds is taken over: an acquisition with origin
  ``browser`` and no target, created in ``SUBMITTED`` with a stand-in candidate and an
  attempt, then the ``hermes`` tag. The observer watches it like any download, and the
  importer identifies the album when it is done. Or it is turned away (no root folder, no
  audio beets would import) and moved to ``category`` at once;
- a torrent whose acquisition has ended is moved to ``category``.

The category says which torrents to look at; whether Hermes handles one is the database's
answer (an attempt holds its infohash). A move to ``category`` never relocates files: it is
made only for a torrent the client does not manage automatically, or a complete one whose
two categories resolve to the same folder (probed on qBittorrent 5.3: an automatically
managed torrent follows its category's save path, and while downloading, its download
path too). Hermes never creates or edits a category.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime
from fnmatch import fnmatchcase
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from hermes.bencode import audio_layout, is_audio, looks_like_cd_rip
from hermes.config import TorrentClientInstance
from hermes.db.engine import begin_write
from hermes.domain.models import (
    Acquisition,
    Candidate,
    Event,
    GrabAttempt,
    GrabOutcome,
    Origin,
    ResolutionStatus,
    Signal,
    SignalKind,
    utcnow,
)
from hermes.domain.state import TERMINAL
from hermes.domain.state import AcquisitionState as S
from hermes.integrations.torrents import (
    CLIENT_ERRORS,
    InboxClient,
    InboxTorrent,
    TorrentClient,
    TorrentFile,
)
from hermes.services.context import Context
from hermes.services.title_parser import parse_title

log = logging.getLogger(__name__)

# The stand-in candidate's indexer: a browser add came from no Prowlarr indexer.
BROWSER_INDEXER = "browser"
BROWSER_GUID_PREFIX = "browser:"

# Infohashes this process has already logged as turned away or held in the inbox, with the
# reason, so a torrent that stays (its move refused) is not logged every tick.
_reported: dict[str, str] = {}


def _report_once(infohash: str, message: str) -> None:
    if _reported.get(infohash) != message:
        _reported[infohash] = message
        log.warning("inbox torrent %s: %s", infohash[:12], message)


def importable(files: list[TorrentFile], ignore: list[str]) -> list[TorrentFile]:
    """The audio files beets would import: wanted (not deselected in the client), an audio
    extension, and no path component matching one of beets' ``ignore`` patterns (beets
    skips a matching file or directory while walking)."""
    return [
        f
        for f in files
        if f.wanted
        and is_audio(f.path)
        and not any(fnmatchcase(part, pat) for part in f.path.split("/") for pat in ignore)
    ]


def turn_away_reason(torrent: InboxTorrent, audio: list[TorrentFile]) -> str | None:
    """Why the torrent is not taken over, or None."""
    if not torrent.root_path:
        # qBittorrent then reports the save path itself as the content path, and the
        # importer would hand beets the whole shared folder.
        return "its files have no root folder of their own (a single file, or added without one)"
    if not audio:
        return "it has no audio files beets would import"
    return None


def _held(session: Session, infohashes: list[str]) -> dict[str, Acquisition]:
    """Acquisition by infohash, for those an attempt holds (the latest attempt's)."""
    rows = session.execute(
        select(GrabAttempt.infohash, Acquisition)
        .join(Acquisition, GrabAttempt.acquisition_id == Acquisition.id)
        .where(GrabAttempt.infohash.in_(infohashes))
        .order_by(GrabAttempt.id)
    ).all()
    return {str(h).lower(): acq for h, acq in rows}


async def _beets_ignore(ctx: Context) -> list[str] | None:
    """beets' ``ignore`` patterns from the agent, or None when it cannot say."""
    health = await ctx.beets.health()
    patterns = health.data.get("ignore")
    return [str(p) for p in patterns] if isinstance(patterns, list) else None


async def _move_out(
    session: Session,
    client: InboxClient,
    inst: TorrentClientInstance,
    torrent: InboxTorrent,
    acq: Acquisition | None,
) -> str:
    """Move a torrent from the inbox to ``category`` if that cannot relocate its files.
    Returns what happened, for the tick's counts."""
    target = str(inst.category)
    if torrent.auto_tmm:
        if not torrent.complete:
            return "move_waiting"  # its download path follows the category too
        paths = await client.category_save_paths()
        inbox_path, target_path = paths.get(str(inst.inbox_category)), paths.get(target)
        if inbox_path is None or inbox_path != target_path:
            message = (
                f"left in {inst.inbox_category!r}: it is automatically managed and "
                f"{target!r} saves to {target_path or '(no such category)'}, not "
                f"{inbox_path}, so the move would relocate its files"
            )
            if acq is not None:
                if not acq.events or acq.events[-1].message != message:
                    session.add(Event(acquisition=acq, level="warning", message=message))
                    session.commit()
            else:
                _report_once(torrent.infohash, message)
            return "move_refused"
    await client.set_category(torrent.infohash, target)
    if acq is not None:
        message = f"moved from {inst.inbox_category!r} to {target!r}"
        session.add(Event(acquisition=acq, message=message))
        session.commit()
    return "moved_out"


def _take_over(
    session: Session,
    instance: str,
    torrent: InboxTorrent,
    audio: list[TorrentFile],
    files: list[TorrentFile],
    now: datetime,
) -> Acquisition | None:
    """Record the torrent as an acquisition, under the write lock taken before the "is it
    held?" read, so two observers cannot both take it. None when it is already held."""
    begin_write(session)
    held = session.scalar(
        select(GrabAttempt.id).where(GrabAttempt.infohash == torrent.infohash).limit(1)
    )
    if held is not None:
        session.rollback()
        return None
    paths = [f.path for f in files if f.wanted]
    shape = {
        "audio_files": len(audio),
        "layout": audio_layout([f.path for f in audio]),
        "cd_rip": looks_like_cd_rip(paths),
    }
    parsed = parse_title(torrent.name)
    signal = Signal(
        kind=SignalKind.BROWSER,
        requested_title=torrent.name,
        resolution_status=ResolutionStatus.PENDING,
    )
    acq = Acquisition(album_target=None, signal=signal, state=S.SUBMITTED, origin=Origin.BROWSER)
    candidate = Candidate(
        acquisition=acq,
        prowlarr_guid=f"{BROWSER_GUID_PREFIX}{torrent.infohash}",
        indexer_id=0,
        indexer_name=BROWSER_INDEXER,
        title=torrent.name,
        size_bytes=torrent.total_wanted,
        parsed_quality={"parsed": parsed.as_dict()},
        rank=None,  # never offered by next_candidate: it is the download already running
    )
    session.add_all([signal, acq, candidate])
    session.flush()
    attempt = GrabAttempt(
        acquisition=acq,
        candidate_id=candidate.id,
        client_instance=instance,
        infohash=torrent.infohash,
        torrent_name=torrent.name,
        download_location=torrent.download_path or torrent.save_path,
        completed_location=torrent.save_path,
        last_progress_at=now,
        last_total_done=torrent.total_done,
        outcome=GrabOutcome.ACTIVE,
        download_shape=shape,
    )
    session.add(attempt)
    session.flush()
    acq.active_grab_id = attempt.id
    session.add(
        Event(
            acquisition=acq,
            message=f"taken over from the inbox: {torrent.name} "
            f"({len(audio)} audio files, {torrent.total_wanted / 1e6:.0f} MB); the album is "
            "identified when the download is done",
            data={
                "to": S.SUBMITTED,
                "attempt_id": attempt.id,
                "infohash": torrent.infohash,
                "instance": instance,
                "save_path": torrent.save_path,
            },
        )
    )
    session.commit()
    return acq


async def _consider(
    session: Session,
    ctx: Context,
    instance: str,
    inst: TorrentClientInstance,
    client: Any,
    torrent: InboxTorrent,
    ignore: list[str],
    now: datetime,
) -> str:
    """A torrent no attempt holds: take it over, turn it away, or wait for its metadata."""
    if not torrent.has_metadata:
        return "waiting_metadata"
    files = await client.files(torrent.infohash)
    if not files:
        return "waiting_metadata"
    audio = importable(files, ignore)
    reason = turn_away_reason(torrent, audio)
    if reason is not None:
        _report_once(torrent.infohash, f"turned away ({torrent.name}): {reason}")
        moved = await _move_out(session, client, inst, torrent, None)
        return "turned_away" if moved == "moved_out" else moved
    acq = _take_over(session, instance, torrent, audio, files, now)
    if acq is None:
        return "held"
    tc: TorrentClient = client
    label = ctx.policy.torrents.label
    try:
        await tc.ensure_label(label)
        await tc.set_label(torrent.infohash, label)
    except CLIENT_ERRORS as exc:
        session.add(
            Event(
                acquisition=acq,
                level="warning",
                message=f"could not tag {torrent.name} {label!r}: {type(exc).__name__}",
            )
        )
        session.commit()
    return "taken_over"


async def tick(session: Session, ctx: Context, now: datetime | None = None) -> dict[str, int]:
    """One pass over every configured inbox. Returns counts for logging and tests."""
    now = now or utcnow()
    counts: dict[str, int] = defaultdict(int)
    for instance, inst in ctx.policy.torrents.instances.items():
        if not inst.inbox_category:
            continue
        client: Any = ctx.torrent_clients.get(instance)
        if client is None or not hasattr(client, "inbox"):
            continue
        try:
            torrents = await client.inbox(inst.inbox_category)
        except CLIENT_ERRORS:
            counts["unreachable"] += 1
            continue
        if not torrents:
            continue
        held = _held(session, [t.infohash for t in torrents])
        ignore: list[str] | None = None
        for torrent in torrents:
            try:
                acq = held.get(torrent.infohash)
                if acq is None:
                    if ignore is None:
                        ignore = await _beets_ignore(ctx)
                        if ignore is None:
                            # Without beets' patterns an MP3-only torrent could be taken
                            # over for an import beets would skip; wait for the agent.
                            counts["waiting_beets"] += 1
                            break
                    counts[
                        await _consider(session, ctx, instance, inst, client, torrent, ignore, now)
                    ] += 1
                else:
                    session.refresh(acq, attribute_names=["state"])
                    if acq.state in TERMINAL:
                        counts[await _move_out(session, client, inst, torrent, acq)] += 1
                    else:
                        counts["in_progress"] += 1
            except CLIENT_ERRORS as exc:
                session.rollback()
                log.warning("inbox torrent %s: client error %s", torrent.infohash[:12], exc)
                counts["errors"] += 1
            except Exception:  # noqa: BLE001 - one bad torrent must not stop the others
                log.exception("inbox torrent %s failed", torrent.infohash[:12])
                session.rollback()
                counts["errors"] += 1
    return dict(counts)
