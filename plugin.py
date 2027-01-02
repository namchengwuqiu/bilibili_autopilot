"""麦麦 SDK v2 入口。定时任务和手动预览共用串行引擎。"""

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

import asyncio
import base64
import contextlib
import json
import re
import sqlite3
import time

import httpx

from maibot_sdk import API, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, HookOrder

from .activity import HistoryHandoff, activity_query, query_activity, reply_message_key
from .client import BiliClient, LoginRequired, PlatformError, visibility_request_timeout
from .config import AutopilotConfig
from .engine import Autopilot, ReadWaiting, generate_decision
from .miniapp import BILI_ARK_COMMAND, build_bili_ark_request, parse_bili_ark_response, validate_bili_ark
from .models import (
    DecisionValidationError,
    ModelContentBlockedError,
    ModelResponseError,
    ModelTimeoutError,
    VideoItem,
    Visibility,
    parse_share_text,
    parse_support,
    polish_prompt,
    share_prompt,
    support_prompt,
)
from .share_context import prepare_group_shares
from .sharing import VideoSharer
from .state import StateStore
from .webui import local_time, record_row, share_outcome


COMMAND_PATTERN = r"^/bili_auto(?:\s+(?P<action>login|preview|replies|start|pause|status|history|logout|ack)(?:\s+(?P<bvid>BV[0-9A-Za-z]{10}))?)?\s*$"


HELP = (
    "/bili_auto login：私聊扫码登录\n/bili_auto preview：手动浏览一轮，只预览\n"
    "/bili_auto replies：检查别人回复并预览是否接话，不实际发送\n"
    "/bili_auto start：恢复运行，由麦麦自主决定刷不刷（publish_enabled 控制是否发布）\n"
    "/bili_auto pause：暂停\n/bili_auto status：状态\n/bili_auto history：最近记录\n"
    "/bili_auto logout：暂停并清除本插件登录态\n"
    "/bili_auto ack BV号：自行核对未知发送结果后解除阻塞，该视频仍不会重发"
)


_Result = TypeVar("_Result")


def _database_busy(exc: sqlite3.OperationalError) -> bool:
    # SQLite 扩展错误码的低 8 位是主错误码。Python 3.10 没有 sqlite_errorcode。
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc).lower().startswith(("database is locked", "database table is locked", "database schema is locked"))


async def _finish_store_operation(operation: Awaitable[_Result]) -> _Result:
    # 取消调度协程不会停止 SQLite 工作线程，卸载前应等当前数据库操作关闭连接。
    worker = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


