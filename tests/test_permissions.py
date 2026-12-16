# -*- coding: utf-8 -*-
"""权限管理（RBAC）验证测试：角色规则、接口隔离、页面菜单与同步差异授权。

运行: python -m unittest discover -s tests -v
"""
import base64
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import cloud
import serve

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
OWNER_EMAIL = "3362957458@qq.com"


def _http(method, url, body=None, token=None, raw=None, ctype=None):
    req = urllib.request.Request(url, method=method)
    data = None
    if raw is not None:
        data = raw
        if ctype:
            req.add_header("Content-Type", ctype)
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Cookie", "%s=%s" % (cloud.COOKIE, token))
    try:
        with urllib.request.urlopen(req, data=data, timeout=15) as r:
            content = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        content = e.read()
        status = e.code
    try:
        return status, json.loads(content.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return status, content.decode("utf-8", errors="replace")


class PermissionBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fx_rbac_")
        self.img = tempfile.mkdtemp(prefix="fx_rbac_img_")
        self.old_dir = cloud.CLOUD_DIR
        self.old_img = serve.IMG_DIR
        cloud.CLOUD_DIR = self.tmp
        serve.IMG_DIR = self.img
        cloud._accounts = None
        cloud._jobs = {}
        cloud.FAIL_INJECT = set()
        cloud.JOB_DELAY = 0.0
        os.makedirs(self.tmp, exist_ok=True)
        cloud._load_config()
        self.owner = self._user(OWNER_EMAIL)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        cloud.CLOUD_DIR = self.old_dir
        serve.IMG_DIR = self.old_img
        cloud._accounts = None
        cloud._jobs = {}
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.img, ignore_errors=True)

    def _user(self, email, name=None):
        user = cloud._find(email)
        if not user:
            user = {"id": "u" + email.split("@")[0].replace(".", ""), "email": email,
                    "name": name or email.split("@")[0], "created_at": time.time()}
            cloud._accounts_data()["users"].append(user)
            cloud._save_accounts()
            cloud.ensure_seq()
        return cloud._find(email)

    def _token(self, email):
        return cloud._new_session(self._user(email)["id"])

    def _url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def _seed(self, email, tools, categories=None):
        user = self._user(email)
        items = {"tplStudio.templates.v1": {"v": json.dumps(tools, ensure_ascii=False), "ts": 1000}}
        if categories is not None:
            items["tplStudio.categories.v1"] = {"v": json.dumps(categories, ensure_ascii=False), "ts": 1000}
        cloud._write(cloud._sync_path(user["id"]), {"items": items, "updated_at": time.time()})
        return user

    def _custom_role(self, name, menus, actions):
        state = cloud.save_role({"name": name, "description": "测试角色"})
        role = next(r for r in state["roles"] if r["name"] == name)
        cloud.save_role_rules(role["id"], menus, actions)
        return cloud.get_role(role["id"])


