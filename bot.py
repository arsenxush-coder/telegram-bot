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
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

import aiosqlite
from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove, BotCommand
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
BRIGADE_NAME_CACHE: dict[int, str] = {}
ACTIVE_BRIGADE_BY_USER: dict[int, int] = {}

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
ADD_W_TGID, BRIGADE_NAME, BROADCAST_TEXT, OP_EDIT_AMOUNT, EDIT_W_TGID, BRIGADE_TYPE = range(24, 30)
# Отдельный диалог добавления доступа: отмена обрабатывается ConversationHandler,
# а не разрозненными флагами в общем обработчике сообщений.
(UACCESS_ID, UACCESS_SELECT, UACCESS_NEW_NAME, UACCESS_NEW_RATE,
 UACCESS_NEW_PERCENT, UACCESS_MANAGER_NAME) = range(30, 36)

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


# ================== БАЗА ДАННЫХ ==================
def _worker_name_key(name: str) -> str:
    """Нормализация имени для сопоставления карточек одного работника между бригадами."""
    return " ".join(str(name or "").split()).casefold()


async def sync_worker_telegram_links(db):
    """
    Довязывает Telegram ID к активным карточкам с тем же нормализованным именем.
    История начислений не меняется. Если одно имя уже связано с разными Telegram ID,
    автоматическая привязка для этого имени пропускается.
    """
    async with db.execute("SELECT id,name,telegram_id FROM workers WHERE is_active=1 ORDER BY id") as cur:
        rows = await cur.fetchall()
    ids_by_name = {}
    for worker_id, name, telegram_id in rows:
        if telegram_id is not None:
            ids_by_name.setdefault(_worker_name_key(name), set()).add(int(telegram_id))
    for worker_id, name, telegram_id in rows:
        if telegram_id is not None:
            continue
        linked_ids = ids_by_name.get(_worker_name_key(name), set())
        if len(linked_ids) == 1:
            target_id = next(iter(linked_ids))
            await db.execute("UPDATE workers SET telegram_id=? WHERE id=? AND telegram_id IS NULL",
                             (target_id, int(worker_id)))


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
                telegram_id INTEGER,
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
                daily_rate INTEGER,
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
            CREATE TABLE IF NOT EXISTS worker_settlements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_id INTEGER NOT NULL,
                worker_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                settled_at TEXT NOT NULL,
                settled_by INTEGER NOT NULL,
                UNIQUE(object_id, worker_id)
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
            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id INTEGER PRIMARY KEY,
                display_name TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS monthly_worker_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                month TEXT NOT NULL,
                worker_id INTEGER NOT NULL,
                object_id INTEGER NOT NULL,
                brigade_id INTEGER NOT NULL,
                worker_name TEXT NOT NULL,
                object_name TEXT NOT NULL,
                brigade_name TEXT NOT NULL,
                days REAL NOT NULL DEFAULT 0,
                overtime_hours REAL NOT NULL DEFAULT 0,
                wage INTEGER NOT NULL DEFAULT 0,
                profit_share INTEGER NOT NULL DEFAULT 0,
                cumulative_profit_share INTEGER NOT NULL DEFAULT 0,
                paid INTEGER NOT NULL DEFAULT 0,
                cumulative_balance INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT NOT NULL,
                UNIQUE(month, worker_id, object_id)
            );
            CREATE INDEX IF NOT EXISTS idx_monthly_stats_month_worker
                ON monthly_worker_stats(month, worker_id);
            CREATE TABLE IF NOT EXISTS monthly_report_deliveries (
                month TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY(month, user_id)
            );
            CREATE TABLE IF NOT EXISTS monthly_profit_baselines (
                worker_id INTEGER NOT NULL,
                object_id INTEGER NOT NULL,
                cumulative_profit_share INTEGER NOT NULL DEFAULT 0,
                captured_at TEXT NOT NULL,
                PRIMARY KEY(worker_id, object_id)
            );
            CREATE TABLE IF NOT EXISTS object_closure_reports (
                object_id INTEGER PRIMARY KEY,
                report_text TEXT NOT NULL,
                closed_at TEXT NOT NULL,
                closed_by INTEGER NOT NULL
            );
        """)
        # Исправляем только кэшируемые остатки в отчётах по закрытым объектам.
        # Начисления, рабочие дни и реальные записи выплат остаются без изменений.
        await db.execute("""UPDATE monthly_worker_stats
                            SET cumulative_balance=0
                            WHERE object_id IN (SELECT id FROM objects WHERE status='closed')""")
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
            "ALTER TABLE workers ADD COLUMN telegram_id INTEGER",
            "ALTER TABLE work_logs ADD COLUMN overtime_hours REAL NOT NULL DEFAULT 0",
            "ALTER TABLE work_logs ADD COLUMN daily_rate INTEGER",
            "ALTER TABLE expenses ADD COLUMN user_id INTEGER",
            "ALTER TABLE expenses ADD COLUMN user_name TEXT",
        ]:
            try:
                await db.execute(col_sql)
            except aiosqlite.OperationalError as exc:
                # При повторном запуске столбец уже существует; другие ошибки не скрываем.
                if "duplicate column name" not in str(exc).lower():
                    raise

        # Бригадиры получают доступ ко всем бригадам. Новые бригады
        # также будут автоматически добавлять существующих бригадиров.
        async with db.execute("SELECT DISTINCT user_id FROM user_access WHERE role='manager' AND is_active=1") as cur:
            manager_ids = [int(r[0]) for r in await cur.fetchall()]
        async with db.execute("SELECT id FROM brigades") as cur:
            all_brigade_ids = [int(r[0]) for r in await cur.fetchall()]
        for manager_id in manager_ids:
            for brigade_id in all_brigade_ids:
                await db.execute(
                    "INSERT INTO user_access (user_id, brigade_id, role, is_active, created_at) VALUES (?, ?, 'manager', 1, ?) ON CONFLICT(user_id,brigade_id) DO UPDATE SET role='manager', is_active=1",
                    (manager_id, brigade_id, korea_timestamp())
                )

        BRIGADE_NAME_CACHE.clear()
        async with db.execute("SELECT id,name FROM brigades") as cur:
            for row in await cur.fetchall():
                BRIGADE_NAME_CACHE[int(row[0])] = str(row[1])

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
                "INSERT INTO user_access (user_id, brigade_id, role, is_active, created_at) VALUES (?, ?, 'manager', 1, ?) ON CONFLICT(user_id,brigade_id) DO UPDATE SET role='manager', is_active=1",
                (legacy_uid, legacy_bid, korea_timestamp())
            )
        # Повторно синхронизируем менеджеров после переноса старых привязок.
        async with db.execute("SELECT DISTINCT user_id FROM user_access WHERE role='manager' AND is_active=1") as cur:
            manager_ids = [int(r[0]) for r in await cur.fetchall()]
        async with db.execute("SELECT id FROM brigades") as cur:
            all_brigade_ids = [int(r[0]) for r in await cur.fetchall()]
        for manager_id in manager_ids:
            for brigade_id in all_brigade_ids:
                await db.execute(
                    "INSERT INTO user_access (user_id, brigade_id, role, is_active, created_at) VALUES (?, ?, 'manager', 1, ?) ON CONFLICT(user_id,brigade_id) DO UPDATE SET role='manager', is_active=1",
                    (manager_id, brigade_id, korea_timestamp())
                )
        # Общий список работников: недостающие карточки копируются во все бригады.
        async with db.execute("SELECT name, MIN(daily_rate), MIN(percent), CASE WHEN COUNT(DISTINCT telegram_id)<=1 THEN MAX(telegram_id) ELSE NULL END FROM workers WHERE is_active=1 GROUP BY name") as cur:
            global_workers = await cur.fetchall()
        for target_bid in all_brigade_ids:
            for worker_row in global_workers:
                await db.execute(
                    "INSERT OR IGNORE INTO workers (brigade_id,name,daily_rate,percent,is_active,telegram_id) VALUES (?,?,?,?,1,?)",
                    (target_bid, worker_row[0], worker_row[1], worker_row[2], worker_row[3])
                )

        # Миграция старой структуры: если в одной бригаде было несколько
        # одновременно открытых объектов, каждый дополнительный объект переносится
        # в отдельную новую бригаду. ID объекта и его финансовые записи сохраняются.
        async with db.execute("SELECT id FROM brigades ORDER BY id") as cur:
            source_brigades = [int(r[0]) for r in await cur.fetchall()]
        async with db.execute("SELECT DISTINCT user_id FROM user_access WHERE role='manager' AND is_active=1") as cur:
            active_manager_ids = [int(r[0]) for r in await cur.fetchall()]
        for source_bid in source_brigades:
            async with db.execute("SELECT id,name FROM objects WHERE brigade_id=? AND status='open' ORDER BY id DESC", (source_bid,)) as cur:
                open_objects = await cur.fetchall()
            # Последний объект остаётся в исходной бригаде; остальные получают свои бригады.
            for legacy_obj in open_objects[1:]:
                object_id, object_name = int(legacy_obj[0]), str(legacy_obj[1])
                new_brigade_name = object_name
                async with db.execute("SELECT 1 FROM brigades WHERE name=?", (new_brigade_name,)) as cur:
                    conflict = await cur.fetchone()
                if conflict:
                    new_brigade_name = f"{object_name} (объект {object_id})"
                cur = await db.execute("INSERT INTO brigades(name) VALUES (?)", (new_brigade_name,))
                new_bid = int(cur.lastrowid)
                # Копируем карточки работников, затем переназначаем их ID в рабочих днях и авансах.
                async with db.execute("SELECT id,name,daily_rate,percent,is_active,telegram_id FROM workers WHERE brigade_id=?", (source_bid,)) as cur:
                    source_workers = await cur.fetchall()
                for old_worker in source_workers:
                    await db.execute(
                        "INSERT OR IGNORE INTO workers(brigade_id,name,daily_rate,percent,is_active,telegram_id) VALUES(?,?,?,?,?,?)",
                        (new_bid, old_worker[1], old_worker[2], old_worker[3], old_worker[4], old_worker[5])
                    )
                    async with db.execute("SELECT id FROM workers WHERE brigade_id=? AND name=?", (new_bid, old_worker[1])) as new_cur:
                        new_worker = await new_cur.fetchone()
                    if new_worker:
                        await db.execute("UPDATE work_logs SET worker_id=? WHERE object_id=? AND worker_id=?", (int(new_worker[0]), object_id, int(old_worker[0])))
                        await db.execute("UPDATE advances SET worker_id=? WHERE object_id=? AND worker_id=?", (int(new_worker[0]), object_id, int(old_worker[0])))
                await db.execute("UPDATE objects SET brigade_id=? WHERE id=?", (new_bid, object_id))
                await db.execute("UPDATE audit_logs SET brigade_id=? WHERE object_id=?", (new_bid, object_id))
                for manager_id in active_manager_ids:
                    await db.execute("INSERT OR IGNORE INTO user_access(user_id,brigade_id,role,is_active,created_at) VALUES(?,?,'manager',1,?)", (manager_id,new_bid,korea_timestamp()))
                await db.execute(
                    "INSERT INTO audit_logs(brigade_id,object_id,user_id,user_name,action,details,created_at) VALUES(?,?,0,'Система','Миграция объекта',?,?)",
                    (new_bid, object_id, f"Объект «{object_name}» выделен в отдельную бригаду при обновлении структуры", korea_timestamp())
                )

        # Кэш названий обновляется после миграции объектов в отдельные бригады.
        BRIGADE_NAME_CACHE.clear()
        async with db.execute("SELECT id,name FROM brigades") as cur:
            for row in await cur.fetchall():
                BRIGADE_NAME_CACHE[int(row[0])] = str(row[1])

        # Восстанавливаем привязку к существующим карточкам того же работника
        # (в том числе если имя отличается только регистром/пробелами).
        # Финансовые таблицы и ID карточек не изменяются.
        await sync_worker_telegram_links(db)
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
    if is_super(user_id) or bool(_active_user_brigades(user_id)):
        return True
    # Работник получает доступ только после привязки его Telegram ID к карточке.
    try:
        import sqlite3
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute("SELECT 1 FROM workers WHERE telegram_id=? AND is_active=1 LIMIT 1", (user_id,)).fetchone() is not None
    except Exception:
        return False


def user_role(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> str:
    if is_super(user_id):
        return "super"
    bid = get_user_brigade_id(user_id, context)
    access = _user_brigade_access(user_id, bid, context)
    if access.get("is_active") and access.get("role") == "manager":
        return "manager"
    if access.get("is_active") and access.get("role") == "user":
        return "worker"
    if is_worker_linked(user_id):
        return "worker"
    return ""


def can_manage_users(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> bool:
    # Назначение/удаление работников и управление ролями — только главный администратор.
    return is_super(user_id)


def is_worker_linked(user_id: int) -> bool:
    try:
        import sqlite3
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute("SELECT 1 FROM workers WHERE telegram_id=? AND is_active=1 LIMIT 1", (user_id,)).fetchone() is not None
    except Exception:
        return False


def get_user_brigade_id(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> int:
    if is_super(user_id):
        if context is not None:
            bid = context.user_data.get("active_brigade_id")
            if bid:
                ACTIVE_BRIGADE_BY_USER[user_id] = int(bid)
                return int(bid)
        bid = ACTIVE_BRIGADE_BY_USER.get(user_id, 1)
        return int(bid)
    available = _active_user_brigades(user_id)
    if not available:
        bid = int(USER_BRIGADE.get(user_id, 1))
        ACTIVE_BRIGADE_BY_USER[user_id] = bid
        return bid
    if context is not None:
        selected = context.user_data.get("active_brigade_id")
        if selected is not None and int(selected) in available:
            ACTIVE_BRIGADE_BY_USER[user_id] = int(selected)
            return int(selected)
        context.user_data["active_brigade_id"] = available[0]
    bid = int(available[0])
    ACTIVE_BRIGADE_BY_USER[user_id] = bid
    return bid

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


def brigade_label(user_id: int, context: ContextTypes.DEFAULT_TYPE = None) -> str:
    bid = get_user_brigade_id(user_id, context)
    name = BRIGADE_NAME_CACHE.get(int(bid), f"Бригада {bid}")
    return f"<b>Бригада:</b> {escape(name)}"


async def get_active_object(brigade_id: int = None, context: ContextTypes.DEFAULT_TYPE = None) -> Optional[dict]:
    """В каждой бригаде используется один текущий объект — последний открытый."""
    if brigade_id is None:
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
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
    # Администратор и бригадир могут вести учёт; управление людьми — отдельно, только super.
    return is_super(user_id) or user_role(user_id, context) == "manager"


async def access_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user is None:
        raise ApplicationHandlerStop
    if not is_allowed(user.id):
        if update.message and update.message.text and update.message.text.strip().startswith("/start"):
            return
        if update.message:
            await update.message.reply_text("⛔ Доступ не предоставлен.\nНапишите /start и отправьте свой Telegram ID главному администратору.")
        elif update.callback_query:
            await update.callback_query.answer("Доступ запрещён", show_alert=True)
        raise ApplicationHandlerStop
    if user_role(user.id) == "worker":
        allowed_text = {"👤 Моя статистика", "📚 История объектов", "ℹ️ Помощь"}
        if update.message and update.message.text and (update.message.text.startswith("/start") or update.message.text.startswith("/help") or update.message.text in allowed_text):
            return
        if update.callback_query:
            if update.callback_query.data and (update.callback_query.data.startswith("mystats_month_") or update.callback_query.data.startswith("hist_obj_")):
                return
            await update.callback_query.answer("Работникам доступен только просмотр собственной статистики", show_alert=True)
        elif update.message:
            await update.message.reply_text("Вам доступны только личная статистика и история объектов.", reply_markup=main_keyboard(user.id))
        raise ApplicationHandlerStop


async def notify_worker(worker_id: int, text: str, context: ContextTypes.DEFAULT_TYPE):
    """Отправляет уведомление только привязанному работнику; ошибки доставки не ломают учёт."""
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT telegram_id FROM workers WHERE id=? AND is_active=1", (worker_id,)) as cur:
                row = await cur.fetchone()
        if row and row[0]:
            await context.bot.send_message(chat_id=int(row[0]), text=text, parse_mode="HTML")
    except Exception:
        logger.exception("Не удалось отправить уведомление работнику %s", worker_id)


async def calculate_worker_object_balance(db, worker_id: int, object_id: int):
    """Возвращает начисления, авансы и остаток конкретного работника на конкретном объекте."""
    db.row_factory = aiosqlite.Row
    async with db.execute("""SELECT w.id,w.name,w.daily_rate,w.percent,w.brigade_id,
                                  o.name AS object_name,o.total_sum,o.work_type,o.status AS object_status,o.status AS object_status,o.status,
                                  b.name AS brigade_name
                           FROM workers w JOIN objects o ON o.id=? AND o.brigade_id=w.brigade_id
                           JOIN brigades b ON b.id=w.brigade_id WHERE w.id=?""", (object_id, worker_id)) as cur:
        worker = await cur.fetchone()
    if not worker:
        return None
    ot_rate = int(float(await get_setting("ot_rate", str(DEFAULT_OT_RATE))))
    async with db.execute("""SELECT COALESCE(SUM(days),0),COALESCE(SUM(overtime_hours),0),
                                  COALESCE(SUM(days*COALESCE(daily_rate,?)),0)
                           FROM work_logs WHERE worker_id=? AND object_id=?""",
                          (int(worker['daily_rate'] or 0),worker_id,object_id)) as cur:
        days, hours, base_wage = await cur.fetchone()
    days=float(days or 0); hours=float(hours or 0)
    wage=int(float(base_wage or 0)+hours*ot_rate)
    share=0
    if (worker['work_type'] or 'profit') != 'daily' and float(worker['percent'] or 0)>0:
        async with db.execute("""SELECT COALESCE(SUM(wl.days*COALESCE(wl.daily_rate,w.daily_rate) + wl.overtime_hours*?),0)
                               FROM work_logs wl JOIN workers w ON w.id=wl.worker_id WHERE wl.object_id=?""", (ot_rate,object_id)) as cur:
            all_wages=int(float((await cur.fetchone())[0] or 0))
        async with db.execute("SELECT COALESCE(SUM(amount),0) FROM expenses WHERE object_id=?", (object_id,)) as cur:
            expenses=int((await cur.fetchone())[0] or 0)
        profit=int(worker['total_sum'] or 0)-all_wages-expenses
        if profit>0:
            share=int(profit*float(worker['percent'])/100)
    async with db.execute("SELECT COALESCE(SUM(amount),0) FROM advances WHERE worker_id=? AND object_id=?", (worker_id,object_id)) as cur:
        advances=int((await cur.fetchone())[0] or 0)
    return {"worker_id":worker_id,"worker_name":worker['name'],"object_id":object_id,
            "object_name":worker['object_name'],"brigade_name":worker['brigade_name'],
            "days":days,"hours":hours,"wage":wage,"share":share,"advances":advances,
            "earned":wage+share,"balance":wage+share-advances,"status":worker['status']}


async def worker_cabinet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Личная статистика по всем активным карточкам, привязанным к одному Telegram ID."""
    uid=update.effective_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        async with db.execute("""SELECT w.id,w.name,w.brigade_id,b.name AS brigade_name FROM workers w
            JOIN brigades b ON b.id=w.brigade_id WHERE w.telegram_id=? AND w.is_active=1 ORDER BY b.id,w.id""",(uid,)) as cur:
            workers=[dict(r) for r in await cur.fetchall()]
        if not workers:
            await update.message.reply_text("Карточка работника не привязана. Обратитесь к главному администратору.");return
        by_brigade={}
        for w in workers: by_brigade.setdefault(int(w["brigade_id"]),[]).append(w)
        lines=["<b>Моя текущая статистика</b>"]
        days=hours=0.0; wage=share=earned=paid=balance=after=0
        for bid,cards in by_brigade.items():
            marks=",".join("?" for _ in cards)
            async with db.execute(f"SELECT id,name FROM objects WHERE brigade_id=? ORDER BY id",(bid,)) as cur:
                objects=await cur.fetchall()
            for obj in objects:
                oid=int(obj["id"])
                card_infos=[]
                for w in cards:
                    info=await calculate_worker_object_balance(db,int(w["id"]),oid)
                    if info and (info["days"] or info["hours"] or info["earned"] or info["advances"]):
                        async with db.execute("SELECT settled_at FROM worker_settlements WHERE worker_id=? AND object_id=?",(w["id"],oid)) as cur:
                            settled=await cur.fetchone()
                        card_infos.append((info,settled))
                if not card_infos: continue
                total_days=sum(x[0]["days"] for x in card_infos)
                total_hours=sum(x[0]["hours"] for x in card_infos)
                total_wage=sum(x[0]["wage"] for x in card_infos)
                total_share=sum(x[0]["share"] for x in card_infos)
                total_earned=sum(x[0]["earned"] for x in card_infos)
                total_paid=sum(x[0]["advances"] for x in card_infos)
                total_balance=sum(x[0]["balance"] for x in card_infos)
                settled_cards=[x for x in card_infos if x[1]]
                if settled_cards and len(settled_cards)==len(card_infos):
                    if total_balance<=0: continue
                    lines += ["",f"<b>🏗 {escape(card_infos[0][0]['object_name'])}</b>","<i>Новые начисления после предыдущего полного расчёта.</i>",f"<b>Новый остаток: {total_balance:,} ₩</b>"]
                    after+=total_balance;balance+=total_balance;continue
                lines += ["",f"<b>🏗 {escape(card_infos[0][0]['object_name'])}</b>",f"Рабочие дни: {total_days:g}",
                    f"Сверхурочные: {total_hours:g} ч",f"Зарплата: {total_wage:,} ₩",
                    f"Доля прибыли: {total_share:,} ₩",f"Всего начислено: {total_earned:,} ₩",
                    f"Авансы и выплаты: {total_paid:,} ₩",f"Остаток к выплате: <b>{total_balance:,} ₩</b>"]
                days+=total_days;hours+=total_hours;wage+=total_wage;share+=total_share
                earned+=total_earned;paid+=total_paid;balance+=total_balance
        if len(lines)==1: lines.append("\nНет открытых начислений. Завершённые расчёты доступны в истории объектов.")
        lines += ["","<b>ИТОГО ПО НЕЗАКРЫТЫМ РАСЧЁТАМ</b>",f"Рабочие дни: {days:g}",f"Сверхурочные: {hours:g} ч",
            f"Зарплата: {wage:,} ₩",f"Доля прибыли: {share:,} ₩",f"Всего начислено: {earned:,} ₩",f"Авансы и выплаты: {paid:,} ₩"]
        if after: lines.append(f"Новые начисления после прежних расчётов: {after:,} ₩")
        lines.append(f"<b>Общий остаток к выплате: {balance:,} ₩</b>")
        await update.message.reply_text("\n".join(lines),parse_mode="HTML",reply_markup=main_keyboard(uid))



