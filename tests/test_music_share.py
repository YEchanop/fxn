# -*- coding: utf-8 -*-
"""音乐分享测试：逐首保留音源身份、短链读取与非法内容清理。"""
import os
import shutil
import tempfile
import unittest

import cloud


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


if __name__ == "__main__":
    unittest.main()
