"""Import stage: hand a completed download to beets through the agent (docs/plan.md 5.9).

    READY_FOR_BEETS -> IMPORTING -> IMPORTED | IMPORT_NEEDS_REVIEW

The agent runs ``beet import -q -I --set hermes_acquisition=<id> [--search-id <release>]``.
Success is verified independently of the exit code by asking the library for albums
carrying the acquisition id. Anything else (skip, timeout, beets refusing the config, a path
beets cannot see) lands in IMPORT_NEEDS_REVIEW or FAILED with the evidence on the event.

Navidrome, when configured, is asked to scan once per drained queue rather than once per
album, and no import starts while it is scanning: beets writes each copied file several
times (tags, scrub, embedded art), and a scan that walks the folder meanwhile records a
half-written track and, with the source mtimes preserved, never re-reads it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from hermes.domain.models import (
    Acquisition,
    AlbumTarget,
    Event,
    GrabAttempt,
    GrabOutcome,
    LibraryStatus,
    Origin,
    utcnow,
)
from hermes.domain.state import AcquisitionState as S
from hermes.domain.state import transition
from hermes.integrations.musicbrainz import NotFound, ReleaseGroup
from hermes.integrations.navidrome import NavidromeError
from hermes.services import match_report
from hermes.services.context import Context
from hermes.services.identify import chosen_release, claim, identify, settle_after_import
from hermes.services.requests import upsert_target

log = logging.getLogger("hermes.importer")

# The scheduler's startup run and a manual tick (CLI, API) can coincide; the scan gate below
# reasons about "nothing is importing", which only holds if one tick runs at a time.
_lock = asyncio.Lock()

SCAN_REQUESTED = "Navidrome scan requested"

# The same order as beets' `match.preferred.countries` in deploy/beets/config.yaml, so a
# manual import and a Hermes import of the same rip tend to land on the same release.
PREFERRED_COUNTRIES = ("XW", "US", "GB")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _parse_time(value: Any) -> datetime | None:
    """An ISO timestamp from the agent, or None."""
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def completed_attempt(acq: Acquisition) -> GrabAttempt | None:
    for attempt in sorted(acq.grab_attempts, key=lambda a: a.id, reverse=True):
        if attempt.outcome == GrabOutcome.COMPLETED and attempt.completed_path:
            return attempt
    return None


@dataclass
class DownloadShape:
    """What the downloaded files look like, from the torrent Hermes kept: the number a
    release's track list must agree with, how the tracks split across directories (one
    per disc in a multi-disc rip), and the medium when it can be told."""

    track_count: int | None = None
    layout: list[int] = field(default_factory=list)
    media: str | None = None  # "CD", "WEB", ... as the title parser names them

    def as_dict(self) -> dict[str, Any]:
        return {"audio_files": self.track_count, "layout": self.layout, "media": self.media}


# The title parser's media names against MusicBrainz medium formats. A format matches a
# name exactly or as that name with a parenthesised layer: "Hybrid SACD (CD layer)" is a
# "Hybrid SACD", "SACD (2 channels)" an "SACD" (the other layers are not counted; see
# musicbrainz.IGNORED_MEDIA).
_MEDIA_FORMATS = {
    "CD": ("CD", "Enhanced CD", "HDCD", "Copy Control CD", "SACD", "Hybrid SACD"),
    "WEB": ("Digital Media",),
    "Vinyl": ('12" Vinyl', '7" Vinyl', '10" Vinyl', "Vinyl"),
    "SACD": ("SACD", "Hybrid SACD"),
    "DVD": ("DVD", "DVD-Audio", "DVD-Video"),
    "Blu-Ray": ("Blu-ray",),
}


def _format_is(fmt: str, names: Sequence[str]) -> bool:
    return any(fmt == name or fmt.startswith(f"{name} (") for name in names)


def pick_release(
    rg: ReleaseGroup, hint_year: int | None, shape: DownloadShape | None = None
) -> str | None:
    """The best release for the files, or None when the group lists none."""
    ranked = rank_releases(rg, hint_year, shape)
    return ranked[0] if ranked else None


def rank_releases(
    rg: ReleaseGroup, hint_year: int | None, shape: DownloadShape | None = None
) -> list[str]:
    """The release beets should be told about. beets in quiet mode skips anything but a
    strong match against the release it is given, so the choice follows the files: official;
    the download's track count (a group can hold a 9-track "Ghosts I" beside the 36-track
    album); the same disc layout (two directories of 18 is a two-CD release, not the single
    36-track download, which beets scores as a track-order mismatch); the same medium (a
    rip with a log and cue sheet is a CD, not the digital release); then the year, a
    worldwide/major country, and a plain release over a disambiguated variant; last the
    earlier release date (an undated release after every dated one) and the release id,
    so the order MusicBrainz lists releases in never decides."""
    key = _release_key(hint_year, shape)
    return [str(r.id) for r in sorted(rg.releases, key=key)]


ReleaseKey = tuple[int, int, int, int, int, int, int, int, str, str]


def _release_key(
    hint_year: int | None, shape: DownloadShape | None
) -> Callable[[object], ReleaseKey]:
    """rank_releases' sort key: the last two entries (release date, id) only break ties."""
    shape = shape or DownloadShape()
    wanted_formats = _MEDIA_FORMATS.get(shape.media or "", ())

    def key(r: object) -> ReleaseKey:
        status_ok = 0 if getattr(r, "status", None) == "Official" else 1
        count = getattr(r, "track_count", None)
        tracks_ok = (
            0 if shape.track_count is None or count is None or count == shape.track_count else 1
        )
        media_counts = list(getattr(r, "media_track_counts", None) or [])
        layout_ok = (
            0 if len(shape.layout) < 2 or not media_counts or media_counts == shape.layout else 1
        )
        # Discs beets would number with gaps (SACD layers between them) are imported only
        # by hand (choose_search_id), so a sibling numbered 1..n goes first.
        numbered_ok = 1 if getattr(r, "disc_gaps", None) else 0
        formats = getattr(r, "formats", None) or []
        media_ok = (
            0
            if not wanted_formats
            or not formats
            or any(_format_is(f, wanted_formats) for f in formats)
            else 1
        )
        year = getattr(r, "date", None) or ""
        year_ok = 0 if hint_year and year[:4] == str(hint_year) else 1
        country = getattr(r, "country", None) or ""
        country_rank = PREFERRED_COUNTRIES.index(country) if country in PREFERRED_COUNTRIES else 9
        plain = 0 if not getattr(r, "disambiguation", None) else 1
        dated = getattr(r, "date", None) or "~"  # "~" sorts after every digit
        return (
            status_ok,
            tracks_ok,
            layout_ok,
            numbered_ok,
            media_ok,
            year_ok,
            country_rank,
            plain,
            dated,
            str(getattr(r, "id", "")),
        )

    return key


