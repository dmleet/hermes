import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml
from beets import config

from beetsplug.hermes import AgentServer, JobStore

STUB = """\
import sys
print("ARGS", " ".join(sys.argv[1:]))
sys.exit(1 if any("fail" in a for a in sys.argv[1:]) else 0)
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setenv("BEETSDIR", str(tmp_path))
    config.clear()
    config.read(user=False, defaults=True)
    stub = tmp_path / "stub_beet.py"
    stub.write_text(STUB)
    store = JobStore(tmp_path / "hermes-jobs", [sys.executable, str(stub)])
    server = AgentServer(("127.0.0.1", _free_port()), store)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", store, tmp_path
    server.shutdown()
    server.server_close()


def call(url, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def wait_finished(base, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, job = call(f"{base}/jobs/{job_id}")
        assert status == 200
        if job["status"] == "finished":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_healthz_shape(agent):
    base, _, _ = agent
    status, body = call(f"{base}/healthz")
    assert status == 200
    assert body["ok"] is True and body["config_ok"] is True
    assert body["config_problems"] == [] and body["worker_busy"] is False
    assert isinstance(body["beets_version"], str) and body["beets_version"]
    assert body["agent_api"] == 4 and isinstance(body["agent_version"], str)
    # beets' own ignore patterns, so Hermes counts only the audio beets would import
    assert isinstance(body["ignore"], list) and ".*" in body["ignore"]


def test_unsafe_config_rejects_import(agent):
    base, _, tmp_path = agent
    config["import"]["copy"] = False
    status, body = call(f"{base}/healthz")
    assert body["config_ok"] is False and "import.copy" in body["config_problems"][0]
    album = tmp_path / "album"
    album.mkdir()
    status, body = call(f"{base}/import", "POST", {"path": str(album), "acquisition_id": "a1"})
    assert status == 409 and body["config_problems"]


def test_successful_job_lifecycle(agent):
    base, store, tmp_path = agent
    album = tmp_path / "Artist - Album"
    album.mkdir()
    status, body = call(
        f"{base}/import",
        "POST",
        {"path": str(album), "acquisition_id": "acq-42", "search_id": "1111-2222"},
    )
    assert status == 202
    job = wait_finished(base, body["job_id"])
    assert job["exit_code"] == 0 and job["error"] is None
    assert job["started_at"] and job["finished_at"]
    args_line = next(line for line in job["log_tail"] if line.startswith("ARGS"))
    assert "import -q -I --set hermes_acquisition=acq-42 --search-id 1111-2222 -l" in args_line
    assert args_line.endswith(str(album))
    assert Path(job["log_path"]).exists()
    listed = call(f"{base}/jobs")[1]
    assert listed[0]["job_id"] == job["job_id"]
    # state survives a restart
    reloaded = JobStore(store.jobs_dir, store.beet_command)
    assert reloaded.get(job["job_id"])["exit_code"] == 0


def test_history_records_album_groups_as_beets_would(agent):
    """A verified Hermes import is added to beets' incremental history with the same path
    tuples a manual `beet import` over the parent would compute, multi-disc included."""
    from beets.importer.state import ImportState
    from beets.util import bytestring_path

    base, store, tmp_path = agent
    downloads = tmp_path / "downloads"
    single = downloads / "hermes" / "1" / "Artist - Album"
    single.mkdir(parents=True)
    (single / "01 - One.flac").write_bytes(b"")
    (single / "cover.jpg").write_bytes(b"")
    multi = downloads / "hermes" / "2" / "Artist - Box"
    for disc in ("CD1", "CD2"):
        (multi / disc).mkdir(parents=True)
        (multi / disc / "01.flac").write_bytes(b"")

    status, body = call(f"{base}/history", "POST", {"path": str(single)})
    assert status == 200 and body["recorded"] == 1
    assert body["paths"] == [[str(single)]]
    status, body = call(f"{base}/history", "POST", {"path": str(multi)})
    assert status == 200 and body["recorded"] == 1
    # beets collapses a multi-disc folder into one group: the parent and its disc directories.
    assert sorted(body["paths"][0]) == sorted([str(multi), str(multi / "CD1"), str(multi / "CD2")])

    history = ImportState(readonly=True).taghistory
    assert (bytestring_path(str(single)),) in history
    expected = tuple(bytestring_path(p) for p in body["paths"][0])
    assert expected in history
    # Idempotent, and a missing or file path is refused.
    assert call(f"{base}/history", "POST", {"path": str(single)})[1]["recorded"] == 1
    assert len(ImportState(readonly=True).taghistory) == 2
    assert call(f"{base}/history", "POST", {"path": str(single / "01 - One.flac")})[0] == 404
    assert call(f"{base}/history", "POST", {"nope": 1})[0] == 400


def test_failing_job_reports_exit_code(agent):
    base, _, tmp_path = agent
    album = tmp_path / "fail-album"
    album.mkdir()
    status, body = call(f"{base}/import", "POST", {"path": str(album), "acquisition_id": "acq-x"})
    assert status == 202
    job = wait_finished(base, body["job_id"])
    assert job["exit_code"] == 1 and job["search_id"] is None


def test_not_found_cases(agent):
    base, _, tmp_path = agent
    assert call(f"{base}/jobs/nope")[0] == 404
    status, body = call(
        f"{base}/import", "POST", {"path": str(tmp_path / "missing"), "acquisition_id": "a"}
    )
    assert status == 404 and "does not exist" in body["error"]
    assert call(f"{base}/import", "POST", {"acquisition_id": "a"})[0] == 400


def test_console_script_reaches_the_subcommand(tmp_path):
    """`hermes-agent --help` must resolve to the plugin's subcommand via the entry point."""
    import os
    import subprocess

    (tmp_path / "config.yaml").write_text("plugins: hermes\n")
    env = {**os.environ, "BEETSDIR": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, "-c", "from beetsplug.hermes import main; main(['--help'])"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--port" in result.stdout and "hermes-agent" in result.stdout


def test_delete_flag_and_unreadable_flag_are_problems(agent):
    base, _, _ = agent
    config["import"]["delete"] = True
    _, body = call(f"{base}/healthz")
    assert any("import.delete" in p for p in body["config_problems"])
    config["import"]["delete"] = False
    config["import"]["copy"] = "definitely"
    _, body = call(f"{base}/healthz")
    assert body["config_ok"] is False and any("unreadable" in p for p in body["config_problems"])


def test_command_terminates_options_and_import_log_is_exposed(agent):
    base, store, tmp_path = agent
    album = tmp_path / "-leading-dash"
    album.mkdir()
    status, body = call(f"{base}/import", "POST", {"path": str(album), "acquisition_id": "a9"})
    assert status == 202
    job = wait_finished(base, body["job_id"])
    args_line = next(line for line in job["log_tail"] if line.startswith("ARGS"))
    assert " -- " in args_line and args_line.endswith(str(album))
    assert "import_log_tail" in job
    # Without a release id beets searches, and the overlay would drop the fields that
    # order its candidates: an unpinned import runs on the user's config plus the safety
    # block (copy, never move or delete, skip an unsure match) and the SACD layers left
    # out, which no candidate order depends on.
    assert f" -c {store.safety_overlay} import " in args_line
    assert "preferred:" in store.overlay.read_text() and "media: []" in store.overlay.read_text()
    safety = yaml.safe_load(store.safety_overlay.read_text())
    assert safety["import"]["quiet_fallback"] == "skip"
    assert list(safety["match"]) == ["ignored_media"]


def test_a_pinned_import_runs_with_the_overlay(agent):
    base, store, tmp_path = agent
    album = tmp_path / "Artist - Album"
    album.mkdir()
    body = call(
        f"{base}/import",
        "POST",
        {"path": str(album), "acquisition_id": "a9", "search_id": "1111-2222"},
    )[1]
    job = wait_finished(base, body["job_id"])
    args_line = next(line for line in job["log_tail"] if line.startswith("ARGS"))
    assert f" -c {store.overlay} import " in args_line and "--search-id 1111-2222" in args_line


def test_a_failing_tag_check_refuses_instead_of_killing_the_worker(agent, monkeypatch):
    import beetsplug.hermes as agent_module

    def broken(path, release_group_id):
        raise RecursionError("symlink loop")

    base, store, tmp_path = agent
    album = tmp_path / "Artist - Album"
    album.mkdir()
    monkeypatch.setattr(agent_module, "release_group_refusal", broken)
    request = {"path": str(album), "acquisition_id": "a1", "release_group_id": "rg"}
    job = wait_finished(base, call(f"{base}/import", "POST", request)[1]["job_id"])
    assert job["refused"] is True and "RecursionError" in job["error"]
    monkeypatch.undo()
    # the worker is still alive: the next job runs beets (the stub; its exit code is moot)
    job = wait_finished(base, call(f"{base}/import", "POST", request)[1]["job_id"])
    assert job["refused"] is False and any(line.startswith("ARGS") for line in job["log_tail"])


def test_corrupt_jobs_file_is_moved_aside(tmp_path):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "jobs.json").write_text("{not json")
    store = JobStore(jobs_dir, [sys.executable, "-c", "pass"])
    assert store.list() == []
    assert (jobs_dir / "jobs.corrupt").exists()


