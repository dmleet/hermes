"""The qBittorrent client: its states reduced to the client-neutral status, and the replies
of both the version probed (5.3) and the older ones it still has to read."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from hermes.integrations.qbittorrent import QbittorrentClient, QbittorrentError, _status
from hermes.integrations.torrents import Phase
from tests.fakes import FakeQbittorrent

pytestmark = pytest.mark.respx(assert_all_called=False)

URL = "http://qbt.test"
TORRENT = Path(__file__).resolve().parents[1] / "fixtures" / "torrents" / "gettysburg-audio.torrent"
INFOHASH = "7838b1f9b3ab320d9e1b265dff0334bcb6238577"


def row(state: str, **kw: object) -> dict[str, object]:
    return {
        "hash": INFOHASH,
        "name": "gettysburg_shurtagal_librivox",
        "state": state,
        "progress": 0.25,
        "completed": 10,
        "size": 40,
        "save_path": "/downloads/complete/hermes/1",
        "download_path": "/downloads/pending/hermes/1",
        "content_path": "/downloads/pending/hermes/1/gettysburg_shurtagal_librivox",
        "num_seeds": 3,
        **kw,
    }


@pytest.mark.parametrize(
    ("state", "phase"),
    [
        ("downloading", Phase.ACTIVE),
        ("stalledDL", Phase.ACTIVE),  # no peers yet, still a download (Deluge: Downloading)
        ("metaDL", Phase.ACTIVE),
        ("uploading", Phase.ACTIVE),
        ("stalledUP", Phase.ACTIVE),
        ("forcedUP", Phase.ACTIVE),
        ("queuedDL", Phase.WAITING),
        ("queuedUP", Phase.WAITING),
        ("pausedDL", Phase.WAITING),  # before 5.0
        ("stoppedDL", Phase.WAITING),
        ("stoppedUP", Phase.WAITING),
        ("checkingDL", Phase.BUSY),
        ("checkingUP", Phase.BUSY),
        ("checkingResumeData", Phase.BUSY),
        ("allocating", Phase.BUSY),
        ("moving", Phase.BUSY),
        ("error", Phase.ERROR),
        ("missingFiles", Phase.ERROR),
        ("unknown", Phase.WAITING),
    ],
)
def test_states_map_to_phases(state: str, phase: Phase) -> None:
    assert _status(row(state)).phase == phase


def test_where_the_files_are_comes_from_content_path_not_save_path() -> None:
    """Probed on 5.3: `save_path` names the completed directory from the moment of the add;
    only `content_path` moves when the files do."""
    downloading = _status(row("downloading"))
    assert downloading.save_path == "/downloads/pending/hermes/1"
    assert not downloading.complete
    assert (downloading.total_done, downloading.total_wanted, downloading.num_seeds) == (10, 40, 3)
    done = _status(
        row(
            "stalledUP",
            progress=1,
            content_path="/downloads/complete/hermes/1/gettysburg_shurtagal_librivox",
        )
    )
    assert done.complete and done.save_path == "/downloads/complete/hermes/1"
    assert done.content_path == "/downloads/complete/hermes/1/gettysburg_shurtagal_librivox"
    # A single-file torrent's content path is the file; its directory is still the answer.
    single = _status(row("stalledUP", progress=1, content_path="/downloads/complete/a.flac"))
    assert single.save_path == "/downloads/complete"
    # No content path yet (metadata still loading): the directory it downloads into.
    assert _status(row("metaDL", content_path="")).save_path == "/downloads/pending/hermes/1"


async def test_add_logs_in_tags_and_reports_the_infohash(respx_mock: respx.Router) -> None:
    fake = FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(URL, "admin", "pw")
    await client.ensure_label("hermes")
    infohash = await client.add_torrent(
        TORRENT.read_bytes(),
        filename="hermes-1.torrent",
        download_path="/downloads/pending/hermes/1",
        completed_path="/downloads/complete/hermes/1",
        label="hermes",
    )
    assert infohash == INFOHASH and fake.logins == 1
    assert fake.torrents[INFOHASH].label == "hermes"
    (status,) = (await client.statuses([INFOHASH.upper()])).values()
    assert status.save_path == "/downloads/pending/hermes/1" and status.phase == Phase.ACTIVE
    found = await client.find_at(["/downloads/pending/hermes/1/"])
    assert list(found) == [INFOHASH]
    assert await client.find_at(["/downloads/pending/hermes/10"]) == {}
    await client.aclose()


async def test_a_duplicate_add_adopts_and_a_refused_one_raises(respx_mock: respx.Router) -> None:
    fake = FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(URL, "admin", "pw")
    data = TORRENT.read_bytes()
    paths = {"download_path": "/p", "completed_path": "/c", "label": "hermes"}
    assert await client.add_torrent(data, filename="a.torrent", **paths) == INFOHASH
    assert await client.add_torrent(data, filename="a.torrent", **paths) == INFOHASH  # 409
    fake.remove(INFOHASH)
    fake.fail_add = "not a valid torrent file"
    with pytest.raises(QbittorrentError, match="415"):
        await client.add_torrent(data, filename="a.torrent", **paths)
    await client.aclose()


async def test_an_expired_session_logs_in_again(respx_mock: respx.Router) -> None:
    fake = FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(URL, "admin", "pw")
    assert await client.statuses([INFOHASH]) == {}
    fake.expire_session()  # qBittorrent restarted, or the session timed out
    assert await client.statuses([INFOHASH]) == {}
    assert fake.logins == 2
    await client.aclose()


async def test_a_wrong_password_is_named(respx_mock: respx.Router) -> None:
    FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(URL, "admin", "nope")
    with pytest.raises(QbittorrentError, match="user name or password"):
        await client.statuses([INFOHASH])
    health = await client.health()
    assert not health.ok and "user name or password" in health.detail
    await client.aclose()


async def test_older_versions_replies_are_read(respx_mock: respx.Router) -> None:
    """Before 5.x: login answers 200 "Ok." (a refusal 200 "Fails."), an add 200 "Ok.", and a
    duplicate 200 "Fails." where 5.x says 409."""
    respx_mock.post(f"{URL}/api/v2/auth/login").respond(
        200, text="Ok.", headers={"set-cookie": "SID=x; path=/"}
    )
    add = respx_mock.post(f"{URL}/api/v2/torrents/add").respond(200, text="Ok.")
    respx_mock.get(f"{URL}/api/v2/torrents/info").respond(200, json=[row("downloading")])
    client = QbittorrentClient(URL, "admin", "pw")
    paths = {"download_path": "/p", "completed_path": "/c", "label": "hermes"}
    data = TORRENT.read_bytes()
    assert await client.add_torrent(data, filename="a.torrent", **paths) == INFOHASH
    add.respond(200, text="Fails.")
    assert await client.add_torrent(data, filename="a.torrent", **paths) == INFOHASH  # held
    respx_mock.get(f"{URL}/api/v2/torrents/info").respond(200, json=[])
    with pytest.raises(QbittorrentError, match="refused"):
        await client.add_torrent(data, filename="a.torrent", **paths)
    await client.aclose()

    respx_mock.post(f"{URL}/api/v2/auth/login").respond(200, text="Fails.")
    client = QbittorrentClient(URL, "admin", "wrong")
    with pytest.raises(QbittorrentError, match="user name or password"):
        await client.statuses([INFOHASH])
    await client.aclose()


async def test_no_password_means_no_login(respx_mock: respx.Router) -> None:
    """A qBittorrent that bypasses authentication for Hermes's subnet."""
    login = respx_mock.post(f"{URL}/api/v2/auth/login").respond(204)
    respx_mock.get(f"{URL}/api/v2/app/version").respond(200, text="v5.3.1")
    respx_mock.get(f"{URL}/api/v2/app/webapiVersion").respond(200, text="2.16.2")
    client = QbittorrentClient(URL, "admin", None)
    health = await client.health()
    assert health.ok and health.data == {"version": "v5.3.1", "api": "2.16.2", "auth": "none"}
    assert login.call_count == 0
    await client.aclose()


