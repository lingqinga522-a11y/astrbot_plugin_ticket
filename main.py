"""私信工单插件（Markdown + 按钮版）。

只在私聊中响应，群聊默认静默。

指令：
    /feedback <内容>        提交工单（别名 /工单 /反馈）
    /my                     我的工单
    /ticket_detail <编号>   工单详情
    /reply <编号> <内容>    回复（管理员）
    /close <编号>           关闭（本人或管理员）
    /reopen <编号>          重开（管理员）
    /pending                待处理（管理员）
    /search <关键词>        搜索（管理员）
    /ticket_stats           统计（管理员）
    /ticket_help            帮助

回复使用 QQ 官方 Markdown；按钮通过 ActionRow 下发，点击由 button_action 接收。
不支持按钮的平台会自动回退为文字说明。
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api import message_components as Comp
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.custom_filter import CustomFilter

try:
    from astrbot.api.star import StarTools
except Exception:  # pragma: no cover
    StarTools = None  # type: ignore[assignment]

PLUGIN_NAME = "astrbot_plugin_ticket"

CATEGORIES = {"bug": "故障", "建议": "建议", "申诉": "申诉", "其他": "其他"}
PRIORITIES = {"低": "低", "普通": "普通", "高": "高", "紧急": "高"}
STATUS_LABEL = {"open": "待处理", "replied": "已回复", "closed": "已关闭"}

BUTTON_FALLBACK = "当前平台不支持按钮，可直接使用文字指令：/my /ticket_detail <编号>"

REPLY_TTL = 600  # 待回复状态有效期（秒）
_PLUGIN_REF = None


class PendingReplyFilter(CustomFilter):
    """只在该管理员处于待回复状态时放行消息。"""

    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        plugin = _PLUGIN_REF
        return bool(plugin and plugin.has_pending(event))


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
@dataclass
class TicketConfig:
    admin_ids: set[str]
    admin_umo: str = ""
    dm_only: bool = False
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
            dm_only=bool(raw.get("dm_only", False)),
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

    def create(
        self, user_id: str, user_name: str, umo: str, content: str,
        category: str, priority: str,
    ) -> Ticket:
        now = int(time.time())
        with self._connect() as conn:
            tid = secrets.token_hex(4)
            for _ in range(5):
                if not conn.execute(
                    "SELECT 1 FROM tickets WHERE id = ?", (tid,)
                ).fetchone():
                    break
                tid = secrets.token_hex(4)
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
                (like, like, limit),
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
# 文本与按钮
# --------------------------------------------------------------------------- #
def _fmt_time(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _parse_meta(text: str) -> tuple[str, str, str]:
    category, priority = "其他", "普通"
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


def _btn(btn_id: str, label: str, *, style=None, data=None, url=None) -> Comp.Button:
    if url:
        action = Comp.Button.UrlAction(url=url)
    else:
        action = Comp.Button.CallbackAction(data=data)
    return Comp.Button(id=btn_id, label=label, action=action,
                       style=style or Comp.Button.Style.DEFAULT)


def _row(*buttons: Comp.Button) -> Comp.ActionRow:
    return Comp.ActionRow(buttons=list(buttons), fallback_text=BUTTON_FALLBACK)


def _md(text: str, *rows: Comp.ActionRow):
    """构造 Markdown 消息链；buttons 作为 ActionRow 追加。"""
    chain = [Comp.Plain(text), *rows] if rows else [Comp.Plain(text)]
    return chain


def _strip(message: str) -> str:
    text = (message or "").strip()
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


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
        self._data_dir = base
        self._bind_file = base / "bindings.json"
        try:
            self.bindings: dict[str, str] = json.loads(
                self._bind_file.read_text(encoding="utf-8")
            )
        except Exception:
            self.bindings = {}
        self._pending_file = base / "pending.json"
        try:
            self.pending: dict[str, dict] = json.loads(
                self._pending_file.read_text(encoding="utf-8")
            )
        except Exception:
            self.pending = {}
        self._hits: dict[str, deque] = defaultdict(deque)
        self._cleanup_task: asyncio.Task | None = None
        global _PLUGIN_REF
        _PLUGIN_REF = self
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

    def _reply(self, event: AstrMessageEvent, text: str, *rows: Comp.ActionRow):
        self._maybe_bind(event)
        result = event.chain_result(_md(text, *rows))
        result.use_markdown(True)
        return result

    async def _notify(self, umo: str, text: str, *rows: Comp.ActionRow) -> bool:
        if not umo:
            return False
        try:
            chain = MessageChain(_md(text, *rows))
            chain.use_markdown(True)
            await self.context.send_message(umo, chain)
            return True
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 通知发送失败 {umo}: {exc}")
            return False

    # ---- 待回复状态 ----
    def _save_pending(self) -> None:
        try:
            self._pending_file.write_text(
                json.dumps(self.pending, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            logger.warning(f"[{PLUGIN_NAME}] 保存待回复状态失败")

    def has_pending(self, event: AstrMessageEvent) -> bool:
        uid = str(event.get_sender_id())
        rec = self.pending.get(uid)
        if not rec:
            return False
        if time.time() > float(rec.get("exp", 0)):
            self.pending.pop(uid, None)
            self._save_pending()
            return False
        return True

    def _set_pending(self, uid: str, ticket_id: str) -> None:
        self.pending[uid] = {"ticket": ticket_id, "exp": time.time() + REPLY_TTL}
        self._save_pending()

    def _clear_pending(self, uid: str) -> None:
        if self.pending.pop(uid, None) is not None:
            self._save_pending()

    def _maybe_bind(self, event: AstrMessageEvent) -> None:
        """私聊里自动记住会话，用于后续主动通知。"""
        if self._is_group(event):
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        uid = str(event.get_sender_id())
        if umo and self.bindings.get(uid) != umo:
            self.bindings[uid] = umo
            try:
                self._bind_file.write_text(
                    json.dumps(self.bindings, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                logger.warning(f"[{PLUGIN_NAME}] 保存会话绑定失败")

    async def _notify_user(self, ticket: "Ticket", text: str, *rows: Comp.ActionRow) -> bool:
        targets = [ticket.umo]
        bound = self.bindings.get(ticket.user_id)
        if bound and bound not in targets:
            targets.append(bound)
        results = [await self._notify(t, text, *rows) for t in targets]
        return any(results)

    async def _notify_admin(self, text: str, *rows: Comp.ActionRow) -> bool:
        targets = [self.cfg.admin_umo] if self.cfg.admin_umo else []
        for aid in self.cfg.admin_ids:
            bound = self.bindings.get(aid)
            if bound and bound not in targets:
                targets.append(bound)
        results = [await self._notify(t, text, *rows) for t in targets]
        return any(results)

    # ------------------------------------------------ 指令
    @filter.command("feedback", alias={"工单", "反馈", "ticket"})
    async def cmd_feedback(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            if self.cfg.group_hint:
                yield event.plain_result("请私信我提交工单。")
            return

        payload = _strip(event.message_str)
        if not payload:
            yield self._reply(
                event,
                "## 提交工单\n\n"
                "发送 `/feedback <内容>`\n\n"
                "可选前缀：\n"
                "- `[bug]` `[建议]` `[申诉]`　分类\n"
                "- `!高`　标记优先级\n\n"
                "例如：`/feedback [bug] !高 主城传送卡住`",
                _row(
                    _btn("ticket:my", "我的工单"),
                    _btn("ticket:help", "完整帮助"),
                ),
            )
            return
        if not self._rate_ok(str(event.get_sender_id())):
            yield self._reply(event, "提交太频繁了，稍后再试。")
            return

        body, category, priority = _parse_meta(payload)
        if not body:
            yield self._reply(event, "正文不能为空。")
            return
        if len(body) > self.cfg.max_content:
            yield self._reply(event, f"太长了，控制在 {self.cfg.max_content} 字以内。")
            return

        ticket = await asyncio.to_thread(
            self.store.create,
            str(event.get_sender_id()), event.get_sender_name(),
            str(getattr(event, "unified_msg_origin", "") or ""),
            body, category, priority,
        )
        text = (
            f"## 工单已创建\n\n"
            f"**编号**　`#{ticket.id}`\n"
            f"**分类**　{ticket.category}\n"
            f"**优先级**　{ticket.priority}\n\n"
            f"> 开发者会通过私信回复你。"
        )
        yield self._reply(
            event, text,
            _row(
                _btn(f"ticket:detail:{ticket.id}", "查看详情",
                     style=Comp.Button.Style.PRIMARY),
                _btn("ticket:my", "我的工单"),
            ),
        )
        await self._notify_admin(
            f"## 新工单 `#{ticket.id}`\n\n"
            f"**提交者**　{ticket.user_name}\n"
            f"**分类**　{ticket.category}｜**优先级**　{ticket.priority}\n\n"
            f"{ticket.content[:300]}",
            _row(
                _btn(f"ticket:reply:{ticket.id}", "回复",
                     style=Comp.Button.Style.PRIMARY),
                _btn(f"ticket:detail:{ticket.id}", "查看详情"),
                _btn(f"ticket:close:{ticket.id}", "关闭",
                     style=Comp.Button.Style.DANGER),
            ),
        )

    @filter.command("my", alias={"我的工单"})
    async def cmd_my(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        rows = await asyncio.to_thread(
            self.store.by_user, str(event.get_sender_id()), self.cfg.list_page_size
        )
        if not rows:
            yield self._reply(event, "你还没有工单。发送 `/feedback <内容>` 提交。")
            return
        lines = ["## 我的工单", ""]
        for t in rows:
            lines.append(
                f"- `#{t.id}`　**{STATUS_LABEL.get(t.status, t.status)}**　"
                f"{t.category}/{t.priority}　{t.content[:30]}"
            )
        yield self._reply(event, "\n".join(lines), _row(_btn("ticket:help", "帮助")))

    @filter.command("ticket_detail", alias={"详情", "detail"})
    async def cmd_detail(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        yield await self._detail_result(event, _strip(event.message_str).lstrip("#").strip())

    async def _detail_result(self, event: AstrMessageEvent, target: str):
        if not target:
            return self._reply(event, "用法：`/ticket_detail <编号>`")
        ticket = await asyncio.to_thread(self.store.get, target)
        if ticket is None:
            return self._reply(event, "没找到这个工单。")
        if ticket.user_id != str(event.get_sender_id()) and not self._is_admin(event):
            return self._reply(event, "这不是你的工单。")

        msgs = await asyncio.to_thread(self.store.messages, ticket.id, 20)
        lines = [
            f"## `#{ticket.id}`",
            "",
            f"> **状态**　{STATUS_LABEL.get(ticket.status, ticket.status)}",
            f"> **分类**　{ticket.category}｜**优先级**　{ticket.priority}",
            f"> **创建**　{_fmt_time(ticket.created_at)}",
            "",
            "**对话**",
            "",
        ]
        for m in msgs:
            who = "你" if m["role"] == "user" else "开发者"
            lines.append(f"**{who}**：{m['content'][:200]}")
        rows = []
        if ticket.user_id == str(event.get_sender_id()) or self._is_admin(event):
            rows.append(_btn(f"ticket:close:{ticket.id}", "关闭工单",
                             style=Comp.Button.Style.DANGER))
        if self._is_admin(event):
            rows.append(_btn(f"ticket:reopen:{ticket.id}", "重开",
                             style=Comp.Button.Style.SUCCESS))
        rows.append(_btn(f"ticket:follow:{ticket.id}", "补充说明"))
        rows.append(_btn("ticket:my", "我的工单"))
        return self._reply(event, "\n".join(lines), _row(*rows))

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
            yield self._reply(event, "用法：`/reply <编号> <内容>`")
            return
        ticket = await asyncio.to_thread(self.store.get, target)
        if ticket is None:
            yield self._reply(event, "没找到这个工单。")
            return
        await asyncio.to_thread(
            self.store.add_message, ticket.id,
            str(event.get_sender_id()), event.get_sender_name(), "admin", text,
        )
        sent = await self._notify_user(
            ticket,
            f"## 工单有新回复\n\n"
            f"**编号**　`#{ticket.id}`\n"
            f"**时间**　{_fmt_time(int(time.time()))}\n\n"
            f"{text}\n\n"
            f"> 回复 `/ticket_detail {ticket.id}` 查看完整对话。",
        )
        note = "" if sent else "\n\n> 主动推送失败，请让对方用 `/my` 查看回复。"
        yield self._reply(
            event, f"已回复 `#{ticket.id}`。{note}",
            _row(_btn(f"ticket:detail:{ticket.id}", "查看详情")),
        )

    @filter.command("close", alias={"关闭"})
    async def cmd_close(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        target = _strip(event.message_str).lstrip("#").strip()
        ticket = await asyncio.to_thread(self.store.get, target) if target else None
        if ticket is None:
            yield self._reply(event, "用法：`/close <编号>`")
            return
        if ticket.user_id != str(event.get_sender_id()) and not self._is_admin(event):
            yield self._reply(event, "你没有权限关闭这个工单。")
            return
        await asyncio.to_thread(self.store.set_status, ticket.id, "closed")
        yield self._reply(
            event, f"已关闭 `#{ticket.id}`。",
            _row(_btn("ticket:my", "我的工单")),
        )

    @filter.command("reopen", alias={"重开"})
    async def cmd_reopen(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        target = _strip(event.message_str).lstrip("#").strip()
        ticket = await asyncio.to_thread(self.store.get, target) if target else None
        if ticket is None:
            yield self._reply(event, "用法：`/reopen <编号>`")
            return
        if ticket.user_id != str(event.get_sender_id()) and not self._is_admin(event):
            yield self._reply(event, "你没有权限重开这个工单。")
            return
        await asyncio.to_thread(self.store.set_status, ticket.id, "open")
        yield self._reply(
            event, f"已重开 `#{ticket.id}`。",
            _row(_btn(f"ticket:detail:{ticket.id}", "查看详情")),
        )

    @filter.command("follow", alias={"补充", "追加", "重新提交"})
    async def cmd_follow(self, event: AstrMessageEvent):
        """给已有工单补充内容；若已关闭会一并重开。"""
        if self.cfg.dm_only and self._is_group(event):
            return
        payload = _strip(event.message_str)
        target, _, text = payload.partition(" ")
        target = target.lstrip("#")
        text = text.strip()
        if not target or not text:
            yield self._reply(event, "用法：`/follow <编号> <补充内容>`")
            return
        ticket = await asyncio.to_thread(self.store.get, target)
        if ticket is None:
            yield self._reply(event, "没找到这个工单。")
            return
        if ticket.user_id != str(event.get_sender_id()) and not self._is_admin(event):
            yield self._reply(event, "这不是你的工单。")
            return
        await asyncio.to_thread(
            self.store.add_message, ticket.id,
            str(event.get_sender_id()), event.get_sender_name(), "user", text,
        )
        if ticket.status == "closed":
            await asyncio.to_thread(self.store.set_status, ticket.id, "open")
        yield self._reply(
            event, f"已补充到 `#{ticket.id}`，工单重新进入待处理。",
            _row(_btn(f"ticket:detail:{ticket.id}", "查看详情")),
        )
        await self._notify_admin(
            f"## 工单补充 `#{ticket.id}`\n\n"
            f"**提交者**　{ticket.user_name}\n\n{text[:300]}",
            _row(
                _btn(f"ticket:reply:{ticket.id}", "回复",
                     style=Comp.Button.Style.PRIMARY),
                _btn(f"ticket:detail:{ticket.id}", "查看详情"),
            ),
        )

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
            yield self._reply(event, "没有待处理的工单。")
            return
        lines = [f"## 待处理（{len(rows)}）", ""]
        for t in rows:
            lines.append(
                f"- `#{t.id}`　{t.category}/{t.priority}　{t.content[:30]}"
            )
        yield self._reply(event, "\n".join(lines))

    @filter.command("search", alias={"搜索"})
    async def cmd_search(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        if not self._is_admin(event):
            return
        kw = _strip(event.message_str)
        if not kw:
            yield self._reply(event, "用法：`/search <关键词>`")
            return
        rows = await asyncio.to_thread(self.store.search, kw, self.cfg.list_page_size)
        if not rows:
            yield self._reply(event, f"没搜到「{kw}」。")
            return
        lines = [f"## 搜索「{kw}」", ""]
        for t in rows:
            lines.append(
                f"- `#{t.id}`　**{STATUS_LABEL.get(t.status, t.status)}**　{t.content[:30]}"
            )
        yield self._reply(event, "\n".join(lines))

    @filter.command("ticket_stats", alias={"统计"})
    async def cmd_stats(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        if not self._is_admin(event):
            return
        s = await asyncio.to_thread(self.store.stats)
        yield self._reply(
            event,
            f"## 工单统计\n\n"
            f"- 总数　**{s['total']}**\n"
            f"- 今日　**{s['today']}**\n"
            f"- 待处理　**{s['open']}**\n"
            f"- 已回复　**{s['replied']}**\n"
            f"- 已关闭　**{s['closed']}**",
        )

    @filter.command("ticket_bind", alias={"绑定通知", "bind"})
    async def cmd_bind(self, event: AstrMessageEvent):
        if self._is_group(event):
            yield self._reply(event, "请私聊我发送 `/ticket_bind` 来绑定通知会话。")
            return
        self._maybe_bind(event)
        umo = self.bindings.get(str(event.get_sender_id()), "")
        yield self._reply(event, f"已绑定当前会话：\n\n`{umo}`\n\n后续工单通知会发到这里。")

    @filter.command("ticket_test", alias={"推送自检"})
    async def cmd_test(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            return
        self._maybe_bind(event)
        targets = [self.cfg.admin_umo] if self.cfg.admin_umo else []
        for aid in self.cfg.admin_ids:
            bound = self.bindings.get(aid)
            if bound and bound not in targets:
                targets.append(bound)
        ok = await self._notify_admin(
            "## 工单推送自检\n\n如果你看到这条，说明主动推送正常。"
        )
        yield self._reply(
            event,
            f"推送结果：**{'成功' if ok else '失败'}**\n\n"
            f"目标 {len(targets)} 个：\n"
            + ("\n".join(f"- `{t}`" for t in targets) if targets else "- 无（admin_umo 为空且未绑定）"),
        )

    @filter.command("ticket_help", alias={"工单帮助"})
    async def cmd_help(self, event: AstrMessageEvent):
        if self.cfg.dm_only and self._is_group(event):
            return
        yield self._reply(
            event, self._help(), _row(_btn("ticket:my", "我的工单"))
        )

    # ------------------------------------------------ 按钮回调
    @filter.button_action()
    async def on_button(self, event: AstrMessageEvent):
        interaction = event.get_button_interaction()
        if interaction is None:
            return
        action_id = interaction.action_id or ""
        if not action_id.startswith("ticket:"):
            return
        if self.cfg.dm_only and self._is_group(event):
            return

        parts = action_id.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "my":
            async for res in self.cmd_my(event):
                yield res
            return
        if action == "help":
            yield self._reply(event, self._help())
            return
        if action == "reply" and len(parts) >= 3:
            if not self._is_admin(event):
                yield self._reply(event, "只有管理员可以回复工单。")
                return
            self._set_pending(str(event.get_sender_id()), parts[2])
            yield self._reply(
                event,
                f"正在回复 `#{parts[2]}`。\n\n"
                f"请直接发送回复内容（{REPLY_TTL // 60} 分钟内有效），发送 `/cancel` 取消。",
                _row(_btn("ticket:cancel", "取消", style=Comp.Button.Style.DANGER)),
            )
            return
        if action == "cancel":
            self._clear_pending(str(event.get_sender_id()))
            yield self._reply(event, "已取消回复。")
            return
        if action == "follow" and len(parts) >= 3:
            yield self._reply(
                event,
                f"发送 `/follow {parts[2]} <补充内容>` 即可追加说明；已关闭的工单会自动重开。",
            )
            return
        if action in ("detail", "close", "reopen") and len(parts) >= 3:
            ticket_id = parts[2]
            if action == "detail":
                yield await self._detail_result(event, ticket_id)
                return
            ticket = await asyncio.to_thread(self.store.get, ticket_id)
            if ticket is None:
                yield self._reply(event, "没找到这个工单。")
                return
            if action == "close":
                if ticket.user_id != str(event.get_sender_id()) and not self._is_admin(event):
                    yield self._reply(event, "你没有权限关闭这个工单。")
                    return
                await asyncio.to_thread(self.store.set_status, ticket.id, "closed")
                yield self._reply(
                    event, f"已关闭 `#{ticket.id}`。",
                    _row(_btn("ticket:my", "我的工单")),
                )
                return
            if action == "reopen":
                if not self._is_admin(event):
                    yield self._reply(event, "只有管理员可以重开。")
                    return
                await asyncio.to_thread(self.store.set_status, ticket.id, "open")
                yield self._reply(
                    event, f"已重开 `#{ticket.id}`。",
                    _row(_btn(f"ticket:detail:{ticket.id}", "查看详情")),
                )

    @filter.custom_filter(PendingReplyFilter, False)
    async def on_pending_message(self, event: AstrMessageEvent):
        """待回复状态下，把管理员的下一句话当作回复内容。"""
        uid = str(event.get_sender_id())
        text = (event.message_str or "").strip()
        if text in ("/cancel", "取消", "/退出"):
            self._clear_pending(uid)
            yield self._reply(event, "已取消回复。")
            return
        if not text or text.startswith("/"):
            return
        rec = self.pending.get(uid) or {}
        tid = rec.get("ticket")
        ticket = await asyncio.to_thread(self.store.get, tid) if tid else None
        if ticket is None:
            self._clear_pending(uid)
            yield self._reply(event, "工单不存在，已退出回复状态。")
            return
        if len(text) > self.cfg.max_content:
            yield self._reply(event, f"太长了，控制在 {self.cfg.max_content} 字以内。")
            return

        await asyncio.to_thread(
            self.store.add_message, ticket.id,
            uid, event.get_sender_name(), "admin", text,
        )
        self._clear_pending(uid)
        sent = await self._notify_user(
            ticket,
            f"## 工单有新回复\n\n"
            f"**编号**　`#{ticket.id}`\n"
            f"**时间**　{_fmt_time(int(time.time()))}\n\n"
            f"{text}\n\n"
            f"> 回复 `/ticket_detail {ticket.id}` 查看完整对话。",
            _row(_btn(f"ticket:detail:{ticket.id}", "查看详情")),
        )
        note = "" if sent else "\n\n> 主动推送失败，请让对方用 `/my` 查看。"
        yield self._reply(
            event, f"已回复 `#{ticket.id}`。{note}",
            _row(_btn(f"ticket:detail:{ticket.id}", "查看详情")),
        )

    @staticmethod
    def _help() -> str:
        return "\n".join([
            "## 私信工单",
            "",
            "- `/feedback <内容>`　提交工单",
            "  可加前缀 `[bug]` 分类、`!高` 优先级",
            "- `/my`　我的工单",
            "- `/ticket_detail <编号>`　工单详情",
            "- `/follow <编号> <内容>`　补充说明 / 重新提交",
            "- `/close <编号>`　关闭工单",
            "- `/reopen <编号>`　重开（本人或管理员）",
            "",
            "**管理员**",
            "",
            "- 点通知里的「回复」按钮，直接发下一句话即可",
            "- `/reply <编号> <内容>`　回复并私信通知",
            "- `/reopen <编号>`　重开",
            "- `/pending`　待处理",
            "- `/search <关键词>`　搜索",
            "- `/ticket_stats`　统计",
            "- `/ticket_bind`　绑定当前私聊为通知会话",
            "- `/ticket_test`　主动推送自检",
        ])