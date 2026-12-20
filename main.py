from __future__ import annotations

import asyncio
import random
from pathlib import Path

import httpx
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Node, Plain, Reply
from astrbot.api.star import Context, Star, StarTools

from .qzone_album import QzoneAlbumSyncer
from .storage import ImageStore, is_valid_name, sha256_file, strip_known_ext

HELP_TEXT = (
    "赛博史官使用说明\n\n"
    "/上传 <名称> [图片]\n"
    "   上传图片到本群图库（无需写后缀）\n"
    "   或直接回复含图片的消息 + /上传 <名称>\n"
    "   启用同步的群会自动同步到群相册并写入图片描述（按内容去重）\n\n"
    "/随机 [关键词]\n"
    "   随机获取一张图片，可选关键词过滤\n\n"
    "/模糊 <关键字>\n"
    "   模糊搜索最匹配的图片\n\n"
    "/列表\n"
    "   查看本群所有图片名称\n\n"
    "/相册\n"
    "   查看当前群的群相册同步状态\n\n"
    "/同步相册 [数量]\n"
    "   将本群未同步的本地图片补传到群相册（可选数量上限，自动去重）\n\n"
    "/改名 <原名称> <新名称>\n"
    "   修改图片名称（无需输入后缀）\n\n"
    "/删除 <名称>\n"
    "   删除指定图片（无需输入后缀）\n\n"
    "/帮助\n"
    "   显示此帮助信息"
)


