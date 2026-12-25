import asyncio
import logging
import os
import re
from html import escape
from io import BytesIO
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, BufferedInputFile,
    BotCommand, BotCommandScopeDefault, BotCommandScopeChat, Update
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row
from aiohttp import web

from openpyxl import Workbook

ENV_PATH = ".env"
if not os.path.exists(ENV_PATH):
    logging.warning(".env fayli topilmadi; muhit o‘zgaruvchilari tizimdan o‘qiladi.")
load_dotenv(ENV_PATH)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else 0
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_BASE_URL = (os.getenv("WEBHOOK_BASE_URL", "").strip() or os.getenv("RENDER_EXTERNAL_URL", "").strip()).rstrip("/")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN muhit o‘zgaruvchisida kiritilmagan.")
if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID raqamli Telegram ID sifatida kiritilmagan.")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL muhit o‘zgaruvchisida kiritilmagan.")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


import psycopg
from psycopg.rows import dict_row


class Database:
    def __init__(self, url: str):
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        self.url = url
        self.conn = None
        self.in_explicit_transaction = False
        self._connect()

    def _connect(self):
        if self.conn is not None and not self.conn.closed:
            return
        self.conn = psycopg.connect(
            self.url,
            row_factory=dict_row,
            connect_timeout=15,
        )
        self.in_explicit_transaction = False

    def _reconnect(self):
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.conn = None
        self.in_explicit_transaction = False
        self._connect()

    def execute(self, sql: str, params=()):
        normalized = sql.strip()
        if normalized.upper() == "BEGIN IMMEDIATE":
            normalized = "BEGIN"
        query = normalized.replace("?", "%s")

        for attempt in range(2):
            self._connect()
            cursor = self.conn.cursor()
            try:
                cursor.execute(query, params)
                if normalized.upper().startswith("BEGIN"):
                    self.in_explicit_transaction = True
                elif not self.in_explicit_transaction:
                    self.conn.commit()
                return cursor
            except psycopg.OperationalError:
                if self.in_explicit_transaction or attempt == 1:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                    self._reconnect()
                    raise
                self._reconnect()
            except Exception:
                if not self.in_explicit_transaction:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                raise

    def executescript(self, script: str):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self):
        self._connect()
        self.conn.commit()
        self.in_explicit_transaction = False

    def rollback(self):
        if self.conn is not None and not self.conn.closed:
            self.conn.rollback()
        self.in_explicit_transaction = False

db = Database(DATABASE_URL)

