from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from hermes.config import PathsPolicy, Policy, load_policy
from tests.conftest import ROOT


def test_example_config_matches_defaults() -> None:
    assert load_policy(ROOT / "config.example.yaml") == Policy()


def test_defaults_are_safe() -> None:
    policy = Policy()
    assert policy.dry_run is True
    assert policy.approval.auto_approve == [] and policy.approval.timid is True
    assert policy.listenbrainz.playlists["weekly-jams"] == "ignore"


def test_unknown_key_is_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("quality:\n  require_fromat: FLAC\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="require_fromat"):
        load_policy(cfg)


def test_playlist_mode_is_validated(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("listenbrainz:\n  playlists:\n    weekly-jams: maybe\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_policy(cfg)


def test_empty_file_is_all_defaults(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("", encoding="utf-8")
    assert load_policy(cfg) == Policy()


def test_path_mapping_defaults_match_home_cluster() -> None:
    paths = PathsPolicy()
    assert paths.to_beets("/downloads/complete/hermes/12/Album") == "/downloads/hermes/12/Album"
    assert paths.to_beets("/downloads/pending/hermes/12") == "/downloads/pending/hermes/12"


def test_torrents_layout_locations() -> None:
    per = Policy.model_validate({"torrents": {"pending_root": "/p/", "completed_root": "/c"}})
    assert per.torrents.locations(12) == ("/p/12", "/c/12")
    flat = Policy.model_validate(
        {"torrents": {"pending_root": "/p/", "completed_root": "/c", "layout": "flat"}}
    )
    assert flat.torrents.locations(12) == ("/p", "/c")
    with pytest.raises(ValueError):
        Policy.model_validate({"torrents": {"layout": "nested"}})


def test_torrent_client_instance_routing() -> None:
    policy = Policy.model_validate(
        {
            "torrents": {
                "instances": {
                    "a": {"url": "http://a", "indexers": ["Tracker A"]},
                    "b": {"type": "qbittorrent", "url": "http://b", "indexers": ["Tracker B"]},
                },
                "default_instance": "a",
            }
        }
    )
    assert policy.torrents.instance_for("Tracker B") == "b"
    assert policy.torrents.instance_for("tracker b") == "b"
    assert policy.torrents.instance_for("SomeOtherTracker") == "a"
    assert Policy().torrents.instance_for("Tracker B") is None
    assert policy.torrents.instances["a"].type == "deluge"  # the default, as before 0.12.0
    assert policy.torrents.instances["b"].username == "admin"
    with pytest.raises(ValueError):
        Policy.model_validate({"torrents": {"instances": {"x": {"type": "rtorrent", "url": "u"}}}})


def test_a_category_is_a_qbittorrent_setting() -> None:
    def instance(**kw: object) -> dict[str, object]:
        return {"torrents": {"instances": {"q": {"url": "http://q", **kw}}}}

    policy = Policy.model_validate(instance(type="qbittorrent", category=" music "))
    assert policy.torrents.instances["q"].category == "music"
    assert (
        Policy.model_validate(instance(type="qbittorrent")).torrents.instances["q"].category is None
    )
    assert Policy.model_validate(instance(type="qbittorrent", category="music/flac"))
    with pytest.raises(ValidationError, match="qBittorrent setting"):
        Policy.model_validate(instance(category="music"))  # a Deluge instance
    for bad in ("", "/music", "music/", "a//b"):
        with pytest.raises(ValidationError, match="not a qBittorrent category name"):
            Policy.model_validate(instance(type="qbittorrent", category=bad))


def test_an_inbox_category_sits_beside_a_category_on_qbittorrent() -> None:
    def instance(**kw: object) -> dict[str, object]:
        return {"torrents": {"instances": {"q": {"url": "http://q", **kw}}}}

    q = Policy.model_validate(
        instance(type="qbittorrent", category="music", inbox_category=" hermes-in ")
    ).torrents.instances["q"]
    assert q.inbox_category == "hermes-in"
    with pytest.raises(ValidationError, match="inbox_category needs category"):
        Policy.model_validate(instance(type="qbittorrent", inbox_category="hermes-in"))
    with pytest.raises(ValidationError, match="must differ"):
        Policy.model_validate(
            instance(type="qbittorrent", category="music", inbox_category="music")
        )
    with pytest.raises(ValidationError, match="qBittorrent setting"):
        Policy.model_validate(instance(inbox_category="hermes-in"))  # a Deluge instance
    with pytest.raises(ValidationError, match="not a qBittorrent category name"):
        Policy.model_validate(instance(type="qbittorrent", category="music", inbox_category="/x"))


def test_config_written_before_the_rename_still_loads(tmp_path: Path) -> None:
    """0.12.0 renamed `deluge` to `torrents` and `paths.deluge_root` to `paths.client_root`:
    a deployed config with the old names means the same thing, and giving both is an error."""
    cfg = tmp_path / "old.yaml"
    cfg.write_text(
        "deluge:\n"
        "  instances:\n"
        "    a: {url: 'http://deluge-a:8112', indexers: ['Tracker A']}\n"
        "  layout: flat\n"
        "paths:\n"
        "  deluge_root: /dl/complete\n",
        encoding="utf-8",
    )
    policy = load_policy(cfg)
    assert policy.torrents.instances["a"].type == "deluge"
    assert policy.torrents.layout == "flat"
    assert policy.paths.client_root == "/dl/complete"
    with pytest.raises(ValueError, match="not both"):
        Policy.model_validate({"deluge": {}, "torrents": {}})
    with pytest.raises(ValueError, match="not both"):
        Policy.model_validate({"paths": {"deluge_root": "/a", "client_root": "/b"}})


def test_the_old_password_variable_is_still_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from hermes.config import Settings

    monkeypatch.delenv("TORRENT_CLIENT_PASSWORD", raising=False)
    monkeypatch.setenv("DELUGE_PASSWORD", "old")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.torrent_client_password is not None
    assert settings.torrent_client_password.get_secret_value() == "old"
    monkeypatch.setenv("TORRENT_CLIENT_PASSWORD", "new")
    monkeypatch.delenv("DELUGE_PASSWORD")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.torrent_client_password is not None
    assert settings.torrent_client_password.get_secret_value() == "new"