async def history_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid=update.effective_user.id; worker_mode=user_role(uid,context)=="worker"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        if worker_mode:
            async with db.execute("""SELECT DISTINCT o.id,o.name,o.closed_at,b.name AS brigade_name FROM objects o
                JOIN brigades b ON b.id=o.brigade_id JOIN workers w ON w.brigade_id=o.brigade_id
                WHERE w.telegram_id=? AND w.is_active=1 AND o.status='closed'
                AND (EXISTS(SELECT 1 FROM work_logs x WHERE x.object_id=o.id AND x.worker_id=w.id)
                OR EXISTS(SELECT 1 FROM advances x WHERE x.object_id=o.id AND x.worker_id=w.id)
                OR EXISTS(SELECT 1 FROM worker_settlements x WHERE x.object_id=o.id AND x.worker_id=w.id))
                ORDER BY o.closed_at DESC,o.id DESC LIMIT 100""",(uid,)) as cur: rows=await cur.fetchall()
        elif is_super(uid):
            async with db.execute("""SELECT o.id,o.name,o.closed_at,b.name AS brigade_name FROM objects o JOIN brigades b ON b.id=o.brigade_id
                WHERE o.status='closed' ORDER BY o.closed_at DESC,o.id DESC LIMIT 100""") as cur: rows=await cur.fetchall()
        else:
            allowed=_active_user_brigades(uid)
            if not allowed: rows=[]
            else:
                marks=",".join("?" for _ in allowed)
                async with db.execute(f"""SELECT o.id,o.name,o.closed_at,b.name AS brigade_name FROM objects o JOIN brigades b ON b.id=o.brigade_id
                    WHERE o.status='closed' AND o.brigade_id IN ({marks}) ORDER BY o.closed_at DESC,o.id DESC LIMIT 100""",allowed) as cur:
                    rows=await cur.fetchall()
    if not rows:
        await update.message.reply_text("Закрытых объектов в доступной вам истории пока нет.",reply_markup=main_keyboard(uid));return
    kb=InlineKeyboardMarkup([[InlineKeyboardButton(f"{r['name']} · {str(r['closed_at'] or '')[:10]} · {r['brigade_name']}"[:60],
        callback_data=f"hist_obj_{int(r['id'])}")] for r in rows])
    await update.message.reply_text("📚 <b>История закрытых объектов</b>\nВыберите объект:",parse_mode="HTML",reply_markup=kb)


async def history_object_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    try: oid=int(q.data.rsplit("_",1)[1])
    except (ValueError,IndexError): await q.answer("Некорректный объект",show_alert=True);return
    uid=q.from_user.id; worker_mode=user_role(uid,context)=="worker"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        async with db.execute("""SELECT o.id,o.name,o.brigade_id,o.closed_at,b.name AS brigade_name FROM objects o
            JOIN brigades b ON b.id=o.brigade_id WHERE o.id=? AND o.status='closed'""",(oid,)) as cur: obj=await cur.fetchone()
        if not obj: await q.answer("Объект не найден или не закрыт",show_alert=True);return
        if worker_mode:
            async with db.execute("SELECT id FROM workers WHERE telegram_id=? AND brigade_id=? AND is_active=1 ORDER BY id",(uid,int(obj["brigade_id"]))) as cur:
                worker_rows=await cur.fetchall()
            if not worker_rows: await q.answer("Нет доступа",show_alert=True);return
            infos=[];settlements=[]
            for wr in worker_rows:
                wid=int(wr["id"])
                async with db.execute("""SELECT 1 FROM work_logs WHERE object_id=? AND worker_id=?
                    UNION SELECT 1 FROM advances WHERE object_id=? AND worker_id=?
                    UNION SELECT 1 FROM worker_settlements WHERE object_id=? AND worker_id=? LIMIT 1""",(oid,wid,oid,wid,oid,wid)) as cur:
                    has_data=await cur.fetchone()
                if not has_data: continue
                info=await calculate_worker_object_balance(db,wid,oid)
                if info: infos.append(info)
                async with db.execute("SELECT amount,settled_at FROM worker_settlements WHERE object_id=? AND worker_id=?",(oid,wid)) as cur:
                    settlement=await cur.fetchone()
                if settlement: settlements.append(settlement)
            if not infos: await q.answer("Нет личных данных",show_alert=True);return
            total_days=sum(x["days"] for x in infos);total_hours=sum(x["hours"] for x in infos)
            total_wage=sum(x["wage"] for x in infos);total_share=sum(x["share"] for x in infos)
            total_earned=sum(x["earned"] for x in infos);total_paid=sum(x["advances"] for x in infos)
            total_balance=sum(x["balance"] for x in infos)
            await q.answer()
            report=(f"<b>📚 {escape(obj['name'])}</b>\nБригада: {escape(obj['brigade_name'])}\nЗакрыт: {escape(str(obj['closed_at'] or 'не указано'))}\n\n"
                f"Рабочие дни: {total_days:g}\nСверхурочные: {total_hours:g} ч\nЗарплата: {total_wage:,} ₩\n"
                f"Доля прибыли: {total_share:,} ₩\nВсего начислено: {total_earned:,} ₩\nАвансы и выплаты: {total_paid:,} ₩\n"
                f"Остаток: <b>{total_balance:,} ₩</b>")
            if settlements:
                report+=f"\n\nПолный расчёт отмечен для {len(settlements)} карточек."
            else:
                report+="\n\nПолный расчёт в системе не отмечен."
            await q.message.reply_text(report,parse_mode="HTML");return
        if not is_super(uid) and int(obj["brigade_id"]) not in _active_user_brigades(uid):
            await q.answer("Нет доступа к этой бригаде",show_alert=True);return
        await q.answer()
        async with db.execute("SELECT id FROM workers WHERE brigade_id=? ORDER BY id",(int(obj["brigade_id"]),)) as cur: workers=await cur.fetchall()
        lines=[f"<b>📚 {escape(obj['name'])}</b>",f"Бригада: {escape(obj['brigade_name'])}",f"Закрыт: {escape(str(obj['closed_at'] or 'не указано'))}","","<b>Расчёты по работникам</b>"]
        buttons=[]
        for w in workers:
            wid=int(w["id"]);info=await calculate_worker_object_balance(db,wid,oid)
            if not info or not (info["days"] or info["hours"] or info["earned"] or info["advances"]):continue
            async with db.execute("SELECT 1 FROM worker_settlements WHERE object_id=? AND worker_id=?",(oid,wid)) as cur:settled=await cur.fetchone()
            lines.append(f"\n<b>{escape(info['worker_name'])}</b>: начислено {info['earned']:,} ₩; выплаты {info['advances']:,} ₩; остаток {info['balance']:,} ₩; {'расчёт отмечен' if settled else 'расчёт не отмечен'}")
            if not settled or int(info["balance"])>0:
                buttons.append([InlineKeyboardButton(f"Отметить полный расчёт: {info['worker_name']}"[:60],callback_data=f"hist_settle_{oid}_{wid}")])
        if not buttons:lines.append("\nВсе расчёты уже отмечены.")
        await q.message.reply_text("\n".join(lines),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)


async def history_settlement_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    try:oid,wid=(int(x) for x in q.data.split("_")[-2:])
    except (ValueError,IndexError):await q.answer("Некорректные данные",show_alert=True);return
    if not is_admin(q.from_user.id,context):await q.answer("Недостаточно прав",show_alert=True);return
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        async with db.execute("SELECT brigade_id,name,status FROM objects WHERE id=?",(oid,)) as cur:obj=await cur.fetchone()
        if not obj or obj["status"]!="closed":await q.answer("Только закрытый объект",show_alert=True);return
        if not is_super(q.from_user.id) and int(obj["brigade_id"]) not in _active_user_brigades(q.from_user.id):
            await q.answer("Нет доступа",show_alert=True);return
        async with db.execute("SELECT name FROM workers WHERE id=? AND brigade_id=?",(wid,int(obj["brigade_id"]))) as cur:worker=await cur.fetchone()
        if not worker:await q.answer("Работник не найден",show_alert=True);return
        info=await calculate_worker_object_balance(db,wid,oid)
        async with db.execute("SELECT 1 FROM worker_settlements WHERE object_id=? AND worker_id=?",(oid,wid)) as cur:settled=await cur.fetchone()
        if settled and int(info["balance"])<=0:await q.answer("Расчёт уже отмечен",show_alert=True);return
        amount=max(0,int(info["balance"]))
        await q.answer()
        await q.message.reply_text(f"<b>Подтвердить исторический полный расчёт?</b>\nОбъект: {escape(obj['name'])}\nРаботник: {escape(worker['name'])}\nОстаток: <b>{int(info['balance']):,} ₩</b>\n"
            +(f"Будет записана историческая выплата {amount:,} ₩." if amount else "Дополнительная выплата не будет записана, так как остаток не положительный."),
            parse_mode="HTML",reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Подтвердить",callback_data=f"hist_settle_yes_{oid}_{wid}")],
                [InlineKeyboardButton("Отмена",callback_data=f"hist_settle_no_{oid}_{wid}")]]))


async def history_settlement_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query;parts=q.data.split("_")
    try:action,oid,wid=parts[-3],int(parts[-2]),int(parts[-1])
    except (ValueError,IndexError):await q.answer("Некорректные данные",show_alert=True);return
    if not is_admin(q.from_user.id,context):await q.answer("Недостаточно прав",show_alert=True);return
    await q.answer()
    if action=="no":await q.edit_message_text("Исторический расчёт не изменён.");return
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT brigade_id,status FROM objects WHERE id=?",(oid,)) as cur:obj=await cur.fetchone()
        if not obj or obj["status"]!="closed":await db.rollback();await q.edit_message_text("Объект не найден или не закрыт.");return
        if not is_super(q.from_user.id) and int(obj["brigade_id"]) not in _active_user_brigades(q.from_user.id):
            await db.rollback();await q.edit_message_text("Нет доступа к этой бригаде.");return
        info=await calculate_worker_object_balance(db,wid,oid)
        if not info:await db.rollback();await q.edit_message_text("Не удалось пересчитать остаток.");return
        amount=max(0,int(info["balance"]));now=korea_timestamp()
        if amount:await db.execute("INSERT INTO advances(object_id,worker_id,amount,note,created_at) VALUES(?,?,?,?,?)",
            (oid,wid,amount,"Исторический полный расчёт, подтверждённый администратором",now))
        await db.execute("""INSERT OR REPLACE INTO worker_settlements(object_id,worker_id,amount,settled_at,settled_by) VALUES(?,?,?,?,?)""",
            (oid,wid,amount,now,int(q.from_user.id)))
        await audit_log(db,update,context,oid,"Исторический полный расчёт",f"{info['worker_name']}; отмечено {amount:,} ₩; объект {info['object_name']}")
        await db.commit()
    await notify_worker(wid,f"📚 <b>Исторический расчёт подтверждён</b>\nОбъект: <b>{escape(info['object_name'])}</b>\nСумма: {amount:,} ₩",context)
    await q.edit_message_text(f"Исторический полный расчёт отмечен: {escape(info['worker_name'])} — {amount:,} ₩.",parse_mode="HTML")



def _month_bounds(month: str):
    year, mon = (int(x) for x in month.split("-", 1))
    start = date(year, mon, 1)
    if mon == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, mon + 1, 1)
    return start.isoformat(), (next_month - timedelta(days=1)).isoformat()


def _previous_month(now: datetime | None = None) -> str:
    today = (now or korea_now()).date()
    first = today.replace(day=1)
    prev_last = first - timedelta(days=1)
    return prev_last.strftime("%Y-%m")


async def ensure_profit_share_baselines():
    """Фиксирует стартовый уровень долей прибыли, чтобы не приписывать старые доходы первому месяцу новой версии."""
    ot_rate = int(float(await get_setting("ot_rate", str(DEFAULT_OT_RATE))))
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM settings WHERE key='profit_share_baselines_initialized'") as cur:
            initialized = await cur.fetchone()
        if initialized:
            return
        db.row_factory = aiosqlite.Row
        async with db.execute("""SELECT w.id AS worker_id,w.percent,o.id AS object_id,o.total_sum,o.work_type
                               FROM workers w JOIN objects o ON o.brigade_id=w.brigade_id
                               WHERE w.is_active=1""") as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            wid, oid = int(r["worker_id"]), int(r["object_id"])
            async with db.execute("SELECT 1 FROM monthly_profit_baselines WHERE worker_id=? AND object_id=?", (wid,oid)) as cur:
                if await cur.fetchone():
                    continue
            if (r["work_type"] or "profit") == "daily" or float(r["percent"] or 0) <= 0:
                share = 0
            else:
                async with db.execute("""SELECT COALESCE(SUM(wl.days*COALESCE(wl.daily_rate,w.daily_rate) + wl.overtime_hours*?),0)
                                       FROM work_logs wl JOIN workers w ON w.id=wl.worker_id
                                       WHERE wl.object_id=?""", (ot_rate,oid)) as cur:
                    wages = int(float((await cur.fetchone())[0] or 0))
                async with db.execute("SELECT COALESCE(SUM(amount),0) FROM expenses WHERE object_id=?", (oid,)) as cur:
                    expenses = int((await cur.fetchone())[0] or 0)
                profit = int(r["total_sum"] or 0) - wages - expenses
                share = int(max(profit,0) * float(r["percent"])/100)
            await db.execute("INSERT OR IGNORE INTO monthly_profit_baselines(worker_id,object_id,cumulative_profit_share,captured_at) VALUES(?,?,?,?)",
                             (wid,oid,share,korea_timestamp()))
        await db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('profit_share_baselines_initialized','1')")
        await db.commit()


async def create_monthly_snapshot(month: str):
    """Фиксирует месячные начисления по каждому работнику и объекту один раз."""
    start_date, end_date = _month_bounds(month)
    ot_rate = int(float(await get_setting("ot_rate", str(DEFAULT_OT_RATE))))
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""SELECT w.id AS worker_id,w.name AS worker_name,w.daily_rate,w.percent,
                                      w.brigade_id,b.name AS brigade_name,o.id AS object_id,
                                      o.name AS object_name,o.total_sum,o.work_type
                               FROM workers w JOIN brigades b ON b.id=w.brigade_id
                               JOIN objects o ON o.brigade_id=w.brigade_id
                               WHERE w.is_active=1 ORDER BY o.id,w.id""") as cur:
            rows = [dict(r) for r in await cur.fetchall()]

        for row in rows:
            wid, oid = int(row["worker_id"]), int(row["object_id"])
            async with db.execute("""SELECT COALESCE(SUM(days),0),COALESCE(SUM(overtime_hours),0),
                                          COALESCE(SUM(days*COALESCE(daily_rate,?)+overtime_hours*?),0)
                                   FROM work_logs WHERE worker_id=? AND object_id=?
                                   AND work_date>=? AND work_date<=?""",
                                  (int(row["daily_rate"] or 0),ot_rate,wid,oid,start_date,end_date)) as cur:
                month_days, month_hours, month_wage = await cur.fetchone()
            month_days, month_hours = float(month_days or 0), float(month_hours or 0)
            month_wage = int(float(month_wage or 0))

            async with db.execute("""SELECT COALESCE(SUM(wl.days*COALESCE(wl.daily_rate,w.daily_rate) + wl.overtime_hours*?),0)
                                   FROM work_logs wl JOIN workers w ON w.id=wl.worker_id
                                   WHERE wl.worker_id=? AND wl.object_id=? AND wl.work_date<=?""",
                                  (ot_rate, wid, oid, end_date)) as cur:
                cumulative_wages = int(float((await cur.fetchone())[0] or 0))
            async with db.execute("""SELECT COALESCE(SUM(amount),0) FROM expenses
                                   WHERE object_id=? AND substr(created_at,1,10)<=?""", (oid, end_date)) as cur:
                cumulative_expenses = int((await cur.fetchone())[0] or 0)
            if (row["work_type"] or "profit") == "daily" or float(row["percent"] or 0) <= 0:
                cumulative_share = 0
            else:
                # Доля прибыли рассчитывается от прибыли всего объекта:
                # вычитаем зарплаты всех работников, а не только текущего worker_id.
                async with db.execute("""SELECT COALESCE(SUM(wl.days*COALESCE(wl.daily_rate,w.daily_rate) + wl.overtime_hours*?),0)
                                       FROM work_logs wl JOIN workers w ON w.id=wl.worker_id
                                       WHERE wl.object_id=? AND wl.work_date<=?""",
                                      (ot_rate, oid, end_date)) as cur:
                    cumulative_object_wages = int(float((await cur.fetchone())[0] or 0))
                cumulative_profit = int(row["total_sum"] or 0) - cumulative_object_wages - cumulative_expenses
                cumulative_share = int(max(cumulative_profit, 0) * float(row["percent"]) / 100)

            async with db.execute("""SELECT COALESCE(SUM(amount),0) FROM advances
                                   WHERE worker_id=? AND object_id=? AND substr(created_at,1,10)<=?""", (wid, oid, end_date)) as cur:
                cumulative_paid = int((await cur.fetchone())[0] or 0)
            async with db.execute("""SELECT COALESCE(SUM(amount),0) FROM advances
                                   WHERE worker_id=? AND object_id=? AND substr(created_at,1,10)>=?
                                   AND substr(created_at,1,10)<=?""", (wid, oid, start_date, end_date)) as cur:
                month_paid = int((await cur.fetchone())[0] or 0)
            async with db.execute("""SELECT cumulative_profit_share FROM monthly_worker_stats
                                   WHERE worker_id=? AND object_id=? AND month<?
                                   ORDER BY month DESC LIMIT 1""", (wid, oid, month)) as cur:
                prior = await cur.fetchone()
            if prior:
                prior_share = int(prior[0] or 0)
            else:
                async with db.execute("SELECT cumulative_profit_share FROM monthly_profit_baselines WHERE worker_id=? AND object_id=?", (wid,oid)) as cur:
                    baseline = await cur.fetchone()
                prior_share = int(baseline[0] or 0) if baseline else 0
            month_share = cumulative_share - prior_share
            cumulative_wage_all = int(cumulative_wages)
            # По закрытым объектам расчёты завершены: не показываем фиктивный долг
            # в сохранённых месячных сводках. Финансовые операции не изменяются.
            cumulative_balance = (
                0 if str(row.get("object_status") or "").lower() == "closed"
                else cumulative_wage_all + cumulative_share - cumulative_paid
            )

            if not (month_days or month_hours or month_wage or month_share or month_paid or cumulative_balance):
                continue
            await db.execute("""INSERT INTO monthly_worker_stats
                (month,worker_id,object_id,brigade_id,worker_name,object_name,brigade_name,
                 days,overtime_hours,wage,profit_share,cumulative_profit_share,paid,cumulative_balance,recorded_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(month,worker_id,object_id) DO UPDATE SET
                    brigade_id=excluded.brigade_id,
                    worker_name=excluded.worker_name,
                    object_name=excluded.object_name,
                    brigade_name=excluded.brigade_name,
                    days=excluded.days,
                    overtime_hours=excluded.overtime_hours,
                    wage=excluded.wage,
                    profit_share=excluded.profit_share,
                    cumulative_profit_share=excluded.cumulative_profit_share,
                    paid=excluded.paid,
                    cumulative_balance=excluded.cumulative_balance,
                    recorded_at=excluded.recorded_at""",
                (month,wid,oid,int(row["brigade_id"]),row["worker_name"],row["object_name"],row["brigade_name"],
                 month_days,month_hours,month_wage,month_share,cumulative_share,month_paid,cumulative_balance,korea_timestamp()))
        await db.commit()


async def monthly_report_text(user_id: int, month: str) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""SELECT DISTINCT w.id FROM workers w
                               WHERE w.telegram_id=? AND w.is_active=1""", (user_id,)) as cur:
            worker_ids = [int(r[0]) for r in await cur.fetchall()]
        if not worker_ids:
            return None
        marks = ",".join("?" for _ in worker_ids)
        async with db.execute(f"""SELECT * FROM monthly_worker_stats
                                WHERE month=? AND worker_id IN ({marks})
                                ORDER BY brigade_name,object_name,worker_name""", (month,*worker_ids)) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return (f"<b>📅 Статистика за {month}</b>\nЗа этот месяц не было сохранённых рабочих дней, начислений или выплат.")
    lines = [f"<b>📅 Статистика за {month}</b>"]
    total_days = total_hours = 0.0
    total_wage = total_share = total_paid = total_balance = 0
    for r in rows:
        lines += ["",f"<b>🏗 {escape(r['object_name'])}</b>",f"Бригада: {escape(r['brigade_name'])}",
                  f"Рабочие дни: {float(r['days']):g}",f"Сверхурочные: {float(r['overtime_hours']):g} ч",
                  f"Зарплата за месяц: {int(r['wage']):,} ₩"]
        if int(r["profit_share"]):
            lines.append(f"Доля прибыли за месяц: {int(r['profit_share']):+,} ₩")
        lines += [f"Всего начислено за месяц: {int(r['wage'])+int(r['profit_share']):,} ₩",
                  f"Получено за месяц: {int(r['paid']):,} ₩",
                  f"Общий остаток к получению на конец месяца: <b>{int(r['cumulative_balance']):,} ₩</b>"]
        total_days += float(r["days"]); total_hours += float(r["overtime_hours"])
        total_wage += int(r["wage"]); total_share += int(r["profit_share"])
        total_paid += int(r["paid"]); total_balance += int(r["cumulative_balance"])
    lines += ["","<b>ИТОГО ЗА МЕСЯЦ ПО ВСЕМ ОБЪЕКТАМ</b>",f"Рабочие дни: {total_days:g}",
              f"Сверхурочные: {total_hours:g} ч",f"Зарплата: {total_wage:,} ₩",
              f"Доля прибыли: {total_share:+,} ₩",f"Всего начислено: {total_wage+total_share:,} ₩",
              f"Получено за месяц: {total_paid:,} ₩",f"<b>Общий остаток к получению: {total_balance:,} ₩</b>"]
    return "\n".join(lines)


