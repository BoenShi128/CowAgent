"""Opt-in model snapshots over paired device sync, outside asset history."""

import json
import math
import os
from urllib.parse import urlsplit

PATH = "/api/assets/model-profile"
PROTOCOL = 2
MAX_BYTES = 512 * 1024
TEXT_FIELDS = (
    "model", "bot_type", "open_ai_api_type", "reasoning_effort",
    "voice_to_text", "voice_to_text_model", "text_to_voice",
    "text_to_voice_model", "tts_voice_id", "embedding_provider", "embedding_model",
)
BOOL_FIELDS = ("use_linkai", "enable_thinking", "always_reply_voice", "voice_reply_voice")
CAPABILITY_FIELDS = {"always_reply_voice", "voice_reply_voice", "embedding_dimensions"}
CUSTOM_FIELDS = ("id", "name", "api_base", "model")
ROUTING_FIELDS = (
    ("tools", "tool", "vision", ("provider", "model")),
    ("skills", "skill", "image-generation", ("provider", "model")),
    ("tools", "tool", "web_search", ("strategy", "provider", "disabled_providers")),
)


def https_endpoint(value):
    try:
        url = urlsplit(value)
        return bool(url.scheme == "https" and url.hostname and not (
            url.username or url.password or url.query or url.fragment
        ))
    except (TypeError, ValueError):
        return False


def _providers():
    from channel.web.core.providers import PROVIDER_MODELS

    extra_bases = {"minimax": "minimax_api_base", "linkai": "linkai_api_base"}
    return {
        provider: (meta["api_key_field"], meta["api_base_key"] or extra_bases.get(provider),
                   meta["api_base_default"])
        for provider, meta in PROVIDER_MODELS.items() if meta.get("api_key_field")
    }


def _text(value):
    return isinstance(value, str) and len(value) <= 8192


def _models(raw):
    out = {k: raw[k] for k in TEXT_FIELDS if _text(raw.get(k))}
    out.update({k: raw[k] for k in BOOL_FIELDS if type(raw.get(k)) is bool})
    temp = raw.get("temperature")
    if type(temp) in (float, int) and 0 <= temp <= 2 and math.isfinite(temp):
        out["temperature"] = temp
    dimensions = raw.get("embedding_dimensions")
    if type(dimensions) is int and dimensions >= 0:
        out["embedding_dimensions"] = dimensions
    efforts = raw.get("reasoning_effort_by_model")
    if isinstance(efforts, dict):
        out["reasoning_effort_by_model"] = {k: v for k, v in efforts.items() if _text(k) and _text(v)}
    fallback = raw.get("chat_fallback")
    if isinstance(fallback, dict) and isinstance(fallback.get("chain"), list):
        out["chat_fallback"] = {
            "enabled": fallback.get("enabled") is True,
            "chain": [
                {"provider": row["provider"], "model": row["model"]}
                for row in fallback["chain"] if isinstance(row, dict)
                and _text(row.get("provider")) and _text(row.get("model"))
            ],
        }
    for _, base, _ in _providers().values():
        if base and (raw.get(base) == "" or https_endpoint(raw.get(base))):
            out[base] = raw[base]
    custom = raw.get("custom_providers")
    if isinstance(custom, list):
        out["custom_providers"] = [
            {k: row[k] for k in CUSTOM_FIELDS if _text(row.get(k))}
            for row in custom if isinstance(row, dict) and _text(row.get("id"))
            and row["id"] and https_endpoint(row.get("api_base"))
        ]
    return out


def _dict(value):
    return value if isinstance(value, dict) else {}


def _routing(raw):
    """Copy model selections without exporting arbitrary tool or skill settings."""
    out = {}
    for namespace, legacy, name, fields in ROUTING_FIELDS:
        previous = _dict(_dict(raw.get(legacy)).get(name))
        current = _dict(_dict(raw.get(namespace)).get(name))
        node = {**previous, **current}
        selection = {key: node[key] for key in fields if _text(node.get(key))}
        if "disabled_providers" in fields and isinstance(node.get("disabled_providers"), list):
            selection["disabled_providers"] = [p for p in node["disabled_providers"] if _text(p)]
        if selection:
            out.setdefault(namespace, {})[name] = selection
    return out


