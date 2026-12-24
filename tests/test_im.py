# -*- coding: utf-8 -*-
"""即时通讯测试：好友申请、单聊、群组、会话分区与越权拦截。

运行: python -m unittest tests.test_im -v
"""
import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import cloud
import im
import serve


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
            content = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        content = e.read()
        status = e.code
    try:
        return status, json.loads(content.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return status, content.decode("utf-8", errors="replace")


class ImBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fx_im_")
        self.img = tempfile.mkdtemp(prefix="fx_im_img_")
        self.old_dir = cloud.CLOUD_DIR
        self.old_img = serve.IMG_DIR
        cloud.CLOUD_DIR = self.tmp
        serve.IMG_DIR = self.img
        cloud._accounts = None
        cloud._jobs = {}
        os_makedirs = True
        if os_makedirs:
            import os
            os.makedirs(self.tmp, exist_ok=True)
        cloud._load_config()
        self.alice = self._user("alice@qq.com", "Alice")
        self.bob = self._user("bob@qq.com", "Bob")
        self.carol = self._user("carol@qq.com", "Carol")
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

    def _user(self, email, name):
        user = cloud._find(email)
        if not user:
            user = {"id": "u" + email.split("@")[0], "email": email, "name": name,
                    "created_at": time.time()}
            cloud._accounts_data()["users"].append(user)
            cloud._save_accounts()
            cloud.ensure_seq()
        return cloud._find(email)

    def _token(self, user):
        return cloud._new_session(user["id"])

    def _url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def _friend(self, a_token, b_user):
        _, data = _http("POST", self._url("/api/im/friend/request"),
                        {"target": b_user["id"]}, token=a_token)
        self.assertTrue(data.get("ok"), data)
        request_id = data["request"]["id"]
        status, data = _http("POST", self._url("/api/im/friend/respond"),
                             {"id": request_id, "accept": True}, token=self._token(b_user))
        self.assertEqual(status, 200, data)
        return request_id


class UserCardTests(ImBase):
    """头像名片接口：关系状态、共同群聊与本人识别。"""

    def _card(self, token, uid):
        return _http("GET", self._url("/api/im/user?id=" + urllib.parse.quote(uid)), token=token)

    def test_relation_states(self):
        at = self._token(self.alice)
        status, card = self._card(at, self.bob["id"])
        self.assertEqual(status, 200, card)
        self.assertEqual(card["user"]["relation"], "none")
        self.assertEqual(card["user"]["name"], "Bob")
        self.assertEqual(card["user"]["mutualGroups"], 0)

        status, self_card = self._card(at, self.alice["id"])
        self.assertEqual(status, 200)
        self.assertEqual(self_card["user"]["relation"], "self")

        status, sent = _http("POST", self._url("/api/im/friend/request"), {"target": self.bob["id"]}, token=at)
        self.assertEqual(status, 200, sent)
        _, outgoing = self._card(at, self.bob["id"])
        self.assertEqual(outgoing["user"]["relation"], "pending_out")
        _, incoming = self._card(self._token(self.bob), self.alice["id"])
        self.assertEqual(incoming["user"]["relation"], "pending_in")

        _http("POST", self._url("/api/im/friend/respond"), {"id": sent["request"]["id"], "accept": True},
              token=self._token(self.bob))
        _, friend = self._card(at, self.bob["id"])
        self.assertEqual(friend["user"]["relation"], "friend")

    def test_mutual_groups_count(self):
        at = self._token(self.alice)
        self._friend(at, self.bob)
        self._friend(at, self.carol)
        _, created = _http("POST", self._url("/api/im/group/create"),
                           {"name": "共同群", "members": [self.bob["id"], self.carol["id"]]}, token=at)
        self.assertTrue(created.get("ok"), created)
        self.assertEqual(created["group"]["memberCount"], 3)
        _, bob_card = self._card(at, self.bob["id"])
        self.assertEqual(bob_card["user"]["mutualGroups"], 1)
        _, carol_card = self._card(at, self.carol["id"])
        self.assertEqual(carol_card["user"]["mutualGroups"], 1)

    def test_requires_login_and_valid_user(self):
        status, _ = _http("GET", self._url("/api/im/user?id=" + self.bob["id"]))
        self.assertEqual(status, 401)
        status, card = self._card(self._token(self.alice), "not-exist")
        self.assertEqual(status, 200)
        self.assertEqual(card["user"]["name"], "已注销用户")
        self.assertEqual(card["user"]["relation"], "none")


class FriendChatTests(ImBase):
    def test_request_accept_chat_and_unread(self):
        at = self._token(self.alice)
        bt = self._token(self.bob)
        _, boot = _http("GET", self._url("/api/im/bootstrap"), token=bt)
        self.assertEqual(boot["friends"], [])
        self._friend(at, self.bob)

        _, boot_a = _http("GET", self._url("/api/im/bootstrap"), token=at)
        _, boot_b = _http("GET", self._url("/api/im/bootstrap"), token=bt)
        self.assertEqual([f["id"] for f in boot_a["friends"]], [self.bob["id"]])
        self.assertEqual([f["id"] for f in boot_b["friends"]], [self.alice["id"]])
        conv = boot_a["friends"][0]["conv"]
        self.assertEqual(conv, boot_b["friends"][0]["conv"])
        self.assertEqual(boot_a["conversations"]["group"], [])
        self.assertEqual(boot_a["conversations"]["direct"][0]["conv"], conv)

        status, sent = _http("POST", self._url("/api/im/send"), {"conv": conv, "text": "你好 Bob"}, token=at)
        self.assertEqual(status, 200, sent)
        self.assertEqual(sent["message"]["from"], self.alice["id"])

        _, boot_b = _http("GET", self._url("/api/im/bootstrap"), token=bt)
        self.assertEqual(boot_b["friends"][0]["unread"], 1)
        self.assertEqual(boot_b["unreadTotal"], 1)

        _, msgs = _http("GET", self._url("/api/im/messages?conv=%s&after=0" % conv), token=bt)
        self.assertEqual(len(msgs["messages"]), 1)
        self.assertEqual(msgs["messages"][0]["text"], "你好 Bob")
        self.assertEqual(msgs["meta"]["type"], "direct")

        _, boot_b = _http("GET", self._url("/api/im/bootstrap"), token=bt)
        self.assertEqual(boot_b["friends"][0]["unread"], 0)

        # 非好友不能收发该会话
        ct = self._token(self.carol)
        status, blocked = _http("POST", self._url("/api/im/send"), {"conv": conv, "text": "入侵"}, token=ct)
        self.assertEqual(status, 403, blocked)
        status, blocked = _http("GET", self._url("/api/im/messages?conv=%s" % conv), token=ct)
        self.assertEqual(status, 403)

    def test_duplicate_and_reverse_requests_rejected(self):
        at = self._token(self.alice)
        bt = self._token(self.bob)
        _http("POST", self._url("/api/im/friend/request"), {"target": self.bob["id"]}, token=at)
        status, data = _http("POST", self._url("/api/im/friend/request"), {"target": self.bob["id"]}, token=at)
        self.assertEqual(status, 400)
        status, data = _http("POST", self._url("/api/im/friend/request"), {"target": self.alice["id"]}, token=bt)
        self.assertEqual(status, 400)
        self.assertIn("申请", data.get("message") or "")

    def test_remark_group_and_unfriend(self):
        at = self._token(self.alice)
        bt = self._token(self.bob)
        self._friend(at, self.bob)

        status, data = _http("POST", self._url("/api/im/friend/group"), {"op": "create", "name": "同事"}, token=at)
        self.assertEqual(status, 200, data)
        self.assertIn("同事", data["friendGroups"])

        status, data = _http("POST", self._url("/api/im/friend/update"),
                             {"id": self.bob["id"], "remark": "老鲍", "group": "同事"}, token=at)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["friend"]["remark"], "老鲍")
        self.assertEqual(data["friend"]["group"], "同事")

        _, boot = _http("GET", self._url("/api/im/bootstrap"), token=at)
        self.assertEqual(boot["friends"][0]["remark"], "老鲍")
        self.assertIn("同事", boot["friendGroups"])

        _, search = _http("GET", self._url("/api/im/search?type=users&q=bob"), token=at)
        self.assertEqual(search["users"][0]["relation"], "friend")

        status, data = _http("POST", self._url("/api/im/friend/remove"), {"id": self.bob["id"]}, token=at)
        self.assertEqual(status, 200, data)
        _, boot = _http("GET", self._url("/api/im/bootstrap"), token=at)
        self.assertEqual(boot["friends"], [])
        status, _ = _http("POST", self._url("/api/im/send"),
                          {"conv": "d_%s__%s" % tuple(sorted([self.alice["id"], self.bob["id"]])),
                           "text": "还在吗"}, token=at)
        self.assertEqual(status, 403)

    def test_search_and_recommend_exclude_self_and_friends(self):
        at = self._token(self.alice)
        _, data = _http("GET", self._url("/api/im/recommend"), token=at)
        ids = [u["id"] for u in data["users"]]
        self.assertIn(self.bob["id"], ids)
        self.assertNotIn(self.alice["id"], ids)
        self._friend(at, self.bob)
        _, data = _http("GET", self._url("/api/im/recommend"), token=at)
        self.assertNotIn(self.bob["id"], [u["id"] for u in data["users"]])

    def test_unauthenticated_blocked(self):
        status, data = _http("GET", self._url("/api/im/bootstrap"))
        self.assertEqual(status, 401)
        self.assertFalse(data["ok"])