def _flac(path: Path, release_group: str | None) -> None:
    """A minimal valid FLAC (STREAMINFO only) with a title and a release-group tag."""
    import struct

    from mediafile import MediaFile

    streaminfo = (
        struct.pack(">HH", 4096, 4096)
        + b"\0" * 6
        + struct.pack(">Q", (44100 << 44) | (1 << 41) | (15 << 36))
        + b"\0" * 16
    )
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + streaminfo)
    tags = MediaFile(str(path))
    tags.title = path.stem
    if release_group:
        tags.mb_releasegroupid = release_group
    tags.save()


def test_files_tagged_as_another_release_group_are_refused_without_running_beets(agent):
    base, store, tmp_path = agent
    album = tmp_path / "Artist - Album"
    (album / "CD1").mkdir(parents=True)
    (album / "CD2").mkdir()
    _flac(album / "CD1" / "01.flac", "other-group")
    _flac(album / "CD2" / "01.flac", "other-group")
    _flac(album / "CD2" / "02.flac", None)  # an untagged file does not outvote the rest
    (album / "cover.jpg").write_bytes(b"not an image")  # not audio: skipped
    (album / "CD1" / "rip.log").write_text("EAC log")
    status, body = call(
        f"{base}/import",
        "POST",
        {"path": str(album), "acquisition_id": "a1", "release_group_id": "target-group"},
    )
    assert status == 202
    job = wait_finished(base, body["job_id"])
    assert job["refused"] is True and job["exit_code"] is None
    assert "other-group" in job["error"] and "target-group" in job["error"]
    assert not any(line.startswith("ARGS") for line in job["log_tail"])  # beets never ran


