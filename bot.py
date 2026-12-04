import asyncio
import datetime
import logging
import os
import re
import sqlite3
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("cottaven_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SYS_ADMIN_RAW = os.getenv("SYS_ADMIN", "").strip()
ADMIN_CHAT_RAW = os.getenv("ADMIN_CHAT", "").strip()
DB_PATH = os.getenv("DB_PATH", "cottaven_rooms.db").strip()

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных окружения!")

SYS_ADMIN_ID: Optional[int] = int(SYS_ADMIN_RAW) if SYS_ADMIN_RAW.lstrip("-").isdigit() else None
ADMIN_CHAT_ID: Optional[int] = int(ADMIN_CHAT_RAW) if ADMIN_CHAT_RAW.lstrip("-").isdigit() else None


def norm_username(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = raw.strip().lstrip("@").lower()
    return cleaned or None


def format_duration(seconds: int) -> str:
    if seconds < 0:
        seconds = 0
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bot_roles (
                    user_id INTEGER,
                    username TEXT,
                    role TEXT NOT NULL,
                    UNIQUE(role, user_id),
                    UNIQUE(role, username)
                );

                CREATE TABLE IF NOT EXISTS banned_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    username TEXT,
                    reason TEXT,
                    created_by INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS invite_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    invite_link TEXT NOT NULL UNIQUE,
                    target_username TEXT NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    used_by INTEGER,
                    used_at INTEGER,
                    status TEXT NOT NULL DEFAULT 'active'
                );

                CREATE TABLE IF NOT EXISTS rooms (
                    room_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    chat_id INTEGER NOT NULL UNIQUE,
                    thread_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'free',
                    host_id INTEGER,
                    host_username TEXT,
                    started_at INTEGER,
                    panel_message_id INTEGER
                );

                CREATE TABLE IF NOT EXISTS room_members (
                    room_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    joined_at INTEGER NOT NULL,
                    PRIMARY KEY (room_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS scheduled_briefings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id INTEGER NOT NULL,
                    room_chat_id INTEGER NOT NULL,
                    room_title TEXT NOT NULL,
                    host_id INTEGER NOT NULL,
                    host_username TEXT,
                    usernames_json TEXT NOT NULL,
                    run_at INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                """
            )
            if SYS_ADMIN_ID:
                conn.execute(
                    "INSERT OR IGNORE INTO bot_roles (user_id, username, role) VALUES (?, NULL, 'admin')",
                    (SYS_ADMIN_ID,),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO bot_roles (user_id, username, role) VALUES (?, NULL, 'host')",
                    (SYS_ADMIN_ID,),
                )

    def set_setting(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_setting(self, key: str) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def get_notify_topic_id(self) -> Optional[int]:
        val = self.get_setting("notify_topic_id")
        if val and val.isdigit() and int(val) > 0:
            return int(val)
        return None

    def add_role(self, role: str, user_id: Optional[int], username: Optional[str]) -> None:
        u_norm = norm_username(username)
        with self._conn() as conn:
            if user_id is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO bot_roles (user_id, username, role) VALUES (?, ?, ?)",
                    (user_id, u_norm, role),
                )
                if u_norm:
                    conn.execute(
                        "UPDATE bot_roles SET username = ? WHERE role = ? AND user_id = ?",
                        (u_norm, role, user_id),
                    )
            elif u_norm:
                conn.execute(
                    "INSERT OR IGNORE INTO bot_roles (user_id, username, role) VALUES (NULL, ?, ?)",
                    (u_norm, role),
                )

    def remove_role(self, role: str, user_id: Optional[int], username: Optional[str]) -> bool:
        u_norm = norm_username(username)
        with self._conn() as conn:
            if user_id is not None:
                if SYS_ADMIN_ID and user_id == SYS_ADMIN_ID:
                    return False
                cur = conn.execute(
                    "DELETE FROM bot_roles WHERE role = ? AND user_id = ?",
                    (role, user_id),
                )
                return cur.rowcount > 0
            if u_norm:
                cur = conn.execute(
                    "DELETE FROM bot_roles WHERE role = ? AND username = ?",
                    (role, u_norm),
                )
                return cur.rowcount > 0
        return False

    def list_roles(self, role: str) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT user_id, username FROM bot_roles WHERE role = ? ORDER BY rowid ASC",
                (role,),
            ).fetchall()

    def add_ban_record(
        self,
        user_id: Optional[int],
        username: Optional[str],
        created_by: int,
        reason: Optional[str] = None,
    ) -> None:
        u_norm = norm_username(username)
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        with self._conn() as conn:
            existing = None
            if user_id is not None and u_norm:
                existing = conn.execute(
                    "SELECT id FROM banned_users WHERE user_id = ? OR username = ?",
                    (user_id, u_norm),
                ).fetchone()
            elif user_id is not None:
                existing = conn.execute(
                    "SELECT id FROM banned_users WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
            elif u_norm:
                existing = conn.execute(
                    "SELECT id FROM banned_users WHERE username = ?",
                    (u_norm,),
                ).fetchone()

            if existing:
                conn.execute(
                    """
                    UPDATE banned_users
                    SET user_id = COALESCE(?, user_id),
                        username = COALESCE(?, username),
                        reason = COALESCE(?, reason),
                        created_by = ?,
                        created_at = ?
                    WHERE id = ?
                    """,
                    (user_id, u_norm, reason, created_by, now, existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO banned_users (user_id, username, reason, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user_id, u_norm, reason, created_by, now),
                )

    def remove_ban_record(self, user_id: Optional[int], username: Optional[str]) -> bool:
        u_norm = norm_username(username)
        with self._conn() as conn:
            if user_id is not None and u_norm:
                cur = conn.execute(
                    "DELETE FROM banned_users WHERE user_id = ? OR username = ?",
                    (user_id, u_norm),
                )
                return cur.rowcount > 0
            if user_id is not None:
                cur = conn.execute("DELETE FROM banned_users WHERE user_id = ?", (user_id,))
                return cur.rowcount > 0
            if u_norm:
                cur = conn.execute("DELETE FROM banned_users WHERE username = ?", (u_norm,))
                return cur.rowcount > 0
        return False

    def is_user_banned(self, user_id: Optional[int], username: Optional[str] = None) -> bool:
        u_norm = norm_username(username)
        with self._conn() as conn:
            if user_id is not None:
                row = conn.execute(
                    "SELECT id, username FROM banned_users WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                if row:
                    if u_norm and row["username"] != u_norm:
                        conn.execute(
                            "UPDATE banned_users SET username = ? WHERE id = ?",
                            (u_norm, row["id"]),
                        )
                    return True
            if u_norm:
                row = conn.execute(
                    "SELECT id, user_id FROM banned_users WHERE username = ?",
                    (u_norm,),
                ).fetchone()
                if row:
                    if user_id is not None and row["user_id"] is None:
                        conn.execute(
                            "UPDATE banned_users SET user_id = ? WHERE id = ?",
                            (user_id, row["id"]),
                        )
                    return True
        return False

    def sync_user_id_by_username(self, user_id: int, username: Optional[str]) -> None:
        u_norm = norm_username(username)
        if not u_norm:
            return
        with self._conn() as conn:
            conn.execute(
                "UPDATE bot_roles SET user_id = ? WHERE username = ? AND user_id IS NULL",
                (user_id, u_norm),
            )
            conn.execute(
                "UPDATE banned_users SET user_id = ? WHERE username = ? AND user_id IS NULL",
                (user_id, u_norm),
            )

    def is_sys_admin(self, user_id: Optional[int]) -> bool:
        return bool(user_id and SYS_ADMIN_ID and user_id == SYS_ADMIN_ID)

    def is_bot_admin(self, user_id: Optional[int], username: Optional[str] = None) -> bool:
        if not user_id and not username:
            return False
        if self.is_sys_admin(user_id):
            return True
        u_norm = norm_username(username)
        with self._conn() as conn:
            if user_id:
                row = conn.execute(
                    "SELECT 1 FROM bot_roles WHERE role = 'admin' AND user_id = ?",
                    (user_id,),
                ).fetchone()
                if row:
                    return True
            if u_norm:
                row = conn.execute(
                    "SELECT 1 FROM bot_roles WHERE role = 'admin' AND username = ?",
                    (u_norm,),
                ).fetchone()
                if row:
                    return True
        return False

    def is_host(self, user_id: Optional[int], username: Optional[str] = None) -> bool:
        if self.is_bot_admin(user_id, username):
            return True
        u_norm = norm_username(username)
        with self._conn() as conn:
            if user_id:
                row = conn.execute(
                    "SELECT 1 FROM bot_roles WHERE role = 'host' AND user_id = ?",
                    (user_id,),
                ).fetchone()
                if row:
                    return True
            if u_norm:
                row = conn.execute(
                    "SELECT 1 FROM bot_roles WHERE role = 'host' AND username = ?",
                    (u_norm,),
                ).fetchone()
                if row:
                    return True
        return False

    def add_invite_link(
        self,
        chat_id: int,
        invite_link: str,
        target_username: str,
        created_by: int,
    ) -> None:
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO invite_links (chat_id, invite_link, target_username, created_by, created_at, status)
                VALUES (?, ?, ?, ?, ?, 'active')
                """,
                (chat_id, invite_link, norm_username(target_username), created_by, now),
            )

    def get_invite_by_link(self, invite_link: str) -> Optional[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM invite_links WHERE invite_link = ?",
                (invite_link,),
            ).fetchone()

    def mark_invite_used(self, invite_id: int, used_by: int) -> None:
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        with self._conn() as conn:
            conn.execute(
                "UPDATE invite_links SET status = 'used', used_by = ?, used_at = ? WHERE id = ?",
                (used_by, now, invite_id),
            )

    def upsert_room(self, chat_id: int, title: str, thread_id: Optional[int]) -> int:
        with self._conn() as conn:
            existing = conn.execute("SELECT room_id FROM rooms WHERE chat_id = ?", (chat_id,)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE rooms SET title = ?, thread_id = ? WHERE chat_id = ?",
                    (title, thread_id, chat_id),
                )
                return int(existing["room_id"])
            cur = conn.execute(
                "INSERT INTO rooms (title, chat_id, thread_id, status) VALUES (?, ?, ?, 'free')",
                (title, chat_id, thread_id),
            )
            return int(cur.lastrowid)

    def list_rooms(self) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute("SELECT * FROM rooms ORDER BY room_id ASC").fetchall()

    def get_room(self, room_id: int) -> Optional[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute("SELECT * FROM rooms WHERE room_id = ?", (room_id,)).fetchone()

    def get_room_by_chat(self, chat_id: int) -> Optional[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute("SELECT * FROM rooms WHERE chat_id = ?", (chat_id,)).fetchone()

    def occupy_room(self, room_id: int, host_id: int, host_username: Optional[str]) -> bool:
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        with self._conn() as conn:
            row = conn.execute("SELECT status FROM rooms WHERE room_id = ?", (room_id,)).fetchone()
            if not row or row["status"] != "free":
                return False
            conn.execute(
                """
                UPDATE rooms
                SET status = 'occupied', host_id = ?, host_username = ?, started_at = ?
                WHERE room_id = ?
                """,
                (host_id, norm_username(host_username), now, room_id),
            )
            return True

    def set_panel_message_id(self, room_id: int, message_id: Optional[int]) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE rooms SET panel_message_id = ? WHERE room_id = ?",
                (message_id, room_id),
            )

    def release_room(self, room_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE rooms
                SET status = 'free', host_id = NULL, host_username = NULL, started_at = NULL, panel_message_id = NULL
                WHERE room_id = ?
                """,
                (room_id,),
            )
            conn.execute("DELETE FROM room_members WHERE room_id = ?", (room_id,))

    def delete_room(self, room_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM rooms WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM room_members WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM scheduled_briefings WHERE room_id = ?", (room_id,))
            return cur.rowcount > 0

    def add_room_member(self, room_id: int, user_id: int, username: Optional[str]) -> None:
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO room_members (room_id, user_id, username, joined_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(room_id, user_id) DO UPDATE SET username = excluded.username
                """,
                (room_id, user_id, norm_username(username), now),
            )

    def remove_room_member(self, room_id: int, user_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM room_members WHERE room_id = ? AND user_id = ?",
                (room_id, user_id),
            )

    def get_room_members(self, room_id: int) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM room_members WHERE room_id = ?",
                (room_id,),
            ).fetchall()

    def add_scheduled_briefing(
        self,
        room_id: int,
        room_chat_id: int,
        room_title: str,
        host_id: int,
        host_username: Optional[str],
        usernames_csv: str,
        run_at: int,
    ) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO scheduled_briefings
                (room_id, room_chat_id, room_title, host_id, host_username, usernames_json, run_at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    room_id,
                    room_chat_id,
                    room_title,
                    host_id,
                    norm_username(host_username),
                    usernames_csv,
                    run_at,
                ),
            )
            return int(cur.lastrowid)

    def get_due_briefings(self, now_ts: int) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM scheduled_briefings WHERE status = 'pending' AND run_at <= ? ORDER BY run_at ASC",
                (now_ts,),
            ).fetchall()

    def mark_briefing_sent(self, briefing_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE scheduled_briefings SET status = 'sent' WHERE id = ?",
                (briefing_id,),
            )