async def test_an_api_key_replaces_the_login(respx_mock: respx.Router) -> None:
    """5.2+: the key goes on every request as a bearer token. No login, even with a
    password also configured (the auth endpoints refuse a key), and no session to renew."""
    fake = FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(URL, "admin", "pw", api_key=fake.api_key)
    infohash = await client.add_torrent(
        TORRENT.read_bytes(),
        filename="a.torrent",
        download_path="/downloads/pending",
        completed_path="/downloads/complete",
        label="hermes",
    )
    assert infohash == INFOHASH and INFOHASH in await client.statuses([INFOHASH])
    fake.expire_session()  # a restart: nothing to do with a key
    assert INFOHASH in await client.statuses([INFOHASH])
    health = await client.health()
    assert health.ok and health.data["auth"] == "api key"
    assert fake.logins == 0 and fake.key_requests >= 4
    await client.aclose()


async def test_a_refused_api_key_is_named(respx_mock: respx.Router) -> None:
    """A regenerated key is refused with 403 (probed on 5.3.1), the answer a qBittorrent
    older than 5.2 also gives, since it ignores the header; named either way, and the
    password beside the key is never tried. A 401 is read the same way."""
    fake = FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(URL, "admin", "pw", api_key="qbt_" + "x" * 28)
    with pytest.raises(QbittorrentError, match="API key was refused"):
        await client.statuses([INFOHASH])
    health = await client.health()
    assert not health.ok and "HTTP 403" in health.detail and "older than 5.2" in health.detail
    assert fake.logins == 0
    await client.aclose()

    other = "http://qbt-other.test"
    respx_mock.get(f"{other}/api/v2/app/version").respond(401, text="Unauthorized")
    client = QbittorrentClient(other, "admin", None, api_key=fake.api_key)
    health = await client.health()
    assert not health.ok and "HTTP 401" in health.detail and "API key" in health.detail
    await client.aclose()


