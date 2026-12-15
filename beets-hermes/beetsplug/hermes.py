"""beets-hermes: the HTTP interface between Hermes and beets.

Reads answer library questions (is this release group owned, at what quality) through
beets' public ``Library`` query API. Writes run the ordinary ``beet import`` command as a
subprocess, one job at a time, and expose job status. Hermes never opens the library
database itself.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import beets
import confuse
from beets import config
from beets.dbcore import query as dbq
from beets.library import Album, Library
from beets.plugins import BeetsPlugin
from beets.ui import Subcommand
from beets.util import displayable_path

from beetsplug import _hermes_backports, _hermes_match

# Before anything runs: every `beet` process that loads this plugin gets the backports.
_hermes_backports.apply()

# The HTTP contract between Hermes and this agent. Bump when a route, its request body or
# its response shape changes in a way an older Hermes would misread; Hermes refuses to
# import against an agent whose agent_api differs from the one it was built for.
# 2: POST /import takes release_group_id; a job may finish refused, without running beets.
# 3: POST /inspect (the files' own tags, for an album Hermes did not search for); /healthz
#    reports beets' `ignore` patterns; every import runs with the safety overlay.
# 4: POST /inspect also counts the edition tags (`tags`) and lists each file's audio
#    (`audio`): Hermes reads them for every import to choose the edition.
AGENT_API = 4


def _plugin_version() -> str:
    try:
        from importlib.metadata import version

        return version("beets-hermes")
    except Exception:  # noqa: BLE001 - a source checkout without metadata
        return "0"


LOG_TAIL_LINES = 50
LOSSLESS_FORMATS = {"FLAC", "ALAC", "WAV", "AIFF", "APE", "WavPack", "DSF"}
ACQUISITION_FIELD = "hermes_acquisition"


# -- library reads ----------------------------------------------------------------


def _field_query(field: str, value: str, *, exact: bool = True) -> dbq.FieldQuery:
    """Build a query object instead of a query string, so values with spaces, colons or
    slashes are matched literally. Flexible attributes must use the slow (Python) path."""
    fast = field in Album._fields
    cls = dbq.MatchQuery if exact else dbq.SubstringQuery
    return cls(field, value, fast=fast)


def quality_summary(album: Album) -> dict[str, Any]:
    items = list(album.items())
    formats = sorted({str(i.format) for i in items if i.format})
    bitdepths = [int(i.bitdepth) for i in items if i.bitdepth]
    samplerates = [int(i.samplerate) for i in items if i.samplerate]
    lossy = sum(1 for i in items if i.format and str(i.format) not in LOSSLESS_FORMATS)
    return {
        "items": len(items),
        "formats": formats,
        "min_bitdepth": min(bitdepths) if bitdepths else None,
        "min_samplerate": min(samplerates) if samplerates else None,
        "lossy_items": lossy,
    }


def _album_path(album: Album) -> str | None:
    try:
        return displayable_path(album.item_dir()) if album.id is not None else None
    except ValueError:  # an album row with no items
        return None


def album_to_dict(album: Album) -> dict[str, Any]:
    return {
        "id": album.id,
        "mb_albumid": album.mb_albumid or None,
        "mb_releasegroupid": album.mb_releasegroupid or None,
        "albumartist": album.albumartist,
        "album": album.album,
        "year": album.year or None,
        "original_year": album.original_year or None,
        "path": _album_path(album),
        "added": album.added,
        ACQUISITION_FIELD: album.get(ACQUISITION_FIELD),
        "quality": quality_summary(album),
    }


def _music_dir(lib: Library) -> AbstractContextManager[Any]:
    """beets 2.14 stores item paths relative to the library directory and resolves them
    through a context variable that `Library()` binds on the thread that opened it. The
    agent answers on worker threads, which start without it, and would hand Hermes the
    stored relative path ("Tool/Fear Inoculum"), which Hermes then reads as outside the
    library. Bind it for the duration of each read. Older beets have no such helper and
    store absolute paths, so nothing is needed there."""
    bind = getattr(lib, "music_dir_context", None)
    return bind() if bind is not None else contextlib.nullcontext()


class LibraryReader:
    """Read-only questions Hermes asks about the library."""

    def __init__(self, lib: Library) -> None:
        self._lib = lib

    def _albums(self, query: dbq.Query) -> list[dict[str, Any]]:
        with _music_dir(self._lib):
            return [album_to_dict(a) for a in self._lib.albums(query)]

    def release_group(self, mbid: str) -> list[dict[str, Any]]:
        return self._albums(_field_query("mb_releasegroupid", mbid))

    def release(self, mbid: str) -> list[dict[str, Any]]:
        return self._albums(_field_query("mb_albumid", mbid))

    def acquisition(self, acquisition_id: str) -> list[dict[str, Any]]:
        return self._albums(_field_query(ACQUISITION_FIELD, acquisition_id))

    def search(self, artist: str | None, album: str | None) -> list[dict[str, Any]]:
        parts: list[dbq.Query] = []
        if artist:
            parts.append(_field_query("albumartist", artist, exact=False))
        if album:
            parts.append(_field_query("album", album, exact=False))
        if not parts:
            return []
        return self._albums(dbq.AndQuery(parts))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _flag(name: str, problems: list[str]) -> bool:
    """Read import.<name> as a bool. A value confuse cannot read as a bool is reported as a
    problem rather than crashing the health check."""
    try:
        return bool(config["import"][name].get(bool))
    except confuse.NotFoundError:
        return False
    except confuse.ConfigError as exc:
        problems.append(f"import.{name} is unreadable: {exc}")
        return False


def config_problems() -> list[str]:
    """Reasons the current beets config would alter or remove the seeded files on import."""
    problems: list[str] = []
    if not _flag("copy", problems):
        problems.append(
            "import.copy is false: beets would import in place and retag the seeded files"
        )
    if _flag("move", problems):
        problems.append("import.move is true: beets would move files out of the seeding location")
    if _flag("link", problems):
        problems.append("import.link is true: symlinked imports are retagged in place")
    if _flag("hardlink", problems):
        problems.append("import.hardlink is true: hardlinked imports share the seeded inode")
    if _flag("delete", problems):
        problems.append("import.delete is true: beets would delete the seeded files after copying")
    if not _hermes_backports.applied():
        problems.append(
            "the fetchart backport is not applied: converting a cover to cover_format would "
            "delete the original from the download folder"
        )
    return problems


# Passed to every Hermes import with `beet -c`, on top of the user's config. A Hermes
# import carries a release id chosen from the files (track count, disc layout, medium),
# so there is one candidate and `match.preferred` cannot order anything; it can only
# lower that candidate's score. A correct CD from a country not in the list scored
# "medium" on those two penalties alone and quiet mode skipped it. The same goes for the
# fields read from the uploader's tags that describe the edition or the packaging (album
# title, disc count, each file's disc number, year, label, catalogue number, country,
# media, disambiguation, and the MusicBrainz album and track ids): they say how the
# files were tagged, not what is on them, and `from_scratch` discards them. A 2-CD set
# tagged as two albums, "... (CD 1)" and "... (CD 2)", every file disc 1 of 1, scored
# 90.6% on its correct release, mostly on the 17 second-disc files' disc number; a CD
# tagged with another country's release id of the same tracks scored 82.1% on the id
# alone. Against a given release an id can only cost: a match adds nothing. What still
# decides the match: the artist, every track's title, length and index (per disc or per
# release), and `max_rec` on missing or unmatched tracks. The disc number and track id
# keep a token weight rather than none: beets also uses these weights to assign files to
# tracks, and at zero a two-disc edition with the same titles on both discs (stereo and
# mono, say) had every file put on the other disc. At 0.01 they break that tie and cost
# a correct import well under a point. Only a pinned import uses these preferences and
# weights (`_command`): without a release id beets searches, and these fields are what
# order its candidates; both overlays leave out the SACD layers (IGNORED_MEDIA below).
# Manual imports do not use them either and keep the preferences and weights.
# The `import` block (SAFETY_OVERLAY, alone for an unpinned import) restates the settings
# that keep seeded files untouched and an unsure match out of the library:
# `config_problems` reads the config the agent loaded at start, and an edit made while it
# runs would otherwise reach `beet import` unchecked.
# MusicBrainz lists a hybrid SACD as a CD layer plus one or two SACD layers, each with
# the whole track list, and a pure SACD as stereo plus multichannel media. A rip holds one
# of them, so beets counts the rest as missing tracks (a 4-file rip of a hybrid "misses"
# 8) and quiet mode skips it. Both overlays leave these out, so a hybrid counts as its CD
# layer and a pure SACD as its stereo one; the tracks are the same on every layer.
# Spelled as MusicBrainz spells them (beets compares exactly). Hermes counts tracks with
# the same list (`hermes.integrations.musicbrainz.IGNORED_MEDIA`; a Hermes test reads this
# one). The overlay's list replaces any in the user's config, as `beet -c` does with lists.
IGNORED_MEDIA = (
    "Hybrid SACD (SACD layer)",
    "Hybrid SACD (SACD layer, 2 channels)",
    "Hybrid SACD (SACD layer, multichannel)",
    "SACD (multichannel)",
    "SHM-SACD (multichannel)",
)
_IGNORED_MEDIA_YAML = "  ignored_media: [" + ", ".join(f'"{m}"' for m in IGNORED_MEDIA) + "]\n"

SAFETY_OVERLAY = f"""\
# Written by hermes-agent at start; do not edit. Every Hermes import runs with `beet -c`
# this file or the full overlay: seeded files stay untouched, an unsure match is skipped.
import:
  copy: yes
  move: no
  link: no
  hardlink: no
  delete: no
  quiet_fallback: skip