class RandomImage(Star):
    """群命名图片库插件：支持上传、随机、模糊搜索、列表、改名、删除与 QQ 群相册同步。"""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self.store = ImageStore(StarTools.get_data_dir())
        self.album_syncer = QzoneAlbumSyncer(self.store)

    # ---------- 配置读取 ----------
    @property
    def album_sync_enabled(self) -> bool:
        return bool(self.config.get("album_sync_enabled", True))

    @property
    def album_sync_groups(self) -> set[str]:
        raw = self.config.get("album_sync_groups", [])
        if not isinstance(raw, list):
            return set()
        return {str(gid).strip() for gid in raw if str(gid).strip()}

    def _is_album_sync_active(self, event: AstrMessageEvent, group_id: str) -> bool:
        return (
            self.album_sync_enabled
            and event.get_platform_name() == "aiocqhttp"
            and group_id != "private"
            and str(group_id) in self.album_sync_groups
        )

    async def _sync_if_enabled(
        self,
        event: AstrMessageEvent,
        group_id: str,
        name: str,
        filepath: Path,
    ) -> tuple[str, str]:
        if not self._is_album_sync_active(event, group_id):
            return "disabled", ""
        bot = getattr(event, "bot", None)
        if bot is None:
            return "error", "未获取到协议端连接，跳过群相册同步"
        uin = str(event.get_self_id() or "").strip()
        if not uin:
            return "error", "未获取到机器人 QQ 号，跳过群相册同步"
        return await self.album_syncer.sync_file(
            bot=bot,
            uin=uin,
            group_id=str(group_id),
            name=name,
            filepath=filepath,
        )

    # ---------- 图片获取辅助 ----------
    @staticmethod
    async def _download_image(url: str, path: Path) -> None:
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"无效的图片 URL（缺少 http/https 协议）: {url!r}")
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            path.write_bytes(resp.content)

    @classmethod
    async def _save_incoming_image(cls, comp: Image, filepath: Path) -> str | None:
        """保存消息图片到本地；成功返回 None，失败返回错误文案。"""
        url = getattr(comp, "url", "") or ""
        file_ref = getattr(comp, "file", "") or ""
        primary_err: Exception | None = None

        if url:
            try:
                await cls._download_image(url, filepath)
                return None
            except Exception as err:
                primary_err = err
        elif file_ref and Path(file_ref).exists():
            filepath.write_bytes(Path(file_ref).read_bytes())
            return None

        try:
            tmp_path = await comp.convert_to_file_path()
            filepath.write_bytes(Path(tmp_path).read_bytes())
            return None
        except Exception as fallback_err:
            if primary_err is not None:
                logger.error(f"下载图片失败: {primary_err}, convert_to_file_path 也失败: {fallback_err}")
                return f"下载图片失败：{primary_err}"
            logger.error(f"convert_to_file_path 失败: {fallback_err}")
            return "无法获取图片数据，请确认图片有效"

    @staticmethod
    async def _extract_reply_images(event: AstrMessageEvent) -> list[dict]:
        reply_comps = [c for c in event.message_obj.message if isinstance(c, Reply)]
        if not reply_comps or event.get_platform_name() != "aiocqhttp":
            return []
        try:
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                AiocqhttpMessageEvent,
            )

            if not isinstance(event, AiocqhttpMessageEvent):
                return []
            reply_id = getattr(reply_comps[0], "id", None)
            if not reply_id:
                return []
            ret = await event.bot.api.call_action("get_msg", message_id=int(reply_id))
            raw_segments = ret.get("message", [])
            result = []
            for seg in raw_segments:
                if seg.get("type") == "image":
                    data = seg.get("data", {})
                    result.append({"url": data.get("url", ""), "file": data.get("file", "")})
            return result
        except Exception as err:
            logger.warning(f"获取引用消息图片失败: {err}")
            return []

    # ==================== 上传（支持引用消息 + 同步群相册） ====================
    @filter.command("上传")
    async def upload(self, event: AstrMessageEvent, name: str = ""):
        """上传图片：/上传 <名称> [图片] 或 回复含图片的消息发送 /上传 <名称>"""
        name = strip_known_ext(name.strip())
        if not name:
            yield event.plain_result("请指定图片名称\n用法：/上传 <名称> [图片]")
            event.stop_event()
            return
        if not is_valid_name(name):
            yield event.plain_result("图片名称无效，请勿包含 /、\\ 或 ..")
            event.stop_event()
            return

        image_components = [c for c in event.message_obj.message if isinstance(c, Image)]
        if not image_components:
            for item in await self._extract_reply_images(event):
                image_components.append(Image(file=item.get("file", "") or "", url=item.get("url", "") or ""))

        if not image_components:
            yield event.plain_result("请附带一张图片（可直接发送或引用含图片的消息）")
            event.stop_event()
            return

        group_id = event.get_group_id() or "private"
        group_dir = self.store.get_group_dir(group_id)
        index = self.store.load_index(group_dir)

        base_name = name
        suffix_num = 1
        while name in index:
            name = f"{base_name}_{suffix_num}"
            suffix_num += 1

        filename = f"{name}.jpg"
        filepath = group_dir / filename
        err_msg = await self._save_incoming_image(image_components[0], filepath)
        if err_msg:
            yield event.plain_result(err_msg)
            event.stop_event()
            return

        index[name] = filename
        self.store.save_index(group_dir, index)

        _, sync_msg = await self._sync_if_enabled(event, group_id, name, filepath)
        if sync_msg:
            yield event.plain_result(f"图片「{name}」上传成功\n{sync_msg}")
        else:
            yield event.plain_result(f"图片「{name}」上传成功")

    # ==================== 群相册状态与补同步 ====================
    @filter.command("相册")
    async def album_status(self, event: AstrMessageEvent):
        """查看当前群的群相册同步状态"""
        group_id = event.get_group_id() or "private"
        if group_id == "private":
            yield event.plain_result("私聊不支持群相册同步")
            event.stop_event()
            return

        group_dir = self.store.get_group_dir(group_id)
        index = self.store.load_index(group_dir)
        meta = self.store.load_album_meta(group_dir)
        uploaded = meta["uploaded_hashes"]

        synced_local = 0
        for filename in index.values():
            fp = group_dir / filename
            if fp.exists():
                try:
                    if sha256_file(fp) in uploaded:
                        synced_local += 1
                except Exception:
                    pass

        enabled = self._is_album_sync_active(event, group_id)
        cached_aid = str(meta.get("album_id") or "").strip()
        lines = [
            f"群号：{group_id}",
            f"自动同步：{'已启用' if enabled else '未启用'}",
            f"已绑定相册 ID：{cached_aid or '（未绑定）'}",
            "附名方式：上传时直写图片描述（sPicTitle / sPicDesc）",
            f"本地图片：{len(index)} 张（已同步 {synced_local} 张 / 未同步 {len(index) - synced_local} 张）",
            f"历史去重记录：{len(uploaded)} 条",
        ]

        if event.get_platform_name() == "aiocqhttp":
            try:
                albums = await self.album_syncer.fetch_album_list(event.bot, group_id)
                bound = next((a for a in albums if cached_aid and str(a.get("album_id") or "") == cached_aid), None)
                if bound:
                    bname = str(bound.get("album_name") or bound.get("name") or "")
                    lines.append(f"QQ 相册状态：已绑定「{bname}」（ID: {cached_aid}）")
                elif cached_aid:
                    lines.append("QQ 相册状态：已绑定的相册 ID 不存在，下次上传/同步将重新创建并绑定")
                else:
                    lines.append("QQ 相册状态：未绑定，首次上传/同步时将自动创建并永久绑定")
            except Exception as err:
                lines.append(f"QQ 相册状态：查询失败（{err}）")

        yield event.plain_result("\n".join(lines))

    @filter.command("同步相册")
    async def sync_album(self, event: AstrMessageEvent, count: str = ""):
        """将本群尚未同步到群相册的本地图片逐张补同步：/同步相册 [数量]"""
        group_id = event.get_group_id() or "private"
        if not self._is_album_sync_active(event, group_id):
            yield event.plain_result(
                f"当前群未启用群相册同步（启用群：{sorted(self.album_sync_groups) or '无'}）"
            )
            event.stop_event()
            return

        limit: int | None = None
        count_str = count.strip()
        if count_str:
            if not count_str.isdigit() or int(count_str) <= 0:
                yield event.plain_result("数量参数无效\n用法：/同步相册 [数量]（填正整数，不填则同步全部未上传图片）")
                event.stop_event()
                return
            limit = int(count_str)

        group_dir = self.store.get_group_dir(group_id)
        index = self.store.load_index(group_dir)
        names = self.store.list_names(group_dir)
        if not names:
            yield event.plain_result("本群暂无本地图片")
            event.stop_event()
            return

        meta = self.store.load_album_meta(group_dir)
        uploaded = meta["uploaded_hashes"]
        pending: list[tuple[str, Path]] = []
        for name in names:
            fp = group_dir / index[name]
            if not fp.exists():
                continue
            if await asyncio.to_thread(sha256_file, fp) not in uploaded:
                pending.append((name, fp))

        if not pending:
            yield event.plain_result("本群所有本地图片均已同步过群相册，无需重复上传")
            event.stop_event()
            return

        total_pending = len(pending)
        if limit is not None and limit < total_pending:
            pending = pending[:limit]
            yield event.plain_result(f"开始补同步 {len(pending)} 张未上传图片到群相册（待同步共 {total_pending} 张）…")
        else:
            yield event.plain_result(f"开始补同步 {len(pending)} 张未上传图片到群相册…")

        ok_cnt = 0
        dup_cnt = 0
        fail_notes: list[str] = []
        for idx, (name, fp) in enumerate(pending):
            status, msg = await self._sync_if_enabled(event, group_id, name, fp)
            if status == "ok":
                ok_cnt += 1
            elif status == "duplicate":
                dup_cnt += 1
            elif status == "need_create":
                fail_notes.append(msg)
                break
            else:
                fail_notes.append(f"{name}: {msg}")
            if idx + 1 < len(pending):
                await asyncio.sleep(2.0)

        remaining = max(0, total_pending - ok_cnt - dup_cnt)
        summary = [f"补同步完成：成功 {ok_cnt} 张，跳过重复 {dup_cnt} 张，剩余未同步 {remaining} 张"]
        if fail_notes:
            summary.append("失败/提示：\n" + "\n".join(fail_notes[:5]))
        yield event.plain_result("\n".join(summary))

    # ==================== 随机 ====================
    @filter.command("随机")
    async def random_img(self, event: AstrMessageEvent, keyword: str = ""):
        """随机图片：/随机 或 /随机 <关键词>"""
        group_id = event.get_group_id() or "private"
        group_dir = self.store.get_group_dir(group_id)
        images = self.store.list_names(group_dir)
        if not images:
            yield event.plain_result("本群暂无图片")
            event.stop_event()
            return

        keyword = keyword.strip()
        if keyword:
            filtered = [name for name in images if keyword in name]
            if not filtered:
                yield event.plain_result(f"未找到包含「{keyword}」的图片")
                event.stop_event()
                return
            chosen = random.choice(filtered)
        else:
            chosen = random.choice(images)

        path = self.store.get_image_path(group_dir, chosen)
        if path and path.exists():
            yield event.chain_result([Image.fromFileSystem(str(path)), Plain(chosen)])
        else:
            yield event.plain_result("图片文件丢失")

    # ==================== 模糊 ====================
    @filter.command("模糊")
    async def fuzzy(self, event: AstrMessageEvent, keyword: str = ""):
        """模糊搜索：/模糊 <关键字>"""
        keyword = keyword.strip()
        if not keyword:
            yield event.plain_result("请输入关键字\n用法：/模糊 <关键字>")
            event.stop_event()
            return

        group_id = event.get_group_id() or "private"
        group_dir = self.store.get_group_dir(group_id)
        path, matched_name = self.store.fuzzy_find(group_dir, keyword)
        if not path:
            yield event.plain_result(f"未找到与「{keyword}」匹配的图片")
            event.stop_event()
            return

        if path.exists():
            yield event.chain_result([Image.fromFileSystem(str(path)), Plain(matched_name or "")])
        else:
            yield event.plain_result("图片文件丢失")

    # ==================== 列表 ====================
    @filter.command("列表")
    async def list_images(self, event: AstrMessageEvent):
        """列出图片：/列表"""
        group_id = event.get_group_id() or "private"
        group_dir = self.store.get_group_dir(group_id)
        images = self.store.list_names(group_dir)
        if not images:
            yield event.plain_result("暂无图片")
            event.stop_event()
            return

        total = len(images)
        full_msg = "\n".join(images) + f"\n\n共 {total} 张"
        if event.get_platform_name() == "aiocqhttp":
            try:
                node = Node(
                    uin=int(event.get_self_id()),
                    name=f"图片列表（共 {total} 张）",
                    content=[Plain(full_msg)],
                )
                yield event.chain_result([node])
                return
            except Exception as err:
                logger.warning(f"合并转发失败，降级为文本: {err}")
        yield event.plain_result(full_msg)

    # ==================== 改名 ====================
    @filter.command("改名")
    async def rename(self, event: AstrMessageEvent, old_name: str = "", new_name: str = ""):
        """重命名图片：/改名 <原名称> <新名称>（无需输入文件后缀）"""
        old_name = strip_known_ext(old_name.strip())
        new_name = strip_known_ext(new_name.strip())
        if not old_name or not new_name:
            yield event.plain_result("用法：/改名 <原名称> <新名称>（无需输入后缀）")
            event.stop_event()
            return
        if not is_valid_name(old_name) or not is_valid_name(new_name):
            yield event.plain_result("图片名称无效，请提供纯名称（无需后缀，勿含 /、\\ 或 ..）")
            event.stop_event()
            return
        if old_name == new_name:
            yield event.plain_result("新旧名称相同，无需修改")
            event.stop_event()
            return

        group_id = event.get_group_id() or "private"
        group_dir = self.store.get_group_dir(group_id)
        index = self.store.load_index(group_dir)
        if old_name not in index:
            yield event.plain_result(f"未找到图片「{old_name}」")
            event.stop_event()
            return
        if new_name in index:
            yield event.plain_result(f"名称「{new_name}」已存在，请换一个名称")
            event.stop_event()
            return

        old_filename = index[old_name]
        old_path = group_dir / old_filename
        suffix = Path(old_filename).suffix or ".jpg"
        new_filename = f"{new_name}{suffix}"
        new_path = group_dir / new_filename

        if old_path.exists():
            try:
                old_path.rename(new_path)
            except Exception as err:
                logger.error(f"文件重命名失败: {err}")
                yield event.plain_result(f"文件重命名失败：{err}")
                event.stop_event()
                return
            actual_filename = new_filename
        else:
            actual_filename = old_filename

        del index[old_name]
        index[new_name] = actual_filename
        self.store.save_index(group_dir, index)
        yield event.plain_result(f"图片「{old_name}」已成功更名为「{new_name}」")

    # ==================== 删除 ====================
    @filter.command("删除")
    async def delete(self, event: AstrMessageEvent, name: str = ""):
        """删除图片：/删除 <名称>（无需输入后缀）"""
        name = strip_known_ext(name.strip())
        if not name:
            yield event.plain_result("请指定图片名称\n用法：/删除 <名称>（无需输入后缀）")
            event.stop_event()
            return
        if not is_valid_name(name):
            yield event.plain_result("请指定有效的图片名称")
            event.stop_event()
            return

        group_id = event.get_group_id() or "private"
        group_dir = self.store.get_group_dir(group_id)
        index = self.store.load_index(group_dir)
        if name not in index:
            yield event.plain_result(f"未找到图片「{name}」")
            event.stop_event()
            return

        file_path = group_dir / index[name]
        if file_path.exists():
            file_path.unlink()
        del index[name]
        self.store.save_index(group_dir, index)
        yield event.plain_result(f"图片「{name}」已删除")

    # ==================== 帮助 ====================
    @filter.command("帮助")
    async def help_cmd(self, event: AstrMessageEvent):
        """显示帮助：/帮助"""
        yield event.plain_result(HELP_TEXT)

    async def terminate(self) -> None:
        logger.info("插件已卸载")
