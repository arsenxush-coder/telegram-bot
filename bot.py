#!/usr/bin/env python3
"""
Telegram-бот для учёта рабочих дней бригады (солнечные панели)
Библиотека: python-telegram-bot + aiosqlite
"""

import asyncio
import logging
import os
import math
from html import escape
from datetime import datetime, date
from zoneinfo import ZoneInfo
from typing import Optional

import aiosqlite
from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, ContextTypes, filters, TypeHandler, ApplicationHandlerStop
)

# ================== НАСТРОЙКИ ==================
# Секреты задаются в переменных окружения Railway, не храните токен в GitHub.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

# Telegram ID главного администратора через Railway Variables: SUPER_ADMIN_IDS="121318132"
def _parse_ids(value: str) -> list[int]:
    result = []
    for item in value.split(","):
        item = item.strip()
        if item:
            try:
                result.append(int(item))
            except ValueError:
                print(f"Предупреждение: некорректный Telegram ID пропущен: {item!r}")
    return result

SUPER_ADMIN_IDS = _parse_ids(os.environ.get("SUPER_ADMIN_IDS", ""))

# Кто к какой бригаде привязан (полный доступ только к своей)
# brigade_id: 1 = Основная, 2 = Команда Дастана
USER_BRIGADE = {
    # Старые привязки автоматически переносятся в таблицу user_access при запуске.
    722258878: 2,    # Команда Дастана
}

# Кэш прав загружается из SQLite при старте и обновляется при управлении пользователями.
USER_ACCESS_CACHE: dict[int, dict] = {}

# На Railway с Volume: переменная DB_PATH=/data/brigade.db
DB_PATH = os.environ.get("DB_PATH", "brigade.db")
DEFAULT_OT_RATE = 20000  # ₩ за 1 час сверхурочных
HOURS_PER_DAY = 8
KST = ZoneInfo("Asia/Seoul")

def korea_now() -> datetime:
    return datetime.now(KST)

def korea_today() -> str:
    return korea_now().date().isoformat()

def korea_timestamp() -> str:
    # ISO-строка с +09:00; при чтении SQLite переводим и новые, и старые UTC-записи в KST.
    return korea_now().isoformat(timespec="seconds")


def remaining_to_receive(total_sum: int, total_received: int, total_expenses: int) -> int:
    """Остаток договора: стоимость минус денежные поступления и расходы по карте заказчика."""
    return int(total_sum or 0) - int(total_received or 0) - int(total_expenses or 0)

# Состояния ConversationHandler
(
    MARK_DATE, MARK_WORKERS, MARK_OVERTIME,
    ADV_WORKER, ADV_AMOUNT, ADV_NOTE,
    EXP_AMOUNT, EXP_DESC,
    OBJ_TYPE, OBJ_NAME, OBJ_SUM,
    ADD_W_NAME, ADD_W_RATE, ADD_W_PERCENT,
    EDIT_W_VALUE, OT_COEFF,
    OT_WORKER, OT_HOURS,
    RCPT_AMOUNT, RCPT_NOTE,
    CORR_WORKER, CORR_DELTA
) = range(22)
MARK_DAY_VALUE, MARK_DAY_CONFIRM = range(22, 24)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ================== БАЗА ДАННЫХ ==================
async def init_db():
    # создаём папку для базы (нужно для Volume /data)
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS brigades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS workers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                brigade_id INTEGER NOT NULL DEFAULT 1,
                name TEXT NOT NULL,
                daily_rate INTEGER NOT NULL DEFAULT 0,
                percent REAL NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                UNIQUE(brigade_id, name)
            );
            CREATE TABLE IF NOT EXISTS objects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                brigade_id INTEGER NOT NULL DEFAULT 1,
                name TEXT NOT NULL,
                total_sum INTEGER DEFAULT 0,
                work_type TEXT DEFAULT 'profit',
                status TEXT DEFAULT 'open',
                created_at TEXT DEFAULT (datetime('now','+9 hours')),
                closed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS work_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_id INTEGER NOT NULL,
                worker_id INTEGER NOT NULL,
                work_date TEXT NOT NULL,
                days REAL NOT NULL DEFAULT 1,
                overtime_hours REAL NOT NULL DEFAULT 0,
                UNIQUE(object_id, worker_id, work_date)
            );
            CREATE TABLE IF NOT EXISTS advances (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_id INTEGER NOT NULL,
                worker_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                note TEXT,
                created_at TEXT DEFAULT (datetime('now','+9 hours'))
            );
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                amount INTEGER NOT NULL,
                description TEXT,
                created_at TEXT DEFAULT (datetime('now','+9 hours'))
            );
            CREATE TABLE IF NOT EXISTS receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                note TEXT,
                created_at TEXT DEFAULT (datetime('now','+9 hours'))
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_work_logs_worker_date ON work_logs(worker_id, work_date);
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                brigade_id INTEGER NOT NULL,
                object_id INTEGER,
                user_id INTEGER NOT NULL,
                username TEXT,
                user_name TEXT,
                action TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now','+9 hours'))
            );
            CREATE TABLE IF NOT EXISTS user_access (
                user_id INTEGER NOT NULL,
                brigade_id INTEGER NOT NULL,
                role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('manager','user')),
                is_active INTEGER NOT NULL DEFAULT 1,
                added_by INTEGER,
                created_at TEXT NOT NULL,
                PRIMARY KEY(user_id, brigade_id)
            );
        """)
        # Миграция user_access: раньше один Telegram ID мог состоять только в одной бригаде.
        # Пересоздаём таблицу с составным ключом, сохраняя все существующие назначения.
        async with db.execute("PRAGMA table_info(user_access)") as cur:
            access_columns = await cur.fetchall()
        pk_cols = [r[1] for r in sorted(access_columns, key=lambda r: r[5]) if r[5]]
        if pk_cols != ["user_id", "brigade_id"]:
            await db.execute("ALTER TABLE user_access RENAME TO user_access_old")
            await db.execute("""CREATE TABLE user_access (
                user_id INTEGER NOT NULL,
                brigade_id INTEGER NOT NULL,
                role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('manager','user')),
                is_active INTEGER NOT NULL DEFAULT 1,
                added_by INTEGER,
                created_at TEXT NOT NULL,
                PRIMARY KEY(user_id, brigade_id)
            )""")
            await db.execute("""INSERT OR IGNORE INTO user_access
                (user_id, brigade_id, role, is_active, added_by, created_at)
                SELECT user_id, brigade_id, role, is_active, added_by, created_at
                FROM user_access_old""")
            await db.execute("DROP TABLE user_access_old")

        # Бригады
        await db.execute("INSERT OR IGNORE INTO brigades (id, name) VALUES (1, 'Основная')")
        await db.execute("INSERT OR IGNORE INTO brigades (id, name) VALUES (2, 'Команда Дастана')")

        # Миграции старых баз
        for col_sql in [
            "ALTER TABLE workers ADD COLUMN brigade_id INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE objects ADD COLUMN brigade_id INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE objects ADD COLUMN work_type TEXT DEFAULT 'profit'",
            "ALTER TABLE workers ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE work_logs ADD COLUMN overtime_hours REAL NOT NULL DEFAULT 0",
            "ALTER TABLE expenses ADD COLUMN user_id INTEGER",
            "ALTER TABLE expenses ADD COLUMN user_name TEXT",
        ]:
            try:
                await db.execute(col_sql)
            except aiosqlite.OperationalError as exc:
                # При повторном запуске столбец уже существует; другие ошибки не скрываем.
                if "duplicate column name" not in str(exc).lower():
                    raise

        # Работники основной бригады
        workers = [
            ("Хушнуд", 220000, 40),
            ("Бато", 170000, 20),
            ("Мумин", 170000, 20),
            ("Дастан", 170000, 20),
            ("Буни", 160000, 0),
            ("Денис", 160000, 0),
        ]
        for name, rate, pct in workers:
            await db.execute(
                "INSERT OR IGNORE INTO workers (brigade_id, name, daily_rate, percent) VALUES (1, ?, ?, ?)",
                (name, rate, pct)
            )
        await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('ot_rate', ?)",
            (str(DEFAULT_OT_RATE),)
        )
        # Переносим старые привязки из USER_BRIGADE, не затрагивая уже настроенные права.
        for legacy_uid, legacy_bid in USER_BRIGADE.items():
            await db.execute(
                "INSERT OR IGNORE INTO user_access (user_id, brigade_id, role, is_active, created_at) VALUES (?, ?, 'manager', 1, ?)",
                (legacy_uid, legacy_bid, korea_timestamp())
            )
        await db.commit()
        USER_ACCESS_CACHE.clear()
        async with db.execute("SELECT user_id, brigade_id, role, is_active FROM user_access") as cur:
            for row in await cur.fetchall():
                uid, bid, role, active = int(row[0]), int(row[1]), row[2], bool(row[3])
                USER_ACCESS_CACHE.setdefault(uid, {"brigades": {}})["brigades"][bid] = {
                    "role": role, "is_active": active
                }


async def get_setting(key: str, default: str = "") -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else default


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
        await db.commit()


def is_super(user_id: int) -> bool:
    return user_id in SUPER_ADMIN_IDS


def _user_brigade_access(user_id: int, brigade_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> dict:
    if is_super(user_id):
        return {"role": "super", "is_active": True}
    access = USER_ACCESS_CACHE.get(user_id, {}).get("brigades", {}).get(int(brigade_id), {})
    return access


def _active_user_brigades(user_id: int) -> list[int]:
    if is_super(user_id):
        return []
    rows = USER_ACCESS_CACHE.get(user_id, {}).get("brigades", {})
    return sorted(int(bid) for bid, item in rows.items() if item.get("is_active"))


def is_allowed(user_id: int) -> bool:
    return is_super(user_id) or bool(_active_user_brigades(user_id))


def user_role(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> str:
    if is_super(user_id):
        return "super"
    bid = get_user_brigade_id(user_id, context)
    access = _user_brigade_access(user_id, bid, context)
    return access.get("role", "") if access.get("is_active") else ""


def can_manage_users(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> bool:
    return is_super(user_id) or user_role(user_id, context) == "manager"


def get_user_brigade_id(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> int:
    if is_super(user_id):
        if context is not None:
            bid = context.user_data.get("active_brigade_id")
            if bid:
                return int(bid)
        return 1
    available = _active_user_brigades(user_id)
    if not available:
        return int(USER_BRIGADE.get(user_id, 1))
    if context is not None:
        selected = context.user_data.get("active_brigade_id")
        if selected is not None and int(selected) in available:
            return int(selected)
        context.user_data["active_brigade_id"] = available[0]
    return available[0]

def clear_temp_data(context: ContextTypes.DEFAULT_TYPE):
    """Очищает временные данные диалога, сохраняя выбранную главным бригаду."""
    active_brigade = context.user_data.get("active_brigade_id")
    selected_object = context.user_data.get("selected_object_id")
    context.user_data.clear()
    if active_brigade is not None:
        context.user_data["active_brigade_id"] = active_brigade
    if selected_object is not None:
        context.user_data["selected_object_id"] = selected_object


async def audit_log(db, update: Update, context: ContextTypes.DEFAULT_TYPE,
                    object_id: int | None, action: str, details: str):
    user = update.effective_user
    brigade_id = get_user_brigade_id(user.id, context)
    full_name = " ".join(part for part in [user.first_name, user.last_name] if part)
    await db.execute(
        """INSERT INTO audit_logs
           (brigade_id, object_id, user_id, username, user_name, action, details, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (brigade_id, object_id, user.id, user.username, full_name or str(user.id), action, details,
         korea_timestamp())
    )


