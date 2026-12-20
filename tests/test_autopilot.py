from datetime import datetime
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import asyncio
import json
import unittest

from local_bilibili_autopilot.client import BiliClient, PlatformError, UnknownPublish
from local_bilibili_autopilot.config import AutopilotConfig
from local_bilibili_autopilot.engine import Autopilot
from local_bilibili_autopilot.models import (Evidence, IncomingReply, ModelResponseError, ModelTimeoutError, VideoItem, Visibility, active_time, local_day_start,
                                           parse_browse_decision, parse_decision, recommendations)
from local_bilibili_autopilot.state import StateStore


ITEM = VideoItem("BV1234567890", 100, "深海生物的光", "2002", "科普UP", 180)
EVIDENCE = Evidence("字幕", "深海生物利用发光器官吸引猎物，不同颜色与闪烁频率也能在黑暗环境中传递信号，这是海洋生态的一种适应方式。")
NOW = datetime(2026, 10, 19, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


def decision(**changes):
    fields = {"should_comment": True, "interest": 0.9, "comment": "原来深海的光既能捕猎又能传信，这种适应方式好有意思。",
              "reason": "对深海生态有兴趣，发光用途具体有趣", "evidence_quote": "深海生物利用发光器官吸引猎物"}
    fields.update(changes)
    return json.dumps(fields, ensure_ascii=False)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = AutopilotConfig()
        self.cfg.replies.enabled = False
        self.cfg.browse.autonomous_enabled = False
        self.cfg.browse.max_check_minutes = 180
        self.cfg.browse.interval_seconds = 1800
        self.cfg.comment.publish_enabled = True
        self.cfg.browse.active_start_hour = self.cfg.browse.active_end_hour = 0
        self.now = NOW
        self.client = AsyncMock()
        self.client.uid, self.client.name = "1001", "模拟账号"
        self.client.check_account.return_value = "1001"
        self.client.recommended.return_value = [ITEM]
        self.client.understand.return_value = ITEM, EVIDENCE
        self.client.publish.return_value = "9988"
        self.generate = AsyncMock(return_value=decision())
        self.persona = AsyncMock(return_value="好奇、喜欢海洋生物")
        self.store = StateStore(Path(self.temp.name) / "state.sqlite3")
        self.engine = Autopilot(self.client, self.store, lambda: self.cfg, self.generate, self.persona, lambda: self.now, review=AsyncMock(return_value=json.dumps({"supported":True,"kind":"factual","reason":"模拟复核通过"})))
        await self.engine.initialize()

    async def test_two_scheduled_checks_are_read_only_and_restart_safe(self):
        await self.engine.start()
        await self.engine.round()
        self.client.comment_visibility.return_value = Visibility.DIFFERENT
        self.now += 599
        await self.engine.check_due_visibility()
        self.client.comment_visibility.assert_not_awaited()
        self.now += 1
        self.assertFalse(await self.engine.check_due_visibility())
        self.client.comment_visibility.assert_awaited_once_with("BV1234567890", "9988", "1001")
        await self.engine.initialize()
        self.now += 1800
        self.cfg.comment.track_visibility = False
        await self.engine.check_due_visibility()
        self.cfg.comment.track_visibility = True
        self.client.comment_visibility.return_value = Visibility.LISTED
        self.assertFalse(await self.engine.check_due_visibility())
        await self.engine.check_due_visibility()
        self.assertEqual(self.client.comment_visibility.await_count, 2)
        self.client.publish.assert_awaited_once()
        self.generate.assert_awaited_once()
        row = self.store.page_records("1001", "attempts", "", 1)["rows"][0]
        self.assertEqual((row["check"]["first_result"], row["check"]["result"]), ("DIFFERENT", "LISTED"))
        self.assertEqual(row["status"], "sent")
        self.assertIsNone(self.store.due_check("1001", self.now))

    async def test_persistent_visibility_hold_is_scoped_and_explicitly_released(self):
        await self.engine.start()
        uid = self.client.uid
        for i in range(4):
            bv = f"BV{i:010d}"
            with self.store.connect() as db:
                db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)", (uid, bv, self.now, "原文", bv, "pending", ""))
            self.store.finish(uid, bv, "sent", str(9000+i), track=True)
            self.now += 600
            row = self.store.due_check(uid, self.now)
            self.assertIsNone(self.store.due_check("other", self.now))
            self.assertFalse(self.store.record_check(row, Visibility.DIFFERENT, self.now, 3))
            self.now += 1800
            self.assertFalse(self.store.record_check(row, Visibility.AUTHOR, self.now, 3))
            again = self.store.due_check(uid, self.now)
            result = Visibility.UNKNOWN if i == 0 else Visibility.DIFFERENT
            self.assertEqual(self.store.record_check(again, result, self.now, 3), i == 3)
            self.now += 600
        await self.engine.initialize()
        self.assertTrue(self.store.stats(uid, 0)["visibility_hold"])
        self.assertFalse(self.store.stats("other", 0)["visibility_hold"])
        self.assertIn("暂缓一级评论", await self.engine.status())
        self.assertEqual(self.store.reserve(uid, ITEM.bvid, "新评论", self.now, 0, 12, 0, .88), "visibility_hold")
        await self.engine.start(automatic=True)
        self.assertTrue(self.store.stats(uid, 0)["visibility_hold"])
        await self.engine.start()
        self.assertFalse(self.store.stats(uid, 0)["visibility_hold"])
        self.assertEqual(self.store.reserve(uid, ITEM.bvid, "新评论", self.now, 0, 12, 0, .88), "reserved")
        self.client.publish.assert_not_awaited()

    def seed_visibility_hold(self, held):
        uid = self.client.uid
        with self.store.connect() as db:
            for i in range(3):
                checked = held - i * 2700
                db.execute("INSERT INTO comment_checks VALUES (?,?,?,?,?,?,?,?)",
                           (uid, f"BV{i:010d}", str(9000+i), checked-2400, 0, checked, "DIFFERENT", "DIFFERENT"))
        self.store.set_meta("visibility_hold:" + uid, str(held))

    async def test_probe_at_six_hours_then_two_checks_before_release(self):
        await self.engine.start()
        uid = self.client.uid
        held = self.now - 6 * 3600 + 15
        self.seed_visibility_hold(held)
        self.store.set_meta("visibility_retry:" + uid, str(self.now + 1800))
        self.assertEqual(await self.engine.next_check_delay(), 15)
        self.assertEqual(self.store.reserve(uid, ITEM.bvid, "早了", self.now, 0, 12, 0, .88,
                                           allow_probe=True), "visibility_hold")
        self.now += 15
        self.cfg.comment.track_visibility = False
        self.assertTrue(self.engine.publication_hold(self.store.stats(uid, 0)))
        self.cfg.comment.track_visibility = True
        self.assertIn("试发一条", await self.engine.status())
        self.assertEqual(self.store.reserve(uid, ITEM.bvid, "超限", self.now, 0, 0, 0, .88,
                                           allow_probe=True), "daily_limit")
        await self.engine.round()
        self.client.publish.assert_awaited_once()
        await self.engine.initialize()
        self.assertEqual(self.store.next_check_time(uid, self.now), self.now + 600)
        self.assertEqual(self.store.reserve(uid, "BV9876543210", "另一条", self.now, 0, 12, 0, .88,
                                           allow_probe=True), "visibility_hold")
        self.assertIsNone(self.store.due_visibility_recheck(uid, self.now + 1800))
        self.assertFalse(self.store.finish_visibility_recheck(uid, self.now + 1800,
                                                              expected_hold=str(held), passed=True))
        self.client.comment_visibility.side_effect = [Visibility.LISTED, Visibility.OLDER]
        self.now += 600
        await self.engine.check_due_visibility()
        self.assertTrue(self.store.stats(uid, 0)["visibility_hold"])
        await self.engine.initialize()
        self.now += 1800
        await self.engine.check_due_visibility()
        self.assertFalse(self.store.stats(uid, 0)["visibility_hold"])
        self.assertNotIn("visibility_probe:" + uid, self.store.control())
        self.client.publish.assert_awaited_once()

    async def test_probe_inconclusive_restarts_six_hours_from_second_check(self):
        await self.engine.start()
        uid = self.client.uid
        self.seed_visibility_hold(self.now - 7 * 3600)
        await self.engine.round()
        self.client.publish.assert_awaited_once()
        self.client.comment_visibility.side_effect = [Visibility.UNKNOWN, Visibility.LISTED]
        self.now += 600
        await self.engine.check_due_visibility()
        self.now += 1800
        await self.engine.check_due_visibility()
        await self.engine.initialize()
        self.assertEqual(self.store.stats(uid, 0)["visibility_probe_at"], self.now + 21600)
        self.assertIsNone(self.store.due_visibility_recheck(uid, self.now + 21000))
        self.now += 21599
        self.assertTrue(self.engine.publication_hold(self.store.stats(uid, 0)))
        self.now += 1
        self.assertTrue(self.engine.probe_ready(self.store.stats(uid, 0)))
        self.assertEqual(self.store.reserve(uid, "BV9876543210", "另一条", self.now, 0, 12, 0, .88,
                                           allow_probe=True), "reserved")
        self.store.finish(uid, "BV9876543210", "unknown")
        self.now += 21600
        self.assertFalse(self.engine.probe_ready(self.store.stats(uid, 0)))
        self.assertEqual(self.store.reserve(uid, "BV9896543210", "未核对", self.now, 0, 12, 0, .88,
                                           allow_probe=True), "unresolved")

    async def test_probe_overdue_is_checked_before_another_probe(self):
        await self.engine.start()
        uid = self.client.uid
        self.seed_visibility_hold(self.now - 21600)
        await self.engine.round()
        self.client.publish.assert_awaited_once()
        self.now += 7 * 3600
        self.assertFalse(self.engine.probe_ready(self.store.stats(uid, 0)))
        self.assertIsNotNone(self.store.due_check(uid, self.now))
        self.now += 17 * 3600
        self.assertTrue(self.engine.probe_ready(self.store.stats(uid, 0)))
        self.assertIsNone(self.store.due_check(uid, self.now))

    async def test_legacy_hold_rechecks_old_comments_without_posting_or_clearing_unknown(self):
        await self.engine.start()
        self.seed_visibility_hold(self.now - 4 * 86400)
        uid = self.client.uid
        self.store.set_meta("visibility_hold:other", str(self.now))
        with self.store.connect() as db:
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
                       (uid, ITEM.bvid, self.now, "待核对", "digest", "unknown", ""))
        await self.engine.initialize()
        self.client.comment_visibility.side_effect = [Visibility.OLDER, Visibility.LISTED, Visibility.OLDER]
        await self.engine.check_due_visibility()
        self.assertEqual(self.client.comment_visibility.await_count, 3)
        stats = self.store.stats(uid, 0)
        self.assertFalse(stats["visibility_hold"])
        self.assertTrue(self.store.stats("other", 0)["visibility_hold"])
        self.assertEqual(stats["unresolved"], [ITEM.bvid])
        self.assertEqual(float(self.store.control()["visibility_reset:" + uid]), self.now)
        self.client.publish.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_recheck_requires_all_targets_and_persists_retry_time(self):
        await self.engine.start()
        self.seed_visibility_hold(self.now - 1800 + 15)
        uid = self.client.uid
        self.assertEqual(await self.engine.next_check_delay(), 15)
        await self.engine.check_due_visibility()
        self.client.comment_visibility.assert_not_awaited()
        self.now += 15
        failures = (Visibility.DIFFERENT, Visibility.AUTHOR, Visibility.MISSING, Visibility.CLOSED,
                    Visibility.LOCATED, Visibility.UNKNOWN, asyncio.TimeoutError())
        for index, failure in enumerate(failures):
            with self.subTest(failure=failure):
                self.client.comment_visibility.side_effect = [Visibility.LISTED, failure]
                await self.engine.check_due_visibility()
                self.assertTrue(self.store.stats(uid, 0)["visibility_hold"])
                await self.engine.initialize()
                delay = 3600 if index == 0 else 7200
                self.assertEqual(self.store.next_check_time(uid, self.now), self.now + delay)
                self.now += delay - 1
                await self.engine.check_due_visibility()
                self.now += 1
        self.client.comment_visibility.side_effect = None
        self.client.comment_visibility.return_value = Visibility.OLDER
        await self.engine.check_due_visibility()
        self.assertFalse(self.store.stats(uid, 0)["visibility_hold"])
        self.assertNotIn("visibility_retry:" + uid, self.store.control())
        self.client.publish.assert_not_awaited()

    async def test_missing_history_retries_and_stale_recheck_cannot_release_new_hold(self):
        await self.engine.start()
        uid = self.client.uid
        held = str(self.now - 86400)
        self.store.set_meta("visibility_hold:" + uid, held)
        await self.engine.check_due_visibility()
        self.assertEqual(self.store.next_check_time(uid, self.now), self.now + 3600)
        self.client.comment_visibility.assert_not_awaited()
        await self.engine.start()
        self.seed_visibility_hold(self.now)
        self.now += 1800
        self.assertFalse(self.store.finish_visibility_recheck(uid, self.now, expected_hold=held, passed=True))
        self.assertTrue(self.store.stats(uid, 0)["visibility_hold"])

    async def test_pause_or_disabled_tracking_prevents_auto_release(self):
        await self.engine.start()
        self.seed_visibility_hold(self.now - 86400)
        self.cfg.comment.track_visibility = False
        await self.engine.check_due_visibility()
        self.client.comment_visibility.assert_not_awaited()
        self.cfg.comment.track_visibility = True

        async def pause_while_reading(*args):
            await self.engine.pause("手动暂停", kind="manual")
            return Visibility.LISTED

        self.client.comment_visibility.side_effect = pause_while_reading
        await self.engine.check_due_visibility()
        await self.engine.check_due_visibility()
        self.client.comment_visibility.assert_awaited_once()
        self.assertTrue(self.store.stats(self.client.uid, 0)["visibility_hold"])
        self.assertTrue(self.engine.paused)

    async def test_manual_start_from_paused_preserves_visibility_hold_until_second_start(self):
        await self.engine.start()
        uid = self.client.uid
        self.store.set_meta("visibility_hold:" + uid, str(self.now))
        await self.engine.pause("临时故障", kind="error")
        # 处于暂停状态时，首次手动 start 只恢复浏览与跟进调度，保留一级评论展示保护。
        first = await self.engine.start()
        self.assertFalse(self.engine.paused)
        self.assertTrue(self.store.stats(uid, 0)["visibility_hold"])
        self.assertIn("再次执行 start", first)
        # 运行状态下再次手动 start 才显式解除展示保护。
        await self.engine.start()
        self.assertFalse(self.store.stats(uid, 0)["visibility_hold"])

    async def test_visibility_threshold_zero_records_both_checks_without_stopping_posts(self):
        await self.engine.start()
        self.cfg.comment.visibility_pause_after = 0
        await self.engine.round()
        self.client.comment_visibility.return_value = Visibility.AUTHOR
        for elapsed in (600, 1800):
            self.now += elapsed
            self.assertFalse(await self.engine.check_due_visibility())
        self.assertFalse(self.store.stats(self.client.uid, 0)["visibility_hold"])
        row = self.store.page_records(self.client.uid, "attempts", "", 1)["rows"][0]
        self.assertEqual(row["check"]["first_result"], "AUTHOR")
        self.assertEqual(row["check"]["result"], "AUTHOR")
        self.assertEqual(row["check"]["next_at"], 0)

    async def test_unknown_or_stale_checks_never_count_as_discrepancies(self):
        await self.engine.start()
        self.cfg.comment.visibility_pause_after = 1
        await self.engine.round()
        self.now += 2300
        self.client.comment_visibility.side_effect = asyncio.TimeoutError
        self.assertFalse(await self.engine.check_due_visibility())
        self.now += 300
        self.assertIsNone(self.store.due_check(self.client.uid, self.now))
        self.now += 600
        self.client.comment_visibility.side_effect = None
        self.client.comment_visibility.return_value = Visibility.AUTHOR
        self.assertFalse(await self.engine.check_due_visibility())
        self.assertFalse(self.store.stats(self.client.uid, 0)["visibility_hold"])
        self.assertIsNone(self.store.due_check(self.client.uid, self.now+86400))

    async def test_recent_style_only_shares_common_habits_and_blocks_reused_openings(self):
        await self.engine.start()
        for i, text in enumerate(("这个设计真的挺好玩，旁白有意思", "这个设计真的挺耐看，值得留意配色")):
            bv = f"BV{i:010d}"
            self.assertEqual(self.store.reserve("1001", bv, text, NOW-8000+i, 0, 12, 0, .88), "reserved")
            self.store.finish("1001", bv, "sent", str(600+i))
        self.assertEqual(self.store.reserve("1001", "BV0000000003", "这个设计真的改变了结局", NOW, 0, 12, 0, .88),
                         "repeated_framing")
        await self.engine.round()
        data = json.loads(self.generate.await_args.args[0][1]["content"])
        self.assertIn("挺", data["recent_style"])
        self.assertNotIn("旁白", str(data))
        self.assertEqual(self.store.recent_comments("other"), [])

    async def test_repetitive_comment_skips_review_and_publication(self):
        await self.engine.start()
        for i, text in enumerate(("这个设计真的挺好玩，旁白有意思", "这个设计真的挺耐看，值得留意配色")):
            bv = f"BV{i:010d}"
            self.store.reserve("1001", bv, text, NOW-8000+i, 0, 12, 0, .88)
            self.store.finish("1001", bv, "sent", str(600+i))
        self.generate.return_value = decision(comment="这个设计真的改变了结局")
        self.assertIn("同一开头或结尾", await self.engine.round())
        self.engine.review.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_initial_state_does_not_browse_or_publish(self):
        self.assertTrue(self.engine.paused)
        await self.engine.round()
        self.client.recommended.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_explicit_preview_never_publishes_with_publish_switch_on(self):
        result = await self.engine.round(preview=True)
        self.assertIn("预览评论", result)
        self.client.publish.assert_not_awaited()
        self.assertEqual(self.store.stats("1001", 0)["attempts"], 0)
        self.assertTrue(self.engine.paused)

    async def test_scheduled_preview_when_switch_off(self):
        self.cfg.comment.publish_enabled = False
        await self.engine.start()
        self.assertIn("预览评论", await self.engine.round())
        self.client.publish.assert_not_awaited()

    async def test_share_callback_runs_after_success_is_persisted(self):
        async def share(uid, item):
            self.assertEqual(self.store.own_comments(uid)["9988"]["bvid"], item.bvid)
            return "已分享至群聊"
        self.engine.share_video = AsyncMock(side_effect=share)
        await self.engine.start()
        self.assertIn("已分享至群聊", await self.engine.round())
        self.engine.share_video.assert_awaited_once_with(self.client.uid, ITEM)

    async def test_preview_and_skipped_comments_do_not_share(self):
        self.engine.share_video = AsyncMock(return_value="已分享至群聊")
        await self.engine.round(preview=True)
        await self.engine.start()
        self.generate.return_value = decision(should_comment=False, interest=.8, comment="", evidence_quote="")
        await self.engine.round()
        self.engine.share_video.assert_not_awaited()

    async def test_share_failure_does_not_pause_or_undo_successful_comment(self):
        self.engine.share_video = AsyncMock(side_effect=RuntimeError("test"))
        await self.engine.start()
        self.assertIn("群分享处理失败", await self.engine.round())
        self.assertFalse(self.engine.paused)
        self.assertEqual(self.store.own_comments(self.client.uid)["9988"]["bvid"], ITEM.bvid)

    async def test_preview_does_not_consume_live_video_opportunity(self):
        await self.engine.round(preview=True)
        await self.engine.start()
        result = await self.engine.round()
        self.assertIn("已提交评论", result)
        self.client.publish.assert_awaited_once()
        self.assertEqual(self.store.stats("1001", 0)["attempts"], 1)

    async def test_no_repeated_comment_after_restart(self):
        await self.engine.start()
        await self.engine.round()
        self.now += 7200
        restored = Autopilot(self.client, self.store, lambda: self.cfg, self.generate, self.persona, lambda: self.now, review=AsyncMock(return_value=json.dumps({"supported":True,"kind":"factual","reason":"模拟复核通过"})))
        await restored.initialize()
        await restored.round()
        self.client.publish.assert_awaited_once()

    async def test_missing_content_and_no_interest_do_not_publish(self):
        await self.engine.start()
        self.client.understand.return_value = ITEM, Evidence("unavailable", "")
        await self.engine.round()
        self.generate.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_video_read_minus_504_skips_only_that_video_and_continues(self):
        bad = replace(ITEM, bvid="BV0987654321")
        self.client.recommended.return_value = [bad, ITEM]
        self.client.understand.side_effect = [PlatformError("读取视频内容", -504), (ITEM, EVIDENCE)]
        await self.engine.start()
        result = await self.engine.round()
        self.assertIn("code=-504", result)
        self.assertIn("已提交评论", result)
        self.assertFalse(self.engine.paused)
        self.client.publish.assert_awaited_once()
        records = self.store.page_records(self.client.uid, "visits", bad.bvid, 1)["rows"]
        self.assertEqual(records[0]["outcome"], "read_error")
        self.assertIn("code=-504", records[0]["detail"])

    async def test_private_videos_are_skipped_when_reading_info_or_enriching_subtitles(self):
        self.client.mock_add_spec(BiliClient)
        private_at_info = replace(ITEM, bvid="BV0987654321", up_uid="3101")
        private_at_subtitles = replace(ITEM, bvid="BV0987654322", up_uid="3102")
        self.client.recommended.return_value = [private_at_info, private_at_subtitles, ITEM]
        self.client.understand.side_effect = [
            PlatformError("读取视频信息", 62012),
            (private_at_subtitles, replace(EVIDENCE, source="AI 摘要", cid=20)),
            (ITEM, EVIDENCE),
        ]
        self.client.enrich.side_effect = PlatformError("补充相关字幕列表", 62012)

        await self.engine.start()
        result = await self.engine.round()

        self.assertFalse(self.engine.paused)
        self.assertIn("已提交评论", result)
        self.client.enrich.assert_awaited_once()
        self.client.publish.assert_awaited_once()
        self.assertEqual(self.client.publish.await_args.args[0], ITEM)
        for video in (private_at_info, private_at_subtitles):
            with self.subTest(bvid=video.bvid):
                row = self.store.page_records(self.client.uid, "visits", video.bvid, 1)["rows"][0]
                self.assertEqual(row["outcome"], "skipped")
                self.assertIn("仅 UP 主可见", row["detail"])
                self.assertIn("62012", row["detail"])
                self.assertEqual(row["retry_at"], 0)

    async def test_read_timeout_skips_without_publishing_or_pausing(self):
        self.client.understand.side_effect = asyncio.TimeoutError()
        await self.engine.start()
        self.assertIn("已跳过", await self.engine.round())
        self.assertFalse(self.engine.paused)
        self.generate.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_other_platform_read_errors_still_pause(self):
        self.client.understand.side_effect = PlatformError("读取视频内容", -412)
        await self.engine.start()
        self.assertIn("已暂停", await self.engine.round())
        self.assertTrue(self.engine.paused)
        self.client.publish.assert_not_awaited()

    async def test_model_can_choose_not_to_comment(self):
        await self.engine.start()
        self.generate.return_value = decision(should_comment=False, comment="", evidence_quote="", interest=0.2)
        result = await self.engine.round()
        self.assertIn("看过不评论", result)
        self.client.publish.assert_not_awaited()

    async def test_invalid_model_output_fails_closed(self):
        await self.engine.start()
        self.generate.return_value = decision(should_comment="true")
        await self.engine.round()
        self.client.publish.assert_not_awaited()

    async def test_pause_during_generation_prevents_publish(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args):
            entered.set()
            await release.wait()
            return decision()
        self.generate.side_effect = delayed
        await self.engine.start()
        task = asyncio.create_task(self.engine.round())
        await entered.wait()
        await self.engine.pause("用户暂停")
        release.set()
        await task
        self.client.publish.assert_not_awaited()

    async def test_config_change_during_generation_invalidates_decision(self):
        async def change(*args):
            self.cfg.browse.interests = "现在只想看音乐"
            return decision()
        self.generate.side_effect = change
        await self.engine.start()
        await self.engine.round()
        self.client.publish.assert_not_awaited()

    async def test_unknown_result_holds_posts_but_browsing_survives_restart_and_ack(self):
        self.engine.share_video = AsyncMock(return_value="")
        self.client.publish.side_effect = UnknownPublish("timeout")
        await self.engine.start()
        result = await self.engine.round()
        self.assertIn("待核对", result)
        self.assertFalse(self.engine.paused)
        self.assertEqual(self.store.stats("1001", 0)["unresolved"], [ITEM.bvid])
        await self.engine.initialize()
        self.assertFalse(self.engine.paused)
        self.assertIn("待核对", await self.engine.start())
        fresh = replace(ITEM, bvid="BV0987654321")
        self.client.recommended.return_value = [ITEM, fresh]
        self.client.understand.return_value = fresh, EVIDENCE
        self.generate.return_value = decision(comment="")
        self.now += 7200  # 超过发送冷却，单独验证待核对保护。
        result = await self.engine.round()
        self.assertIn("候选保留中", result)
        self.assertIn("待核对", result)
        self.assertFalse(self.engine.paused)
        self.assertEqual(self.store.stats("1001", 0)["attempts"], 1)
        self.assertEqual(len(self.store.candidates("1001", lambda item: True, self.now,
                                                   24, ready_only=False)), 1)
        with self.store.connect() as db:
            detail = json.loads(db.execute("SELECT detail FROM visits WHERE bvid=? AND mode='publish'",
                                           (fresh.bvid,)).fetchone()[0])
        self.assertEqual(detail["comment"], "")
        self.assertEqual(self.engine.review.await_count, 1)  # 仅首次发送做过复核。
        self.generate.return_value = decision()
        await self.engine.round(preview=True)
        self.client.publish.assert_awaited_once()
        self.engine.share_video.assert_not_awaited()
        self.assertTrue(self.store.acknowledge("1001", ITEM.bvid))
        self.now += 7200
        await self.engine.start()
        self.generate.side_effect = [json.dumps({"selected_bvid": fresh.bvid, "reason": "想聊这条"}),
                                    decision(comment="深海里这些不同颜色的闪光，居然还能给彼此传递信号。")]
        self.client.publish.side_effect = None
        self.assertIn("已提交评论", await self.engine.round())
        self.assertEqual(self.client.publish.await_count, 2)
        self.assertEqual(self.client.publish.call_args.args[0].bvid, fresh.bvid)
        self.assertTrue(self.store.seen("1001", ITEM.bvid, "publish"))

    async def test_unresolved_posts_preserve_manual_pause_and_preview(self):
        await self.engine.start()
        self.store.reserve("1001", "BV0987654321", "旧评论", self.now, 0, 12, 0, .88)
        self.store.finish("1001", "BV0987654321", "unknown")
        await self.engine.pause("管理员手动暂停", kind="manual")
        await self.engine.initialize()
        await self.engine.start(automatic=True)
        self.assertTrue(self.engine.paused)
        self.assertEqual(self.engine.pause_kind, "manual")
        self.assertIn("预览评论", await self.engine.round(preview=True))
        self.assertTrue(self.engine.paused)
        self.client.publish.assert_not_awaited()

    async def test_pending_attempt_after_restart_keeps_autonomous_browsing_and_blocks_all_sends(self):
        await self.engine.start()
        self.store.reserve("1001", "BV0987654321", "进程中断的评论", self.now, 0, 12, 0, .88)
        await self.engine.initialize()  # pending 转 unknown，不暂停浏览。
        self.now += 7200
        self.cfg.replies.enabled = True
        self.cfg.browse.autonomous_enabled = True
        self.cfg.browse.interval_seconds = 600
        self.cfg.browse.max_check_minutes = 20
        self.generate.side_effect = [
            json.dumps({"should_browse": True, "reason": "想看新视频", "next_check_minutes": 10}),
            decision(comment=""),
        ]
        self.assertIn("待核对", await self.engine.reply_round())
        self.assertIn("候选保留中", await self.engine.round())
        self.assertFalse(self.engine.paused)
        self.client.understand.assert_awaited_once()
        self.client.publish.assert_not_awaited()
        self.client.publish_reply.assert_not_awaited()
        self.assertGreater(await self.engine.next_check_delay(), 1)

    async def test_daily_view_limit_also_bounds_manual_previews(self):
        self.cfg.browse.videos_per_day = 1
        await self.engine.round(preview=True)
        self.assertIn("额度已用完", await self.engine.round(preview=True))
        self.client.recommended.assert_awaited_once()

    async def test_background_and_manual_rounds_are_serial(self):
        async with self.engine.lock:
            self.assertIn("已有", await self.engine.round(preview=True))
        self.client.recommended.assert_not_awaited()

    async def test_blocked_up_never_reaches_model(self):
        self.cfg.browse.blocked_up_uids = [ITEM.up_uid]
        await self.engine.round(preview=True)
        self.generate.assert_not_awaited()

    async def test_content_keyword_blocks_even_if_title_does_not_match(self):
        self.cfg.browse.blocked_keywords = ["发光器官"]
        await self.engine.round(preview=True)
        self.generate.assert_not_awaited()

    async def test_model_timeout_keeps_browsing_enabled_for_next_round(self):
        await self.engine.start()
        self.generate.side_effect = ModelTimeoutError("候选模型均超时")
        self.assertIn("超时", await self.engine.round())
        self.assertFalse(self.engine.paused)
        self.assertEqual(self.store.control()["paused"], "0")
        self.client.publish.assert_not_awaited()
        self.client.recommended.return_value = [replace(ITEM, bvid="BV1234567891")]
        self.generate.side_effect = None
        await self.engine.round()
        self.client.publish.assert_awaited_once()

    async def test_browse_choice_timeout_records_next_check_without_pausing(self):
        await self.engine.start()
        self.cfg.browse.autonomous_enabled = True
        self.generate.side_effect = asyncio.TimeoutError
        self.assertIn("超时", await self.engine.round())
        self.assertFalse(self.engine.paused)
        self.assertEqual(await self.engine.next_check_delay(), self.cfg.browse.interval_seconds)
        self.client.understand.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_model_failure_pauses_with_no_leaked_error_details(self):
        self.generate.side_effect = RuntimeError("SESSDATA=secret")
        await self.engine.round(preview=True)
        self.assertTrue(self.engine.paused)
        self.assertNotIn("secret", self.engine.last_result)
        self.client.publish.assert_not_awaited()

    async def test_model_response_error_keeps_running_with_actionable_reason_and_no_attempt(self):
        message = "模型只返回了思考内容，没有评论正文；请检查模型任务的最大输出 token 上限后重新预览"
        self.generate.side_effect = ModelResponseError(message)
        await self.engine.start()
        result = await self.engine.round()
        self.assertFalse(self.engine.paused)
        self.assertIn(message, result)
        self.assertEqual(self.store.control()["paused"], "0")
        self.assertIn(message, self.store.history(self.client.uid))
        self.assertEqual(self.store.stats(self.client.uid, 0)["attempts"], 0)
        self.client.publish.assert_not_awaited()

    async def test_truncated_json_is_never_published(self):
        self.generate.return_value = '{"should_comment": true, "interest": 0.9, "comment": "未完成'
        await self.engine.start()
        self.assertIn("模型输出校验失败", await self.engine.round())
        self.assertEqual(self.store.stats(self.client.uid, 0)["attempts"], 0)
        self.client.publish.assert_not_awaited()

    async def test_autonomous_rest_only_reads_recommendation_metadata_and_honors_deadline(self):
        self.cfg.browse.autonomous_enabled = True
        self.generate.return_value = json.dumps({"should_browse": False, "reason": "刚刷过，晚些再看看有没有感兴趣的内容",
                                                 "next_check_minutes": 60})
        await self.engine.start()
        self.assertIn("暂时不刷", await self.engine.round())
        self.assertFalse(self.engine.paused)
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_not_awaited()
        self.client.publish.assert_not_awaited()
        self.assertEqual(self.store.stats(self.client.uid, 0)["views"], 0)
        self.assertEqual(await self.engine.next_check_delay(), 3600)
        self.assertIn("晚些再看看", await self.engine.status())
        self.assertIn("暂时不刷", self.store.history(self.client.uid))
        # 重启或重复唤醒不会跳过麦麦自己的休息决定。
        await self.engine.initialize()
        self.assertIn("尚未到", await self.engine.round())
        self.generate.assert_awaited_once()
        self.client.recommended.assert_awaited_once()
        self.now += 3601
        await self.engine.round()
        self.assertEqual(self.generate.await_count, 2)

    async def test_autonomous_browsing_and_commenting_are_separate_decisions(self):
        self.cfg.browse.autonomous_enabled = True
        self.generate.side_effect = [json.dumps({"should_browse": True, "reason": "想找点海洋科普看看",
                                                 "next_check_minutes": 45}), decision()]
        await self.engine.start()
        self.assertIn("已提交评论", await self.engine.round())
        self.assertEqual(self.generate.await_count, 2)
        self.client.recommended.assert_awaited_once()
        self.client.publish.assert_awaited_once()
        # 开启评论展示跟踪时，10 分钟后优先唤醒做只读核对；关闭跟踪后遵循自主浏览 45 分钟间隔。
        self.assertEqual(await self.engine.next_check_delay(), 600)
        self.cfg.comment.track_visibility = False
        self.assertEqual(await self.engine.next_check_delay(), 2700)

    async def test_visibility_check_wakes_and_runs_during_inactive_hours(self):
        self.cfg.browse.active_start_hour = 9
        self.cfg.browse.active_end_hour = 23
        self.now = datetime(2026, 10, 19, 22, 55, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        await self.engine.start()
        self.assertIn("已提交评论", await self.engine.round())
        # 进入 23:00 非活动时段，仍按 10 分钟核对点唤醒并执行只读核对，不拖到次日 09:00。
        self.now += 300
        self.assertEqual(await self.engine.next_check_delay(), 300)
        self.now += 300
        self.client.comment_visibility.return_value = Visibility.LISTED
        self.assertFalse(await self.engine.check_due_visibility())
        self.client.comment_visibility.assert_awaited_once_with("BV1234567890", "9988", "1001")

    async def test_multi_part_video_skip_reason_is_distinct_from_missing_content(self):
        await self.engine.start()
        multi = replace(ITEM, bvid="BV0000000001")
        empty = replace(ITEM, bvid="BV0000000002")
        self.client.recommended.return_value = [multi, empty]
        self.client.understand.side_effect = [
            (multi, Evidence("multi_part", "")),
            (empty, Evidence("unavailable", "")),
        ]
        await self.engine.round()
        rows = {r["bvid"]: json.loads(r["detail"])["reason"] for r in self.store.page_records("1001", "visits", "", 1)["rows"]}
        self.assertEqual(rows[multi.bvid], "多 P 视频暂时跳过")
        self.assertEqual(rows[empty.bvid], "缺少足够的摘要或字幕")

    async def test_preview_bypasses_autonomous_desire_and_never_publishes(self):
        self.cfg.browse.autonomous_enabled = True
        self.assertIn("预览评论", await self.engine.round(preview=True))
        self.generate.assert_awaited_once()
        self.assertIsNone(self.store.latest_browse_decision(self.client.uid))
        self.client.publish.assert_not_awaited()

    async def test_pause_during_desire_prevents_reading_content_or_publishing(self):
        self.cfg.browse.autonomous_enabled = True
        async def stop(*args):
            await self.engine.pause("管理员手动暂停", kind="manual")
            return json.dumps({"should_browse": True, "reason": "想看科普", "next_check_minutes": 30})
        self.generate.side_effect = stop
        await self.engine.start()
        self.assertIn("不浏览", await self.engine.round())
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_not_awaited()
        self.client.publish.assert_not_awaited()
        self.assertEqual(self.store.control()["pause_kind"], "manual")

    async def test_invalid_desire_is_not_repaired_into_permission_to_browse(self):
        self.cfg.browse.autonomous_enabled = True
        self.generate.return_value = '{"should_browse":true'
        await self.engine.start()
        self.assertIn("格式无效", await self.engine.round())
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_not_awaited()
        self.assertEqual(await self.engine.next_check_delay(), 1800)

    async def test_browse_prompt_uses_configured_selection_limit_with_more_candidates(self):
        candidates = [replace(ITEM, bvid=f"BV{n:010d}") for n in range(5)]
        stats = self.store.stats(self.client.uid, 0)
        for limit in (1, 3, 4):
            self.cfg.browse.videos_per_round = limit
            self.now += 7200
            self.generate.return_value = json.dumps({
                "should_browse": True, "reason": "看看有兴趣的视频", "next_check_minutes": 30,
                "selected_bvids": [item.bvid for item in candidates[:limit]],
            })
            self.assertTrue(await self.engine._want_to_browse(self.client.uid, self.cfg, stats, "好奇", candidates))
            prompt = self.generate.call_args.args[0]
            self.assertIn(f"最多 {limit} 条", prompt[0]["content"])
            self.assertEqual(len(self.engine._selected_bvids), limit)

    async def test_excess_selection_records_specific_reason_without_browsing(self):
        self.cfg.browse.autonomous_enabled = True
        candidates = [replace(ITEM, bvid=f"BV{n:010d}") for n in range(4)]
        self.client.recommended.return_value = candidates
        self.generate.return_value = json.dumps({
            "should_browse": True, "reason": "看看有兴趣的视频", "next_check_minutes": 30,
            "selected_bvids": [item.bvid for item in candidates],
        })
        await self.engine.start()
        with self.assertLogs("local_bilibili_autopilot.engine", level="WARNING") as logs:
            result = await self.engine.round()
        self.assertIn("选择了 4 条，最多允许 3 条", result)
        self.assertIn("选择了 4 条", logs.output[0])
        self.assertNotIn(candidates[0].bvid, logs.output[0])
        self.assertIn("选择超限", self.store.latest_browse_decision(self.client.uid)["reason"])
        self.client.understand.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_first_login_auto_starts_without_command(self):
        self.cfg.browse.autonomous_enabled = True
        self.assertIn("自主模式", await self.engine.start(automatic=True))
        self.assertFalse(self.engine.paused)
        self.assertEqual(self.store.control()["pause_kind"], "running")

    async def test_auto_start_never_resumes_manual_or_error_pause_after_restart(self):
        for kind in ("manual", "error", "logout"):
            with self.subTest(kind=kind):
                await self.engine.pause("保持暂停", kind=kind)
                await self.engine.initialize()
                self.client.check_account.reset_mock()
                await self.engine.start(automatic=True)
                self.assertTrue(self.engine.paused)
                self.client.check_account.assert_not_awaited()

    async def test_auto_start_requires_enabled_setting_and_saved_account(self):
        self.cfg.browse.auto_start = False
        await self.engine.start(automatic=True)
        self.assertTrue(self.engine.paused)
        self.cfg.browse.auto_start = True
        self.client.uid = ""
        await self.engine.start(automatic=True)
        self.client.check_account.assert_not_awaited()

    async def test_manual_pause_during_account_check_cancels_auto_start(self):
        async def check():
            await self.engine.pause("管理员手动暂停", kind="manual")
            return self.client.uid
        self.client.check_account.side_effect = check
        await self.engine.start(automatic=True)
        self.assertTrue(self.engine.paused)
        self.assertEqual(self.store.control()["pause_kind"], "manual")

    async def test_comment_quota_does_not_stop_browsing(self):
        self.cfg.comment.per_day = 1
        await self.engine.start()
        self.assertEqual(self.store.reserve(self.client.uid, "BV0987654321", "不重复的已有评论", self.now,
                                            0, 1, 3600, .88), "reserved")
        self.store.finish(self.client.uid, "BV0987654321", "sent", "existing")
        self.generate.return_value = decision(comment="")
        self.now += 3601  # 单独验证每日限额，不受发送冷却影响。
        self.assertIn("daily_limit", await self.engine.round())
        self.client.recommended.assert_awaited_once()
        self.generate.assert_awaited_once()
        self.client.publish.assert_not_awaited()

    async def test_cooldown_allows_autonomous_browsing_and_recovers_at_boundary(self):
        await self.engine.start()
        self.store.reserve(self.client.uid, 'BV0987654321', '不重复的已有评论', self.now, 0, 12, 0, .88)
        self.store.finish(self.client.uid, 'BV0987654321', 'sent', '1')
        self.cfg.browse.autonomous_enabled = True
        self.cfg.browse.interval_seconds = 600
        self.cfg.browse.max_check_minutes = 20
        browse = json.dumps({'should_browse': True, 'reason': '想看新视频', 'next_check_minutes': 10})
        self.generate.side_effect = [browse, decision(comment=""), json.dumps({"selected_bvid": ITEM.bvid, "reason": "还想聊这条"}), decision()]
        result = await self.engine.round()
        self.assertIn('12:45:00', result)
        self.assertIn('冷却中', result)
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_awaited_once()
        self.assertEqual(self.generate.await_count, 2)
        self.client.publish.assert_not_awaited()
        self.assertFalse(self.engine.paused)
        self.assertFalse(self.store.seen(self.client.uid, ITEM.bvid, 'publish'))
        self.assertTrue(self.store.seen(self.client.uid, ITEM.bvid, 'publish', include_deferred=True))
        self.assertEqual(self.store.stats(self.client.uid, 0)['attempts'], 1)
        self.assertEqual(self.store.latest_browse_decision(self.client.uid)['next_check_at'], self.now + 600)
        self.assertEqual(await self.engine.next_check_delay(), 600)
        self.now += self.cfg.comment.min_interval_seconds
        self.client.recommended.return_value = []  # 不再推荐的视频也会重新读取、判断后发送。
        self.assertIn('已提交评论', await self.engine.round())
        self.client.publish.assert_awaited_once()
        self.assertEqual(self.client.understand.await_count, 2)
        self.assertEqual(self.generate.await_count, 4)
        self.assertEqual(self.store.deferred_videos(self.client.uid), [])

    async def test_cooldown_reads_full_round_and_skips_deferred_videos_on_later_rounds(self):
        self.cfg.browse.max_per_up = 3  # 此例专门验证冷却队列；同 UP 的默认限制另有回归覆盖。
        await self.engine.start()
        self.store.reserve(self.client.uid, 'BV0987654321', '不重复的已有评论', self.now, 0, 12, 0, .88)
        self.store.finish(self.client.uid, 'BV0987654321', 'sent', '1')
        self.generate.return_value = decision(comment='')
        items = [replace(ITEM, bvid=f'BV{i:010}') for i in range(3)]
        self.client.recommended.return_value = items
        self.client.understand.side_effect = [(item, EVIDENCE) for item in items]
        await self.engine.round()
        self.assertEqual(self.client.understand.await_count, 3)
        self.assertEqual(self.generate.await_count, 3)
        self.assertEqual(len(self.store.deferred_videos(self.client.uid)), 3)
        # 保留队列超过 deferred_videos 的单次读取上限后，也不能重复分析旧视频。
        for i in (3, 4):
            self.now += 600
            fresh = replace(ITEM, bvid=f'BV{i:010}')
            items.append(fresh)
            self.client.recommended.return_value = list(items)
            self.client.understand.side_effect = [(fresh, EVIDENCE)]
            await self.engine.round()
            self.assertEqual(self.client.understand.await_count, i + 1)
        self.assertEqual(self.store.stats(self.client.uid, 0)['views'], 5)
        self.assertEqual(self.store.stats(self.client.uid, 0)['attempts'], 1)
        self.client.publish.assert_not_awaited()
        self.assertFalse(self.engine.paused)

    async def test_cooldown_still_respects_autonomous_rest(self):
        await self.engine.start()
        self.store.reserve(self.client.uid, 'BV0987654321', '不重复的已有评论', self.now, 0, 12, 0, .88)
        self.store.finish(self.client.uid, 'BV0987654321', 'sent', '1')
        self.cfg.browse.autonomous_enabled = True
        self.store.record_browse_decision(self.client.uid, self.now, False, '先休息', self.now + 1800)
        self.assertIn('尚未到下次', await self.engine.round())
        self.client.recommended.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_cooldown_can_read_without_wanting_to_comment(self):
        await self.engine.start()
        self.store.reserve(self.client.uid, 'BV0987654321', '不重复的已有评论', self.now, 0, 12, 0, .88)
        self.store.finish(self.client.uid, 'BV0987654321', 'sent', '1')
        self.generate.return_value = decision(should_comment=False, comment='')
        self.assertIn('看过不评论', await self.engine.round())
        self.client.understand.assert_awaited_once()
        self.assertTrue(self.store.seen(self.client.uid, ITEM.bvid, 'publish'))
        self.assertEqual(self.store.deferred_videos(self.client.uid), [])
        self.client.publish.assert_not_awaited()

    async def test_manual_preview_can_run_during_comment_cooldown(self):
        await self.engine.start()
        self.store.reserve(self.client.uid, 'BV0987654321', '不重复的已有评论', self.now, 0, 12, 0, .88)
        self.store.finish(self.client.uid, 'BV0987654321', 'sent', '1')
        self.assertIn('预览评论', await self.engine.round(preview=True))
        self.generate.assert_awaited_once()
        self.client.publish.assert_not_awaited()

    async def test_recent_followup_also_delays_new_video_comment(self):
        await self.engine.start()
        self.store.reserve(self.client.uid, 'BV0987654321', '已有根评论', self.now-7200, 0, 12, 0, .88)
        self.store.finish(self.client.uid, 'BV0987654321', 'sent', '500')
        message = IncomingReply('BV0987654321', 100, 500, 900, 500, '2', '对方', '继续讨论',
                                '已有根评论', '已有根评论', self.now)
        self.assertEqual(self.store.reserve_reply(self.client.uid, message, '跟进讨论的回复', self.now,
                                                  0, 8, 900, 3, .88), 'reserved')
        self.store.finish_reply(self.client.uid, 900, 'sent', '501')
        self.generate.return_value = decision(comment='')
        self.assertIn('12:45:00', await self.engine.round())
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_awaited_once()
        self.generate.assert_awaited_once()
        self.client.publish.assert_not_awaited()

    async def test_concurrent_send_defers_video_preserves_details_and_retries_after_restart(self):
        await self.engine.start()
        async def concurrent_send(*args):
            self.store.reserve(self.client.uid, 'BV0987654321', '其他工作进程刚提交的评论', self.now, 0, 12, 0, .88)
            self.store.finish(self.client.uid, 'BV0987654321', 'sent', '1')
            return decision()
        self.generate.side_effect = concurrent_send
        await self.engine.round()
        row = self.store.page_records(self.client.uid, 'visits', ITEM.bvid, 1)['rows'][0]
        detail = json.loads(row['detail'])
        self.assertEqual(row['outcome'], 'deferred')
        self.assertEqual(detail['title'], ITEM.title)
        self.assertEqual(detail['comment'], json.loads(decision())['comment'])
        self.assertEqual(detail['decision_reason'], json.loads(decision())['reason'])
        self.assertIn('12:45:00', detail['reason'])
        self.client.publish.assert_not_awaited()
        self.assertFalse(self.engine.paused)
        self.assertFalse(self.store.seen(self.client.uid, ITEM.bvid, 'publish'))
        self.store.initialize(self.now)
        self.now += self.cfg.comment.min_interval_seconds
        self.client.recommended.return_value = []  # 推荐列表已变化，仍恢复保留的视频。
        self.generate.side_effect = [json.dumps({"selected_bvid": ITEM.bvid, "reason": "还想聊这条"}), decision()]
        result = await self.engine.round()
        self.assertIn('已提交评论', result)
        self.assertEqual(self.generate.await_count, 3)  # 先选片，再重新读取内容和判断，不能直接发送旧草稿。
        self.client.publish.assert_awaited_once()
        self.assertEqual(self.store.deferred_videos(self.client.uid), [])

    async def test_legacy_cooldown_record_is_reconsidered_when_recommended_again(self):
        await self.engine.start()
        self.store.visit(self.client.uid, ITEM.bvid, 'publish', self.now-7200, 'blocked', 'cooldown')
        self.assertIn('已提交评论', await self.engine.round())
        self.client.publish.assert_awaited_once()

    async def test_reducing_maximum_shortens_saved_wait_and_enforces_new_model_range(self):
        self.cfg.browse.autonomous_enabled = True
        self.cfg.browse.interval_seconds = 600
        self.cfg.browse.max_check_minutes = 30
        await self.engine.start()
        self.store.record_browse_decision(self.client.uid, self.now, False, "先休息", self.now + 7200)
        self.assertEqual(await self.engine.next_check_delay(), 1800)
        self.assertIn("10-19 12:30", await self.engine.status())
        self.now += 1801
        self.generate.return_value = json.dumps({"should_browse": False, "reason": "晚些再看", "next_check_minutes": 10})
        self.assertIn("暂时不刷", await self.engine.round())
        self.assertEqual(await self.engine.next_check_delay(), 600)
        self.assertIn("10～30", self.generate.await_args.args[0][0]["content"])
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_not_awaited()

    async def test_model_cannot_choose_more_than_configured_maximum(self):
        self.cfg.browse.autonomous_enabled = True
        self.cfg.browse.interval_seconds = 600
        self.cfg.browse.max_check_minutes = 30
        self.generate.return_value = json.dumps({"should_browse": True, "reason": "想看视频", "next_check_minutes": 120})
        await self.engine.start()
        self.assertIn("格式无效", await self.engine.round())
        self.assertEqual(await self.engine.next_check_delay(), 600)
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_not_awaited()

    async def test_new_recommendations_and_elapsed_rest_replace_stale_negative_context(self):
        self.cfg.browse.autonomous_enabled = True
        await self.engine.start()
        self.store.visit(self.client.uid, "BV0987654321", "preview", self.now - 3700,
                         "skipped", json.dumps({"reason": "之前的视频没兴趣"}))
        self.store.record_browse_decision(self.client.uid, self.now - 3600, False, "休息", self.now - 1)
        self.generate.side_effect = [json.dumps({"should_browse": True, "reason": "新的海洋科普有兴趣",
                                                 "next_check_minutes": 30}), decision()]
        self.assertIn("已提交评论", await self.engine.round())
        context = json.loads(self.generate.await_args_list[0].args[0][1]["content"])
        self.assertEqual(context["current_recommendations"][0]["title"], ITEM.title)
        self.assertEqual(context["minutes_since_last_video_analysis"], 61.7)
        self.assertEqual(context["recent_browsing"][0]["mode"], "preview")
        self.assertEqual(context["recent_browsing"][0]["minutes_ago"], 61.7)
        self.client.recommended.assert_awaited_once()
        self.client.understand.assert_awaited_once()

    async def test_pause_while_fetching_new_candidates_prevents_model_and_content_reads(self):
        self.cfg.browse.autonomous_enabled = True
        await self.engine.start()
        async def stop():
            await self.engine.pause("管理员手动暂停", kind="manual")
            return [ITEM]
        self.client.recommended.side_effect = stop
        self.assertIn("不浏览", await self.engine.round())
        self.generate.assert_not_awaited()
        self.client.understand.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_active_exploration_and_lower_interest_gate_allow_a_concrete_comment(self):
        self.cfg.browse.autonomous_enabled = True
        self.cfg.browse.explore_more = True
        self.cfg.comment.min_interest = .55
        self.generate.side_effect = [json.dumps({"should_browse": True, "reason": "想试试新内容",
                                                 "next_check_minutes": 30}), decision(interest=.6)]
        await self.engine.start()
        self.assertIn("已提交评论", await self.engine.round())
        prompt = self.generate.await_args_list[0].args[0]
        self.assertIn("当前开启更积极探索", prompt[0]["content"])
        self.assertTrue(json.loads(prompt[1]["content"])["explore_more"])
        self.client.publish.assert_awaited_once()

    async def test_active_exploration_still_allows_model_to_rest_or_decline_comment(self):
        self.cfg.browse.autonomous_enabled = True
        self.cfg.browse.explore_more = True
        self.cfg.comment.min_interest = .55
        self.generate.return_value = json.dumps({"should_browse": False, "reason": "现在不想看",
                                                  "next_check_minutes": 30})
        await self.engine.start()
        self.assertIn("暂时不刷", await self.engine.round())
        self.client.understand.assert_not_awaited()
        self.now += 1801
        self.generate.side_effect = [json.dumps({"should_browse": True, "reason": "再看一条",
                                                 "next_check_minutes": 30}),
                                    decision(should_comment=False, interest=.8, comment="", evidence_quote="")]
        self.assertIn("看过不评论", await self.engine.round())
        self.client.publish.assert_not_awaited()

    async def test_enrich_preserves_video_metadata_on_retry_and_keeps_summary_quote(self):
        self.client.mock_add_spec(BiliClient)
        summary_text = "前半段介绍背景。" * 10 + "深海生物利用发光器官吸引猎物，不同颜色与闪烁频率也能传递信号。"
        self.client.understand.return_value = (
            ITEM,
            Evidence("B站 AI 摘要（可能存在概括误差）", summary_text, cid=20),
        )
        enriched = Evidence(
            "AI 摘要与相关字幕",
            "摘要：" + summary_text + "\n字幕：深海生物利用发光器官吸引猎物，不同颜色与闪烁频率也能传递信号。",
            segments=[{"source": "subtitle", "from": 10.0, "to": 20.0, "text": "深海生物利用发光器官吸引猎物"}],
        )
        self.client.enrich.return_value = enriched
        self.engine.review.side_effect = [
            json.dumps({"supported": False, "kind": "factual", "reason": "第一轮不通过"}),
            json.dumps({"supported": True, "kind": "factual", "reason": "第二轮通过"}),
        ]
        self.generate.side_effect = [decision(), decision()]
        await self.engine.start()
        self.assertIn("已提交评论", await self.engine.round())
        self.assertEqual(self.generate.await_count, 2)
        retry_payload = json.loads(self.generate.await_args_list[1].args[0][1]["content"])
        self.assertEqual(retry_payload["title"], ITEM.title)
        self.assertEqual(retry_payload["up"], ITEM.up_name)
        self.assertIn("description", retry_payload)
        self.assertNotIn("segments", retry_payload)
        self.assertIn("[00:10-00:20]", retry_payload["video_content"])

    async def test_inactive_hours_delay_sleeps_until_active_window_capped_at_one_hour(self):
        self.cfg.browse.active_start_hour = 9
        self.cfg.browse.active_end_hour = 23
        await self.engine.start()
        zone = ZoneInfo("Asia/Shanghai")
        self.now = datetime(2026, 10, 19, 23, 30, tzinfo=zone).timestamp()
        self.assertEqual(await self.engine.next_check_delay(), 3600)
        self.now = datetime(2026, 10, 20, 8, 45, tzinfo=zone).timestamp()
        self.assertEqual(await self.engine.next_check_delay(), 900)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = StateStore(Path(self.temp.name) / "state.sqlite3")
        self.store.initialize()
        self.store.set_pause(False, "")

    def reserve(self, uid="1", bvid=ITEM.bvid, text="深海生物的发光用途很有意思", now=NOW, limit=3):
        return self.store.reserve(uid, bvid, text, now, local_day_start(now, "Asia/Shanghai"), limit, 3600, .88)

    def test_existing_pause_reason_is_migrated_without_unpausing(self):
        for reason, expected in [("管理员手动暂停", "manual"), ("首次运行，请先登录并启动", "initial"),
                                 ("已在配置中禁用", "disabled"), ("运行异常：ValueError", "error")]:
            with self.subTest(reason=reason):
                self.store.set_pause(True, reason)
                with self.store.connect() as db:
                    db.execute("DELETE FROM meta WHERE key='pause_kind'")
                self.store.initialize()
                self.assertEqual(self.store.control()["pause_kind"], expected)
                self.assertEqual(self.store.control()["paused"], "1")

    def test_desire_history_and_recommendation_context_are_account_scoped(self):
        self.store.record_browse_decision("1", NOW, False, "休息一会儿", NOW + 3600)
        self.store.visit("1", ITEM.bvid, "publish", NOW, "skipped",
                         json.dumps({"title": ITEM.title, "reason": "话题不感兴趣", "comment": "PRIVATE_COMMENT"}))
        self.assertIsNone(self.store.latest_browse_decision("2"))
        self.assertEqual(self.store.browse_context("2"), [])
        self.assertNotIn("休息一会儿", self.store.history("2"))
        context = json.dumps(self.store.browse_context("1"), ensure_ascii=False)
        self.assertIn("话题不感兴趣", context)
        self.assertNotIn("PRIVATE_COMMENT", context)

    def test_pending_becomes_unknown_on_restart(self):
        self.assertEqual(self.reserve(), "reserved")
        self.store.initialize()
        self.assertEqual(self.store.stats("1", 0)["unresolved"], [ITEM.bvid])
        self.assertEqual(self.reserve(bvid="BV0987654321"), "unresolved")

    def test_deferred_video_with_unknown_attempt_is_never_retried(self):
        from dataclasses import asdict
        self.store.visit('1', ITEM.bvid, 'publish', NOW, 'deferred', json.dumps({'video': asdict(ITEM)}))
        self.assertEqual(self.store.deferred_videos('2'), [])
        self.assertEqual(self.store.deferred_videos('1'), [ITEM])
        self.assertEqual(self.reserve(), 'reserved')
        self.store.finish('1', ITEM.bvid, 'unknown')
        self.assertEqual(self.store.deferred_videos('1'), [])
        self.assertTrue(self.store.seen('1', ITEM.bvid, 'publish'))

    def test_structured_visit_details_remain_valid_beyond_1500_chars(self):
        detail = json.dumps({'title': ITEM.title, 'comment': '测试' * 900}, ensure_ascii=False)
        self.store.visit('1', ITEM.bvid, 'publish', NOW, 'deferred', detail)
        row = self.store.page_records('1', 'visits', ITEM.bvid, 1)['rows'][0]
        self.assertEqual(json.loads(row['detail'])['comment'], '测试' * 900)

    def test_atomic_reservation_prevents_concurrent_senders(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda b: self.reserve(bvid=b), [ITEM.bvid, "BV0987654321"]))
        self.assertEqual(results.count("reserved"), 1)
        self.assertEqual(self.store.stats("1", 0)["attempts"], 1)

    def test_limits_cooldown_and_account_isolation(self):
        self.assertEqual(self.reserve(limit=1), "reserved")
        self.store.finish("1", ITEM.bvid, "sent", "9")
        self.assertEqual(self.reserve(bvid="BV0987654321", text="小提琴的这段旋律令人难忘", limit=1), "daily_limit")
        self.assertEqual(self.reserve(bvid="BV0987654321", text="小提琴的这段旋律令人难忘"), "cooldown")
        self.assertEqual(self.reserve(uid="2"), "reserved")

    def test_text_dedup_survives_punctuation_and_restart(self):
        self.reserve()
        self.store.finish("1", ITEM.bvid, "sent", "9")
        self.store.initialize()
        result = self.reserve(bvid="BV0987654321", text="深海生物的发光用途，很有意思！", now=NOW+4000)
        self.assertEqual(result, "duplicate_text")

    def test_pause_is_rechecked_inside_transaction(self):
        self.store.set_pause(True, "stop")
        self.assertEqual(self.reserve(), "paused")


