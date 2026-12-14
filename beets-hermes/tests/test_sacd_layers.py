"""SACD layers left out of the match (`match.ignored_media`), against beets' own conversion
of a MusicBrainz release and its scoring.

The fixture is the 2016 Analogue Productions *Head Hunters* hybrid SACD as beets' MusicBrainz
client returns it (public MusicBrainz data; relations, aliases, tags and ISRCs emptied to
keep it small): three media of 4 tracks each, the CD layer and two SACD layers. A rip
holds one layer, 4 files; acquisition 93 was one.
"""

import copy
import json
from pathlib import Path

import pytest
from beets import config
from beets.autotag.distance import distance
from beets.autotag.match import Recommendation, _recommendation, assign_items
from beets.autotag.source import Source
from beets.library import Item
from beets.util import cached_classproperty
from beetsplug.musicbrainz import MusicBrainzPlugin

from beetsplug.hermes import IGNORED_MEDIA, IMPORT_OVERLAY, SAFETY_OVERLAY

FIXTURE = Path(__file__).parent / "fixtures" / "release_head_hunters_ap.json"


def _release() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _configure(tmp_path, overlay: str | None) -> None:
    config.clear()
    config.read(user=False, defaults=True)
    # The user's config makes an incomplete match never strong; quiet mode then skips it.
    config["match"]["max_rec"]["missing_tracks"] = "medium"
    config["match"]["max_rec"]["unmatched_tracks"] = "medium"
    if overlay is not None:
        path = tmp_path / "overlay.yaml"
        path.write_text(overlay)
        config.set_file(path)
    cached_classproperty.cache.clear()


@pytest.fixture(autouse=True)
def _reset():
    yield
    config.clear()
    config.read(user=False, defaults=True)
    cached_classproperty.cache.clear()


def _rip(release: dict) -> list[Item]:
    """The 4 files of a CD-layer rip, tagged as the uploader had them."""
    cd_layer = release["media"][0]
    assert cd_layer["format"] == "Hybrid SACD (CD layer)"
    return [
        Item(
            artist="Herbie Hancock",
            albumartist="Herbie Hancock",
            album="Head Hunters (2016 AP)",
            title=t["title"],
            length=(t.get("length") or t["recording"]["length"]) / 1000,
            track=n,
            disc=1,
            disctotal=1,
        )
        for n, t in enumerate(cd_layer["tracks"], start=1)
    ]


def _match(tmp_path, overlay: str | None, release: dict) -> tuple[int, int, Recommendation]:
    """(tracks beets matches against, disc total it would write, recommendation)."""
    _configure(tmp_path, overlay)
    info = MusicBrainzPlugin().album_info(copy.deepcopy(release))
    items = _rip(release)
    pairs, extra_items, _ = assign_items(items, info.tracks)
    dist = distance(Source.from_items(items).data, info, pairs, len(extra_items))

    class Match:  # the one attribute _recommendation reads
        distance = dist

    return len(info.tracks), info.mediums, _recommendation([Match])


def test_the_overlays_ignore_the_sacd_layers():
    import yaml

    for overlay in (IMPORT_OVERLAY, SAFETY_OVERLAY):
        assert yaml.safe_load(overlay)["match"]["ignored_media"] == list(IGNORED_MEDIA)


def test_a_hybrid_sacd_rip_is_a_strong_match_once_the_layers_are_ignored(tmp_path):
    release = _release()
    tracks, mediums, rec = _match(tmp_path, None, release)
    assert tracks == 12 and rec < Recommendation.strong  # 8 "missing": skipped today
    tracks, mediums, rec = _match(tmp_path, IMPORT_OVERLAY, release)
    assert tracks == 4 and rec == Recommendation.strong
    # The disc total comes from the full media list (decision 7: accepted as written).
    assert mediums == 3


def test_the_older_undivided_sacd_layer_is_ignored_too(tmp_path):
    # Older entries (the 2004 Columbia release) hold both mixes on one 8-track SACD layer.
    release = _release()
    cd, stereo, multi = release["media"]
    merged = copy.deepcopy(stereo)
    merged["format"] = "Hybrid SACD (SACD layer)"
    merged["tracks"] = stereo["tracks"] + multi["tracks"]
    merged["track_count"] = len(merged["tracks"])
    release["media"] = [cd, merged]
    tracks, mediums, rec = _match(tmp_path, IMPORT_OVERLAY, release)
    assert tracks == 4 and mediums == 2 and rec == Recommendation.strong


def test_an_unpinned_import_counts_the_cd_layer_alone(tmp_path):
    _configure(tmp_path, SAFETY_OVERLAY)
    info = MusicBrainzPlugin().album_info(_release())
    assert len(info.tracks) == 4