async def get_brigade_name(brigade_id: int) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT name FROM brigades WHERE id = ?", (brigade_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else f"Бригада {brigade_id}"


async def get_active_object(brigade_id: int = None, context: ContextTypes.DEFAULT_TYPE = None) -> Optional[dict]:
    """Возвращает выбранный открытый объект; если выбор ещё не сделан — последний открытый."""
    if brigade_id is None:
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        selected_id = context.user_data.get("selected_object_id") if context is not None else None
        row = None
        if selected_id is not None:
            async with db.execute(
                "SELECT * FROM objects WHERE id=? AND brigade_id=? AND status='open'",
                (int(selected_id), int(brigade_id))
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            async with db.execute(
                "SELECT * FROM objects WHERE status='open' AND brigade_id=? ORDER BY id DESC LIMIT 1",
                (int(brigade_id),)
            ) as cur:
                row = await cur.fetchone()
            if row is not None and context is not None:
                context.user_data["selected_object_id"] = int(row["id"])
        return dict(row) if row else None


async def get_workers(brigade_id: int, active_only: bool = True) -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if active_only:
            q = "SELECT * FROM workers WHERE brigade_id = ? AND is_active = 1 ORDER BY id"
        else:
            q = "SELECT * FROM workers WHERE brigade_id = ? ORDER BY id"
        async with db.execute(q, (brigade_id,)) as cur:
            return [dict(r) for r in await cur.fetchall()]


def is_admin(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> bool:
    # Главный администратор и бригадир текущей выбранной бригады.
    return can_manage_users(user_id, context)


async def access_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user is None:
        raise ApplicationHandlerStop
    if not is_allowed(user.id):
        # Незарегистрированному человеку разрешён только /start, чтобы он мог узнать свой ID.
        if update.message and update.message.text and update.message.text.strip().startswith("/start"):
            return
        if update.message:
            await update.message.reply_text("⛔ Доступ не предоставлен.\nНапишите /start и отправьте свой Telegram ID бригадиру.")
        elif update.callback_query:
            await update.callback_query.answer("Доступ запрещён", show_alert=True)
        raise ApplicationHandlerStop


def main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    buttons = [
        [KeyboardButton("📅 Отметить день")],
        [KeyboardButton("✏️ Корректировка дней"), KeyboardButton("➕ Сверхурочные")],
        [KeyboardButton("💰 Аванс работнику"), KeyboardButton("💵 Поступление")],
        [KeyboardButton("🧾 Расход"), KeyboardButton("📊 Отчёт")],
        [KeyboardButton("📅 Расходы по дням")],
        [KeyboardButton("🕘 История операций")],
        [KeyboardButton("👷 Работники")],
        [KeyboardButton("🏗️ Объект")],
    ]
    has_manager_access = is_super(user_id) or any(
        item.get("role") == "manager" and item.get("is_active")
        for item in USER_ACCESS_CACHE.get(user_id, {}).get("brigades", {}).values()
    )
    if has_manager_access:
        buttons.append([KeyboardButton("⚙️ Настройки")])
    if has_manager_access:
        buttons.append([KeyboardButton("👥 Пользователи")])
    if is_super(user_id) or len(_active_user_brigades(user_id)) > 1:
        buttons.append([KeyboardButton("🔄 Сменить бригаду")])
    buttons.append([KeyboardButton("ℹ️ Помощь")])
    return ReplyKeyboardMarkup(buttons, resize_keyboard=True)


# ================== СТАРТ ==================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_allowed(user_id):
        await update.message.reply_text(
            "⛔ У вас пока нет доступа к боту.\n\n"
            f"Ваш Telegram ID: <code>{user_id}</code>\n\n"
            "Отправьте этот номер главному администратору или бригадиру, чтобы он добавил вас.",
            parse_mode="HTML"
        )
        return
    bid = get_user_brigade_id(user_id, context)
    bname = await get_brigade_name(bid)
    text = (
        "👋 <b>Бот учёта бригады</b>\n\n"
        f"Бригада: <b>{bname}</b>\n\n"
        "Отмечайте рабочие дни, авансы и расходы.\n"
        "В конце объекта нажмите «Закрыть объект»."
    )
    if is_super(user_id) or len(_active_user_brigades(user_id)) > 1:
        text += "\n\nВы можете переключать доступные бригады кнопкой «🔄 Сменить бригаду»."
    await update.message.reply_text(text, reply_markup=main_keyboard(user_id), parse_mode="HTML")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>Как пользоваться:</b>\n\n"
        "1. 🏗️ Объект → Новый объект → название\n"
        "2. Укажите сумму объекта\n"
        "3. Каждый день: 📅 Отметить день\n"
        "4. Добавляйте авансы и расходы\n"
        "5. Когда закончили — Закрыть объект\n\n"
        "<b>Формула:</b>\n"
        "Прибыль = Сумма объекта − Зарплаты − Расходы\n"
        "Прибыль делится: Хушнуд 40%, Бато/Мумин/Дастан по 20%"
    )
    await update.message.reply_text(text, parse_mode="HTML")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keep = context.user_data.get("active_brigade_id")
    clear_temp_data(context)
    if keep:
        context.user_data["active_brigade_id"] = keep
    await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


async def switch_brigade_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_super(uid):
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT id, name FROM brigades ORDER BY id") as cur:
                rows = await cur.fetchall()
    else:
        allowed = _active_user_brigades(uid)
        if len(allowed) < 2:
            await update.message.reply_text("У вас доступ только к одной бригаде.")
            return
        placeholders = ",".join("?" for _ in allowed)
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(f"SELECT id, name FROM brigades WHERE id IN ({placeholders}) ORDER BY id", allowed) as cur:
                rows = await cur.fetchall()
    buttons = [[InlineKeyboardButton(r["name"], callback_data=f"swbrig_{r['id']}")] for r in rows]
    cur_id = get_user_brigade_id(uid, context)
    cur_name = await get_brigade_name(cur_id)
    await update.message.reply_text(
        f"Сейчас выбрана бригада: <b>{cur_name}</b>\nВыберите другую:",
        reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML"
    )


async def switch_brigade_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = query.from_user.id
    try:
        bid = int(query.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await query.message.reply_text("Не удалось определить бригаду.")
        return
    if not is_super(uid) and bid not in _active_user_brigades(uid):
        await query.answer("У вас нет доступа к этой бригаде", show_alert=True)
        return
    await query.answer()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM brigades WHERE id = ?", (bid,)) as cur:
            if not await cur.fetchone():
                await query.message.reply_text("Такая бригада не найдена.")
                return
    context.user_data["active_brigade_id"] = bid
    context.user_data.pop("selected_object_id", None)
    name = await get_brigade_name(bid)
    await query.message.reply_text(
        f"✅ Переключено на бригаду: <b>{name}</b>",
        parse_mode="HTML", reply_markup=main_keyboard(uid)
    )


# ================== ОБЪЕКТ ==================
async def object_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bid = get_user_brigade_id(update.effective_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM objects WHERE brigade_id=? AND status='open' ORDER BY id DESC", (bid,)) as cur:
            objects = [dict(r) for r in await cur.fetchall()]
    if not objects:
        if is_admin(update.effective_user.id, context):
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Новый объект", callback_data="obj_new")]])
            await update.message.reply_text("Нет открытых объектов. Создайте новый.", reply_markup=kb)
        else:
            await update.message.reply_text("В вашей бригаде сейчас нет открытых объектов. Обратитесь к бригадиру.")
        return
    selected_id = context.user_data.get("selected_object_id")
    selected = next((o for o in objects if o["id"] == selected_id), objects[0])
    context.user_data["selected_object_id"] = selected["id"]
    buttons = []
    for obj in objects:
        prefix = "✅ " if obj["id"] == selected["id"] else ""
        buttons.append([InlineKeyboardButton(f"{prefix}{obj['name']}", callback_data=f"obj_select_{obj['id']}")])
    if is_admin(update.effective_user.id, context):
        if (selected.get("work_type") or "profit") != "daily":
            buttons.append([InlineKeyboardButton("💰 Указать/изменить сумму", callback_data="obj_set_sum")])
    buttons.append([InlineKeyboardButton("📋 Инфо об объекте", callback_data="obj_info")])
    if is_admin(update.effective_user.id, context):
        buttons.extend([
            [InlineKeyboardButton("🔒 Закрыть выбранный объект + отчёт", callback_data="obj_close")],
            [InlineKeyboardButton("➕ Новый объект", callback_data="obj_new")],
        ])
    type_label = "илтан" if (selected.get("work_type") or "profit") == "daily" else "с прибылью"
    text = (f"<b>Выбранный объект:</b> {escape(selected['name'])}\n"
            f"Тип: {type_label}\nСумма: {selected['total_sum']:,} ₩\n"
            f"Статус: открыт\n\nОткрытых объектов: {len(objects)}\n"
            "Нажмите на название, чтобы переключиться.")
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")


async def obj_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    if data in ("obj_close", "obj_close_yes", "obj_close_no", "obj_new", "obj_set_sum") and not is_admin(query.from_user.id, context):
        await query.answer("Только бригадир может управлять объектами", show_alert=True)
        return
    await query.answer()

    if data.startswith("obj_select_"):
        try:
            selected_id = int(data.rsplit("_", 1)[1])
        except ValueError:
            await query.answer("Некорректный объект", show_alert=True)
            return
        bid = get_user_brigade_id(query.from_user.id, context)
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT name FROM objects WHERE id=? AND brigade_id=? AND status='open'", (selected_id, bid)) as cur:
                row = await cur.fetchone()
        if not row:
            await query.answer("Объект не найден или уже закрыт", show_alert=True)
            return
        context.user_data["selected_object_id"] = selected_id
        await query.message.reply_text(f"✅ Текущий объект: <b>{escape(row[0])}</b>", parse_mode="HTML")
        return

    if data == "obj_info":
        obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
        if not obj:
            await query.message.reply_text("Нет активного объекта.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT COUNT(DISTINCT work_date) FROM work_logs WHERE object_id = ?", (obj["id"],)) as cur:
                days = (await cur.fetchone())[0]
            async with db.execute("SELECT COALESCE(SUM(amount),0) FROM expenses WHERE object_id = ?", (obj["id"],)) as cur:
                exp = (await cur.fetchone())[0]
            async with db.execute("SELECT COALESCE(SUM(amount),0) FROM advances WHERE object_id = ?", (obj["id"],)) as cur:
                adv = (await cur.fetchone())[0]
            async with db.execute("SELECT COALESCE(SUM(amount),0) FROM receipts WHERE object_id = ?", (obj["id"],)) as cur:
                received = (await cur.fetchone())[0]
        total = obj["total_sum"] or 0
        left = remaining_to_receive(total, received, exp)
        text = (
            f"<b>Объект:</b> {obj['name']}\n"
            f"Сумма договора: <b>{total:,} ₩</b>\n"
            f"Получено переводами: <b>{received:,} ₩</b>\n"
            f"Расходы по карте заказчика (зачтены): <b>{exp:,} ₩</b>\n"
            f"{'Осталось получить' if left >= 0 else 'Зачтено сверх суммы договора'}: <b>{abs(left):,} ₩</b>\n"
            f"Рабочих дней: {days}\n"
            f"Авансы работникам: {adv:,} ₩"
        )
        await query.message.reply_text(text, parse_mode="HTML")
        return

    if data == "obj_close":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Да, закрыть", callback_data="obj_close_yes")],
            [InlineKeyboardButton("❌ Нет", callback_data="obj_close_no")],
        ])
        await query.message.reply_text("Закрыть текущий объект?", reply_markup=kb)
        return

    if data == "obj_close_no":
        await query.message.delete()
        return

    if data == "obj_close_yes":
        obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
        if not obj:
            await query.message.reply_text("Нет активного объекта.")
            return
        brigade_id = get_user_brigade_id(update.effective_user.id, context)
        report = await generate_report(obj["id"], brigade_id)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE objects SET status = 'closed', closed_at = ? WHERE id = ?",
                             (korea_timestamp(), obj["id"]))
            await db.commit()
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT id FROM objects WHERE brigade_id=? AND status='open' ORDER BY id DESC LIMIT 1", (brigade_id,)) as cur:
                next_obj = await cur.fetchone()
        if next_obj:
            context.user_data["selected_object_id"] = int(next_obj["id"])
        else:
            context.user_data.pop("selected_object_id", None)
        await query.message.reply_text(f"🔒 Объект «{obj['name']}» закрыт.\n\n{report}", parse_mode="HTML",
                                       reply_markup=main_keyboard(update.effective_user.id))
        return


