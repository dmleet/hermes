"""Choosing the edition (docs/matching-plan.md 4.2-4.3, section 7's cases).

Releases are MusicBrainz's as Hermes parses them (``release_ref``); *Head Hunters* is the
recorded browse of its 34 releases, labels and catalogue numbers included. The files are
the agent's ``/inspect`` answer (``FileTags``).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import respx

from hermes.domain.models import AlbumTarget
from hermes.integrations.beets import FileAudio, FileTags
from hermes.integrations.musicbrainz import DEFAULT_BASE_URL, MusicBrainzClient, release_ref
from hermes.services.edition import (
    CONTRADICTED,
    MATCHED,
    UNKNOWN,
    Evidence,
    length_fit,
    results,
)
from hermes.services.importer import (
    DownloadShape,
    ReleaseGroup,
    choose_release_for,
    rank_releases,
)
from hermes.services.title_parser import parse_title
from tests.fixtures import load

AP_2016 = "4908b149-5db4-4d4b-a088-aaa2260bf975"
HH_NAME = "Herbie Hancock - Head Hunters (1973) [FLAC] {2016 AP}"
GROUP = "rg-x"


def _release(rid: str, **kw: Any) -> dict[str, Any]:
    """A browse entry: one CD of 4 tracks unless told otherwise."""
    labels = kw.pop("labels", [])
    media = kw.pop("media", [("CD", 4)])
    return {
        "id": rid,
        "title": "Album",
        "status": "Official",
        "date": kw.pop("date", "1997"),
        "country": kw.pop("country", "US"),
        "barcode": kw.pop("barcode", None),
        "disambiguation": kw.pop("disambiguation", ""),
        "label-info": [
            {"label": {"name": name} if name else None, "catalog-number": cat}
            for name, cat in labels
        ],
        "media": [
            {"format": fmt, "track-count": n, "position": i}
            for i, (fmt, n) in enumerate(media, start=1)
        ],
    }


def _group(*releases: dict[str, Any]) -> ReleaseGroup:
    return ReleaseGroup(id=GROUP, title="Album", releases=[release_ref(r) for r in releases])


def _head_hunters() -> ReleaseGroup:
    browse = load("musicbrainz/browse_head_hunters")
    return ReleaseGroup(
        id="322f18bb-5491-38e9-9044-c0a468651eec",
        title="Head Hunters",
        releases=[release_ref(r) for r in browse["releases"]],
    )


def _files(
    n: int = 4,
    *,
    bitdepth: int = 16,
    samplerate: int = 44100,
    fmt: str = "FLAC",
    lengths: list[float] | None = None,
    tracks: bool = True,
    directory: str = ".",
    **tags: Any,
) -> FileTags:
    """The agent's answer for ``n`` files; each tag given is carried by every file, or a
    list of per-file values."""
    counted: dict[str, dict[str, int]] = {}
    for name, value in tags.items():
        values = value if isinstance(value, list) else [value] * n
        for v in values:
            if v is not None:
                counted.setdefault(name, {})
                counted[name][str(v)] = counted[name].get(str(v), 0) + 1
    return FileTags(
        files=n,
        tags=counted,
        audio=[
            FileAudio(
                path=f"{i:02d}.flac",
                directory=directory,
                length=(lengths[i - 1] if lengths else 300.0),
                bitdepth=bitdepth,
                samplerate=samplerate,
                format=fmt,
                disc=1 if tracks else None,
                track=i if tracks else None,
            )
            for i in range(1, n + 1)
        ],
    )


def _ev(title: str | None = None, tags: FileTags | None = None, **kw: Any) -> Evidence:
    return Evidence.gather(
        parse_title(title) if title else None,
        tags or _files(),
        source=kw.pop("source", "listing"),
        cd_rip=kw.pop("cd_rip", False),
        original_year=kw.pop("original_year", None),
    )


def _first(rg: ReleaseGroup, ev: Evidence, year: int | None = None, n: int = 4) -> str:
    return rank_releases(rg, year, DownloadShape(track_count=n), ev)[0]


# -- Head Hunters ----------------------------------------------------------------------


def test_head_hunters_from_the_torrent_name_alone() -> None:
    """Acquisition 93: no edition tags; "{2016 AP}" holds one year, not at the end, so it is
    a loose year; the group has one 2016 release, and with the SACD layers left out it fits
    4 files. Without the name, the original year's pressings come first."""
    rg = _head_hunters()
    ev = _ev(HH_NAME, source="torrent name", original_year=1973)
    assert ev.loose_year == 2016 and ev.text_year is None
    assert _first(rg, ev, 1973) == AP_2016
    assert _first(rg, _ev(None, original_year=1973), 1973) != AP_2016


