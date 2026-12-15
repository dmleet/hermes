"""Browser adds: torrents a human put in the client's inbox category are taken over, watched,
identified at import, and moved to the instance's category when done (docs/plan.md,
2026-12-12). Against the fake qBittorrent and the fake beets agent."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session

from hermes.api.schemas import requested_label
from hermes.config import Policy
from hermes.domain.models import (
    Acquisition,
    AlbumTarget,
    Candidate,
    Event,
    GrabAttempt,
    Origin,
    Signal,
    utcnow,
)
from hermes.domain.state import AcquisitionState as S
from hermes.integrations.beets import BeetsClient
from hermes.integrations.musicbrainz import DEFAULT_BASE_URL as MB
from hermes.integrations.musicbrainz import MusicBrainzClient
from hermes.integrations.qbittorrent import QbittorrentClient
from hermes.services import importer, inbox, observer
from hermes.services.context import Context
from tests.fakes import FakeBeetsAgent, FakeQbittorrent, browse_from_lookups

pytestmark = pytest.mark.respx(assert_all_called=False)

QBT = "http://qbittorrent.test:8080"
BEETS = "http://beets.test:8338"
POOL = "/downloads/complete/music"
HASH = "ab" * 20
NAME = "Nine Inch Nails - The Slip (2008) [FLAC]"
BEETS_PATH = f"/downloads/music/{NAME}"
SLIP_RG = "5990b23f-6412-3eaf-989c-a4831f4f95f7"
OTHER_RG = "11111111-2222-3333-4444-555555555555"


def _rg(rg_id: str = SLIP_RG, title: str = "The Slip") -> dict[str, Any]:
    return {
        "id": rg_id,
        "title": title,
        "primary-type": "Album",
        "first-release-date": "2008-05-05",
        "artist-credit": [
            {"name": "Nine Inch Nails", "artist": {"id": "x", "name": "Nine Inch Nails"}}
        ],
        "releases": [
            {
                "id": f"rel-{rg_id[:4]}",
                "title": title,
                "status": "Official",
                "date": "2008-05-05",
                "country": "XW",
            }
        ],
    }


def _album(rg_id: str = SLIP_RG) -> dict[str, Any]:
    return {
        "id": 9,
        "mb_albumid": "d3252f73-5a42-4ab7-b20a-4d65debd8b10",
        "mb_releasegroupid": rg_id,
        "albumartist": "Nine Inch Nails",
        "album": "The Slip",
        "year": 2008,
        "path": "/music/Nine Inch Nails/The Slip",
        "quality": {
            "items": 10,
            "formats": ["FLAC"],
            "min_bitdepth": 16,
            "min_samplerate": 44100,
            "lossy_items": 0,
        },
    }


@pytest.fixture
def env(respx_mock: respx.Router, session: Session) -> SimpleNamespace:
    qbt = FakeQbittorrent(respx_mock, QBT)
    qbt.categories = {"music": POOL, "hermes-in": POOL}
    agent = FakeBeetsAgent(respx_mock, BEETS)
    mb_search = respx_mock.get(f"{MB}/release-group/").respond(
        json={"count": 1, "release-groups": [{**_rg(), "score": 100}]}
    )
    respx_mock.get(f"{MB}/release-group/{SLIP_RG}").respond(json=_rg())
    respx_mock.get(f"{MB}/release-group/{OTHER_RG}").respond(json=_rg(OTHER_RG, "Ghosts I-IV"))
    respx_mock.get(url__regex=rf"{MB}/release/[^/?]+").respond(json={"media": []})
    browse_from_lookups(respx_mock, MB)
    policy = Policy.model_validate(
        {
            "dry_run": False,
            "approval": {"timid": False},
            "beets": {"agent_url": BEETS},
            "torrents": {
                "instances": {
                    "all": {
                        "type": "qbittorrent",
                        "url": QBT,
                        "category": "music",
                        "inbox_category": "hermes-in",
                    }
                },
                "default_instance": "all",
                "layout": "flat",
                "pending_root": "/downloads/pending/music",
                "completed_root": POOL,
            },
            "paths": {"client_root": "/downloads/complete", "beets_root": "/downloads"},
        }
    )
    ctx = Context(
        policy=policy,
        musicbrainz=MusicBrainzClient("t@example.com", min_interval=0.0),
        beets=BeetsClient(BEETS, retry_delay=0.0),
        torrent_clients={
            "all": QbittorrentClient(QBT, "admin", "pw", name="qbittorrent:all", category="music")
        },
    )
    return SimpleNamespace(
        qbt=qbt, agent=agent, ctx=ctx, session=session, mb_search=mb_search, router=respx_mock
    )


def _browser_acq(session: Session) -> Acquisition:
    acq = session.scalar(select(Acquisition).where(Acquisition.origin == Origin.BROWSER))
    assert acq is not None
    session.refresh(acq)
    return acq


async def _downloaded(env: SimpleNamespace, name: str = NAME) -> Acquisition:
    """A browser add taken over, finished and observed to READY_FOR_BEETS."""
    env.qbt.browser_add(HASH, name=name, save_path=POOL)
    await observer.tick(env.session, env.ctx)
    env.qbt.finish(HASH)
    await observer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    assert acq.state == S.READY_FOR_BEETS, [e.message for e in acq.events]
    return acq


async def test_a_browser_add_is_taken_over_once_and_tagged(env: SimpleNamespace) -> None:
    env.qbt.browser_add(HASH, name=NAME, save_path=POOL)
    counts = await observer.tick(env.session, env.ctx)
    assert counts["inbox_taken_over"] == 1
    acq = _browser_acq(env.session)
    assert acq.state == S.DOWNLOADING or acq.state == S.SUBMITTED
    assert acq.album_target is None and acq.origin == Origin.BROWSER
    assert acq.signal is not None and acq.signal.requested_title == NAME
    (attempt,) = acq.grab_attempts
    assert attempt.infohash == HASH and attempt.client_instance == "all"
    assert attempt.completed_location == POOL
    assert attempt.download_shape == {"audio_files": 10, "layout": [10], "cd_rip": True}
    (candidate,) = acq.candidates
    assert candidate.indexer_name == "browser" and candidate.rank is None
    assert candidate.parsed_quality["parsed"]["artist"] == "Nine Inch Nails"
    assert env.qbt.torrents[HASH].label == "hermes"
    assert env.qbt.torrents[HASH].category == "hermes-in"  # stays until the acquisition ends

    counts = await observer.tick(env.session, env.ctx)
    assert counts.get("inbox_taken_over", 0) == 0 and counts["inbox_in_progress"] == 1
    assert len(env.session.scalars(select(Acquisition)).all()) == 1


async def test_nothing_of_the_client_row_with_the_passkey_is_kept(env: SimpleNamespace) -> None:
    env.qbt.browser_add(HASH, name=NAME, save_path=POOL)
    await observer.tick(env.session, env.ctx)
    stored = [
        json.dumps({"m": e.message, "d": e.data}, default=str)
        for e in env.session.scalars(select(Event))
    ]
    stored += [
        json.dumps(c.parsed_quality) + c.title for c in env.session.scalars(select(Candidate))
    ]
    stored += [
        f"{a.download_location} {a.completed_location} {a.download_shape}"
        for a in env.session.scalars(select(GrabAttempt))
    ]
    assert stored and not any("SECRETPASSKEY" in s or "magnet:" in s for s in stored)


async def test_a_held_torrent_is_not_taken_twice(env: SimpleNamespace) -> None:
    """The check-then-insert under the write lock: a second take-over of the same torrent
    (another process got there first) records nothing."""
    env.qbt.browser_add(HASH, name=NAME, save_path=POOL)
    await observer.tick(env.session, env.ctx)
    (torrent,) = await env.ctx.torrent_clients["all"].inbox("hermes-in")  # type: ignore[attr-defined]
    assert inbox._take_over(env.session, "all", torrent, [], [], utcnow()) is None
    assert len(env.session.scalars(select(Acquisition)).all()) == 1


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"root": False}, "no root folder"),
        (
            {"files": [("Album/01.mp3", 9_000_000, 1), ("Album/02.mp3", 9_000_000, 1)]},
            "no audio files beets would import",
        ),
        (
            {"files": [("Album/01.flac", 9_000_000, 0), ("Album/cover.jpg", 1, 1)]},
            "no audio files beets would import",
        ),
    ],
)
async def test_torrents_hermes_cannot_import_are_turned_away(
    env: SimpleNamespace, kwargs: dict[str, Any], why: str
) -> None:
    env.qbt.browser_add(HASH, name="Album", save_path=POOL, auto_tmm=False, **kwargs)
    counts = await observer.tick(env.session, env.ctx)
    assert counts["inbox_turned_away"] == 1
    assert env.qbt.torrents[HASH].category == "music"
    assert env.qbt.torrents[HASH].label == ""  # never Hermes's
    assert env.session.scalars(select(Acquisition)).all() == []
    assert why in inbox._reported[HASH]  # logged once, not every tick


async def test_a_magnet_waits_for_its_metadata(env: SimpleNamespace) -> None:
    env.qbt.browser_add(HASH, name="Magnet", save_path=POOL, has_metadata=False)
    counts = await observer.tick(env.session, env.ctx)
    assert counts["inbox_waiting_metadata"] == 1
    assert env.qbt.torrents[HASH].category == "hermes-in"
    assert env.session.scalars(select(Acquisition)).all() == []


async def test_without_beets_ignore_patterns_the_take_over_waits(env: SimpleNamespace) -> None:
    env.agent.ignore = None  # an older agent, or one that cannot say
    env.qbt.browser_add(HASH, name=NAME, save_path=POOL)
    counts = await observer.tick(env.session, env.ctx)
    assert counts["inbox_waiting_beets"] == 1
    assert env.session.scalars(select(Acquisition)).all() == []


async def test_a_stalled_browser_add_is_watched_not_failed(env: SimpleNamespace) -> None:
    env.qbt.browser_add(HASH, name=NAME, save_path=POOL)
    await observer.tick(env.session, env.ctx)
    later = utcnow() + timedelta(hours=env.ctx.policy.torrents.stall_hours + 1)
    await observer.tick(env.session, env.ctx, now=later)
    await observer.tick(env.session, env.ctx, now=later)
    acq = _browser_acq(env.session)
    assert acq.state in (S.SUBMITTED, S.DOWNLOADING)
    notes = [e.message for e in acq.events if "still watching" in e.message]
    assert len(notes) == 1
    env.qbt.finish(HASH)
    await observer.tick(env.session, env.ctx, now=later)
    assert _browser_acq(env.session).state == S.READY_FOR_BEETS


async def test_files_tagged_with_one_group_import_pinned_then_leave_the_inbox(
    env: SimpleNamespace,
) -> None:
    acq = await _downloaded(env)
    env.agent.tags[BEETS_PATH] = {
        "files": 10,
        "release_group_ids": {SLIP_RG: 10},
        "albums": [{"artist": "Nine Inch Nails", "album": "The Slip", "files": 10}],
    }
    counts = await importer.tick(env.session, env.ctx)
    assert counts["new_targets"] == 1  # the app runs the art job now, not in five minutes
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING, [e.message for e in acq.events]
    assert acq.album_target is not None and acq.album_target.release_group_mbid == SLIP_RG
    (job,) = env.agent.submitted
    assert job["search_id"] == f"rel-{SLIP_RG[:4]}" and job["release_group_id"] == SLIP_RG
    assert any("release-group tags (10 of 10 files)" in e.message for e in acq.events)
    env.mb_search.calls.reset()

    env.agent.finish("job1", imported_album=_album())
    counts = await importer.tick(env.session, env.ctx)
    assert "new_targets" not in counts  # already known
    assert _browser_acq(env.session).state == S.IMPORTED
    assert env.qbt.torrents[HASH].category == "hermes-in"
    counts = await observer.tick(env.session, env.ctx)
    assert counts["inbox_moved_out"] == 1
    assert env.qbt.torrents[HASH].category == "music"
    assert env.qbt.torrents[HASH].path == POOL  # same folder: nothing moved
    assert not env.mb_search.called  # tags decided; no name search


async def test_the_torrent_name_identifies_when_the_files_carry_no_ids(
    env: SimpleNamespace,
) -> None:
    await _downloaded(env)
    await importer.tick(env.session, env.ctx)  # no tags at all for this path
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING
    assert acq.album_target is not None and acq.album_target.release_group_mbid == SLIP_RG
    assert any("the torrent's name (Nine Inch Nails - The Slip)" in e.message for e in acq.events)


async def test_an_unidentified_album_is_imported_unpinned_and_named_after(
    env: SimpleNamespace,
) -> None:
    env.router.get(f"{MB}/release-group/").respond(json={"count": 0, "release-groups": []})
    await _downloaded(env)
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING and acq.album_target is None
    assert requested_label(acq) == NAME  # the torrent's name alone, no "? - "
    # The note says what each step had to go on, so a miss can be told apart from no tags.
    assert any(
        "no album tags; no confident match for the torrent's name (Nine Inch Nails - The Slip)"
        in e.message
        for e in acq.events
    ), [e.message for e in acq.events]
    (job,) = env.agent.submitted
    assert job["search_id"] is None and job["release_group_id"] is None
    env.agent.finish("job1", imported_album=_album(OTHER_RG))
    counts = await importer.tick(env.session, env.ctx)
    assert counts["new_targets"] == 1
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTED
    assert acq.album_target is not None and acq.album_target.release_group_mbid == OTHER_RG
    assert acq.album_target.library_status == "owned"


def _search_finds_only(env: SimpleNamespace, title: str) -> list[str]:
    """MusicBrainz's search answers The Slip only for exactly ``title``; the queries made."""
    queries: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        queries.append(query)
        found = f'"{title.lower()}"' in query.lower()
        groups = [{**_rg(), "score": 100}] if found else []
        return httpx.Response(200, json={"count": len(groups), "release-groups": groups})

    env.mb_search.mock(side_effect=answer)
    return queries


