from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from astrbot.api import logger

from .storage import ImageStore, sha256_file

MIN_SLICE_SIZE = 16384
MAX_SLICE_SIZE = 4 * 1024 * 1024
FALLBACK_ALBUM_NAME = "群相册"
ALBUM_CARD_KEYWORDS = ("相册", "album", "qzone", "qun_album", "上传了")
QZONE_UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Mobile Safari/537.36"
RETRYABLE_QZONE_RETS = {-922, -115}
UPLOAD_RETRY_DELAYS = (2.5, 4.0)

_LAST_BATCH_ID = 0


class QzoneUploadError(RuntimeError):
    """Qzone 群相册上传失败异常，保留 ret 码以便判断是否可重试。"""

    def __init__(self, message: str, *, ret: int | None = None) -> None:
        super().__init__(message)
        self.ret = ret

    @property
    def retryable(self) -> bool:
        return self.ret in RETRYABLE_QZONE_RETS


def _coerce_ret(raw: Any) -> int | None:
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _next_batch_id() -> int:
    global _LAST_BATCH_ID
    _LAST_BATCH_ID = max(int(time.time()), _LAST_BATCH_ID + 1)
    return _LAST_BATCH_ID


def _calc_bkn(key: str) -> str:
    value = 5381
    for ch in key:
        value = value + (value << 5) + ord(ch)
    return str(value & 2147483647)


def _parse_cookie_str(cookie_str: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key and value:
            parsed[key] = value
    return parsed


def _normalize_album_list(raw: Any) -> tuple[list[dict[str, Any]], str, bool]:
    """解析 NapCat get_qun_album_list 返回值，兼容多种包装层。"""
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)], "", False
    if not isinstance(raw, dict):
        return [], "", False
    if isinstance(raw.get("data"), dict):
        raw = raw["data"]
    albums = raw.get("album_list") or raw.get("albums") or []
    if not isinstance(albums, list):
        albums = []
    attach_info = str(raw.get("attach_info") or "")
    has_more = bool(raw.get("has_more", False))
    return [item for item in albums if isinstance(item, dict)], attach_info, has_more


def _resolve_slice_size(raw_size: Any) -> int:
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        return MIN_SLICE_SIZE
    if size < MIN_SLICE_SIZE:
        return MIN_SLICE_SIZE
    return min(size, MAX_SLICE_SIZE)


def _extract_album_id_from_resp(resp: Any) -> str:
    """尝试从 Qzone 上传响应中提取实际写入的 album_id。"""
    if not isinstance(resp, dict):
        return ""
    data = resp.get("data")
    if not isinstance(data, dict):
        return ""
    biz = data.get("biz")
    if isinstance(biz, dict):
        for key in ("sAlbumID", "album_id", "albumid"):
            val = biz.get(key)
            if val not in (None, ""):
                return str(val)
    for key in ("sAlbumID", "album_id", "albumid"):
        val = data.get(key)
        if val not in (None, ""):
            return str(val)
    return ""


def _resolve_target_album(
    all_albums: list[dict[str, Any]],
    meta: dict[str, Any],
) -> tuple[str, str, bool]:
    """返回 (album_id, album_name, should_create)。"""
    cached_id = str(meta.get("album_id") or "").strip()
    if cached_id:
        for album in all_albums:
            if str(album.get("album_id") or "") == cached_id:
                name = str(album.get("album_name") or album.get("name") or meta.get("album_name") or "")
                return cached_id, name, False
        logger.info(f"已绑定的相册 ID 已失效，将重新创建并绑定 (old_id={cached_id})")
    return "", "", True