# How many ranked releases whose listed track count fits are looked up before settling on
# the first: each is one MusicBrainz request at 1 req/s.
VERIFY_RELEASES = 4


def download_shape(attempt: GrabAttempt, parsed_media: str | None) -> DownloadShape:
    """The files' shape as recorded at submit time (Hermes keeps no torrent file). The
    media comes from the release title when the tracker names it, else from the files."""
    recorded = attempt.download_shape or {}
    media = parsed_media or ("CD" if recorded.get("cd_rip") else None)
    return DownloadShape(
        track_count=recorded.get("audio_files") or None,
        layout=list(recorded.get("layout") or []),
        media=media,
    )


@dataclass
class ReleaseChoice:
    """The release an import is pinned to, and how it was chosen: ``named`` (a human named
    it), ``verified`` (beets counts the files' tracks on it), ``ranked`` (first by rank,
    with no track count to verify against) or ``unverified`` (no candidate's count as beets
    makes it was the files'; the first by rank). ``tied`` counts the group's releases equal
    to it on every ranking key but the release date and id: how often the choice among
    siblings came down to the tie-break (docs/matching-plan.md 4.1)."""

    mbid: str
    by: str
    releases: int = 0
    tied: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"release": self.mbid, "by": self.by, "releases": self.releases, "tied": self.tied}


class NoSafeRelease(Exception):
    """The release the files fit would be imported wrongly; the import goes to review
    with this message."""


async def choose_search_id(
    ctx: Context, target: AlbumTarget, hint_year: int | None, shape: DownloadShape | None = None
) -> str | None:
    """The release to pin the import to (``choose_release_for``'s, without the how)."""
    choice = await choose_release_for(ctx, target, hint_year, shape)
    return choice.mbid if choice else None