async def test_the_album_tag_is_retried_without_its_edition_group(env: SimpleNamespace) -> None:
    """Plan 4.5: "The Slip (2016 AP)" in the tags, a name that does not resolve: the tag
    without "(2016 AP)" identifies it, after the tag and the name as written, and "2016 AP"
    becomes edition text (a lone year, from the album tag)."""
    name = "Nine Inch Nails - Slip Sessions [FLAC]"
    queries = _search_finds_only(env, "The Slip")
    await _downloaded(env, name)
    env.agent.tags[f"/downloads/music/{name}"] = {
        "files": 10,
        "albums": [{"artist": "Nine Inch Nails", "album": "The Slip (2016 AP)", "files": 10}],
    }
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING, [e.message for e in acq.events]
    assert acq.album_target is not None and acq.album_target.release_group_mbid == SLIP_RG
    said = [e.message for e in acq.events]
    assert any(
        'the album tag without its edition group (Nine Inch Nails - The Slip, without "2016 AP")'
        in m
        for m in said
    ), said
    tried = [q for q in queries if "nine inch nails" in q.lower()]
    first_tag = next(i for i, q in enumerate(tried) if "2016 ap" in q.lower())
    first_name = next(i for i, q in enumerate(tried) if "slip sessions" in q.lower())
    first_peeled = next(i for i, q in enumerate(tried) if '"the slip"' in q.lower())
    assert first_tag < first_name < first_peeled
    started = next(e for e in acq.events if e.data and "release_choice" in e.data)
    evidence = started.data["release_choice"]["evidence"]
    assert {
        "step": "loose_year",
        "evidence": "a year in the album tag",
        "value": "2016",
        "result": "contradicted",
    } in evidence


