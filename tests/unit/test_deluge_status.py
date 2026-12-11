"""Deluge's torrent states reduced to the client-neutral status the observer acts on."""

from __future__ import annotations

import pytest

from hermes.integrations.deluge import _status
from hermes.integrations.torrents import Phase


def raw(state: str, *, finished: bool = False, **kw: object) -> dict[str, object]:
    return {
        "name": "Artist - Album (2001) [FLAC]",
        "state": state,
        "is_finished": finished,
        "save_path": "/downloads/complete/hermes/",
        "total_done": 10,
        "total_wanted": 20,
        "num_seeds": None,  # Deluge can answer null for a torrent it has not announced yet
        **kw,
    }


@pytest.mark.parametrize(
    ("state", "phase"),
    [
        ("Downloading", Phase.ACTIVE),
        ("Seeding", Phase.ACTIVE),
        ("Queued", Phase.WAITING),
        ("Paused", Phase.WAITING),
        ("Checking", Phase.BUSY),
        ("Allocating", Phase.BUSY),
        ("Moving", Phase.BUSY),
        ("Error", Phase.ERROR),
        ("Something New", Phase.WAITING),  # an unknown state waits; the stall clock decides
    ],
)
def test_states_map_to_phases(state: str, phase: Phase) -> None:
    assert _status(raw(state)).phase == phase


def test_a_finished_torrent_held_in_the_queue_is_complete() -> None:
    """Over the seeding slot limit, or paused at its ratio: done, though not Seeding."""
    for state in ("Queued", "Paused", "Seeding"):
        status = _status(raw(state, finished=True))
        assert status.complete and status.phase != Phase.BUSY


def test_paths_and_counts() -> None:
    status = _status(raw("Downloading"))
    assert status.save_path == "/downloads/complete/hermes/"
    assert status.content_path == "/downloads/complete/hermes/Artist - Album (2001) [FLAC]"
    assert (status.total_done, status.total_wanted, status.num_seeds) == (10, 20, 0)