async def choose_release_for(
    ctx: Context, target: AlbumTarget, hint_year: int | None, shape: DownloadShape | None = None
) -> ReleaseChoice | None:
    """The release to pin the import to, or None when the group has no release to pick.
    Raises ``httpx.HTTPError`` and ``NotFound`` from MusicBrainz: an import is never run
    unpinned for want of an answer (the caller waits, or asks a human). Raises
    ``NoSafeRelease`` when the release chosen has its discs out of place once the SACD
    layers are left out: beets would tag them, e.g., discs 1 and 3 of 4."""
    if target.preferred_release_mbid:
        return ReleaseChoice(target.preferred_release_mbid, "named")
    rg = await ctx.musicbrainz.release_group(target.release_group_mbid)
    year = hint_year or target.first_release_year
    ranked = rank_releases(rg, year, shape)
    if not ranked:
        return None
    key = _release_key(year, shape)
    keys = {str(r.id): key(r)[:-2] for r in rg.releases}

    def choice(mbid: str, by: str) -> ReleaseChoice:
        tied = sum(1 for k in keys.values() if k == keys[mbid])
        return ReleaseChoice(mbid, by, releases=len(ranked), tied=tied)

    wanted = shape.track_count if shape else None
    if wanted is None:
        return choice(ranked[0], "ranked")
    # The group's release list counts only a medium's numbered tracks, but beets also
    # matches a hidden track in the pregap: a 13-track US CD with one is 14 to beets, a
    # 13-file rip of it is "missing tracks", and `max_rec` makes quiet mode skip it. Count
    # the way beets does before pinning, on the few best candidates that could fit.
    listed = {str(r.id): r.track_count for r in rg.releases}
    chosen, by = ranked[0], "unverified"
    for mbid in [m for m in ranked if listed.get(m) in (None, wanted)][:VERIFY_RELEASES]:
        if await ctx.musicbrainz.release_beets_track_count(mbid) == wanted:
            chosen, by = mbid, "verified"
            break
    gaps = next((r.disc_gaps for r in rg.releases if str(r.id) == chosen), [])
    if gaps:
        numbers = ", ".join(str(n) for n in gaps)
        raise NoSafeRelease(
            f"release {chosen} lists SACD layers between its discs, so beets would number "
            f"them {numbers}; import it by hand"
        )
    return choice(chosen, by)


def _pinned_group(acq: Acquisition) -> str | None:
    """The release group the running import was pinned to, from its IMPORTING event."""
    for event in reversed(acq.events):
        if event.data.get("to") == S.IMPORTING:
            return event.data.get("release_group_mbid") or None
    return None


def _note_once(session: Session, acq: Acquisition, message: str, level: str = "warning") -> None:
    """Add an event unless the last one already says the same thing (poll loops)."""
    if acq.events and acq.events[-1].message == message:
        return
    session.add(Event(acquisition=acq, level=level, message=message))


async def _identify_browser_add(
    session: Session, ctx: Context, acq: Acquisition, attempt: GrabAttempt, beets_path: str
) -> tuple[AlbumTarget | None, str] | None:
    """The album to pin a browser add's import to (None: beets decides), and how it was
    found; or None when the import must wait or a human must decide (noted on the row)."""
    session.commit()  # no write lock across the agent and MusicBrainz calls
    name = attempt.torrent_name or ""
    chosen = acq.signal.requested_mbid if acq.signal else None
    try:
        if chosen:
            found = await chosen_release(ctx, chosen)
        else:
            found = await identify(ctx, name, beets_path)
    except NotFound:
        message = (
            f"the release chosen by hand ({chosen}) is no longer in MusicBrainz (merged or "
            "deleted?); choose another"
        )
        if acq.state == S.READY_FOR_BEETS:
            transition(session, acq, S.IMPORT_NEEDS_REVIEW, message, level="warning")
        else:
            _note_once(session, acq, message)
        session.commit()
        return None
    except httpx.HTTPError as exc:
        _note_once(
            session,
            acq,
            f"cannot identify the album yet ({type(exc).__name__} from the beets agent or "
            "MusicBrainz); the import waits",
        )
        session.commit()
        return None
    rg = found.release_group
    if rg is None:
        _note_once(session, acq, f"album not identified ({found.how}); beets decides", level="info")
        session.commit()
        return None, found.how
    target = upsert_target(session, rg, found.release_mbid)
    session.info[NEW_TARGET] = True
    outcome, other = claim(session, acq, target, found.how, utcnow())
    album = f"{rg.artist_name} - {rg.title}"
    if outcome == "claimed":
        _note_once(session, acq, f"identified as {album} by {found.how}", level="info")
        session.commit()
        return target, found.how
    assert other is not None
    if outcome == "wait":
        _note_once(
            session,
            acq,
            f"identified as {album}; acquisition #{other.id} for it is {other.state} and may "
            "be mid-search or mid-submit, so the import waits a tick",
            level="info",
        )
        session.commit()
        return None
    session.refresh(acq, attribute_names=["state"])
    if acq.state == S.READY_FOR_BEETS:
        transition(
            session,
            acq,
            S.IMPORT_NEEDS_REVIEW,
            f"identified as {album} by {found.how}, but acquisition #{other.id} is already "
            f"{other.state} for it; retry to import this copy anyway, or cancel it",
            data={"rival": other.id, "release_group_mbid": rg.id},
            level="warning",
        )
        session.commit()
        return None
    # A human's retry from review: import this copy; the target joins once it is imported.
    return target, found.how