async def test_the_names_album_is_retried_without_a_trailing_parenthesis(
    env: SimpleNamespace,
) -> None:
    name = "Nine Inch Nails - The Slip (2016 AP) [FLAC]"
    _search_finds_only(env, "The Slip")
    await _downloaded(env, name)
    await importer.tick(env.session, env.ctx)  # no tags for this path
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING, [e.message for e in acq.events]
    assert any(
        'the torrent name without its edition group (Nine Inch Nails - The Slip, without "2016 AP")'
        in e.message
        for e in acq.events
    )


@pytest.mark.parametrize("group", ["Live", "Instrumentals", "Vol. 2", "Part II", "II"])
async def test_a_variant_or_numbered_group_is_never_removed(
    env: SimpleNamespace, group: str
) -> None:
    name = "Nine Inch Nails - Slip Sessions [FLAC]"
    queries = _search_finds_only(env, "The Slip")
    await _downloaded(env, name)
    env.agent.tags[f"/downloads/music/{name}"] = {
        "files": 10,
        "albums": [{"artist": "Nine Inch Nails", "album": f"The Slip ({group})", "files": 10}],
    }
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    assert acq.album_target is None  # beets decides, unpinned
    assert not any('"the slip"' in q.lower() for q in queries), queries


async def test_musicbrainz_down_at_identification_waits(env: SimpleNamespace) -> None:
    await _downloaded(env)
    env.router.get(f"{MB}/release-group/").mock(side_effect=httpx.ConnectError("down"))
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    assert acq.state == S.READY_FOR_BEETS and env.agent.submitted == []
    assert any("cannot identify the album yet" in e.message for e in acq.events)


