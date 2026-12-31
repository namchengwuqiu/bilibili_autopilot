"""B 站场景定位：解析目标链接并组织只读快照文本。网络请求与模型调用不在此模块。"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import re

import time


BV_PATTERN = r"BV[0-9A-Za-z]{10}"
# 截图/封面下载只接受 B 站媒资域名；与字幕地址共用同一类校验。
MEDIA_HOST_SUFFIXES = ("bilibili.com", "hdslb.com", "bilivideo.com", "bilivideo.cn")
FRAME_WIDTH = 960
DYNAMIC_TYPE_LABELS = {
    "DYNAMIC_TYPE_AV": "投稿视频",
    "DYNAMIC_TYPE_WORD": "文字动态",
    "DYNAMIC_TYPE_DRAW": "图文动态",
    "DYNAMIC_TYPE_FORWARD": "转发",
    "DYNAMIC_TYPE_OPUS": "图文动态",
    "DYNAMIC_TYPE_ARTICLE": "专栏文章",
    "DYNAMIC_TYPE_PGC": "番剧影视",
    "DYNAMIC_TYPE_LIVE_RCMD": "直播分享",
    "DYNAMIC_TYPE_COURSE": "课程",
    "DYNAMIC_TYPE_UGC_SEASON": "合集视频",
}


@dataclass(frozen=True)
class SceneRef:
    """解析后的目标场景；kind 为 live、video、space 或 short（待展开的短链）。"""

    kind: str
    room_id: int = 0
    bvid: str = ""
    aid: int = 0
    uid: str = ""
    raw: str = ""


def parse_target(target: str) -> SceneRef:
    """把链接或裸 ID 解析为场景引用；纯数字按直播间号处理，b23.tv 短码返回 short。"""
    text = (target or "").strip().strip("<>")
    if not text:
        raise ValueError("请提供 B 站链接、BV 号、直播间号或用户 UID")
    candidate = re.match(r"^(https?://)?([A-Za-z0-9.-]+\.[A-Za-z]{2,})(/[^\s]*)?$", text)
    if candidate is not None:
        host, path = candidate.group(2).lower(), candidate.group(3) or "/"
        if host == "b23.tv":
            code = path.strip("/").split("/")[0]
            if re.fullmatch(BV_PATTERN, code):
                return SceneRef("video", bvid=code, raw=text)
            return SceneRef("short", raw=f"https://b23.tv/{code}")
        return _parse_site_path(host, path, text)
    if re.fullmatch(BV_PATTERN, text):
        return SceneRef("video", bvid=text, raw=text)
    if re.fullmatch(r"av[1-9][0-9]*", text, re.I):
        return SceneRef("video", aid=int(text[2:]), raw=text)
    if re.fullmatch(r"uid:\s*[1-9][0-9]*", text, re.I):
        return SceneRef("space", uid=str(int(text.split(":")[1])), raw=text)
    if re.fullmatch(r"[1-9][0-9]{0,9}", text):
        return SceneRef("live", room_id=int(text), raw=text)
    raise ValueError("无法识别的目标；支持 B 站视频/直播间/用户主页链接、BV 号、直播间号或 uid:数字")


def _parse_site_path(host: str, path: str, raw: str) -> SceneRef:
    segments = [segment for segment in urlsplit(path).path.split("/") if segment]
    if segments and segments[0] == "h5":
        segments = segments[1:]
    if host == "live.bilibili.com" and segments and re.fullmatch(r"[1-9][0-9]*", segments[0]):
        return SceneRef("live", room_id=int(segments[0]), raw=raw)
    if host == "space.bilibili.com" and segments and re.fullmatch(r"[1-9][0-9]*", segments[0]):
        return SceneRef("space", uid=segments[0], raw=raw)
    if host in ("www.bilibili.com", "m.bilibili.com") and len(segments) >= 2 and segments[0] == "video":
        if re.fullmatch(BV_PATTERN, segments[1]):
            return SceneRef("video", bvid=segments[1], raw=raw)
        if re.fullmatch(r"av[1-9][0-9]*", segments[1], re.I):
            return SceneRef("video", aid=int(segments[1][2:]), raw=raw)
    raise ValueError(f"暂不支持解析 {host} 的页面")


def media_host_allowed(url: str) -> bool:
    """校验媒资地址属于允许的 B 站 HTTPS 域名，与字幕地址的校验规则一致。"""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and not parsed.username
        and not parsed.password
        and parsed.port in (None, 443)
        and any(host == suffix or host.endswith("." + suffix) for suffix in MEDIA_HOST_SUFFIXES)
    )


def https_media_url(raw: str) -> Optional[str]:
    """把 B 站返回的协议相对地址补全为 https；非媒资域名返回 None。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = "https:" + raw if raw.startswith("//") else raw
    return value if media_host_allowed(value) else None


