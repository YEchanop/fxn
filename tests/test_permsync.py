# -*- coding: utf-8 -*-
"""专属权限 / 关联账号同步 / 自动同步调度的全量验证测试。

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


def _http(method, url, body=None, token=None):
    req = urllib.request.Request(url, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Cookie", "%s=%s" % (cloud.COOKIE, token))
    try:
        with urllib.request.urlopen(req, data=data, timeout=15) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        status = e.code
    try:
        return status, json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return status, raw.decode("utf-8", errors="replace")


class PermSyncBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fx_acl_")
        self.img = tempfile.mkdtemp(prefix="fx_acl_img_")
        self.old_dir = cloud.CLOUD_DIR
        self.old_img = serve.IMG_DIR
        cloud.CLOUD_DIR = self.tmp
        serve.IMG_DIR = self.img
        cloud._accounts = None
        cloud._jobs = {}
        cloud.FAIL_INJECT = set()
        cloud.JOB_DELAY = 0.0
        os.makedirs(cloud.CLOUD_DIR, exist_ok=True)
        cloud._load_config()
        self.owner = self._make_user(OWNER_EMAIL)
        cloud.sync_push(self.owner["id"], {
            "tplStudio.templates.v1": {"v": json.dumps([{"title": "文章A", "body": "正文"}], ensure_ascii=False), "ts": 1000},
            "tplStudio.weatherCity": {"v": "上海", "ts": 1000},
        })
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        cloud.CLOUD_DIR = self.old_dir
        serve.IMG_DIR = self.old_img
        cloud._accounts = None
        cloud._jobs = {}
        cloud.FAIL_INJECT = set()
        cloud.JOB_DELAY = 0.0
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.img, ignore_errors=True)

    # ---------- 工具 ----------
    def _make_user(self, email):
        user = cloud._find(email)
        if not user:
            user = {"id": "u" + email.split("@")[0].replace(".", "") + str(len(cloud._accounts_data()["users"])),
                    "email": email, "name": email.split("@")[0], "created_at": time.time()}
            cloud._accounts_data()["users"].append(user)
            cloud._save_accounts()
            cloud.ensure_seq()
        return cloud._find(email)

    def _login(self, uid):
        return cloud._new_session(uid)

    def _url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def _wait_job(self, job_id, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            job = cloud.get_job(job_id)
            if job and job.get("status") not in ("running", "cancelling"):
                return job
            time.sleep(0.05)
        self.fail("同步任务超时未结束")

    def _add_image(self, name, owner_uid):
        with open(os.path.join(self.img, name), "wb") as f:
            f.write(PNG_BYTES)
        cloud.set_image_owner(name, owner_uid)


class SeqTests(PermSyncBase):
    def test_seq_unique_and_ordered(self):
        m1 = cloud.add_member(self.owner["id"], "m1@qq.com")
        m2 = cloud.add_member(self.owner["id"], "m2@qq.com")
        m3 = cloud.add_member(self.owner["id"], "m3@qq.com")
        seqs = [cloud._find(OWNER_EMAIL)["seq"], m1["seq"], m2["seq"], m3["seq"]]
        self.assertEqual(seqs, [1, 2, 3, 4])
        # 重复关联同一账号不会新增用户或改变 ID
        again = cloud.add_member(self.owner["id"], "m1@qq.com")
        self.assertEqual(again["seq"], 2)
        self.assertEqual(len(cloud.linked_member_ids(self.owner["id"])), 3)


class AclTests(PermSyncBase):
    def test_acl_storage_isolated(self):
        cloud.set_acl(self.owner["id"], False)
        path = cloud._acl_path(self.owner["id"])
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(path.startswith(os.path.join(self.tmp, "acl")))
        # 不写入全局配置表
        cfg = cloud._load_config()
        self.assertNotIn("acl", cfg)
        self.assertNotIn("public_enabled", cfg)
        # 其他账号没有专属配置
        other = self._make_user("other@qq.com")
        self.assertIsNone(cloud.get_acl(other["id"]))

    def test_share_matrix(self):
        m1 = cloud.add_member(self.owner["id"], "m1@qq.com")
        m2 = cloud.add_member(self.owner["id"], "m2@qq.com")
        outsider = self._make_user("out@qq.com")
        tokens = {u["id"]: self._login(u["id"]) for u in (self.owner, cloud._find("m1@qq.com"), cloud._find("m2@qq.com"), outsider)}
        share = "/share/" + self.owner["id"]

        # 未配置专属规则：保持原有公共访问
        self.assertEqual(_http("GET", self._url(share))[0], 200)

        cloud.set_acl(self.owner["id"], False)
        self.assertEqual(_http("GET", self._url(share))[0], 403, "匿名访问应被拒绝")
        self.assertEqual(_http("GET", self._url(share), token=tokens[m2["id"]])[0], 403, "未同步关联账号应被拒绝")
        self.assertEqual(_http("GET", self._url(share), token=tokens[outsider["id"]])[0], 403, "非关联账号应被拒绝")
        self.assertEqual(_http("GET", self._url(share), token=tokens[self.owner["id"]])[0], 200, "主账号本人可见")

        job = cloud.start_sync_job(self.owner["id"], kind="manual")
        self._wait_job(job["id"])
        st, body = _http("GET", self._url(share), token=tokens[m1["id"]])
        self.assertEqual(st, 200, "已同步关联账号可见")
        self.assertIn('id="list"', body, "分享页应为前端渲染容器")
        st, data = _http("GET", self._url("/api/share/" + self.owner["id"]), token=tokens[m1["id"]])
        self.assertEqual(st, 200)
        self.assertIn("文章A", [t["title"] for t in data["tools"]])
        # 全量同步后新加入的关联账号尚未同步，仍应被拒绝
        m3 = cloud.add_member(self.owner["id"], "m3@qq.com")
        t3 = self._login(m3["id"])
        self.assertEqual(_http("GET", self._url(share), token=t3)[0], 403, "未同步账号仍不可见")

        cloud.set_acl(self.owner["id"], True)
        self.assertEqual(_http("GET", self._url(share))[0], 200, "开关开启恢复公共访问")
        self.assertEqual(_http("GET", self._url(share), token=tokens[outsider["id"]])[0], 200)

        # 交叉验证：其他账号的分享页不受该账号配置影响
        other_share = "/share/" + outsider["id"]
        cloud.set_acl(self.owner["id"], False)
        self.assertEqual(_http("GET", self._url(other_share))[0], 200, "其他账号公共规则不应被覆盖")

    def test_image_matrix(self):
        m1 = cloud.add_member(self.owner["id"], "m1@qq.com")
        m2 = cloud.add_member(self.owner["id"], "m2@qq.com")
        other = self._make_user("other@qq.com")
        self._add_image("owner.png", self.owner["id"])
        self._add_image("other.png", other["id"])
        self._add_image("free.png", "")
        t1 = self._login(cloud._find("m1@qq.com")["id"])
        t2 = self._login(cloud._find("m2@qq.com")["id"])

        cloud.set_acl(self.owner["id"], False)
        self.assertEqual(_http("GET", self._url("/uploads/owner.png"))[0], 403)
        self.assertEqual(_http("GET", self._url("/uploads/owner.png"), token=t2)[0], 403)
        job = cloud.start_sync_job(self.owner["id"], kind="manual")
        self._wait_job(job["id"])
        st, data = _http("GET", self._url("/uploads/owner.png"), token=t1)
        self.assertEqual(st, 200)
        # 其他账号图片与无归属图片保持公开
        self.assertEqual(_http("GET", self._url("/uploads/other.png"))[0], 200)
        self.assertEqual(_http("GET", self._url("/uploads/free.png"))[0], 200)
        cloud.set_acl(self.owner["id"], True)
        self.assertEqual(_http("GET", self._url("/uploads/owner.png"))[0], 200)


class SyncJobTests(PermSyncBase):
    def setUp(self):
        super().setUp()
        self.m1 = cloud.add_member(self.owner["id"], "m1@qq.com")
        self.m2 = cloud.add_member(self.owner["id"], "m2@qq.com")
        self.m3 = cloud.add_member(self.owner["id"], "m3@qq.com")

    def test_full_sync_hash_consistency(self):
        job = cloud.start_sync_job(self.owner["id"], kind="manual")
        job = self._wait_job(job["id"])
        self.assertEqual(job["status"], "success")
        self.assertEqual(job["percent"], 100.0)
        self.assertEqual(job["done"], 3)
        owner_items = cloud.sync_pull(self.owner["id"])["items"]
        owner_hash = cloud.items_hash(owner_items)
        for m in (self.m1, self.m2, self.m3):
            items = cloud.sync_pull(m["id"])["items"]
            self.assertEqual(items, owner_items, "内容必须完整一致")
            self.assertEqual(cloud.items_hash(items), owner_hash, "SHA-256 必须一致")
            st = cloud.get_member_state(self.owner["id"], m["id"])
            self.assertTrue(st["synced"])
            self.assertEqual(st["hash"], owner_hash)
        logs = cloud.recent_logs(5)
        self.assertTrue(any(l.get("job_id") == job["id"] and l.get("status") == "success" for l in logs))

    def test_failure_alert_and_retry(self):
        cloud.FAIL_INJECT = {self.m2["id"]}
        job = cloud.start_sync_job(self.owner["id"], kind="manual")
        job = self._wait_job(job["id"])
        self.assertEqual(job["status"], "partial")
        self.assertIn(self.m2["id"], job["failed"])
        self.assertIn("error", job["results"][self.m2["id"]])
        self.assertFalse(cloud.get_member_state(self.owner["id"], self.m2["id"])["synced"])
        self.assertTrue(cloud.latest_alert().get("message"), "失败必须产生告警")
        # 失败状态下重试仍失败
        retry = cloud.retry_sync_job(job["id"])
        retry = self._wait_job(retry["id"])
        self.assertIn(self.m2["id"], retry["failed"])
        # 排除异常后重试成功，哈希一致
        cloud.FAIL_INJECT = set()
        retry = cloud.retry_sync_job(job["id"])
        retry = self._wait_job(retry["id"])
        self.assertEqual(retry["status"], "success")
        self.assertEqual(retry["failed"], [])
        self.assertTrue(retry["results"][self.m2["id"]]["hash_ok"])

    def test_cancel(self):
        cloud.JOB_DELAY = 0.25
        job = cloud.start_sync_job(self.owner["id"], kind="manual")
        time.sleep(0.15)
        cloud.cancel_sync_job(job["id"])
        job = self._wait_job(job["id"], timeout=20)
        self.assertEqual(job["status"], "cancelled")
        self.assertLess(job["done"], 3)
        skipped = [m for m, r in job["results"].items() if r.get("skipped")]
        self.assertTrue(skipped, "被中断的账号应标记为跳过")
        cloud.JOB_DELAY = 0.0
        retry = cloud.retry_sync_job(job["id"])
        retry = self._wait_job(retry["id"])
        self.assertEqual(retry["status"], "success")

    def test_admin_api_requires_admin(self):
        member_token = self._login(self.m1["id"])
        st, _ = _http("GET", self._url("/api/admin/overview"), token=member_token)
        self.assertEqual(st, 403)
        st, _ = _http("POST", self._url("/api/admin/acl"), {"public": True}, token=member_token)
        self.assertEqual(st, 403)
        st, _ = _http("GET", self._url("/api/admin/overview"))
        self.assertEqual(st, 403)
        owner_token = self._login(self.owner["id"])
        st, data = _http("GET", self._url("/api/admin/overview"), token=owner_token)
        self.assertEqual(st, 200)
        self.assertEqual(len(data["members"]), 3)
        st, data = _http("POST", self._url("/api/admin/acl"), {"public": False}, token=owner_token)
        self.assertEqual(st, 200)
        self.assertFalse(data["acl"]["public_enabled"])


class AutoSyncTests(PermSyncBase):
    def test_config_persist_and_validate(self):
        cfg = cloud.set_auto_sync({"enabled": True, "cycle": "week", "time": "04:30", "weekday": 2})
        self.assertEqual(cfg["cycle"], "week")
        raw = json.load(open(os.path.join(self.tmp, "config.json"), encoding="utf-8"))
        self.assertEqual(raw["auto_sync"]["time"], "04:30")
        self.assertEqual(raw["auto_sync"]["weekday"], 2)
        self.assertTrue(raw["auto_sync"]["enabled"])
        with self.assertRaises(cloud.CloudError):
            cloud.set_auto_sync({"time": "25:99"})
        with self.assertRaises(cloud.CloudError):
            cloud.set_auto_sync({"cycle": "hourly"})

    def test_next_scheduled_cycles(self):
        now = time.mktime((2026, 12, 8, 10, 20, 30, 0, 0, -1))  # 周二
        day = cloud.next_scheduled({"cycle": "day", "time": "03:00"}, now)
        self.assertEqual(time.localtime(day).tm_hour, 3)
        self.assertEqual(time.localtime(day).tm_mday, 8)
        week = cloud.next_scheduled({"cycle": "week", "time": "04:00", "weekday": 4}, now)  # 周五
        self.assertEqual(time.localtime(week).tm_wday, 4)
        self.assertEqual(time.localtime(week).tm_mday, 11)
        month = cloud.next_scheduled({"cycle": "month", "time": "05:00", "monthday": 15}, now)
        self.assertEqual(time.localtime(month).tm_mday, 15)
        minute = cloud.next_scheduled({"cycle": "minute"}, now)
        self.assertEqual(minute, time.mktime((2026, 12, 8, 10, 20, 0, 0, 0, -1)))

    def test_three_cycles_no_duplicate(self):
        cloud.add_member(self.owner["id"], "m1@qq.com")
        cloud.set_auto_sync({"enabled": True, "cycle": "minute"})
        base = time.mktime((2026, 12, 8, 10, 0, 5, 0, 0, -1))
        first = cloud.scheduler_tick(OWNER_EMAIL, base)
        self.assertIsNotNone(first, "第一个周期应触发")
        again = cloud.scheduler_tick(OWNER_EMAIL, base + 10)
        self.assertIsNone(again, "同一周期内不得重复触发")
        second = cloud.scheduler_tick(OWNER_EMAIL, base + 60)
        self.assertIsNotNone(second, "第二个周期应触发")
        third = cloud.scheduler_tick(OWNER_EMAIL, base + 120)
        self.assertIsNotNone(third, "第三个周期应触发")
        self._wait_job(third["id"])
        jobs = [first["id"], second["id"], third["id"]]
        self.assertEqual(len(set(jobs)), 3)
        logs = cloud.recent_logs(10)
        auto = [l for l in logs if l.get("kind") == "auto"]
        self.assertGreaterEqual(len(auto), 3)
        # 停用后不再触发
        cloud.set_auto_sync({"enabled": False, "cycle": "minute"})
        self.assertIsNone(cloud.scheduler_tick(OWNER_EMAIL, base + 180))


class GuestHomeTests(PermSyncBase):
    """游客主页：匿名与登录访客只读；登录访客可留言并删除自己的发言。"""

    def setUp(self):
        super().setUp()
        self.visitor = self._make_user("visitor@qq.com")
        self.other = self._make_user("other@qq.com")
        cloud.sync_push(self.owner["id"], {
            "tplStudio.templates.v1": {"v": json.dumps([
                {"id": "tool1", "title": "公开工具", "category": "工作", "commentsEnabled": True, "comments": []},
                {"id": "tool2", "title": "关闭留言", "commentsEnabled": False, "comments": []},
            ], ensure_ascii=False), "ts": 2000},
            "tplStudio.categories.v1": {"v": json.dumps(["工作"]), "ts": 2000},
        })
        cloud.set_guest_home(self.owner["id"], True)

    def _comment(self, user, text="游客主页留言", tool="tool1"):
        return _http("POST", self._url("/api/public/home/comment"),
                     {"tool_id": tool, "text": text}, token=self._login(user["id"]))

    def test_same_payload_for_anonymous_and_logged_visitor(self):
        token = self._login(self.visitor["id"])
        st1, anonymous = _http("GET", self._url("/api/public/home"))
        st2, logged = _http("GET", self._url("/api/public/home"), token=token)
        self.assertEqual((st1, st2), (200, 200))
        self.assertTrue(anonymous["enabled"])
        self.assertEqual(anonymous["items"], logged["items"])
        self.assertEqual(logged["owner"]["id"], self.owner["id"])
        tools = json.loads(logged["items"]["tplStudio.templates.v1"])
        self.assertEqual(tools[0]["id"], "tool1")
        self.assertNotIn("tplStudio.weatherCity", logged["items"])

    def test_logged_visitor_comment_independent_of_public_link(self):
        cloud.set_acl(self.owner["id"], False)
        st, res = _http("POST", self._url("/api/public/home/comment"),
                        {"tool_id": "tool1", "text": "匿名不能留言"})
        self.assertEqual(st, 401)
        st, res = self._comment(self.visitor)
        self.assertEqual(st, 200, res)
        self.assertEqual(res["comment"]["uid"], self.visitor["id"])
        self.assertEqual(res["comment"]["email"], "visitor@qq.com")
        items = cloud.sync_pull(self.owner["id"])["items"]
        tools = json.loads(items["tplStudio.templates.v1"]["v"])
        self.assertEqual(tools[0]["comments"][0]["text"], "游客主页留言")
        st, res = self._comment(self.visitor, "不能留言", tool="tool2")
        self.assertEqual(st, 400)

    def test_only_author_or_home_owner_can_delete(self):
        _, first = self._comment(self.visitor, "我的留言")
        _, second = self._comment(self.other, "别人的留言")
        cid1 = first["comment"]["id"]
        cid2 = second["comment"]["id"]
        url = self._url("/api/public/home/comment/delete")
        st, _ = _http("POST", url, {"tool_id": "tool1", "comment_id": cid1})
        self.assertEqual(st, 401)
        st, res = _http("POST", url, {"tool_id": "tool1", "comment_id": cid2},
                        token=self._login(self.visitor["id"]))
        self.assertEqual(st, 403, res)
        st, res = _http("POST", url, {"tool_id": "tool1", "comment_id": cid1},
                        token=self._login(self.visitor["id"]))
        self.assertEqual(st, 200, res)
        st, res = _http("POST", url, {"tool_id": "tool1", "comment_id": cid2},
                        token=self._login(self.owner["id"]))
        self.assertEqual(st, 200, res)
        tools = json.loads(cloud.sync_pull(self.owner["id"])["items"]["tplStudio.templates.v1"]["v"])
        self.assertEqual(tools[0]["comments"], [])
        cloud.set_guest_home(self.owner["id"], False)
        st, _ = self._comment(self.visitor, "开关关闭后")
        self.assertEqual(st, 403)


class ShareFeatureTests(PermSyncBase):
    """分享页：阅读数据接口 + 必须登录才能留言。"""

    def setUp(self):
        super().setUp()
        self.member = cloud.add_member(self.owner["id"], "m1@qq.com")
        self.api = "/api/share/" + self.owner["id"]
        cloud.sync_push(self.owner["id"], {
            "tplStudio.templates.v1": {"v": json.dumps([
                {"id": "tool1", "title": "文章A", "body": "正文第一行", "commentsEnabled": True, "comments": []},
                {"id": "tool2", "title": "关闭留言", "commentsEnabled": False, "comments": []},
            ], ensure_ascii=False), "ts": 2000},
        })

    def test_share_api_acl(self):
        cloud.set_acl(self.owner["id"], False)
        self.assertEqual(_http("GET", self._url(self.api))[0], 403)
        token = self._login(self.member["id"])
        self.assertEqual(_http("GET", self._url(self.api), token=token)[0], 403)
        job = cloud.start_sync_job(self.owner["id"], kind="manual")
        self._wait_job(job["id"])
        st, data = _http("GET", self._url(self.api), token=token)
        self.assertEqual(st, 200)
        self.assertEqual(data["tools"][0]["title"], "文章A")
        self.assertEqual(data["tools"][0]["body"], "正文第一行")
        cloud.set_acl(self.owner["id"], True)
        self.assertEqual(_http("GET", self._url(self.api))[0], 200)

    def test_comment_requires_login(self):
        st, res = _http("POST", self._url(self.api + "/comment"), {"tool_id": "tool1", "text": "你好"})
        self.assertEqual(st, 401, "未登录必须 401")

    def test_comment_success_and_persist(self):
        token = self._login(self.member["id"])
        st, res = _http("POST", self._url(self.api + "/comment"), {"tool_id": "tool1", "text": "共享页留言"}, token=token)
        self.assertEqual(st, 200, res)
        c = res["comment"]
        self.assertEqual(c["text"], "共享页留言")
        self.assertEqual(c["seq"], 2)
        self.assertEqual(c["email"], "m1@qq.com")
        items = cloud.sync_pull(self.owner["id"])["items"]
        tools = json.loads(items["tplStudio.templates.v1"]["v"])
        self.assertEqual(tools[0]["comments"][0]["text"], "共享页留言")
        self.assertEqual(tools[0]["comments"][0]["user"], "m1")
        self.assertIn("createdAt", tools[0]["comments"][0])
        # 阅读接口能取到最新留言
        st, data = _http("GET", self._url(self.api))
        self.assertEqual(len(data["tools"][0]["comments"]), 1)

    def test_comment_validation(self):
        token = self._login(self.member["id"])
        for body in ({"tool_id": "tool1", "text": ""}, {"tool_id": "tool1", "text": "x" * 301}, {"tool_id": "nope", "text": "hi"}):
            st, _ = _http("POST", self._url(self.api + "/comment"), body, token=token)
            self.assertEqual(st, 400)
        st, res = _http("POST", self._url(self.api + "/comment"), {"tool_id": "tool2", "text": "hi"}, token=token)
        self.assertEqual(st, 400)
        self.assertIn("关闭", res["message"])

    def test_comment_blocked_when_acl_off_and_unsynced(self):
        cloud.set_acl(self.owner["id"], False)
        token = self._login(self.member["id"])
        st, _ = _http("POST", self._url(self.api + "/comment"), {"tool_id": "tool1", "text": "hi"}, token=token)
        self.assertEqual(st, 403)


class MemberRemoveTests(PermSyncBase):
    """关联账号删除：解除关联、清除同步状态，账号与顺序 ID 保留。"""

    def setUp(self):
        super().setUp()
        self.member = cloud.add_member(self.owner["id"], "m1@qq.com")
        self.token = self._login(self.owner["id"])

    def test_remove_member(self):
        job = cloud.start_sync_job(self.owner["id"], kind="manual")
        self._wait_job(job["id"])
        self.assertTrue(cloud.get_member_state(self.owner["id"], self.member["id"]))
        st, res = _http("POST", self._url("/api/admin/member-remove"), {"uid": self.member["id"]}, token=self.token)
        self.assertEqual(st, 200, res)
        self.assertEqual(res["members"], [])
        self.assertEqual(cloud.linked_member_ids(self.owner["id"]), [])
        self.assertEqual(cloud.get_member_state(self.owner["id"], self.member["id"]), {})
        # 删除后立即失去已同步访问权限
        cloud.set_acl(self.owner["id"], False)
        mt = self._login(self.member["id"])
        self.assertEqual(_http("GET", self._url("/share/" + self.owner["id"]), token=mt)[0], 403)
        # 账号本身与顺序 ID 保留
        self.assertEqual(cloud._find("m1@qq.com")["seq"], 2)

    def test_remove_member_permission_and_validation(self):
        st, _ = _http("POST", self._url("/api/admin/member-remove"), {"uid": self.member["id"]})
        self.assertEqual(st, 403, "匿名不可删除")
        mt = self._login(self.member["id"])
        st, _ = _http("POST", self._url("/api/admin/member-remove"), {"uid": self.member["id"]}, token=mt)
        self.assertEqual(st, 403, "非管理员不可删除")
        st, _ = _http("POST", self._url("/api/admin/member-remove"), {"uid": "not-exist"}, token=self.token)
        self.assertEqual(st, 400)
        st, _ = _http("POST", self._url("/api/admin/member-remove"), {"uid": ""}, token=self.token)
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
