# -*- coding: utf-8 -*-
"""即时通讯模块：好友关系、群组、一对一与群聊消息。

数据全部落在 data/cloud/im/ 下，与账号体系（cloud.py）共用登录态：
- social.json  好友关系、好友申请、群组、已读与未读、最近会话摘要、好友分组
- msgs/<conv>.json  单个会话的消息列表（按 seq 递增）

只允许登录用户访问；服务端始终以会话中的真实用户身份判定读写权限，
不信任前端传入的发送者或成员身份。
"""
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.parse

import cloud

_lock = threading.RLock()

MAX_MESSAGE_LEN = 2000
MAX_MESSAGES_PER_CONV = 800
MAX_GROUP_MEMBERS = 200
MAX_GROUP_NAME = 24
MAX_REMARK = 24
MAX_FRIEND_GROUP = 12
MAX_GROUP_DESC = 900
MAX_GROUP_NOTICE = 600
MAX_GROUP_FILE = 20 * 1024 * 1024
MAX_CHAT_FILE = 20 * 1024 * 1024
MAX_VOICE_SECONDS = 120
MAX_GROUP_FILES = 200
MAX_FOLDERS = 60
MAX_FOLDER_NAME = 30
MAX_GROUP_DOCS = 200
MAX_DOC_NAME = 40
MAX_DOC_CONTENT = 200000
GROUP_STORAGE_QUOTA = 10 * 1024 * 1024 * 1024  # 群文件容量上限 10GB
MAX_ASSIGNMENTS = 100
MAX_ESSENCE = 200
MAX_GROUP_TAGS = 5
CONV_RE = re.compile(r"^(d|g)_[A-Za-z0-9_]{2,80}$")
DEFAULT_FRIEND_GROUP = "我的好友"
GROUP_DEFAULTS = {
    "description": "", "announcement": "",
    "noticePinned": False,       # 置顶公告
    "announcementImage": "",     # 公告配图（群文件 id）
    "category": "",              # 群分类
    "tags": [],                  # 群标签（最多 5 个）
    "joinMode": "open",          # open=允许任何人，verify=需要身份验证，closed=不允许任何人
    "verifyMode": "message",     # message=需要发送验证消息，answerAuth=回答问题并由管理员审核，answer=需要正确回答问题
    "autoApprove": False,        # 加群自动审批
    "searchMode": "all",         # all=群号及关键词，code=仅群号，private=私密
    "invitePerm": True,          # 允许群成员邀请好友加群
    "inviteReview": "under100",  # none=无需审核直接进群，admin=需要管理员审核，under100=成员数100人内无需审核
    "robotInvite": True,         # 允许群成员邀请机器人加群
    "robotReview": "none",       # none=无需审核直接进群，admin=需要管理员审核
    "muteAll": False,            # 全员禁言
    "rateLimit": 0,              # 发言限频（秒），0 表示不限制
    "joinRequests": [],          # 待审批的入群申请
    "essence": [],               # 群精华（消息快照）
    "assignments": [],           # 群作业
    "files": [],                 # 群文件 / 群相册元数据
    "folders": [],               # 群文件夹名称
    "albums": [],                # 群相册名称
    "docs": [],                  # 群在线文档
    "reports": [],               # 举报记录
    "lastSend": {},              # uid -> 最近发言时间（限频用）
}


# ---------------- 存储 ----------------
def _im_dir() -> str:
    path = os.path.join(cloud.CLOUD_DIR, "im")
    os.makedirs(path, exist_ok=True)
    return path


def _msgs_dir() -> str:
    path = os.path.join(_im_dir(), "msgs")
    os.makedirs(path, exist_ok=True)
    return path


def _state_path() -> str:
    return os.path.join(_im_dir(), "social.json")


def _empty_state() -> dict:
    return {
        "friendships": {},   # uid -> {fid: {since, remark, group}}
        "requests": [],      # [{id, from, to, message, status, created_at, handled_at}]
        "groups": [],        # [{id, name, owner, members:[uid], code, created_at, updated_at}]
        "reads": {},         # uid -> {conv: seq}
        "unread": {},        # uid -> {conv: count}
        "friendGroups": {},  # uid -> [分组名]
        "convs": {},         # conv -> {seq, text, from, at}
        "groupPrefs": {},    # uid -> {gid: {nickname, remark, pinned, muted, cleared}}
        "deleted": {},       # uid -> {conv: [仅当前账号隐藏的消息 seq]}
    }


def _state() -> dict:
    data = cloud._read(_state_path(), None)
    if not isinstance(data, dict):
        data = _empty_state()
    for key, default in _empty_state().items():
        data.setdefault(key, default)
    return data


def _save_state(data: dict) -> None:
    cloud._write(_state_path(), data)


def _conv_path(conv: str) -> str:
    return os.path.join(_msgs_dir(), conv + ".json")


def _conv_messages(conv: str) -> dict:
    data = cloud._read(_conv_path(conv), None)
    if not isinstance(data, dict):
        data = {"seq": 0, "messages": []}
    data.setdefault("seq", 0)
    data.setdefault("messages", [])
    if not isinstance(data["messages"], list):
        data["messages"] = []
    return data


def _save_conv(conv: str, data: dict) -> None:
    cloud._write(_conv_path(conv), data)


# ---------------- 用户 ----------------
def _user_card(uid: str) -> dict:
    user = cloud._find_id(uid)
    if not user:
        return {"id": uid, "name": "已注销用户", "email": "", "avatar": ""}
    card = cloud._public(user)
    return {"id": card["id"], "name": card["name"], "email": card["email"], "avatar": card["avatar"]}


def _pending_between(data: dict, a: str, b: str) -> dict | None:
    for req in data["requests"]:
        if req.get("status") != "pending":
            continue
        if {req.get("from"), req.get("to")} == {a, b}:
            return req
    return None


def _relation(data: dict, uid: str, other: str) -> str:
    if (data["friendships"].get(uid) or {}).get(other):
        return "friend"
    req = _pending_between(data, uid, other)
    if req:
        return "pending_out" if req.get("from") == uid else "pending_in"
    return "none"


def _direct_conv(a: str, b: str) -> str:
    pair = sorted([str(a), str(b)])
    return "d_" + pair[0] + "__" + pair[1]


def _parse_direct(conv: str) -> tuple[str, str] | None:
    if not conv.startswith("d_"):
        return None
    parts = conv[2:].split("__")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts[0], parts[1]


def _find_group(data: dict, gid: str) -> dict | None:
    return next((g for g in data["groups"] if g.get("id") == gid), None)


def _group_of_conv(data: dict, conv: str) -> dict | None:
    if not conv.startswith("g_"):
        return None
    gid = conv[2:]
    group = _find_group(data, gid)
    return group if group else None


def _conv_members(data: dict, conv: str) -> list:
    direct = _parse_direct(conv)
    if direct:
        return [direct[0], direct[1]]
    group = _group_of_conv(data, conv)
    return list(group.get("members") or []) if group else []


def _can_access(data: dict, uid: str, conv: str) -> bool:
    direct = _parse_direct(conv)
    if direct:
        if uid not in direct:
            return False
        other = direct[0] if direct[1] == uid else direct[1]
        return bool((data["friendships"].get(uid) or {}).get(other))
    group = _group_of_conv(data, conv)
    return bool(group and uid in (group.get("members") or []))


def _friend_groups(data: dict, uid: str) -> list:
    groups = data["friendGroups"].get(uid)
    if not isinstance(groups, list) or not groups:
        groups = [DEFAULT_FRIEND_GROUP]
        data["friendGroups"][uid] = groups
    return groups


def _normalize_group(group: dict) -> dict:
    for key, default in GROUP_DEFAULTS.items():
        if key not in group or not isinstance(group.get(key), type(default)):
            group[key] = list(default) if isinstance(default, list) else dict(default) if isinstance(default, dict) else default
    return group


def _group_prefs(data: dict, uid: str, gid: str) -> dict:
    prefs = data["groupPrefs"].setdefault(uid, {}).setdefault(gid, {})
    prefs.setdefault("nickname", "")
    prefs.setdefault("remark", "")
    prefs.setdefault("pinned", False)
    prefs.setdefault("muted", False)
    prefs.setdefault("cleared", 0)
    return prefs


# ---------------- 对外数据 ----------------
def _friend_payload(data: dict, uid: str, fid: str) -> dict:
    card = _user_card(fid)
    link = (data["friendships"].get(uid) or {}).get(fid) or {}
    conv = _direct_conv(uid, fid)
    last = data["convs"].get(conv) or {}
    return {
        "id": fid,
        "name": card["name"],
        "email": card["email"],
        "avatar": card["avatar"],
        "remark": link.get("remark") or "",
        "group": link.get("group") or DEFAULT_FRIEND_GROUP,
        "since": link.get("since") or 0,
        "conv": conv,
        "last": last.get("text") or "",
        "lastAt": last.get("at") or 0,
        "unread": int((data["unread"].get(uid) or {}).get(conv) or 0),
    }


