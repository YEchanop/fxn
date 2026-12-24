# -*- coding: utf-8 -*-
"""音乐分享与歌词测试：音源身份、短链、非法内容清理及歌词代理边界。"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

import cloud
import serve


class MusicShareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fx_music_share_")
        self.old_dir = cloud.CLOUD_DIR
        cloud.CLOUD_DIR = self.tmp

    def tearDown(self):
        cloud.CLOUD_DIR = self.old_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_playlist_keeps_each_source_and_song_id(self):
        payload = {
            "t": "list",
            "n": "混合歌单",
            "items": [
                {"n": "歌一", "a": "歌手甲", "k": "wy", "i": "3456686935",
                 "id": "online_wy_3456686935", "u": "https://old.example/netease"},
                {"n": "歌二", "a": "歌手乙", "k": "mg", "i": "600929000006724407",
                 "id": "online_migu_600929000006724407"},
                {"n": "歌三", "a": "歌手丙", "k": "bili", "i": "BV1GJ411x7h7",
                 "b": {"kind": "bvid", "id": "BV1GJ411x7h7"}},
                {"n": "本地文件", "a": "歌手丁", "id": "t_meta_local"},
            ],
        }
        saved = cloud.save_music_share(payload)
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["count"], 4)
        got = cloud.get_music_share(saved["id"])
        items = got["items"]
        self.assertEqual([x["k"] for x in items], ["wy", "mg", "bili", ""])
        self.assertEqual(items[0]["i"], "3456686935")
        self.assertEqual(items[1]["i"], "600929000006724407")
        self.assertEqual(items[2]["b"], {"kind": "bvid", "id": "BV1GJ411x7h7"})
        self.assertEqual(items[3]["id"], "t_meta_local")

    def test_invalid_bili_and_long_fields_are_cleaned(self):
        saved = cloud.save_music_share({
            "t": "track", "n": "歌名", "k": "tx", "i": "002Z6xHH3CbG3H",
            "b": {"kind": "javascript", "id": "bad"},
            "u": "x" * 5000,
        })
        got = cloud.get_music_share(saved["id"])
        self.assertEqual(got["b"], {})
        self.assertEqual(len(got["u"]), 4000)
        self.assertEqual(got["k"], "tx")

    def test_empty_or_invalid_share_rejected(self):
        with self.assertRaises(cloud.CloudError):
            cloud.save_music_share({"t": "list", "n": "空", "items": []})
        with self.assertRaises(cloud.CloudError):
            cloud.save_music_share({"t": "album", "n": "非法"})
        self.assertIsNone(cloud.get_music_share("../../accounts"))
        self.assertIsNone(cloud.get_music_share("0000000000"))


class MusicLyricTests(unittest.TestCase):
    @mock.patch("serve._http_json")
    def test_official_lyrics_by_source(self, http_json):
        def response(url, _headers):
            if "music.163.com" in url:
                return {"lrc": {"lyric": "[00:01.00]网易歌词"}}
            return {"lyric": "[00:02.00]QQ歌词"}

        http_json.side_effect = response
        self.assertEqual(serve.music_lyrics("netease", "297839"), "[00:01.00]网易歌词")
        self.assertEqual(serve.music_lyrics("tencent", "0003FhfU2GR1tu"), "[00:02.00]QQ歌词")
        self.assertEqual(http_json.call_count, 2)

    def test_lyric_proxy_rejects_untrusted_or_mismatched_urls(self):
        urls = [
            "https://example.com/meting/api?server=kugou&type=lrc&id=abc",
            "https://api.i-meto.com/meting/api?server=kugou&type=url&id=abc",
            "http://api.i-meto.com/meting/api?server=kugou&type=lrc&id=abc",
            "https://api.i-meto.com/meting/api?server=kugou&type=lrc&id=other",
        ]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                serve.music_lyrics("kugou", "abc", url)

    def test_unsupported_source_without_lyric_url_returns_empty(self):
        self.assertEqual(serve.music_lyrics("migu", "600929000006724407"), "")


if __name__ == "__main__":
    unittest.main()
