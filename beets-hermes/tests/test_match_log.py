"""beets' score per import task (beetsplug/_hermes_match.py), against beets' own conversion of
a MusicBrainz release and its scoring.

The rip is acquisition 93's: 4 files of the 2016 Analogue Productions *Head Hunters*, album
tag "Head Hunters (2016 AP)". The fixture is shared with test_sacd_layers.
"""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import beets
import pytest
from beets import config
from beets.autotag.distance import distance
from beets.autotag.match import AlbumMatch, Recommendation, _recommendation, assign_items
from beets.autotag.source import Source
from beets.importer import Action
from beets.util import cached_classproperty
from beetsplug.musicbrainz import MusicBrainzPlugin
from test_sacd_layers import _configure, _release, _rip

from beetsplug import _hermes_match
from beetsplug.hermes import IMPORT_OVERLAY, SAFETY_OVERLAY

RELEASE_ID = "4908b149-5db4-4d4b-a088-aaa2260bf975"
PATH = b"/downloads/music/Herbie Hancock - Head Hunters (1973) [FLAC] {2016 AP}"


@pytest.fixture(autouse=True)
def _reset(monkeypatch, tmp_path):
    monkeypatch.setattr(_hermes_match, "_entries", [])
    monkeypatch.setenv(_hermes_match.MATCH_LOG_ENV, str(tmp_path / "job.match.json"))
    yield
    config.clear()
    config.read(user=False, defaults=True)
    cached_classproperty.cache.clear()


def _user_preferences() -> None:
    """The user's beets config: preferred media and countries (the pinned overlay clears
    them)."""
    config["match"]["preferred"]["media"] = ["Digital Media", "CD"]
    config["match"]["preferred"]["countries"] = ["XW", "US", "GB"]
    cached_classproperty.cache.clear()


def _candidate(drop: int = 0) -> AlbumMatch:
    release = _release()
    info = MusicBrainzPlugin().album_info(copy.deepcopy(release))
    items = _rip(release)[drop:]
    pairs, extra_items, extra_tracks = assign_items(items, info.tracks)
    dist = distance(Source.from_items(items).data, info, pairs, len(extra_items))
    return AlbumMatch(dist, info, dict(pairs), extra_items, extra_tracks)


def _task(candidates: list[AlbumMatch]) -> SimpleNamespace:
    """A task after beets chose, as quiet mode chooses: apply only a strong match."""
    rec = _recommendation(candidates)
    if rec == Recommendation.strong:
        choice, match = Action.APPLY, candidates[0]
    else:
        choice, match = Action.SKIP, None
    return SimpleNamespace(
        paths=[PATH], choice_flag=choice, rec=rec, candidates=candidates, match=match
    )


def _recorded(tmp_path) -> list[dict]:
    return json.loads((tmp_path / "job.match.json").read_text(encoding="utf-8"))


def test_the_raw_penalties_are_pinned_to_the_beets_they_were_written_for():
    """Fails on a beets update on purpose: check that `Distance._penalties` and
    `Distance.tracks` still mean what _hermes_match reads, then update the version and
    fingerprint."""
    assert beets.__version__ == _hermes_match.RAW_WRITTEN_FOR
    assert _hermes_match.fingerprints() == _hermes_match.RAW_FINGERPRINTS
    assert _hermes_match.raw_unavailable() is None


def test_a_pinned_import_records_the_applied_match_and_the_zero_weighted_fields(tmp_path):
    _configure(tmp_path, IMPORT_OVERLAY)
    _hermes_match.record(_task([_candidate()]))
    [entry] = _recorded(tmp_path)
    assert entry["paths"] == [PATH.decode()]
    assert entry["choice"] == "apply" and entry["recommendation"] == "strong"
    assert entry["capped_by"] == [] and entry["candidates"] == 1 and entry["best"] is None
    match = entry["match"]
    assert match["release_id"] == RELEASE_ID and match["album"] == "Head Hunters"
    assert match["distance"] < entry["strong_threshold"]
    assert match["missing_tracks"] == 0 and match["unmatched_files"] == 0
    # The overlay weighs the album title at zero, so beets' own list leaves it out; the raw
    # penalties show the files' tag ("Head Hunters (2016 AP)") is not the release's title.
    assert "album" not in dict(match["penalties"])
    assert match["raw_penalties"]["album"] > 0
    assert entry["raw_unavailable"] is None


