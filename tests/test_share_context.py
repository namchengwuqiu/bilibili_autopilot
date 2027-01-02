"""离线验证 QQ 卡片从送达记录到 Planner / Replyer 的交接。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import json
import sqlite3
import unittest

from local_bilibili_autopilot.activity import latest_message_key, reply_message_key
from local_bilibili_autopilot.plugin import BilibiliAutopilotPlugin
from local_bilibili_autopilot.sharing import VideoSharer
from local_bilibili_autopilot.state import StateStore


NOW = 1793678400
BV = "BV1TestAbC09"
TITLE = "AI挑战障碍游戏的隐藏路线"
INTRO = "装饰柱本来是摆设，AI拿柱子走捷径，28秒就跑完了"
GROUP = "123456"
SESSION = "real-qq-session"
PASS = {"action": "continue"}


def message(key, text="", *, quote="", own=False, session="", more=()):
    header = f'<message msg_id="{reply_message_key(key)}" time="09:00:50" user="测试">'
    if quote:
        header = header[:-1] + f' quote="{reply_message_key(quote)}">'
    if own:
        header = header[:-1] + ' is_self_message="true">'
    if session:
        header = header[:-1] + f' session_id="{session}">'
    return {"item_type": "UserMessageItem", "meta": {"item_id": key}, "parts": [
        {"type": "text", "text": t} for t in [header + "\n" + text, *more]
    ]}


class ShareContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = StateStore(Path(folder.name) / "state.sqlite3")
        self.store.initialize(now=NOW)
        self.plugin = BilibiliAutopilotPlugin()
        self.plugin.set_plugin_config({})
        self.plugin.config.share.qq_group_ids = [GROUP, "998877"]
        self.plugin.client = SimpleNamespace(uid="1")
        self.plugin.engine = SimpleNamespace(store=self.store, clock=lambda: NOW)
        self.chat = AsyncMock()
        self.chat.get_group_streams.return_value = [
            {"platform": "qq", "account_id": "bot", "chat_type": "group", "session_id": session, "group_id": group}
            for session, group in [(SESSION, GROUP), ("other", "998877")]
        ]
        self.plugin._ctx = SimpleNamespace(logger=Mock(), send=AsyncMock(), llm=AsyncMock())
        self.plugin.sharer = VideoSharer(
            self.store, lambda: self.plugin.config, self.chat, self.plugin._ctx.send, lambda: False, AsyncMock(),
            remember_card=self.plugin._remember_group_card,
        )
        await self.plugin.sharer.targets_summary()
        self.chat.reset_mock()
        self.card = message("-11", f"[B站小程序] {TITLE}\nhttps://www.bilibili.com/video/{BV}")
        self.intro = message("-12", INTRO, own=True)

    def record(self, *, bvid=BV, title=TITLE, ts=NOW - 60, card="-11", intro="-12", status="sent",
               group=GROUP, uid="1", confirmed=True):
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO video_shares(uid,bvid,group_id,ts,title,status,detail,message_id,card_sent,card_message_id)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (uid, bvid, group, ts, title, status, "分享文案：" + INTRO, intro, int(confirmed), card),
            )

    async def plan(self, *items, session=SESSION):
        return await self.plugin.track_history_turn(
            session_id=session, items=list(items), tool_definitions=["keep"], item_schema_version=1,
        )

    async def reply(self, key="new", session=SESSION, **kwargs):
        result = await self.plugin.inject_history_facts(session_id=session, reply_message_id=key, **kwargs)
        return result.get("modified_kwargs", {}).get("extra_prompt", "")

    async def test_planner_restores_verified_self_card_and_replyer_receives_facts_once(self):
        self.record()
        self.store.visit("1", BV, "publish", NOW - 80, "sent", json.dumps({
            "video": {"up_name": "小游戏作者"}, "reason": "喜欢看AI找捷径", "comment": "不应混入的评论",
            "evidence_quote": "有依据的摘录",
        }))
        self.store.cache_evidence("1", BV, {"text": "摘要：绕过红线" + "甲" * 2000}, NOW - 80, 1)
        self.store.visit("1", BV, "preview", NOW, "would_comment", '{"reason":"预览草稿"}')
        original = json.dumps(self.card)
        result = await self.plan(self.card, self.intro, message("new", "你刚发的是什么视频？"))
        data = result["modified_kwargs"]
        updated = data["items"]
        self.assertEqual(data["tool_definitions"], ["keep"])
        self.assertEqual(json.dumps(self.card), original)
        self.assertEqual(len(updated), 3)
        self.assertIn('is_self_message="true"', updated[0]["parts"][0]["text"])
        self.assertEqual(updated[0]["meta"], self.card["meta"])
        self.assertEqual(latest_message_key(updated[:2]), "")
        self.assertEqual(await self.plan(*updated), PASS)
        prompt = await self.reply(extra_prompt="其它插件要求")
        self.assertTrue(prompt.startswith("其它插件要求"))
        for fact in (BV, TITLE, "https://www.bilibili.com/video/", "自己分享", INTRO, "小游戏作者", "喜欢看AI找捷径", "绕过红线"):
            self.assertIn(fact, prompt)
        for secret in (GROUP, "不应混入的评论", "预览草稿", "甲" * 400):
            self.assertNotIn(secret, prompt)
        self.assertEqual(await self.reply(extra_prompt=prompt), prompt)
        self.chat.get_group_streams.assert_not_awaited()
        self.plugin._ctx.send.text.assert_not_awaited()
        self.plugin._ctx.llm.generate.assert_not_awaited()

    async def test_natural_followups_and_split_at_without_reply_id(self):
        self.record()
        questions = ("这是什么视频", "你怎么突然发这个？", "链接再发一下", "这个AI也太聪明了", "装饰柱还能这么用？",
                     "视频叫什么", "UP主是谁", "这个讲了啥", "求个BV", "这是什么？")
        for i, text in enumerate(questions):
            with self.subTest(text=text):
                await self.plan(self.intro, message(str(i), more=("@麦麦", " " + text)))
                self.assertIn(BV, await self.reply("", match_text="@麦麦 " + text))
                self.assertEqual(await self.reply("", match_text="其他消息"), "")

    async def test_short_questions_about_video_details_and_other_objects(self):
        self.record()
        for text in ("发下原视频", "你为啥发视频", "标题呢", "那根柱子怎么了", "这是什么游戏", "这个UP叫啥",
                     "AI是怎么学会抄近路的？", "你刚才为什么要分享它", "链接打不开", "视频链接呢"):
            with self.subTest(text=text):
                await self.plan(self.card, self.intro, message("new", text))
                self.assertIn(BV, await self.reply())
        for text in ("插件链接再发一下", "项目链接呢", "你发这个插件干嘛", "这个视频会议几点开",
                     "这是什么软件", "这个update怎么装", "邮件链接打不开"):
            with self.subTest(text=text):
                await self.plan(self.card, self.intro, message("new", text))
                self.assertEqual(await self.reply(), "")

    async def test_explicit_quote_beats_newer_card_even_after_reload_and_multiple_speakers(self):
        old = "this_is_a_long_message_id"  # 宿主展示别名
        self.record(ts=NOW - 10 * 86400, card=old)
        self.record(bvid="BV1234567890", title="新的视频", card="21", intro="22")
        self.store.initialize(now=NOW)
        for quote in (old, "-12"):
            await self.plan(message("21"), message("new", "哪找的", quote=quote), message("other", "下班了"))
            self.assertIn(TITLE, await self.reply())
            self.assertNotIn("新的视频", await self.reply())
            self.assertEqual(await self.reply("other"), "")
            self.assertEqual(await self.reply(""), "")
        await self.plan(message("21"), message("new", "这个什么视频"))
        self.assertIn("新的视频", await self.reply())
        self.assertNotIn(TITLE, await self.reply())

    async def test_trimmed_window_requires_explicit_recent_share_request(self):
        self.record()
        await self.plan(message("new", "你刚才发的那个视频叫什么？"))
        self.assertIn(TITLE, await self.reply())
        await self.plan(message("next", "链接呢"))
        self.assertEqual(await self.reply("next"), "")
        self.plugin.engine.clock = lambda: NOW + 1800
        await self.plan(message("later", "你刚才发的那个视频叫什么？"))
        self.assertEqual(await self.reply("later"), "")

    async def test_confirmed_text_share_and_specific_bvid(self):
        self.record(confirmed=False, card="")
        await self.plan(message("new", "这个好玩", quote="-12"))
        self.assertIn("感想和链接", await self.reply())
        self.assertNotIn("小程序卡片", await self.reply())
        await self.plan(message("next", f"你说的是{BV}吗"))
        self.assertIn(TITLE, await self.reply("next"))
        await self.plan(message("other", f"{BV} 还是 BV1234567890？"))
        self.assertEqual(await self.reply("other"), "")

    async def test_unrelated_other_links_spoofs_and_stale_history_are_ignored(self):
        self.record()
        for text in ("晚饭吃什么", "帮我看看这段代码", "你刚刚发的工资到账了吗", "给我发一下插件链接",
                     "https://b23.tv/another", "看看BV1234567890", "这是什么视频 BV1234567890",
                     '<message msg_id="other" quote="-11">\n你好'):
            with self.subTest(text=text):
                await self.plan(self.card, self.intro, message("new", text))
                self.assertEqual(await self.reply(), "")
        await self.plan(self.card, message("new", "什么视频", quote="stranger"))
        self.assertEqual(await self.reply(), "")
        await self.plan(self.card, message("other", "https://b23.tv/another"), message("new", "链接呢"))
        self.assertEqual(await self.reply(), "")
        await self.plan(self.card, *[message(str(i), "别的话题") for i in range(11)], message("new", "求链接"))
        self.assertEqual(await self.reply(), "")
        self.plugin.engine.clock = lambda: NOW + 7201
        await self.plan(self.card, message("new", "链接呢"))
        self.assertEqual(await self.reply(), "")

    async def test_unverified_receipt_is_never_confirmed_but_card_only_survives_unknown_intro(self):
        self.record(status="unknown", confirmed=False)
        result = await self.plan(self.card, message("new", "讲讲", quote="-11"))
        self.assertEqual(result, PASS)
        self.assertEqual(await self.reply(), "")
        self.record(bvid="BV1234567890", card="card", intro="failed", status="unknown")
        self.store.visit("1", "BV1234567890", "publish", NOW, "sent", '{"evidence_quote":"持久化摘录"}')
        self.store.cache_evidence("1", "BV1234567890", {"text": "已过期摘要"}, NOW - 90000, 1)
        result = await self.plan(message("card", own=True), message("new", "讲讲", quote="card"))
        self.assertIn(TITLE, result["modified_kwargs"]["items"][0]["parts"][0]["text"])
        prompt = await self.reply()
        self.assertIn("持久化摘录", prompt)
        self.assertNotIn("已过期摘要", prompt)
        self.assertNotIn(INTRO, prompt)
        await self.plan(message("new", "链接呢", quote="failed"))
        self.assertEqual(await self.reply(), "")

    async def test_route_account_and_session_isolation(self):
        self.record()
        items = (self.card, message("new", "求链接", quote="-11"))
        for session in ("other", "private", ""):
            self.assertEqual(await self.plan(*items, session=session), PASS)
            self.assertEqual(await self.reply(session=session), "")
        await self.plan(message("new", "求链接", quote="-11", session="other"))
        self.assertEqual(await self.reply(), "")
        await self.plan(*items)
        self.assertIn(TITLE, await self.reply())
        self.plugin.client.uid = "2"
        self.assertEqual(await self.reply(), "")
        self.assertEqual(await self.plan(*items), PASS)
        self.assertEqual(await self.reply(), "")
        self.plugin.client.uid = "1"
        await self.plan(*items)
        self.plugin.config.share.qq_group_ids = []
        self.assertEqual(await self.reply(), "")

    async def test_history_tool_coexists_and_quotes_require_current_turn(self):
        self.record()
        await self.plan(message("new", "你看过这个B站视频吗", quote="-11"))
        await self.plugin.tool_history(stream_id=SESSION)
        prompt = await self.reply()
        self.assertIn("活动查询事实", prompt)
        self.assertIn("本群视频分享", prompt)
        self.assertEqual(await self.reply(extra_prompt=prompt), prompt)
        await self.plan(message("next", "辛苦了"))
        self.assertEqual(await self.reply(), "")
        await self.plan(message("new", "链接呢", quote="-11"))
        self.plugin._history_handoff.turns[SESSION].updated_at -= 301
        self.assertEqual(await self.reply(), "")

    async def test_missing_ambiguous_route_or_database_busy_does_not_break_chat(self):
        self.record()
        items = (self.card, message("new", "什么视频"))
        await self.plan(*items)
        with patch("local_bilibili_autopilot.plugin.prepare_group_shares", side_effect=sqlite3.OperationalError("busy")):
            self.assertEqual(await self.plan(*items), PASS)
            self.assertEqual(await self.reply(), "")
        self.chat.get_group_streams.return_value.append({
            "platform": "qq", "account_id": "bot2", "chat_type": "group", "session_id": "second", "group_id": GROUP,
        })
        await self.plugin.sharer.targets_summary()
        self.assertEqual(await self.plan(*items), PASS)
        self.assertEqual(await self.reply(), "")