match:
{_IGNORED_MEDIA_YAML}"""

IMPORT_OVERLAY = f"""\
# Written by hermes-agent at start; do not edit. Pinned Hermes imports run with `beet -c`
# this file: the release id is already chosen, so candidate preferences only cost
# confidence, and edition, disc and id tags describe the uploader's tagging, not the audio.
import:
  copy: yes
  move: no
  link: no
  hardlink: no
  delete: no
  quiet_fallback: skip
match:
  preferred:
    media: []
    countries: []
  distance_weights:
    album: 0.0
    mediums: 0.0
    medium: 0.01
    year: 0.0
    label: 0.0
    catalognum: 0.0
    country: 0.0
    media: 0.0
    albumdisambig: 0.0
    album_id: 0.0
    track_id: 0.01
{_IGNORED_MEDIA_YAML}"""


class JobStore:
    """Runs import jobs sequentially on one worker thread; persists outcomes to jobs.json."""

    def __init__(
        self,
        jobs_dir: Path,
        beet_command: list[str],
        log: Any = None,
        import_timeout: float = 3600.0,
    ) -> None:
        self.jobs_dir = jobs_dir
        self.beet_command = beet_command
        self._log = log
        self.import_timeout = import_timeout
        self._jobs: dict[str, dict[str, Any]] = {}
        self._order: deque[str] = deque()
        self._lock = threading.Lock()
        self._queue: queue.Queue[str] = queue.Queue()
        self.busy = False
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.overlay = self.jobs_dir / "import-overlay.yaml"
        self.overlay.write_text(IMPORT_OVERLAY, encoding="utf-8")
        self.safety_overlay = self.jobs_dir / "import-safety.yaml"
        self.safety_overlay.write_text(SAFETY_OVERLAY, encoding="utf-8")
        self._load()
        threading.Thread(target=self._worker, name="hermes-import-worker", daemon=True).start()

    # -- persistence -------------------------------------------------------
    @property
    def _state_path(self) -> Path:
        return self.jobs_dir / "jobs.json"

    def _load(self) -> None:
        if not self._state_path.exists():
            return
        try:
            records = json.loads(self._state_path.read_text())
        except ValueError:
            # A crash mid-write can leave a truncated file; keep it for inspection and go on.
            self._state_path.replace(self._state_path.with_suffix(".corrupt"))
            if self._log:
                self._log.warning("hermes-agent: jobs.json was unreadable; moved aside")
            return
        for job in records:
            if job["status"] != "finished":
                job.update(
                    status="finished", finished_at=_now(), error="interrupted by agent restart"
                )
            self._jobs[job["job_id"]] = job
            self._order.appendleft(job["job_id"])

    def _save(self) -> None:
        with self._lock:
            records = [self._jobs[j] for j in reversed(self._order)]
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(records, indent=1))
            os.replace(tmp, self._state_path)  # atomic: never a half-written jobs.json

    def wait_idle(self, timeout: float) -> bool:
        """Block until no job is running (used on shutdown). True if idle."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.busy and self._queue.empty():
                return True
            time.sleep(0.2)
        return not self.busy

    # -- public API ----------------------------------------------------------
    def submit(
        self,
        path: str,
        acquisition_id: str,
        search_id: str | None,
        release_group_id: str | None = None,
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "job_id": job_id,
            "acquisition_id": acquisition_id,
            "path": path,
            "search_id": search_id,
            "release_group_id": release_group_id,
            "status": "queued",
            "refused": False,
            "exit_code": None,
            "error": None,
            "created_at": _now(),
            "started_at": None,
            "finished_at": None,
            "log_path": str(self.jobs_dir / f"{job_id}.out.log"),
        }
        with self._lock:
            self._jobs[job_id] = job
            self._order.appendleft(job_id)
        self._save()
        self._queue.put(job_id)
        return job_id

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._view(job) if job else None

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._view(self._jobs[j]) for j in self._order]

    def _view(self, job: dict[str, Any]) -> dict[str, Any]:
        view = dict(job)
        view["log_tail"] = self._tail(job["log_path"])
        # The -l log is where beets records skips and as-is imports; the reason a quiet
        # import did nothing is there, not on stdout.
        view["import_log_tail"] = self._tail(str(self.jobs_dir / f"{job['job_id']}.import.log"))
        # beets' score per import task (_hermes_match), or [] when beets never chose (a
        # refused job, a crash before matching, a job from before the listener).
        view["match"] = self._match(str(self.jobs_dir / f"{job['job_id']}.match.json"))
        return view

    @staticmethod
    def _match(path: str) -> list[dict[str, Any]]:
        try:
            entries = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return entries if isinstance(entries, list) else []

    @staticmethod
    def _tail(path: str) -> list[str]:
        try:
            return Path(path).read_text(errors="replace").splitlines()[-LOG_TAIL_LINES:]
        except OSError:
            return []

    # -- worker --------------------------------------------------------------
    def _worker(self) -> None:
        while True:
            job_id = self._queue.get()
            self.busy = True
            try:
                self._run(job_id)
            except Exception as exc:  # noqa: BLE001 - this thread is the only worker
                # An escape would end the loop: every later job would stay queued while
                # the health check stayed green. Finish the job with the error instead.
                with self._lock:
                    self._jobs[job_id].update(
                        status="finished",
                        error=f"agent error: {type(exc).__name__}: {exc}",
                        finished_at=_now(),
                    )
                if self._log:
                    self._log.exception("hermes job {} failed in the agent", job_id)
            finally:
                self.busy = False
                self._queue.task_done()

    def _command(self, job: dict[str, Any]) -> list[str]:
        # -I (noincremental): the user's config has `incremental: yes`, which would make a
        # retried import of the same path a silent no-op.
        # The full overlay only with a release id: it drops the fields that order
        # candidates. Without one (a browser add nothing identified), the safety block alone.
        cmd = [*self.beet_command]
        cmd += ["-c", str(self.overlay if job["search_id"] else self.safety_overlay)]
        cmd += ["import", "-q", "-I", "--set", f"hermes_acquisition={job['acquisition_id']}"]
        if job["search_id"]:
            cmd += ["--search-id", job["search_id"]]
        # "--" so a path can never be read as an option, whatever it starts with.
        cmd += ["-l", str(self.jobs_dir / f"{job['job_id']}.import.log"), "--", job["path"]]
        return cmd

    def _run(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.update(status="running", started_at=_now())
        self._save()
        try:
            refusal = release_group_refusal(job["path"], job.get("release_group_id"))
        except Exception as exc:  # noqa: BLE001 - an escape would kill this worker thread
            refusal = f"could not read the files' MusicBrainz tags: {type(exc).__name__}: {exc}"
        if refusal:
            with self._lock:
                job.update(status="finished", refused=True, error=refusal, finished_at=_now())
            self._save()
            if self._log:
                self._log.info("hermes job {} refused: {}", job_id, refusal)
            return
        cmd = self._command(job)
        if self._log:
            self._log.info("hermes job {} starting: {}", job_id, " ".join(cmd))
        try:
            with open(job["log_path"], "w", encoding="utf-8") as out:
                result = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,  # a prompt (resume: ask) must fail, not hang
                    env={
                        **os.environ,
                        _hermes_match.MATCH_LOG_ENV: str(self.jobs_dir / f"{job_id}.match.json"),
                    },
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    check=False,
                    # One job at a time: a hung beets (a stalled network lookup or mount)
                    # would otherwise hold every later import. run() kills it on expiry.
                    timeout=self.import_timeout,
                )
            exit_code, error = result.returncode, None
        except subprocess.TimeoutExpired:
            exit_code, error = None, f"beet import timed out after {self.import_timeout:.0f}s"
        except OSError as exc:
            exit_code, error = None, f"could not start beets: {exc}"
        with self._lock:
            job.update(status="finished", exit_code=exit_code, error=error, finished_at=_now())
        self._save()
        if self._log:
            self._log.info("hermes job {} finished with exit code {}", job_id, exit_code)


