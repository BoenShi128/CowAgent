"""The model snapshot never moves keys implicitly or retargets local keys."""

import json
import os
import threading

import pytest
from types import SimpleNamespace

from agent.assets import model_profile


def test_model_selection_and_custom_provider_are_secret_free():
    source = {
        "model": "example",
        "open_ai_api_key": "dummy-key",
        "web_password": "dummy-password",
        "open_ai_api_base": "https://models.example/v1",
        "custom_providers": [
            {"id": "a", "name": "Custom", "model": "m", "api_key": "dummy-custom",
             "api_base": "https://custom.example/v1", "headers": {"Authorization": "dummy-header"}},
            {"id": "b", "api_base": "https://person:password@example.com/api"},
        ],
    }
    profile = model_profile._models(source)
    assert "dummy" not in json.dumps(profile)
    assert profile["custom_providers"] == [
        {"id": "a", "name": "Custom", "model": "m", "api_base": "https://custom.example/v1"},
    ]
    keys = model_profile._secrets(source, profile)
    assert keys == {
        "openai": {"endpoint": "https://models.example/v1", "key": "dummy-key"},
        "custom:a": {"endpoint": "https://custom.example/v1", "key": "dummy-custom"},
    }


def test_key_is_not_exported_with_a_fallback_address():
    source = {"open_ai_api_key": "dummy-key", "open_ai_api_base": "http://private.example/v1"}
    assert model_profile._secrets(source, model_profile._models(source)) == {}


def test_replace_and_clear_keep_unrelated_config(monkeypatch, tmp_path):
    import config
    from channel.web.core import _common
    from models import model_catalog

    local = {
        "web_password": "unrelated",
        "open_ai_api_key": "local",
        "open_ai_api_base": "https://local.example/v1",
        "custom_providers": [{"id": "same", "api_base": "https://local.example/v1", "api_key": "local-custom"}],
    }
    persisted = dict(local)
    monkeypatch.setattr(config, "conf", lambda: local)
    monkeypatch.setattr(config, "get_data_root", lambda: str(tmp_path))
    monkeypatch.setattr(_common, "_read_config_file_for_write", lambda: dict(persisted))
    def write(_, doc):
        persisted.clear()
        persisted.update(doc)

    monkeypatch.setattr(_common, "_write_config_file_for_write", write)
    monkeypatch.setattr(model_catalog, "get_catalog_map", lambda: {})
    monkeypatch.setattr(model_catalog, "get_hidden_map", lambda: {})
    models = {
        "open_ai_api_base": "https://remote.example/v1",
        "model": "remote-model",
        "custom_providers": [
            {"id": "same", "api_base": "https://remote.example/v1", "api_key": "injected"},
            {"id": "new", "api_base": "https://remote.example/v1"},
        ],
    }
    payload = {"version": 1, "models": models, "credentials_shared": True, "catalog": {}, "hidden": {}, "keys": {
        "openai": {"endpoint": "https://remote.example/v1", "key": "remote"},
        "custom:new": {"endpoint": "https://remote.example/v1", "key": "remote-custom"},
    }}
    model_profile.apply(payload)
    assert local["open_ai_api_key"] == "remote"
    assert "api_key" not in local["custom_providers"][0]
    assert local["custom_providers"][1]["api_key"] == "remote-custom"
    payload["keys"].clear()
    model_profile.apply(payload)
    assert not local.get("open_ai_api_key")
    assert "open_ai_api_key" not in persisted
    model_profile.clear()
    assert persisted == {"web_password": "unrelated"}


def test_transport_requires_https_and_refuses_redirects(monkeypatch):
    import requests

    calls = []

    def request(method, url, **kwargs):
        calls.append(kwargs)

        class Response:
            status_code = 302

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return Response()

    monkeypatch.setattr(requests, "request", request)
    assert model_profile.exchange("http://example.com", "dummy") == ("https_required", None)
    assert model_profile.exchange("https://example.com", "dummy") == ("failed", None)
    assert len(calls) == 1 and calls[0]["allow_redirects"] is False