class StorageTests(PermissionBase):
    def test_defaults_and_admin_lock(self):
        data = cloud.load_permissions()
        ids = [r["id"] for r in data["roles"]]
        self.assertEqual(ids.count("admin"), 1)
        self.assertEqual(data["default_role"], "viewer")
        admin = cloud.get_role("admin")
        self.assertTrue(admin["locked"])
        self.assertEqual(admin["menus"], ["*"])
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "permissions.json")))
        # 超级管理员锁定：不可编辑、不可删除
        with self.assertRaises(cloud.CloudError):
            cloud.save_role({"id": "admin", "name": "改个名字"})
        with self.assertRaises(cloud.CloudError):
            cloud.delete_role("admin")
        # 默认角色回退
        viewer = self._user("viewer@qq.com")
        payload = cloud._account_payload(viewer)
        self.assertEqual(payload["role_id"], "viewer")
        self.assertIn("home", payload["menus"])
        self.assertIn("tool.use", payload["actions"])
        # 管理员通配
        admin_payload = cloud._account_payload(self.owner)
        self.assertTrue(admin_payload["is_admin"])
        self.assertEqual(admin_payload["menus"], ["*"])

    def test_role_validation(self):
        state = cloud.save_role({"name": "审阅者", "description": "只读"})
        role = next(r for r in state["roles"] if r["name"] == "审阅者")
        self.assertTrue(role["id"].startswith("r_"))
        with self.assertRaises(cloud.CloudError):
            cloud.save_role({"name": "审阅者"})
        with self.assertRaises(cloud.CloudError):
            cloud.save_role({"name": "   "})
        with self.assertRaises(cloud.CloudError):
            cloud.save_role({"name": "x" * 25})
        with self.assertRaises(cloud.CloudError):
            cloud.save_role_rules(role["id"], ["not-a-menu"], [])
        with self.assertRaises(cloud.CloudError):
            cloud.save_role_rules(role["id"], [], ["not-an-action"])
        # 更新名称
        cloud.save_role({"id": role["id"], "name": "审阅者2"})
        self.assertEqual(cloud.get_role(role["id"])["name"], "审阅者2")

    def test_assign_and_delete_rules(self):
        role = self._custom_role("临时角色", ["home"], ["tool.use"])
        member = self._user("member@qq.com")
        cloud.assign_role(member["id"], role["id"])
        self.assertEqual(cloud._account_payload(cloud._find("member@qq.com"))["role_id"], role["id"])
        # 已分配角色不可删除
        with self.assertRaises(cloud.CloudError):
            cloud.delete_role(role["id"])
        # 取消分配后回退默认角色
        cloud.assign_role(member["id"], "")
        self.assertEqual(cloud._account_payload(cloud._find("member@qq.com"))["role_id"], "viewer")
        cloud.delete_role(role["id"])
        self.assertIsNone(cloud.get_role(role["id"]))
        # 管理员不可重新分配
        with self.assertRaises(cloud.CloudError):
            cloud.assign_role(self.owner["id"], "viewer")
        with self.assertRaises(cloud.CloudError):
            cloud.assign_role(member["id"], "admin")


    def test_delete_account_cleanup(self):
        member = cloud.add_member(self.owner["id"], "del@qq.com")
        token = cloud._new_session(member["id"])
        cloud.assign_role(member["id"], "editor")
        cloud._write(cloud._sync_path(member["id"]), {"items": {"tplStudio.theme": {"v": "dark", "ts": 1}}})
        cloud.set_image_owner("owned.png", member["id"])

        state = cloud.delete_account(member["id"], cloud._account_payload(self.owner))
        self.assertIsNone(cloud._find("del@qq.com"))
        self.assertIsNone(cloud.user_by_token(token), "会话应失效")
        self.assertNotIn(member["id"], state["assignments"])
        self.assertFalse(os.path.exists(cloud._sync_path(member["id"])), "同步数据应删除")
        self.assertNotIn(member["id"], cloud.linked_member_ids(self.owner["id"]))
        self.assertEqual(cloud.image_owner("owned.png"), "", "图片归属应清空但文件保留")

        # 管理员与当前登录账号不可删除
        with self.assertRaises(cloud.CloudError):
            cloud.delete_account(self.owner["id"], cloud._account_payload(self.owner))
        other = self._user("op@qq.com")
        with self.assertRaises(cloud.CloudError):
            cloud.delete_account(other["id"], cloud._account_payload(other))
        with self.assertRaises(cloud.CloudError):
            cloud.delete_account("not-exist", cloud._account_payload(self.owner))