async def start_import(session: Session, ctx: Context, acq: Acquisition) -> Acquisition:
    if acq.state not in (S.READY_FOR_BEETS, S.IMPORT_NEEDS_REVIEW):
        raise ValueError(f"cannot import from state {acq.state}")
    attempt = completed_attempt(acq)
    target = acq.album_target
    browser = acq.origin == Origin.BROWSER
    if attempt is None or (target is None and not browser):
        transition(session, acq, S.FAILED, "no completed download to import")
        session.commit()
        return acq

    health = await ctx.beets.health()
    if not health.ok:
        _note_once(session, acq, f"beets agent not ready: {health.detail}")
        session.commit()
        return acq

    beets_path = ctx.policy.paths.to_beets(attempt.completed_path or "")
    hint_year = None
    parsed_media = None
    candidate = next((c for c in acq.candidates if c.id == attempt.candidate_id), None)
    if candidate:
        parsed = candidate.parsed_quality.get("parsed") or {}
        # A remaster's files are the remaster: steer beets to that release, not the original.
        hint_year = parsed.get("remaster_year") or parsed.get("year")
        parsed_media = parsed.get("media")
    shape = download_shape(attempt, parsed_media)
    # A browser add's album is identified now, from its files (services.identify). It may
    # import past a busy rival on a human's retry, holding the target only once imported.
    pin = target
    identified_by: str | None = None
    if browser and target is None:
        decided = await _identify_browser_add(session, ctx, acq, attempt, beets_path)
        if decided is None:
            return acq
        pin, identified_by = decided
        target = acq.album_target
    search_id: str | None = None
    release_choice: ReleaseChoice | None = None
    # Without a pinned release beets would search, and the import overlay (which drops the
    # fields that order candidates) would not apply: a MusicBrainz outage waits for the
    # next tick instead, and a group with nothing to pick goes to a human. The exception is
    # a browser add nothing identified: beets decides, under the safety overlay alone.
    if pin is not None:
        try:
            release_choice = await choose_release_for(ctx, pin, hint_year, shape)
            search_id = release_choice.mbid if release_choice else None
        except httpx.HTTPError as exc:
            _note_once(
                session,
                acq,
                f"MusicBrainz unavailable ({type(exc).__name__}); the import waits until it "
                "can pin the release",
            )
            session.commit()
            return acq
        except NotFound:
            search_id = None
        except NoSafeRelease as exc:
            session.refresh(acq, attribute_names=["state"])
            if acq.state == S.READY_FOR_BEETS:
                transition(session, acq, S.IMPORT_NEEDS_REVIEW, str(exc), level="warning")
            else:
                _note_once(session, acq, str(exc))
            session.commit()
            return acq
    if pin is not None and search_id is None:
        message = (
            f"no release to pin in MusicBrainz release group {pin.release_group_mbid} "
            "(merged or emptied?); import by hand"
        )
        session.refresh(acq, attribute_names=["state"])
        if acq.state == S.READY_FOR_BEETS:
            transition(session, acq, S.IMPORT_NEEDS_REVIEW, message, level="warning")
        else:
            _note_once(session, acq, message)
        session.commit()
        return acq

    # Another actor may have started this import while we were talking to MusicBrainz.
    session.refresh(acq, attribute_names=["state"])
    if acq.state not in (S.READY_FOR_BEETS, S.IMPORT_NEEDS_REVIEW):
        return acq

    try:
        job_id = await ctx.beets.submit_import(
            beets_path, acq.id, search_id, pin.release_group_mbid if pin else None
        )
    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:300]
        if exc.response.status_code == 409:
            transition(
                session,
                acq,
                S.FAILED,
                f"beets refuses to import: unsafe import config ({body})",
                data={"retryable": True, "beets_path": beets_path},
            )
        elif exc.response.status_code == 404:
            message = f"beets cannot see {beets_path} (check paths.client_root/beets_root)"
            if acq.state == S.IMPORT_NEEDS_REVIEW:
                _note_once(session, acq, message)
            else:
                transition(
                    session,
                    acq,
                    S.IMPORT_NEEDS_REVIEW,
                    message,
                    data={"beets_path": beets_path, "completed_path": attempt.completed_path},
                    level="warning",
                )
        else:
            _note_once(session, acq, f"beets agent error {exc.response.status_code}: {body}")
        session.commit()
        return acq
    except httpx.HTTPError as exc:
        _note_once(session, acq, f"beets agent unreachable: {exc}")
        session.commit()
        return acq

    session.refresh(acq, attribute_names=["state"])
    if acq.state not in (S.READY_FOR_BEETS, S.IMPORT_NEEDS_REVIEW):
        session.add(
            Event(
                acquisition=acq,
                level="warning",
                message=f"beets job {job_id} started but the acquisition is already {acq.state}",
            )
        )
        session.commit()
        return acq

    attempt.import_job_id = job_id
    attempt.import_started_at = utcnow()
    transition(
        session,
        acq,
        S.IMPORTING,
        f"beets import started (job {job_id}) for {beets_path}"
        + (f" with release {search_id}" if search_id else " without a release hint"),
        data={
            "job_id": job_id,
            "beets_path": beets_path,
            "search_id": search_id,
            # The group the import is pinned to, when the acquisition does not hold it (a
            # browser add imported past a busy rival): poll_import checks against it.
            "release_group_mbid": pin.release_group_mbid if pin else None,
            "identified_by": identified_by,
            "release_choice": release_choice.as_dict() if release_choice else None,
            **shape.as_dict(),
        },
    )
    session.commit()
    return acq