async def test_an_unreachable_client_raises_a_transport_error(respx_mock: respx.Router) -> None:
    respx_mock.post(f"{URL}/api/v2/auth/login").mock(side_effect=httpx.ConnectError("down"))
    client = QbittorrentClient(URL, "admin", "pw")
    with pytest.raises(httpx.ConnectError):
        await client.statuses([INFOHASH])
    assert not (await client.health()).ok
    await client.aclose()


async def test_the_category_goes_on_with_the_add(respx_mock: respx.Router) -> None:
    """Probed on 5.3: an add naming a category qBittorrent lacks creates it with no save
    path, and the torrent keeps the paths it was given (automatic management stays off)."""
    fake = FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(URL, "admin", "pw", category="music")
    await client.add_torrent(
        TORRENT.read_bytes(),
        filename="a.torrent",
        download_path="/downloads/pending",
        completed_path="/downloads/complete",
        label="hermes",
    )
    added = fake.torrents[INFOHASH]
    assert (added.category, added.label) == ("music", "hermes")
    assert added.completed_path == "/downloads/complete"
    assert fake.categories == {"music": ""}
    await client.aclose()

    fake.remove(INFOHASH)
    client = QbittorrentClient(URL, "admin", "pw")  # no category configured: none sent
    await client.add_torrent(
        TORRENT.read_bytes(),
        filename="a.torrent",
        download_path="/p",
        completed_path="/c",
        label="hermes",
    )
    assert fake.torrents[INFOHASH].category == ""
    await client.aclose()


