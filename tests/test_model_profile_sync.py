"""The model snapshot never moves keys implicitly or retargets local keys."""

import json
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


def test_import_opt_in_and_endpoint_binding(monkeypatch, tmp_path):
    import config
    from channel.web.core import _common

    local = {
        "open_ai_api_key": "local",
        "open_ai_api_base": "https://local.example/v1",
        "custom_providers": [{"id": "same", "api_base": "https://local.example/v1", "api_key": "local-custom"}],
    }
    persisted = dict(local)
    monkeypatch.setattr(config, "conf", lambda: local)
    monkeypatch.setattr(config, "get_data_root", lambda: str(tmp_path))
    monkeypatch.setattr(_common, "_read_config_file_for_write", lambda: dict(persisted))
    monkeypatch.setattr(_common, "_write_config_file_for_write", lambda _, doc: persisted.update(doc))
    models = {
        "open_ai_api_base": "https://remote.example/v1",
        "model": "remote-model",
        "custom_providers": [
            {"id": "same", "api_base": "https://remote.example/v1", "api_key": "injected"},
            {"id": "new", "api_base": "https://remote.example/v1"},
        ],
    }
    payload = {"version": 1, "models": models, "keys": {
        "openai": {"endpoint": "https://remote.example/v1", "key": "remote"},
        "custom:new": {"endpoint": "https://remote.example/v1", "key": "remote-custom"},
    }}
    model_profile.apply(payload, accept_credentials=False)
    assert local["open_ai_api_base"] == "https://local.example/v1"
    assert local["open_ai_api_key"] == "local"
    assert local["model"] == "remote-model"
    assert local["custom_providers"][0]["api_key"] == "local-custom"
    assert "api_key" not in local["custom_providers"][1]
    model_profile.apply(payload, accept_credentials=True)
    assert local["open_ai_api_key"] == "local"
    assert local["custom_providers"][1]["api_key"] == "remote-custom"


def test_transport_requires_https_and_refuses_redirects(monkeypatch):
    import requests

    calls = []

    def get(url, **kwargs):
        calls.append(kwargs)

        class Response:
            status_code = 302

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        return Response()

    monkeypatch.setattr(requests, "get", get)
    assert model_profile.pull("http://example.com", "dummy", True) == "https_required"
    assert model_profile.pull("https://example.com", "dummy", True) == "failed"
    assert len(calls) == 1 and calls[0]["allow_redirects"] is False


def test_export_requires_per_device_grant_and_separate_opt_in(monkeypatch):
    from channel.web.api import assets
    from channel.web.core import _common

    config = {"model_profile_grants": {}}
    monkeypatch.setattr(assets, "_service", lambda: SimpleNamespace(mode=lambda: "hub", settings=lambda: config))
    monkeypatch.setattr(assets, "_sync_device", lambda: {"id": "peer"})
    monkeypatch.setattr(_common, "_is_password_enabled", lambda: True)
    calls = []
    monkeypatch.setattr(model_profile, "snapshot", lambda keys: calls.append(keys) or {})
    env = {"wsgi.url_scheme": "https", "REMOTE_ADDR": "203.0.113.1", "HTTP_AUTHORIZATION": "Bearer dummy"}
    monkeypatch.setattr(assets, "web", SimpleNamespace(ctx=SimpleNamespace(env=env), header=lambda *args: None))
    handler = assets.AssetsModelProfileHandler()
    handler.GET()
    assert not calls
    config["model_profile_grants"]["peer"] = {"models": True, "credentials": True}
    handler.GET()
    env["HTTP_X_COW_MODEL_CREDENTIALS"] = "1"
    handler.GET()
    env["wsgi.url_scheme"] = "http"
    env["HTTP_X_FORWARDED_PROTO"] = "https"
    handler.GET()
    assert calls == [False, True]
