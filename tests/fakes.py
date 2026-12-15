"""Test doubles that stand in for network services behind respx."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from typing import Any
from urllib.parse import parse_qs

import httpx
import respx

from hermes.bencode import decode, encode


@dataclass
class FakeTorrent:
    """A torrent as the fakes hold it, in no client's words. ``state`` is one of
    downloading, seeding, queued, error; ``path`` is the directory its files are in now."""

    name: str
    path: str
    download_path: str
    completed_path: str
    total_wanted: int
    total_done: int = 0
    state: str = "downloading"
    complete: bool = False
    label: str = ""
    category: str = ""  # qBittorrent only
    num_seeds: int = 1
    # qBittorrent only, for torrents a human added (the inbox): automatic management, the
    # file list (path under the save path, size, priority), metadata still to come.
    auto_tmm: bool = False
    files: list[tuple[str, int, int]] | None = None
    has_metadata: bool = True


class _AlreadyAdded(Exception):
    pass


class FakeTorrentClient:
    """The torrent table and test helpers both fake clients share; each subclass answers
    its client's API from it."""

    type: str  # the policy's instance type
    kind: str  # what Hermes's events call it

    def __init__(self, router: respx.Router, url: str) -> None:
        self.url = url
        self.torrents: dict[str, FakeTorrent] = {}
        self.labels: set[str] = set()
        self.added: list[dict[str, Any]] = []  # hash, filename, download_path, completed_path
        self.hidden: set[str] = set()
        self.fail_add: str | None = None
        self.lose_add_reply = False  # the add lands but its answer times out
        self.unreachable = False

    def _check_reachable(self, request: httpx.Request) -> None:
        if self.unreachable:
            raise httpx.ConnectError("down", request=request)

    def _add(self, data: bytes, filename: str, download_path: str, completed_path: str) -> str:
        if self.fail_add:
            raise RuntimeError(self.fail_add)
        meta = decode(data)
        info = meta[b"info"]
        infohash = hashlib.sha1(encode(info)).hexdigest()
        if infohash in self.torrents:
            raise _AlreadyAdded(infohash)
        total = sum(f[b"length"] for f in info.get(b"files", [])) or info.get(b"length", 0)
        self.torrents[infohash] = FakeTorrent(
            name=info[b"name"].decode(),
            path=download_path,
            download_path=download_path,
            completed_path=completed_path,
            total_wanted=total,
        )
        self.added.append(
            {
                "hash": infohash,
                "filename": filename,
                "download_path": download_path,
                "completed_path": completed_path,
            }
        )
        return infohash

    def _visible(self, ids: list[str] | None = None) -> dict[str, FakeTorrent]:
        return {
            h: t
            for h, t in self.torrents.items()
            if h not in self.hidden and (ids is None or h in ids)
        }

    # -- helpers for tests ----------------------------------------------------
    def put(
        self,
        infohash: str,
        *,
        path: str,
        completed_path: str | None = None,
        name: str = "gettysburg_shurtagal_librivox",
        total_wanted: int = 10,
        complete: bool = False,
    ) -> None:
        """A torrent the client already holds, not added through Hermes."""
        self.torrents[infohash] = FakeTorrent(
            name=name,
            path=path,
            download_path=path,
            completed_path=completed_path or path,
            total_wanted=total_wanted,
            total_done=total_wanted if complete else 0,
            state="seeding" if complete else "downloading",
            complete=complete,
        )

    def progress(self, infohash: str, done: int) -> None:
        self.torrents[infohash].total_done = done

    def finish(self, infohash: str, *, moved: bool = True) -> None:
        t = self.torrents[infohash]
        t.total_done, t.complete, t.state = t.total_wanted, True, "seeding"
        if moved:
            t.path = t.completed_path

    def error(self, infohash: str) -> None:
        self.torrents[infohash].state = "error"

    def remove(self, infohash: str) -> None:
        del self.torrents[infohash]

    def hide(self, infohash: str, hidden: bool = True) -> None:
        """Leave the torrent out of status replies (a daemon still loading its session)."""
        (self.hidden.add if hidden else self.hidden.discard)(infohash)

    def queue(self, infohash: str) -> None:
        """The client holds the torrent back (its active-download or seeding limit)."""
        self.torrents[infohash].state = "queued"


