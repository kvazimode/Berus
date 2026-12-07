"""Проверка миграции v0.1 -> v0.2 -> v0.4 на СУЩЕСТВУЮЩЕЙ БД (данные не теряются)."""
import os
import sys
import tempfile
from pathlib import Path

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="berus-upg-", dir="/tmp/opencode")
os.environ["ADMIN_PASSWORD"] = "x"
os.environ["TZ"] = "Europe/Moscow"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402

PASSED = 0
def ok(name, cond):
    global PASSED
    assert cond, f"ПРОВАЛ: {name}"
    PASSED += 1
    print(f"  ✔ {name}")

# 1) эмулируем БД v0.1: применяем только миграцию 1, сидим, добавляем данные
only_v1 = db.MIGRATIONS[:1]
saved = db.MIGRATIONS
db.MIGRATIONS = only_v1
db.init_db()
# сид в стиле v0.1 (без колонки assignable)
with db.db() as con:
    con.execute("INSERT INTO users(name, login, pass_hash, color, is_admin, created_at)"
                " VALUES('Админ','admin','h','#3b82f6',1,?)", (db.now_iso(),))
    aid = con.execute("SELECT id FROM users WHERE login='admin'").fetchone()["id"]
    con.execute("INSERT INTO lists(title, type, visibility, shared_with, created_by, created_at)"
                " VALUES('Общие дела','tasks','everyone','[]',?,?)", (aid, db.now_iso()))
with db.db() as con:
    con.execute("INSERT INTO users(name, login, pass_hash, color, is_admin, created_at)"
                " VALUES('Папа','papa','h','#3b82f6',0,?)", (db.now_iso(),))
    pid = con.execute("SELECT id FROM users WHERE login='papa'").fetchone()["id"]
    lid = con.execute("SELECT id FROM lists LIMIT 1").fetchone()["id"]
    con.execute("INSERT INTO items(list_id, kind, title, created_by, created_at, assigned_to)"
                " VALUES(?, 'task', 'Старая задача', ?, ?, ?)", (lid, pid, db.now_iso(), pid))
    iid = con.execute("SELECT id FROM items LIMIT 1").fetchone()["id"]
ok("БД на версии 1", db.connect().execute("PRAGMA user_version").fetchone()[0] == 1)

# 2) применяем полный набор (v2 + v0.4) поверх существующей БД
db.MIGRATIONS = saved
db.init_db()
with db.db() as con:
    ver = con.execute("PRAGMA user_version").fetchone()[0]
    cols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
    admin = con.execute("SELECT * FROM users ORDER BY id LIMIT 1").fetchone()
    papa = con.execute("SELECT * FROM users WHERE login='papa'").fetchone()
    item = con.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
ok("версия стала 5 (цепочка v0.2 + v0.4 + планирование + сводка)", ver == 5)
ok("сводка на сегодня: дефолт включена, last_daily_remind_at пуст",
   papa["daily_remind_enabled"] == 1 and papa["last_daily_remind_at"] is None)
ok("планирование: дефолты Вс 18:00, включено",
   papa["planning_enabled"] == 1 and papa["planning_dow"] == 6
   and papa["planning_hour"] == 18 and papa["last_planning_at"] is None)
ok("колонка assignable добавлена", "assignable" in cols)
ok("бутстрап-админ assignable=0", admin["assignable"] == 0)
ok("существующий пользователь assignable=1", papa["assignable"] == 1)
ok("старая задача сохранена", item is not None and item["title"] == "Старая задача")
ok("назначение старой задачи сохранено", item["assigned_to"] == pid)
ok("v0.4: старая задача весь день, без напоминания, id сохранён",
   item["is_all_day"] == 1 and item["remind_at"] is None
   and item["remind_offset_min"] is None and item["due_at"] is None)
print(f"\nМИГРАЦИЯ v0.1->v0.4: {PASSED} проверок пройдено")
