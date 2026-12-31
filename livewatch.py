"""看直播模式：识别聊天里的直播链接，自主决定是否围观、中途是否继续；围观期间暂停刷视频。

围观是只读行为：按节奏采样现场快照并在聊天里谈论，不发送任何 B 站评论或弹幕。
入场与退出都由麦麦用快速模型自主判断，判断与理由写入日志。
"""

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import asyncio
import random
import re

from .activity import iter_user_messages
from .locate import SceneRef, format_time


# 短码只识别非 BV 形态；BV 短链属于视频定位，不算直播现场。
SHORT_URL_RE = re.compile(r"(?<![A-Za-z0-9])(?:https?://)?b23\.tv/([A-Za-z0-9]{4,16})", re.I)
LIVE_URL_RE = re.compile(r"(?<![A-Za-z0-9])live\.bilibili\.com/(?:h5/)?([1-9][0-9]{0,9})")
SHARE_LIMIT_PER_SESSION = 2
SAMPLE_MAX_CHARS = 400
SAMPLE_KEEP_LINES = 3
HANDLED_TTL_SECONDS = 3600.0
HANDLED_MAX_ITEMS = 200


def chat_user_messages(items: Any) -> List[Tuple[str, str]]:
    """按顺序提取真实用户消息的（msg_id, 正文）；跳过机器人自己的消息。"""
    return [
        (message_id, body)
        for message_id, body in iter_user_messages(items)
        if message_id and body.strip()
    ]


def live_link_targets(items: Any) -> List[Tuple[str, str]]:
    """从聊天消息提取直播链接，返回去重后的（token, 正文）；token 为 room:数字 或 short:短码。"""
    found: Dict[str, str] = {}
    for _, body in chat_user_messages(items):
        for match in LIVE_URL_RE.finditer(body):
            found.setdefault(f"room:{match[1]}", body)
        for match in SHORT_URL_RE.finditer(body):
            code = match[1]
            if re.fullmatch(r"BV[0-9A-Za-z]{10}", code, re.I):
                continue
            found.setdefault(f"short:{code.lower()}", body)
    return list(found.items())


def target_for_token(token: str) -> str:
    """把检测 token 还原成 resolve_target 可解析的目标串。"""
    kind, _, value = token.partition(":")
    if kind == "room":
        return value
    if kind == "short":
        return urlsplit(f"https://b23.tv/{value}").geturl()
    raise ValueError(f"未知链接 token：{token}")


@dataclass
class WatchSession:
    ref: SceneRef
    session: str
    reason: str
    title: str = ""
    started_at: float = 0.0
    deadline: float = 0.0
    live_status: int = 1
    end_kind: str = "cap"
    end_reason: str = ""
    shares_sent: int = 0
    seen_dynamic_ids: set = field(default_factory=set)
    samples: List[Dict[str, Any]] = field(default_factory=list)