def room_summary(payload: Dict[str, Any]) -> Dict[str, Any]:
    """从 get_room_info 结果提取展示字段；缺失字段保持缺省，由文本层标注。"""
    info = payload.get("room_info") if isinstance(payload, dict) else None
    anchor = payload.get("anchor_info") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        raise ValueError("直播间信息格式发生变化，缺少 room_info")
    watched = info.get("watched_show") if isinstance(info.get("watched_show"), dict) else {}
    base = anchor.get("base_info") if isinstance(anchor, dict) and isinstance(anchor.get("base_info"), dict) else {}
    return {
        "room_id": int(info.get("room_id") or 0),
        "uid": str(int(info.get("uid") or 0)),
        "uname": str(base.get("uname") or "")[:100],
        "title": str(info.get("title") or "")[:300],
        "live_status": int(info.get("live_status") or 0),
        "area": str(info.get("area_name") or "")[:60],
        "online": int(info.get("online") or 0),
        "watched_text": str(watched.get("text_large") or watched.get("text_small") or "")[:60],
        "cover": https_media_url(str(info.get("cover") or "")),
        "keyframe": https_media_url(str(info.get("keyframe") or "")),
    }


def stream_url_allowed(url: str) -> bool:
    """直播流地址仅作为 ffmpeg 输入使用：允许 http/https 与任意端口，域名单独校验。"""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme in ("http", "https")
        and not parsed.username
        and not parsed.password
        and any(host == suffix or host.endswith("." + suffix) for suffix in MEDIA_HOST_SUFFIXES)
    )


def stream_hosts(payload: Dict[str, Any]) -> List[str]:
    """列出候选直播流的域名（不含签名参数），供诊断日志与提示使用。"""
    playurl = ((payload.get("playurl_info") or {}).get("playurl") or {}) if isinstance(payload, dict) else {}
    streams = playurl.get("stream") if isinstance(playurl.get("stream"), list) else []
    hosts: List[str] = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        for fmt in stream.get("format") or []:
            if not isinstance(fmt, dict):
                continue
            for codec in fmt.get("codec") or []:
                if not isinstance(codec, dict):
                    continue
                for entry in codec.get("url_info") or []:
                    if not isinstance(entry, dict):
                        continue
                    parsed = urlsplit(str(entry.get("host") or ""))
                    host = (parsed.hostname or "").lower()
                    if host and host not in hosts:
                        hosts.append(host)
    return hosts


def play_stream_urls(payload: Dict[str, Any]) -> List[str]:
    """从 get_room_play_info_v2 结果拼装完整直播流地址：host + base_url + extra。

    结构为 stream[].format[].codec[].base_url 与 codec[].url_info[].host/extra，
    按 flv 优先、avc 优先排序，仅返回域名在允许列表内的地址。
    """
    playurl = ((payload.get("playurl_info") or {}).get("playurl") or {}) if isinstance(payload, dict) else {}
    streams = playurl.get("stream") if isinstance(playurl.get("stream"), list) else []
    candidates: List[Tuple[int, str]] = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        for fmt in stream.get("format") or []:
            if not isinstance(fmt, dict):
                continue
            format_priority = 0 if fmt.get("format_name") == "flv" else 1
            codecs = [c for c in (fmt.get("codec") or []) if isinstance(c, dict)]
            codecs.sort(key=lambda c: 0 if c.get("codec_name") == "avc" else 1)
            for codec in codecs:
                base = str(codec.get("base_url") or "")
                if not base:
                    continue
                codec_priority = 0 if codec.get("codec_name") == "avc" else 1
                for entry in codec.get("url_info") or []:
                    if not isinstance(entry, dict):
                        continue
                    host = str(entry.get("host") or "")
                    if not host:
                        continue
                    candidates.append((format_priority * 2 + codec_priority, host + base + str(entry.get("extra") or "")))
    ordered = [url for _, url in sorted(candidates, key=lambda pair: pair[0])]
    return [url for url in ordered if stream_url_allowed(url)]


def _dynamic_text(module_dynamic: Dict[str, Any]) -> Tuple[str, str]:
    """提取单条动态的正文与附加标题；转发的引用文本由调用方递归处理。"""
    major = module_dynamic.get("major") if isinstance(module_dynamic.get("major"), dict) else None
    title = ""
    if major is not None:
        if major.get("type") == "MAJOR_TYPE_ARCHIVE":
            archive = major.get("archive") if isinstance(major.get("archive"), dict) else {}
            title = str(archive.get("title") or "")[:120]
        elif major.get("type") == "MAJOR_TYPE_OPUS":
            opus = major.get("opus") if isinstance(major.get("opus"), dict) else {}
            title = str((opus.get("title") or ""))[:120]
    desc = module_dynamic.get("desc") if isinstance(module_dynamic.get("desc"), dict) else None
    text = str((desc or {}).get("text") or "").strip()
    if not text and major is not None and major.get("type") == "MAJOR_TYPE_OPUS":
        summary = major.get("opus").get("summary") if isinstance(major.get("opus").get("summary"), dict) else {}
        text = str(summary.get("text") or "").strip()
    if not text and major is not None and major.get("type") == "MAJOR_TYPE_DRAW":
        text = "[图片动态]"
    return title, text


