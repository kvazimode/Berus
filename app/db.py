"""Берусь — конфигурация, SQLite (WAL), миграции, начальные данные.

Все даты хранятся в UTC в формате YYYY-MM-DDTHH:MM:SSZ (лексикографически
сравнимы). Показ — в локальной таймзоне браузера, пуши форматируются в TZ семьи.
"""
import logging
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("berus")

# ---------------------------------------------------------------- конфигурация
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
TZ = os.environ.get("TZ", "Europe/Moscow")
PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
ADMIN_LOGIN = os.environ.get("ADMIN_LOGIN", "admin").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

DB_PATH = DATA_DIR / "berus.db"

USER_COLORS = [
    "#e11d48", "#f59e0b", "#16a34a", "#3b82f6",
    "#8b5cf6", "#ec4899", "#0d9488", "#f97316",
]

VISIBILITIES = ("private", "everyone", "selected")
KINDS = ("task", "event")
REPEATS = ("none", "daily", "weekly", "monthly", "interval")
LIST_TYPES = ("tasks", "shopping")


def family_tz() -> ZoneInfo:
    return ZoneInfo(TZ)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """datetime -> каноническая UTC-строка."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return iso(utcnow())


def parse_iso(s: str) -> datetime:
    """Каноническая UTC-строка -> aware datetime (UTC)."""
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def normalize_iso(s: str) -> str:
    """Произвольный ISO-8601 (с миллисекундами/смещением) -> канонический UTC."""
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return iso(dt)


# ------------------------------------------------------------------ соединение
def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=5000")
    return con


@contextmanager
def db():
    con = connect()
    try:
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


# -------------------------------------------------------------------- миграции
MIGRATIONS: list[tuple[int, str]] = [
    (1, """
    CREATE TABLE users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        login TEXT NOT NULL UNIQUE,
        pass_hash TEXT NOT NULL,
        color TEXT NOT NULL DEFAULT '#3b82f6',
        is_admin INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    );
    CREATE TABLE push_subs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        endpoint TEXT NOT NULL UNIQUE,
        p256dh TEXT NOT NULL,
        auth TEXT NOT NULL,
        label TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE lists(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        type TEXT NOT NULL CHECK(type IN ('tasks','shopping')),
        visibility TEXT NOT NULL DEFAULT 'everyone'
            CHECK(visibility IN ('private','everyone','selected')),
        shared_with TEXT NOT NULL DEFAULT '[]',
        created_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL
    );
    CREATE TABLE items(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        list_id INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
        kind TEXT NOT NULL DEFAULT 'task' CHECK(kind IN ('task','event')),
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        assigned_to INTEGER REFERENCES users(id),
        visibility TEXT NOT NULL DEFAULT 'everyone'
            CHECK(visibility IN ('private','everyone','selected')),
        shared_with TEXT NOT NULL DEFAULT '[]',
        due_at TEXT,
        is_all_day INTEGER NOT NULL DEFAULT 0,
        remind_at TEXT,
        remind_offset_min INTEGER,
        repeat TEXT NOT NULL DEFAULT 'none'
            CHECK(repeat IN ('none','daily','weekly','monthly')),
        repeat_weekdays TEXT NOT NULL DEFAULT '[]',
        -- якорь для monthly: исходное число месяца (31-е не «сползает» на 28-е)
        repeat_anchor_day INTEGER,
        status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','done')),
        created_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        done_by INTEGER REFERENCES users(id),
        done_at TEXT,
        last_reminded_at TEXT
    );
    CREATE INDEX idx_items_due ON items(due_at);
    CREATE INDEX idx_items_remind ON items(remind_at);
    CREATE TABLE notes(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL DEFAULT '',
        visibility TEXT NOT NULL DEFAULT 'everyone'
            CHECK(visibility IN ('private','everyone','selected')),
        shared_with TEXT NOT NULL DEFAULT '[]',
        pinned INTEGER NOT NULL DEFAULT 0,
        sort_order INTEGER NOT NULL DEFAULT 0,
        -- created_by добавлен к спеке: can_view требует владельца («создатель
        -- всегда видит своё»), updated_by при коллаборативной правке меняется.
        created_by INTEGER NOT NULL REFERENCES users(id),
        updated_by INTEGER REFERENCES users(id),
        updated_at TEXT NOT NULL
    );
    """),
    (2, """
    -- v0.2: флаг «предлагать как исполнителя». Бутстрап-админ (первый user)
    -- технический и не предлагается в чипсах исполнителей.
    ALTER TABLE users ADD COLUMN assignable INTEGER NOT NULL DEFAULT 1;
    UPDATE users SET assignable=0 WHERE id=(SELECT MIN(id) FROM users);
    """),
    (3, """
    -- v0.4: семантика типов (задача = только дата) + интервал повторения.
    -- Новый столбец repeat_interval_days аддитивный; CHECK(repeat) через ALTER
    -- не расширяется, поэтому items пересобирается с сохранением всех строк и id.
    CREATE TABLE items_v04(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        list_id INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
        kind TEXT NOT NULL DEFAULT 'task' CHECK(kind IN ('task','event')),
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        assigned_to INTEGER REFERENCES users(id),
        visibility TEXT NOT NULL DEFAULT 'everyone'
            CHECK(visibility IN ('private','everyone','selected')),
        shared_with TEXT NOT NULL DEFAULT '[]',
        due_at TEXT,
        is_all_day INTEGER NOT NULL DEFAULT 0,
        remind_at TEXT,
        remind_offset_min INTEGER,
        repeat TEXT NOT NULL DEFAULT 'none'
            CHECK(repeat IN ('none','daily','weekly','monthly','interval')),
        repeat_weekdays TEXT NOT NULL DEFAULT '[]',
        -- якорь для monthly: исходное число месяца (31-е не «сползает» на 28-е)
        repeat_anchor_day INTEGER,
        -- интервал повторения в днях (repeat='interval'); у прочих повторов NULL
        repeat_interval_days INTEGER,
        status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','done')),
        created_by INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL,
        done_by INTEGER REFERENCES users(id),
        done_at TEXT,
        last_reminded_at TEXT
    );
    INSERT INTO items_v04 SELECT id, list_id, kind, title, description, assigned_to,
        visibility, shared_with, due_at, is_all_day, remind_at, remind_offset_min,
        repeat, repeat_weekdays, repeat_anchor_day, NULL, status, created_by,
        created_at, done_by, done_at, last_reminded_at FROM items;
    DROP TABLE items;
    ALTER TABLE items_v04 RENAME TO items;
    CREATE INDEX idx_items_due ON items(due_at);
    CREATE INDEX idx_items_remind ON items(remind_at);
    """),
    (4, """
    -- планирование недели: персональный день/час пуша о делах без даты.
    -- planning_dow: 0=Пн..6=Вс (как datetime.weekday()); по умолчанию Вс 18:00.
    ALTER TABLE users ADD COLUMN planning_enabled INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN planning_dow INTEGER NOT NULL DEFAULT 6;
    ALTER TABLE users ADD COLUMN planning_hour INTEGER NOT NULL DEFAULT 18;
    ALTER TABLE users ADD COLUMN last_planning_at TEXT;
    """),
    (5, """
    -- сводное напоминание о делах на сегодня (9:00, тумблер per-user).
    -- remind_at у задач остаётся NULL — шаг 1 tick() их не подхватывает.
    ALTER TABLE users ADD COLUMN daily_remind_enabled INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN last_daily_remind_at TEXT;
    """),
]


def _migrate_v04_tasks(con) -> None:
    """v0.4: задача — только день. due_at -> полночь того же дня в TZ семьи,
    напоминания убираются. События не трогаем. Идемпотентно: повторный прогон
    даёт тот же результат (полночь уже нормализованного дня — она же)."""
    tz = family_tz()
    rows = con.execute("SELECT id, due_at FROM items WHERE kind='task'").fetchall()
    for r in rows:
        due = None
        if r["due_at"]:
            local = parse_iso(r["due_at"]).astimezone(tz)
            due = iso(local.replace(hour=0, minute=0, second=0, microsecond=0))
        con.execute(
            "UPDATE items SET is_all_day=1, remind_offset_min=NULL, remind_at=NULL,"
            " due_at=? WHERE id=?", (due, r["id"]))


def init_db() -> None:
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        version = con.execute("PRAGMA user_version").fetchone()[0]
        for ver, sql in MIGRATIONS:
            if version < ver:
                con.executescript(sql)
                if ver == 3:
                    _migrate_v04_tasks(con)
                con.execute(f"PRAGMA user_version={ver}")
                log.info("Миграция БД применена: v%s", ver)


def seed() -> None:
    """Первый запуск: админ из ADMIN_LOGIN/ADMIN_PASSWORD + списки по умолчанию."""
    from app import auth  # локальный импорт против циклической зависимости

    with db() as con:
        if con.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]:
            return
        password = ADMIN_PASSWORD or secrets.token_urlsafe(9)
        cur = con.execute(
            "INSERT INTO users(name, login, pass_hash, color, is_admin, assignable, created_at)"
            " VALUES(?,?,?,?,1,0,?)",
            ("Админ", ADMIN_LOGIN, auth.hash_password(password), USER_COLORS[3], now_iso()),
        )
        admin_id = cur.lastrowid
        if not ADMIN_PASSWORD:
            log.warning(
                "ADMIN_PASSWORD не задан. Сгенерирован пароль для «%s»: %s "
                "(смените его в настройках)", ADMIN_LOGIN, password,
            )
        con.execute(
            "INSERT INTO lists(title, type, visibility, shared_with, created_by, created_at)"
            " VALUES('Общие дела','tasks','everyone','[]',?,?)",
            (admin_id, now_iso()),
        )
        con.execute(
            "INSERT INTO lists(title, type, visibility, shared_with, created_by, created_at)"
            " VALUES('Покупки','shopping','everyone','[]',?,?)",
            (admin_id, now_iso()),
        )
        log.info("Создан администратор «%s» и списки по умолчанию", ADMIN_LOGIN)


def all_users(con: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM users ORDER BY id")]


def public_user(u: dict, with_login: bool = False) -> dict:
    out = {"id": u["id"], "name": u["name"], "color": u["color"],
           "is_admin": bool(u["is_admin"]),
           "assignable": bool(u.get("assignable", 1)),
           "planning_enabled": bool(u.get("planning_enabled", 1)),
           "planning_dow": u.get("planning_dow", 6),
           "planning_hour": u.get("planning_hour", 18),
           "daily_remind_enabled": bool(u.get("daily_remind_enabled", 1))}
    if with_login:
        out["login"] = u["login"]
    return out