async def monthly_stats_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM workers WHERE telegram_id=? AND is_active=1 LIMIT 1", (uid,)) as cur:
            has_profile = await cur.fetchone()
        async with db.execute("""SELECT DISTINCT s.month FROM monthly_worker_stats s
                               JOIN workers w ON w.id=s.worker_id
                               WHERE w.telegram_id=? ORDER BY s.month DESC LIMIT 12""", (uid,)) as cur:
            months = [r[0] for r in await cur.fetchall()]
    if has_profile:
        # Сохраняем прежний обзор по объектам с текущими остатками.
        await worker_cabinet(update, context)
    else:
        await update.message.reply_text(
            "Личная статистика по зарплате и доле прибыли доступна после привязки вашего Telegram ID к карточке работника. "
            "Для бригадиров командная месячная сводка будет приходить автоматически.")
    if not months:
        await update.message.reply_text(
            "Помесячная статистика появится после первого сформированного месячного отчёта. "
            "Отчёты формируются первого числа за предыдущий месяц.",
            reply_markup=main_keyboard(uid))
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(m, callback_data=f"mystats_month_{m}")] for m in months])
    await update.message.reply_text("Выберите месяц для просмотра личной статистики:", reply_markup=kb)


async def monthly_stats_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    month = q.data.replace("mystats_month_", "", 1)
    try:
        _month_bounds(month)
    except Exception:
        await q.answer("Некорректный месяц", show_alert=True)
        return
    await q.answer()
    report = await monthly_report_text(q.from_user.id, month)
    if not report:
        await q.edit_message_text("За этот месяц статистика не найдена.")
        return
    await q.edit_message_text(report, parse_mode="HTML")


async def create_database_backup():
    """Создаёт ежедневную SQLite-копию на подключённом диске Railway."""
    import sqlite3
    from pathlib import Path
    import os
    db_path = Path(DB_PATH)
    if not db_path.exists():
        return None
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = korea_now().strftime("%Y%m%d_%H%M%S")
    target = backup_dir / f"brigade_{stamp}.db"
    def _copy():
        src = sqlite3.connect(str(db_path))
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close(); src.close()
    await asyncio.to_thread(_copy)
    backups = sorted(backup_dir.glob("brigade_*.db"), key=lambda x: x.stat().st_mtime, reverse=True)
    for old in backups[30:]:
        try: old.unlink()
        except OSError: logger.exception("Не удалось удалить старую резервную копию %s", old)
    logger.info("Создана резервная копия базы: %s", target)
    return str(target)


async def monthly_manager_report_chunks(user_id: int, month: str) -> list[str]:
    """Формирует месячную командную сводку для бригадиров и главного администратора."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if is_super(user_id):
            async with db.execute("SELECT id FROM brigades ORDER BY id") as cur:
                brigade_ids = [int(r[0]) for r in await cur.fetchall()]
        else:
            async with db.execute("SELECT brigade_id FROM user_access WHERE user_id=? AND role='manager' AND is_active=1 ORDER BY brigade_id", (user_id,)) as cur:
                brigade_ids = [int(r[0]) for r in await cur.fetchall()]
        if not brigade_ids:
            return []
        marks = ",".join("?" for _ in brigade_ids)
        async with db.execute(f"""SELECT * FROM monthly_worker_stats WHERE month=? AND brigade_id IN ({marks})
                                ORDER BY brigade_name,object_name,worker_name""", (month,*brigade_ids)) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return [f"<b>📅 Командная статистика за {month}</b>\nЗа этот месяц в доступных бригадах нет сохранённых начислений."]
    heading = f"<b>📅 Командная статистика за {month}</b>"
    blocks = []
    total_days = total_hours = 0.0
    total_wage = total_share = total_paid = total_balance = 0
    for r in rows:
        wage, share = int(r["wage"]), int(r["profit_share"])
        blocks.append(
            f"<b>{escape(r['worker_name'])}</b> · {escape(r['object_name'])}\n"
            f"Бригада: {escape(r['brigade_name'])}\n"
            f"Дни: {float(r['days']):g} · Сверхурочные: {float(r['overtime_hours']):g} ч\n"
            f"Зарплата: {wage:,} ₩ · Доля прибыли: {share:+,} ₩\n"
            f"Начислено: {wage+share:,} ₩ · Получено: {int(r['paid']):,} ₩\n"
            f"Остаток к получению: <b>{int(r['cumulative_balance']):,} ₩</b>")
        total_days += float(r["days"]); total_hours += float(r["overtime_hours"])
        total_wage += wage; total_share += share; total_paid += int(r["paid"]); total_balance += int(r["cumulative_balance"])
    footer = (f"<b>ИТОГО ПО КОМАНДЕ</b>\nДни: {total_days:g} · Сверхурочные: {total_hours:g} ч\n"
              f"Зарплата: {total_wage:,} ₩ · Доля прибыли: {total_share:+,} ₩\n"
              f"Начислено: {total_wage+total_share:,} ₩ · Получено за месяц: {total_paid:,} ₩\n"
              f"Остаток по работникам: <b>{total_balance:,} ₩</b>")
    chunks, current = [], heading
    for block in blocks:
        if len(current) + len(block) + 4 > 3400:
            chunks.append(current)
            current = heading + "\n(продолжение)"
        current += "\n\n" + block
    current += "\n\n" + footer
    chunks.append(current)
    return chunks


async def deliver_monthly_reports(app: Application):
    month = _previous_month()
    await create_monthly_snapshot(month)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT DISTINCT telegram_id FROM workers WHERE telegram_id IS NOT NULL AND is_active=1") as cur:
            worker_ids = [int(r[0]) for r in await cur.fetchall()]
        async with db.execute("SELECT DISTINCT user_id FROM user_access WHERE role='manager' AND is_active=1") as cur:
            manager_ids = [int(r[0]) for r in await cur.fetchall()]
    recipient_ids = sorted(set(worker_ids + manager_ids + SUPER_ADMIN_IDS))
    for uid in recipient_ids:
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT 1 FROM monthly_report_deliveries WHERE month=? AND user_id=?", (month,uid)) as cur:
                already = await cur.fetchone()
        if already:
            continue
        if is_super(uid) or user_role(uid) == "manager":
            messages = await monthly_manager_report_chunks(uid, month)
        else:
            personal = await monthly_report_text(uid, month)
            messages = [personal] if personal else []
        if not messages:
            continue
        try:
            for message in messages:
                await app.bot.send_message(chat_id=uid, text=message, parse_mode="HTML")
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("INSERT OR IGNORE INTO monthly_report_deliveries(month,user_id,sent_at) VALUES(?,?,?)", (month,uid,korea_timestamp()))
                await db.commit()
        except Exception:
            logger.exception("Не удалось отправить месячный отчёт пользователю %s", uid)


async def maintenance_loop(app: Application):
    """При старте догоняет прошлый месяц, затем ежедневно делает backup и проверяет отчёты."""
    try:
        try:
            await create_database_backup()
        except Exception:
            logger.exception("Не удалось создать стартовую резервную копию")
        try:
            await deliver_monthly_reports(app)
        except Exception:
            logger.exception("Не удалось сформировать/отправить месячные отчёты при запуске")
        while True:
            now = korea_now()
            next_run = now.replace(hour=3, minute=15, second=0, microsecond=0)
            if next_run <= now:
                next_run += timedelta(days=1)
            await asyncio.sleep(max(60, (next_run-now).total_seconds()))
            try:
                await create_database_backup()
            except Exception:
                logger.exception("Ошибка ежедневного резервного копирования")
            try:
                await deliver_monthly_reports(app)
            except Exception:
                logger.exception("Ошибка ежедневной проверки месячных отчётов")
    except asyncio.CancelledError:
        raise


def main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    if user_role(user_id) == "worker":
        return ReplyKeyboardMarkup([[KeyboardButton("👤 Моя статистика")], [KeyboardButton("📚 История объектов")], [KeyboardButton("ℹ️ Помощь")]], resize_keyboard=True)
    active_bid = ACTIVE_BRIGADE_BY_USER.get(user_id, 1)
    active_name = BRIGADE_NAME_CACHE.get(active_bid, f"Бригада {active_bid}")
    buttons = [
        [KeyboardButton(f"🏢 Бригада: {active_name}")],
        [KeyboardButton("📅 Отметить день")],
        [KeyboardButton("✏️ Корректировка дней"), KeyboardButton("➕ Сверхурочные")],
        [KeyboardButton("💰 Аванс работнику"), KeyboardButton("💵 Поступление")],
        [KeyboardButton("🧾 Расход"), KeyboardButton("📊 Отчёт")],
        [KeyboardButton("📅 Расходы по дням")],
        [KeyboardButton("🕘 История операций"), KeyboardButton("📝 Исправить операцию")],
        [KeyboardButton("👷 Работники")],
        [KeyboardButton("🏗️ Объект")],
        [KeyboardButton("📚 История объектов")],
        [KeyboardButton("👤 Моя статистика")],
    ]
    has_manager_access = is_super(user_id) or any(
        item.get("role") == "manager" and item.get("is_active")
        for item in USER_ACCESS_CACHE.get(user_id, {}).get("brigades", {}).values()
    )
    if is_super(user_id):
        buttons.append([KeyboardButton("🏢 Управление бригадами"), KeyboardButton("📢 Сообщение всем")])
    if is_super(user_id):
        buttons.append([KeyboardButton("⚙️ Настройки")])
    if is_super(user_id):
        buttons.append([KeyboardButton("👥 Пользователи")])
    if is_super(user_id) or len(_active_user_brigades(user_id)) > 1:
        buttons.append([KeyboardButton("🔄 Сменить бригаду")])
    buttons.append([KeyboardButton("ℹ️ Помощь")])
    return ReplyKeyboardMarkup(buttons, resize_keyboard=True)


# ================== СТАРТ ==================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("pending_operation", None)
    user_id = update.effective_user.id
    if not is_allowed(user_id):
        await update.message.reply_text(
            "⛔ У вас пока нет доступа к боту.\n\n"
            f"Ваш Telegram ID: <code>{user_id}</code>\n\n"
            "Отправьте этот номер главному администратору или бригадиру, чтобы он добавил вас.",
            parse_mode="HTML"
        )
        return
    if user_role(user_id, context) == "worker":
        await update.message.reply_text("Доступ открыт только к вашей статистике.", reply_markup=main_keyboard(user_id))
        return
    bid = get_user_brigade_id(user_id, context)
    bname = await get_brigade_name(bid)
    text = (
        "👋 <b>Бот учёта бригады</b>\n\n"
        f"Бригада: <b>{bname}</b>\n\n"
        "Все операции будут записываться с указанием автора и времени.\n"
        "Текущая бригада отображается в начале меню."
    )
    if is_super(user_id) or len(_active_user_brigades(user_id)) > 1:
        text += "\n\nВы можете переключать доступные бригады кнопкой «🔄 Сменить бригаду»."
    await update.message.reply_text(text, reply_markup=main_keyboard(user_id), parse_mode="HTML")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>Краткая инструкция</b>\n\n"
        "• Выберите бригаду в верхней кнопке меню.\n"
        "• Отметка дня: выберите дату и работников, затем 1 или 0.5.\n"
        "• Сверхурочные часы вносятся отдельно.\n"
        "• Авансы, поступления и расходы добавляются из главного меню.\n"
        "• Для исправления или отмены записи используйте «Исправить операцию».\n"
        "• Новая работа создаётся как новая бригада/объект.\n"
        "• Работники видят только свою статистику; бригадиры — все данные."
    )
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=main_keyboard(update.effective_user.id))

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("pending_operation", None)
    keep = context.user_data.get("active_brigade_id")
    clear_temp_data(context)
    if keep:
        context.user_data["active_brigade_id"] = keep
    await update.message.reply_text("Отменено.", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


async def switch_brigade_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid=update.effective_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        if is_super(uid):
            async with db.execute("""SELECT b.id,b.name FROM brigades b WHERE EXISTS(
                SELECT 1 FROM objects o WHERE o.brigade_id=b.id AND o.status='open') ORDER BY b.id""") as cur:rows=await cur.fetchall()
        else:
            allowed=_active_user_brigades(uid)
            if not allowed:rows=[]
            else:
                marks=",".join("?" for _ in allowed)
                async with db.execute(f"""SELECT b.id,b.name FROM brigades b WHERE b.id IN ({marks}) AND EXISTS(
                    SELECT 1 FROM objects o WHERE o.brigade_id=b.id AND o.status='open') ORDER BY b.id""",allowed) as cur:rows=await cur.fetchall()
    if len(rows)==0:
        await update.message.reply_text("Нет доступных бригад с открытыми объектами. Закрытые объекты находятся в «📚 История объектов».")
        return
    if len(rows)==1:
        # Если текущая бригада закрыта, а открытая бригада осталась одна,
        # автоматически переключаем пользователя на неё.
        only_bid=int(rows[0]["id"])
        current_bid=get_user_brigade_id(uid,context)
        if int(current_bid)!=only_bid:
            context.user_data["active_brigade_id"]=only_bid
            ACTIVE_BRIGADE_BY_USER[uid]=only_bid
            context.user_data.pop("selected_object_id",None)
            await update.message.reply_text(
                f"✅ Автоматически переключено на единственную активную бригаду: <b>{escape(rows[0]['name'])}</b>",
                parse_mode="HTML",reply_markup=main_keyboard(uid)
            )
        else:
            await update.message.reply_text(
                f"Сейчас выбрана единственная активная бригада: <b>{escape(rows[0]['name'])}</b>. Закрытые объекты находятся в «📚 История объектов».",
                parse_mode="HTML"
            )
        return
    kb=InlineKeyboardMarkup([[InlineKeyboardButton(r["name"],callback_data=f"swbrig_{r['id']}")] for r in rows])
    name=await get_brigade_name(get_user_brigade_id(uid,context))
    await update.message.reply_text(f"Сейчас выбрана бригада: <b>{name}</b>\nВыберите другую активную бригаду:",reply_markup=kb,parse_mode="HTML")


async def switch_brigade_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query;uid=q.from_user.id
    try:bid=int(q.data.split("_",1)[1])
    except (ValueError,IndexError):await q.answer("Не удалось определить бригаду.",show_alert=True);return
    if not is_super(uid) and bid not in _active_user_brigades(uid):
        await q.answer("У вас нет доступа к этой бригаде",show_alert=True);return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""SELECT 1 FROM brigades b WHERE b.id=? AND EXISTS(
            SELECT 1 FROM objects o WHERE o.brigade_id=b.id AND o.status='open')""",(bid,)) as cur:
            if not await cur.fetchone():await q.answer("Эта бригада закрыта. Откройте данные через историю объектов.",show_alert=True);return
    await q.answer();context.user_data["active_brigade_id"]=bid;ACTIVE_BRIGADE_BY_USER[uid]=bid
    context.user_data.pop("selected_object_id",None);name=await get_brigade_name(bid)
    await q.message.reply_text(f"✅ Переключено на бригаду: <b>{name}</b>",parse_mode="HTML",reply_markup=main_keyboard(uid))