class AgentHandler(BaseHTTPRequestHandler):
    server: AgentServer

    def _json(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        store = self.server.store
        url = urlsplit(self.path)
        path, params = url.path, parse_qs(url.query)
        if path == "/healthz":
            problems = config_problems()
            self._json(
                200,
                {
                    "ok": not problems,
                    "beets_version": beets.__version__,
                    "agent_api": AGENT_API,
                    "agent_version": _plugin_version(),
                    "config_ok": not problems,
                    "config_problems": problems,
                    "worker_busy": store.busy,
                    "ignore": ignore_patterns(),
                },
            )
        elif path == "/jobs":
            self._json(200, store.list())
        elif path.startswith("/jobs/"):
            job = store.get(path[len("/jobs/") :])
            self._json(200, job) if job else self._json(404, {"error": "unknown job"})
        elif path.startswith("/library/"):
            self._library(path[len("/library/") :], params)
        else:
            self._json(404, {"error": "not found"})

    def _library(self, route: str, params: dict[str, list[str]]) -> None:
        reader = self.server.reader
        if reader is None:
            return self._json(503, {"error": "library not available", "retry": True})
        kind, _, arg = route.partition("/")
        try:
            if kind == "release-group" and arg:
                albums = reader.release_group(arg)
            elif kind == "release" and arg:
                albums = reader.release(arg)
            elif kind == "acquisition" and arg:
                albums = reader.acquisition(arg)
            elif kind == "search" and not arg:
                artist = (params.get("artist") or [None])[0]
                album = (params.get("album") or [None])[0]
                if not artist and not album:
                    return self._json(400, {"error": "search needs artist and/or album"})
                albums = reader.search(artist, album)
            else:
                return self._json(404, {"error": "not found"})
        except sqlite3.OperationalError as exc:
            # Typically "database is locked" while an import commits; Hermes retries.
            return self._json(
                503, {"error": str(exc), "retry": True, "worker_busy": self.server.store.busy}
            )
        return self._json(200, {"albums": albums})

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/history":
            return self._mark_history()
        if self.path == "/inspect":
            return self._inspect()
        if self.path != "/import":
            return self._json(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or b"{}"))
            path, acquisition_id = str(body["path"]), str(body["acquisition_id"])
            search_id = body.get("search_id") or None
            release_group_id = body.get("release_group_id") or None
        except (ValueError, KeyError, TypeError) as exc:
            return self._json(400, {"error": f"bad request: {exc}"})
        problems = config_problems()
        if problems:
            return self._json(
                409, {"error": "beets import config unsafe", "config_problems": problems}
            )
        if not Path(path).exists():
            return self._json(404, {"error": f"path does not exist: {path}"})
        job_id = self.server.store.submit(path, acquisition_id, search_id, release_group_id)
        return self._json(202, {"job_id": job_id})

    def _mark_history(self) -> None:
        """Record an imported folder in beets' incremental history (the state file's
        ``taghistory``), so a later manual ``beet import`` over the downloads directory
        skips it instead of stopping at a duplicate prompt. Hermes imports run with ``-I``
        and so never record themselves; Hermes calls this once an import is verified.
        The path tuples come from beets' own directory grouping, so they are the keys a
        manual run would compute, multi-disc folders included."""
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or b"{}"))
            path = str(body["path"])
        except (ValueError, KeyError, TypeError) as exc:
            return self._json(400, {"error": f"bad request: {exc}"})
        if not Path(path).is_dir():
            return self._json(404, {"error": f"path is not a directory: {path}"})
        recorded = record_in_history(path)
        return self._json(200, {"recorded": len(recorded), "paths": recorded})

    def _inspect(self) -> None:
        """What the files under a path say about themselves (Hermes identifies a browser
        add from them before importing it). Read-only: tags are read, nothing written."""
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or b"{}"))
            path = str(body["path"])
        except (ValueError, KeyError, TypeError) as exc:
            return self._json(400, {"error": f"bad request: {exc}"})
        if not Path(path).exists():
            return self._json(404, {"error": f"path does not exist: {path}"})
        try:
            found = inspect_files(path)
        except Exception as exc:  # noqa: BLE001 - a broken file tree must not kill the handler
            return self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
        return self._json(200, found)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # http.server passes printf-style args; the beets logger formats with str.format.
        if self.server.log:
            self.server.log.debug("hermes-agent {}", format % args)