def test_capability_selections_round_trip_and_clear(monkeypatch, tmp_path):
    import config
    from channel.web.core import _common
    from models import model_catalog

    for key in ("OPENAI_API_KEY", "OPENAI_API_BASE", "SKILL_IMAGE_GENERATION_MODEL",
                "SKILL_IMAGE_GENERATION_PROVIDER", "SKILL_IMAGE_GENERATION_CUSTOM_PROVIDER"):
        monkeypatch.setenv(key, "")
    hub = {
        "model": "shared-chat",
        "open_ai_api_key": "dummy-openai-key",
        "open_ai_api_base": "https://chat.example/v1",
        "chat_fallback": {"enabled": True, "chain": [{"provider": "openai", "model": "backup"}]},
        "voice_to_text": "openai", "voice_to_text_model": "asr",
        "text_to_voice": "openai", "text_to_voice_model": "tts", "tts_voice_id": "alloy",
        "always_reply_voice": True, "voice_reply_voice": False,
        "embedding_provider": "openai", "embedding_model": "embed", "embedding_dimensions": 1024,
        "tools": {
            "vision": {"provider": "openai", "model": "shared-vision", "api_key": "dummy-vision-secret"},
            "web_search": {"strategy": "fixed", "provider": "tavily", "disabled_providers": ["bing"]},
        },
        "skills": {"image-generation": {"provider": "custom:images", "model": "shared-image", "enabled": False}},
        "custom_providers": [
            {"id": "images", "api_base": "https://images.example/v1", "api_key": "dummy-image-key"},
        ],
    }
    local = {
        "tool": {"vision": {"model": "legacy-local", "enabled": False}},
        "tools": {"vision": {"timeout": 12}, "bash": {"enabled": True}},
        "skill": {"image-generation": {"provider": "old-provider"}},
        "skills": {"image-generation": {"enabled": True, "model": "local-image"}, "other": {"enabled": False}},
    }
    live = hub
    stored = hub
    monkeypatch.setattr(config, "conf", lambda: live)
    monkeypatch.setattr(config, "get_data_root", lambda: str(tmp_path))
    monkeypatch.setattr(_common, "_read_config_file_for_write", lambda: stored)
    monkeypatch.setattr(model_catalog, "get_catalog_map", dict)
    monkeypatch.setattr(model_catalog, "get_hidden_map", dict)

    def write(_, document):
        nonlocal stored
        stored = document

    monkeypatch.setattr(_common, "_write_config_file_for_write", write)
    exported = model_profile.snapshot(True)
    assert exported["routing"]["tools"]["vision"] == {"provider": "openai", "model": "shared-vision"}
    assert exported["routing"]["skills"]["image-generation"] == {"provider": "custom:images", "model": "shared-image"}
    assert "dummy-vision-secret" not in json.dumps(exported)
    live, stored = local, dict(local)

    older_payload = {key: val for key, val in exported.items() if key != "routing"}
    model_profile.apply(older_payload)
    assert live["skills"]["image-generation"]["model"] == "local-image"

    model_profile.apply(exported)
    assert stored["tools"]["vision"] == {"timeout": 12, "provider": "openai", "model": "shared-vision"}
    assert stored["tools"]["web_search"] == hub["tools"]["web_search"]
    assert "skill" not in stored
    assert stored["tool"]["vision"] == {"enabled": False}
    assert stored["skills"]["image-generation"] == {
        "enabled": True, "model": "shared-image", "provider": "custom:images",
    }
    assert stored["chat_fallback"] == hub["chat_fallback"]
    assert live["embedding_dimensions"] == 1024
    assert live["voice_to_text_model"] == "asr"
    assert live["tts_voice_id"] == "alloy" and live["always_reply_voice"] is True
    assert os.environ["OPENAI_API_KEY"] == "dummy-openai-key"
    assert os.environ["OPENAI_API_BASE"] == "https://chat.example/v1"
    assert os.environ["SKILL_IMAGE_GENERATION_MODEL"] == "shared-image"
    assert os.environ["SKILL_IMAGE_GENERATION_PROVIDER"] == "custom:images"
    assert json.loads(os.environ["SKILL_IMAGE_GENERATION_CUSTOM_PROVIDER"])["api_key"] == "dummy-image-key"

    model_profile.apply(dict(exported, routing={}))
    assert "SKILL_IMAGE_GENERATION_MODEL" not in os.environ
    assert "SKILL_IMAGE_GENERATION_CUSTOM_PROVIDER" not in os.environ
    assert stored["tools"]["vision"] == {"timeout": 12}
    model_profile.clear()
    assert "OPENAI_API_KEY" not in os.environ
    assert "embedding_dimensions" not in stored
    assert stored["tools"]["bash"] == {"enabled": True}
    assert stored["skills"] == {"image-generation": {"enabled": True}, "other": {"enabled": False}}


