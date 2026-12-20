import asyncio
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

# 允许在没有完整 AstrBot 运行时的环境中直接运行单测
if "astrbot.api" not in sys.modules:
    import logging

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    api_mod.logger = logging.getLogger("astrbot_plugin_random_image.test")
    astrbot_mod.api = api_mod
    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(PLUGIN_ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from astrbot_plugin_random_image.qzone_album import (  # noqa: E402
    QzoneAlbumSyncer,
    QzoneUploadError,
    _calc_bkn,
    _extract_album_id_from_resp,
    _normalize_album_list,
    _parse_cookie_str,
    _resolve_slice_size,
    _resolve_target_album,
)
from astrbot_plugin_random_image.storage import (  # noqa: E402
    ImageStore,
    is_valid_name,
    sha256_file,
    strip_known_ext,
)


class _FakeApi:
    def __init__(self, handler):
        self._handler = handler

    async def call_action(self, action, **kwargs):
        return await self._handler(action, **kwargs)


class _FakeBot:
    def __init__(self, handler):
        self.api = _FakeApi(handler)


class StorageTests(unittest.TestCase):
    def test_name_validation_and_ext_strip(self):
        self.assertTrue(is_valid_name("测试图1"))
        self.assertFalse(is_valid_name(""))
        self.assertFalse(is_valid_name("../evil"))
        self.assertFalse(is_valid_name("a/b"))
        self.assertFalse(is_valid_name(r"a\b"))
        self.assertFalse(is_valid_name("a\x00b"))
        self.assertEqual(strip_known_ext("图1.jpg"), "图1")
        self.assertEqual(strip_known_ext("图1.PNG"), "图1")
        self.assertEqual(strip_known_ext("图1.note"), "图1.note")

    def test_store_roundtrip_and_fuzzy(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ImageStore(Path(tmp))
            gd = store.get_group_dir("10001")
            p1 = gd / "猫猫.jpg"
            p2 = gd / "爱美1.jpg"
            p1.write_bytes(b"cat-bytes")
            p2.write_bytes(b"aimi-bytes")
            store.save_index(gd, {"猫猫": "猫猫.jpg", "爱美1": "爱美1.jpg"})
            self.assertEqual(store.list_names(gd), ["爱美1", "猫猫"])
            matched_path, matched_name = store.fuzzy_find(gd, "爱美")
            self.assertEqual(matched_name, "爱美1")
            self.assertEqual(matched_path, p2)
            self.assertEqual(len(sha256_file(p1)), 64)
            meta = store.load_album_meta(gd)
            self.assertEqual(meta, {"album_id": "", "album_name": "", "uploaded_hashes": {}})
            meta["album_id"] = "ALB1"
            store.save_album_meta(gd, meta)
            self.assertEqual(store.load_album_meta(gd)["album_id"], "ALB1")


class QzoneAlbumTests(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(_parse_cookie_str("uin=o123; skey=@abc; p_skey=xyz; bad"), {"uin": "o123", "skey": "@abc", "p_skey": "xyz"})
        self.assertTrue(_calc_bkn("@abc").isdigit())
        self.assertEqual(_resolve_slice_size(0), 16384)
        self.assertEqual(_resolve_slice_size(10**9), 4 * 1024 * 1024)
        self.assertEqual(_extract_album_id_from_resp({"data": {"biz": {"sAlbumID": "NEW_ID"}}}), "NEW_ID")
        albums, att, more = _normalize_album_list({"data": {"album_list": [{"album_id": "1"}], "attach_info": "p2", "has_more": True}})
        self.assertEqual(len(albums), 1)
        self.assertEqual(att, "p2")
        self.assertTrue(more)

    def test_resolve_target_album(self):
        all_albums = [{"album_id": "A1", "album_name": "群相册"}]
        self.assertEqual(_resolve_target_album(all_albums, {"album_id": "A1", "album_name": "旧名"}), ("A1", "群相册", False))
        self.assertEqual(_resolve_target_album(all_albums, {"album_id": "DELETED"}), ("", "", True))
        self.assertEqual(_resolve_target_album(all_albums, {}), ("", "", True))

    def test_feed_card_detection(self):
        msg = {
            "user_id": 3800,
            "message": [{"type": "json", "data": {"data": json.dumps({"desc": "上传了1张照片到群相册"})}}],
        }
        self.assertTrue(QzoneAlbumSyncer._is_album_feed_card(msg, "3800"))
        self.assertFalse(QzoneAlbumSyncer._is_album_feed_card(msg, "9999"))
        plain_msg = {"user_id": 3800, "message": [{"type": "text", "data": {"text": "群相册"}}]}
        self.assertFalse(QzoneAlbumSyncer._is_album_feed_card(plain_msg, "3800"))

    def test_create_bind_dedup_and_silent_recall(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                store = ImageStore(Path(tmp))
                gd = store.get_group_dir("10001")
                img_path = gd / "图1.jpg"
                img_path.write_bytes(b"img-data-1")
                syncer = QzoneAlbumSyncer(store)

                state = {"albums": [], "recalled": [], "history_calls": 0}

                async def fake_action(action, **kwargs):
                    if action == "get_qun_album_list":
                        return {"album_list": list(state["albums"]), "attach_info": "", "has_more": False}
                    if action == "get_group_msg_history":
                        state["history_calls"] += 1
                        if state["history_calls"] == 1:
                            return {"messages": [{"message_id": 100, "user_id": 1, "message": []}]}
                        return {
                            "messages": [
                                {"message_id": 100, "user_id": 1, "message": []},
                                {
                                    "message_id": 101,
                                    "user_id": 999,
                                    "message": [{"type": "json", "data": {"data": "群相册"}}],
                                },
                            ]
                        }
                    if action == "delete_msg":
                        state["recalled"].append(kwargs["message_id"])
                        return {}
                    raise AssertionError(f"unexpected action: {action}")

                async def fake_upload(**kwargs):
                    state["albums"].append({"album_id": "NEW123", "album_name": "群相册"})
                    return 77777, ""

                bot = _FakeBot(fake_action)
                with patch.object(QzoneAlbumSyncer, "_upload_single_with_desc", side_effect=fake_upload), \
                     patch("astrbot_plugin_random_image.qzone_album.asyncio.sleep", return_value=None):
                    status, msg = await syncer.sync_file(bot, "999", "10001", "图1", img_path)
                    self.assertEqual(status, "ok")
                    self.assertNotIn("已撤回", msg)
                    self.assertIn("已新建并绑定", msg)
                    self.assertEqual(state["recalled"], [101])
                    saved = store.load_album_meta(gd)
                    self.assertEqual(saved["album_id"], "NEW123")
                    self.assertEqual(saved["album_name"], "群相册")

                    # 同图再次同步必须去重跳过
                    status2, msg2 = await syncer.sync_file(bot, "999", "10001", "图1重复", img_path)
                    self.assertEqual(status2, "duplicate")
                    self.assertIn("未重复上传", msg2)

        asyncio.run(run())

    def test_retry_on_transient_error_and_recall_on_failure(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                store = ImageStore(Path(tmp))
                gd = store.get_group_dir("10002")
                img_path = gd / "图2.jpg"
                img_path.write_bytes(b"img-data-2")
                syncer = QzoneAlbumSyncer(store)

                state = {"albums": [], "attempts": 0, "recalled": [], "history_calls": 0}

                async def fake_action(action, **kwargs):
                    if action == "get_qun_album_list":
                        return {"album_list": list(state["albums"]), "attach_info": "", "has_more": False}
                    if action == "get_group_msg_history":
                        state["history_calls"] += 1
                        if state["history_calls"] == 1:
                            return {"messages": [{"message_id": 200, "user_id": 1, "message": []}]}
                        return {
                            "messages": [
                                {"message_id": 200, "user_id": 1, "message": []},
                                {
                                    "message_id": 201,
                                    "user_id": 999,
                                    "message": [{"type": "json", "data": {"data": "群相册"}}],
                                },
                            ]
                        }
                    if action == "delete_msg":
                        state["recalled"].append(kwargs["message_id"])
                        return {}
                    raise AssertionError(f"unexpected action: {action}")

                async def flaky_upload(**kwargs):
                    state["attempts"] += 1
                    if state["attempts"] == 1:
                        raise QzoneUploadError("分片 0 上传失败: ret=-115", ret=-115)
                    state["albums"].append({"album_id": "RETRY_OK", "album_name": "群相册"})
                    return 88888, ""

                bot = _FakeBot(fake_action)
                with patch.object(QzoneAlbumSyncer, "_upload_single_with_desc", side_effect=flaky_upload), \
                     patch("astrbot_plugin_random_image.qzone_album.asyncio.sleep", return_value=None):
                    status, _ = await syncer.sync_file(bot, "999", "10002", "图2", img_path)
                    self.assertEqual(status, "ok")
                    self.assertEqual(state["attempts"], 2)
                    self.assertEqual(store.load_album_meta(gd)["album_id"], "RETRY_OK")
                    self.assertEqual(state["recalled"], [201])

                # 持续返回 -922 时，即使最终失败也必须在 finally 撤回已发出的卡片
                img_path2 = gd / "图3.jpg"
                img_path2.write_bytes(b"img-data-3")
                state["attempts"] = 0
                state["recalled"] = []
                state["history_calls"] = 0

                async def always_fail(**kwargs):
                    state["attempts"] += 1
                    raise QzoneUploadError("分片 0 上传失败: ret=-922", ret=-922)

                with patch.object(QzoneAlbumSyncer, "_upload_single_with_desc", side_effect=always_fail), \
                     patch("astrbot_plugin_random_image.qzone_album.asyncio.sleep", return_value=None):
                    status, _ = await syncer.sync_file(bot, "999", "10002", "图3", img_path2)
                    self.assertEqual(status, "error")
                    self.assertEqual(state["attempts"], 3)
                    self.assertEqual(state["recalled"], [201])

                # 非重试错误应立即返回，不无谓重试
                img_path3 = gd / "图4.jpg"
                img_path3.write_bytes(b"img-data-4")
                state["attempts"] = 0
                state["recalled"] = []
                state["history_calls"] = 0

                async def non_retryable(**kwargs):
                    state["attempts"] += 1
                    raise QzoneUploadError("创建群相册会话失败: ret=-3000", ret=-3000)

                with patch.object(QzoneAlbumSyncer, "_upload_single_with_desc", side_effect=non_retryable), \
                     patch("astrbot_plugin_random_image.qzone_album.asyncio.sleep", return_value=None):
                    status, _ = await syncer.sync_file(bot, "999", "10002", "图4", img_path3)
                    self.assertEqual(status, "error")
                    self.assertEqual(state["attempts"], 1)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