class ApiIsolationTests(PermissionBase):
    def test_permission_and_sync_split(self):
        perm_role = self._custom_role("权限专员", ["admin"], ["permission.manage"])
        sync_role = self._custom_role("同步专员", ["admin"], ["sync.manage"])
        p_user = self._user("perm@qq.com")
        s_user = self._user("sync@qq.com")
        v_user = self._user("plain@qq.com")
        cloud.assign_role(p_user["id"], perm_role["id"])
        cloud.assign_role(s_user["id"], sync_role["id"])

        pt, st_, vt = self._token("perm@qq.com"), self._token("sync@qq.com"), self._token("plain@qq.com")
        status, _ = _http("GET", self._url("/api/admin/permissions"), token=pt)
        self.assertEqual(status, 200)
        self.assertEqual(_http("GET", self._url("/api/admin/overview"), token=pt)[0], 403)
        self.assertEqual(_http("GET", self._url("/api/admin/permissions"), token=st_)[0], 403)
        self.assertEqual(_http("GET", self._url("/api/admin/overview"), token=st_)[0], 200)
        self.assertEqual(_http("GET", self._url("/api/admin/permissions"), token=vt)[0], 403)
        self.assertEqual(_http("GET", self._url("/api/admin/overview"), token=vt)[0], 403)
        self.assertEqual(_http("GET", self._url("/api/admin/overview"))[0], 403)
        # 权限接口返回完整目录
        _, data = _http("GET", self._url("/api/admin/permissions"), token=pt)
        for key in ("roles", "assignments", "users", "menu_catalog", "action_catalog", "default_role", "stats"):
            self.assertIn(key, data)
        # 管理员可保存角色并通过 HTTP 生效
        at = self._token(OWNER_EMAIL)
        status, body = _http("POST", self._url("/api/admin/permissions/role"),
                             {"name": "HTTP角色", "description": ""}, token=at)
        self.assertEqual(status, 200)
        role = next(r for r in body["roles"] if r["name"] == "HTTP角色")
        status, body = _http("POST", self._url("/api/admin/permissions/role-rules"),
                             {"id": role["id"], "menus": ["home", "music"], "actions": ["tool.use"]}, token=at)
        self.assertEqual(status, 200)
        status, body = _http("POST", self._url("/api/admin/permissions/assign"),
                             {"uid": v_user["id"], "role_id": role["id"]}, token=at)
        self.assertEqual(status, 200)
        _, me = _http("GET", self._url("/api/auth/me"), token=vt)
        self.assertEqual(me["user"]["role_id"], role["id"])
        self.assertEqual(sorted(me["user"]["menus"]), ["home", "music"])
        # 角色规则修改后立即生效
        _http("POST", self._url("/api/admin/permissions/role-rules"),
              {"id": role["id"], "menus": ["home"], "actions": ["tool.use", "tool.favorite"]}, token=at)
        _, me = _http("GET", self._url("/api/auth/me"), token=vt)
        self.assertEqual(me["user"]["menus"], ["home"])
        self.assertIn("tool.favorite", me["user"]["actions"])
        # 同步响应携带最新权限
        _, sync = _http("GET", self._url("/api/sync"), token=vt)
        self.assertEqual(sync["user"]["role_id"], role["id"])
        # 删除账号接口需要权限管理权限，成功后账号消失
        self.assertEqual(_http("POST", self._url("/api/admin/permissions/user-delete"),
                               {"uid": v_user["id"]}, token=st_)[0], 403)
        status, body = _http("POST", self._url("/api/admin/permissions/user-delete"),
                             {"uid": v_user["id"]}, token=pt)
        self.assertEqual(status, 200)
        self.assertNotIn(v_user["id"], [u["id"] for u in body["users"]])


class PageMenuTests(PermissionBase):
    def test_page_menu_matrix(self):
        limited = self._custom_role("仅主页", ["home"], ["tool.use"])
        user = self._user("page@qq.com")
        cloud.assign_role(user["id"], limited["id"])
        token = self._token("page@qq.com")

        self.assertEqual(_http("GET", self._url("/index.html"), token=token)[0], 200)
        self.assertEqual(_http("GET", self._url("/music.html"), token=token)[0], 403)
        self.assertEqual(_http("GET", self._url("/payment.html"), token=token)[0], 403)
        self.assertEqual(_http("GET", self._url("/admin.html"), token=token)[0], 403)
        # 匿名访问保持原有逻辑
        self.assertEqual(_http("GET", self._url("/music.html"))[0], 200)
        # 管理页：只有 admin 菜单但无操作权限时仍拒绝
        admin_menu = self._custom_role("只有管理菜单", ["home", "admin"], ["tool.use"])
        cloud.assign_role(user["id"], admin_menu["id"])
        self.assertEqual(_http("GET", self._url("/admin.html"), token=token)[0], 403)
        # 具备同步管理后可进入
        sync_role = self._custom_role("管理入口", ["home", "admin"], ["sync.manage"])
        cloud.assign_role(user["id"], sync_role["id"])
        status, body = _http("GET", self._url("/admin.html"), token=token)
        self.assertEqual(status, 200)
        self.assertIn("权限管理", body)

    def test_share_menu_and_acl(self):
        noshare = self._custom_role("无分享", ["home"], ["tool.use"])
        user = self._user("noshare@qq.com")
        cloud.assign_role(user["id"], noshare["id"])
        token = self._token("noshare@qq.com")
        self._seed(OWNER_EMAIL, [{"id": "t1", "title": "文章A"}])
        self.assertEqual(_http("GET", self._url("/share/" + self.owner["id"]), token=token)[0], 403)
        self.assertEqual(_http("GET", self._url("/api/share/" + self.owner["id"]), token=token)[0], 403)
        # 匿名仍按 ACL
        self.assertEqual(_http("GET", self._url("/share/" + self.owner["id"]))[0], 200)
        # 恢复分享菜单后可访问
        cloud.assign_role(user["id"], "viewer")
        self.assertEqual(_http("GET", self._url("/share/" + self.owner["id"]), token=token)[0], 200)