def test_head_hunters_by_the_files_barcode_or_catalogue_number() -> None:
    rg = _head_hunters()
    assert _first(rg, _ev(None, _files(barcode="0753088008467")), 1973) == AP_2016
    assert _first(rg, _ev(None, _files(catalognum="CAPJ-084-SA")), 1973) == AP_2016


# -- catalogue numbers, labels and years in the edition text ----------------------------


def test_a_catalogue_number_in_the_edition_text_among_same_year_siblings() -> None:
    rg = _group(
        _release("a", labels=[("Mobile Fidelity", "UDCD 690")]),
        _release("b", labels=[("Mobile Fidelity", "UDCD 691")]),
    )
    ev = _ev("A - Album (1997) [MFSL UDCD 691 1997] [FLAC]")
    assert _first(rg, ev) == "b"
    assert results(ev, rg.releases[1], rg.releases)["text_catalognum"] == MATCHED


def test_digits_of_a_catalogue_number_are_not_a_year() -> None:
    rg = _group(
        _release("a", date="1975", labels=[("Mobile Fidelity", "UDCD 1975")]),
        _release("b", date="1990"),
    )
    ev = _ev("A - Album (1990) [MFSL UDCD 1975] [FLAC]")
    assert ev.years(rg.releases) == (None, None)
    # The year 2078 is no year at all; its catalogue number is still found.
    rg2 = _group(_release("a", labels=[("Mobile Fidelity", "UDSACD 2078")]), _release("b"))
    ev2 = _ev("A - Album (1990) [MFSL UDSACD 2078] [FLAC]")
    assert ev2.text_year is None and _first(rg2, ev2) == "a"


def test_a_label_in_the_edition_text() -> None:
    rg = _group(
        _release("col", date="2008", labels=[("Columbia", "C 1")]),
        _release("leg", date="2008", labels=[("Legacy", "L 1")], country="GB"),
        _release("none", date="2008", labels=[(None, "[none]")]),
    )
    # "Legacy Edition" is that label's reissue line: Legacy first.
    assert _first(rg, _ev("A - Album (1997) [Legacy Edition 2008] [FLAC]")) == "leg"
    # "Remastered 2014" names no label; the special "[no label]" is never looked for.
    ev = _ev("A - Album (1997) [Remastered 2014] [FLAC]")
    assert "text_label" not in results(ev, rg.releases[0], rg.releases)
    assert rg.releases[2].labels == [] and rg.releases[2].catalognums == []


def test_the_year_ending_the_group_outranks_a_barcode_but_a_loose_one_does_not() -> None:
    rg = _group(
        _release("2009", date="2009", barcode="111"),
        _release("2012", date="2012", barcode="222"),
    )
    tags = _files(barcode="222")
    assert _first(rg, _ev("A - Album (1997) [Remastered 2009] [FLAC]", tags)) == "2009"
    assert _first(rg, _ev("A - Album (1997) [2009 Remaster] [FLAC]", tags)) == "2012"


def test_years_the_parser_keeps_and_drops() -> None:
    assert parse_title("A - B (1997) [OKNOTOK 1997 2017 2017] [FLAC]").remaster_year == 2017
    assert parse_title("A - B (1979) [US 1979] [FLAC]").remaster_year == 1979
    assert parse_title("A - B (2015) [MFSL Hybrid SACD 2015] [FLAC]").remaster_year == 2015
    two = parse_title("A - B (1997) [1997 Remaster 2009 Mix] [FLAC]")
    assert two.remaster_year is None and two.edition_year_loose is None
    assert parse_title("A - B (1975) [MFSL UDSACD 2078] [FLAC]").remaster_year is None


# -- the files' tags ---------------------------------------------------------------------


