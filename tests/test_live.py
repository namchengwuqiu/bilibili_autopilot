"""看直播模式：链接识别、围观判断、会话生命周期与回复注入。全程使用假时钟与模拟读取。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import json
import unittest

from local_bilibili_autopilot.client import SceneRef
from local_bilibili_autopilot.config import AutopilotConfig
from local_bilibili_autopilot.livewatch import (
    LiveWatcher,
    WatchSession,
    chat_user_messages,
    decision_prompt,
    exit_decision_prompt,
    live_link_targets,
    target_for_token,
)
from local_bilibili_autopilot.models import (
    WatchDecision,
    WatchExitDecision,
    parse_watch_decision,
    parse_watch_exit_decision,
)
from local_bilibili_autopilot.engine import Autopilot
from local_bilibili_autopilot.plugin import BilibiliAutopilotPlugin
from local_bilibili_autopilot.state import StateStore
from local_bilibili_autopilot.webui import live_watch_row


def message(msg_id, body, *, is_self=False):
    header = f'<message msg_id="{msg_id}" user_id="9" nickname="用户"'
    if is_self:
        header += ' is_self_message="true"'
    return {"item_type": "UserMessageItem", "parts": [{"type": "text", "text": header + ">\n" + body}]}


def items(*messages):
    return list(messages)


def room_snapshot(live_status=1, text="【直播间 1231】一起听歌\n主播：电台主播｜状态：直播中\n人气：在线 321｜看过 1.2万人看过",
                  dynamics=None, frame="aGk="):
    return {
        "kind": "live", "text": text, "images": [{"data": frame}],
        "live_status": live_status, "title": "一起听歌", "dynamics": dynamics or [],
    }


def live_room_brief(live_status=1):
    return {"room_id": 1231, "uid": "42", "uname": "电台主播", "title": "一起听歌", "live_status": live_status,
            "area": "唱见电台", "online": 321, "watched_text": "1.2万人看过", "cover": None, "keyframe": None}


class FakeClock:
    def __init__(self, start=1790000000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_logger():
    return SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, debug=lambda *a: None)


def make_watcher(clock, cfg=None, snapshot=None, decide_continue=None, record=None, share_live=None):
    sent = []
    wake = []

    async def announce(text, session):
        sent.append((text, session))

    async def sleep(delay):
        clock.advance(delay)

    watcher = LiveWatcher(
        lambda: cfg or AutopilotConfig(), clock, make_logger(),
        resolve=AsyncMock(), snapshot=snapshot or AsyncMock(return_value=room_snapshot()),
        announce=announce, wake=lambda: wake.append(1), sleep=sleep,
        decide_continue=decide_continue, record=record, share_live=share_live,
    )
    return watcher, sent, wake


class DetectTests(unittest.TestCase):
    def test_extracts_live_urls_and_short_codes(self):
        rows = chat_user_messages(items(message("m1", "快看 https://live.bilibili.com/1231 大家在唱歌")))
        self.assertEqual(rows, [("m1", "快看 https://live.bilibili.com/1231 大家在唱歌")])
        targets = live_link_targets(items(message("m1", "https://live.bilibili.com/h5/1231?a=1")))
        self.assertEqual(targets, [("room:1231", "https://live.bilibili.com/h5/1231?a=1")])

    def test_b23_short_code_detected_but_bv_excluded(self):
        targets = live_link_targets(items(message("m1", "b23.tv/j4RdK9X 和 b23.tv/BV1av411o7i2")))
        self.assertEqual(targets, [("short:j4rdk9x", "b23.tv/j4RdK9X 和 b23.tv/BV1av411o7i2")])

    def test_self_messages_and_plain_text_ignored(self):
        self.assertEqual(chat_user_messages(items(message("m1", "live.bilibili.com/1231", is_self=True))), [])
        self.assertEqual(live_link_targets(items(message("m1", "直播间号是 1231 纯数字"))), [])
        self.assertEqual(live_link_targets("不是列表"), [])
        self.assertEqual(live_link_targets(items(message("m1", "看 https://example.com/live/1231"))), [])

    def test_dedup_within_single_call(self):
        targets = live_link_targets(items(message("m1", "live.bilibili.com/1231 再发一次 live.bilibili.com/1231")))
        self.assertEqual(len(targets), 1)

    def test_target_for_token_roundtrip(self):
        self.assertEqual(target_for_token("room:1231"), "1231")
        self.assertEqual(target_for_token("short:j4rdk9x"), "https://b23.tv/j4rdk9x")


class DecisionParseTests(unittest.TestCase):
    def test_accepts_valid_json_and_code_fence(self):
        raw = json.dumps({"should_watch": True, "reason": "直播间在唱歌，想去听听"}, ensure_ascii=False)
        decision = parse_watch_decision(f"```json\n{raw}\n```")
        self.assertEqual((decision.should_watch, decision.reason), (True, "直播间在唱歌，想去听听"))

    def test_rejects_missing_or_wrong_fields(self):
        for raw in (
            json.dumps({"should_watch": True}, ensure_ascii=False),
            json.dumps({"should_watch": "yes", "reason": "理由"}, ensure_ascii=False),
            json.dumps({"should_watch": True, "reason": ""}, ensure_ascii=False),
            json.dumps({"should_watch": True, "reason": "a" * 121}, ensure_ascii=False),
            "不是 JSON",
        ):
            with self.assertRaises((ValueError, json.JSONDecodeError), msg=raw):
                parse_watch_decision(raw)

    def test_decision_prompt_contains_stage_and_room(self):
        prompt = decision_prompt("随和好奇", "快来看 live.bilibili.com/1231", live_room_brief(), 300)
        self.assertIn("[autopilot:live_decision]", prompt)
        self.assertIn("一起听歌", prompt)
        self.assertIn("300 秒", prompt)
        self.assertIn('"should_watch"', prompt)


class ExitDecisionParseTests(unittest.TestCase):
    def test_accepts_valid_exit_json(self):
        decision = parse_watch_exit_decision(json.dumps({"should_continue": False, "reason": "节目环节结束了"}, ensure_ascii=False))
        self.assertEqual((decision.should_continue, decision.reason), (False, "节目环节结束了"))
        self.assertTrue(parse_watch_exit_decision('{"should_continue": true, "reason": "还想看"}').should_continue)

    def test_rejects_wrong_fields_or_types(self):
        for raw in (
            json.dumps({"should_watch": True, "reason": "理由"}, ensure_ascii=False),
            json.dumps({"should_continue": "no", "reason": "理由"}, ensure_ascii=False),
            json.dumps({"should_continue": True, "reason": ""}, ensure_ascii=False),
        ):
            with self.assertRaises((ValueError, json.JSONDecodeError), msg=raw):
                parse_watch_exit_decision(raw)

    def test_exit_prompt_contains_stage_and_elapsed(self):
        clock = FakeClock()
        state = WatchSession(ref=SceneRef("live", room_id=1231), session="s1", reason="想看唱歌", title="一起听歌")
        state.started_at = clock()
        state.deadline = state.started_at + 300
        state.samples = [{"time": clock(), "text": "现场：歌手正在唱安可曲"}]
        clock.advance(120)
        prompt = exit_decision_prompt("随和", state, 300, int(clock() - state.started_at))
        self.assertIn("[autopilot:live_exit]", prompt)
        self.assertIn("120 秒", prompt)
        self.assertIn("安可曲", prompt)
        self.assertIn('"should_continue"', prompt)


class WatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cfg = AutopilotConfig()
        self.watcher, self.sent, self.wake = make_watcher(self.clock, self.cfg)

    async def test_detect_marks_tokens_once_within_ttl(self):
        payload = items(message("m1", "live.bilibili.com/1231"))
        self.assertEqual(self.watcher.detect(payload), [("room:1231", "live.bilibili.com/1231")])
        self.assertEqual(self.watcher.detect(payload), [])
        self.clock.advance(3601)
        self.assertEqual(self.watcher.detect(payload), [("room:1231", "live.bilibili.com/1231")])

    async def test_session_runs_until_deadline_with_samples_and_cooldown(self):
        self.cfg.live.watch_seconds = 300
        self.cfg.live.sample_seconds = 60
        self.cfg.live.decision_cooldown_seconds = 1800
        ref = SceneRef("live", room_id=1231)
        note = await self.watcher.begin(ref, "s1", "想去听歌")
        self.assertEqual(note, "已开始围观")
        self.assertTrue(self.watcher.active())
        self.assertIsNotNone(self.watcher._task)
        await self.watcher._task
        self.assertIsNone(self.watcher.state)
        self.assertFalse(self.watcher.active())
        # 采样间隔带随机浮动（0.8～1.2 倍），300 秒内采样 4～7 次均属正常。
        self.assertGreaterEqual(self.watcher.snapshot.await_count, 4)
        self.assertLessEqual(self.watcher.snapshot.await_count, 7)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("我去《一起听歌》看了看", self.sent[0][0])
        self.assertEqual(self.sent[0][1], "s1")
        self.assertEqual(self.wake, [1])
        self.assertGreaterEqual(self.watcher.cooldown_remaining(), 1799)

    async def test_offline_room_exits_immediately_without_observation(self):
        self.watcher.snapshot = AsyncMock(return_value=room_snapshot(live_status=0))
        self.watcher.resolve = AsyncMock()
        ref = SceneRef("live", room_id=1231)
        await self.watcher.begin(ref, "s1", "想看看")
        await self.watcher._task
        # 未开播/已结束：只发一条离播说明，不发现场观察，直接退出。
        self.assertEqual(len(self.sent), 1)
        self.assertIn("没在直播", self.sent[0][0])
        self.assertEqual(self.watcher.snapshot.await_count, 1)
        self.assertIsNone(self.watcher.state)

    async def test_exit_decision_ends_session_early_with_announcement(self):
        self.cfg.live.watch_seconds = 300
        self.cfg.live.sample_seconds = 60
        decisions = iter([WatchExitDecision(should_continue=False, reason="合唱环节结束，后面是抽奖不想看")])

        calls = []

        async def decide(state, sample_text, new_dynamics, frame_base64):
            calls.append((sample_text[:20], list(new_dynamics), frame_base64))
            return next(decisions)

        self.watcher, self.sent, self.wake = make_watcher(self.clock, self.cfg, decide_continue=decide)
        ref = SceneRef("live", room_id=1231)
        await self.watcher.begin(ref, "s1", "想看唱歌")
        await self.watcher._task
        self.assertIsNone(self.watcher.state)
        # 首见采样就做综合判断：一开看就不想看的话，一次采样即退出。
        self.assertEqual(self.watcher.snapshot.await_count, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("先看到这里", self.sent[1][0])
        self.assertIn("合唱环节结束", self.sent[1][0])
        self.assertEqual(self.wake, [1])
        self.assertGreaterEqual(self.watcher.cooldown_remaining(), 1799)

    async def test_dynamics_delta_and_frame_reach_decision(self):
        self.cfg.live.watch_seconds = 180
        self.cfg.live.sample_seconds = 60
        self.watcher, self.sent, self.wake = make_watcher(self.clock, self.cfg, decide_continue=AsyncMock(
            side_effect=[WatchExitDecision(should_continue=True, reason="正精彩") for _ in range(3)],
        ))
        snapshots = iter([
            room_snapshot(dynamics=[{"id": "d1", "text": "第一条动态", "time": 1790000000}]),
            room_snapshot(dynamics=[
                {"id": "d1", "text": "第一条动态", "time": 1790000000},
                {"id": "d2", "text": "刚发的新动态", "time": 1790000060},
            ]),
            room_snapshot(dynamics=[
                {"id": "d1", "text": "第一条动态", "time": 1790000000},
                {"id": "d2", "text": "刚发的新动态", "time": 1790000060},
            ]),
        ])
        self.watcher.snapshot = AsyncMock(side_effect=lambda ref: next(snapshots))
        ref = SceneRef("live", room_id=1231)
        with patch("local_bilibili_autopilot.livewatch.random.uniform", lambda a, b: 1.0):
            await self.watcher.begin(ref, "s1", "想看")
            await self.watcher._task
        decide_calls = self.watcher.decide_continue.await_args_list
        self.assertEqual(len(decide_calls), 3)
        self.assertEqual([row["id"] for row in decide_calls[0].args[2]], ["d1"])
        self.assertEqual([row["id"] for row in decide_calls[1].args[2]], ["d2"])
        self.assertEqual([row["id"] for row in decide_calls[2].args[2]], [])
        self.assertEqual(decide_calls[0].args[3], "aGk=")

    async def test_share_verdict_sends_to_groups_with_session_cap(self):
        self.cfg.live.watch_seconds = 180
        self.cfg.live.sample_seconds = 60
        shared = []

        async def share_live(state, share_text):
            shared.append(share_text)
            return True

        decisions = iter([
            WatchExitDecision(should_continue=True, reason="好看", share=True, share_text="这个舞台绝了"),
            WatchExitDecision(should_continue=True, reason="还想看", share=True, share_text="第二次分享"),
            WatchExitDecision(should_continue=True, reason="继续", share=True, share_text="第三次不该发"),
            WatchExitDecision(should_continue=False, reason="看够了"),
        ])
        self.watcher, self.sent, self.wake = make_watcher(
            self.clock, self.cfg, decide_continue=AsyncMock(side_effect=lambda *a: next(decisions)),
            share_live=share_live,
        )
        ref = SceneRef("live", room_id=1231)
        with patch("local_bilibili_autopilot.livewatch.random.uniform", lambda a, b: 1.0):
            await self.watcher.begin(ref, "s1", "想看")
            await self.watcher._task
        self.assertEqual(shared, ["这个舞台绝了", "第二次分享"])
        self.assertIsNone(self.watcher.state)

    async def test_share_failure_does_not_consume_cap_or_stop_watch(self):
        self.cfg.live.watch_seconds = 120
        self.cfg.live.sample_seconds = 60

        async def share_live(state, share_text):
            return False

        self.watcher, self.sent, self.wake = make_watcher(
            self.clock, self.cfg,
            decide_continue=AsyncMock(return_value=WatchExitDecision(should_continue=True, reason="继续", share=True, share_text="想分享")),
            share_live=share_live,
        )
        ref = SceneRef("live", room_id=1231)
        with patch("local_bilibili_autopilot.livewatch.random.uniform", lambda a, b: 1.0):
            await self.watcher.begin(ref, "s1", "想看")
            await self.watcher._task
        self.assertEqual(self.watcher.state, None)
        self.assertEqual(self.watcher.snapshot.await_count, 2)
        self.assertEqual(self.watcher.decide_continue.await_count, 2)

    async def test_continue_decision_and_model_failure_keep_watching(self):
        self.cfg.live.watch_seconds = 180
        self.cfg.live.sample_seconds = 60
        answers = iter([
            WatchExitDecision(should_continue=True, reason="正精彩"),
            TimeoutError(),
            WatchExitDecision(should_continue=True, reason="继续"),
        ])

        async def decide(state, sample_text, new_dynamics, frame_base64):
            result = next(answers)
            if isinstance(result, BaseException):
                raise result
            return result

        self.watcher, self.sent, self.wake = make_watcher(self.clock, self.cfg, decide_continue=AsyncMock(side_effect=decide))
        ref = SceneRef("live", room_id=1231)
        with patch("local_bilibili_autopilot.livewatch.random.uniform", lambda a, b: 1.0):
            await self.watcher.begin(ref, "s1", "想看")
            await self.watcher._task
        # 判断失败按继续围观处理，直到时长上限自然结束。
        self.assertEqual(self.watcher.snapshot.await_count, 3)
        self.assertEqual(self.watcher.decide_continue.await_count, 3)
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(self.watcher.state)

    async def test_consecutive_failures_end_session(self):
        self.watcher.snapshot = AsyncMock(side_effect=TimeoutError())
        ref = SceneRef("live", room_id=1231)
        await self.watcher.begin(ref, "s1", "想看看")
        await self.watcher._task
        self.assertEqual(self.watcher.snapshot.await_count, 3)
        self.assertIsNone(self.watcher.state)
        self.assertEqual(self.sent, [])

    async def test_begin_rejected_when_active_or_cooling_down(self):
        ref = SceneRef("live", room_id=1231)
        await self.watcher.begin(ref, "s1", "第一次")
        note = await self.watcher.begin(SceneRef("live", room_id=456), "s1", "第二次")
        self.assertIn("已在围观", note)
        await self.watcher._task
        note = await self.watcher.begin(ref, "s1", "冷却期")
        self.assertIn("冷却", note)
        self.watcher.cooldown_until = 0.0
        note = await self.watcher.begin(ref, "s1", "再次围观")
        self.assertEqual(note, "已开始围观")
        await self.watcher._task

    async def test_reply_prompt_only_for_session_with_samples(self):
        ref = SceneRef("live", room_id=1231)
        state = WatchSession(ref=ref, session="s1", reason="想去听歌", title="一起听歌")
        state.started_at = self.clock()
        state.deadline = state.started_at + 300
        state.samples = [{"time": self.clock(), "text": "现场第一眼"}]
        self.watcher.state = state
        prompt = self.watcher.reply_prompt("s1")
        self.assertIn("【看直播中】", prompt)
        self.assertIn("一起听歌", prompt)
        self.assertIn("现场第一眼", prompt)
        self.assertIn("想去听歌", prompt)
        self.assertEqual(self.watcher.reply_prompt("s2"), "")
        self.watcher.state = None
        self.assertEqual(self.watcher.reply_prompt("s1"), "")
        self.assertEqual(self.watcher.defer_note(), None)

    async def test_session_writes_record_events(self):
        events = []

        async def record(event, data):
            events.append((event, dict(data)))

        self.watcher, self.sent, self.wake = make_watcher(self.clock, self.cfg, record=record)
        ref = SceneRef("live", room_id=1231)
        await self.watcher.begin(ref, "s1", "想看唱歌")
        await self.watcher._task
        kinds = [event for event, _ in events]
        self.assertEqual(kinds[0], "start")
        self.assertIn("sample", kinds)
        self.assertEqual(kinds[-1], "end")
        end_data = events[-1][1]
        self.assertEqual((end_data["room_id"], end_data["end_kind"]), ("1231", "cap"))
        sample_data = next(data for event, data in events if event == "sample")
        self.assertEqual(sample_data["title"], "一起听歌")

    async def test_stop_cancels_running_session(self):
        self.watcher.snapshot = AsyncMock(return_value=room_snapshot())
        ref = SceneRef("live", room_id=1231)
        await self.watcher.begin(ref, "s1", "想看看")
        await self.watcher.stop("配置关闭")
        self.assertIsNone(self.watcher.state)
        self.assertFalse(self.watcher.active())


class LiveStoreTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = StateStore(Path(folder.name) / "state.sqlite3")
        self.store.initialize(now=1790000000)

    def test_start_sample_end_and_room_aggregation(self):
        self.store.live_watch_start("1", "1231", "一起听歌", 1790000000)
        self.store.live_watch_sample("1", "1231", 1790000100, "现场第一眼", title="一起听歌（跨年场）")
        self.store.live_watch_end("1", "1231", 1790000300, "self_exit", "合唱结束不想看了")
        self.store.live_watch_start("1", "1231", "一起听歌（跨年场）", 1790003600)
        self.store.live_watch_end("1", "1231", 1790004200, "cap", "")
        self.store.live_watch_start("1", "4567", "另一场直播", 1790010000)
        self.store.live_watch_end("1", "4567", 1790010600, "offline", "直播结束或未开播")

        data = self.store.live_watch_summary("1")
        self.assertEqual(data["pagination"]["total"], 2)
        rooms = {row["room_id"]: row for row in data["rows"]}
        self.assertEqual(set(rooms), {"1231", "4567"})
        gala = rooms["1231"]
        self.assertEqual(gala["sessions"], 2)
        self.assertEqual(gala["title"], "一起听歌（跨年场）")
        self.assertEqual(len(gala["session_rows"]), 2)
        self.assertEqual(gala["session_rows"][0]["end_kind"], "cap")
        self.assertEqual(gala["session_rows"][1]["end_kind"], "self_exit")
        self.assertEqual(gala["session_rows"][1]["note"], "现场第一眼")

    def test_summary_search_and_account_isolation(self):
        self.store.live_watch_start("1", "1231", "跨年晚会", 1790000000)
        self.store.live_watch_start("2", "9999", "别人的直播间", 1790000001)
        self.assertEqual(len(self.store.live_watch_summary("1")["rows"]), 1)
        self.assertEqual(len(self.store.live_watch_summary("2")["rows"]), 1)
        matched = self.store.live_watch_summary("1", search="跨年")["rows"]
        self.assertEqual(matched[0]["room_id"], "1231")
        self.assertEqual(self.store.live_watch_summary("1", search="不存在的词")["rows"], [])
        self.assertEqual(self.store.live_watch_summary("1")["pagination"]["pages"], 1)

    def test_live_watch_row_groups_sessions_in_one_row(self):
        room = {
            "room_id": "1231", "title": "一起听歌", "sessions": 2,
            "first_start": 1790000000, "last_start": 1790003600,
            "session_rows": [
                {"title": "一起听歌", "started_at": 1790003600, "updated_at": 1790004200,
                 "ended_at": 1790004200, "end_kind": "cap", "reason": "", "note": "最新观察"},
                {"title": "一起听歌", "started_at": 1790000000, "updated_at": 1790000300,
                 "ended_at": 1790000300, "end_kind": "self_exit", "reason": "合唱结束", "note": ""},
            ],
        }
        row = live_watch_row(room, "Asia/Shanghai")
        self.assertEqual(row["title"], "《一起听歌》直播间 1231")
        self.assertEqual(row["url"], "https://live.bilibili.com/1231")
        self.assertIn("围观 2 次", row["mode"])
        self.assertIn("麦麦自主决定退出", row["comment"])
        self.assertIn("合唱结束", row["comment"])
        self.assertIn("看完围观时长上限", row["comment"])
        self.assertEqual(row["outcome"], "看完围观时长上限")
        self.assertLess(row["first_time"], row["updated_time"])


class LivePluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = BilibiliAutopilotPlugin()
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.3.0"}, "live": {"enabled": True}})
        self.plugin._ctx = SimpleNamespace(logger=make_logger(), send=AsyncMock())
        self.clock = FakeClock()
        self.plugin.client = SimpleNamespace(
            uid="1", name="模拟账号",
            resolve_target=AsyncMock(return_value=SceneRef("live", room_id=1231)),
            live_room_brief=AsyncMock(return_value=live_room_brief()),
        )
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = StateStore(Path(folder.name) / "state.sqlite3")
        self.store.initialize(now=self.clock.now)
        self.engine = Autopilot(
            self.plugin.client, self.store, lambda: self.plugin.config,
            AsyncMock(), AsyncMock(return_value="随和好奇"), lambda: self.clock.now,
        )
        await self.engine.initialize()
        self.plugin.engine = self.engine
        self.watcher, self.sent, self.wake = make_watcher(self.clock, self.plugin.config)
        self.plugin._live_watcher = self.watcher
        self.plugin._persona = AsyncMock(return_value="随和好奇")

    async def test_inject_live_facts_into_same_session_reply(self):
        ref = SceneRef("live", room_id=1231)
        state = WatchSession(ref=ref, session="s1", reason="想去听歌", title="一起听歌")
        state.started_at = self.clock()
        state.deadline = state.started_at + 300
        state.samples = [{"time": self.clock(), "text": "现场第一眼"}]
        self.watcher.state = state
        result = await self.plugin.inject_live_facts(session_id="s1", extra_prompt="")
        self.assertIn("【看直播中】", result["modified_kwargs"]["extra_prompt"])
        other = await self.plugin.inject_live_facts(session_id="s2", extra_prompt="")
        self.assertNotIn("modified_kwargs", other)

    async def test_inject_disabled_or_missing_watcher_is_noop(self):
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.3.0"}, "live": {"enabled": False}})
        result = await self.plugin.inject_live_facts(session_id="s1", extra_prompt="")
        self.assertNotIn("modified_kwargs", result)
        self.plugin._live_watcher = None
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.3.0"}, "live": {"enabled": True}})
        result = await self.plugin.inject_live_facts(session_id="s1", extra_prompt="")
        self.assertNotIn("modified_kwargs", result)

    async def test_consider_watch_accepts_and_starts_session(self):
        self.plugin._generate_candidates = AsyncMock(return_value=WatchDecision(True, "直播间在唱歌，想去听听"))
        await self.plugin._consider_live_watch("s1", "room:1231", "快看 live.bilibili.com/1231")
        self.assertTrue(self.watcher.active())
        self.plugin.client.live_room_brief.assert_awaited_once()
        self.plugin._generate_candidates.assert_awaited_once()
        prompt = self.plugin._generate_candidates.await_args.args[0]
        self.assertIsInstance(prompt, list)
        self.assertIn("[autopilot:live_decision]", prompt[0]["content"])
        await self.watcher._task

    async def test_decide_live_continue_returns_model_decision(self):
        state = WatchSession(ref=SceneRef("live", room_id=1231), session="s1", reason="想看", title="一起听歌")
        state.started_at = self.clock.now
        state.samples = [{"time": self.clock.now, "text": "现场第一眼"}]
        self.plugin._generate_candidates = AsyncMock(
            return_value=WatchExitDecision(should_continue=False, reason="不想看了")
        )
        new_dynamics = [{"id": "d1", "text": "新动态", "time": 1790000050}]
        decision = await self.plugin._decide_live_continue(state, "现场文本", new_dynamics, "ZnJhbWU=")
        self.assertFalse(decision.should_continue)
        prompt = self.plugin._generate_candidates.await_args.args[0]
        content = prompt[0]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("[autopilot:live_exit]", content[0]["text"])
        self.assertIn("新动态", content[0]["text"])
        self.assertEqual(content[1], {"type": "image", "image_base64": "ZnJhbWU=", "image_format": "jpeg"})

    async def test_share_live_sends_to_resolved_groups(self):
        state = WatchSession(ref=SceneRef("live", room_id=1231), session="s1", reason="想看", title="一起听歌")
        self.plugin.set_plugin_config({
            "plugin": {"config_version": "0.3.0"},
            "share": {"qq_group_ids": ["123456789"]},
        })
        self.plugin.sharer = SimpleNamespace(
            resolve=AsyncMock(return_value={"session_id": "sess-1", "group_name": "测试群"}),
            send=SimpleNamespace(text=AsyncMock()),
        )
        sent = await self.plugin._share_live(state, "这个舞台绝了")
        self.assertTrue(sent)
        message = self.plugin.sharer.send.text.await_args.args[0]
        self.assertIn("一起听歌", message)
        self.assertIn("https://live.bilibili.com/1231", message)
        self.assertEqual(self.plugin.sharer.send.text.await_args.args[1], "sess-1")

    async def test_share_live_skips_without_groups(self):
        state = WatchSession(ref=SceneRef("live", room_id=1231), session="s1", reason="想看", title="一起听歌")
        self.plugin.sharer = SimpleNamespace(resolve=AsyncMock(), send=SimpleNamespace(text=AsyncMock()))
        self.assertFalse(await self.plugin._share_live(state, "感想"))
        self.plugin.sharer.resolve.assert_not_awaited()

    async def test_overview_reports_live_session_when_active(self):
        ref = SceneRef("live", room_id=1231)
        state = WatchSession(ref=ref, session="s1", reason="想看", title="一起听歌")
        state.started_at = self.clock.now
        state.deadline = state.started_at + 300
        state.samples = [{"time": self.clock.now, "text": "现场：歌手在安可"}]
        self.watcher.state = state
        overview = await self.plugin.autopilot_overview()
        self.assertIn("正在围观《一起听歌》", overview["live"])
        self.assertIn("live.bilibili.com/1231", overview["live"])
        self.watcher.state = None
        overview = await self.plugin.autopilot_overview()
        self.assertEqual(overview["live"], "")

    async def test_decide_live_continue_model_failure_returns_none(self):
        from local_bilibili_autopilot.models import ModelTimeoutError

        state = WatchSession(ref=SceneRef("live", room_id=1231), session="s1", reason="想看", title="一起听歌")
        state.started_at = self.clock.now
        self.plugin._generate_candidates = AsyncMock(side_effect=ModelTimeoutError("超时"))
        self.assertIsNone(await self.plugin._decide_live_continue(state))

    async def test_consider_watch_decline_never_starts_session(self):
        self.plugin._generate_candidates = AsyncMock(return_value=WatchDecision(False, "现在不太想看直播"))
        await self.plugin._consider_live_watch("s1", "room:1231", "快看 live.bilibili.com/1231")
        self.assertFalse(self.watcher.active())
        self.assertIsNone(self.watcher.state)
        self.assertEqual(self.wake, [])

    async def test_consider_watch_skips_video_targets_and_offline_rooms(self):
        self.plugin.client.resolve_target = AsyncMock(return_value=SceneRef("video", bvid="BV1av411o7i2"))
        await self.plugin._consider_live_watch("s1", "short:abcdef1", "b23.tv/abcdef1")
        self.plugin.client.live_room_brief.assert_not_awaited()
        self.plugin.client.resolve_target = AsyncMock(return_value=SceneRef("live", room_id=1231))
        self.plugin.client.live_room_brief = AsyncMock(return_value=live_room_brief(live_status=0))
        self.plugin._generate_candidates = AsyncMock()
        await self.plugin._consider_live_watch("s1", "room:1231", "live.bilibili.com/1231")
        self.plugin._generate_candidates.assert_not_awaited()
        self.assertFalse(self.watcher.active())

    async def test_consider_watch_model_failure_is_logged_and_ignored(self):
        from local_bilibili_autopilot.models import ModelTimeoutError

        self.plugin._generate_candidates = AsyncMock(side_effect=ModelTimeoutError("候选模型均超时"))
        await self.plugin._consider_live_watch("s1", "room:1231", "live.bilibili.com/1231")
        self.assertFalse(self.watcher.active())


if __name__ == "__main__":
    unittest.main()