db = Database(DB_PATH)
router = Router()


class FlowStates(StatesGroup):
    waiting_link_target = State()
    waiting_briefing_users = State()
    waiting_briefing_delay = State()


def get_room_display_number(room_id: int) -> int:
    rooms = db.list_rooms()
    for idx, r in enumerate(rooms, start=1):
        if int(r["room_id"]) == room_id:
            return idx
    return room_id


def parse_ban_args(arg_text: Optional[str]) -> tuple[Optional[int], Optional[str], Optional[str]]:
    if not arg_text:
        return None, None, None
    tokens = arg_text.strip().split()
    user_id: Optional[int] = None
    username: Optional[str] = None
    reason_parts: list[str] = []

    for tok in tokens:
        if tok.lstrip("-").isdigit() and user_id is None:
            user_id = int(tok)
        elif tok.startswith("@") and username is None:
            username = norm_username(tok)
        else:
            reason_parts.append(tok)

    reason = " ".join(reason_parts).strip() or None
    return user_id, username, reason


def parse_target_arg(arg_text: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    if not arg_text:
        return None, None
    token = arg_text.strip().split()[0]
    if token.lstrip("-").isdigit():
        return int(token), None
    return None, norm_username(token)


def format_role_entry(row: sqlite3.Row) -> str:
    uid = row["user_id"]
    uname = row["username"]
    parts: list[str] = []
    if uname:
        parts.append(f"@{uname}")
    if uid is not None:
        parts.append(f"<code>{uid}</code>")
    if not parts:
        parts.append("неизвестно")
    line = " · ".join(parts)
    if uid is not None and SYS_ADMIN_ID and int(uid) == SYS_ADMIN_ID:
        line += " [SYS_ADMIN]"
    return f"• {line}"


async def ban_user_in_chat(bot: Bot, chat_id: int, user_id: int) -> bool:
    if db.is_sys_admin(user_id):
        return False
    try:
        await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        return True
    except Exception as exc:
        logger.warning("Не удалось забанить %s в чате %s: %s", user_id, chat_id, exc)
        return False


async def unban_user_in_chat(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        await bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True)
        return True
    except Exception as exc:
        logger.warning("Не удалось разбанить %s в чате %s: %s", user_id, chat_id, exc)
        return False


async def kick_without_ban(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        await bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True)
        return True
    except Exception as exc:
        logger.warning("Не удалось кикнуть %s из чата %s: %s", user_id, chat_id, exc)
        return False


async def enforce_ban_on_join(bot: Bot, chat_id: int, user_id: Optional[int], username: Optional[str]) -> bool:
    if not db.is_user_banned(user_id, username):
        return False
    if user_id and not db.is_sys_admin(user_id):
        await ban_user_in_chat(bot, chat_id, user_id)
        room = db.get_room_by_chat(chat_id)
        if room:
            db.remove_room_member(int(room["room_id"]), user_id)
        return True
    return False


def build_rooms_keyboard() -> InlineKeyboardMarkup:
    rooms = db.list_rooms()
    rows: list[list[InlineKeyboardButton]] = []
    for idx, r in enumerate(rooms, start=1):
        status_label = "СВОБОДНА" if r["status"] == "free" else f"ЗАНЯТА (@{r['host_username'] or r['host_id']})"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"#{idx} · {r['title']} [{status_label}]",
                    callback_data=f"occupy:{r['room_id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="Обновить список", callback_data="refresh_rooms")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_room_panel_keyboard(room_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Пригласить", callback_data=f"panel_invite:{room_id}"),
                InlineKeyboardButton(text="Освободить комнату", callback_data=f"panel_free:{room_id}"),
            ]
        ]
    )