def _group_payload(data: dict, uid: str, group: dict) -> dict:
    _normalize_group(group)
    conv = "g_" + group["id"]
    last = data["convs"].get(conv) or {}
    members = list(group.get("members") or [])
    prefs = _group_prefs(data, uid, group["id"])
    cleared = int(prefs.get("cleared") or 0)
    member_cards = []
    for member_id in members[:100]:
        card = _user_card(member_id)
        card["nickname"] = _group_prefs(data, member_id, group["id"]).get("nickname") or ""
        member_cards.append(card)
    owner = _user_card(group.get("owner") or "")
    pending = group.get("joinRequests") or []
    return {
        "id": group["id"],
        "name": group.get("name") or "未命名群聊",
        "owner": group.get("owner") or "",
        "ownerName": owner.get("name") or "",
        "isOwner": group.get("owner") == uid,
        "memberCount": len(members),
        "members": member_cards,
        "code": group.get("code") or "",
        "conv": conv,
        "last": (last.get("text") or "") if int(last.get("seq") or 0) > cleared else "",
        "lastAt": (last.get("at") or 0) if int(last.get("seq") or 0) > cleared else 0,
        "unread": int((data["unread"].get(uid) or {}).get(conv) or 0),
        "description": group.get("description") or "",
        "announcement": group.get("announcement") or "",
        "noticePinned": bool(group.get("noticePinned")),
        "announcementImage": group.get("announcementImage") or "",
        "category": group.get("category") or "",
        "tags": [str(t) for t in (group.get("tags") or [])[:MAX_GROUP_TAGS]],
        "joinMode": group.get("joinMode") or "open",
        "verifyMode": group.get("verifyMode") or "message",
        "autoApprove": bool(group.get("autoApprove")),
        "searchMode": group.get("searchMode") or "all",
        "invitePerm": bool(group.get("invitePerm")),
        "inviteReview": group.get("inviteReview") or "under100",
        "robotInvite": bool(group.get("robotInvite")),
        "robotReview": group.get("robotReview") or "none",
        "muteAll": bool(group.get("muteAll")),
        "rateLimit": int(group.get("rateLimit") or 0),
        "nickname": prefs.get("nickname") or "",
        "remark": prefs.get("remark") or "",
        "pinned": bool(prefs.get("pinned")),
        "muted": bool(prefs.get("muted")),
        "cleared": cleared,
        "fileCount": len(group.get("files") or []),
        "assignmentCount": len(group.get("assignments") or []),
        "essenceCount": len(group.get("essence") or []),
        "joinRequestCount": len(pending) if group.get("owner") == uid else 0,
    }


def _request_payload(data: dict, req: dict) -> dict:
    out = dict(req)
    out["fromUser"] = _user_card(req.get("from") or "")
    out["toUser"] = _user_card(req.get("to") or "")
    return out


def bootstrap(uid: str) -> dict:
    with _lock:
        data = _state()
        friends_map = data["friendships"].get(uid) or {}
        friends = [_friend_payload(data, uid, fid) for fid in friends_map]
        friends = [f for f in friends if cloud._find_id(f["id"])]
        groups = [_group_payload(data, uid, g) for g in data["groups"] if uid in (g.get("members") or [])]
        incoming = [_request_payload(data, r) for r in data["requests"]
                    if r.get("to") == uid and r.get("status") == "pending"]
        outgoing = [_request_payload(data, r) for r in data["requests"]
                    if r.get("from") == uid and r.get("status") == "pending"]
        direct = [f for f in friends]
        direct.sort(key=lambda x: (x["lastAt"] or x["since"] or 0), reverse=True)
        groups.sort(key=lambda x: (1 if x.get("pinned") else 0, x["lastAt"] or 0), reverse=True)
        unread_total = sum(int(f.get("unread") or 0) for f in friends) + sum(int(g.get("unread") or 0) for g in groups)
        return {
            "ok": True,
            "user": _user_card(uid),
            "friends": friends,
            "friendGroups": _friend_groups(data, uid),
            "groups": groups,
            "requestsIn": incoming,
            "requestsOut": outgoing,
            "conversations": {"direct": direct, "group": groups},
            "unreadTotal": unread_total,
            "serverTime": time.time(),
        }


def list_messages(uid: str, conv: str, after: int = 0) -> dict:
    conv = str(conv or "").strip()
    if not CONV_RE.match(conv):
        raise cloud.CloudError("会话不存在")
    with _lock:
        data = _state()
        if not _can_access(data, uid, conv):
            raise cloud.CloudError("无权访问该会话", 403)
        store = _conv_messages(conv)
        group = _group_of_conv(data, conv)
        cleared = 0
        if group:
            prefs = _group_prefs(data, uid, group["id"])
            cleared = int(prefs.get("cleared") or 0)
        floor = max(int(after or 0), cleared)
        deleted = set((data["deleted"].get(uid) or {}).get(conv) or [])
        messages = [m for m in store["messages"]
                    if int(m.get("seq") or 0) > floor and int(m.get("seq") or 0) not in deleted]
        data["reads"].setdefault(uid, {})[conv] = int(store.get("seq") or 0)
        data["unread"].setdefault(uid, {})[conv] = 0
        _save_state(data)
        meta = {}
        direct = _parse_direct(conv)
        if direct:
            other = direct[0] if direct[1] == uid else direct[1]
            meta = {"type": "direct", "target": _user_card(other)}
        elif group:
            prefs = _group_prefs(data, uid, group["id"])
            meta = {"type": "group", "target": {
                "id": group["id"], "name": group.get("name") or "",
                "remark": prefs.get("remark") or "",
                "memberCount": len(group.get("members") or []),
                "muteAll": bool(group.get("muteAll")),
                "isOwner": group.get("owner") == uid,
                "announcement": group.get("announcement") or "",
            }}
        return {"ok": True, "conv": conv, "messages": messages,
                "seq": int(store.get("seq") or 0), "cleared": cleared, "meta": meta}


def send_message(uid: str, conv: str, text: str, kind: str = "text",
                 file_id: str = "", duration: float = 0, quote_seq: int = 0) -> dict:
    conv = str(conv or "").strip()
    text = str(text or "").strip()
    kind = str(kind or "text").strip() or "text"
    if not CONV_RE.match(conv):
        raise cloud.CloudError("会话不存在")
    if kind not in ("text", "image", "voice"):
        raise cloud.CloudError("消息类型不支持")
    if kind == "text":
        if not text:
            raise cloud.CloudError("消息不能为空")
        if len(text) > MAX_MESSAGE_LEN:
            raise cloud.CloudError("消息不能超过 %d 个字符" % MAX_MESSAGE_LEN)
    else:
        text = ""
    with _lock:
        data = _state()
        if not _can_access(data, uid, conv):
            raise cloud.CloudError("无权在该会话发送消息", 403)
        group = _group_of_conv(data, conv)
        now = time.time()
        if group:
            _normalize_group(group)
            is_owner = group.get("owner") == uid
            if group.get("muteAll") and not is_owner:
                raise cloud.CloudError("群主已开启全员禁言，暂时无法发言", 403)
            limit = int(group.get("rateLimit") or 0)
            if limit and not is_owner:
                last_at = float((group.get("lastSend") or {}).get(uid) or 0)
                wait = int(limit - (now - last_at))
                if wait > 0:
                    raise cloud.CloudError("发言过于频繁，请 %d 秒后再试" % wait, 429)
            group.setdefault("lastSend", {})[uid] = now
        message = {"seq": 0, "conv": conv, "from": uid, "text": text, "kind": kind, "at": now}
        store = _conv_messages(conv)
        quote_seq = int(quote_seq or 0)
        if quote_seq:
            quoted = next((m for m in store["messages"] if int(m.get("seq") or 0) == quote_seq), None)
            if not quoted or quoted.get("recalled") or quoted.get("kind") == "recall":
                raise cloud.CloudError("引用的消息不存在或已撤回", 404)
            quoted_kind = quoted.get("kind") or "text"
            quoted_text = quoted.get("text") or ("[图片]" if quoted_kind == "image" else "[语音]")
            message["quote"] = {"seq": quote_seq, "from": quoted.get("from") or "",
                                "fromName": quoted.get("nick") or _user_card(quoted.get("from") or "").get("name") or "成员",
                                "kind": quoted_kind, "text": str(quoted_text)[:160]}
        if kind != "text":
            upload = _uploads().get(str(file_id or "").strip())
            if not upload or upload.get("conv") != conv:
                raise cloud.CloudError("附件不存在或已过期", 404)
            message["file"] = {"id": upload["id"], "name": upload.get("name") or "",
                               "size": int(upload.get("size") or 0), "ext": upload.get("ext") or ""}
            if kind == "voice":
                message["duration"] = max(1, min(MAX_VOICE_SECONDS, int(float(duration or 0))) or 1)
        seq = int(store.get("seq") or 0) + 1
        message["seq"] = seq
        if group:
            message["nick"] = _group_prefs(data, uid, group["id"]).get("nickname") or ""
        store["seq"] = seq
        store["messages"].append(message)
        if len(store["messages"]) > MAX_MESSAGES_PER_CONV:
            store["messages"] = store["messages"][-MAX_MESSAGES_PER_CONV:]
        _save_conv(conv, store)
        preview = text[:120] if kind == "text" else ("[图片]" if kind == "image" else "[语音]")
        data["convs"][conv] = {"seq": seq, "text": preview, "from": uid, "at": message["at"]}
        for member in _conv_members(data, conv):
            if member == uid:
                continue
            bucket = data["unread"].setdefault(member, {})
            bucket[conv] = int(bucket.get(conv) or 0) + 1
        _save_state(data)
        return {"ok": True, "message": message, "seq": seq}