class QzoneAlbumSyncer:
    """封装 QQ 群相册查询、首次自动建册并永久绑定 ID 及直写描述上传逻辑。"""

    def __init__(self, store: ImageStore) -> None:
        self.store = store
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, group_id: str) -> asyncio.Lock:
        lock = self._locks.get(group_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[group_id] = lock
        return lock

    @staticmethod
    async def fetch_album_list(bot: Any, group_id: str) -> list[dict[str, Any]]:
        albums: list[dict[str, Any]] = []
        attach_info = ""
        seen_attach: set[str] = set()
        for _ in range(10):
            raw = await bot.api.call_action(
                "get_qun_album_list",
                group_id=str(group_id),
                attach_info=attach_info,
            )
            page_albums, next_attach, has_more = _normalize_album_list(raw)
            albums.extend(page_albums)
            if not has_more or not next_attach or next_attach in seen_attach:
                break
            seen_attach.add(next_attach)
            attach_info = next_attach
        return albums

    @staticmethod
    async def _get_qzone_auth(bot: Any, uin: str) -> tuple[str, str, str]:
        """从 NapCat 获取 qzone.qq.com 登录态 Cookie（不输出敏感字段）。"""
        skey = ""
        p_skey = ""
        for domain in ("qzone.qq.com", "h5.qzone.qq.com"):
            try:
                res = await bot.api.call_action("get_cookies", domain=domain)
            except Exception as err:
                logger.warning(f"get_cookies({domain}) 失败: {err}")
                continue
            cookie_str = str(res.get("cookies") or "") if isinstance(res, dict) else ""
            kv = _parse_cookie_str(cookie_str)
            if not skey and kv.get("skey"):
                skey = kv["skey"]
            if not p_skey and kv.get("p_skey"):
                p_skey = kv["p_skey"]
            if skey and p_skey:
                break
        if not p_skey:
            raise RuntimeError("未能从 NapCat 获取 qzone.qq.com 的 p_skey")
        g_tk = _calc_bkn(skey or p_skey)
        cookie_header = f"p_uin=o{uin}; p_skey={p_skey}; skey={skey}; uin=o{uin}"
        return cookie_header, p_skey, g_tk

    @staticmethod
    async def _fetch_recent_group_msgs(bot: Any, group_id: str, count: int = 15) -> tuple[set[str], list[dict[str, Any]]]:
        raw = await bot.api.call_action(
            "get_group_msg_history",
            group_id=str(group_id),
            count=count,
        )
        msgs: list[dict[str, Any]] = []
        if isinstance(raw, dict) and isinstance(raw.get("messages"), list):
            msgs = [item for item in raw["messages"] if isinstance(item, dict)]
        elif isinstance(raw, list):
            msgs = [item for item in raw if isinstance(item, dict)]
        ids = {str(msg.get("message_id")) for msg in msgs if msg.get("message_id") not in (None, "")}
        return ids, msgs

    @staticmethod
    def _flatten_strings(node: Any) -> list[str]:
        if isinstance(node, str):
            stripped = node.strip()
            if stripped.startswith(("{", "[")):
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    return [node]
                return [node, *QzoneAlbumSyncer._flatten_strings(parsed)]
            return [node]
        if isinstance(node, dict):
            out: list[str] = []
            for value in node.values():
                out.extend(QzoneAlbumSyncer._flatten_strings(value))
            return out
        if isinstance(node, list):
            out: list[str] = []
            for item in node:
                out.extend(QzoneAlbumSyncer._flatten_strings(item))
            return out
        return [str(node)]

    @classmethod
    def _is_album_feed_card(cls, msg: dict[str, Any], bot_uin: str, album_name: str = "") -> bool:
        sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
        user_id = str(msg.get("user_id") or sender.get("user_id") or "")
        if not bot_uin or user_id != str(bot_uin):
            return False
        segments = msg.get("message")
        if not isinstance(segments, list):
            return False
        keywords = list(ALBUM_CARD_KEYWORDS)
        if album_name:
            keywords.append(album_name)
        for seg in segments:
            if not isinstance(seg, dict) or str(seg.get("type") or "") not in ("json", "xml"):
                continue
            combined = "\n".join(cls._flatten_strings(seg.get("data"))).lower()
            if any(keyword.lower() in combined for keyword in keywords):
                return True
        return False

    @classmethod
    async def _recall_new_album_cards(
        cls,
        bot: Any,
        group_id: str,
        bot_uin: str,
        album_name: str,
        before_ids: set[str],
    ) -> int:
        recalled = 0
        recalled_ids: set[str] = set()
        for wait_sec in (1.8, 2.2):
            await asyncio.sleep(wait_sec)
            try:
                _, msgs = await cls._fetch_recent_group_msgs(bot, group_id, count=15)
            except Exception as err:
                logger.warning(f"拉取群历史消息失败，跳过撤回相册卡片 ({group_id}): {err}")
                return recalled
            for msg in msgs:
                mid = msg.get("message_id")
                if mid in (None, ""):
                    continue
                mid_str = str(mid)
                if mid_str in before_ids or mid_str in recalled_ids:
                    continue
                if not cls._is_album_feed_card(msg, bot_uin, album_name):
                    continue
                try:
                    await bot.api.call_action("delete_msg", message_id=int(mid))
                    recalled_ids.add(mid_str)
                    recalled += 1
                    logger.info(f"已撤回群相册卡片消息 ({group_id}, msg_id={mid_str})")
                except Exception as err:
                    logger.warning(f"撤回群相册卡片失败 ({group_id}, msg_id={mid_str}): {err}")
            if recalled > 0:
                break
        return recalled

    @classmethod
    async def _bind_created_album(
        cls,
        bot: Any,
        group_id: str,
        before_album_ids: set[str],
        resp_album_id: str,
    ) -> tuple[str, str]:
        await asyncio.sleep(1.0)
        try:
            all_albums_after = await cls.fetch_album_list(bot, group_id)
        except Exception as err:
            logger.warning(f"上传后复查相册列表失败 ({group_id}): {err}")
            return resp_album_id, ""

        picked = None
        if resp_album_id:
            picked = next((a for a in all_albums_after if str(a.get("album_id") or "") == resp_album_id), None)
        if not picked:
            new_albums = [
                a for a in all_albums_after
                if a.get("album_id") and str(a.get("album_id")) not in before_album_ids
            ]
            if new_albums:
                picked = new_albums[0]

        if picked:
            album_id = str(picked.get("album_id") or "")
            album_name = str(picked.get("album_name") or picked.get("name") or "")
            logger.info(f"已永久绑定新建群相册 ({group_id}): name={album_name}, id={album_id}")
            return album_id, album_name
        if resp_album_id:
            logger.info(f"已从上传响应永久绑定群相册 ID ({group_id}): id={resp_album_id}")
            return resp_album_id, ""
        logger.warning(f"上传完成但未检测到新增相册 ID ({group_id})")
        return "", ""

    @classmethod
    async def _upload_single_with_desc(
        cls,
        bot: Any,
        uin: str,
        group_id: str,
        album_id: str,
        album_name: str,
        filepath: Path,
        pic_desc: str,
    ) -> tuple[int, str]:
        """直接调用 Qzone sliceUpload 接口上传单张群相册图片，写入 sPicTitle 与 sPicDesc。"""
        file_bytes = await asyncio.to_thread(filepath.read_bytes)
        file_len = len(file_bytes)
        pic_md5 = hashlib.md5(file_bytes).hexdigest()
        batch_id = _next_batch_id()
        now_ts = int(time.time())

        cookie_header, p_skey, g_tk = await cls._get_qzone_auth(bot, uin)

        control_body = {
            "control_req": [
                {
                    "uin": uin,
                    "token": {"type": 4, "data": p_skey, "appid": 5},
                    "appid": "qun",
                    "checksum": pic_md5,
                    "check_type": 0,
                    "file_len": file_len,
                    "env": {"refer": "qzone", "deviceInfo": "h5"},
                    "model": 0,
                    "cmd": "FileUpload",
                    "biz_req": {
                        "sPicTitle": pic_desc,
                        "sPicDesc": pic_desc,
                        "sAlbumName": album_name,
                        "sAlbumID": album_id,
                        "iAlbumTypeID": 0,
                        "iBitmap": 0,
                        "iUploadType": 0,
                        "iUpPicType": 0,
                        "iBatchID": batch_id,
                        "sPicPath": "",
                        "iPicWidth": 0,
                        "iPicHight": 0,
                        "iWaterType": 0,
                        "iDistinctUse": 0,
                        "iUploadTime": now_ts,
                        "iNeedFeeds": 0,
                        "mapExt": {"appid": "qun", "userid": str(group_id)},
                        "stExtendInfo": {
                            "mapParams": {
                                "photo_num": "1",
                                "video_num": "0",
                                "batch_num": "1",
                            }
                        },
                        "mutliPicInfo": {
                            "iBatUploadNum": "1",
                            "iCurUpload": "0",
                            "iSuccNum": 0,
                            "iFailNum": 0,
                        },
                    },
                    "session": "",
                    "asy_upload": 0,
                }
            ]
        }

        ctrl_url = f"https://h5.qzone.qq.com/webapp/json/sliceUpload/FileBatchControl/{pic_md5}?g_tk={g_tk}"
        headers = {
            "Cookie": cookie_header,
            "Content-Type": "application/json",
            "Referer": "https://h5.qzone.qq.com/",
            "User-Agent": QZONE_UA,
        }

        async with httpx.AsyncClient(timeout=30) as client:
            ctrl_resp = await client.post(ctrl_url, json=control_body, headers=headers)
            ctrl_resp.raise_for_status()
            ctrl_data = ctrl_resp.json()

            data_obj = ctrl_data.get("data") if isinstance(ctrl_data, dict) else None
            if not isinstance(data_obj, dict) or not data_obj.get("session"):
                if isinstance(data_obj, dict) and data_obj.get("flag") == 1:
                    logger.info(f"Qzone 群相册秒传完成 ({group_id}/{pic_desc})")
                    return batch_id, _extract_album_id_from_resp(ctrl_data)
                ret = _coerce_ret(ctrl_data.get("ret") if isinstance(ctrl_data, dict) else None)
                msg = ctrl_data.get("msg") if isinstance(ctrl_data, dict) else str(ctrl_data)[:200]
                raise QzoneUploadError(f"创建群相册会话失败: ret={ret}, msg={msg}", ret=ret)

            session = str(data_obj["session"])
            slice_size = _resolve_slice_size(data_obj.get("slice_size"))

            slices: list[tuple[int, int, int]] = []
            seq = 0
            offset = 0
            while offset < file_len:
                end = min(offset + slice_size, file_len)
                slices.append((seq, offset, end))
                offset = end
                seq += 1

            upload_headers = {
                "Cookie": cookie_header,
                "Referer": "https://h5.qzone.qq.com/",
                "User-Agent": QZONE_UA,
            }
            resp_album_id = _extract_album_id_from_resp(ctrl_data)
            for s_seq, s_offset, s_end in slices:
                upload_url = (
                    f"https://h5.qzone.qq.com/webapp/json/sliceUpload/FileUpload"
                    f"?seq={s_seq}&retry=0&offset={s_offset}&end={s_end}&total={file_len}&type=form&g_tk={g_tk}"
                )
                form_data = {
                    "uin": uin,
                    "appid": "qun",
                    "session": session,
                    "offset": str(s_offset),
                    "checksum": "",
                    "check_type": "0",
                    "retry": "0",
                    "seq": str(s_seq),
                    "end": str(s_end),
                    "cmd": "FileUpload",
                    "slice_size": str(slice_size),
                    "biz_req.iUploadType": "0",
                }
                files = {"data": ("blob", file_bytes[s_offset:s_end], "application/octet-stream")}
                up_resp = await client.post(upload_url, data=form_data, files=files, headers=upload_headers)
                up_resp.raise_for_status()
                up_json = up_resp.json()
                if up_json.get("ret") != 0:
                    ret = _coerce_ret(up_json.get("ret"))
                    raise QzoneUploadError(
                        f"分片 {s_seq} 上传失败: ret={ret}, msg={up_json.get('msg')}",
                        ret=ret,
                    )
                found_aid = _extract_album_id_from_resp(up_json)
                if found_aid:
                    resp_album_id = found_aid

        return batch_id, resp_album_id

    async def sync_file(
        self,
        bot: Any,
        uin: str,
        group_id: str,
        name: str,
        filepath: Path,
    ) -> tuple[str, str]:
        """将单张本地图片同步到 QQ 群相册。

        返回 (status, message)，status 取值：ok / duplicate / need_create / error。
        """
        group_dir = self.store.get_group_dir(group_id)
        sha256 = await asyncio.to_thread(sha256_file, filepath)

        async with self._get_lock(str(group_id)):
            meta = self.store.load_album_meta(group_dir)
            uploaded = meta["uploaded_hashes"]
            if sha256 in uploaded:
                prev_name = uploaded[sha256].get("name") or name
                return "duplicate", f"群相册已存在同一张图（曾以「{prev_name}」上传），未重复上传"

            try:
                all_albums_before = await self.fetch_album_list(bot, group_id)
            except Exception as err:
                logger.error(f"获取群相册列表失败 ({group_id}): {err}")
                return "error", f"获取群相册列表失败：{err}"

            before_album_ids = {str(a.get("album_id") or "") for a in all_albums_before if a.get("album_id")}
            album_id, album_name, created_attempt = _resolve_target_album(all_albums_before, meta)

            before_msg_ids: set[str] = set()
            try:
                before_msg_ids, _ = await self._fetch_recent_group_msgs(bot, group_id, count=15)
            except Exception as err:
                logger.warning(f"上传前拉取群消息历史失败 ({group_id}): {err}")

            batch_id = 0
            resp_album_id = ""
            upload_attempted = False
            max_attempts = len(UPLOAD_RETRY_DELAYS) + 1
            try:
                for attempt in range(max_attempts):
                    if attempt > 0 and created_attempt and not album_id:
                        try:
                            retry_albums = await self.fetch_album_list(bot, group_id)
                            new_albums = [
                                a for a in retry_albums
                                if a.get("album_id") and str(a.get("album_id")) not in before_album_ids
                            ]
                            if new_albums:
                                album_id = str(new_albums[0].get("album_id") or "")
                                album_name = str(new_albums[0].get("album_name") or new_albums[0].get("name") or "")
                                created_attempt = False
                                logger.info(
                                    f"重试前检测到已创建的群相册，直接复用 ({group_id}): name={album_name}, id={album_id}"
                                )
                        except Exception as check_err:
                            logger.warning(f"重试前复查相册列表失败 ({group_id}): {check_err}")

                    upload_attempted = True
                    try:
                        batch_id, resp_album_id = await self._upload_single_with_desc(
                            bot=bot,
                            uin=uin,
                            group_id=str(group_id),
                            album_id=album_id,
                            album_name=album_name or FALLBACK_ALBUM_NAME,
                            filepath=filepath,
                            pic_desc=name,
                        )
                        break
                    except Exception as err:
                        is_retryable = (
                            (isinstance(err, QzoneUploadError) and err.retryable)
                            or isinstance(err, (httpx.TimeoutException, httpx.TransportError))
                        )
                        if is_retryable and attempt < len(UPLOAD_RETRY_DELAYS):
                            delay = UPLOAD_RETRY_DELAYS[attempt]
                            logger.warning(
                                f"群相册上传临时失败 ({group_id}/{name})，第 {attempt + 1}/{max_attempts} 次: {err}；{delay}s 后重试"
                            )
                            await asyncio.sleep(delay)
                            continue
                        if created_attempt:
                            logger.warning(f"自动新建群相册并上传失败 ({group_id}): {err}")
                            return "need_create", f"自动新建群相册失败（{err}）"
                        logger.error(f"上传群相册失败 ({group_id}/{album_id}): {err}")
                        return "error", f"同步群相册失败：{err}"

                if created_attempt:
                    album_id, album_name = await self._bind_created_album(
                        bot, str(group_id), before_album_ids, resp_album_id
                    )
            finally:
                if upload_attempted:
                    await self._recall_new_album_cards(
                        bot=bot,
                        group_id=str(group_id),
                        bot_uin=uin,
                        album_name=album_name,
                        before_ids=before_msg_ids,
                    )

            if album_id:
                meta["album_id"] = album_id
                meta["album_name"] = album_name
            uploaded[sha256] = {
                "name": name,
                "filename": filepath.name,
                "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "batch_id": str(batch_id),
                "desc_mode": "sPicDesc",
            }
            self.store.save_album_meta(group_dir, meta)

            prefix = "已新建并绑定" if created_attempt and album_id else "已同步到"
            label = f"「{album_name}」" if album_name else "群相册"
            if created_attempt and not album_id:
                return "ok", f"已上传并写入描述「{name}」（未检测到新增相册 ID，请用 /相册 查看）"
            return "ok", f"{prefix}{label}（描述：{name}）"
