"""私信工单插件。

只在私聊中响应，群聊默认静默（避免刷屏与信息泄露）。

指令：
    /feedback <内容>        提交工单（别名：/工单 /反馈）
    /my                     我的工单
    /ticket <编号>          工单详情
    /reply <编号> <内容>    回复（管理员）
    /close <编号>           关闭（本人或管理员）
    /reopen <编号>          重开（管理员）
    /pending                待处理列表（管理员）
    /search <关键词>        搜索（管理员）
    /stats                  统计（管理员）
    /help                   帮助

工单编号形如 #f1f3396f。数据存 SQLite，重启不丢。
"""

from __future__ import annotations

import asyncio
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

try:
    from astrbot.api.star import StarTools
except Exception:  # pragma: no cover
    StarTools = None  # type: ignore[assignment]

PLUGIN_NAME = "astrbot_plugin_ticket"

CATEGORIES = {
    "bug": "故障",
    "建议": "建议",
    "建议反馈": "建议",
    "申诉": "申诉",
    "其他": "其他",
}
PRIORITIES = {"低": "低", "普通": "普通", "高": "高", "紧急": "高"}
STATUS_LABEL = {"open": "待处理", "replied": "已回复", "closed": "已关闭"}


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
@dataclass
class TicketConfig:
    admin_ids: set[str]
    admin_umo: str = ""
    dm_only: bool = True
    group_hint: bool = False
    max_content: int = 2000
    rate_limit_count: int = 5
    rate_limit_window: int = 600
    list_page_size: int = 10
    ttl_days: int = 90

    @classmethod
    def from_mapping(cls, raw: dict | None) -> "TicketConfig":
        raw = dict(raw or {})
        ids = {
            x.strip()
            for x in str(raw.get("admin_ids", "") or "").replace("，", ",").split(",")
            if x.strip()
        }
        return cls(
            admin_ids=ids,
            admin_umo=str(raw.get("admin_umo", "") or "").strip(),
            dm_only=bool(raw.get("dm_only", True)),
            group_hint=bool(raw.get("group_hint", False)),
            max_content=max(50, int(raw.get("max_content", 2000) or 2000)),
            rate_limit_count=max(1, int(raw.get("rate_limit_count", 5) or 5)),
            rate_limit_window=max(30, int(raw.get("rate_limit_window", 600) or 600)),
            list_page_size=max(1, int(raw.get("list_page_size", 10) or 10)),
            ttl_days=max(0, int(raw.get("ticket_ttl_days", 90) or 90)),
        )


# --------------------------------------------------------------------------- #
# 存储
# --------------------------------------------------------------------------- #
@dataclass
class Ticket:
    id: str
    user_id: str
    user_name: str
    umo: str
    content: str
    category: str
    priority: str
    status: str
    created_at: int
    updated_at: int


