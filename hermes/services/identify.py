"""Which album a browser add is, decided when its download is done (docs/plan.md, 2026-12-12).

A browser add (origin ``browser``, taken over from the inbox by ``services.inbox``) arrives
with no album: a human picked the torrent on a tracker page. The importer asks here before
importing it, best evidence first:

0. a release the human chose from review (``Signal.requested_mbid``, looked up by id, so a
   release added to MusicBrainz minutes ago works before its search index has it);
1. the files' own MusicBrainz release-group tags, read by the agent, when every tagged file
   names the same group;
2. the album artist and album the files' tags claim, resolved by name;
3. the torrent's name, split as a listing title and resolved by name;
4. the album tag, then the name's album, with one trailing edition group removed
   ("Head Hunters (2016 AP)" as "Head Hunters"; docs/matching-plan.md 4.5), the removed
   text kept as edition text for the release choice;

and failing all four, beets decides (an unpinned import). Name resolution runs with the
type policy off: the human chose this release, so a live album or a single is valid.
MusicBrainz or the agent being unreachable raises ``httpx.HTTPError``: the caller waits,
never imports unpinned for want of an answer.

``claim`` then settles the one-acquisition-per-album rule once, at import: another active
acquisition for the album that has not reached the torrent client gives way to the browser
add, which is complete; one with a download of its own needs a human.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy.orm import Session

from hermes.config import ResolutionPolicy
from hermes.domain.models import Acquisition, AlbumTarget, Event, ResolutionStatus
from hermes.domain.state import AcquisitionState as S
from hermes.domain.state import can_transition, transition
from hermes.integrations.beets import FileTags
from hermes.integrations.musicbrainz import NotFound, ReleaseGroup
from hermes.services.context import Context
from hermes.services.matching import is_variant
from hermes.services.requests import _active_acquisition
from hermes.services.resolution import resolve_by_name
from hermes.services.title_parser import parse_title

# MusicBrainz's secondary types: name resolution for a browser add accepts every one.
ALL_SECONDARY_TYPES = [
    "Compilation",
    "Soundtrack",
    "Spokenword",
    "Interview",
    "Audiobook",
    "Audio drama",
    "Live",
    "Remix",
    "DJ-mix",
    "Mixtape/Street",
    "Demo",
    "Field recording",
]

# Another acquisition changed this recently, or was approved this recently: a search, an
# approval's submit or a stall's fallback may be talking to Prowlarr or the client right
# now, and cancelling it under them would leave an untracked download. Wait a tick.
SETTLE = timedelta(minutes=10)

# States in which another acquisition has a download of its own (running, done, importing).
_BUSY = frozenset({S.SUBMITTED, S.DOWNLOADING, S.READY_FOR_BEETS, S.IMPORTING})


@dataclass
class Identified:
    release_group: ReleaseGroup | None  # None: nothing confident, beets decides
    how: str
    release_mbid: str | None = None  # the one release to pin, when the human named it
    edition: tuple[str, str] | None = None  # (text the retry removed, where it was)


# One trailing group, and what precedes it: any bracket, or parentheses only.
_TRAILING = {
    "()[]{}": re.compile(
        r"^(?P<head>.*\S)\s*(?:\((?P<p>[^()]*)\)|\[(?P<b>[^\[\]]*)\]|\{(?P<c>[^{}]*)\})$"
    ),
    "()": re.compile(r"^(?P<head>.*\S)\s*\((?P<p>[^()]*)\)$"),
}
# A volume or part is the album's own name, not an edition: "(Vol. 2)", "[Part II]".
_NUMBERED = re.compile(
    r"\b(?:vol(?:ume)?|part|pt|chapter|book|episode|act)\b\.?\s*(?:\d+|[ivxlc]+|one|two|three)\b",
    re.IGNORECASE,
)


_BARE_NUMBER = re.compile(r"\d{1,3}|[ivxlc]+", re.IGNORECASE)  # "(II)", "(2)"; a year is edition


def peel_group(album: str, brackets: str = "()[]{}") -> tuple[str, str] | None:
    """(the album without its trailing group, the group's text), or None when there is no
    such group or it is part of the album: a different recording ("(Live)") or a volume
    or part ("(Vol. 2)")."""
    m = _TRAILING[brackets].match(album.strip())
    if m is None:
        return None
    found = m.groupdict(default="")
    text = (found.get("p") or found.get("b") or found.get("c") or "").strip()
    if not text or is_variant(text) or _NUMBERED.search(text) or _BARE_NUMBER.fullmatch(text):
        return None
    return m.group("head").strip(), text


def browser_resolution(policy: ResolutionPolicy) -> ResolutionPolicy:
    return policy.model_copy(
        update={
            "allow_ep": True,
            "allow_single": True,
            "allow_secondary_types": ALL_SECONDARY_TYPES,
        }
    )


async def _by_name(ctx: Context, artist: str, title: str) -> ReleaseGroup | None:
    resolution = await resolve_by_name(
        ctx.musicbrainz, browser_resolution(ctx.policy.resolution), artist, title
    )
    return resolution.target if resolution.outcome == "resolved" else None


async def chosen_release(ctx: Context, release_mbid: str) -> Identified:
    """The release a human named, with its full group (the target is built from it).
    Raises ``NotFound`` when MusicBrainz no longer has it, ``httpx.HTTPError`` when it
    cannot answer."""
    release = await ctx.musicbrainz.release(release_mbid)
    rg = await ctx.musicbrainz.release_group(release.release_group.id)
    return Identified(rg, f"the release chosen by hand ({release_mbid})", release_mbid)


async def identify(
    ctx: Context, torrent_name: str, beets_path: str, tags: FileTags | None = None
) -> Identified:
    """Raises ``httpx.HTTPError`` when the agent or MusicBrainz cannot answer. ``tags`` is
    the agent's ``/inspect`` answer when the caller has it already."""
    if tags is None:
        tags = await ctx.beets.inspect(beets_path)
    groups = tags.release_group_ids
    if len(groups) == 1:
        ((group, tagged),) = groups.items()
        try:
            tagged_rg = await ctx.musicbrainz.release_group(group)
            return Identified(
                tagged_rg, f"the files' release-group tags ({tagged} of {tags.files} files)"
            )
        except NotFound:
            pass  # merged or deleted since the files were tagged: fall through to names
    reasons = []
    if len(groups) > 1:
        reasons.append(f"the files name {len(groups)} release groups")
    elif not groups:
        reasons.append("no release-group tags")
    claimed = None
    if tags.albums and (len(tags.albums) == 1 or tags.albums[0]["files"] * 2 > tags.files):
        claimed = tags.albums[0]
        rg: ReleaseGroup | None = await _by_name(ctx, str(claimed["artist"]), str(claimed["album"]))
        claim_text = f"{claimed['artist']} - {claimed['album']}"
        if rg is not None:
            return Identified(rg, f"the files' album tags ({claim_text})")
        reasons.append(f"no confident match for the files' album tags ({claim_text})")
    elif tags.albums:
        reasons.append(f"the files' album tags disagree ({len(tags.albums)} albums)")
    else:
        reasons.append("no album tags")
    parsed = parse_title(torrent_name)
    if parsed.artist and parsed.album:
        rg = await _by_name(ctx, parsed.artist, parsed.album)
        if rg is not None:
            return Identified(rg, f"the torrent's name ({parsed.artist} - {parsed.album})")
        reasons.append(
            f"no confident match for the torrent's name ({parsed.artist} - {parsed.album})"
        )
    else:
        reasons.append("the torrent's name is not 'Artist - Album'")
    # Both as written failed: each once more without a trailing edition group (plan 4.5).
    # The name's parse has peeled its [...] and {...} groups already, so only (...) there.
    retries = []
    if claimed is not None:
        retries.append((str(claimed["artist"]), str(claimed["album"]), "()[]{}", "album tag"))
    if parsed.artist and parsed.album:
        retries.append((parsed.artist, parsed.album, "()", "torrent name"))
    for artist, album, brackets, where in retries:
        peeled = peel_group(album, brackets)
        if peeled is None:
            continue
        head, text = peeled
        rg = await _by_name(ctx, artist, head)
        said = f'{artist} - {head}, without "{text}"'
        if rg is not None:
            how = f"the {where} without its edition group ({said})"
            return Identified(rg, how, edition=(text, where))
        reasons.append(f"no confident match for the {where} without its edition group ({said})")
    return Identified(None, "; ".join(reasons))


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _settling(other: Acquisition, now: datetime) -> bool:
    if other.state == S.SEARCHING:
        return True
    recent = now - SETTLE
    approved = _aware(other.approved_at)
    if other.state in (S.CANDIDATES_READY, S.AWAITING_APPROVAL, S.STALLED) and (
        approved is not None and approved > recent
    ):
        return True
    updated = _aware(other.updated_at)
    moving = other.state in (S.CANDIDATES_READY, S.STALLED)
    return moving and updated is not None and updated > recent


Claim = Literal["claimed", "wait", "busy"]


def claim(
    session: Session, acq: Acquisition, target: AlbumTarget, how: str, now: datetime
) -> tuple[Claim, Acquisition | None]:
    """Give ``acq`` the target unless another active acquisition holds it. One that has not
    reached the torrent client (or whose own download beets would not take) is cancelled
    in the browser add's favour; one that is busy with a download is returned as ``busy``;
    one that may be mid-submit is ``wait``. Commits."""
    other = _active_acquisition(session, target)
    if other is not None and other.id != acq.id:
        session.refresh(other)  # act on the database, not on what was read before the awaits
        if other.state in _BUSY:
            return "busy", other
        if _settling(other, _aware(now) or now):
            return "wait", other
        if can_transition(S(other.state), S.CANCELLED):
            transition(
                session,
                other,
                S.CANCELLED,
                f"superseded by browser add #{acq.id}, whose download of this album is done",
                data={"continued_as": acq.id},
            )
            session.flush()  # out of the one-active-per-album index before acq joins it
        else:
            return "busy", other
    acq.album_target = target
    if acq.signal is not None:
        acq.signal.album_target = target
        acq.signal.resolution_status = ResolutionStatus.RESOLVED
        acq.signal.resolution_note = f"identified by {how}"
    session.commit()
    return "claimed", None


def settle_after_import(session: Session, acq: Acquisition, target: AlbumTarget) -> None:
    """After a browser add imported an album it did not hold the target for (beets chose it,
    or a human imported it past a busy rival): an idle rival is cancelled, a busy one is
    told. Does not commit."""
    other = _active_acquisition(session, target)
    if other is None or other.id == acq.id:
        return
    session.refresh(other)
    if other.state not in _BUSY and can_transition(S(other.state), S.CANCELLED):
        transition(
            session,
            other,
            S.CANCELLED,
            f"browser add #{acq.id} imported this album",
            data={"continued_as": acq.id},
        )
    else:
        session.add(
            Event(
                acquisition=other,
                level="warning",
                message=f"browser add #{acq.id} imported this album meanwhile; this one may "
                "end as a duplicate in beets",
            )
        )