class ModelTests(unittest.TestCase):
    def test_daily_send_limits_accept_and_preserve_thirty_in_config_roundtrip(self):
        cfg = AutopilotConfig.model_validate({"comment": {"per_day": 30}, "replies": {"per_day": 30}})
        saved = AutopilotConfig.model_validate_json(cfg.model_dump_json())
        self.assertEqual(saved.comment.per_day, 30)
        self.assertEqual(saved.replies.per_day, 30)
        schema = AutopilotConfig.model_json_schema()
        for section in ("CommentSection", "ReplySection"):
            limits = schema["$defs"][section]["properties"]["per_day"]
            self.assertLessEqual(limits["minimum"], 30)
            self.assertGreaterEqual(limits["maximum"], 30)

    def test_minimum_and_maximum_interval_configuration_must_agree(self):
        with self.assertRaises(ValueError):
            AutopilotConfig.model_validate({"browse": {"interval_seconds": 1800, "max_check_minutes": 10}})
        cfg = AutopilotConfig()
        self.assertEqual(cfg.browse.interval_seconds, 600)
        self.assertEqual(cfg.browse.max_check_minutes, 20)

    def test_desire_validation_rejects_wrong_types_and_out_of_range_delays(self):
        base = {"should_browse": False, "reason": "晚些再看", "next_check_minutes": 30}
        self.assertFalse(parse_browse_decision(json.dumps(base), 30, 180).should_browse)
        for change in [{"should_browse": "true"}, {"next_check_minutes": True}, {"next_check_minutes": 5},
                       {"next_check_minutes": 181}, {"next_check_minutes": 30.5}, {"reason": ""},
                       {"reason": "test\nreason"}, {"extra": "bad"}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_browse_decision(json.dumps({**base, **change}), 30, 180)

    def test_rejects_ungrounded_quote_and_invalid_numeric_values(self):
        for change in [{"evidence_quote": "视频中不存在的细节"}, {"interest": float("nan")}, {"interest": True}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_decision(decision(**change), EVIDENCE, 160)

    def test_recommendations_ignore_ad_live_and_duplicates(self):
        base = {"bvid": ITEM.bvid, "id": 100, "goto": "av", "title": "视频", "duration": 60, "owner": {"mid": 2}}
        items = recommendations({"item": [base, base, {**base, "is_ad": True}, {**base, "goto": "live"}]})
        self.assertEqual(len(items), 1)

    def test_activity_supports_midnight_and_timezone(self):
        night = datetime(2026, 10, 19, 23, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.assertTrue(active_time(night, "Asia/Shanghai", 22, 2))
        self.assertFalse(active_time(NOW, "Asia/Shanghai", 22, 2))
        self.assertFalse(active_time(night, "Asia/Shanghai", 9, 23))
        start = local_day_start(night, "Asia/Shanghai")
        self.assertEqual(datetime.fromtimestamp(start, ZoneInfo("Asia/Shanghai")).hour, 0)

    def test_decision_prompt_formats_segments_once_without_duplicating_text(self):
        from local_bilibili_autopilot.models import decision_prompt, format_evidence_content
        ev = Evidence(
            "字幕（开头、中段和结尾的文本片段）",
            "第一段字幕内容\n第二段字幕内容",
            segments=[
                {"source": "subtitle", "from": 5.0, "to": 12.0, "text": "第一段字幕内容"},
                {"source": "subtitle", "from": 65.0, "to": 72.0, "text": "第二段字幕内容"},
            ],
        )
        prompt = decision_prompt(ITEM, ev, persona="好奇", interests="科普", extra_style="", max_chars=160)
        self.assertIn("[autopilot:comment_decision]", prompt[0]["content"])
        payload = json.loads(prompt[1]["content"])
        self.assertNotIn("segments", payload)
        self.assertIn("[00:05-00:12] 第一段字幕内容", payload["video_content"])
        self.assertIn("[01:05-01:12] 第二段字幕内容", payload["video_content"])
        self.assertEqual(format_evidence_content(ev).count("第一段字幕内容"), 1)

    def test_next_active_time_and_store_pruning_and_wal(self):
        from local_bilibili_autopilot.models import next_active_time
        zone = ZoneInfo("Asia/Shanghai")
        night = datetime(2026, 10, 19, 23, 30, tzinfo=zone).timestamp()
        expected_morning = datetime(2026, 10, 20, 9, 0, tzinfo=zone).timestamp()
        self.assertEqual(next_active_time(night, "Asia/Shanghai", 9, 23), expected_morning)
        self.assertEqual(next_active_time(NOW, "Asia/Shanghai", 9, 23), NOW)
        with TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            store.initialize(NOW)
            with store.connect() as db:
                mode = db.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 1)
            with store.connect(durable=True) as db:
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
            store.model_call("1", "browse_decision", NOW - 40 * 86400, 1.0, "success")
            store.model_call("1", "browse_decision", NOW - 1 * 86400, 1.0, "success")
            store.record_browse_decision("1", NOW - 40 * 86400, False, "旧决定", NOW - 39 * 86400)
            store.record_browse_decision("2", NOW - 40 * 86400, False, "唯一旧决定", NOW - 39 * 86400)
            store.record_browse_decision("1", NOW - 1 * 86400, True, "新决定", NOW)
            store.prune_logs(NOW, retention_days=30)
            self.assertEqual(len(store.page_records("1", "decisions", "", 1)["rows"]), 2)
            store.prune_logs(NOW, decision_retention_days=30)
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM model_calls").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM browse_decisions WHERE uid='1'").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM browse_decisions WHERE uid='2'").fetchone()[0], 1)
            self.assertEqual(store.unseen_bvids("1", [ITEM.bvid, "BV0000000001"], "publish", now=NOW),
                             {ITEM.bvid, "BV0000000001"})
            store.visit("1", ITEM.bvid, "publish", NOW, "skipped", "{}")
            self.assertEqual(store.unseen_bvids("1", [ITEM.bvid, "BV0000000001"], "publish", now=NOW),
                             {"BV0000000001"})


if __name__ == "__main__":
    unittest.main()
