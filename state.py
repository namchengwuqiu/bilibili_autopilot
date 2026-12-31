"""每次 SQLite 操作有独立连接。异步调用者应使用 asyncio.to_thread。"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import hashlib
import json
import sqlite3
import time

from .models import IncomingReply, VideoItem, Visibility, next_local_day, normalized, repeats_framing


RETRY_OUTCOMES = {"read_error", "model_error", "model_timeout", "invalid_decision"}
MAX_FAILURES = 3  # 首次失败之后，最多再检查两次。
RETRY_INTERVAL = 600
VISIBILITY_FIRST_CHECK = 30 * 60
VISIBILITY_FIRST_RETRY = 3600
VISIBILITY_LATER_RETRY = 2 * 3600
VISIBILITY_PROBE_INTERVAL = 6 * 3600
VISIBLE_RESULTS = {Visibility.LISTED.name, Visibility.OLDER.name}
ADVERSE_VISIBILITY = {Visibility.DIFFERENT.name, Visibility.AUTHOR.name, Visibility.MISSING.name}


@dataclass(frozen=True)
class VisibilitySchedule:
    held: Optional[str] = None
    recheck_at: float = 0
    probe: str = ""
    check_at: float = 0

    @property
    def probe_at(self) -> float:
        if self.held is None:
            return 0
        # 离线期间错过核对时，保留常规 24 小时核对窗口，过期后允许重新试发。
        return float(self.held) + (86400 if self.check_at else VISIBILITY_PROBE_INTERVAL)


def like_search_clause(search: str, clause: str) -> "tuple[str, list[str]]":
    """把用户搜索词转成安全的 LIKE 条件片段与参数；空搜索返回空片段。

    clause 为带 ESCAPE 的匹配表达式，其中的 ? 按数量重复填充同一安全词。
    """
    keyword = search.strip()
    if not keyword:
        return "", []
    pattern = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f" AND ({clause})", [f"%{pattern}%"] * clause.count("?")


class StateStore:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self, *, durable: bool = False, timeout: float = 10):
        conn = sqlite3.connect(self.path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        try:
            # 对外发送前的占位和回执需要抵抗断电，统计与浏览记录使用 WAL 的 NORMAL 模式。
            conn.execute("PRAGMA synchronous=FULL" if durable else "PRAGMA synchronous=NORMAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(
        self, now: Optional[float] = None, timezone: str = "Asia/Shanghai", wait_hours: int = 48, wait_limit: int = 24
    ) -> None:
        now = time.time() if now is None else now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect(durable=True) as db:
            db.execute("PRAGMA journal_mode=WAL")
            seed_analyses = not db.execute("SELECT 1 FROM sqlite_master WHERE name='analyses'").fetchone()
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT OR IGNORE INTO meta VALUES ('paused', '1');
                INSERT OR IGNORE INTO meta VALUES ('pause_reason', '首次运行，请先登录并启动');
                INSERT OR IGNORE INTO meta(key,value)
                SELECT 'pause_kind', CASE
                    WHEN (SELECT value FROM meta WHERE key='paused')='0' THEN 'running'
                    WHEN (SELECT value FROM meta WHERE key='pause_reason') LIKE '首次运行%' THEN 'initial'
                    WHEN (SELECT value FROM meta WHERE key='pause_reason')='正在扫码登录' THEN 'login'
                    WHEN (SELECT value FROM meta WHERE key='pause_reason')='已在配置中禁用' THEN 'disabled'
                    WHEN (SELECT value FROM meta WHERE key='pause_reason')='管理员手动暂停' THEN 'manual'
                    ELSE 'error' END;
                CREATE TABLE IF NOT EXISTS browse_decisions (
                    id INTEGER PRIMARY KEY, uid TEXT NOT NULL, ts REAL NOT NULL,
                    should_browse INTEGER NOT NULL, reason TEXT NOT NULL, next_check_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS browse_decisions_account ON browse_decisions(uid,id DESC);
                CREATE TABLE IF NOT EXISTS visits (
                    uid TEXT NOT NULL, bvid TEXT NOT NULL, mode TEXT NOT NULL,
                    ts REAL NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL,
                    PRIMARY KEY (uid, bvid, mode)
                );
                CREATE INDEX IF NOT EXISTS visits_time ON visits(uid, ts);
                CREATE TABLE IF NOT EXISTS attempts (
                    uid TEXT NOT NULL, bvid TEXT NOT NULL, ts REAL NOT NULL,
                    text TEXT NOT NULL, text_hash TEXT NOT NULL,
                    status TEXT NOT NULL, rpid TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (uid, bvid), UNIQUE (uid, text_hash)
                );
                CREATE INDEX IF NOT EXISTS attempts_time ON attempts(uid, ts);
                CREATE TABLE IF NOT EXISTS comment_checks (
                    uid TEXT NOT NULL, bvid TEXT NOT NULL, rpid TEXT NOT NULL, posted REAL NOT NULL,
                    next_at REAL NOT NULL, checked REAL NOT NULL DEFAULT 0,
                    first_result TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(uid,bvid)
                );
                CREATE INDEX IF NOT EXISTS comment_checks_due ON comment_checks(uid,next_at);
                CREATE TABLE IF NOT EXISTS reply_poll (uid TEXT PRIMARY KEY, last_checked REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS reply_inbox (
                    uid TEXT NOT NULL, source_rpid INTEGER NOT NULL, bvid TEXT NOT NULL,
                    root_rpid INTEGER NOT NULL, received_at REAL NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(uid,source_rpid)
                );
                CREATE TABLE IF NOT EXISTS reply_decisions (
                    uid TEXT NOT NULL, source_rpid INTEGER NOT NULL, mode TEXT NOT NULL,
                    ts REAL NOT NULL, outcome TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(uid,source_rpid,mode)
                );
                CREATE TABLE IF NOT EXISTS reply_attempts (
                    uid TEXT NOT NULL, source_rpid INTEGER NOT NULL, bvid TEXT NOT NULL,
                    root_rpid INTEGER NOT NULL, ts REAL NOT NULL, text TEXT NOT NULL,
                    text_hash TEXT NOT NULL, status TEXT NOT NULL, rpid TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(uid,source_rpid), UNIQUE(uid,text_hash)
                );
                CREATE INDEX IF NOT EXISTS reply_attempts_time ON reply_attempts(uid,ts);
                CREATE TABLE IF NOT EXISTS video_shares (
                    uid TEXT NOT NULL, bvid TEXT NOT NULL, group_id TEXT NOT NULL,
                    ts REAL NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '', message_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(uid,bvid,group_id)
                );
                CREATE TABLE IF NOT EXISTS analyses (
                    id INTEGER PRIMARY KEY, uid TEXT NOT NULL, kind TEXT NOT NULL,
                    item_id TEXT NOT NULL, mode TEXT NOT NULL, ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS analyses_account_time ON analyses(uid,kind,ts);
                CREATE TABLE IF NOT EXISTS live_watches (
                    id INTEGER PRIMARY KEY, uid TEXT NOT NULL, room_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '', started_at REAL NOT NULL,
                    updated_at REAL NOT NULL, ended_at REAL NOT NULL DEFAULT 0,
                    end_kind TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS live_watches_room ON live_watches(uid, room_id, id DESC);
                CREATE TABLE IF NOT EXISTS read_recovery (
                    uid TEXT NOT NULL, stage TEXT NOT NULL, failures INTEGER NOT NULL,
                    retry_at REAL NOT NULL, reason TEXT NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY(uid,stage)
                );
                CREATE TABLE IF NOT EXISTS evidence_cache (
                    uid TEXT NOT NULL, bvid TEXT NOT NULL, expires_at REAL NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(uid,bvid)
                );
                CREATE TABLE IF NOT EXISTS model_calls (
                    id INTEGER PRIMARY KEY, uid TEXT NOT NULL, stage TEXT NOT NULL, ts REAL NOT NULL,
                    elapsed REAL NOT NULL, outcome TEXT NOT NULL, usage TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS model_calls_account_time ON model_calls(uid, ts);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(browse_decisions)")}
            if "selected_bvids" not in columns:
                db.execute("ALTER TABLE browse_decisions ADD COLUMN selected_bvids TEXT NOT NULL DEFAULT '[]'")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(video_shares)")}
            for column, declaration in (
                ("card_sent", "INTEGER NOT NULL DEFAULT 0"),
                ("card_message_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in columns:
                    db.execute(f"ALTER TABLE video_shares ADD COLUMN {column} {declaration}")
            for table in ("visits", "reply_decisions"):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, declaration in (
                    ("updated_at", "REAL NOT NULL DEFAULT 0"),
                    ("failures", "INTEGER NOT NULL DEFAULT 0"),
                    ("retry_at", "REAL NOT NULL DEFAULT 0"),
                ):
                    if column not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
                if "updated_at" not in columns:
                    db.execute(f"UPDATE {table} SET updated_at=ts")
                    # 旧记录只有首次时间；能从发送意图确认的后续时间才补入。
                    if table == "visits":
                        db.execute(
                            "UPDATE visits SET updated_at=max(ts,coalesce((SELECT a.ts FROM attempts a "
                            "WHERE a.uid=visits.uid AND a.bvid=visits.bvid AND visits.mode='publish'),ts))"
                        )
                    else:
                        db.execute(
                            "UPDATE reply_decisions SET updated_at=max(ts,coalesce((SELECT a.ts FROM reply_attempts a "
                            "WHERE a.uid=reply_decisions.uid AND a.source_rpid=reply_decisions.source_rpid "
                            "AND reply_decisions.mode='publish'),ts))"
                        )
                    db.execute(
                        f"UPDATE {table} SET failures=1 "
                        "WHERE outcome IN ('read_error','model_error','model_timeout','invalid_decision')"
                    )
                    retry_filter = "outcome IN ('model_error','model_timeout','invalid_decision')"
                    if table == "visits":
                        retry_filter += (
                            " OR (outcome='read_error' AND (detail LIKE '%-504%' "
                            "OR detail LIKE '%超时%' OR detail LIKE '%网络连接失败%'))"
                        )
                    db.execute(f"UPDATE {table} SET retry_at=updated_at+? WHERE {retry_filter}", (RETRY_INTERVAL,))
            columns = {row["name"] for row in db.execute("PRAGMA table_info(visits)")}
            if "expires_at" not in columns:
                db.execute("ALTER TABLE visits ADD COLUMN expires_at REAL NOT NULL DEFAULT 0")
            # 只迁移从未产生发送意图的旧额度阻塞记录。缺少元数据时，到期后等再次推荐重评。
            rows = db.execute(
                "SELECT v.* FROM visits v WHERE v.mode='publish' AND v.outcome='blocked' "
                "AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.uid=v.uid AND a.bvid=v.bvid)"
            ).fetchall()
            for row in rows:
                try:
                    detail = json.loads(row["detail"])
                except (ValueError, TypeError):
                    detail = {"reason": row["detail"]}
                if not isinstance(detail, dict):
                    continue
                if detail.get("block_reason", detail.get("reason")) != "daily_limit":
                    continue
                expiry = row["updated_at"] + wait_hours * 3600 if isinstance(detail.get("video"), dict) else 0
                db.execute(
                    "UPDATE visits SET outcome='quota_wait',retry_at=?,expires_at=? WHERE uid=? AND bvid=? AND mode='publish'",
                    (next_local_day(row["updated_at"], timezone), expiry, row["uid"], row["bvid"]),
                )
            rows = db.execute(
                "SELECT uid,bvid,ts,detail FROM visits WHERE mode='publish' "
                "AND outcome IN ('quota_wait','deferred') AND expires_at=0"
            ).fetchall()
            for row in rows:
                try:
                    detail = json.loads(row["detail"])
                except (ValueError, TypeError):
                    continue
                if isinstance(detail, dict) and isinstance(detail.get("video"), dict):
                    db.execute(
                        "UPDATE visits SET expires_at=? WHERE uid=? AND bvid=? AND mode='publish'",
                        (row["ts"] + wait_hours * 3600, row["uid"], row["bvid"]),
                    )
            for row in db.execute(
                "SELECT DISTINCT uid FROM visits WHERE mode='publish' AND outcome IN ('quota_wait','deferred')"
            ).fetchall():
                self._trim_waits(db, row["uid"], now, wait_limit)
            # 旧版容量淘汰也写成 expired；只有时间戳能明确证明未到期时才更正文案。
            db.execute("UPDATE visits SET outcome='evicted' WHERE mode='publish' AND outcome='expired' "
                       "AND updated_at>0 AND expires_at>updated_at")
            if seed_analyses:
                db.execute("INSERT INTO analyses(uid,kind,item_id,mode,ts) SELECT uid,'video',bvid,mode,ts FROM visits")
                db.execute(
                    "INSERT INTO analyses(uid,kind,item_id,mode,ts) "
                    "SELECT uid,'reply',cast(source_rpid AS TEXT),mode,ts FROM reply_decisions"
                )
            db.execute("CREATE INDEX IF NOT EXISTS visits_updated ON visits(uid,updated_at)")
            db.execute("CREATE INDEX IF NOT EXISTS visits_lookup ON visits(uid,mode,outcome,retry_at)")
            db.execute("CREATE INDEX IF NOT EXISTS attempts_status ON attempts(uid,status)")
            db.execute("CREATE INDEX IF NOT EXISTS reply_attempts_status ON reply_attempts(uid,status)")
            db.execute("CREATE INDEX IF NOT EXISTS reply_attempts_thread ON reply_attempts(uid,root_rpid)")
            db.execute("CREATE INDEX IF NOT EXISTS evidence_cache_expires ON evidence_cache(expires_at)")
            db.execute("CREATE INDEX IF NOT EXISTS video_shares_account_time ON video_shares(uid,ts)")
            db.execute("CREATE INDEX IF NOT EXISTS comment_checks_checked ON comment_checks(uid,checked)")
            # 请求发出前已落盘；进程中断后无法知道平台是否接收，绝不重试该视频。
            db.execute("UPDATE attempts SET status='unknown' WHERE status='pending'")
            db.execute("UPDATE reply_attempts SET status='unknown' WHERE status='pending'")
            # 旧版把未发送的模型超时记录为终态失败；允许后续检查重新判断。
            db.execute(
                "UPDATE reply_decisions SET outcome='model_timeout' "
                "WHERE outcome='model_error' AND reason='模型调用失败：TimeoutError'"
            )
            self._recover_interrupted(db, now)
            db.execute(
                "UPDATE video_shares SET status='unknown',detail=CASE WHEN card_sent=1 "
                "THEN '进程中断，卡片已发送，分享感想结果待核对；不会自动重发' "
                "ELSE '进程中断，群分享结果待核对；不会自动重发' END WHERE status='pending'"
            )
        self.path.chmod(0o600)

    def _recover_interrupted(self, db: sqlite3.Connection, now: float) -> None:
        # reading 已计入分析额度；中断计一次失败，不因反复重载重置重查上限。
        for table, attempts, key, outcome, field in (
            ("visits", "attempts", "bvid", "read_error", "detail"),
            ("reply_decisions", "reply_attempts", "source_rpid", "model_error", "reason"),
        ):
            rows = db.execute(
                f"SELECT d.* FROM {table} d WHERE d.outcome='reading' "
                f"AND NOT EXISTS(SELECT 1 FROM {attempts} a WHERE a.uid=d.uid AND a.{key}=d.{key})"
            ).fetchall()
            for row in rows:
                failures = row["failures"] + 1
                retry_at = now + RETRY_INTERVAL * failures if failures < MAX_FAILURES else 0
                reason = "上次分析因任务或进程中断未完成，尚未尝试发送"
                if table == "visits":
                    try:
                        detail = json.loads(row["detail"])
                    except (ValueError, TypeError):
                        detail = {}
                    if not isinstance(detail, dict):
                        detail = {}
                    detail["reason"] = reason
                    reason = json.dumps(detail, ensure_ascii=False)
                db.execute(
                    f"UPDATE {table} SET outcome=?,{field}=?,updated_at=?,failures=?,retry_at=? "
                    f"WHERE uid=? AND {key}=? AND mode=?",
                    (outcome, reason, now, failures, retry_at, row["uid"], row[key], row["mode"]),
                )

    def set_pause(self, paused: bool, reason: str, kind: str = "error") -> None:
        with self.connect(durable=True) as db:
            db.executemany(
                "INSERT OR REPLACE INTO meta VALUES (?, ?)",
                [
                    ("paused", "1" if paused else "0"),
                    ("pause_reason", reason[:500]),
                    ("pause_kind", kind if paused else "running"),
                ],
            )

    def reserve_share(self, uid: str, bvid: str, group_id: str, ts: float, title: str) -> bool:
        with self.connect(durable=True) as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM attempts WHERE uid=? AND bvid=? AND status='sent' AND rpid!=''", (uid, bvid)
            ).fetchone():
                return False
            cursor = db.execute(
                "INSERT OR IGNORE INTO video_shares(uid,bvid,group_id,ts,title,status) VALUES (?,?,?,?,?,'pending')",
                (uid, bvid, group_id, ts, title[:300]),
            )
            return cursor.rowcount == 1

    def finish_share(self, uid: str, bvid: str, group_id: str, status: str, detail: str, message_id: str = "") -> None:
        with self.connect(durable=True) as db:
            db.execute(
                "UPDATE video_shares SET status=?,detail=?,message_id=? WHERE uid=? AND bvid=? AND group_id=?",
                (status, detail[:500], message_id, uid, bvid, group_id),
            )

    def latest_share(self, uid: str) -> Optional[Dict[str, Any]]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM video_shares WHERE uid=? ORDER BY ts DESC LIMIT 1", (uid,)).fetchone()
            return dict(row) if row else None

    def mark_share_card_sent(self, uid: str, bvid: str, group_id: str, message_id: str) -> None:
        """卡片确认后立即落盘，第二条消息中断也保留已成功的第一步。"""
        with self.connect(durable=True) as db:
            db.execute(
                "UPDATE video_shares SET card_sent=1,card_message_id=?,message_id=?,"
                "detail='卡片已发送，等待发送分享感想' WHERE uid=? AND bvid=? AND group_id=? AND status='pending'",
                (message_id, message_id, uid, bvid, group_id),
            )

    def share_context(self, uid: str, bvid: str) -> Dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT a.text,v.detail FROM attempts a LEFT JOIN visits v "
                "ON v.uid=a.uid AND v.bvid=a.bvid AND v.mode='publish' "
                "WHERE a.uid=? AND a.bvid=? AND a.status='sent' AND a.rpid!=''",
                (uid, bvid),
            ).fetchone()
            if row is None:
                raise ValueError("没有已提交成功的评论，不能生成群分享")
            detail = json.loads(row["detail"]) if row["detail"] else {}
            recent = db.execute(
                "SELECT detail FROM video_shares WHERE uid=? AND status='sent' ORDER BY ts DESC LIMIT 20", (uid,)
            ).fetchall()
            recent_texts = list(
                dict.fromkeys(
                    r["detail"].removeprefix("分享文案：") for r in recent if r["detail"].startswith("分享文案：")
                )
            )[:4]
            cached = db.execute(
                "SELECT payload FROM evidence_cache WHERE uid=? AND bvid=? AND expires_at>?", (uid, bvid, time.time())
            ).fetchone()
            return {
                "my_comment": row["text"],
                "reason": detail.get("reason", ""),
                "content_evidence": json.loads(cached["payload"]) if cached else detail.get("evidence_quote", ""),
                "recent_shares": recent_texts,
            }

    def control(self) -> Dict[str, str]:
        with self.connect() as db:
            return {row["key"]: row["value"] for row in db.execute("SELECT key, value FROM meta")}

    def set_meta(self, key: str, value: str) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    def live_watch_start(self, uid: str, room_id: str, title: str, ts: float) -> None:
        with self.connect(durable=True) as db, db:
            db.execute(
                "INSERT INTO live_watches (uid, room_id, title, started_at, updated_at) VALUES (?,?,?,?,?)",
                (uid, room_id, title, ts, ts),
            )

    def live_watch_sample(self, uid: str, room_id: str, ts: float, note: str, title: str = "") -> None:
        """更新该账号此房间仍在进行中的最近一次围观；没有进行中的会话时保持不变。"""
        with self.connect() as db, db:
            db.execute(
                "UPDATE live_watches SET updated_at=?, note=?, title=CASE WHEN ?<>'' THEN ? ELSE title END "
                "WHERE id=(SELECT id FROM live_watches WHERE uid=? AND room_id=? AND ended_at=0 ORDER BY id DESC LIMIT 1)",
                (ts, note[:300], title, title, uid, room_id),
            )

    def live_watch_end(self, uid: str, room_id: str, ended_at: float, end_kind: str, reason: str = "") -> None:
        with self.connect() as db, db:
            db.execute(
                "UPDATE live_watches SET ended_at=?, end_kind=?, reason=? "
                "WHERE id=(SELECT id FROM live_watches WHERE uid=? AND room_id=? AND ended_at=0 ORDER BY id DESC LIMIT 1)",
                (ended_at, end_kind, reason[:200], uid, room_id),
            )

    def live_watch_summary(self, uid: str, search: str = "", page: int = 1) -> Dict[str, Any]:
        """按房间聚合围观历史：一个房间一行，附该房间最近若干次会话明细。"""
        if type(page) is not int or page < 1 or not isinstance(search, str) or len(search) > 200:
            raise ValueError("搜索内容或页码无效")
        where, args = "uid=?", [uid]
        clause, extra_args = like_search_clause(search, "title LIKE ? ESCAPE '\\' OR room_id LIKE ? ESCAPE '\\'")
        where += clause
        args += extra_args
        with self.connect() as db:
            total = db.execute(f"SELECT count(DISTINCT room_id) FROM live_watches WHERE {where}", args).fetchone()[0]
            pages = max(1, (total + 19) // 20)
            page = min(page, pages)
            rooms = db.execute(
                f"SELECT room_id, max(title) AS title, count(*) AS sessions, min(started_at) AS first_start, "
                f"max(started_at) AS last_start FROM live_watches WHERE {where} "
                f"GROUP BY room_id ORDER BY last_start DESC LIMIT 20 OFFSET ?",
                args + [(page - 1) * 20],
            ).fetchall()
            result = []
            for room in rooms:
                sessions = [
                    dict(row) for row in db.execute(
                        "SELECT title, started_at, updated_at, ended_at, end_kind, reason, note "
                        "FROM live_watches WHERE uid=? AND room_id=? ORDER BY id DESC LIMIT 50",
                        (uid, room["room_id"]),
                    ).fetchall()
                ]
                result.append({
                    "room_id": room["room_id"], "title": room["title"], "sessions": room["sessions"],
                    "first_start": room["first_start"], "last_start": room["last_start"],
                    "session_rows": sessions,
                })
        return {"rows": result, "pagination": {"page": page, "pages": pages, "total": total}}

    def visit(
        self, uid: str, bvid: str, mode: str, ts: float, outcome: str, detail: str, retryable: Optional[bool] = None
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT failures FROM visits WHERE uid=? AND bvid=? AND mode=?", (uid, bvid, mode)
            ).fetchone()
            failures = previous["failures"] if previous else 0
            if outcome in RETRY_OUTCOMES:
                failures += 1
            if retryable is None:
                retryable = outcome in RETRY_OUTCOMES
            retry_at = ts + RETRY_INTERVAL * max(1, failures) if retryable and failures < MAX_FAILURES else 0
            db.execute(
                "INSERT INTO visits(uid,bvid,mode,ts,outcome,detail,updated_at,failures,retry_at) VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(uid,bvid,mode) DO UPDATE SET outcome=excluded.outcome,detail=excluded.detail,"
                "updated_at=excluded.updated_at,failures=excluded.failures,retry_at=excluded.retry_at",
                (uid, bvid, mode, ts, outcome, detail, ts, failures, retry_at),
            )
            if outcome == "reading" or previous is None:
                db.execute(
                    "INSERT INTO analyses(uid,kind,item_id,mode,ts) VALUES (?,'video',?,?,?)", (uid, bvid, mode, ts)
                )

    @staticmethod
    def _visit_row_seen(row: Any, include_deferred: bool, check_deadline: bool, now: float) -> bool:
        if row["outcome"] == "quota_wait":
            return (include_deferred and row["expires_at"] > 0) or row["retry_at"] > now or (
                row["expires_at"] > 0 and row["expires_at"] <= now
            )
        if row["outcome"] == "blocked" and row["detail"] == "cooldown":
            return include_deferred and row["retry_at"] > now
        if row["outcome"] == "deferred":
            return include_deferred or (
                check_deadline and (row["retry_at"] > now or (row["expires_at"] > 0 and row["expires_at"] <= now))
            )
        return not (
            row["outcome"] in RETRY_OUTCOMES and row["failures"] < MAX_FAILURES and 0 < row["retry_at"] <= now
        )

    def seen(self, uid: str, bvid: str, mode: str, include_deferred: bool = False, now: Optional[float] = None) -> bool:
        check_deadline = now is not None
        now = time.time() if now is None else now
        with self.connect() as db:
            if db.execute("SELECT 1 FROM attempts WHERE uid=? AND bvid=?", (uid, bvid)).fetchone():
                return True
            row = db.execute("SELECT * FROM visits WHERE uid=? AND bvid=? AND mode=?", (uid, bvid, mode)).fetchone()
            if row is None:
                return False
            return self._visit_row_seen(row, include_deferred, check_deadline, now)

    def unseen_bvids(
        self, uid: str, bvids: List[str], mode: str, include_deferred: bool = False, now: Optional[float] = None
    ) -> set[str]:
        """单次连接批量筛选未处理或已到重查时间的 BV 号，避免逐条开关连接。"""
        unique = list(dict.fromkeys(bvids))
        if not unique:
            return set()
        check_deadline = now is not None
        now = time.time() if now is None else now
        placeholders = ",".join("?" for _ in unique)
        with self.connect() as db:
            attempted = {
                row[0]
                for row in db.execute(
                    f"SELECT bvid FROM attempts WHERE uid=? AND bvid IN ({placeholders})",
                    (uid, *unique),
                )
            }
            remaining = [bvid for bvid in unique if bvid not in attempted]
            if not remaining:
                return set()
            placeholders = ",".join("?" for _ in remaining)
            visit_rows = {
                row["bvid"]: row
                for row in db.execute(
                    f"SELECT * FROM visits WHERE uid=? AND mode=? AND bvid IN ({placeholders})",
                    (uid, mode, *remaining),
                )
            }
        return {
            bvid
            for bvid in remaining
            if bvid not in visit_rows or not self._visit_row_seen(visit_rows[bvid], include_deferred, check_deadline, now)
        }

    def retry_videos(
        self, uid: str, mode: str, now: float, eligible: Optional[Callable[[VideoItem], bool]] = None
    ) -> List[VideoItem]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT v.detail FROM visits v WHERE v.uid=? AND v.mode=? "
                "AND v.outcome IN ('read_error','model_error','model_timeout','invalid_decision') "
                "AND v.failures<? AND v.retry_at>0 AND v.retry_at<=? "
                "AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.uid=v.uid AND a.bvid=v.bvid) "
                "ORDER BY v.retry_at",
                (uid, mode, MAX_FAILURES, now),
            )
            result = []
            for row in rows:
                detail = json.loads(row["detail"]) if row["detail"].startswith("{") else {}
                # 旧版未保存视频元数据，只能等待该视频再次被推荐。
                if isinstance(detail, dict) and "video" in detail:
                    item = VideoItem(**detail["video"])
                    if eligible is not None and not eligible(item):
                        continue
                    result.append(item)
                    if len(result) == 3:
                        break
            return result

    @staticmethod
    def _candidate_score(row: Dict[str, Any], now: float) -> float:
        """兴趣为主，兼顾新鲜度及等待机会；不保证任何候选一定发送。"""
        try:
            fields = json.loads(row["detail"])
        except (ValueError, TypeError):
            fields = {}
        interest = fields.get("interest", 0) if isinstance(fields, dict) else 0
        interest = float(interest) if type(interest) in (int, float) and 0 <= interest <= 1 else 0
        hours = max(0, now - row["ts"]) / 3600
        return interest * .75 + .15 / (1 + hours / 24) + .10 * min(hours / 12, 1)

    def candidates(
        self, uid: str, eligible: Optional[Callable[[VideoItem], bool]] = None,
        now: Optional[float] = None, limit: int = 24, *, ready_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """只读取从未产生发送意图的候选；清理到期、已屏蔽项后择优排序。"""
        check_deadline = now is not None
        now = time.time() if now is None else now
        with self.connect() as db:
            rows = db.execute(
                "SELECT v.* FROM visits v WHERE v.uid=? AND v.mode='publish' "
                "AND v.outcome IN ('deferred','quota_wait') AND NOT EXISTS "
                "(SELECT 1 FROM attempts a WHERE a.uid=v.uid AND a.bvid=v.bvid)", (uid,),
            ).fetchall()
            result = []
            for raw in rows:
                row = dict(raw)
                if check_deadline and row["expires_at"] and row["expires_at"] <= now:
                    db.execute("UPDATE visits SET outcome='expired',updated_at=? WHERE uid=? AND bvid=? AND mode='publish'",
                               (now, uid, row["bvid"]))
                    continue
                try:
                    fields = json.loads(row["detail"])
                    item = VideoItem(**fields["video"])
                except (ValueError, TypeError, KeyError):
                    continue
                if eligible is not None and not eligible(item):
                    db.execute("UPDATE visits SET outcome='cancelled',updated_at=? WHERE uid=? AND bvid=? AND mode='publish'",
                               (now, uid, row["bvid"]))
                    continue
                if ready_only and check_deadline and row["retry_at"] > now:
                    continue
                row.update(item=item, fields=fields)
                result.append(row)
            result.sort(key=lambda row: (self._candidate_score(row, now), -row["ts"], row["bvid"]), reverse=True)
            return result[:limit]

    def deferred_videos(
        self, uid: str, eligible: Optional[Callable[[VideoItem], bool]] = None,
        now: Optional[float] = None, limit: int = 24,
    ) -> List[VideoItem]:
        return [row["item"] for row in self.candidates(uid, eligible, now, limit)]

    def record_candidate_selection(self, uid: str, candidates: List[Dict[str, Any]], selected: str,
                                   reason: str, now: float, next_check: float) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("candidate_check:" + uid, str(next_check)))
            for row in candidates:
                fields = dict(row["fields"])
                fields.update(selection_reason=reason, selection_time=now,
                              selected=row["bvid"] == selected)
                # 选择未命中不是浏览，不更新排序时间、兴趣或分析计数。
                db.execute("UPDATE visits SET detail=? WHERE uid=? AND bvid=? AND mode='publish' "
                           "AND outcome IN ('deferred','quota_wait')",
                           (json.dumps(fields, ensure_ascii=False), uid, row["bvid"]))

    def wait_video(
        self,
        uid: str,
        item: VideoItem,
        now: float,
        detail: str,
        retry_at: float,
        hours: int,
        limit: int,
        outcome: str = "quota_wait",
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT failures FROM visits WHERE uid=? AND bvid=? AND mode='publish'", (uid, item.bvid)
            ).fetchone()
            failures = previous["failures"] if previous else 0
            db.execute(
                "INSERT INTO visits(uid,bvid,mode,ts,outcome,detail,updated_at,failures,retry_at,expires_at) "
                "VALUES (?,?,'publish',?,?,?,?,?,?,?) "
                "ON CONFLICT(uid,bvid,mode) DO UPDATE SET outcome=excluded.outcome,detail=excluded.detail,"
                "updated_at=excluded.updated_at,failures=excluded.failures,retry_at=excluded.retry_at,"
                "expires_at=CASE WHEN visits.expires_at>0 THEN visits.expires_at ELSE visits.ts+? END",
                (uid, item.bvid, now, outcome, detail, now, failures, retry_at, now + hours * 3600, hours * 3600),
            )
            if previous is None:
                db.execute(
                    "INSERT INTO analyses(uid,kind,item_id,mode,ts) VALUES (?,'video',?,'publish',?)",
                    (uid, item.bvid, now),
                )
            self._trim_waits(db, uid, now, limit)

    @classmethod
    def _trim_waits(cls, db: sqlite3.Connection, uid: str, now: float, limit: int) -> None:
        db.execute("UPDATE visits SET outcome='expired',updated_at=? WHERE uid=? AND mode='publish' "
                   "AND outcome IN ('quota_wait','deferred') AND expires_at>0 AND expires_at<=?", (now, uid, now))
        rows = db.execute("SELECT * FROM visits WHERE uid=? AND mode='publish' "
                          "AND outcome IN ('quota_wait','deferred')", (uid,)).fetchall()
        ranked = sorted(rows, key=lambda row: (cls._candidate_score(row, now), -row["ts"], row["bvid"]), reverse=True)
        for row in ranked[limit:]:
            db.execute("UPDATE visits SET outcome='evicted',updated_at=? WHERE uid=? AND bvid=? AND mode='publish'",
                       (now, uid, row["bvid"]))

    def postpone_waits(self, uid: str, until: float) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE visits SET retry_at=max(retry_at,?) WHERE uid=? AND mode='publish' "
                "AND outcome IN ('quota_wait','deferred')",
                (until, uid),
            )

    def read_wait(self, uid: str, stage: str) -> Optional[Dict[str, Any]]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM read_recovery WHERE uid=? AND stage=?", (uid, stage)).fetchone()
            return dict(row) if row else None

    def read_failed(self, uid: str, stage: str, now: float, reason: str, base: int) -> Dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT failures FROM read_recovery WHERE uid=? AND stage=?", (uid, stage)).fetchone()
            failures = row["failures"] + 1 if row else 1
            delay = base * 2 ** (failures - 1) if failures <= 4 else 3600
            db.execute(
                "INSERT OR REPLACE INTO read_recovery VALUES (?,?,?,?,?,?)",
                (uid, stage, failures, now + delay, reason[:500], now),
            )
            return {"failures": failures, "retry_at": now + delay, "reason": reason, "stage": stage}

    def read_succeeded(self, uid: str, stage: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM read_recovery WHERE uid=? AND stage=?", (uid, stage))

    def recoveries(self, uid: str) -> List[Dict[str, Any]]:
        with self.connect() as db:
            return [
                dict(row) for row in db.execute("SELECT * FROM read_recovery WHERE uid=? ORDER BY retry_at", (uid,))
            ]

    def cache_evidence(self, uid: str, bvid: str, payload: Dict[str, Any], now: float, days: int) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM evidence_cache WHERE expires_at<=?", (now,))
            db.execute(
                "INSERT OR REPLACE INTO evidence_cache VALUES (?,?,?,?)",
                (uid, bvid, now + days * 86400, json.dumps(payload, ensure_ascii=False)),
            )

    def content_context(self, uid: str, bvid: str, now: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("DELETE FROM evidence_cache WHERE expires_at<=?", (now,))
            row = db.execute("SELECT payload FROM evidence_cache WHERE uid=? AND bvid=?", (uid, bvid)).fetchone()
            return json.loads(row["payload"]) if row else {}

    def clean_evidence(self, now: float) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM evidence_cache WHERE expires_at<=?", (now,))

    def prune_logs(self, now: float, retention_days: int = 30, *, decision_retention_days: int = 0) -> None:
        """定期清理调用统计；仅在指定保留天数时清理自主决定。"""
        with self.connect() as db:
            if 0 < retention_days < now / 86400:
                db.execute("DELETE FROM model_calls WHERE ts<?", (now - retention_days * 86400,))
            if 0 < decision_retention_days < now / 86400:
                db.execute(
                    "DELETE FROM browse_decisions WHERE ts<? AND id NOT IN "
                    "(SELECT max(id) FROM browse_decisions GROUP BY uid)",
                    (now - decision_retention_days * 86400,),
                )
            db.execute("PRAGMA optimize")

    def model_call(
        self, uid: str, stage: str, now: float, elapsed: float, outcome: str, usage: Optional[Dict[str, Any]] = None
    ) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO model_calls(uid,stage,ts,elapsed,outcome,usage) VALUES (?,?,?,?,?,?)",
                (uid, stage, now, elapsed, outcome, json.dumps(usage or {}, ensure_ascii=False)),
            )

    def model_usage(self, uid: str, since: float) -> Dict[str, Any]:
        with self.connect() as db:
            rows = db.execute("SELECT elapsed,usage FROM model_calls WHERE uid=? AND ts>=?", (uid, since)).fetchall()
            return {
                "calls": len(rows),
                "elapsed_seconds": round(sum(r["elapsed"] for r in rows), 3),
                "reported_usage": [json.loads(r["usage"]) for r in rows if r["usage"] != "{}"],
            }

    @staticmethod
    def _daily_model_usage(db: sqlite3.Connection, uid: str, now: float, timezone: str) -> List[Dict[str, Any]]:
        zone = ZoneInfo(timezone)
        today = datetime.fromtimestamp(now, zone).date()
        days = [today - timedelta(days=offset) for offset in range(7)]
        metrics = ("prompt_tokens", "completion_tokens", "total_tokens")
        report = {
            day: {"day": day.isoformat(), "calls": 0, "reported_calls": 0, "elapsed_seconds": 0.0,
                  **dict.fromkeys(metrics)}
            for day in days
        }
        start = datetime(days[-1].year, days[-1].month, days[-1].day, tzinfo=zone).timestamp()
        for row in db.execute(
            "SELECT ts, elapsed, "
            "json_extract(usage, '$.prompt_tokens') AS pt, "
            "json_extract(usage, '$.completion_tokens') AS ct, "
            "json_extract(usage, '$.total_tokens') AS tt "
            "FROM model_calls WHERE uid=? AND ts>=? AND ts<=?",
            (uid, start, now),
        ):
            daily = report[datetime.fromtimestamp(row["ts"], zone).date()]
            daily["calls"] += 1
            daily["elapsed_seconds"] += row["elapsed"]
            reported = False
            for metric, tokens in zip(metrics, (row["pt"], row["ct"], row["tt"])):
                if type(tokens) in (int, float) and 0 <= tokens < float("inf"):
                    daily[metric] = (daily[metric] or 0) + int(tokens)
                    reported = True
            daily["reported_calls"] += int(reported)
        for daily in report.values():
            daily["elapsed_seconds"] = round(daily["elapsed_seconds"], 3)
        return list(report.values())

    def daily_model_usage(self, uid: str, now: float, timezone: str) -> List[Dict[str, Any]]:
        """汇总当前账号含今天在内的七个自然日，保留未上报用量的调用。"""
        with self.connect() as db:
            return self._daily_model_usage(db, uid, now, timezone)

    def _stats(self, db: sqlite3.Connection, uid: str, day_start: float) -> Dict[str, Any]:
        views = db.execute(
            "SELECT count(*) FROM analyses WHERE uid=? AND kind='video' AND ts>=?", (uid, day_start)
        ).fetchone()[0]
        attempts = db.execute("SELECT count(*) FROM attempts WHERE uid=? AND ts>=?", (uid, day_start)).fetchone()[0]
        unresolved = [
            r[0]
            for r in db.execute("SELECT bvid FROM attempts WHERE uid=? AND status IN ('pending','unknown')", (uid,))
        ]
        last = db.execute("SELECT coalesce(max(ts),0) FROM attempts WHERE uid=?", (uid,)).fetchone()[0]
        unresolved += [
            r[0]
            for r in db.execute(
                "SELECT bvid FROM reply_attempts WHERE uid=? AND status IN ('pending','unknown')", (uid,)
            )
        ]
        reply_attempts = db.execute(
            "SELECT count(*) FROM reply_attempts WHERE uid=? AND ts>=?", (uid, day_start)
        ).fetchone()[0]
        reply_analyses = db.execute(
            "SELECT count(*) FROM analyses WHERE uid=? AND kind='reply' AND ts>=?", (uid, day_start)
        ).fetchone()[0]
        reply_last = db.execute("SELECT coalesce(max(ts),0) FROM reply_attempts WHERE uid=?", (uid,)).fetchone()[0]
        schedule = self._visibility_schedule(db, uid)
        return {
            "views": views,
            "attempts": attempts,
            "unresolved": sorted(set(unresolved)),
            "visibility_hold": schedule.held is not None,
            "visibility_recheck_at": schedule.recheck_at,
            "visibility_probe_at": schedule.probe_at,
            "visibility_probe_check_at": schedule.check_at,
            "last_attempt": max(last, reply_last),
            "reply_attempts": reply_attempts,
            "reply_analyses": reply_analyses,
        }

    def stats(self, uid: str, day_start: float) -> Dict[str, Any]:
        with self.connect() as db:
            return self._stats(db, uid, day_start)

    def own_comments(self, uid: str) -> Dict[str, Dict[str, Any]]:
        with self.connect() as db:
            roots = db.execute(
                "SELECT bvid,rpid,text FROM attempts WHERE uid=? AND status='sent' AND rpid!=''", (uid,)
            ).fetchall()
            own = {
                r["rpid"]: {"bvid": r["bvid"], "root_rpid": int(r["rpid"]), "root_text": r["text"], "text": r["text"]}
                for r in roots
                if r["rpid"].isdigit() and int(r["rpid"]) > 0
            }
            replies = db.execute(
                "SELECT bvid,root_rpid,rpid,text FROM reply_attempts WHERE uid=? AND status='sent' AND rpid!=''", (uid,)
            )
            for row in replies:
                root = own.get(str(row["root_rpid"]))
                if root and row["rpid"].isdigit() and int(row["rpid"]) > 0:
                    own[row["rpid"]] = {
                        "bvid": row["bvid"],
                        "root_rpid": row["root_rpid"],
                        "root_text": root["root_text"],
                        "text": row["text"],
                    }
            return own

    def last_reply_check(self, uid: str) -> float:
        with self.connect() as db:
            row = db.execute("SELECT last_checked FROM reply_poll WHERE uid=?", (uid,)).fetchone()
            return row[0] if row else 0

    def set_reply_check(self, uid: str, now: float) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO reply_poll VALUES (?,?)", (uid, now))

    def receive_replies(self, uid: str, messages: List[IncomingReply]) -> None:
        with self.connect() as db:
            db.executemany(
                "INSERT OR IGNORE INTO reply_inbox VALUES (?,?,?,?,?,?)",
                [
                    (uid, m.source_rpid, m.bvid, m.root_rpid, m.received_at, json.dumps(asdict(m), ensure_ascii=False))
                    for m in messages
                ],
            )

    def pending_replies(self, uid: str, mode: str, since: float, now: Optional[float] = None) -> List[IncomingReply]:
        now = time.time() if now is None else now
        with self.connect() as db:
            rows = db.execute(
                "SELECT i.payload FROM reply_inbox i WHERE i.uid=? AND i.received_at>=? "
                "AND NOT EXISTS(SELECT 1 FROM reply_decisions d WHERE d.uid=i.uid AND d.source_rpid=i.source_rpid AND d.mode=? "
                "AND NOT (d.outcome IN ('model_timeout','model_error','invalid_decision') AND d.failures<? "
                "AND d.retry_at>0 AND d.retry_at<=?) AND NOT (d.outcome='blocked' AND d.reason='cooldown')) "
                "AND NOT EXISTS(SELECT 1 FROM reply_attempts a WHERE a.uid=i.uid AND a.source_rpid=i.source_rpid) "
                "ORDER BY i.received_at,i.source_rpid LIMIT 3",
                (uid, since, mode, MAX_FAILURES, now),
            )
            return [IncomingReply(**json.loads(r[0])) for r in rows]

    def decide_reply(
        self, uid: str, source_rpid: int, mode: str, ts: float, outcome: str, text: str = "", reason: str = ""
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT failures FROM reply_decisions WHERE uid=? AND source_rpid=? AND mode=?",
                (uid, source_rpid, mode),
            ).fetchone()
            failures = previous["failures"] if previous else 0
            if outcome in RETRY_OUTCOMES:
                failures += 1
            retry_at = (
                ts + RETRY_INTERVAL * max(1, failures) if outcome in RETRY_OUTCOMES and failures < MAX_FAILURES else 0
            )
            db.execute(
                "INSERT INTO reply_decisions(uid,source_rpid,mode,ts,outcome,text,reason,updated_at,failures,retry_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(uid,source_rpid,mode) "
                "DO UPDATE SET outcome=excluded.outcome,text=excluded.text,reason=excluded.reason,"
                "updated_at=excluded.updated_at,failures=excluded.failures,retry_at=excluded.retry_at",
                (uid, source_rpid, mode, ts, outcome, text, reason[:500], ts, failures, retry_at),
            )
            if outcome == "reading" or previous is None:
                db.execute(
                    "INSERT INTO analyses(uid,kind,item_id,mode,ts) VALUES (?,'reply',?,?,?)",
                    (uid, str(source_rpid), mode, ts),
                )

    @staticmethod
    def _reply_limit(db: sqlite3.Connection, uid: str, message: IncomingReply,
                     thread_limit: int, user_limit: int) -> str:
        # 发送尝试长期计数。可用历史收件箱还原接收者，旧数据缺少身份时仍占整楼额度。
        rows = db.execute(
            "SELECT i.payload FROM reply_attempts a LEFT JOIN reply_inbox i "
            "ON i.uid=a.uid AND i.root_rpid=a.root_rpid AND i.source_rpid=a.source_rpid "
            "WHERE a.uid=? AND a.root_rpid=?", (uid, message.root_rpid),
        ).fetchall()
        if len(rows) >= thread_limit:
            return "thread_limit"
        if sum(bool(r[0]) and json.loads(r[0]).get("sender_uid") == message.sender_uid for r in rows) >= user_limit:
            return "user_limit"
        return ""

    def reply_limit(self, uid: str, message: IncomingReply, thread_limit: int, user_limit: int) -> str:
        with self.connect() as db:
            return self._reply_limit(db, uid, message, thread_limit, user_limit)

    def conversation(self, uid: str, message: IncomingReply) -> List[Dict[str, Any]]:
        """同楼同网友的历史。先沿被回复的消息找祖先，剩余位置再补该网友的近况。"""
        with self.connect() as db:
            rows = db.execute(
                "SELECT i.payload,d.text,d.outcome,a.rpid FROM reply_inbox i JOIN reply_decisions d "
                "ON d.uid=i.uid AND d.source_rpid=i.source_rpid AND d.mode='publish' "
                "LEFT JOIN reply_attempts a ON a.uid=i.uid AND a.source_rpid=i.source_rpid AND a.status='sent' "
                "WHERE i.uid=? AND i.root_rpid=? AND i.bvid=? AND i.source_rpid!=? AND i.received_at<=? "
                "ORDER BY i.received_at DESC,i.source_rpid DESC",
                (uid, message.root_rpid, message.bvid, message.source_rpid, message.received_at),
            ).fetchall()
        history = [(json.loads(r["payload"]), r) for r in rows]
        history = [(m, r) for m, r in history if m.get("sender_uid") == message.sender_uid]
        parents = {r["rpid"]: str(m.get("target_rpid")) for m, r in history if r["rpid"]}
        branch = set()
        target = str(message.target_rpid)
        while target in parents and target not in branch:
            branch.add(target)
            target = parents[target]
        ranked = sorted(range(len(history)), key=lambda k: history[k][1]["rpid"] not in branch)
        result = []
        for k in sorted(ranked[:6], reverse=True):
            incoming, row = history[k]
            result.append({
                "speaker": "当前网友", "incoming": incoming["text"][:500],
                "my_reply": row["text"] if row["outcome"] == "sent" else "",
                "outcome": row["outcome"], "in_reply_chain": row["rpid"] in branch,
            })
        return result

    @staticmethod
    def _recent_comments(db: sqlite3.Connection, uid: str) -> List[str]:
        return [r[0] for r in db.execute(
            "SELECT text FROM attempts WHERE uid=? AND status='sent' ORDER BY ts DESC LIMIT 6", (uid,),
        )]

    def recent_comments(self, uid: str) -> List[str]:
        with self.connect() as db:
            return self._recent_comments(db, uid)

    def browse_context(self, uid: str) -> List[Dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT bvid,mode,updated_at AS ts,outcome,detail FROM visits WHERE uid=? ORDER BY updated_at DESC LIMIT 6",
                (uid,),
            )
            result = []
            for row in rows:
                try:
                    detail = json.loads(row["detail"])
                except (ValueError, TypeError):
                    detail = {}
                if not isinstance(detail, dict):
                    detail = {}
                result.append(
                    {
                        "bvid": row["bvid"],
                        "mode": row["mode"],
                        "timestamp": row["ts"],
                        "outcome": row["outcome"],
                        "title": str(detail.get("title", ""))[:300],
                        "feedback": str(detail.get("reason", row["outcome"]))[:200],
                    }
                )
            return result

    def record_browse_decision(
        self,
        uid: str,
        ts: float,
        should_browse: bool,
        reason: str,
        next_check_at: float,
        selected_bvids: Optional[List[str]] = None,
    ) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO browse_decisions(uid,ts,should_browse,reason,next_check_at,selected_bvids) VALUES (?,?,?,?,?,?)",
                (uid, ts, int(should_browse), reason[:200], next_check_at, json.dumps(selected_bvids or [])),
            )

    def latest_browse_decision(self, uid: str) -> Optional[Dict[str, Any]]:
        with self.connect() as db:
            row = db.execute(
                "SELECT ts,should_browse,reason,next_check_at,selected_bvids FROM browse_decisions "
                "WHERE uid=? ORDER BY id DESC LIMIT 1",
                (uid,),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _candidate_count(
        db: sqlite3.Connection, uid: str, eligible: Optional[Callable[[VideoItem], bool]], now: float, limit: int
    ) -> int:
        """只读统计当前可用候选数，供管理页高频轮询复用连接且不产生写锁。"""
        count = 0
        for row in db.execute(
            "SELECT v.detail, v.expires_at FROM visits v WHERE v.uid=? AND v.mode='publish' "
            "AND v.outcome IN ('deferred','quota_wait') AND NOT EXISTS "
            "(SELECT 1 FROM attempts a WHERE a.uid=v.uid AND a.bvid=v.bvid)",
            (uid,),
        ):
            if row["expires_at"] and row["expires_at"] <= now:
                continue
            try:
                fields = json.loads(row["detail"])
                item = VideoItem(**fields["video"])
            except (ValueError, TypeError, KeyError):
                continue
            if eligible is not None and not eligible(item):
                continue
            count += 1
            if count >= limit:
                break
        return count

    def overview_snapshot(
        self,
        uid: str,
        now: float,
        timezone: str,
        day_start: float,
        *,
        eligible: Optional[Callable[[VideoItem], bool]] = None,
        backlog_limit: int = 24,
    ) -> Dict[str, Any]:
        """单次连接读取管理页概览所需的全部只读统计，减少频繁轮询时的连接开销。"""
        with self.connect() as db:
            stats = self._stats(db, uid, day_start)
            choice_row = db.execute(
                "SELECT ts,should_browse,reason,next_check_at,selected_bvids FROM browse_decisions "
                "WHERE uid=? ORDER BY id DESC LIMIT 1",
                (uid,),
            ).fetchone()
            reply_poll_row = db.execute("SELECT last_checked FROM reply_poll WHERE uid=?", (uid,)).fetchone()
            last_check = db.execute(
                "SELECT bvid,checked,result FROM comment_checks WHERE uid=? AND checked>0 ORDER BY checked DESC LIMIT 1",
                (uid,),
            ).fetchone()
            share_row = db.execute("SELECT * FROM video_shares WHERE uid=? ORDER BY ts DESC LIMIT 1", (uid,)).fetchone()
            recoveries = [
                dict(row) for row in db.execute("SELECT * FROM read_recovery WHERE uid=? ORDER BY retry_at", (uid,))
            ]
            daily_usage = self._daily_model_usage(db, uid, now, timezone)
            candidate_count = self._candidate_count(db, uid, eligible, now, backlog_limit)
        return {
            "stats": stats,
            "choice": dict(choice_row) if choice_row else None,
            "reply_last": reply_poll_row[0] if reply_poll_row else 0,
            "last_check": dict(last_check) if last_check else None,
            "last_share": dict(share_row) if share_row else None,
            "recoveries": recoveries,
            "daily_usage": daily_usage,
            "candidate_count": candidate_count,
        }

    def page_records(self, uid: str, kind: str, search: str, page: int) -> Dict[str, Any]:
        """仅返回当前账号的分页记录；动态 SQL 只使用固定的表、列定义。"""
        sources = {
            "visits": ("visits", "bvid || ' ' || detail"),
            "attempts": ("attempts", "bvid || ' ' || text || ' ' || status"),
            "decisions": ("browse_decisions", "reason"),
            "replies": ("reply_inbox", "bvid || ' ' || payload"),
            "reply_attempts": ("reply_attempts", "bvid || ' ' || text || ' ' || status"),
            "shares": ("video_shares", "bvid || ' ' || title || ' ' || group_id || ' ' || detail || ' ' || status"),
        }
        if kind not in sources or type(page) is not int or page < 1 or not isinstance(search, str) or len(search) > 200:
            raise ValueError("记录类型、搜索内容或页码无效")
        table, searchable = sources[kind]
        where, args = "uid=?", [uid]
        clause, extra_args = like_search_clause(search, f"{searchable} LIKE ? ESCAPE '\\'")
        where += clause
        args += extra_args
        with self.connect() as db:
            total = db.execute(f"SELECT count(*) FROM {table} WHERE {where}", args).fetchone()[0]
            pages = max(1, (total + 19) // 20)
            page = min(page, pages)
            ordering = "received_at" if kind == "replies" else "updated_at" if kind == "visits" else "ts"
            if kind == "replies":
                ordering = (
                    "coalesce((SELECT d.updated_at FROM reply_decisions d WHERE d.uid=reply_inbox.uid "
                    "AND d.source_rpid=reply_inbox.source_rpid ORDER BY CASE d.mode WHEN 'publish' "
                    "THEN 0 ELSE 1 END LIMIT 1),received_at)"
                )
            rows = db.execute(
                f"SELECT * FROM {table} WHERE {where} ORDER BY {ordering} DESC LIMIT 20 OFFSET ?",
                [*args, (page - 1) * 20],
            ).fetchall()
            checks_by_bvid: Dict[str, Dict[str, Any]] = {}
            visits_by_bvid: Dict[str, Any] = {}
            attempt_ts_by_bvid: Dict[str, float] = {}
            inbox_by_rpid: Dict[int, str] = {}
            decisions_by_rpid: Dict[int, Dict[str, Any]] = {}
            reply_attempts_by_rpid: Dict[int, Any] = {}
            if rows and kind == "attempts":
                bvids = list(dict.fromkeys(r["bvid"] for r in rows))
                ph = ",".join("?" for _ in bvids)
                for c in db.execute(
                    f"SELECT bvid,first_result,result,next_at,checked FROM comment_checks WHERE uid=? AND bvid IN ({ph})",
                    (uid, *bvids),
                ):
                    checks_by_bvid[c["bvid"]] = {
                        "first_result": c["first_result"], "result": c["result"],
                        "next_at": c["next_at"], "checked": c["checked"],
                    }
                for v in db.execute(
                    f"SELECT * FROM visits WHERE uid=? AND bvid IN ({ph}) "
                    "ORDER BY CASE mode WHEN 'publish' THEN 0 ELSE 1 END, updated_at DESC",
                    (uid, *bvids),
                ):
                    visits_by_bvid.setdefault(v["bvid"], v)
            elif rows and kind == "visits":
                bvids = list(dict.fromkeys(r["bvid"] for r in rows if r["mode"] == "publish"))
                if bvids:
                    ph = ",".join("?" for _ in bvids)
                    for a in db.execute(
                        f"SELECT bvid,ts FROM attempts WHERE uid=? AND bvid IN ({ph})", (uid, *bvids)
                    ):
                        attempt_ts_by_bvid[a["bvid"]] = a["ts"]
            elif rows and kind in {"replies", "reply_attempts"}:
                rpids = list(dict.fromkeys(r["source_rpid"] for r in rows))
                ph = ",".join("?" for _ in rpids)
                if kind == "reply_attempts":
                    for i in db.execute(
                        f"SELECT source_rpid,payload FROM reply_inbox WHERE uid=? AND source_rpid IN ({ph})",
                        (uid, *rpids),
                    ):
                        inbox_by_rpid[i["source_rpid"]] = i["payload"]
                else:
                    for a in db.execute(
                        f"SELECT source_rpid,status,rpid,ts FROM reply_attempts WHERE uid=? AND source_rpid IN ({ph})",
                        (uid, *rpids),
                    ):
                        reply_attempts_by_rpid[a["source_rpid"]] = a
                for d in db.execute(
                    f"SELECT source_rpid,mode,outcome,text,reason,ts,updated_at,failures,retry_at "
                    f"FROM reply_decisions WHERE uid=? AND source_rpid IN ({ph}) "
                    "ORDER BY CASE mode WHEN 'publish' THEN 0 ELSE 1 END",
                    (uid, *rpids),
                ):
                    decisions_by_rpid.setdefault(
                        d["source_rpid"],
                        {k: d[k] for k in ("mode", "outcome", "text", "reason", "ts", "updated_at", "failures", "retry_at")},
                    )
            result = []
            for row in rows:
                item = dict(row)
                if kind == "attempts":
                    item["check"] = checks_by_bvid.get(item["bvid"], {})
                    visit = visits_by_bvid.get(item["bvid"])
                    item["detail"] = visit["detail"] if visit else ""
                    if visit:
                        item.update(first_ts=visit["ts"], updated_at=visit["updated_at"])
                    item["send_ts"] = item["ts"]
                elif kind == "visits":
                    item["first_ts"] = item["ts"]
                    if item["mode"] == "publish" and item["bvid"] in attempt_ts_by_bvid:
                        item["send_ts"] = attempt_ts_by_bvid[item["bvid"]]
                elif kind in {"replies", "reply_attempts"}:
                    if kind == "reply_attempts":
                        item["payload"] = inbox_by_rpid.get(item["source_rpid"], "{}")
                    item["decision"] = decisions_by_rpid.get(item["source_rpid"], {})
                    if kind == "replies":
                        attempt = reply_attempts_by_rpid.get(item["source_rpid"])
                        if attempt:
                            item.update(status=attempt["status"], rpid=attempt["rpid"], send_ts=attempt["ts"])
                    else:
                        item["send_ts"] = item["ts"]
                result.append(item)
        return {"rows": result, "pagination": {"page": page, "pages": pages, "total": total}}

    def reserve(
        self, uid: str, bvid: str, text: str, now: float, day_start: float, limit: int, cooldown: int, similarity: float,
        *, allow_probe: bool = False,
    ) -> str:
        """在同一事务中验证限额并占用发送机会，跨进程也不会重复发送。"""
        with self.connect(durable=True) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT value FROM meta WHERE key='paused'").fetchone()[0] != "0":
                return "paused"
            if db.execute("SELECT 1 FROM attempts WHERE uid=? AND status IN ('pending','unknown')", (uid,)).fetchone():
                return "unresolved"
            if db.execute(
                "SELECT 1 FROM reply_attempts WHERE uid=? AND status IN ('pending','unknown')", (uid,)
            ).fetchone():
                return "unresolved"
            schedule = self._visibility_schedule(db, uid)
            if schedule.held is not None and (not allow_probe or now < schedule.probe_at):
                return "visibility_hold"
            if db.execute("SELECT 1 FROM attempts WHERE uid=? AND bvid=?", (uid, bvid)).fetchone():
                return "duplicate_video"
            if db.execute("SELECT count(*) FROM attempts WHERE uid=? AND ts>=?", (uid, day_start)).fetchone()[0] >= limit:
                return "daily_limit"
            all_rows = db.execute(
                "SELECT ts,text FROM attempts WHERE uid=? UNION ALL "
                "SELECT ts,text FROM reply_attempts WHERE uid=? ORDER BY ts DESC LIMIT 30",
                (uid, uid),
            ).fetchall()
            if all_rows and now - all_rows[0]["ts"] < cooldown:
                return "cooldown"
            canonical = normalized(text)
            digest = hashlib.sha256(canonical.encode()).hexdigest()
            if (
                db.execute("SELECT 1 FROM attempts WHERE uid=? AND text_hash=?", (uid, digest)).fetchone()
                or db.execute("SELECT 1 FROM reply_attempts WHERE uid=? AND text_hash=?", (uid, digest)).fetchone()
            ):
                return "duplicate_text"
            if any(SequenceMatcher(None, canonical, normalized(row["text"])).ratio() >= similarity for row in all_rows):
                return "similar_text"
            if repeats_framing(text, self._recent_comments(db, uid)):
                return "repeated_framing"
            db.execute(
                "INSERT INTO attempts(uid,bvid,ts,text,text_hash,status) VALUES (?,?,?,?,?,'pending')",
                (uid, bvid, now, text, digest),
            )
            if schedule.held is not None:
                # 与发送占位同一事务，失败或重启也不能立即再发。此后只看新评论。
                db.execute("DELETE FROM meta WHERE key=?", ("visibility_retry:" + uid,))
                db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
                    ("visibility_hold:" + uid, str(now)), ("visibility_probe:" + uid, bvid),
                ])
        return "reserved"

    def reserve_reply(
        self,
        uid: str,
        message: IncomingReply,
        text: str,
        now: float,
        day_start: float,
        limit: int,
        cooldown: int,
        thread_limit: int,
        similarity: float,
        user_limit: int = 6,
    ) -> str:
        with self.connect(durable=True) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT value FROM meta WHERE key='paused'").fetchone()[0] != "0":
                return "paused"
            for table in ("attempts", "reply_attempts"):
                if db.execute(
                    f"SELECT 1 FROM {table} WHERE uid=? AND status IN ('pending','unknown')", (uid,)
                ).fetchone():
                    return "unresolved"
            if db.execute(
                "SELECT 1 FROM reply_attempts WHERE uid=? AND source_rpid=?", (uid, message.source_rpid)
            ).fetchone():
                return "duplicate_reply"
            if not db.execute(
                "SELECT 1 FROM attempts WHERE uid=? AND bvid=? AND rpid=? AND status='sent'",
                (uid, message.bvid, str(message.root_rpid)),
            ).fetchone():
                return "untracked_thread"
            if (
                message.target_rpid != message.root_rpid
                and not db.execute(
                    "SELECT 1 FROM reply_attempts WHERE uid=? AND bvid=? AND root_rpid=? AND rpid=? AND status='sent'",
                    (uid, message.bvid, message.root_rpid, str(message.target_rpid)),
                ).fetchone()
            ):
                return "untracked_target"
            if (
                db.execute("SELECT count(*) FROM reply_attempts WHERE uid=? AND ts>=?", (uid, day_start)).fetchone()[0]
                >= limit
            ):
                return "daily_limit"
            blocked = self._reply_limit(db, uid, message, thread_limit, user_limit)
            if blocked:
                return blocked
            recent = db.execute(
                "SELECT ts,text FROM attempts WHERE uid=? UNION ALL SELECT ts,text FROM reply_attempts "
                "WHERE uid=? ORDER BY ts DESC LIMIT 30",
                (uid, uid),
            ).fetchall()
            if recent and now - recent[0]["ts"] < cooldown:
                return "cooldown"
            canonical = normalized(text)
            digest = hashlib.sha256(canonical.encode()).hexdigest()
            for table in ("attempts", "reply_attempts"):
                if db.execute(f"SELECT 1 FROM {table} WHERE uid=? AND text_hash=?", (uid, digest)).fetchone():
                    return "duplicate_text"
            if any(SequenceMatcher(None, canonical, normalized(r["text"])).ratio() >= similarity for r in recent):
                return "similar_text"
            db.execute(
                "INSERT INTO reply_attempts VALUES (?,?,?,?,?,?,?,'pending','')",
                (uid, message.source_rpid, message.bvid, message.root_rpid, now, text, digest),
            )
        return "reserved"

    def finish_reply(self, uid: str, source_rpid: int, status: str, rpid: str = "") -> None:
        if status not in {"sent", "rejected", "unknown", "cancelled"}:
            raise ValueError("invalid reply attempt status")
        with self.connect(durable=True) as db:
            db.execute(
                "UPDATE reply_attempts SET status=?,rpid=? WHERE uid=? AND source_rpid=? AND status='pending'",
                (status, rpid, uid, source_rpid),
            )

    def finish(self, uid: str, bvid: str, status: str, rpid: str = "", *, track: bool = False) -> None:
        if status not in {"sent", "rejected", "unknown", "cancelled"}:
            raise ValueError("invalid attempt status")
        with self.connect(durable=True) as db:
            updated = db.execute(
                "UPDATE attempts SET status=?,rpid=? WHERE uid=? AND bvid=? AND status='pending'",
                (status, rpid, uid, bvid),
            )
            if updated.rowcount and track and status == "sent" and rpid:
                db.execute(
                    "INSERT INTO comment_checks(uid,bvid,rpid,posted,next_at) "
                    "SELECT uid,bvid,rpid,ts,ts+600 FROM attempts WHERE uid=? AND bvid=?", (uid, bvid)
                )

    def due_check(self, uid: str, now: float) -> Optional[Dict[str, Any]]:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM comment_checks WHERE uid=? AND next_at>0 AND next_at<=? AND posted>? "
                "ORDER BY next_at LIMIT 1", (uid, now, now - 86400),
            ).fetchone()
            return dict(row) if row else None

    def next_check_time(self, uid: str, now: float) -> float:
        with self.connect() as db:
            row = db.execute(
                "SELECT min(next_at) FROM comment_checks WHERE uid=? AND next_at>0 AND posted>?",
                (uid, now - 86400),
            ).fetchone()
            schedule = self._visibility_schedule(db, uid)
            return min((t for t in (row[0], schedule.recheck_at) if t), default=0.0)

    @staticmethod
    def _visibility_schedule(db: sqlite3.Connection, uid: str) -> VisibilitySchedule:
        row = db.execute(
            "SELECT h.value, r.value, p.value, c.next_at FROM meta h "
            "LEFT JOIN meta r ON r.key=? LEFT JOIN meta p ON p.key=? "
            "LEFT JOIN comment_checks c ON c.uid=? AND c.bvid=p.value WHERE h.key=?",
            ("visibility_retry:" + uid, "visibility_probe:" + uid, uid, "visibility_hold:" + uid),
        ).fetchone()
        if not row:
            return VisibilitySchedule()
        if row[2]:
            return VisibilitySchedule(row[0], probe=row[2], check_at=row[3] or 0)
        due = float(row[1]) if row[1] else float(row[0]) + VISIBILITY_FIRST_CHECK
        return VisibilitySchedule(row[0], recheck_at=due)

    def due_visibility_recheck(self, uid: str, now: float) -> Optional[tuple[str, List[Dict[str, Any]]]]:
        """只复查触发保护时最近的至多三条异常评论，保留原两次观察记录。"""
        with self.connect() as db:
            schedule = self._visibility_schedule(db, uid)
            held = schedule.held
            if held is None or schedule.probe or now < schedule.recheck_at:
                return None
            rows = db.execute(
                "SELECT bvid,rpid,first_result,result FROM comment_checks "
                "WHERE uid=? AND next_at=0 AND checked<=? AND posted<=("
                "SELECT posted FROM comment_checks WHERE uid=? AND checked=? AND next_at=0 LIMIT 1) "
                "ORDER BY posted DESC LIMIT 3", (uid, float(held), uid, float(held)),
            )
            targets = []
            for row in rows:
                if row["first_result"] not in ADVERSE_VISIBILITY or row["result"] not in ADVERSE_VISIBILITY:
                    break
                targets.append(dict(row))
            return held, targets

    @staticmethod
    def _clear_visibility_hold(db: sqlite3.Connection, uid: str, now: float) -> None:
        db.execute("DELETE FROM meta WHERE key IN (?,?,?)",
                   ("visibility_hold:" + uid, "visibility_retry:" + uid, "visibility_probe:" + uid))
        db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("visibility_reset:" + uid, str(now)))

    def release_visibility_hold(self, uid: str, now: float) -> None:
        self.finish_visibility_recheck(uid, now, expected_hold=None, passed=True)

    def finish_visibility_recheck(
        self, uid: str, now: float, *, expected_hold: Optional[str], passed: bool
    ) -> bool:
        """复查结果仅适用于同一次保护，防止过期的网络响应解除新保护。"""
        with self.connect(durable=True) as db:
            db.execute("BEGIN IMMEDIATE")
            schedule = self._visibility_schedule(db, uid)
            if schedule.held is None or (expected_hold is not None and (
                schedule.probe or schedule.held != expected_hold or now < schedule.recheck_at
            )):
                return False
            if not passed:
                # 首次失败等一小时，之后每两小时复查。持久化截止时间，重启不重置间隔。
                db.execute(
                    "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=?",
                    ("visibility_retry:" + uid, str(now + VISIBILITY_FIRST_RETRY), str(now + VISIBILITY_LATER_RETRY)),
                )
                return False
            self._clear_visibility_hold(db, uid, now)
            return True

    def record_check(self, row: Dict[str, Any], result: Visibility, now: float, threshold: int) -> bool:
        """两次观察至少间隔 15 分钟。重复调度、重启、跳过或不确定结果均不能凑足异常次数。"""
        uid = row["uid"]
        first = not row["first_result"]
        next_at = max(row["posted"] + 2400, now + 900) if first else 0
        with self.connect(durable=True) as db:
            updated = db.execute(
                "UPDATE comment_checks SET first_result=?,result=?,checked=?,next_at=? "
                "WHERE uid=? AND bvid=? AND rpid=? AND next_at=? AND next_at>0 AND next_at<=?",
                (row["first_result"] or result.name, result.name, now, next_at,
                 uid, row["bvid"], row["rpid"], row["next_at"], now),
            )
            if not updated.rowcount or first:
                return False
            schedule = self._visibility_schedule(db, uid)
            if schedule.probe == row["bvid"]:
                if row["first_result"] in VISIBLE_RESULTS and result.name in VISIBLE_RESULTS:
                    self._clear_visibility_hold(db, uid, now)
                else:
                    db.execute("UPDATE meta SET value=? WHERE key=?", (str(now), "visibility_hold:" + uid))
                return False
            if not threshold or schedule.held is not None:
                return False
            reset = db.execute("SELECT value FROM meta WHERE key=?", ("visibility_reset:" + uid,)).fetchone()
            recent = db.execute(
                "SELECT c.first_result,c.result,c.next_at FROM attempts a LEFT JOIN comment_checks c "
                "ON a.uid=c.uid AND a.bvid=c.bvid AND a.rpid=c.rpid "
                "WHERE a.uid=? AND a.status='sent' AND a.ts>? AND a.ts<=? ORDER BY a.ts DESC LIMIT ?",
                (uid, float(reset[0]) if reset else 0, row["posted"], threshold),
            ).fetchall()
            if len(recent) < threshold or not all(
                r[2] == 0 and r[0] in ADVERSE_VISIBILITY and r[1] in ADVERSE_VISIBILITY for r in recent
            ):
                return False
            db.execute("INSERT INTO meta VALUES (?,?)", ("visibility_hold:" + uid, str(now)))
            return True

    def acknowledge(self, uid: str, bvid: str) -> bool:
        with self.connect(durable=True) as db:
            result = db.execute(
                "UPDATE attempts SET status='acknowledged' WHERE uid=? AND bvid=? AND status='unknown'", (uid, bvid)
            )
            replies = db.execute(
                "UPDATE reply_attempts SET status='acknowledged' WHERE uid=? AND bvid=? AND status='unknown'",
                (uid, bvid),
            )
            return result.rowcount + replies.rowcount > 0

    def latest_submitted_comment(self, uid: str) -> Optional[Dict[str, Any]]:
        with self.connect(timeout=5) as db:
            row = db.execute(
                "SELECT bvid,rpid,ts FROM attempts WHERE uid=? AND status='sent' AND rpid!='' "
                "ORDER BY ts DESC,bvid LIMIT 1", (uid,),
            ).fetchone()
        return dict(row) if row else None

    def history(self, uid: str) -> str:
        with self.connect() as db:
            rows = db.execute(
                "SELECT bvid,mode,outcome,detail FROM visits WHERE uid=? ORDER BY updated_at DESC LIMIT 8", (uid,)
            )
            visits = (
                "\n".join(f"{r['bvid']} [{r['mode']}/{r['outcome']}] {r['detail'][:200]}" for r in rows)
                or "暂无浏览记录"
            )
            choices = db.execute(
                "SELECT should_browse,reason FROM browse_decisions WHERE uid=? ORDER BY id DESC LIMIT 3", (uid,)
            )
            decisions = "\n".join(
                f"自主决定：{'去浏览' if r['should_browse'] else '暂时不刷'}；{r['reason']}" for r in choices
            )
            reply_rows = db.execute(
                "SELECT i.bvid,d.outcome,d.text,d.reason FROM reply_inbox i JOIN reply_decisions d "
                "ON d.uid=i.uid AND d.source_rpid=i.source_rpid WHERE i.uid=? ORDER BY d.updated_at DESC LIMIT 3",
                (uid,),
            )
            replies = "\n".join(f"{r['bvid']} [跟进/{r['outcome']}] {r['text'] or r['reason']}" for r in reply_rows)
            return "\n".join(part for part in (replies, decisions, visits) if part)