def test_transport_requires_explicit_proxy_trust(monkeypatch):
    import config
    from channel.web.api import assets
    from channel.web.core import _common

    calls = []
    service = SimpleNamespace(model_profile_for_peer=lambda *args: calls.append(args) or {"state": "available"})
    monkeypatch.setattr(assets, "_service", lambda: service)
    monkeypatch.setattr(assets, "_sync_device", lambda: {"id": "peer"})
    monkeypatch.setattr(_common, "_is_password_enabled", lambda: True)
    env = {
        "wsgi.url_scheme": "http", "REMOTE_ADDR": "127.0.0.1",
        "HTTP_AUTHORIZATION": "Bearer dummy", "HTTP_X_FORWARDED_PROTO": "https",
    }
    monkeypatch.setattr(assets, "web", SimpleNamespace(ctx=SimpleNamespace(env=env), header=lambda *args: None))
    serve = assets.AssetsModelProfileHandler._serve
    settings = {}
    monkeypatch.setattr(config, "conf", lambda: settings)
    assert json.loads(serve("", ""))["state"] == "https_required"
    assert not calls
    settings["model_profile_trust_loopback_proxy"] = True
    assert json.loads(serve("", ""))["state"] == "available"
    env["REMOTE_ADDR"] = "203.0.113.1"
    assert json.loads(serve("", ""))["state"] == "https_required"
    assert len(calls) == 1


def test_request_approval_revocation_and_retry(monkeypatch):
    from agent.assets import service as assets
    from agent.assets.sync import SyncError
    from channel.web.core import _common

    def make_service(mode, data):
        svc = assets.AssetService.__new__(assets.AssetService)
        svc._round_lock = threading.Lock()
        svc.mode = lambda: mode
        svc.settings = lambda: data
        svc._save_settings = lambda _: None
        svc.kick = lambda: None
        return svc

    hub_data = {"model_profile_grants": {"peer": {"models": True, "credentials": True}}}
    child_data = {"url": "https://example.com"}
    hub = make_service(assets.MODE_HUB, hub_data)
    child = make_service(assets.MODE_KERNEL, child_data)
    child._credential = lambda: {"password": "dummy"}
    monkeypatch.setattr(assets, "hub_devices", lambda: [{"id": "peer"}])
    monkeypatch.setattr(_common, "_is_password_enabled", lambda: True)
    cleared = []
    applied = []
    monkeypatch.setattr(model_profile, "clear", lambda: cleared.append(True))
    monkeypatch.setattr(model_profile, "apply", applied.append)
    monkeypatch.setattr(model_profile, "snapshot", lambda _: {"key": "dummy"})

    def exchange(url, token, *, action="", request_id=""):
        result = hub.model_profile_for_peer("peer", request_id, action)
        return result["state"], result.get("profile")

    monkeypatch.setattr(model_profile, "exchange", exchange)
    with pytest.raises(SyncError):
        child.update_model_profile("request", "", "")
    assert not cleared
    hub.update_model_profile("enable", "", "")
    with pytest.raises(SyncError):
        hub.update_model_profile("approve", "peer", "stale")
    child.update_model_profile("request", "", "")
    child._sync_model_profile(child_data)
    rid = child_data["model_profile_client"]["id"]
    assert hub.model_profile_for_peer("peer", rid, "") == {"state": "pending"}
    hub.update_model_profile("reject", "peer", rid)
    child._sync_model_profile(child_data)
    assert child_data["model_profile_client"]["state"] == "rejected"
    assert not applied

    child.update_model_profile("request", "", "")
    child._sync_model_profile(child_data)
    rid = child_data["model_profile_client"]["id"]
    hub.update_model_profile("approve", "peer", rid)
    assert hub.model_profile_for_peer("other", rid, "") == {"state": "missing"}
    child._sync_model_profile(child_data)
    assert applied == [{"key": "dummy"}]
    count = len(cleared)
    monkeypatch.setattr(model_profile, "exchange", lambda *args, **kw: ("failed", None))
    child._sync_model_profile(child_data)
    assert len(cleared) == count
    assert child_data["model_profile_client"]["state"] == "approved"
    monkeypatch.setattr(model_profile, "exchange", exchange)
    hub.update_model_profile("revoke", "peer", rid)
    child._sync_model_profile(child_data)
    assert len(cleared) == count + 1
    assert child_data["model_profile_client"]["state"] == "revoked"

    child.update_model_profile("request", "", "")
    child._sync_model_profile(child_data)
    child.update_model_profile("cancel", "", "")
    assert child_data["model_profile_client"]["state"] == "cancelled"
    child.update_model_profile("request", "", "")
    child._sync_model_profile(child_data)
    assert child_data["model_profile_client"]["result"] == "pending"