async def start_new_object(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id, context):
        await query.answer("Только бригадир может создавать объекты", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 С прибылью (%, остаток)", callback_data="type_profit")],
        [InlineKeyboardButton("📅 Работа за илтан (только дневная)", callback_data="type_daily")],
    ])
    await query.message.reply_text("Выберите тип работы:", reply_markup=kb)
    return OBJ_TYPE


async def choose_work_type(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "type_profit":
        context.user_data["work_type"] = "profit"
        type_name = "с прибылью"
    else:
        context.user_data["work_type"] = "daily"
        type_name = "за илтан"
    await query.message.reply_text(
        f"Тип: <b>{type_name}</b>\n\nВведите название объекта:",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return OBJ_NAME


async def start_set_sum(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id, context):
        await query.answer("Только бригадир может менять сумму объекта", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    await query.message.reply_text(
        "Введите сумму объекта (только число):",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return OBJ_SUM


async def obj_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    name = update.message.text.strip()
    if not name:
        await update.message.reply_text("Введите название объекта:")
        return OBJ_NAME
    work_type = context.user_data.get("work_type", "profit")
    bid = get_user_brigade_id(update.effective_user.id, context)
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "INSERT INTO objects (brigade_id, name, work_type, status) VALUES (?, ?, ?, 'open')",
                (bid, name, work_type)
            )
            await db.commit()
            new_id = cur.lastrowid
            context.user_data["selected_object_id"] = int(new_id)
    except Exception as e:
        logger.exception("Ошибка создания объекта")
        await update.message.reply_text(
            f"❌ Ошибка сохранения объекта: {e}\n"
            f"Путь БД: {DB_PATH}\nБригада: {bid}"
        )
        return ConversationHandler.END

    # проверка, что объект реально в базе
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM objects WHERE id=? AND brigade_id=?", (new_id, bid)) as cur:
            row = await cur.fetchone()
            obj = dict(row) if row else None
    type_text = "за илтан" if work_type == "daily" else "с прибылью"
    bname = await get_brigade_name(bid)
    if obj and obj.get("name") == name:
        msg = (
            f"✅ Объект «{name}» создан ({type_text})\n"
            f"Бригада: {bname}\n"
            f"ID: {obj['id']}"
        )
        if work_type == "profit":
            msg += "\n\nТеперь: 🏗️ Объект → Указать сумму"
    else:
        msg = (
            f"⚠ Объект записан (id={new_id}), но не найден как активный.\n"
            f"Бригада: {bid}, БД: {DB_PATH}\n"
            f"Напишите /start и снова 🏗️ Объект"
        )
    await update.message.reply_text(msg, reply_markup=main_keyboard(update.effective_user.id))
    keep = context.user_data.get("active_brigade_id")
    clear_temp_data(context)
    if keep:
        context.user_data["active_brigade_id"] = keep
    return ConversationHandler.END


async def obj_sum(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        amount = int(update.message.text.replace(" ", "").replace(",", ""))
        if amount < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите целое положительное число.")
        return OBJ_SUM
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Нет активного объекта.")
        return ConversationHandler.END
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE objects SET total_sum = ? WHERE id = ?", (amount, obj["id"]))
        await db.commit()
    await update.message.reply_text(f"✅ Сумма объекта: {amount:,} ₩", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


# ================== ОТМЕТИТЬ ДЕНЬ ==================
async def mark_day_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Сначала создайте объект (🏗️ Объект).")
        return ConversationHandler.END
    context.user_data["object_id"] = obj["id"]
    context.user_data["mark_user_id"] = update.effective_user.id
    context.user_data["selected"] = set()
    today = korea_today()
    kb = ReplyKeyboardMarkup([[KeyboardButton("Сегодня")], [KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    await update.message.reply_text(f"Введите дату (ГГГГ-ММ-ДД) или нажмите «Сегодня» ({today}):", reply_markup=kb)
    return MARK_DATE


async def mark_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    if text == "❌ Отмена":
        return await cancel(update, context)
    if text == "Сегодня":
        work_date = korea_today()
    else:
        try:
            datetime.strptime(text.strip(), "%Y-%m-%d")
            work_date = text.strip()
        except ValueError:
            await update.message.reply_text("Неверный формат. Пример: 2026-10-12")
            return MARK_DATE
    context.user_data["work_date"] = work_date
    workers = await get_workers(get_user_brigade_id(update.effective_user.id, context))
    buttons = []
    row = []
    for i, w in enumerate(workers):
        row.append(InlineKeyboardButton(w["name"], callback_data=f"wd_{w['id']}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("✔️ Готово", callback_data="wd_done")])
    await update.message.reply_text(f"Дата: <b>{work_date}</b>\nВыберите, кто вышел:",
                                    reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    return MARK_WORKERS


async def mark_workers_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    selected = context.user_data.get("selected", set())

    if data == "wd_done":
        if not selected:
            await query.answer("Выберите хотя бы одного!", show_alert=True)
            return MARK_WORKERS
        await query.answer()
        workers = await get_workers(get_user_brigade_id(query.from_user.id, context))
        context.user_data["day_queue"] = [w for w in workers if w["id"] in selected]
        context.user_data["day_index"] = 0
        return await prompt_day_value(query.message, context)

    if data in ("wd_cross_yes", "wd_cross_no"):
        await query.answer()
        if data == "wd_cross_no":
            await query.message.reply_text("Запись на этом объекте пропущена.")
            return await continue_day_queue(query.message, context)
        await save_current_day(query.message, context)
        return await continue_day_queue(query.message, context)

    await query.answer()
    if data.startswith("wd_"):
        try:
            wid = int(data.split("_", 1)[1])
        except ValueError:
            return MARK_WORKERS
        if wid in selected:
            selected.remove(wid)
        else:
            selected.add(wid)
        context.user_data["selected"] = selected

    workers = await get_workers(get_user_brigade_id(query.from_user.id, context))
    buttons, row = [], []
    for w in workers:
        mark = "✅ " if w["id"] in selected else ""
        row.append(InlineKeyboardButton(f"{mark}{w['name']}", callback_data=f"wd_{w['id']}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("✔️ Готово", callback_data="wd_done")])
    await query.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(buttons))
    return MARK_WORKERS


async def prompt_day_value(message, context):
    queue = context.user_data.get("day_queue", [])
    idx = context.user_data.get("day_index", 0)
    if idx >= len(queue):
        names = context.user_data.get("day_saved_names", [])
        text = "\n".join(names) if names else "Новых отметок нет."
        await message.reply_text("Готово. Записано:\n" + text, reply_markup=main_keyboard(context.user_data.get("mark_user_id", message.chat_id)))
        clear_temp_data(context)
        return ConversationHandler.END
    worker = queue[idx]
    context.user_data["day_worker_id"] = worker["id"]
    context.user_data["day_worker_name"] = worker["name"]
    await message.reply_text(
        f"Сколько дней отработал <b>{escape(worker['name'])}</b> на выбранном объекте?\n"
        "Введите число, например <code>1</code>, <code>0.5</code> или <code>0.3</code>.",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return MARK_DAY_VALUE


async def continue_day_queue(message, context):
    context.user_data["day_index"] = context.user_data.get("day_index", 0) + 1
    return await prompt_day_value(message, context)


async def save_current_day(message, context):
    object_id = int(context.user_data["object_id"])
    worker_id = int(context.user_data["day_worker_id"])
    work_date = context.user_data["work_date"]
    days_val = float(context.user_data["pending_days"])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO work_logs (object_id, worker_id, work_date, days, overtime_hours) VALUES (?, ?, ?, ?, 0)",
            (object_id, worker_id, work_date, days_val)
        )
        await db.commit()
    context.user_data.setdefault("day_saved_names", []).append(
        f"{context.user_data['day_worker_name']}: {days_val:g} дн."
    )


async def mark_day_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        days_val = float(update.message.text.strip().replace(",", "."))
        if not math.isfinite(days_val) or days_val <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите положительное число, например 1, 0.5 или 0.3.")
        return MARK_DAY_VALUE

    object_id = int(context.user_data["object_id"])
    worker_id = int(context.user_data["day_worker_id"])
    work_date = context.user_data["work_date"]
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, days FROM work_logs WHERE object_id=? AND worker_id=? AND work_date=?",
            (object_id, worker_id, work_date)
        ) as cur:
            same = await cur.fetchone()
        if same and float(same["days"] or 0) > 0:
            await update.message.reply_text(
                f"⚠️ {context.user_data['day_worker_name']} уже отмечен на этом объекте за {work_date}: {float(same['days']):g} дн. Повторная запись запрещена, чтобы не задвоить зарплату."
            )
            return await continue_day_queue(update.message, context)
        if same and float(same["days"] or 0) == 0:
            await db.execute("UPDATE work_logs SET days=? WHERE id=?", (days_val, same["id"]))
            await db.commit()
            context.user_data.setdefault("day_saved_names", []).append(
                f"{context.user_data['day_worker_name']}: {days_val:g} дн."
            )
            return await continue_day_queue(update.message, context)
        async with db.execute(
            """SELECT o.name, wl.days FROM work_logs wl JOIN objects o ON o.id=wl.object_id
               WHERE wl.worker_id=? AND wl.work_date=? AND wl.object_id<>? AND o.brigade_id=? AND wl.days>0
               ORDER BY o.id DESC""",
            (worker_id, work_date, object_id, get_user_brigade_id(update.effective_user.id, context))
        ) as cur:
            other_rows = await cur.fetchall()
    context.user_data["pending_days"] = days_val
    if other_rows:
        details = "\n".join(f"• {escape(r['name'])}: {float(r['days']):g} дн." for r in other_rows)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Всё равно записать", callback_data="wd_cross_yes")],
            [InlineKeyboardButton("Пропустить", callback_data="wd_cross_no")],
        ])
        await update.message.reply_text(
            f"⚠️ <b>{escape(context.user_data['day_worker_name'])}</b> уже отмечен {work_date} на другом объекте:\n{details}\n\n"
            f"Ты вводишь {days_val:g} дн. на текущем объекте. Продолжить?",
            parse_mode="HTML", reply_markup=kb
        )
        return MARK_DAY_CONFIRM
    await save_current_day(update.message, context)
    return await continue_day_queue(update.message, context)


async def mark_overtime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        hours = float(update.message.text.replace(",", "."))
        if hours < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите число ≥ 0")
        return MARK_OVERTIME

    selected_workers = context.user_data["selected_workers"]
    ot_index = context.user_data["ot_index"]
    overtime = context.user_data.get("overtime", {})
    worker = selected_workers[ot_index]
    overtime[worker["id"]] = hours
    ot_index += 1

    if ot_index >= len(selected_workers):
        object_id = context.user_data["object_id"]
        work_date = context.user_data["work_date"]
        async with aiosqlite.connect(DB_PATH) as db:
            for w in selected_workers:
                await db.execute(
                    """INSERT INTO work_logs (object_id, worker_id, work_date, days, overtime_hours)
                       VALUES (?, ?, ?, 0, ?)
                       ON CONFLICT(object_id, worker_id, work_date)
                       DO UPDATE SET overtime_hours=excluded.overtime_hours""",
                    (object_id, w["id"], work_date, overtime.get(w["id"], 0))
                )
            await db.commit()
        names = ", ".join(w["name"] for w in selected_workers)
        await update.message.reply_text(f"✅ Отмечено за {work_date}:\n{names}",
                                        reply_markup=main_keyboard(update.effective_user.id))
        clear_temp_data(context)
        return ConversationHandler.END
    else:
        context.user_data["ot_index"] = ot_index
        context.user_data["overtime"] = overtime
        next_w = selected_workers[ot_index]
        await update.message.reply_text(f"Сверхурочные часы для <b>{next_w['name']}</b> (0 если нет):", parse_mode="HTML")
        return MARK_OVERTIME


# ================== АВАНС ==================
async def advance_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Сначала создайте объект.")
        return ConversationHandler.END
    context.user_data["object_id"] = obj["id"]
    workers = await get_workers(get_user_brigade_id(update.effective_user.id, context))
    buttons = [[InlineKeyboardButton(w["name"], callback_data=f"adv_{w['id']}")] for w in workers]
    buttons.append([InlineKeyboardButton("👥 Всем работникам", callback_data="adv_all")])
    await update.message.reply_text("Кому скорректировать аванс? Можно выбрать одного или сразу всех работников.", reply_markup=InlineKeyboardMarkup(buttons))
    return ADV_WORKER


async def advance_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    target = query.data.split("_", 1)[1]
    if target == "all":
        context.user_data["worker_ids"] = [w["id"] for w in await get_workers(get_user_brigade_id(query.from_user.id, context))]
        context.user_data["worker_names"] = [w["name"] for w in await get_workers(get_user_brigade_id(query.from_user.id, context))]
    else:
        wid = int(target)
        context.user_data["worker_ids"] = [wid]
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT name FROM workers WHERE id=?", (wid,)) as cur:
                row = await cur.fetchone()
        context.user_data["worker_names"] = [row[0] if row else str(wid)]
    await query.message.reply_text("Введите сумму корректировки для каждого выбранного работника:\n➕ Например, 50000 — добавить аванс\n➖ Например, -20000 — уменьшить аванс или отметить возврат денег\nНоль вводить не нужно.",
                                   reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
    return ADV_AMOUNT


async def advance_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        amount = int(update.message.text.replace(" ", "").replace(",", ""))
        if amount == 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите ненулевую сумму: положительную для добавления или отрицательную для уменьшения аванса.")
        return ADV_AMOUNT
    context.user_data["amount"] = amount
    await update.message.reply_text(
        "Комментарий (или нажмите «Нет»):",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("Нет")], [KeyboardButton("❌ Отмена")]],
            resize_keyboard=True
        )
    )
    return ADV_NOTE


async def advance_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    note = "" if update.message.text.strip() in ("Нет", "-", "нет") else update.message.text.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        worker_ids = context.user_data.get("worker_ids", [context.user_data.get("worker_id")])
        for wid in worker_ids:
            if wid is not None:
                await db.execute(
                    "INSERT INTO advances (object_id, worker_id, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    (context.user_data["object_id"], wid, context.user_data["amount"], note, korea_timestamp())
                )
                await audit_log(db, update, context, context.user_data["object_id"], "Аванс",
                                f"Работник ID {wid}; сумма {context.user_data['amount']:+,} ₩; {note or 'без комментария'}")
        await db.commit()
    names = ", ".join(context.user_data.get("worker_names", [])) or "выбранным работникам"
    amount = context.user_data["amount"]
    action = "Аванс добавлен" if amount > 0 else "Аванс уменьшен / возврат учтён"
    await update.message.reply_text(f"✅ {action}: {amount:+,} ₩ на каждого. Работники: {names}",
                                    reply_markup=main_keyboard(update.effective_user.id))
    clear_temp_data(context)
    return ConversationHandler.END


# ================== РАСХОД ==================
async def expense_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Сначала создайте объект.")
        return ConversationHandler.END
    context.user_data["object_id"] = obj["id"]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🍽 Питание", callback_data="exp_food"),
         InlineKeyboardButton("🚗 Дорога", callback_data="exp_transport")],
        [InlineKeyboardButton("🏠 Проживание", callback_data="exp_housing"),
         InlineKeyboardButton("🔧 Техника", callback_data="exp_technician")],
        [InlineKeyboardButton("📦 Другое", callback_data="exp_other")],
    ])
    await update.message.reply_text("Выберите категорию расхода:", reply_markup=kb)
    return EXP_AMOUNT  # после выбора категории сразу сумма


async def expense_cat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    cat = query.data.split("_")[1]
    context.user_data["category"] = cat
    await query.message.reply_text("Сумма расхода (только число):",
                                   reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
    return EXP_AMOUNT


async def expense_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        amount = int(update.message.text.replace(" ", "").replace(",", ""))
        if amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите положительное число.")
        return EXP_AMOUNT
    context.user_data["amount"] = amount
    await update.message.reply_text(
        "Описание расхода (или нажмите «Нет»):",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("Нет")], [KeyboardButton("❌ Отмена")]],
            resize_keyboard=True
        )
    )
    return EXP_DESC


async def expense_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    desc = "" if update.message.text.strip() in ("Нет", "-", "нет") else update.message.text.strip()
    cat_names = {"food": "Питание", "transport": "Дорога", "housing": "Проживание",
                 "technician": "Техника", "other": "Другое"}
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO expenses (object_id, category, amount, description, user_id, user_name, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (context.user_data["object_id"], context.user_data["category"], context.user_data["amount"], desc,
             update.effective_user.id,
             " ".join(x for x in [update.effective_user.first_name, update.effective_user.last_name] if x) or update.effective_user.username or str(update.effective_user.id),
             korea_timestamp())
        )
        await audit_log(db, update, context, context.user_data["object_id"], "Расход",
                        f"Категория: {cat_names.get(context.user_data['category'], context.user_data['category'])}; сумма {context.user_data['amount']:,} ₩; {desc or 'без описания'}")
        await db.commit()
    await update.message.reply_text(
        f"✅ Расход {context.user_data['amount']:,} ₩ ({cat_names.get(context.user_data['category'])}) добавлен.",
        reply_markup=main_keyboard(update.effective_user.id)
    )
    clear_temp_data(context)
    return ConversationHandler.END


# ================== УПРАВЛЕНИЕ ПОЛЬЗОВАТЕЛЯМИ ==================
async def users_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not can_manage_users(uid, context):
        await update.message.reply_text("Нет доступа.")
        return
    bid = get_user_brigade_id(uid, context)
    bname = await get_brigade_name(bid)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить пользователя", callback_data="usr_add")],
        [InlineKeyboardButton("📋 Список пользователей", callback_data="usr_list")],
    ])
    await update.message.reply_text(f"Управление доступом · <b>{bname}</b>", reply_markup=kb, parse_mode="HTML")