class ActionTests(PermissionBase):
    def test_image_and_comment_permissions(self):
        viewer = self._user("img@qq.com")
        vt = self._token("img@qq.com")
        status, body = _http("POST", self._url("/api/upload?name=a.png"), token=vt,
                             raw=PNG_BYTES, ctype="image/png")
        self.assertEqual(status, 200)
        name = body["name"]
        self.assertEqual(_http("GET", self._url("/api/images"), token=vt)[0], 200)
        self.assertEqual(_http("DELETE", self._url("/api/upload?name=" + name), token=vt)[0], 200)

        limited = self._custom_role("只读图床", ["home", "images"], ["tool.use"])
        cloud.assign_role(viewer["id"], limited["id"])
        self.assertEqual(_http("POST", self._url("/api/upload?name=b.png"), token=vt,
                               raw=PNG_BYTES, ctype="image/png")[0], 403)
        self.assertEqual(_http("GET", self._url("/api/images"), token=vt)[0], 200)
        status, body = _http("DELETE", self._url("/api/upload?name=none.png"), token=vt)
        self.assertEqual(status, 403)

        # 分享留言：无 comment.create 拒绝
        self._seed(OWNER_EMAIL, [{"id": "t1", "title": "文章A", "commentsEnabled": True}])
        status, body = _http("POST", self._url("/api/share/" + self.owner["id"] + "/comment"),
                             {"tool_id": "t1", "text": "你好"}, token=vt)
        self.assertEqual(status, 403)
        cloud.assign_role(viewer["id"], "viewer")
        status, body = _http("POST", self._url("/api/share/" + self.owner["id"] + "/comment"),
                             {"tool_id": "t1", "text": "你好"}, token=vt)
        self.assertEqual(status, 200)
        self.assertIn("comment", body)


