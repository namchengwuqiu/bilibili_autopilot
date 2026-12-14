"""候选池与评论机会调度；平台、模型及发送均为替身，不连接真实账号。"""

from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import asyncio
import json
import unittest

from local_bilibili_autopilot.config import AutopilotConfig
from local_bilibili_autopilot.engine import Autopilot
from local_bilibili_autopilot.models import DecisionValidationError, Evidence, VideoItem, parse_decision
from local_bilibili_autopilot.state import StateStore
from local_bilibili_autopilot.webui import record_row


ITEM = VideoItem("BV1234567890", 100, "深海的光", "2", "UP", 180)
EVIDENCE = Evidence("字幕", "深海生物利用发光器官吸引猎物，不同颜色与闪烁频率也能传递信号，这是海洋生态的一种适应方式。")


def answer(**changes):
    return json.dumps({"should_comment": True, "interest": .9, "comment": "这光还能传信，挺有意思",
                       "reason": "对发光方式感兴趣", "evidence_quote": "深海生物利用发光器官吸引猎物",
                       **changes}, ensure_ascii=False)


class CandidateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = datetime(2026, 10, 28, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.cfg = AutopilotConfig()
        self.cfg.comment.publish_enabled = True
        self.cfg.browse.autonomous_enabled = False
        self.cfg.browse.active_start_hour = self.cfg.browse.active_end_hour = 0
        self.cfg.replies.enabled = False
        self.client = AsyncMock()
        self.client.uid, self.client.name = "1", "模拟账号"
        self.client.check_account.return_value = "1"
        self.client.recommended.return_value = [ITEM]
        self.client.understand.return_value = ITEM, EVIDENCE
        self.client.publish.return_value = "500"
        self.selected = ITEM.bvid
        self.want_comment = True

        async def model(prompt, cfg):
            system = prompt[0]["content"]
            if "[autopilot:select_candidate]" in system:
                return json.dumps({"selected_bvid": self.selected, "reason": "结合兴趣重新考虑"})
            if "[autopilot:candidate]" in system:
                return answer(comment="")
            return answer(should_comment=self.want_comment, comment="这光还能传信，挺有意思" if self.want_comment else "")

        self.generate = AsyncMock(side_effect=model)
        self.review = AsyncMock(return_value=json.dumps({"supported": True, "kind": "factual", "reason": "有依据"}))
        self.store = StateStore(Path(self.temp.name) / "state.sqlite3")
        self.engine = Autopilot(self.client, self.store, lambda: self.cfg, self.generate,
                                AsyncMock(return_value="好奇"), lambda: self.now, review=self.review)
        await self.engine.initialize()
        await self.engine.start()

    def cooling(self):
        self.store.reserve("1", "BV0987654321", "已有评论", self.now, 0, 12, 0, .88)
        self.store.finish("1", "BV0987654321", "sent", "400")

    def save(self, item=ITEM, *, interest=.9, ts=None, retry=None, hours=48, limit=24):
        self.store.wait_video("1", item, self.now if ts is None else ts,
                              json.dumps({"video": asdict(item), "interest": interest, "comment": "",
                                          "reason": "感兴趣", "evidence_quote": "深海生物利用发光器官吸引猎物"}),
                              self.now if retry is None else retry, hours, limit, "deferred")

    async def test_cooling_only_screens_interest_without_draft_review_or_send_intent(self):
        self.cooling()
        self.assertIn("候选保留中", await self.engine.round())
        self.generate.assert_awaited_once()
        self.review.assert_not_awaited()
        self.client.publish.assert_not_awaited()
        rows = self.store.candidates("1", now=self.now, ready_only=False)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["fields"]["comment"], "")
        self.assertEqual(rows[0]["retry_at"], self.now + 2700)
        self.assertEqual(self.store.stats("1", 0)["attempts"], 1)

    async def test_full_pool_skips_browse_models_and_resumes_at_cooldown_boundary(self):
        self.cooling()
        self.cfg.browse.autonomous_enabled = True
        self.save()
        for index in range(5):
            self.save(replace(ITEM, bvid=f"BV{index:010d}"))

        self.assertIn("候选池已有 6 条可用视频", await self.engine.round())
        self.assertIsNone(self.store.latest_browse_decision("1"))
        self.client.recommended.assert_not_awaited()
        self.client.understand.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.review.assert_not_awaited()
        self.client.publish.assert_not_awaited()

        self.now += self.cfg.comment.min_interval_seconds - 10
        self.assertEqual(await self.engine.next_check_delay(), 10)
        self.now += 10
        self.assertIn("已提交评论", await self.engine.round())
        self.assertEqual(self.generate.await_count, 2)
        self.review.assert_awaited_once()
        self.client.publish.assert_awaited_once()
        self.client.recommended.assert_not_awaited()

    async def test_small_pool_stops_refilling_at_daily_comment_limit(self):
        self.cooling()
        self.now += 3600
        self.cfg.comment.per_day = 1
        self.cfg.browse.backlog_max_items = 2
        self.save()
        self.save(replace(ITEM, bvid="BV0000000001"))

        result = await self.engine.round()
        self.assertIn("今日评论额度已用完，候选池已有 2 条可用视频", result)
        self.generate.assert_not_awaited()
        self.client.recommended.assert_not_awaited()
        self.client.publish.assert_not_awaited()

        self.now = datetime(2026, 10, 29, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.assertIn("已提交评论", await self.engine.round())
        self.review.assert_awaited_once()
        self.client.publish.assert_awaited_once()

    async def test_candidates_expiring_before_next_comment_do_not_block_refill(self):
        self.cooling()
        for index in range(5):
            self.save(replace(ITEM, bvid=f"BV{index:010d}"))
        self.save(replace(ITEM, bvid="BV0000000005"), ts=self.now - 1800, hours=1)

        self.assertIn("候选保留中", await self.engine.round())
        self.client.recommended.assert_awaited_once()
        self.generate.assert_awaited_once()
        self.review.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_manual_preview_still_runs_with_full_waiting_pool(self):
        self.cooling()
        for index in range(6):
            self.save(replace(ITEM, bvid=f"BV{index:010d}"))

        self.assertIn("预览评论", await self.engine.round(preview=True))
        self.generate.assert_awaited_once()
        self.client.publish.assert_not_awaited()

    async def test_ready_candidate_runs_during_browse_rest_and_without_recommendations(self):
        self.save()
        self.cfg.browse.autonomous_enabled = True
        self.store.record_browse_decision("1", self.now, False, "浏览先休息", self.now + 1200)
        self.assertEqual(await self.engine.next_check_delay(), 1)
        self.assertIn("已提交评论", await self.engine.round())
        self.client.recommended.assert_not_awaited()
        self.client.understand.assert_awaited_once()
        self.review.assert_awaited_once()
        self.client.publish.assert_awaited_once()
        self.assertFalse(self.store.latest_browse_decision("1")["should_browse"])

    async def test_scheduler_wakes_at_cooldown_boundary(self):
        self.cooling()
        self.save(retry=self.now + 2700)
        self.cfg.browse.autonomous_enabled = True
        self.store.record_browse_decision("1", self.now, False, "休息", self.now + 1200)
        self.now += 2690
        self.assertEqual(await self.engine.next_check_delay(), 10)
        self.now += 10
        self.assertIn("已提交评论", await self.engine.round())

    async def test_account_read_backoff_does_not_spin_on_ready_candidates(self):
        self.save()
        self.store.read_failed("1", "account", self.now, "临时连接失败", 60)
        self.assertEqual(await self.engine.next_check_delay(), 60)
        await self.engine.round()
        self.generate.assert_not_awaited()

    async def test_recommendation_backoff_does_not_delay_comment_opportunity(self):
        self.cooling()
        self.save(retry=self.now + 2700)
        self.now += 2690
        self.store.read_failed("1", "recommendations", self.now, "临时连接失败", 60)
        self.assertEqual(await self.engine.next_check_delay(), 10)

    async def test_old_quota_candidate_does_not_reenter_browsing_after_declining(self):
        self.save()
        with self.store.connect() as db:
            db.execute("UPDATE visits SET outcome='quota_wait'")
        self.selected = ""
        await self.engine.round()
        await self.engine.round()
        self.assertEqual(self.generate.await_count, 1)
        self.client.understand.assert_not_awaited()

    async def test_declining_preserves_pool_and_throttle_survives_restart(self):
        self.save()
        self.selected = ""
        self.assertIn("本次未选中", await self.engine.round())
        row = self.store.page_records("1", "visits", "", 1)["rows"][0]
        self.assertEqual(record_row(row, "visits", "Asia/Shanghai")["outcome"], "本次未选中，仍保留候选")
        self.assertEqual(self.store.stats("1", 0)["views"], 1)
        self.client.understand.assert_not_awaited()
        await self.engine.initialize()
        await self.engine.round()
        self.assertEqual(self.generate.await_count, 1)
        self.assertEqual(await self.engine.next_check_delay(), 600)
        self.client.publish.assert_not_awaited()

    async def test_selection_outside_pool_is_rejected_without_reading_or_sending(self):
        self.save()
        self.selected = "BV0000000000"
        self.assertIn("候选选择未完成", await self.engine.round())
        self.client.understand.assert_not_awaited()
        self.client.publish.assert_not_awaited()
        self.assertFalse(self.engine.paused)
        self.assertEqual(await self.engine.next_check_delay(), 600)

    async def test_pause_during_selection_cancels_before_content_read(self):
        self.save()
        async def pause(*args):
            await self.engine.pause("测试暂停", "manual")
            return json.dumps({"selected_bvid": ITEM.bvid, "reason": "想聊"})
        self.generate.side_effect = pause
        self.assertIn("已暂停", await self.engine.round())
        self.client.understand.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_selected_candidate_can_be_rejected_after_fresh_read(self):
        self.save()
        self.want_comment = False
        self.assertIn("看过不评论", await self.engine.round())
        self.client.understand.assert_awaited_once()
        self.review.assert_not_awaited()
        self.client.publish.assert_not_awaited()
        self.assertEqual(self.store.candidates("1", now=self.now), [])

    async def test_daily_analysis_limit_prevents_candidate_read_and_hot_loop(self):
        self.save()
        self.cfg.browse.videos_per_day = 1
        self.assertIn("分析额度已用完", await self.engine.round())
        self.assertEqual(await self.engine.next_check_delay(), 600)
        self.generate.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_better_old_candidate_survives_new_lower_interest(self):
        self.save(ts=self.now - 3600, interest=.95, limit=1)
        fresh = replace(ITEM, bvid="BV0000000001")
        self.save(fresh, interest=.60, limit=1)
        self.assertEqual([r["bvid"] for r in self.store.candidates("1", now=self.now)], [ITEM.bvid])
        row = self.store.page_records("1", "visits", fresh.bvid, 1)["rows"][0]
        self.assertEqual(row["outcome"], "evicted")
        self.assertEqual(record_row(row, "visits", "Asia/Shanghai")["outcome"], "候选池已满，择优淘汰")

    async def test_true_expiry_and_legacy_capacity_migration_do_not_change_counts(self):
        self.save(ts=self.now - 7200, hours=1)
        self.assertEqual(self.store.candidates("1", now=self.now), [])
        row = self.store.page_records("1", "visits", "", 1)["rows"][0]
        self.assertEqual(row["outcome"], "expired")
        self.assertEqual(record_row(row, "visits", "Asia/Shanghai")["outcome"], "超过有效期")
        old = replace(ITEM, bvid="BV0000000001")
        self.save(old)
        with self.store.connect() as db:
            db.execute("UPDATE visits SET outcome='expired' WHERE bvid=?", (old.bvid,))
        before = self.store.stats("1", 0)
        self.store.initialize(self.now)
        self.store.initialize(self.now)
        self.assertEqual(self.store.stats("1", 0), before)
        row = self.store.page_records("1", "visits", old.bvid, 1)["rows"][0]
        self.assertEqual(row["outcome"], "evicted")

    async def test_selection_timeout_is_throttled_without_sending(self):
        self.save()
        self.generate.side_effect = asyncio.TimeoutError()
        self.assertIn("候选选择未完成", await self.engine.round())
        self.assertEqual(await self.engine.next_check_delay(), 600)
        self.client.publish.assert_not_awaited()

    async def test_interest_only_parser_rejects_drafts_and_ungrounded_quotes(self):
        for raw in [answer(), answer(comment="", evidence_quote="没有提供的内容")]:
            with self.subTest(raw=raw), self.assertRaises(DecisionValidationError):
                parse_decision(raw, EVIDENCE, 160, candidate_only=True)
        self.assertEqual(parse_decision(answer(comment=""), EVIDENCE, 160, candidate_only=True).comment, "")

    async def test_visibility_hold_and_unresolved_stop_refilling_when_pool_reaches_threshold(self):
        for kind in ("visibility_hold", "unresolved"):
            with self.subTest(kind=kind):
                self.store.set_meta("visibility_hold:1", str(self.now)) if kind == "visibility_hold" else (
                    self.store.reserve("1", "BV9999999999", "待核对评论", self.now - 7200, 0, 12, 0, .88)
                )
                for index in range(6):
                    self.save(replace(ITEM, bvid=f"BV{index:010d}"), retry=self.now + 600)
                self.client.recommended.reset_mock()
                self.client.understand.reset_mock()
                self.generate.reset_mock()
                result = await self.engine.round()
                self.assertIn("候选池已有 6 条可用视频，暂缓分析新视频", result)
                self.client.recommended.assert_not_awaited()
                self.client.understand.assert_not_awaited()
                self.generate.assert_not_awaited()
                with self.store.connect() as db:
                    db.execute("DELETE FROM meta WHERE key='visibility_hold:1'")
                    db.execute("DELETE FROM attempts")
                    db.execute("DELETE FROM visits")

    async def test_empty_filtered_recommendations_skip_browse_decision_model(self):
        self.cfg.browse.autonomous_enabled = True
        self.client.recommended.return_value = []
        result = await self.engine.round()
        self.assertIn("没有符合条件的新视频", result)
        self.generate.assert_not_awaited()
        choice = self.store.latest_browse_decision("1")
        self.assertIsNotNone(choice)
        self.assertFalse(choice["should_browse"])
        self.assertEqual(await self.engine.next_check_delay(), 600)

    async def test_fixed_interval_schedule_does_not_browse_early_on_visibility_wake(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from local_bilibili_autopilot.models import Visibility
        from local_bilibili_autopilot.plugin import BilibiliAutopilotPlugin

        self.cfg.browse.max_check_minutes = 30
        self.cfg.browse.interval_seconds = 1800
        self.cfg.browse.autonomous_enabled = False
        self.cfg.replies.enabled = False
        self.cfg.comment.min_interval_seconds = 300
        plugin = BilibiliAutopilotPlugin()
        plugin.set_plugin_config(self.cfg.model_dump())
        self.cfg = plugin.config
        plugin.engine, plugin.client = self.engine, self.client
        plugin._ctx = SimpleNamespace(logger=Mock())
        self.client.comment_visibility.return_value = Visibility.LISTED
        delays = []

        async def jump_to_next_wake():
            delay = await self.engine.next_check_delay()
            delays.append(delay)
            if len(delays) >= 2:
                raise asyncio.CancelledError
            self.now += delay
            second = replace(ITEM, bvid="BV1234567891")
            self.client.recommended.return_value = [second]
            self.client.understand.return_value = second, EVIDENCE
            self.generate.side_effect = None
            self.generate.return_value = answer(comment="这个捕猎方法真巧妙，海里还有好多小秘密。")
            raise asyncio.TimeoutError

        plugin._wake.wait = jump_to_next_wake
        with self.assertRaises(asyncio.CancelledError):
            await plugin._schedule()
        self.assertEqual(delays, [600, 1200])
        self.client.comment_visibility.assert_awaited_once()
        self.assertEqual((self.client.recommended.await_count, self.client.publish.await_count), (1, 1))

    async def test_wait_video_rolls_back_on_trim_failure(self):
        from unittest.mock import patch

        with patch.object(self.store, "_trim_waits", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                self.save()
        self.assertEqual(self.store.candidates("1", now=self.now, ready_only=False), [])
        self.assertEqual(self.store.stats("1", 0)["views"], 0)

    async def test_reply_backoff_avoids_one_second_spin_and_redundant_account_checks(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        import httpx
        from local_bilibili_autopilot.models import Visibility
        from local_bilibili_autopilot.plugin import BilibiliAutopilotPlugin

        self.cfg.browse.autonomous_enabled = True
        self.cfg.replies.enabled = True
        self.cfg.browse.read_retry_base_seconds = 60
        self.assertEqual(self.store.reserve("1", ITEM.bvid, "旧评论", self.now - 7200, 0, 10, 300, .88), "reserved")
        self.store.finish("1", ITEM.bvid, "sent", "500")
        self.store.record_browse_decision("1", self.now, False, "稍后再看", self.now + 600)
        self.store.set_meta("visibility_hold:1", str(self.now))
        for index in range(6):
            self.save(replace(ITEM, bvid=f"BV{index:010d}"))
        self.client.incoming_replies.side_effect = httpx.ConnectError("simulated")
        self.client.check_account.reset_mock()
        plugin = BilibiliAutopilotPlugin()
        plugin.set_plugin_config(self.cfg.model_dump())
        self.cfg = plugin.config
        plugin.engine, plugin.client = self.engine, self.client
        plugin._ctx = SimpleNamespace(logger=Mock())
        delays = []

        async def skip_sleep():
            delay = await self.engine.next_check_delay()
            delays.append(delay)
            if len(delays) >= 2:
                raise asyncio.CancelledError
            # 在 60 秒退避期间安排一条 20 秒后的可见性核对提前唤醒，验证核对独立运行且不重查回复账号。
            if len(delays) == 1:
                with self.store.connect() as db:
                    db.execute("INSERT INTO comment_checks VALUES (?,?,?,?,?,?,?,?)",
                               ("1", ITEM.bvid, "500", self.now - 600, self.now + 20, 0, "", ""))
                self.client.comment_visibility.return_value = Visibility.LISTED
                self.now += 20
                raise asyncio.TimeoutError

        plugin._wake.wait = skip_sleep
        with self.assertRaises(asyncio.CancelledError):
            await plugin._schedule()
        self.assertEqual(delays, [60, 40])
        self.client.incoming_replies.assert_awaited_once()
        self.client.comment_visibility.assert_awaited_once()
        # 第 1 轮 reply_round + round 各查 1 次账号；第 2 轮仅 round 查 1 次，reply_round 在退避期直接跳过。
        self.assertEqual(self.client.check_account.await_count, 3)
        self.client.publish.assert_not_awaited()
        self.client.publish_reply.assert_not_awaited()
        self.generate.assert_not_awaited()

        # 退避到期后网络恢复，回复轮询能正常执行并清空退避记录。
        self.now += 40
        self.client.incoming_replies.side_effect = None
        self.client.incoming_replies.return_value = []
        self.assertIn("没有需要处理的新回复", await self.engine.reply_round())
        self.assertEqual(self.store.recoveries("1"), [])
        self.assertEqual(self.store.last_reply_check("1"), self.now)

    async def test_stage_backoffs_keep_other_tasks_independent(self):
        self.cfg.browse.autonomous_enabled = True
        self.cfg.replies.enabled = True
        self.cfg.browse.read_retry_base_seconds = 60
        self.save(retry=self.now + 10)
        self.store.record_browse_decision("1", self.now - 600, False, "已到期", self.now)
        # 1) recommendations 退避不阻塞 10 秒后的候选评论，也不阻塞到期的 replies（未设 last_reply_check）。
        self.store.set_reply_check("1", self.now - 585)  # 15 秒后回复到期
        self.store.read_failed("1", "recommendations", self.now, "推荐临时超时", 60)
        self.assertEqual(await self.engine.next_check_delay(), 10)
        # 2) replies 退避 60 秒不阻塞 20 秒后的自主浏览，也不阻塞 25 秒后的固定间隔浏览。
        self.store.read_succeeded("1", "recommendations")
        self.store.record_browse_decision("1", self.now - 580, False, "20秒后再看", self.now + 20)
        self.store.set_meta("candidate_check:1", str(self.now + 600))
        self.store.read_failed("1", "replies", self.now, "回复临时超时", 60)
        self.assertEqual(await self.engine.next_check_delay(), 20)
        self.cfg.browse.autonomous_enabled = False
        self.store.set_meta("fixed_browse:1", str(self.now - 575))
        self.assertEqual(await self.engine.next_check_delay(), 25)
        self.cfg.browse.autonomous_enabled = True
        # 3) account 退避 60 秒统一延后浏览/回复/候选，但不阻塞 15 秒后的纯只读可见性核对。
        self.store.read_succeeded("1", "replies")
        self.store.read_failed("1", "account", self.now, "账号接口临时超时", 60)
        self.assertEqual(await self.engine.next_check_delay(), 60)
        with self.store.connect() as db:
            db.execute("INSERT INTO comment_checks VALUES (?,?,?,?,?,?,?,?)",
                       ("1", ITEM.bvid, "500", self.now - 600, self.now + 15, 0, "", ""))
        self.assertEqual(await self.engine.next_check_delay(), 15)