class GroupChatTests(ImBase):
    def test_create_group_message_and_join_by_code(self):
        at = self._token(self.alice)
        bt = self._token(self.bob)
        ct = self._token(self.carol)
        self._friend(at, self.bob)

        status, created = _http("POST", self._url("/api/im/group/create"),
                                {"name": "周末出游", "members": [self.bob["id"]]}, token=at)
        self.assertEqual(status, 200, created)
        group = created["group"]
        self.assertEqual(group["memberCount"], 2)
        self.assertTrue(group["code"])
        conv = group["conv"]
        self.assertEqual(conv, "g_" + group["id"])

        _, boot_b = _http("GET", self._url("/api/im/bootstrap"), token=bt)
        self.assertEqual([g["id"] for g in boot_b["conversations"]["group"]], [group["id"]])
        self.assertEqual(boot_b["friends"][0]["id"], self.alice["id"])

        status, sent = _http("POST", self._url("/api/im/send"), {"conv": conv, "text": "周六出发"}, token=at)
        self.assertEqual(status, 200, sent)
        _, msgs = _http("GET", self._url("/api/im/messages?conv=%s" % conv), token=bt)
        self.assertEqual(msgs["messages"][0]["text"], "周六出发")
        self.assertEqual(msgs["meta"]["type"], "group")

        # 群成员数量在会话摘要中更新
        _, boot_b = _http("GET", self._url("/api/im/bootstrap"), token=bt)
        self.assertEqual(boot_b["conversations"]["group"][0]["last"], "周六出发")

        # 通过群号加入
        _, preview = _http("GET", self._url("/api/im/group?code=" + group["code"]), token=ct)
        self.assertEqual(preview["name"], "周末出游")
        status, joined = _http("POST", self._url("/api/im/group/join"), {"code": group["code"]}, token=ct)
        self.assertEqual(status, 200, joined)
        self.assertEqual(joined["group"]["memberCount"], 3)
        _, msgs = _http("GET", self._url("/api/im/messages?conv=%s" % conv), token=ct)
        self.assertEqual(msgs["messages"][0]["text"], "周六出发")

        # 已在群内重复加入应被拒绝
        status, data = _http("POST", self._url("/api/im/group/join"), {"id": group["id"]}, token=ct)
        self.assertEqual(status, 400)

    def test_group_invite_leave_and_outsider_blocked(self):
        at = self._token(self.alice)
        bt = self._token(self.bob)
        ct = self._token(self.carol)
        self._friend(at, self.bob)
        status, created = _http("POST", self._url("/api/im/group/create"), {"name": "项目组"}, token=at)
        group = created["group"]

        # 只能邀请自己的好友
        status, data = _http("POST", self._url("/api/im/group/invite"),
                             {"id": group["id"], "members": [self.carol["id"]]}, token=at)
        self.assertEqual(status, 400)
        status, data = _http("POST", self._url("/api/im/group/invite"),
                             {"id": group["id"], "members": [self.bob["id"]]}, token=at)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["added"], [self.bob["id"]])

        status, data = _http("POST", self._url("/api/im/send"),
                             {"conv": "g_" + group["id"], "text": "非成员"}, token=ct)
        self.assertEqual(status, 403)

        status, data = _http("POST", self._url("/api/im/group/leave"), {"id": group["id"]}, token=bt)
        self.assertEqual(status, 200, data)
        _, boot_b = _http("GET", self._url("/api/im/bootstrap"), token=bt)
        self.assertEqual(boot_b["conversations"]["group"], [])
        status, _ = _http("POST", self._url("/api/im/send"),
                          {"conv": "g_" + group["id"], "text": "退出后"}, token=bt)
        self.assertEqual(status, 403)

    def test_group_search_and_invalid_code(self):
        at = self._token(self.alice)
        _http("POST", self._url("/api/im/group/create"), {"name": "摄影交流群"}, token=at)
        _, data = _http("GET", self._url("/api/im/search?type=groups&q=" + urllib.parse.quote("摄影")), token=at)
        self.assertEqual(data["groups"][0]["name"], "摄影交流群")
        self.assertTrue(data["groups"][0]["joined"])
        status, data = _http("GET", self._url("/api/im/group?code=ZZZZZZZZ"), token=at)
        self.assertEqual(status, 404)


