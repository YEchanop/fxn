#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账号与云同步：QQ 邮箱验证码登录 + 按账号同步浏览器数据。

数据文件：
    data/cloud/accounts.json   账号、会话
    data/cloud/sync_<uid>.json 每个账号的同步数据
    data/cloud/config.json     SMTP 发信配置（首次自动生成）
"""
from __future__ import annotations

import io
import json
import os
import re
import base64
import secrets
import smtplib
import socket
import threading
import time
import urllib.parse
import hashlib
from email.mime.text import MIMEText

ROOT = os.path.dirname(os.path.abspath(__file__))
CLOUD_DIR = os.path.join(ROOT, "data", "cloud")

COOKIE = "fx_session"
SESSION_TTL = 30 * 86400
CODE_TTL = 600
CODE_COOLDOWN = 60
CODE_HOURLY = 10
CODE_TRIES = 5
MAX_BODY = 16 * 1024 * 1024
MAX_USER_BYTES = 24 * 1024 * 1024

_lock = threading.RLock()
_codes: dict[str, dict] = {}
_sends: dict[str, list] = {}
_accounts: dict | None = None

QQ_HOSTS = ("qq.com", "foxmail.com", "vip.qq.com")
# 默认唯一管理员账号（可在 data/cloud/config.json 的 admins 中调整）
DEFAULT_ADMINS = ["3362957458@qq.com"]

MENU_CATALOG = [
    {"key": "home", "name": "工具工坊", "path": "index.html", "description": "工具、分类与主页留言"},
    {"key": "music", "name": "音乐播放", "path": "music.html", "description": "音乐播放、搜索与收藏"},
    {"key": "chat", "name": "即时通讯", "path": "chat.html", "description": "好友、群组与聊天会话"},
    {"key": "images", "name": "图床分享", "path": "payment.html", "description": "图片列表、上传与分享"},
    {"key": "share", "name": "公开分享", "path": "share.html /share/<uid>", "description": "访问公开分享及分享留言"},
    {"key": "admin", "name": "管理中心", "path": "admin.html", "description": "权限管理与同步管理入口"},
]
ACTION_CATALOG = [
    {"key": "tool.use", "name": "使用工具", "group": "工具", "description": "使用、复制、下载及使用统计"},
    {"key": "tool.favorite", "name": "收藏工具", "group": "工具", "description": "收藏或取消收藏工具"},
    {"key": "tool.create", "name": "新建工具", "group": "工具", "description": "新建工具及创建副本"},
    {"key": "tool.edit", "name": "编辑工具", "group": "工具", "description": "编辑已有工具内容"},
    {"key": "tool.delete", "name": "删除工具", "group": "工具", "description": "删除已有工具"},
    {"key": "category.create", "name": "新建分类", "group": "分类", "description": "创建工具分类"},
    {"key": "category.delete", "name": "删除分类", "group": "分类", "description": "删除分类并迁移其中工具"},
    {"key": "comment.create", "name": "发布留言", "group": "留言", "description": "在主页或分享页发布留言"},
    {"key": "comment.delete", "name": "删除留言", "group": "留言", "description": "删除工具留言"},
    {"key": "image.upload", "name": "上传图片", "group": "图床", "description": "上传图片到本地图床"},
    {"key": "image.delete", "name": "删除图片", "group": "图床", "description": "删除图床图片"},
    {"key": "music.manage", "name": "管理音乐", "group": "音乐", "description": "管理音乐来源、音乐库和在线音源"},
    {"key": "sync.manage", "name": "同步管理", "group": "同步", "description": "公共链接、关联账号与同步任务"},
    {"key": "permission.manage", "name": "权限管理", "group": "权限", "description": "角色、用户分配及权限规则配置"},
]
MENU_KEYS = {row["key"] for row in MENU_CATALOG}
ACTION_KEYS = {row["key"] for row in ACTION_CATALOG}
VIEWER_ACTIONS = ["tool.use", "tool.favorite", "comment.create", "image.upload", "image.delete"]
EDITOR_ACTIONS = VIEWER_ACTIONS + [
    "tool.create", "tool.edit", "tool.delete", "category.create", "category.delete",
    "comment.delete", "music.manage",
]


# ---------------- 基础读写 ----------------
def _ensure_dir() -> None:
    os.makedirs(CLOUD_DIR, exist_ok=True)


def _read(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _write(path: str, obj) -> None:
    _ensure_dir()
    # 每个线程使用独立临时文件，避免并发写入（如同步任务与调度器）互相覆盖
    tmp = "%s.%s.tmp" % (path, threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _load_config() -> dict:
    _ensure_dir()
    p = os.path.join(CLOUD_DIR, "config.json")
    cfg = _read(p, None)
    if isinstance(cfg, dict):
        return cfg
    cfg = {"smtp": {"user": "", "password": ""}, "public_base": "", "admins": list(DEFAULT_ADMINS)}
    # 首次生成：尝试复用 D:\mo 里已配置的 QQ 邮箱
    mo = _read(os.path.join(r"D:\mo", "data", "config.json"), {})
    smtp = mo.get("smtp") if isinstance(mo, dict) else None
    if isinstance(smtp, dict) and smtp.get("user"):
        cfg["smtp"] = {
            "user": str(smtp.get("user") or "").strip(),
            "password": str(smtp.get("password") or "").strip(),
        }
    _write(p, cfg)
    return cfg


def _accounts_data() -> dict:
    global _accounts
    if _accounts is None:
        p = os.path.join(CLOUD_DIR, "accounts.json")
        data = _read(p, None)
        if not isinstance(data, dict):
            data = {"users": [], "sessions": []}
        data.setdefault("users", [])
        data.setdefault("sessions", [])
        _accounts = data
    return _accounts


def _save_accounts() -> None:
    _write(os.path.join(CLOUD_DIR, "accounts.json"), _accounts_data())


def _purge_sessions() -> None:
    now = time.time()
    st = _accounts_data()
    st["sessions"] = [s for s in st["sessions"] if float(s.get("expires_at") or 0) > now]


# ---------------- 音乐分享 ----------------
MUSIC_SHARE_MAX_BYTES = 2 * 1024 * 1024
MUSIC_SHARE_KEEP = 200
MUSIC_SHARE_ID = re.compile(r"^[a-f0-9]{10}$")


def _music_share_dir() -> str:
    return os.path.join(CLOUD_DIR, "music_shares")


def _share_text(value, limit: int) -> str:
    return str(value or "")[:limit]


def _music_share_item(x) -> dict | None:
    if not isinstance(x, dict):
        return None
    try:
        dur = int(float(x.get("d") or 0))
    except (TypeError, ValueError):
        dur = 0
    bili = x.get("b") if isinstance(x.get("b"), dict) else {}
    bili_kind = str(bili.get("kind") or "")
    if bili_kind not in ("bvid", "aid"):
        bili_kind = ""
    return {
        "n": _share_text(x.get("n"), 200),
        "a": _share_text(x.get("a"), 100),
        "u": _share_text(x.get("u"), 4000),
        "c": _share_text(x.get("c"), 4000),
        "d": max(0, dur),
        "s": _share_text(x.get("s"), 100),
        # 逐首保存音源身份，接收方不能统一套用当前搜索音源
        "k": _share_text(x.get("k"), 20),
        "i": _share_text(x.get("i"), 160),
        "id": _share_text(x.get("id"), 160),
        "b": {"kind": bili_kind, "id": _share_text(bili.get("id"), 40)} if bili_kind and str(bili.get("id") or "").strip() else {},
    }


def _clean_music_share(payload) -> dict:
    if not isinstance(payload, dict) or payload.get("t") not in ("track", "list"):
        raise CloudError("分享内容格式错误")
    name = _share_text(payload.get("n"), 40)
    if payload["t"] == "list":
        raw = payload.get("items")
        if not isinstance(raw, list):
            raise CloudError("分享内容格式错误")
        items = [x for x in (_music_share_item(v) for v in raw) if x]
        if not items:
            raise CloudError("歌单为空，无法分享")
        return {"t": "list", "n": name, "items": items}
    item = _music_share_item(payload)
    if not item or not item["n"]:
        raise CloudError("分享内容格式错误")
    item["t"] = "track"
    return item


def _prune_music_shares(folder: str) -> None:
    try:
        files = [os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".json")]
        if len(files) <= MUSIC_SHARE_KEEP:
            return
        files.sort(key=lambda p: os.path.getmtime(p))
        for path in files[:len(files) - MUSIC_SHARE_KEEP]:
            try:
                os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


def save_music_share(payload) -> dict:
    """保存歌单/歌曲分享，返回短链接 ID；匿名也可使用。"""
    clean = _clean_music_share(payload)
    raw = json.dumps(clean, ensure_ascii=False).encode("utf-8")
    if len(raw) > MUSIC_SHARE_MAX_BYTES:
        raise CloudError("分享内容过大，请减少歌曲数量后重试")
    sid = secrets.token_hex(5)
    folder = _music_share_dir()
    os.makedirs(folder, exist_ok=True)
    _write(os.path.join(folder, sid + ".json"), {"payload": clean, "created_at": time.time()})
    _prune_music_shares(folder)
    count = len(clean.get("items") or []) if clean["t"] == "list" else 1
    return {"ok": True, "id": sid, "count": count}


def get_music_share(sid: str) -> dict | None:
    sid = str(sid or "").strip()
    if not MUSIC_SHARE_ID.match(sid):
        return None
    row = _read(os.path.join(_music_share_dir(), sid + ".json"), None)
    payload = row.get("payload") if isinstance(row, dict) else None
    return payload if isinstance(payload, dict) else None


# ---------------- 账号 ----------------
def _valid_email(email: str) -> bool:
    if not email or "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        return False
    return len(email) <= 120


def _is_qq_mail(email: str) -> bool:
    host = email.rsplit("@", 1)[-1].lower()
    return host in QQ_HOSTS


def _admin_list() -> list:
    cfg = _load_config()
    admins = cfg.get("admins")
    if not isinstance(admins, list) or not admins:
        admins = DEFAULT_ADMINS
    return [str(x or "").strip().lower() for x in admins if str(x or "").strip()]


def _is_admin(email: str) -> bool:
    return str(email or "").strip().lower() in _admin_list()


def _avatar_url(user: dict) -> str:
    """账号头像的公开地址；已转换过的地址直接复用。"""
    av = str(user.get("avatar") or "")
    if not av:
        return ""
    if av.startswith("/api/avatar/"):
        return av
    return "/api/avatar/%s?v=%d" % (user.get("id"), int(user.get("profile_updated_at") or 0))


def _public(user: dict) -> dict:
    return {
        "id": user.get("id"),
        "seq": user.get("seq"),
        "email": user.get("email") or "",
        "name": user.get("name") or (user.get("email") or "").split("@")[0],
        "avatar": _avatar_url(user),
        "created_at": user.get("created_at") or 0,
        "last_login": user.get("last_login") or 0,
        "is_admin": _is_admin(user.get("email")),
    }


# ---------------- 角色与细粒度权限 ----------------
def _default_permissions() -> dict:
    menus = [row["key"] for row in MENU_CATALOG if row["key"] != "admin"]
    return {
        "version": 1,
        "roles": [
            {"id": "admin", "name": "超级管理员", "description": "系统内置，拥有全部菜单和操作权限",
             "builtin": True, "locked": True, "menus": ["*"], "actions": ["*"]},
            {"id": "editor", "name": "内容编辑", "description": "可维护工具、分类、留言和音乐库",
             "builtin": True, "locked": False, "menus": menus, "actions": list(EDITOR_ACTIONS)},
            {"id": "viewer", "name": "普通用户", "description": "默认角色，可使用工具、留言和管理图片",
             "builtin": True, "locked": False, "menus": menus, "actions": list(VIEWER_ACTIONS)},
        ],
        "assignments": {},
        "default_role": "viewer",
        "menu_version": 2,
        "updated_at": 0,
    }


def _permissions_path() -> str:
    return os.path.join(CLOUD_DIR, "permissions.json")


def _migrate_menus(data: dict) -> bool:
    """新增菜单后为内置角色补齐默认权限；只迁移一次，管理员后续调整不会被覆盖。"""
    if int(data.get("menu_version") or 1) >= 2:
        return False
    for role in data.get("roles") or []:
        menus = role.get("menus")
        if not isinstance(menus, list) or role.get("locked"):
            continue
        if role.get("builtin") and "chat" not in menus:
            menus.append("chat")
    data["menu_version"] = 2
    return True


def _permissions_data() -> dict:
    data = _read(_permissions_path(), None)
    if not isinstance(data, dict) or not isinstance(data.get("roles"), list):
        data = _default_permissions()
        with _lock:
            _write(_permissions_path(), data)
    data.setdefault("assignments", {})
    data.setdefault("default_role", "viewer")
    data.setdefault("updated_at", 0)
    if _migrate_menus(data):
        with _lock:
            _write(_permissions_path(), data)
    return data


def load_permissions() -> dict:
    return _permissions_data()


def save_permissions(data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("roles"), list):
        raise CloudError("权限数据格式错误")
    ids = [str(role.get("id") or "") for role in data["roles"] if isinstance(role, dict)]
    if len(ids) != len(data["roles"]) or len(set(ids)) != len(ids) or "admin" not in ids:
        raise CloudError("角色数据无效")
    data["version"] = 1
    data["updated_at"] = time.time()
    with _lock:
        _write(_permissions_path(), data)
    return data


def get_role(role_id: str) -> dict | None:
    rid = str(role_id or "")
    return next((r for r in _permissions_data()["roles"] if str(r.get("id")) == rid), None)


def role_for_user(user: dict) -> dict:
    data = _permissions_data()
    roles = data["roles"]
    if _is_admin((user or {}).get("email")):
        return next(r for r in roles if r.get("id") == "admin")
    uid = str((user or {}).get("id") or "")
    rid = str((data.get("assignments") or {}).get(uid) or data.get("default_role") or "viewer")
    role = next((r for r in roles if str(r.get("id")) == rid), None)
    if role:
        return role
    return next((r for r in roles if r.get("id") == "viewer"), roles[0])


def effective_permissions(user: dict) -> dict:
    role = role_for_user(user)
    return {
        "role": role,
        "menus": list(role.get("menus") or []),
        "actions": list(role.get("actions") or []),
    }


def _account_payload(user: dict) -> dict:
    out = _public(user)
    effective = effective_permissions(user)
    role = effective["role"]
    out.update({
        "role_id": role.get("id"), "role_name": role.get("name"),
        "menus": effective["menus"], "actions": effective["actions"],
    })
    return out


def has_menu(user: dict, menu: str) -> bool:
    if not user:
        return False
    return "*" in effective_permissions(user)["menus"] or str(menu) in effective_permissions(user)["menus"]


def has_action(user: dict, action: str) -> bool:
    if not user:
        return False
    return "*" in effective_permissions(user)["actions"] or str(action) in effective_permissions(user)["actions"]


def require_menu(user: dict, menu: str) -> None:
    if not user:
        raise CloudError("请先登录", 401)
    if not has_menu(user, menu):
        raise CloudError("没有访问该菜单的权限", 403, menu=menu)


def require_action(user: dict, action: str) -> None:
    if not user:
        raise CloudError("请先登录", 401)
    if not has_action(user, action):
        raise CloudError("没有执行此操作的权限", 403, action=action)


def permission_state() -> dict:
    data = _permissions_data()
    users = [_account_payload(u) for u in _accounts_data()["users"]]
    role_counts = {str(r.get("id")): 0 for r in data["roles"]}
    for user in users:
        rid = str(user.get("role_id") or "")
        role_counts[rid] = role_counts.get(rid, 0) + 1
    return {
        "roles": data["roles"],
        "assignments": data.get("assignments") or {},
        "users": users,
        "menu_catalog": MENU_CATALOG,
        "action_catalog": ACTION_CATALOG,
        "default_role": data.get("default_role") or "viewer",
        "role_counts": role_counts,
        "updated_at": data.get("updated_at") or 0,
        "stats": {"roles": len(data["roles"]), "users": len(users), "assignments": len(data.get("assignments") or {})},
    }


def _validate_role_profile(name, description, roles, current_id="") -> tuple[str, str]:
    name = str(name or "").strip()
    description = str(description or "").strip()
    if not name:
        raise CloudError("角色名称不能为空")
    if len(name) > 24:
        raise CloudError("角色名称不能超过 24 个字符")
    if len(description) > 100:
        raise CloudError("角色描述不能超过 100 个字符")
    if any(r.get("id") != current_id and str(r.get("name") or "").strip().lower() == name.lower() for r in roles):
        raise CloudError("角色名称已存在")
    return name, description


def save_role(payload: dict) -> dict:
    with _lock:
        data = _permissions_data()
        roles = data["roles"]
        rid = str(payload.get("id") or "").strip()
        if rid:
            role = next((r for r in roles if r.get("id") == rid), None)
            if not role:
                raise CloudError("角色不存在")
            if role.get("locked") or rid == "admin":
                raise CloudError("超级管理员角色已锁定")
        else:
            role = {"id": "", "builtin": False, "locked": False, "menus": [], "actions": []}
        name, description = _validate_role_profile(payload.get("name"), payload.get("description"), roles, rid)
        role["name"] = name
        role["description"] = description
        if not rid:
            existing = {str(r.get("id")) for r in roles}
            while not role["id"] or role["id"] in existing:
                role["id"] = "r_" + secrets.token_hex(6)
            roles.append(role)
        save_permissions(data)
        return permission_state()


def delete_role(role_id: str) -> dict:
    rid = str(role_id or "")
    with _lock:
        data = _permissions_data()
        role = next((r for r in data["roles"] if r.get("id") == rid), None)
        if not role:
            raise CloudError("角色不存在")
        if role.get("builtin") or role.get("locked") or rid == "admin":
            raise CloudError("系统内置角色不可删除")
        used = sum(1 for uid, assigned in (data.get("assignments") or {}).items() if assigned == rid and _find_id(uid))
        if used:
            raise CloudError("该角色仍分配给 %d 个用户，请先调整用户角色" % used)
        data["roles"] = [r for r in data["roles"] if r.get("id") != rid]
        data.get("assignments", {}).pop(rid, None)
        save_permissions(data)
        return permission_state()


def save_role_rules(role_id: str, menus, actions) -> dict:
    rid = str(role_id or "")
    if not isinstance(menus, list) or not isinstance(actions, list):
        raise CloudError("菜单和操作权限必须是列表")
    if any(not isinstance(x, str) or x not in MENU_KEYS for x in menus):
        raise CloudError("包含目录外的菜单权限")
    if any(not isinstance(x, str) or x not in ACTION_KEYS for x in actions):
        raise CloudError("包含目录外的操作权限")
    with _lock:
        data = _permissions_data()
        role = next((r for r in data["roles"] if r.get("id") == rid), None)
        if not role:
            raise CloudError("角色不存在")
        if role.get("locked") or rid == "admin":
            raise CloudError("超级管理员角色已锁定")
        role["menus"] = list(dict.fromkeys(menus))
        role["actions"] = list(dict.fromkeys(actions))
        save_permissions(data)
        return permission_state()


def assign_role(uid: str, role_id: str) -> dict:
    uid = str(uid or "")
    rid = str(role_id or "")
    with _lock:
        user = _find_id(uid)
        if not user:
            raise CloudError("用户不存在")
        if _is_admin(user.get("email")):
            raise CloudError("超级管理员由系统配置管理，不可重新分配角色")
        data = _permissions_data()
        if rid:
            role = next((r for r in data["roles"] if r.get("id") == rid), None)
            if not role:
                raise CloudError("角色不存在")
            if rid == "admin":
                raise CloudError("超级管理员角色不可分配给普通账号")
            data.setdefault("assignments", {})[uid] = rid
        else:
            data.setdefault("assignments", {}).pop(uid, None)
        save_permissions(data)
        return permission_state()


def delete_account(uid: str, operator: dict | None = None) -> dict:
    """彻底删除账号：账号、会话、角色分配、关联关系、同步数据与图片归属一并清理。"""
    uid = str(uid or "")
    with _lock:
        user = _find_id(uid)
        if not user:
            raise CloudError("用户不存在", 404)
        if _is_admin(user.get("email")):
            raise CloudError("超级管理员账号不可删除", 403)
        if operator and str(operator.get("id")) == uid:
            raise CloudError("不能删除当前登录的账号", 400)
        data = _permissions_data()
        data.setdefault("assignments", {}).pop(uid, None)
        save_permissions(data)

        st = _accounts_data()
        st["users"] = [u for u in st["users"] if str(u.get("id")) != uid]
        st["sessions"] = [s for s in st["sessions"] if str(s.get("user_id")) != uid]
        _save_accounts()

        rel = _relations()
        links = rel.get("links") or {}
        links.pop(uid, None)
        for owner, ids in list(links.items()):
            links[owner] = [mid for mid in ids if str(mid) != uid]
        _save_relations(rel)

        states = _sync_states()
        rows = states.get("states") or {}
        rows.pop(uid, None)
        for owner, items in list(rows.items()):
            if isinstance(items, dict):
                items.pop(uid, None)
        _write(os.path.join(CLOUD_DIR, "sync_state.json"), states)

        try:
            path = _sync_path(uid)
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass

        owners = _image_owners()
        images = owners.get("owners") or {}
        changed = False
        for name, owner in list(images.items()):
            if str(owner) == uid:
                images[name] = ""
                changed = True
        if changed:
            _write(os.path.join(CLOUD_DIR, "images.json"), owners)

        return permission_state()


def _find(email: str) -> dict | None:
    for u in _accounts_data()["users"]:
        if str(u.get("email") or "").lower() == email:
            return u
    return None


def _find_id(uid: str) -> dict | None:
    uid = str(uid or "")
    for u in _accounts_data()["users"]:
        if str(u.get("id") or "") == uid:
            return u
    return None


AVATAR_RE = re.compile(r"^data:image/(png|jpeg|webp|gif);base64,([A-Za-z0-9+/=\r\n]+)$")
AVATAR_MAX = 400 * 1024


def update_profile(uid: str, name=None, avatar=None) -> dict:
    """更新账号用户名 / 头像。用户名与头像对所有访客可见。"""
    user = _find_id(uid)
    if not user:
        raise CloudError("账号不存在")
    if name is not None:
        nm = str(name).strip()
        if not nm:
            raise CloudError("用户名不能为空")
        if len(nm) > 24:
            raise CloudError("用户名不能超过 24 个字符")
        user["name"] = nm
    if avatar is not None:
        av = str(avatar).strip()
        if not av:
            user.pop("avatar", None)
        else:
            if len(av) > AVATAR_MAX:
                raise CloudError("头像图片过大，请重新选择")
            if not AVATAR_RE.match(av):
                raise CloudError("头像格式不支持，请上传 PNG/JPG/WebP 图片")
            user["avatar"] = av
    user["profile_updated_at"] = time.time()
    with _lock:
        _save_accounts()
    return _account_payload(user)


def _new_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        st = _accounts_data()
        st["sessions"].append({
            "token": token,
            "user_id": user_id,
            "created_at": now,
            "expires_at": now + SESSION_TTL,
        })
        _save_accounts()
    return token


def user_by_token(token: str) -> dict | None:
    token = (token or "").strip()
    if not token:
        return None
    now = time.time()
    with _lock:
        st = _accounts_data()
        sess = next((s for s in st["sessions"] if s.get("token") == token), None)
        if not sess or float(sess.get("expires_at") or 0) <= now:
            return None
        user = next((u for u in st["users"] if u.get("id") == sess.get("user_id")), None)
        return _account_payload(user) if user else None


def user_from_handler(h) -> dict | None:
    return user_by_token(_cookie(h, COOKIE))


# ---------------- 邮件 ----------------
def _send_mail(to_addr: str, subject: str, body: str) -> None:
    cfg = _load_config()
    smtp = cfg.get("smtp") or {}
    user = str(smtp.get("user") or "").strip()
    password = str(smtp.get("password") or "").strip()
    if not user or not password:
        raise CloudError("未配置发信邮箱：请在 data/cloud/config.json 填写 smtp.user 与 smtp.password（QQ 邮箱授权码）")
    if not _is_qq_mail(user):
        raise CloudError("发信账号须为 QQ 邮箱")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to_addr
    try:
        with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=20) as s:
            s.login(user, password)
            s.sendmail(user, [to_addr], msg.as_string())
    except smtplib.SMTPAuthenticationError:
        raise CloudError("QQ 邮箱登录失败：请确认 config.json 里填的是 16 位授权码，不是登录密码")
    except (smtplib.SMTPException, OSError) as exc:
        raise CloudError("验证码邮件发送失败：" + str(exc))


class CloudError(Exception):
    """可直接展示给用户的错误，可携带 HTTP 状态和缺失的权限项。"""

    def __init__(self, message, status=400, **details):
        super().__init__(message)
        self.status = status
        self.details = details


def _cloud_error_body(exc: CloudError) -> dict:
    return dict({"ok": False, "message": str(exc)}, **exc.details)


def request_code(email: str) -> dict:
    email = str(email or "").strip().lower()
    if not _valid_email(email):
        raise CloudError("请填写有效邮箱")
    if not _is_qq_mail(email):
        raise CloudError("请使用 QQ 邮箱（@qq.com）接收验证码")

    now = time.time()
    with _lock:
        prev = _codes.get(email)
        if prev and now - float(prev.get("sent_at") or 0) < CODE_COOLDOWN:
            wait = int(CODE_COOLDOWN - (now - float(prev["sent_at"])))
            raise CloudError("请 %d 秒后再发送" % max(wait, 1))
        recent = [t for t in _sends.get(email, []) if now - t < 3600]
        if len(recent) >= CODE_HOURLY:
            raise CloudError("该邮箱验证码发送过于频繁，请稍后再试")
        recent.append(now)
        _sends[email] = recent

    code = "%06d" % secrets.randbelow(1000000)
    # 仅用于本地自动化测试：设置环境变量 FX_ALLOW_DEV_CODE=1 时跳过发信并回显验证码
    dev = os.environ.get("FX_ALLOW_DEV_CODE") == "1"
    if not dev:
        _send_mail(
            email,
            "工具工坊 · 登录验证码",
            "您的登录验证码是 %s，10 分钟内有效。如非本人操作请忽略本邮件。" % code,
        )

    with _lock:
        _codes[email] = {
            "code": code,
            "expires_at": now + CODE_TTL,
            "tries": 0,
            "sent_at": time.time(),
        }
    out = {"ok": True, "ttl": CODE_TTL, "cooldown": CODE_COOLDOWN}
    if dev:
        out["dev_code"] = code
    return out


def login_with_code(email: str, code: str) -> tuple[dict, str, bool]:
    email = str(email or "").strip().lower()
    code = str(code or "").strip()
    if not _valid_email(email):
        raise CloudError("请填写有效邮箱")
    if not code:
        raise CloudError("请填写验证码")
    now = time.time()
    with _lock:
        row = _codes.get(email)
        if not row or float(row.get("expires_at") or 0) <= now:
            _codes.pop(email, None)
            raise CloudError("验证码无效或已过期，请重新发送")
        row["tries"] = int(row.get("tries") or 0) + 1
        if row["tries"] > CODE_TRIES:
            _codes.pop(email, None)
            raise CloudError("验证次数过多，请重新发送验证码")
        if not secrets.compare_digest(str(row.get("code") or ""), code):
            raise CloudError("验证码错误")
        _codes.pop(email, None)

        user = _find(email)
        created = False
        if not user:
            user = {
                "id": secrets.token_hex(6),
                "email": email,
                "name": email.split("@")[0],
                "created_at": now,
            }
            _accounts_data()["users"].append(user)
            created = True
            ensure_seq()
        user["last_login"] = now
        _save_accounts()
        token = _new_session(user["id"])
    return _account_payload(user), token, created


# ---------------- 同步 ----------------
def _sync_path(uid: str) -> str:
    safe = "".join(ch for ch in str(uid) if ch.isalnum()) or "anon"
    return os.path.join(CLOUD_DIR, "sync_%s.json" % safe)


def sync_pull(uid: str) -> dict:
    data = _read(_sync_path(uid), {"items": {}})
    items = data.get("items") if isinstance(data, dict) else {}
    return {"ok": True, "items": items if isinstance(items, dict) else {}, "serverTime": time.time()}


def _sync_list_value(row) -> list | None:
    raw = row.get("v") if isinstance(row, dict) else None
    if raw is None:
        return []
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, list) else None


def _without_fields(row: dict, fields: set) -> dict:
    return {k: v for k, v in row.items() if k not in fields}


def _tool_sync_actions(old: dict, new: dict, removed_categories: set) -> set:
    required = set()
    if new.get("favorite") != old.get("favorite"):
        required.add("tool.favorite")
    if new.get("uses") != old.get("uses") or new.get("visitors") != old.get("visitors"):
        required.add("tool.use")

    old_comments = old.get("comments") if isinstance(old.get("comments"), list) else []
    new_comments = new.get("comments") if isinstance(new.get("comments"), list) else []
    old_comment_map = {str(c.get("id")): c for c in old_comments if isinstance(c, dict) and c.get("id")}
    new_comment_map = {str(c.get("id")): c for c in new_comments if isinstance(c, dict) and c.get("id")}
    if len(old_comment_map) != len(old_comments) or len(new_comment_map) != len(new_comments):
        if old_comments != new_comments:
            required.add("tool.edit")
    else:
        if set(new_comment_map) - set(old_comment_map):
            required.add("comment.create")
        if set(old_comment_map) - set(new_comment_map):
            required.add("comment.delete")
        if any(old_comment_map[cid] != new_comment_map[cid] for cid in set(old_comment_map) & set(new_comment_map)):
            required.add("tool.edit")

    ignored = {"favorite", "uses", "visitors", "comments", "updatedAt", "lastUsedAt", "syncedAt"}
    old_base = _without_fields(old, ignored)
    new_base = _without_fields(new, ignored)
    if (old.get("category") in removed_categories and new.get("category") == "未分类"
            and old.get("category") != new.get("category")):
        old_base.pop("category", None)
        new_base.pop("category", None)
    if old_base != new_base:
        required.add("tool.edit")
    return required


def _changed_categories(items: dict, store: dict) -> set:
    row = items.get("tplStudio.categories.v1")
    if not isinstance(row, dict):
        return set()
    current = store.get("tplStudio.categories.v1")
    try:
        ts = float(row.get("ts") or 0)
        current_ts = float((current or {}).get("ts") or 0)
    except (TypeError, ValueError):
        return set()
    if current_ts > ts:
        return set()
    old = _sync_list_value(current)
    new = _sync_list_value(row)
    if old is None or new is None:
        return set()
    old_names = {str(x or "").strip() for x in old if str(x or "").strip()}
    new_names = {str(x or "").strip() for x in new if str(x or "").strip()}
    return old_names - new_names


def authorize_sync_items(user: dict, items: dict, store: dict) -> None:
    """在整批写入前计算所有受保护数据的差异，任何越权都会阻止整批同步。"""
    if not user:
        raise CloudError("请先登录", 401)
    if user.get("is_admin") or _is_admin(user.get("email")):
        return
    required = set()
    removed_categories = _changed_categories(items, store)
    music_manage_keys = {"tplStudio.music.sources", "tplStudio.music.library", "tplStudio.music.onlineConfig"}
    music_personal_keys = {"tplStudio.music.favorites", "tplStudio.music.favMeta", "tplStudio.music.settings",
                           "tplStudio.music.playlists"}

    for key, row in items.items():
        if (not isinstance(key, str) or not key.startswith("tplStudio.") or len(key) > 200
                or not isinstance(row, dict)):
            continue
        val = row.get("v")
        if val is not None and not isinstance(val, str):
            continue
        current = store.get(key)
        try:
            ts = float(row.get("ts") or 0)
            current_ts = float((current or {}).get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
            current_ts = 0.0
        old_val = current.get("v") if isinstance(current, dict) else None
        if current_ts > ts or old_val == val:
            continue

        if key in music_manage_keys:
            required.add("music.manage")
            continue
        if key in music_personal_keys:
            require_menu(user, "music")
            continue
        if key == "tplStudio.categories.v1":
            old = _sync_list_value(current)
            new = _sync_list_value(row)
            if old is None or new is None:
                raise CloudError("分类同步数据格式错误")
            old_names = {str(x or "").strip() for x in old if str(x or "").strip()}
            new_names = {str(x or "").strip() for x in new if str(x or "").strip()}
            if new_names - old_names:
                required.add("category.create")
            if old_names - new_names:
                required.add("category.delete")
            continue
        if key != "tplStudio.templates.v1":
            continue

        old = _sync_list_value(current)
        new = _sync_list_value(row)
        if old is None or new is None:
            raise CloudError("工具同步数据格式错误")
        if any(not isinstance(t, dict) or not t.get("id") for t in old + new):
            if old != new:
                required.add("tool.edit")
            continue
        old_map = {str(t.get("id")): t for t in old}
        new_map = {str(t.get("id")): t for t in new}
        if set(new_map) - set(old_map):
            required.add("tool.create")
        if set(old_map) - set(new_map):
            required.add("tool.delete")
        for tool_id in set(old_map) & set(new_map):
            required.update(_tool_sync_actions(old_map[tool_id], new_map[tool_id], removed_categories))

    for action in [row["key"] for row in ACTION_CATALOG]:
        if action in required:
            require_action(user, action)


def sync_push(uid: str, items: dict) -> dict:
    if not isinstance(items, dict):
        raise CloudError("同步数据格式错误")
    data = _read(_sync_path(uid), {"items": {}})
    store = data.get("items") if isinstance(data, dict) else {}
    if not isinstance(store, dict):
        store = {}

    authorize_sync_items(_find_id(uid), items, store)
    for key, row in items.items():
        if not isinstance(key, str) or not key.startswith("tplStudio.") or len(key) > 200:
            continue
        if not isinstance(row, dict):
            continue
        val = row.get("v")
        try:
            ts = float(row.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if val is not None and not isinstance(val, str):
            continue
        if isinstance(val, str) and len(val) > 8 * 1024 * 1024:
            raise CloudError("单条数据过大，无法同步")
        cur = store.get(key)
        cur_ts = float(cur.get("ts") or 0) if isinstance(cur, dict) else 0.0
        if cur_ts > ts:
            continue  # 服务端更新，保留服务端
        if val is None:
            store.pop(key, None)
        else:
            store[key] = {"v": val, "ts": ts}

    if len(json.dumps(store, ensure_ascii=False).encode("utf-8")) > MAX_USER_BYTES:
        raise CloudError("同步数据超过 24MB 上限，请清理后再试")

    _write(_sync_path(uid), {"items": store, "updated_at": time.time()})
    return {"ok": True, "items": store, "serverTime": time.time()}


# ---------------- 顺序用户 ID ----------------
def ensure_seq() -> None:
    """为所有用户补齐从 1 开始递增的唯一 seq（按创建时间排序，已有 seq 不变）。"""
    with _lock:
        st = _accounts_data()
        users = st["users"]
        used = {int(u["seq"]) for u in users if str(u.get("seq") or "").isdigit()}
        nxt = 1
        changed = False
        for u in sorted(users, key=lambda x: float(x.get("created_at") or 0)):
            if str(u.get("seq") or "").isdigit():
                continue
            while nxt in used:
                nxt += 1
            u["seq"] = nxt
            used.add(nxt)
            changed = True
        if changed:
            _save_accounts()


# ---------------- 专属权限（按账号独立文件存储，不写入任何全局权限表） ----------------
def _safe_uid(uid: str) -> str:
    return "".join(ch for ch in str(uid) if ch.isalnum()) or "anon"


def _acl_path(uid: str) -> str:
    return os.path.join(CLOUD_DIR, "acl", "%s.json" % _safe_uid(uid))


def get_acl(uid: str) -> dict | None:
    """返回该账号的专属权限配置；没有配置文件返回 None，表示走全局公共规则。"""
    if not uid:
        return None
    data = _read(_acl_path(uid), None)
    return data if isinstance(data, dict) else None


def set_acl(uid: str, public_enabled: bool) -> dict:
    if not uid:
        raise CloudError("缺少账号")
    cfg = get_acl(uid) or {}
    cfg["public_enabled"] = bool(public_enabled)
    cfg["updated_at"] = time.time()
    path = _acl_path(uid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _write(path, cfg)
    return cfg


def get_guest_home(uid: str) -> bool:
    """管理员是否允许未登录访客默认浏览自己（管理员）的主页。"""
    cfg = get_acl(uid) or {}
    return bool(cfg.get("guest_home"))


def set_guest_home(uid: str, enabled: bool) -> dict:
    if not uid:
        raise CloudError("缺少账号")
    cfg = get_acl(uid) or {}
    cfg["guest_home"] = bool(enabled)
    cfg["updated_at"] = time.time()
    path = _acl_path(uid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _write(path, cfg)
    return cfg


def _guest_home_owner():
    admin_email = (_admin_list() or DEFAULT_ADMINS)[0]
    user = _find(admin_email)
    if not user or not get_guest_home(user["id"]):
        return None
    return user


def guest_home_payload() -> dict:
    """游客主页数据：匿名访客和其他登录账号均只读浏览管理员主页。

    只下发首页展示所需的数据（工具与分类），不暴露音乐库、收款账号等其他私有内容。
    """
    user = _guest_home_owner()
    if not user:
        return {"ok": True, "enabled": False}
    items = (_read(_sync_path(user["id"]), {"items": {}}) or {}).get("items") or {}
    out = {}
    for key in ("tplStudio.templates.v1", "tplStudio.categories.v1"):
        row = items.get(key)
        if isinstance(row, dict) and isinstance(row.get("v"), str):
            out[key] = row["v"]
    return {
        "ok": True,
        "enabled": True,
        "owner": {
            "id": user.get("id"),
            "name": user.get("name") or user.get("email"),
            "seq": user.get("seq"),
            "avatar": _public(user).get("avatar") or "",
        },
        "items": out,
    }


def _relations() -> dict:
    return _read(os.path.join(CLOUD_DIR, "relations.json"), {"links": {}})


def _save_relations(data: dict) -> None:
    _write(os.path.join(CLOUD_DIR, "relations.json"), data)


def linked_member_ids(owner_uid: str) -> list:
    links = _relations().get("links") or {}
    ids = links.get(owner_uid) or []
    return [str(x) for x in ids]


def add_member(owner_uid: str, email: str) -> dict:
    """创建（或复用）一个关联账号并建立关联，仅用于演示/测试子账号。"""
    email = str(email or "").strip().lower()
    if not _valid_email(email):
        raise CloudError("请填写有效邮箱")
    with _lock:
        user = _find(email)
        if not user:
            user = {
                "id": secrets.token_hex(6),
                "email": email,
                "name": email.split("@")[0],
                "created_at": time.time(),
            }
            _accounts_data()["users"].append(user)
            _save_accounts()
            ensure_seq()
        rel = _relations()
        links = rel.setdefault("links", {})
        ids = links.setdefault(owner_uid, [])
        if user["id"] not in ids:
            ids.append(user["id"])
            _save_relations(rel)
        return _public(user)


def remove_member(owner_uid: str, member_uid: str) -> None:
    """删除关联账号：解除关联并清除其同步状态；账号本身与顺序 ID 保留不变。"""
    member_uid = str(member_uid or "")
    with _lock:
        rel = _relations()
        links = rel.setdefault("links", {})
        ids = links.get(owner_uid) or []
        if member_uid not in ids:
            raise CloudError("该账号不在关联列表中")
        links[owner_uid] = [x for x in ids if x != member_uid]
        _save_relations(rel)
        data = _sync_states()
        states = data.get("states") or {}
        if owner_uid in states:
            states[owner_uid].pop(member_uid, None)
        _write(os.path.join(CLOUD_DIR, "sync_state.json"), data)


def _sync_states() -> dict:
    return _read(os.path.join(CLOUD_DIR, "sync_state.json"), {"states": {}})


def get_member_state(owner_uid: str, member_uid: str) -> dict:
    states = _sync_states().get("states") or {}
    return (states.get(owner_uid) or {}).get(member_uid) or {}


def set_member_state(owner_uid: str, member_uid: str, row: dict) -> None:
    data = _sync_states()
    states = data.setdefault("states", {})
    states.setdefault(owner_uid, {})[member_uid] = row
    _write(os.path.join(CLOUD_DIR, "sync_state.json"), data)


def members_overview(owner_uid: str) -> list:
    out = []
    for mid in linked_member_ids(owner_uid):
        user = next((u for u in _accounts_data()["users"] if u.get("id") == mid), None)
        if not user:
            continue
        row = _public(user)
        row["sync"] = get_member_state(owner_uid, mid)
        row["synced"] = bool(row["sync"].get("synced"))
        out.append(row)
    out.sort(key=lambda x: int(x.get("seq") or 0))
    return out


def can_access_public(h, owner_uid: str) -> bool:
    """公共访问判断：优先该账号的专属规则，其次保持原有全局公共规则（公开）。"""
    if not owner_uid:
        return True
    acl = get_acl(owner_uid)
    if acl is None:
        return True  # 未配置专属规则的账号完全不受影响
    if acl.get("public_enabled"):
        return True  # 开关开启：维持原有公共访问逻辑
    user = user_from_handler(h) if h is not None else None
    if not user:
        return False
    if user["id"] == owner_uid:
        return True  # 主账号本人始终可见
    if user["id"] not in linked_member_ids(owner_uid):
        return False  # 非关联账号无权限
    return bool(get_member_state(owner_uid, user["id"]).get("synced"))


# ---------------- 图片归属 ----------------
def _image_owners() -> dict:
    return _read(os.path.join(CLOUD_DIR, "images.json"), {"owners": {}})


def set_image_owner(name: str, uid: str) -> None:
    data = _image_owners()
    data.setdefault("owners", {})[os.path.basename(name)] = uid or ""
    _write(os.path.join(CLOUD_DIR, "images.json"), data)


def image_owner(name: str) -> str:
    owners = _image_owners().get("owners") or {}
    return str(owners.get(os.path.basename(name)) or "")


# ---------------- 同步任务（一键全量同步 / 进度 / 哈希校验 / 中断与重试） ----------------
_jobs: dict[str, dict] = {}
# 测试钩子：集合内的关联账号 id 在同步时会被人为置为失败；JOB_DELAY 为每个账号的人为耗时（秒）
FAIL_INJECT: set = set()
JOB_DELAY = 0.0


def items_hash(items: dict) -> str:
    raw = json.dumps(items or {}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _append_log(record: dict) -> None:
    _ensure_dir()
    record = dict(record)
    record.setdefault("ts", time.time())
    with open(os.path.join(CLOUD_DIR, "sync_log.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def recent_logs(limit: int = 10) -> list:
    path = os.path.join(CLOUD_DIR, "sync_log.jsonl")
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [x for x in f.read().splitlines() if x.strip()]
    except OSError:
        return []
    out = []
    for line in lines[-int(limit):]:
        try:
            out.append(json.loads(line))
        except Exception:  # noqa: BLE001
            pass
    return list(reversed(out))


def latest_alert() -> dict:
    data = _read(os.path.join(CLOUD_DIR, "alert.json"), {})
    return data if isinstance(data, dict) else {}


def _save_jobs() -> None:
    _write(os.path.join(CLOUD_DIR, "jobs.json"), {"jobs": list(_jobs.values())})


def _load_jobs() -> None:
    data = _read(os.path.join(CLOUD_DIR, "jobs.json"), {"jobs": []})
    for job in data.get("jobs") or []:
        if isinstance(job, dict) and job.get("id"):
            if job.get("status") == "running":
                job["status"] = "cancelled"  # 进程重启后，运行中的任务视为已中断，可重试
            _jobs[job["id"]] = job


def get_job(job_id: str) -> dict | None:
    if not _jobs:
        _load_jobs()
    return _jobs.get(str(job_id or ""))


def _run_job(job: dict, member_ids: list) -> None:
    owner = job["owner"]
    owner_items = sync_pull(owner)["items"]
    owner_hash = items_hash(owner_items)
    results = job.setdefault("results", {})
    job["status"] = "running"
    started = time.time()
    for mid in member_ids:
        if job.get("cancel"):
            results[mid] = {"ok": False, "error": "已中断", "skipped": True}
            continue
        job["current"] = mid
        row = {"ok": False}
        if JOB_DELAY:
            time.sleep(JOB_DELAY)
        try:
            if mid in FAIL_INJECT:
                raise CloudError("测试注入的同步失败")
            payload = {"items": owner_items, "updated_at": time.time()}
            _write(_sync_path(mid), payload)
            back = sync_pull(mid)["items"]
            row["hash"] = items_hash(back)
            row["hash_ok"] = row["hash"] == owner_hash
            if not row["hash_ok"]:
                raise CloudError("同步后哈希校验不一致")
            row["ok"] = True
            set_member_state(owner, mid, {
                "synced": True, "last_sync": time.time(),
                "hash": row["hash"], "items": len(owner_items),
            })
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)
            row["ok"] = False
            set_member_state(owner, mid, {"synced": False, "last_sync": time.time(), "error": str(exc)})
        results[mid] = row
        job["done"] = len([m for m in member_ids if m in results])
        job["percent"] = round(100.0 * job["done"] / max(1, job["total"]), 1)
        _save_jobs()
    job["current"] = ""
    failed = [m for m in member_ids if not (results.get(m) or {}).get("ok")]
    job["failed"] = failed
    if job.get("cancel"):
        job["status"] = "cancelled"
    else:
        job["status"] = "success" if not failed else ("partial" if len(failed) < job["total"] else "failed")
    job["finished"] = time.time()
    job["owner_hash"] = owner_hash
    _save_jobs()
    log = {
        "kind": job.get("kind") or "manual", "job_id": job["id"], "owner": owner,
        "status": job["status"], "total": job["total"], "done": job["done"],
        "failed": failed, "hash": owner_hash, "duration": round(job["finished"] - started, 3),
    }
    _append_log(log)
    if failed:
        # 失败告警：写入告警文件，同步管理界面展示；同时尝试邮件提醒主账号
        _write(os.path.join(CLOUD_DIR, "alert.json"), {
            "ts": time.time(), "job_id": job["id"],
            "message": "同步失败 %d/%d 个关联账号" % (len(failed), job["total"]),
            "failed": failed,
        })
        try:
            owner_user = next((u for u in _accounts_data()["users"] if u.get("id") == owner), None)
            if owner_user and owner_user.get("email"):
                _send_mail(owner_user["email"], "工具工坊 · 同步失败告警",
                           "任务 %s 有 %d 个关联账号同步失败，请在同步管理页查看明细并重试。" % (job["id"], len(failed)))
        except Exception:  # noqa: BLE001
            pass  # 邮件不可用时仅保留界面与日志告警


def start_sync_job(owner_uid: str, member_ids=None, kind: str = "manual", job_id: str | None = None) -> dict:
    if job_id:
        job = get_job(job_id)
        if not job:
            raise CloudError("同步任务不存在")
        if job.get("status") == "running":
            raise CloudError("任务正在执行中")
        member_ids = list(member_ids or [])
    else:
        member_ids = list(member_ids if member_ids is not None else linked_member_ids(owner_uid))
        job = {
            "id": secrets.token_hex(6), "owner": owner_uid, "kind": kind,
            "results": {}, "started": time.time(),
        }
        _jobs[job["id"]] = job
    job.update({
        "total": len(member_ids), "done": 0, "percent": 0.0,
        "cancel": False, "current": "", "failed": [], "status": "running",
        "kind": kind, "finished": 0,
    })
    for mid in member_ids:
        job["results"].pop(mid, None)
    _save_jobs()
    if not member_ids:
        job["status"] = "success"
        job["finished"] = time.time()
        _save_jobs()
        _append_log({"kind": kind, "job_id": job["id"], "status": "success", "total": 0, "done": 0, "failed": []})
        return job
    th = threading.Thread(target=_run_job, args=(job, member_ids), daemon=True)
    th.start()
    return job


def cancel_sync_job(job_id: str) -> dict:
    job = get_job(job_id)
    if not job:
        raise CloudError("同步任务不存在")
    job["cancel"] = True
    if job.get("status") == "running":
        job["status"] = "cancelling"
    _save_jobs()
    return job


def retry_sync_job(job_id: str) -> dict:
    job = get_job(job_id)
    if not job:
        raise CloudError("同步任务不存在")
    failed = [m for m, r in (job.get("results") or {}).items() if not (r or {}).get("ok")]
    if not failed:
        raise CloudError("没有需要重试的失败账号")
    return start_sync_job(job["owner"], failed, kind="retry", job_id=job["id"])


# ---------------- 自动同步（配置持久化到系统配置库 config.json） ----------------
AUTO_CYCLES = ("minute", "day", "week", "month")


def get_auto_sync() -> dict:
    cfg = _load_config().get("auto_sync")
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled")),
        "cycle": cfg.get("cycle") if cfg.get("cycle") in AUTO_CYCLES else "day",
        "time": str(cfg.get("time") or "03:00"),
        "weekday": int(cfg.get("weekday") or 0),
        "monthday": int(cfg.get("monthday") or 1),
        "last_run": float(cfg.get("last_run") or 0),
    }


def set_auto_sync(payload: dict) -> dict:
    cfg = _load_config()
    cur = get_auto_sync()
    cycle = str(payload.get("cycle") or cur["cycle"])
    if cycle not in AUTO_CYCLES:
        raise CloudError("同步周期不支持")
    hhmm = str(payload.get("time") or cur["time"])
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", hhmm):
        raise CloudError("时间格式应为 HH:MM")
    cur.update({
        "enabled": bool(payload.get("enabled", cur["enabled"])),
        "cycle": cycle, "time": hhmm,
        "weekday": max(0, min(6, int(payload.get("weekday", cur["weekday"]) or 0))),
        "monthday": max(1, min(31, int(payload.get("monthday", cur["monthday"]) or 1))),
    })
    cfg["auto_sync"] = cur
    _write(os.path.join(CLOUD_DIR, "config.json"), cfg)
    return cur


def next_scheduled(cfg: dict, now: float | None = None) -> float:
    """当前周期内应执行的时间点（用于与 last_run 比较，避免重复触发）。"""
    now = time.time() if now is None else float(now)
    lt = time.localtime(now)
    hh, mm = (cfg.get("time") or "03:00").split(":")
    hh, mm = int(hh), int(mm)
    cycle = cfg.get("cycle") or "day"
    if cycle == "minute":
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, 0, 0, 0, -1))
    if cycle == "week":
        day = lt.tm_mday + (int(cfg.get("weekday") or 0) - lt.tm_wday)
        return time.mktime((lt.tm_year, lt.tm_mon, day, hh, mm, 0, 0, 0, -1))
    if cycle == "month":
        return time.mktime((lt.tm_year, lt.tm_mon, int(cfg.get("monthday") or 1), hh, mm, 0, 0, 0, -1))
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))


def scheduler_tick(owner_email: str, now: float | None = None) -> dict | None:
    """到点检查：返回本次触发的任务，未到点或已执行过返回 None。"""
    cfg = get_auto_sync()
    if not cfg["enabled"]:
        return None
    user = _find(owner_email)
    if not user:
        return None
    now = time.time() if now is None else float(now)
    sched = next_scheduled(cfg, now)
    if now < sched or cfg["last_run"] >= sched or now - sched >= 900:
        return None
    cfg["last_run"] = sched
    full = _load_config()
    full["auto_sync"] = cfg
    _write(os.path.join(CLOUD_DIR, "config.json"), full)
    return start_sync_job(user["id"], kind="auto")


def _scheduler_loop(owner_email: str, interval: float = 5.0) -> None:
    while True:
        try:
            scheduler_tick(owner_email)
        except Exception as exc:  # noqa: BLE001
            try:
                _append_log({"kind": "auto", "status": "error", "error": str(exc)})
            except Exception:  # noqa: BLE001
                pass
        time.sleep(interval)


_scheduler_started = False


def start_scheduler() -> None:
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True
    ensure_seq()
    _load_jobs()
    th = threading.Thread(target=_scheduler_loop, args=(DEFAULT_ADMINS[0],), daemon=True)
    th.start()


# ---------------- 分享页数据 ----------------
def share_payload(owner_uid: str) -> dict:
    items = sync_pull(owner_uid)["items"]
    raw = (items.get("tplStudio.templates.v1") or {}).get("v") or "[]"
    try:
        tools = json.loads(raw)
    except Exception:  # noqa: BLE001
        tools = []
    if not isinstance(tools, list):
        tools = []
    user = next((u for u in _accounts_data()["users"] if u.get("id") == owner_uid), None)
    return {"owner": _public(user) if user else {"id": owner_uid}, "tools": tools}


def share_comment(owner_uid: str, tool_id: str, text: str, user: dict | None) -> dict:
    """分享页留言：必须登录账号；写回主账号云端数据，保持与主页留言结构一致。"""
    if not user:
        raise CloudError("请先登录账号再留言")
    text = str(text or "").strip()
    if not text:
        raise CloudError("留言内容不能为空")
    if len(text) > 300:
        raise CloudError("留言不能超过 300 字")
    path = _sync_path(owner_uid)
    data = _read(path, {"items": {}})
    items = data.get("items") or {}
    row = items.get("tplStudio.templates.v1") or {}
    try:
        tools = json.loads(row.get("v") or "[]")
    except Exception:  # noqa: BLE001
        tools = []
    for t in tools:
        if str(t.get("id")) != str(tool_id):
            continue
        if t.get("commentsEnabled") is False:
            raise CloudError("该工具的评论区已关闭")
        comment = {
            "id": secrets.token_hex(6),
            "user": user.get("name") or user.get("email"),
            "avatar": _avatar_url(user),
            "text": text,
            "createdAt": int(time.time() * 1000),
            "seq": user.get("seq"),
            "email": user.get("email"),
            "uid": user.get("id"),
        }
        t.setdefault("comments", []).insert(0, comment)
        t["updatedAt"] = int(time.time() * 1000)
        items["tplStudio.templates.v1"] = {"v": json.dumps(tools, ensure_ascii=False), "ts": time.time()}
        _write(path, {"items": items, "updated_at": time.time()})
        return comment
    raise CloudError("工具不存在")


def delete_guest_home_comment(tool_id: str, comment_id: str, user: dict) -> dict:
    """游客主页留言删除：留言本人或主页所有者可删，其他登录账号无权删除。"""
    owner = _guest_home_owner()
    if not owner:
        raise CloudError("游客主页未开启", 403)
    if not user:
        raise CloudError("请先登录账号", 401)
    path = _sync_path(owner["id"])
    with _lock:
        data = _read(path, {"items": {}})
        items = data.get("items") or {}
        row = items.get("tplStudio.templates.v1") or {}
        try:
            tools = json.loads(row.get("v") or "[]")
        except Exception:  # noqa: BLE001
            tools = []
        for tool in tools:
            if str(tool.get("id")) != str(tool_id):
                continue
            comments = tool.get("comments") or []
            target = next((c for c in comments if str(c.get("id")) == str(comment_id)), None)
            if not target:
                raise CloudError("留言不存在", 404)
            is_author = (target.get("uid") and str(target.get("uid")) == str(user.get("id"))) or (
                target.get("email") and str(target.get("email")).lower() == str(user.get("email") or "").lower())
            if user.get("id") != owner.get("id") and not is_author:
                raise CloudError("只能删除自己的留言", 403)
            tool["comments"] = [c for c in comments if str(c.get("id")) != str(comment_id)]
            items["tplStudio.templates.v1"] = {"v": json.dumps(tools, ensure_ascii=False), "ts": time.time()}
            _write(path, {"items": items, "updated_at": time.time()})
            return target
        raise CloudError("工具不存在", 404)


# ---------------- 网络地址 ----------------
def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:  # noqa: BLE001
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:  # noqa: BLE001
            return "127.0.0.1"


def access_info(h) -> dict:
    port = int(h.server.server_address[1])
    ip = _lan_ip()
    public_base = str(_load_config().get("public_base") or "").strip().rstrip("/")
    return {
        "lan": "http://%s:%d" % (ip, port),
        "public": public_base,
        "port": port,
    }


# ---------------- HTTP 分发 ----------------
def _cookie(h, name: str) -> str:
    raw = h.headers.get("Cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


def _respond(h, obj, status=200, cookie: str | None = None) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Cache-Control", "no-store")
    if cookie:
        h.send_header("Set-Cookie", cookie)
    h.end_headers()
    try:
        h.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        # 客户端主动断开（页面刷新/关闭面板中断请求）属正常情况，不刷错误堆栈
        pass


def _set_cookie(token: str) -> str:
    return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (COOKIE, token, SESSION_TTL)


def _clear_cookie() -> str:
    return "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % COOKIE


def _body(h) -> dict:
    try:
        length = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length > MAX_BODY:
        raise CloudError("请求体过大")
    if not length:
        return {}
    raw = h.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001
        raise CloudError("请求数据格式错误")
    return data if isinstance(data, dict) else {}


def _qr_svg(text: str) -> bytes | None:
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return None
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()


def dispatch(h, method: str) -> bool:
    """返回 True 表示该请求已被云同步模块处理。"""
    parsed = urllib.parse.urlparse(h.path)
    path = parsed.path
    if method == "GET" and path == "/api/qr":
        qs = urllib.parse.parse_qs(parsed.query)
        text = (qs.get("text", [""])[0] or "").strip()
        svg = _qr_svg(text) if text else None
        if not svg:
            _respond(h, {"ok": False, "message": "二维码不可用"}, 404)
            return True
        h.send_response(200)
        h.send_header("Content-Type", "image/svg+xml; charset=utf-8")
        h.send_header("Content-Length", str(len(svg)))
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        h.wfile.write(svg)
        return True

    if method == "GET" and path == "/api/auth/me":
        user = user_from_handler(h)
        _respond(h, {"ok": True, "user": user, "access": access_info(h)})
        return True

    if method == "GET" and path == "/api/sync":
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "未登录"}, 401)
            return True
        data = sync_pull(user["id"])
        data["access"] = access_info(h)
        data["user"] = user
        _respond(h, data)
        return True

    if method == "GET" and path == "/api/admin/permissions":
        user = user_from_handler(h)
        try:
            require_action(user, "permission.manage")
            _respond(h, dict(permission_state(), ok=True))
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
        return True

    if method == "GET" and path == "/api/admin/overview":
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "仅具有同步管理权限的账号可用"}, 403)
            return True
        try:
            require_action(user, "sync.manage")
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
            return True
        acl = get_acl(user["id"])
        _respond(h, {
            "ok": True, "user": user,
            "acl": acl, "public_enabled": bool(acl and acl.get("public_enabled")),
            "guest_home": get_guest_home(user["id"]),
            "share_path": "/share/" + user["id"],
            "members": members_overview(user["id"]),
            "auto_sync": get_auto_sync(),
            "logs": recent_logs(10),
            "alert": latest_alert(),
        })
        return True

    if method == "GET" and path == "/api/admin/sync-job":
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "仅具有同步管理权限的账号可用"}, 403)
            return True
        try:
            require_action(user, "sync.manage")
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
            return True
        qs = urllib.parse.parse_qs(parsed.query)
        job = get_job(qs.get("id", [""])[0])
        if not job or job.get("owner") != user["id"]:
            _respond(h, {"ok": False, "message": "任务不存在"}, 404)
            return True
        out = dict(job)
        out["member_map"] = {m["id"]: {"email": m["email"], "seq": m["seq"]} for m in members_overview(user["id"])}
        _respond(h, {"ok": True, "job": out})
        return True

    if method == "GET" and path.startswith("/api/music/share/"):
        payload = get_music_share(path.rsplit("/", 1)[-1])
        if payload:
            _respond(h, {"ok": True, "payload": payload})
        else:
            _respond(h, {"ok": False, "message": "分享不存在或已过期"}, 404)
        return True

    if method == "GET" and path.startswith("/api/share/"):
        uid = _safe_uid(path[len("/api/share/"):])
        user = user_from_handler(h)
        try:
            if user:
                require_menu(user, "share")
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
            return True
        if not can_access_public(h, uid):
            _respond(h, {"ok": False, "message": "公共链接已关闭，仅已同步的关联账号可查看"}, 403)
            return True
        data = share_payload(uid)
        data["ok"] = True
        data["user"] = user
        _respond(h, data)
        return True

    if method == "GET" and path.startswith("/api/avatar/"):
        uid = _safe_uid(path[len("/api/avatar/"):])
        user = _find_id(uid)
        m = AVATAR_RE.match(str((user or {}).get("avatar") or ""))
        if not user or not m:
            _respond(h, {"ok": False, "message": "没有头像"}, 404)
            return True
        try:
            raw = base64.b64decode(m.group(2))
        except Exception:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "头像数据损坏"}, 404)
            return True
        ctype = {"png": "image/png", "jpeg": "image/jpeg",
                 "webp": "image/webp", "gif": "image/gif"}[m.group(1)]
        h.send_response(200)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(raw)))
        h.send_header("Cache-Control", "public, max-age=300")
        h.end_headers()
        h.wfile.write(raw)
        return True

    if method == "GET" and path == "/api/public/home":
        _respond(h, guest_home_payload())
        return True

    if method != "POST":
        return False

    if path == "/api/auth/code":
        try:
            payload = _body(h)
            _respond(h, dict(request_code(payload.get("email", "")), ok=True))
        except CloudError as exc:
            _respond(h, {"ok": False, "message": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "发送失败：" + str(exc)}, 500)
        return True

    if path == "/api/auth/login":
        try:
            payload = _body(h)
            user, token, created = login_with_code(payload.get("email", ""), payload.get("code", ""))
            _respond(h, {"ok": True, "user": user, "created": created,
                         "access": access_info(h)}, 200, _set_cookie(token))
        except CloudError as exc:
            _respond(h, {"ok": False, "message": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "登录失败：" + str(exc)}, 500)
        return True

    if path == "/api/auth/logout":
        token = _cookie(h, COOKIE)
        if token:
            with _lock:
                st = _accounts_data()
                st["sessions"] = [s for s in st["sessions"] if s.get("token") != token]
                _save_accounts()
        _respond(h, {"ok": True}, 200, _clear_cookie())
        return True

    if path == "/api/account/profile":
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "未登录"}, 401)
            return True
        try:
            payload = _body(h)
            out = update_profile(user["id"], payload.get("name"), payload.get("avatar"))
            _respond(h, {"ok": True, "user": out})
        except CloudError as exc:
            _respond(h, {"ok": False, "message": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "保存失败：" + str(exc)}, 500)
        return True

    if path in ("/api/public/home/comment", "/api/public/home/comment/delete"):
        owner = _guest_home_owner()
        if not owner:
            _respond(h, {"ok": False, "message": "游客主页未开启"}, 403)
            return True
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "请先登录账号再留言"}, 401)
            return True
        try:
            payload = _body(h)
            if path.endswith("/delete"):
                comment = delete_guest_home_comment(payload.get("tool_id"), payload.get("comment_id"), user)
                _respond(h, {"ok": True, "deleted": comment.get("id")})
            else:
                require_action(user, "comment.create")
                comment = share_comment(owner["id"], payload.get("tool_id"), payload.get("text"), user)
                _respond(h, {"ok": True, "comment": comment})
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "留言操作失败：" + str(exc)}, 500)
        return True

    if path.startswith("/api/share/") and path.endswith("/comment"):
        uid = _safe_uid(path[len("/api/share/"):-len("/comment")].strip("/"))
        if not can_access_public(h, uid):
            _respond(h, {"ok": False, "message": "公共链接已关闭，仅已同步的关联账号可查看"}, 403)
            return True
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "请先登录账号再留言"}, 401)
            return True
        try:
            require_menu(user, "share")
            require_action(user, "comment.create")
            payload = _body(h)
            comment = share_comment(uid, payload.get("tool_id"), payload.get("text"), user)
            _respond(h, {"ok": True, "comment": comment})
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "留言失败：" + str(exc)}, 500)
        return True

    if path.startswith("/api/admin/permissions"):
        user = user_from_handler(h)
        try:
            require_action(user, "permission.manage")
            payload = _body(h)
            if path == "/api/admin/permissions/role":
                state = save_role(payload)
            elif path == "/api/admin/permissions/role-delete":
                state = delete_role(payload.get("id"))
            elif path == "/api/admin/permissions/role-rules":
                state = save_role_rules(payload.get("id"), payload.get("menus"), payload.get("actions"))
            elif path == "/api/admin/permissions/assign":
                state = assign_role(payload.get("uid"), payload.get("role_id"))
            elif path == "/api/admin/permissions/user-delete":
                state = delete_account(payload.get("uid"), user)
            else:
                _respond(h, {"ok": False, "message": "not found"}, 404)
                return True
            _respond(h, dict(state, ok=True))
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "权限保存失败：" + str(exc)}, 500)
        return True

    if path.startswith("/api/admin/"):
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "仅具有同步管理权限的账号可用"}, 403)
            return True
        try:
            require_action(user, "sync.manage")
            payload = _body(h)
            if path == "/api/admin/acl":
                cfg = set_acl(user["id"], bool(payload.get("public")))
                _respond(h, {"ok": True, "acl": cfg})
            elif path == "/api/admin/members":
                member = add_member(user["id"], payload.get("email", ""))
                _respond(h, {"ok": True, "member": member, "members": members_overview(user["id"])})
            elif path == "/api/admin/member-remove":
                remove_member(user["id"], payload.get("uid", ""))
                _respond(h, {"ok": True, "members": members_overview(user["id"])})
            elif path == "/api/admin/guest-home":
                cfg = set_guest_home(user["id"], bool(payload.get("enabled")))
                _respond(h, {"ok": True, "guest_home": bool(cfg.get("guest_home"))})
            elif path == "/api/admin/sync-all":
                _respond(h, {"ok": True, "job": start_sync_job(user["id"], kind="manual")})
            elif path == "/api/admin/sync-cancel":
                _respond(h, {"ok": True, "job": cancel_sync_job(str(payload.get("id") or ""))})
            elif path == "/api/admin/sync-retry":
                _respond(h, {"ok": True, "job": retry_sync_job(str(payload.get("id") or ""))})
            elif path == "/api/admin/auto-sync":
                _respond(h, {"ok": True, "auto_sync": set_auto_sync(payload)})
            else:
                _respond(h, {"ok": False, "message": "not found"}, 404)
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "操作失败：" + str(exc)}, 500)
        return True

    if path == "/api/music/share":
        try:
            _respond(h, save_music_share(_body(h)))
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
        return True

    if path == "/api/sync":
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "未登录"}, 401)
            return True
        try:
            payload = _body(h)
            _respond(h, sync_push(user["id"], payload.get("items") or {}))
        except CloudError as exc:
            _respond(h, _cloud_error_body(exc), exc.status)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "同步失败：" + str(exc)}, 500)
        return True

    return False