class TicketStore:
    """SQLite 存储。所有方法均为同步，由插件用 to_thread 调用。"""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    umo TEXT NOT NULL,
                    content TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '其他',
                    priority TEXT NOT NULL DEFAULT '普通',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_user ON tickets(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_ticket ON messages(ticket_id)")

    # ---- 写入 ----
    def create(
        self, user_id: str, user_name: str, umo: str, content: str,
        category: str, priority: str,
    ) -> Ticket:
        now = int(time.time())
        with self._connect() as conn:
            for _ in range(5):
                tid = secrets.token_hex(4)
                exists = conn.execute(
                    "SELECT 1 FROM tickets WHERE id = ?", (tid,)
                ).fetchone()
                if not exists:
                    break
            conn.execute(
                "INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tid, user_id, user_name, umo, content, category, priority,
                 "open", now, now),
            )
            conn.execute(
                "INSERT INTO messages VALUES (NULL,?,?,?,?,?,?)",
                (tid, user_id, user_name, "user", content, now),
            )
        return self.get(tid)  # type: ignore[return-value]

    def add_message(
        self, ticket_id: str, sender_id: str, sender_name: str,
        role: str, content: str,
    ) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO messages VALUES (NULL,?,?,?,?,?,?)",
                (ticket_id, sender_id, sender_name, role, content, now),
            )
            conn.execute(
                "UPDATE tickets SET updated_at = ?, status = CASE "
                "WHEN status = 'closed' THEN status ELSE 'replied' END WHERE id = ?",
                (now, ticket_id),
            )

    def set_status(self, ticket_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?",
                (status, int(time.time()), ticket_id),
            )

    def purge(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = int(time.time()) - days * 86400
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM tickets WHERE status = 'closed' AND updated_at < ?",
                (cutoff,),
            ).fetchall()
            for row in rows:
                conn.execute("DELETE FROM messages WHERE ticket_id = ?", (row["id"],))
                conn.execute("DELETE FROM tickets WHERE id = ?", (row["id"],))
        return len(rows)

    # ---- 读取 ----
    def get(self, ticket_id: str) -> Ticket | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
            ).fetchone()
        return self._row(row) if row else None

    def messages(self, ticket_id: str, limit: int = 20) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM messages WHERE ticket_id = ? ORDER BY id ASC LIMIT ?",
                (ticket_id, limit),
            ).fetchall()

    def by_user(self, user_id: str, limit: int = 10) -> list[Ticket]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tickets WHERE user_id = ? ORDER BY updated_at DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [self._row(r) for r in rows]

    def by_status(self, status: str, limit: int = 10) -> list[Ticket]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tickets WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        return [self._row(r) for r in rows]

    def search(self, keyword: str, limit: int = 10) -> list[Ticket]:
        like = f"%{keyword}%"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tickets WHERE content LIKE ? OR id LIKE ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (like, f"%{keyword}%", limit),
            ).fetchall()
        return [self._row(r) for r in rows]

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM tickets").fetchone()["c"]
            result = {"total": total}
            for status in ("open", "replied", "closed"):
                result[status] = conn.execute(
                    "SELECT COUNT(*) c FROM tickets WHERE status = ?", (status,)
                ).fetchone()["c"]
            today = int(time.time()) - int(time.time()) % 86400
            result["today"] = conn.execute(
                "SELECT COUNT(*) c FROM tickets WHERE created_at >= ?", (today,)
            ).fetchone()["c"]
        return result

    @staticmethod
    def _row(row: sqlite3.Row) -> Ticket:
        return Ticket(
            id=row["id"], user_id=row["user_id"], user_name=row["user_name"],
            umo=row["umo"], content=row["content"], category=row["category"],
            priority=row["priority"], status=row["status"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )


# --------------------------------------------------------------------------- #
# 文本
# --------------------------------------------------------------------------- #
def _fmt_time(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _parse_meta(text: str) -> tuple[str, str, str]:
    """从正文里解析 [分类] 与 !优先级 前缀。"""
    category = "其他"
    priority = "普通"
    body = text.strip()

    m = re.match(r"^\s*[\[【]([^\]】]+)[\]】]\s*", body)
    if m:
        key = m.group(1).strip().lower()
        category = CATEGORIES.get(key, CATEGORIES.get(m.group(1).strip(), "其他"))
        body = body[m.end():].strip()

    m = re.match(r"^\s*[!！](低|普通|高|紧急)\s*", body)
    if m:
        priority = PRIORITIES.get(m.group(1), "普通")
        body = body[m.end():].strip()

    return body, category, priority


def _ticket_line(t: Ticket) -> str:
    return (
        f"#{t.id} [{STATUS_LABEL.get(t.status, t.status)}] "
        f"{t.category}/{t.priority} {t.content[:40]}"
    )


# --------------------------------------------------------------------------- #
# 插件
# --------------------------------------------------------------------------- #
class TicketPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.cfg = TicketConfig.from_mapping(dict(config) if config else None)
        try:
            base = Path(StarTools.get_data_dir(self.name)) if StarTools else Path(__file__).parent / "data"
        except Exception:
            base = Path(__file__).parent / "data"
        self.store = TicketStore(base / "tickets.db")
        self._hits: dict[str, deque] = defaultdict(deque)
        self._cleanup_task: asyncio.Task | None = None
        logger.info(f"[{PLUGIN_NAME}] 已加载，数据库 {self.store.path}")

    async def initialize(self) -> None:
        if self.cfg.ttl_days > 0:
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def terminate(self) -> None:
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(6 * 3600)
            try:
                n = await asyncio.to_thread(self.store.purge, self.cfg.ttl_days)
                if n:
                    logger.info(f"[{PLUGIN_NAME}] 清理了 {n} 个过期工单")
            except Exception:
                logger.exception(f"[{PLUGIN_NAME}] 清理失败")

    # ------------------------------------------------ 工具
    def _is_group(self, event: AstrMessageEvent) -> bool:
        try:
            return bool(event.get_group_id())
        except Exception:
            return False

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        if str(event.get_sender_id()) in self.cfg.admin_ids:
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    def _rate_ok(self, user_id: str) -> bool:
        now = time.time()
        q = self._hits[user_id]
        while q and now - q[0] > self.cfg.rate_limit_window:
            q.popleft()
        if len(q) >= self.cfg.rate_limit_count:
            return False
        q.append(now)
        return True

    async def _notify(self, umo: str, text: str) -> None:
        if not umo:
            return
        try:
            await self.context.send_message(umo, MessageChain().message(text))
        except Exception:
            logger.warning(f"[{PLUGIN_NAME}] 通知发送失败：{umo}")

    def _guard(self, event: AstrMessageEvent) -> str | None:
        if self.cfg.dm_only and self._is_group(event):
            return "请私信我提交工单。" if self.cfg.group_hint else None
        return None

    # ------------------------------------------------ 入口
    @filter.command("feedback", alias={"工单", "反馈", "ticket"})
    async def cmd_feedback(self, event: AstrMessageEvent):
        """提交工单，例如：/feedback [bug] 主城传送卡住"""
        hint = self._guard(event)
        if hint is None and self.cfg.dm_only and self._is_group(event):
            return
        if hint:
            yield event.plain_result(hint)
            return

        payload = _strip(event.message_str)
        if not payload:
            yield event.plain_result(self._help())
            return

        if not self._rate_ok(str(event.get_sender_id())):
            yield event.plain_result("提交太频繁了，稍后再试。")
            return

        body, category, priority = _parse_meta(payload)
        if not body:
            yield event.plain_result("正文不能为空。")
            return
        if len(body) > self.cfg.max_content:
            yield event.plain_result(f"太长了，控制在 {self.cfg.max_content} 字以内。")
            return

        ticket = await asyncio.to_thread(
            self.store.create,
            str(event.get_sender_id()),
            event.get_sender_name(),
            str(getattr(event, "unified_msg_origin", "") or ""),
            body, category, priority,
        )
        yield event.plain_result(
            f"工单编号: #{ticket.id}\n"
            f"分类：{ticket.category}｜优先级：{ticket.priority}\n"
            "工单创建成功，开发者会通过私信回复你。"
        )
        await self._notify(
            self.cfg.admin_umo,
            f"新工单 #{ticket.id}\n"
            f"提交者：{ticket.user_name}\n"
            f"{ticket.category}/{ticket.priority}｜{ticket.content[:120]}",
        )

    @filter.command("my", alias={"我的工单"})
    async def cmd_my(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        rows = await asyncio.to_thread(
            self.store.by_user, str(event.get_sender_id()), self.cfg.list_page_size
        )
        if not rows:
            yield event.plain_result("你还没有工单。发送 /feedback <内容> 提交。")
            return
        lines = ["你的工单："]
        lines.extend(_ticket_line(t) for t in rows)
        yield event.plain_result("\n".join(lines))

    @filter.command("ticket_detail", alias={"详情", "detail"})
    async def cmd_detail(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        target = _strip(event.message_str).lstrip("#").strip()
        if not target:
            yield event.plain_result("用法：/ticket_detail <编号>")
            return
        ticket = await asyncio.to_thread(self.store.get, target)
        if ticket is None:
            yield event.plain_result("没找到这个工单。")
            return
        if ticket.user_id != str(event.get_sender_id()) and not self._is_admin(event):
            yield event.plain_result("这不是你的工单。")
            return
        msgs = await asyncio.to_thread(self.store.messages, ticket.id, 20)
        lines = [
            f"#{ticket.id}｜{STATUS_LABEL.get(ticket.status)}",
            f"{ticket.category}/{ticket.priority}｜{_fmt_time(ticket.created_at)}",
            "",
        ]
        for m in msgs:
            tag = "你" if m["role"] == "user" else "开发者"
            lines.append(f"{tag}：{m['content'][:200]}")
        yield event.plain_result("\n".join(lines))

    @filter.command("reply", alias={"回复"})
    async def cmd_reply(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        if not self._is_admin(event):
            return
        payload = _strip(event.message_str)
        target, _, text = payload.partition(" ")
        target = target.lstrip("#")
        text = text.strip()
        if not target or not text:
            yield event.plain_result("用法：/reply <编号> <内容>")
            return
        ticket = await asyncio.to_thread(self.store.get, target)
        if ticket is None:
            yield event.plain_result("没找到这个工单。")
            return
        await asyncio.to_thread(
            self.store.add_message, ticket.id,
            str(event.get_sender_id()), event.get_sender_name(), "admin", text,
        )
        yield event.plain_result(f"已回复 #{ticket.id}。")
        await self._notify(
            ticket.umo,
            f"工单编号: #{ticket.id}\n"
            f"回复内容：{text}\n"
            f"回复时间：{_fmt_time(int(time.time()))}",
        )

    @filter.command("close", alias={"关闭"})
    async def cmd_close(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        target = _strip(event.message_str).lstrip("#").strip()
        ticket = await asyncio.to_thread(self.store.get, target) if target else None
        if ticket is None:
            yield event.plain_result("用法：/close <编号>")
            return
        if ticket.user_id != str(event.get_sender_id()) and not self._is_admin(event):
            yield event.plain_result("你没有权限关闭这个工单。")
            return
        await asyncio.to_thread(self.store.set_status, ticket.id, "closed")
        yield event.plain_result(f"已关闭 #{ticket.id}。")

    @filter.command("reopen", alias={"重开"})
    async def cmd_reopen(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        if not self._is_admin(event):
            return
        target = _strip(event.message_str).lstrip("#").strip()
        ticket = await asyncio.to_thread(self.store.get, target) if target else None
        if ticket is None:
            yield event.plain_result("用法：/reopen <编号>")
            return
        await asyncio.to_thread(self.store.set_status, ticket.id, "open")
        yield event.plain_result(f"已重开 #{ticket.id}。")

    @filter.command("pending", alias={"待处理"})
    async def cmd_pending(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        if not self._is_admin(event):
            return
        rows = await asyncio.to_thread(
            self.store.by_status, "open", self.cfg.list_page_size
        )
        if not rows:
            yield event.plain_result("没有待处理的工单。")
            return
        lines = [f"待处理 {len(rows)} 条："]
        lines.extend(_ticket_line(t) for t in rows)
        yield event.plain_result("\n".join(lines))

    @filter.command("search", alias={"搜索"})
    async def cmd_search(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        if not self._is_admin(event):
            return
        kw = _strip(event.message_str)
        if not kw:
            yield event.plain_result("用法：/search <关键词>")
            return
        rows = await asyncio.to_thread(self.store.search, kw, self.cfg.list_page_size)
        if not rows:
            yield event.plain_result(f"没搜到「{kw}」。")
            return
        lines = [f"搜索「{kw}」："]
        lines.extend(_ticket_line(t) for t in rows)
        yield event.plain_result("\n".join(lines))

    @filter.command("ticket_stats", alias={"统计"})
    async def cmd_stats(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        if not self._is_admin(event):
            return
        s = await asyncio.to_thread(self.store.stats)
        yield event.plain_result(
            f"工单统计\n"
            f"总数：{s['total']}｜今日：{s['today']}\n"
            f"待处理：{s['open']}｜已回复：{s['replied']}｜已关闭：{s['closed']}"
        )

    @filter.command("ticket_help", alias={"工单帮助"})
    async def cmd_help(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        yield event.plain_result(self._help())

    # ------------------------------------------------ 文本
    @staticmethod
    def _help() -> str:
        return "\n".join([
            "私信工单 · 指令",
            "/feedback <内容>        提交工单",
            "  可加前缀： [bug] 分类，!高 优先级",
            "/my                     我的工单",
            "/ticket_detail <编号>   工单详情",
            "/close <编号>           关闭工单",
            "/reply <编号> <内容>    回复（管理员）",
            "/reopen <编号>          重开（管理员）",
            "/pending                待处理（管理员）",
            "/search <关键词>        搜索（管理员）",
            "/ticket_stats           统计（管理员）",
        ])


def _strip(message: str) -> str:
    text = (message or "").strip()
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""