def release_group_refusal(path: str, release_group_id: str | None) -> str | None:
    """Why the files under ``path`` must not be imported as ``release_group_id``, or None.

    Hermes imports score none of the uploader's edition or id tags (IMPORT_OVERLAY), so
    this is where those tags still count, as positive evidence only: when every file that
    carries a MusicBrainz release-group id carries the same one and it is not the
    target's, the files are some other album (a different recording under the same track
    list, say) and beets would tag them as the target. Files without the tag, or whose
    tags disagree among themselves, pass: titles and lengths decide, as for any upload.
    A group merged in MusicBrainz after the files were tagged also refuses; that errs
    toward review, and a human imports it by hand."""
    if not release_group_id:
        return None
    from beets.importer.tasks import albums_in_dir
    from beets.library import Item
    from beets.util import bytestring_path

    found: set[str] = set()
    for _, files in albums_in_dir(bytestring_path(path)):
        for file in files:
            try:
                tag = Item.from_path(file).mb_releasegroupid
            except Exception:  # noqa: BLE001 - an unreadable file is beets' to report
                continue
            if tag:
                found.add(tag)
    if len(found) == 1 and release_group_id not in found:
        return (
            f"the files are tagged as MusicBrainz release group {found.pop()}, "
            f"not the target's {release_group_id}"
        )
    return None