# ================== ОБЪЕКТ ==================
async def object_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bid = get_user_brigade_id(update.effective_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM objects WHERE brigade_id=? AND status='open' ORDER BY id DESC", (bid,)) as cur:
            objects = [dict(r) for r in await cur.fetchall()]
    legacy_multiple_count = len(objects)
    if len(objects) > 1:
        # Совместимость со старыми базами: используем последний активный объект,
        # остальные записи и финансовая история остаются в базе без удаления.
        objects = objects[:1]
    if not objects:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📚 Архив закрытых объектов", callback_data="obj_archive")]])
        if is_admin(update.effective_user.id, context):
            await update.message.reply_text("В этой бригаде нет открытого объекта. Для нового объекта создайте новую бригаду через «Управление бригадами».", reply_markup=kb)
        else:
            await update.message.reply_text("В вашей бригаде сейчас нет открытых объектов.", reply_markup=kb)
        return
    selected_id = context.user_data.get("selected_object_id")
    selected = next((o for o in objects if o["id"] == selected_id), objects[0])
    context.user_data["selected_object_id"] = selected["id"]
    buttons = []
    for obj in objects:
        prefix = "✅ " if obj["id"] == selected["id"] else ""
        buttons.append([InlineKeyboardButton(f"{prefix}{obj['name']}", callback_data=f"obj_select_{obj['id']}")])
    if is_admin(update.effective_user.id, context):
        # Сумму договора можно задавать для любого типа объекта, включая «илтан».
        buttons.append([InlineKeyboardButton("💰 Указать/изменить сумму", callback_data="obj_set_sum")])
        # Для объекта на дневной оплате разрешаем переключить расчёт на прибыль с долями.
        if (selected.get("work_type") or "profit") == "daily":
            buttons.append([InlineKeyboardButton("📊 Перевести на оплату с процентами", callback_data="obj_type_profit")])
        # Проценты и дневные ставки работников доступны из меню объекта напрямую.
        buttons.append([InlineKeyboardButton("👷 Изменить ставки и проценты", callback_data="w_edit")])
    buttons.append([InlineKeyboardButton("📋 Инфо об объекте", callback_data="obj_info")])
    buttons.append([InlineKeyboardButton("📚 Архив закрытых объектов", callback_data="obj_archive")])
    if is_admin(update.effective_user.id, context):
        buttons.append([InlineKeyboardButton("🔒 Закрыть объект", callback_data="obj_close")])
    # В каждой бригаде один объект. Новый объект создаётся вместе с новой бригадой.
    type_label = "илтан" if (selected.get("work_type") or "profit") == "daily" else "с прибылью"
    text = (f"{brigade_label(update.effective_user.id, context)}\n<b>Выбранный объект:</b> {escape(selected['name'])}\n"
            f"Тип: {type_label}\nСумма: {selected['total_sum']:,} ₩\n"
            f"Статус: открыт\n\nОткрытых объектов: {len(objects)}\n"
            "В этой бригаде закреплён один объект.")
    if legacy_multiple_count > 1:
        text += f"\n\n⚠️ В старой базе найдено {legacy_multiple_count} открытых объектов. Используется последний; старые данные не удалены."
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")


async def obj_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    if data == "obj_new":
        await query.answer("Новые объекты создаются через создание новой бригады", show_alert=True)
        return
    if data in ("obj_close", "obj_close_yes", "obj_close_no", "obj_set_sum", "obj_type_profit") and not is_admin(query.from_user.id, context):
        await query.answer("Только бригадир может управлять объектами", show_alert=True)
        return
    await query.answer()

    if data == "obj_archive":
        bid = get_user_brigade_id(query.from_user.id, context)
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT id,name,closed_at FROM objects WHERE brigade_id=? AND status='closed' ORDER BY closed_at DESC,id DESC LIMIT 30", (bid,)) as cur:
                archived = await cur.fetchall()
        if not archived:
            await query.message.reply_text("В архиве пока нет закрытых объектов.")
            return
        buttons = [[InlineKeyboardButton(f"{r['name']} · {str(r['closed_at'] or '')[:10]}", callback_data=f"obj_archive_{r['id']}")] for r in archived]
        await query.message.reply_text("📚 <b>Архив закрытых объектов</b>\nВыберите объект для просмотра отчёта:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("obj_archive_"):
        try:
            archived_id = int(data.rsplit("_",1)[1])
        except ValueError:
            await query.answer("Некорректный объект", show_alert=True)
            return
        bid = get_user_brigade_id(query.from_user.id, context)
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT name FROM objects WHERE id=? AND brigade_id=? AND status='closed'", (archived_id,bid)) as cur:
                archived_obj = await cur.fetchone()
        if not archived_obj:
            await query.answer("Объект не найден", show_alert=True)
            return
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT report_text FROM object_closure_reports WHERE object_id=?", (archived_id,)) as cur:
                saved_report = await cur.fetchone()
        report = saved_report[0] if saved_report else await generate_report(archived_id,bid)
        await query.message.reply_text("📚 <b>Архивный объект</b>\n\n"+report, parse_mode="HTML")
        return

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

    if data == "obj_type_profit":
        bid = get_user_brigade_id(query.from_user.id, context)
        obj = await get_active_object(bid, context)
        if not obj:
            await query.message.reply_text("Нет активного объекта.")
            return
        if (obj.get("work_type") or "profit") != "daily":
            await query.message.reply_text("Этот объект уже рассчитывается с прибылью.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE objects SET work_type='profit' WHERE id=? AND brigade_id=? AND status='open'",
                             (int(obj["id"]), bid))
            await audit_log(db, update, context, int(obj["id"]), "Изменение типа оплаты объекта",
                            "Тип изменён с дневной оплаты (илтан) на расчёт с прибылью и процентами. Изменение применяется ко всей истории объекта.")
            await db.commit()
        await query.message.reply_text(
            f"✅ Объект «{escape(str(obj['name']))}» переведён на расчёт с прибылью.\n"
            "Проценты работников будут учитываться по всей истории объекта, как на остальных объектах с процентами. "
            "Рабочие дни, авансы и выплаты сохранены."
        )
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
        obj = await get_active_object(get_user_brigade_id(query.from_user.id, context), context)
        if not obj:
            await query.message.reply_text("Нет активного объекта.")
            return
        brigade_id = get_user_brigade_id(query.from_user.id, context)
        workers = await get_workers(brigade_id, active_only=False)
        unpaid = []
        async with aiosqlite.connect(DB_PATH) as db:
            # Дубликаты карточек одного работника: полный расчёт на одной карточке
            # закрывает расчёт этого человека по объекту, не создавая повторный долг.
            async with db.execute("""SELECT w.name FROM worker_settlements s
                                     JOIN workers w ON w.id=s.worker_id
                                     WHERE s.object_id=? AND w.brigade_id=?""",
                                  (int(obj["id"]), int(brigade_id))) as cur:
                settled_names = {" ".join(str(r[0] or "").casefold().split()) for r in await cur.fetchall()}
            for worker in workers:
                normalized_name = " ".join(str(worker["name"] or "").casefold().split())
                if normalized_name in settled_names:
                    continue
                info = await calculate_worker_object_balance(db, int(worker["id"]), int(obj["id"]))
                if info and int(info["balance"]) > 0:
                    unpaid.append((str(worker["name"]), int(info["balance"])))
            async with db.execute("SELECT COALESCE(SUM(amount),0) FROM receipts WHERE object_id=?", (obj["id"],)) as cur:
                received = int((await cur.fetchone())[0] or 0)
            async with db.execute("SELECT COALESCE(SUM(amount),0) FROM expenses WHERE object_id=?", (obj["id"],)) as cur:
                expenses = int((await cur.fetchone())[0] or 0)
        remaining = remaining_to_receive(int(obj["total_sum"] or 0), received, expenses)
        warnings = []
        if unpaid:
            debt_text = "\n".join(f"• {escape(name)} — {amount:,} ₩" for name, amount in unpaid)
            await query.message.reply_text(
                f"⛔ <b>Нельзя закрыть объект «{escape(str(obj['name']))}».</b>\n\n"
                "<b>Есть непогашенные долги работникам:</b>\n" + debt_text +
                "\n\nСначала откройте раздел «Авансы / выплаты», проведите каждому полный расчёт, "
                "затем повторите закрытие объекта. Рабочие дни и начисления сохранены.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Понятно", callback_data="obj_close_no")]])
            )
            return
        if remaining > 0:
            warnings.append(f"<b>Заказчик ещё должен:</b> {remaining:,} ₩")
        elif remaining < 0:
            warnings.append(f"⚠️ Зачтено сверх договора: {abs(remaining):,} ₩")
        prefix = ("⚠️ <b>Перед закрытием проверьте:</b>\n" + "\n\n".join(warnings) + "\n\n") if warnings else "Все текущие расчёты работников завершены.\n\n"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔒 Закрыть объект", callback_data="obj_close_yes")],
            [InlineKeyboardButton("❌ Нет", callback_data="obj_close_no")],
        ])
        await query.message.reply_text(prefix + f"Закрыть объект «{escape(str(obj['name']))}»? ",
                                       parse_mode="HTML", reply_markup=kb)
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
        # Повторная проверка непосредственно перед закрытием защищает от старых
        # подтверждений и изменений баланса после показа предупреждения.
        workers = await get_workers(brigade_id, active_only=False)
        outstanding = []
        async with aiosqlite.connect(DB_PATH) as db:
            # Учитываем полный расчёт по любой из объединённых карточек работника.
            async with db.execute("""SELECT w.name FROM worker_settlements s
                                     JOIN workers w ON w.id=s.worker_id
                                     WHERE s.object_id=? AND w.brigade_id=?""",
                                  (int(obj["id"]), int(brigade_id))) as cur:
                settled_names = {" ".join(str(r[0] or "").casefold().split()) for r in await cur.fetchall()}
            for worker in workers:
                normalized_name = " ".join(str(worker["name"] or "").casefold().split())
                if normalized_name in settled_names:
                    continue
                info = await calculate_worker_object_balance(db, int(worker["id"]), int(obj["id"]))
                if info and int(info["balance"]) > 0:
                    outstanding.append((str(worker["name"]), int(info["balance"])))
        if outstanding:
            debt_text = "\n".join(f"• {escape(name)} — {amount:,} ₩" for name, amount in outstanding)
            await query.message.reply_text(
                f"⛔ <b>Объект «{escape(str(obj['name']))}» не закрыт.</b>\n\n"
                "<b>Остались долги работникам:</b>\n" + debt_text +
                "\n\nСначала проведите полный расчёт в разделе «Авансы / выплаты».",
                parse_mode="HTML"
            )
            return
        report = await generate_report(obj["id"], brigade_id)
        async with aiosqlite.connect(DB_PATH) as db:
            closed_at = korea_timestamp()
            await db.execute("INSERT OR REPLACE INTO object_closure_reports(object_id,report_text,closed_at,closed_by) VALUES(?,?,?,?)",
                             (int(obj["id"]), report, closed_at, int(update.effective_user.id)))
            await db.execute("UPDATE objects SET status = 'closed', closed_at = ? WHERE id = ?",
                             (closed_at, obj["id"]))
            await audit_log(db, update, context, obj["id"], "Закрытие объекта", f"Объект {obj['name']} закрыт")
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
    await query.answer("Новый объект создаётся через создание новой бригады", show_alert=True)
    await query.message.reply_text("Чтобы добавить новый объект, откройте «Управление бригадами» → «Создать новую бригаду / объект».")
    return ConversationHandler.END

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
        "Введите сумму договора для выбранного объекта (в вонах, только целое число).\n"
        "Текущие начисления и выплаты работников не изменятся:",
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
        await audit_log(db, update, context, obj["id"], "Изменение суммы объекта", f"Новая сумма договора: {amount:,} ₩")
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
    await update.message.reply_text(f"{brigade_label(update.effective_user.id, context)}\n\nВведите дату (ГГГГ-ММ-ДД) или нажмите «Сегодня» ({today}):", parse_mode="HTML", reply_markup=kb)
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

    if data.startswith("wd_"):
        try:
            wid = int(data.split("_", 1)[1])
        except ValueError:
            return MARK_WORKERS
        if wid in selected:
            selected.remove(wid)
            await query.answer()
        else:
            # Предупреждение до подтверждения выбора, если дата уже отмечена где-либо.
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute("""SELECT b.name AS brigade_name, o.name AS object_name, wl.days
                                       FROM work_logs wl JOIN workers wx ON wx.id=wl.worker_id
                                       JOIN objects o ON o.id=wl.object_id JOIN brigades b ON b.id=o.brigade_id
                                       WHERE wl.work_date=? AND wl.days>0 AND
                                       (wl.worker_id=? OR ((SELECT telegram_id FROM workers WHERE id=?) IS NOT NULL
                                        AND wx.telegram_id=(SELECT telegram_id FROM workers WHERE id=?)) OR
                                        ((SELECT telegram_id FROM workers WHERE id=?) IS NULL
                                        AND wx.name=(SELECT name FROM workers WHERE id=?))) LIMIT 1""",
                                      (context.user_data.get("work_date"), wid, wid, wid, wid, wid)) as cur:
                    existing = await cur.fetchone()
            if existing:
                await query.answer(f"Уже отмечен: {existing['brigade_name']} / {existing['object_name']} — {float(existing[2]):g} дня", show_alert=True)
            else:
                await query.answer()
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
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("1 день", callback_data="wdval_1"),
                                InlineKeyboardButton("0.5 дня", callback_data="wdval_05")]])
    await message.reply_text(
        f"Сколько дней отработал <b>{escape(worker['name'])}</b>?\nВыбери 1 или 0.5. Сверхурочные отмечаются отдельно.",
        parse_mode="HTML", reply_markup=kb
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
        async with db.execute("SELECT daily_rate FROM workers WHERE id=?", (worker_id,)) as cur:
            rate_row = await cur.fetchone()
        rate = int(rate_row[0] or 0) if rate_row else 0
        await db.execute(
            "INSERT INTO work_logs (object_id, worker_id, work_date, days, daily_rate, overtime_hours) VALUES (?, ?, ?, ?, ?, 0)",
            (object_id, worker_id, work_date, days_val, rate)
        )
        await db.commit()
    context.user_data.setdefault("day_saved_names", []).append(
        f"{context.user_data['day_worker_name']}: {days_val:g} дн."
    )


async def mark_day_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or q.data not in ("wdval_1", "wdval_05"):
        return MARK_DAY_VALUE
    await q.answer()
    days_val = 1.0 if q.data == "wdval_1" else 0.5
    message = q.message
    object_id = int(context.user_data["object_id"])
    worker_id = int(context.user_data["day_worker_id"])
    work_date = context.user_data["work_date"]
    brigade_id = get_user_brigade_id(q.from_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id, days FROM work_logs WHERE object_id=? AND worker_id=? AND work_date=?", (object_id, worker_id, work_date)) as cur:
            same = await cur.fetchone()
        if same and float(same["days"] or 0) > 0:
            await message.reply_text(f"⚠️ {escape(context.user_data['day_worker_name'])} уже отмечен за {work_date}: {float(same['days']):g} дня. Повторная запись не добавлена.")
            return await continue_day_queue(message, context)
        async with db.execute("""SELECT b.name AS brigade_name, o.name AS object_name, wl.days FROM work_logs wl
                               JOIN workers wx ON wx.id=wl.worker_id JOIN objects o ON o.id=wl.object_id
                               JOIN brigades b ON b.id=o.brigade_id
                               WHERE wl.work_date=? AND wl.object_id<>? AND wl.days>0 AND
                               (wl.worker_id=? OR ((SELECT telegram_id FROM workers WHERE id=?) IS NOT NULL
                                AND wx.telegram_id=(SELECT telegram_id FROM workers WHERE id=?)) OR
                                ((SELECT telegram_id FROM workers WHERE id=?) IS NULL
                                AND wx.name=(SELECT name FROM workers WHERE id=?)))
                               ORDER BY wl.id DESC""", (work_date, object_id, worker_id, worker_id, worker_id, worker_id, worker_id)) as cur:
            other_rows = await cur.fetchall()
        async with db.execute("SELECT daily_rate FROM workers WHERE id=?", (worker_id,)) as cur:
            rate_row = await cur.fetchone()
        current_rate = int(rate_row[0] or 0) if rate_row else 0
        if same:
            await db.execute("UPDATE work_logs SET days=?, daily_rate=COALESCE(daily_rate,?) WHERE id=?",
                             (days_val,current_rate,same["id"]))
        else:
            await db.execute("INSERT INTO work_logs (object_id, worker_id, work_date, days, daily_rate, overtime_hours) VALUES (?, ?, ?, ?, ?, 0)",
                             (object_id, worker_id, work_date, days_val,current_rate))
        await audit_log(db, update, context, object_id, "Рабочий день",
                        f"Работник {context.user_data['day_worker_name']}; дата {work_date}; {days_val:g} дня")
        await db.commit()
    await notify_worker(worker_id, f"📅 Вам отмечен рабочий день\nБригада: <b>{escape(await get_brigade_name(brigade_id))}</b>\nДата: {work_date}\nДней: {days_val:g}", context)
    if other_rows:
        details = "\n".join(f"• {escape(r['brigade_name'])}: {float(r['days']):g} дн." for r in other_rows)
        await message.reply_text("⚠️ Внимание: этот работник уже отмечен в другой бригаде в тот же день:\n" + details + "\nНовая отметка сохранена.")
    context.user_data.setdefault("day_saved_names", []).append(f"{context.user_data['day_worker_name']}: {days_val:g} дн.")
    return await continue_day_queue(message, context)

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
                    """INSERT INTO work_logs (object_id, worker_id, work_date, days, daily_rate, overtime_hours)
                       VALUES (?, ?, ?, 0, ?, ?)
                       ON CONFLICT(object_id, worker_id, work_date)
                       DO UPDATE SET overtime_hours=excluded.overtime_hours,
                                     daily_rate=COALESCE(work_logs.daily_rate,excluded.daily_rate)""",
                    (object_id, w["id"], work_date, int(w.get("daily_rate") or 0), overtime.get(w["id"], 0))
                )
                await audit_log(db, update, context, object_id, "Сверхурочные", f"Работник {w['name']}; дата {work_date}; {overtime.get(w['id'], 0):g} ч")
            await db.commit()
        for w in selected_workers:
            await notify_worker(w["id"], f"⏱ Вам добавлены сверхурочные: {overtime.get(w['id'], 0):g} ч за {work_date}.", context)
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
    context.user_data["advance_candidates"] = [{"id": int(w["id"]), "name": w["name"]} for w in workers]
    context.user_data["advance_selected"] = []
    await advance_show_selection(update, context)
    return ADV_WORKER


async def advance_show_selection(update, context):
    candidates = context.user_data.get("advance_candidates", [])
    selected = set(context.user_data.get("advance_selected", []))
    rows = []
    for w in candidates:
        mark = "☑️" if w["id"] in selected else "⬜"
        rows.append([InlineKeyboardButton(f"{mark} {w['name']}", callback_data=f"advsel_{w['id']}")])
    rows.append([InlineKeyboardButton("👥 Выбрать всех", callback_data="advsel_all"),
                 InlineKeyboardButton("Снять выбор", callback_data="advsel_none")])
    rows.append([InlineKeyboardButton(f"➡️ Начать ({len(selected)})", callback_data="advsel_start")])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="advsel_cancel")])
    msg = (f"{brigade_label(update.effective_user.id, context)}\n\n"
           "Сначала выберите работников, с которыми будете работать. "
           "Затем бот последовательно предложит для каждого аванс или полный расчёт.")
    markup = InlineKeyboardMarkup(rows)
    if getattr(update, "callback_query", None):
        await update.callback_query.edit_message_text(msg, parse_mode="HTML", reply_markup=markup)
    else:
        await update.message.reply_text(msg, parse_mode="HTML", reply_markup=markup)


async def advance_show_current(update, context):
    ids = context.user_data.get("advance_queue", [])
    idx = int(context.user_data.get("advance_index", 0))
    if idx >= len(ids):
        names = context.user_data.get("advance_done_names", [])
        await update.effective_message.reply_text(
            "✅ Обработка выбранных работников завершена." + ("\n" + "\n".join(names) if names else ""),
            reply_markup=main_keyboard(update.effective_user.id))
        keep = context.user_data.get("active_brigade_id")
        clear_temp_data(context)
        if keep: context.user_data["active_brigade_id"] = keep
        return ConversationHandler.END
    wid = ids[idx]
    worker = next((w for w in context.user_data.get("advance_candidates", []) if w["id"] == wid), None)
    if not worker:
        context.user_data["advance_index"] = idx + 1
        return await advance_show_current(update, context)
    context.user_data["current_advance_worker_id"] = wid
    context.user_data["current_advance_worker_name"] = worker["name"]
    text = (f"Работник {idx+1} из {len(ids)}: <b>{escape(worker['name'])}</b>\n"
            "Выберите действие:")
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 Добавить / изменить аванс", callback_data="advact_advance")],
        [InlineKeyboardButton("✅ Полный расчёт", callback_data="advact_full")],
        [InlineKeyboardButton("⏭ Пропустить", callback_data="advact_skip")],
        [InlineKeyboardButton("Завершить список", callback_data="advact_done")],
    ])
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=markup)
    return ADV_WORKER


async def advance_selection_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data
    selected = set(context.user_data.get("advance_selected", []))
    candidates = context.user_data.get("advance_candidates", [])
    if data == "advsel_cancel":
        await q.edit_message_text("Операция отменена.")
        return ConversationHandler.END
    if data == "advsel_all":
        selected = {w["id"] for w in candidates}
    elif data == "advsel_none":
        selected.clear()
    elif data == "advsel_start":
        if not selected:
            await q.answer("Сначала выберите хотя бы одного работника.", show_alert=True)
            return ADV_WORKER
        context.user_data["advance_queue"] = [w["id"] for w in candidates if w["id"] in selected]
        context.user_data["advance_index"] = 0
        context.user_data["advance_done_names"] = []
        await q.edit_message_text("Список работников зафиксирован. Начинаем по очереди.")
        return await advance_show_current(update, context)
    else:
        try: wid = int(data.split("_", 1)[1])
        except (ValueError, IndexError): return ADV_WORKER
        if wid in selected: selected.remove(wid)
        else: selected.add(wid)
    context.user_data["advance_selected"] = list(selected)
    await advance_show_selection(update, context)
    return ADV_WORKER


async def advance_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action = q.data.split("_", 1)[1]
    if action == "done":
        context.user_data["advance_index"] = len(context.user_data.get("advance_queue", []))
        return await advance_show_current(update, context)
    if action == "skip":
        context.user_data["advance_done_names"].append(f"⏭ {context.user_data.get('current_advance_worker_name', '')}: пропущен")
        context.user_data["advance_index"] += 1
        await q.edit_message_text("Работник пропущен.")
        return await advance_show_current(update, context)
    wid = context.user_data.get("current_advance_worker_id")
    if not wid:
        await q.edit_message_text("Не удалось определить работника. Начните заново.")
        return ConversationHandler.END
    if action == "advance":
        context.user_data["worker_ids"] = [wid]
        context.user_data["worker_names"] = [context.user_data.get("current_advance_worker_name", "")]
        await q.message.reply_text(
            f"Введите сумму аванса для {escape(context.user_data['current_advance_worker_name'])}:\n"
            "➕ Положительное число — добавить аванс\n➖ Отрицательное — уменьшить аванс / отметить возврат.",
            parse_mode="HTML", reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
        return ADV_AMOUNT
    if action == "full":
        return await advance_full_settlement(update, context, wid)
    return ADV_WORKER


async def advance_full_settlement(update: Update, context: ContextTypes.DEFAULT_TYPE, worker_id=None):
    query = update.callback_query
    wid = worker_id or int(query.data.split("_", 1)[1])
    oid = int(context.user_data.get("object_id", 0))
    async with aiosqlite.connect(DB_PATH) as db:
        info = await calculate_worker_object_balance(db, wid, oid)
    if not info:
        await query.message.reply_text("Не удалось найти работника или выбранный объект.")
        return ADV_WORKER
    if info['balance'] <= 0:
        await query.message.reply_text(f"У {escape(info['worker_name'])} нет положительного остатка. Текущий остаток: {info['balance']:,} ₩", parse_mode="HTML")
        context.user_data["advance_index"] += 1
        return await advance_show_current(update, context)
    context.user_data['full_settlement_worker_id'] = wid
    context.user_data['full_settlement_amount'] = int(info['balance'])
    await query.message.reply_text(
        f"<b>Подтвердить полный расчёт?</b>\nРаботник: {escape(info['worker_name'])}\nОбъект: {escape(info['object_name'])}\n"
        f"Дни: {info['days']:g}\nНачислено: {info['earned']:,} ₩\nАвансы/выплаты: {info['advances']:,} ₩\n"
        f"<b>К выплате сейчас: {info['balance']:,} ₩</b>", parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Подтвердить полный расчёт", callback_data="advfull_confirm")],
            [InlineKeyboardButton("❌ Отмена", callback_data="advfull_cancel")]]))
    return ADV_WORKER


async def advance_full_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "advfull_cancel":
        context.user_data.pop('full_settlement_worker_id', None)
        context.user_data.pop('full_settlement_amount', None)
        await q.edit_message_text("Полный расчёт отменён. Можно выбрать другое действие для этого работника.")
        return await advance_show_current(update, context)
    wid = context.user_data.get('full_settlement_worker_id')
    oid = context.user_data.get('object_id')
    if not wid or not oid:
        await q.edit_message_text("Данные расчёта устарели. Начните операцию заново.")
        return ConversationHandler.END
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        info = await calculate_worker_object_balance(db, int(wid), int(oid))
        if not info or info['balance'] <= 0:
            await db.rollback()
            await q.edit_message_text("Остаток уже изменился. Работник не рассчитан.")
            context.user_data["advance_index"] += 1
            return await advance_show_current(update, context)
        amount = int(info['balance'])
        now = korea_timestamp()
        await db.execute("INSERT INTO advances(object_id,worker_id,amount,note,created_at) VALUES(?,?,?,?,?)",
                         (oid, wid, amount, "Полный расчёт по объекту", now))
        await db.execute("INSERT OR REPLACE INTO worker_settlements(object_id,worker_id,amount,settled_at,settled_by) VALUES(?,?,?,?,?)",
                         (oid, wid, amount, now, int(q.from_user.id)))
        await audit_log(db, update, context, oid, "Полный расчёт работника", f"{info['worker_name']}; выплачено {amount:,} ₩; объект {info['object_name']}")
        await db.commit()
    await notify_worker(int(wid), f"✅ <b>Полный расчёт произведён</b>\nОбъект: <b>{escape(info['object_name'])}</b>\nВыплачено: <b>{amount:,} ₩</b>\nРасчёт по этому объекту закрыт.", context)
    await q.edit_message_text(f"✅ Полный расчёт: {escape(info['worker_name'])} — {amount:,} ₩. Переходим к следующему.", parse_mode="HTML")
    context.user_data.setdefault("advance_done_names", []).append(f"✅ {info['worker_name']}: {amount:,} ₩ — полный расчёт")
    context.user_data.pop('full_settlement_worker_id', None)
    context.user_data.pop('full_settlement_amount', None)
    context.user_data["advance_index"] += 1
    return await advance_show_current(update, context)


async def advance_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Совместимость со старыми callback; новые кнопки используют advsel_/advact_.
    return await advance_selection_callback(update, context)


async def advance_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        context.user_data.pop("amount", None)
        return await advance_show_current(update, context)
    try:
        amount = int(update.message.text.replace(" ", "").replace(",", ""))
        if amount == 0: raise ValueError
    except ValueError:
        await update.message.reply_text("Введите ненулевую сумму: положительную или отрицательную.")
        return ADV_AMOUNT
    context.user_data["amount"] = amount
    await update.message.reply_text("Комментарий (или нажмите «Нет»):", reply_markup=ReplyKeyboardMarkup(
        [[KeyboardButton("Нет")], [KeyboardButton("❌ Отмена")]], resize_keyboard=True))
    return ADV_NOTE


async def recent_financial_duplicate(db, table: str, object_id: int, amount: int,
                                     worker_id: int | None = None, category: str | None = None) -> bool:
    """Проверяет совпадающую запись за последние 45 секунд; таблица выбирается только из фиксированного списка."""
    allowed = {"advances", "expenses", "receipts"}
    if table not in allowed:
        return False
    cutoff = (korea_now() - timedelta(seconds=45)).isoformat(timespec="seconds")
    if table == "advances":
        sql = "SELECT 1 FROM advances WHERE object_id=? AND worker_id=? AND amount=? AND created_at>=? LIMIT 1"
        args = (object_id, worker_id, amount, cutoff)
    elif table == "expenses":
        sql = "SELECT 1 FROM expenses WHERE object_id=? AND category=? AND amount=? AND created_at>=? LIMIT 1"
        args = (object_id, category, amount, cutoff)
    else:
        sql = "SELECT 1 FROM receipts WHERE object_id=? AND amount=? AND created_at>=? LIMIT 1"
        args = (object_id, amount, cutoff)
    async with db.execute(sql,args) as cur:
        return await cur.fetchone() is not None