def recall_message(uid: str, conv: str, seq: int) -> dict:
    """撤回消息：本人 2 分钟内可撤回，群主可撤回本群消息。"""
    conv = str(conv or "").strip()
    seq = int(seq or 0)
    if not CONV_RE.match(conv) or seq <= 0:
        raise cloud.CloudError("消息不存在")
    with _lock:
        data = _state()
        if not _can_access(data, uid, conv):
            raise cloud.CloudError("无权操作该会话", 403)
        store = _conv_messages(conv)
        target = next((m for m in store["messages"]
                       if int(m.get("seq") or 0) == seq and m.get("kind") != "recall"), None)
        if not target:
            raise cloud.CloudError("消息不存在或已被清理", 404)
        if target.get("recalled"):
            raise cloud.CloudError("该消息已撤回")
        group = _group_of_conv(data, conv)
        is_owner = bool(group and group.get("owner") == uid)
        if target.get("from") != uid and not is_owner:
            raise cloud.CloudError("只能撤回自己发送的消息", 403)
        now = time.time()
        if target.get("from") == uid and now - float(target.get("at") or 0) > 120:
            raise cloud.CloudError("超过 2 分钟的消息不能撤回")
        target["recalled"] = True
        target["recalledAt"] = now
        target["recalledBy"] = uid
        new_seq = int(store.get("seq") or 0) + 1
        event = {"seq": new_seq, "conv": conv, "from": uid, "kind": "recall",
                 "target": seq, "text": "", "at": now}
        store["seq"] = new_seq
        store["messages"].append(event)
        if len(store["messages"]) > MAX_MESSAGES_PER_CONV:
            store["messages"] = store["messages"][-MAX_MESSAGES_PER_CONV:]
        _save_conv(conv, store)
        data["convs"][conv] = {"seq": new_seq, "text": "[撤回一条消息]", "from": uid, "at": now}
        _save_state(data)
        return {"ok": True, "message": target, "event": event, "seq": new_seq}


def delete_messages(uid: str, conv: str, seqs: list) -> dict:
    """删除当前账号的消息视图，不影响会话中的其他成员。"""
    conv = str(conv or "").strip()
    if not CONV_RE.match(conv):
        raise cloud.CloudError("会话不存在")
    if not isinstance(seqs, list) or not seqs or len(seqs) > 100:
        raise cloud.CloudError("请选择要删除的消息")
    wanted = set()
    for value in seqs:
        try:
            seq = int(value)
        except (TypeError, ValueError):
            continue
        if seq > 0:
            wanted.add(seq)
    if not wanted:
        raise cloud.CloudError("请选择要删除的消息")
    with _lock:
        data = _state()
        if not _can_access(data, uid, conv):
            raise cloud.CloudError("无权操作该会话", 403)
        store = _conv_messages(conv)
        existing = {int(m.get("seq") or 0) for m in store["messages"]}
        bucket = data["deleted"].setdefault(uid, {}).setdefault(conv, [])
        merged = sorted(set(int(x) for x in bucket) | (wanted & existing))
        data["deleted"][uid][conv] = merged[-500:]
        _save_state(data)
        return {"ok": True, "deleted": sorted(wanted & existing)}


def forward_messages(uid: str, conv: str, seqs: list, targets: list) -> dict:
    """把一条或多条消息转发到当前账号可访问的好友或群聊会话。"""
    conv = str(conv or "").strip()
    if not CONV_RE.match(conv):
        raise cloud.CloudError("会话不存在")
    if not isinstance(seqs, list) or not seqs or len(seqs) > 30:
        raise cloud.CloudError("一次最多转发 30 条消息")
    if not isinstance(targets, list) or not targets or len(targets) > 10:
        raise cloud.CloudError("请选择 1 至 10 个转发目标")
    targets = list(dict.fromkeys(str(item or "").strip() for item in targets))
    wanted = []
    for value in seqs:
        try:
            seq = int(value)
        except (TypeError, ValueError):
            continue
        if seq > 0 and seq not in wanted:
            wanted.append(seq)
    if not wanted:
        raise cloud.CloudError("请选择要转发的消息")
    with _lock:
        data = _state()
        if not _can_access(data, uid, conv):
            raise cloud.CloudError("无权访问原会话", 403)
        for target in targets:
            if not CONV_RE.match(target) or not _can_access(data, uid, target):
                raise cloud.CloudError("转发目标不存在或无权访问", 403)
        source = _conv_messages(conv)
        messages = [m for m in source["messages"] if int(m.get("seq") or 0) in wanted]
        messages.sort(key=lambda m: int(m.get("seq") or 0))
        if len(messages) != len(wanted):
            raise cloud.CloudError("部分消息不存在或已被清理", 404)
        if any(m.get("recalled") or m.get("kind") == "recall" for m in messages):
            raise cloud.CloudError("已撤回的消息不能转发")
        results = []
        for target in targets:
            count = 0
            for message in messages:
                kind = message.get("kind") or "text"
                file_id = ""
                if kind in ("image", "voice"):
                    original_id = (message.get("file") or {}).get("id") or ""
                    original = _uploads().get(original_id)
                    if not original:
                        raise cloud.CloudError("附件不存在或已被清理", 404)
                    uploads = _uploads()
                    file_id = "c_" + secrets.token_hex(6)
                    clone = dict(original)
                    clone.update({"id": file_id, "conv": target, "uploader": uid, "at": time.time()})
                    uploads[file_id] = clone
                    _save_uploads(uploads)
                sent = send_message(uid, target, message.get("text") or "", kind,
                                    file_id, message.get("duration") or 0)
                if sent.get("ok"):
                    count += 1
            results.append({"conv": target, "count": count})
        return {"ok": True, "results": results, "count": sum(item["count"] for item in results)}


def search_users(uid: str, keyword: str) -> list:
    keyword = str(keyword or "").strip().lower()
    if not keyword:
        raise cloud.CloudError("请输入要搜索的昵称或邮箱")
    with _lock:
        data = _state()
        out = []
        for user in cloud._accounts_data()["users"]:
            if user.get("id") == uid:
                continue
            name = str(user.get("name") or "").lower()
            email = str(user.get("email") or "").lower()
            if keyword not in name and keyword not in email:
                continue
            card = _user_card(user["id"])
            card["relation"] = _relation(data, uid, user["id"])
            out.append(card)
            if len(out) >= 20:
                break
        return out


def user_profile(uid: str, target: str) -> dict:
    """查看用户名片：返回公开资料及当前账号与该用户的关系，供头像点击后的加好友面板使用。"""
    target = str(target or "").strip()
    if not target:
        raise cloud.CloudError("请选择用户")
    card = _user_card(target)
    with _lock:
        data = _state()
        if target == uid:
            card["relation"] = "self"
            card["mutualGroups"] = 0
            return card
        card["relation"] = _relation(data, uid, target)
        mine = {g.get("id") for g in data["groups"] if uid in (g.get("members") or [])}
        card["mutualGroups"] = len([
            g for g in data["groups"]
            if target in (g.get("members") or []) and g.get("id") in mine
        ])
        if card["relation"] == "friend":
            entry = (data["friendships"].get(uid) or {}).get(target) or {}
            card["remark"] = entry.get("remark") or ""
            card["friendGroup"] = entry.get("group") or DEFAULT_FRIEND_GROUP
        return card


def recommend_users(uid: str) -> list:
    with _lock:
        data = _state()
        out = []
        for user in cloud._accounts_data()["users"]:
            if user.get("id") == uid:
                continue
            if _relation(data, uid, user["id"]) != "none":
                continue
            card = _user_card(user["id"])
            card["relation"] = "none"
            out.append(card)
        out.sort(key=lambda x: x.get("name") or "")
        return out[:8]


def search_groups(uid: str, keyword: str) -> list:
    keyword = str(keyword or "").strip().lower()
    if not keyword:
        raise cloud.CloudError("请输入群名称或群号")
    with _lock:
        data = _state()
        out = []
        for group in data["groups"]:
            _normalize_group(group)
            code = str(group.get("code") or "").lower()
            name = str(group.get("name") or "").lower()
            if group.get("searchMode") == "private":
                continue
            if group.get("searchMode") == "code":
                if keyword != code:
                    continue
            elif keyword not in name and keyword not in code:
                continue
            out.append({
                "id": group["id"], "name": group.get("name") or "",
                "memberCount": len(group.get("members") or []),
                "joined": uid in (group.get("members") or []),
                "joinMode": group.get("joinMode") or "open",
                "autoApprove": bool(group.get("autoApprove")),
            })
            if len(out) >= 20:
                break
        return out


def group_preview(code: str) -> dict:
    code = str(code or "").strip().upper()
    if not code:
        raise cloud.CloudError("缺少群号")
    with _lock:
        data = _state()
        group = next((g for g in data["groups"] if str(g.get("code") or "").upper() == code), None)
        if not group:
            raise cloud.CloudError("群聊不存在或群号已失效", 404)
        owner = _user_card(group.get("owner") or "")
        return {"ok": True, "id": group["id"], "name": group.get("name") or "",
                "code": group.get("code") or "", "memberCount": len(group.get("members") or []),
                "ownerName": owner.get("name") or ""}


# ---------------- 好友 ----------------
def request_friend(uid: str, target: str, message: str = "") -> dict:
    target = str(target or "").strip()
    message = str(message or "").strip()[:100]
    if not target or target == uid:
        raise cloud.CloudError("请选择要添加的用户")
    if not cloud._find_id(target):
        raise cloud.CloudError("该用户不存在", 404)
    with _lock:
        data = _state()
        if (data["friendships"].get(uid) or {}).get(target):
            raise cloud.CloudError("你们已经是好友了")
        req = _pending_between(data, uid, target)
        if req:
            if req.get("from") == uid:
                raise cloud.CloudError("已发送过好友申请，请等待对方通过")
            raise cloud.CloudError("对方已向你发送好友申请，请到“新的朋友”中处理")
        now = time.time()
        req = {"id": "fr_" + secrets.token_hex(5), "from": uid, "to": target,
               "message": message, "status": "pending", "created_at": now, "handled_at": 0}
        data["requests"].append(req)
        _save_state(data)
        return {"ok": True, "request": _request_payload(data, req)}