def ignore_patterns() -> list[str] | None:
    """beets' `ignore` patterns (files and directories skipped while walking an import)."""
    try:
        return [str(p) for p in config["ignore"].as_str_seq()]
    except confuse.ConfigError:
        return None


# The tags that name an edition, counted per value for /inspect: Hermes takes one as
# evidence only when every file that carries it agrees.
EDITION_TAGS = (
    "mb_albumid",
    "barcode",
    "catalognum",
    "label",
    "year",
    "month",
    "day",
    "original_year",
    "media",
    "country",
    "albumdisambig",
)


def inspect_files(path: str) -> dict[str, Any]:
    """The tags of the audio files beets would import from ``path`` (its own walk, so its
    `ignore` patterns apply), counted: how many files, which MusicBrainz release groups
    they name, which album artist and album they claim, most files first, and each edition
    tag's values. ``audio`` lists every file's measured length, bit depth, sample rate and
    format with its disc and track tags, in beets' walk order (directory, then path)."""
    from collections import Counter

    from beets.importer.tasks import albums_in_dir
    from beets.library import Item
    from beets.util import bytestring_path

    files = 0
    groups: Counter[str] = Counter()
    albums: Counter[tuple[str, str]] = Counter()
    tags: dict[str, Counter[str]] = {name: Counter() for name in EDITION_TAGS}
    audio: list[dict[str, Any]] = []
    root = bytestring_path(path)
    for _, paths in albums_in_dir(root):
        for file in sorted(paths):
            try:
                item = Item.from_path(file)
            except Exception:  # noqa: BLE001 - not audio, or unreadable: beets would skip it
                continue
            files += 1
            if item.mb_releasegroupid:
                groups[item.mb_releasegroupid] += 1
            artist = item.albumartist or item.artist
            if artist and item.album:
                albums[(artist, item.album)] += 1
            for name in EDITION_TAGS:
                value = item.get(name)
                if value not in (None, "", 0):
                    tags[name][str(value)] += 1
            audio.append(
                {
                    "path": displayable_path(os.path.relpath(file, root)),
                    "directory": displayable_path(os.path.relpath(os.path.dirname(file), root)),
                    "length": round(float(item.length or 0), 3),
                    "bitdepth": int(item.bitdepth or 0) or None,
                    "samplerate": int(item.samplerate or 0) or None,
                    "format": item.format or None,
                    "disc": int(item.disc or 0) or None,
                    "track": int(item.track or 0) or None,
                }
            )
    return {
        "files": files,
        "release_group_ids": dict(groups),
        "albums": [
            {"artist": artist, "album": album, "files": n}
            for (artist, album), n in albums.most_common()
        ],
        "tags": {name: dict(counts) for name, counts in tags.items() if counts},
        "audio": audio,
    }


