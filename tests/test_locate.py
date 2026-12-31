"""场景定位：链接解析、快照文本组织与只读工具接线。网络层全部使用模拟。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import unittest

from local_bilibili_autopilot import locate
from local_bilibili_autopilot.client import BiliClient, Credential, LoginRequired, VideoReadError
from local_bilibili_autopilot.plugin import BilibiliAutopilotPlugin


ROOM_INFO = {
    "room_info": {
        "uid": 42, "room_id": 1231, "live_status": 1, "title": "一起听歌",
        "area_name": "唱见电台", "online": 321, "watched_show": {"text_large": "1.2万人看过"},
        "cover": "//i0.hdslb.com/bfs/live/cover.jpg", "keyframe": "//i0.hdslb.com/bfs/live/keyframe.jpg",
    },
    "anchor_info": {"base_info": {"uname": "电台主播"}},
}


def dynamics_item(dynamic_id, text, kind="DYNAMIC_TYPE_WORD", pub_ts=1700000000, forward=None, title="", major=None):
    module_dynamic = {"desc": {"text": text}}
    if title:
        module_dynamic["major"] = {"type": "MAJOR_TYPE_ARCHIVE", "archive": {"title": title}}
    if major is not None:
        module_dynamic["major"] = major
    if forward is not None:
        module_dynamic["forward"] = {"modules": {"module_dynamic": forward}}
    return {
        "id_str": dynamic_id,
        "type": kind,
        "modules": {
            "module_author": {"pub_ts": pub_ts, "pub_action": "发布了动态"},
            "module_dynamic": module_dynamic,
        },
    }


def play_payload(entries):
    """按 room_play_info_v2 真实结构构造：stream[].format[].codec[] + url_info[].host/extra。"""
    streams = [
        {
            "protocol_name": "http_stream",
            "format": [{"format_name": fmt, "codec": [
                {"codec_name": codec, "base_url": base,
                 "url_info": [{"host": host, "extra": "expires=1&sign=x"}]},
            ]}],
        }
        for host, fmt, codec, base in entries
    ]
    return {"playurl_info": {"playurl": {"stream": streams}}}


class ParseTargetTests(unittest.TestCase):
    def test_live_room_links_and_bare_room_id(self):
        for target in ("https://live.bilibili.com/1231", "live.bilibili.com/1231?a=1",
                       "https://live.bilibili.com/h5/1231", "1231"):
            ref = locate.parse_target(target)
            self.assertEqual(ref.kind, "live", target)
            self.assertEqual(ref.room_id, 1231)

    def test_video_links_and_bare_ids(self):
        for target in ("https://www.bilibili.com/video/BV1av411o7i2?p=2", "m.bilibili.com/video/BV1av411o7i2",
                       "b23.tv/BV1av411o7i2", "BV1av411o7i2"):
            ref = locate.parse_target(target)
            self.assertEqual(ref.kind, "video", target)
            self.assertEqual(ref.bvid, "BV1av411o7i2")
        ref = locate.parse_target("https://www.bilibili.com/video/av170001")
        self.assertEqual((ref.kind, ref.aid), ("video", 170001))
        ref = locate.parse_target("av170001")
        self.assertEqual(ref.aid, 170001)

    def test_space_links_and_uid(self):
        for target in ("https://space.bilibili.com/42/dynamic", "space.bilibili.com/42", "uid:42"):
            ref = locate.parse_target(target)
            self.assertEqual((ref.kind, ref.uid), ("space", "42"), target)

    def test_short_code_is_flagged_for_expansion(self):
        ref = locate.parse_target("https://b23.tv/j4RdK9X")
        self.assertEqual(ref.kind, "short")
        self.assertEqual(ref.raw, "https://b23.tv/j4RdK9X")

    def test_rejects_unknown_targets(self):
        for target in ("", "https://example.com/1", "看看这个", "https://live.example.com/1231", "0", "-5"):
            with self.assertRaises(ValueError, msg=target):
                locate.parse_target(target)


class FormatTests(unittest.TestCase):
    def test_room_summary_maps_fields(self):
        room = locate.room_summary(ROOM_INFO)
        self.assertEqual(room["room_id"], 1231)
        self.assertEqual((room["uid"], room["uname"]), ("42", "电台主播"))
        self.assertEqual(room["live_status"], 1)
        self.assertEqual(room["watched_text"], "1.2万人看过")
        self.assertEqual(room["cover"], "https://i0.hdslb.com/bfs/live/cover.jpg")

    def test_room_summary_requires_room_info(self):
        with self.assertRaises(ValueError):
            locate.room_summary({"anchor_info": {}})

    def test_play_stream_urls_assembles_host_base_extra(self):
        payload = play_payload([
            ("https://d1--cn-gotcha09.bilivideo.com", "flv", "avc", "/live-bvc/402049/live_489412051_bluray.flv?"),
        ])
        urls = locate.play_stream_urls(payload)
        self.assertEqual(urls, ["https://d1--cn-gotcha09.bilivideo.com/live-bvc/402049/live_489412051_bluray.flv?expires=1&sign=x"])

    def test_play_stream_urls_prefers_flv_avc_then_others(self):
        payload = play_payload([
            ("https://a.bilivideo.com", "flv", "hevc", "/hevc.flv?"),
            ("https://b.bilivideo.com", "hls", "avc", "/avc.m3u8?"),
            ("https://c.bilivideo.com", "flv", "avc", "/avc.flv?"),
        ])
        self.assertEqual(locate.play_stream_urls(payload), [
            "https://c.bilivideo.com/avc.flv?expires=1&sign=x",
            "https://a.bilivideo.com/hevc.flv?expires=1&sign=x",
            "https://b.bilivideo.com/avc.m3u8?expires=1&sign=x",
        ])

    def test_play_stream_urls_allows_http_stream_scheme(self):
        payload = play_payload([("http://xy.bilivideo.com", "flv", "avc", "/live.flv?")])
        self.assertEqual(locate.play_stream_urls(payload), ["http://xy.bilivideo.com/live.flv?expires=1&sign=x"])

    def test_play_stream_urls_rejects_disallowed_hosts(self):
        payload = play_payload([
            ("https://evil.example.com", "flv", "avc", "/a.flv?"),
            ("ftp://x.bilivideo.com", "flv", "avc", "/b.flv?"),
        ])
        self.assertEqual(locate.play_stream_urls(payload), [])
        self.assertEqual(locate.stream_hosts(payload), ["evil.example.com", "x.bilivideo.com"])

    def test_parse_dynamics_extracts_text_title_and_forward(self):
        items = [
            dynamics_item("1", "今天开播", pub_ts=1700000100),
            dynamics_item("2", "", kind="DYNAMIC_TYPE_AV", pub_ts=1700000200, title="新视频投稿"),
            dynamics_item("3", "转发说两句", kind="DYNAMIC_TYPE_FORWARD", pub_ts=1700000300,
                          forward={"desc": {"text": "原动态内容"}}),
            dynamics_item("4", "", kind="DYNAMIC_TYPE_DRAW", pub_ts=1700000400, major={"type": "MAJOR_TYPE_DRAW", "draw": {"items": []}}),
            {"broken": True},
        ]
        rows = locate.parse_dynamics(items, limit=10, max_chars=1000)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["text"], "今天开播")
        self.assertEqual(rows[0]["type"], "文字动态")
        self.assertEqual(rows[1]["text"], "新视频投稿")
        self.assertEqual(rows[1]["type"], "投稿视频")
        self.assertIn("引用：原动态内容", rows[2]["text"])
        self.assertEqual(rows[3]["text"], "[图片动态]")

    def test_parse_dynamics_respects_limit_and_budget(self):
        items = [dynamics_item(str(i), "字" * 300) for i in range(10)]
        rows = locate.parse_dynamics(items, limit=3, max_chars=240)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(len(row["text"]) <= 80 for row in rows))

    def test_format_dynamics_and_empty_case(self):
        rows = locate.parse_dynamics([dynamics_item("1", "今天开播")], limit=5, max_chars=500)
        text = locate.format_dynamics(rows, "主播 某人")
        self.assertIn("主播 某人的动态（最近1条", text)
        self.assertIn("1. [", text)
        self.assertIn("今天开播", text)
        self.assertIn("未读取到公开动态", locate.format_dynamics([], "主播 某人"))

    def test_https_media_url_rules(self):
        self.assertEqual(locate.https_media_url("//i0.hdslb.com/x.jpg"), "https://i0.hdslb.com/x.jpg")
        self.assertIsNone(locate.https_media_url("http://i0.hdslb.com/x.jpg"))
        self.assertIsNone(locate.https_media_url("https://evil.example.com/x.jpg"))
        self.assertIsNone(locate.https_media_url(""))

    def test_live_text_marks_status_and_notes(self):
        room = locate.room_summary(ROOM_INFO)
        text = locate.live_text(room, "现场画面：已附实时截图。", "动态略")
        self.assertIn("状态：直播中", text)
        self.assertIn("已附实时截图", text)
        offline = dict(room, live_status=0)
        self.assertIn("状态：未开播", locate.live_text(offline, "", "动态略"))

    def test_video_text_prefers_summary_and_notes_failure(self):
        fields = {"bvid": "BV1av411o7i2", "title": "标题", "desc": "简介", "tname": "科普",
                  "duration_label": "1分30秒", "owner": {"mid": "42", "name": "UP"}, "cover": None}
        text = locate.video_text(fields, "摘要内容", "AI 摘要未取得（测试）。", {"view": 1, "like": 2, "reply": 3, "danmaku": 4})
        self.assertIn("摘要内容", text)
        self.assertIn("AI 摘要未取得", text)
        self.assertIn("封面未取得", text)


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.client = BiliClient(Path(folder.name) / "credential.json")
        self.addAsyncCleanup(self.client.close)

    def stage_payloads(self, mapping):
        async def read(stage, operation):
            operation.close()
            if stage not in mapping:
                raise AssertionError(f"意外的读取阶段：{stage}")
            return mapping[stage]
        self.client._read_stage = AsyncMock(side_effect=read)

    def use_test_credential(self):
        self.client.credential = Credential(sessdata="test-only", bili_jct="csrf-test", buvid3="device3",
                                            buvid4="device4", dedeuserid="1")

    async def test_resolve_target_expands_short_link_once(self):
        async def transport(request):
            url = str(request.url)
            if url == "https://b23.tv/j4RdK9X":
                return httpx.Response(302, headers={"Location": "https://live.bilibili.com/1231"})
            self.assertEqual(url, "https://live.bilibili.com/1231")
            return httpx.Response(200, text="ok")
        await self.client.public_http.aclose()
        self.client.public_http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        ref = await self.client.resolve_target("https://b23.tv/j4RdK9X")
        self.assertEqual((ref.kind, ref.room_id), ("live", 1231))

    async def test_live_snapshot_composes_text_and_frame_image(self):
        self.use_test_credential()
        self.stage_payloads({
            "读取直播间信息": ROOM_INFO,
            "读取直播流地址": play_payload([
                ("https://d1--cn-gotcha09.bilivideo.com", "flv", "avc", "/live-bvc/live_489412051_bluray.flv?"),
            ]),
        })
        self.client._dynamics = AsyncMock(return_value=[
            {"id": "9", "type": "文字动态", "time": 1700000100, "action": "发布了动态", "text": "今天开播"},
        ])
        with patch("local_bilibili_autopilot.client.live_frame", AsyncMock(return_value=b"jpeg")):
            snapshot = await self.client.live_snapshot(locate.parse_target("1231"), dynamics_limit=2)
        self.assertEqual(snapshot["kind"], "live")
        self.assertIn("状态：直播中", snapshot["text"])
        self.assertIn("已附实时截图", snapshot["text"])
        self.assertIn("今天开播", snapshot["text"])
        self.assertEqual(snapshot["images"][0]["mime_type"], "image/jpeg")

    async def test_live_snapshot_offline_room_uses_keyframe_instead(self):
        self.use_test_credential()
        self.stage_payloads({"读取直播间信息": dict(ROOM_INFO, room_info=dict(ROOM_INFO["room_info"], live_status=0))})
        self.client._dynamics = AsyncMock(return_value=[])
        self.client._download_image = AsyncMock(return_value=b"jpeg")
        frame = AsyncMock(return_value=b"jpeg")
        with patch("local_bilibili_autopilot.client.live_frame", frame):
            snapshot = await self.client.live_snapshot(locate.parse_target("1231"))
        self.assertIn("状态：未开播", snapshot["text"])
        self.assertIn("已附最近一次直播的画面帧", snapshot["text"])
        self.assertEqual(len(snapshot["images"]), 1)
        frame.assert_not_awaited()

    async def test_video_snapshot_falls_back_to_description_with_note(self):
        self.use_test_credential()
        info = {
            "bvid": "BV1av411o7i2", "aid": 100, "title": "深海生物", "desc": "介绍会发光的鱼",
            "tname": "科普", "duration": 90, "cid": 7,
            "owner": {"mid": 42, "name": "UP"}, "pic": "//i0.hdslb.com/bfs/archive/cover.jpg",
            "stat": {"view": 10, "like": 20, "reply": 30, "danmaku": 40},
        }
        async def read_summary(stage, operation):
            operation.close()
            if stage == "读取视频信息":
                return info
            self.assertEqual(stage, "读取 AI 摘要")
            raise VideoReadError("AI 摘要超时", True)
        self.client._read_stage = AsyncMock(side_effect=read_summary)
        self.client._read_stage = AsyncMock(side_effect=read_summary)
        self.client._download_image = AsyncMock(return_value=b"jpg")
        snapshot = await self.client.video_snapshot(locate.parse_target("BV1av411o7i2"))
        self.assertEqual(snapshot["kind"], "video")
        self.assertIn("介绍会发光的鱼", snapshot["text"])
        self.assertIn("AI 摘要未取得", snapshot["text"])
        self.assertIn("10播放", snapshot["text"])
        self.assertEqual(snapshot["images"][0]["description"], "视频封面：深海生物")

    async def test_snapshots_require_login(self):
        self.client.credential = None
        for snapshot, ref in (
            (self.client.video_snapshot(locate.parse_target("BV1av411o7i2")), None),
            (self.client.live_snapshot(locate.parse_target("1231")), None),
            (self.client.space_snapshot(locate.parse_target("uid:42")), None),
        ):
            with self.assertRaises(LoginRequired):
                await snapshot


class ToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.plugin = BilibiliAutopilotPlugin()
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.3.0"}})
        self.plugin.client = SimpleNamespace(resolve_target=AsyncMock(), video_snapshot=AsyncMock(),
                                             live_snapshot=AsyncMock(), space_snapshot=AsyncMock())
        self.plugin._ctx = SimpleNamespace(logger=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None))

    async def test_disabled_plugin_reports_unavailable(self):
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.3.0", "enabled": False}})
        result = await self.plugin.tool_locate(target="1231")
        self.assertFalse(result["success"])

    async def test_empty_target_asks_for_input(self):
        result = await self.plugin.tool_locate(target="  ")
        self.assertFalse(result["success"])
        self.assertIn("请提供", result["content"])

    async def test_success_returns_text_with_image_items(self):
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.3.0", "enabled": True}})
        self.plugin.client.resolve_target.return_value = locate.parse_target("1231")
        self.plugin.client.live_snapshot.return_value = {
            "kind": "live", "text": "现场快照文本",
            "images": [{"data": "aGk=", "mime_type": "image/jpeg", "name": "直播截图-1231", "description": "画面"}],
        }
        result = await self.plugin.tool_locate(target="https://live.bilibili.com/1231")
        self.assertTrue(result["success"])
        self.assertEqual(result["content"], "现场快照文本")
        self.assertEqual(result["content_items"][0]["content_type"], "image")
        self.plugin.client.live_snapshot.assert_awaited_once()

    async def test_value_error_is_reported_without_snapshot(self):
        self.plugin.client.resolve_target = AsyncMock(side_effect=ValueError("无法识别的目标"))
        result = await self.plugin.tool_locate(target=" nonsense ")
        self.assertFalse(result["success"])
        self.assertIn("无法识别", result["content"])

    async def test_timeout_is_reported(self):
        self.plugin.client.resolve_target = AsyncMock(side_effect=TimeoutError())
        result = await self.plugin.tool_locate(target="1231")
        self.assertFalse(result["success"])
        self.assertIn("超时", result["content"])


if __name__ == "__main__":
    unittest.main()