def test_an_unpinned_skip_records_the_best_candidate_and_its_penalties(tmp_path):
    # Acquisition 93 as it went: the user's preferences, the album tag with "(2016 AP)".
    _configure(tmp_path, SAFETY_OVERLAY)
    _user_preferences()
    _hermes_match.record(_task([_candidate()]))
    [entry] = _recorded(tmp_path)
    assert entry["choice"] == "skip" and entry["recommendation"] != "strong"
    assert entry["match"] is None
    best = entry["best"]
    assert best["release_id"] == RELEASE_ID
    assert best["distance"] >= entry["strong_threshold"]
    assert "album" in dict(best["penalties"]) and "media" in dict(best["penalties"])
    assert entry["capped_by"] == []  # over the threshold: no cap needed to skip it


def test_a_match_short_one_track_names_the_cap(tmp_path):
    _configure(tmp_path, IMPORT_OVERLAY)
    config["match"]["strong_rec_thresh"] = 0.5  # under the threshold, on the score alone
    _hermes_match.record(_task([_candidate(drop=1)]))
    [entry] = _recorded(tmp_path)
    assert entry["choice"] == "skip" and entry["recommendation"] == "medium"
    assert entry["capped_by"] == ["missing_tracks"]
    assert entry["best"]["missing_tracks"] == 1
    assert entry["best"]["distance"] < 0.5


def test_no_candidates_is_recorded_as_such(tmp_path):
    _configure(tmp_path, IMPORT_OVERLAY)
    _hermes_match.record(
        SimpleNamespace(
            paths=[PATH], choice_flag=Action.SKIP, rec=Recommendation.none, candidates=[]
        )
    )
    [entry] = _recorded(tmp_path)
    assert entry["choice"] == "skip" and entry["candidates"] == 0
    assert entry["match"] is None and entry["best"] is None


def test_each_task_is_kept(tmp_path):
    _configure(tmp_path, IMPORT_OVERLAY)
    _hermes_match.record(_task([_candidate()]))
    _hermes_match.record(_task([]))
    assert [e["choice"] for e in _recorded(tmp_path)] == ["apply", "skip"]


def test_an_error_is_recorded_and_never_raised(tmp_path):
    class Broken:
        paths = [PATH]
        choice_flag = Action.APPLY

        @property
        def candidates(self):
            raise RuntimeError("boom")

    _hermes_match.record(Broken())
    [entry] = _recorded(tmp_path)
    assert entry == {"paths": [PATH.decode()], "error": "RuntimeError: boom"}


def test_an_unwritable_file_never_raises(tmp_path, monkeypatch):
    _configure(tmp_path, IMPORT_OVERLAY)
    monkeypatch.setenv(_hermes_match.MATCH_LOG_ENV, str(tmp_path / "missing" / "x.json"))
    _hermes_match.record(_task([_candidate()]))


def test_a_manual_import_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(_hermes_match.MATCH_LOG_ENV)
    _configure(tmp_path, IMPORT_OVERLAY)
    _hermes_match.record(_task([_candidate()]))
    assert _hermes_match._entries == [] and not list(Path(tmp_path).glob("*.json"))


def test_another_beets_loses_only_the_raw_penalties(tmp_path, monkeypatch):
    monkeypatch.setattr(_hermes_match, "RAW_FINGERPRINTS", {"x": "y"})
    _configure(tmp_path, IMPORT_OVERLAY)
    _hermes_match.record(_task([_candidate()]))
    [entry] = _recorded(tmp_path)
    assert "changed" in entry["raw_unavailable"]
    assert entry["match"]["distance"] < entry["strong_threshold"]
    assert "raw_penalties" not in entry["match"]


def test_a_quiet_beet_import_writes_the_record(tmp_path):
    """The listener runs in the agent's own kind of process: a quiet `beet import` with the
    plugin loaded. No metadata source is loaded, so beets has no candidate and skips."""
    import os
    import subprocess
    import sys

    from test_backports import _flac

    download = tmp_path / "Artist - Album"
    download.mkdir()
    for n in (1, 2):
        _flac(download / f"0{n}.flac", f"Track {n}")
    beetsdir = tmp_path / "beets"
    beetsdir.mkdir()
    (beetsdir / "config.yaml").write_text(
        f"directory: {(tmp_path / 'music').as_posix()}\n"
        f"library: {(beetsdir / 'library.db').as_posix()}\n"
        "plugins: hermes\n"
        "import:\n  copy: yes\n  quiet_fallback: skip\n",
        encoding="utf-8",
    )
    log = tmp_path / "job.match.json"
    result = subprocess.run(
        [sys.executable, "-m", "beets", "import", "-q", "-I", str(download)],
        capture_output=True,
        text=True,
        env={**os.environ, "BEETSDIR": str(beetsdir), _hermes_match.MATCH_LOG_ENV: str(log)},
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    [entry] = json.loads(log.read_text(encoding="utf-8"))
    assert entry["choice"] == "skip" and entry["candidates"] == 0
    assert entry["paths"] == [str(download)]
    assert not (tmp_path / "music").exists()
