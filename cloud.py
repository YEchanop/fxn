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
import secrets
import smtplib
import socket
import threading
import time
import urllib.parse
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
    tmp = path + ".tmp"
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


def _public(user: dict) -> dict:
    return {
        "id": user.get("id"),
        "email": user.get("email") or "",
        "name": user.get("name") or (user.get("email") or "").split("@")[0],
        "created_at": user.get("created_at") or 0,
        "last_login": user.get("last_login") or 0,
        "is_admin": _is_admin(user.get("email")),
    }


def _find(email: str) -> dict | None:
    for u in _accounts_data()["users"]:
        if str(u.get("email") or "").lower() == email:
            return u
    return None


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
        return _public(user) if user else None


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
    """可直接展示给用户的错误。"""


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
        user["last_login"] = now
        _save_accounts()
        token = _new_session(user["id"])
    return _public(user), token, created


# ---------------- 同步 ----------------
def _sync_path(uid: str) -> str:
    safe = "".join(ch for ch in str(uid) if ch.isalnum()) or "anon"
    return os.path.join(CLOUD_DIR, "sync_%s.json" % safe)


def sync_pull(uid: str) -> dict:
    data = _read(_sync_path(uid), {"items": {}})
    items = data.get("items") if isinstance(data, dict) else {}
    return {"ok": True, "items": items if isinstance(items, dict) else {}, "serverTime": time.time()}


def sync_push(uid: str, items: dict) -> dict:
    if not isinstance(items, dict):
        raise CloudError("同步数据格式错误")
    data = _read(_sync_path(uid), {"items": {}})
    store = data.get("items") if isinstance(data, dict) else {}
    if not isinstance(store, dict):
        store = {}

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
    h.wfile.write(body)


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
        _respond(h, data)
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

    if path == "/api/sync":
        user = user_from_handler(h)
        if not user:
            _respond(h, {"ok": False, "message": "未登录"}, 401)
            return True
        try:
            payload = _body(h)
            _respond(h, sync_push(user["id"], payload.get("items") or {}))
        except CloudError as exc:
            _respond(h, {"ok": False, "message": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            _respond(h, {"ok": False, "message": "同步失败：" + str(exc)}, 500)
        return True

    return False