async def users_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not can_manage_users(uid, context):
        await q.answer("Нет доступа", show_alert=True)
        return
    await q.answer()
    if q.data == "usr_add":
        context.user_data["user_access_add_brigade"] = get_user_brigade_id(uid, context)
        await q.message.reply_text(
            "Введите Telegram ID нового пользователя.\n"
            "Человек должен сначала написать боту /start, чтобы узнать свой ID.",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
        )
        context.user_data["awaiting_user_access_id"] = True
        return
    if q.data == "usr_list":
        bid = get_user_brigade_id(uid, context)
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT user_id, role, is_active FROM user_access WHERE brigade_id=? ORDER BY is_active DESC, user_id",
                (bid,)
            ) as cur:
                rows = await cur.fetchall()
        if not rows:
            await q.message.reply_text("В этой бригаде пока нет добавленных пользователей.")
            return
        buttons = []
        lines = ["<b>Пользователи бригады:</b>"]
        for row in rows:
            role_name = "Бригадир" if row["role"] == "manager" else "Пользователь"
            status = "✅" if row["is_active"] else "⛔"
            lines.append(f"{status} <code>{row['user_id']}</code> — {role_name}")
            if row["is_active"]:
                buttons.append([InlineKeyboardButton(f"⛔ Отключить {row['user_id']}", callback_data=f"usr_off_{row['user_id']}")])
            else:
                buttons.append([InlineKeyboardButton(f"✅ Вернуть {row['user_id']}", callback_data=f"usr_on_{row['user_id']}")])
        await q.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        return
    if q.data.startswith(("usr_off_", "usr_on_")):
        enable = q.data.startswith("usr_on_")
        try:
            target_id = int(q.data.rsplit("_", 1)[1])
        except ValueError:
            return
        bid = get_user_brigade_id(uid, context)
        if target_id == uid and not is_super(uid):
            await q.message.reply_text("Нельзя отключить собственный доступ.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            if not is_super(uid):
                async with db.execute("SELECT role FROM user_access WHERE user_id=? AND brigade_id=?", (target_id, bid)) as cur:
                    target_row = await cur.fetchone()
                if target_row and target_row[0] == "manager":
                    await q.message.reply_text("Бригадир не может отключать другого бригадира.")
                    return
            await db.execute(
                "UPDATE user_access SET is_active=? WHERE user_id=? AND brigade_id=?",
                (1 if enable else 0, target_id, bid)
            )
            await db.commit()
        if target_id in USER_ACCESS_CACHE:
            USER_ACCESS_CACHE[target_id].setdefault("brigades", {}).setdefault(int(bid), {})["is_active"] = enable
        await q.message.reply_text("Доступ восстановлен." if enable else "Доступ отключён.")
        return
    if q.data.startswith("usr_role_"):
        role = q.data.rsplit("_", 1)[1]
        target_id = context.user_data.get("pending_user_access_id")
        bid = context.user_data.get("user_access_add_brigade")
        if not target_id or not bid or role not in ("manager", "user"):
            await q.message.reply_text("Не удалось завершить добавление. Начните заново через «Пользователи».")
            return
        # Бригадир может назначать только обычных пользователей; повышать права может только главный.
        if role == "manager" and not is_super(uid):
            await q.message.reply_text("Назначать бригадиров может только главный администратор.")
            return
        if target_id in SUPER_ADMIN_IDS:
            await q.message.reply_text("Главного администратора нельзя добавить как обычного пользователя.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT role FROM user_access WHERE user_id=? AND brigade_id=?", (target_id, bid)) as cur:
                existing_access = await cur.fetchone()
            if existing_access and not is_super(uid) and existing_access[0] == "manager":
                await q.message.reply_text("Изменять доступ другого бригадира может только главный администратор.")
                return
            await db.execute(
                "INSERT INTO user_access (user_id, brigade_id, role, is_active, added_by, created_at) "
                "VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT(user_id, brigade_id) DO UPDATE SET "
                "role=excluded.role, is_active=1, added_by=excluded.added_by",
                (target_id, bid, role, uid, korea_timestamp())
            )
            await db.commit()
        USER_ACCESS_CACHE.setdefault(target_id, {"brigades": {}}).setdefault("brigades", {})[int(bid)] = {
            "role": role, "is_active": True
        }
        context.user_data.pop("pending_user_access_id", None)
        context.user_data.pop("awaiting_user_access_id", None)
        context.user_data.pop("user_access_add_brigade", None)
        role_label = "Бригадир" if role == "manager" else "Пользователь"
        await q.message.reply_text(
            f"✅ Пользователь <code>{target_id}</code> добавлен.\nРоль: <b>{role_label}</b>",
            parse_mode="HTML", reply_markup=main_keyboard(uid)
        )


async def users_id_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("awaiting_user_access_id"):
        return
    if update.message.text == "❌ Отмена":
        context.user_data.pop("awaiting_user_access_id", None)
        context.user_data.pop("user_access_add_brigade", None)
        await update.message.reply_text("Добавление отменено.", reply_markup=main_keyboard(update.effective_user.id))
        return
    try:
        target_id = int(update.message.text.strip())
        if target_id <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Нужен числовой Telegram ID. Попробуйте ещё раз.")
        return
    if target_id in SUPER_ADMIN_IDS:
        await update.message.reply_text("Этот ID уже является главным администратором.")
        return
    context.user_data["pending_user_access_id"] = target_id
    context.user_data["awaiting_user_access_id"] = False
    rows = [[InlineKeyboardButton("👷 Пользователь", callback_data="usr_role_user")]]
    if is_super(update.effective_user.id):
        rows.append([InlineKeyboardButton("🛠 Бригадир", callback_data="usr_role_manager")])
    await update.message.reply_text("Выберите уровень доступа:", reply_markup=InlineKeyboardMarkup(rows))


# ================== РАБОТНИКИ ==================
async def workers_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    workers = await get_workers(get_user_brigade_id(update.effective_user.id, context), active_only=False)
    text = "<b>Список работников:</b>\n\n"
    for w in workers:
        status = "✅" if w["is_active"] else "❌"
        pct = f" + {w['percent']}%" if w["percent"] else ""
        text += f"{status} <b>{w['name']}</b> — {w['daily_rate']:,} ₩/день{pct}\n"
    kb = None
    if is_admin(update.effective_user.id, context):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить", callback_data="w_add")],
            [InlineKeyboardButton("✏️ Изменить ставку/%", callback_data="w_edit")],
            [InlineKeyboardButton("🗑 Удалить работника", callback_data="w_delete")],
        ])
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def start_add_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Вход в диалог добавления работника (только для бригадира/главного)."""
    query = update.callback_query
    if not is_admin(query.from_user.id, context):
        await query.answer("Недостаточно прав", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    # сохраняем бригаду, чистим временные поля прошлого диалога
    keep = context.user_data.get("active_brigade_id")
    for k in list(context.user_data.keys()):
        if k != "active_brigade_id":
            context.user_data.pop(k, None)
    if keep:
        context.user_data["active_brigade_id"] = keep
    await query.message.reply_text(
        "Имя нового работника:\n(или /start чтобы выйти)",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return ADD_W_NAME


async def workers_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id, context):
        await query.answer("Недостаточно прав", show_alert=True)
        return
    await query.answer()
    if query.data == "w_edit":
        brigade_id = get_user_brigade_id(update.effective_user.id, context)
        workers = await get_workers(brigade_id, active_only=False)
        buttons = [[InlineKeyboardButton(w["name"], callback_data=f"wedit_{w['id']}")] for w in workers]
        buttons.append([InlineKeyboardButton("👥 Изменить всем работникам", callback_data="wedit_all")])
        await query.message.reply_text("Выберите работника или измените ставку и процент сразу всем:", reply_markup=InlineKeyboardMarkup(buttons))
        return
    if query.data == "w_delete":
        workers = await get_workers(get_user_brigade_id(update.effective_user.id, context), active_only=True)
        if not workers:
            await query.message.reply_text("Нет активных работников.")
            return
        buttons = [[InlineKeyboardButton(f"🗑 {w['name']}", callback_data=f"wdel_{w['id']}")] for w in workers]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="wdel_cancel")])
        await query.message.reply_text(
            "Кого удалить?\n(работник исчезнет из списка, история сохранится)",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return


async def worker_delete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id, context):
        await query.answer("Недостаточно прав", show_alert=True)
        return
    await query.answer()
    data = query.data
    if data == "wdel_cancel":
        await query.message.reply_text("Отменено.", reply_markup=main_keyboard(query.from_user.id))
        return
    wid = int(data.split("_")[1])
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT name FROM workers WHERE id = ?", (wid,)) as cur:
            row = await cur.fetchone()
        if not row:
            await query.message.reply_text("Работник не найден.")
            return
        name = row[0]
        # Деактивируем (история сохраняется)
        await db.execute("UPDATE workers SET is_active = 0 WHERE id = ?", (wid,))
        await db.commit()
    await query.message.reply_text(
        f"✅ Работник <b>{name}</b> удалён из списка.\n"
        "(История его дней и авансов сохранена)",
        parse_mode="HTML",
        reply_markup=main_keyboard(query.from_user.id)
    )


async def add_worker_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    name = update.message.text.strip()
    if not name:
        await update.message.reply_text("Имя не может быть пустым. Введите имя:")
        return ADD_W_NAME
    context.user_data["new_name"] = name
    await update.message.reply_text("Дневная ставка (целое число в вонах, не меньше 0):")
    return ADD_W_RATE


async def add_worker_rate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        rate = int(update.message.text.replace(" ", "").replace(",", ""))
        if rate < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите целое число 0 или больше.")
        return ADD_W_RATE
    context.user_data["new_rate"] = rate
    await update.message.reply_text("Процент от прибыли (0 если нет):")
    return ADD_W_PERCENT


async def add_worker_percent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        pct = float(update.message.text.replace(",", "."))
    except ValueError:
        await update.message.reply_text("Введите число от 0 до 100.")
        return ADD_W_PERCENT
    if not 0 <= pct <= 100:
        await update.message.reply_text("Процент должен быть от 0 до 100.")
        return ADD_W_PERCENT
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            bid = get_user_brigade_id(update.effective_user.id, context)
            await db.execute(
                "INSERT INTO workers (brigade_id, name, daily_rate, percent) VALUES (?, ?, ?, ?)",
                (bid, context.user_data["new_name"], context.user_data["new_rate"], pct)
            )
            await db.commit()
        except aiosqlite.IntegrityError:
            await update.message.reply_text("Такое имя уже есть.")
            return ConversationHandler.END
    name = context.user_data.get("new_name", "")
    rate = context.user_data.get("new_rate", 0)
    await update.message.reply_text(
        f"✅ {name} добавлен: {rate:,} ₩ + {pct}%",
        reply_markup=main_keyboard(update.effective_user.id)
    )
    keep = context.user_data.get("active_brigade_id")
    clear_temp_data(context)
    if keep:
        context.user_data["active_brigade_id"] = keep
    return ConversationHandler.END




async def worker_edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id, context):
        await query.answer("Недостаточно прав", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    target = query.data.split("_", 1)[1]
    brigade_id = get_user_brigade_id(query.from_user.id, context)
    if target == "all":
        context.user_data["edit_all_workers"] = True
        worker_label = "Все активные работники бригады"
        current_label = "Для всех будет установлено одинаковое значение."
    else:
        try:
            wid = int(target)
        except (ValueError, IndexError):
            await query.message.reply_text("Не удалось определить работника.")
            return ConversationHandler.END
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT name, daily_rate, percent FROM workers WHERE id = ? AND brigade_id = ?",
                (wid, brigade_id)
            ) as cur:
                worker = await cur.fetchone()
        if not worker:
            await query.message.reply_text("Работник не найден в текущей бригаде.")
            return ConversationHandler.END
        context.user_data["edit_worker_id"] = wid
        worker_label = worker[0]
        current_label = f"Текущая ставка: {worker[1]:,} ₩/день\nТекущий процент: {worker[2]}%"
    await query.message.reply_text(
        f"Работник: {worker_label}\n{current_label}\n\n"
        "Введите новую дневную ставку и процент через пробел.\n"
        "Например: 170000 20\n"
        "Если процент не нужен, укажите 0.",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return EDIT_W_VALUE


async def worker_edit_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    parts = update.message.text.split()
    if len(parts) != 2:
        await update.message.reply_text("Введите два значения через пробел, например: 170000 20")
        return EDIT_W_VALUE
    try:
        # Ставка целая; допускаем ввод 170,000 или 170000.
        rate_text = parts[0].replace(",", "")
        rate = int(rate_text)
        percent = float(parts[1].replace(",", "."))
        if rate < 0 or not 0 <= percent <= 100:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Ставка должна быть целым числом ≥ 0, процент — от 0 до 100.")
        return EDIT_W_VALUE

    wid = context.user_data.get("edit_worker_id")
    brigade_id = get_user_brigade_id(update.effective_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        if context.user_data.get("edit_all_workers"):
            cur = await db.execute(
                "UPDATE workers SET daily_rate = ?, percent = ? WHERE brigade_id = ? AND is_active = 1",
                (rate, percent, brigade_id)
            )
        else:
            cur = await db.execute(
                "UPDATE workers SET daily_rate = ?, percent = ? WHERE id = ? AND brigade_id = ?",
                (rate, percent, wid, brigade_id)
            )
        await db.commit()
        if cur.rowcount == 0:
            await update.message.reply_text("Не удалось изменить: работники не найдены в текущей бригаде.")
            clear_temp_data(context)
            return ConversationHandler.END

    target_label = "у всех активных работников" if context.user_data.get("edit_all_workers") else "у работника"
    await update.message.reply_text(
        f"✅ Ставка обновлена {target_label}: {rate:,} ₩/день, доля прибыли: {percent:g}%",
        reply_markup=main_keyboard(update.effective_user.id)
    )
    keep = context.user_data.get("active_brigade_id")
    clear_temp_data(context)
    if keep:
        context.user_data["active_brigade_id"] = keep
    return ConversationHandler.END


# ================== КОРРЕКТИРОВКА ДНЕЙ ==================
async def corr_show_workers(message, context, user_id):
    """Показывает мультивыбор работников для корректировки."""
    workers = await get_workers(get_user_brigade_id(user_id, context))
    selected = context.user_data.setdefault("corr_selected", set())
    buttons, row = [], []
    for w in workers:
        mark = "✅ " if w["id"] in selected else ""
        row.append(InlineKeyboardButton(f"{mark}{w['name']}", callback_data=f"corrw_{w['id']}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("➡️ Продолжить", callback_data="corr_done")])
    await message.reply_text(
        "Выберите всех работников, которых нужно скорректировать. "
        "Можно выбрать несколько, затем указать изменение для каждого.",
        reply_markup=InlineKeyboardMarkup(buttons)
    )


async def corr_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Сначала создайте объект.")
        return ConversationHandler.END
    context.user_data["object_id"] = obj["id"]
    context.user_data["corr_selected"] = set()
    await corr_show_workers(update.message, context, update.effective_user.id)
    return CORR_WORKER


async def corr_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    try:
        wid = int(query.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await query.answer("Не удалось определить работника.", show_alert=True)
        return CORR_WORKER
    selected = context.user_data.setdefault("corr_selected", set())
    if wid in selected:
        selected.remove(wid)
    else:
        selected.add(wid)
    workers = await get_workers(get_user_brigade_id(query.from_user.id, context))
    buttons, row = [], []
    for w in workers:
        mark = "✅ " if w["id"] in selected else ""
        row.append(InlineKeyboardButton(f"{mark}{w['name']}", callback_data=f"corrw_{w['id']}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("➡️ Продолжить", callback_data="corr_done")])
    await query.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(buttons))
    return CORR_WORKER


async def corr_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    selected = context.user_data.get("corr_selected", set())
    if not selected:
        await query.answer("Сначала выберите хотя бы одного работника.", show_alert=True)
        return CORR_WORKER
    workers = await get_workers(get_user_brigade_id(query.from_user.id, context))
    context.user_data["corr_queue"] = [w for w in workers if w["id"] in selected]
    context.user_data["corr_index"] = 0
    await corr_prompt_current(query.message, context)
    return CORR_DELTA


async def corr_prompt_current(message, context):
    queue = context.user_data.get("corr_queue", [])
    idx = context.user_data.get("corr_index", 0)
    worker = queue[idx]
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(SUM(days),0) FROM work_logs WHERE object_id=? AND worker_id=?",
            (context.user_data["object_id"], worker["id"])
        ) as cur:
            total = (await cur.fetchone())[0]
    context.user_data["worker_id"] = worker["id"]
    context.user_data["worker_name"] = worker["name"]
    await message.reply_text(
        f"<b>{worker['name']}</b> — сейчас дней: <b>{total:g}</b>\n"
        f"Работник {idx + 1} из {len(queue)}.\n\n"
        "Введите изменение дней: <code>1</code>, <code>0.5</code>, "
        "<code>-1</code> или <code>-0.5</code>. Чтобы не менять, введите <code>0</code>.",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )


async def corr_delta(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        delta = float(update.message.text.replace(",", "."))
        if not math.isfinite(delta):
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите число, например 1, -0.5 или 0.")
        return CORR_DELTA

    object_id = context.user_data["object_id"]
    worker_id = context.user_data["worker_id"]
    name = context.user_data["worker_name"]
    today = korea_today()

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(SUM(days),0) FROM work_logs WHERE object_id=? AND worker_id=?",
            (object_id, worker_id)
        ) as cur:
            total_before = float((await cur.fetchone())[0] or 0)

        # Не даём уйти в минус по итоговым дням
        applied = delta
        if total_before + applied < 0:
            applied = -total_before

        if applied == 0:
            total = total_before
        elif applied > 0:
            # Добавляем дни — пишем/обновляем запись за сегодня
            async with db.execute(
                "SELECT id, days FROM work_logs WHERE object_id=? AND worker_id=? AND work_date=?",
                (object_id, worker_id, today)
            ) as cur:
                row = await cur.fetchone()
            if row:
                await db.execute(
                    "UPDATE work_logs SET days=? WHERE id=?",
                    ((row[1] or 0) + applied, row[0])
                )
            else:
                await db.execute(
                    "INSERT INTO work_logs (object_id, worker_id, work_date, days, overtime_hours) VALUES (?, ?, ?, ?, 0)",
                    (object_id, worker_id, today, applied)
                )
            total = total_before + applied
        else:
            # Убавляем дни — снимаем с записей (сначала сегодня, потом более поздние даты)
            remain = -applied
            async with db.execute(
                """SELECT id, days FROM work_logs
                   WHERE object_id=? AND worker_id=? AND days > 0
                   ORDER BY CASE WHEN work_date = ? THEN 0 ELSE 1 END, work_date DESC""",
                (object_id, worker_id, today)
            ) as cur:
                rows = await cur.fetchall()
            for row_id, days_val in rows:
                if remain <= 0:
                    break
                days_val = float(days_val or 0)
                take = min(days_val, remain)
                new_days = days_val - take
                remain -= take
                if new_days <= 0:
                    await db.execute("DELETE FROM work_logs WHERE id=?", (row_id,))
                else:
                    await db.execute("UPDATE work_logs SET days=? WHERE id=?", (new_days, row_id))
            total = max(0.0, total_before + applied)

        await audit_log(
            db, update, context, object_id, "Корректировка дней",
            f"Работник: {name}; изменение {applied:+g} дн. (запрошено {delta:+g})"
        )
        await db.commit()

    sign = "+" if applied > 0 else ""
    extra = ""
    if applied != delta:
        extra = f"\n(запрошено {delta:+g}, применено {applied:+g} — дней не может быть меньше 0)"
    await update.message.reply_text(
        f"✅ {name}: {sign}{applied:g} дн.{extra}\nТеперь всего дней: <b>{total:g}</b>",
        parse_mode="HTML"
    )
    context.user_data["corr_index"] += 1
    if context.user_data["corr_index"] < len(context.user_data["corr_queue"]):
        await corr_prompt_current(update.message, context)
        return CORR_DELTA

    await update.message.reply_text(
        "✅ Корректировка выбранных работников завершена.",
        reply_markup=main_keyboard(update.effective_user.id)
    )
    clear_temp_data(context)
    return ConversationHandler.END


# ================== ПОСТУПЛЕНИЕ ОТ ЗАКАЗЧИКА ==================
async def receipt_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Сначала создайте объект.")
        return ConversationHandler.END
    context.user_data["object_id"] = obj["id"]
    await update.message.reply_text(
        "Сумма поступления/корректировки (например 50000 или -20000):",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return RCPT_AMOUNT


async def receipt_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        amount = int(update.message.text.replace(" ", "").replace(",", ""))
        if amount == 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите целое число, отличное от нуля. Плюс добавляет поступление, минус уменьшает.")
        return RCPT_AMOUNT
    context.user_data["amount"] = amount
    await update.message.reply_text(
        "Комментарий (или «Нет»):",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("Нет")], [KeyboardButton("❌ Отмена")]],
            resize_keyboard=True
        )
    )
    return RCPT_NOTE


async def receipt_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    note = "" if update.message.text.strip() in ("Нет", "-", "нет") else update.message.text.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO receipts (object_id, amount, note, created_at) VALUES (?, ?, ?, ?)",
            (context.user_data["object_id"], context.user_data["amount"], note, korea_timestamp())
        )
        await audit_log(db, update, context, context.user_data["object_id"], "Поступление",
                        f"Сумма {context.user_data['amount']:+,} ₩; {note or 'без комментария'}")
        await db.commit()
        async with db.execute(
            "SELECT COALESCE(SUM(amount),0) FROM receipts WHERE object_id = ?",
            (context.user_data["object_id"],)
        ) as cur:
            total_received = (await cur.fetchone())[0]
        async with db.execute("SELECT total_sum FROM objects WHERE id = ?", (context.user_data["object_id"],)) as cur:
            total_sum = (await cur.fetchone())[0] or 0
        async with db.execute(
            "SELECT COALESCE(SUM(amount),0) FROM expenses WHERE object_id = ?",
            (context.user_data["object_id"],)
        ) as cur:
            total_expenses = (await cur.fetchone())[0] or 0
    left = remaining_to_receive(total_sum, total_received, total_expenses)
    await update.message.reply_text(
        f"✅ Корректировка поступления: {context.user_data['amount']:+,} ₩.\n\n"
        f"Денежные поступления: <b>{total_received:,} ₩</b>\n"
        f"Расходы по карте заказчика (зачтены): <b>{total_expenses:,} ₩</b>\n"
        f"Сумма объекта: {total_sum:,} ₩\n"
        f"{'Осталось получить' if left >= 0 else 'Зачтено сверх суммы договора'}: <b>{abs(left):,} ₩</b>",
        parse_mode="HTML",
        reply_markup=main_keyboard(update.effective_user.id)
    )
    clear_temp_data(context)
    return ConversationHandler.END


# ================== СВЕРХУРОЧНЫЕ ==================
async def overtime_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Сначала создайте объект.")
        return ConversationHandler.END
    context.user_data["object_id"] = obj["id"]
    workers = await get_workers(get_user_brigade_id(update.effective_user.id, context))
    buttons = [[InlineKeyboardButton(w["name"], callback_data=f"otw_{w['id']}")] for w in workers]
    buttons.append([InlineKeyboardButton("👥 Всем работникам", callback_data="otw_all")])
    await update.message.reply_text(
        "Кому добавить сверхурочные? Можно выбрать одного или сразу всех.\n(1 час = 20 000 ₩)",
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    return OT_WORKER


async def overtime_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    target = query.data.split("_", 1)[1]
    if target == "all":
        workers = await get_workers(get_user_brigade_id(query.from_user.id, context))
        context.user_data["worker_ids"] = [w["id"] for w in workers]
        context.user_data["worker_names"] = [w["name"] for w in workers]
    else:
        wid = int(target)
        context.user_data["worker_ids"] = [wid]
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT name FROM workers WHERE id=?", (wid,)) as cur:
                row = await cur.fetchone()
        context.user_data["worker_names"] = [row[0] if row else str(wid)]
    await query.message.reply_text(
        "Сколько часов добавить каждому выбранному работнику? (можно дробные, например 1.5):",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return OT_HOURS


async def overtime_hours(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        hours = float(update.message.text.replace(",", "."))
        if not math.isfinite(hours) or hours <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите положительное число.")
        return OT_HOURS
    object_id = context.user_data["object_id"]
    worker_ids = context.user_data.get("worker_ids", [context.user_data.get("worker_id")])
    today = korea_today()
    async with aiosqlite.connect(DB_PATH) as db:
        for worker_id in worker_ids:
            if worker_id is None:
                continue
            async with db.execute(
                "SELECT id, overtime_hours FROM work_logs WHERE object_id=? AND worker_id=? AND work_date=?",
                (object_id, worker_id, today)
            ) as cur:
                row = await cur.fetchone()
            if row:
                await db.execute("UPDATE work_logs SET overtime_hours=? WHERE id=?", ((row[1] or 0) + hours, row[0]))
            else:
                await db.execute(
                    "INSERT INTO work_logs (object_id, worker_id, work_date, days, overtime_hours) VALUES (?, ?, ?, 0, ?)",
                    (object_id, worker_id, today, hours)
                )
        await db.commit()
    ot_rate = int(float(await get_setting("ot_rate", str(DEFAULT_OT_RATE))))
    pay = int(hours * ot_rate)
    await update.message.reply_text(
        f"✅ Каждому из выбранных работников ({', '.join(context.user_data.get('worker_names', []))}): +{hours:g} ч сверхурочных (+{pay:,} ₩ на человека)",
        reply_markup=main_keyboard(update.effective_user.id)
    )
    clear_temp_data(context)
    return ConversationHandler.END


# ================== ОТЧЁТ ==================
async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    brigade_id = get_user_brigade_id(update.effective_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT datetime(a.created_at, '+9 hours') AS created_at_kst,
                      a.user_name, a.username, a.action, a.details,
                      o.name AS object_name
               FROM audit_logs a LEFT JOIN objects o ON o.id = a.object_id
               WHERE a.brigade_id = ? ORDER BY a.id DESC LIMIT 40""",
            (brigade_id,)
        ) as cur:
            rows = await cur.fetchall()
    if not rows:
        await update.message.reply_text("История пока пустая. Новые расходы, авансы и поступления будут записываться сюда.")
        return
    lines = ["<b>🕘 История операций (последние 40)</b>", ""]
    for r in rows:
        who = r["user_name"] or ("@" + r["username"] if r["username"] else "пользователь")
        obj = r["object_name"] or "объект не указан"
        lines.append(f"<b>{escape(str(r['action']))}</b> · {escape(str(r['created_at_kst']))}")
        lines.append(f"Кто: {escape(str(who))} · Объект: {escape(str(obj))}")
        lines.append(escape(str(r["details"])))
        lines.append("")
    text = "\n".join(lines)
    # Telegram message limit safety: show newest entries and keep below ~3900 chars.
    await update.message.reply_text(text[:3900], parse_mode="HTML")