class FakeDeluge(FakeTorrentClient):
    """Enough of the Deluge Web JSON-RPC surface for Hermes: login, plugins, add, labels,
    and statuses."""

    type = "deluge"
    kind = "Deluge"
    _STATES = {"downloading": "Downloading", "seeding": "Seeding", "queued": "Queued"}

    def __init__(self, router: respx.Router, url: str, *, plugins: list[str] | None = None) -> None:
        super().__init__(router, url)
        self.plugins = plugins if plugins is not None else ["Label"]
        router.post(f"{url}/json").mock(side_effect=self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self._check_reachable(request)
        body = json.loads(request.content)
        method, params = body["method"], body["params"]
        try:
            result = self._dispatch(method, params)
            if method == "core.add_torrent_file" and self.lose_add_reply:
                raise httpx.ReadTimeout("timed out", request=request)
        except httpx.HTTPError:
            raise
        except Exception as exc:  # noqa: BLE001 - mimic Deluge's error envelope
            return httpx.Response(
                200, json={"id": body["id"], "result": None, "error": {"message": str(exc)}}
            )
        return httpx.Response(200, json={"id": body["id"], "result": result, "error": None})

    def _render(self, t: FakeTorrent) -> dict[str, Any]:
        return {
            "name": t.name,
            "state": "Error" if t.state == "error" else self._STATES[t.state],
            "is_finished": t.complete,
            "save_path": t.path,
            "download_location": t.path,
            "move_completed_path": t.completed_path,
            "total_done": t.total_done,
            "total_wanted": t.total_wanted,
            "num_seeds": t.num_seeds,
            "label": t.label,
        }

    def _dispatch(self, method: str, params: list[Any]) -> Any:
        if method == "auth.login":
            return params[0] == "pw"
        if method == "web.connected":
            return True
        if method == "daemon.get_version":
            return "2.2.0"
        if method == "core.get_enabled_plugins":
            return self.plugins
        if method == "label.get_labels":
            return sorted(self.labels)
        if method == "label.add":
            self.labels.add(params[0])
            return None
        if method == "label.set_torrent":
            self.torrents[params[0]].label = params[1]
            return None
        if method == "core.add_torrent_file":
            options = params[2]
            assert options["move_completed"] is True and options["add_paused"] is False
            try:
                return self._add(
                    base64.b64decode(params[1]),
                    params[0],
                    options["download_location"],
                    options["move_completed_path"],
                )
            except _AlreadyAdded as exc:
                raise RuntimeError(f"Torrent already in session ({exc}).") from exc
        if method == "core.get_torrents_status":
            filters = dict(params[0]) if isinstance(params[0], dict) else {}
            ids = filters.pop("id", None)
            out = {}
            for h, t in self._visible(ids).items():
                row = self._render(t)
                if any(row.get(k) != v for k, v in filters.items()):
                    continue
                out[h] = {k: row.get(k) for k in params[1]}
            return out
        raise RuntimeError(f"unknown method {method}")


class FakeQbittorrent(FakeTorrentClient):
    """Enough of the qBittorrent Web API (5.x) for Hermes, answering as the real one did
    when probed: 204 login with a port-named cookie, 403 without it, a JSON add summary,
    409 for a duplicate, ``save_path`` the final directory even while downloading."""

    type = "qbittorrent"
    kind = "qBittorrent"
    COOKIE = "QBT_SID_8080"

    def __init__(self, router: respx.Router, url: str) -> None:
        super().__init__(router, url)
        self.sid = "sid-1"
        self.logins = 0
        # The Web UI's API key (Preferences > WebUI), when one has been generated.
        self.api_key: str | None = "qbt_" + "k" * 28
        self.key_requests = 0
        # qBittorrent adds asynchronously: until the session has it (here: until the next
        # status read), addTags answers 200 and changes nothing, as the real one does.
        self.arriving: set[str] = set()
        # Category name -> save path. An add with a category it lacks creates it with no
        # save path, as 5.3 does.
        self.categories: dict[str, str] = {}
        self.default_save_path = "/downloads/complete"
        router.route(url__startswith=f"{url}/api/v2/").mock(side_effect=self._handle)

    def expire_session(self) -> None:
        self.sid = f"sid-{int(self.sid.split('-')[1]) + 1}"

    def browser_add(
        self,
        infohash: str,
        *,
        name: str = "Nine Inch Nails - The Slip (2008) [FLAC]",
        category: str = "hermes-in",
        save_path: str = "/downloads/complete/music",
        files: list[tuple[str, int, int]] | None = None,
        root: bool = True,
        auto_tmm: bool = True,
        complete: bool = False,
        has_metadata: bool = True,
    ) -> None:
        """A torrent a human added (a browser extension: bytes and a category only). With
        ``root=False`` its files sit loose in the save path, as with contentLayout
        NoSubfolder, and the client reports the save path as its content path."""
        if files is None:
            files = [(f"{name}/{n:02d} Track.flac", 30_000_000, 1) for n in range(1, 11)]
            files += [(f"{name}/cover.jpg", 300_000, 1), (f"{name}/rip.log", 4_000, 1)]
        total = sum(size for _, size, prio in files if prio)
        self.torrents[infohash] = FakeTorrent(
            name=name,
            path=save_path,
            download_path="",
            completed_path=save_path,
            total_wanted=total,
            total_done=total if complete else 0,
            state="seeding" if complete else "downloading",
            complete=complete,
            category=category,
            auto_tmm=auto_tmm,
            files=files if has_metadata else [],
            has_metadata=has_metadata,
        )
        if not root:
            self.torrents[infohash].name = ""  # rendered with no root folder below

    def _form(self, request: httpx.Request) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
        ctype = request.headers.get("content-type", "")
        if ctype.startswith("multipart/form-data"):
            msg = BytesParser(policy=HTTP).parsebytes(
                b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + request.content
            )
            fields: dict[str, str] = {}
            files: dict[str, tuple[str, bytes]] = {}
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                payload = part.get_payload(decode=True) or b""
                if part.get_filename():
                    files[str(name)] = (str(part.get_filename()), payload)
                else:
                    fields[str(name)] = payload.decode()
            return fields, files
        return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}, {}

    def _render(self, h: str, t: FakeTorrent) -> dict[str, Any]:
        if t.state == "error":
            state = "error"
        elif t.state == "queued":
            state = "queuedUP" if t.complete else "queuedDL"
        elif t.complete:
            state = "stalledUP"
        else:
            state = "downloading" if t.total_done else "stalledDL"
        loose = t.files is not None and t.has_metadata and not t.name
        if not t.has_metadata:
            state = "metaDL"
        return {
            "hash": h,
            "name": t.name or "Loose",
            "state": state,
            "progress": 1.0 if t.complete else min(t.total_done / max(t.total_wanted, 1), 0.99),
            "completed": t.total_done,
            "size": t.total_wanted,
            "amount_left": max(t.total_wanted - t.total_done, 0),
            "save_path": t.completed_path,
            "download_path": t.download_path,
            "content_path": t.path if loose else f"{t.path.rstrip('/')}/{t.name}",
            "root_path": "" if loose or not t.has_metadata else f"{t.path.rstrip('/')}/{t.name}",
            "has_metadata": t.has_metadata,
            "num_seeds": t.num_seeds,
            "tags": t.label,
            "category": t.category,
            "auto_tmm": t.auto_tmm,
            # What the real row carries and Hermes must never keep: the passkey.
            "tracker": "https://tracker.example/SECRETPASSKEY/announce",
            "magnet_uri": f"magnet:?xt=urn:btih:{h}&tr=tracker.example%2FSECRETPASSKEY",
        }

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self._check_reachable(request)
        path = request.url.path.removeprefix("/api/v2/")
        if path == "auth/login":
            fields, _ = self._form(request)
            if fields.get("username") == "admin" and fields.get("password") == "pw":
                self.logins += 1
                return httpx.Response(
                    204, headers={"set-cookie": f"{self.COOKIE}={self.sid}; path=/"}
                )
            return httpx.Response(401, text="Unauthorized")
        bearer = request.headers.get("authorization", "")
        if bearer:
            # 5.2+: a key instead of a session. Probed on 5.3.1: a wrong, rotated or
            # malformed key is 403 "Forbidden", as no credentials at all are.
            if self.api_key is None or bearer != f"Bearer {self.api_key}":
                return httpx.Response(403, text="Forbidden")
            self.key_requests += 1
        elif f"{self.COOKIE}={self.sid}" not in request.headers.get("cookie", ""):
            return httpx.Response(403, text="Forbidden")
        if path == "app/version":
            return httpx.Response(200, text="v5.3.1")
        if path == "app/webapiVersion":
            return httpx.Response(200, text="2.16.2")
        if path == "torrents/categories":
            return httpx.Response(
                200,
                json={
                    n: {"name": n, "savePath": sp, "download_path": None}
                    for n, sp in self.categories.items()
                },
            )
        if path == "torrents/createTags":
            self.labels.add(self._form(request)[0]["tags"])
            return httpx.Response(200)
        if path == "torrents/addTags":
            fields, _ = self._form(request)
            for h in fields["hashes"].split("|"):
                if h in self.torrents and h not in self.arriving:
                    self.torrents[h].label = fields["tags"]
            return httpx.Response(200)
        if path == "torrents/info":
            self.arriving.clear()
            hashes = request.url.params.get("hashes")
            ids = hashes.split("|") if hashes else None
            category = request.url.params.get("category")
            return httpx.Response(
                200,
                json=[
                    self._render(h, t)
                    for h, t in self._visible(ids).items()
                    if category is None or t.category == category
                ],
            )
        if path == "torrents/files":
            t = self.torrents.get(request.url.params["hash"])
            if t is None:
                return httpx.Response(404, text="Not Found")
            return httpx.Response(
                200,
                json=[
                    {"index": i, "name": name, "size": size, "priority": prio, "progress": 0}
                    for i, (name, size, prio) in enumerate(t.files or [])
                ],
            )
        if path == "app/preferences":
            return httpx.Response(200, json={"save_path": self.default_save_path})
        if path == "torrents/setCategory":
            fields, _ = self._form(request)
            if fields["category"] not in self.categories:
                return httpx.Response(409, text="Conflict")
            for h in fields["hashes"].split("|"):
                t = self.torrents[h]
                t.category = fields["category"]
                if t.auto_tmm:  # an automatically managed torrent follows its category
                    target = self.categories[t.category] or (
                        f"{self.default_save_path}/{t.category}"
                    )
                    t.path = t.completed_path = target
            return httpx.Response(200)
        if path == "torrents/add":
            fields, files = self._form(request)
            assert fields["autoTMM"] == "false" and fields["contentLayout"] == "Original"
            assert fields["useDownloadPath"] == "true" and fields["stopped"] == "false"
            filename, data = files["torrents"]
            try:
                infohash = self._add(data, filename, fields["downloadPath"], fields["savepath"])
            except _AlreadyAdded:
                return httpx.Response(409, text="Conflict")
            except RuntimeError as exc:
                return httpx.Response(415, text=f"Error: {exc}")
            self.torrents[infohash].label = fields.get("tags", "")
            if category := fields.get("category", ""):
                self.categories.setdefault(category, "")
                self.torrents[infohash].category = category
            self.arriving.add(infohash)
            if self.lose_add_reply:
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(
                200,
                json={
                    "added_torrent_ids": [infohash],
                    "failure_count": 0,
                    "pending_count": 0,
                    "success_count": 1,
                },
            )
        return httpx.Response(404, text="Not Found")