async def advance_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        context.user_data.pop("amount", None)
        context.user_data.pop("advance_confirmed", None)
        context.user_data.pop("pending_advance_note", None)
        return await advance_show_current(update, context)
    confirmed = bool(context.user_data.get("advance_confirmed"))
    if confirmed:
        if update.message.text.strip().upper() != "ПОДТВЕРЖДАЮ":
            await update.message.reply_text("Введите ПОДТВЕРЖДАЮ для продолжения или нажмите «❌ Отмена».")
            return ADV_NOTE
        note = context.user_data.pop("pending_advance_note", "")
        context.user_data.pop("advance_confirmed", None)
    else:
        note = "" if update.message.text.strip() in ("Нет", "-", "нет") else update.message.text.strip()
    wid = context.user_data.get("current_advance_worker_id")
    worker_name = context.user_data.get("current_advance_worker_name", str(wid))
    amount = int(context.user_data["amount"])
    oid = int(context.user_data["object_id"])
    async with aiosqlite.connect(DB_PATH) as db:
        current_info = await calculate_worker_object_balance(db, int(wid), oid)
        over_balance = bool(current_info and amount > 0 and amount > int(current_info["balance"]))
        duplicate = await recent_financial_duplicate(db,"advances",oid,amount,worker_id=int(wid))
        needs_confirm = (abs(amount) >= 1_000_000 or over_balance or duplicate)
        if needs_confirm and not confirmed:
            context.user_data["pending_advance_note"] = note
            context.user_data["advance_confirmed"] = True
            warnings = []
            if abs(amount) >= 1_000_000: warnings.append("сумма составляет не менее 1 000 000 ₩")
            if over_balance: warnings.append(f"сумма превышает текущий остаток {int(current_info['balance']):,} ₩")
            if duplicate: warnings.append("похожа на недавно внесённый аванс")
            await update.message.reply_text(
                "⚠️ Проверьте операцию: " + "; ".join(warnings) + ".\n"
                f"Работник: {escape(str(worker_name))}\nСумма: {amount:+,} ₩\n"
                "Для подтверждения отправьте ПОДТВЕРЖДАЮ. Для отмены нажмите «❌ Отмена».",
                parse_mode="HTML", reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
            return ADV_NOTE
        await db.execute("INSERT INTO advances (object_id, worker_id, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
                         (oid, wid, amount, note, korea_timestamp()))
        await audit_log(db, update, context, oid, "Аванс",
                        f"Работник {worker_name}; сумма {amount:+,} ₩; {note or 'без комментария'}")
        await db.commit()
    brigade_name = await get_brigade_name(get_user_brigade_id(update.effective_user.id, context))
    await notify_worker(wid, f"💰 Изменение аванса\nБригада: <b>{escape(brigade_name)}</b>\nСумма: {amount:+,} ₩\nКомментарий: {escape(note or 'без комментария')}", context)
    context.user_data.setdefault("advance_done_names", []).append(f"💰 {worker_name}: {amount:+,} ₩ — аванс")
    context.user_data.pop("amount", None)
    context.user_data.pop("pending_advance_note", None)
    context.user_data.pop("advance_confirmed", None)
    context.user_data["advance_index"] += 1
    await update.message.reply_text(f"✅ Аванс записан для {worker_name}.")
    return await advance_show_current(update, context)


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
    await update.message.reply_text(f"{brigade_label(update.effective_user.id, context)}\n\nВыберите категорию расхода:", parse_mode="HTML", reply_markup=kb)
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
        context.user_data.pop("expense_confirmed", None)
        context.user_data.pop("pending_expense_desc", None)
        return await cancel(update, context)
    confirmed = bool(context.user_data.get("expense_confirmed"))
    if confirmed:
        if update.message.text.strip().upper() != "ПОДТВЕРЖДАЮ":
            await update.message.reply_text("Введите ПОДТВЕРЖДАЮ для проведения расхода или нажмите «❌ Отмена».")
            return EXP_DESC
        desc = context.user_data.pop("pending_expense_desc", "")
        context.user_data.pop("expense_confirmed", None)
    else:
        desc = "" if update.message.text.strip() in ("Нет", "-", "нет") else update.message.text.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        duplicate = await recent_financial_duplicate(db,"expenses",int(context.user_data["object_id"]),int(context.user_data["amount"]),category=context.user_data["category"])
    if not confirmed and (int(context.user_data["amount"]) >= 1_000_000 or duplicate):
        context.user_data["pending_expense_desc"] = desc
        context.user_data["expense_confirmed"] = True
        why = "сумма не менее 1 000 000 ₩" if int(context.user_data["amount"]) >= 1_000_000 else "похожа на недавно внесённый расход"
        await update.message.reply_text(f"⚠️ Проверьте расход: {why}. Сумма {int(context.user_data['amount']):,} ₩. Для подтверждения отправьте ПОДТВЕРЖДАЮ, для отмены нажмите «❌ Отмена».",
                                        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
        return EXP_DESC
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
        [InlineKeyboardButton("🔄 Изменить роль", callback_data="usr_roles_list")],
    ])
    await update.message.reply_text(f"Управление доступом · <b>{bname}</b>", reply_markup=kb, parse_mode="HTML")


async def users_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not can_manage_users(uid, context):
        await q.answer("Нет доступа", show_alert=True)
        return
    await q.answer()
    if q.data in ("usr_list", "usr_roles_list"):
        bid = get_user_brigade_id(uid, context)
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT user_id, role, is_active, display_name FROM ("
                " SELECT ua.user_id AS user_id, ua.role AS role, MAX(ua.is_active) AS is_active, "
                "        COALESCE(up.display_name, CAST(ua.user_id AS TEXT)) AS display_name "
                " FROM user_access ua LEFT JOIN user_profiles up ON up.user_id=ua.user_id "
                " GROUP BY ua.user_id, ua.role, up.display_name "
                " UNION ALL "
                " SELECT w.telegram_id AS user_id, 'worker' AS role, MAX(w.is_active) AS is_active, "
                "        COALESCE(up.display_name, MIN(w.name)) AS display_name "
                " FROM workers w LEFT JOIN user_profiles up ON up.user_id=w.telegram_id "
                " WHERE w.telegram_id IS NOT NULL "
                " GROUP BY w.telegram_id, up.display_name "
                ") ORDER BY is_active DESC, user_id"
            ) as cur:
                rows = await cur.fetchall()
        if not rows:
            await q.message.reply_text("В этой бригаде пока нет добавленных пользователей.")
            return
        # Один пользователь может иметь и карточку работника, и права бригадира.
        # Показываем его один раз, выбирая manager как текущую роль.
        grouped = {}
        for row in rows:
            tid = int(row["user_id"])
            old = grouped.get(tid)
            priority = {"manager": 3, "worker": 2, "user": 1}
            if old is None or priority.get(row["role"], 0) > priority.get(old["role"], 0):
                grouped[tid] = dict(row)
            else:
                grouped[tid]["is_active"] = max(int(grouped[tid]["is_active"]), int(row["is_active"]))
        buttons = []
        lines = ["<b>Пользователи:</b>"]
        for target_id, row in grouped.items():
            role_name = "Бригадир" if row["role"] == "manager" else ("Работник" if row["role"] == "worker" else "Пользователь")
            status = "✅" if row["is_active"] else "⛔"
            display_name = row["display_name"] or "Имя не указано"
            lines.append(f"{status} <b>{escape(display_name)}</b> — <code>{target_id}</code> — {role_name}")
            buttons.append([InlineKeyboardButton(f"✏️ Имя: {display_name[:30]}", callback_data=f"usr_name_{target_id}")])
            buttons.append([InlineKeyboardButton(f"🔄 Изменить роль: {display_name[:24]}", callback_data=f"usr_change_role_{target_id}")])
            if row["is_active"]:
                buttons.append([InlineKeyboardButton(f"⛔ Отключить {display_name[:20]}", callback_data=f"usr_off_{target_id}")])
            else:
                buttons.append([InlineKeyboardButton(f"✅ Вернуть {display_name[:20]}", callback_data=f"usr_on_{target_id}")])
        await q.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
        return
    if q.data.startswith("usr_change_role_"):
        try:
            target_id = int(q.data.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("Не удалось определить пользователя.")
            return
        if target_id in SUPER_ADMIN_IDS:
            await q.message.reply_text("Роль главного администратора здесь изменить нельзя.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT 1 FROM user_access WHERE user_id=? AND role='manager' LIMIT 1", (target_id,)) as cur:
                is_manager_now = await cur.fetchone() is not None
            async with db.execute("SELECT 1 FROM workers WHERE telegram_id=? AND is_active=1 LIMIT 1", (target_id,)) as cur:
                has_worker_card = await cur.fetchone() is not None
            async with db.execute("SELECT display_name FROM user_profiles WHERE user_id=?", (target_id,)) as cur:
                name_row = await cur.fetchone()
        display_name = name_row[0] if name_row and name_row[0] else str(target_id)
        if is_manager_now:
            if not has_worker_card:
                await q.message.reply_text(
                    f"У пользователя <b>{escape(display_name)}</b> нет активной карточки работника.\n"
                    "Нельзя снять роль бригадира, пока не будет привязана карточка работника.",
                    parse_mode="HTML"
                )
                return
            target_role = "worker"
            question = "Бригадир → Работник"
            detail = "Права бригадира будут сняты во всех бригадах. Карточка работника и история сохранятся."
        else:
            if not has_worker_card:
                await q.message.reply_text(
                    f"У пользователя <b>{escape(display_name)}</b> нет активной карточки работника.\n"
                    "Сначала привяжите Telegram ID к работнику через «Добавить пользователя».",
                    parse_mode="HTML"
                )
                return
            target_role = "manager"
            question = "Работник → Бригадир"
            detail = "Права бригадира будут выданы во всех бригадах. Карточка работника и история сохранятся."
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Подтвердить", callback_data=f"usr_role_set_{target_role}_{target_id}")],
            [InlineKeyboardButton("❌ Отмена", callback_data="usr_role_cancel")],
        ])
        await q.message.reply_text(
            f"Изменить роль пользователя <b>{escape(display_name)}</b> (<code>{target_id}</code>)?\n"
            f"<b>{question}</b>\n{detail}",
            reply_markup=kb, parse_mode="HTML"
        )
        return
    if q.data == "usr_role_cancel":
        await q.message.reply_text("Изменение роли отменено.")
        return
    if q.data.startswith("usr_role_set_"):
        parts = q.data.split("_")
        if len(parts) != 5 or parts[3] not in ("manager", "worker"):
            await q.message.reply_text("Некорректная команда изменения роли.")
            return
        target_role = parts[3]
        try:
            target_id = int(parts[4])
        except ValueError:
            await q.message.reply_text("Не удалось определить пользователя.")
            return
        if target_id in SUPER_ADMIN_IDS:
            await q.message.reply_text("Роль главного администратора изменить нельзя.")
            return
        bid = get_user_brigade_id(uid, context)
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT 1 FROM workers WHERE telegram_id=? AND is_active=1 LIMIT 1", (target_id,)) as cur:
                has_worker_card = await cur.fetchone() is not None
            if not has_worker_card:
                await q.message.reply_text("Активная карточка работника не найдена. Роль не изменена.")
                return
            if target_role == "manager":
                async with db.execute("SELECT id FROM brigades") as cur:
                    brigade_ids = [int(r[0]) for r in await cur.fetchall()]
                for target_bid in brigade_ids:
                    await db.execute(
                        "INSERT INTO user_access(user_id,brigade_id,role,is_active,added_by,created_at) VALUES(?,?,'manager',1,?,?) "
                        "ON CONFLICT(user_id,brigade_id) DO UPDATE SET role='manager',is_active=1,added_by=excluded.added_by",
                        (target_id, target_bid, uid, korea_timestamp())
                    )
                action = "Повышение до бригадира"
                details = f"Пользователь {target_id} повышен до бригадира; карточка работника сохранена"
                USER_ACCESS_CACHE.setdefault(target_id, {"brigades": {}})["brigades"] = {
                    int(x): {"role": "manager", "is_active": True} for x in brigade_ids
                }
                result_text = "Пользователь назначен бригадиром во всех бригадах. Карточка работника и история сохранены."
            else:
                await db.execute("DELETE FROM user_access WHERE user_id=? AND role='manager'", (target_id,))
                async with db.execute("SELECT brigade_id,role,is_active FROM user_access WHERE user_id=?", (target_id,)) as cur:
                    remaining = await cur.fetchall()
                USER_ACCESS_CACHE[target_id] = {"brigades": {
                    int(r[0]): {"role": r[1], "is_active": bool(r[2])} for r in remaining
                }}
                action = "Возврат к роли работника"
                details = f"С пользователя {target_id} сняты права бригадира; карточка работника сохранена"
                result_text = "Права бригадира сняты. Пользователь снова имеет доступ только к личной статистике работника."
            await db.execute(
                "INSERT INTO audit_logs(brigade_id,object_id,user_id,user_name,action,details,created_at) VALUES(?,NULL,?,?,?, ?,?)",
                (bid, uid, q.from_user.full_name, action, details, korea_timestamp())
            )
            await db.commit()
        await q.message.reply_text(result_text)
        return
    if q.data.startswith("usr_name_"):
        try:
            target_id = int(q.data.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("Не удалось определить пользователя.")
            return
        context.user_data["pending_user_name_id"] = target_id
        context.user_data["awaiting_user_access_name"] = True
        await q.message.reply_text(
            f"Введите понятное имя для пользователя с Telegram ID <code>{target_id}</code>.",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
        )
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
            async with db.execute("SELECT DISTINCT role FROM user_access WHERE user_id=?", (target_id,)) as cur:
                target_roles = [r[0] for r in await cur.fetchall()]
            async with db.execute("SELECT 1 FROM workers WHERE telegram_id=? LIMIT 1", (target_id,)) as cur:
                linked_worker = await cur.fetchone()
            if "manager" in target_roles:
                await db.execute("UPDATE user_access SET is_active=? WHERE user_id=?", (1 if enable else 0, target_id))
            elif linked_worker:
                # Для работника доступ включается/отключается сразу во всех бригадах.
                await db.execute("UPDATE workers SET is_active=? WHERE telegram_id=?", (1 if enable else 0, target_id))
            else:
                await db.execute("UPDATE user_access SET is_active=? WHERE user_id=? AND brigade_id=?", (1 if enable else 0, target_id, bid))
            await db.commit()
        if target_id in USER_ACCESS_CACHE:
            for cached_bid, access_item in USER_ACCESS_CACHE[target_id].setdefault("brigades", {}).items():
                if "manager" in target_roles or int(cached_bid) == int(bid):
                    access_item["is_active"] = enable
        await q.message.reply_text("Доступ восстановлен." if enable else "Доступ отключён.")
        return
    if q.data.startswith("usr_role_"):
        role = q.data.rsplit("_", 1)[1]
        target_id = context.user_data.get("pending_user_access_id")
        bid = context.user_data.get("user_access_add_brigade")
        if not target_id or not bid or role not in ("manager", "user"):
            await q.message.reply_text("Не удалось завершить добавление. Начните заново через «Пользователи».")
            return
        # Только главный администратор назначает бригадиров; работники привязываются через карточку работника.
        if role == "manager" and not is_super(uid):
            await q.message.reply_text("Назначать бригадиров может только главный администратор.")
            return
        if target_id in SUPER_ADMIN_IDS:
            await q.message.reply_text("Главного администратора нельзя добавить как обычного пользователя.")
            return
        display_name = (context.user_data.get("pending_user_access_name") or "").strip()
        if not display_name:
            await q.message.reply_text("Имя пользователя не указано. Начните добавление заново.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO user_profiles(user_id,display_name,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, updated_at=excluded.updated_at",
                (target_id, display_name, korea_timestamp())
            )
            async with db.execute("SELECT role FROM user_access WHERE user_id=? AND brigade_id=?", (target_id, bid)) as cur:
                existing_access = await cur.fetchone()
            if existing_access and not is_super(uid) and existing_access[0] == "manager":
                await q.message.reply_text("Изменять доступ другого бригадира может только главный администратор.")
                return
            if role == "manager":
                async with db.execute("SELECT id FROM brigades") as cur:
                    target_brigades = [int(r[0]) for r in await cur.fetchall()]
            else:
                target_brigades = [int(bid)]
            for target_bid in target_brigades:
                await db.execute(
                    "INSERT INTO user_access (user_id, brigade_id, role, is_active, added_by, created_at) "
                    "VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT(user_id, brigade_id) DO UPDATE SET "
                    "role=excluded.role, is_active=1, added_by=excluded.added_by",
                    (target_id, target_bid, role, uid, korea_timestamp())
                )
            await db.commit()
        USER_ACCESS_CACHE.setdefault(target_id, {"brigades": {}}).setdefault("brigades", {})
        for target_bid in target_brigades:
            USER_ACCESS_CACHE[target_id]["brigades"][int(target_bid)] = {"role": role, "is_active": True}
        context.user_data.pop("pending_user_access_id", None)
        context.user_data.pop("pending_user_access_name", None)
        context.user_data.pop("awaiting_user_access_id", None)
        context.user_data.pop("awaiting_user_access_name", None)
        context.user_data.pop("user_access_add_brigade", None)
        role_label = "Бригадир" if role == "manager" else "Пользователь"
        await q.message.reply_text(
            f"✅ Пользователь <b>{escape(display_name)}</b> (<code>{target_id}</code>) добавлен.\nРоль: <b>{role_label}</b>",
            parse_mode="HTML", reply_markup=main_keyboard(uid)
        )


async def users_id_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Изменение отображаемого имени уже добавленного пользователя."""
    text_value = (update.message.text or "").strip()
    uid = update.effective_user.id
    if not context.user_data.get("awaiting_user_access_name"):
        return
    if text_value == "❌ Отмена":
        context.user_data.pop("awaiting_user_access_name", None)
        context.user_data.pop("pending_user_name_id", None)
        await update.message.reply_text("Изменение имени отменено.", reply_markup=main_keyboard(uid))
        return
    display_name = text_value
    if not display_name or len(display_name) > 60:
        await update.message.reply_text("Введите имя длиной от 1 до 60 символов.")
        return
    edit_target = context.user_data.pop("pending_user_name_id", None)
    if edit_target is None:
        context.user_data.pop("awaiting_user_access_name", None)
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO user_profiles(user_id,display_name,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, updated_at=excluded.updated_at",
            (int(edit_target), display_name, korea_timestamp())
        )
        await db.commit()
    context.user_data.pop("awaiting_user_access_name", None)
    await update.message.reply_text(
        f"Имя пользователя <b>{escape(display_name)}</b> сохранено.",
        parse_mode="HTML", reply_markup=main_keyboard(uid)
    )


async def users_add_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Начинает добавление Telegram ID и его привязку к работнику/бригадиру."""
    q = update.callback_query
    if not is_super(q.from_user.id):
        await q.answer("Добавлять пользователей может только главный администратор", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    for key in list(context.user_data.keys()):
        if key.startswith("uaccess_") or key in ("pending_user_access_id", "pending_user_access_name"):
            context.user_data.pop(key, None)
    await q.message.reply_text(
        "Введите Telegram ID. После этого можно будет выбрать работника из списка "
        "или создать новую карточку прямо здесь.\n\nДля отмены нажмите «❌ Отмена».",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return UACCESS_ID


async def users_add_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Добавление отменено")
    for key in list(context.user_data.keys()):
        if key.startswith("uaccess_") or key in ("pending_user_access_id", "pending_user_access_name"):
            context.user_data.pop(key, None)
    try:
        await q.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await q.message.reply_text("Добавление пользователя отменено.", reply_markup=main_keyboard(q.from_user.id))
    return ConversationHandler.END


async def users_add_id_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    if raw == "❌ Отмена":
        return await cancel(update, context)
    try:
        target_id = int(raw)
        if target_id <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Нужен числовой Telegram ID. Попробуйте ещё раз или нажмите «❌ Отмена».")
        return UACCESS_ID
    if target_id in SUPER_ADMIN_IDS:
        await update.message.reply_text("Этот ID уже является главным администратором. Введите другой ID.")
        return UACCESS_ID
    # Не допускаем привязку одного аккаунта к двум разным карточкам работников.
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT DISTINCT name FROM workers WHERE telegram_id=? AND is_active=1", (target_id,)) as cur:
            linked = [r[0] for r in await cur.fetchall()]
        async with db.execute("SELECT 1 FROM user_access WHERE user_id=? AND role='manager' LIMIT 1", (target_id,)) as cur:
            is_manager = await cur.fetchone()
    if linked:
        await update.message.reply_text(f"Этот ID уже привязан к работнику: {', '.join(linked)}. Сначала проверьте список пользователей.")
        return UACCESS_ID
    if is_manager:
        await update.message.reply_text("Этот ID уже имеет права бригадира.")
        return UACCESS_ID
    context.user_data["uaccess_target_id"] = target_id
    bid = get_user_brigade_id(update.effective_user.id, context)
    workers = await get_workers(bid, active_only=True)
    buttons = [[InlineKeyboardButton(f"{w['name']} · {w['daily_rate']:,} ₩", callback_data=f"usrbind_{w['id']}")] for w in workers]
    buttons.append([InlineKeyboardButton("➕ Создать работника и привязать ID", callback_data="usrnew")])
    buttons.append([InlineKeyboardButton("🛠 Добавить как бригадира", callback_data="usrmanager")])
    buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="usradd_cancel")])
    await update.message.reply_text(
        f"Telegram ID: <code>{target_id}</code>\n\n"
        "Кого привязать к этому ID? Выберите существующего работника, создайте новую карточку "
        "или назначьте бригадиром.",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons)
    )
    return UACCESS_SELECT


