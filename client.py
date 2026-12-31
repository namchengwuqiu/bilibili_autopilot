"""B 站读取和单次评论发布。写请求不交给带自动重试的通用 API 包装器。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version as package_version
from io import BytesIO
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import asyncio
import base64
import json
import os
import platform
import re
import shutil
import tempfile
import time

from bilibili_api import Credential, aid2bvid, bvid2aid, comment, homepage, live, session, user, video
from bilibili_api.clients.HTTPXClient import HTTPXClient
from bilibili_api.exceptions import NetworkException, ResponseCodeException
from bilibili_api.utils.network import Api

import httpx
import qrcode

from . import locate
from .locate import SceneRef
from .models import Evidence, IncomingReply, VideoItem, Visibility, normalized, recommendations, subtitle_time_label
from .transport import api_transport


VISIBILITY_PAGE_SIZE = 20
_visibility_request_timeout: ContextVar[float] = ContextVar("bilibili_visibility_timeout", default=5.0)


@contextmanager
def visibility_request_timeout(seconds: float) -> Iterator[None]:
    """限定当前协程内 comment_visibility 单次只读 HTTP 请求的超时时间。"""
    token = _visibility_request_timeout.set(seconds)
    try:
        yield
    finally:
        _visibility_request_timeout.reset(token)


READ_NETWORK_ERRORS = (asyncio.TimeoutError, httpx.TimeoutException, httpx.NetworkError)
try:
    from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError, Timeout as CurlTimeout
except ImportError:
    pass  # curl_cffi 是 B 站库的可选客户端，未安装时仍支持 httpx。
else:
    READ_NETWORK_ERRORS += (CurlConnectionError, CurlTimeout)


class LoginRequired(Exception):
    pass


class LoginDiagnosticError(LoginRequired):
    """只包含可公开字段的登录失败摘要，不保留原始异常文本。"""


def login_error_details(error: Exception) -> str:
    """保留异常链的类型、数值错误码与已知 TLS 类别，绝不输出请求或任意错误文本。"""
    hints = {
        "certificate_verify_failed": ("certificate verify failed", "certificate_verify_failed",
                                      "ssl certificate problem", "unable to get local issuer certificate"),
        "ca_bundle_unreadable": ("error setting certificate verify locations", "ssl_cacert_badfile",
                                 "could not find a suitable tls ca certificate bundle"),
        "certificate_expired": ("certificate has expired", "certificate_expired"),
        "self_signed_certificate": ("self signed certificate", "self-signed certificate"),
        "hostname_mismatch": ("hostname mismatch", "doesn't match", "does not match"),
        "wrong_tls_version": ("wrong_version_number", "wrong version number"),
        "tls_handshake_failed": ("ssl_connect", "ssl connect error", "ssl handshake", "tls connect error",
                                 "handshake_failure", "handshake failure"),
    }
    chain, seen, categories = [], set(), set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen and len(chain) < 4:
        seen.add(id(current))
        error_type = f"{type(current).__module__}.{type(current).__name__}"
        fields = [f"error={error_type}"]
        for name in ("code", "errno", "verify_code"):
            value = getattr(current, name, None)
            if isinstance(value, int) and not isinstance(value, bool) and -(2 ** 31) <= value < 2 ** 31:
                fields.append(f"{name}={int(value)}")
                if name == "code" and value == 77 and type(current).__module__.startswith("curl_cffi."):
                    categories.add("ca_bundle_unreadable")
        message = str(current).lower()
        categories.update(name for name, phrases in hints.items() if any(phrase in message for phrase in phrases))
        chain.append(",".join(fields))
        current = current.__cause__ or current.__context__
    return " -> ".join(chain) + ("; tls=" + ",".join(sorted(categories)) if categories else "")


def login_environment() -> str:
    """仅输出版本与系统类型，不读取代理、证书路径或其他环境变量值。"""
    def safe_version(value: str) -> str:
        return value if re.fullmatch(r"[A-Za-z0-9.+_-]{1,80}", value) else "unknown"

    try:
        manifest = json.loads(Path(__file__).with_name("_manifest.json").read_text(encoding="utf-8"))
        plugin_version = safe_version(manifest["version"])
    except (OSError, ValueError, KeyError, TypeError):
        plugin_version = "unknown"
    fields = [f"plugin={plugin_version}", f"python={platform.python_version()}",
              f"os={platform.system()}"]
    for name in ("maibot-plugin-sdk", "bilibili-api-python", "curl_cffi", "aiohttp", "httpx", "certifi"):
        try:
            value = safe_version(package_version(name))
        except PackageNotFoundError:
            value = "not-installed"
        fields.append(f"{name}={value}")
    return "; ".join(fields)


class PlatformError(Exception):
    def __init__(self, operation: str, code: int):
        self.operation = operation
        self.code = code
        super().__init__(f"{operation}被平台拒绝（code={code}）")


class VideoReadError(Exception):
    """视频读取阶段的可公开错误，不包含签名地址或请求头。"""

    def __init__(self, reason: str, retryable: bool):
        self.retryable = retryable
        super().__init__(reason)


class SubtitleText(str):
    """兼容旧的文本接口，同时保留字幕行时间，不缓存完整文件。"""

    def __new__(cls, text: str, segments: List[Dict[str, Any]]):
        value = super().__new__(cls, text)
        value.segments = segments
        return value


def select_subtitles(rows: List[Dict[str, Any]], max_chars: int, topic: str = "") -> Tuple[str, List[Dict[str, Any]]]:
    """在预算内优先取相关片段，兼顾开头、中段与末尾；输出仍按时间排序。"""
    if not rows:
        return "", []
    terms = {normalized(topic[i : i + 2]) for i in range(max(0, len(topic) - 1))}
    terms.discard("")
    anchors = [0, len(rows) // 2, len(rows) - 1]
    if terms:
        scores = [sum(term in normalized(row["text"]) for term in terms) for row in rows]
        ranked = sorted(range(len(rows)), key=lambda i: (-scores[i], i))
        preferred = [i for i in ranked if scores[i] > 0]
    else:
        ranked, preferred = [], []
    order = list(dict.fromkeys([*preferred[:1], *anchors, *preferred[1:], *ranked, *range(len(rows))]))
    selected, used = [], 0
    # 先给三个覆盖位置留空间，避免一条过长字幕独占预算。
    per_segment = max(20, max_chars // 4)
    for i in order:
        remaining = max_chars - used - int(bool(selected))
        if remaining <= len("[00:00-00:00] "):
            break
        row = rows[i]
        prefix_length = len(subtitle_time_label(row)) + 1
        allowance = min(per_segment, remaining) - prefix_length
        if allowance <= 0:
            continue
        text = row["text"][:allowance].strip()
        if not text:
            continue
        used += int(bool(selected)) + prefix_length + len(text)
        selected.append({"source": "subtitle", "from": row["from"], "to": row["to"], "text": text})
    selected.sort(key=lambda r: (r["from"], r["to"]))
    return "\n".join(r["text"] for r in selected), selected


class UnknownPublish(Exception):
    """请求可能已发出，但无法确认结果。"""


class PublishNotSent(Exception):
    """已确定评论 POST 尚未调用。"""


def write_private_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".credential-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def make_qr(url: str) -> bytes:
    buffer = BytesIO()
    qrcode.make(url).save(buffer, format="PNG")
    return buffer.getvalue()


async def live_frame(url: str, timeout: float = 15.0) -> bytes:
    """用 ffmpeg 从直播流抓取一帧 JPEG；地址域名必须先通过校验。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VideoReadError("本机未安装 ffmpeg，无法截取直播画面", False)
    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-rw_timeout", "8000000",
        "-headers", "Referer: https://live.bilibili.com/\r\nUser-Agent: Mozilla/5.0\r\n",
        # 滤镜表达式里的逗号必须用单引号保护，否则会被 ffmpeg 当作滤镜链分隔符。
        "-i", url, "-frames:v", "1", "-vf", f"scale='min({locate.FRAME_WIDTH},iw)':-2", "-q:v", "4",
        "-f", "mjpeg", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        raise VideoReadError("直播截图超时", True) from None
    if process.returncode != 0 or not stdout:
        lines = [line for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
        detail = lines[-1][:120] if lines else f"退出码 {process.returncode}"
        raise VideoReadError(f"直播截图失败：{detail}", True)
    return stdout


def subtitle_url(raw: str) -> str:
    value = "https:" + raw if raw.startswith("//") else raw
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    allowed = ("bilibili.com", "hdslb.com", "bilivideo.com", "biliapi.net")
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or not any(host == suffix or host.endswith("." + suffix) for suffix in allowed)
    ):
        raise ValueError("字幕地址不属于允许的 B 站 HTTPS 域名")
    return value


