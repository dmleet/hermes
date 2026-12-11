"""qBittorrent Web API client (``/api/v2``), one implementation of
``integrations.torrents.TorrentClient``. The session cookie is kept on the httpx client.

Read against qBittorrent 5.3 (Web API 2.16) and written to accept the older replies too:
login answers 204 (older: 200 "Ok."; a refusal is 401, older 200 "Fails."), an add answers
a JSON summary (older: "Ok."), a duplicate add 409 (older: "Fails.").
"""

from __future__ import annotations

import hashlib
import posixpath
from typing import Any

import httpx

from hermes.bencode import decode, encode
from hermes.integrations import HealthResult
from hermes.integrations.torrents import Phase, TorrentClientError, TorrentStatus

# qBittorrent's torrent states (5.x renamed paused* to stopped*; both are listed). A torrent
# with no peers is "stalled", which is still transferring as far as Hermes cares.
_PHASES = {
    "downloading": Phase.ACTIVE,
    "forcedDL": Phase.ACTIVE,
    "stalledDL": Phase.ACTIVE,
    "metaDL": Phase.ACTIVE,
    "forcedMetaDL": Phase.ACTIVE,
    "uploading": Phase.ACTIVE,
    "forcedUP": Phase.ACTIVE,
    "stalledUP": Phase.ACTIVE,
    "queuedDL": Phase.WAITING,
    "queuedUP": Phase.WAITING,
    "pausedDL": Phase.WAITING,
    "pausedUP": Phase.WAITING,
    "stoppedDL": Phase.WAITING,
    "stoppedUP": Phase.WAITING,
    "checkingDL": Phase.BUSY,
    "checkingUP": Phase.BUSY,
    "checkingResumeData": Phase.BUSY,
    "allocating": Phase.BUSY,
    "moving": Phase.BUSY,
    "error": Phase.ERROR,
    "missingFiles": Phase.ERROR,
}


class QbittorrentError(TorrentClientError):
    pass


def _infohash(torrent: bytes) -> str:
    return hashlib.sha1(encode(decode(torrent)[b"info"])).hexdigest()


def _status(raw: dict[str, Any]) -> TorrentStatus:
    complete = float(raw.get("progress") or 0) >= 1.0
    content_path = str(raw.get("content_path") or "")
    # `save_path` is where the torrent ends up, even while it still downloads into
    # `download_path`; `content_path` is where its files are now, so its directory is the
    # one that says whether the completed move has happened.
    if content_path:
        current = posixpath.dirname(content_path.rstrip("/"))
    elif not complete and raw.get("download_path"):
        current = str(raw["download_path"])
    else:
        current = str(raw.get("save_path") or "")
    return TorrentStatus(
        name=str(raw.get("name") or ""),
        phase=_PHASES.get(str(raw.get("state") or ""), Phase.WAITING),
        complete=complete,
        total_done=int(raw.get("completed") or 0),
        total_wanted=int(raw.get("size") or 0),
        save_path=current,
        content_path=content_path or f"{current.rstrip('/')}/{raw.get('name') or ''}",
        num_seeds=int(raw.get("num_seeds") or 0),
    )