def _replace_routing(config, routing):
    """Replace only managed leaves, including removing legacy copies."""
    for namespace, legacy, name, fields in ROUTING_FIELDS:
        for bucket_name in (legacy, namespace):
            bucket = _dict(config.get(bucket_name))
            node = _dict(bucket.get(name))
            next_node = {key: value for key, value in node.items() if key not in fields}
            if bucket_name == namespace:
                next_node.update(routing.get(namespace, {}).get(name, {}))
            if next_node == node:
                continue
            next_bucket = dict(bucket)
            if next_node:
                next_bucket[name] = next_node
            else:
                next_bucket.pop(name, None)
            if next_bucket:
                config[bucket_name] = next_bucket
            else:
                config.pop(bucket_name, None)


def _secrets(saved, models, effective=None):
    from config import CONFIG_TO_ENV

    effective = saved if effective is None else effective
    keys = {}
    for provider, (key, base, default) in _providers().items():
        endpoint = (effective.get(base) or os.environ.get(CONFIG_TO_ENV.get(base, "")) or default) if base else default
        advertised = (models.get(base) or default) if base else default
        if endpoint == advertised and https_endpoint(endpoint) and _text(saved.get(key)) and saved[key]:
            keys[provider] = {"endpoint": endpoint, "key": saved[key]}
    custom = {p["id"]: p["api_base"] for p in models.get("custom_providers", [])}
    for row in saved.get("custom_providers") or []:
        if not isinstance(row, dict) or not _text(row.get("id")):
            continue
        endpoint = custom.get(row["id"])
        if endpoint == row.get("api_base") and https_endpoint(endpoint) and _text(row.get("api_key")) and row["api_key"]:
            keys["custom:" + row["id"]] = {"endpoint": endpoint, "key": row["api_key"]}
    return keys


def snapshot(include_credentials):
    from channel.web.api.config import _settings_save_lock
    from channel.web.core._common import _read_config_file_for_write
    from config import conf
    from models import model_catalog

    with _settings_save_lock:
        saved = _read_config_file_for_write()
        live = conf()
        models = _models(live)
        keys = _secrets(saved, models, live) if include_credentials else {}
        return {
            "version": 1, "models": models, "keys": keys, "credentials_shared": include_credentials,
            "routing": _routing(live),
            "catalog": model_catalog.get_catalog_map(), "hidden": model_catalog.get_hidden_map(),
        }


def _matching_key(keys, provider, endpoint):
    item = keys.get(provider)
    if isinstance(item, dict) and item.get("endpoint") == endpoint and _text(item.get("key")) and item["key"]:
        return item["key"]
    return ""


def _config_fields():
    fields = set(TEXT_FIELDS + BOOL_FIELDS + (
        "temperature", "reasoning_effort_by_model", "chat_fallback", "custom_providers", "embedding_dimensions",
    ))
    for key, base, _ in _providers().values():
        fields.add(key)
        if base:
            fields.add(base)
    return fields


def apply(payload):
    """Replace the managed profile, including keys and models removed on the hub."""
    if (not isinstance(payload, dict) or payload.get("version") != 1
            or payload.get("credentials_shared") is not True
            or ("routing" in payload and not isinstance(payload["routing"], dict))
            or any(not isinstance(payload.get(key), dict) for key in ("models", "keys", "catalog", "hidden"))):
        raise ValueError("Unsupported model profile")
    updates = _models(payload["models"])
    keys = payload["keys"]
    for provider, (field, base, default) in _providers().items():
        endpoint = (updates.get(base) or default) if base else default
        key = _matching_key(keys, provider, endpoint)
        if key and https_endpoint(endpoint):
            updates[field] = key
    for row in updates.get("custom_providers", []):
        key = _matching_key(keys, "custom:" + row["id"], row["api_base"])
        if key:
            row["api_key"] = key
    routing = _routing(payload["routing"]) if "routing" in payload else None
    _replace(updates, payload["catalog"], payload["hidden"], routing)