def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS tests (
        id BIGSERIAL PRIMARY KEY,
        title TEXT NOT NULL,
        answer_key TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        is_archived INTEGER NOT NULL DEFAULT 0,
        allow_retake INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS attempts (
        id BIGSERIAL PRIMARY KEY,
        test_id BIGINT NOT NULL REFERENCES tests(id),
        user_id BIGINT NOT NULL,
        full_name TEXT NOT NULL,
        username TEXT,
        answers TEXT NOT NULL,
        correct INTEGER NOT NULL,
        total INTEGER NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY,
        full_name TEXT NOT NULL,
        username TEXT,
        joined_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    ALTER TABLE tests ADD COLUMN IF NOT EXISTS is_active INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE tests ADD COLUMN IF NOT EXISTS is_archived INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE tests ADD COLUMN IF NOT EXISTS allow_retake INTEGER NOT NULL DEFAULT 0;
    INSERT INTO settings(key,value) VALUES('default_retake','0') ON CONFLICT(key) DO NOTHING;
    """)


init_db()

bot = Bot(BOT_TOKEN)
dp = Dispatcher()


async def setup_bot_commands():
    user_commands = [
        BotCommand(command="start", description="Botni ishga tushirish"),
        BotCommand(command="me", description="Shaxsiy kabinetim"),
        BotCommand(command="rating", description="Umumiy reyting"),
        BotCommand(command="menu", description="Asosiy menyu"),
    ]

    admin_commands = [
        BotCommand(command="start", description="Botni ishga tushirish"),
        BotCommand(command="newtest", description="Yangi test yaratish"),
        BotCommand(command="tests", description="Barcha testlarni boshqarish"),
        BotCommand(command="participants", description="Ishtirokchilar"),
        BotCommand(command="rating", description="Umumiy reyting"),
        BotCommand(command="stats", description="Bot statistikasi"),
        BotCommand(command="excel", description="Excel hisobot yuklab olish"),
        BotCommand(command="menu", description="Admin menyusi"),
        BotCommand(command="cancel", description="Joriy amalni bekor qilish"),
    ]

    await bot.set_my_commands(
        user_commands,
        scope=BotCommandScopeDefault()
    )

    await bot.set_my_commands(
        admin_commands,
        scope=BotCommandScopeChat(chat_id=ADMIN_ID)
    )


class AdminFlow(StatesGroup):
    title = State()
    key = State()
    edit_title = State()


class UserFlow(StatesGroup):
    answers = State()


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def parse_answers(raw: str):
    """1A, 2B; 1-A 2-B; 1=A formatlarini qabul qiladi."""
    matches = re.findall(r'(\d+)\s*[-:=.]?\s*([A-Da-d])', raw or "")
    result = {}
    for number, letter in matches:
        n = int(number)
        if n in result:
            raise ValueError(f"{n}-savol javobi ikki marta kiritilgan.")
        result[n] = letter.upper()
    if not result:
        raise ValueError("Javoblar topilmadi. Masalan: 1A, 2B, 3C")
    return result


def get_test(test_id: int):
    return db.execute("SELECT * FROM tests WHERE id=?", (test_id,)).fetchone()


def save_user(user):
    db.execute("""
        INSERT INTO users(user_id,full_name,username) VALUES(?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
        full_name=excluded.full_name, username=excluded.username
    """, (user.id, user.full_name or "Noma'lum", user.username))
    db.commit()


def setting(key, default="0"):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def admin_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Yangi test kalitlarini yaratish", callback_data="admin:new")
    kb.button(text="📚 Testlar ro‘yxati", callback_data="admin:list")
    kb.button(text="👥 Ishtirokchilar", callback_data="admin:participants")
    kb.button(text="🏆 Umumiy reyting", callback_data="admin:rating")
    kb.button(text="📊 Bot statistikasi", callback_data="admin:stats")
    kb.button(text="📥 Excel hisobot", callback_data="admin:excel")
    kb.adjust(1)
    return kb.as_markup()


def user_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="📋 Testlar ro‘yxati", callback_data="user:tests")
    kb.button(text="👤 Shaxsiy kabinetim", callback_data="user:me")
    kb.button(text="🏆 Umumiy reyting", callback_data="user:rating")
    kb.adjust(1)
    return kb.as_markup()


async def show_user_home(message: Message):
    await message.answer(
        "Assalomu alaykum! 👋\n"
        "Test kanalga PDF shaklida joylanadi. PDF ostidagi bot havolasini bosing "
        "yoki quyidagi ro‘yxatdan testni tanlang. Javoblaringiz botda tekshiriladi.",
        reply_markup=user_keyboard()
    )


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    save_user(message.from_user)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].startswith("test_"):
        try:
            test_id = int(parts[1][5:])
        except ValueError:
            await message.answer("Test havolasi noto‘g‘ri.")
            return
        test = get_test(test_id)
        if not test or not test["is_active"] or test["is_archived"]:
            await message.answer("Bu test topilmadi yoki hozir yopilgan.")
            return
        await begin_test(message, state, test_id)
        return
    if is_admin(message.from_user.id):
        await message.answer("Assalomu alaykum, admin!\nKerakli bo‘limni tanlang:", reply_markup=admin_keyboard())
    else:
        await show_user_home(message)


@dp.message(Command("admin"))
async def admin_command(message: Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id):
        await message.answer("Bu bo‘lim faqat admin uchun.")
        return
    await message.answer("Admin panel:", reply_markup=admin_keyboard())


@dp.message(Command("menu"))
async def menu_command(message: Message, state: FSMContext):
    await state.clear()
    save_user(message.from_user)
    if is_admin(message.from_user.id):
        await message.answer("Admin panel:", reply_markup=admin_keyboard())
    else:
        await show_user_home(message)


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Amal bekor qilindi.")


@dp.callback_query(F.data == "admin:new")
async def new_test(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    await state.set_state(AdminFlow.title)
    await callback.message.answer(
        "Test nomini kiriting."
    )
    await callback.answer()


@dp.message(AdminFlow.title)
async def receive_title(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    title = (message.text or "").strip()
    if len(title) < 2 or len(title) > 120:
        await message.answer("Test nomi 2–120 belgi oralig‘ida bo‘lsin.")
        return
    await state.update_data(title=title)
    await state.set_state(AdminFlow.key)
    await message.answer(
        "Testdagi savollarning to‘g‘ri javoblari kalitini yuboring.\n"
        "Masalan: 1A, 2C, 3D, 4B, 5A\n"
        "Savol raqamlari 1 dan ketma-ket boshlansin."
    )


@dp.message(AdminFlow.key)
async def receive_key(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        answers = parse_answers(message.text or "")
    except ValueError as exc:
        await message.answer(f"❌ {exc}\nNamuna: 1A, 2C, 3D")
        return
    if sorted(answers) != list(range(1, len(answers) + 1)):
        await message.answer("Savol raqamlari 1 dan ketma-ket bo‘lishi kerak. Qayta yuboring.")
        return
    data = await state.get_data()
    key_string = ",".join(f"{n}{answers[n]}" for n in sorted(answers))
    cur = db.execute("INSERT INTO tests(title,answer_key) VALUES(?,?) RETURNING id", (data["title"], key_string))
    test_id = cur.fetchone()["id"]
    await state.clear()
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=test_{test_id}"
    await message.answer(
        f"✅ <b>Test ro‘yxatga olindi!</b>\n\n"
        f"📌 Nomi: <b>{escape(data['title'])}</b>\n"
        f"🔢 Savollar soni: <b>{len(answers)}</b>\n\n"
        f"🔗 Bot havolasi:\n<code>{link}</code>\n\n"
        "Test faylni kanalingizga joylang va shu havolani test ostiga qo‘shing.",
        parse_mode="HTML", reply_markup=admin_keyboard()
    )


@dp.callback_query(F.data == "admin:list")
async def list_tests(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return

    rows = db.execute(
        "SELECT * FROM tests ORDER BY id DESC LIMIT 50"
    ).fetchall()

    if not rows:
        await callback.message.answer("Hozircha testlar yo‘q.")
        await callback.answer()
        return

    me = await bot.get_me()

    for row in rows:
        count = db.execute(
            "SELECT COUNT(DISTINCT user_id) n FROM attempts WHERE test_id=?",
            (row["id"],)
        ).fetchone()["n"]

        status = (
            "📦 Arxiv" if row["is_archived"]
            else ("🟢 Faol" if row["is_active"] else "🔴 Yopiq")
        )

        test_link = f"https://t.me/{me.username}?start=test_{row['id']}"

        allow_retake = (
            row["allow_retake"] if "allow_retake" in row.keys() else 0
        )

        kb = InlineKeyboardBuilder()
        kb.button(text="🔗 Havolani ochish", url=test_link)
        kb.button(text="✏️ Nomini tahrirlash", callback_data=f"admin:edit:{row['id']}")
        kb.button(text="🏆 Reyting", callback_data=f"admin:rank:{row['id']}")
        kb.button(text="👥 Ishtirokchilar", callback_data=f"admin:people:{row['id']}")
        kb.button(text="🔒 Yopish" if row["is_active"] else "🟢 Faollashtirish", callback_data=f"admin:toggle:{row['id']}")
        kb.button(text="📦 Arxivlash" if not row["is_archived"] else "♻️ Arxivdan chiqarish", callback_data=f"admin:archive:{row['id']}")
        kb.button(text="🔁 Qayta ishlash: " + ("ON" if allow_retake else "OFF"), callback_data=f"admin:retake:{row['id']}")
        kb.button(text="🗑 O‘chirish", callback_data=f"admin:delete:{row['id']}")
        kb.adjust(2, 2, 2, 1)

        await callback.message.answer(
            f"📝 <b>{escape(row['title'])}</b>\n"
            f"🆔 ID: {row['id']} · {status}\n"
            f"👥 Ishtirokchilar: {count}\n"
            f"🔁 Qayta ishlash: {'ruxsat' if allow_retake else 'taqiqlangan'}\n\n"
            f"🔗 <b>Test havolasi:</b>\n"
            f"<code>{test_link}</code>",
            parse_mode="HTML",
            reply_markup=kb.as_markup()
        )

    await callback.answer()


@dp.callback_query(F.data.startswith("admin:toggle:"))
async def toggle_test(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    test_id = int(callback.data.split(":")[-1])
    row = get_test(test_id)
    if not row:
        await callback.answer("Test topilmadi", show_alert=True); return
    active = 0 if row["is_active"] else 1
    db.execute("UPDATE tests SET is_active=? WHERE id=?", (active, test_id))
    db.commit()
    await callback.answer("Holat yangilandi.")
    await callback.message.answer("Test yopildi." if not active else "Test faollashtirildi.")


@dp.callback_query(F.data.startswith("admin:archive:"))
async def archive_test(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    test_id = int(callback.data.split(":")[-1])
    row = get_test(test_id)
    if not row:
        await callback.answer("Test topilmadi", show_alert=True); return
    archived = 0 if row["is_archived"] else 1
    db.execute("UPDATE tests SET is_archived=?, is_active=? WHERE id=?",
               (archived, 0 if archived else 1, test_id))
    db.commit()
    await callback.answer("Arxiv holati yangilandi.")
    await callback.message.answer("Test arxivlandi." if archived else "Test arxivdan chiqarildi.")


@dp.callback_query(F.data.startswith("admin:retake:"))
async def toggle_retake(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    test_id = int(callback.data.split(":")[-1])
    row = get_test(test_id)
    if not row:
        await callback.answer("Test topilmadi", show_alert=True)
        return
    new_value = 0 if row["allow_retake"] else 1
    db.execute("UPDATE tests SET allow_retake=? WHERE id=?", (new_value, test_id))
    db.commit()
    await callback.answer("Qayta ishlash sozlamasi yangilandi.")
    await callback.message.answer(
        "🔁 Qayta ishlashga ruxsat berildi." if new_value
        else "🔒 Qayta ishlash taqiqlandi."
    )


@dp.callback_query(F.data.startswith("admin:delete:"))
async def delete_test(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    test_id = int(callback.data.split(":")[-1])
    kb = InlineKeyboardBuilder()
    kb.button(text="Ha, o‘chirish", callback_data=f"admin:delete_yes:{test_id}")
    kb.button(text="Bekor qilish", callback_data="admin:list")
    kb.adjust(1)
    await callback.message.answer("Test va unga tegishli barcha urinishlar o‘chirilsinmi?", reply_markup=kb.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("admin:delete_yes:"))
async def delete_test_confirm(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    test_id = int(callback.data.split(":")[-1])
    db.execute("DELETE FROM attempts WHERE test_id=?", (test_id,))
    db.execute("DELETE FROM tests WHERE id=?", (test_id,))
    db.commit()
    await callback.answer("O‘chirildi.")
    await callback.message.answer("Test va uning natijalari o‘chirildi.")


@dp.callback_query(F.data.startswith("admin:edit:"))
async def edit_test_title(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    test_id = int(callback.data.split(":")[-1])
    if not get_test(test_id):
        await callback.answer("Test topilmadi", show_alert=True); return
    await state.set_state(AdminFlow.edit_title)
    await state.update_data(edit_test_id=test_id)
    await callback.message.answer("Testning yangi nomini yuboring:")
    await callback.answer()


@dp.message(AdminFlow.edit_title)
async def save_edited_title(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    title = (message.text or "").strip()
    if not 2 <= len(title) <= 120:
        await message.answer("Nom 2–120 belgi oralig‘ida bo‘lsin.")
        return
    data = await state.get_data()
    db.execute("UPDATE tests SET title=? WHERE id=?", (title, data["edit_test_id"]))
    db.commit()
    await state.clear()
    await message.answer("✅ Test nomi yangilandi.", reply_markup=admin_keyboard())


def ranking_rows(test_id=None, limit=20):
    if test_id is None:
        return db.execute("""
            WITH best_per_test AS (
                SELECT user_id, test_id, correct, total, created_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY user_id, test_id
                           ORDER BY correct DESC, created_at ASC, id ASC
                       ) rn
                FROM attempts
            )
            SELECT b.user_id,
                   COALESCE(u.full_name, MAX(a.full_name)) AS full_name,
                   COUNT(*) AS tests_done,
                   SUM(b.correct) AS points,
                   SUM(b.total) AS total_questions
            FROM best_per_test b
            LEFT JOIN users u ON u.user_id = b.user_id
            LEFT JOIN attempts a ON a.user_id = b.user_id AND a.test_id = b.test_id
            WHERE b.rn = 1
            GROUP BY b.user_id, u.full_name
            ORDER BY (1.0*SUM(b.correct)/NULLIF(SUM(b.total),0)) DESC,
                     SUM(b.correct) DESC, COUNT(*) DESC, b.user_id ASC
            LIMIT ?
        """, (limit,)).fetchall()
    return db.execute("""
        WITH best_attempts AS (
            SELECT user_id, full_name, correct, total, created_at,
                   ROW_NUMBER() OVER (
                       PARTITION BY user_id
                       ORDER BY correct DESC, created_at ASC, id ASC
                   ) rn
            FROM attempts
            WHERE test_id = ?
        )
        SELECT user_id, full_name, correct, total, created_at AS first_at
        FROM best_attempts
        WHERE rn = 1
        ORDER BY correct DESC, first_at ASC, user_id ASC
        LIMIT ?
    """, (test_id, limit)).fetchall()


async def send_test_ranking(message: Message, test_id: int):
    test = get_test(test_id)
    rows = ranking_rows(test_id)
    lines = [f"🏆 <b>{escape(test['title'])} — reyting</b>"]
    if not rows:
        lines.append("Hozircha ishtirokchilar yo‘q.")
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. {escape(r['full_name'])} — <b>{r['correct']}/{r['total']}</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.callback_query(F.data.startswith("admin:rank:"))
async def admin_test_rank(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    test_id = int(callback.data.split(":")[-1])
    test = get_test(test_id)
    if not test:
        await callback.answer("Test topilmadi", show_alert=True); return
    await send_test_ranking(callback.message, test_id)
    await callback.answer()


@dp.callback_query(F.data == "admin:rating")
async def overall_rating(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    rows = ranking_rows()
    lines = ["🏆 <b>Umumiy reyting (to‘g‘ri javoblar foizi bo‘yicha)</b>"]
    if not rows:
        lines.append("Hozircha natijalar yo‘q.")
    for i, r in enumerate(rows, 1):
        pct = round(r["points"] / r["total_questions"] * 100) if r["total_questions"] else 0
        lines.append(f"{i}. {escape(r['full_name'])} — {pct}% ({r['tests_done']} test)")
    await callback.message.answer("\n".join(lines), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data.startswith("admin:people:"))
async def test_people(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    test_id = int(callback.data.split(":")[-1])
    rows = db.execute("""
        SELECT full_name, username, MAX(correct) correct, MAX(total) total,
               MAX(created_at) last_date
        FROM attempts WHERE test_id=? GROUP BY user_id, full_name, username ORDER BY last_date DESC LIMIT 50
    """, (test_id,)).fetchall()
    lines = ["👥 <b>Test ishtirokchilari</b>"]
    if not rows:
        lines.append("Hozircha qatnashchilar yo‘q.")
    for i, r in enumerate(rows, 1):
        uname = f" (@{escape(r['username'])})" if r["username"] else ""
        lines.append(f"{i}. {escape(r['full_name'])}{uname} — {r['correct']}/{r['total']}")
    await callback.message.answer("\n".join(lines), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "admin:participants")
async def all_participants(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    rows = db.execute("""
        SELECT u.full_name,u.username,COUNT(DISTINCT a.test_id) tests_done,
               COUNT(a.id) attempts_count
        FROM users u LEFT JOIN attempts a ON a.user_id=u.user_id
        GROUP BY u.user_id ORDER BY attempts_count DESC LIMIT 50
    """).fetchall()
    lines = ["👥 <b>Foydalanuvchilar ro‘yxati</b>"]
    for i, r in enumerate(rows, 1):
        uname = f" (@{escape(r['username'])})" if r["username"] else ""
        lines.append(f"{i}. {escape(r['full_name'])}{uname} — {r['tests_done']} test, {r['attempts_count']} urinish")
    if not rows:
        lines.append("Hozircha foydalanuvchilar yo‘q.")
    await callback.message.answer("\n".join(lines), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "admin:stats")
async def admin_stats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    tests = db.execute("SELECT COUNT(*) n FROM tests WHERE is_archived=0").fetchone()["n"]
    active = db.execute("SELECT COUNT(*) n FROM tests WHERE is_active=1 AND is_archived=0").fetchone()["n"]
    users = db.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    attempts = db.execute("SELECT COUNT(*) n FROM attempts").fetchone()["n"]
    avg = db.execute("SELECT AVG(100.0*correct/total) a FROM attempts WHERE total>0").fetchone()["a"] or 0
    await callback.message.answer(
        "📊 <b>Bot statistikasi</b>\n\n"
        f"📚 Testlar: {tests}\n🟢 Faol testlar: {active}\n"
        f"👤 Foydalanuvchilar: {users}\n📝 Topshirilgan urinishlar: {attempts}\n"
        f"🎯 O‘rtacha natija: {avg:.1f}%",
        parse_mode="HTML"
    )
    await callback.answer()


@dp.callback_query(F.data == "admin:excel")
async def export_excel(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True); return
    wb = Workbook()
    ws = wb.active
    ws.title = "Natijalar"
    ws.append(["Test", "Foydalanuvchi", "Telegram username", "Telegram ID",
               "To'g'ri", "Jami", "Foiz", "Javoblar", "Sana"])
    rows = db.execute("""
        SELECT t.title,a.full_name,a.username,a.user_id,a.correct,a.total,
               a.answers,a.created_at
        FROM attempts a JOIN tests t ON t.id=a.test_id
        ORDER BY a.created_at DESC
    """).fetchall()
    for r in rows:
        pct = round(100*r["correct"]/r["total"], 1) if r["total"] else 0
        ws.append([r["title"], r["full_name"], r["username"], r["user_id"],
                   r["correct"], r["total"], pct, r["answers"], r["created_at"]])
    for col in ws.columns:
        letter = col[0].column_letter
        ws.column_dimensions[letter].width = min(max(max(len(str(c.value or "")) for c in col)+2, 12), 35)
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    await callback.message.answer_document(
        BufferedInputFile(output.read(), filename=f"test_hisobot_{datetime.now():%Y%m%d_%H%M}.xlsx"),
        caption="📥 Test natijalari Excel hisoboti"
    )
    await callback.answer("Hisobot tayyor.")


@dp.message(Command("newtest"))
async def cmd_newtest(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("Bu bo‘lim faqat admin uchun.")
        return

    await state.clear()
    await state.set_state(AdminFlow.title)
    await message.answer(
        "PDF kanalga joylangan test nomini yuboring.\n"
        "Bot savollarni yaratmaydi, faqat javoblar kalitini saqlaydi."
    )


@dp.message(Command("tests"))
async def cmd_tests(message: Message):
    if is_admin(message.from_user.id):
        rows = db.execute(
            "SELECT * FROM tests ORDER BY id DESC LIMIT 50"
        ).fetchall()

        if not rows:
            await message.answer("Hozircha testlar yo‘q.")
            return

        for row in rows:
            count = db.execute(
                "SELECT COUNT(DISTINCT user_id) n FROM attempts WHERE test_id=?",
                (row["id"],)
            ).fetchone()["n"]

            status = (
                "📦 Arxiv" if row["is_archived"]
                else "🟢 Faol" if row["is_active"]
                else "🔴 Yopiq"
            )

            kb = InlineKeyboardBuilder()
            kb.button(text="✏️ Nomini tahrirlash",
                      callback_data=f"admin:edit:{row['id']}")
            kb.button(text="🏆 Reyting",
                      callback_data=f"admin:rank:{row['id']}")
            kb.button(text="👥 Ishtirokchilar",
                      callback_data=f"admin:people:{row['id']}")
            kb.button(text="🔒 Yopish" if row["is_active"] else "🟢 Faollashtirish",
                      callback_data=f"admin:toggle:{row['id']}")
            kb.button(text="📦 Arxivlash" if not row["is_archived"] else "♻️ Arxivdan chiqarish",
                      callback_data=f"admin:archive:{row['id']}")
            kb.button(text="🔁 Qayta ishlash: " +
                      ("ON" if row["allow_retake"] else "OFF"),
                      callback_data=f"admin:retake:{row['id']}")
            kb.button(text="🗑 O‘chirish",
                      callback_data=f"admin:delete:{row['id']}")
            kb.adjust(2, 2, 2, 1)

            await message.answer(
                f"<b>{escape(row['title'])}</b>\n"
                f"ID: {row['id']} · {status}\n"
                f"Ishtirokchilar: {count}",
                parse_mode="HTML",
                reply_markup=kb.as_markup()
            )
    else:
        rows = db.execute("""
            SELECT id, title, allow_retake, created_at
            FROM tests
            WHERE is_active = 1 AND is_archived = 0
            ORDER BY id DESC LIMIT 50
        """).fetchall()

        if not rows:
            await message.answer("📚 Hozircha faol testlar yo‘q.")
            return

        for row in rows:
            kb = InlineKeyboardBuilder()
            kb.button(text="📝 Testni boshlash", callback_data=f"user:start:{row['id']}")
            kb.button(text="🏆 Reyting", callback_data=f"user:rank:{row['id']}")
            kb.adjust(2)

            await message.answer(
                f"📄 <b>{escape(row['title'])}</b>\n"
                f"🔁 Qayta ishlash: {'ruxsat' if row['allow_retake'] else 'bir marta'}",
                parse_mode="HTML",
                reply_markup=kb.as_markup()
            )


@dp.message(Command("participants"))
async def cmd_participants(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Bu bo‘lim faqat admin uchun.")
        return

    rows = db.execute("""
        SELECT u.full_name,u.username,
               COUNT(DISTINCT a.test_id) tests_done,
               COUNT(a.id) attempts_count
        FROM users u
        LEFT JOIN attempts a ON a.user_id=u.user_id
        GROUP BY u.user_id
        ORDER BY attempts_count DESC LIMIT 50
    """).fetchall()

    lines = ["👥 <b>Foydalanuvchilar ro‘yxati</b>"]

    if not rows:
        lines.append("Hozircha foydalanuvchilar yo‘q.")

    for i, r in enumerate(rows, 1):
        uname = f" (@{escape(r['username'])})" if r["username"] else ""
        lines.append(
            f"{i}. {escape(r['full_name'])}{uname} — "
            f"{r['tests_done']} test, {r['attempts_count']} urinish"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("rating"))
async def cmd_rating(message: Message):
    rows = ranking_rows()

    lines = ["🏆 <b>Umumiy reyting</b>"]

    if not rows:
        lines.append("Hozircha natijalar yo‘q.")

    for i, r in enumerate(rows, 1):
        pct = (
            round(100 * r["points"] / r["total_questions"])
            if r["total_questions"] else 0
        )
        lines.append(
            f"{i}. {escape(r['full_name'])} — {pct}%"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    users = db.execute(
        "SELECT COUNT(*) n FROM users"
    ).fetchone()["n"]

    tests = db.execute(
        "SELECT COUNT(*) n FROM tests WHERE is_archived=0"
    ).fetchone()["n"]

    active = db.execute(
        "SELECT COUNT(*) n FROM tests "
        "WHERE is_active=1 AND is_archived=0"
    ).fetchone()["n"]

    attempts = db.execute(
        "SELECT COUNT(*) n FROM attempts"
    ).fetchone()["n"]

    avg = db.execute(
        "SELECT AVG(100.0*correct/total) a "
        "FROM attempts WHERE total>0"
    ).fetchone()["a"] or 0

    if is_admin(message.from_user.id):
        text = (
            "📊 <b>Bot statistikasi</b>\n\n"
            f"📚 Jami testlar: {tests}\n"
            f"🟢 Faol testlar: {active}\n"
            f"👥 Foydalanuvchilar: {users}\n"
            f"📝 Topshirilgan urinishlar: {attempts}\n"
            f"🎯 O‘rtacha natija: {avg:.1f}%"
        )
    else:
        text = (
            "📊 <b>Bot statistikasi</b>\n\n"
            f"👥 Foydalanuvchilar: {users}\n"
            f"📚 Testlar: {tests}\n"
            f"📝 Topshirilgan testlar: {attempts}\n"
            f"🎯 O‘rtacha natija: {avg:.1f}%"
        )

    await message.answer(text, parse_mode="HTML")


@dp.message(Command("me"))
async def cmd_me(message: Message):
    uid = message.from_user.id

    rows = db.execute("""
        SELECT t.title,a.correct,a.total,a.created_at
        FROM attempts a
        JOIN tests t ON t.id=a.test_id
        WHERE a.user_id=?
        ORDER BY a.created_at DESC LIMIT 15
    """, (uid,)).fetchall()

    total = db.execute(
        "SELECT COUNT(*) n FROM attempts WHERE user_id=?", (uid,)
    ).fetchone()["n"]

    correct = db.execute(
        "SELECT SUM(correct) n FROM attempts WHERE user_id=?", (uid,)
    ).fetchone()["n"] or 0

    questions = db.execute(
        "SELECT SUM(total) n FROM attempts WHERE user_id=?", (uid,)
    ).fetchone()["n"] or 0

    percent = round(correct / questions * 100) if questions else 0

    lines = [
        f"👤 <b>{escape(message.from_user.full_name)}</b>",
        f"📝 Topshirilgan urinishlar: {total}",
        f"✅ To‘g‘ri javoblar: {correct}/{questions}",
        f"🎯 Natija: {percent}%",
        "",
        "<b>Oxirgi natijalar:</b>"
    ]

    if not rows:
        lines.append("Siz hali test ishlamagansiz.")

    for r in rows:
        lines.append(
            f"• {escape(r['title'])}: "
            f"{r['correct']}/{r['total']} — {r['created_at']}"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("excel"))
async def cmd_excel(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Bu bo‘lim faqat admin uchun.")
        return

    wb = Workbook()
    ws = wb.active
    ws.title = "Natijalar"

    ws.append([
        "Test", "Foydalanuvchi", "Telegram username",
        "Telegram ID", "To'g'ri", "Jami",
        "Foiz", "Javoblar", "Sana"
    ])

    rows = db.execute("""
        SELECT t.title,a.full_name,a.username,a.user_id,
               a.correct,a.total,a.answers,a.created_at
        FROM attempts a
        JOIN tests t ON t.id=a.test_id
        ORDER BY a.created_at DESC
    """).fetchall()

    for r in rows:
        pct = round(100*r["correct"]/r["total"], 1) if r["total"] else 0
        ws.append([
            r["title"], r["full_name"], r["username"],
            r["user_id"], r["correct"], r["total"],
            pct, r["answers"], r["created_at"]
        ])

    for col in ws.columns:
        letter = col[0].column_letter
        ws.column_dimensions[letter].width = min(
            max(max(len(str(c.value or "")) for c in col) + 2, 12), 35
        )

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    await message.answer_document(
        BufferedInputFile(
            output.read(),
            filename=f"test_hisobot_{datetime.now():%Y%m%d_%H%M}.xlsx"
        ),
        caption="📥 Test natijalari Excel hisoboti"
    )


@dp.callback_query(F.data == "user:tests")
async def user_tests(callback: CallbackQuery):
    uid = callback.from_user.id

    rows = db.execute("""
        SELECT
            t.id,
            t.title,
            MAX(a.correct) AS correct,
            MAX(a.total) AS total,
            MAX(a.created_at) AS last_date
        FROM attempts a
        JOIN tests t ON t.id = a.test_id
        WHERE a.user_id = ?
        GROUP BY t.id
        ORDER BY last_date DESC
    """, (uid,)).fetchall()

    if not rows:
        await callback.message.answer(
            "📚 Siz hali birorta test ishlamagansiz."
        )
        await callback.answer()
        return

    await callback.message.answer(
        "📚 <b>Siz ishlagan testlar</b>\n"
        "Quyida barcha topshirgan testlaringiz:",
        parse_mode="HTML"
    )

    for row in rows:
        correct = row["correct"]
        total = row["total"]
        wrong = total - correct
        percent = round(correct / total * 100) if total else 0

        await callback.message.answer(
            f"📄 <b>{escape(row['title'])}</b>\n\n"
            f"📝 Ishlangan savollar: {total}\n"
            f"✅ To‘g‘ri javoblar: {correct}\n"
            f"❌ Noto‘g‘ri javoblar: {wrong}\n"
            f"🎯 Natija: {percent}%\n"
            f"📅 Sana: {row['last_date']}",
            parse_mode="HTML"
        )

    await callback.answer()


async def begin_test(message: Message, state: FSMContext, test_id: int):
    test = get_test(test_id)
    if not test or not test["is_active"] or test["is_archived"]:
        await message.answer("Bu test hozir faol emas.")
        return
    previous = db.execute("""
        SELECT correct, total
        FROM attempts
        WHERE test_id = ? AND user_id = ?
        LIMIT 1
    """, (test_id, message.from_user.id)).fetchone()

    if previous and not test["allow_retake"]:
        await message.answer(
            "⚠️ Siz bu testni avval topshirgansiz!\n\n"
            f"✅ To‘g‘ri javoblar: {previous['correct']}\n"
            f"❌ Noto‘g‘ri javoblar: "
            f"{previous['total'] - previous['correct']}\n"
            f"📝 Jami: {previous['total']}\n\n"
            "Bir testni faqat bir marta topshirish mumkin."
        )
        return

    key = parse_answers(test["answer_key"])
    await state.update_data(test_id=test_id)
    await state.set_state(UserFlow.answers)
    await message.answer(
        f"📝 <b>{escape(test['title'])}</b>\nSavollar soni: <b>{len(key)}</b>\n\n"
        "Javoblaringizni bitta xabarda yuboring.\n"
        "Namuna: <code>1B, 2C, 3D, 4A</code>\n\nBekor qilish: /cancel",
        parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("user:start:"))
async def user_start_test(callback: CallbackQuery, state: FSMContext):
    await begin_test(callback.message, state, int(callback.data.split(":")[-1]))
    await callback.answer()


@dp.callback_query(F.data.startswith("user:rank:"))
async def user_test_rank(callback: CallbackQuery):
    test_id = int(callback.data.split(":")[-1])
    if not get_test(test_id):
        await callback.answer("Test topilmadi", show_alert=True); return
    await send_test_ranking(callback.message, test_id)
    await callback.answer()


@dp.callback_query(F.data == "user:me")
async def personal_cabinet(callback: CallbackQuery):
    uid = callback.from_user.id
    rows = db.execute("""
        SELECT a.id,a.test_id,t.title,a.correct,a.total,a.answers,a.created_at
        FROM attempts a JOIN tests t ON t.id=a.test_id
        WHERE a.user_id=? ORDER BY a.created_at DESC LIMIT 15
    """, (uid,)).fetchall()
    total_attempts = db.execute("SELECT COUNT(*) n FROM attempts WHERE user_id=?", (uid,)).fetchone()["n"]
    total_correct = db.execute("SELECT SUM(correct) n FROM attempts WHERE user_id=?", (uid,)).fetchone()["n"] or 0
    total_q = db.execute("SELECT SUM(total) n FROM attempts WHERE user_id=?", (uid,)).fetchone()["n"] or 0
    place_row = db.execute("""
        WITH best_per_test AS (
            SELECT user_id, test_id, correct, total,
                   ROW_NUMBER() OVER (
                       PARTITION BY user_id, test_id
                       ORDER BY correct DESC, created_at ASC, id ASC
                   ) rn
            FROM attempts
        ),
        user_pct AS (
            SELECT user_id, 1.0*SUM(correct)/NULLIF(SUM(total),0) pct
            FROM best_per_test
            WHERE rn = 1
            GROUP BY user_id
        )
        SELECT COUNT(*)+1 p FROM user_pct
        WHERE pct > (SELECT pct FROM user_pct WHERE user_id=?)
    """, (uid,)).fetchone()
    place = place_row["p"] if place_row else 1
    pct = round(100*total_correct/total_q) if total_q else 0
    lines = [f"👤 <b>{escape(callback.from_user.full_name)}</b>",
             f"🏅 Umumiy reytingdagi o‘rin: {place}",
             f"📝 Topshirilgan urinishlar: {total_attempts}",
             f"✅ To‘g‘ri javoblar: {total_correct}/{total_q} ({pct}%)", "", "<b>Oxirgi natijalar:</b>"]
    if not rows:
        lines.append("Siz hali test ishlamagansiz.")
    for r in rows:
        lines.append(f"• {escape(r['title'])}: {r['correct']}/{r['total']} — {r['created_at']}")
        kb = InlineKeyboardBuilder()
        kb.button(text="🔎 Xatolar tahlili", callback_data=f"user:detail:{r['id']}")
        await callback.message.answer(
            f"📄 <b>{escape(r['title'])}</b> — {r['correct']}/{r['total']}\n{r['created_at']}",
            parse_mode="HTML", reply_markup=kb.as_markup()
        )
    await callback.message.answer("\n".join(lines), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data.startswith("user:detail:"))
async def attempt_detail(callback: CallbackQuery):
    attempt_id = int(callback.data.split(":")[-1])
    row = db.execute("""
        SELECT a.*,t.title,t.answer_key FROM attempts a JOIN tests t ON t.id=a.test_id
        WHERE a.id=? AND a.user_id=?
    """, (attempt_id, callback.from_user.id)).fetchone()
    if not row:
        await callback.answer("Natija topilmadi.", show_alert=True); return
    submitted = parse_answers(row["answers"])
    key = parse_answers(row["answer_key"])
    wrong = [n for n in key if submitted.get(n) != key[n]]
    lines = [f"🔎 <b>{escape(row['title'])} — xatolar tahlili</b>"]
    if not wrong:
        lines.append("Ajoyib! Xato javob yo‘q.")
    for n in wrong:
        lines.append(f"❌ {n}-savol: siz — {submitted.get(n, '-')}, to‘g‘risi — {key[n]}")
    await callback.message.answer("\n".join(lines), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "user:rating")
async def user_overall_rating(callback: CallbackQuery):
    rows = ranking_rows()
    lines = ["🏆 <b>Umumiy reyting</b>"]
    if not rows:
        lines.append("Hozircha natijalar yo‘q.")
    for i, r in enumerate(rows, 1):
        pct = round(100*r["points"]/r["total_questions"]) if r["total_questions"] else 0
        lines.append(f"{i}. {escape(r['full_name'])} — {pct}%")
    await callback.message.answer("\n".join(lines), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "user:stats")
async def user_stats(callback: CallbackQuery):
    users = db.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    tests = db.execute("SELECT COUNT(*) n FROM tests WHERE is_archived=0").fetchone()["n"]
    attempts = db.execute("SELECT COUNT(*) n FROM attempts").fetchone()["n"]
    avg = db.execute("SELECT AVG(100.0*correct/total) a FROM attempts WHERE total>0").fetchone()["a"] or 0
    await callback.message.answer(
        f"📊 <b>Bot statistikasi</b>\n\n👥 Foydalanuvchilar: {users}\n"
        f"📚 Testlar: {tests}\n📝 Topshirilgan testlar: {attempts}\n🎯 O‘rtacha natija: {avg:.1f}%",
        parse_mode="HTML"
    )
    await callback.answer()


@dp.message(UserFlow.answers)
async def receive_user_answers(message: Message, state: FSMContext):
    save_user(message.from_user)
    data = await state.get_data()
    test_id = data.get("test_id")
    test = get_test(test_id)
    if not test or not test["is_active"] or test["is_archived"]:
        await state.clear()
        await message.answer("Bu test hozir faol emas.")
        return
    try:
        submitted = parse_answers(message.text or "")
        key = parse_answers(test["answer_key"])
    except ValueError as exc:
        await message.answer(f"❌ {exc}\nNamuna: 1B, 2C, 3D")
        return
    if sorted(submitted) != list(range(1, len(key)+1)):
        await message.answer(f"Bu testda {len(key)} ta savol bor. 1 dan {len(key)} gacha barcha javoblarni yuboring.")
        return

    correct_numbers = [n for n in key if submitted[n] == key[n]]
    wrong_numbers = [n for n in key if submitted[n] != key[n]]
    correct, total = len(correct_numbers), len(key)
    percent = round(correct/total*100) if total else 0

    try:
        db.execute("BEGIN")
        previous = db.execute(
            "SELECT id FROM attempts WHERE test_id=? AND user_id=? LIMIT 1",
            (test_id, message.from_user.id)
        ).fetchone()

        if previous and not test["allow_retake"]:
            db.rollback()
            await state.clear()
            await message.answer(
                "⚠️ Siz bu testni allaqachon topshirgansiz.\n"
                "Har bir test uchun faqat bitta urinishga ruxsat beriladi."
            )
            return

        db.execute("""
            INSERT INTO attempts(test_id,user_id,full_name,username,answers,correct,total)
            VALUES(?,?,?,?,?,?,?)
        """, (test_id, message.from_user.id, message.from_user.full_name or "Noma'lum",
              message.from_user.username, ",".join(f"{n}{submitted[n]}" for n in sorted(submitted)),
              correct, total))
        db.commit()
    except Exception:
        db.rollback()
        raise

    rank = db.execute("""
        SELECT COUNT(*)+1 AS place FROM (
            SELECT user_id, MAX(correct) AS best
            FROM attempts
            WHERE test_id=?
            GROUP BY user_id
        ) AS sub
        WHERE sub.best > ?
    """, (test_id, correct)).fetchone()["place"]

    lines = [
        f"📊 <b>{escape(test['title'])} — natijangiz</b>", "",
        f"✅ To‘g‘ri: <b>{correct}</b>",
        f"❌ Noto‘g‘ri: <b>{len(wrong_numbers)}</b>",
        f"📝 Jami: <b>{total}</b>",
        f"🎯 Natija: <b>{percent}%</b>",
        f"🏅 Test reytingidagi o‘rningiz: <b>{rank}</b>"
    ]
    if wrong_numbers:
        lines += ["", "<b>Xato javoblaringiz:</b>"]
        for n in wrong_numbers:
            lines.append(f"• {n}-savol: siz — {submitted[n]}, to‘g‘risi — {key[n]}")
    else:
        lines += ["", "🎉 Ajoyib! Barcha javoblaringiz to‘g‘ri."]
    await state.clear()
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=user_keyboard())


@dp.message()
async def fallback(message: Message):
    if message.from_user:
        save_user(message.from_user)
    if is_admin(message.from_user.id):
        await message.answer("Admin panel uchun /admin buyrug‘ini yuboring.")
    else:
        await message.answer("Menyuni ochish uchun /start buyrug‘ini yuboring.")


async def health(request: web.Request):
    return web.json_response({"status": "ok"})


async def telegram_webhook(request: web.Request):
    if WEBHOOK_SECRET:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if supplied != WEBHOOK_SECRET:
            raise web.HTTPUnauthorized(text="Invalid webhook secret")
    try:
        payload = await request.json()
        update = Update.model_validate(payload, context={"bot": bot})
        await dp.feed_update(bot, update)
    except Exception:
        log.exception("Webhook update qayta ishlashda xatolik")
        raise web.HTTPInternalServerError(text="Update processing failed")
    return web.Response(text="OK")


async def on_startup(app: web.Application):
    await setup_bot_commands()
    if not WEBHOOK_BASE_URL:
        raise RuntimeError("WEBHOOK_BASE_URL muhit o'zgaruvchisida kiritilishi kerak.")
    webhook_url = f"{WEBHOOK_BASE_URL}/webhook"
    await bot.set_webhook(
        webhook_url,
        secret_token=WEBHOOK_SECRET or None,
        drop_pending_updates=False
    )
    log.info("Webhook o‘rnatildi: %s", webhook_url)


async def on_cleanup(app: web.Application):
    await bot.session.close()
    db.conn.close()


def create_app():
    app = web.Application(client_max_size=1024 * 1024)
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_post("/webhook", telegram_webhook)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    web.run_app(create_app(), host="0.0.0.0", port=port)