async def users_add_select_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not is_super(q.from_user.id):
        await q.answer("Нет доступа", show_alert=True)
        return ConversationHandler.END
    try:
        wid = int(q.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await q.message.reply_text("Не удалось определить работника.")
        return UACCESS_SELECT
    target_id = context.user_data.get("uaccess_target_id")
    if not target_id:
        await q.message.reply_text("Сессия добавления устарела. Начните заново.")
        return ConversationHandler.END
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT name FROM workers WHERE id=? AND is_active=1", (wid,)) as cur:
            row = await cur.fetchone()
        if not row:
            await q.message.reply_text("Работник не найден или уже отключён.")
            return UACCESS_SELECT
        worker_name = row[0]
        async with db.execute("SELECT DISTINCT name FROM workers WHERE telegram_id=? AND is_active=1", (target_id,)) as cur:
            linked_names = [r[0] for r in await cur.fetchall()]
        if linked_names and worker_name not in linked_names:
            await q.message.reply_text(f"Этот ID уже привязан к другому работнику: {', '.join(linked_names)}.")
            return UACCESS_SELECT
        await db.execute("UPDATE workers SET telegram_id=? WHERE name=?", (target_id, worker_name))
        await db.execute(
            "INSERT INTO user_profiles(user_id,display_name,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, updated_at=excluded.updated_at",
            (target_id, worker_name, korea_timestamp())
        )
        await db.execute(
            "INSERT INTO audit_logs (brigade_id,object_id,user_id,user_name,action,details,created_at) "
            "VALUES (?,NULL,?,?, 'Привязка Telegram к работнику', ?, ?)",
            (get_user_brigade_id(q.from_user.id, context), q.from_user.id, q.from_user.full_name,
             f"Работнику {worker_name} привязан Telegram ID {target_id}", korea_timestamp())
        )
        await db.commit()
    try:
        await context.bot.send_message(target_id, f"Вас привязали к карточке работника «{worker_name}». Напишите /start, чтобы открыть личную статистику и получать уведомления.")
        delivery = "Сообщение отправлено."
    except Exception:
        delivery = "Попросите работника первым написать боту /start — иначе Telegram не доставит уведомления."
    for key in list(context.user_data.keys()):
        if key.startswith("uaccess_"):
            context.user_data.pop(key, None)
    await q.message.reply_text(
        f"✅ ID <code>{target_id}</code> привязан к работнику <b>{escape(worker_name)}</b>.\n{delivery}",
        parse_mode="HTML", reply_markup=main_keyboard(q.from_user.id)
    )
    return ConversationHandler.END


async def users_add_new_worker_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.message.reply_text(
        "Введите имя нового работника. Карточка будет создана во всех бригадах, "
        "а указанный Telegram ID сразу привяжется к ней.\nДля отмены нажмите «❌ Отмена».",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return UACCESS_NEW_NAME


async def users_add_new_worker_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = (update.message.text or "").strip()
    if name == "❌ Отмена":
        return await cancel(update, context)
    if not name or len(name) > 60:
        await update.message.reply_text("Введите имя длиной от 1 до 60 символов.")
        return UACCESS_NEW_NAME
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM workers WHERE name=? AND is_active=1 LIMIT 1", (name,)) as cur:
            exists = await cur.fetchone()
    if exists:
        bid = get_user_brigade_id(update.effective_user.id, context)
        workers = await get_workers(bid, active_only=True)
        buttons = [[InlineKeyboardButton(f"{w['name']} · {w['daily_rate']:,} ₩", callback_data=f"usrbind_{w['id']}")] for w in workers]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="usradd_cancel")])
        await update.message.reply_text(
            "Работник с таким именем уже существует. Выберите его из списка, чтобы не создавать дубликат:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return UACCESS_SELECT
    context.user_data["uaccess_new_name"] = name
    await update.message.reply_text("Введите дневную ставку в вонах (целое число, например 170000):")
    return UACCESS_NEW_RATE


async def users_add_new_worker_rate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    if raw == "❌ Отмена":
        return await cancel(update, context)
    try:
        rate = int(raw.replace(",", "").replace(" ", ""))
        if rate < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите целое число 0 или больше.")
        return UACCESS_NEW_RATE
    context.user_data["uaccess_new_rate"] = rate
    await update.message.reply_text("Процент от прибыли (0, если не предусмотрен):")
    return UACCESS_NEW_PERCENT


async def users_add_new_worker_percent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    if raw == "❌ Отмена":
        return await cancel(update, context)
    try:
        pct = float(raw.replace(",", "."))
        if not 0 <= pct <= 100:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите число от 0 до 100.")
        return UACCESS_NEW_PERCENT
    target_id = context.user_data.get("uaccess_target_id")
    name = context.user_data.get("uaccess_new_name")
    rate = context.user_data.get("uaccess_new_rate")
    if not target_id or not name or rate is None:
        await update.message.reply_text("Данные добавления потеряны. Начните заново через раздел «Пользователи».")
        return ConversationHandler.END
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT DISTINCT name FROM workers WHERE telegram_id=? AND is_active=1", (target_id,)) as cur:
            linked = [r[0] for r in await cur.fetchall()]
        if linked:
            await update.message.reply_text(f"Этот ID уже привязан к работнику: {', '.join(linked)}.")
            return ConversationHandler.END
        async with db.execute("SELECT id FROM brigades ORDER BY id") as cur:
            brigade_ids = [int(r[0]) for r in await cur.fetchall()]
        for bid in brigade_ids:
            await db.execute(
                "INSERT INTO workers(brigade_id,name,daily_rate,percent,is_active,telegram_id) VALUES(?,?,?,?,1,?)",
                (bid, name, rate, pct, target_id)
            )
        await db.execute(
            "INSERT INTO user_profiles(user_id,display_name,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, updated_at=excluded.updated_at",
            (target_id, name, korea_timestamp())
        )
        await db.execute(
            "INSERT INTO audit_logs (brigade_id,object_id,user_id,user_name,action,details,created_at) "
            "VALUES (?,NULL,?,?, 'Добавление работника и привязка Telegram', ?, ?)",
            (get_user_brigade_id(update.effective_user.id, context), update.effective_user.id,
             update.effective_user.full_name, f"Работник {name}; ставка {rate}; доля {pct:g}%; Telegram ID {target_id}", korea_timestamp())
        )
        await db.commit()
    try:
        await context.bot.send_message(target_id, f"Вас добавили в систему учёта как работника «{name}». Напишите /start, чтобы открыть личную статистику и получать уведомления.")
        delivery = "Сообщение отправлено."
    except Exception:
        delivery = "Попросите работника первым написать боту /start, чтобы активировать личный кабинет и уведомления."
    for key in list(context.user_data.keys()):
        if key.startswith("uaccess_"):
            context.user_data.pop(key, None)
    await update.message.reply_text(
        f"✅ Работник <b>{escape(name)}</b> создан во всех бригадах.\nСтавка: {rate:,} ₩/день; доля: {pct:g}%.\nTelegram ID: <code>{target_id}</code>.\n{delivery}",
        parse_mode="HTML", reply_markup=main_keyboard(update.effective_user.id)
    )
    return ConversationHandler.END


async def users_add_manager_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.message.reply_text(
        "Введите имя или обозначение бригадира. Доступ будет предоставлен ко всем бригадам.",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True)
    )
    return UACCESS_MANAGER_NAME


async def users_add_manager_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = (update.message.text or "").strip()
    if name == "❌ Отмена":
        return await cancel(update, context)
    if not name or len(name) > 60:
        await update.message.reply_text("Введите имя длиной от 1 до 60 символов.")
        return UACCESS_MANAGER_NAME
    target_id = context.user_data.get("uaccess_target_id")
    if not target_id:
        await update.message.reply_text("ID не найден. Начните добавление заново.")
        return ConversationHandler.END
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM workers WHERE telegram_id=? AND is_active=1 LIMIT 1", (target_id,)) as cur:
            if await cur.fetchone():
                await update.message.reply_text("Этот ID уже привязан к карточке работника. Нельзя одновременно назначить его бригадиром.")
                return UACCESS_MANAGER_NAME
        await db.execute(
            "INSERT INTO user_profiles(user_id,display_name,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, updated_at=excluded.updated_at",
            (target_id, name, korea_timestamp())
        )
        async with db.execute("SELECT id FROM brigades") as cur:
            brigade_ids = [int(r[0]) for r in await cur.fetchall()]
        for bid in brigade_ids:
            await db.execute(
                "INSERT INTO user_access(user_id,brigade_id,role,is_active,added_by,created_at) VALUES(?,?,'manager',1,?,?) "
                "ON CONFLICT(user_id,brigade_id) DO UPDATE SET role='manager',is_active=1,added_by=excluded.added_by",
                (target_id, bid, update.effective_user.id, korea_timestamp())
            )
        await db.execute(
            "INSERT INTO audit_logs (brigade_id,object_id,user_id,user_name,action,details,created_at) VALUES (?,NULL,?,?, 'Добавление бригадира', ?, ?)",
            (get_user_brigade_id(update.effective_user.id, context), update.effective_user.id,
             update.effective_user.full_name, f"Бригадир {name}; Telegram ID {target_id}; доступ ко всем бригадам", korea_timestamp())
        )
        await db.commit()
    USER_ACCESS_CACHE.setdefault(int(target_id), {"brigades": {}})["brigades"] = {
        int(bid): {"role": "manager", "is_active": True} for bid in brigade_ids
    }
    try:
        await context.bot.send_message(target_id, f"Вам предоставлен доступ бригадира как «{name}». Напишите /start, чтобы открыть меню.")
        delivery = "Сообщение отправлено."
    except Exception:
        delivery = "Попросите бригадира первым написать боту /start."
    for key in list(context.user_data.keys()):
        if key.startswith("uaccess_"):
            context.user_data.pop(key, None)
    await update.message.reply_text(
        f"✅ Бригадир <b>{escape(name)}</b> добавлен во все бригады. ID: <code>{target_id}</code>.\n{delivery}",
        parse_mode="HTML", reply_markup=main_keyboard(update.effective_user.id)
    )
    return ConversationHandler.END