def record_in_history(path: str) -> list[list[str]]:
    """Add every album directory group under ``path`` to beets' incremental history.
    Idempotent: the history is a set. Returns the recorded groups as displayable paths."""
    from beets.importer.state import ImportState
    from beets.importer.tasks import albums_in_dir
    from beets.util import bytestring_path

    groups = [list(paths) for paths, items in albums_in_dir(bytestring_path(path)) if items]
    with ImportState() as state:
        for paths in groups:
            state.history_add(paths)
    return [[displayable_path(p) for p in paths] for paths in groups]


class AgentServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        store: JobStore,
        log: Any = None,
        lib: Library | None = None,
    ) -> None:
        super().__init__(address, AgentHandler)
        self.store = store
        self.log = log
        self.reader = LibraryReader(lib) if lib is not None else None


class HermesPlugin(BeetsPlugin):
    def __init__(self) -> None:
        super().__init__()
        self.config.add(
            {
                "beet_command": [sys.executable, "-m", "beets"],
                "jobs_dir": str(Path(config.config_dir()) / "hermes-jobs"),
                "import_timeout": 3600,  # seconds; a `beet import` running longer is killed
                "shutdown_wait": 280,  # seconds a running import may finish on SIGTERM
            }
        )

        # Every `beet import` the agent runs records beets' score per task (_hermes_match).
        self.register_listener("import_task_choice", self._record_match)

    @staticmethod
    def _record_match(session: Any, task: Any) -> None:
        _hermes_match.record(task)

    def commands(self) -> list[Subcommand]:
        cmd = Subcommand("hermes-agent", help="serve the Hermes library/import agent over HTTP")
        cmd.parser.add_option("--host", default="0.0.0.0", help="bind address (default 0.0.0.0)")
        cmd.parser.add_option("--port", type="int", default=8338, help="bind port (default 8338)")
        cmd.func = self._serve
        return [cmd]

    def _serve(self, lib: Library, opts: Any, args: list[str]) -> None:
        store = JobStore(
            Path(self.config["jobs_dir"].as_str()),
            self.config["beet_command"].as_str_seq(),
            self._log,
            import_timeout=float(self.config["import_timeout"].as_number()),
        )
        server = AgentServer((opts.host, opts.port), store, self._log, lib=lib)
        self._log.info("hermes-agent listening on {}:{}", opts.host, opts.port)
        for problem in config_problems():
            self._log.warning("hermes-agent will refuse imports: {}", problem)

        # As PID 1 in a container the agent gets SIGTERM on pod shutdown. Stop accepting
        # work, then give a running `beet import` most of the grace period to finish so the
        # library is not left pointing at half-copied files. `shutdown_wait` must sit below
        # the pod's terminationGracePeriodSeconds (Kubernetes' default is 30).
        def _terminate(signum: int, _frame: Any) -> None:
            self._log.info("hermes-agent: signal {}, shutting down", signum)
            threading.Thread(target=server.shutdown, daemon=True).start()

        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, _terminate)
        try:
            server.serve_forever()
        finally:
            server.server_close()
            if not store.wait_idle(timeout=float(self.config["shutdown_wait"].as_number())):
                self._log.warning("hermes-agent: exiting with an import still running")


def main(argv: list[str] | None = None) -> None:
    """Console entry point ``hermes-agent``: equivalent to ``beet hermes-agent ...``.

    Installed next to ``beet`` by pip, so an image only has to put it on PATH; the
    manifest never needs to know where the interpreter lives.
    """
    from beets import ui

    ui.main(["hermes-agent", *(sys.argv[1:] if argv is None else argv)])