async def poll_import(
    session: Session, ctx: Context, acq: Acquisition, now: datetime
) -> Acquisition:
    attempt = completed_attempt(acq)
    if attempt is None or not attempt.import_job_id:
        transition(session, acq, S.IMPORT_NEEDS_REVIEW, "importing but no job is recorded")
        session.commit()
        return acq
    try:
        job = await ctx.beets.job(attempt.import_job_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            transition(
                session,
                acq,
                S.IMPORT_NEEDS_REVIEW,
                f"beets agent no longer knows job {attempt.import_job_id} (agent restarted?)",
                level="warning",
            )
            session.commit()
        return acq
    except httpx.HTTPError:
        return acq  # transient; next tick

    if job.get("status") != "finished":
        if job.get("status") == "queued":
            # Waiting behind other imports on the agent's single worker: not running yet,
            # so not late. The agent's own subprocess timeout bounds each job it runs.
            return acq
        started = _aware(
            _parse_time(job.get("started_at"))
            or attempt.import_started_at
            or attempt.completed_at
            or attempt.added_at
        )
        timeout = timedelta(seconds=ctx.policy.beets.import_timeout_seconds)
        if _aware(now) - started > timeout:
            transition(
                session,
                acq,
                S.IMPORT_NEEDS_REVIEW,
                f"beets import still running after {timeout}; check the agent",
                data={"job_id": attempt.import_job_id},
                level="warning",
            )
            session.commit()
        return acq

    try:
        albums = await ctx.beets.albums_for_acquisition(acq.id)
    except httpx.HTTPError:
        return acq  # the library is busy (an import committing) or the agent is away
    evidence = {
        "job_id": attempt.import_job_id,
        "exit_code": job.get("exit_code"),
        "error": job.get("error"),
        "log_tail": job.get("log_tail", [])[-20:],
        "import_log_tail": job.get("import_log_tail", [])[-20:],
        # beets' score per task (an agent older than 0.15.3 sends none)
        "match": job.get("match"),
    }
    said = match_report.lines(job.get("match"))
    # The agent refused before running beets: the files' own MusicBrainz tags name another
    # album, so nothing was imported and there is no library entry to check.
    if job.get("refused"):
        transition(
            session,
            acq,
            S.IMPORT_NEEDS_REVIEW,
            f"beets import refused: {job.get('error')}; if these are the right files, "
            "import them by hand",
            data=evidence,
            level="warning",
        )
        session.commit()
        return acq
    # beets adds the album to its database (with our --set field) before it copies the
    # files, so an interrupted or failed import can leave a library entry that points at
    # the seeded files. Never call that done.
    if job.get("error") or job.get("exit_code") not in (0,):
        transition(
            session,
            acq,
            S.IMPORT_NEEDS_REVIEW,
            f"beets import did not finish cleanly (exit {job.get('exit_code')}, "
            f"{job.get('error') or 'no error text'}); check the library entry",
            data=evidence,
            level="warning",
        )
        session.commit()
        return acq
    if not albums:
        transition(
            session,
            acq,
            S.IMPORT_NEEDS_REVIEW,
            _nothing_imported(job, said),
            data=evidence,
            level="warning",
        )
        session.commit()
        return acq
    # The import was pinned to a release in the target's group, so an album from another
    # group means beets did not import what was asked (a hand import of the wrong album,
    # or a free search). Say so rather than mark the album owned.
    target = acq.album_target
    wanted_group = target.release_group_mbid if target is not None else _pinned_group(acq)
    foreign = [
        a
        for a in albums
        if wanted_group and a.mb_releasegroupid and a.mb_releasegroupid != wanted_group
    ]
    if foreign:
        transition(
            session,
            acq,
            S.IMPORT_NEEDS_REVIEW,
            f"beets imported {foreign[0].albumartist} - {foreign[0].album} from release group "
            f"{foreign[0].mb_releasegroupid}, not the target's {wanted_group}",
            data={**evidence, "mb_albumid": foreign[0].mb_albumid},
            level="warning",
        )
        session.commit()
        return acq
    library_root = ctx.policy.beets.library_root.rstrip("/")
    outside = [a.path for a in albums if not (a.path or "").startswith(library_root + "/")]
    if outside:
        transition(
            session,
            acq,
            S.IMPORT_NEEDS_REVIEW,
            f"beets library entry points outside {library_root}: {outside[0]} "
            + (
                "(a relative path: the beets agent is older than this beets and did not "
                "bind the music directory; update beets-hermes)"
                if not (outside[0] or "").startswith("/")
                else "(interrupted copy?); do not touch the seeded files"
            ),
            data={**evidence, "paths": outside},
            level="warning",
        )
        session.commit()
        return acq

    joining: AlbumTarget | None = None
    if target is None and acq.origin == Origin.BROWSER:
        # beets chose the album (unpinned), or a human imported past a busy rival: the
        # target is the group beets imported, once it is one group.
        groups = {a.mb_releasegroupid for a in albums if a.mb_releasegroupid}
        if len(groups) == 1:
            try:
                rg = await ctx.musicbrainz.release_group(groups.pop())
            except httpx.HTTPError:
                return acq  # MusicBrainz is away; the job's result keeps until next tick
            except NotFound:
                rg = None
            if rg is not None:
                target = joining = upsert_target(session, rg, None)
                session.info[NEW_TARGET] = True
                settle_after_import(session, acq, target)
        elif len(groups) > 1:
            session.add(
                Event(
                    acquisition=acq,
                    level="warning",
                    message=f"beets imported albums from {len(groups)} release groups; "
                    "no album is recorded for this acquisition",
                )
            )
    if target is not None:
        target.library_status = LibraryStatus.OWNED
        target.library_checked_at = now
    summary = [
        {
            "album": f"{a.albumartist} - {a.album}",
            "path": a.path,
            "items": a.quality.items,
            "formats": a.quality.formats,
            "mb_albumid": a.mb_albumid,
        }
        for a in albums
    ]
    # A browser add joins its target in the same UPDATE that makes it IMPORTED (terminal):
    # flushed alone, the target would collide with a rival still active for the album.
    with session.no_autoflush:
        if joining is not None:
            acq.album_target = joining
            if acq.signal is not None:
                acq.signal.album_target = joining
        transition(
            session,
            acq,
            S.IMPORTED,
            f"imported: {summary[0]['album']} ({summary[0]['items']} items) at "
            f"{summary[0]['path']}" + "".join(f"; {line}" for line in said),
            data={"job_id": attempt.import_job_id, "albums": summary, "match": job.get("match")},
        )
    session.commit()

    # Hermes imports run with -I and never record themselves in beets' incremental history;
    # record the folder now so the user's own `beet import` over the downloads directory
    # skips it instead of stopping at a duplicate prompt. Best effort: the import is done.
    beets_path = ctx.policy.paths.to_beets(attempt.completed_path or "")
    try:
        recorded = await ctx.beets.mark_imported(beets_path)
        session.add(
            Event(
                acquisition=acq,
                message=f"recorded in beets' incremental history ({recorded} folder group(s))",
                data={"beets_path": beets_path, "recorded": recorded},
            )
        )
    except httpx.HTTPError as exc:
        session.add(
            Event(
                acquisition=acq,
                level="warning",
                message=f"could not record {beets_path} in beets' incremental history: "
                f"{type(exc).__name__}; a manual `beet import` will meet it as a duplicate",
            )
        )
    session.commit()

    if _scan_wanted(ctx):
        if ctx.navidrome_scan_owed is None:
            ctx.navidrome_scan_owed = _owed_before_this_process(session)
        ctx.navidrome_scan_owed.append(acq.id)
    return acq


def _nothing_imported(job: dict[str, Any], said: list[str]) -> str:
    """Why a finished import left no album, as far as the job says."""
    head = "beets finished but no album carries this acquisition"
    if match_report.duplicate_skipped(job.get("import_log_tail") or []):
        # beets chose before it looked for duplicates: an "apply" may have ended here.
        return f"{head}: skipped as a duplicate of an album already in the library"
    if "match" not in job:
        return f"{head} (quiet mode probably skipped it; the beets agent predates match reports)"
    if not said:
        return f"{head}, and beets recorded no choice (check the job's log)"
    if match_report.applied(job.get("match")) and len(said) == 1:
        return f"{head}, though beets chose to apply it ({said[0]}); check the import log"
    return f"{head}: " + "; ".join(said)


# A Navidrome scan that reports "scanning" for longer than this (a scanner wedged on a read)
# no longer holds imports: they go ahead, each with a note, rather than wait forever.
SCAN_HOLD_LIMIT = timedelta(hours=2)


def _scan_wanted(ctx: Context) -> bool:
    return ctx.navidrome is not None and ctx.policy.navidrome.trigger_scan


def _owed_before_this_process(session: Session) -> list[int]:
    """Imports verified before this process started that no scan request followed (Hermes
    restarted between the import and the drain): they are owed a scan too."""
    last_scan = session.scalar(
        select(Event.at).where(Event.message.like(f"{SCAN_REQUESTED}%")).order_by(Event.at.desc())
    )
    query = select(Acquisition.id).where(Acquisition.state == S.IMPORTED)
    if last_scan is not None:
        query = query.where(Acquisition.updated_at > last_scan)
    return list(session.scalars(query.order_by(Acquisition.id)))


async def navidrome_scanning(
    session: Session, ctx: Context, waiting: Sequence[Acquisition]
) -> bool:
    """Whether a Navidrome scan is running, in which case ``waiting`` (ready to import) are
    left for the next tick with a note. Navidrome being unreachable never holds an import:
    it is optional, and its health check says so."""
    if not _scan_wanted(ctx) or not waiting:
        ctx.navidrome_scanning_since = None  # nothing held, so no hold to time
        return False
    assert ctx.navidrome is not None
    try:
        status = await ctx.navidrome.scan_status()
    except (httpx.HTTPError, NavidromeError) as exc:
        log.warning("navidrome scan status unavailable (%s); not holding imports", exc)
        return False
    if not status.get("scanning"):
        ctx.navidrome_scanning_since = None
        return False
    now = utcnow()
    since = ctx.navidrome_scanning_since = ctx.navidrome_scanning_since or now
    if _aware(now) - _aware(since) > SCAN_HOLD_LIMIT:
        for acq in waiting:
            _note_once(
                session,
                acq,
                f"Navidrome has reported a scan for over {SCAN_HOLD_LIMIT}; importing anyway "
                "(a stuck scanner?); if this album shows up split, run a full scan",
            )
        session.commit()
        return False
    for acq in waiting:
        _note_once(
            session,
            acq,
            "Navidrome is scanning the library; the import waits so the scan cannot read "
            "half-written files",
            level="info",
        )
    session.commit()
    return True


async def request_scan_if_idle(session: Session, ctx: Context) -> str | None:
    """Ask Navidrome for one scan covering every import since the last request, but only
    when nothing is importing. Returns what happened, for the tick's counts."""
    if not _scan_wanted(ctx):
        ctx.navidrome_scan_owed = []
        return None
    if ctx.navidrome_scan_owed is None:
        ctx.navidrome_scan_owed = _owed_before_this_process(session)
    owed = ctx.navidrome_scan_owed
    if not owed:
        return None
    importing = session.scalar(
        select(Acquisition.id).where(Acquisition.state == S.IMPORTING).limit(1)
    )
    if importing is not None:
        return "scan_deferred"
    assert ctx.navidrome is not None
    rows = session.scalars(select(Acquisition).where(Acquisition.id.in_(owed))).all()
    try:
        status = await ctx.navidrome.start_scan()
    except (httpx.HTTPError, NavidromeError) as exc:
        # One warning per import, not one per tick: the nightly scan picks the albums up.
        for acq in rows:
            session.add(
                Event(
                    acquisition=acq,
                    level="warning",
                    message=f"Navidrome scan request failed: {exc}",
                )
            )
        session.commit()
        ctx.navidrome_scan_owed = []
        return "scan_failed"
    message = SCAN_REQUESTED + (f" for {len(owed)} imports" if len(owed) > 1 else "")
    for acq in rows:
        session.add(Event(acquisition=acq, message=message, data=status))
    session.commit()
    ctx.navidrome_scan_owed = []
    return "scan_requested"


_MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def can_choose_release(acq: Acquisition) -> bool:
    """A browser add in review that never learned its album: a human may name the release."""
    return (
        acq.origin == Origin.BROWSER
        and acq.state == S.IMPORT_NEEDS_REVIEW
        and acq.album_target_id is None
        and acq.signal is not None
    )


def release_mbid_from(text: str) -> str:
    """The release MBID in a MusicBrainz release link or a bare id. Raises ``ValueError``
    for anything else, a release-group link included: a group is not one tracklist."""
    text = text.strip()
    found = _MBID.search(text)
    if "release-group" in text:
        raise ValueError("that is a release group; paste a link to one release")
    if found is None or ("musicbrainz.org" in text and "/release/" not in text):
        raise ValueError("paste a MusicBrainz release link or release MBID")
    return found.group(0).lower()


async def choose_release(
    session: Session, ctx: Context, acq: Acquisition, text: str
) -> Acquisition:
    """A human names the MusicBrainz release a browser add is (one MusicBrainz search could
    not find, often because it was added minutes ago and is not indexed yet). Looked up by
    id and checked against the download's track count before anything changes; then kept
    on the signal (a later retry uses it too) and the import retried, pinned to it. Raises
    ``ValueError`` with the reason when nothing changed."""
    if not can_choose_release(acq):
        raise ValueError("only a browser add in import review with no album takes a release")
    mbid = release_mbid_from(text)
    try:
        release = await ctx.musicbrainz.release(mbid)
        tracks = await ctx.musicbrainz.release_beets_track_count(mbid)
    except NotFound as exc:
        raise ValueError(f"MusicBrainz has no release {mbid}") from exc
    except httpx.HTTPError as exc:
        raise ValueError(
            f"MusicBrainz did not answer ({type(exc).__name__}); try again in a moment"
        ) from exc
    credit = "".join(f"{c.name}{c.joinphrase}" for c in release.artist_credits)
    album = f"{credit or release.release_group.artist_name} - {release.title}"
    attempt = completed_attempt(acq)
    files = (attempt.download_shape or {}).get("audio_files") if attempt else None
    if files and tracks != files:
        raise ValueError(f"{album} has {tracks} tracks; the download has {files} audio files")
    assert acq.signal is not None
    acq.signal.requested_mbid = mbid
    session.add(
        Event(
            acquisition=acq,
            level="info",
            message=f"release chosen by hand: {album} ({mbid}, {tracks} tracks)",
            data={"release_mbid": mbid},
        )
    )
    session.commit()
    return await retry_import(session, ctx, acq)


async def retry_import(session: Session, ctx: Context, acq: Acquisition) -> Acquisition:
    """From IMPORT_NEEDS_REVIEW, or FAILED with a completed download, try again. A human's
    retry starts beets outside the tick, so it meets the same gate: not under a scan."""
    async with _lock:
        if await navidrome_scanning(session, ctx, [acq]):
            raise ValueError("Navidrome is scanning the library; retry once it has finished")
        if acq.state == S.FAILED and completed_attempt(acq) is not None:
            transition(session, acq, S.READY_FOR_BEETS, "retrying import")
            session.commit()
        return await start_import(session, ctx, acq)


async def _guarded(session: Session, acq: Acquisition, work: Awaitable[Acquisition]) -> bool:
    """Run one row's step; an unexpected error is noted on that row and the tick goes on,
    so one bad row cannot stop every other import, tick after tick."""
    try:
        await work
        return True
    except Exception as exc:  # noqa: BLE001 - per-row isolation
        log.exception("import step failed for acquisition %s", acq.id)
        session.rollback()
        try:
            _note_once(session, acq, f"import step failed: {type(exc).__name__}: {exc}"[:500])
            session.commit()
        except Exception:  # noqa: BLE001 - the database itself may be the problem
            session.rollback()
        return False


# Set on the session when a browser add learns its album during the tick: the tick then
# reports ``new_targets`` and the app runs the art job at once, since a browser row has no
# target (and so no art) until its import, which can finish within a minute.
NEW_TARGET = "hermes.importer.new_target"


async def tick(session: Session, ctx: Context, now: datetime | None = None) -> dict[str, int]:
    """Start imports for downloads that are ready; poll the ones in progress; when the queue
    has drained, ask Navidrome to scan."""
    async with _lock:
        return await _tick(session, ctx, now or utcnow())


async def _tick(session: Session, ctx: Context, now: datetime) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    # Poll what was already running before starting new jobs, so a job started this tick is
    # first looked at next tick (the agent runs them one at a time anyway).
    importing = session.scalars(
        select(Acquisition).where(Acquisition.state == S.IMPORTING).order_by(Acquisition.id)
    ).all()
    for acq in importing:
        if await _guarded(session, acq, poll_import(session, ctx, acq, now)):
            counts["polled"] += 1
    ready = session.scalars(
        select(Acquisition).where(Acquisition.state == S.READY_FOR_BEETS).order_by(Acquisition.id)
    ).all()
    if await navidrome_scanning(session, ctx, ready):
        counts["waiting_for_scan"] = len(ready)
    else:
        for acq in ready:
            if await _guarded(session, acq, start_import(session, ctx, acq)):
                counts["started" if acq.state == S.IMPORTING else "not_started"] += 1
            else:
                counts["errors"] += 1
    # Last, after this tick's starts: the scan goes out only when nothing is importing.
    outcome = await request_scan_if_idle(session, ctx)
    if outcome:
        counts[outcome] += 1
    if session.info.pop(NEW_TARGET, False):
        counts["new_targets"] += 1
    return dict(counts)