def _rival(session: Session, state: S, *, minutes_ago: int = 60) -> Acquisition:
    target = AlbumTarget(
        release_group_mbid=SLIP_RG, artist_name="Nine Inch Nails", title="The Slip"
    )
    session.add(target)
    signal = Signal(kind="manual", requested_artist="Nine Inch Nails", requested_title="The Slip")
    rival = Acquisition(album_target=target, signal=signal, state=state, origin=Origin.MANUAL)
    session.add(rival)
    session.flush()
    rival.updated_at = utcnow() - timedelta(minutes=minutes_ago)
    session.commit()
    return rival


async def test_an_idle_rival_gives_way_to_the_finished_browser_add(env: SimpleNamespace) -> None:
    rival = _rival(env.session, S.AWAITING_APPROVAL)
    await _downloaded(env)
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    env.session.refresh(rival)
    assert rival.state == S.CANCELLED
    assert any(e.data.get("continued_as") == acq.id for e in rival.events)
    assert acq.state == S.IMPORTING and acq.album_target_id == rival.album_target_id


async def test_a_rival_mid_search_makes_the_import_wait(env: SimpleNamespace) -> None:
    rival = _rival(env.session, S.SEARCHING, minutes_ago=0)
    await _downloaded(env)
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    env.session.refresh(rival)
    assert rival.state == S.SEARCHING and acq.state == S.READY_FOR_BEETS
    assert env.agent.submitted == []