class BilibiliAutopilotPlugin(MaiBotPlugin):
    config_model = AutopilotConfig
    MANUAL_VISIBILITY_TOTAL_BUDGET = 8.0

    def __init__(self) -> None:
        super().__init__()
        self.client: Optional[BiliClient] = None
        self.engine: Optional[Autopilot] = None
        self.sharer: Optional[VideoSharer] = None
        self._share_targets = "未配置群号，不分享"
        self._scheduler: Optional[asyncio.Task] = None
        self._job: Optional[asyncio.Task] = None
        self._store_tasks: set[asyncio.Task[Any]] = set()
        self._wake = asyncio.Event()
        self._login_qr = ""
        self._job_action = ""
        self._last_operation = "尚未执行页面或聊天指令"
        self._last_operation_ok = True
        self._history_handoff = HistoryHandoff()
        self._last_prune = 0.0

    def _track_store_task(self, task: asyncio.Task[Any]) -> None:
        self._store_tasks.add(task)

        def cleanup(done: asyncio.Task[Any]) -> None:
            self._store_tasks.discard(done)
            if not done.cancelled():
                with contextlib.suppress(Exception):
                    done.exception()

        task.add_done_callback(cleanup)

    async def _run_store_with_timeout(self, func: Callable[..., _Result], *args: Any, timeout: float) -> _Result:
        if timeout <= 0:
            raise asyncio.TimeoutError
        task = asyncio.create_task(asyncio.to_thread(func, *args))
        self._track_store_task(task)
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def on_load(self) -> None:
        data_dir = Path(self.ctx.paths.data_dir)
        self.client = BiliClient(data_dir / "credential.json", logger=self.ctx.logger)
        self.engine = Autopilot(
            self.client, StateStore(data_dir / "state.sqlite3"), lambda: self.config, self._generate, self._persona,
            generate_validated=self._generate_candidates,
        )
        await self.engine.initialize()
        self.sharer = VideoSharer(
            self.engine.store,
            lambda: self.config,
            self.ctx.chat,
            self.ctx.send,
            self.engine.may_publish,
            self._compose_share,
            remember_card=self._remember_group_card,
            compose_card=self._compose_card,
            read_card=self._read_group_card,
        )
        self.engine.share_video = self.sharer.share
        self._share_targets = await self.sharer.targets_summary()
        try:
            await self.client.load()
        except Exception as exc:
            await self.engine.pause(f"本插件凭据读取失败：{type(exc).__name__}，请重新登录")
        self._scheduler = asyncio.create_task(self._schedule())
        self.ctx.logger.info("B站自主浏览插件已加载；publish_enabled=%s", self.config.comment.publish_enabled)

    async def on_unload(self) -> None:
        self._history_handoff.turns.clear()
        # 保留用户的启停选择；取消发布中的任务会留下 pending，重启后要求核对。
        for task in (self._scheduler, self._job):
            if task is not None:
                task.cancel()
        for task in (self._scheduler, self._job):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        # 等待已超时返回但仍在后台线程执行中的 SQLite 读取结束，避免卸载后残留连接。
        for task in list(self._store_tasks):
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task
        if self.client is not None:
            await self.client.close()

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        del scope, config_data, version
        if self.sharer is not None:
            self._share_targets = await self.sharer.targets_summary()
        if self.engine is not None and not self.config.plugin.enabled:
            self._history_handoff.turns.clear()
            if not self.engine.paused or self.engine.pause_kind in {"initial", "login", "disabled"}:
                await self.engine.pause("已在配置中禁用", kind="disabled")
        self._wake.set()

    @HookHandler("maisaka.planner.before_request", mode=HookMode.BLOCKING)
    async def track_history_turn(self, **kwargs: Any) -> Dict[str, Any]:
        if not self.config.plugin.enabled:
            return {"action": "continue"}
        session = str(kwargs.get("session_id") or "")
        items = kwargs.get("items")
        group = self.sharer.group_for_session(session) if self.sharer else ""
        uid = self.client.uid if self.client else ""
        updated, shares = items, {}
        if group and uid and self.engine and isinstance(items, list):
            try:
                updated, shares = await self._run_store_with_timeout(
                    prepare_group_shares, self.engine.store, uid, group, session, items,
                    self.engine.clock(), self.config.browse.timezone, timeout=0.5,
                )
            except (sqlite3.Error, asyncio.TimeoutError) as exc:
                self.ctx.logger.warning("B站群分享上下文读取失败：%s", type(exc).__name__)
            if (not self.config.plugin.enabled or not self.client or self.client.uid != uid
                    or not self.sharer or self.sharer.group_for_session(session) != group):
                return {"action": "continue"}
        self._history_handoff.observe(session, updated)
        turn = self._history_handoff.turns.get(session)
        if turn:
            turn.share_prompts = shares
        self.ctx.logger.debug("B站历史交接：规划绑定 session=%s anchor=%s", session, turn.anchor if turn else "无")
        if updated != items:
            return {"action": "continue", "modified_kwargs": {**kwargs, "items": updated}}
        return {"action": "continue"}

    @HookHandler("maisaka.replyer.before_request", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def inject_history_facts(self, **kwargs: Any) -> Dict[str, Any]:
        if not self.config.plugin.enabled or self.client is None or not self.client.uid:
            self._history_handoff.turns.clear()
            return {"action": "continue"}
        session = str(kwargs.get("session_id") or "")
        message_id = str(kwargs.get("reply_message_id") or "")
        match_text = str(kwargs.get("match_text") or "")
        prompt = self._history_handoff.prompt(session, message_id, self.client.uid, match_text=match_text)
        turn = self._history_handoff.turns.get(session)
        if (not prompt and self.engine is not None and turn is not None
                and turn.revision == 0 and self._history_handoff.matches(turn, message_id, match_text)
                and (query := activity_query(turn.question)) is not None):
            # Planner 可能复用上下文里的旧查询而不再调用工具。回复前补一次只读本地查询，
            # 避免只交接“本轮刚执行工具”的结果；不请求 B 站，也不额外调用模型。
            uid = self.client.uid
            token = self._history_handoff.begin(session)
            result = await asyncio.to_thread(
                query_activity, self.engine.store, uid, now=self.engine.clock(),
                timezone=self.config.browse.timezone, query=query,
                days=1 if re.search(r"今天|刚才|刚刚", turn.question) else 7,
            )
            if self.client.uid == uid and self.config.plugin.enabled:
                self._history_handoff.remember(session, token, uid, result)
                prompt = self._history_handoff.prompt(session, message_id, uid, match_text=match_text)
                self.ctx.logger.info("B站历史交接：回复前已刷新本地记录 records=%s", len(result["records"]))
        # Replyer 可能从消息库重建历史，QQ JSON 不会渲染成正文。直接交接当前回复目标的分享事实。
        turn = self._history_handoff.turns.get(session)
        group = self.sharer.group_for_session(session) if self.sharer else ""
        share_prompt = ""
        if group and turn and (message_id or self._history_handoff.matches(turn, "", match_text)):
            target = reply_message_key(message_id) if message_id else turn.anchor
            share_prompt = turn.share_prompts.get((self.client.uid, group, target), "")
        if not prompt and not share_prompt:
            self.ctx.logger.debug(
                "B站历史交接：回复未匹配 session=%s target=%s anchor=%s cached=%s",
                session, kwargs.get("reply_message_id"), turn.anchor if turn else "无", bool(turn and turn.prompt),
            )
            return {"action": "continue"}
        extra = str(kwargs.get("extra_prompt") or "")
        if prompt and prompt not in extra:
            kwargs["extra_prompt"] = extra + prompt
            self.ctx.logger.info("B站活动查询事实已交给回复模型（当前会话与目标消息匹配）")
        if share_prompt and share_prompt not in extra:
            kwargs["extra_prompt"] = str(kwargs.get("extra_prompt") or "") + share_prompt
            self.ctx.logger.debug("B站群分享已交给回复模型（本群消息匹配）")
        return {"action": "continue", "modified_kwargs": kwargs}

    @Tool(
        "bilibili_autopilot_history",
        brief_description="查询麦麦自己在 B 站刷过什么视频、发过什么评论及跟进回复",
        detailed_description=(
            "当用户问你最近在 B 站/bilibili 刷了什么、看了什么、评论了什么、回复了谁，"
            "或回忆自己刷 B 站的经历时，先用本工具查真实记录再回答。"
            "包括后台自主浏览；不要因为当前聊天没有记录就回答不知道。"
            "这是只读查询，不会刷视频或发评论。"
            "query 用简短标题关键词、UP 主名、评论关键词或 BV 号，不要填整句问题。"
            "最近浏览用 browse，已写的评论用 comments，跟进用 replies，综合用 all。"
            "默认查最近7天；需要更早记录可增大 days，0 表示全部历史。"
            "区分平台已接收、预览草稿、失败与未知结果，仅凭本地回执无法确认公开展示。"
        ),
        parameters={
            "query": {"type": "string", "description": "关键词或 BV 号；留空查询最近记录", "default": ""},
            "kind": {"type": "string", "enum": ["all", "browse", "comments", "replies"], "default": "all"},
            "days": {"type": "integer", "minimum": 0, "maximum": 3650, "default": 7,
                     "description": "最近多少天，0 表示不限时间"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
        },
    )
    async def tool_history(
        self, query: str = "", kind: str = "all", days: int = 7, limit: int = 8, **kwargs: Any
    ) -> Dict[str, Any]:
        session = str(kwargs.get("stream_id") or "")
        token = self._history_handoff.begin(session)
        if not self.config.plugin.enabled:
            return {"success": False, "content": "B站自主浏览插件已禁用，无法查询活动记录。"}
        if self.engine is None or self.client is None or not self.client.uid:
            return {"success": False, "content": "B站插件尚未初始化或未登录，无法确定要查询的账号。"}
        uid = self.client.uid
        try:
            result = await asyncio.to_thread(
                query_activity, self.engine.store, uid, now=self.engine.clock(), timezone=self.config.browse.timezone,
                query=query, kind=kind, days=days, limit=limit,
            )
        except ValueError as exc:
            return {"success": False, "content": str(exc)}
        if self.client.uid != uid or not self.config.plugin.enabled:
            return {"success": False, "content": "查询期间账号或插件状态发生变化，请重新查询。"}
        self._history_handoff.remember(session, token, uid, result)
        self.ctx.logger.info("B站历史交接：查询完成 session=%s bound=%s records=%s",
                             session or "无", token is not None, len(result["records"]))
        return {"success": True, "content": json.dumps(result, ensure_ascii=False)}

    async def _persona(self) -> str:
        profile = await self.ctx.config.get("personality", {})
        if not isinstance(profile, dict):
            raise ValueError("无法读取麦麦人设配置")
        return "\n".join(str(profile.get(key, "")) for key in ("personality", "reply_style"))

    FAST_STAGES = frozenset({"browse_decision", "candidate", "select_candidate", "evidence_review"})

    async def _generate(self, prompt: Any, cfg: AutopilotConfig) -> str:
        return await self._generate_candidates(prompt, cfg)

    async def _generate_candidates(
        self, prompt: Any, cfg: AutopilotConfig, *, parse: Callable[[str], Any] = str, budget: Optional[float] = None,
    ) -> Any:
        # 沿用 Host 任务的输出额度；思考模型可能先消耗大量 token 才返回 JSON 正文。
        response_error = None
        stage = "model_generation"
        if isinstance(prompt, list) and prompt:
            match = re.search(r"\[autopilot:([a-z_]+)\]", str(prompt[0].get("content", "")))
            if match:
                stage = match.group(1)
        attempts = cfg.model.attempts(fast=stage in self.FAST_STAGES)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget if budget is not None else None
        for index, (task_name, model) in enumerate(attempts):
            timeout = cfg.model.timeout_seconds
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ModelTimeoutError("模型判断总时限已到")
                left_attempts = len(attempts) - index
                # 最后一个候选拿走全部剩余预算；存在后续候选时优先给当前候选约 65%（3+ 候选时按比例），
                # 既避免快速任务被拦腰折半误超时，也为回退主模型留足至少 35% 兜底时间。
                share = remaining if left_attempts == 1 else remaining * min(0.65, max(0.35, 1.3 / left_attempts))
                timeout = min(timeout, share)
            started = time.monotonic()
            outcome, reported_usage = "failed", {}
            try:
                # 每个模型单独计时，不能在引擎外层用单模型时限截断整个切换流程。
                kwargs = {"task_name": task_name, "model_name": model} if model else {"model": task_name}
                response = await asyncio.wait_for(
                    self.ctx.llm.generate(prompt, **kwargs, timeout_ms=int((timeout + 5) * 1000)),
                    timeout=timeout,
                )
                if isinstance(response, dict):
                    usage = response.get("usage") if isinstance(response.get("usage"), dict) else response
                    reported_usage = {
                        key: usage[key]
                        for key in (
                            "prompt_tokens",
                            "completion_tokens",
                            "total_tokens",
                            "prompt_cache_hit_tokens",
                            "prompt_cache_miss_tokens",
                        )
                        if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool)
                    }
                if isinstance(response, dict) and response.get("success") is False:
                    # Host 能力接口透传错误描述，插件仅识别错误类别。
                    error = str(response.get("error", ""))
                    if re.search(
                        r'(?:HTTP(?: error)?|error code|status[_ ]code["\']?|状态码|异常响应代码)\s*[:=：]?\s*451\b',
                        error,
                        re.I,
                    ):
                        raise ModelContentBlockedError("模型服务内容审核拦截（HTTP 451）")
                    if re.search(r"timeout|timed[ _-]?out|超时", error, re.I):
                        raise ModelTimeoutError("模型调用超时")
                raw = self._model_text(response)
                try:
                    result = parse(raw)
                except ValueError as exc:
                    if index + 1 == len(attempts):
                        raise
                    # 校验不通过时切换候选；有效的休息、放弃选片或否决复核都属于成功判断。
                    code = exc.code if isinstance(exc, DecisionValidationError) else "format"
                    raise ModelResponseError(f"模型回答未通过格式校验 [{code}]") from None
                outcome = "success"
                return result
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except (asyncio.TimeoutError, httpx.TimeoutException, ModelTimeoutError):
                outcome = "timeout"
                reason = "调用超时"
            except ModelContentBlockedError:
                raise
            except ModelResponseError as exc:
                response_error = exc
                reason = str(exc)
            except Exception as exc:
                # SDK 的 RPC 超时不是 TimeoutError，而是带 E_TIMEOUT 代码的异常。
                if getattr(exc, "code", None) != "E_TIMEOUT":
                    raise
                outcome = "timeout"
                reason = "调用超时"
            finally:
                if self.engine is not None:
                    await _finish_store_operation(
                        asyncio.to_thread(
                            self.engine.store.model_call,
                            self.client.uid if self.client is not None else "",
                            stage, time.time(), time.monotonic() - started, outcome, reported_usage,
                        )
                    )
            if index + 1 < len(attempts):
                self.ctx.logger.warning(
                    "B站模型未返回有效正文 [%s]：%s（候选 %s/%s）；%s；切换下一个模型",
                    stage,
                    model or task_name,
                    index + 1,
                    len(attempts),
                    reason,
                )
        if response_error is not None:
            raise ModelResponseError(f"候选模型未返回有效正文：{response_error}；本次跳过，后续有限重查")
        raise ModelTimeoutError("候选模型均超时，本次跳过；自动运行保持开启，下轮继续")

    async def _remember_group_card(self, stream: Dict[str, Any], message_id: str,
                                   message: Dict[str, Any], text: str) -> None:
        # 群消息已送达。上下文写入失败只记日志，避免改变发送状态或再次发群消息。
        try:
            sender = message.get("sender") or {}
            user_id = str(sender.get("user_id") or stream["account_id"])
            # 回复模型只接收真实聊天消息，保留 QQ 回读的消息编号和发送者。
            result = await self.ctx.call_capability(
                "maisaka.context.append", stream_id=stream["session_id"], message_id=message_id,
                replyable=True, user_info={"user_id": user_id, "user_nickname": sender.get("nickname") or user_id},
                segments=[{"type": "text", "data": text}], source_kind="guided_reply", timeout_ms=10000,
            )
            if not result["success"]:
                self.ctx.logger.warning("B站群分享未同步到上下文（%s）：%s", message_id, result.get("error"))
        except Exception as exc:
            self.ctx.logger.warning("B站群分享未同步到上下文（%s）：%s", message_id, type(exc).__name__)

    async def _read_group_card(self, group_id: str, message_id: str) -> Any:
        # 按真实消息 ID 从群历史回读；SnowLuma 会先向 QQ 拉取该条群消息。
        response = await self.ctx.api.call(
            "adapter.napcat.message.get_group_msg_history", version="1",
            params={"group_id": group_id, "message_id": message_id, "count": 1},
        )
        if not isinstance(response, dict) or response.get("status") != "ok" or response.get("retcode") != 0:
            return None
        data = response.get("data")
        messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list):
            return None
        return next((message for message in messages if isinstance(message, dict)
                     and str(message.get("message_id")) == message_id), None)

    async def _compose_card(self, item: VideoItem) -> str:
        if not item.cover.startswith(("https://", "http://")):
            raise ValueError("视频缺少有效封面，无法生成小程序卡片")
        if item.aid <= 0:
            raise DecisionValidationError("miniapp_ark", "视频缺少 AV 号，无法定位小程序播放页")
        # 原生播放页按 AV 号定位，网页目标使用 B 站官方 b23 视频地址。
        jump_path = f"/pages/video/video?avid={item.aid}"
        video_url = f"https://b23.tv/{item.bvid}"
        version = await self.ctx.api.call("adapter.napcat.system.get_version_info", version="1", params={})
        version_data = version.get("data") if isinstance(version, dict) and version.get("status") == "ok" else None
        app_name = version_data.get("app_name") if isinstance(version_data, dict) else None
        if not isinstance(app_name, str) or not app_name:
            raise DecisionValidationError("miniapp_bridge", "无法识别 QQ 适配服务")
        if app_name.casefold() == "snowluma":
            # SnowLuma 的 get_mini_app_ark 封装未将网页目标或正式版本模板编入请求。
            response = await self.ctx.api.call(
                "adapter.napcat.system.send_packet", version="1",
                params={"cmd": BILI_ARK_COMMAND, "rsp": True, "data": build_bili_ark_request(
                    item.title, item.cover, video_url, jump_path=jump_path, timestamp_ms=time.time_ns() // 1_000_000)},
            )
            if not isinstance(response, dict) or response.get("status") != "ok" or response.get("retcode") != 0:
                raise DecisionValidationError("miniapp_ark", "SnowLuma 未取得 QQ 的卡片签发回执")
            try:
                ark = parse_bili_ark_response(response.get("data"), video_url)
                return json.dumps(ark, ensure_ascii=False, allow_nan=False)
            except ValueError as exc:
                raise DecisionValidationError("miniapp_ark", "QQ 未签发包含有效网页目标的 B 站卡片") from exc
        response = await self.ctx.api.call(
            "adapter.napcat.account.get_mini_app_ark", version="1",
            params={"type": "bili", "title": "哔哩哔哩", "desc": item.title,
                    "picUrl": item.cover, "jumpUrl": jump_path, "webUrl": video_url},
        )
        if not isinstance(response, dict) or response.get("status") != "ok" or response.get("retcode") != 0:
            raise ValueError("QQ 服务未成功生成小程序卡片")
        data = response.get("data")
        card = data.get("data") if isinstance(data, dict) else None
        if isinstance(card, dict) and "ark" in card:
            card = card["ark"]
        ark = json.loads(card) if isinstance(card, str) else card
        validate_bili_ark(ark, video_url)
        # Ark 由 QQ 服务生成并签名，签发后原样发送；跳转字段应在生成时提供。
        encoded = json.dumps(ark, ensure_ascii=False, allow_nan=False)
        return card if isinstance(card, str) else encoded

    async def _compose_share(self, uid: str, item: VideoItem, cfg: AutopilotConfig) -> str:
        assert self.engine is not None
        context = await asyncio.to_thread(self.engine.store.share_context, uid, item.bvid)
        return await self._share_steps(item, context, cfg, generate_validated=self._generate_candidates)

    async def _share_steps(
        self, item: VideoItem, context: Dict[str, Any], cfg: AutopilotConfig,
        *, trace: Optional[Dict[str, Any]] = None, generate_validated: Optional[Callable[..., Awaitable[Any]]] = None,
    ) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + cfg.share.total_timeout_seconds

        def remaining() -> float:
            return max(0.0, deadline - loop.time())

        # 仅独立预览工具提供 trace；运行账号不会额外保存模型原文。
        def record(**values: Any) -> None:
            if trace is not None:
                trace.update(values)

        persona = await asyncio.wait_for(self._persona(), timeout=remaining())
        async def verify(text: str, original: str = "", review_deadline: float = deadline) -> None:
            review = await generate_decision(
                support_prompt(text, context.get("content_evidence", {}), draft=original), cfg, parse_support,
                min(cfg.model.review_timeout_seconds, review_deadline - loop.time()),
                self._generate, generate_validated,
            )
            record(**{"polish_review" if original else "draft_review": review})
            if not review["supported"]:
                raise DecisionValidationError("unsupported_share", review["reason"])

        async def compose_text(prompt: Any, config: AutopilotConfig, until: float) -> str:
            # 为依据复核保留最多三分之一的剩余时间；模型切换也共用生成预算。
            left = until - loop.time()
            budget = left - min(cfg.model.review_timeout_seconds, left / 3)
            return await generate_decision(prompt, config, str, budget, self._generate, generate_validated)

        draft_context = dict(context)
        draft_attempts = []
        for attempt in range(2):
            prompt = share_prompt(item, draft_context, persona=persona, extra_style=cfg.model.extra_style)
            raw = await compose_text(prompt, cfg, deadline)
            record(draft_raw=raw, result_mode="skipped")
            current_attempt: Dict[str, Any] = {"raw": raw}
            draft_attempts.append(current_attempt)
            record(draft_attempts=draft_attempts)
            draft = ""
            try:
                draft = parse_share_text(raw)
                record(draft=draft)
                current_attempt["draft"] = draft
                await verify(draft)
            except ValueError as exc:
                feedback = {"code": getattr(exc, "code", "share_format"), "reason": str(exc)[:300]}
                current_attempt["validation_error"] = feedback
                if trace is not None and "draft_review" in trace:
                    current_attempt["review"] = trace.pop("draft_review")
                if attempt == 1:
                    raise DecisionValidationError(feedback["code"], feedback["reason"]) from None
                # 只修正文案一次，仍使用原内容依据并重新复核；不重试消息发送。
                draft_context.pop("my_comment", None)
                draft_context.pop("reason", None)
                draft_context["validation_feedback"] = feedback
                draft_context["rejected_text"] = draft
                continue
            if trace is not None:
                current_attempt["review"] = trace.get("draft_review")
            break
        if not cfg.share.polish_enabled:
            record(result_mode="disabled")
            return draft
        if self.config != cfg or (self.engine is not None and not self.engine.may_publish()):
            record(result_mode="cancelled")
            return draft  # 最终发送路径仍会复核暂停和配置。
        polish_budget = min(cfg.share.polish_timeout_seconds, remaining())
        if polish_budget <= 0:
            record(result_mode="fallback", fallback_reason="TimeoutError")
            return draft
        polish_cfg = cfg.model_copy(deep=True)
        polish_deadline = min(deadline, loop.time() + polish_budget)
        if cfg.share.polish_model.strip():
            polish_cfg.model.candidates = [cfg.share.polish_model.strip()]

        async def polish() -> str:
            raw = await compose_text(
                polish_prompt(item, context, draft, persona=persona, extra_style=cfg.model.extra_style),
                polish_cfg, polish_deadline,
            )
            record(polish_raw=raw)
            text = parse_share_text(raw)
            record(polish_candidate=text)
            if text == draft:
                record(result_mode="polished")
                return text
            await verify(text, draft, polish_deadline)
            record(result_mode="polished")
            return text

        try:
            return await asyncio.wait_for(polish(), timeout=polish_budget)
        except asyncio.CancelledError:
            raise
        except (ValueError, ModelResponseError, asyncio.TimeoutError) as exc:
            record(result_mode="fallback", fallback_reason=getattr(exc, "code", type(exc).__name__))
            return draft  # 仅回退已通过格式和依据复核的原稿，不发送失败输出。

    @staticmethod
    def _model_text(response: Any) -> str:
        if not isinstance(response, dict) or response.get("success") is False:
            raise ModelResponseError("模型调用失败；请检查麦麦模型服务后重新预览")
        result = response.get("response")
        if not isinstance(result, str) or not result.strip():
            if response.get("reasoning"):
                raise ModelResponseError(
                    "模型只返回了思考内容，没有评论正文；请检查模型任务的最大输出 token 上限后重新预览"
                )
            raise ModelResponseError("模型未返回评论正文；请检查模型服务和任务的最大输出 token 上限后重新预览")
        return result

    async def _maintain_store(self, engine: Autopilot) -> None:
        now, mono = engine.clock(), time.monotonic()
        prune = self._last_prune == 0.0 or mono - self._last_prune >= 21600
        keep_days = self.config.browse.decision_retention_days

        def clean() -> None:
            engine.store.clean_evidence(now)
            if prune:
                engine.store.prune_logs(now, decision_retention_days=keep_days)

        await _finish_store_operation(asyncio.to_thread(clean))
        if prune:
            self._last_prune = mono

    async def _schedule(self) -> None:
        try:
            while True:
                self._wake.clear()
                if self.engine is not None:
                    await self._maintain_store(self.engine)
                if (
                    self.engine is not None
                    and self.engine.paused
                    and self.config.plugin.enabled
                    and self.config.browse.auto_start
                    and self.client is not None
                    and self.client.uid
                    and self.engine.pause_kind in {"initial", "login", "disabled"}
                ):
                    try:
                        await self.engine.start(automatic=True)
                    except ReadWaiting as exc:
                        self.engine.last_result = str(exc)
                    except (LoginRequired, ModelResponseError, PlatformError) as exc:
                        await self.engine.pause(str(exc))
                if self.engine is not None and not self.engine.paused and self.config.plugin.enabled:
                    if await self.engine.check_due_visibility():
                        self.ctx.logger.warning("B站连续多条评论展示异常，已暂缓一级评论。30 分钟后自动复查")
                    if self.config.replies.enabled:
                        await self.engine.reply_round()
                    with self.engine.scheduled_tick():
                        result = await self.engine.round()
                    # 评论正文和账号凭据仅写入插件私有数据，不进入公共日志。
                    self.ctx.logger.info("B站浏览轮次结束：%s", "已暂停" if self.engine.paused else "完成")
                    del result
                try:
                    delay = (
                        await _finish_store_operation(self.engine.next_check_delay())
                        if self.engine is not None
                        else self.config.browse.interval_seconds
                    )
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.error("B站调度停止：%s", type(exc).__name__)
            if self.engine is not None:
                await self.engine.pause(f"调度停止：{type(exc).__name__}，需要重载插件")

    def _authorized(self, platform: str, user_id: str, is_local_operator: bool) -> bool:
        return is_local_operator is True or (
            bool(platform and user_id) and f"{platform}:{user_id}" in self.config.plugin.admin_users
        )

    async def _respond(self, stream_id: str, text: str, success: bool = True):
        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return success, text, 2

    def _queue_job(self, action: str, stream_id: str = "") -> tuple[bool, str]:
        if self._job is not None and not self._job.done():
            return False, "已有手动任务在运行，请等待结束"
        self._job_action = action
        self._last_operation = f"开始处理 {action}，结果会自动显示"
        self._last_operation_ok = True
        self._job = asyncio.create_task(self._background(action, stream_id))
        return True, self._last_operation

    def _ui_result(self, ok: bool, message: str) -> Dict[str, Any]:
        self._last_operation, self._last_operation_ok = message, ok
        return {"ok": ok, "message": message}

    @API("autopilot_overview", description="读取 B 站管理页状态，不请求视频或触发浏览", version="1")
    async def autopilot_overview(self) -> Dict[str, Any]:
        assert self.engine is not None and self.client is not None
        cfg = self.config
        uid = self.client.uid
        snapshot = await self.engine.overview_snapshot(uid, cfg)
        stats = snapshot["stats"]
        choice = snapshot["choice"]
        reply_last = snapshot["reply_last"]
        last_share = snapshot["last_share"]
        recoveries = snapshot["recoveries"]
        daily_usage = snapshot["daily_usage"]
        usage = daily_usage[0]
        busy = self._job is not None and not self._job.done()
        held = cfg.comment.publish_enabled and stats["visibility_hold"]
        state = "自主运行中" if cfg.browse.autonomous_enabled else "定时运行中"
        if self.engine.paused:
            state = "已暂停"
        elif held:
            state = "浏览中 · 一级评论暂缓"
            if self.engine.probe_ready(stats):
                state = "浏览中 · 待试发一条"
            elif stats["visibility_probe_check_at"]:
                state = "浏览中 · 试发待核对"
        return {
            "account": f"{self.client.name}（UID {uid}）" if uid else "尚未登录，可在本页扫码登录",
            "state": state,
            "mode": (self.engine.publication_status(stats) or "允许自动评论")
            if cfg.comment.publish_enabled else "仅预览评论",
            "visibility": snapshot["visibility"],
            "visibility_streak": snapshot["visibility_streak"],
            "probe_window": snapshot["probe_window"],
            "candidate_pool": snapshot["candidate_pool"],
            "comment_cooldown": (self.engine.publication_hold(stats)
                                 or self.engine.comment_cooldown(stats, cfg) or "已满足发送间隔")
            if cfg.comment.publish_enabled
            else "仅预览，不受发送冷却限制",
            "views": f"{stats['views']} / {cfg.browse.videos_per_day}",
            "attempts": f"{stats['attempts']} / {cfg.comment.per_day}",
            "replies": f"{stats['reply_attempts']} / {cfg.replies.per_day}（今日跟进发送尝试）",
            "reply_analyses": f"{stats['reply_analyses']} / {cfg.replies.analyses_per_day}",
            "reply_next_check": (
                local_time(reply_last + cfg.replies.interval_seconds, cfg.browse.timezone)
                if cfg.replies.enabled and reply_last
                else "等待首次检查"
                if cfg.replies.enabled
                else "跟进回复已关闭"
            ),
            "reply_result": self.engine.last_reply_result,
            "share_targets": self._share_targets,
            "share_result": (
                f"{local_time(last_share['ts'], cfg.browse.timezone)} {share_outcome(last_share)}："
                f"QQ 群 {last_share['group_id']}；{last_share['detail']}"
                if last_share
                else "暂无群分享记录；仅新的视频评论提交成功后分享"
            ),
            "unresolved": "、".join(stats["unresolved"]) or "无",
            "pause_reason": self.engine.pause_reason or "无",
            "choice": ("去浏览：" if choice["should_browse"] else "暂时不刷：") + choice["reason"]
            if choice
            else "尚未产生自主决定",
            "next_check": self.engine.visibility_recheck_status(stats)
            if held and not self.engine.paused else self.engine.next_check_status(choice, cfg),
            "check_range": f"{(cfg.browse.interval_seconds + 59) // 60}～{cfg.browse.max_check_minutes} 分钟",
            "job": f"执行中：{self._job_action}" if busy else "暂无手动任务",
            "operation": self._last_operation,
            "operation_state": "执行中" if busy else "完成" if self._last_operation_ok else "未完成，请查看结果",
            "last_round": self.engine.last_result,
            "read_recovery": "；".join(
                f"{w['stage']} 第{w['failures']}次失败，{local_time(w['retry_at'], cfg.browse.timezone)}可恢复：{w['reason']}"
                for w in recoveries
            )
            or "无读取恢复等待",
            "model_usage": f"今日 {usage['calls']} 次，累计 {usage['elapsed_seconds']} 秒；用量由 Host 返回时记录",
            "daily_model_usage": daily_usage,
            "busy": busy or self.engine.lock.locked(),
            "qr": self._login_qr,
            "commands": {
                action: f"/bili_auto {action}"
                for action in ("start", "pause", "preview", "replies", "login", "status", "history")
            },
        }

    @API("autopilot_records", description="分页读取当前 B 站账号的浏览、评论或自主决定记录", version="1")
    async def autopilot_records(self, kind: str = "visits", search: str = "", page: int = 1) -> Dict[str, Any]:
        assert self.engine is not None and self.client is not None
        data = await asyncio.to_thread(self.engine.store.page_records, self.client.uid, kind, search, page)
        return {
            "rows": [record_row(row, kind, self.config.browse.timezone) for row in data["rows"]],
            "pagination": data["pagination"],
            "is_reply": kind in {"replies", "reply_attempts"},
        }

    @API("autopilot_check_comment", description="只读核对最近一条一级评论当前是否公开可查", version="1")
    async def autopilot_check_comment(self) -> Dict[str, Any]:
        assert self.engine is not None and self.client is not None
        # 宿主 WebUI 扩展 API 的 RPC 上限为 10 秒；从 API 入口统一计 8 秒总预算
        # （涵盖查库、网络核对及收尾处理），预留约 2 秒余量给宿主回传，避免触发 504。
        deadline = time.monotonic() + self.MANUAL_VISIBILITY_TOTAL_BUDGET
        uid = self.client.uid
        if not uid:
            return self._ui_result(False, "尚未登录 B 站账号")
        try:
            row = await self._run_store_with_timeout(
                self.engine.store.latest_submitted_comment,
                uid,
                timeout=deadline - time.monotonic(),
            )
        except asyncio.TimeoutError:
            return self._ui_result(False, "读取本地评论记录超时，暂时无法核对公开可见性，请稍后再试")
        except sqlite3.OperationalError as exc:
            if not _database_busy(exc):
                raise
            return self._ui_result(False, "本地评论数据库正忙，暂时无法核对公开可见性，请稍后再试")
        if row is None or self.client.uid != uid:
            return self._ui_result(False, "当前账号没有可核对的评论编号")
        remaining = deadline - time.monotonic()
        if remaining <= 0.1:
            visibility = Visibility.UNKNOWN
        else:
            per_request = min(2.5, max(0.2, remaining / 3))
            try:
                with visibility_request_timeout(per_request):
                    visibility = await asyncio.wait_for(
                        self.client.comment_visibility(row["bvid"], row["rpid"], uid),
                        timeout=remaining,
                    )
            except asyncio.TimeoutError:
                visibility = Visibility.UNKNOWN
        if self.client.uid != uid:
            return self._ui_result(False, "核对期间 B 站账号已切换，请重新核对")
        sent_at = local_time(row["ts"], self.config.browse.timezone)
        checked_at = local_time(self.engine.clock(), self.config.browse.timezone)
        return self._ui_result(
            visibility is not None and visibility != Visibility.UNKNOWN,
            f"{row['bvid']}（评论 ID {row['rpid']}，{sent_at} 提交）\n"
            f"{checked_at} 核对结果：{visibility or '暂时无法核对公开可见性，请稍后再试'}",
        )

    @API("autopilot_command", description="执行 B 站插件自身的管理指令，不执行系统命令", version="1")
    async def autopilot_command(self, command: str) -> Dict[str, Any]:
        assert self.engine is not None and self.client is not None
        if not isinstance(command, str) or len(command) > 120:
            return self._ui_result(False, "指令无效，请填写 /bili_auto 指令")
        match = re.fullmatch(COMMAND_PATTERN, command.strip())
        if not match:
            return self._ui_result(False, "仅支持本插件的 /bili_auto 指令；不支持系统命令")
        action = match.group("action") or "help"
        if match.group("bvid") and action != "ack":
            return self._ui_result(False, "只有 ack 指令接受 BV 号参数")
        if action in {"logout", "ack"}:
            return self._ui_result(False, "退出登录或核对发送结果请使用页面下方对应按钮")
        if action in {"login", "preview", "replies", "start"}:
            return self._ui_result(*self._queue_job(action))
        if action == "pause":
            await self.engine.pause("管理员手动暂停", kind="manual")
            return self._ui_result(True, "已暂停，尚未发出的评论将被拦住；用恢复运行按钮继续")
        if action == "status":
            return self._ui_result(True, await self.engine.status())
        if action == "history":
            return self._ui_result(True, await asyncio.to_thread(self.engine.store.history, self.client.uid))
        return self._ui_result(True, HELP)

    @API("autopilot_logout", description="暂停并退出本插件的 B 站账号", version="1")
    async def autopilot_logout(self) -> Dict[str, Any]:
        assert self.engine is not None
        await self.engine.pause("管理员退出账号", kind="logout")
        if self._job is not None and not self._job.done():
            self._job.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._job
        return self._ui_result(*self._queue_job("logout"))

    @API("autopilot_ack", description="管理员检查 B 站后标记未知发送结果已核对，不重发评论", version="1")
    async def autopilot_ack(self, bvid: str) -> Dict[str, Any]:
        assert self.engine is not None and self.client is not None
        if not isinstance(bvid, str) or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid.strip()):
            return self._ui_result(False, "请填写完整 BV 号，例如 BV1234567890")
        changed = await asyncio.to_thread(self.engine.store.acknowledge, self.client.uid, bvid.strip())
        return self._ui_result(
            changed, "已记为核对完成；该视频不会重发，可恢复运行" if changed else "没有找到该视频的未知发送记录"
        )

    async def _background(self, action: str, stream_id: str) -> None:
        assert self.engine is not None and self.client is not None
        try:
            if action == "preview":
                result = await self.engine.round(preview=True)
            elif action == "replies":
                result = await self.engine.reply_round(preview=True)
            elif action == "start":
                result = await self.engine.start()
                self._wake.set()
            elif action == "login":
                # 显式 pause 即使遇到重新登录也保留；账号异常可通过重新扫码恢复。
                kind = "manual" if self.engine.pause_kind == "manual" else "login"
                await self.engine.pause("正在扫码登录", kind=kind)
                async with self.engine.lock:
                    png, key = await self.client.begin_login()
                    encoded = base64.b64encode(png).decode()
                    self._login_qr = "data:image/png;base64," + encoded
                    if stream_id:
                        await self.ctx.send.image(encoded, stream_id)
                    result = await self.client.poll_login(key)
                if self.engine.pause_kind == "manual":
                    result += "；仍保持管理员手动暂停，使用 start 恢复"
                elif self.config.browse.auto_start:
                    result += "；" + await self.engine.start(automatic=True)
                    self._wake.set()
                else:
                    result += "；当前保持暂停，使用 start 启动"
            elif action == "logout":
                async with self.engine.lock:
                    await self.client.logout()
                result = "已清除本插件登录态；历史去重记录已保留"
            else:
                raise ValueError("未知后台命令")
            self._last_operation = result
            self._last_operation_ok = not result.startswith(("已暂停：", "运行异常：", "跟进回复异常："))
            await self._respond(stream_id, result)
        except asyncio.CancelledError:
            raise
        except ReadWaiting as exc:
            self._last_operation, self._last_operation_ok = str(exc), False
            await self._respond(stream_id, str(exc), False)
        except (LoginRequired, PlatformError) as exc:
            await self.engine.pause(str(exc))
            self._last_operation, self._last_operation_ok = str(exc), False
            await self._respond(stream_id, str(exc), False)
        except Exception as exc:
            message = f"{action} 失败：{type(exc).__name__}。可查看 status 或重新尝试"
            await self.engine.pause(message)
            self._last_operation, self._last_operation_ok = message, False
            self.ctx.logger.warning("B站后台操作失败：%s", type(exc).__name__)
            await self._respond(stream_id, message, False)
        finally:
            if action == "login":
                self._login_qr = ""

    @Command(
        "bili_auto",
        description="管理B站自主浏览与评论",
        pattern=COMMAND_PATTERN,
    )
    async def command(
        self,
        stream_id: str = "",
        platform: str = "",
        user_id: str = "",
        group_id: str = "",
        matched_groups: Optional[Dict[str, str]] = None,
        is_local_operator: bool = False,
        **kwargs: Any,
    ):
        del kwargs
        if not self._authorized(platform, user_id, is_local_operator):
            return await self._respond(
                stream_id, "无权使用此命令；请先在插件配置中设置 admin_users（QQ号或平台:用户号）", False
            )
        if self.engine is None or self.client is None:
            return await self._respond(stream_id, "插件尚未就绪", False)
        action = (matched_groups or {}).get("action") or "help"
        try:
            if action in {"login", "preview", "replies", "start"}:
                if not stream_id:
                    return await self._respond(stream_id, "请在麦麦聊天中执行此命令", False)
                if action == "login" and group_id:
                    return await self._respond(stream_id, "请在私聊中执行扫码登录", False)
                ok, message = self._queue_job(action, stream_id)
                return await self._respond(stream_id, message + ("；结果会发到当前聊天" if ok else ""), ok)
            if action == "pause":
                await self.engine.pause("管理员手动暂停", kind="manual")
                return await self._respond(stream_id, "已暂停，尚未发出的评论将被拦住")
            if action == "logout":
                await self.engine.pause("管理员退出账号", kind="logout")
                if self._job is not None and not self._job.done():
                    self._job.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._job
                self._queue_job("logout", stream_id)
                return await self._respond(stream_id, "已暂停，当前操作结束后将清除本插件登录态")
            if action == "status":
                return await self._respond(stream_id, await self.engine.status())
            if action == "history":
                result = await asyncio.to_thread(self.engine.store.history, self.client.uid)
                return await self._respond(stream_id, result)
            if action == "ack":
                bvid = (matched_groups or {}).get("bvid") or ""
                if not bvid:
                    return await self._respond(stream_id, "自行核对发送结果后，使用 /bili_auto ack BV号", False)
                changed = await asyncio.to_thread(self.engine.store.acknowledge, self.client.uid, bvid)
                return await self._respond(
                    stream_id,
                    "已记为核对完成；该视频不会重发，可使用 start 继续" if changed else "没有找到该视频的未知发送记录",
                    changed,
                )
            return await self._respond(stream_id, HELP)
        except (LoginRequired, PlatformError) as exc:
            return await self._respond(stream_id, str(exc), False)


def create_plugin() -> BilibiliAutopilotPlugin:
    return BilibiliAutopilotPlugin()