def respond_friend(uid: str, request_id: str, accept: bool) -> dict:
    request_id = str(request_id or "").strip()
    with _lock:
        data = _state()
        req = next((r for r in data["requests"] if r.get("id") == request_id), None)
        if not req or req.get("to") != uid:
            raise cloud.CloudError("好友申请不存在", 404)
        if req.get("status") != "pending":
            raise cloud.CloudError("该申请已处理")
        req["status"] = "accepted" if accept else "rejected"
        req["handled_at"] = time.time()
        if accept:
            now = time.time()
            a, b = req["from"], req["to"]
            data["friendships"].setdefault(a, {})[b] = {"since": now, "remark": "", "group": DEFAULT_FRIEND_GROUP}
            data["friendships"].setdefault(b, {})[a] = {"since": now, "remark": "", "group": DEFAULT_FRIEND_GROUP}
            _friend_groups(data, a)
            _friend_groups(data, b)
            for other in (a, b):
                bucket = data["friendGroups"].get(other)
                if DEFAULT_FRIEND_GROUP not in bucket:
                    bucket.append(DEFAULT_FRIEND_GROUP)
        _save_state(data)
        return {"ok": True, "request": _request_payload(data, req)}


def update_friend(uid: str, fid: str, remark: str = "", group: str = "") -> dict:
    fid = str(fid or "").strip()
    with _lock:
        data = _state()
        link = (data["friendships"].get(uid) or {}).get(fid)
        if not link:
            raise cloud.CloudError("该用户不是你的好友", 404)
        if remark is not None:
            remark = str(remark or "").strip()
            if len(remark) > MAX_REMARK:
                raise cloud.CloudError("备注不能超过 %d 个字符" % MAX_REMARK)
            link["remark"] = remark
        if group is not None:
            group = str(group or "").strip() or DEFAULT_FRIEND_GROUP
            if len(group) > MAX_FRIEND_GROUP:
                raise cloud.CloudError("分组名不能超过 %d 个字符" % MAX_FRIEND_GROUP)
            groups = _friend_groups(data, uid)
            if group not in groups:
                groups.append(group)
            link["group"] = group
        _save_state(data)
        return {"ok": True, "friend": _friend_payload(data, uid, fid)}


def remove_friend(uid: str, fid: str) -> dict:
    fid = str(fid or "").strip()
    with _lock:
        data = _state()
        if not (data["friendships"].get(uid) or {}).get(fid):
            raise cloud.CloudError("该用户不是你的好友", 404)
        (data["friendships"].get(uid) or {}).pop(fid, None)
        (data["friendships"].get(fid) or {}).pop(uid, None)
        _save_state(data)
        return {"ok": True}


def manage_friend_group(uid: str, op: str, name: str, new_name: str = "") -> dict:
    name = str(name or "").strip()
    op = str(op or "").strip()
    with _lock:
        data = _state()
        groups = _friend_groups(data, uid)
        if op == "create":
            if not name:
                raise cloud.CloudError("请输入分组名称")
            if len(name) > MAX_FRIEND_GROUP:
                raise cloud.CloudError("分组名不能超过 %d 个字符" % MAX_FRIEND_GROUP)
            if name not in groups:
                groups.append(name)
        elif op == "rename":
            new_name = str(new_name or "").strip()
            if name not in groups:
                raise cloud.CloudError("分组不存在", 404)
            if name == DEFAULT_FRIEND_GROUP:
                raise cloud.CloudError("默认分组不能重命名")
            if not new_name or len(new_name) > MAX_FRIEND_GROUP:
                raise cloud.CloudError("请输入有效的分组名称")
            if new_name in groups:
                raise cloud.CloudError("分组名称已存在")
            groups[groups.index(name)] = new_name
            for link in (data["friendships"].get(uid) or {}).values():
                if (link.get("group") or DEFAULT_FRIEND_GROUP) == name:
                    link["group"] = new_name
        elif op == "delete":
            if name not in groups:
                raise cloud.CloudError("分组不存在", 404)
            if name == DEFAULT_FRIEND_GROUP:
                raise cloud.CloudError("默认分组不能删除")
            groups.remove(name)
            for link in (data["friendships"].get(uid) or {}).values():
                if (link.get("group") or DEFAULT_FRIEND_GROUP) == name:
                    link["group"] = DEFAULT_FRIEND_GROUP
        else:
            raise cloud.CloudError("不支持的分组操作")
        _save_state(data)
        return {"ok": True, "friendGroups": groups}


# ---------------- 群组 ----------------
def _new_group_code(data: dict) -> str:
    for _ in range(20):
        code = secrets.token_hex(4).upper()
        if not any(str(g.get("code") or "").upper() == code for g in data["groups"]):
            return code
    raise cloud.CloudError("群号生成失败，请重试")


def create_group(uid: str, name: str, member_ids: list) -> dict:
    name = str(name or "").strip()
    if not name:
        raise cloud.CloudError("请输入群聊名称")
    if len(name) > MAX_GROUP_NAME:
        raise cloud.CloudError("群名称不能超过 %d 个字符" % MAX_GROUP_NAME)
    ids = [str(x) for x in (member_ids or []) if str(x)]
    with _lock:
        data = _state()
        members = [uid]
        for fid in ids:
            if fid == uid:
                continue
            if not (data["friendships"].get(uid) or {}).get(fid):
                raise cloud.CloudError("只能邀请自己的好友加入群聊")
            if fid not in members:
                members.append(fid)
        if len(members) > MAX_GROUP_MEMBERS:
            raise cloud.CloudError("群成员数量超出限制")
        now = time.time()
        group = _normalize_group({"id": secrets.token_hex(5), "name": name, "owner": uid, "members": members,
                                  "code": _new_group_code(data), "created_at": now, "updated_at": now})
        data["groups"].append(group)
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def join_group(uid: str, group_id: str = "", code: str = "") -> dict:
    group_id = str(group_id or "").strip()
    code = str(code or "").strip()
    with _lock:
        data = _state()
        group = None
        if group_id:
            group = _find_group(data, group_id)
        elif code:
            group = next((g for g in data["groups"] if str(g.get("code") or "").upper() == code.upper()), None)
        if not group:
            raise cloud.CloudError("群聊不存在或群号已失效", 404)
        _normalize_group(group)
        members = group.setdefault("members", [])
        if uid in members:
            raise cloud.CloudError("你已在该群聊中")
        if len(members) >= MAX_GROUP_MEMBERS:
            raise cloud.CloudError("群成员已满")
        if group.get("joinMode") == "closed":
            raise cloud.CloudError("该群暂不允许任何人加入", 403)
        need_verify = group.get("joinMode") == "verify" and not group.get("autoApprove")
        if need_verify:
            pending = group.setdefault("joinRequests", [])
            if any(item.get("uid") == uid for item in pending):
                raise cloud.CloudError("已提交入群申请，请等待群主审批")
            pending.append({"id": "jr_" + secrets.token_hex(5), "uid": uid,
                            "message": "", "at": time.time()})
            group["updated_at"] = time.time()
            _save_state(data)
            return {"ok": True, "pending": True,
                    "group": {"id": group["id"], "name": group.get("name") or "",
                              "code": group.get("code") or ""}}
        members.append(uid)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def invite_to_group(uid: str, group_id: str, member_ids: list) -> dict:
    group_id = str(group_id or "").strip()
    ids = [str(x) for x in (member_ids or []) if str(x)]
    with _lock:
        data = _state()
        group = _find_group(data, group_id)
        if not group:
            raise cloud.CloudError("群聊不存在", 404)
        if uid not in (group.get("members") or []):
            raise cloud.CloudError("你不在该群聊中", 403)
        _normalize_group(group)
        members = group.setdefault("members", [])
        is_owner = group.get("owner") == uid
        if not is_owner and not group.get("invitePerm"):
            raise cloud.CloudError("群主已关闭成员邀请，无法邀请好友入群", 403)
        review = group.get("inviteReview") or "under100"
        need_review = (not is_owner) and review == "admin"
        added = []
        invited = []
        pending = group.setdefault("joinRequests", [])
        for fid in ids:
            if fid in members:
                continue
            if not (data["friendships"].get(uid) or {}).get(fid):
                raise cloud.CloudError("只能邀请自己的好友加入群聊")
            if need_review or (not is_owner and review == "under100" and len(members) >= 100):
                if any(item.get("uid") == fid for item in pending):
                    continue
                pending.append({"id": "jr_" + secrets.token_hex(5), "uid": fid,
                                "message": "邀请入群", "at": time.time()})
                invited.append(fid)
                continue
            if len(members) >= MAX_GROUP_MEMBERS:
                raise cloud.CloudError("群成员已满")
            members.append(fid)
            added.append(fid)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "added": added, "invited": invited,
                "group": _group_payload(data, uid, group)}


def leave_group(uid: str, group_id: str) -> dict:
    group_id = str(group_id or "").strip()
    with _lock:
        data = _state()
        group = _find_group(data, group_id)
        if not group:
            raise cloud.CloudError("群聊不存在", 404)
        members = group.get("members") or []
        if uid not in members:
            raise cloud.CloudError("你不在该群聊中", 403)
        members.remove(uid)
        if group.get("owner") == uid:
            group["owner"] = members[0] if members else ""
        if not members:
            data["groups"] = [g for g in data["groups"] if g.get("id") != group_id]
        else:
            group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True}


def rename_group(uid: str, group_id: str, name: str) -> dict:
    name = str(name or "").strip()
    if not name:
        raise cloud.CloudError("请输入群聊名称")
    if len(name) > MAX_GROUP_NAME:
        raise cloud.CloudError("群名称不能超过 %d 个字符" % MAX_GROUP_NAME)
    with _lock:
        data = _state()
        group = _find_group(data, group_id)
        if not group:
            raise cloud.CloudError("群聊不存在", 404)
        if group.get("owner") != uid:
            raise cloud.CloudError("只有群主可以修改群名称", 403)
        group["name"] = name
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def _owned_group(data: dict, uid: str, group_id: str) -> dict:
    group = _find_group(data, str(group_id or "").strip())
    if not group:
        raise cloud.CloudError("群聊不存在", 404)
    if group.get("owner") != uid:
        raise cloud.CloudError("只有群主可以执行此操作", 403)
    _normalize_group(group)
    return group