def parse_dynamics(items: Any, limit: int, max_chars: int) -> List[Dict[str, Any]]:
    """解析动态列表前 limit 条；每条截断到预算内，保持时间倒序。"""
    rows: List[Dict[str, Any]] = []
    if not isinstance(items, list):
        return rows
    for item in items:
        if len(rows) >= limit:
            break
        if not isinstance(item, dict) or not isinstance(item.get("modules"), dict):
            continue
        modules = item["modules"]
        author = modules.get("module_author") if isinstance(modules.get("module_author"), dict) else {}
        dynamic = modules.get("module_dynamic") if isinstance(modules.get("module_dynamic"), dict) else {}
        if not dynamic:
            continue
        title, text = _dynamic_text(dynamic)
        forward = ""
        forward_obj = dynamic.get("forward")
        if isinstance(forward_obj, dict):
            nested = forward_obj.get("module_dynamic")
            if nested is None and isinstance(forward_obj.get("modules"), dict):
                nested = forward_obj["modules"].get("module_dynamic")
            if isinstance(nested, dict):
                forward_title, forward_text = _dynamic_text(nested)
                forward = " ".join(part for part in (forward_title, forward_text) if part)[:200]
        label = DYNAMIC_TYPE_LABELS.get(str(item.get("type") or ""), str(item.get("type") or "未知类型"))
        budget = max(40, max_chars // limit) if limit else max_chars
        body = "；".join(part for part in (title, text, f"引用：{forward}" if forward else "") if part)
        rows.append({
            "id": str(item.get("id_str") or ""),
            "type": label,
            "time": int(author.get("pub_ts") or 0),
            "action": str(author.get("pub_action") or "发布了动态")[:20],
            "text": body[:budget],
        })
    return rows


def format_time(timestamp: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp)) if timestamp > 0 else "时间未知"


def format_dynamics(rows: List[Dict[str, Any]], who: str) -> str:
    """把动态列表组织为编号文本；没有记录时返回明确说明而不是空串。"""
    if not rows:
        return f"{who}的动态：未读取到公开动态（或账号已隐藏动态）"
    lines = [f"{who}的动态（最近{len(rows)}条，倒序）："]
    for index, row in enumerate(rows, 1):
        prefix = f"{index}. [{format_time(row['time'])}] {row['type']}"
        if row["text"]:
            lines.append(f"{prefix}：{row['text']}")
        else:
            lines.append(prefix)
    return "\n".join(lines)


def video_text(info: Dict[str, Any], summary: str, summary_note: str, stats: Dict[str, Any]) -> str:
    """组织视频快照文本；stats 由调用方从 info['stat'] 预先挑选好键值。"""
    owner = info.get("owner") if isinstance(info.get("owner"), dict) else {}
    lines = [
        f"【视频 {info.get('bvid')}】{info.get('title')}",
        f"UP主：{owner.get('name')}（UID {owner.get('mid')}）｜分区：{info.get('tname')}｜时长：{info.get('duration_label')}",
        f"数据：{stats.get('view')}播放 / {stats.get('like')}点赞 / {stats.get('reply')}评论 / {stats.get('danmaku')}弹幕",
    ]
    desc = str(info.get("desc") or "").strip()
    if summary:
        lines.append(f"内容简介（B站 AI 摘要，可能存在概括误差）：\n{summary}")
        if summary_note:
            lines.append(summary_note)
    elif desc:
        if summary_note:
            lines.append(summary_note)
        lines.append(f"简介：\n{desc[:600]}")
    else:
        lines.append(summary_note or "简介与 AI 摘要均未取得。")
    if info.get("cover") is None:
        lines.append("封面未取得。")
    return "\n".join(line for line in lines if line)


def space_text(info: Dict[str, Any], follower: str, dynamics: str) -> str:
    """组织用户主页快照文本。"""
    official = info.get("official") if isinstance(info.get("official"), dict) else {}
    lines = [
        f"【B站用户】{info.get('name')}（UID {info.get('mid')}）",
        f"等级：Lv{info.get('level')}｜粉丝：{follower}",
    ]
    if official.get("title"):
        lines.append(f"认证：{official['title']}")
    sign = str(info.get("sign") or "").strip()
    lines.append(f"签名：{sign[:200] if sign else '（无）'}")
    lines.append(dynamics)
    return "\n".join(lines)


def live_text(room: Dict[str, Any], frame_note: str, dynamics: str) -> str:
    """组织直播间快照文本；frame_note 说明截图或未开播画面替代的情况。"""
    status = "直播中" if room["live_status"] == 1 else ("轮播中" if room["live_status"] == 2 else "未开播")
    lines = [
        f"【直播间 {room['room_id']}】{room['title'] or '（无标题）'}",
        f"主播：{room['uname'] or '未知'}（UID {room['uid']}）｜状态：{status}｜分区：{room['area'] or '未知'}",
        f"人气：在线 {room['online']}｜看过 {room['watched_text'] or '未知'}",
        f"链接：https://live.bilibili.com/{room['room_id']}",
    ]
    if frame_note:
        lines.append(frame_note)
    lines.append(dynamics)
    return "\n".join(lines)