# ================== РАБОТНИКИ ==================
async def workers_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    workers = await get_workers(get_user_brigade_id(update.effective_user.id, context), active_only=False)
    text = f"{brigade_label(update.effective_user.id, context)}\n\n<b>Список работников:</b>\n\n"
    for w in workers:
        status = "✅" if w["is_active"] else "❌"
        pct = f" + {w['percent']}%" if w["percent"] else ""
        text += f"{status} <b>{w['name']}</b> — {w['daily_rate']:,} ₩/день{pct}\n"
    kb = None
    if is_super(update.effective_user.id):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить", callback_data="w_add")],
            [InlineKeyboardButton("✏️ Изменить ставку/%", callback_data="w_edit")],
            [InlineKeyboardButton("🔗 Привязать Telegram ID", callback_data="w_link")],
            [InlineKeyboardButton("↔️ Перенести Telegram ID", callback_data="w_move")],
            [InlineKeyboardButton("🗑 Удалить работника", callback_data="w_delete")],
        ])
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def start_add_worker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Добавление работников доступно только главному администратору."""
    query = update.callback_query
    if not is_super(query.from_user.id):
        await query.answer("Добавлять работников может только главный администратор", show_alert=True)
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
    if not is_super(query.from_user.id):
        await query.answer("Управлять списком работников может только главный администратор", show_alert=True)
        return
    await query.answer()
    if query.data == "w_move":
        await worker_move_tgid_callback(update, context)
        return
    if query.data == "w_link":
        brigade_id = get_user_brigade_id(update.effective_user.id, context)
        workers = await get_workers(brigade_id, active_only=True)
        buttons = [[InlineKeyboardButton(f"{w['name']} · ID {w['id']}", callback_data=f"wlink_{w['id']}")] for w in workers]
        await query.message.reply_text("Выберите работника для привязки Telegram:", reply_markup=InlineKeyboardMarkup(buttons))
        return
    if query.data == "w_edit":
        brigade_id = get_user_brigade_id(update.effective_user.id, context)
        workers = await get_workers(brigade_id, active_only=False)
        buttons = [[InlineKeyboardButton(f"{w['name']} · ID {w['id']}", callback_data=f"wedit_{w['id']}")] for w in workers]
        buttons.append([InlineKeyboardButton("👥 Изменить всем работникам", callback_data="wedit_all")])
        await query.message.reply_text("Выберите работника или измените ставку и процент сразу всем:", reply_markup=InlineKeyboardMarkup(buttons))
        return
    if query.data == "w_delete":
        workers = await get_workers(get_user_brigade_id(update.effective_user.id, context), active_only=True)
        if not workers:
            await query.message.reply_text("Нет активных работников.")
            return
        buttons = [[InlineKeyboardButton(f"🗑 {w['name']} · ID {w['id']}", callback_data=f"wdel_{w['id']}")] for w in workers]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="wdel_cancel")])
        await query.message.reply_text(
            "Кого удалить?\n(работник исчезнет из списка, история сохранится)",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return


async def worker_move_tgid_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_super(query.from_user.id):
        await query.answer("Переносить Telegram ID может только главный администратор", show_alert=True)
        return
    data = query.data
    # Callback w_move уже подтверждён в workers_callback; остальные — здесь.
    if data != "w_move":
        await query.answer()

    if data == "wmove_cancel":
        context.user_data.pop("move_tgid_source_id", None)
        context.user_data.pop("move_tgid_value", None)
        await query.message.reply_text("Перенос отменён.", reply_markup=main_keyboard(query.from_user.id))
        return

    if data == "w_move":
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT w.id,w.name,b.name,w.telegram_id,w.is_active FROM workers w JOIN brigades b ON b.id=w.brigade_id "
                "WHERE w.telegram_id IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM work_logs wl WHERE wl.worker_id=w.id) "
                "ORDER BY b.name,w.name,w.id"
            ) as cur:
                rows = await cur.fetchall()
        if not rows:
            await query.message.reply_text("Нет карточек с Telegram ID, у которых есть записи о рабочих днях.")
            return
        buttons = [[InlineKeyboardButton(
            f"{name} · {brigade} · ID {wid} · TG {tgid}" + ("" if is_active else " · неактивна"),
            callback_data=f"wmove_src_{wid}"
        )] for wid,name,brigade,tgid,is_active in rows]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="wmove_cancel")])
        await query.message.reply_text("Выберите карточку, С КОТОРОЙ нужно перенести Telegram ID:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("wmove_src_"):
        try:
            source_id = int(data.rsplit("_",1)[1])
        except ValueError:
            await query.message.reply_text("Некорректный ID карточки.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT w.name,b.name,w.telegram_id,w.is_active FROM workers w JOIN brigades b ON b.id=w.brigade_id "
                "WHERE w.id=? AND EXISTS (SELECT 1 FROM work_logs wl WHERE wl.worker_id=w.id)", (source_id,)
            ) as cur:
                source = await cur.fetchone()
            if not source or source[2] is None:
                await query.message.reply_text("У выбранной карточки больше нет Telegram ID. Начните заново.")
                return
            async with db.execute(
                "SELECT w.id,w.name,b.name FROM workers w JOIN brigades b ON b.id=w.brigade_id "
                "WHERE w.is_active=1 AND w.id<>? AND w.telegram_id IS NULL "
                "AND EXISTS (SELECT 1 FROM work_logs wl WHERE wl.worker_id=w.id) "
                "ORDER BY b.name,w.name,w.id",
                (source_id,)
            ) as cur:
                targets = await cur.fetchall()
        if not targets:
            await query.message.reply_text("Нет активных карточек без Telegram ID.")
            return
        context.user_data["move_tgid_source_id"] = source_id
        context.user_data["move_tgid_value"] = int(source[2])
        buttons = [[InlineKeyboardButton(f"{name} · {brigade} · ID {wid}", callback_data=f"wmove_dst_{wid}")]
                   for wid,name,brigade in targets]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="wmove_cancel")])
        await query.message.reply_text(
            f"Источник: {source[0]} · {source[1]} · ID {source_id}.\nВыберите карточку, КУДА перенести Telegram ID:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    if data.startswith("wmove_dst_"):
        try:
            target_id = int(data.rsplit("_",1)[1])
        except ValueError:
            await query.message.reply_text("Некорректный ID карточки.")
            return
        source_id = context.user_data.get("move_tgid_source_id")
        expected_tg = context.user_data.get("move_tgid_value")
        if not source_id or not expected_tg:
            await query.message.reply_text("Сессия переноса истекла. Начните заново.")
            return
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute("SELECT name,brigade_id,telegram_id FROM workers WHERE id=? "
                "AND EXISTS (SELECT 1 FROM work_logs wl WHERE wl.worker_id=workers.id)", (source_id,)) as cur:
                source = await cur.fetchone()
            async with db.execute("SELECT name,brigade_id,telegram_id FROM workers WHERE id=? AND is_active=1", (target_id,)) as cur:
                target = await cur.fetchone()
            if not source or not target or source[2] is None or int(source[2]) != int(expected_tg):
                await db.rollback()
                await query.message.reply_text("Карточки изменились после выбора. Перенос не выполнен; начните заново.")
                return
            if target[2] is not None:
                await db.rollback()
                await query.message.reply_text("У целевой карточки уже есть Telegram ID. Перенос отменён.")
                return
            await db.execute("UPDATE workers SET telegram_id=NULL WHERE id=? AND telegram_id=?", (source_id, source[2]))
            await db.execute("UPDATE workers SET telegram_id=? WHERE id=? AND telegram_id IS NULL", (source[2], target_id))
            for bid,details in (
                (source[1],f"Telegram ID {source[2]} перенесён с карточки {source[0]} (worker_id={source_id}) на worker_id={target_id}"),
                (target[1],f"Telegram ID {source[2]} перенесён с worker_id={source_id} на карточку {target[0]} (worker_id={target_id})")
            ):
                await db.execute(
                    "INSERT INTO audit_logs (brigade_id,object_id,user_id,user_name,action,details,created_at) VALUES (?,NULL,?,?,'Перенос Telegram ID',?,?)",
                    (bid,query.from_user.id,query.from_user.full_name,details,korea_timestamp())
                )
            await db.commit()
        context.user_data.pop("move_tgid_source_id",None)
        context.user_data.pop("move_tgid_value",None)
        try:
            await context.bot.send_message(int(source[2]),"Ваша привязка в системе учёта перенесена. Напишите /start, чтобы обновить доступ.")
        except Exception:
            logger.exception("Не удалось уведомить пользователя о переносе Telegram ID")
        await query.message.reply_text(
            f"Готово. Telegram ID перенесён с {source[0]} (ID {source_id}) на {target[0]} (ID {target_id}). "
            "Рабочие дни, авансы и расчёты не изменялись.",
            reply_markup=main_keyboard(query.from_user.id)
        )
        return


async def worker_delete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_super(query.from_user.id):
        await query.answer("Удалять работников может только главный администратор", show_alert=True)
        return
    await query.answer()
    data = query.data
    if data == "wdel_cancel":
        await query.message.reply_text("Отменено.", reply_markup=main_keyboard(query.from_user.id))
        return
    try:
        wid = int(data.split("_", 1)[1])
    except (ValueError, IndexError):
        await query.message.reply_text("Не удалось определить карточку работника.")
        return

    brigade_id = get_user_brigade_id(query.from_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT name, telegram_id, is_active FROM workers WHERE id=? AND brigade_id=?",
            (wid, brigade_id)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            await query.message.reply_text("Карточка работника не найдена в текущей бригаде.")
            return
        name, telegram_id, is_active = row
        if not is_active:
            await query.message.reply_text("Эта карточка уже отключена.")
            return

        # Отключаем только выбранную карточку. Рабочие дни, авансы и расчёты не удаляются.
        cur = await db.execute(
            "UPDATE workers SET is_active=0 WHERE id=? AND brigade_id=? AND is_active=1",
            (wid, brigade_id)
        )
        if cur.rowcount != 1:
            await query.message.reply_text("Не удалось отключить выбранную карточку. Обновите список и попробуйте снова.")
            return

        # Уведомляем человека только если у него больше не осталось активных карточек.
        has_other_active_card = False
        if telegram_id:
            async with db.execute(
                "SELECT 1 FROM workers WHERE telegram_id=? AND is_active=1 LIMIT 1",
                (telegram_id,)
            ) as cur:
                has_other_active_card = await cur.fetchone() is not None
        await db.execute(
            "INSERT INTO audit_logs (brigade_id, object_id, user_id, user_name, action, details, created_at) "
            "VALUES (?, NULL, ?, ?, 'Удаление работника', ?, ?)",
            (brigade_id, query.from_user.id, query.from_user.full_name,
             f"Деактивирована только карточка работника {name}, worker_id={wid}, brigade_id={brigade_id}; финансовая история сохранена",
             korea_timestamp())
        )
        await db.commit()

    if telegram_id and not has_other_active_card:
        try:
            await context.bot.send_message(
                int(telegram_id),
                "Ваш доступ к личному кабинету учёта отключён. Если это ошибка, обратитесь к главному администратору."
            )
        except Exception:
            logger.exception("Не удалось уведомить работника об отключении")

    await query.message.reply_text(
        f"✅ Карточка работника <b>{name}</b> (ID {wid}) отключена только в текущей бригаде.\n"
        "История рабочих дней, авансов и расчётов сохранена.",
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
    context.user_data["new_percent"] = pct
    await update.message.reply_text(
        "Введите Telegram ID работника, чтобы он получил личный кабинет и уведомления.\n"
        "Если пока не хотите привязывать Telegram, напишите «Пропустить»."
    )
    return ADD_W_TGID


async def add_worker_tgid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.strip()
    if raw == "❌ Отмена":
        return await cancel(update, context)
    telegram_id = None
    if raw.lower() not in ("пропустить", "нет", "-"):
        try:
            telegram_id = int(raw)
            if telegram_id <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите числовой Telegram ID или «Пропустить».")
            return ADD_W_TGID
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            if telegram_id:
                async with db.execute("SELECT DISTINCT name FROM workers WHERE telegram_id=? AND name<>?", (telegram_id, context.user_data["new_name"])) as cur:
                    linked_names=[r[0] for r in await cur.fetchall()]
                if linked_names:
                    await update.message.reply_text(f"Этот Telegram ID уже привязан к работнику: {', '.join(linked_names)}. Проверьте ID.")
                    return ADD_W_TGID
            bid = get_user_brigade_id(update.effective_user.id, context)
            async with db.execute("SELECT id FROM brigades") as cur:
                all_bids = [int(r[0]) for r in await cur.fetchall()]
            for target_bid in all_bids:
                await db.execute(
                    """INSERT INTO workers (brigade_id, name, daily_rate, percent, telegram_id)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(brigade_id,name) DO UPDATE SET daily_rate=excluded.daily_rate,
                       percent=excluded.percent, telegram_id=COALESCE(excluded.telegram_id,workers.telegram_id), is_active=1""",
                    (target_bid, context.user_data["new_name"], context.user_data["new_rate"], context.user_data["new_percent"], telegram_id)
                )
            await db.execute("INSERT INTO audit_logs (brigade_id, object_id, user_id, user_name, action, details, created_at) VALUES (?, NULL, ?, ?, 'Добавление работника', ?, ?)",
                             (bid, update.effective_user.id, update.effective_user.full_name, f"Работник {context.user_data['new_name']} добавлен во все бригады; Telegram ID {telegram_id or 'не привязан'}", korea_timestamp()))
            await db.commit()
        except aiosqlite.IntegrityError:
            await update.message.reply_text("Такое имя уже есть в этой бригаде.")
            return ConversationHandler.END
    name = context.user_data.get("new_name", "")
    rate = context.user_data.get("new_rate", 0)
    pct = context.user_data.get("new_percent", 0)
    if telegram_id:
        try:
            await context.bot.send_message(telegram_id, "Вас добавили в систему учёта. Напишите /start, чтобы открыть личную статистику.")
        except Exception:
            await update.message.reply_text("Работник добавлен, но Telegram пока не доставил ему сообщение. Проверьте ID и попросите его первым написать боту /start.")
    await update.message.reply_text(f"✅ {name} добавлен: {rate:,} ₩ + {pct}%." + (f"\nЛичный кабинет привязан к ID {telegram_id}." if telegram_id else "\nЛичный кабинет пока не привязан."), reply_markup=main_keyboard(update.effective_user.id))
    keep = context.user_data.get("active_brigade_id")
    clear_temp_data(context)
    if keep:
        context.user_data["active_brigade_id"] = keep
    return ConversationHandler.END




async def worker_link_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    if not is_super(q.from_user.id):
        await q.answer("Только главный администратор", show_alert=True); return ConversationHandler.END
    await q.answer()
    try: wid=int(q.data.rsplit("_",1)[1])
    except ValueError: return ConversationHandler.END
    context.user_data["edited_worker_id"]=wid
    await q.message.reply_text("Введите Telegram ID работника:", reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
    return EDIT_W_TGID


async def worker_edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_super(query.from_user.id):
        await query.answer("Изменять карточки работников может только главный администратор", show_alert=True)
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
            async with db.execute("SELECT name FROM workers WHERE id=? AND brigade_id=?", (wid, brigade_id)) as name_cur:
                worker_name_row = await name_cur.fetchone()
            if not worker_name_row:
                await update.message.reply_text("Работник не найден в текущей бригаде.")
                return ConversationHandler.END
            cur = await db.execute(
                "UPDATE workers SET daily_rate = ?, percent = ? WHERE id = ? AND brigade_id = ?",
                (rate, percent, wid, brigade_id)
            )
        if cur.rowcount == 0:
            await update.message.reply_text("Не удалось изменить: работники не найдены в текущей бригаде.")
            clear_temp_data(context)
            return ConversationHandler.END
        await audit_log(db, update, context, None, "Изменение ставок работников", f"Новая ставка: {rate:,} ₩/день; доля: {percent:g}%")
        await db.commit()

    target_label = "у всех активных работников" if context.user_data.get("edit_all_workers") else "у работника"
    if not context.user_data.get("edit_all_workers"):
        context.user_data["edited_worker_id"] = int(wid)
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT telegram_id FROM workers WHERE id=?", (wid,)) as cur:
                tg_row = await cur.fetchone()
        if tg_row and tg_row[0]:
            try:
                await context.bot.send_message(int(tg_row[0]), f"Изменена ваша дневная ставка: {rate:,} ₩; доля прибыли: {percent:g}%.")
            except Exception:
                logger.exception("Не удалось уведомить работника об изменении ставки")
        await update.message.reply_text(
            f"Ставка обновлена {target_label}: {rate:,} ₩/день, доля прибыли: {percent:g}%.\n"
            "Теперь можно привязать Telegram ID работника для личной статистики и уведомлений. Введите ID или «Пропустить»."
        )
        return EDIT_W_TGID
    await update.message.reply_text(
        f"✅ Ставка обновлена {target_label}: {rate:,} ₩/день, доля прибыли: {percent:g}%",
        reply_markup=main_keyboard(update.effective_user.id)
    )
    keep = context.user_data.get("active_brigade_id")
    clear_temp_data(context)
    if keep:
        context.user_data["active_brigade_id"] = keep
    return ConversationHandler.END


async def worker_edit_tgid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw=update.message.text.strip()
    if raw == "❌ Отмена": return await cancel(update, context)
    if raw.lower() not in ("пропустить", "нет", "-"):
        try:
            tg=int(raw)
            if tg<=0: raise ValueError
        except ValueError:
            await update.message.reply_text("Введите числовой Telegram ID или «Пропустить»."); return EDIT_W_TGID
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT name FROM workers WHERE id=? AND brigade_id=?", (context.user_data.get("edited_worker_id"), get_user_brigade_id(update.effective_user.id, context))) as cur:
                row=await cur.fetchone()
            if not row:
                await update.message.reply_text("Работник не найден."); return ConversationHandler.END
            async with db.execute("SELECT DISTINCT name FROM workers WHERE telegram_id=?", (tg,)) as cur:
                linked_names=[r[0] for r in await cur.fetchall()]
            normalize=lambda value: " ".join(str(value or "").casefold().split())
            other_names=[name for name in linked_names if normalize(name)!=normalize(row[0])]
            if other_names:
                await update.message.reply_text(f"Этот Telegram ID уже привязан к другим карточкам: {', '.join(other_names)}. Чтобы не объединить разных людей, привязка отменена.")
                return EDIT_W_TGID
            await db.execute("UPDATE workers SET telegram_id=? WHERE id=? AND brigade_id=?", (tg, context.user_data.get("edited_worker_id"), get_user_brigade_id(update.effective_user.id, context)))
            await db.execute("INSERT INTO audit_logs (brigade_id,object_id,user_id,user_name,action,details,created_at) VALUES (?,NULL,?,?,'Привязка Telegram',?,?)", (get_user_brigade_id(update.effective_user.id, context), update.effective_user.id, update.effective_user.full_name, f"Работнику {row[0]} (worker_id={context.user_data.get('edited_worker_id')}) привязан Telegram ID {tg}", korea_timestamp()))
            await db.commit()
        try:
            await context.bot.send_message(tg, "Вас привязали к системе учёта. Напишите /start, чтобы открыть личную статистику и получать уведомления.")
        except Exception:
            await update.message.reply_text("ID сохранён, но сообщение не доставлено. Попросите работника первым написать боту /start.")
    await update.message.reply_text("Готово.", reply_markup=main_keyboard(update.effective_user.id))
    clear_temp_data(context)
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
        f"{brigade_label(user_id, context)}\n\nВыберите всех работников, которых нужно скорректировать. "
        "Можно выбрать несколько, затем указать изменение для каждого.",
        parse_mode="HTML",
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
            async with db.execute("SELECT daily_rate FROM workers WHERE id=?", (worker_id,)) as rate_cur:
                rate_row = await rate_cur.fetchone()
            current_rate = int(rate_row[0] or 0) if rate_row else 0
            if row:
                await db.execute(
                    "UPDATE work_logs SET days=?, daily_rate=COALESCE(daily_rate,?) WHERE id=?",
                    ((row[1] or 0) + applied, current_rate, row[0])
                )
            else:
                await db.execute(
                    "INSERT INTO work_logs (object_id, worker_id, work_date, days, daily_rate, overtime_hours) VALUES (?, ?, ?, ?, ?, 0)",
                    (object_id, worker_id, today, applied, current_rate)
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

    brigade_name = await get_brigade_name(get_user_brigade_id(update.effective_user.id, context))
    await notify_worker(worker_id, f"✏️ Корректировка рабочих дней\nБригада: <b>{escape(brigade_name)}</b>\nИзменение: {applied:+g} дня\nВсего: {total_before + applied:g} дня", context)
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
        f"{brigade_label(update.effective_user.id, context)}\n\nСумма поступления/корректировки (например 50000 или -20000):",
        parse_mode="HTML",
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
        context.user_data.pop("receipt_confirmed", None)
        context.user_data.pop("pending_receipt_note", None)
        return await cancel(update, context)
    confirmed = bool(context.user_data.get("receipt_confirmed"))
    if confirmed:
        if update.message.text.strip().upper() != "ПОДТВЕРЖДАЮ":
            await update.message.reply_text("Введите ПОДТВЕРЖДАЮ для проведения поступления или нажмите «❌ Отмена».")
            return RCPT_NOTE
        note = context.user_data.pop("pending_receipt_note", "")
        context.user_data.pop("receipt_confirmed", None)
    else:
        note = "" if update.message.text.strip() in ("Нет", "-", "нет") else update.message.text.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        duplicate = await recent_financial_duplicate(db,"receipts",int(context.user_data["object_id"]),int(context.user_data["amount"]))
    if not confirmed and (abs(int(context.user_data["amount"])) >= 1_000_000 or duplicate):
        context.user_data["pending_receipt_note"] = note
        context.user_data["receipt_confirmed"] = True
        why = "сумма не менее 1 000 000 ₩" if abs(int(context.user_data["amount"])) >= 1_000_000 else "похоже на недавно внесённое поступление"
        await update.message.reply_text(f"⚠️ Проверьте поступление: {why}. Сумма {int(context.user_data['amount']):+,} ₩. Для подтверждения отправьте ПОДТВЕРЖДАЮ, для отмены нажмите «❌ Отмена».",
                                        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
        return RCPT_NOTE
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
        f"{brigade_label(update.effective_user.id, context)}\n\nКому добавить сверхурочные? Можно выбрать одного или сразу всех.\n(1 час = 20 000 ₩)",
        parse_mode="HTML",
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
            async with db.execute("SELECT daily_rate FROM workers WHERE id=?", (worker_id,)) as rate_cur:
                rate_row = await rate_cur.fetchone()
            current_rate = int(rate_row[0] or 0) if rate_row else 0
            if row:
                await db.execute("UPDATE work_logs SET overtime_hours=?, daily_rate=COALESCE(daily_rate,?) WHERE id=?",
                                 ((row[1] or 0) + hours, current_rate, row[0]))
            else:
                await db.execute(
                    "INSERT INTO work_logs (object_id, worker_id, work_date, days, daily_rate, overtime_hours) VALUES (?, ?, ?, 0, ?, ?)",
                    (object_id, worker_id, today, current_rate, hours)
                )
            async with db.execute("SELECT name FROM workers WHERE id=?", (worker_id,)) as name_cur:
                worker_row = await name_cur.fetchone()
            await audit_log(db, update, context, object_id, "Сверхурочные", f"Работник {worker_row[0] if worker_row else worker_id}; дата {today}; +{hours:g} ч")
        await db.commit()
    brigade_name = await get_brigade_name(get_user_brigade_id(update.effective_user.id, context))
    for worker_id in worker_ids:
        if worker_id is not None:
            await notify_worker(worker_id, f"⏱ Вам добавлены сверхурочные\nБригада: <b>{escape(brigade_name)}</b>\nДата: {today}\nЧасы: +{hours:g}", context)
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
            """SELECT CASE WHEN instr(a.created_at, '+') > 0 THEN substr(a.created_at,1,19) ELSE datetime(a.created_at, '+9 hours') END AS created_at_kst,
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
    lines = [f"<b>🕘 История операций · {escape(await get_brigade_name(brigade_id))}</b>", "Последние 40 записей", ""]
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
        f"{brigade_label(update.effective_user.id, context)}\n\n📅 За какой период показать расходы?\n\n"
        "Напиши дату в формате ГГГГ-ММ-ДД, например 2026-10-22.\n"
        "Или напиши «Сегодня» либо «7 дней».\n\n"
        "❌ Отмена — вернуться в меню.",
        parse_mode="HTML",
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
            """SELECT CASE WHEN instr(e.created_at, '+') > 0 THEN substr(e.created_at,1,19) ELSE datetime(e.created_at, '+9 hours') END AS created_at_kst,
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


async def operation_history_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id, context):
        await update.message.reply_text("Нет доступа.")
        return
    bid = get_user_brigade_id(update.effective_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""SELECT 'work' AS typ, wl.id, wl.work_date AS dt, wl.days AS amount, w.name AS worker, o.name AS obj
                               FROM work_logs wl JOIN workers w ON w.id=wl.worker_id JOIN objects o ON o.id=wl.object_id
                               WHERE o.brigade_id=? AND wl.days>0
                               UNION ALL
                               SELECT 'ot', wl.id, wl.work_date, wl.overtime_hours, w.name, o.name
                               FROM work_logs wl JOIN workers w ON w.id=wl.worker_id JOIN objects o ON o.id=wl.object_id
                               WHERE o.brigade_id=? AND wl.overtime_hours>0
                               UNION ALL
                               SELECT 'advance', a.id, a.created_at, a.amount, w.name, o.name
                               FROM advances a JOIN workers w ON w.id=a.worker_id JOIN objects o ON o.id=a.object_id WHERE o.brigade_id=?
                               UNION ALL
                               SELECT 'expense', e.id, e.created_at, e.amount, e.category, o.name
                               FROM expenses e JOIN objects o ON o.id=e.object_id WHERE o.brigade_id=?
                               UNION ALL
                               SELECT 'receipt', r.id, r.created_at, r.amount, COALESCE(r.note,'Поступление'), o.name
                               FROM receipts r JOIN objects o ON o.id=r.object_id WHERE o.brigade_id=?
                               ORDER BY dt DESC LIMIT 25""", (bid,bid,bid,bid,bid)) as cur:
            rows = await cur.fetchall()
    if not rows:
        await update.message.reply_text("Операций пока нет.", reply_markup=main_keyboard(update.effective_user.id))
        return
    labels = {"work":"День", "ot":"Сверхурочные", "advance":"Аванс", "expense":"Расход", "receipt":"Поступление"}
    buttons=[]
    lines=[f"<b>Последние операции · {escape(await get_brigade_name(bid))}</b>"]
    for r in rows:
        amount = (f"{float(r['amount']):g} дн." if r['typ']=='work' else f"{float(r['amount']):g} ч" if r['typ']=='ot' else f"{int(r['amount']):,} ₩")
        title=f"{labels[r['typ']]} · {r['worker']} · {amount}"
        buttons.append([InlineKeyboardButton(title[:60], callback_data=f"op_pick_{r['typ']}_{r['id']}")])
    await update.message.reply_text("\n".join(lines) + "\nВыберите запись для изменения или отмены:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))


async def operation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    if not is_admin(q.from_user.id, context):
        await q.answer("Нет доступа", show_alert=True); return
    await q.answer()
    parts=q.data.split("_")
    action, typ, row_id = parts[1], parts[2], int(parts[3])
    table_map={"work":"work_logs", "ot":"work_logs", "advance":"advances", "expense":"expenses", "receipt":"receipts"}
    table=table_map.get(typ)
    if not table: return
    bid=get_user_brigade_id(q.from_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(f"SELECT o.brigade_id FROM {table} x JOIN objects o ON o.id=x.object_id WHERE x.id=?", (row_id,)) as cur:
            owner=await cur.fetchone()
    if not owner or int(owner[0]) != int(bid):
        await q.message.reply_text("Запись не найдена в выбранной бригаде."); return
    if action == "pick":
        kb=InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Изменить", callback_data=f"op_edit_{typ}_{row_id}"),
                                  InlineKeyboardButton("🗑 Отменить", callback_data=f"op_del_{typ}_{row_id}")]])
        await q.message.reply_text("Что сделать с записью?", reply_markup=kb)
        return
    if action == "edit":
        context.user_data["pending_operation"]={"type":typ,"id":row_id}
        await q.message.reply_text("Введите новое значение (для рабочих дней — только 1 или 0.5; для сумм — число в вонах):",
                                   reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
        return
    if action == "del":
        kb=InlineKeyboardMarkup([[InlineKeyboardButton("Да, отменить запись", callback_data=f"op_confirm_{typ}_{row_id}"),
                                  InlineKeyboardButton("Нет", callback_data="op_cancel")]])
        await q.message.reply_text("Подтвердите отмену. Запись будет удалена из расчёта, а действие сохранится в журнале.", reply_markup=kb)
        return
    if action == "confirm":
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory=aiosqlite.Row
            if typ in ("work","advance","ot"):
                value_col = 'days' if typ=='work' else 'overtime_hours' if typ=='ot' else 'amount'
                if typ == 'work':
                    async with db.execute("SELECT worker_id, object_id, days, overtime_hours FROM work_logs WHERE id=?", (row_id,)) as cur: row=await cur.fetchone()
                else:
                    async with db.execute(f"SELECT worker_id, object_id, {value_col} FROM {table} WHERE id=?", (row_id,)) as cur: row=await cur.fetchone()
            else:
                async with db.execute(f"SELECT object_id, amount FROM {table} WHERE id=?", (row_id,)) as cur: row=await cur.fetchone()
            if not row: await q.message.reply_text("Запись уже отсутствует."); return
            details=f"Отменена запись {typ}, ID {row_id}, данные {tuple(row)}"
            if typ == 'ot':
                await db.execute("UPDATE work_logs SET overtime_hours=0 WHERE id=?", (row_id,))
            elif typ == 'work' and float(row['overtime_hours'] or 0) > 0:
                await db.execute("UPDATE work_logs SET days=0 WHERE id=?", (row_id,))
            else:
                await db.execute(f"DELETE FROM {table} WHERE id=?", (row_id,))
            await audit_log(db, update, context, int(row['object_id']), "Отмена операции", details)
            await db.commit()
        if typ in ("work","advance","ot"):
            label = 'рабочего дня' if typ=='work' else 'сверхурочных' if typ=='ot' else 'аванса'
            await notify_worker(int(row['worker_id']), f"Изменение учёта: запись {label} отменена в бригаде <b>{escape(await get_brigade_name(bid))}</b>.", context)
        await q.message.reply_text("Запись отменена. Действие сохранено в истории.", reply_markup=main_keyboard(q.from_user.id))


async def operation_edit_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pending=context.user_data.get("pending_operation")
    if not pending: return
    raw=update.message.text.strip()
    if raw == "❌ Отмена":
        context.user_data.pop("pending_operation",None)
        await update.message.reply_text("Изменение отменено.", reply_markup=main_keyboard(update.effective_user.id)); return
    typ=pending['type']; row_id=int(pending['id'])
    try:
        if typ in ('work','ot'):
            value=float(raw.replace(',','.'))
            if not math.isfinite(value) or (typ=='work' and value not in (0.5,1.0)) or (typ=='ot' and value<=0): raise ValueError
        else:
            value=int(raw.replace(' ','').replace(',',''))
            if value == 0 or (typ=='expense' and value<0): raise ValueError
    except ValueError:
        await update.message.reply_text("Неверное значение. Для дней — 1 или 0.5; для сумм — ненулевое целое число."); return
    table={"work":"work_logs","ot":"work_logs","advance":"advances","expense":"expenses","receipt":"receipts"}[typ]
    col="days" if typ=="work" else "overtime_hours" if typ=="ot" else "amount"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        async with db.execute(f"SELECT x.object_id, {'x.worker_id' if typ in ('work','advance','ot') else 'NULL AS worker_id'}, x.{col} AS old_value FROM {table} x WHERE x.id=?", (row_id,)) as cur:
            row=await cur.fetchone()
        if not row: await update.message.reply_text("Запись не найдена."); return
        await db.execute(f"UPDATE {table} SET {col}=? WHERE id=?", (value,row_id))
        await audit_log(db, update, context, int(row['object_id']), "Изменение операции", f"{typ} ID {row_id}: {row['old_value']} → {value}")
        await db.commit()
    if typ in ('work','advance','ot'):
        if typ == 'work': notification = f"Изменение рабочего дня. Новое значение: {value:g} дня."
        elif typ == 'ot': notification = f"Изменение сверхурочных. Новое значение: {value:g} ч."
        else: notification = f"Изменение аванса: {value:+,} ₩"
        await notify_worker(int(row['worker_id']), f"{notification}\nБригада: <b>{escape(await get_brigade_name(get_user_brigade_id(update.effective_user.id, context)))}</b>", context)
    context.user_data.pop("pending_operation",None)
    await update.message.reply_text("Запись изменена. Действие сохранено в истории.", reply_markup=main_keyboard(update.effective_user.id))


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    obj = await get_active_object(get_user_brigade_id(update.effective_user.id, context), context)
    if not obj:
        await update.message.reply_text("Нет активного объекта.")
        return
    brigade_id = get_user_brigade_id(update.effective_user.id, context)
    report = await generate_report(obj["id"], brigade_id)
    await update.message.reply_text(f"{brigade_label(update.effective_user.id, context)}\n\n{report}", parse_mode="HTML")


async def generate_report(object_id: int, brigade_id: int) -> str:
    """Отчёт объединяет карточки одного человека по общему Telegram ID."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM objects WHERE id=? AND brigade_id=?", (object_id, brigade_id)) as cur:
            obj_row = await cur.fetchone()
        if not obj_row:
            return "Объект не найден."
        obj = dict(obj_row)
        # Берём карточки по фактическим записям этого объекта, а не только по выбранной бригаде.
        # Один человек может иметь карточки в нескольких бригадах; Telegram ID объединяет их в отчёте.
        async with db.execute(
            "SELECT DISTINCT w.* FROM workers w WHERE w.id IN ("
            "SELECT worker_id FROM work_logs WHERE object_id=? "
            "UNION SELECT worker_id FROM advances WHERE object_id=?) ORDER BY w.id",
            (object_id, object_id)
        ) as cur:
            workers = [dict(r) for r in await cur.fetchall()]
        logger.warning(
            "REPORT_DIAG object=%s brigade=%s workers=%s",
            object_id, brigade_id,
            [
                {
                    "id": int(w["id"]),
                    "name": str(w["name"]),
                    "brigade_id": int(w["brigade_id"]),
                    "telegram_id_present": bool(w.get("telegram_id")),
                    "telegram_id_tail": str(w.get("telegram_id"))[-3:] if w.get("telegram_id") else None,
                    "active": bool(w.get("is_active")),
                }
                for w in workers
            ],
        )
        async with db.execute(
            "SELECT wl.worker_id,SUM(wl.days) AS total_days,SUM(wl.overtime_hours) AS total_ot,"
            "SUM(wl.days*COALESCE(wl.daily_rate,w.daily_rate)) AS base_wage "
            "FROM work_logs wl JOIN workers w ON w.id=wl.worker_id WHERE wl.object_id=? GROUP BY wl.worker_id",
            (object_id,)
        ) as cur:
            logs = [dict(r) for r in await cur.fetchall()]
        ot_rate = int(float(await get_setting("ot_rate", str(DEFAULT_OT_RATE))))
        card_totals = {}
        total_wages = 0
        for log in logs:
            wid = int(log["worker_id"])
            days = float(log["total_days"] or 0)
            overtime = float(log["total_ot"] or 0)
            wage = int(float(log.get("base_wage") or 0) + overtime * ot_rate)
            card_totals[wid] = {"days": days, "overtime": overtime, "wage": wage}
            total_wages += wage
        async with db.execute("SELECT category,SUM(amount) AS s FROM expenses WHERE object_id=? GROUP BY category", (object_id,)) as cur:
            exp_by_cat = {r["category"]: int(r["s"] or 0) for r in await cur.fetchall()}
        total_expenses = sum(exp_by_cat.values())
        async with db.execute("SELECT worker_id,SUM(amount) AS s FROM advances WHERE object_id=? GROUP BY worker_id", (object_id,)) as cur:
            advances_by_card = {int(r["worker_id"]): int(r["s"] or 0) for r in await cur.fetchall()}
        async with db.execute("SELECT COALESCE(SUM(amount),0) FROM receipts WHERE object_id=?", (object_id,)) as cur:
            total_received = int((await cur.fetchone())[0] or 0)
        is_daily = (obj.get("work_type") or "profit") == "daily"
        revenue = int(obj["total_sum"] or 0)
        profit = 0 if is_daily else revenue - total_wages - total_expenses

        # Сначала определяем безопасные группы по нормализованному имени.
        # Если у такого имени в отчёте ровно один Telegram ID, карточки с этим ID
        # и карточки без ID относятся к одному человеку. Если ID несколько —
        # не объединяем их между собой, чтобы не смешать разных одноимённых работников.
        tg_ids_by_name = {}
        for worker in workers:
            normalized_name = " ".join(str(worker.get("name") or "").casefold().split())
            if worker.get("telegram_id"):
                tg_ids_by_name.setdefault(normalized_name, set()).add(int(worker["telegram_id"]))

        people = {}
        for worker in workers:
            wid = int(worker["id"])
            telegram_id = worker.get("telegram_id")
            normalized_name = " ".join(str(worker.get("name") or "").casefold().split())
            known_ids = tg_ids_by_name.get(normalized_name, set())
            if telegram_id:
                key = ("tg", int(telegram_id))
            elif len(known_ids) == 1:
                key = ("tg", next(iter(known_ids)))
            else:
                # Нет однозначной Telegram-привязки: объединяем только внутри бригады.
                key = ("name", int(worker["brigade_id"]), normalized_name)
            person = people.setdefault(key, {
                "name": worker["name"], "percent": float(worker.get("percent") or 0),
                "days": 0.0, "overtime": 0.0, "wage": 0, "advances": 0, "has_active": False
            })
            if worker.get("is_active") and not person["has_active"]:
                person["name"] = worker["name"]
                person["percent"] = float(worker.get("percent") or 0)
                person["has_active"] = True
            totals = card_totals.get(wid, {})
            person["days"] += float(totals.get("days", 0))
            person["overtime"] += float(totals.get("overtime", 0))
            person["wage"] += int(totals.get("wage", 0))
            person["advances"] += int(advances_by_card.get(wid, 0))

        lines = [f"<b>📋 ОТЧЁТ: {escape(str(obj['name']))}</b>",
                 f"Тип: {'📅 Работа за илтан' if is_daily else '💰 С прибылью'}",
                 f"Статус: {obj['status']}", ""]
        if revenue:
            lines.append(f"💰 <b>Сумма объекта:</b> {revenue:,} ₩")
        if total_received or revenue:
            lines.append(f"💵 <b>Получено переводами:</b> {total_received:,} ₩")
            lines.append(f"💳 <b>Расходы по карте заказчика (зачтены в оплату):</b> {total_expenses:,} ₩")
            if revenue:
                remaining = remaining_to_receive(revenue, total_received, total_expenses)
                label = "Осталось получить" if remaining >= 0 else "Зачтено сверх суммы договора"
                lines.append(f"📉 <b>{label}:</b> {abs(remaining):,} ₩")
        lines.append(f"👷 <b>Зарплаты (всего):</b> {total_wages:,} ₩")
        lines.append(f"🧾 <b>Расходы (всего):</b> {total_expenses:,} ₩")
        cat_names = {"food":"Питание","transport":"Дорога","housing":"Проживание","technician":"Техника","other":"Другое"}
        for category in ("food","transport","housing","technician","other"):
            lines.append(f"   • {cat_names[category]}: {exp_by_cat.get(category, 0):,} ₩")
        if not is_daily:
            lines.append(f"📈 <b>Прибыль (остаток):</b> {profit:,} ₩")
        lines += ["", "<b>Выплаты работникам:</b>", "─" * 20]
        grand_total = 0
        for person in sorted(people.values(), key=lambda p: -p["percent"]):
            wage = int(person["wage"])
            share = 0 if is_daily or person["percent"] <= 0 or profit <= 0 else int(profit * person["percent"] / 100)
            advances = int(person["advances"])
            to_pay = wage + share - advances
            if not (person["days"] or person["overtime"] or share or advances):
                continue
            grand_total += max(to_pay, 0)
            lines.append(f"<b>{escape(str(person['name']))}</b>")
            if person["days"] or person["overtime"]:
                lines.append(f"  Дней: {person['days']:g}" + (f" + {person['overtime']:g} ч сверхурочно" if person["overtime"] else ""))
                lines.append(f"  Зарплата: {wage:,} ₩")
            if share:
                lines.append(f"  Доля прибыли ({person['percent']:g}%): {share:,} ₩")
            if advances > 0:
                lines.append(f"  Авансы: −{advances:,} ₩")
            elif advances < 0:
                lines.append(f"  Возврат аванса: +{abs(advances):,} ₩")
            lines.append(f"  <b>К выплате: {to_pay:,} ₩</b>")
            lines.append("")
        lines.append("─" * 20)
        lines.append(f"<b>Итого к выплате: {grand_total:,} ₩</b>")
        if not is_daily and profit < 0:
            lines.append("\n⚠️ Прибыль отрицательная.")
        return "\n".join(lines)


# ================== УПРАВЛЕНИЕ БРИГАДАМИ (ТОЛЬКО ГЛАВНЫЙ АДМИН) ==================
async def brigade_manage_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_super(update.effective_user.id):
        await update.message.reply_text("Нет доступа.")
        return
    bid = get_user_brigade_id(update.effective_user.id, context)
    name = await get_brigade_name(bid)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Переименовать выбранную бригаду", callback_data="brg_rename")],
        [InlineKeyboardButton("➕ Создать новую бригаду / объект", callback_data="brg_create")]
    ])
    await update.message.reply_text(f"Управление бригадами\nСейчас выбрана: <b>{escape(name)}</b>", parse_mode="HTML", reply_markup=kb)


async def brigade_manage_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_super(q.from_user.id):
        await q.answer("Только главный администратор", show_alert=True)
        return
    await q.answer()
    if q.data == "brg_rename":
        context.user_data["brigade_action"] = "rename"
        await q.message.reply_text("Введите новое название выбранной бригады:", reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
        return BRIGADE_NAME
    if q.data == "brg_create":
        context.user_data["brigade_action"] = "create"
        await q.message.reply_text("Введите название новой бригады (обычно название объекта):", reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
        return BRIGADE_NAME


async def brigade_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    name = update.message.text.strip()
    if not name:
        await update.message.reply_text("Название не может быть пустым. Введите ещё раз:")
        return BRIGADE_NAME
    action = context.user_data.get("brigade_action")
    if action == "rename":
        bid = get_user_brigade_id(update.effective_user.id, context)
        async with aiosqlite.connect(DB_PATH) as db:
            try:
                await db.execute("UPDATE brigades SET name=? WHERE id=?", (name, bid))
                await db.execute("UPDATE objects SET name=? WHERE id=(SELECT id FROM objects WHERE brigade_id=? AND status='open' ORDER BY id DESC LIMIT 1)", (name, bid))
                await db.execute("INSERT INTO audit_logs (brigade_id, object_id, user_id, user_name, action, details, created_at) VALUES (?, NULL, ?, ?, 'Переименование бригады', ?, ?)", (bid, update.effective_user.id, update.effective_user.full_name, f"Новое название: {name}", korea_timestamp()))
                await db.commit()
                BRIGADE_NAME_CACHE[int(bid)] = name
            except aiosqlite.IntegrityError:
                await update.message.reply_text("Такое название уже существует. Выберите другое.")
                return BRIGADE_NAME
        await update.message.reply_text(f"Бригада переименована: <b>{escape(name)}</b>", parse_mode="HTML", reply_markup=main_keyboard(update.effective_user.id))
        context.user_data.pop("brigade_action", None)
        return ConversationHandler.END
    if action == "create":
        context.user_data["new_brigade_name"] = name
        kb=InlineKeyboardMarkup([
            [InlineKeyboardButton("💰 С прибылью", callback_data="brgtype_profit")],
            [InlineKeyboardButton("📅 За илтан (дневная оплата)", callback_data="brgtype_daily")]
        ])
        await update.message.reply_text("Выберите тип нового объекта:", reply_markup=kb)
        return BRIGADE_TYPE
    await update.message.reply_text("Действие не определено.", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


async def brigade_type_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    if not is_super(q.from_user.id):
        await q.answer("Только главный администратор", show_alert=True); return ConversationHandler.END
    await q.answer()
    name=context.user_data.get("new_brigade_name")
    work_type="daily" if q.data=="brgtype_daily" else "profit"
    source_bid=get_user_brigade_id(q.from_user.id, context)
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            cur=await db.execute("INSERT INTO brigades(name) VALUES (?)", (name,))
            bid=int(cur.lastrowid)
        except aiosqlite.IntegrityError:
            await q.message.reply_text("Бригада с таким названием уже существует. Начните создание заново.")
            context.user_data.pop("brigade_action",None); context.user_data.pop("new_brigade_name",None)
            return ConversationHandler.END
        await db.execute("INSERT INTO objects(brigade_id,name,total_sum,work_type,status) VALUES(?,?,0,?,'open')", (bid,name,work_type))
        async with db.execute("SELECT name,daily_rate,percent,telegram_id FROM workers WHERE brigade_id=? AND is_active=1", (source_bid,)) as cur_workers:
            source_workers=await cur_workers.fetchall()
        for wr in source_workers:
            await db.execute("INSERT OR IGNORE INTO workers(brigade_id,name,daily_rate,percent,is_active,telegram_id) VALUES(?,?,?,?,1,?)", (bid,wr[0],wr[1],wr[2],wr[3]))
        async with db.execute("SELECT DISTINCT user_id FROM user_access WHERE role='manager' AND is_active=1") as cur2:
            manager_ids=[int(r[0]) for r in await cur2.fetchall()]
        for mid in manager_ids:
            await db.execute("INSERT OR IGNORE INTO user_access(user_id,brigade_id,role,is_active,created_at) VALUES(?,?,'manager',1,?)", (mid,bid,korea_timestamp()))
        await db.execute("INSERT INTO audit_logs (brigade_id, object_id, user_id, user_name, action, details, created_at) VALUES (?, NULL, ?, ?, 'Создание бригады', ?, ?)", (bid,q.from_user.id,q.from_user.full_name,f"Создана бригада/объект: {name}; тип {work_type}",korea_timestamp()))
        await db.commit()
        USER_ACCESS_CACHE.clear()
        async with db.execute("SELECT user_id,brigade_id,role,is_active FROM user_access") as cur3:
            for row in await cur3.fetchall():
                USER_ACCESS_CACHE.setdefault(int(row[0]), {"brigades": {}})["brigades"][int(row[1])] = {"role":row[2],"is_active":bool(row[3])}
    BRIGADE_NAME_CACHE[int(bid)]=name
    context.user_data["active_brigade_id"]=bid
    ACTIVE_BRIGADE_BY_USER[q.from_user.id]=bid
    context.user_data.pop("selected_object_id",None)
    context.user_data.pop("brigade_action",None)
    context.user_data.pop("new_brigade_name",None)
    type_label="за илтан" if work_type=="daily" else "с прибылью"
    await q.message.reply_text(f"Новая бригада/объект создана: <b>{escape(name)}</b>\nТип: {type_label}. Вы переключены на неё.\nСостав и ставки скопированы; история начислений не переносилась.", parse_mode="HTML", reply_markup=main_keyboard(q.from_user.id))
    return ConversationHandler.END

async def broadcast_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_super(update.effective_user.id):
        await update.message.reply_text("Рассылку всем работникам может отправлять только главный администратор.")
        return ConversationHandler.END
    await update.message.reply_text("Введите сообщение для всех привязанных работников:", reply_markup=ReplyKeyboardMarkup([[KeyboardButton("❌ Отмена")]], resize_keyboard=True))
    return BROADCAST_TEXT


async def broadcast_send(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.text == "❌ Отмена":
        return await cancel(update, context)
    msg = update.message.text.strip()
    if not msg:
        await update.message.reply_text("Сообщение пустое. Введите текст:")
        return BROADCAST_TEXT
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT DISTINCT telegram_id FROM workers WHERE telegram_id IS NOT NULL AND is_active=1") as cur:
            ids = [int(r[0]) for r in await cur.fetchall()]
    sent = failed = 0
    for uid in ids:
        try:
            await context.bot.send_message(uid, "📢 <b>Сообщение от руководителя</b>\n\n" + escape(msg), parse_mode="HTML")
            sent += 1
        except Exception:
            failed += 1
    await update.message.reply_text(f"Рассылка завершена.\nДоставлено: {sent}\nНе доставлено: {failed}", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


# ================== НАСТРОЙКИ ==================
async def settings_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_super(update.effective_user.id):
        await update.message.reply_text("Нет доступа.")
        return
    rate = await get_setting("ot_rate", str(DEFAULT_OT_RATE))
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"Сверхурочные: {int(float(rate)):,} ₩/час", callback_data="set_ot")]])
    await update.message.reply_text(f"{brigade_label(update.effective_user.id, context)}\n\nНастройки:", parse_mode="HTML", reply_markup=kb)


async def settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_super(query.from_user.id):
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
    async with aiosqlite.connect(DB_PATH) as db:
        await audit_log(db, update, context, None, "Изменение ставки сверхурочных", f"Новая ставка: {val:,} ₩/час")
        await db.commit()
    await update.message.reply_text(f"✅ Сверхурочные: {val:,} ₩/час", reply_markup=main_keyboard(update.effective_user.id))
    return ConversationHandler.END


# ================== ЗАПУСК ==================
async def post_init(app: Application):
    await init_db()
    # Сначала фиксируем предыдущий завершённый месяц; это создаёт начальную точку истории.
    await create_monthly_snapshot(_previous_month())
    await ensure_profit_share_baselines()
    app.create_task(maintenance_loop(app), name="monthly-reports-and-db-backups")
    await app.bot.set_my_commands([
        BotCommand("start", "Открыть главное меню"),
        BotCommand("help", "Помощь по боту"),
    ])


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
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.Regex("^ℹ️ Помощь$"), help_cmd))
    app.add_handler(MessageHandler(filters.Regex("^📊 Отчёт$"), report_cmd))
    app.add_handler(MessageHandler(filters.Regex("^🕘 История операций$"), history_cmd))
    app.add_handler(MessageHandler(filters.Regex("^📝 Исправить операцию$"), operation_history_menu))
    app.add_handler(CallbackQueryHandler(operation_callback, pattern=r"^op_(pick|edit|del|confirm)_(work|ot|advance|expense|receipt)_\d+$"))
    app.add_handler(CallbackQueryHandler(lambda u,c: u.callback_query.answer("Отменено"), pattern=r"^op_cancel$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, operation_edit_input), group=2)
    app.add_handler(ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^📅 Расходы по дням$"), expense_history_start)],
        states={EXPENSE_HISTORY_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, expense_history_show)]},
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
        allow_reentry=True,
    ))
    app.add_handler(MessageHandler(filters.Regex("^👤 Моя статистика$"), monthly_stats_menu))
    app.add_handler(CallbackQueryHandler(monthly_stats_callback, pattern=r"^mystats_month_\d{4}-\d{2}$"))
    app.add_handler(MessageHandler(filters.Regex("^📚 История объектов$"), history_menu))
    app.add_handler(CallbackQueryHandler(history_object_callback, pattern=r"^hist_obj_\d+$"))
    app.add_handler(CallbackQueryHandler(history_settlement_callback, pattern=r"^hist_settle_\d+_\d+$"))
    app.add_handler(CallbackQueryHandler(history_settlement_confirm_callback, pattern=r"^hist_settle_(yes|no)_\d+_\d+$"))
    app.add_handler(MessageHandler(filters.Regex("^🏢 Управление бригадами$"), brigade_manage_menu))
    app.add_handler(MessageHandler(filters.Regex("^👥 Пользователи$"), users_menu))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, users_id_input), group=1)
    app.add_handler(CallbackQueryHandler(users_callback, pattern=r"^usr_(list|roles_list|off_\d+|on_\d+|name_\d+|change_role_\d+|role_set_(manager|worker)_\d+|role_cancel|role_(manager|user))$"))
    app.add_handler(MessageHandler(filters.Regex("^👷 Работники$"), workers_menu))
    app.add_handler(MessageHandler(filters.Regex("^🏗️ Объект$"), object_menu))
    app.add_handler(MessageHandler(filters.Regex("^⚙️ Настройки$"), settings_menu))
    app.add_handler(MessageHandler(filters.Regex("^🔄 Сменить бригаду$|^🏢 Бригада:"), switch_brigade_menu))
    app.add_handler(CallbackQueryHandler(switch_brigade_callback, pattern="^swbrig_"))

    # Добавление пользователя: ID -> выбор существующего работника / создание карточки / бригадир.
    conv_users_add = ConversationHandler(
        entry_points=[CallbackQueryHandler(users_add_start, pattern=r"^usr_add$")],
        states={
            UACCESS_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, users_add_id_input)],
            UACCESS_SELECT: [
                CallbackQueryHandler(users_add_select_worker, pattern=r"^usrbind_\d+$"),
                CallbackQueryHandler(users_add_new_worker_start, pattern=r"^usrnew$"),
                CallbackQueryHandler(users_add_manager_start, pattern=r"^usrmanager$"),
                CallbackQueryHandler(users_add_cancel_callback, pattern=r"^usradd_cancel$"),
            ],
            UACCESS_NEW_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, users_add_new_worker_name)],
            UACCESS_NEW_RATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, users_add_new_worker_rate)],
            UACCESS_NEW_PERCENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, users_add_new_worker_percent)],
            UACCESS_MANAGER_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, users_add_manager_name)],
        },
        fallbacks=[
            MessageHandler(filters.Regex(r"^❌ Отмена$"), cancel),
            CallbackQueryHandler(users_add_cancel_callback, pattern=r"^usradd_cancel$"),
            CommandHandler("start", start),
        ],
        allow_reentry=True,
    )
    app.add_handler(conv_users_add)

    # Объект
    # Общий обработчик объектов (кроме создания и суммы — их ловят ConversationHandler)
    app.add_handler(CallbackQueryHandler(obj_callback, pattern=r"^obj_(info|close|close_yes|close_no|type_profit|archive|archive_\d+|select_\d+)$"))
    app.add_handler(CallbackQueryHandler(workers_callback, pattern="^w_(edit|delete|link|move)$"))
    app.add_handler(CallbackQueryHandler(worker_move_tgid_callback, pattern=r"^wmove_(src_\d+|dst_\d+|cancel)$"))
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
            MARK_DAY_VALUE: [CallbackQueryHandler(mark_day_value, pattern=r"^wdval_(1|05)$")],
            MARK_DAY_CONFIRM: [CallbackQueryHandler(mark_workers_callback, pattern="^wd_cross_")],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
        allow_reentry=True,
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
            ADV_WORKER: [
                CallbackQueryHandler(advance_selection_callback, pattern=r"^advsel_"),
                CallbackQueryHandler(advance_action_callback, pattern=r"^advact_"),
                CallbackQueryHandler(advance_full_confirm, pattern=r"^advfull_(confirm|cancel)$"),
            ],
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
            ADD_W_TGID: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_worker_tgid)],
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
        entry_points=[CallbackQueryHandler(worker_edit_start, pattern=r"^wedit_(all|\d+)$"), CallbackQueryHandler(worker_link_start, pattern=r"^wlink_\d+$")],
        states={
            EDIT_W_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, worker_edit_value)],
            EDIT_W_TGID: [MessageHandler(filters.TEXT & ~filters.COMMAND, worker_edit_tgid)],
        },
        fallbacks=[
            MessageHandler(filters.Regex("^❌ Отмена$"), cancel),
            CommandHandler("start", start),
        ],
        allow_reentry=True,
    )
    app.add_handler(conv_edit_w)

    conv_brigade = ConversationHandler(
        entry_points=[CallbackQueryHandler(brigade_manage_callback, pattern=r"^brg_(rename|create)$")],
        states={
            BRIGADE_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, brigade_name_input)],
            BRIGADE_TYPE: [CallbackQueryHandler(brigade_type_callback, pattern=r"^brgtype_(profit|daily)$")],
        },
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel), CommandHandler("start", start)],
        allow_reentry=True,
    )
    app.add_handler(conv_brigade)
    conv_broadcast = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^📢 Сообщение всем$"), broadcast_start)],
        states={BROADCAST_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, broadcast_send)]},
        fallbacks=[MessageHandler(filters.Regex("^❌ Отмена$"), cancel)],
        allow_reentry=True,
    )
    app.add_handler(conv_broadcast)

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