class LiveWatcher:
    """持有至多一个围观会话；期间引擎轮次被跳过，结束后进入判断冷却。"""

    def __init__(
        self,
        get_config: Callable[[], Any],
        clock: Callable[[], float],
        logger: Any,
        resolve: Callable[[str], Awaitable[SceneRef]],
        snapshot: Callable[[SceneRef], Awaitable[Dict[str, Any]]],
        announce: Callable[[str, str], Awaitable[None]],
        wake: Callable[[], None],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        decide_continue: Optional[Callable[[WatchSession], Awaitable[Optional[Any]]]] = None,
        record: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
        share_live: Optional[Callable[[WatchSession, str], Awaitable[bool]]] = None,
    ):
        self.get_config, self.clock, self.logger = get_config, clock, logger
        self.resolve, self.snapshot, self.announce, self.wake, self.sleep = resolve, snapshot, announce, wake, sleep
        self.decide_continue = decide_continue
        self.record = record
        self.share_live = share_live
        self.state: Optional[WatchSession] = None
        self._task: Optional[asyncio.Task[None]] = None
        self.cooldown_until = 0.0
        self._handled: Dict[str, float] = {}

    def detect(self, items: Any) -> List[Tuple[str, str]]:
        """提取本会话从未处理过的直播链接；已见过的 token 一小时内不重复判断。"""
        now = self.clock()
        if len(self._handled) > HANDLED_MAX_ITEMS:
            recent = {token: seen for token, seen in self._handled.items() if now - seen < HANDLED_TTL_SECONDS}
            self._handled = dict(sorted(recent.items(), key=lambda kv: kv[1])[-HANDLED_MAX_ITEMS // 2:])
        targets: List[Tuple[str, str]] = []
        for token, body in live_link_targets(items):
            if self.clock() - self._handled.get(token, 0.0) < HANDLED_TTL_SECONDS:
                continue
            self._handled[token] = self.clock()
            targets.append((token, body))
        return targets

    def cooldown_remaining(self) -> float:
        return max(0.0, self.cooldown_until - self.clock())

    def active(self) -> bool:
        return self.state is not None

    def defer_note(self) -> Optional[str]:
        """围观期间的调度说明；未围观时返回 None。"""
        if self.state is None:
            return None
        remaining = max(0, int(self.state.deadline - self.clock()))
        return f"正在围观直播间 {self.state.title or self.state.ref.room_id}（约剩 {remaining} 秒）"

    def reply_prompt(self, session: str) -> str:
        """围观期间向该会话的回复模型注入现场事实；其他会话返回空串。"""
        state = self.state
        if state is None or not session or state.session != session:
            return ""
        remaining = max(0, int(state.deadline - self.clock()))
        lines = [
            f"【看直播中】你正在围观直播间 {state.title or state.ref.room_id}"
            f"（https://live.bilibili.com/{state.ref.room_id}），约剩 {remaining} 秒，"
            "期间不刷其他视频，也不发 B 站评论或弹幕。"
        ]
        if state.reason:
            lines.append(f"围观原因：{state.reason}")
        if state.samples:
            lines.append("最近的现场观察（按时间）：")
            lines.extend(f"- [{format_time(int(sample['time']))}] {sample['text']}" for sample in state.samples[-2:])
        else:
            lines.append("还没有完成的现场观察；被问到现场时如实说正在看、稍后才有结论。")
        return "\n".join(lines) + "\n"

    async def begin(self, ref: SceneRef, session: str, reason: str) -> str:
        """进入围观；已有会话或冷却期内返回原因且不开启。"""
        if self.active():
            return "已在围观其他直播间，本次忽略"
        if self.cooldown_remaining() > 0:
            return f"围观判断冷却中（还剩约 {int(self.cooldown_remaining())} 秒）"
        cfg = self.get_config().live
        state = WatchSession(ref=ref, session=session, reason=reason)
        state.started_at = self.clock()
        state.deadline = state.started_at + cfg.watch_seconds
        self.state = state
        await self._record("start", {
            "room_id": str(ref.room_id), "title": state.title, "ts": state.started_at,
        })
        self._task = asyncio.create_task(self._run(state, cfg))
        return "已开始围观"

    async def stop(self, reason: str) -> None:
        """提前结束围观（配置关闭或卸载时）；取消任务前先标记结束类别，供落盘记录。"""
        if self.active():
            self.state.end_kind, self.state.end_reason = "stopped", reason
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self.active():
            self.logger.info("B站围观提前结束：%s", reason)
            self._end_session()

    def _end_session(self) -> None:
        self.state = None
        self.cooldown_until = self.clock() + self.get_config().live.decision_cooldown_seconds
        self.wake()

    async def _run(self, state: WatchSession, cfg: Any) -> None:
        """按节奏采样现场快照，直到时长上限、下播或连续读取失败；全程只读。"""
        failures = 0
        first = True
        try:
            while True:
                # 先判截止再采样：最后一次采样必须完整落在时长上限之内。
                if self.clock() >= state.deadline - 1:
                    break
                try:
                    snap = await asyncio.wait_for(self.snapshot(state.ref), timeout=50)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    self.logger.warning("B站围观采样失败：%s（第 %s 次）", type(exc).__name__, failures)
                    if failures >= 3:
                        state.end_kind, state.end_reason = "failed", type(exc).__name__
                        break
                else:
                    failures = 0
                    state.live_status = int(snap.get("live_status") or 0)
                    if snap.get("title"):
                        state.title = str(snap["title"])
                    state.samples.append({"time": self.clock(), "text": self._sample_text(snap)})
                    state.samples = state.samples[-4:]
                    await self._record("sample", {
                        "room_id": str(state.ref.room_id), "ts": self.clock(),
                        "note": self._sample_text(snap), "title": state.title,
                    })
                    # 直播结束或未开播：立即退出围观，不发现场观察，浏览轮次随即恢复。
                    if state.live_status != 1:
                        state.end_kind, state.end_reason = "offline", "直播结束或未开播"
                        if cfg.send_observation:
                            await self._announce_safely(state, f"《{state.title or state.ref.room_id}》现在没在直播，先不看了。")
                        break
                    if first:
                        first = False
                        if cfg.send_observation:
                            await self._announce_safely(state, self.observation_text(state))
                    # 每次采样（含首见）都做综合判断：是否继续 + 现场是否值得分享。
                    if self.decide_continue is not None:
                        # 判断或分享回调的异常不得终止围观：按继续处理，直到时长上限。
                        try:
                            new_dynamics = [
                                row for row in snap.get("dynamics") or []
                                if row.get("id") and row["id"] not in state.seen_dynamic_ids
                            ]
                            for row in snap.get("dynamics") or []:
                                if row.get("id"):
                                    state.seen_dynamic_ids.add(row["id"])
                            frame_base64 = (snap.get("images") or [{}])[0].get("data")
                            exit_decision = await self.decide_continue(
                                state, self._sample_text(snap), new_dynamics,
                                str(frame_base64) if frame_base64 else "",
                            )
                            if exit_decision is not None and not exit_decision.should_continue:
                                state.end_kind, state.end_reason = "self_exit", exit_decision.reason
                                self.logger.info("B站围观自主退出：%s", exit_decision.reason)
                                if cfg.send_observation:
                                    await self._announce_safely(
                                        state, f"《{state.title or state.ref.room_id}》先看到这里——{exit_decision.reason[:80]}"
                                    )
                                break
                            if (
                                exit_decision is not None and exit_decision.share and exit_decision.share_text
                                and state.shares_sent < SHARE_LIMIT_PER_SESSION and self.share_live is not None
                            ):
                                sent = await self.share_live(state, exit_decision.share_text)
                                if sent:
                                    state.shares_sent += 1
                                    self.logger.info("B站围观分享已发送（本场第 %s 次）", state.shares_sent)
                        except Exception as exc:
                            self.logger.warning("B站围观判断异常：%s", type(exc).__name__)
                delay = min(cfg.sample_seconds * random.uniform(0.8, 1.2), state.deadline - self.clock())
                await self.sleep(max(1.0, delay))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.warning("B站围观异常结束：%s", type(exc).__name__)
        finally:
            if self.state is state:
                self.logger.info("B站围观结束（%s）：样本 %s 组", state.end_kind, len(state.samples))
                await self._record("end", {
                    "room_id": str(state.ref.room_id), "ts": self.clock(),
                    "end_kind": state.end_kind, "reason": state.end_reason,
                })
                self._end_session()

    async def _record(self, event: str, data: Dict[str, Any]) -> None:
        if self.record is None:
            return
        try:
            await self.record(event, data)
        except Exception as exc:
            self.logger.warning("B站围观记录写入失败：%s", type(exc).__name__)

    async def _announce_safely(self, state: WatchSession, text: str) -> None:
        if not text or not state.session:
            return
        try:
            await self.announce(text, state.session)
        except Exception as exc:
            self.logger.warning("B站围观观察发送失败：%s", type(exc).__name__)

    @staticmethod
    def _sample_text(snap: Dict[str, Any]) -> str:
        lines = [line.strip() for line in str(snap.get("text") or "").splitlines() if line.strip()]
        text = "\n".join(lines[:SAMPLE_KEEP_LINES])
        if len(text) > SAMPLE_MAX_CHARS:
            text = text[:SAMPLE_MAX_CHARS] + "…"
        if snap.get("images"):
            text += "\n（现场画面截图已读取）"
        return text

    @staticmethod
    def observation_text(state: WatchSession) -> str:
        if not state.samples:
            return ""
        head = state.samples[-1]["text"].splitlines()
        brief = "；".join(part for part in head[:2] if part)
        return f"我去《{state.title or state.ref.room_id}》看了看：{brief[:200]}"


def decision_prompt(persona: str, body: str, room: Dict[str, Any], watch_seconds: int) -> str:
    """围观判断提示词；room 是 live_room_brief 的结果。"""
    status = "直播中" if room.get("live_status") == 1 else "未开播"
    excerpt = re.sub(r"\s+", " ", body).strip()[:300]
    lines = [
        "[autopilot:live_decision]",
        "聊天里出现了一个 B 站直播间链接，请决定是否现在去围观几分钟。",
        f"你的性格：\n{persona.strip()[:400]}",
        f"触发消息：{excerpt}",
        (
            f"直播间：{room.get('title') or '（无标题）'}（主播 {room.get('uname') or '未知'}，"
            f"状态 {status}，分区 {room.get('area') or '未知'}，在线 {room.get('online')}，看过 {room.get('watched_text') or '未知'}）"
        ),
        (
            f"围观说明：决定去看会占用你最多 {watch_seconds} 秒，期间只看这个直播间，"
            "不刷其他视频，也不发任何 B 站评论或弹幕；你会边看边在聊天里谈论现场。"
            "如果房间没在直播，不适合围观。"
        ),
        '只输出 JSON：{"should_watch": true 或 false, "reason": "1～120字"}',
    ]
    return "\n".join(lines)


def exit_decision_prompt(
    persona: str, state: WatchSession, watch_seconds: int, elapsed_seconds: int,
    new_dynamics: Optional[List[Dict[str, Any]]] = None, has_frame: bool = False,
) -> str:
    """围观中途的综合判断提示词：是否继续看 + 现场是否值得分享到群；每次采样后触发。

    帧截图以图片片段随提示词一并提供；new_dynamics 是相比上次采样新增的号主动态。
    """
    latest = state.samples[-1]["text"][:300] if state.samples else "（还没有现场内容）"
    lines = [
        "[autopilot:live_exit]",
        f"你正在围观 B 站直播间《{state.title or state.ref.room_id}》，已看约 {elapsed_seconds} 秒（上限 {watch_seconds} 秒）。"
        + ("现场画面截图已附在本提示后。" if has_frame else "本次没有可用的现场画面。"),
    ]
    if state.reason:
        lines.append(f"当初围观的理由：{state.reason}")
    lines.append(f"最近的现场：\n{latest}")
    if new_dynamics:
        dynamics_text = "\n".join(
            f"- [{format_time(int(row.get('time') or 0))}] {row.get('text', '')[:120]}" for row in new_dynamics[:5]
        )
        lines.append(f"号主相比上次看更新发布的动态：\n{dynamics_text}")
    else:
        lines.append("号主没有比上次更新的动态。")
    lines.append(f"你的性格：\n{persona.strip()[:400]}")
    lines.append(
        "请结合画面、动态和你的兴趣判断：是否继续看下去；以及此刻的现场（画面/新动态）是否值得分享给 QQ 群的好友。"
        "分享门槛参考：难得的名场面、重磅消息、你真心想安利的内容才值得分享；普通画面不要分享。"
        '只输出 JSON：{"should_continue": true 或 false, "reason": "1～120字", '
        '"share": true 或 false, "share_text": "判定分享时给出 1～500 字的分享感想，否则给空串"}'
    )
    return "\n".join(lines)
