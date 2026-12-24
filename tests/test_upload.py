# -*- coding: utf-8 -*-
"""本地图床单元测试：格式校验、落盘、链接生成、HTTP 上传与读取。

运行: python -m unittest discover -s tests -v
"""
import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import serve
import cloud

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"


class ImageExtTests(unittest.TestCase):
    def test_by_mime(self):
        self.assertEqual(serve.image_ext("image/png"), ".png")
        self.assertEqual(serve.image_ext("image/jpeg"), ".jpg")
        self.assertEqual(serve.image_ext("image/gif"), ".gif")
        self.assertEqual(serve.image_ext("image/webp"), ".webp")
        self.assertEqual(serve.image_ext("image/bmp"), ".bmp")

    def test_by_filename(self):
        self.assertEqual(serve.image_ext("", "a.PNG"), ".png")
        self.assertEqual(serve.image_ext("application/octet-stream", "cat.jpeg"), ".jpg")

    def test_reject_unsupported(self):
        for ctype, name in [
            ("text/plain", "a.txt"),
            ("application/pdf", "a.pdf"),
            ("image/svg+xml", "a.svg"),
            ("", "a.exe"),
            ("", ""),
        ]:
            self.assertEqual(serve.image_ext(ctype, name), "", "%s / %s 应被拒绝" % (ctype, name))


class SaveImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = serve.IMG_DIR
        serve.IMG_DIR = self.tmp.name

    def tearDown(self):
        serve.IMG_DIR = self._old
        self.tmp.cleanup()

    def test_save_png(self):
        name = serve.save_image(PNG_BYTES, "qr.png", "image/png")
        self.assertTrue(name.endswith(".png"))
        self.assertEqual(len(name), 32 + 4)  # uuid hex + 扩展名
        with open(os.path.join(self.tmp.name, name), "rb") as fh:
            self.assertEqual(fh.read(), PNG_BYTES)

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            serve.save_image(b"", "qr.png", "image/png")

    def test_unsupported_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            serve.save_image(b"hello", "note.txt", "text/plain")
        self.assertIn("仅支持", str(ctx.exception))

    def test_unique_names(self):
        a = serve.save_image(PNG_BYTES, "a.png", "image/png")
        b = serve.save_image(PNG_BYTES, "a.png", "image/png")
        self.assertNotEqual(a, b)

    def test_path_traversal_blocked(self):
        self.assertIsNone(serve.upload_file_path("../secret.txt"))
        self.assertIsNone(serve.upload_file_path("..%2Fsecret.png"))
        self.assertIsNone(serve.upload_file_path("a.exe"))
        path = serve.upload_file_path("../a.png")
        self.assertIsNotNone(path)
        self.assertEqual(os.path.dirname(path), self.tmp.name)


class ListAndDeleteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = serve.IMG_DIR
        serve.IMG_DIR = self.tmp.name

    def tearDown(self):
        serve.IMG_DIR = self._old
        self.tmp.cleanup()

    def test_list_images_metadata(self):
        name = serve.save_image(PNG_BYTES, "a.png", "image/png")
        images = serve.list_images()
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["name"], name)
        self.assertEqual(images[0]["size"], len(PNG_BYTES))
        self.assertRegex(images[0]["uploadedAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")

    def test_list_ignores_non_image_files(self):
        name = serve.save_image(PNG_BYTES, "a.png", "image/png")
        with open(os.path.join(self.tmp.name, "note.txt"), "w", encoding="utf-8") as fh:
            fh.write("x")
        names = [it["name"] for it in serve.list_images()]
        self.assertEqual(names, [name])

    def test_delete_image(self):
        name = serve.save_image(PNG_BYTES, "a.png", "image/png")
        self.assertTrue(serve.delete_image(name))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, name)))
        self.assertFalse(serve.delete_image(name))

    def test_delete_invalid_name(self):
        self.assertFalse(serve.delete_image("../secret.png"))
        self.assertFalse(serve.delete_image("a.exe"))


class ShareLinkTests(unittest.TestCase):
    def test_lan_and_local(self):
        links = serve.build_share_links("/uploads/a.png", 30461, "192.168.0.18")
        self.assertEqual(links["path"], "/uploads/a.png")
        self.assertEqual(links["url"], "http://192.168.0.18:30461/uploads/a.png")
        self.assertEqual(links["local"], "http://127.0.0.1:30461/uploads/a.png")
        self.assertEqual(links["public"], "")

    def test_public_base(self):
        links = serve.build_share_links("uploads/a.png", 80, "10.0.0.2", "https://img.example.com/")
        self.assertEqual(links["path"], "/uploads/a.png")
        self.assertEqual(links["public"], "https://img.example.com/uploads/a.png")


class UploadApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cloud_tmp = tempfile.TemporaryDirectory()
        cls._old = serve.IMG_DIR
        cls._old_cloud = cloud.CLOUD_DIR
        serve.IMG_DIR = cls.tmp.name
        cloud.CLOUD_DIR = cls.cloud_tmp.name
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        serve.IMG_DIR = cls._old
        cloud.CLOUD_DIR = cls._old_cloud
        cls.tmp.cleanup()
        cls.cloud_tmp.cleanup()

    def _post(self, data, ctype, name="qr.png"):
        url = "http://127.0.0.1:%d/api/upload?name=%s" % (self.port, urllib.parse.quote(name))
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", ctype)
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_upload_then_fetch(self):
        status, body = self._post(PNG_BYTES, "image/png")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["path"].startswith("/uploads/"))
        self.assertTrue(body["url"].endswith(body["path"]))
        self.assertTrue(body["local"].startswith("http://127.0.0.1:%d" % self.port))

        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, body["path"])) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/png")
            self.assertEqual(resp.read(), PNG_BYTES)

    def test_upload_gif_without_mime(self):
        status, body = self._post(GIF_BYTES, "application/octet-stream", "avatar.gif")
        self.assertEqual(status, 200)
        self.assertTrue(body["path"].endswith(".gif"))

    def test_unsupported_format(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post(b"hello", "text/plain", "note.txt")
        self.assertEqual(ctx.exception.code, 400)
        payload = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("仅支持", payload["message"])

    def test_empty_body(self):
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/upload" % self.port, data=b"", method="POST"
        )
        req.add_header("Content-Type", "image/png")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 400)
        payload = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertIn("为空", payload["message"])

    def test_list_and_delete_api(self):
        status, body = self._post(PNG_BYTES, "image/png", "for-delete.png")
        self.assertEqual(status, 200)
        name = body["name"]
        with urllib.request.urlopen("http://127.0.0.1:%d/api/images" % self.port) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        item = [it for it in data["images"] if it["name"] == name][0]
        self.assertTrue(item["path"].startswith("/uploads/"))
        self.assertTrue(item["url"].endswith(item["path"]))

        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/upload?name=%s" % (self.port, urllib.parse.quote(name)),
            method="DELETE",
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, item["path"]))
        self.assertEqual(ctx.exception.code, 404)

    def test_missing_image_returns_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen("http://127.0.0.1:%d/uploads/not-exist.png" % self.port)
        self.assertEqual(ctx.exception.code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