EXPENSE_HISTORY_DATE = 90


async def expense_history_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Сначала открой или выбери рабочий объект.", reply_markup=main_keyboard(update.effective_user.id))
        return ConversationHandler.END
    context.user_data["expense_history_object_id"] = obj["id"]
    await update.message.reply_text(
        "📅 За какой период показать расходы?\n\n"
        "Напиши дату в формате ГГГГ-ММ-ДД, например 2026-10-22.\n"
        "Или напиши «Сегодня» либо «7 дней».\n\n"
        "❌ Отмена — вернуться в меню.",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("Сегодня"), KeyboardButton("7 дней")], [KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return EXPENSE_HISTORY_DATE


async def expense_history_show(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.strip()
    if raw == "❌ Отмена":
        await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
        clear_temp_data(context)
        return ConversationHandler.END
    today = date.fromisoformat(korea_today())
    if raw.lower() == "сегодня":
        start_day = end_day = today
    elif raw.lower() in ("7 дней", "7дней"):
        from datetime import timedelta
        start_day, end_day = today - timedelta(days=6), today
    else:
        try:
            start_day = end_day = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            await update.message.reply_text("Не понял дату. Напиши, например, 2026-10-22, или выбери «Сегодня» / «7 дней».")
            return EXPENSE_HISTORY_DATE

    brigade_id = get_user_brigade_id(update.effective_user.id, context)
    object_id = context.user_data.get("expense_history_object_id")
    cat_names = {"food": "Питание", "transport": "Дорога", "housing": "Проживание", "technician": "Техника", "other": "Другое"}
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        params = [brigade_id, start_day.isoformat(), end_day.isoformat()]
        object_filter = "AND e.object_id = ?"
        params.append(object_id)
        async with db.execute(
            """SELECT datetime(e.created_at, '+9 hours') AS created_at_kst,
                      e.category, e.amount, e.description, e.user_name, o.name AS object_name
               FROM expenses e JOIN objects o ON o.id=e.object_id
               WHERE o.brigade_id=? AND date(e.created_at, '+9 hours') BETWEEN date(?) AND date(?) """ + object_filter + " ORDER BY e.created_at, e.id",
            params
        ) as cur:
            rows = await cur.fetchall()
    if not rows:
        await update.message.reply_text(
            f"За период {start_day.isoformat()} — {end_day.isoformat()} расходов по выбранному объекту не найдено.",
            reply_markup=main_keyboard(update.effective_user.id)
        )
        clear_temp_data(context)
        return ConversationHandler.END

    from collections import defaultdict
    by_day = defaultdict(list)
    for row in rows:
        by_day[str(row["created_at_kst"])[:10]].append(row)
    lines = [f"🧾 <b>Расходы по дням</b>", f"Объект: <b>{escape(str(rows[0]['object_name']))}</b>",
             f"Период: {start_day.isoformat()} — {end_day.isoformat()}", ""]
    grand_total = 0
    grand_categories = {}
    for day_key in sorted(by_day):
        day_total = 0
        day_categories = {}
        lines.append(f"<b>📅 {day_key}</b>")
        for row in by_day[day_key]:
            amount = int(row["amount"] or 0)
            day_total += amount
            grand_total += amount
            day_categories[row["category"]] = day_categories.get(row["category"], 0) + amount
            grand_categories[row["category"]] = grand_categories.get(row["category"], 0) + amount
            time_text = str(row["created_at_kst"])[11:16]
            who = row["user_name"] or "Автор старой записи не сохранён"
            category = cat_names.get(row["category"], row["category"])
            desc = row["description"] or "без описания"
            lines.append(f"• {escape(category)} — <b>{amount:,} ₩</b> · {escape(time_text)}")
            lines.append(f"  Кто: {escape(str(who))}; {escape(str(desc))}")
        lines.append(f"Итого за день: <b>{day_total:,} ₩</b>")
        for cat, cat_total in sorted(day_categories.items()):
            lines.append(f"  · {escape(cat_names.get(cat, cat))}: {cat_total:,} ₩")
        lines.append("")
    lines.append("<b>ИТОГО ПО КАТЕГОРИЯМ ЗА ПЕРИОД:</b>")
    for cat, cat_total in sorted(grand_categories.items()):
        lines.append(f"• {escape(cat_names.get(cat, cat))}: {cat_total:,} ₩")
    lines.append(f"<b>ИТОГО ЗА ПЕРИОД: {grand_total:,} ₩</b>")
    output = "\n".join(lines)
    # Telegram limits message size; split by day/sections without cutting HTML tags.
    if len(output) <= 3900:
        await update.message.reply_text(output, parse_mode="HTML", reply_markup=main_keyboard(update.effective_user.id))
    else:
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) + 1 > 3500:
                await update.message.reply_text(chunk, parse_mode="HTML")
                chunk = ""
            chunk += line + "\n"
        if chunk.strip():
            await update.message.reply_text(chunk, parse_mode="HTML", reply_markup=main_keyboard(update.effective_user.id))
    clear_temp_data(context)
    return ConversationHandler.END


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Нет активного объекта.")
        return
    brigade_id = get_user_brigade_id(update.effective_user.id, context)
    report = await generate_report(obj["id"], brigade_id)
    await update.message.reply_text(report, parse_mode="HTML")


async def generate_report(object_id: int, brigade_id: int) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM objects WHERE id = ?", (object_id,)) as cur:
            obj = dict(await cur.fetchone())
        workers = await get_workers(brigade_id, active_only=False)
        worker_map = {w["id"]: w for w in workers}

        async with db.execute(
            "SELECT worker_id, SUM(days) as total_days, SUM(overtime_hours) as total_ot FROM work_logs WHERE object_id = ? GROUP BY worker_id",
            (object_id,)
        ) as cur:
            logs = [dict(r) for r in await cur.fetchall()]

        ot_rate = int(float(await get_setting("ot_rate", str(DEFAULT_OT_RATE))))
        wages = {}
        days_info = {}
        total_wages = 0
        for log in logs:
            wid = log["worker_id"]
            w = worker_map.get(wid)
            if not w:
                continue
            days = log["total_days"] or 0
            ot = log["total_ot"] or 0
            base = days * w["daily_rate"]
            ot_pay = ot * ot_rate
            amount = int(base + ot_pay)
            wages[wid] = amount
            days_info[wid] = (days, ot)
            total_wages += amount

        async with db.execute("SELECT category, SUM(amount) as s FROM expenses WHERE object_id = ? GROUP BY category", (object_id,)) as cur:
            exp_by_cat = {r["category"]: r["s"] for r in await cur.fetchall()}
        total_expenses = sum(exp_by_cat.values())

        async with db.execute("SELECT worker_id, SUM(amount) as s FROM advances WHERE object_id = ? GROUP BY worker_id", (object_id,)) as cur:
            advances = {r["worker_id"]: r["s"] for r in await cur.fetchall()}

        async with db.execute("SELECT COALESCE(SUM(amount),0) FROM receipts WHERE object_id = ?", (object_id,)) as cur:
            total_received = (await cur.fetchone())[0] or 0

        work_type = obj.get("work_type") or "profit"
        is_daily = work_type == "daily"

        revenue = obj["total_sum"] or 0
        profit = 0 if is_daily else (revenue - total_wages - total_expenses)

        profit_share = {}
        for w in workers:
            if is_daily:
                profit_share[w["id"]] = 0
            else:
                profit_share[w["id"]] = int(profit * w["percent"] / 100) if w["percent"] and profit > 0 else 0

        type_label = "📅 Работа за илтан" if is_daily else "💰 С прибылью"
        lines = [
            f"<b>📋 ОТЧЁТ: {escape(str(obj['name']))}</b>",
            f"Тип: {type_label}",
            f"Статус: {obj['status']}",
            "",
        ]
        if revenue:
            lines.append(f"💰 <b>Сумма объекта:</b> {revenue:,} ₩")
        if total_received or revenue:
            lines.append(f"💵 <b>Получено переводами:</b> {total_received:,} ₩")
            lines.append(f"💳 <b>Расходы по карте заказчика (зачтены в оплату):</b> {total_expenses:,} ₩")
            if revenue:
                remaining = remaining_to_receive(revenue, total_received, total_expenses)
                if remaining >= 0:
                    lines.append(f"📉 <b>Осталось получить:</b> {remaining:,} ₩")
                else:
                    lines.append(f"⚠️ <b>Зачтено сверх суммы договора:</b> {abs(remaining):,} ₩")
        lines.append(f"👷 <b>Зарплаты (всего):</b> {total_wages:,} ₩")
        lines.append(f"🧾 <b>Расходы (всего):</b> {total_expenses:,} ₩")
        cat_names = {"food": "Питание", "transport": "Дорога", "housing": "Проживание", "technician": "Техника", "other": "Другое"}
        for c in ("food", "transport", "housing", "technician", "other"):
            lines.append(f"   • {cat_names[c]}: {exp_by_cat.get(c, 0):,} ₩")
        if not is_daily:
            lines.append(f"📈 <b>Прибыль (остаток):</b> {profit:,} ₩")
        lines += [
            "",
            "<b>Выплаты работникам:</b>",
            "─" * 20,
        ]

        grand_total = 0
        for w in sorted(workers, key=lambda x: -(x["percent"] or 0)):
            wid = w["id"]
            wage = wages.get(wid, 0)
            share = profit_share.get(wid, 0)
            adv = advances.get(wid, 0)
            to_pay = wage + share - adv
            if days_info.get(wid, (0, 0))[0] == 0 and share == 0 and adv == 0:
                continue
            grand_total += max(to_pay, 0)
            days, ot = days_info.get(wid, (0, 0))
            lines.append(f"<b>{escape(str(w['name']))}</b>")
            if days:
                lines.append(f"  Дней: {days:g}" + (f" + {ot:g} ч сверхурочно" if ot else ""))
                lines.append(f"  Зарплата: {wage:,} ₩")
            if share:
                lines.append(f"  Доля прибыли ({w['percent']}%): {share:,} ₩")
            if adv > 0:
                lines.append(f"  Авансы: −{adv:,} ₩")
            elif adv < 0:
                lines.append(f"  Возврат аванса: +{abs(adv):,} ₩")
            lines.append(f"  <b>К выплате: {to_pay:,} ₩</b>")
            lines.append("")

        lines.append("─" * 20)
        lines.append(f"<b>Итого к выплате: {grand_total:,} ₩</b>")
        if not is_daily and profit < 0:
            lines.append("\n⚠️ Прибыль отрицательная.")
        return "\n".join(lines)


# ================== НАСТРОЙКИ ==================
async def settings_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id, context):
        await update.message.reply_text("Нет доступа.")
        return
    rate = await get_setting("ot_rate", str(DEFAULT_OT_RATE))
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"Сверхурочные: {int(float(rate)):,} ₩/час", callback_data="set_ot")]])
    await update.message.reply_text("Настройки:", reply_markup=kb)