class MessageOperationTests(ImBase):
    def setUp(self):
        super().setUp()
        self.at = self._token(self.alice)
        self.bt = self._token(self.bob)
        self._friend(self.at, self.bob)
        _, boot = _http("GET", self._url("/api/im/bootstrap"), token=self.at)
        self.conv = boot["friends"][0]["conv"]

    def _send(self, text, token=None, conv=None, **extra):
        body = {"conv": conv or self.conv, "text": text}
        body.update(extra)
        status, data = _http("POST", self._url("/api/im/send"), body, token=token or self.at)
        self.assertEqual(status, 200, data)
        return data["message"]

    def test_quote_snapshot_and_recall_sync(self):
        original = self._send("原始消息")
        reply = self._send("这是回复", quoteSeq=original["seq"])
        self.assertEqual(reply["quote"]["seq"], original["seq"])
        self.assertEqual(reply["quote"]["text"], "原始消息")
        self.assertEqual(reply["quote"]["fromName"], "Alice")

        status, data = _http("POST", self._url("/api/im/message/recall"),
                             {"conv": self.conv, "seq": original["seq"]}, token=self.bt)
        self.assertEqual(status, 403, data)
        status, recalled = _http("POST", self._url("/api/im/message/recall"),
                                 {"conv": self.conv, "seq": original["seq"]}, token=self.at)
        self.assertEqual(status, 200, recalled)
        self.assertTrue(recalled["message"]["recalled"])
        self.assertEqual(recalled["event"]["kind"], "recall")
        self.assertEqual(recalled["event"]["target"], original["seq"])

        # 已打开会话的成员通过增量事件同步撤回状态
        _, incremental = _http("GET", self._url("/api/im/messages?conv=%s&after=%d" % (self.conv, reply["seq"])), token=self.bt)
        self.assertEqual(len(incremental["messages"]), 1)
        self.assertEqual(incremental["messages"][0]["kind"], "recall")
        _, full = _http("GET", self._url("/api/im/messages?conv=%s&after=0" % self.conv), token=self.bt)
        old = next(m for m in full["messages"] if m["seq"] == original["seq"])
        self.assertTrue(old["recalled"])
        status, _ = _http("POST", self._url("/api/im/send"),
                          {"conv": self.conv, "text": "无效引用", "quoteSeq": original["seq"]}, token=self.bt)
        self.assertEqual(status, 404)

    def test_delete_only_hides_for_current_account(self):
        first = self._send("只删除我的视图")
        second = self._send("保留这条")
        status, deleted = _http("POST", self._url("/api/im/message/delete"),
                                {"conv": self.conv, "seqs": [first["seq"]]}, token=self.at)
        self.assertEqual(status, 200, deleted)
        self.assertEqual(deleted["deleted"], [first["seq"]])
        _, mine = _http("GET", self._url("/api/im/messages?conv=%s&after=0" % self.conv), token=self.at)
        _, other = _http("GET", self._url("/api/im/messages?conv=%s&after=0" % self.conv), token=self.bt)
        self.assertEqual([m["seq"] for m in mine["messages"]], [second["seq"]])
        self.assertEqual([m["seq"] for m in other["messages"]], [first["seq"], second["seq"]])

    def test_forward_multiple_messages_to_direct_and_group(self):
        first = self._send("转发一")
        second = self._send("转发二")
        _, created = _http("POST", self._url("/api/im/group/create"), {"name": "转发目标群"}, token=self.at)
        target = created["group"]["conv"]
        status, forwarded = _http("POST", self._url("/api/im/message/forward"),
                                  {"conv": self.conv, "seqs": [second["seq"], first["seq"]],
                                   "targets": [self.conv, target]}, token=self.at)
        self.assertEqual(status, 200, forwarded)
        self.assertEqual(forwarded["count"], 4)
        _, group_msgs = _http("GET", self._url("/api/im/messages?conv=%s&after=0" % target), token=self.at)
        self.assertEqual([m["text"] for m in group_msgs["messages"]], ["转发一", "转发二"])
        _, direct_msgs = _http("GET", self._url("/api/im/messages?conv=%s&after=0" % self.conv), token=self.bt)
        self.assertEqual([m["text"] for m in direct_msgs["messages"]], ["转发一", "转发二", "转发一", "转发二"])

    def test_group_essence_requires_owner(self):
        _, created = _http("POST", self._url("/api/im/group/create"),
                           {"name": "精华测试群", "members": [self.bob["id"]]}, token=self.at)
        group = created["group"]
        message = self._send("值得收藏", conv=group["conv"])
        status, _ = _http("POST", self._url("/api/im/group/essence/add"),
                          {"id": group["id"], "seq": message["seq"]}, token=self.bt)
        self.assertEqual(status, 403)
        status, added = _http("POST", self._url("/api/im/group/essence/add"),
                              {"id": group["id"], "seq": message["seq"]}, token=self.at)
        self.assertEqual(status, 200, added)
        _, listed = _http("GET", self._url("/api/im/group/essence?id=" + group["id"]), token=self.bt)
        self.assertEqual([x["text"] for x in listed["essence"]], ["值得收藏"])
        status, _ = _http("POST", self._url("/api/im/group/essence/remove"),
                          {"id": group["id"], "seq": message["seq"]}, token=self.at)
        self.assertEqual(status, 200)
        _, listed = _http("GET", self._url("/api/im/group/essence?id=" + group["id"]), token=self.at)
        self.assertEqual(listed["essence"], [])

    def test_forward_image_clones_attachment_permission(self):
        upload = im.save_chat_file(self.alice["id"], self.conv, "a.png", b"png-data", "image/png")
        image = self._send("", kind="image", fileId=upload["file"]["id"])
        _, created = _http("POST", self._url("/api/im/group/create"), {"name": "图片转发群"}, token=self.at)
        target = created["group"]["conv"]
        status, forwarded = _http("POST", self._url("/api/im/message/forward"),
                                  {"conv": self.conv, "seqs": [image["seq"]], "targets": [target]}, token=self.at)
        self.assertEqual(status, 200, forwarded)
        _, group_msgs = _http("GET", self._url("/api/im/messages?conv=%s&after=0" % target), token=self.at)
        copied = group_msgs["messages"][0]
        self.assertEqual(copied["kind"], "image")
        self.assertNotEqual(copied["file"]["id"], image["file"]["id"])
        path, meta = im.chat_file_path(self.alice["id"], copied["file"]["id"])
        self.assertEqual(meta["name"], "a.png")
        self.assertTrue(path)


