from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import asyncio
import contextlib
import json
import sqlite3
import unittest

from local_bilibili_autopilot.engine import Autopilot
from local_bilibili_autopilot.models import Evidence, IncomingReply, VideoItem
from local_bilibili_autopilot.plugin import BilibiliAutopilotPlugin
from local_bilibili_autopilot.state import StateStore
from local_bilibili_autopilot.webui import record_row


ITEM = VideoItem("BV1234567890", 1, "游戏音乐制作", "2", "测试UP", 120)
EVIDENCE = Evidence("字幕", "视频介绍了游戏配乐如何使用不同的旋律表达角色心境，还展示了主题音乐的变奏方法。")
DECISION = json.dumps({"should_comment": True, "interest": 0.9, "comment": "主题旋律随着角色心境变化，这段处理好有意思。",
                       "reason": "对配乐变奏有兴趣", "evidence_quote": "视频介绍了游戏配乐如何使用不同的旋律"}, ensure_ascii=False)


class WebUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.plugin = BilibiliAutopilotPlugin()
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "comment": {"publish_enabled": True}})
        self.client = AsyncMock()
        self.client.uid, self.client.name = "1", "模拟账号"
        self.client.check_account.return_value = "1"
        self.client.recommended.return_value = [ITEM]
        self.client.understand.return_value = ITEM, EVIDENCE
        self.plugin.client = self.client
        self.plugin.engine = Autopilot(self.client, StateStore(Path(self.temp.name) / "state.sqlite3"),
                                        lambda: self.plugin.config, AsyncMock(return_value=DECISION),
                                        AsyncMock(return_value="喜欢游戏与音乐"),review=AsyncMock(return_value=json.dumps({"supported":True,"kind":"factual","reason":"模拟复核通过"})))
        await self.plugin.engine.initialize()
        self.plugin._ctx = SimpleNamespace(send=SimpleNamespace(text=AsyncMock(), image=AsyncMock()),
                                            logger=SimpleNamespace(warning=lambda *a: None))

    async def asyncTearDown(self):
        if self.plugin._job is not None:
            self.plugin._job.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.plugin._job

    async def test_polling_is_read_only_and_current_account_only(self):
        store = self.plugin.engine.store
        store.visit("2", ITEM.bvid, "preview", 1, "skipped", "别的账号的记录")
        overview = await self.plugin.autopilot_overview()
        records = await self.plugin.autopilot_records()
        self.assertEqual(records["rows"], [])
        self.assertIn("UID 1", overview["account"])
        self.client.check_account.assert_not_awaited()
        self.client.recommended.assert_not_awaited()
        self.plugin.engine.generate.assert_not_awaited()
        self.assertIsNone(self.plugin._job)
        self.assertNotIn("credential", json.dumps(overview))

    async def test_daily_model_usage_uses_local_dates_and_counts_calls_without_usage(self):
        midnight = datetime(2026, 11, 19, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.plugin.engine.clock = lambda: midnight + 300
        store = self.plugin.engine.store
        store.model_call("1", "candidate", midnight, 2.5, "success",
                         {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15})
        store.model_call("1", "candidate", midnight + 1, 1, "cancelled")
        store.model_call("1", "candidate", midnight - 1, 4, "success", {"total_tokens": 7})
        store.model_call("1", "candidate", midnight - 7 * 86400, 4, "success", {"total_tokens": 999})
        store.model_call("2", "candidate", midnight, 4, "success", {"total_tokens": 999})

        overview = await self.plugin.autopilot_overview()
        rows = overview["daily_model_usage"]
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0], {"day": "2026-11-19", "calls": 2, "reported_calls": 1, "elapsed_seconds": 3.5,
                                   "prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15})
        self.assertEqual(rows[1]["day"], "2026-11-18")
        self.assertEqual(rows[1]["total_tokens"], 7)
        self.assertIsNone(rows[1]["prompt_tokens"])
        self.assertEqual(rows[-1]["day"], "2026-11-13")
        self.assertEqual(rows[-1]["calls"], 0)
        self.assertIn("今日 2 次", overview["model_usage"])
        self.plugin.engine.generate.assert_not_awaited()

    async def test_check_recent_comment_only_uses_current_accounts_latest_receipt(self):
        store = self.plugin.engine.store
        with store.connect() as db:
            db.executemany("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)", [
                ("1", ITEM.bvid, 1, "实际提交的评论", "a", "sent", "9988"),
                ("1", "BV1234567891", 2, "结果未知的评论", "b", "unknown", ""),
                ("2", "BV1234567892", 3, "别的账号的评论", "c", "sent", "9999"),
            ])
        self.client.comment_visibility.return_value = "发布账号可查到，公开可见性未确认"
        records = await self.plugin.autopilot_records(kind="attempts")
        self.assertEqual(records["rows"][1]["outcome"], "B 站已接收")
        self.client.comment_visibility.assert_not_awaited()
        result = await self.plugin.autopilot_check_comment()
        self.assertTrue(result["ok"])
        self.assertIn("评论 ID 9988", result["message"])
        self.assertIn("发布账号可查到，公开可见性未确认", result["message"])
        self.assertEqual((await self.plugin.autopilot_overview())["operation"], result["message"])
        self.client.comment_visibility.assert_awaited_once_with(ITEM.bvid, "9988", "1")
        self.client.publish.assert_not_awaited()
        self.plugin.engine.generate.assert_not_awaited()
        self.assertEqual(await self.plugin.autopilot_records(kind="attempts"), records)

    async def test_manual_visibility_check_stays_within_host_webui_rpc_timeout(self):
        from local_bilibili_autopilot.client import _visibility_request_timeout
        store = self.plugin.engine.store
        with store.connect() as db:
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)", ("1", ITEM.bvid, 1, "实际评论", "a", "sent", "9988"))
        observed = []

        async def record_timeout(bvid, rpid, uid):
            observed.append(_visibility_request_timeout.get())
            return "访客最新首页可见"

        self.client.comment_visibility.side_effect = record_timeout
        res = await self.plugin.autopilot_check_comment()
        self.assertTrue(res["ok"])
        self.assertEqual(observed, [2.5])
        self.assertEqual(_visibility_request_timeout.get(), 5.0)

    async def test_manual_visibility_check_budgets_db_and_network_together(self):
        import time
        from unittest.mock import patch
        from local_bilibili_autopilot.client import _visibility_request_timeout

        observed = []

        def slow_db(*args):
            time.sleep(0.25)
            return {"ts": 1, "bvid": ITEM.bvid, "rpid": "9988"}

        async def slow_visibility(bvid, rpid, uid):
            observed.append(_visibility_request_timeout.get())
            await asyncio.sleep(1.0)
            return "访客最新首页可见"

        self.client.comment_visibility.side_effect = slow_visibility
        with (
            patch.object(self.plugin, "MANUAL_VISIBILITY_TOTAL_BUDGET", 0.6),
            patch.object(self.plugin.engine.store, "latest_submitted_comment", side_effect=slow_db),
        ):
            started = time.monotonic()
            res = await self.plugin.autopilot_check_comment()
            elapsed = time.monotonic() - started
        self.assertFalse(res["ok"])
        self.assertIn("暂时无法判断", res["message"])
        self.assertLess(elapsed, 0.9)
        self.assertEqual(len(observed), 1)
        self.assertLess(observed[0], 2.5)
        self.assertEqual(_visibility_request_timeout.get(), 5.0)
        self.client.publish.assert_not_awaited()

    async def test_manual_visibility_check_reports_busy_and_recovers(self):
        from unittest.mock import patch

        store = self.plugin.engine.store
        with store.connect() as db:
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)", ("1", ITEM.bvid, 1, "评论", "a", "sent", "9988"))
        connect = store.connect
        # 临时 WAL 库，缩短 SQLite 等锁时间，保留真实的异常路径。
        with contextlib.closing(sqlite3.connect(store.path)) as blocker:
            blocker.execute("PRAGMA locking_mode=EXCLUSIVE")
            blocker.execute("BEGIN EXCLUSIVE")
            with patch.object(store, "connect", side_effect=lambda **kw: connect(timeout=0.05)):
                result = await self.plugin.autopilot_check_comment()
            self.assertFalse(result["ok"])
            self.assertIn("稍后再试", result["message"])
            self.assertFalse(self.plugin._store_tasks)
            self.client.comment_visibility.assert_not_awaited()
        self.client.comment_visibility.return_value = "访客最新首页可见"
        self.assertTrue((await self.plugin.autopilot_check_comment())["ok"])
        self.client.comment_visibility.assert_awaited_once_with(ITEM.bvid, "9988", "1")

    async def test_manual_visibility_check_does_not_mask_unrelated_db_errors(self):
        from unittest.mock import patch

        with patch.object(self.plugin.engine.store, "latest_submitted_comment") as read:
            read.side_effect = sqlite3.OperationalError("database table is locked: attempts")
            self.assertFalse((await self.plugin.autopilot_check_comment())["ok"])
            read.side_effect = sqlite3.OperationalError("no such table: attempts")
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
                await self.plugin.autopilot_check_comment()
        self.client.comment_visibility.assert_not_awaited()

    async def test_manual_visibility_check_db_timeout_tracks_thread_until_unload(self):
        import threading
        from unittest.mock import patch

        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()

        def blocked_db(uid):
            entered.set()
            release.wait(timeout=5)
            closed.set()
            return {"ts": 1, "bvid": ITEM.bvid, "rpid": "9988"}

        with (
            patch.object(self.plugin, "MANUAL_VISIBILITY_TOTAL_BUDGET", 0.15),
            patch.object(self.plugin.engine.store, "latest_submitted_comment", side_effect=blocked_db),
        ):
            res = await self.plugin.autopilot_check_comment()
        self.assertFalse(res["ok"])
        self.assertIn("读取本地评论记录超时", res["message"])
        self.assertTrue(entered.is_set())
        self.client.comment_visibility.assert_not_awaited()
        self.assertTrue(self.plugin._store_tasks)

        unload_task = asyncio.create_task(self.plugin.on_unload())
        await asyncio.sleep(0.05)
        self.assertFalse(unload_task.done())
        release.set()
        await asyncio.wait_for(unload_task, timeout=2)
        self.assertTrue(closed.is_set())
        self.assertEqual(self.plugin._store_tasks, set())

    async def test_visibility_overview_and_rows_do_not_query_platform(self):
        store = self.plugin.engine.store
        with store.connect() as db:
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)", ("1", ITEM.bvid, 1, "实际评论", "a", "sent", "9988"))
            db.execute("INSERT INTO comment_checks VALUES (?,?,?,?,?,?,?,?)",
                       ("1", ITEM.bvid, "9988", 1, 0, 3000, "LOCATED", "LISTED"))
        row = (await self.plugin.autopilot_records(kind="attempts"))["rows"][0]
        self.assertIn("按编号可查", row["visibility"])
        self.assertIn("最新首页可见", row["visibility"])
        self.assertIn("#reply9988", row["url"])
        self.assertIn("最新首页可见", (await self.plugin.autopilot_overview())["visibility"])
        self.client.comment_visibility.assert_not_awaited()

    async def test_page_uses_current_maximum_for_previously_saved_long_wait(self):
        from local_bilibili_autopilot.webui import local_time
        await self.plugin.engine.start()
        now = self.plugin.engine.clock()
        self.plugin.engine.store.record_browse_decision("1", now, False, "休息", now + 7200)
        overview = await self.plugin.autopilot_overview()
        self.assertEqual(overview["next_check"], local_time(now + 1200, "Asia/Shanghai"))
        self.assertEqual(overview["check_range"], "10～20 分钟")

    async def test_paused_page_does_not_show_stale_next_check(self):
        self.plugin.engine.store.record_browse_decision("1", 1, False, "休息", 601)
        self.assertEqual((await self.plugin.autopilot_overview())["next_check"], "已暂停，恢复后重新检查")

    async def test_overdue_check_is_reported_as_waiting_in_page_and_status(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        self.plugin.engine.clock = lambda: datetime(2026, 10, 20, 12, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
        await self.plugin.engine.start()
        now = self.plugin.engine.clock()
        self.plugin.engine.store.record_browse_decision('1', now - 1800, True, '去浏览', now - 600)
        self.assertEqual((await self.plugin.autopilot_overview())['next_check'], '已到检查时间，等待调度')
        self.assertIn('下次意愿检查：已到检查时间，等待调度', await self.plugin.engine.status())
        async with self.plugin.engine.lock:
            self.assertEqual((await self.plugin.autopilot_overview())['next_check'], '已到检查时间，等待当前任务完成')
        self.client.recommended.assert_not_awaited()
        self.plugin.engine.generate.assert_not_awaited()

    async def test_inactive_or_fixed_mode_does_not_display_old_autonomous_time(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        await self.plugin.engine.start()
        self.plugin.engine.store.record_browse_decision('1', 1, True, '去浏览', 601)
        self.plugin.engine.clock = lambda: datetime(2026, 10, 20, 2, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
        self.assertEqual((await self.plugin.autopilot_overview())['next_check'], '当前不在活动时段，进入活动时段后检查')
        self.plugin.engine.clock = lambda: datetime(2026, 10, 20, 12, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
        config = self.plugin.config.model_dump()
        config['browse']['autonomous_enabled'] = False
        self.plugin.set_plugin_config(config)
        self.assertEqual((await self.plugin.autopilot_overview())['next_check'], '按固定间隔浏览')

    async def test_web_preview_finishes_in_background_without_posting_or_chat_messages(self):
        result = await self.plugin.autopilot_command("/bili_auto preview")
        self.assertTrue(result["ok"])
        await self.plugin._job
        overview = await self.plugin.autopilot_overview()
        self.assertIn("预览评论", overview["operation"])
        self.assertIn("主题旋律", overview["operation"])
        self.client.publish.assert_not_awaited()
        self.plugin._ctx.send.text.assert_not_awaited()
        self.assertEqual((await self.plugin.autopilot_records())["rows"][0]["outcome"], "拟发表评论")

    async def test_received_reply_records_are_account_scoped_and_show_original_message(self):
        message=IncomingReply(ITEM.bvid,ITEM.aid,500,900,500,'2','对方','请问你说的是哪一段？','自己的原话','自己的原话',self.plugin.engine.clock())
        store=self.plugin.engine.store
        store.receive_replies("1", [message])
        store.receive_replies("2", [message])
        store.decide_reply('1',900,'preview',self.plugin.engine.clock(),'would_reply','就是主题旋律那一段。','自然接话')
        data=await self.plugin.autopilot_records(kind='replies')
        self.assertTrue(data['is_reply'])
        self.assertEqual(data['pagination']['total'],1)
        self.assertEqual(data['rows'][0]['incoming'],'请问你说的是哪一段？')
        self.assertEqual(data['rows'][0]['outcome'],'拟跟进回复')
        self.assertEqual(data['rows'][0]['comment'],'就是主题旋律那一段。')
        self.assertEqual((await self.plugin.autopilot_records(kind='reply_attempts'))['rows'],[])
        self.client.incoming_replies.assert_not_awaited()

    async def test_replies_command_is_preview_only_and_does_not_send_chat_messages(self):
        self.assertTrue((await self.plugin.autopilot_command('/bili_auto replies'))['ok'])
        await self.plugin._job
        self.assertIn('暂无本插件',self.plugin._last_operation)
        self.client.publish_reply.assert_not_awaited()
        self.plugin._ctx.send.text.assert_not_awaited()

    async def test_duplicate_click_does_not_start_second_preview(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args):
            entered.set()
            await release.wait()
            return DECISION
        self.plugin.engine.generate.side_effect = delayed
        await self.plugin.autopilot_command("/bili_auto preview")
        task = self.plugin._job
        await entered.wait()
        self.assertFalse((await self.plugin.autopilot_command("/bili_auto preview"))["ok"])
        self.assertIs(self.plugin._job, task)
        self.assertTrue((await self.plugin.autopilot_overview())["busy"])
        release.set()
        await task
        self.plugin.engine.generate.assert_awaited_once()

    async def test_login_qr_is_shown_only_while_login_job_is_running(self):
        entered, release = asyncio.Event(), asyncio.Event()
        self.client.begin_login.return_value = b"fake png", "test-key"
        async def login(*args):
            entered.set()
            await release.wait()
            return "已登录 模拟账号"
        self.client.poll_login.side_effect = login
        self.assertTrue((await self.plugin.autopilot_command("/bili_auto login"))["ok"])
        await entered.wait()
        self.assertTrue((await self.plugin.autopilot_overview())["qr"].startswith("data:image/png;base64,"))
        self.plugin._ctx.send.image.assert_not_awaited()
        release.set()
        await self.plugin._job
        self.assertEqual((await self.plugin.autopilot_overview())["qr"], "")
        self.assertFalse(self.plugin.engine.paused)

    async def test_page_command_rejects_shell_and_confirmation_bypass(self):
        for command in ["ls", "/bili_auto start; touch /tmp/no", "/bili_auto logout",
                        "/bili_auto ack BV1234567890", "/bili_auto preview BV1234567890"]:
            with self.subTest(command=command):
                self.assertFalse((await self.plugin.autopilot_command(command))["ok"])
        self.assertIsNone(self.plugin._job)
        self.client.logout.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_page_pause_persists_manual_intent(self):
        self.assertTrue((await self.plugin.autopilot_command("/bili_auto pause"))["ok"])
        self.assertEqual(self.plugin.engine.store.control()["pause_kind"], "manual")

    async def test_overview_shows_hold_and_recheck_time_without_network(self):
        await self.plugin.engine.start()
        now = datetime(2026, 12, 16, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.plugin.engine.clock = lambda: now
        self.plugin.engine.store.set_meta("visibility_hold:1", str(now))
        overview = await self.plugin.autopilot_overview()
        self.assertIn("一级评论暂缓", overview["state"])
        self.assertEqual(overview["next_check"], "12-16 10:30 复查展示")
        self.assertIn("复查", overview["mode"])
        self.assertIn("12-16 16:00:00", overview["probe_window"])
        self.client.comment_visibility.assert_not_awaited()

    async def test_display_diagnostics_match_chat_and_stop_at_first_non_adverse_check(self):
        await self.plugin.engine.start()
        store = self.plugin.engine.store
        now = datetime(2026, 12, 16, 20, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.plugin.engine.clock = lambda: now
        store.set_meta("visibility_hold:1", str(now))
        with store.connect() as db:
            for i, (uid, result) in enumerate([
                ("1", "AUTHOR"), ("1", "UNKNOWN"), ("1", "DIFFERENT"), ("1", "AUTHOR"), ("2", "LISTED"),
            ]):
                ts = now - 4000 + i
                bvid = f"BV123456789{i}"
                db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
                           (uid, bvid, ts, "示例", str(i), "sent", str(i)))
                db.execute("INSERT INTO comment_checks VALUES (?,?,?,?,?,?,?,?)",
                           (uid, bvid, str(i), ts, 0, ts + 2400, "AUTHOR", result))
        overview = await self.plugin.autopilot_overview()
        status = await self.plugin.engine.status()
        self.assertIn("连续 2 条", overview["visibility_streak"])
        self.assertIn("两次均为「仅发布账号按编号查到，访客未查到」", overview["visibility"])
        self.assertIn("12-17 09:00:00", overview["probe_window"])
        for field in ("visibility", "visibility_streak", "probe_window"):
            self.assertIn(overview[field], status)
        store.set_meta("visibility_reset:1", str(now))
        self.assertIn("暂无连续", (await self.plugin.autopilot_overview())["visibility_streak"])
        self.client.comment_visibility.assert_not_awaited()
        self.client.publish.assert_not_awaited()

    async def test_probe_window_accounts_for_quota_cooldown_pause_and_unresolved(self):
        engine = self.plugin.engine
        await engine.start()
        now = datetime(2026, 12, 16, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        engine.clock = lambda: now
        engine.store.set_meta("visibility_hold:1", str(now - 21600))
        stats = engine.store.stats("1", 0)
        cfg = self.plugin.config
        stats["last_attempt"] = now - cfg.comment.min_interval_seconds + 60
        self.assertIn("10:01:00", engine.probe_window(stats, cfg, now))
        stats["attempts"] = cfg.comment.per_day
        self.assertIn("12-17 09:00:00", engine.probe_window(stats, cfg, now))
        stats["unresolved"] = [ITEM.bvid]
        self.assertIn("人工核对", engine.probe_window(stats, cfg, now))
        await self.plugin.autopilot_command("/bili_auto pause")
        self.assertIn("已暂停", (await self.plugin.autopilot_overview())["probe_window"])

    async def test_overview_shows_ready_and_pending_probe(self):
        await self.plugin.engine.start()
        store = self.plugin.engine.store
        now = datetime(2026, 12, 16, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.plugin.engine.clock = lambda: now
        store.set_meta("visibility_hold:1", str(now - 21600))
        overview = await self.plugin.autopilot_overview()
        self.assertIn("待试发一条", overview["state"])
        self.assertIn("试发一条", overview["mode"])
        store.reserve("1", ITEM.bvid, "试发", now, 0, 3, 0, .88, allow_probe=True)
        store.finish("1", ITEM.bvid, "sent", "123", track=True)
        overview = await self.plugin.autopilot_overview()
        self.assertIn("试发待核对", overview["state"])
        self.assertEqual(overview["next_check"], "12-16 10:10 核对试发评论")
        self.assertIn("等待核对结果", overview["probe_window"])
        with store.connect() as db:
            db.execute("UPDATE comment_checks SET first_result='AUTHOR',result='AUTHOR',checked=?,next_at=?",
                       (now + 600, now + 2400))
        overview = await self.plugin.autopilot_overview()
        self.assertIn("待第二次核对", overview["visibility"])
        self.assertIn("暂无连续", overview["visibility_streak"])
        self.client.publish.assert_not_awaited()

    async def test_unresolved_post_displays_send_hold_without_pausing_browsing(self):
        await self.plugin.engine.start()
        store = self.plugin.engine.store
        store.reserve("1", ITEM.bvid, "未知发送的评论", 100, 0, 3, 0, .88)
        store.finish("1", ITEM.bvid, "unknown")
        overview = await self.plugin.autopilot_overview()
        self.assertEqual(overview["state"], "自主运行中")
        self.assertIn("暂缓", overview["mode"])
        self.assertIn("浏览继续", overview["comment_cooldown"])
        self.assertEqual(overview["unresolved"], ITEM.bvid)
        self.assertEqual(overview["pause_reason"], "无")
        self.assertIn("待核对", await self.plugin.engine.status())
        self.client.publish.assert_not_awaited()

    async def test_ack_is_account_scoped_and_does_not_resume_or_resend(self):
        store = self.plugin.engine.store
        store.set_pause(False, "")
        self.assertEqual(store.reserve("1", ITEM.bvid, "已发送但结果未知的评论", 100, 0, 3, 300, .88), "reserved")
        store.finish("1", ITEM.bvid, "unknown")
        await self.plugin.engine.pause("待核对")
        self.assertFalse((await self.plugin.autopilot_ack("bad"))["ok"])
        self.assertTrue((await self.plugin.autopilot_ack(ITEM.bvid))["ok"])
        self.assertEqual(store.stats("1", 0)["unresolved"], [])
        self.assertTrue(self.plugin.engine.paused)
        self.client.publish.assert_not_awaited()

    async def test_logout_runs_without_sending_chat_messages(self):
        result = await self.plugin.autopilot_logout()
        self.assertTrue(result["ok"])
        await self.plugin._job
        self.client.logout.assert_awaited_once()
        self.assertTrue(self.plugin.engine.paused)
        self.assertEqual(self.plugin.engine.pause_kind, "logout")
        self.plugin._ctx.send.text.assert_not_awaited()

    async def test_pagination_and_search_treat_wildcards_as_literal_text(self):
        store = self.plugin.engine.store
        for i in range(23):
            store.visit("1", f"BV{i:010}", "preview", i, "skipped",
                        json.dumps({"title": "100%_实测" if i == 0 else f"测试视频{i}", "reason": "路过"}, ensure_ascii=False))
        data = await self.plugin.autopilot_records(page=999)
        self.assertEqual(data["pagination"], {"page": 2, "pages": 2, "total": 23})
        self.assertEqual(len(data["rows"]), 3)
        self.assertEqual((await self.plugin.autopilot_records(search="%_"))["pagination"]["total"], 1)
        self.assertEqual((await self.plugin.autopilot_records(search="' OR 1=1 --"))["rows"], [])
        with self.assertRaises(ValueError):
            await self.plugin.autopilot_records(kind="meta")

    def test_record_labels_do_not_claim_drafts_were_sent(self):
        row = {"ts": 1, "bvid": ITEM.bvid, "mode": "preview", "outcome": "would_comment",
               "detail": json.dumps({"title": "视频", "comment": "拟写评论", "interest": .9, "reason": "感兴趣"})}
        self.assertEqual(record_row(row, "visits", "Asia/Shanghai")["outcome"], "拟发表评论")
        row.update(status="sent", text="实际提交的评论", rpid="9")
        self.assertEqual(record_row(row, "attempts", "Asia/Shanghai")["rpid"], "9")

    def test_deferred_record_keeps_title_draft_and_explains_wait(self):
        row = {'ts': 1, 'bvid': ITEM.bvid, 'mode': 'publish', 'outcome': 'deferred',
               'detail': json.dumps({'title': ITEM.title, 'comment': '待重新判断的评论', 'reason': '评论冷却中，最早12:45可再次评论'})}
        result = record_row(row, 'visits', 'Asia/Shanghai')
        self.assertEqual(result['outcome'], '候选保留中（评论冷却）')
        self.assertEqual(result['title'], ITEM.title)
        self.assertEqual(result['comment'], '待重新判断的评论')
        self.assertIn('12:45', result['reason'])
        row.update(outcome='blocked', detail=json.dumps({'title': ITEM.title, 'reason': 'daily_limit'}))
        self.assertEqual(record_row(row, 'visits', 'Asia/Shanghai')['reason'], '今日评论额度已满')


if __name__ == "__main__":
    unittest.main()