def test_the_tags_name_a_sibling_the_listing_rules_out() -> None:
    rg = _group(_release("y1997", date="1997"), _release("y2011", date="2011"))
    ev = _ev("A - Album (1997) [Remastered 2011] [FLAC]", _files(mb_albumid="y1997"))
    choice = rg.releases[1]
    assert _first(rg, ev) == "y2011"
    from hermes.services.edition import disagreements

    said = disagreements(ev, choice, rg.releases, rg.releases)
    assert said == [
        "the files' release id names y1997; the listing's edition text names y2011, "
        "which was followed"
    ]


def test_tags_compare_as_forms_and_only_when_the_files_agree() -> None:
    rg = _group(
        _release("a", barcode="0074646512326", labels=[("Columbia", "CK 65123")]),
        _release("b", barcode="5099706512325", labels=[("Legacy", "CK-65123/X")]),
    )
    assert _first(rg, _ev(None, _files(barcode="74646512326"))) == "a"  # zeros dropped
    split = _ev(None, _files(barcode=["74646512326", "74646512326", "5099706512325", None]))
    assert "barcode" not in split.tags
    assert "the files disagree on barcode" in split.conflicts()[0]
    # A "[none]" catalogue number is no catalogue number: unknown, not contradicted.
    rg2 = _group(_release("n", labels=[("Columbia", "[none]")]))
    assert (
        results(_ev(None, _files(catalognum="X 1")), rg2.releases[0], rg2.releases)[
            "tag_catalognum"
        ]
        == UNKNOWN
    )


def test_label_tag_with_year_then_date_then_country() -> None:
    rg = _group(
        _release("us", date="2001-03-01", labels=[("Columbia", "1")], country="US"),
        _release("gb", date="2001-05-07", labels=[("Columbia", "2")], country="GB"),
        _release("jp", date="2001", labels=[("Sony", "3")], country="JP"),
    )
    by_date = _files(year=2001, month=5, day=7, label="Columbia")
    assert _first(rg, _ev(None, by_date, original_year=1990)) == "gb"
    assert _first(rg, _ev(None, _files(country="JP"), original_year=1990)) == "jp"
    # A date tag that is the original year (`original_date: yes`) is not edition evidence.
    same = _ev(None, _files(year=1990), original_year=1990)
    assert "tag_date" not in results(same, rg.releases[0], rg.releases)


# -- the medium and the audio ------------------------------------------------------------


def test_24bit_files_are_not_a_cd() -> None:
    rg = _group(
        _release("cd", media=[("CD", 4)], country="XW"),
        _release("shm", media=[("SHM-CD", 4)], country="XW"),
        _release("web", media=[("Digital Media", 4)], country="JP"),
    )
    hires = _files(bitdepth=24, samplerate=44100)
    assert _first(rg, _ev(None, hires)) == "web"
    # Also when the files carry a CD release's id: the audio wins, and it is recorded.
    tagged = _ev(None, _files(bitdepth=24, mb_albumid="cd", media="CD"))
    assert _first(rg, tagged) == "web"
    assert "files are 24-bit; the tags name a CD" in tagged.conflicts()
    # A cue sheet with 24-bit files is not a CD either.
    assert _first(rg, _ev(None, hires, cd_rip=True)) == "web"
    # A listing that says CD over 24-bit files (a decoded HDCD) keeps CD first, recorded.
    listed = _ev("A - Album (1997) [FLAC 24bit Lossless / CD]", hires)
    assert _first(rg, listed) in ("cd", "shm")
    assert listed.conflicts() == ["listed as CD; files are 24-bit"]


def test_hdcd_is_not_ranked_last_and_dsd_ranks_sacd_first() -> None:
    rg = _group(
        _release("hdcd", media=[("HDCD", 4)], country="XW"),
        _release("cd", media=[("CD", 4)], country="XW"),
        _release("sacd", media=[("SACD (2 channels)", 4)], country="JP"),
    )
    assert _first(rg, _ev(None, _files(bitdepth=24))) == "hdcd"
    assert _first(rg, _ev(None, _files(bitdepth=1, samplerate=2822400, fmt="DSF"))) == "sacd"


def test_a_resolution_named_on_a_digital_release() -> None:
    rg = _group(
        _release("web44", media=[("Digital Media", 4)], country="XW"),
        _release("web96", media=[("Digital Media", 4)], disambiguation="96kHz/24bit"),
    )
    assert _first(rg, _ev(None, _files(bitdepth=24, samplerate=96000))) == "web96"