async def send_room_panel(bot: Bot, room: sqlite3.Row) -> None:
    now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    started_at = room["started_at"] or now_ts
    elapsed = format_duration(now_ts - started_at)
    host_tag = f"@{room['host_username']}" if room["host_username"] else f"ID {room['host_id']}"
    display_num = get_room_display_number(int(room["room_id"]))

    text = (
        f"<b>КОМНАТА #{display_num} · {room['title']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Статус:</b> ЗАНЯТА\n"
        f"<b>Хост:</b> {host_tag} (<code>{room['host_id']}</code>)\n"
        f"<b>Таймер сессии:</b> <code>{elapsed}</code>\n\n"
        f"Выберите действие на панели управления:"
    )
    msg = await bot.send_message(
        chat_id=room["chat_id"],
        message_thread_id=room["thread_id"],
        text=text,
        reply_markup=build_room_panel_keyboard(int(room["room_id"])),
    )
    db.set_panel_message_id(int(room["room_id"]), msg.message_id)


async def notify_admin_topic(bot: Bot, text: str) -> None:
    if not ADMIN_CHAT_ID:
        return
    topic_id = db.get_notify_topic_id()
    try:
        await bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            message_thread_id=topic_id,
            text=text,
        )
    except Exception as exc:
        logger.warning("Ошибка отправки в топик %s чата %s: %s", topic_id, ADMIN_CHAT_ID, exc)