class SyncDiffTests(PermissionBase):
    BASE = [
        {"id": "t1", "title": "工具一", "category": "工作", "uses": 0, "favorite": False,
         "comments": [{"id": "c1", "text": "旧留言", "user": "甲"}]},
        {"id": "t2", "title": "工具二", "category": "工作", "uses": 0, "favorite": False, "comments": []},
    ]

    def _viewer(self):
        viewer = self._seed("diff@qq.com", self.BASE, ["工作"])
        return viewer

    def _push(self, uid, tools, categories=None):
        items = {"tplStudio.templates.v1": {"v": json.dumps(tools, ensure_ascii=False), "ts": 2000}}
        if categories is not None:
            items["tplStudio.categories.v1"] = {"v": json.dumps(categories, ensure_ascii=False), "ts": 2000}
        return cloud.sync_push(uid, items)

    def _stored(self, uid):
        items = cloud.sync_pull(uid)["items"]
        return json.loads(items["tplStudio.templates.v1"]["v"])

    def test_viewer_allowed_and_denied(self):
        viewer = self._viewer()
        base = json.loads(json.dumps(self.BASE))

        # 允许：收藏与使用统计
        fav = json.loads(json.dumps(base))
        fav[0]["favorite"] = True
        cloud.sync_push(viewer["id"], {"tplStudio.templates.v1": {"v": json.dumps(fav), "ts": 2001}})
        used = json.loads(json.dumps(fav))
        used[0]["uses"] = 3
        used[0]["visitors"] = ["甲"]
        cloud.sync_push(viewer["id"], {"tplStudio.templates.v1": {"v": json.dumps(used), "ts": 2002}})
        self.assertEqual(self._stored(viewer["id"])[0]["uses"], 3)

        # 允许：查看者新增留言（comment.create）
        commented = json.loads(json.dumps(used))
        commented[0]["comments"].append({"id": "c2", "text": "新留言", "user": "乙"})
        cloud.sync_push(viewer["id"], {"tplStudio.templates.v1": {"v": json.dumps(commented), "ts": 2003}})
        self.assertEqual(len(self._stored(viewer["id"])[0]["comments"]), 2)

        before = self._stored(viewer["id"])
        denied = [
            ("新建工具", before + [{"id": "t3", "title": "新工具", "category": "工作"}]),
            ("编辑工具", [dict(before[0], title="改标题")] + before[1:]),
            ("删除工具", [before[0]]),
            ("删除留言", [dict(before[0], comments=before[0]["comments"][:1])] + before[1:]),
        ]
        for label, tools in denied:
            with self.assertRaises(cloud.CloudError, msg=label):
                cloud.sync_push(viewer["id"], {"tplStudio.templates.v1": {"v": json.dumps(tools), "ts": 3000}})
            self.assertEqual(self._stored(viewer["id"]), before, label + " 越权不应写入")
        # 删除分类对查看者应拒绝
        with self.assertRaises(cloud.CloudError):
            self._push(viewer["id"], before, ["工作2"])

    def test_editor_allowed(self):
        editor = self._seed("editor@qq.com", self.BASE, ["工作"])
        cloud.assign_role(editor["id"], "editor")
        base = json.loads(json.dumps(self.BASE))

        created = base + [{"id": "t3", "title": "新工具", "category": "工作", "comments": []}]
        self._push(editor["id"], created, ["工作", "新分类"])
        self.assertEqual(len(self._stored(editor["id"])), 3)

        edited = json.loads(json.dumps(created))
        edited[0]["title"] = "工具一改"
        self._push(editor["id"], edited, ["工作", "新分类"])
        self.assertEqual(self._stored(editor["id"])[0]["title"], "工具一改")

        deleted = edited[:2]
        self._push(editor["id"], deleted, ["工作"])
        self.assertEqual(len(self._stored(editor["id"])), 2)
        self.assertEqual(len(cloud.sync_pull(editor["id"])["items"]["tplStudio.categories.v1"]["v"]), len('["工作"]'))

    def test_category_delete_migrates_without_tool_edit(self):
        editor = self._seed("mig@qq.com", self.BASE, ["工作"])
        cloud.assign_role(editor["id"], "editor")
        # 模拟“删除分类并把工具迁移到未分类”的合并差异
        migrated = [dict(t, category="未分类") for t in self.BASE]
        self._push(editor["id"], migrated, ["其他"])
        self.assertEqual(self._stored(editor["id"])[0]["category"], "未分类")

    def test_music_manage_required(self):
        viewer = self._seed("music@qq.com", self.BASE)
        with self.assertRaises(cloud.CloudError):
            cloud.sync_push(viewer["id"], {"tplStudio.music.sources": {"v": "[]", "ts": 2001}})
        editor = self._user("music2@qq.com")
        cloud.assign_role(editor["id"], "editor")
        cloud.sync_push(editor["id"], {"tplStudio.music.sources": {"v": "[]", "ts": 2001}})
        # 个人化键不受音乐管理限制（含账号独立歌单）
        cloud.sync_push(viewer["id"], {"tplStudio.music.favorites": {"v": "[]", "ts": 2002}})
        cloud.sync_push(viewer["id"], {"tplStudio.music.playlists": {"v": "[]", "ts": 2003}})
        cloud.sync_push(viewer["id"], {"tplStudio.theme": {"v": "dark", "ts": 2004}})

    def test_batch_is_atomic(self):
        viewer = self._viewer()
        before = self._stored(viewer["id"])
        items = {
            "tplStudio.templates.v1": {"v": json.dumps(before, ensure_ascii=False), "ts": 2001},
            "tplStudio.theme": {"v": "dark", "ts": 2002},
        }
        with self.assertRaises(cloud.CloudError):
            items["tplStudio.templates.v1"] = {
                "v": json.dumps([dict(before[0], title="越权")] + before[1:], ensure_ascii=False),
                "ts": 2003,
            }
            cloud.sync_push(viewer["id"], items)
        self.assertNotIn("tplStudio.theme", cloud.sync_pull(viewer["id"])["items"])
        self.assertEqual(self._stored(viewer["id"]), before)


class MusicShareTests(PermissionBase):
    def test_playlist_share_has_no_track_cap(self):
        items = [{"n": "歌曲%d" % i, "a": "歌手", "u": "", "c": "", "d": i, "s": "测试源"}
                 for i in range(120)]
        status, body = _http("POST", self._url("/api/music/share"),
                             {"t": "list", "n": "大歌单", "items": items})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["count"], 120)
        status, got = _http("GET", self._url("/api/music/share/" + body["id"]))
        self.assertEqual(status, 200)
        self.assertEqual(len(got["payload"]["items"]), 120)
        self.assertEqual(got["payload"]["items"][99]["n"], "歌曲99")
        self.assertEqual(_http("GET", self._url("/api/music/share/zzzzzzzzzz"))[0], 404)

    def test_track_share_and_invalid_payload(self):
        status, body = _http("POST", self._url("/api/music/share"),
                             {"t": "track", "n": "单曲", "a": "歌手", "u": "", "c": "", "d": 10, "s": ""})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, got = _http("GET", self._url("/api/music/share/" + body["id"]))
        self.assertEqual(got["payload"]["t"], "track")
        self.assertEqual(got["payload"]["n"], "单曲")
        self.assertEqual(_http("POST", self._url("/api/music/share"), {"t": "bad"})[0], 400)


if __name__ == "__main__":
    unittest.main()
