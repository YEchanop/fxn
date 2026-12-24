#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
工具工坊 本地服务器 + B站搜索代理

用法:
    python serve.py            # 默认 8000 端口
    python serve.py 30461      # 指定端口

为什么需要它:
    浏览器直接请求 B站搜索 API 会被 CORS 拦截；B站还要求请求头带
    `Referer: https://search.bilibili.com/` 并做了 wbi 签名反爬，
    这些在浏览器里都无法伪造/计算稳定。因此由本服务器代为请求，
    前端走同源 /api/bili/search 即可直接拿到搜索结果。

若用其它静态服务器（python -m http.server / Live Server），
页面仍可打开，但 B站关键词搜索会退化为「跳转 B站搜索」提示。
"""
import ast
import base64
import hashlib
import html
import io
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    import qrcode as _qr_lib
    from qrcode.image import svg as _qr_svg
except ImportError:
    _qr_lib = None
    _qr_svg = None

import cloud
import im

ROOT = os.path.dirname(os.path.abspath(__file__))

# ---------------- 本地图床 ----------------
IMG_DIR = os.path.join(ROOT, "data", "images")
IMG_EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}
IMG_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}
IMG_FORMAT_HINT = "仅支持 jpg / png / gif / webp / bmp 格式的图片"


def image_ext(content_type: str, filename: str = "") -> str:
    """根据 MIME 或文件名推断图片扩展名；不支持的格式返回空字符串。"""
    ct = str(content_type or "").split(";", 1)[0].strip().lower()
    if ct in IMG_MIME_EXT:
        return IMG_MIME_EXT[ct]
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext in IMG_EXT_MIME:
        return ".jpg" if ext == ".jpeg" else ext
    return ""


def save_image(data: bytes, filename: str = "", content_type: str = "") -> str:
    """保存图片到本地图床，返回生成的文件名；格式不支持或内容为空时抛 ValueError。"""
    if not data:
        raise ValueError("图片内容为空")
    ext = image_ext(content_type, filename)
    if not ext:
        raise ValueError(IMG_FORMAT_HINT)
    os.makedirs(IMG_DIR, exist_ok=True)
    name = uuid.uuid4().hex + ext
    with open(os.path.join(IMG_DIR, name), "wb") as fh:
        fh.write(data)
    return name


def upload_file_path(name: str):
    """把访问路径还原为图片文件路径；非法名称或格式返回 None（防止目录穿越）。"""
    safe = os.path.basename(str(name or "").replace("\\", "/"))
    if not safe or safe.startswith("."):
        return None
    ext = os.path.splitext(safe)[1].lower()
    if ext not in IMG_EXT_MIME:
        return None
    return os.path.join(IMG_DIR, safe)


def build_share_links(path: str, port: int, lan_ip: str, public_base: str = "") -> dict:
    """生成图片的可分享链接（局域网 / 本机 / 公网）。"""
    p = path if path.startswith("/") else "/" + path
    base = str(public_base or "").strip().rstrip("/")
    return {
        "path": p,
        "url": "http://%s:%d%s" % (lan_ip, int(port), p),
        "local": "http://127.0.0.1:%d%s" % (int(port), p),
        "public": (base + p) if base else "",
    }


def request_origin(h) -> str:
    """按当前请求的 Host 生成访问源，兼容 nyat 等隧道 / 反向代理；本机访问返回空串。"""
    try:
        host = str(h.headers.get("Host") or "").strip()
    except Exception:
        return ""
    if not host or not re.match(r"^[A-Za-z0-9.\-\[\]:_]+$", host):
        return ""
    if host.startswith("127.0.0.1") or host.startswith("localhost"):
        return ""  # 本机访问时仍给出局域网/公网链接，便于手机打开
    proto = str(h.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
    if proto not in ("http", "https"):
        proto = "http"
    return proto + "://" + host


def image_share_info(h, name: str) -> dict:
    info = cloud.access_info(h)
    links = build_share_links(
        "/uploads/" + name, info["port"], "127.0.0.1", info.get("public", "")
    )
    lan = str(info.get("lan") or "").rstrip("/")
    if lan:
        links["url"] = lan + links["path"]
    origin = request_origin(h)
    links["here"] = (origin + links["path"]) if origin else ""
    return links


def list_images(limit: int = 200) -> list:
    """列出图床中已上传的图片（按上传时间倒序）。"""
    if not os.path.isdir(IMG_DIR):
        return []
    items = []
    for name in os.listdir(IMG_DIR):
        real = upload_file_path(name)
        if not real or not os.path.isfile(real):
            continue
        try:
            st = os.stat(real)
        except OSError:
            continue
        items.append({
            "name": os.path.basename(real),
            "size": st.st_size,
            "uploadedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime)),
            "mtime": st.st_mtime,
        })
    items.sort(key=lambda it: it["mtime"], reverse=True)
    return items[:limit]


def delete_image(name: str) -> bool:
    """删除一张图片；文件不存在或名称非法返回 False。"""
    real = upload_file_path(name)
    if not real or not os.path.isfile(real):
        return False
    try:
        os.remove(real)
    except OSError:
        return False
    return True



UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# wbi 混淆表（B站前端固定常量）
MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

_bili_keys = {"mixin": "", "ts": 0.0}
_cache = {}  # (keyword, page) -> (timestamp, data)
CACHE_TTL = 120
LAST_CALL = {"ts": 0.0}
MIN_INTERVAL = 0.35


def _http_json(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _refresh_mixin_key():
    """从 nav 接口取 wbi_img/sub_url，算出 32 位 mixin key"""
    try:
        # 增加更多请求头以提高成功率
        headers = {
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        data = _http_json("https://api.bilibili.com/x/web-interface/nav", headers)
        
        # wbi 签名允许匿名使用；code=-101 只表示未登录，不影响搜索
        wbi = (data.get("data") or {}).get("wbi_img") or {}
        img = wbi.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
        sub = wbi.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
        
        if not img or not sub:
            # 尝试备用方式：直接从 URL 提取（某些情况下返回完整 URL）
            img_url = wbi.get("img_url", "")
            sub_url = wbi.get("sub_url", "")
            if img_url and sub_url:
                img = img_url.rsplit("/", 1)[-1].split(".")[0]
                sub = sub_url.rsplit("/", 1)[-1].split(".")[0]
            
            if not img or not sub:
                raise RuntimeError("wbi key 获取失败：API 未返回 wbi_img 字段")
        
        orig = img + sub
        key = "".join(orig[i] for i in MIXIN_TAB)[:32]
        _bili_keys["mixin"] = key
        _bili_keys["ts"] = time.time()
        print(f"[bili] wbi key 刷新成功 ({len(key)} chars)")
        return key
    except Exception as e:
        print(f"[bili] wbi key 刷新失败：{e}")
        raise


def _mixin_key():
    # 30 分钟内复用
    if _bili_keys["mixin"] and time.time() - _bili_keys["ts"] < 1800:
        return _bili_keys["mixin"]
    return _refresh_mixin_key()


def _sign(params, mixin):
    params = dict(params)
    params["wts"] = int(time.time())
    items = sorted(params.items())
    clean = []
    for k, v in items:
        v = str(v)
        v = "".join(c for c in v if c not in "!'()*")
        clean.append((k, v))
    query = urllib.parse.urlencode(clean)
    params["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
    return urllib.parse.urlencode(sorted(params.items()))


def bili_search(keyword, page=1):
    cache_key = (keyword, page)
    hit = _cache.get(cache_key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]

    last_err = None
    for attempt in range(5):
        # 简易节流，避免打太快
        wait = MIN_INTERVAL - (time.time() - LAST_CALL["ts"])
        if wait > 0:
            time.sleep(wait)
        try:
            mixin = _mixin_key()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(0.5)
            continue

        query = _sign(
            {"search_type": "video", "keyword": keyword, "page": page}, mixin
        )
        url = "https://api.bilibili.com/x/web-interface/wbi/search/type?" + query
        headers = {
            "User-Agent": UA,
            "Referer": "https://search.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        try:
            LAST_CALL["ts"] = time.time()
            data = _http_json(url, headers)
            if data.get("code") == 0:
                _cache[cache_key] = (time.time(), data)
                return data
            last_err = RuntimeError(data.get("message") or ("code %s" % data.get("code")))
            # code != 0（如 -412）→ 刷新 key 再试
            print(f"[bili] 搜索返回 code={data.get('code')}, 尝试刷新 wbi key...")
            _refresh_mixin_key()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            # 412 常见于 wbi key 过期/风控，刷新后重试
            try:
                _refresh_mixin_key()
            except Exception:
                pass
        time.sleep(0.25 + attempt * 0.25)

    # 提供更有意义的错误信息
    err_msg = str(last_err) if last_err else "unknown error"
    if "wbi" in err_msg.lower() or "key" in err_msg.lower():
        raise RuntimeError(f"B 站搜索暂时不可用：wbi 签名获取失败。可能是 B 站 API 变更或风控。请确认 serve.py 正常启动，稍后再试。直接使用 BV 号播放不受影响。")
    raise RuntimeError(err_msg)


METING_SEARCH = "https://api.i-meto.com/meting/api?server=%s&type=search&id=%s"
METING_SONG = "https://api.i-meto.com/meting/api?server=%s&type=song&id=%s"
_meting_cache = {}

KUWO_SEARCH = (
    "http://search.kuwo.cn/r.s?all=%s&ft=music&itemset=web_2013&client=kt"
    "&pn=0&rn=%d&rformat=json&encoding=utf8"
)
KUWO_PLAY = "http://antiserver.kuwo.cn/anti.s?type=convert_url&format=mp3&response=url&rid=%s"

MIGU_SEARCH = "https://app.c.nf.migu.cn/bmw/search/song/v1.0"
MIGU_LISTEN = "https://app.c.vip.migu.cn/MIGUM3.0/strategy/pc/listen/v1.0"
MIGU_IMG_BASE = "https://d.musicapp.migu.cn"
MIGU_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://music.migu.cn/",
    "Channel": "014X031",
    "Accept": "application/json, text/plain, */*",
}

# ---------- 汽水音乐（需要用户自己的登录 Cookie） ----------
QISHUI_API = "https://api.qishui.com"
QISHUI_UA = "LunaPC/3.5.2(412998333)"
QISHUI_DEVICE_ID = "3753066532709850"
QISHUI_IID = "3753066532713946"
QISHUI_COOKIE_FILE = os.path.join(ROOT, "qishui_cookie.txt")
QISHUI_PASSPORT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
QISHUI_SESSION_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard")
_qishui = {"cookie": ""}
_qishui_qr = {}
_qishui_qr_latest = {"result": None}
_qishui_qr_lock = threading.Lock()
_qishui_sms_ticket = {}


def _kuwo_clean(s):
    if s is None:
        return ""
    s = str(s)
    s = s.replace("&nbsp;", " ")
    s = s.replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
    # 解码字面量 \uXXXX / \\uXXXX
    s = re.sub(r"\\+u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
    return s.strip()


def kuwo_search(keyword, limit=20):
    """酷我遗留搜索接口 → 归一化为 i-meto 结构（含自定义 stream）"""
    url = KUWO_SEARCH % (urllib.parse.quote(keyword), limit)
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "http://www.kuwo.cn/"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8-sig", "ignore").strip()
    if raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1]
    try:
        data = json.loads(raw)
    except Exception:
        data = ast.literal_eval(raw)
    out = []
    for it in data.get("abslist", []) or []:
        rid = it.get("MUSICRID") or ""
        if not rid:
            continue
        try:
            dur = int(str(it.get("DURATION") or "0"))
        except ValueError:
            dur = 0
        out.append(
            {
                "title": _kuwo_clean(it.get("SONGNAME")),
                "author": _kuwo_clean(it.get("ARTIST")),
                "songId": rid,
                "stream": "/api/kuwo/play?rid=" + urllib.parse.quote(rid),
                "duration": dur,
                "pic": "",
            }
        )
    return out


def kuwo_play_url(rid, fmt="mp3"):
    """解析酷我歌曲真实音频地址；fmt=mp3 / flac（无损，可能不存在）"""
    url = KUWO_PLAY % urllib.parse.quote(rid)
    if fmt and fmt != "mp3":
        url = url.replace("format=mp3", "format=" + urllib.parse.quote(fmt))
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "http://www.kuwo.cn/"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        text = resp.read().decode("utf-8", "ignore").strip()
    if not text.startswith("http"):
        raise RuntimeError("无法解析播放地址: " + text[:80])
    return text


def migu_search(keyword, limit=20):
    """咪咕搜索 → 归一化为 i-meto 结构（含自定义 stream）"""
    url = MIGU_SEARCH + "?" + urllib.parse.urlencode({"pageNo": 1, "text": keyword})
    data = _http_json(url, MIGU_HEADERS)
    items = (data.get("data") or {}).get("items") or []
    out = []
    for it in items[:limit]:
        song = it.get("song") or it
        cid = song.get("contentId") or ""
        if not cid:
            continue
        singers = song.get("singerList") or []
        author = "、".join(s.get("name", "") for s in singers if s.get("name"))
        img = song.get("img1") or ""
        if img and not img.startswith("http"):
            img = MIGU_IMG_BASE + img
        try:
            dur = int(song.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        stream = "/api/migu/play?contentId=%s&copyrightId=%s&resourceType=%s" % (
            urllib.parse.quote(cid),
            urllib.parse.quote(str(song.get("copyrightId") or "")),
            urllib.parse.quote(str(song.get("resourceType") or "2")),
        )
        out.append(
            {
                "title": song.get("songName") or "",
                "author": author,
                "songId": cid,
                "stream": stream,
                "duration": dur,
                "pic": img,
            }
        )
    return out


def migu_play_url(content_id, copyright_id, resource_type="2", tone="PQ"):
    """解析咪咕歌曲真实音频地址（带时效签名，需每次实时获取）
    tone: PQ=标准 HQ=高清 SQ=无损"""
    url = MIGU_LISTEN + "?" + urllib.parse.urlencode(
        {
            "contentId": content_id,
            "copyrightId": copyright_id,
            "resourceType": resource_type or "2",
            "toneFlag": tone or "PQ",
        }
    )
    data = _http_json(url, MIGU_HEADERS)
    real = ((data.get("data") or {}).get("url") or "").strip()
    if not real.startswith("http"):
        raise RuntimeError("无法解析播放地址: " + (data.get("info") or "无可用地址"))
    return real


def _qishui_load_cookie():
    try:
        with open(QISHUI_COOKIE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def qishui_set_cookie(cookie):
    cookie = (cookie or "").strip()
    _qishui["cookie"] = cookie
    try:
        with open(QISHUI_COOKIE_FILE, "w", encoding="utf-8") as f:
            f.write(cookie)
    except OSError:
        pass
    _meting_cache.clear()


def qishui_status():
    c = _qishui["cookie"]
    return {"configured": bool(c), "length": len(c)}


def _qishui_cookie_header(jar):
    return "; ".join("%s=%s" % (k, jar[k]) for k in sorted(jar) if k and jar[k])


def _qishui_has_session(jar):
    return any(jar.get(k) for k in QISHUI_SESSION_KEYS)


def _qishui_passport_query(kind):
    params = {
        "passport_jssdk_version": "2.4.13",
        "passport_jssdk_type": "normal",
        "is_from_ttaccountsdk": "1",
        "aid": "386088",
    }
    if kind == "create":
        params["next"] = QISHUI_API
    return urllib.parse.urlencode(params)


def _qishui_passport_headers(cookie=""):
    headers = {
        "User-Agent": QISHUI_PASSPORT_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://www.qishui.com",
        "Referer": "https://www.qishui.com/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
        "X-Tt-Passport-Trace-Id": uuid.uuid4().hex[:8],
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _qishui_passport_request(url, body=None, cookie=""):
    data = body.encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers=_qishui_passport_headers(cookie),
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
        set_cookies = resp.headers.get_all("Set-Cookie") or []
    jar = {}
    for line in set_cookies:
        pair = line.split(";", 1)[0].strip()
        if "=" in pair:
            key, value = pair.split("=", 1)
            if key:
                jar[key] = value
    try:
        return json.loads(raw), jar
    except ValueError:
        raise RuntimeError("汽水登录接口返回异常：" + raw[:160])


def qishui_qr_create(force=False):
    """创建或复用汽水二维码，避免页面重开/频繁刷新触发上游限流。"""
    now = time.time()
    cached = None
    with _qishui_qr_lock:
        for old_token, state in list(_qishui_qr.items()):
            if now - state["created"] > 600:
                _qishui_qr.pop(old_token, None)
        result = _qishui_qr_latest["result"]
        if result:
            state = _qishui_qr.get(result.get("token") or "")
            if state and now < state["expire_time"] - 5 and state["status"] != "failed":
                cached = dict(result)
                cached["reused"] = True
                # 20 秒内的重复刷新直接复用，不请求上游。
                if not force or now - state["created"] < 20:
                    return cached

    url = QISHUI_API + "/passport/web/get_qrcode/?" + _qishui_passport_query("create")
    try:
        payload, jar = _qishui_passport_request(url)
        data = payload.get("data") or payload
        token = str(data.get("token") or "")
        if not token:
            raise RuntimeError("汽水未返回二维码：" + str(payload.get("message") or "未知错误"))
    except Exception:
        if cached:
            return cached
        raise

    # 汽水 App 识别的是 PC 客户端专用扫码链接，不是 Passport 返回的通用二维码。
    qrcode = ""
    if _qr_lib:
        scan_url = "https://bff-pc.qishui.com/light/invoke/scan_login?" + urllib.parse.urlencode(
            {"token": token, "os": "Windows", "computer_name": "ToolStudio"}
        )
        qr = _qr_lib.QRCode(error_correction=_qr_lib.ERROR_CORRECT_M, box_size=8, border=2)
        qr.add_data(scan_url)
        qr.make(fit=True)
        image = qr.make_image(image_factory=_qr_svg.SvgPathImage)
        buffer = io.BytesIO()
        image.save(buffer)
        qrcode = "data:image/svg+xml;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    if not qrcode:
        # 未安装 qrcode 时保留官方通用码作为降级；安装 qrcode 可获得最佳兼容性。
        qrcode = str(data.get("qrcode") or "")
        if qrcode and not qrcode.startswith(("data:", "http://", "https://")):
            qrcode = "data:image/png;base64," + qrcode
    if not qrcode:
        if cached:
            return cached
        raise RuntimeError("汽水未返回可用二维码")
    expire_time = data.get("expire_time")
    result = {
        "token": token,
        "qrcode": qrcode,
        "qrcodeIndexUrl": data.get("qrcode_index_url") or "",
        "expireTime": expire_time,
    }
    with _qishui_qr_lock:
        _qishui_qr[token] = {
            "cookies": jar,
            "created": now,
            "expire_time": float(expire_time or now + 300),
            "last_poll": 0.0,
            "backoff_until": 0.0,
            "status": "waiting",
            "phone_confirmed": False,
            "message": "请使用汽水音乐 App 扫码",
        }
        _qishui_qr_latest["result"] = dict(result)
    return result


def _qishui_qr_success(token, jar):
    qishui_set_cookie(_qishui_cookie_header(jar))
    with _qishui_qr_lock:
        _qishui_qr.pop(token, None)
        latest = _qishui_qr_latest["result"] or {}
        if latest.get("token") == token:
            _qishui_qr_latest["result"] = None
    result = {"status": "confirmed", "message": "登录成功，可以搜索汽水音乐了"}
    result.update(qishui_status())
    return result


def qishui_qr_poll(token):
    """轮询扫码状态；确认后保存服务端下发的登录 Cookie。"""
    now = time.time()
    with _qishui_qr_lock:
        state = _qishui_qr.get(token)
        if not state:
            return {"status": "expired", "message": "二维码不存在或已过期，请刷新"}
        if now > state["expire_time"]:
            _qishui_qr.pop(token, None)
            return {"status": "expired", "message": "二维码已过期，请刷新"}
        if state["backoff_until"] > now:
            wait_sec = int((state["backoff_until"] - now) + 0.999)
            return {
                "status": "scanned" if state["phone_confirmed"] else state["status"],
                "message": "接口限流，约 %d 秒后自动继续…" % wait_sec,
            }
        if state["last_poll"] and now - state["last_poll"] < 3.5:
            return {"status": state["status"], "message": state["message"]}
        state["last_poll"] = now
        pending = dict(state["cookies"])
        cookie = _qishui_cookie_header(pending)

    query = _qishui_passport_query("check")
    body = urllib.parse.urlencode(
        {
            "need_logo": "false",
            "need_short_url": "false",
            "is_frontier": "true",
            "token": token,
            "is_new_login": "1",
            "next": QISHUI_API,
        }
    )
    payload, next_jar = _qishui_passport_request(
        QISHUI_API + "/passport/web/check_qrconnect/?" + query, body, cookie
    )
    data = payload.get("data") or {}
    pending.update(next_jar)
    for key in QISHUI_SESSION_KEYS:
        value = data.get(key) or payload.get(key)
        if isinstance(value, str) and value:
            pending[key] = value
    if _qishui_has_session(pending):
        return _qishui_qr_success(token, pending)

    raw_status = str(data.get("status") or "").lower()
    try:
        error_code = int(data.get("error_code") or payload.get("error_code") or 0)
    except (TypeError, ValueError):
        error_code = 0
    account_flow = str(data.get("account_flow") or "").lower()
    desc = str(data.get("description") or payload.get("description") or "")

    with _qishui_qr_lock:
        state = _qishui_qr.get(token)
        if not state:
            return {"status": "expired", "message": "二维码已失效，请刷新"}
        state["cookies"] = pending

        if error_code == 7 or "太频繁" in desc or "稍后再试" in desc:
            state["backoff_until"] = time.time() + 55
            state["message"] = "接口限流，请保持页面打开，稍后自动继续…"
            return {
                "status": "scanned" if state["phone_confirmed"] else "waiting",
                "message": state["message"],
            }
        if account_flow == "verify" or error_code == 2046:
            state["phone_confirmed"] = True
            state["status"] = "scanned"
            state["message"] = desc or "扫码后需要短信验证，可改用 Cookie 导入"
            return {"status": "scanned", "message": state["message"]}
        if raw_status == "scanned" or "scan" in raw_status:
            state["status"] = "scanned"
            state["message"] = "已扫码，请在手机上确认"
            return {"status": "scanned", "message": state["message"]}
        if raw_status == "confirmed" or "confirm" in raw_status:
            state["phone_confirmed"] = True
            state["status"] = "scanned"
            state["message"] = "手机已确认，正在等待登录态下发…"
            state["backoff_until"] = time.time() + 2.5
        elif raw_status == "expired" or "expir" in raw_status or "timeout" in raw_status or error_code == 5:
            _qishui_qr.pop(token, None)
            return {"status": "expired", "message": desc or "二维码已过期，请刷新"}
        elif raw_status in ("error", "failed"):
            state["status"] = "failed"
            state["message"] = desc or "登录失败，请刷新二维码重试"
            return {"status": "failed", "message": state["message"]}
        else:
            if raw_status != "confirmed" and "confirm" not in raw_status:
                state["status"] = "waiting"
                state["message"] = desc or "等待扫码…"
                return {"status": "waiting", "message": state["message"]}

    # 某些流程需要再访问一次 redirect_url 才会下发 session Cookie。
    redirect = str(data.get("redirect_url") or data.get("redirect") or "").strip()
    if redirect.startswith(("http://", "https://")):
        try:
            _, redirect_jar = _qishui_passport_request(redirect, cookie=_qishui_cookie_header(pending))
            pending.update(redirect_jar)
            if _qishui_has_session(pending):
                return _qishui_qr_success(token, pending)
        except Exception:  # noqa: BLE001
            pass
    with _qishui_qr_lock:
        state = _qishui_qr.get(token)
        if state:
            state["cookies"] = pending
    return {"status": "scanned", "message": "手机已确认，正在等待登录态下发…"}


def _qishui_sms_query():
    # 每次请求生成新的 device_id / iid，避免设备维度的限流
    import time as _t
    did = str(int(_t.time() * 1e9) % 9999999999999999)
    iid = str(int(_t.time() * 1e9) % 8888888888888888)
    params = {
        "aid": "386088",
        "app_name": "luna_pc",
        "device_platform": "windows",
        "device_type": "Windows",
        "device_id": did,
        "iid": iid,
        "channel": "official",
        "version_code": "30050200",
        "version_name": "3.5.2",
        "region": "cn",
        "geo_region": "cn",
        "os_region": "cn",
        "ac": "wifi",
        "passport_jssdk_version": "2.4.13",
        "passport_jssdk_type": "normal",
        "is_from_ttaccountsdk": "1",
    }
    return urllib.parse.urlencode(params)


def _qishui_sms_request(path, body):
    url = QISHUI_API + path + "?" + _qishui_sms_query()
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={
            "User-Agent": QISHUI_UA,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://www.qishui.com",
            "Referer": "https://www.qishui.com/",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", "ignore")
        set_cookies = resp.headers.get_all("Set-Cookie") or []
    jar = {}
    for line in set_cookies:
        pair = line.split(";", 1)[0].strip()
        if "=" in pair:
            key, value = pair.split("=", 1)
            if key:
                jar[key] = value
    try:
        payload = json.loads(raw)
    except ValueError:
        raise RuntimeError("汽水登录接口返回异常：" + raw[:160])
    return payload, jar


def _qishui_check_mobile(mobile):
    mobile = re.sub(r"\D", "", mobile or "")
    if len(mobile) != 11 or not mobile.startswith("1"):
        raise RuntimeError("请输入 11 位中国大陆手机号")
    return mobile


def qishui_sms_send(mobile):
    """向汽水账号手机号发送短信验证码。"""
    mobile = _qishui_check_mobile(mobile)
    body = urllib.parse.urlencode(
        {"mobile": mobile, "type": "24", "mix_mode": "mobile"}
    )
    payload, _jar = _qishui_sms_request("/passport/web/send_code/", body)
    data = payload.get("data") or {}
    try:
        err = int(data.get("error_code") or payload.get("error_code") or 0)
    except (TypeError, ValueError):
        err = 0
    if err:
        desc = data.get("description") or payload.get("description") or "验证码发送失败"
        if err in (7, 2156):
            desc = "汽水限流了，请换手机热点或等 2 分钟后再试"
        raise RuntimeError("%s（%d）" % (desc, err))
    ticket = data.get("mobile_ticket") or payload.get("mobile_ticket")
    if ticket:
        _qishui_sms_ticket[mobile] = ticket
    return {"ok": True, "message": "验证码已发送，请查看手机短信"}


def qishui_sms_login(mobile, code):
    """手机号 + 短信验证码登录，成功后保存登录态。"""
    mobile = _qishui_check_mobile(mobile)
    code = re.sub(r"\D", "", code or "")
    if not 4 <= len(code) <= 8:
        raise RuntimeError("请输入短信验证码")
    params = {"mobile": mobile, "code": code, "mix_mode": "mobile"}
    ticket = _qishui_sms_ticket.get(mobile)
    if ticket:
        params["mobile_ticket"] = ticket
    payload, jar = _qishui_sms_request(
        "/passport/web/sms_login/", urllib.parse.urlencode(params)
    )
    data = payload.get("data") or {}
    merged = dict(jar)
    for key in QISHUI_SESSION_KEYS:
        value = data.get(key) or payload.get(key)
        if isinstance(value, str) and value:
            merged[key] = value
    if not _qishui_has_session(merged):
        try:
            err = int(data.get("error_code") or payload.get("error_code") or 0)
        except (TypeError, ValueError):
            err = 0
        desc = data.get("description") or payload.get("description") or "登录失败"
        if err:
            desc = "%s（%d）" % (desc, err)
        raise RuntimeError(desc)
    qishui_set_cookie(_qishui_cookie_header(merged))
    _qishui_sms_ticket.pop(mobile, None)
    result = {"ok": True, "message": "登录成功"}
    result.update(qishui_status())
    return result


def _qishui_headers():
    cookie = _qishui["cookie"]
    if not cookie:
        raise RuntimeError("汽水尚未登录：请在「音源管理」中扫码登录或粘贴 Cookie")
    return {
        "User-Agent": QISHUI_UA,
        "Accept": "application/json, text/plain, */*",
        "Cookie": cookie,
    }


def _qishui_query(extra=None):
    params = {
        "aid": "386088",
        "app_name": "luna_pc",
        "region": "cn",
        "geo_region": "cn",
        "os_region": "cn",
        "sim_region": "",
        "device_id": QISHUI_DEVICE_ID,
        "cdid": "",
        "iid": QISHUI_IID,
        "version_name": "3.5.2",
        "version_code": "30050200",
        "channel": "official",
        "build_mode": "master",
        "network_carrier": "",
        "ac": "wifi",
        "tz_name": "Asia/Shanghai",
        "resolution": "",
        "device_platform": "windows",
        "device_type": "Windows",
        "os_version": "Windows 10",
        "fp": QISHUI_DEVICE_ID,
    }
    if extra:
        for k, v in extra.items():
            params[k] = str(v)
    return urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def _http_json_post(url, headers, payload):
    body = json.dumps(payload).encode("utf-8")
    h = dict(headers)
    h["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _qishui_cover(uc):
    if not isinstance(uc, dict):
        return ""
    urls = uc.get("urls") or []
    first = urls[0] if urls else ""
    uri = uc.get("uri") or ""
    if first and uri and uri not in first:
        return first + uri
    return first or uri


def qishui_search(keyword, limit=20):
    """汽水音乐搜索（需登录 Cookie）→ i-meto 结构"""
    headers = _qishui_headers()
    qs = _qishui_query(
        {
            "q": keyword,
            "cursor": "0",
            "search_id": str(uuid.uuid4()),
            "search_method": "input",
        }
    )
    data = _http_json(QISHUI_API + "/luna/pc/search/all?" + qs, headers)
    groups = (data.get("data") or {}).get("result_groups") or []
    items = []
    for g in groups:
        if str((g or {}).get("id") or "") == "tracks":
            items = g.get("data") or []
            break
    out = []
    for it in items[:limit]:
        tr = ((it or {}).get("entity") or {}).get("track") or (it or {}).get("track") or {}
        tid = tr.get("id") or ""
        if not tid:
            continue
        artists = tr.get("artists") or []
        author = "、".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name"))
        dur = tr.get("duration")
        try:
            dur = float(dur or 0)
        except (TypeError, ValueError):
            dur = 0
        if dur > 10000:
            dur = round(dur / 1000)
        cover = _qishui_cover((tr.get("album") or {}).get("url_cover") or tr.get("url_cover"))
        out.append(
            {
                "title": tr.get("name") or tr.get("title") or "",
                "author": author,
                "songId": str(tid),
                "stream": "/api/qishui/play?trackId=" + urllib.parse.quote(str(tid)),
                "duration": dur,
                "pic": cover,
            }
        )
    return out


def qishui_play_url(track_id):
    """解析汽水歌曲真实播放地址（需登录 Cookie）"""
    headers = _qishui_headers()
    url = QISHUI_API + "/luna/pc/track_v2?" + _qishui_query()
    payload = {
        "media_type": "track",
        "queue_type": "search_one_track",
        "scene_name": "search",
        "track_id": track_id,
    }
    data = _http_json_post(url, headers, payload)
    player = data.get("track_player") or data.get("trackPlayer") or {}

    play_list = []
    vm = player.get("video_model") or player.get("videoModel")
    if isinstance(vm, str) and vm:
        try:
            vm = json.loads(vm)
        except ValueError:
            vm = None
    if isinstance(vm, dict):
        play_list = (
            vm.get("video_list")
            or vm.get("VideoList")
            or ((vm.get("data") or {}).get("play_info_list"))
            or []
        )

    info_url = player.get("url_player_info") or player.get("urlPlayerInfo")
    if not play_list and info_url:
        info = _http_json(str(info_url), {"User-Agent": QISHUI_UA, "Cookie": _qishui["cookie"]})
        play_list = (
            ((info.get("Result") or {}).get("Data") or {}).get("PlayInfoList")
            or info.get("PlayInfoList")
            or []
        )

    plain = []
    for x in play_list:
        if not isinstance(x, dict):
            continue
        main = (
            x.get("MainPlayUrl")
            or x.get("main_play_url")
            or x.get("main_url")
            or x.get("MainUrl")
            or x.get("BackupPlayUrl")
            or ""
        )
        if not main:
            continue
        enc = x.get("encrypt_info") or x.get("EncryptInfo") or {}
        auth = enc.get("spade_a") if isinstance(enc, dict) else ""
        meta = x.get("video_meta") or x.get("VideoMeta") or {}
        try:
            size = int(meta.get("size") or x.get("Size") or 0)
        except (TypeError, ValueError):
            size = 0
        plain.append((0 if auth else 1, size, main))

    if not plain:
        raise RuntimeError("汽水未返回可播放地址（该歌曲可能需要会员）")
    # 优先未加密的流，其次体积最大的
    plain.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return plain[0][2]


def qq_search(keyword, limit=20):
    """QQ 音乐官方搜索接口，返回与 i-meto 兼容的结构。"""
    query = urllib.parse.urlencode({
        "w": keyword, "format": "json", "p": 1, "n": max(1, min(int(limit or 20), 50)),
        "cr": 1, "g_tk": 5381,
    })
    url = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp?" + query
    data = _http_json(url, {
        "User-Agent": UA,
        "Referer": "https://y.qq.com/",
        "Accept": "application/json, text/plain, */*",
    })
    if data.get("code") not in (0, None):
        raise RuntimeError(data.get("message") or "QQ音乐搜索失败")
    song = ((data.get("data") or {}).get("song") or {})
    out = []
    for it in (song.get("list") or [])[:limit]:
        mid = str(it.get("songmid") or "").strip()
        if not mid:
            continue
        singers = it.get("singer") or []
        author = "、".join(str(s.get("name") or "") for s in singers if s.get("name"))
        album_mid = str(it.get("albummid") or "")
        pic = ("https://y.gtimg.cn/music/photo_new/T002R300x300M000%s.jpg" % album_mid) if album_mid else ""
        out.append({
            "title": str(it.get("songname") or "").strip(),
            "author": author,
            "album": str(it.get("albumname") or ""),
            "songId": mid,
            "stream": "/api/qq/play?mid=" + urllib.parse.quote(mid),
            "duration": int(it.get("interval") or 0),
            "pic": pic,
        })
    return out


_qq_play_cache = {}


def qq_play_url(song_mid, quality="standard"):
    """通过 QQ 音乐 vkey 接口解析可播放地址；会员/无版权歌曲给出明确错误。"""
    song_mid = str(song_mid or "").strip()
    if not re.match(r"^[A-Za-z0-9]{6,32}$", song_mid):
        raise RuntimeError("QQ 歌曲 ID 无效")
    cache_key = (song_mid, quality)
    hit = _qq_play_cache.get(cache_key)
    if hit and time.time() - hit[0] < 1200:
        return hit[1]
    candidates = {
        "lossless": ["F000%s.flac", "M800%s.mp3", "M500%s.mp3", "C400%s.m4a"],
        "high": ["M800%s.mp3", "M500%s.mp3", "C400%s.m4a"],
    }.get(quality, ["M500%s.mp3", "C400%s.m4a"])
    last_result = ""
    for pattern in candidates:
        filename = pattern % song_mid
        payload = {
            "req_0": {
                "module": "vkey.GetVkeyServer",
                "method": "CgiGetVkey",
                "param": {
                    "guid": "10000", "songmid": [song_mid], "filename": [filename],
                    "songtype": [0], "uin": "0", "loginflag": 1, "platform": "20",
                },
            },
            "comm": {"uin": 0, "format": "json", "ct": 24, "cv": 0},
        }
        try:
            req = urllib.request.Request(
                "https://u.y.qq.com/cgi-bin/musicu.fcg",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "User-Agent": UA, "Content-Type": "application/json",
                    "Referer": "https://y.qq.com/",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            info = (((data.get("req_0") or {}).get("data") or {}).get("midurlinfo") or [{}])[0]
            purl = str(info.get("purl") or "")
            if purl:
                real = "https://dl.stream.qqmusic.qq.com/" + purl.lstrip("/")
                _qq_play_cache[cache_key] = (time.time(), real)
                return real
            last_result = str(info.get("result") or "")
        except Exception as exc:  # noqa: BLE001
            last_result = str(exc)
    if last_result == "104003":
        raise RuntimeError("该歌曲需要 QQ 音乐会员或暂无播放版权，请选择其它版本或切换音源")
    raise RuntimeError("暂时无法解析 QQ 音乐播放地址，请切换其它版本或音源")


def meting_search(server, keyword):
    """代理搜索：酷我 / 咪咕 / 汽水 / QQ 走自建接口，其余走 i-meto（同源，规避浏览器跨域）"""
    cache_key = (server, keyword)
    hit = _meting_cache.get(cache_key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    if server == "kuwo":
        data = kuwo_search(keyword)
    elif server == "tencent":
        data = qq_search(keyword)
    elif server == "migu":
        data = migu_search(keyword)
    elif server == "qishui":
        data = qishui_search(keyword)
    else:
        url = METING_SEARCH % (urllib.parse.quote(server), urllib.parse.quote(keyword))
        data = _http_json(url, {"User-Agent": UA, "Accept": "application/json, text/plain, */*"})
    if isinstance(data, list) and data:
        _meting_cache[cache_key] = (time.time(), data)
    return data


_qishui["cookie"] = _qishui_load_cookie()


def _signed_lyric_text(url, song_id):
    """读取搜索结果附带的签名歌词地址，只允许约定的 Meting 歌词端点。"""
    url = str(url or "").strip()
    if len(url) > 4096:
        raise RuntimeError("歌词地址过长")
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query)
    if (parsed.scheme != "https" or parsed.hostname != "api.i-meto.com"
            or parsed.path != "/meting/api" or query.get("type", [""])[0] != "lrc"):
        raise RuntimeError("歌词地址不受信任")
    linked_id = query.get("id", [""])[0]
    if linked_id and linked_id != str(song_id):
        raise RuntimeError("歌词地址与歌曲不匹配")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/plain, */*"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise RuntimeError("歌词内容过大")
    return raw.decode("utf-8-sig", "replace").strip()


def music_lyrics(server, song_id, lyric_url=""):
    """按音源和歌曲 ID 获取 LRC；网易云、QQ 使用官方接口。"""
    server = str(server or "").strip()
    song_id = str(song_id or "").strip()
    if not re.match(r"^[A-Za-z0-9_.-]{1,256}$", song_id):
        raise RuntimeError("歌曲 ID 无效")
    errors = []
    text = ""
    if server == "netease":
        if not song_id.isdigit():
            raise RuntimeError("网易云歌曲 ID 无效")
        url = "https://music.163.com/api/song/lyric?" + urllib.parse.urlencode({
            "id": song_id, "lv": 1, "kv": 1, "tv": -1,
        })
        try:
            data = _http_json(url, {"User-Agent": UA, "Referer": "https://music.163.com/"})
            text = str((data.get("lrc") or {}).get("lyric") or "").strip()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    elif server == "tencent":
        if not re.match(r"^[A-Za-z0-9]{6,32}$", song_id):
            raise RuntimeError("QQ 歌曲 ID 无效")
        url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urllib.parse.urlencode({
            "songmid": song_id, "format": "json", "nobase64": 1, "g_tk": 5381,
        })
        try:
            data = _http_json(url, {"User-Agent": UA, "Referer": "https://y.qq.com/"})
            text = str(data.get("lyric") or "").strip()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    if text:
        return text
    if lyric_url:
        try:
            return _signed_lyric_text(lyric_url, song_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    if errors:
        raise RuntimeError("歌词服务暂时不可用：" + str(errors[-1]))
    return ""


def meting_song(server, song_id):
    """按歌曲 id 取详情（用于恢复收藏里丢失元数据的曲目）。"""
    cache_key = ("song", server, song_id)
    hit = _meting_cache.get(cache_key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    url = METING_SONG % (urllib.parse.quote(server), urllib.parse.quote(song_id))
    data = _http_json(url, {"User-Agent": UA, "Accept": "application/json, text/plain, */*"})
    if isinstance(data, list) and data:
        _meting_cache[cache_key] = (time.time(), data)
    return data


# ---------- 音频下载代理（音质映射 + Range 续传 + 流式转发） ----------
DL_QUALITY_TONES = {
    "standard": ["PQ"],
    "high": ["HQ", "PQ"],
    "lossless": ["SQ", "HQ", "PQ"],
}
DL_TONE_LABEL = {"PQ": "标准", "HQ": "高清", "SQ": "无损"}


def resolve_download_url(raw_url, quality):
    """把前端传入的下载地址解析为真实音频地址。

    返回 (url, note)：note 为音质降级/不支持选择音质时的友好提示。
    raw_url 支持本站播放端点（/api/kuwo/play 等）或直接 http(s) 直链。
    """
    note = ""
    if raw_url.startswith("/api/"):
        p = urllib.parse.urlparse(raw_url)
        q = urllib.parse.parse_qs(p.query)
        if p.path == "/api/kuwo/play":
            rid = q.get("rid", [""])[0]
            if not rid:
                raise RuntimeError("缺少酷我歌曲 rid")
            if quality == "lossless":
                try:
                    return kuwo_play_url(rid, "flac"), note
                except Exception:
                    return kuwo_play_url(rid, "mp3"), "该歌曲没有无损资源，已改用标准音质下载"
            return kuwo_play_url(rid, "mp3"), note
        if p.path == "/api/qq/play":
            mid = q.get("mid", [""])[0]
            if not mid:
                raise RuntimeError("缺少 QQ 歌曲 mid")
            return qq_play_url(mid, quality), note
        if p.path == "/api/migu/play":
            cid = q.get("contentId", [""])[0]
            copyright_id = q.get("copyrightId", [""])[0]
            rtype = q.get("resourceType", ["2"])[0]
            tones = DL_QUALITY_TONES[quality]
            last_err = None
            for i, tone in enumerate(tones):
                try:
                    real = migu_play_url(cid, copyright_id, rtype, tone)
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    continue
                if i > 0:
                    note = "该歌曲没有%s音质，已改用%s音质下载" % (
                        DL_TONE_LABEL[tones[0]], DL_TONE_LABEL[tone])
                return real, note
            raise RuntimeError(str(last_err) if last_err else "咪咕音质解析失败")
        if p.path == "/api/qishui/play":
            track_id = q.get("trackId", [""])[0]
            if quality != "standard":
                note = "汽水音源暂不支持音质选择，已按默认音质下载"
            return qishui_play_url(track_id), note
        raise RuntimeError("不支持的下载来源：" + p.path)
    if not raw_url.startswith(("http://", "https://")):
        raise RuntimeError("无效的下载地址")
    if quality != "standard":
        note = "该音源暂不支持音质选择，已按默认音质下载"
    return raw_url, note


def _extract_audio_url(payload):
    """从 JSON 中尽力找出真实音频地址（部分解析接口会再包一层）"""
    if isinstance(payload, dict):
        for key in ("url", "playUrl", "play_url", "data"):
            value = payload.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
            if isinstance(value, (dict, list)):
                found = _extract_audio_url(value)
                if found:
                    return found
    if isinstance(payload, list):
        for item in payload:
            found = _extract_audio_url(item)
            if found:
                return found
    return ""


def open_audio_stream(url, range_header, depth=0):
    """打开音频流；若上游返回 JSON 则尝试取出真实地址再请求一次。"""
    headers = {"User-Agent": UA}
    if "kuwo" in url:
        headers["Referer"] = "http://www.kuwo.cn/"
    if range_header:
        headers["Range"] = range_header
    req = urllib.request.Request(url, headers=headers)
    resp = urllib.request.urlopen(req, timeout=30)
    ctype = resp.headers.get("Content-Type", "") or ""
    if "json" in ctype and depth < 1:
        with resp:
            raw = resp.read().decode("utf-8", "ignore")
        try:
            real = _extract_audio_url(json.loads(raw))
        except ValueError:
            real = ""
        if real and real != url:
            return open_audio_stream(real, range_header, depth + 1)
        raise RuntimeError("该音源未返回音频数据，请换其它音源或音质重试")
    return resp


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        # 页面本身不缓存，避免改完代码后浏览器仍用旧版 index.html
        path = getattr(self, "path", "").split("?", 1)[0]
        if path.endswith((".html", ".js", ".css")) or path == "/" or path.startswith("/?"):
            self.send_header("Cache-Control", "no-store, must-revalidate")
        super().end_headers()

    def log_message(self, fmt, *args):
        try:
            first = str(args[0]) if args else ""
        except Exception:  # noqa: BLE001
            first = ""
        if "/api/" in first:
            super().log_message(fmt, *args)

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forbidden_page(self, message):
        body = ("<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
                "<title>无权访问 · 工具工坊</title><body style='font-family:system-ui;padding:40px;line-height:1.8'>"
                "<h2>无权访问此页面</h2><p>" + html.escape(str(message or "当前账号没有所需权限")) +
                "</p><a href='/index.html'>返回工具工坊</a></body></html>").encode("utf-8")
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _check_page_access(self, path):
        user = cloud.user_from_handler(self)
        if not user:
            return True
        menu = {"/": "home", "/index.html": "home", "/music.html": "music",
                "/chat.html": "chat", "/payment.html": "images", "/share.html": "share",
                "/admin.html": "admin"}.get(path)
        if not menu:
            return True
        try:
            cloud.require_menu(user, menu)
            if path == "/admin.html" and not (cloud.has_action(user, "sync.manage") or cloud.has_action(user, "permission.manage")):
                raise cloud.CloudError("管理中心需要同步管理或权限管理操作权限", 403)
        except cloud.CloudError as exc:
            self._forbidden_page(str(exc))
            return False
        return True

    def _check_api_access(self, user, kind, key):
        if not user:
            return True
        try:
            if kind == "menu":
                cloud.require_menu(user, key)
            else:
                cloud.require_action(user, key)
        except cloud.CloudError as exc:
            self._send_json(cloud._cloud_error_body(exc), exc.status)
            return False
        return True

    def _serve_share(self, uid):
        uid = "".join(ch for ch in str(uid or "") if ch.isalnum())
        if not uid:
            self._send_json({"ok": False, "message": "not found"}, 404)
            return
        user = cloud.user_from_handler(self)
        if user:
            try:
                cloud.require_menu(user, "share")
            except cloud.CloudError as exc:
                self._forbidden_page(str(exc))
                return
        if not cloud.can_access_public(self, uid):
            self.send_response(403)
            body = "<meta charset='utf-8'><body style='font-family:system-ui;padding:40px'>公共链接已关闭，仅已同步的关联账号可查看。</body>".encode("utf-8")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # 权限校验通过后输出分享页（阅读文章与留言由 share.html 调用 /api/share/<uid> 完成）
        try:
            with open(os.path.join(ROOT, "share.html"), "rb") as fh:
                data = fh.read()
        except OSError:
            self._send_json({"ok": False, "message": "分享页缺失"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_upload(self, name):
        real = upload_file_path(name)
        if not real or not os.path.isfile(real):
            self._send_json({"ok": False, "message": "图片不存在"}, 404)
            return
        # 公共链接规则：优先图片归属账号的专属配置，未配置则保持原有公开访问
        if not cloud.can_access_public(self, cloud.image_owner(name)):
            self._send_json({"ok": False, "message": "公共链接已关闭，仅已同步的关联账号可查看"}, 403)
            return
        try:
            with open(real, "rb") as fh:
                data = fh.read()
        except OSError as exc:  # noqa: BLE001
            self._send_json({"ok": False, "message": "图片读取失败：" + str(exc)}, 500)
            return
        ext = os.path.splitext(real)[1].lower()
        self.send_response(200)
        self.send_header("Content-Type", IMG_EXT_MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/upload":
            user = cloud.user_from_handler(self)
            if not self._check_api_access(user, "action", "image.delete"):
                return
            qs = urllib.parse.parse_qs(parsed.query)
            name = (qs.get("name", [""])[0] or "").strip()
            if not name:
                self._send_json({"ok": False, "message": "缺少图片名称"}, 400)
                return
            if not delete_image(name):
                self._send_json({"ok": False, "message": "图片不存在或无法删除"}, 404)
                return
            self._send_json({"ok": True, "name": os.path.basename(name)}, 200)
            return
        self._send_json({"ok": False, "message": "not found"}, 404)

    def do_POST(self):
        if im.dispatch(self, "POST"):
            return
        if cloud.dispatch(self, "POST"):
            return
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/upload":
            user = cloud.user_from_handler(self)
            if not self._check_api_access(user, "action", "image.upload"):
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                self._send_json({"ok": False, "message": "图片内容为空"}, 400)
                return
            try:
                data = self.rfile.read(length)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "message": "读取上传内容失败：" + str(exc)}, 400)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            name = (qs.get("name", [""])[0] or "").strip()
            if not name:
                name = urllib.parse.unquote(self.headers.get("X-File-Name") or "")
            try:
                stored = save_image(data, name, self.headers.get("Content-Type") or "")
            except ValueError as exc:
                self._send_json({"ok": False, "message": str(exc)}, 400)
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "message": "保存失败：" + str(exc)}, 500)
                return
            payload = {"ok": True, "name": stored}
            user = cloud.user_from_handler(self)
            cloud.set_image_owner(stored, user["id"] if user else "")
            payload.update(image_share_info(self, stored))
            self._send_json(payload, 200)
            return
        if parsed.path == "/api/qishui/qr/new":
            qs = urllib.parse.parse_qs(parsed.query)
            force = qs.get("force", ["0"])[0] == "1"
            try:
                self._send_json(qishui_qr_create(force=force), 200)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
            return
        if parsed.path in ("/api/qishui/sms/send", "/api/qishui/sms/login"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                payload = json.loads(raw or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            try:
                if parsed.path == "/api/qishui/sms/send":
                    self._send_json(qishui_sms_send(payload.get("mobile", "")), 200)
                else:
                    self._send_json(
                        qishui_sms_login(payload.get("mobile", ""), payload.get("code", "")),
                        200,
                    )
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "message": str(exc)}, 400)
            return

        if parsed.path == "/api/qishui/cookie":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                payload = json.loads(raw or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            qishui_set_cookie(payload.get("cookie", ""))
            self._send_json(qishui_status(), 200)
            return
        self._send_json({"code": -1, "message": "not found"}, 404)

    def _handle_music_download(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        raw_url = (qs.get("url", [""])[0] or "").strip()
        quality = (qs.get("quality", ["standard"])[0] or "standard").strip()
        if not raw_url:
            self._send_json({"code": -1, "message": "missing url"}, 400)
            return
        if quality not in DL_QUALITY_TONES:
            self._send_json({"code": -1, "message": "不支持的音质档位：" + quality}, 400)
            return
        try:
            target, note = resolve_download_url(raw_url, quality)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"code": -1, "message": str(exc)}, 502)
            return
        try:
            resp = open_audio_stream(target, self.headers.get("Range"))
        except Exception as exc:  # noqa: BLE001
            self._send_json({"code": -1, "message": "下载失败：" + str(exc)}, 502)
            return
        try:
            with resp:
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.headers.get("Content-Type") or "audio/mpeg")
                length = resp.headers.get("Content-Length")
                if length:
                    self.send_header("Content-Length", length)
                for name in ("Content-Range", "Accept-Ranges"):
                    value = resp.headers.get(name)
                    if value:
                        self.send_header(name, value)
                if note:
                    self.send_header("X-Download-Note", urllib.parse.quote(note))
                self.end_headers()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # 前端暂停/取消会主动断开连接，属于正常情况
            return

    def do_GET(self):
        if im.dispatch(self, "GET"):
            return
        if cloud.dispatch(self, "GET"):
            return
        parsed = urllib.parse.urlparse(self.path)

        if not self._check_page_access(parsed.path):
            return
        if parsed.path.startswith("/share/"):
            self._serve_share(parsed.path[len("/share/"):].strip("/"))
            return

        if parsed.path.startswith("/uploads/"):
            self._serve_upload(parsed.path[len("/uploads/"):])
            return

        if parsed.path == "/api/images":
            user = cloud.user_from_handler(self)
            if not self._check_api_access(user, "menu", "images"):
                return
            images = list_images()
            for item in images:
                item.update(image_share_info(self, item["name"]))
            self._send_json({"ok": True, "images": images}, 200)
            return

        if parsed.path == "/api/bili/search":
            qs = urllib.parse.parse_qs(parsed.query)
            keyword = (qs.get("keyword", [""])[0] or "").strip()
            page = qs.get("page", ["1"])[0]
            if not keyword:
                self._send_json({"code": -1, "message": "missing keyword"}, 400)
                return
            try:
                page = int(page)
            except ValueError:
                page = 1
            try:
                self._send_json(bili_search(keyword, page), 200)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
            return

        if parsed.path == "/api/ping":
            self._send_json({"ok": True, "proxy": True}, 200)
            return

        if parsed.path == "/api/meting/search":
            qs = urllib.parse.parse_qs(parsed.query)
            server = (qs.get("server", [""])[0] or "").strip()
            keyword = (qs.get("keyword", [""])[0] or "").strip()
            if not server or not keyword:
                self._send_json({"code": -1, "message": "missing server/keyword"}, 400)
                return
            try:
                self._send_json(meting_search(server, keyword), 200)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
            return

        if parsed.path == "/api/meting/song":
            qs = urllib.parse.parse_qs(parsed.query)
            server = (qs.get("server", [""])[0] or "").strip()
            song_id = (qs.get("id", [""])[0] or "").strip()
            if not server or not song_id:
                self._send_json({"code": -1, "message": "missing server/id"}, 400)
                return
            try:
                self._send_json(meting_song(server, song_id), 200)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
            return

        if parsed.path == "/api/music/lyrics":
            qs = urllib.parse.parse_qs(parsed.query)
            server = (qs.get("server", [""])[0] or "").strip()
            song_id = (qs.get("id", [""])[0] or "").strip()
            lyric_url = (qs.get("url", [""])[0] or "").strip()
            if not server or not song_id:
                self._send_json({"code": -1, "message": "missing server/id"}, 400)
                return
            try:
                self._send_json({"ok": True, "lrc": music_lyrics(server, song_id, lyric_url)}, 200)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
            return

        if parsed.path == "/api/kuwo/play":
            qs = urllib.parse.parse_qs(parsed.query)
            rid = (qs.get("rid", [""])[0] or "").strip()
            if not rid:
                self._send_json({"code": -1, "message": "missing rid"}, 400)
                return
            try:
                real = kuwo_play_url(rid)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
                return
            self.send_response(302)
            self.send_header("Location", real)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path == "/api/qishui/qr/poll":
            qs = urllib.parse.parse_qs(parsed.query)
            token = (qs.get("token", [""])[0] or "").strip()
            if not token:
                self._send_json({"code": -1, "message": "missing token"}, 400)
                return
            try:
                self._send_json(qishui_qr_poll(token), 200)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
            return

        if parsed.path == "/api/qishui/cookie":
            self._send_json(qishui_status(), 200)
            return

        if parsed.path == "/api/qishui/play":
            qs = urllib.parse.parse_qs(parsed.query)
            track_id = (qs.get("trackId", [""])[0] or "").strip()
            if not track_id:
                self._send_json({"code": -1, "message": "missing trackId"}, 400)
                return
            try:
                real = qishui_play_url(track_id)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
                return
            self.send_response(302)
            self.send_header("Location", real)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path == "/api/qq/play":
            qs = urllib.parse.parse_qs(parsed.query)
            mid = (qs.get("mid", [""])[0] or "").strip()
            if not mid:
                self._send_json({"code": -1, "message": "missing mid"}, 400)
                return
            try:
                real = qq_play_url(mid)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
                return
            self.send_response(302)
            self.send_header("Location", real)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path == "/api/migu/play":
            qs = urllib.parse.parse_qs(parsed.query)
            cid = (qs.get("contentId", [""])[0] or "").strip()
            copyright_id = (qs.get("copyrightId", [""])[0] or "").strip()
            rtype = (qs.get("resourceType", ["2"])[0] or "2").strip()
            if not cid:
                self._send_json({"code": -1, "message": "missing contentId"}, 400)
                return
            try:
                real = migu_play_url(cid, copyright_id, rtype)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"code": -1, "message": str(exc)}, 502)
                return
            self.send_response(302)
            self.send_header("Location", real)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path == "/api/music/download":
            self._handle_music_download(parsed)
            return

        super().do_GET()


def main():
    port = 8000
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    cloud.start_scheduler()  # 自动同步调度器 + 顺序用户 ID 初始化
    print("工具工坊已启动: http://127.0.0.1:%d/index.html" % port)
    print("局域网访问:    http://%s:%d/index.html" % (cloud._lan_ip(), port))
    print("B站搜索代理:   http://127.0.0.1:%d/api/bili/search?keyword=晴天" % port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        server.server_close()


if __name__ == "__main__":
    main()