TORRENT_CLIENT_FAKES: dict[str, type[FakeTorrentClient]] = {
    "deluge": FakeDeluge,
    "qbittorrent": FakeQbittorrent,
}


class FakeBeetsAgent:
    """The beets-hermes agent: health, import jobs, and library reads keyed by acquisition."""

    def __init__(self, router: respx.Router, url: str) -> None:
        self.config_problems: list[str] = []
        self.jobs: dict[str, dict[str, Any]] = {}
        self.submitted: list[dict[str, Any]] = []
        self.library: dict[str, list[dict[str, Any]]] = {}  # acquisition id -> albums
        self.missing_paths: set[str] = set()
        self.history: list[str] = []  # folders recorded in beets' incremental history
        self.agent_api = 4
        self.history_down = False
        self.ignore: list[str] | None = [".*", "*.mp3"]
        # path -> what POST /inspect answers for it (the files' own tags)
        self.tags: dict[str, dict[str, Any]] = {}
        self.inspected: list[str] = []
        self.inspect_down = False
        self.next_job = 1
        router.get(f"{url}/healthz").mock(side_effect=self._health)
        router.post(f"{url}/import").mock(side_effect=self._import)
        router.post(f"{url}/history").mock(side_effect=self._history)
        router.post(f"{url}/inspect").mock(side_effect=self._inspect)
        router.get(url__regex=rf"{url}/jobs/(?P<job>[^/]+)$").mock(side_effect=self._job)
        router.get(url__regex=rf"{url}/library/acquisition/(?P<acq>[^/]+)$").mock(
            side_effect=self._acquisition
        )
        router.get(url__regex=rf"{url}/library/.*").respond(json={"albums": []})

    def _health(self, request: httpx.Request) -> httpx.Response:
        ok = not self.config_problems
        return httpx.Response(
            200,
            json={
                "ok": ok,
                "beets_version": "2.5.1",
                "agent_api": self.agent_api,
                "agent_version": "0.5.0",
                "config_ok": ok,
                "config_problems": self.config_problems,
                "worker_busy": False,
                "ignore": self.ignore,
            },
        )

    def _inspect(self, request: httpx.Request) -> httpx.Response:
        path = json.loads(request.content)["path"]
        self.inspected.append(path)
        if self.inspect_down:
            return httpx.Response(503, json={"error": "busy", "retry": True})
        if path in self.missing_paths:
            return httpx.Response(404, json={"error": f"path does not exist: {path}"})
        return httpx.Response(
            200, json=self.tags.get(path, {"files": 0, "release_group_ids": {}, "albums": []})
        )

    def _import(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if self.config_problems:
            return httpx.Response(
                409, json={"error": "unsafe", "config_problems": self.config_problems}
            )
        if body["path"] in self.missing_paths:
            return httpx.Response(404, json={"error": f"path does not exist: {body['path']}"})
        job_id = f"job{self.next_job}"
        self.next_job += 1
        self.jobs[job_id] = {
            "job_id": job_id,
            "acquisition_id": body["acquisition_id"],
            "path": body["path"],
            "search_id": body.get("search_id"),
            "release_group_id": body.get("release_group_id"),
            "status": "queued",
            "refused": False,
            "exit_code": None,
            "error": None,
            "log_tail": [],
        }
        self.submitted.append(body)
        return httpx.Response(202, json={"job_id": job_id})

    def _history(self, request: httpx.Request) -> httpx.Response:
        if self.history_down:
            return httpx.Response(503, json={"error": "state file busy"})
        path = json.loads(request.content)["path"]
        self.history.append(path)
        return httpx.Response(200, json={"recorded": 1, "paths": [[path]]})

    def _job(self, request: httpx.Request, job: str) -> httpx.Response:
        if job not in self.jobs:
            return httpx.Response(404, json={"error": "unknown job"})
        return httpx.Response(200, json=self.jobs[job])

    def _acquisition(self, request: httpx.Request, acq: str) -> httpx.Response:
        return httpx.Response(200, json={"albums": self.library.get(acq, [])})

    # -- helpers for tests ----------------------------------------------------
    def finish(
        self,
        job_id: str,
        *,
        exit_code: int = 0,
        imported_album: dict[str, Any] | None = None,
        match: list[dict[str, Any]] | None = None,
        import_log: list[str] | None = None,
    ) -> None:
        """The job finished. ``match`` is beets' score per task as the agent reports it
        (left out, the job is an older agent's, which reports none)."""
        job = self.jobs[job_id]
        job.update(status="finished", exit_code=exit_code, log_tail=["import log line"])
        if match is not None:
            job["match"] = match
        if import_log is not None:
            job["import_log_tail"] = import_log
        if imported_album is not None:
            self.library.setdefault(job["acquisition_id"], []).append(
                {**imported_album, "hermes_acquisition": job["acquisition_id"]}
            )

    def start(self, job_id: str) -> None:
        """The agent's worker picked the job up (it was queued until now)."""
        from datetime import UTC, datetime

        self.jobs[job_id].update(
            status="running", started_at=datetime.now(UTC).isoformat(timespec="seconds")
        )

    def refuse(self, job_id: str, reason: str) -> None:
        """The agent's release-group check refused the job before beets ran."""
        self.jobs[job_id].update(status="finished", refused=True, error=reason)


def browse_from_lookups(router: respx.Router, base: str) -> None:
    """MusicBrainz's release browse (``/release?release-group=<id>``), which choosing an
    import's release makes, answered from the group lookup the test mocks: the releases it
    lists, paged as MusicBrainz pages. A lookup that fails fails the browse alike."""

    def answer(request: httpx.Request) -> httpx.Response:
        group = request.url.params["release-group"]
        lookup = router.handler(httpx.Request("GET", f"{base}/release-group/{group}"))
        if lookup.status_code != 200:
            return lookup
        lookup.read()
        releases = list(lookup.json().get("releases") or [])
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params.get("limit", 100))
        return httpx.Response(
            200,
            json={"releases": releases[offset : offset + limit], "release-count": len(releases)},
        )

    router.get(url__regex=rf"{base}/release\?").mock(side_effect=answer)