def clear():
    """Remove model settings and provider keys, leaving unrelated configuration intact."""
    _replace({}, {}, {}, {})


def _replace(updates, catalog, hidden, routing):
    from channel.web.api.config import _settings_save_lock
    from channel.web.api.models import ModelsHandler
    from channel.web.core._common import _read_config_file_for_write, _write_config_file_for_write
    from config import (
        CONFIG_TO_ENV, available_setting, conf, get_data_root,
        sync_image_generation_custom_provider_env, sync_image_generation_selection_env,
    )
    from models import model_catalog

    fields = _config_fields()
    if routing is None:
        # Older hubs don't advertise these settings. Preserve the local choices.
        fields -= CAPABILITY_FIELDS
        updates = {key: value for key, value in updates.items() if key in fields}
    with _settings_save_lock:
        live = conf()
        saved = _read_config_file_for_write()
        replacement = {k: v for k, v in saved.items() if k not in fields}
        replacement.update(updates)
        if routing is not None:
            _replace_routing(replacement, routing)
        if replacement != saved:
            _write_config_file_for_write(os.path.join(get_data_root(), "config.json"), replacement)
        effective = {k: available_setting[k] for k in fields if k in available_setting}
        effective.update(updates)
        changed = effective != {k: live[k] for k in fields if k in live}
        for field in fields:
            env_key = CONFIG_TO_ENV.get(field, field.upper())
            value = effective.get(field)
            if field in CONFIG_TO_ENV and value:
                os.environ[env_key] = str(value)
            else:
                os.environ.pop(env_key, None)
            if field not in effective:
                live.pop(field, None)
        live.update(effective)
        if routing is not None:
            _replace_routing(live, routing)
            sync_image_generation_selection_env(live)
        else:
            sync_image_generation_custom_provider_env(live, overwrite=True)
        if changed:
            ModelsHandler._reset_bridge()
        previous_catalog = model_catalog.get_catalog_map()
        previous_hidden = model_catalog.get_hidden_map()
        for provider in catalog.keys() | hidden.keys() | previous_catalog.keys() | previous_hidden.keys():
            entries, removals = catalog.get(provider, []), hidden.get(provider, [])
            if _text(provider) and isinstance(entries, list) and isinstance(removals, list):
                if entries != previous_catalog.get(provider, []) or removals != previous_hidden.get(provider, []):
                    model_catalog.save_catalog(provider, entries, removals)


def exchange(url, token, *, action="", request_id=""):
    """Use the paired HTTPS endpoint without redirects or unbounded bodies."""
    import requests

    if not https_endpoint(url) or not token:
        return "https_required", None
    method = "POST" if action else "GET"
    kwargs = ({"json": {"action": action, "request_id": request_id}} if action
              else {"params": {"request_id": request_id}})
    try:
        with requests.request(method, url.rstrip("/") + PATH, headers={
            "Authorization": "Bearer " + token,
        }, allow_redirects=False, stream=True, timeout=10, **kwargs) as response:
            if response.status_code not in (200, 403):
                return "failed", None
            chunks = bytearray()
            for chunk in response.iter_content(16384):
                chunks.extend(chunk)
                if len(chunks) > MAX_BYTES:
                    return "failed", None
        body = json.loads(chunks)
        if not isinstance(body, dict) or body.get("protocol") != PROTOCOL:
            return "failed", None
        if body.get("request_id", "") != request_id:
            return "failed", None
        return body.get("state", "failed"), body.get("profile")
    except (requests.RequestException, OSError, ValueError, TypeError):
        return "failed", None