async def test_a_busy_rival_sends_the_browser_add_to_review_then_a_retry_imports(
    env: SimpleNamespace,
) -> None:
    rival = _rival(env.session, S.DOWNLOADING)
    await _downloaded(env)
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORT_NEEDS_REVIEW and env.agent.submitted == []
    assert f"acquisition #{rival.id} is already DOWNLOADING" in acq.events[-1].message

    await importer.retry_import(env.session, env.ctx, acq)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING and acq.album_target is None
    (job,) = env.agent.submitted
    assert job["release_group_id"] == SLIP_RG and job["search_id"]
    env.agent.finish("job1", imported_album=_album())
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    env.session.refresh(rival)
    assert acq.state == S.IMPORTED and acq.album_target_id == rival.album_target_id
    assert rival.state == S.DOWNLOADING
    assert "imported this album meanwhile" in rival.events[-1].message


async def test_a_move_that_would_relocate_files_is_refused(env: SimpleNamespace) -> None:
    env.qbt.categories["music"] = "/downloads/elsewhere"
    await _downloaded(env)
    acq = _browser_acq(env.session)
    acq.state = S.CANCELLED  # any terminal end
    env.session.commit()
    counts = await observer.tick(env.session, env.ctx)
    assert counts["inbox_move_refused"] == 1
    assert env.qbt.torrents[HASH].category == "hermes-in" and env.qbt.torrents[HASH].path == POOL
    assert "would relocate its files" in _browser_acq(env.session).events[-1].message


