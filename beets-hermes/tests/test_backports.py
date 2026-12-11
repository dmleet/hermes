"""The beets fixes the image carries (beetsplug/_hermes_backports.py), against real beets.
These run inside the image before it is pushed, so a beets update that changes the code a
backport relies on fails the build instead of shipping."""

from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import beets
import pytest
from beets.util.artresizer import ArtResizer

from beetsplug import _hermes_backports
from beetsplug.hermes import config_problems

JPEG_MAGIC = b"\xff\xd8\xff"

needs_image_backend = pytest.mark.skipif(
    not ArtResizer.shared.local,
    reason="no local image backend (Pillow or ImageMagick); the beets image has both",
)


def _png(path: Path, size: int = 64) -> None:
    """A small valid RGB PNG, well under any maxwidth, written without an image library."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = b"".join(b"\0" + bytes([200, 40, 40]) * size for _ in range(size))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def _flac(path: Path, title: str) -> None:
    """A minimal valid FLAC (STREAMINFO only) tagged as one track of one album."""
    from mediafile import MediaFile

    streaminfo = (
        struct.pack(">HH", 4096, 4096)
        + b"\0" * 6
        + struct.pack(">Q", (44100 << 44) | (1 << 41) | (15 << 36))
        + b"\0" * 16
    )
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + streaminfo)
    tags = MediaFile(str(path))
    tags.title, tags.artist, tags.albumartist, tags.album = title, "Artist", "Artist", "Album"
    tags.save()


def _snapshot(folder: Path) -> dict[str, str]:
    """Every file under ``folder`` by relative name, with its sha256."""
    return {
        str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def test_the_backport_is_pinned_to_the_beets_it_was_written_for() -> None:
    """Fails on a beets update on purpose: check whether beets still converts the source
    file in place (fetchart `Candidate._resize` -> `ArtResizer.reformat`). If it does,
    re-read the backport against the new code and update the version and fingerprints; if
    beets fixed it, delete the backport."""
    assert beets.__version__ == _hermes_backports.REFORMAT_WRITTEN_FOR, (
        f"beets {beets.__version__}, backport written for "
        f"{_hermes_backports.REFORMAT_WRITTEN_FOR}: re-check beetsplug/_hermes_backports.py"
    )
    assert _hermes_backports.fingerprints() == _hermes_backports.REFORMAT_FINGERPRINTS, (
        "the beets code the fetchart backport relies on has changed: "
        "re-check beetsplug/_hermes_backports.py"
    )


def test_loading_the_plugin_applies_it_and_the_health_check_watches() -> None:
    assert _hermes_backports.applied()
    assert not any("backport" in p for p in config_problems())
    patched = ArtResizer.reformat
    try:
        ArtResizer.reformat = _hermes_backports._original_reformat  # type: ignore[method-assign]
        assert any("fetchart backport" in p for p in config_problems())
    finally:
        ArtResizer.reformat = patched  # type: ignore[method-assign]


@needs_image_backend
def test_reformat_converts_a_copy_and_leaves_its_input(tmp_path: Path) -> None:
    source = tmp_path / "download"
    source.mkdir()
    png = source / "Artist - Album.png"
    _png(png)
    before = _snapshot(source)
    result = ArtResizer.shared.reformat(bytes(png), "JPEG")
    assert _snapshot(source) == before  # no PNG removed, no JPEG written beside it
    converted = Path(os.fsdecode(result))
    assert converted.suffix == ".jpg" and converted.parent != source
    assert converted.read_bytes().startswith(JPEG_MAGIC)


@needs_image_backend
def test_an_import_with_cover_format_leaves_the_download_folder_untouched(tmp_path: Path) -> None:
    """The acquisition 89 case end to end: a copy-mode `beet import` of a folder whose cover
    is a PNG within maxwidth, with `cover_format: JPEG`. The library gets a JPEG cover; the
    folder (a seeding torrent's files) stays byte for byte what it was."""
    download = tmp_path / "Artist - Album (2025) [FLAC]"
    download.mkdir()
    for n in (1, 2):
        _flac(download / f"0{n}.flac", f"Track {n}")
    _png(download / "Artist - Album.png")  # not a cover name, so the fallback picks it
    before = _snapshot(download)

    beetsdir = tmp_path / "beets"
    beetsdir.mkdir()
    (beetsdir / "config.yaml").write_text(
        f"directory: {(tmp_path / 'music').as_posix()}\n"
        f"library: {(beetsdir / 'library.db').as_posix()}\n"
        "plugins: fetchart hermes\n"
        "art_filename: cover\n"
        "import:\n  copy: yes\n  move: no\n  write: yes\n"
        "fetchart:\n  cover_format: JPEG\n  maxwidth: 3000\n  sources: [filesystem]\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "beets", "import", "-q", "-A", str(download)],
        capture_output=True,
        text=True,
        env={**os.environ, "BEETSDIR": str(beetsdir)},
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr

    assert _snapshot(download) == before
    covers = list((tmp_path / "music").rglob("cover.*"))
    assert [c.suffix for c in covers] == [".jpg"], (covers, result.stderr)
    assert covers[0].read_bytes().startswith(JPEG_MAGIC)