@pytest.mark.parametrize(
    "tags",
    [
        ["target-group", "target-group"],  # the target's own group
        [None, None],  # no MusicBrainz tags: titles and lengths decide
        ["other-group", "third-group"],  # tags disagree among themselves
    ],
)
def test_files_that_do_not_name_another_group_are_imported(agent, tags):
    base, store, tmp_path = agent
    album = tmp_path / "Artist - Album"
    album.mkdir()
    for n, tag in enumerate(tags, start=1):
        _flac(album / f"0{n}.flac", tag)
    status, body = call(
        f"{base}/import",
        "POST",
        {"path": str(album), "acquisition_id": "a1", "release_group_id": "target-group"},
    )
    job = wait_finished(base, body["job_id"])
    assert job["refused"] is False and job["exit_code"] == 0
    assert any(line.startswith("ARGS") for line in job["log_tail"])


def test_no_release_group_means_no_check(agent):
    base, store, tmp_path = agent
    album = tmp_path / "Artist - Album"
    album.mkdir()
    _flac(album / "01.flac", "other-group")
    status, body = call(f"{base}/import", "POST", {"path": str(album), "acquisition_id": "a1"})
    job = wait_finished(base, body["job_id"])
    assert job["refused"] is False and job["exit_code"] == 0


def test_a_hung_import_is_killed_and_the_queue_moves_on(tmp_path):
    hang = tmp_path / "stub.py"
    hang.write_text("import sys, time\nif 'hang' in ' '.join(sys.argv[1:]): time.sleep(60)\n")
    store = JobStore(tmp_path / "jobs", [sys.executable, str(hang)], import_timeout=0.5)
    (tmp_path / "hang").mkdir()
    (tmp_path / "next").mkdir()
    first = store.submit(str(tmp_path / "hang"), "a1", "rel")
    second = store.submit(str(tmp_path / "next"), "a2", "rel")
    deadline = time.time() + 10
    while time.time() < deadline and store.get(second)["status"] != "finished":
        time.sleep(0.05)
    assert "timed out" in store.get(first)["error"] and store.get(first)["exit_code"] is None
    assert store.get(second)["exit_code"] == 0