class QbittorrentClient:
    kind = "qBittorrent"

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str | None,
        *,
        name: str = "qbittorrent",
        category: str | None = None,
        category_path: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        """``category`` goes on every add; ``category_path`` is the save path the health
        check expects that category to have (the completed root in the flat layout), or
        None when there is nothing to compare."""
        self.name = name
        self._category = category
        self._category_path = category_path
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)
        self._username = username
        self._password = password
        self._authenticated = False

    async def aclose(self) -> None:
        await self._http.aclose()

    async def login(self) -> None:
        if self._password is None:
            return  # the Web UI bypasses authentication for this client's subnet
        resp = await self._http.post(
            "/api/v2/auth/login", data={"username": self._username, "password": self._password}
        )
        if resp.status_code == 401 or resp.text.strip() == "Fails.":
            raise QbittorrentError("login rejected the user name or password")
        if resp.status_code == 403:
            raise QbittorrentError("login refused: the Web UI has banned this address")
        resp.raise_for_status()
        self._authenticated = True

    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        if not self._authenticated:
            await self.login()
        resp = await self._http.request(method, f"/api/v2/{path}", **kw)
        if resp.status_code == 403 and self._password is not None:
            # The session expired or qBittorrent restarted: log in again, try once more.
            self._authenticated = False
            await self.login()
            resp = await self._http.request(method, f"/api/v2/{path}", **kw)
        return resp

    async def _ok(self, method: str, path: str, **kw: Any) -> httpx.Response:
        resp = await self._request(method, path, **kw)
        if resp.is_error:
            raise QbittorrentError(f"{path}: HTTP {resp.status_code} {resp.text[:200]}")
        return resp

    # -- torrent operations -------------------------------------------------------

    async def add_torrent(
        self, data: bytes, *, filename: str, download_path: str, completed_path: str, label: str
    ) -> str:
        """Add a .torrent; returns its infohash. If qBittorrent already has it, adopt it.
        Everything that decides where the files go is set per torrent, so the client's own
        defaults do not matter: no automatic management (it would move the torrent to a
        category's path), the torrent's own root folder kept (a flat pool must not get its
        files loose), and the download path used until it finishes. The tag goes on with the
        add: qBittorrent adds asynchronously and answers 200 to ``addTags`` for a hash it
        does not hold yet, so a tag set straight after the add was silently dropped (seen in
        the compose stack, 2026-12-10). The category, when configured, goes on the same way;
        a category qBittorrent does not have yet is created by the add, with no save path
        (probed on 5.3), so Hermes never creates or edits one."""
        form = {
            "savepath": completed_path,
            "downloadPath": download_path,
            "useDownloadPath": "true",
            "autoTMM": "false",
            "contentLayout": "Original",
            "tags": label,
            "paused": "false",  # before 5.0
            "stopped": "false",
        }
        if self._category:
            form["category"] = self._category
        resp = await self._request(
            "POST",
            "torrents/add",
            data=form,
            files={"torrents": (filename, data, "application/x-bittorrent")},
        )
        infohash = _infohash(data)
        body: Any = None
        if "json" in resp.headers.get("content-type", ""):
            body = resp.json()
        refused = (
            resp.status_code == 409
            or resp.text.strip() == "Fails."
            or (isinstance(body, dict) and body.get("success_count") == 0)
        )
        if refused:
            # A duplicate is refused like a broken file: tell them apart by asking.
            if infohash in await self.statuses([infohash]):
                return infohash
            raise QbittorrentError(f"torrents/add refused {filename}: {resp.text[:200]}")
        if resp.is_error:
            raise QbittorrentError(f"torrents/add: HTTP {resp.status_code} {resp.text[:200]}")
        added = body.get("added_torrent_ids") if isinstance(body, dict) else None
        return str(added[0]).lower() if added else infohash

    async def ensure_label(self, label: str) -> None:
        await self._ok("POST", "torrents/createTags", data={"tags": label})

    async def set_label(self, infohash: str, label: str) -> None:
        await self._ok("POST", "torrents/addTags", data={"hashes": infohash, "tags": label})

    async def _info(self, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        resp = await self._ok("GET", "torrents/info", params=params or {})
        return list(resp.json() or [])

    async def statuses(self, infohashes: list[str]) -> dict[str, TorrentStatus]:
        if not infohashes:
            return {}
        rows = await self._info({"hashes": "|".join(h.lower() for h in infohashes)})
        return {str(r["hash"]).lower(): _status(r) for r in rows}

    async def find_at(self, locations: list[str]) -> dict[str, TorrentStatus]:
        """Torrents whose files are in one of ``locations``. The API has no filter by path,
        so this reads the whole list: only the per-acquisition layout's interrupted-submit
        recovery asks."""
        wanted = {loc.rstrip("/") for loc in locations}
        found: dict[str, TorrentStatus] = {}
        for row in await self._info():
            status = _status(row)
            if status.save_path.rstrip("/") in wanted:
                found[str(row["hash"]).lower()] = status
        return found

    async def health(self) -> HealthResult:
        try:
            await self.login()
            version = (await self._ok("GET", "app/version")).text.strip()
            api = (await self._ok("GET", "app/webapiVersion")).text.strip()
            data: dict[str, Any] = {"version": version, "api": api}
            detail = "ok"
            if self._category:
                detail = await self._check_category(data)
        except (httpx.HTTPError, QbittorrentError) as exc:
            return HealthResult(self.name, ok=False, detail=str(exc))
        return HealthResult(self.name, ok=True, detail=detail, data=data)

    async def _check_category(self, data: dict[str, Any]) -> str:
        """Report the category's save path, and say so when it is not where Hermes puts the
        files. Still healthy: Hermes adds with its own paths and automatic management off,
        so its downloads are unaffected; but a torrent later switched to automatic
        management would be moved to the category's path."""
        name = str(self._category)
        categories = (await self._ok("GET", "torrents/categories")).json() or {}
        data["category"] = name
        if name not in categories:
            return f"ok; category {name!r} does not exist yet (the first add creates it)"
        save_path = str(categories[name].get("savePath") or "")
        data["category_save_path"] = save_path
        expected = self._category_path
        if expected is None or save_path.rstrip("/") == expected.rstrip("/"):
            return "ok"
        where = save_path or "no save path (the default save path's subfolder)"
        return (
            f"ok, but category {name!r} has {where}, not {expected}: a torrent switched to "
            "automatic management would be moved there"
        )