def update_group(uid: str, group_id: str, payload: dict) -> dict:
    """群资料设置、群公告、发言权限与开放设置。"""
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        if "name" in payload:
            name = str(payload.get("name") or "").strip()
            if not name:
                raise cloud.CloudError("群名称不能为空")
            if len(name) > MAX_GROUP_NAME:
                raise cloud.CloudError("群名称不能超过 %d 个字符" % MAX_GROUP_NAME)
            group["name"] = name
        if "description" in payload:
            description = str(payload.get("description") or "").strip()
            if len(description) > MAX_GROUP_DESC:
                raise cloud.CloudError("群简介不能超过 %d 个字符" % MAX_GROUP_DESC)
            group["description"] = description
        if "announcement" in payload:
            notice = str(payload.get("announcement") or "").strip()
            if len(notice) > MAX_GROUP_NOTICE:
                raise cloud.CloudError("群公告不能超过 %d 个字符" % MAX_GROUP_NOTICE)
            group["announcement"] = notice
        if "noticePinned" in payload:
            group["noticePinned"] = bool(payload.get("noticePinned"))
        if "announcementImage" in payload:
            group["announcementImage"] = str(payload.get("announcementImage") or "").strip()[:64]
        if "joinMode" in payload:
            mode = str(payload.get("joinMode") or "")
            if mode not in ("open", "verify", "closed"):
                raise cloud.CloudError("加群方式无效")
            group["joinMode"] = mode
        if "verifyMode" in payload:
            mode = str(payload.get("verifyMode") or "")
            if mode not in ("message", "answerAuth", "answer"):
                raise cloud.CloudError("验证方式无效")
            group["verifyMode"] = mode
        if "autoApprove" in payload:
            group["autoApprove"] = bool(payload.get("autoApprove"))
        if "searchMode" in payload:
            mode = str(payload.get("searchMode") or "")
            if mode not in ("all", "code", "private"):
                raise cloud.CloudError("群搜索方式无效")
            group["searchMode"] = mode
        if "invitePerm" in payload:
            group["invitePerm"] = bool(payload.get("invitePerm"))
        if "inviteReview" in payload:
            mode = str(payload.get("inviteReview") or "")
            if mode not in ("none", "admin", "under100"):
                raise cloud.CloudError("邀请审核方式无效")
            group["inviteReview"] = mode
        if "robotInvite" in payload:
            group["robotInvite"] = bool(payload.get("robotInvite"))
        if "robotReview" in payload:
            mode = str(payload.get("robotReview") or "")
            if mode not in ("none", "admin"):
                raise cloud.CloudError("机器人审核方式无效")
            group["robotReview"] = mode
        if "category" in payload:
            group["category"] = str(payload.get("category") or "").strip()[:20]
        if "tags" in payload:
            raw = payload.get("tags") or []
            if not isinstance(raw, list):
                raise cloud.CloudError("群标签格式无效")
            tags = []
            for item in raw:
                text = str(item or "").strip()[:16]
                if text and text not in tags:
                    tags.append(text)
                if len(tags) >= MAX_GROUP_TAGS:
                    break
            group["tags"] = tags
        if "muteAll" in payload:
            group["muteAll"] = bool(payload.get("muteAll"))
        if "rateLimit" in payload:
            try:
                limit = int(payload.get("rateLimit") or 0)
            except (TypeError, ValueError):
                limit = -1
            if limit not in (0, 10, 30, 60):
                raise cloud.CloudError("发言限频仅支持不限制 / 10 秒 / 30 秒 / 60 秒")
            group["rateLimit"] = limit
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def update_group_prefs(uid: str, group_id: str, payload: dict) -> dict:
    """我的本群昵称、群聊备注、置顶与消息免打扰。"""
    with _lock:
        data = _state()
        group = _find_group(data, str(group_id or "").strip())
        if not group:
            raise cloud.CloudError("群聊不存在", 404)
        if uid not in (group.get("members") or []):
            raise cloud.CloudError("你不在该群聊中", 403)
        prefs = _group_prefs(data, uid, group["id"])
        if "nickname" in payload:
            nickname = str(payload.get("nickname") or "").strip()
            if len(nickname) > 16:
                raise cloud.CloudError("本群昵称不能超过 16 个字符")
            prefs["nickname"] = nickname
        if "remark" in payload:
            remark = str(payload.get("remark") or "").strip()
            if len(remark) > 24:
                raise cloud.CloudError("群聊备注不能超过 24 个字符")
            prefs["remark"] = remark
        if "pinned" in payload:
            prefs["pinned"] = bool(payload.get("pinned"))
        if "muted" in payload:
            prefs["muted"] = bool(payload.get("muted"))
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def clear_group_records(uid: str, group_id: str) -> dict:
    with _lock:
        data = _state()
        group = _find_group(data, str(group_id or "").strip())
        if not group:
            raise cloud.CloudError("群聊不存在", 404)
        if uid not in (group.get("members") or []):
            raise cloud.CloudError("你不在该群聊中", 403)
        conv = "g_" + group["id"]
        seq = int(_conv_messages(conv).get("seq") or 0)
        prefs = _group_prefs(data, uid, group["id"])
        prefs["cleared"] = seq
        data["reads"].setdefault(uid, {})[conv] = seq
        data["unread"].setdefault(uid, {})[conv] = 0
        _save_state(data)
        return {"ok": True, "cleared": seq}


def kick_member(uid: str, group_id: str, target: str) -> dict:
    target = str(target or "").strip()
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        members = group.get("members") or []
        if target not in members:
            raise cloud.CloudError("该用户不在群聊中", 404)
        if target == uid:
            raise cloud.CloudError("不能移出自己")
        members.remove(target)
        data["groupPrefs"].get(target, {}).pop(group["id"], None)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def transfer_group(uid: str, group_id: str, target: str) -> dict:
    target = str(target or "").strip()
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        if target not in (group.get("members") or []):
            raise cloud.CloudError("只能转让给群成员", 404)
        if target == uid:
            raise cloud.CloudError("你已经是群主")
        group["owner"] = target
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def dissolve_group(uid: str, group_id: str) -> dict:
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        gid = group["id"]
        data["groups"] = [g for g in data["groups"] if g.get("id") != gid]
        for bucket in data["groupPrefs"].values():
            if isinstance(bucket, dict):
                bucket.pop(gid, None)
        try:
            os.remove(_conv_path("g_" + gid))
        except OSError:
            pass
        try:
            shutil.rmtree(os.path.join(_im_dir(), "files", gid), ignore_errors=True)
        except OSError:
            pass
        _save_state(data)
        return {"ok": True}


def list_join_requests(uid: str, group_id: str) -> dict:
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        items = []
        for req in group.get("joinRequests") or []:
            card = _user_card(req.get("uid") or "")
            items.append({"id": req.get("id"), "uid": req.get("uid"), "at": req.get("at") or 0,
                          "message": req.get("message") or "", "user": card})
        return {"ok": True, "requests": items}


def respond_join_request(uid: str, group_id: str, request_id: str, accept: bool) -> dict:
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        pending = group.get("joinRequests") or []
        req = next((r for r in pending if r.get("id") == request_id), None)
        if not req:
            raise cloud.CloudError("入群申请不存在", 404)
        pending.remove(req)
        if accept:
            member_id = req.get("uid")
            members = group.setdefault("members", [])
            if member_id and member_id not in members:
                if len(members) >= MAX_GROUP_MEMBERS:
                    raise cloud.CloudError("群成员已满")
                members.append(member_id)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "group": _group_payload(data, uid, group)}


def report_group(uid: str, group_id: str, reason: str = "") -> dict:
    reason = str(reason or "").strip()[:200]
    with _lock:
        data = _state()
        group = _find_group(data, str(group_id or "").strip())
        if not group:
            raise cloud.CloudError("群聊不存在", 404)
        if uid not in (group.get("members") or []):
            raise cloud.CloudError("你不在该群聊中", 403)
        group.setdefault("reports", []).append({"uid": uid, "reason": reason, "at": time.time()})
        _save_state(data)
        return {"ok": True}


def group_detail(uid: str, group_id: str) -> dict:
    with _lock:
        data = _state()
        group = _find_group(data, str(group_id or "").strip())
        if not group:
            raise cloud.CloudError("群聊不存在", 404)
        if uid not in (group.get("members") or []):
            raise cloud.CloudError("你不在该群聊中", 403)
        payload = _group_payload(data, uid, group)
        requests = []
        if group.get("owner") == uid:
            for req in group.get("joinRequests") or []:
                card = _user_card(req.get("uid") or "")
                requests.append({"id": req.get("id"), "uid": req.get("uid"),
                                 "at": req.get("at") or 0, "user": card})
        return {"ok": True, "group": payload, "joinRequests": requests,
                "assignments": _assignment_payloads(group, uid),
                "fileCount": len(group.get("files") or []),
                "essenceCount": len(group.get("essence") or [])}


# ---------------- 群工具：群文件 / 群相册 / 群作业 / 群精华 ----------------
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
AUDIO_EXT = {".webm", ".ogg", ".oga", ".mp3", ".m4a", ".aac", ".wav", ".opus", ".amr"}


def _group_files_dir(gid: str) -> str:
    path = os.path.join(_im_dir(), "files", gid)
    os.makedirs(path, exist_ok=True)
    return path


def _member_group(data: dict, uid: str, group_id: str) -> dict:
    group = _find_group(data, str(group_id or "").strip())
    if not group:
        raise cloud.CloudError("群聊不存在", 404)
    if uid not in (group.get("members") or []):
        raise cloud.CloudError("你不在该群聊中", 403)
    _normalize_group(group)
    return group