def test_an_agent_error_finishes_the_job_and_the_worker_lives(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs", [sys.executable, "-c", "pass"])
    real_run = store._run
    calls = []

    def flaky(job_id):
        calls.append(job_id)
        if len(calls) == 1:
            raise OSError("no space left on device")
        real_run(job_id)

    monkeypatch.setattr(store, "_run", flaky)
    (tmp_path / "a").mkdir()
    first = store.submit(str(tmp_path / "a"), "a1", None)
    second = store.submit(str(tmp_path / "a"), "a2", None)
    deadline = time.time() + 10
    while time.time() < deadline and store.get(second)["status"] != "finished":
        time.sleep(0.05)
    assert store.get(first)["status"] == "finished"
    assert "no space left" in store.get(first)["error"]
    assert store.get(second)["exit_code"] == 0


def test_the_overlay_restates_the_import_safety_settings(tmp_path):
    import confuse

    from beetsplug.hermes import IMPORT_OVERLAY, config_problems

    config.clear()
    config.read(user=False, defaults=True)
    config["import"]["move"] = True
    config["import"]["copy"] = False
    config["import"]["quiet_fallback"] = "asis"
    assert config_problems()
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(IMPORT_OVERLAY)
    config.set_file(overlay)
    assert config_problems() == []
    assert config["import"]["quiet_fallback"].get() == "skip"
    assert isinstance(config, confuse.Configuration)


def test_the_safety_overlay_alone_restates_the_import_safety_settings(tmp_path):
    from beetsplug.hermes import SAFETY_OVERLAY, config_problems

    config.clear()
    config.read(user=False, defaults=True)
    config["import"]["copy"] = False
    config["import"]["delete"] = True
    config["import"]["quiet_fallback"] = "asis"
    overlay = tmp_path / "safety.yaml"
    overlay.write_text(SAFETY_OVERLAY)
    config.set_file(overlay)
    assert config_problems() == []
    assert config["import"]["quiet_fallback"].get() == "skip"
    assert config["match"]["distance_weights"]["album"].get() != 0.0  # weights untouched


def test_inspect_counts_the_files_tags_the_way_beets_walks(agent):
    from mediafile import MediaFile

    base, _, tmp_path = agent
    config["ignore"] = [".*", "*.mp3"]
    album = tmp_path / "Artist - Album (2001) [FLAC]"
    (album / "CD1").mkdir(parents=True)
    _flac(album / "CD1" / "01.flac", "rg-1")
    _flac(album / "CD1" / "02.flac", "rg-1")
    _flac(album / "03.flac", None)
    for n, f in enumerate(("CD1/01.flac", "CD1/02.flac", "03.flac"), start=1):
        tags = MediaFile(str(album / f))
        tags.albumartist, tags.album = "Artist", "Album"
        tags.track, tags.disc = n, 1
        tags.catalognum = "CAT 1" if n < 3 else "CAT 2"  # the files disagree
        if n < 3:
            tags.barcode = "0753088008467"  # the third file carries none
        tags.year = 2016
        tags.save()
    (album / "skip.mp3").write_bytes(b"ignored by beets' patterns")
    (album / "cover.jpg").write_bytes(b"not audio")
    status, body = call(f"{base}/inspect", "POST", {"path": str(album)})
    assert status == 200
    assert {k: body[k] for k in ("files", "release_group_ids", "albums")} == {
        "files": 3,
        "release_group_ids": {"rg-1": 2},
        "albums": [{"artist": "Artist", "album": "Album", "files": 3}],
    }
    # Each edition tag counted per value: Hermes decides which agree (all carriers alike).
    assert body["tags"] == {
        "barcode": {"0753088008467": 2},
        "catalognum": {"CAT 1": 2, "CAT 2": 1},
        "year": {"2016": 3},
    }
    # Each file's measured audio and its disc and track tags, in beets' walk order.
    first = body["audio"][0]
    assert first == {
        "path": "03.flac",
        "directory": ".",
        "length": 0.0,
        "bitdepth": 16,
        "samplerate": 44100,
        "format": "FLAC",
        "disc": 1,
        "track": 3,
    }
    assert [a["path"].replace("\\", "/") for a in body["audio"]] == [
        "03.flac",
        "CD1/01.flac",
        "CD1/02.flac",
    ]
    assert call(f"{base}/inspect", "POST", {"path": str(tmp_path / "nope")})[0] == 404
    assert call(f"{base}/inspect", "POST", {})[0] == 400


MATCH_STUB = """\
import json, os, sys
print("ARGS", " ".join(sys.argv[1:]))
with open(os.environ["HERMES_MATCH_LOG"], "w") as f:
    json.dump([{"paths": ["x"], "choice": "skip", "best": None}], f)
"""


def test_a_job_returns_what_beets_recorded_of_its_match(tmp_path, monkeypatch):
    monkeypatch.setenv("BEETSDIR", str(tmp_path))
    config.clear()
    config.read(user=False, defaults=True)
    stub = tmp_path / "match_beet.py"
    stub.write_text(MATCH_STUB)
    store = JobStore(tmp_path / "hermes-jobs", [sys.executable, str(stub)])
    album = tmp_path / "album"
    album.mkdir()
    job_id = store.submit(str(album), "a1", "1111-2222")
    assert store._queue.join() is None
    job = store.get(job_id)
    assert job["exit_code"] == 0, job["log_tail"]
    assert job["match"] == [{"paths": ["x"], "choice": "skip", "best": None}]
    assert (store.jobs_dir / f"{job_id}.match.json").exists()


def test_a_job_beets_never_matched_returns_an_empty_match(agent):
    base, _, tmp_path = agent
    album = tmp_path / "album"
    album.mkdir()
    body = call(f"{base}/import", "POST", {"path": str(album), "acquisition_id": "a1"})[1]
    job = wait_finished(base, body["job_id"])
    assert job["match"] == []
