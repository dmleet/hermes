"""beets' score for an import, in words (hermes/services/match_report.py). The entries are
shaped as the beets agent writes them (beets-hermes/beetsplug/_hermes_match.py)."""

from hermes.services import match_report

GB_CD = {
    "release_id": "1e50ca76-8da8-4377-b722-6c77396f757c",
    "artist": "Herbie Hancock",
    "album": "Head Hunters",
    "media": "CD",
    "country": "GB",
    "year": 2011,
    "label": "Legacy",
    "catalognum": "88697843472",
    "distance": 0.066,
    "penalties": [["album", 0.041], ["media", 0.013], ["country", 0.012]],
    "track_penalties": {},
    "missing_tracks": 0,
    "unmatched_files": 0,
}
AP = {
    **GB_CD,
    "release_id": "4908b149-5db4-4d4b-a088-aaa2260bf975",
    "media": "Hybrid SACD (CD layer)",
    "country": "US",
    "year": 2016,
    "label": "Analogue Productions",
    "distance": 0.0218,
    "penalties": [["tracks", 0.02]],
    "track_penalties": {"track_length": 2},
}


def _entry(choice, *, match=None, best=None, capped_by=(), candidates=1):
    return {
        "paths": ["/downloads/x"],
        "choice": choice,
        "recommendation": "strong" if choice == "apply" else "medium",
        "strong_threshold": 0.04,
        "capped_by": list(capped_by),
        "candidates": candidates,
        "match": match,
        "best": best,
        "raw_unavailable": None,
    }


def test_acquisition_93_as_it_went() -> None:
    [line] = match_report.lines([_entry("skip", best=GB_CD)])
    assert line == (
        "skipped: best 93.4% (album, media, country) against "
        "Herbie Hancock - Head Hunters (CD, 2011, GB, Legacy, 1e50ca76)"
    )


def test_an_applied_match() -> None:
    [line] = match_report.lines([_entry("apply", match=AP)])
    assert line == (
        "beets: 97.8% against Herbie Hancock - Head Hunters "
        "(Hybrid SACD (CD layer), 2016, US, Analogue Productions, 4908b149)"
    )


def test_a_match_short_one_track_says_so_not_its_score_alone() -> None:
    short = {**AP, "missing_tracks": 1, "penalties": [["missing_tracks", 0.03]]}
    [line] = match_report.lines([_entry("skip", best=short, capped_by=["missing_tracks"])])
    assert line.startswith("skipped: 97.8% but 1 track missing, against Herbie Hancock")


def test_files_left_over_and_track_penalties_are_named() -> None:
    over = {**GB_CD, "unmatched_files": 2}
    line = match_report.entry_line(_entry("skip", best=over, capped_by=["unmatched_tracks"]))
    assert "but 2 files left over," in line
    line = match_report.entry_line(_entry("skip", best={**AP, "distance": 0.2}))
    assert "(length on 2 tracks)" in line


def test_no_candidate_an_error_and_as_is() -> None:
    assert match_report.entry_line(_entry("skip", candidates=0)) == (
        "skipped: beets found no candidate release"
    )
    assert "not recorded (RuntimeError: boom)" in match_report.entry_line(
        {"paths": [], "error": "RuntimeError: boom"}
    )
    assert "as-is" in match_report.entry_line(_entry("asis"))


def test_skips_come_first() -> None:
    said = match_report.lines([_entry("apply", match=AP), _entry("skip", best=GB_CD)])
    assert said[0].startswith("skipped:") and said[1].startswith("beets:")
    assert match_report.lines(None) == [] and match_report.lines([]) == []


def test_a_duplicate_skip_is_read_from_the_import_log() -> None:
    assert match_report.duplicate_skipped(["import started x", "duplicate-skip /downloads/x"])
    assert not match_report.duplicate_skipped(["import started x", "skip /downloads/x"])