class ConversationSectionTests(ImBase):
    def test_direct_and_group_sections_stay_separate(self):
        at = self._token(self.alice)
        self._friend(at, self.bob)
        _http("POST", self._url("/api/im/group/create"), {"name": "家人群"}, token=at)
        _, boot = _http("GET", self._url("/api/im/bootstrap"), token=at)
        direct = boot["conversations"]["direct"]
        group = boot["conversations"]["group"]
        self.assertEqual(len(direct), 1)
        self.assertEqual(len(group), 1)
        self.assertTrue(direct[0]["conv"].startswith("d_"))
        self.assertTrue(group[0]["conv"].startswith("g_"))
        self.assertTrue(all(not item["conv"].startswith("g_") for item in direct))
        self.assertTrue(all(not item["conv"].startswith("d_") for item in group))

    def test_store_files_created_under_im_dir(self):
        at = self._token(self.alice)
        self._friend(at, self.bob)
        _, boot = _http("GET", self._url("/api/im/bootstrap"), token=at)
        conv = boot["friends"][0]["conv"]
        _http("POST", self._url("/api/im/send"), {"conv": conv, "text": "落盘测试"}, token=at)
        import os
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "im", "social.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "im", "msgs", conv + ".json")))
        data = cloud._read(os.path.join(self.tmp, "im", "msgs", conv + ".json"), {})
        self.assertEqual(data["messages"][0]["text"], "落盘测试")


if __name__ == "__main__":
    unittest.main()