async def test_an_incomplete_automatically_managed_torrent_waits_to_move(
    env: SimpleNamespace,
) -> None:
    env.qbt.browser_add(HASH, name="Album", save_path=POOL, root=False)  # turned away
    counts = await observer.tick(env.session, env.ctx)
    assert counts["inbox_move_waiting"] == 1
    assert env.qbt.torrents[HASH].category == "hermes-in"
    env.qbt.finish(HASH)
    counts = await observer.tick(env.session, env.ctx)
    assert env.qbt.torrents[HASH].category == "music"


CHOSEN = "dd37ca1f-f08b-4827-a259-e885d7b09665"


def _release_lookups(
    env: SimpleNamespace, tracks: int, formats: tuple[str | None, ...] = (None,)
) -> list[str]:
    """MusicBrainz release lookups by id: the chosen release in The Slip's group with
    one medium of ``tracks`` tracks per format; any other id is unknown. Returns the ids
    looked up."""
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        mbid = request.url.path.rsplit("/", 1)[-1]
        seen.append(mbid)
        if mbid != CHOSEN:
            return httpx.Response(404, json={"error": "Not Found"})
        if "recordings" in request.url.params.get("inc", ""):
            media = [
                {"format": fmt, "tracks": [{"recording": {}} for _ in range(tracks)]}
                for fmt in formats
            ]
            return httpx.Response(200, json={"id": CHOSEN, "media": media})
        credit = [{"name": "Nine Inch Nails", "joinphrase": "", "artist": {"id": "x"}}]
        body = {"id": CHOSEN, "title": "The Slip", "release-group": _rg(), "artist-credit": credit}
        return httpx.Response(200, json=body)

    env.router.get(url__regex=rf"{MB}/release/[^/?]+").mock(side_effect=answer)
    return seen


async def _in_review_unidentified(env: SimpleNamespace) -> Acquisition:
    """A browser add whose album search found nothing (a release not indexed yet) and that
    beets skipped: in review with no album."""
    env.router.get(f"{MB}/release-group/").respond(json={"count": 0, "release-groups": []})
    await _downloaded(env)
    await importer.tick(env.session, env.ctx)
    env.agent.finish("job1")  # quiet mode skipped it: no album carries the acquisition
    await importer.tick(env.session, env.ctx)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORT_NEEDS_REVIEW and acq.album_target is None
    assert importer.can_choose_release(acq)
    return acq


async def test_a_release_chosen_by_hand_imports_pinned_to_it(env: SimpleNamespace) -> None:
    acq = await _in_review_unidentified(env)
    files = acq.grab_attempts[0].download_shape["audio_files"]
    seen = _release_lookups(env, tracks=files)
    link = f"https://musicbrainz.org/release/{CHOSEN.upper()}?tab=x"
    await importer.choose_release(env.session, env.ctx, acq, f"  {link} ")
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING, [e.message for e in acq.events]
    assert acq.signal is not None and acq.signal.requested_mbid == CHOSEN
    assert acq.album_target is not None and acq.album_target.release_group_mbid == SLIP_RG
    job = env.agent.submitted[-1]
    assert job["search_id"] == CHOSEN and job["release_group_id"] == SLIP_RG
    assert any(
        f"release chosen by hand: Nine Inch Nails - The Slip ({CHOSEN}" in e.message
        for e in acq.events
    )
    assert CHOSEN in seen
    assert not importer.can_choose_release(acq)


