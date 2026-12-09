"""Emby / TMDB 集成凭据的解析与脱敏展示。

仿照 self_share_settings.py 的 override 模式：Web 写入的值存 TaskStore
runtime_state（重启保留），优先于 .env 环境配置。客户端实例（EmbyClient /
TmdbApiResolver）在保存时热更新属性，无需重启即生效；未配置时 source 为
unset。

敏感值永不以明文返回给前端，只有 masked 形态；来源标识帮助用户判断当前
生效的是 Web 写入值还是环境配置。
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Any, Mapping
from urllib.parse import urlsplit


_FIELDS = {
    "emby": ("base_url", "api_key"),
    "tmdb": ("api_key", "bearer_token"),
    "ai": ("enabled", "base_url", "model", "api_key"),
}


def _state_key(group: str, field: str) -> str:
    prefix = "openai" if group == "ai" else group
    return f"{prefix}_{field}_override"


def _mask_secret(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}****{value[-4:]}"


@dataclass(frozen=True)
class EmbyCredentials:
    base_url: str
    api_key: str
    source: str

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def masked_payload(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url or "",
            "api_key": _mask_secret(self.api_key),
            "source": self.source,
            "configured": self.configured,
        }


@dataclass(frozen=True)
class TmdbCredentials:
    api_key: str
    bearer_token: str
    source: str

    @property
    def configured(self) -> bool:
        return bool(self.api_key or self.bearer_token)

    def masked_payload(self) -> dict[str, Any]:
        return {
            "api_key": _mask_secret(self.api_key),
            "bearer_token": _mask_secret(self.bearer_token),
            "source": self.source,
            "configured": self.configured,
        }


def _web_overrides(store: Any, group: str) -> dict[str, str]:
    if store is None:
        return {}
    fields = _FIELDS[group]
    keys = tuple(_state_key(group, field) for field in fields)
    reader = getattr(store, "integration_overrides", None)
    if callable(reader):
        values = reader(keys)
        if isinstance(values, Mapping):
            return {field: str(values[key]) for field, key in zip(fields, keys) if key in values}
        return {}
    # Backwards-compatible path for small test stores and the HDHive-only store.
    values = {}
    for field, key in zip(fields, keys):
        getter = getattr(store, f"get_{key}", None)
        if callable(getter):
            value = getter()
            if value is not None:
                values[field] = "1" if field == "enabled" and value else "0" if field == "enabled" else str(value)
    return values


def resolve_emby_credentials(store: Any, client: Any) -> EmbyCredentials:
    """当前生效的 Emby 凭据：Web override 优先，否则读客户端实例（来自 .env）。"""
    overrides = _web_overrides(store, "emby")
    base_url = overrides.get("base_url") or str(getattr(client, "base_url", "") or "")
    api_key = overrides.get("api_key") or str(getattr(client, "api_key", "") or "")
    if overrides:
        source = "web"
    elif bool(base_url and api_key):
        source = "env"
    else:
        source = "unset"
    return EmbyCredentials(base_url, api_key, source)


def resolve_tmdb_credentials(store: Any, resolver: Any) -> TmdbCredentials:
    """当前生效的 TMDB 凭据：Web override 优先，否则读 resolver 实例（来自 .env）。

    resolver 可能是 TmdbApiResolver（有 api_key/bearer_token）或纯网页回退
    解析器（无 key 属性）——后者视为未配置。
    """
    overrides = _web_overrides(store, "tmdb")
    api_key = overrides.get("api_key") or str(getattr(resolver, "api_key", "") or "")
    bearer = overrides.get("bearer_token") or str(getattr(resolver, "bearer_token", "") or "")
    if overrides:
        source = "web"
    elif bool(api_key or bearer):
        source = "env"
    else:
        source = "unset"
    return TmdbCredentials(api_key, bearer, source)


@dataclass(frozen=True)
class AiCredentials:
    enabled: bool
    base_url: str
    model: str
    api_key: str
    source: str

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.api_key and self.base_url)

    def masked_payload(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "base_url": self.base_url or "",
            "model": self.model or "",
            "api_key": _mask_secret(self.api_key),
            "source": self.source,
            "configured": self.configured,
        }


def resolve_ai_credentials(store: Any, classifier: Any) -> AiCredentials:
    """当前生效的 AI 凭据：Web override 优先，否则读 classifier 实例（.env）。

    classifier 可能缺失（旧流程未接线）——此时仅反映 Web override。
    """
    overrides = _web_overrides(store, "ai")
    enabled_override = overrides.get("enabled")
    base_url = overrides.get("base_url") or str(getattr(classifier, "base_url", "") or "")
    model = overrides.get("model") or str(getattr(classifier, "model", "") or "")
    api_key = overrides.get("api_key") or str(getattr(classifier, "api_key", "") or "")
    if overrides or enabled_override is not None:
        source = "web"
    elif bool(api_key):
        source = "env"
    else:
        source = "unset"
    if enabled_override is not None:
        enabled = enabled_override.strip().lower() in {"1", "true", "yes"}
    else:
        enabled = bool(getattr(classifier, "enabled_flag", getattr(classifier, "enabled", False)))
    return AiCredentials(enabled, base_url, model, api_key, source)


_RESOLVERS = {"emby": resolve_emby_credentials, "tmdb": resolve_tmdb_credentials, "ai": resolve_ai_credentials}


def _validated_changes(group: str, values: dict[str, Any], clear: bool) -> dict[str, str | None]:
    fields = _FIELDS[group]
    if clear:
        return {_state_key(group, field): None for field in fields}
    changes: dict[str, str | None] = {}
    for field in fields:
        raw = values.get(field)
        if field == "enabled" and field in values:
            if not isinstance(raw, bool):
                raise ValueError("无效的启用状态")
            value = "1" if raw else "0"
        else:
            if raw is None or raw == "":
                continue
            if not isinstance(raw, str):
                raise ValueError("设置值必须是文本")
            value = raw.strip()
            if not value:
                continue
            if any(ord(char) < 32 or ord(char) == 127 for char in value):
                raise ValueError("设置值含有控制字符")
            if len(value) > 2048:
                raise ValueError("设置值过长")
            if field == "api_key" and len(value) < 8:
                raise ValueError("API Key 长度不足（至少 8 位）")
            if field == "base_url":
                value = value.rstrip("/")
                url = urlsplit(value)
                if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.query or url.fragment:
                    raise ValueError("地址必须是有效的 http:// 或 https:// 服务地址")
                _ = url.port
        changes[_state_key(group, field)] = value
    if not changes:
        raise ValueError("请至少提供一项设置")
    return changes


class IntegrationCredentials:
    """Apply persisted overrides to the client objects shared by Web and workers."""

    def __init__(self, store: Any, emby: Any, tmdb: Any, ai: Any):
        self.store = store
        self.clients = {"emby": emby, "tmdb": tmdb, "ai": ai}
        self.defaults = {group: _RESOLVERS[group](None, client) for group, client in self.clients.items()}
        self._emby_user_id = getattr(emby, "user_id", "")
        self._lock = RLock()
        self._current = {}
        for group in self.clients:
            self._refresh(group)

    def _refresh(self, group: str) -> None:
        resolved = _RESOLVERS[group](self.store, self.defaults[group])
        client = self.clients[group]
        if client is not None:
            attributes = {}
            for field in _FIELDS[group]:
                name = "enabled_flag" if field == "enabled" else field
                value = getattr(resolved, field)
                if getattr(client, name, False if field == "enabled" else "") != value:
                    attributes[name] = value
            if attributes and group == "emby" and hasattr(client, "_library_entries_cache"):
                attributes.update(user_id=self._emby_user_id, _library_entries_cache=None, _library_roots=None)
            for name, value in attributes.items():
                setattr(client, name, value)
        self._current[group] = resolved

    def current(self, group: str) -> Any:
        with self._lock:
            return self._current[group]

    def payload(self, group: str) -> dict[str, Any]:
        return self.current(group).masked_payload()

    def update(self, group: str, values: dict[str, Any], *, clear: bool = False) -> dict[str, Any]:
        changes = _validated_changes(group, values, clear)
        with self._lock:
            writer = getattr(self.store, "update_integration_overrides", None)
            if not callable(writer):
                raise ValueError("当前存储不支持凭据覆盖")
            writer(changes)
            self._refresh(group)
            return self._current[group].masked_payload()
