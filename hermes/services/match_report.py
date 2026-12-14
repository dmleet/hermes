"""beets' score for an import, in words for the acquisition page (pure).

The agent returns, per import task, what beets chose and the match behind it
(`beetsplug/_hermes_match.py`): the applied match, or on a skip the best candidate. These
lines take the place of "quiet mode probably skipped it", and of the interactive re-run in
the pod it took to learn the score and the fields that cost it.
"""

from __future__ import annotations

from typing import Any

# The `max_rec` keys beets caps a match by, as the page says them.
_CAPS = {
    "missing_tracks": "{missing} missing",
    "unmatched_tracks": "{unmatched} left over",
}
# Penalty keys as beets names them, as the page says them.
_NAMES = {
    "album_id": "release id",
    "albumdisambig": "disambiguation",
    "catalognum": "catalogue number",
    "mediums": "disc count",
    "missing_tracks": "missing tracks",
    "unmatched_tracks": "files left over",
    "track_length": "length",
    "track_title": "title",
    "track_index": "track number",
    "track_artist": "track artist",
    "track_id": "recording id",
    "medium": "disc number",
    "data_source": "data source",
}
_SHOWN_PENALTIES = 4


def _name(key: str) -> str:
    return _NAMES.get(key, key.replace("_", " "))


def _percent(candidate: dict[str, Any]) -> str:
    return f"{(1 - float(candidate.get('distance') or 0)) * 100:.1f}%"


def release_label(candidate: dict[str, Any]) -> str:
    """'Artist - Album (Hybrid SACD (CD layer), 2016, US, 4908b149)'."""
    details = [
        str(candidate[k])
        for k in ("media", "year", "country", "label")
        if candidate.get(k) not in (None, "", 0)
    ]
    release_id = str(candidate.get("release_id") or "")
    if release_id:
        details.append(release_id[:8])
    name = f"{candidate.get('artist') or '?'} - {candidate.get('album') or '?'}"
    return f"{name} ({', '.join(details)})" if details else name


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def penalties(candidate: dict[str, Any]) -> list[str]:
    """What cost the match, weightiest first, as beets weighs them: its album-level keys,
    then the track-level ones with how many tracks each touched."""
    shown = [_name(k) for k, _ in candidate.get("penalties") or [] if k != "tracks"]
    for key, count in (candidate.get("track_penalties") or {}).items():
        shown.append(f"{_name(key)} on {_plural(int(count), 'track')}")
    return shown[:_SHOWN_PENALTIES]


def _cap(entry: dict[str, Any], candidate: dict[str, Any]) -> str:
    missing = _plural(int(candidate.get("missing_tracks") or 0), "track")
    unmatched = _plural(int(candidate.get("unmatched_files") or 0), "file")
    parts = [
        _CAPS.get(k, "{key}").format(missing=missing, unmatched=unmatched, key=_name(k))
        for k in entry.get("capped_by") or []
    ]
    return " and ".join(parts)


def entry_line(entry: dict[str, Any]) -> str:
    """One import task, as the page says it."""
    if entry.get("error"):
        return f"beets' match was not recorded ({entry['error']})"
    choice = entry.get("choice")
    match = entry.get("match")
    if choice == "apply" and match:
        return f"beets: {_percent(match)} against {release_label(match)}"
    if choice == "asis":
        return "beets imported it as-is, with the files' own tags"
    best = entry.get("best")
    if not best:
        return "skipped: beets found no candidate release"
    cap = _cap(entry, best)
    if cap:
        return f"skipped: {_percent(best)} but {cap}, against {release_label(best)}"
    cost = penalties(best)
    because = f" ({', '.join(cost)})" if cost else ""
    return f"skipped: best {_percent(best)}{because} against {release_label(best)}"


def lines(match: list[dict[str, Any]] | None) -> list[str]:
    """Every task's line, skips first: a skip is why something is missing."""
    entries = [e for e in match or [] if isinstance(e, dict)]
    skipped = [e for e in entries if e.get("choice") != "apply"]
    applied = [e for e in entries if e.get("choice") == "apply"]
    return [entry_line(e) for e in skipped + applied]


def applied(match: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [e for e in match or [] if isinstance(e, dict) and e.get("choice") == "apply"]


def duplicate_skipped(import_log: list[str]) -> bool:
    """beets' import log names a folder it skipped as a duplicate of a library album. The
    choice beets records comes before duplicates are resolved, so an "apply" can end here."""
    return any(line.startswith("duplicate-skip") for line in import_log)
