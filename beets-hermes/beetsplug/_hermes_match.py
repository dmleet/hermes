"""Why each import landed where it did: beets' score for the release it was given.

A quiet `beet import` prints "Skipping." and nothing more, so a skip at 93% looked the same
as one at 50% and the reason took an interactive re-run in the pod. The hermes plugin is
loaded in every `beet` process that lists it, the agent's import subprocesses included, and
listens on `import_task_choice`: after beets has chosen what to do with a folder, and
before duplicates are resolved. For an agent job (the agent sets ``MATCH_LOG_ENV`` to the
file to write) it records, per import task:

- the task's paths, the choice (apply, asis, skip) and beets' recommendation, with the
  `max_rec` keys that capped it: a match short one track is skipped at 97% as surely as at
  90%;
- the applied match, or on a skip the best candidate (or none): release, distance, the
  weighted penalties beets shows, and the raw penalties, which include the fields the
  pinned overlay weighs at zero. beets' `Distance.items()` leaves a zero-weighted field
  out, so only the raw ones show that the files' tags describe a sibling edition.

The raw penalties are read from the private `Distance._penalties`, so they are pinned to the
beets release and a fingerprint of the class, as the backports are. A mismatch costs only
the raw penalties: the rest is still recorded, and the import goes on. Nothing here may
fail an import: an exception in a listener would end beets' pipeline, so every error is
recorded in the entry instead.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
from pathlib import Path
from typing import Any

import beets
from beets import config
from beets.autotag.distance import Distance
from beets.util import displayable_path

# The agent sets this on each `beet import` it runs; a manual import has no file to write.
MATCH_LOG_ENV = "HERMES_MATCH_LOG"

RAW_WRITTEN_FOR = "2.14.1"
# sha256 of `inspect.getsource(Distance)`: `_penalties` (key -> list of unweighted penalties
# in 0..1) and `tracks` (TrackInfo -> Distance) are read directly.
RAW_FINGERPRINTS = {
    "beets.autotag.distance.Distance": (
        "7600eeac508494db3f1f63265d9af4ae30b385cd23ecfb627c99892274bb94e2"
    ),
}

_entries: list[dict[str, Any]] = []


def fingerprints() -> dict[str, str]:
    """The current sha256 of each piece of beets code ``RAW_FINGERPRINTS`` pins."""
    source = inspect.getsource(Distance)
    return {"beets.autotag.distance.Distance": hashlib.sha256(source.encode()).hexdigest()}


def raw_unavailable() -> str | None:
    """Why the raw penalties cannot be read in this beets, or None when they can."""
    if beets.__version__ != RAW_WRITTEN_FOR:
        return f"beets {beets.__version__}; the raw penalties were written for {RAW_WRITTEN_FOR}"
    if fingerprints() != RAW_FINGERPRINTS:
        return "beets' Distance class has changed; the raw penalties are not read"
    return None


def _round(value: float) -> float:
    return round(float(value), 4)


def _raw(dist: Distance) -> dict[str, float]:
    """Each penalised key's mean unweighted penalty, zero-weighted keys included."""
    penalties: dict[str, list[float]] = dist._penalties
    return {k: _round(sum(v) / len(v)) for k, v in sorted(penalties.items()) if v and sum(v)}


def _track_counts(dist: Distance, raw: bool) -> dict[str, int]:
    """How many tracks each track-level key penalised (weighted, or raw)."""
    counts: dict[str, int] = {}
    for track_dist in dist.tracks.values():
        keys = _raw(track_dist) if raw else dict(track_dist.items())
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def describe(match: Any, *, raw: bool) -> dict[str, Any]:
    """One candidate: the release and how far the files are from it."""
    info = match.info
    dist: Distance = match.distance
    described: dict[str, Any] = {
        "release_id": info.get("album_id") or info.get("track_id"),
        "artist": info.get("artist"),
        "album": info.get("album") or info.get("title"),
        "media": info.get("media"),
        "country": info.get("country"),
        "year": info.get("year"),
        "label": info.get("label"),
        "catalognum": info.get("catalognum"),
        "distance": _round(dist.distance),
        "penalties": [[k, _round(v)] for k, v in dist.items()],
        "track_penalties": _track_counts(dist, raw=False),
        "missing_tracks": len(getattr(match, "extra_tracks", None) or []),
        "unmatched_files": len(getattr(match, "extra_items", None) or []),
    }
    if raw:
        described["raw_penalties"] = _raw(dist)
        described["raw_track_penalties"] = _track_counts(dist, raw=True)
    return described


def capped_by(match: Any, rec: Any) -> list[str]:
    """The `max_rec` keys that held a match under the strong threshold below "strong"."""
    strong = config["match"]["strong_rec_thresh"].as_number()
    if match is None or rec is None or int(rec) >= 3 or match.distance.distance >= strong:
        return []
    keys = set(match.distance.keys())
    for track_dist in match.distance.tracks.values():
        keys.update(track_dist.keys())
    max_rec = config["match"]["max_rec"]
    names = {"none": 0, "low": 1, "medium": 2, "strong": 3}
    return sorted(k for k in keys if k in max_rec and names.get(max_rec[k].as_str(), 3) < 3)


def entry(task: Any) -> dict[str, Any]:
    """What one import task's choice was, and the match behind it."""
    unavailable = raw_unavailable()
    choice = getattr(task, "choice_flag", None)
    rec = getattr(task, "rec", None)
    candidates = list(getattr(task, "candidates", None) or [])
    applied = getattr(task, "match", None) if getattr(choice, "name", "") == "APPLY" else None
    best = applied if applied is not None else (candidates[0] if candidates else None)
    return {
        "paths": [displayable_path(p) for p in getattr(task, "paths", None) or []],
        "choice": getattr(choice, "name", str(choice)).lower(),
        "recommendation": getattr(rec, "name", None),
        "strong_threshold": config["match"]["strong_rec_thresh"].as_number(),
        "capped_by": capped_by(best, rec),
        "candidates": len(candidates),
        "match": describe(applied, raw=unavailable is None) if applied is not None else None,
        "best": (
            describe(best, raw=unavailable is None)
            if applied is None and best is not None
            else None
        ),
        "raw_unavailable": unavailable,
    }


def _write(path: str) -> None:
    target = Path(path)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(_entries, indent=1), encoding="utf-8")
    os.replace(tmp, target)


def record(task: Any) -> None:
    """The `import_task_choice` listener. Never raises."""
    path = os.environ.get(MATCH_LOG_ENV)
    if not path:
        return
    try:
        _entries.append(entry(task))
    except Exception as exc:  # noqa: BLE001 - a listener's exception ends the import
        try:
            paths = [displayable_path(p) for p in getattr(task, "paths", None) or []]
        except Exception:  # noqa: BLE001
            paths = []
        _entries.append({"paths": paths, "error": f"{type(exc).__name__}: {exc}"})
    with contextlib.suppress(Exception):  # the record is best effort; the import is not
        _write(path)