def _safe_file_name(name: str) -> str:
    safe = os.path.basename(str(name or "").replace("\\", "/")).strip()
    safe = re.sub(r"[\x00-\x1f]", "", safe)
    if not safe or safe.startswith("."):
        raise cloud.CloudError("文件名无效")
    if len(safe) > 120:
        stem, ext = os.path.splitext(safe)
        safe = stem[:100] + ext[:19]
    return safe


def _file_payload(meta: dict) -> dict:
    return {"id": meta.get("id"), "name": meta.get("name"), "size": int(meta.get("size") or 0),
            "kind": meta.get("kind") or "file", "uploader": meta.get("uploader") or "",
            "uploaderName": _user_card(meta.get("uploader") or "").get("name") or "",
            "at": meta.get("at") or 0, "ext": meta.get("ext") or "",
            "folder": meta.get("folder") or "", "downloads": int(meta.get("downloads") or 0)}


def _group_storage(group: dict) -> dict:
    files = group.get("files") or []
    return {"count": len(files), "bytes": sum(int(f.get("size") or 0) for f in files),
            "quota": GROUP_STORAGE_QUOTA}


def _file_sort_key(sort: str):
    if sort == "name":
        return lambda x: str(x.get("name") or "").lower()
    if sort == "size":
        return lambda x: -(int(x.get("size") or 0))
    return lambda x: -(x.get("at") or 0)


def list_group_files(uid: str, group_id: str, kind: str = "",
                     folder=None, sort: str = "newest", scope: str = "") -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        kind = str(kind or "").strip()
        sort = str(sort or "newest").strip() or "newest"
        files = [f for f in group.get("files") or [] if not kind or f.get("kind") == kind]
        if scope == "all":
            pass
        elif folder is None:
            files = [f for f in files if not (f.get("folder") or "")]
        else:
            files = [f for f in files if (f.get("folder") or "") == folder]
        files.sort(key=_file_sort_key(sort))
        names = group.get("albums") if kind == "image" else group.get("folders")
        return {"ok": True, "files": [_file_payload(f) for f in files], "total": len(files),
                "folders": [str(x) for x in (names or [])], "sort": sort,
                "storage": _group_storage(group)}


def create_group_folder(uid: str, group_id: str, name: str, kind: str = "file") -> dict:
    name = str(name or "").strip()
    if not name:
        raise cloud.CloudError("请输入名称")
    if len(name) > MAX_FOLDER_NAME:
        raise cloud.CloudError("名称不能超过 %d 个字符" % MAX_FOLDER_NAME)
    if re.search(r"[/\\\x00-\x1f]", name):
        raise cloud.CloudError("名称不能包含特殊字符")
    key = "albums" if str(kind or "") == "image" else "folders"
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        names = group.setdefault(key, [])
        if name in names:
            raise cloud.CloudError("同名%s已存在" % ("相册" if key == "albums" else "文件夹"))
        if len(names) >= MAX_FOLDERS:
            raise cloud.CloudError("数量已达上限")
        names.append(name)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "folders": [str(x) for x in names]}


def delete_group_folder(uid: str, group_id: str, name: str, kind: str = "file") -> dict:
    name = str(name or "").strip()
    key = "albums" if str(kind or "") == "image" else "folders"
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        names = group.setdefault(key, [])
        if name not in names:
            raise cloud.CloudError("不存在该%s" % ("相册" if key == "albums" else "文件夹"))
        if group.get("owner") != uid:
            raise cloud.CloudError("只有群主可以删除", 403)
        if any((f.get("folder") or "") == name for f in group.get("files") or []):
            raise cloud.CloudError("请先清空其中的内容")
        names.remove(name)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "folders": [str(x) for x in names]}


def count_group_file(uid: str, group_id: str, file_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        meta = next((f for f in group.get("files") or [] if f.get("id") == str(file_id or "")), None)
        if not meta:
            raise cloud.CloudError("文件不存在", 404)
        meta["downloads"] = int(meta.get("downloads") or 0) + 1
        _save_state(data)
        return {"ok": True, "file": _file_payload(meta)}


def save_group_file(uid: str, group_id: str, name: str, data_bytes: bytes,
                    content_type: str = "", folder: str = "") -> dict:
    if not data_bytes:
        raise cloud.CloudError("文件内容为空")
    if len(data_bytes) > MAX_GROUP_FILE:
        raise cloud.CloudError("单个文件不能超过 20MB")
    name = _safe_file_name(name)
    ext = os.path.splitext(name)[1].lower()
    ctype = str(content_type or "").split(";")[0].strip().lower()
    is_image = ext in IMAGE_EXT or ctype in ("image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp")
    kind = "image" if is_image else "file"
    folder_name = str(folder or "").strip()
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        valid = group.get("albums") if kind == "image" else group.get("folders")
        if folder_name and folder_name not in (valid or []):
            raise cloud.CloudError("目标位置不存在", 404)
        files = group.setdefault("files", [])
        if len(files) >= MAX_GROUP_FILES:
            raise cloud.CloudError("群文件数量已达上限，请先清理旧文件")
        stored = secrets.token_hex(12) + (ext if ext else "")
        with open(os.path.join(_group_files_dir(group["id"]), stored), "wb") as fh:
            fh.write(data_bytes)
        meta = {"id": "f_" + secrets.token_hex(5), "name": name, "size": len(data_bytes),
                "kind": kind, "uploader": uid, "at": time.time(), "ext": ext, "stored": stored,
                "folder": folder_name, "downloads": 0}
        files.append(meta)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "file": _file_payload(meta)}


def group_file_path(uid: str, group_id: str, file_id: str) -> tuple:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        meta = next((f for f in group.get("files") or [] if f.get("id") == str(file_id or "")), None)
        if not meta:
            raise cloud.CloudError("文件不存在", 404)
        path = os.path.join(_group_files_dir(group["id"]), os.path.basename(str(meta.get("stored") or "")))
        if not os.path.isfile(path):
            raise cloud.CloudError("文件已被清理", 404)
        return path, _file_payload(meta)


def delete_group_file(uid: str, group_id: str, file_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        files = group.get("files") or []
        meta = next((f for f in files if f.get("id") == str(file_id or "")), None)
        if not meta:
            raise cloud.CloudError("文件不存在", 404)
        if group.get("owner") != uid and meta.get("uploader") != uid:
            raise cloud.CloudError("只能删除自己上传的文件", 403)
        files.remove(meta)
        try:
            os.remove(os.path.join(_group_files_dir(group["id"]), os.path.basename(str(meta.get("stored") or ""))))
        except OSError:
            pass
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True}


# ---------------- 群在线文档 ----------------
DOC_TYPES = ("doc", "sheet", "slide", "form", "smartdoc", "smartsheet", "whiteboard", "mindmap", "flow")
DOC_TYPE_NAMES = {"doc": "文档", "sheet": "表格", "slide": "幻灯片", "form": "收集表",
                  "smartdoc": "智能文档", "smartsheet": "智能表格", "whiteboard": "智能白板",
                  "mindmap": "思维导图", "flow": "流程图"}


def _docs_dir(gid: str) -> str:
    path = os.path.join(_im_dir(), "docs", gid)
    os.makedirs(path, exist_ok=True)
    return path


def _doc_path(gid: str, doc_id: str) -> str:
    return os.path.join(_docs_dir(gid), os.path.basename(str(doc_id or "")) + ".json")


def _doc_payload(meta: dict) -> dict:
    dtype = meta.get("type") or "doc"
    owner = meta.get("owner") or ""
    editor = meta.get("editor") or owner
    return {"id": meta.get("id"), "name": meta.get("name") or "", "type": dtype,
            "typeName": DOC_TYPE_NAMES.get(dtype, "文档"), "owner": owner,
            "ownerName": _user_card(owner).get("name") or "",
            "editor": editor, "editorName": _user_card(editor).get("name") or "",
            "at": meta.get("at") or 0, "updatedAt": meta.get("updatedAt") or meta.get("at") or 0}


def _find_doc(group: dict, doc_id: str) -> dict:
    meta = next((d for d in group.get("docs") or [] if d.get("id") == str(doc_id or "")), None)
    if not meta:
        raise cloud.CloudError("文档不存在", 404)
    return meta