def test_a_media_tag_naming_a_sibling_does_not_outrank_the_listing_year() -> None:
    rg = _group(
        _release("vinyl", date="2014", media=[('12" Vinyl', 4)]),
        _release("cd", date="2016", media=[("CD", 4)]),
    )
    ev = _ev("A - Album (1997) [Remastered 2016] [FLAC]", _files(media='12" Vinyl'))
    assert _first(rg, ev) == "cd"


# -- the "not in MusicBrainz" notes ------------------------------------------------------


def test_notes_for_evidence_no_fitting_release_carries() -> None:
    from hermes.services.edition import notes

    rg = _group(
        _release("one", date="2005", labels=[("Label", "CAT 1")]),
        _release("two", date="2005", labels=[("Label", "CAT 2")], media=[("CD", 4), ("CD", 6)]),
        _release("bare", date="2005"),
    )
    fitting = [rg.releases[0], rg.releases[2]]
    one = rg.releases[0]
    # A year no release has, against the chosen release's own year.
    ev = _ev("A - Album (1997) [Remastered 2019] [FLAC]")
    assert notes(ev, one, rg.releases, fitting, 4, "X") == [
        "no release has year 2019; imported as X"
    ]
    # The catalogue number of the 2-disc edition under a 1-disc download.
    ev2 = _ev(None, _files(catalognum="CAT 2"))
    assert notes(ev2, one, rg.releases, fitting, 4, "X") == [
        "the release with catalogue number CAT 2 (two) does not fit the files "
        "(10 tracks, 4 files); imported as X"
    ]
    # A catalogue number where the chosen release has none in MusicBrainz: no note.
    bare = rg.releases[2]
    assert (
        results(_ev(None, _files(catalognum="CAT 9")), bare, rg.releases)["tag_catalognum"]
        == UNKNOWN
    )
    assert notes(_ev(None, _files(catalognum="CAT 9")), bare, rg.releases, [bare], 4, "X") == []


def test_web_label_and_resolution_tags_as_a_web_release_names_them() -> None:
    """Acquisition 94: a 24/96 WEB release tagged label "HigherHell Records", media "WEB";
    MusicBrainz says "Higher Hell Records", "Digital Media". Neither is a missing edition."""
    from hermes.services.edition import describe_evidence, notes

    rg = _group(
        _release(
            "web",
            date="2026-04-22",
            media=[("Digital Media", 8)],
            country="XW",
            labels=[("Higher Hell Records", None)],
            barcode="4500000029484",
        ),
        _release(
            "cd",
            date="2026-04-22",
            media=[("CD", 8)],
            country="JP",
            labels=[("Higher Hell Records", "HHR-1")],
        ),
    )
    files = _files(
        8,
        bitdepth=24,
        samplerate=96000,
        label="HigherHell Records",
        media="WEB",
        barcode="4500000029484",
    )
    ev = _ev(None, files)
    web = rg.releases[0]
    said = results(ev, web, rg.releases)
    assert said["tag_label"] == MATCHED
    assert said["tag_media"] == MATCHED
    assert results(ev, rg.releases[1], rg.releases)["tag_media"] == CONTRADICTED
    assert notes(ev, web, rg.releases, rg.releases, 8, "X") == []
    values = {e["step"]: e["value"] for e in describe_evidence(ev, web, rg.releases)}
    assert values["resolution"] == "24/96"
    # Other spellings of a web release, and the parser's names in any case.
    for media in ("Web", "Digital", "digital media"):
        tagged = _ev(None, _files(8, media=media))
        assert results(tagged, web, rg.releases)["tag_media"] == MATCHED, media
    # A different label stays different.
    other = _ev(None, _files(8, label="Hell Records"))
    assert results(other, web, rg.releases)["tag_label"] == CONTRADICTED