class BiliClient:
    def __init__(self, credential_path: Path, logger: Any = None):
        self.credential_path = credential_path
        self.logger = logger
        self.credential: Optional[Credential] = None
        self.uid = ""
        self.name = ""
        # httpx 默认不会重试；禁止跟随评论发布响应的重定向。
        self.http = httpx.AsyncClient(
            timeout=20,
            follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"},
        )
        self.public_http = httpx.AsyncClient(timeout=20, follow_redirects=False)
        # 显式启用 TLS 校验；与二维码相同的 httpx 路径，不依赖 curl 的 CA 文件读取。
        self.api_http = HTTPXClient(timeout=20, verify_ssl=True)

    async def load(self) -> None:
        def read() -> Optional[Dict[str, Any]]:
            if not self.credential_path.exists():
                return None
            self.credential_path.chmod(0o600)
            return json.loads(self.credential_path.read_text(encoding="utf-8"))

        payload = await asyncio.to_thread(read)
        if payload is not None:
            self._use_credential(payload)

    def _use_credential(self, payload: Dict[str, Any]) -> None:
        cookies = payload["cookies"]
        if not all(
            isinstance(cookies.get(key), str) and cookies[key] for key in ("SESSDATA", "bili_jct", "DedeUserID")
        ):
            raise LoginRequired("登录凭据不完整，请重新扫码")
        uid = str(int(cookies["DedeUserID"]))
        if uid != str(payload["uid"]) or int(uid) <= 0:
            raise LoginRequired("登录凭据与账号不一致，请重新扫码")
        self.credential = Credential.from_cookies(cookies)
        self.uid, self.name = uid, str(payload.get("name", ""))

    async def close(self) -> None:
        await self.http.aclose()
        await self.public_http.aclose()
        await self.api_http.close()

    async def logout(self) -> None:
        await asyncio.to_thread(self.credential_path.unlink, missing_ok=True)
        self.credential = None
        self.uid = self.name = ""
        self.http.cookies.clear()
        self.api_http.get_wrapped_session().cookies.clear()

    async def check_account(self) -> str:
        if self.credential is None:
            raise LoginRequired("尚未登录，请在私聊中使用 /bili_auto login")
        info = await self._read_stage("检查登录", user.get_self_info(self.credential))
        if str(info.get("mid", "")) != self.uid:
            raise LoginRequired("当前账号与保存的 UID 不一致，请重新登录")
        return self.uid

    async def begin_login(self) -> Tuple[bytes, str]:
        self._login_progress("生成二维码", "httpx", environment=True)
        try:
            response = await self.http.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate")
            response.raise_for_status()
            payload = response.json()
            if payload.get("code") != 0:
                raise PlatformError("生成登录二维码", int(payload.get("code", -1)))
            data = payload["data"]
            png = await asyncio.to_thread(make_qr, data["url"])
            self._login_progress("二维码已生成", "httpx")
            return png, data["qrcode_key"]
        except (LoginRequired, PlatformError):
            raise
        except Exception as exc:
            raise self._login_failure("生成二维码", "httpx", exc) from None

    def _login_progress(self, stage: str, client: str, environment: bool = False) -> None:
        if self.logger is not None:
            self.logger.info("B站登录诊断：stage=%s client=%s%s", stage, client,
                             "; " + login_environment() if environment else "")

    def _login_failure(self, stage: str, client: str, error: Exception) -> LoginDiagnosticError:
        details = login_error_details(error)
        if self.logger is not None:
            self.logger.warning("B站登录诊断：stage=%s client=%s %s; %s",
                                stage, client, details, login_environment())
        return LoginDiagnosticError(f"扫码登录失败：阶段={stage}；客户端={client}；{details}。请提供本次“B站登录诊断”日志")

    async def poll_login(self, key: str) -> str:
        stage, client = "轮询扫码状态", "httpx"
        self._login_progress(stage, client)
        try:
            return await self._poll_login(key)
        except (LoginRequired, PlatformError):
            raise
        except Exception as exc:
            raise self._login_failure(stage, client, exc) from None

    async def _poll_login(self, key: str) -> str:
        deadline = time.monotonic() + 180
        previous_code = None
        while time.monotonic() < deadline:
            response = await self.http.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/poll", params={"qrcode_key": key}
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("code") != 0:
                raise PlatformError("查询扫码状态", int(payload.get("code", -1)))
            data = payload.get("data") or {}
            code = data.get("code")
            if code == 0:
                keep = {"SESSDATA", "bili_jct", "buvid3", "buvid4", "DedeUserID"}
                cookies = {k: v for k, v in response.cookies.items() if k in keep}
                self.http.cookies.clear()
                if not all(cookies.get(k) for k in ("SESSDATA", "bili_jct", "DedeUserID")):
                    raise LoginRequired("扫码成功但缺少发布评论所需凭据，请重新登录")
                credential = Credential.from_cookies(cookies)
                client = "httpx"
                self._login_progress("验证扫码账号", client)
                try:
                    with api_transport(self.api_http):
                        info = await asyncio.wait_for(user.get_self_info(credential), timeout=30)
                except ResponseCodeException as exc:
                    raise PlatformError("验证扫码账号", exc.code) from None
                except Exception as exc:
                    raise self._login_failure("验证扫码账号", client, exc) from None
                record = {"cookies": cookies, "uid": str(info["mid"]), "name": str(info.get("name", ""))}
                if record["uid"] != cookies["DedeUserID"]:
                    raise LoginRequired("扫码结果 UID 校验失败")
                self._login_progress("保存登录凭据", "local")
                try:
                    await asyncio.to_thread(write_private_json, self.credential_path, record)
                    self._use_credential(record)
                except Exception as exc:
                    raise self._login_failure("保存登录凭据", "local", exc) from None
                self._login_progress("登录完成", client)
                return f"已登录 {self.name}（UID {self.uid}）"
            if code == 86038:
                raise LoginRequired("二维码已过期，请重新使用 login")
            if code not in (86101, 86090):
                raise PlatformError("扫码登录", int(code or -1))
            if code != previous_code:
                self._login_progress("已扫码，等待确认" if code == 86090 else "等待扫码", "httpx")
                previous_code = code
            await asyncio.sleep(2)
        raise LoginRequired("扫码超时，请重新使用 login")

    async def recommended(self) -> List[VideoItem]:
        payload = await self._read_stage("读取推荐", homepage.get_videos(self.credential))
        return recommendations(payload)

    async def incoming_replies(self, own: Dict[str, Dict[str, Any]], since: float) -> List[IncomingReply]:
        """只接收目标评论 ID、视频 ID、根楼层均与本地已发送记录一致的回复。"""
        if self.credential is None:
            raise LoginRequired("检查回复前需要登录")
        result, seen = [], set()
        cursor_id = cursor_time = None
        for _ in range(3):
            payload = await self._read_stage(
                "读取收到的回复", session.get_replies(self.credential, last_reply_id=cursor_id, reply_time=cursor_time)
            )
            rows = payload.get("items")
            if not isinstance(rows, list):
                raise ValueError("回复通知格式发生变化，缺少 items 列表")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                item, sender = row.get("item"), row.get("user")
                if not isinstance(item, dict) or not isinstance(sender, dict):
                    continue
                try:
                    target = str(int(item.get("target_id", 0)))
                    root = int(item.get("root_id", 0))
                    if target not in own or int(item.get("business_id", 0)) != 1:
                        continue
                    parent = own[target]
                    bvid = parent["bvid"]
                    aid = bvid2aid(bvid)
                    source = int(item.get("source_id", 0))
                    uid = str(int(sender.get("mid", 0)))
                    timestamp = float(row.get("reply_time", 0))
                    root_rpid = int(parent["root_rpid"])
                    if (
                        int(item.get("subject_id", 0)) != aid
                        or root not in (0, root_rpid)
                        or source <= 0
                        or source == int(target)
                        or int(uid) <= 0
                        or uid == self.uid
                        or not since <= timestamp <= time.time() + 300
                        or source in seen
                    ):
                        continue
                    text = item.get("source_content")
                    if not isinstance(text, str) or not text.strip():
                        continue
                    seen.add(source)
                    result.append(
                        IncomingReply(
                            bvid,
                            aid,
                            root_rpid,
                            source,
                            int(target),
                            uid,
                            str(sender.get("nickname", ""))[:100],
                            text.strip()[:4000],
                            str(parent["root_text"])[:2000],
                            str(parent["text"])[:2000],
                            timestamp,
                        )
                    )
                except (ValueError, TypeError, KeyError):
                    continue
            cursor = payload.get("cursor") or {}
            if not rows or cursor.get("is_end"):
                break
            next_cursor = (cursor.get("id"), cursor.get("time"))
            if next_cursor == (cursor_id, cursor_time) or not all(type(v) is int and v > 0 for v in next_cursor):
                break
            cursor_id, cursor_time = next_cursor
        return sorted(result, key=lambda message: (message.received_at, message.source_rpid))

    async def _read_stage(self, stage: str, operation: Awaitable[Any]) -> Any:
        try:
            with api_transport(self.api_http):
                return await asyncio.wait_for(operation, timeout=30)
        except ResponseCodeException as exc:
            raise PlatformError(stage, exc.code) from None
        except READ_NETWORK_ERRORS as exc:
            raise VideoReadError(f"{stage}超时或网络连接失败：{type(exc).__name__}", True) from None
        except (NetworkException, httpx.HTTPStatusError) as exc:
            code = exc.status if isinstance(exc, NetworkException) else exc.response.status_code
            if code in {401, 403, 412, 429}:
                raise PlatformError(f"{stage}（HTTP）", code) from None
            raise VideoReadError(f"{stage}失败（HTTP {code}）", code >= 500 or code == 408) from None

    async def resolve_target(self, target: str) -> SceneRef:
        """解析目标；b23.tv 短码按重定向结果展开，最多两层。"""
        ref = locate.parse_target(target)
        for _ in range(2):
            if ref.kind != "short":
                return ref
            response = await self.public_http.get(ref.raw, follow_redirects=True)
            ref = locate.parse_target(str(response.url))
        raise ValueError("短链展开后仍不是可识别的 B 站页面")

    def _require_login(self, purpose: str) -> Credential:
        if self.credential is None:
            raise LoginRequired(f"{purpose}需要先登录 B 站账号")
        return self.credential

    async def _download_image(self, url: str, cap: int = 3 * 1024 * 1024) -> bytes:
        chunks = bytearray()
        # 封面与截图使用不含账号 Cookie 的会话；限制响应大小，不跟随重定向。
        async with self.public_http.stream("GET", url, headers={"Referer": "https://www.bilibili.com/"}) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > cap:
                    raise VideoReadError("封面或截图文件超过 3 MiB", False)
        return bytes(chunks)

    async def _dynamics(self, uid: str, limit: int) -> List[Dict[str, Any]]:
        credential = self._require_login("读取动态")
        payload = await self._read_stage(
            "读取动态列表", user.User(uid, credential=credential).get_dynamics_new()
        )
        return locate.parse_dynamics(payload.get("items"), limit, 240)

    async def video_snapshot(self, ref: SceneRef, max_chars: int = 1200) -> Dict[str, Any]:
        """视频快照：信息、数据、封面与 AI 摘要（缺失时注明并退回简介）。"""
        credential = self._require_login("读取视频")
        bvid = ref.bvid or aid2bvid(ref.aid)
        resource = video.Video(bvid=bvid, credential=credential)
        info = await self._read_stage("读取视频信息", resource.get_info())
        if ref.bvid and info["bvid"] != ref.bvid:
            raise ValueError("视频 ID 校验失败")
        if ref.aid and int(info["aid"]) != ref.aid:
            raise ValueError("视频 ID 校验失败")
        stat = info.get("stat") if isinstance(info.get("stat"), dict) else {}
        duration = int(info.get("duration") or 0)
        fields = {
            "bvid": str(info.get("bvid") or bvid),
            "title": str(info.get("title") or "")[:300],
            "desc": str(info.get("desc") or "")[:3000],
            "tname": str(info.get("tname") or "")[:60],
            "duration_label": f"{duration // 60}分{duration % 60}秒" if duration else "未知",
            "owner": {"mid": str(int(info["owner"]["mid"])), "name": str(info["owner"].get("name") or "")[:100]},
            "cover": locate.https_media_url(str(info.get("pic") or "")),
        }
        summary, summary_note = "", ""
        cid = int(info.get("cid") or 0)
        if cid > 0:
            try:
                payload = await self._read_stage("读取 AI 摘要", resource.get_ai_conclusion(cid=cid))
                text = ((payload.get("model_result") or {}).get("summary") or "")
                if isinstance(text, str) and text.strip():
                    summary = text.strip()[:max_chars]
                else:
                    summary_note = "AI 摘要为空，仅使用简介。"
            except PlatformError as exc:
                summary_note = f"AI 摘要未取得（{exc}）。"
            except VideoReadError as exc:
                summary_note = f"AI 摘要未取得（{exc}）。"
        stats = {key: stat.get(key, "未知") for key in ("view", "like", "reply", "danmaku")}
        text = locate.video_text(fields, summary, summary_note, stats)
        images = []
        if fields["cover"] is not None:
            try:
                data = await self._download_image(fields["cover"])
                images.append({
                    "data": base64.b64encode(data).decode(),
                    "mime_type": "image/jpeg",
                    "name": f"封面-{fields['bvid']}",
                    "description": f"视频封面：{fields['title']}",
                })
            except (httpx.HTTPError, VideoReadError) as exc:
                text += f"\n封面下载失败：{type(exc).__name__}"
        else:
            text += "\n封面地址不在允许的媒资域名内，未下载。"
        return {"kind": "video", "text": text, "images": images}

    async def live_room_brief(self, ref: SceneRef) -> Dict[str, Any]:
        """围观判断用的房间简报，只读一次房间信息。"""
        credential = self._require_login("读取直播间")
        room_client = live.LiveRoom(ref.room_id, credential=credential)
        return locate.room_summary(await self._read_stage("读取直播间信息", room_client.get_room_info()))

    async def live_snapshot(self, ref: SceneRef, dynamics_limit: int = 6) -> Dict[str, Any]:
        """直播间快照：房间信息、实时截图与主播动态；只读，不连接弹幕、不发送弹幕。"""
        credential = self._require_login("读取直播间")
        room_client = live.LiveRoom(ref.room_id, credential=credential)
        room = locate.room_summary(await self._read_stage("读取直播间信息", room_client.get_room_info()))
        images: List[Dict[str, Any]] = []
        if room["live_status"] == 1:
            frame_note = "现场画面：未能取得。"
            try:
                play = await self._read_stage(
                    "读取直播流地址",
                    room_client.get_room_play_info_v2(
                        live_protocol=live.LiveProtocol.DEFAULT, live_format=live.LiveFormat.DEFAULT,
                        live_codec=live.LiveCodec.DEFAULT,
                    ),
                )
                stream_urls = locate.play_stream_urls(play)
                if not stream_urls:
                    hosts = locate.stream_hosts(play)
                    frame_note = "现场画面：未取得可截图的直播流"
                    if hosts:
                        frame_note += f"（候选域名 {'、'.join(hosts[:3])} 不在允许列表）"
                        if self.logger is not None:
                            self.logger.info("B站直播流域名未命中允许列表：%s", "、".join(hosts))
                    frame_note += "，未附截图。"
                else:
                    frame = await asyncio.wait_for(live_frame(stream_urls[0]), timeout=18)
                    images.append({
                        "data": base64.b64encode(frame).decode(),
                        "mime_type": "image/jpeg",
                        "name": f"直播截图-{room['room_id']}",
                        "description": f"直播间 {room['room_id']} 实时画面",
                    })
                    frame_note = "现场画面：已附实时截图。"
            except VideoReadError as exc:
                frame_note = f"现场画面：{exc}"
        else:
            frame_note = "当前未开播，未附直播画面。"
            if room["keyframe"] is not None:
                try:
                    data = await self._download_image(room["keyframe"])
                    images.append({
                        "data": base64.b64encode(data).decode(),
                        "mime_type": "image/jpeg",
                        "name": f"直播画面帧-{room['room_id']}",
                        "description": "未开播时最近一次直播的画面帧",
                    })
                    frame_note += "已附最近一次直播的画面帧。"
                except (httpx.HTTPError, VideoReadError):
                    frame_note += "画面帧下载失败。"
        dynamics = await self._dynamics(room["uid"], dynamics_limit)
        text = locate.live_text(
            room, frame_note, locate.format_dynamics(dynamics, f"主播 {room['uname'] or room['uid']}")
        )
        return {
            "kind": "live", "text": text, "images": images,
            "live_status": room["live_status"], "title": room["title"], "dynamics": dynamics,
        }

    async def space_snapshot(self, ref: SceneRef, dynamics_limit: int = 6) -> Dict[str, Any]:
        """用户主页快照：基础信息、粉丝数与最近动态。"""
        credential = self._require_login("读取用户主页")
        profile = user.User(ref.uid, credential=credential)
        info = await self._read_stage("读取用户信息", profile.get_user_info())
        relation = await self._read_stage("读取粉丝数", profile.get_relation_info())
        dynamics = await self._dynamics(ref.uid, dynamics_limit)
        text = locate.space_text(
            info, str(relation.get("follower", "未知")), locate.format_dynamics(dynamics, f"用户 {info.get('name', ref.uid)}")
        )
        avatar = locate.https_media_url(str(info.get("face") or ""))
        images: List[Dict[str, Any]] = []
        if avatar is not None:
            try:
                data = await self._download_image(avatar)
                images.append({
                    "data": base64.b64encode(data).decode(),
                    "mime_type": "image/jpeg",
                    "name": f"头像-{info.get('mid', ref.uid)}",
                    "description": f"用户 {info.get('name', ref.uid)} 的头像",
                })
            except (httpx.HTTPError, VideoReadError):
                text += "\n头像下载失败。"
        return {"kind": "space", "text": text, "images": images}


    async def understand(self, item: VideoItem, max_chars: int) -> Tuple[VideoItem, Evidence]:
        resource = video.Video(bvid=item.bvid, credential=self.credential)
        info = await self._read_stage("读取视频信息", resource.get_info())
        if int(info["aid"]) != item.aid or info["bvid"] != item.bvid:
            raise ValueError("视频 ID 校验失败")
        item = replace(
            item,
            title=str(info.get("title", ""))[:300],
            description=str(info.get("desc", ""))[:3000],
            duration=int(info.get("duration", 0)),
            up_uid=str(info["owner"]["mid"]),
            up_name=str(info["owner"].get("name", ""))[:100],
            topic=str(info.get("tid") or info.get("tname") or item.topic)[:100],
            cover=str(info.get("pic") or item.cover)[:2000],
        )
        if int(info.get("videos", 1)) > 1:
            return item, Evidence("multi_part", "")
        cid = int(info["cid"])
        summary_error = None
        try:
            summary = await self._read_stage("读取 AI 摘要", resource.get_ai_conclusion(cid=cid))
        except (PlatformError, VideoReadError) as exc:
            # 摘要与字幕是独立内容来源；仅在摘要临时不可用时继续读取字幕。
            if not (exc.code == -504 if isinstance(exc, PlatformError) else exc.retryable):
                raise
            summary_error = exc
        else:
            model_result = summary.get("model_result") or {}
            text = model_result.get("summary", "")
            if isinstance(text, str) and len(text.strip()) >= 30:
                return item, Evidence(
                    "B站 AI 摘要（可能存在概括误差）",
                    text.strip()[:max_chars],
                    coverage="仅 AI 摘要，未读取字幕、画面或音频",
                    cid=cid,
                )
        try:
            subtitles = await self._read_stage("读取字幕列表", resource.get_subtitle(cid=cid))
        except (PlatformError, VideoReadError) as exc:
            if summary_error is None:
                raise
            retryable = exc.code == -504 if isinstance(exc, PlatformError) else exc.retryable
            if not retryable:
                raise
            raise VideoReadError(f"{summary_error}；{exc}", True) from None
        entries = (subtitles or {}).get("subtitles") or []
        entries = sorted(entries, key=lambda x: not str(x.get("lan", "")).startswith(("zh", "ai-zh")))
        if not entries:
            if summary_error is not None:
                raise VideoReadError(f"{summary_error}；视频没有可用字幕", True) from None
            return item, Evidence("unavailable", "")
        url = subtitle_url(entries[0]["subtitle_url"])
        text = await self._read_stage("下载字幕文件", self._subtitle_text(url))
        if summary_error is not None and len(text.strip()) < 30:
            raise VideoReadError(f"{summary_error}；字幕不足三十字，无法提供有效内容依据", True) from None
        segments = text.segments if isinstance(text, SubtitleText) else []
        sampled, selected = select_subtitles(segments, max_chars)
        return item, Evidence(
            "字幕（开头、中段和结尾的文本片段）",
            sampled if segments else text.strip()[:max_chars],
            str(summary_error) if summary_error is not None else "",
            selected,
            "字幕文本抽样，未读取画面或音频；未列出的片段不在覆盖范围",
            cid,
        )

    async def enrich(self, item: VideoItem, evidence: Evidence, topic: str, max_chars: int) -> Evidence:
        if evidence.cid <= 0:
            return evidence
        resource = video.Video(bvid=item.bvid, credential=self.credential)
        subtitles = await self._read_stage("补充相关字幕列表", resource.get_subtitle(cid=evidence.cid))
        entries = sorted(
            (subtitles or {}).get("subtitles") or [],
            key=lambda r: not str(r.get("lan", "")).startswith(("zh", "ai-zh")),
        )
        if not entries:
            return evidence
        text = await self._read_stage("补充相关字幕文件", self._subtitle_text(subtitle_url(entries[0]["subtitle_url"])))
        rows = text.segments if isinstance(text, SubtitleText) else []
        # 同一轮字幕已经有相关引用时复用；摘要候选才按评论主题补读，不读取画面或音频。
        # 摘要本身较短时完整保留，避免截断后误伤第一轮基于摘要摘录的 evidence_quote。
        prefix = "摘要："
        separator = "\n字幕："
        if "摘要" in evidence.source:
            reserve_for_subtitles = max(200, max_chars // 2)
            max_summary = max(max_chars // 3, max_chars - reserve_for_subtitles - len(prefix) - len(separator))
            summary_budget = min(len(evidence.text), max(0, max_summary))
            # 展示带时间标签的片段时，“字幕：”之后还有一个换行。
            subtitle_budget = max_chars - summary_budget - len(prefix) - len(separator) - 1
        else:
            summary_budget = 0
            subtitle_budget = max_chars
        sampled, selected = select_subtitles(rows, subtitle_budget, topic)
        if not sampled:
            sampled = text.strip()[:subtitle_budget]
        if len(sampled.strip()) < 30:
            return evidence
        combined = (prefix + evidence.text[:summary_budget] + separator if summary_budget else "") + sampled
        return Evidence(
            "AI 摘要与相关字幕" if summary_budget else "相关字幕",
            combined[:max_chars],
            evidence.read_warning,
            selected,
            "字幕按评论主题抽样并覆盖开头、中段、结尾；未读取画面或音频",
            0,
        )

    async def _subtitle_text(self, url: str) -> str:
        chunks = bytearray()
        # 字幕单独使用不含账号 Cookie 的会话；限制响应大小，不跟随重定向。
        async with self.public_http.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > 2 * 1024 * 1024:
                    raise ValueError("字幕文件超过 2 MiB")
        payload = json.loads(chunks)
        rows = []
        for row in payload.get("body", []):
            if not isinstance(row, dict) or not isinstance(row.get("content"), str):
                continue
            try:
                start, end = float(row["from"]), float(row["to"])
            except (KeyError, ValueError, TypeError):
                continue
            if not (0 <= start <= end < 86400):
                continue
            rows.append({"from": start, "to": end, "text": row["content"].strip()})
        return SubtitleText("\n".join(r["text"] for r in rows), rows)

    async def comment_visibility(self, bvid: str, rpid: str, uid: str) -> Visibility:
        """先读不带定位参数的最新评论，再以详情和发布账号对照。访客请求永远去掉 Cookie。"""
        if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid) or not re.fullmatch(r"[1-9][0-9]*", rpid):
            return Visibility.UNKNOWN
        try:
            aid = bvid2aid(bvid)
        except ValueError:
            return Visibility.UNKNOWN

        async def read(*, detail: bool = False, author: bool = False) -> Dict[str, Any]:
            if author and (self.uid != uid or self.credential is None):
                return {}
            http = self.http if author else self.public_http
            if detail:
                url = comment.API["comment"]["sub_reply"]["url"]
                params = {"root": rpid, "pn": 1, "ps": 1}
            else:
                url = "https://api.bilibili.com/x/v2/reply/main"
                params = {"mode": 2, "next": 0, "ps": VISIBILITY_PAGE_SIZE}
            request = http.build_request(
                "GET", url, params={"type": 1, "oid": aid, **params},
                headers={"User-Agent": "Mozilla/5.0", "Referer": f"https://www.bilibili.com/video/{bvid}/"},
                timeout=_visibility_request_timeout.get(),
            )
            request.headers.pop("cookie", None)
            if author:
                httpx.Cookies(self.credential.get_cookies()).set_cookie_header(request)
            try:
                response = await http.send(request, follow_redirects=False)
                response.raise_for_status()
                payload = response.json()
            except (httpx.HTTPError, ValueError):
                return {}
            return payload if isinstance(payload, dict) else {}

        def matches(row: Any) -> bool:
            return (isinstance(row, dict) and str(row.get("rpid")) == rpid
                    and str(row.get("mid")) == uid and str(row.get("oid")) == str(aid))

        def latest(payload: Dict[str, Any]) -> Optional[list]:
            data = payload.get("data")
            if payload.get("code") != 0 or not isinstance(data, dict):
                return None
            cursor, rows = data.get("cursor"), data.get("replies")
            if not isinstance(cursor, dict) or cursor.get("mode") != 2 or not isinstance(rows, list):
                return None
            if any(not isinstance(r, dict) or str(r.get("oid")) != str(aid) for r in rows):
                return None
            return rows

        guest = await read()
        if guest.get("code") == 12002:
            return Visibility.CLOSED
        rows = latest(guest)
        if rows is None:
            return Visibility.UNKNOWN
        if any(matches(r) for r in rows):
            return Visibility.LISTED

        detail = await read(detail=True)
        if detail.get("code") == 12002:
            return Visibility.CLOSED
        if detail.get("code") == 12006:
            own = await read(detail=True, author=True)
            if own.get("code") == 12006:
                return Visibility.MISSING
            if own.get("code") == 0 and isinstance(own.get("data"), dict) and matches(own["data"].get("root")):
                return Visibility.AUTHOR
            return Visibility.UNKNOWN
        if detail.get("code") != 0 or not isinstance(detail.get("data"), dict):
            return Visibility.UNKNOWN
        root = detail["data"].get("root")
        if not matches(root):
            return Visibility.UNKNOWN
        times = [r.get("ctime") for r in rows]
        posted = root.get("ctime")
        if not times or not isinstance(posted, int) or not all(type(t) is int and t > 0 for t in times):
            return Visibility.LOCATED
        if min(times) > posted:
            return Visibility.OLDER
        # 两份列表除目标评论外的次序也必须一致，排除翻页、刷新或其他排序差异。
        # 仅当作者页满页（20 条）时，访客页才可能因顺延补入第 20 条而恰好多出 1 条尾项。
        own_rows = latest(await read(author=True))
        if own_rows and any(matches(r) for r in own_rows):
            other_ids = [r.get("rpid") for r in own_rows if not matches(r)]
            guest_ids = [r.get("rpid") for r in rows]
            if (
                other_ids == guest_ids
                and (not other_ids or all(other_ids))
            ) or (
                len(own_rows) == VISIBILITY_PAGE_SIZE
                and len(other_ids) == VISIBILITY_PAGE_SIZE - 1
                and len(guest_ids) == VISIBILITY_PAGE_SIZE
                and all(other_ids)
                and other_ids == guest_ids[:len(other_ids)]
            ):
                return Visibility.DIFFERENT
        return Visibility.LOCATED

    async def publish_reply(self, message: IncomingReply, text: str, can_send: Callable[[], bool]) -> str:
        item = VideoItem(message.bvid, message.aid, "", "", "", 0)
        return await self.publish(item, text, can_send, root=message.root_rpid, parent=message.source_rpid)

    async def publish(
        self,
        item: VideoItem,
        text: str,
        can_send: Callable[[], bool],
        *,
        root: Optional[int] = None,
        parent: Optional[int] = None,
    ) -> str:
        if (root is None) != (parent is None) or (
            root is not None and (type(root) is not int or type(parent) is not int or root <= 0 or parent <= 0)
        ):
            raise PublishNotSent("回复楼层参数不完整或无效")
        if self.credential is None:
            raise LoginRequired("发布前登录态已清除")
        cookies = self.credential.get_cookies()
        if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
            raise LoginRequired("缺少评论发布凭据")
        # 只复用签名准备，不调用 Api.request 的 WBI 重试循环。
        # _prepare_request 是内部接口，因此固定依赖版本并测试实际签名参数。
        request = Api(**comment.API["comment"]["send"], credential=self.credential)
        data = dict(
            oid=item.aid,
            type=1,
            message=text,
            plat=1,
            gaia_source="main_web",
            statistics=json.dumps({"appId": 100, "platform": 5}),
        )
        if root is not None:
            data.update(root=root, parent=parent)
        request.update_data(**data)
        try:
            with api_transport(self.api_http):
                prepared = await asyncio.wait_for(request._prepare_request(), timeout=30)
        except ResponseCodeException as exc:
            raise PlatformError("准备评论签名", exc.code) from None
        except Exception as exc:
            raise PublishNotSent(f"评论签名准备失败：{type(exc).__name__}") from None
        # 签名准备可能等待网络；最后一次检查必须在准备结束后，紧挨着 POST。
        if not can_send():
            raise PublishNotSent("发布前已暂停或配置发生变化")
        try:
            outgoing = self.http.build_request(
                "POST",
                prepared["url"],
                params=prepared["params"],
                headers={
                    **prepared["headers"],
                    "Origin": "https://www.bilibili.com",
                    "Referer": f"https://www.bilibili.com/video/{item.bvid}",
                },
                data=prepared["data"],
            )
            outgoing.headers.pop("cookie", None)
            httpx.Cookies(prepared["cookies"]).set_cookie_header(outgoing)
            response = await self.http.send(outgoing, follow_redirects=False)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise UnknownPublish("评论请求结果无法确认，需要核对后再继续") from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise UnknownPublish("评论响应格式异常，需要核对后再继续")
        if payload["code"] != 0:
            raise PlatformError("发布评论", payload["code"])
        data = payload.get("data") or {}
        rpid = data.get("rpid") or (data.get("reply") or {}).get("rpid")
        if not str(rpid or "").isdigit() or int(rpid) <= 0:
            raise UnknownPublish("平台返回成功但未给出评论 ID，需要核对后再继续")
        return str(rpid)