def list_group_docs(uid: str, group_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        docs = sorted(group.get("docs") or [], key=lambda d: -(d.get("updatedAt") or d.get("at") or 0))
        return {"ok": True, "docs": [_doc_payload(d) for d in docs]}


def create_group_doc(uid: str, group_id: str, name: str = "", dtype: str = "doc") -> dict:
    dtype = str(dtype or "doc").strip() or "doc"
    if dtype not in DOC_TYPES:
        raise cloud.CloudError("不支持的文档类型")
    name = str(name or "").strip()
    if not name:
        name = "未命名" + DOC_TYPE_NAMES.get(dtype, "文档")
    if len(name) > MAX_DOC_NAME:
        raise cloud.CloudError("名称不能超过 %d 个字符" % MAX_DOC_NAME)
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        docs = group.setdefault("docs", [])
        if len(docs) >= MAX_GROUP_DOCS:
            raise cloud.CloudError("在线文档数量已达上限")
        now = time.time()
        meta = {"id": "doc_" + secrets.token_hex(6), "name": name, "type": dtype,
                "owner": uid, "editor": uid, "at": now, "updatedAt": now}
        docs.append(meta)
        cloud._write(_doc_path(group["id"], meta["id"]), {"content": ""})
        group["updated_at"] = now
        _save_state(data)
        return {"ok": True, "doc": _doc_payload(meta)}


def get_group_doc(uid: str, group_id: str, doc_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        meta = _find_doc(group, doc_id)
        stored = cloud._read(_doc_path(group["id"], meta["id"]), None)
        content = stored.get("content", "") if isinstance(stored, dict) else ""
        payload = _doc_payload(meta)
        payload["content"] = content
        return {"ok": True, "doc": payload}


def save_group_doc(uid: str, group_id: str, doc_id: str, content: str) -> dict:
    content = str(content if content is not None else "")
    if len(content) > MAX_DOC_CONTENT:
        raise cloud.CloudError("文档内容过长")
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        meta = _find_doc(group, doc_id)
        cloud._write(_doc_path(group["id"], meta["id"]), {"content": content})
        now = time.time()
        meta["editor"] = uid
        meta["updatedAt"] = now
        group["updated_at"] = now
        _save_state(data)
        return {"ok": True, "doc": _doc_payload(meta)}


def rename_group_doc(uid: str, group_id: str, doc_id: str, name: str) -> dict:
    name = str(name or "").strip()
    if not name:
        raise cloud.CloudError("请输入名称")
    if len(name) > MAX_DOC_NAME:
        raise cloud.CloudError("名称不能超过 %d 个字符" % MAX_DOC_NAME)
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        meta = _find_doc(group, doc_id)
        meta["name"] = name
        meta["updatedAt"] = time.time()
        _save_state(data)
        return {"ok": True, "doc": _doc_payload(meta)}


def delete_group_doc(uid: str, group_id: str, doc_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        meta = _find_doc(group, doc_id)
        if group.get("owner") != uid and meta.get("owner") != uid:
            raise cloud.CloudError("只能删除自己创建的文档", 403)
        (group.get("docs") or []).remove(meta)
        try:
            os.remove(_doc_path(group["id"], meta["id"]))
        except OSError:
            pass
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True}


# ---------------- 会话消息附件：图片 / 语音 ----------------
def _uploads_dir() -> str:
    path = os.path.join(_im_dir(), "uploads")
    os.makedirs(path, exist_ok=True)
    return path


def _uploads_path() -> str:
    return os.path.join(_im_dir(), "uploads.json")


def _uploads() -> dict:
    data = cloud._read(_uploads_path(), None)
    return data if isinstance(data, dict) else {}


def _save_uploads(data: dict) -> None:
    cloud._write(_uploads_path(), data)


def save_chat_file(uid: str, conv: str, name: str, data_bytes: bytes, content_type: str = "") -> dict:
    conv = str(conv or "").strip()
    if not CONV_RE.match(conv):
        raise cloud.CloudError("会话不存在")
    if not data_bytes:
        raise cloud.CloudError("文件内容为空")
    if len(data_bytes) > MAX_CHAT_FILE:
        raise cloud.CloudError("文件不能超过 20MB")
    with _lock:
        data = _state()
        if not _can_access(data, uid, conv):
            raise cloud.CloudError("无权在该会话发送文件", 403)
        name = _safe_file_name(name)
        ext = os.path.splitext(name)[1].lower()
        ctype = str(content_type or "").split(";")[0].strip().lower()
        is_image = ext in IMAGE_EXT or ctype in ("image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp")
        is_audio = ext in AUDIO_EXT or ctype.startswith("audio/")
        kind = "image" if is_image else ("voice" if is_audio else "file")
        fid = "c_" + secrets.token_hex(6)
        stored = secrets.token_hex(12) + (ext if ext else "")
        with open(os.path.join(_uploads_dir(), stored), "wb") as fh:
            fh.write(data_bytes)
        store = _uploads()
        store[fid] = {"id": fid, "conv": conv, "name": name, "size": len(data_bytes),
                      "kind": kind, "ext": ext, "stored": stored, "uploader": uid, "at": time.time()}
        _save_uploads(store)
        return {"ok": True, "file": {"id": fid, "name": name, "size": len(data_bytes),
                                     "kind": kind, "ext": ext}}


def chat_file_path(uid: str, file_id: str) -> tuple:
    with _lock:
        store = _uploads()
        meta = store.get(str(file_id or "").strip())
        if not meta:
            raise cloud.CloudError("文件不存在", 404)
        if not _can_access(_state(), uid, meta.get("conv") or ""):
            raise cloud.CloudError("无权访问该文件", 403)
        path = os.path.join(_uploads_dir(), os.path.basename(str(meta.get("stored") or "")))
        if not os.path.isfile(path):
            raise cloud.CloudError("文件已被清理", 404)
        return path, {"name": meta.get("name") or "", "kind": meta.get("kind") or "file"}


def _assignment_payloads(group: dict, uid: str) -> list:
    out = []
    for item in group.get("assignments") or []:
        done = item.get("done") or []
        out.append({
            "id": item.get("id"), "title": item.get("title") or "",
            "description": item.get("description") or "",
            "deadline": item.get("deadline") or 0,
            "createdBy": item.get("createdBy") or "",
            "creatorName": _user_card(item.get("createdBy") or "").get("name") or "",
            "at": item.get("at") or 0,
            "mine": uid in done, "doneCount": len(done),
        })
    out.sort(key=lambda x: x.get("at") or 0, reverse=True)
    return out


def list_assignments(uid: str, group_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        return {"ok": True, "assignments": _assignment_payloads(group, uid),
                "isOwner": group.get("owner") == uid}


def create_assignment(uid: str, group_id: str, title: str, description: str = "", deadline: float = 0) -> dict:
    title = str(title or "").strip()
    description = str(description or "").strip()
    if not title:
        raise cloud.CloudError("请输入作业标题")
    if len(title) > 60:
        raise cloud.CloudError("作业标题不能超过 60 个字符")
    if len(description) > 1000:
        raise cloud.CloudError("作业说明不能超过 1000 个字符")
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        items = group.setdefault("assignments", [])
        if len(items) >= MAX_ASSIGNMENTS:
            raise cloud.CloudError("群作业数量已达上限")
        item = {"id": "a_" + secrets.token_hex(5), "title": title, "description": description,
                "deadline": float(deadline or 0), "createdBy": uid, "at": time.time(), "done": []}
        items.append(item)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "assignment": _assignment_payloads(group, uid)[0]}


def toggle_assignment(uid: str, group_id: str, assignment_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        item = next((x for x in group.get("assignments") or [] if x.get("id") == str(assignment_id or "")), None)
        if not item:
            raise cloud.CloudError("作业不存在", 404)
        done = item.setdefault("done", [])
        if uid in done:
            done.remove(uid)
        else:
            done.append(uid)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "assignments": _assignment_payloads(group, uid)}


def delete_assignment(uid: str, group_id: str, assignment_id: str) -> dict:
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        items = group.get("assignments") or []
        item = next((x for x in items if x.get("id") == str(assignment_id or "")), None)
        if not item:
            raise cloud.CloudError("作业不存在", 404)
        items.remove(item)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True}


def list_essence(uid: str, group_id: str) -> dict:
    with _lock:
        data = _state()
        group = _member_group(data, uid, group_id)
        items = list(group.get("essence") or [])
        items.sort(key=lambda x: x.get("addedAt") or 0, reverse=True)
        for item in items:
            item["fromName"] = _user_card(item.get("from") or "").get("name") or ""
            item["nick"] = item.get("nick") or ""
        return {"ok": True, "essence": items, "isOwner": group.get("owner") == uid}


def add_essence(uid: str, group_id: str, seq: int) -> dict:
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        seq = int(seq or 0)
        if seq <= 0:
            raise cloud.CloudError("消息序号无效")
        items = group.setdefault("essence", [])
        if any(int(x.get("seq") or 0) == seq for x in items):
            raise cloud.CloudError("该消息已设为群精华")
        if len(items) >= MAX_ESSENCE:
            raise cloud.CloudError("群精华数量已达上限")
        store = _conv_messages("g_" + group["id"])
        message = next((m for m in store["messages"] if int(m.get("seq") or 0) == seq), None)
        if not message:
            raise cloud.CloudError("消息不存在或已被清理", 404)
        items.append({"seq": seq, "text": message.get("text") or "", "from": message.get("from") or "",
                      "nick": message.get("nick") or "", "at": message.get("at") or 0,
                      "by": uid, "addedAt": time.time()})
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True, "essence": items}


def remove_essence(uid: str, group_id: str, seq: int) -> dict:
    with _lock:
        data = _state()
        group = _owned_group(data, uid, group_id)
        seq = int(seq or 0)
        items = group.get("essence") or []
        target = next((x for x in items if int(x.get("seq") or 0) == seq), None)
        if not target:
            raise cloud.CloudError("该消息不在群精华中", 404)
        items.remove(target)
        group["updated_at"] = time.time()
        _save_state(data)
        return {"ok": True}