async def create_personal_request_link(
    bot: Bot,
    target_chat_id: int,
    target_username: str,
    created_by: int,
) -> str:
    u_norm = norm_username(target_username)
    if not u_norm:
        raise ValueError("Некорректный юзернейм")
    invite = await bot.create_chat_invite_link(
        chat_id=target_chat_id,
        name=f"req_{u_norm[:20]}",
        creates_join_request=True,
    )
    db.add_invite_link(
        chat_id=target_chat_id,
        invite_link=invite.invite_link,
        target_username=u_norm,
        created_by=created_by,
    )
    return invite.invite_link


async def dispatch_briefing_now(
    bot: Bot,
    room_id: int,
    room_chat_id: int,
    room_title: str,
    host_id: int,
    host_username: Optional[str],
    usernames: list[str],
    deliver_chat_id: int,
    deliver_thread_id: Optional[int] = None,
) -> None:
    generated: list[tuple[str, str]] = []
    errors: list[str] = []

    for u in usernames:
        try:
            link = await create_personal_request_link(
                bot=bot,
                target_chat_id=room_chat_id,
                target_username=u,
                created_by=host_id,
            )
            generated.append((u, link))
        except Exception as exc:
            logger.warning("Ошибка создания ссылки для @%s в чате %s: %s", u, room_chat_id, exc)
            errors.append(f"@{u} ({exc})")

    display_num = get_room_display_number(room_id)
    host_label = f"@{host_username}" if host_username else f"ID {host_id}"
    lines_host = [
        f"<b>ПРОФИЛАКТИЧЕСКАЯ БЕСЕДА · КОМНАТА #{display_num} ({room_title})</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"<b>Хост:</b> {host_label}",
    ]
    if generated:
        lines_host.append("<b>Персональные ссылки (только с заявкой):</b>")
        for u, link in generated:
            lines_host.append(f"• @{u}: {link}")
    if errors:
        lines_host.append("<b>Ошибки создания ссылок:</b>")
        for err in errors:
            lines_host.append(f"• {err}")

    await bot.send_message(
        chat_id=deliver_chat_id,
        message_thread_id=deliver_thread_id,
        text="\n".join(lines_host),
        disable_web_page_preview=True,
    )

    if generated:
        users_list_str = ", ".join(f"@{u}" for u, _ in generated)
        admin_text = (
            f"<b>НАЗНАЧЕНА ПРОФИЛАКТИЧЕСКАЯ БЕСЕДА</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Комната:</b> #{display_num} · {room_title}\n"
            f"<b>Хост:</b> {host_label} (<code>{host_id}</code>)\n"
            f"<b>Участники:</b> {users_list_str}"
        )
        await notify_admin_topic(bot, admin_text)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    db.sync_user_id_by_username(user.id, user.username)

    if not db.is_host(user.id, user.username):
        await message.answer(
            "<b>Доступ ограничен</b>\n"
            "Занимать комнаты и управлять панелью могут только хосты из белого списка и администраторы бота.\n"
            "Список доступных команд: <code>/help</code>"
        )
        return

    rooms = db.list_rooms()
    if not rooms:
        await message.answer(
            "<b>Главное меню</b>\n"
            "Список комнат пока пуст. Добавьте комнату командой <code>/SC</code> внутри нужного чата."
        )
        return

    await message.answer(
        "<b>Главное меню комнат</b>\n"
        "Выберите свободную комнату, чтобы занять её:",
        reply_markup=build_rooms_keyboard(),
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    db.sync_user_id_by_username(user.id, user.username)

    is_sys = db.is_sys_admin(user.id)
    is_admin = db.is_bot_admin(user.id, user.username)
    is_host_user = db.is_host(user.id, user.username)

    lines: list[str] = ["<b>СПРАВКА ПО КОМАНДАМ</b>", "━━━━━━━━━━━━━━━━━━━━"]

    if is_sys:
        lines.append("<b>Уровень допуска:</b> Системный администратор")
    elif is_admin:
        lines.append("<b>Уровень допуска:</b> Администратор бота")
    elif is_host_user:
        lines.append("<b>Уровень допуска:</b> Хост")
    else:
        lines.append("<b>Уровень допуска:</b> Пользователь")

    lines.append("")
    lines.append("<b>Общие команды:</b>")
    lines.append("• <code>/start</code> — открыть меню комнат (для хостов и администраторов)")
    lines.append("• <code>/help</code> — показать доступные вам команды")

    if is_host_user and not is_admin:
        lines.append("")
        lines.append("<b>Команды хоста:</b>")
        lines.append("• <code>/HP</code> — открыть панель управления комнатой")
        lines.append("• <code>/DS [@username / id или реплай]</code> — удалить участника без ЧС")

    if is_admin:
        lines.append("")
        lines.append("<b>Комнаты и управление сессией:</b>")
        lines.append("• <code>/SC [название]</code> — зарегистрировать или обновить комнату")
        lines.append("• <code>/DC [номер]</code> — удалить комнату из списка")
        lines.append("• <code>/HP</code> — открыть панель управления комнатой")
        lines.append("• <code>/DS [@username / id или реплай]</code> — удалить участника без ЧС")

        lines.append("")
        lines.append("<b>Ссылки, оповещения и блокировки:</b>")
        lines.append("• <code>/link [@username]</code> — создать персональную ссылку с заявкой")
        lines.append("• <code>/STN</code> — задать топик для оповещений в чате администрации")
        lines.append("• <code>/BU [@username] [id] [причина]</code> — выдать автобан (при входе и возврате)")
        lines.append("• <code>/UBU [@username / id]</code> — снять автобан с пользователя")

        lines.append("")
        lines.append("<b>Управление хостами:</b>")
        lines.append("• <code>/AH [@username / id]</code> — добавить в белый список хостов")
        lines.append("• <code>/RH [@username / id]</code> — убрать из белого списка хостов")
        lines.append("• <code>/HL</code> — посмотреть белый список хостов")
        lines.append("• <code>/AL</code> — посмотреть список администраторов бота")

    if is_sys:
        lines.append("")
        lines.append("<b>Системный администратор:</b>")
        lines.append("• <code>/AD [@username / id]</code> — выдать права администратора бота")
        lines.append("• <code>/RA [@username / id]</code> — снять права администратора бота")

    await message.reply("\n".join(lines))


@router.message(Command("BU"))
async def cmd_bu(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return

    parts = (message.text or "").split(maxsplit=1)
    target_id, target_u, reason = parse_ban_args(parts[1] if len(parts) > 1 else None)

    if not target_id and not target_u and message.reply_to_message and message.reply_to_message.from_user:
        rep_user = message.reply_to_message.from_user
        target_id = rep_user.id
        target_u = norm_username(rep_user.username)

    if not target_id and not target_u:
        await message.reply(
            "Использование: <code>/BU @username</code>, <code>/BU 123456789</code> или <code>/BU @username 123456789</code>"
        )
        return

    if target_id and db.is_sys_admin(target_id):
        await message.reply("Нельзя заблокировать системного администратора.")
        return

    db.add_ban_record(user_id=target_id, username=target_u, created_by=user.id, reason=reason)

    banned_now_chats: list[str] = []
    candidate_chats: set[int] = set()
    if message.chat.type != "private":
        candidate_chats.add(message.chat.id)
    for r in db.list_rooms():
        candidate_chats.add(int(r["chat_id"]))
    if ADMIN_CHAT_ID:
        candidate_chats.add(ADMIN_CHAT_ID)

    if target_id:
        for cid in candidate_chats:
            if await ban_user_in_chat(message.bot, cid, target_id):
                banned_now_chats.append(str(cid))
        for r in db.list_rooms():
            db.remove_room_member(int(r["room_id"]), target_id)

    info_parts: list[str] = []
    if target_u:
        info_parts.append(f"@{target_u}")
    if target_id:
        info_parts.append(f"<code>{target_id}</code>")

    reply_lines = [
        "<b>Пользователь добавлен в автобан (Чёрный список)</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"<b>Цель:</b> {' · '.join(info_parts)}",
        "<b>Режим:</b> блокировка в ЧС при входе и любом повторном возвращении",
    ]
    if reason:
        reply_lines.append(f"<b>Причина:</b> {reason}")
    if banned_now_chats:
        reply_lines.append(f"<b>Забанен сейчас в чатах:</b> <code>{', '.join(banned_now_chats)}</code>")

    await message.reply("\n".join(reply_lines))


@router.message(Command("UBU"))
async def cmd_ubu(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return

    parts = (message.text or "").split(maxsplit=1)
    target_id, target_u = parse_target_arg(parts[1] if len(parts) > 1 else None)
    if not target_id and not target_u:
        await message.reply("Использование: <code>/UBU @username</code> или <code>/UBU 123456789</code>")
        return

    removed = db.remove_ban_record(target_id, target_u)
    unbanned_chats: list[str] = []
    if target_id:
        candidate_chats: set[int] = set()
        if message.chat.type != "private":
            candidate_chats.add(message.chat.id)
        for r in db.list_rooms():
            candidate_chats.add(int(r["chat_id"]))
        for cid in candidate_chats:
            if await unban_user_in_chat(message.bot, cid, target_id):
                unbanned_chats.append(str(cid))

    label = f"@{target_u}" if target_u else f"<code>{target_id}</code>"
    if removed or unbanned_chats:
        text = f"Автобан снят для {label}."
        if unbanned_chats:
            text += f"\nСнят бан в чатах: <code>{', '.join(unbanned_chats)}</code>"
        await message.reply(text)
    else:
        await message.reply(f"Запись об автобане для {label} не найдена.")


@router.message(Command("STN"))
async def cmd_stn(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return
    topic_id = message.message_thread_id
    db.set_setting("notify_topic_id", str(topic_id) if topic_id else "0")
    await message.reply(
        f"<b>Топик оповещений сохранён</b>\n"
        f"Чат: <code>{message.chat.id}</code>\n"
        f"Топик ID: <code>{topic_id or 'Основной чат'}</code>"
    )


@router.message(Command("AD"))
async def cmd_ad(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_sys_admin(user.id):
        await message.reply("Команда <code>/AD</code> доступна только системному администратору.")
        return
    parts = (message.text or "").split(maxsplit=1)
    target_id, target_u = parse_target_arg(parts[1] if len(parts) > 1 else None)
    if not target_id and not target_u:
        await message.reply("Использование: <code>/AD @username</code> или <code>/AD user_id</code>")
        return
    db.add_role("admin", target_id, target_u)
    db.add_role("host", target_id, target_u)
    label = f"@{target_u}" if target_u else f"<code>{target_id}</code>"
    await message.reply(f"Пользователь {label} добавлен в <b>администраторы бота</b>.")


@router.message(Command("RA"))
async def cmd_ra(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_sys_admin(user.id):
        await message.reply("Команда <code>/RA</code> доступна только системному администратору.")
        return
    parts = (message.text or "").split(maxsplit=1)
    target_id, target_u = parse_target_arg(parts[1] if len(parts) > 1 else None)
    if not target_id and not target_u:
        await message.reply("Использование: <code>/RA @username</code> или <code>/RA user_id</code>")
        return
    if target_id and db.is_sys_admin(target_id):
        await message.reply("Нельзя снять права у системного администратора.")
        return
    label = f"@{target_u}" if target_u else f"<code>{target_id}</code>"
    if db.remove_role("admin", target_id, target_u):
        await message.reply(f"Права администратора бота сняты с пользователя {label}.")
    else:
        await message.reply(f"Пользователь {label} не найден среди администраторов бота.")


@router.message(Command("AL"))
async def cmd_al(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return
    rows = db.list_roles("admin")
    if not rows:
        await message.reply("<b>Список администраторов бота</b>\nСписок пуст.")
        return
    lines = ["<b>Список администраторов бота</b>", "━━━━━━━━━━━━━━━━━━━━"]
    lines.extend(format_role_entry(r) for r in rows)
    await message.reply("\n".join(lines))


@router.message(Command("AH"))
async def cmd_ah(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return
    parts = (message.text or "").split(maxsplit=1)
    target_id, target_u = parse_target_arg(parts[1] if len(parts) > 1 else None)
    if not target_id and not target_u:
        await message.reply("Использование: <code>/AH @username</code> или <code>/AH user_id</code>")
        return
    db.add_role("host", target_id, target_u)
    label = f"@{target_u}" if target_u else f"<code>{target_id}</code>"
    await message.reply(f"Пользователь {label} добавлен в <b>белый список хостов</b>.")


@router.message(Command("RH"))
async def cmd_rh(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return
    parts = (message.text or "").split(maxsplit=1)
    target_id, target_u = parse_target_arg(parts[1] if len(parts) > 1 else None)
    if not target_id and not target_u:
        await message.reply("Использование: <code>/RH @username</code> или <code>/RH user_id</code>")
        return
    if target_id and db.is_sys_admin(target_id):
        await message.reply("Нельзя удалить системного администратора из хостов.")
        return
    label = f"@{target_u}" if target_u else f"<code>{target_id}</code>"
    if db.remove_role("host", target_id, target_u):
        await message.reply(f"Пользователь {label} удалён из белого списка хостов.")
    else:
        await message.reply(f"Пользователь {label} не найден в белом списке хостов.")


@router.message(Command("HL"))
async def cmd_hl(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return
    rows = db.list_roles("host")
    if not rows:
        await message.reply("<b>Белый список хостов</b>\nСписок пуст.")
        return
    lines = ["<b>Белый список хостов</b>", "━━━━━━━━━━━━━━━━━━━━"]
    lines.extend(format_role_entry(r) for r in rows)
    await message.reply("\n".join(lines))


@router.message(Command("SC"))
async def cmd_sc(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return
    if message.chat.type == "private":
        await message.reply("Команду <code>/SC</code> нужно вызывать внутри группы/супергруппы комнаты.")
        return

    parts = (message.text or "").split(maxsplit=1)
    custom_title = (
        parts[1].strip()
        if len(parts) > 1 and parts[1].strip()
        else (message.chat.title or f"Чат {message.chat.id}")
    )
    room_id = db.upsert_room(
        chat_id=message.chat.id,
        title=custom_title,
        thread_id=message.message_thread_id,
    )
    display_num = get_room_display_number(room_id)
    await message.reply(
        f"<b>Комната зарегистрирована</b>\n"
        f"Номер: <b>#{display_num}</b>\n"
        f"Название: <b>{custom_title}</b>\n"
        f"Chat ID: <code>{message.chat.id}</code>"
    )


@router.message(Command("DC"))
async def cmd_dc(message: Message) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return

    parts = (message.text or "").split(maxsplit=1)
    room: Optional[sqlite3.Row] = None
    removed_num: Optional[int] = None

    if len(parts) > 1 and parts[1].strip().lstrip("#").isdigit():
        visual_idx = int(parts[1].strip().lstrip("#"))
        rooms = db.list_rooms()
        if 1 <= visual_idx <= len(rooms):
            room = rooms[visual_idx - 1]
            removed_num = visual_idx
    elif message.chat.type != "private":
        room = db.get_room_by_chat(message.chat.id)
        if room:
            removed_num = get_room_display_number(int(room["room_id"]))

    if not room:
        await message.reply(
            "Комната не найдена.\n"
            "Укажите её порядковый номер из меню (<code>/DC 1</code>) или вызовите <code>/DC</code> в чате комнаты."
        )
        return

    if db.delete_room(int(room["room_id"])):
        await message.reply(
            f"<b>Комната удалена из списка</b>\n"
            f"Номер: <b>#{removed_num}</b>\n"
            f"Название: <b>{room['title']}</b>\n"
            f"Нумерация оставшихся комнат пересчитана автоматически."
        )
    else:
        await message.reply("Не удалось удалить комнату.")


@router.message(Command("HP"))
async def cmd_hp(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    room = db.get_room_by_chat(message.chat.id)
    if not room:
        await message.reply("Этот чат не зарегистрирован как комната через <code>/SC</code>.")
        return

    is_admin = db.is_bot_admin(user.id, user.username)
    is_room_host = room["host_id"] == user.id
    if not is_admin and not is_room_host:
        await message.reply("Управлять этой комнатой может текущий хост или администратор бота.")
        return

    await send_room_panel(message.bot, room)


@router.message(Command("DS"))
async def cmd_ds(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    room = db.get_room_by_chat(message.chat.id)
    is_admin = db.is_bot_admin(user.id, user.username)
    is_room_host = bool(room and room["host_id"] == user.id)
    if not is_admin and not is_room_host:
        return

    parts = (message.text or "").split(maxsplit=1)
    target_id, _ = parse_target_arg(parts[1] if len(parts) > 1 else None)
    if not target_id and message.reply_to_message and message.reply_to_message.from_user:
        target_id = message.reply_to_message.from_user.id

    if not target_id:
        await message.reply("Укажите ID (<code>/DS 123456789</code>) или ответьте на сообщение участника.")
        return

    if db.is_sys_admin(target_id):
        await message.reply("Нельзя удалить системного администратора.")
        return

    if await kick_without_ban(message.bot, message.chat.id, target_id):
        if room:
            db.remove_room_member(int(room["room_id"]), target_id)
        await message.reply(f"Участник <code>{target_id}</code> удалён из группы (без чёрного списка).")
    else:
        await message.reply("Не удалось удалить участника. Проверьте права бота в группе.")


@router.message(Command("link"))
async def cmd_link(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and norm_username(parts[1]):
        u_norm = norm_username(parts[1])
        target_chat_id = message.chat.id if message.chat.type != "private" else (ADMIN_CHAT_ID or 0)
        if not target_chat_id:
            rooms = db.list_rooms()
            if rooms:
                target_chat_id = int(rooms[0]["chat_id"])
        if not target_chat_id:
            await message.reply("Не указан целевой чат. Вызовите <code>/link @username</code> в нужной группе.")
            return
        try:
            link = await create_personal_request_link(message.bot, target_chat_id, u_norm, user.id)
        except TelegramBadRequest as exc:
            await message.reply(f"Не удалось создать ссылку: <code>{exc.message}</code>")
            return
        await message.reply(
            f"<b>Персональная ссылка создана</b>\n"
            f"Для пользователя: <b>@{u_norm}</b>\n"
            f"Режим: заявка на вступление\n"
            f"Ссылка: {link}",
            disable_web_page_preview=True,
        )
        return

    await state.set_state(FlowStates.waiting_link_target)
    await state.update_data(origin_chat_id=message.chat.id, origin_thread_id=message.message_thread_id)
    await message.reply("Отправьте <code>@username</code> пользователя, для которого нужно создать ссылку:")


@router.message(FlowStates.waiting_link_target)
async def process_link_target(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user or not db.is_bot_admin(user.id, user.username):
        await state.clear()
        return

    u_norm = norm_username(message.text)
    if not u_norm:
        await message.reply("Укажите корректный <code>@username</code>.")
        return

    data = await state.get_data()
    origin_chat_id = int(data.get("origin_chat_id") or message.chat.id)
    target_chat_id = origin_chat_id if origin_chat_id < 0 else (ADMIN_CHAT_ID or 0)
    if not target_chat_id:
        rooms = db.list_rooms()
        if rooms:
            target_chat_id = int(rooms[0]["chat_id"])

    await state.clear()
    if not target_chat_id:
        await message.reply("Не найден целевой чат для создания ссылки.")
        return

    try:
        link = await create_personal_request_link(message.bot, target_chat_id, u_norm, user.id)
    except TelegramBadRequest as exc:
        await message.reply(f"Не удалось создать ссылку: <code>{exc.message}</code>")
        return

    await message.reply(
        f"<b>Персональная ссылка создана</b>\n"
        f"Для пользователя: <b>@{u_norm}</b>\n"
        f"Режим: заявка на вступление\n"
        f"Ссылка: {link}",
        disable_web_page_preview=True,
    )


@router.chat_join_request()
async def on_join_request(event: ChatJoinRequest, bot: Bot) -> None:
    req_user = event.from_user
    req_u = norm_username(req_user.username)
    db.sync_user_id_by_username(req_user.id, req_u)

    if await enforce_ban_on_join(bot, event.chat.id, req_user.id, req_u):
        await bot.decline_chat_join_request(chat_id=event.chat.id, user_id=req_user.id)
        return

    invite_link_str = event.invite_link.invite_link if event.invite_link else None
    if not invite_link_str:
        await bot.decline_chat_join_request(chat_id=event.chat.id, user_id=req_user.id)
        return

    rec = db.get_invite_by_link(invite_link_str)
    if not rec or rec["status"] != "active" or int(rec["chat_id"]) != event.chat.id:
        await bot.decline_chat_join_request(chat_id=event.chat.id, user_id=req_user.id)
        return

    expected_u = norm_username(rec["target_username"])
    if req_u and expected_u and req_u == expected_u:
        await bot.approve_chat_join_request(chat_id=event.chat.id, user_id=req_user.id)
        db.mark_invite_used(int(rec["id"]), req_user.id)
    else:
        await bot.decline_chat_join_request(chat_id=event.chat.id, user_id=req_user.id)


@router.callback_query(F.data == "refresh_rooms")
async def cb_refresh_rooms(callback: CallbackQuery) -> None:
    try:
        await callback.message.edit_text(
            "<b>Главное меню комнат</b>\n"
            "Выберите свободную комнату, чтобы занять её:",
            reply_markup=build_rooms_keyboard(),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message:
            raise
    await callback.answer("Список актуален.")


@router.callback_query(F.data.startswith("occupy:"))
async def cb_occupy_room(callback: CallbackQuery, bot: Bot) -> None:
    user = callback.from_user
    if not db.is_host(user.id, user.username):
        await callback.answer("Недостаточно прав для занятия комнаты.", show_alert=True)
        return

    room_id = int(callback.data.split(":", 1)[1])
    room = db.get_room(room_id)
    if not room:
        await callback.answer("Комната не найдена.", show_alert=True)
        return

    if room["status"] != "free" and not db.is_bot_admin(user.id, user.username):
        await callback.answer("Эта комната уже занята.", show_alert=True)
        return

    if room["status"] == "free":
        ok = db.occupy_room(room_id, user.id, user.username)
        if not ok:
            await callback.answer("Не удалось занять комнату.", show_alert=True)
            return

    updated_room = db.get_room(room_id)
    display_num = get_room_display_number(room_id)
    try:
        await callback.message.edit_reply_markup(reply_markup=build_rooms_keyboard())
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message:
            raise
    await callback.answer(f"Комната #{display_num} закреплена за вами.")

    try:
        await bot.send_message(
            chat_id=updated_room["chat_id"],
            message_thread_id=updated_room["thread_id"],
            text=(
                f"<b>Приветствуем хоста комнаты!</b>\n"
                f"Комната <b>#{display_num} · {updated_room['title']}</b> занята пользователем "
                f"<b>{('@' + user.username) if user.username else user.full_name}</b>."
            ),
        )
        await send_room_panel(bot, updated_room)
    except Exception as exc:
        logger.warning("Не удалось отправить приветствие/панель в комнату %s: %s", room_id, exc)


@router.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated, bot: Bot) -> None:
    member_user = event.new_chat_member.user
    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    if new_status in ("member", "administrator", "restricted"):
        if await enforce_ban_on_join(bot, event.chat.id, member_user.id, member_user.username):
            return

    room = db.get_room_by_chat(event.chat.id)
    if not room:
        return

    if old_status in ("left", "kicked") and new_status in ("member", "administrator", "restricted"):
        db.add_room_member(int(room["room_id"]), member_user.id, member_user.username)
        if room["status"] == "occupied" and room["host_id"] == member_user.id and not room["panel_message_id"]:
            await send_room_panel(bot, room)
    elif new_status in ("left", "kicked"):
        db.remove_room_member(int(room["room_id"]), member_user.id)


@router.callback_query(F.data.startswith("panel_free:"))
async def cb_panel_free(callback: CallbackQuery, bot: Bot) -> None:
    user = callback.from_user
    room_id = int(callback.data.split(":", 1)[1])
    room = db.get_room(room_id)
    if not room:
        await callback.answer("Комната не найдена.", show_alert=True)
        return

    is_admin = db.is_bot_admin(user.id, user.username)
    is_room_host = room["host_id"] == user.id
    if not is_admin and not is_room_host:
        await callback.answer("Освободить комнату может только хост или администратор.", show_alert=True)
        return

    display_num = get_room_display_number(room_id)
    chat_id = int(room["chat_id"])
    host_id = room["host_id"]
    host_username = room["host_username"]
    started_at = room["started_at"]
    now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    elapsed_str = format_duration(now_ts - started_at) if started_at else "00:00:00"

    bot_member = await bot.get_me()
    admins_in_chat = await bot.get_chat_administrators(chat_id)
    protected_ids = {bot_member.id}
    if SYS_ADMIN_ID:
        protected_ids.add(SYS_ADMIN_ID)
    for adm in admins_in_chat:
        protected_ids.add(adm.user.id)

    ids_to_kick: set[int] = set()
    for m in db.get_room_members(room_id):
        uid = int(m["user_id"])
        if uid not in protected_ids:
            ids_to_kick.add(uid)
    if host_id and int(host_id) not in protected_ids:
        ids_to_kick.add(int(host_id))

    kicked_count = 0
    for uid in ids_to_kick:
        if await kick_without_ban(bot, chat_id, uid):
            kicked_count += 1

    db.release_room(room_id)
    await callback.answer(f"Комната #{display_num} освобождена.")

    try:
        await bot.send_message(
            chat_id=chat_id,
            message_thread_id=room["thread_id"],
            text=(
                f"<b>Комната #{display_num} · {room['title']} освобождена</b>\n"
                f"Длительность сессии: <code>{elapsed_str}</code>"
            ),
        )
    except Exception:
        pass

    host_tag = f"@{host_username}" if host_username else f"ID {host_id}"
    await notify_admin_topic(
        bot,
        (
            f"<b>КОМНАТА ОСВОБОЖДЕНА</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Комната:</b> #{display_num} · {room['title']}\n"
            f"<b>Хост:</b> {host_tag} (<code>{host_id}</code>)\n"
            f"<b>Длительность:</b> <code>{elapsed_str}</code>\n"
            f"<b>Исключено (без ЧС):</b> {kicked_count}"
        ),
    )


@router.callback_query(F.data.startswith("panel_invite:"))
async def cb_panel_invite(callback: CallbackQuery, state: FSMContext) -> None:
    user = callback.from_user
    room_id = int(callback.data.split(":", 1)[1])
    room = db.get_room(room_id)
    if not room:
        await callback.answer("Комната не найдена.", show_alert=True)
        return

    if not db.is_bot_admin(user.id, user.username) and room["host_id"] != user.id:
        await callback.answer("Нет прав для приглашения.", show_alert=True)
        return

    await state.set_state(FlowStates.waiting_briefing_users)
    await state.update_data(
        room_id=room_id,
        room_chat_id=int(room["chat_id"]),
        room_title=room["title"],
        deliver_chat_id=callback.message.chat.id,
        deliver_thread_id=callback.message.message_thread_id,
    )
    await callback.message.reply(
        "<b>Назначение профилактической беседы</b>\n"
        "Отправьте <code>@username</code> участников через пробел, запятую или с новой строки:"
    )
    await callback.answer()


@router.message(FlowStates.waiting_briefing_users)
async def process_briefing_users(message: Message, state: FSMContext) -> None:
    raw_tokens = re.split(r"[\s,;]+", message.text or "")
    usernames: list[str] = []
    for tok in raw_tokens:
        u = norm_username(tok)
        if u and u not in usernames:
            usernames.append(u)

    if not usernames:
        await message.reply("Не найдено ни одного корректного <code>@username</code>. Попробуйте ещё раз.")
        return

    await state.update_data(briefing_usernames=usernames)
    await state.set_state(FlowStates.waiting_briefing_delay)
    await message.reply(
        f"Участников: <b>{len(usernames)}</b> ({', '.join('@' + u for u in usernames)})\n\n"
        "Когда выдать ссылки и отправить уведомление?\n"
        "• Напишите <code>сейчас</code> — для мгновенной выдачи\n"
        "• Или укажите задержку в минутах, например <code>15</code>"
    )


@router.message(FlowStates.waiting_briefing_delay)
async def process_briefing_delay(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user:
        await state.clear()
        return

    txt = (message.text or "").strip().lower()
    data = await state.get_data()
    await state.clear()

    room_id = int(data["room_id"])
    room_chat_id = int(data["room_chat_id"])
    room_title = str(data["room_title"])
    deliver_chat_id = int(data["deliver_chat_id"])
    deliver_thread_id = data.get("deliver_thread_id")
    usernames: list[str] = data["briefing_usernames"]

    if txt in ("сейчас", "now", "0"):
        await dispatch_briefing_now(
            bot=message.bot,
            room_id=room_id,
            room_chat_id=room_chat_id,
            room_title=room_title,
            host_id=user.id,
            host_username=user.username,
            usernames=usernames,
            deliver_chat_id=deliver_chat_id,
            deliver_thread_id=deliver_thread_id,
        )
        return

    if txt.isdigit() and int(txt) > 0:
        minutes = int(txt)
        now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        run_at = now_ts + minutes * 60
        db.add_scheduled_briefing(
            room_id=room_id,
            room_chat_id=room_chat_id,
            room_title=room_title,
            host_id=user.id,
            host_username=user.username,
            usernames_csv=",".join(usernames),
            run_at=run_at,
        )
        await message.reply(
            f"Профилактическая беседа запланирована через <b>{minutes} мин.</b> для: "
            f"{', '.join('@' + u for u in usernames)}."
        )
        return

    await message.reply("Некорректный формат времени. Нажмите «Пригласить» заново.")


async def scheduled_briefings_worker(bot: Bot) -> None:
    while True:
        try:
            now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
            due = db.get_due_briefings(now_ts)
            for item in due:
                usernames = [u for u in str(item["usernames_json"]).split(",") if u]
                await dispatch_briefing_now(
                    bot=bot,
                    room_id=int(item["room_id"]),
                    room_chat_id=int(item["room_chat_id"]),
                    room_title=str(item["room_title"]),
                    host_id=int(item["host_id"]),
                    host_username=item["host_username"],
                    usernames=usernames,
                    deliver_chat_id=int(item["room_chat_id"]),
                    deliver_thread_id=None,
                )
                db.mark_briefing_sent(int(item["id"]))
        except Exception as exc:
            logger.exception("Ошибка в планировщике бесед: %s", exc)
        await asyncio.sleep(10)


async def main() -> None:
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    worker_task = asyncio.create_task(scheduled_briefings_worker(bot))
    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
        )
    finally:
        worker_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