async def test_health_reports_where_the_category_saves(respx_mock: respx.Router) -> None:
    """Healthy either way (Hermes sets its own paths), but a category whose save path is not
    the completed root is named, since automatic management would move a torrent there."""
    fake = FakeQbittorrent(respx_mock, URL)
    client = QbittorrentClient(
        URL, "admin", "pw", category="music", category_path="/downloads/complete/"
    )
    missing = await client.health()
    assert missing.ok and "does not exist yet" in missing.detail
    assert missing.data["category"] == "music"

    fake.categories["music"] = ""
    unset = await client.health()
    assert unset.ok and "no save path" in unset.detail and "/downloads/complete" in unset.detail

    fake.categories["music"] = "/downloads/complete"
    matching = await client.health()
    assert matching.ok and matching.detail == "ok"
    assert matching.data["category_save_path"] == "/downloads/complete"

    fake.categories["music"] = "/downloads/music"
    other = await client.health()
    assert other.ok and "/downloads/music" in other.detail
    await client.aclose()

    # Per-acquisition layout: nothing to compare against, so only reported.
    client = QbittorrentClient(URL, "admin", "pw", category="music")
    assert (await client.health()).detail == "ok"
    await client.aclose()


async def test_the_inbox_reads_only_what_it_names(respx_mock: respx.Router) -> None:
    fake = FakeQbittorrent(respx_mock, URL)
    fake.categories = {"music": "/pool", "hermes-in": "/pool"}
    fake.browser_add("aa" * 20, name="Album", save_path="/pool")
    fake.browser_add("bb" * 20, name="Magnet", save_path="/pool", has_metadata=False)
    fake.browser_add("cc" * 20, name="Loose", save_path="/pool", root=False)
    fake.put("dd" * 20, path="/elsewhere")  # not in the inbox
    client = QbittorrentClient(URL, "admin", "pw")
    rows = {t.infohash: t for t in await client.inbox("hermes-in")}
    assert set(rows) == {"aa" * 20, "bb" * 20, "cc" * 20}
    album = rows["aa" * 20]
    assert album.root_path == "/pool/Album" and album.auto_tmm and album.has_metadata
    assert not rows["bb" * 20].has_metadata and rows["cc" * 20].root_path == ""
    # the passkey-carrying fields never reach the dataclass
    assert "SECRETPASSKEY" not in repr(rows)
    files = await client.files("aa" * 20)
    assert files[0].path == "Album/01 Track.flac" and files[0].wanted
    await client.aclose()


async def test_category_save_paths_resolve_as_qbittorrent_does(respx_mock: respx.Router) -> None:
    """Probed on 5.3: an empty category path is <default save path>/<category>, a relative
    one is under the default save path."""
    fake = FakeQbittorrent(respx_mock, URL)
    fake.default_save_path = "/downloads/complete"
    fake.categories = {"music": "/pool/", "empty": "", "rel": "sub/dir"}
    client = QbittorrentClient(URL, "admin", "pw")
    assert await client.category_save_paths() == {
        "music": "/pool",
        "empty": "/downloads/complete/empty",
        "rel": "/downloads/complete/sub/dir",
    }
    fake.browser_add("aa" * 20, name="Album", save_path="/pool", auto_tmm=False)
    with pytest.raises(QbittorrentError, match="409"):
        await client.set_category("aa" * 20, "missing")  # never created by Hermes
    await client.set_category("aa" * 20, "music")
    assert fake.torrents["aa" * 20].category == "music"
    await client.aclose()


async def test_health_names_an_inbox_saving_elsewhere(respx_mock: respx.Router) -> None:
    fake = FakeQbittorrent(respx_mock, URL)
    fake.categories = {"music": "/pool", "hermes-in": "/pool"}
    client = QbittorrentClient(URL, "admin", "pw", category="music", inbox_category="hermes-in")
    same = await client.health()
    assert same.ok and same.detail == "ok" and same.data["inbox_save_path"] == "/pool"
    fake.categories["hermes-in"] = ""
    other = await client.health()
    assert other.ok and "/downloads/complete/hermes-in" in other.detail
    del fake.categories["hermes-in"]
    assert "does not exist" in (await client.health()).detail
    await client.aclose()