# ---------------- HTTP ----------------
def _int_param(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _send_file(h, path: str, meta: dict) -> None:
    """流式返回群文件；图片内联预览，其余按附件下载。"""
    import mimetypes
    size = os.path.getsize(path)
    ctype = mimetypes.guess_type(str(meta.get("name") or ""))[0] or "application/octet-stream"
    inline = (meta.get("kind") in ("image", "voice"))
    try:
        h.send_response(200)
        h.send_header("Content-Type", ctype if inline else "application/octet-stream")
        h.send_header("Content-Length", str(size))
        h.send_header("Cache-Control", "private, max-age=300")
        if not inline:
            h.send_header("Content-Disposition",
                          "attachment; filename*=UTF-8''" + urllib.parse.quote(str(meta.get("name") or "file")))
        h.end_headers()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(64 * 1024)
                if not chunk:
                    break
                h.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass


def dispatch(h, method: str) -> bool:
    """处理 /api/im/* 请求；返回 True 表示已响应。"""
    parsed = urllib.parse.urlparse(h.path)
    if not parsed.path.startswith("/api/im/"):
        return False
    qs = urllib.parse.parse_qs(parsed.query)
    user = cloud.user_from_handler(h)
    if not user:
        cloud._respond(h, {"ok": False, "message": "请先登录后再使用即时通讯"}, 401)
        return True
    uid = user["id"]
    action = parsed.path[len("/api/im/"):].strip("/")
    try:
        if method == "GET":
            if action == "bootstrap":
                cloud._respond(h, bootstrap(uid))
                return True
            if action == "messages":
                conv = (qs.get("conv", [""])[0] or "").strip()
                after = _int_param(qs.get("after", ["0"])[0], 0)
                cloud._respond(h, list_messages(uid, conv, after))
                return True
            if action == "search":
                kind = (qs.get("type", ["users"])[0] or "users").strip()
                keyword = (qs.get("q", [""])[0] or "").strip()
                if kind == "groups":
                    cloud._respond(h, {"ok": True, "groups": search_groups(uid, keyword)})
                else:
                    cloud._respond(h, {"ok": True, "users": search_users(uid, keyword),
                                       "recommend": recommend_users(uid)})
                return True
            if action == "user":
                cloud._respond(h, {"ok": True, "user": user_profile(
                    uid, (qs.get("id", [""])[0] or "").strip())})
                return True
            if action == "recommend":
                cloud._respond(h, {"ok": True, "users": recommend_users(uid)})
                return True
            if action == "group":
                code = (qs.get("code", [""])[0] or "").strip()
                cloud._respond(h, group_preview(code))
                return True
            if action == "group/detail":
                cloud._respond(h, group_detail(uid, (qs.get("id", [""])[0] or "").strip()))
                return True
            if action == "group/files":
                folder = qs.get("folder", [None])[0]
                cloud._respond(h, list_group_files(uid, (qs.get("id", [""])[0] or "").strip(),
                                                   (qs.get("kind", [""])[0] or "").strip(),
                                                   folder,
                                                   (qs.get("sort", ["newest"])[0] or "newest").strip(),
                                                   (qs.get("scope", [""])[0] or "").strip()))
                return True
            if action == "group/file":
                path, meta = group_file_path(uid, (qs.get("id", [""])[0] or "").strip(),
                                             (qs.get("file", [""])[0] or "").strip())
                _send_file(h, path, meta)
                return True
            if action == "file":
                path, meta = chat_file_path(uid, (qs.get("file", [""])[0] or "").strip())
                _send_file(h, path, meta)
                return True
            if action == "group/assignments":
                cloud._respond(h, list_assignments(uid, (qs.get("id", [""])[0] or "").strip()))
                return True
            if action == "group/docs":
                cloud._respond(h, list_group_docs(uid, (qs.get("id", [""])[0] or "").strip()))
                return True
            if action == "group/essence":
                cloud._respond(h, list_essence(uid, (qs.get("id", [""])[0] or "").strip()))
                return True
            if action == "group/requests":
                cloud._respond(h, list_join_requests(uid, (qs.get("id", [""])[0] or "").strip()))
                return True
            cloud._respond(h, {"ok": False, "message": "接口不存在"}, 404)
            return True

        if method == "POST":
            if action == "group/file/upload":
                group_id = (qs.get("id", [""])[0] or "").strip()
                folder = (qs.get("folder", [""])[0] or "").strip()
                name = h.headers.get("X-File-Name") or ""
                try:
                    name = urllib.parse.unquote(name)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    length = int(h.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    length = 0
                if length <= 0:
                    raise cloud.CloudError("文件内容为空")
                if length > MAX_GROUP_FILE:
                    raise cloud.CloudError("单个文件不能超过 20MB")
                payload = h.rfile.read(length)
                cloud._respond(h, save_group_file(uid, group_id, name, payload,
                                                  h.headers.get("Content-Type") or "", folder))
                return True
            if action == "file/upload":
                conv = (qs.get("conv", [""])[0] or "").strip()
                name = h.headers.get("X-File-Name") or ""
                try:
                    name = urllib.parse.unquote(name)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    length = int(h.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    length = 0
                if length <= 0:
                    raise cloud.CloudError("文件内容为空")
                if length > MAX_CHAT_FILE:
                    raise cloud.CloudError("文件不能超过 20MB")
                payload = h.rfile.read(length)
                cloud._respond(h, save_chat_file(uid, conv, name, payload,
                                                 h.headers.get("Content-Type") or ""))
                return True
            body = cloud._body(h)
            if action == "send":
                cloud._respond(h, send_message(uid, body.get("conv") or "", body.get("text") or "",
                                               body.get("kind") or "text", body.get("fileId") or "",
                                               body.get("duration") or 0, body.get("quoteSeq") or 0))
                return True
            if action == "message/recall":
                cloud._respond(h, recall_message(uid, body.get("conv") or "", body.get("seq") or 0))
                return True
            if action == "message/delete":
                cloud._respond(h, delete_messages(uid, body.get("conv") or "", body.get("seqs") or []))
                return True
            if action == "message/forward":
                cloud._respond(h, forward_messages(uid, body.get("conv") or "",
                                                   body.get("seqs") or [], body.get("targets") or []))
                return True
            if action == "friend/request":
                cloud._respond(h, request_friend(uid, body.get("target") or body.get("uid") or "",
                                                 body.get("message") or ""))
                return True
            if action == "friend/respond":
                cloud._respond(h, respond_friend(uid, body.get("id") or "", bool(body.get("accept"))))
                return True
            if action == "friend/update":
                cloud._respond(h, update_friend(uid, body.get("id") or body.get("uid") or "",
                                                body.get("remark", ""), body.get("group", "")))
                return True
            if action == "friend/remove":
                cloud._respond(h, remove_friend(uid, body.get("id") or body.get("uid") or ""))
                return True
            if action == "friend/group":
                cloud._respond(h, manage_friend_group(uid, body.get("op") or "", body.get("name") or "",
                                                      body.get("newName") or ""))
                return True
            if action == "group/create":
                cloud._respond(h, create_group(uid, body.get("name") or "", body.get("members") or []))
                return True
            if action == "group/join":
                cloud._respond(h, join_group(uid, body.get("id") or "", body.get("code") or ""))
                return True
            if action == "group/invite":
                cloud._respond(h, invite_to_group(uid, body.get("id") or "", body.get("members") or []))
                return True
            if action == "group/leave":
                cloud._respond(h, leave_group(uid, body.get("id") or ""))
                return True
            if action == "group/rename":
                cloud._respond(h, rename_group(uid, body.get("id") or "", body.get("name") or ""))
                return True
            if action == "group/update":
                cloud._respond(h, update_group(uid, body.get("id") or "", body))
                return True
            if action == "group/prefs":
                cloud._respond(h, update_group_prefs(uid, body.get("id") or "", body))
                return True
            if action == "group/clear":
                cloud._respond(h, clear_group_records(uid, body.get("id") or ""))
                return True
            if action == "group/kick":
                cloud._respond(h, kick_member(uid, body.get("id") or "", body.get("uid") or ""))
                return True
            if action == "group/transfer":
                cloud._respond(h, transfer_group(uid, body.get("id") or "", body.get("uid") or ""))
                return True
            if action == "group/dissolve":
                cloud._respond(h, dissolve_group(uid, body.get("id") or ""))
                return True
            if action == "group/report":
                cloud._respond(h, report_group(uid, body.get("id") or "", body.get("reason") or ""))
                return True
            if action == "group/request/respond":
                cloud._respond(h, respond_join_request(uid, body.get("id") or "",
                                                       body.get("requestId") or "", bool(body.get("accept"))))
                return True
            if action == "group/file/delete":
                cloud._respond(h, delete_group_file(uid, body.get("id") or "", body.get("file") or ""))
                return True
            if action == "group/folder/create":
                cloud._respond(h, create_group_folder(uid, body.get("id") or "",
                                                      body.get("name") or "", body.get("kind") or "file"))
                return True
            if action == "group/folder/delete":
                cloud._respond(h, delete_group_folder(uid, body.get("id") or "",
                                                      body.get("name") or "", body.get("kind") or "file"))
                return True
            if action == "group/file/count":
                cloud._respond(h, count_group_file(uid, body.get("id") or "", body.get("file") or ""))
                return True
            if action == "group/docs/create":
                cloud._respond(h, create_group_doc(uid, body.get("id") or "",
                                                   body.get("name") or "", body.get("type") or "doc"))
                return True
            if action == "group/doc/get":
                cloud._respond(h, get_group_doc(uid, body.get("id") or "", body.get("doc") or ""))
                return True
            if action == "group/doc/save":
                cloud._respond(h, save_group_doc(uid, body.get("id") or "", body.get("doc") or "",
                                                 body.get("content") or ""))
                return True
            if action == "group/doc/rename":
                cloud._respond(h, rename_group_doc(uid, body.get("id") or "", body.get("doc") or "",
                                                   body.get("name") or ""))
                return True
            if action == "group/doc/delete":
                cloud._respond(h, delete_group_doc(uid, body.get("id") or "", body.get("doc") or ""))
                return True
            if action == "group/assignment/create":
                cloud._respond(h, create_assignment(uid, body.get("id") or "", body.get("title") or "",
                                                    body.get("description") or "", body.get("deadline") or 0))
                return True
            if action == "group/assignment/done":
                cloud._respond(h, toggle_assignment(uid, body.get("id") or "", body.get("assignment") or ""))
                return True
            if action == "group/assignment/delete":
                cloud._respond(h, delete_assignment(uid, body.get("id") or "", body.get("assignment") or ""))
                return True
            if action == "group/essence/add":
                cloud._respond(h, add_essence(uid, body.get("id") or "", body.get("seq") or 0))
                return True
            if action == "group/essence/remove":
                cloud._respond(h, remove_essence(uid, body.get("id") or "", body.get("seq") or 0))
                return True
            cloud._respond(h, {"ok": False, "message": "接口不存在"}, 404)
            return True
        cloud._respond(h, {"ok": False, "message": "不支持的请求方法"}, 405)
        return True
    except cloud.CloudError as exc:
        cloud._respond(h, cloud._cloud_error_body(exc), exc.status)
        return True