def test_an_http_failure_names_the_service_and_status() -> None:
    import httpx

    from hermes.services.importer import http_failure

    request = httpx.Request("GET", "https://musicbrainz.org/ws/2/release/x")
    busy = httpx.HTTPStatusError("busy", request=request, response=httpx.Response(503))
    assert http_failure(busy) == "HTTP 503 from musicbrainz.org"
    timeout = httpx.ConnectTimeout("slow", request=httpx.Request("POST", "http://beets:8338/i"))
    assert http_failure(timeout) == "ConnectTimeout from beets"
    assert http_failure(httpx.TransportError("no request")) == (
        "TransportError from the beets agent or MusicBrainz"
    )


# -- lengths -------------------------------------------------------------------------------


def test_lengths_map_by_tags_by_path_order_or_not_at_all() -> None:
    media = [[100_000, 200_000], [300_000]]
    by_tags = _files(3, lengths=[101.0, 199.0, 300.0])
    by_tags.audio[2].disc, by_tags.audio[2].track = 2, 1
    fit = length_fit(by_tags.audio, media)
    assert fit is not None and fit.mapped_by == "tags" and fit.total == 2.0
    untagged = _files(3, lengths=[101.0, 199.0, 300.0], tracks=False)
    for f, d in zip(untagged.audio, ("CD1", "CD1", "CD2"), strict=True):
        f.directory = d
    fit = length_fit(untagged.audio, media)
    assert fit is not None and fit.mapped_by == "path order"
    untagged.audio[2].directory = "CD3"  # three directories against two discs
    untagged.audio[1].directory = "CD2"
    assert length_fit(untagged.audio, media) is None
    # Lengths for fewer than half the tracks: unknown.
    assert length_fit(by_tags.audio, [[None, None], [300_000]]) is None


@pytest.mark.respx(assert_all_called=False)
async def test_the_closer_mastering_ranks_ahead_of_the_preferred_country(
    respx_mock: respx.Router,
) -> None:
    """Two releases equal on all edition evidence: the GB one ranks first by country, but
    the files' lengths are the US one's (a different mastering, 6 s a track apart); one
    outside beets' 10 s grace ranks behind both."""
    from tests.fakes import browse_from_lookups

    rg = {
        "id": GROUP,
        "title": "Album",
        "releases": [
            _release("gb", country="GB"),
            _release("us", country="US", date="1998"),
            _release("far", country="XW", date="1999"),
        ],
    }
    respx_mock.get(f"{DEFAULT_BASE_URL}/release-group/{GROUP}").respond(json=rg)
    browse_from_lookups(respx_mock, DEFAULT_BASE_URL)

    def tracks(seconds: list[int]) -> dict[str, Any]:
        return {"media": [{"format": "CD", "tracks": [{"length": s * 1000} for s in seconds]}]}

    respx_mock.get(f"{DEFAULT_BASE_URL}/release/gb").respond(json=tracks([206, 206, 206, 206]))
    respx_mock.get(f"{DEFAULT_BASE_URL}/release/us").respond(json=tracks([200, 200, 200, 200]))
    respx_mock.get(f"{DEFAULT_BASE_URL}/release/far").respond(json=tracks([260, 260, 260, 260]))
    mb = MusicBrainzClient("t@example.com", min_interval=0.0)
    ctx = SimpleNamespace(musicbrainz=mb)
    target = AlbumTarget(release_group_mbid=GROUP, artist_name="A", title="Album")
    ev = _ev(None, _files(lengths=[200.4, 199.8, 200.1, 200.0]))
    try:
        choice = await choose_release_for(ctx, target, None, DownloadShape(track_count=4), ev)  # type: ignore[arg-type]
    finally:
        await mb.aclose()
    assert choice is not None and choice.mbid == "us"
    assert choice.decided_by == "track lengths"
    assert choice.lengths == {
        "within_grace": True,
        "total_seconds": 0.7,
        "compared": 4,
        "mapped_by": "tags",
    }


def test_results_are_matched_contradicted_or_unknown() -> None:
    rg = _group(_release("dated", date="2016"), _release("undated", date=""))
    ev = _ev("A - Album (1997) [Remastered 2016] [FLAC]")
    assert results(ev, rg.releases[0], rg.releases)["text_year"] == MATCHED
    assert results(ev, rg.releases[1], rg.releases)["text_year"] == UNKNOWN
    ev2 = _ev("A - Album (1997) [Remastered 2014] [FLAC]")
    assert results(ev2, rg.releases[0], rg.releases)["text_year"] == CONTRADICTED
