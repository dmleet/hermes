"""Fixes the beets-hermes image carries ahead of a beets release. Applied when the hermes
plugin loads, so they cover every `beet` process that lists it, the agent's imports and
manual ones alike.

Each backport names the beets release it was written against and fingerprints the beets
code it relies on. `tests/test_backports.py` runs inside the image before it is pushed and
fails when the image carries another release or that code has changed, so a beets update
means re-checking the backport (and deleting it once beets has the fix), not carrying it
forward blind.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import os
import shutil
from collections.abc import Callable
from typing import Any

from beets.util import get_temp_filename, syspath
from beets.util.artresizer import ArtResizer

# -- fetchart cover_format deletes the original image in the import source ---------------
#
# `ArtResizer.reformat` converts an image by writing `<stem>.<new ext>` beside it and then
# unlinking its input. fetchart calls it on the candidate's own path when the image needs a
# format change and nothing else (`Candidate._resize`, ImageAction.REFORMAT): with
# `cover_format: JPEG`, a PNG within `maxwidth`. For the filesystem source that path is the
# file in the folder being imported, so `beet import` in copy mode deleted the original
# from a seeding torrent and left the converted JPEG beside it (acquisition 89,
# 2026-12-11: the torrent went to missingFiles). A resize writes a temporary file first and
# the conversion runs on that, which is why only small covers were hit.
#
# The fix: convert a temporary copy, so the input is never removed and nothing is written
# beside it. Dropped once beets converts without touching the source.
# Upstream: not yet reported.
REFORMAT_WRITTEN_FOR = "2.14.1"
# sha256 of the beets code this backport relies on, as `inspect.getsource` returns it:
# the method it wraps, and the fetchart method that calls it on the source file.
REFORMAT_FINGERPRINTS = {
    "beets.util.artresizer.ArtResizer.reformat": (
        "6016a64377d965cd4a2b2364695f435b3439e13e34a416a5776f8a0cd6c1741e"
    ),
    "beetsplug.fetchart.Candidate._resize": (
        "32db08eb0441f31b4a73f88be2e05039c52b02b536ae964aca95d0abc4f4b6b6"
    ),
}

_original_reformat: Callable[..., Any] = ArtResizer.reformat


def _reformat_a_copy(
    self: ArtResizer, path_in: bytes, new_format: str, deinterlaced: bool = True
) -> bytes:
    """`ArtResizer.reformat` run on a temporary copy of ``path_in``. Returns the converted
    file (also temporary), or ``path_in`` itself when there is nothing to convert with or
    the conversion failed, as the original does."""
    if not self.local:
        return path_in
    copy = get_temp_filename(__name__, "reformat_", path_in)
    shutil.copyfile(syspath(path_in), syspath(copy))
    result: bytes = _original_reformat(self, copy, new_format, deinterlaced)
    if result == copy:  # the conversion failed and the original returned its input
        with contextlib.suppress(OSError):
            os.unlink(syspath(copy))
        return path_in
    return result


def fingerprints() -> dict[str, str]:
    """The current sha256 of each piece of beets code ``REFORMAT_FINGERPRINTS`` pins."""
    from beetsplug.fetchart import Candidate

    sources = {
        "beets.util.artresizer.ArtResizer.reformat": inspect.getsource(_original_reformat),
        "beetsplug.fetchart.Candidate._resize": inspect.getsource(Candidate._resize),
    }
    return {name: hashlib.sha256(src.encode()).hexdigest() for name, src in sources.items()}


def apply() -> None:
    ArtResizer.reformat = _reformat_a_copy  # type: ignore[method-assign]


def applied() -> bool:
    return ArtResizer.reformat is _reformat_a_copy