async def test_a_hybrid_sacd_fits_a_rip_of_one_layer(env: SimpleNamespace) -> None:
    """Acquisition 93's way out: the 2016 hybrid SACD is three layers of the same tracks;
    the box counts as beets does with the SACD layers ignored, the CD layer alone."""
    acq = await _in_review_unidentified(env)
    files = acq.grab_attempts[0].download_shape["audio_files"]
    layers = (
        "Hybrid SACD (CD layer)",
        "Hybrid SACD (SACD layer, 2 channels)",
        "Hybrid SACD (SACD layer, multichannel)",
    )
    _release_lookups(env, tracks=files, formats=layers)
    await importer.choose_release(env.session, env.ctx, acq, CHOSEN)
    assert _browser_acq(env.session).state == S.IMPORTING


async def test_a_release_of_sacd_layers_alone_fits_nothing(env: SimpleNamespace) -> None:
    acq = await _in_review_unidentified(env)
    files = acq.grab_attempts[0].download_shape["audio_files"]
    _release_lookups(env, tracks=files, formats=("Hybrid SACD (SACD layer, 2 channels)",))
    with pytest.raises(ValueError, match="has 0 tracks"):
        await importer.choose_release(env.session, env.ctx, acq, CHOSEN)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        (f"https://musicbrainz.org/release-group/{CHOSEN}", "release group"),
        ("https://musicbrainz.org/artist/54c7f498-ff7f-4e81-97d6-7621926d618e", "release link"),
        ("not an id", "release link"),
        ("11111111-2222-3333-4444-555555555555", "has no release"),
        (CHOSEN, "has 3 tracks"),
    ],
)
async def test_a_release_that_does_not_fit_changes_nothing(
    env: SimpleNamespace, text: str, why: str
) -> None:
    acq = await _in_review_unidentified(env)
    _release_lookups(env, tracks=3)
    jobs = len(env.agent.submitted)
    with pytest.raises(ValueError, match=why):
        await importer.choose_release(env.session, env.ctx, acq, text)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORT_NEEDS_REVIEW and acq.album_target is None
    assert acq.signal is not None and acq.signal.requested_mbid is None
    assert len(env.agent.submitted) == jobs


async def test_musicbrainz_away_when_choosing_changes_nothing(env: SimpleNamespace) -> None:
    acq = await _in_review_unidentified(env)
    env.router.get(url__regex=rf"{MB}/release/[^/?]+").respond(503, json={"error": "busy"})
    with pytest.raises(ValueError, match="did not answer"):
        await importer.choose_release(env.session, env.ctx, acq, CHOSEN)
    assert _browser_acq(env.session).signal.requested_mbid is None  # type: ignore[union-attr]


async def test_the_chosen_release_is_kept_for_a_later_retry(env: SimpleNamespace) -> None:
    """Chosen while the beets agent was down: the import did not start, but a plain retry
    later still imports pinned to the release."""
    acq = await _in_review_unidentified(env)
    _release_lookups(env, tracks=acq.grab_attempts[0].download_shape["audio_files"])
    env.agent.config_problems = ["import.move is on"]  # the agent refuses to import
    await importer.choose_release(env.session, env.ctx, acq, CHOSEN)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORT_NEEDS_REVIEW and acq.signal.requested_mbid == CHOSEN  # type: ignore[union-attr]
    env.agent.config_problems = []
    await importer.retry_import(env.session, env.ctx, acq)
    acq = _browser_acq(env.session)
    assert acq.state == S.IMPORTING
    assert env.agent.submitted[-1]["search_id"] == CHOSEN
