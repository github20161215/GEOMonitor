"""把平台采集配置里的凭据从公开响应中去掉。

公开接口可以告诉前端「是否已配置」，但不能把 api_key、浏览器登录态
（storage_state）以及同类 token/cookie/password 原样返回。
管理端更新时，客户端省略或留空的凭据必须保留库里的原值。
"""

from __future__ import annotations

import re

_CAMEL = re.compile(r"([a-z0-9])([A-Z])")

# 归一化后精确匹配。覆盖 api_key / storage_state 以及同对象里常见的凭据字段。
_EXACT = {
    "api_key",
    "apikey",
    "api_secret",
    "secret",
    "secret_key",
    "password",
    "passwd",
    "passphrase",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "session_token",
    "auth_token",
    "bearer",
    "authorization",
    "storage_state",
    "cookies",
    "cookie",
    "set_cookie",
    "private_key",
    "client_secret",
    "access_key",
    "credentials",
    "credential",
}
_FLAT = {
    "apikey",
    "refreshtoken",
    "accesstoken",
    "idtoken",
    "storagestate",
    "clientsecret",
    "privatekey",
    "setcookie",
}
_API_KEY_NAMES = {"api_key", "apikey"}
_STORAGE_STATE_NAMES = {"storage_state"}


def _norm_key(key: str) -> str:
    s = _CAMEL.sub(r"\1_\2", str(key)).replace("-", "_").lower()
    return s


def is_secret_key(key: str) -> bool:
    k = _norm_key(key)
    if k in _EXACT or k.replace("_", "") in _FLAT:
        return True
    return k.endswith(("_token", "_secret", "_password", "_api_key", "_passwd"))


def _nonempty(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return len(value) > 0
    return bool(value)


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def redact_value(value):
    """递归去掉机密字段，返回新对象，不改入参。"""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if is_secret_key(k):
                continue
            out[k] = redact_value(v)
        return out
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    return value


def _is_api_key_name(key: str) -> bool:
    k = _norm_key(key)
    flat = k.replace("_", "")
    return k in _API_KEY_NAMES or flat in _API_KEY_NAMES or k.endswith("_api_key") or flat.endswith("apikey")


def _is_storage_state_name(key: str) -> bool:
    k = _norm_key(key)
    return k in _STORAGE_STATE_NAMES or k.replace("_", "") == "storagestate"


def _named_secret_present(value, match) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            if match(k) and _nonempty(v):
                return True
            if _named_secret_present(v, match):
                return True
    elif isinstance(value, list):
        return any(_named_secret_present(v, match) for v in value)
    return False


def execution_config_flags(execution_config) -> dict:
    ec = _as_dict(execution_config)
    return {
        "api_key_set": _named_secret_present(ec, _is_api_key_name),
        "storage_state_set": _named_secret_present(ec, _is_storage_state_name),
    }


def orm_row(obj) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


def public_platform_config(obj) -> dict:
    """公开品牌详情里的一条平台配置：保留非机密字段，凭据换成是否已配置。"""
    data = orm_row(obj)
    flags = execution_config_flags(data.get("execution_config"))
    data["execution_config"] = redact_value(_as_dict(data.get("execution_config")))
    data.update(flags)
    return data


def admin_platform_config(obj) -> dict:
    """管理端编辑用：保留真实凭据，并附带与公开接口相同的是否已配置标记。"""
    data = orm_row(obj)
    data.update(execution_config_flags(data.get("execution_config")))
    return data


def _blank(value) -> bool:
    return value is None or value == "" or value == {} or value == []


def _restore_omitted_secrets(old, new):
    """新字典整体替换旧字典时，把客户端没带上的凭据从旧值补回去。"""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return new
    out = {}
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(old.get(k), dict):
            out[k] = _restore_omitted_secrets(old[k], v)
        else:
            out[k] = v
    for k, v in old.items():
        if not is_secret_key(k):
            continue
        if k not in out or _blank(out[k]):
            if not _blank(v):
                out[k] = v
    return out


def merge_execution_config(old, new) -> dict:
    """合并采集配置。空值不覆盖；被整表替换的嵌套对象里省略的凭据仍保留。"""
    merged = dict(_as_dict(old))
    incoming = _restore_omitted_secrets(merged, _as_dict(new))
    for k, v in incoming.items():
        if _blank(v):
            continue
        merged[k] = v
    return merged