async def settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id, context):
        await query.answer("Недостаточно прав", show_alert=True)
        return
    await query.answer()
    if query.data == "set_ot":
        await query.message.reply_text(
            "Введите оплату за 1 час сверхурочных в вонах\n(например 20000 или 30000):",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
        )
        return OT_COEFF


async def set_ot_coeff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    try:
        val = int(update.message.text.replace(" ", "").replace(",", ""))
        if val <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите целое положительное число.")
        return OT_COEFF
    await set_setting("ot_rate", str(val))
    await update.message.reply_text(f"✅ Сверхурочные: {val:,} ₩/час", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


# ================== ЗАПУСК ==================
async def post_init(app: Application):
    await init_db()


def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN. Добавьте токен бота в Railway → Variables → BOT_TOKEN."
        )
    if not SUPER_ADMIN_IDS:
        raise RuntimeError(
            "Не задан SUPER_ADMIN_IDS. Добавьте свой Telegram ID в Railway → Variables → SUPER_ADMIN_IDS."
        )
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    # Защита: только люди из ADMIN_IDS
    app.add_handler(TypeHandler(Update, access_guard), group=-1)

    # Простые команды
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.Regex("^ℹ️ Помощь$"), help_cmd))
    app.add_handler(MessageHandler(filters.Regex("^📊 Отчёт$"), report_cmd))
    app.add_handler(MessageHandler(filters.Regex("^🕘 История операций$"), history_cmd))
    app.add_handler(ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^📅 Расходы по дням$"), expense_history_start)],
        states={EXPENSE_HISTORY_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, expense_history_show)]},
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
        allow_reentry=True,
    ))
    app.add_handler(MessageHandler(filters.Regex("^👥 Пользователи$"), users_menu))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, users_id_input), group=1)
    app.add_handler(CallbackQueryHandler(users_callback, pattern=r"^usr_(add|list|off_\d+|on_\d+|role_(manager|user))$"))
    app.add_handler(MessageHandler(filters.Regex("^👷 Работники$"), workers_menu))
    app.add_handler(MessageHandler(filters.Regex("^🏗️ Объект$"), object_menu))
    app.add_handler(MessageHandler(filters.Regex("^⚙️ Настройки$"), settings_menu))
    app.add_handler(MessageHandler(filters.Regex("^🔄 Сменить бригаду$"), switch_brigade_menu))
    app.add_handler(CallbackQueryHandler(switch_brigade_callback, pattern="^swbrig_"))

    # Объект
    # Общий обработчик объектов (кроме создания и суммы — их ловят ConversationHandler)
    app.add_handler(CallbackQueryHandler(obj_callback, pattern=r"^obj_(info|close|close_yes|close_no|select_\d+)$"))
    app.add_handler(CallbackQueryHandler(workers_callback, pattern="^w_(edit|delete)$"))
    app.add_handler(CallbackQueryHandler(worker_delete_confirm, pattern="^wdel_"))

    # Корректировка дней
    conv_corr = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^✏️ Корректировка дней$"), corr_start)],
        states={
            CORR_WORKER: [CallbackQueryHandler(corr_worker, pattern="^corrw_"), CallbackQueryHandler(corr_done, pattern="^corr_done$")],
            CORR_DELTA: [MessageHandler(filters.TEXT & ~filters.COMMAND, corr_delta)],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_corr)

    # Отметить день
    conv_mark = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^📅 Отметить день$"), mark_day_start)],
        states={
            MARK_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, mark_date)],
            MARK_WORKERS: [CallbackQueryHandler(mark_workers_callback, pattern="^wd_")],
            MARK_DAY_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, mark_day_value)],
            MARK_DAY_CONFIRM: [CallbackQueryHandler(mark_workers_callback, pattern="^wd_cross_")],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_mark)

    # Сверхурочные
    conv_ot = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^➕ Сверхурочные$"), overtime_start)],
        states={
            OT_WORKER: [CallbackQueryHandler(overtime_worker, pattern=r"^otw_(all|\d+)$")],
            OT_HOURS: [MessageHandler(filters.TEXT & ~filters.COMMAND, overtime_hours)],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_ot)

    # Поступление от заказчика
    conv_rcpt = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^💵 Поступление$"), receipt_start)],
        states={
            RCPT_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receipt_amount)],
            RCPT_NOTE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receipt_note)],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_rcpt)

    # Аванс работнику
    conv_adv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^💰 Аванс работнику$"), advance_start)],
        states={
            ADV_WORKER: [CallbackQueryHandler(advance_worker, pattern=r"^adv_(all|\d+)$")],
            ADV_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, advance_amount)],
            ADV_NOTE: [MessageHandler(filters.TEXT & ~filters.COMMAND, advance_note)],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_adv)

    # Расход
    conv_exp = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^🧾 Расход$"), expense_start)],
        states={
            EXP_AMOUNT: [
                CallbackQueryHandler(expense_cat, pattern="^exp_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, expense_amount),
            ],
            EXP_DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, expense_desc)],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_exp)

    # Добавление работника
    conv_add_w = ConversationHandler(
        entry_points=[CallbackQueryHandler(start_add_worker, pattern="^w_add$")],
        states={
            ADD_W_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_worker_name)],
            ADD_W_RATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_worker_rate)],
            ADD_W_PERCENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_worker_percent)],
        },
        fallbacks=[
            MessageHandler(filters.Regex("^❌ Отмена$"), cancel),
            CommandHandler("start", start),
        ],
        allow_reentry=True,
    )
    app.add_handler(conv_add_w)

    # Изменение дневной ставки и процента работника
    conv_edit_w = ConversationHandler(
        entry_points=[CallbackQueryHandler(worker_edit_start, pattern=r"^wedit_(all|\d+)$")],
        states={
            EDIT_W_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, worker_edit_value)],
        },
        fallbacks=[
            MessageHandler(filters.Regex("^❌ Отмена$"), cancel),
            CommandHandler("start", start),
        ],
        allow_reentry=True,
    )
    app.add_handler(conv_edit_w)

    # Настройки
    conv_set = ConversationHandler(
        entry_points=[CallbackQueryHandler(settings_callback, pattern="^set_ot$")],
        states={OT_COEFF: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_ot_coeff)]},
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_set)

    # Создание объекта
    conv_obj = ConversationHandler(
        entry_points=[CallbackQueryHandler(start_new_object, pattern="^obj_new$")],
        states={
            OBJ_TYPE: [CallbackQueryHandler(choose_work_type, pattern="^type_")],
            OBJ_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, obj_name)],
        },
        fallbacks=[
            MessageHandler(filters.Regex("^❌ Отмена$"), cancel),
            CommandHandler("start", start),
        ],
        allow_reentry=True,
    )
    app.add_handler(conv_obj)

    # Установка суммы
    conv_sum = ConversationHandler(
        entry_points=[CallbackQueryHandler(start_set_sum, pattern="^obj_set_sum$")],
        states={OBJ_SUM: [MessageHandler(filters.TEXT & ~filters.COMMAND, obj_sum)]},
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
    )
    app.add_handler(conv_sum)

    print("Бот запущен...")
    app.run_polling()


if __name__ == "__main__":
    main()
