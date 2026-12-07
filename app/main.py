"""Берусь — FastAPI: роуты API и раздача статики (PWA).

Запуск: uvicorn app.main:app --host 0.0.0.0 --port $PORT
TLS терминирует nginx, приложение слушает обычный HTTP и доверяет
X-Forwarded-Proto (Secure-cookie).
"""
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import acl, auth, db, push, scheduler

log = logging.getLogger("berus")

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    db.init_db()
    db.seed()
    push.init_vapid()
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title="Берусь", lifespan=lifespan, docs_url=None, redoc_url=None)


# ------------------------------------------------------------------ утилиты
def list_out(row) -> dict:
    d = dict(row)
    d["shared_with"] = json.loads(d.get("shared_with") or "[]")
    return d


def note_out(row) -> dict:
    d = dict(row)
    d["shared_with"] = json.loads(d.get("shared_with") or "[]")
    d["pinned"] = bool(d.get("pinned"))
    return d


def item_out(row) -> dict:
    d = dict(row)
    d["shared_with"] = json.loads(d.get("shared_with") or "[]")
    d["repeat_weekdays"] = json.loads(d.get("repeat_weekdays") or "[]")
    d["is_all_day"] = bool(d.get("is_all_day"))
    for key in ("list_visibility", "list_shared_with", "list_created_by"):
        d.pop(key, None)  # внутренние поля ACL наружу не отдаём
    return d


def check_enum(value: str, allowed: tuple[str, ...], field: str) -> str:
    if value not in allowed:
        raise HTTPException(400, f"Недопустимое значение {field}: {value}")
    return value


def clean_shared(con, ids, creator_id: int) -> str:
    valid = {u["id"] for u in db.all_users(con)}
    return json.dumps(sorted({int(i) for i in (ids or []) if int(i) in valid} - {creator_id}))


def normalize_due(due_iso: str | None, is_all_day: bool) -> str | None:
    if not due_iso:
        return None
    value = db.normalize_iso(due_iso)
    if is_all_day:
        local = db.parse_iso(value).astimezone(db.family_tz())
        value = db.iso(local.replace(hour=0, minute=0, second=0, microsecond=0))
    return value


def check_interval(repeat: str, days: int | None) -> int | None:
    """v0.4: interval требует целое число дней >= 1; у прочих повторов NULL."""
    if repeat == "interval":
        if days is None or int(days) < 1:
            raise HTTPException(400, "Интервал повторения — целое число дней (минимум 1)")
        return int(days)
    return None


def get_list_or_404(con, list_id: int, user: dict) -> dict:
    row = con.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
    if row is None or not acl.can_view(user, dict(row)):
        raise HTTPException(404, "Список не найден")
    return dict(row)


def get_item_or_404(con, item_id: int, user: dict) -> dict:
    row = con.execute(scheduler.ITEM_SELECT + " WHERE i.id=?", (item_id,)).fetchone()
    if row is None or not acl.can_view(user, dict(row)):
        raise HTTPException(404, "Задача не найдена")
    return dict(row)


def can_edit_item(user: dict, item: dict) -> bool:
    """v0.2: задачи/события из списков дел правит/удаляет/выполняет только
    автор+исполнитель (прочие видящие — чтение, но take доступен всем).
    Покупки остаются коллаборативными (любой видящий)."""
    if item.get("list_type") == "shopping":
        return True
    return user["id"] in (item["created_by"], item["assigned_to"])


def get_note_or_404(con, note_id: int, user: dict) -> dict:
    row = con.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
    if row is None or not acl.can_view(user, dict(row)):
        raise HTTPException(404, "Записка не найдена")
    return dict(row)


def visible_items(con, user: dict, list_type: str) -> list[dict]:
    rows = con.execute(
        scheduler.ITEM_SELECT + " WHERE l.type=? ORDER BY i.due_at IS NULL, i.due_at, i.id",
        (list_type,)).fetchall()
    return [dict(r) for r in rows if acl.can_view(user, dict(r))]


def visible_notes(con, user: dict) -> list[dict]:
    rows = con.execute("""
        SELECT n.*, cu.name AS created_by_name, uu.name AS updated_by_name
        FROM notes n
        LEFT JOIN users cu ON cu.id = n.created_by
        LEFT JOIN users uu ON uu.id = n.updated_by
        ORDER BY n.pinned DESC, n.sort_order ASC, n.updated_at DESC""").fetchall()
    return [dict(r) for r in rows if acl.can_view(user, dict(r))]


# ------------------------------------------------------------------- модели
class LoginIn(BaseModel):
    login: str
    password: str


class UserIn(BaseModel):
    name: str
    login: str
    password: str


class PasswordIn(BaseModel):
    password: str


class UserPatch(BaseModel):
    assignable: bool | None = None


class MyPasswordIn(BaseModel):
    old_password: str
    new_password: str


class PlanningPatch(BaseModel):
    enabled: bool | None = None
    dow: int | None = None   # 0=Пн..6=Вс (datetime.weekday())
    hour: int | None = None  # 0–23, локальное время TZ семьи


class RemindersPatch(BaseModel):
    enabled: bool | None = None


class ListIn(BaseModel):
    title: str
    type: str = "tasks"
    visibility: str = "everyone"
    shared_with: list[int] = []


class ListPatch(BaseModel):
    title: str | None = None
    visibility: str | None = None
    shared_with: list[int] | None = None


class ItemIn(BaseModel):
    title: str
    kind: str = "task"
    list_id: int | None = None
    description: str = ""
    assigned_to: int | None = None
    visibility: str = "everyone"
    shared_with: list[int] = []
    due_at: str | None = None
    is_all_day: bool = False
    remind_offset_min: int | None = 60  # по умолчанию «за 1 час»; null = без напоминания
    repeat: str = "none"
    repeat_weekdays: list[int] = []
    repeat_interval_days: int | None = None


class ItemPatch(BaseModel):
    title: str | None = None
    kind: str | None = None
    list_id: int | None = None
    description: str | None = None
    assigned_to: int | None = None
    visibility: str | None = None
    shared_with: list[int] | None = None
    due_at: str | None = None
    is_all_day: bool | None = None
    remind_offset_min: int | None = None
    repeat: str | None = None
    repeat_weekdays: list[int] | None = None
    repeat_interval_days: int | None = None


class DoneIn(BaseModel):
    done: bool = True


class NoteIn(BaseModel):
    title: str = ""
    body: str = ""
    visibility: str = "everyone"
    shared_with: list[int] = []
    pinned: bool = False
    sort_order: int = 0


class NotePatch(BaseModel):
    title: str | None = None
    body: str | None = None
    visibility: str | None = None
    shared_with: list[int] | None = None
    pinned: bool | None = None
    sort_order: int | None = None


class SubscribeIn(BaseModel):
    endpoint: str
    keys: dict
    label: str | None = None


# --------------------------------------------------------------------- вход
@app.get("/api/health")
def health():
    return {"ok": True, "name": "Берусь"}


@app.post("/api/login")
def login(body: LoginIn, request: Request, response: Response):
    with db.db() as con:
        row = con.execute("SELECT * FROM users WHERE login=?",
                          (body.login.strip(),)).fetchone()
        if row is None or not auth.verify_password(row["pass_hash"], body.password):
            raise HTTPException(401, "Неверный логин или пароль")
        user = dict(row)
        if auth.needs_rehash(user["pass_hash"]):
            con.execute("UPDATE users SET pass_hash=? WHERE id=?",
                        (auth.hash_password(body.password), user["id"]))
    auth.set_session(request, response, user["id"])
    return db.public_user(user, with_login=True)


@app.post("/api/logout")
def logout(response: Response):
    auth.clear_session(response)
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(auth.current_user)):
    return db.public_user(user, with_login=True)


@app.post("/api/me/password")
def change_my_password(body: MyPasswordIn, user: dict = Depends(auth.current_user)):
    if not auth.verify_password(user["pass_hash"], body.old_password):
        raise HTTPException(400, "Неверный текущий пароль")
    if len(body.new_password) < 4:
        raise HTTPException(400, "Пароль слишком короткий (минимум 4 символа)")
    with db.db() as con:
        con.execute("UPDATE users SET pass_hash=? WHERE id=?",
                    (auth.hash_password(body.new_password), user["id"]))
    return {"ok": True}


@app.patch("/api/me/planning")
def patch_planning(body: PlanningPatch, user: dict = Depends(auth.current_user)):
    """Планирование недели: настройки самого пользователя (только свои)."""
    data = body.model_dump(exclude_unset=True)
    if "dow" in data and not 0 <= int(data["dow"]) <= 6:
        raise HTTPException(400, "День недели: от 0 (Пн) до 6 (Вс)")
    if "hour" in data and not 0 <= int(data["hour"]) <= 23:
        raise HTTPException(400, "Час: от 0 до 23")
    with db.db() as con:
        if "enabled" in data:
            con.execute("UPDATE users SET planning_enabled=? WHERE id=?",
                        (int(bool(data["enabled"])), user["id"]))
        if "dow" in data:
            con.execute("UPDATE users SET planning_dow=? WHERE id=?",
                        (int(data["dow"]), user["id"]))
        if "hour" in data:
            con.execute("UPDATE users SET planning_hour=? WHERE id=?",
                        (int(data["hour"]), user["id"]))
        row = con.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    return db.public_user(dict(row), with_login=True)


@app.patch("/api/me/reminders")
def patch_reminders(body: RemindersPatch, user: dict = Depends(auth.current_user)):
    """Сводное напоминание о делах на сегодня (9:00): тумблер самого пользователя."""
    data = body.model_dump(exclude_unset=True)
    with db.db() as con:
        if "enabled" in data:
            con.execute("UPDATE users SET daily_remind_enabled=? WHERE id=?",
                        (int(bool(data["enabled"])), user["id"]))
        row = con.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    return db.public_user(dict(row), with_login=True)


# --------------------------------------------------------------------- люди
@app.get("/api/users")
def get_users(user: dict = Depends(auth.current_user)):
    with db.db() as con:
        return [db.public_user(u, with_login=bool(user["is_admin"]))
                for u in db.all_users(con)]


@app.post("/api/users")
def create_user(body: UserIn, admin: dict = Depends(auth.admin_user)):
    name, login = body.name.strip(), body.login.strip()
    if not name or not login:
        raise HTTPException(400, "Имя и логин обязательны")
    if len(body.password) < 4:
        raise HTTPException(400, "Пароль слишком короткий (минимум 4 символа)")
    with db.db() as con:
        if con.execute("SELECT 1 FROM users WHERE login=?", (login,)).fetchone():
            raise HTTPException(409, "Такой логин уже занят")
        count = con.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        cur = con.execute(
            "INSERT INTO users(name, login, pass_hash, color, is_admin, created_at)"
            " VALUES(?,?,?,?,0,?)",
            (name, login, auth.hash_password(body.password),
             db.USER_COLORS[count % len(db.USER_COLORS)], db.now_iso()))
        row = con.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return db.public_user(dict(row), with_login=True)


@app.post("/api/users/{user_id}/password")
def reset_password(user_id: int, body: PasswordIn,
                   admin: dict = Depends(auth.admin_user)):
    if len(body.password) < 4:
        raise HTTPException(400, "Пароль слишком короткий (минимум 4 символа)")
    with db.db() as con:
        cur = con.execute("UPDATE users SET pass_hash=? WHERE id=?",
                          (auth.hash_password(body.password), user_id))
        if not cur.rowcount:
            raise HTTPException(404, "Пользователь не найден")
    return {"ok": True}


@app.patch("/api/users/{user_id}")
def patch_user(user_id: int, body: UserPatch, admin: dict = Depends(auth.admin_user)):
    """v0.2: переключатель «предлагать как исполнителя» (users.assignable)."""
    data = body.model_dump(exclude_unset=True)
    with db.db() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Пользователь не найден")
        if "assignable" in data:
            con.execute("UPDATE users SET assignable=? WHERE id=?",
                        (int(bool(data["assignable"])), user_id))
        updated = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return db.public_user(dict(updated), with_login=True)


# ---------------------------------------------------------------------- пуш
@app.get("/api/push/key")
def push_key(user: dict = Depends(auth.current_user)):
    return {"public_key": push.public_key_b64()}


@app.post("/api/push/subscribe")
def push_subscribe(body: SubscribeIn, user: dict = Depends(auth.current_user)):
    p256dh, auth_key = body.keys.get("p256dh"), body.keys.get("auth")
    if not body.endpoint or not p256dh or not auth_key:
        raise HTTPException(400, "Некорректная подписка")
    push.save_subscription(user, body.endpoint, p256dh, auth_key, body.label)
    return {"ok": True}


@app.get("/api/push/subs")
def push_subs(user: dict = Depends(auth.current_user)):
    with db.db() as con:
        return push.user_subs(con, user["id"])


@app.delete("/api/push/subs/{sub_id}")
def push_unsub(sub_id: int, user: dict = Depends(auth.current_user)):
    with db.db() as con:
        cur = con.execute("DELETE FROM push_subs WHERE id=? AND user_id=?",
                          (sub_id, user["id"]))
        if not cur.rowcount:
            raise HTTPException(404, "Подписка не найдена")
    return {"ok": True}


@app.post("/api/push/test")
def push_test(user: dict = Depends(auth.current_user)):
    count = push.notify_test(user)
    if not count:
        raise HTTPException(400, "Нет подписок — сначала включите уведомления")
    return {"sent": count}


# ------------------------------------------------------------------- списки
@app.get("/api/lists")
def get_lists(user: dict = Depends(auth.current_user)):
    with db.db() as con:
        rows = con.execute("SELECT * FROM lists ORDER BY id").fetchall()
        return [list_out(r) for r in rows if acl.can_view(user, dict(r))]


@app.post("/api/lists")
def create_list(body: ListIn, user: dict = Depends(auth.current_user)):
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "Название обязательно")
    check_enum(body.type, db.LIST_TYPES, "type")
    check_enum(body.visibility, db.VISIBILITIES, "visibility")
    with db.db() as con:
        cur = con.execute(
            "INSERT INTO lists(title, type, visibility, shared_with, created_by, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (title, body.type, body.visibility,
             clean_shared(con, body.shared_with, user["id"]), user["id"], db.now_iso()))
        row = con.execute("SELECT * FROM lists WHERE id=?", (cur.lastrowid,)).fetchone()
    return list_out(row)


@app.patch("/api/lists/{list_id}")
def patch_list(list_id: int, body: ListPatch, user: dict = Depends(auth.current_user)):
    data = body.model_dump(exclude_unset=True)
    with db.db() as con:
        row = get_list_or_404(con, list_id, user)  # правит любой, кто видит
        if "title" in data:
            title = (data["title"] or "").strip()
            if not title:
                raise HTTPException(400, "Название обязательно")
            row["title"] = title
        if "visibility" in data:
            row["visibility"] = check_enum(data["visibility"], db.VISIBILITIES, "visibility")
        if "shared_with" in data:
            row["shared_with"] = clean_shared(con, data["shared_with"], row["created_by"])
        con.execute("UPDATE lists SET title=?, visibility=?, shared_with=? WHERE id=?",
                    (row["title"], row["visibility"], row["shared_with"], list_id))
        updated = con.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
    return list_out(updated)


@app.delete("/api/lists/{list_id}")
def delete_list(list_id: int, user: dict = Depends(auth.current_user)):
    with db.db() as con:
        get_list_or_404(con, list_id, user)
        con.execute("DELETE FROM lists WHERE id=?", (list_id,))  # пункты каскадно
    return {"ok": True}


@app.get("/api/lists/{list_id}/items")
def list_items(list_id: int, user: dict = Depends(auth.current_user)):
    with db.db() as con:
        get_list_or_404(con, list_id, user)
        rows = con.execute(
            scheduler.ITEM_SELECT + " WHERE i.list_id=? ORDER BY i.status, i.id",
            (list_id,)).fetchall()
        return [item_out(r) for r in rows if acl.can_view(user, dict(r))]


@app.delete("/api/lists/{list_id}/items/done")
def clear_done(list_id: int, user: dict = Depends(auth.current_user)):
    """Покупки: «убрать купленное»."""
    with db.db() as con:
        get_list_or_404(con, list_id, user)
        cur = con.execute("DELETE FROM items WHERE list_id=? AND status='done'", (list_id,))
        return {"deleted": cur.rowcount}


# ------------------------------------------------------------------- задачи
@app.get("/api/items")
def get_items(user: dict = Depends(auth.current_user)):
    """Лента/календарь: задачи и события из списков дел (покупки отдельно)."""
    with db.db() as con:
        return [item_out(r) for r in visible_items(con, user, "tasks")]


@app.post("/api/items")
def create_item(body: ItemIn, bg: BackgroundTasks,
                user: dict = Depends(auth.current_user)):
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "Название обязательно")
    with db.db() as con:
        users = db.all_users(con)
        if body.list_id is not None:
            lst = get_list_or_404(con, body.list_id, user)
        else:
            lst = next((l for l in (dict(r) for r in
                        con.execute("SELECT * FROM lists WHERE type='tasks' ORDER BY id"))
                        if acl.can_view(user, l)), None)
            if lst is None:  # все списки дел удалены — заводим «Общие дела»
                cur = con.execute(
                    "INSERT INTO lists(title, type, visibility, shared_with, created_by, created_at)"
                    " VALUES('Общие дела','tasks','everyone','[]',?,?)",
                    (user["id"], db.now_iso()))
                lst = dict(con.execute("SELECT * FROM lists WHERE id=?",
                                       (cur.lastrowid,)).fetchone())
        shopping = lst["type"] == "shopping"
        if shopping:
            # пункты покупок: только название/описание, видимость наследуется
            kind, assigned, visibility, shared = "task", None, "everyone", "[]"
            due, is_all_day, offset, repeat, weekdays, anchor = None, False, None, "none", "[]", None
            interval_days = None
        else:
            kind = check_enum(body.kind, db.KINDS, "kind")
            visibility = check_enum(body.visibility, db.VISIBILITIES, "visibility")
            repeat = check_enum(body.repeat, db.REPEATS, "repeat")
            interval_days = check_interval(repeat, body.repeat_interval_days)
            assigned = body.assigned_to
            if assigned is not None and assigned not in {u["id"] for u in users}:
                raise HTTPException(400, "Исполнитель не найден")
            shared = clean_shared(con, body.shared_with, user["id"])
            if kind == "task":
                # v0.4: задача — только день: весь день и без напоминаний,
                # независимо от присланного; due нормализуется к полуночи TZ семьи
                is_all_day, offset = True, None
                due = normalize_due(body.due_at, True)
            else:
                is_all_day = bool(body.is_all_day)
                due = normalize_due(body.due_at, is_all_day)
                if due is None:
                    raise HTTPException(400, "У события обязательна дата")
                offset = body.remind_offset_min
            weekdays = json.dumps(sorted({int(d) % 7 for d in body.repeat_weekdays})) \
                if repeat == "weekly" else "[]"
            anchor = scheduler.anchor_day_for(due, repeat)
            if due is None:
                # повтор без даты не имеет смысла — сбрасываем скрытые остатки
                repeat, weekdays, interval_days, anchor = "none", "[]", None, None
        remind = scheduler.remind_at_for(due, offset)
        cur = con.execute(
            """INSERT INTO items(list_id, kind, title, description, assigned_to,
                 visibility, shared_with, due_at, is_all_day, remind_at, remind_offset_min,
                 repeat, repeat_weekdays, repeat_anchor_day, repeat_interval_days,
                 status, created_by, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'open', ?, ?)""",
            (lst["id"], kind, title, body.description or "", assigned, visibility, shared,
             due, int(is_all_day), remind, offset, repeat, weekdays, anchor, interval_days,
             user["id"], db.now_iso()))
        item = dict(con.execute(scheduler.ITEM_SELECT + " WHERE i.id=?",
                                (cur.lastrowid,)).fetchone())
    if not shopping and kind == "task":
        if assigned:
            bg.add_task(push.notify_assigned, item, user)          # триггер 1
        else:
            bg.add_task(push.notify_unassigned, item, user, users)  # триггер 2
    return item_out(item)


@app.patch("/api/items/{item_id}")
def patch_item(item_id: int, body: ItemPatch, bg: BackgroundTasks,
               user: dict = Depends(auth.current_user)):
    data = body.model_dump(exclude_unset=True)
    with db.db() as con:
        users = db.all_users(con)
        item = get_item_or_404(con, item_id, user)
        if not can_edit_item(user, item):
            raise HTTPException(403, "Редактировать может только автор или исполнитель")
        shopping = item["list_type"] == "shopping"
        old_assigned = item["assigned_to"]
        old_remind = item["remind_at"]

        if "title" in data:
            title = (data["title"] or "").strip()
            if not title:
                raise HTTPException(400, "Название обязательно")
            item["title"] = title
        if "description" in data:
            item["description"] = data["description"] or ""

        if not shopping:
            if "list_id" in data and data["list_id"] != item["list_id"]:
                target = get_list_or_404(con, data["list_id"], user)
                if target["type"] != "tasks":
                    raise HTTPException(400, "Перенос возможен только между списками дел")
                item["list_id"] = target["id"]
            if "kind" in data:
                item["kind"] = check_enum(data["kind"], db.KINDS, "kind")
            if "visibility" in data:
                item["visibility"] = check_enum(data["visibility"], db.VISIBILITIES, "visibility")
            if "shared_with" in data:
                item["shared_with"] = clean_shared(con, data["shared_with"], item["created_by"])
            if "assigned_to" in data:
                assigned = data["assigned_to"]
                if assigned is not None and assigned not in {u["id"] for u in users}:
                    raise HTTPException(400, "Исполнитель не найден")
                item["assigned_to"] = assigned
            if "repeat" in data:
                item["repeat"] = check_enum(data["repeat"], db.REPEATS, "repeat")
            if "repeat_weekdays" in data:
                item["repeat_weekdays"] = json.dumps(
                    sorted({int(d) % 7 for d in (data["repeat_weekdays"] or [])}))
            if "is_all_day" in data:
                item["is_all_day"] = int(bool(data["is_all_day"]))
            if "due_at" in data:
                item["due_at"] = normalize_due(data["due_at"], item["is_all_day"])
            if "remind_offset_min" in data:
                item["remind_offset_min"] = data["remind_offset_min"]
            if item["kind"] == "task":
                # v0.4: задача — только день (авторитетно, в т.ч. при смене kind):
                # весь день, без напоминаний, due — полночь того же дня в TZ семьи
                item["is_all_day"] = 1
                item["remind_offset_min"] = None
                item["due_at"] = normalize_due(item["due_at"], True)
            if item["kind"] == "event" and item["due_at"] is None:
                # нельзя снять дату у события или сделать событием задачу без даты
                raise HTTPException(400, "У события обязательна дата")
            if "repeat_interval_days" in data:
                item["repeat_interval_days"] = data["repeat_interval_days"]
            item["repeat_interval_days"] = check_interval(
                item["repeat"], item["repeat_interval_days"])
            if item["due_at"] is None:
                # повтор без даты не имеет смысла — сбрасываем скрытые остатки
                item["repeat"] = "none"
                item["repeat_weekdays"] = "[]"
                item["repeat_interval_days"] = None
                item["repeat_anchor_day"] = None
            if item["repeat"] != "weekly":
                item["repeat_weekdays"] = "[]"
            item["remind_at"] = scheduler.remind_at_for(
                item["due_at"], item["remind_offset_min"] if item["due_at"] else None)
            # якорь monthly меняем только при смене даты/повтора, иначе он
            # «сползает» после клампинга короткого месяца
            if "due_at" in data or "repeat" in data:
                item["repeat_anchor_day"] = scheduler.anchor_day_for(item["due_at"], item["repeat"])
            if item["remind_at"] != old_remind:
                item["last_reminded_at"] = None  # новое напоминание должно сработать

        con.execute(
            """UPDATE items SET list_id=?, kind=?, title=?, description=?, assigned_to=?,
                 visibility=?, shared_with=?, due_at=?, is_all_day=?, remind_at=?,
                 remind_offset_min=?, repeat=?, repeat_weekdays=?, repeat_anchor_day=?,
                 repeat_interval_days=?, last_reminded_at=? WHERE id=?""",
            (item["list_id"], item["kind"], item["title"], item["description"],
             item["assigned_to"], item["visibility"], item["shared_with"], item["due_at"],
             item["is_all_day"], item["remind_at"], item["remind_offset_min"],
             item["repeat"], item["repeat_weekdays"], item["repeat_anchor_day"],
             item["repeat_interval_days"], item["last_reminded_at"], item_id))
        updated = dict(con.execute(scheduler.ITEM_SELECT + " WHERE i.id=?",
                                   (item_id,)).fetchone())

    if not shopping and updated["kind"] == "task" and "assigned_to" in data \
            and updated["assigned_to"] != old_assigned:
        if updated["assigned_to"]:
            bg.add_task(push.notify_assigned, updated, user)          # триггер 3
        else:
            bg.add_task(push.notify_unassigned, updated, user, users)  # триггер 2
    return item_out(updated)


@app.delete("/api/items/{item_id}")
def delete_item(item_id: int, user: dict = Depends(auth.current_user)):
    with db.db() as con:
        item = get_item_or_404(con, item_id, user)
        if not can_edit_item(user, item):
            raise HTTPException(403, "Удалять может только автор или исполнитель")
        con.execute("DELETE FROM items WHERE id=?", (item_id,))
    return {"ok": True}


@app.post("/api/items/{item_id}/take")
def take_item(item_id: int, bg: BackgroundTasks,
              user: dict = Depends(auth.current_user)):
    """Кнопка «Берусь» из уведомления: назначает задачу на нажавшего."""
    with db.db() as con:
        item = get_item_or_404(con, item_id, user)
        if item["kind"] != "task" or item["list_type"] == "shopping":
            raise HTTPException(400, "Взять можно только задачу")
        if item["assigned_to"] is not None:
            raise HTTPException(409, "У задачи уже есть исполнитель")
        con.execute("UPDATE items SET assigned_to=? WHERE id=?", (user["id"], item_id))
        updated = dict(con.execute(scheduler.ITEM_SELECT + " WHERE i.id=?",
                                   (item_id,)).fetchone())
    bg.add_task(push.notify_taken, updated, user)  # триггер 6: пуш создателю
    return item_out(updated)


@app.post("/api/items/{item_id}/done")
def done_item(item_id: int, body: DoneIn, bg: BackgroundTasks,
              user: dict = Depends(auth.current_user)):
    with db.db() as con:
        item = get_item_or_404(con, item_id, user)
        if item["kind"] != "task":
            raise HTTPException(400, "События не закрываются")
        if not can_edit_item(user, item):
            raise HTTPException(403, "Выполнять может только автор или исполнитель")
        now = db.now_iso()
        if body.done:
            if item["repeat"] != "none" and item["due_at"] \
                    and item["list_type"] == "tasks":
                # повторяющаяся задача: переезжает, статус снова open,
                # done_by/done_at перезаписываются (последнее выполнение)
                weekdays = json.loads(item["repeat_weekdays"] or "[]")
                new_due = scheduler.advance_due(
                    item["due_at"], item["repeat"], weekdays,
                    item["repeat_anchor_day"], after_iso=now,
                    interval_days=item["repeat_interval_days"])
                new_remind = scheduler.remind_at_for(new_due, item["remind_offset_min"])
                con.execute(
                    """UPDATE items SET due_at=?, remind_at=?, last_reminded_at=NULL,
                       status='open', done_by=?, done_at=? WHERE id=?""",
                    (new_due, new_remind, user["id"], now, item_id))
            else:
                con.execute(
                    "UPDATE items SET status='done', done_by=?, done_at=? WHERE id=?",
                    (user["id"], now, item_id))
        else:
            con.execute(
                "UPDATE items SET status='open', done_by=NULL, done_at=NULL WHERE id=?",
                (item_id,))
        updated = dict(con.execute(scheduler.ITEM_SELECT + " WHERE i.id=?",
                                   (item_id,)).fetchone())
    if body.done:
        bg.add_task(push.notify_done, updated, user)  # триггер 5 (внутри: не себе, не покупкам)
    return item_out(updated)


@app.post("/api/items/{item_id}/thanks")
def thanks_item(item_id: int, bg: BackgroundTasks,
                user: dict = Depends(auth.current_user)):
    """Кнопка «Спасибо» из пуша о выполнении: ответный пуш тому, кто выполнил.
    Доступ — любой, кто видит задачу (can_view); себе не шлём (внутри notify)."""
    with db.db() as con:
        item = get_item_or_404(con, item_id, user)
        if not item["done_by"]:
            raise HTTPException(400, "Задача ещё не выполнена")
    bg.add_task(push.notify_thanks, item, user)  # триггер 7
    return {"ok": True}


# ------------------------------------------------------------------ записки
@app.get("/api/notes")
def get_notes(user: dict = Depends(auth.current_user)):
    with db.db() as con:
        return [note_out(r) for r in visible_notes(con, user)]


@app.post("/api/notes")
def create_note(body: NoteIn, user: dict = Depends(auth.current_user)):
    check_enum(body.visibility, db.VISIBILITIES, "visibility")
    if not body.title.strip() and not body.body.strip():
        raise HTTPException(400, "Записка пуста")
    with db.db() as con:
        cur = con.execute(
            """INSERT INTO notes(title, body, visibility, shared_with, pinned,
                 sort_order, created_by, updated_by, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (body.title.strip(), body.body, body.visibility,
             clean_shared(con, body.shared_with, user["id"]), int(body.pinned),
             body.sort_order, user["id"], user["id"], db.now_iso()))
        row = con.execute("SELECT * FROM notes WHERE id=?", (cur.lastrowid,)).fetchone()
    return note_out(row)


@app.patch("/api/notes/{note_id}")
def patch_note(note_id: int, body: NotePatch, user: dict = Depends(auth.current_user)):
    data = body.model_dump(exclude_unset=True)
    with db.db() as con:
        note = get_note_or_404(con, note_id, user)  # правит любой, кто видит
        if "title" in data:
            note["title"] = (data["title"] or "").strip()
        if "body" in data:
            note["body"] = data["body"] or ""
        if "visibility" in data:
            note["visibility"] = check_enum(data["visibility"], db.VISIBILITIES, "visibility")
        if "shared_with" in data:
            note["shared_with"] = clean_shared(con, data["shared_with"], note["created_by"])
        if "pinned" in data:
            note["pinned"] = int(bool(data["pinned"]))
        if "sort_order" in data:
            note["sort_order"] = int(data["sort_order"])
        con.execute(
            """UPDATE notes SET title=?, body=?, visibility=?, shared_with=?, pinned=?,
                 sort_order=?, updated_by=?, updated_at=? WHERE id=?""",
            (note["title"], note["body"], note["visibility"], note["shared_with"],
             note["pinned"], note["sort_order"], user["id"], db.now_iso(), note_id))
        row = con.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
    return note_out(row)


@app.delete("/api/notes/{note_id}")
def delete_note(note_id: int, user: dict = Depends(auth.current_user)):
    with db.db() as con:
        get_note_or_404(con, note_id, user)
        con.execute("DELETE FROM notes WHERE id=?", (note_id,))
    return {"ok": True}


# --------------------------------------------------------------------- синк
@app.get("/api/sync")
def sync(user: dict = Depends(auth.current_user)):
    """Один запрос для поллинга (30 сек) и рефетча при возврате в приложение."""
    with db.db() as con:
        users = db.all_users(con)
        lists = [list_out(r) for r in con.execute("SELECT * FROM lists ORDER BY id")
                 if acl.can_view(user, dict(r))]
        return {
            "me": db.public_user(user, with_login=True),
            "users": [db.public_user(u, with_login=bool(user["is_admin"])) for u in users],
            "lists": lists,
            "notes": [note_out(r) for r in visible_notes(con, user)],
            "items": [item_out(r) for r in visible_items(con, user, "tasks")],
            "shopping": [item_out(r) for r in visible_items(con, user, "shopping")],
            "push_subs": push.user_subs(con, user["id"]),
            "now": db.now_iso(),
        }


@app.get("/api/config")
def config(user: dict = Depends(auth.current_user)):
    return {"name": "Берусь", "tz": db.TZ, "base_url": db.BASE_URL, "build": build_string()}


# ------------------------------------------------------------------- статика
# идентификатор сборки: env BUILD (хеш коммита/дата деплоя) либо выводится из
# mtime файлов шелла — меняется при любой правке шелла, переживает рестарты
SHELL_FILES = tuple(STATIC_DIR / n for n in
                    ("app.js", "nav.js", "styles.css", "index.html", "sw.js"))
_build_sig = None
_build_value = None


def build_string() -> str:
    """Версия сборки для cache-busting; подставляется в index.html и app.js.
    env BUILD приоритетен; иначе UTC-дата-время свежего mtime шелла.
    Текущее значение дублируется в DATA_DIR/BUILD (переживает рестарт)."""
    global _build_sig, _build_value
    env = os.environ.get("BUILD")
    if env and env.strip():
        return env.strip()
    sig = max(p.stat().st_mtime_ns for p in SHELL_FILES)
    if sig != _build_sig:
        _build_sig = sig
        _build_value = datetime.fromtimestamp(sig / 1e9, timezone.utc).strftime("%Y%m%d-%H%M%S")
        try:
            (db.DATA_DIR / "BUILD").write_text(_build_value + "\n", encoding="utf-8")
        except OSError:
            pass  # том ещё не создан — не критично, идентификатор уже вычислен
    return _build_value


# index.html и app.js отдаются с подстановкой BUILD_STRING (версионные query
# и const BUILD); зарегистрированы ДО mount статики
@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("BUILD_STRING", build_string()),
                        headers={"Cache-Control": "no-cache"})


@app.get("/app.js", include_in_schema=False)
def app_js():
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    return Response(js.replace("BUILD_STRING", build_string()),
                    media_type="application/javascript")


# Монтируется ПОСЛЕ api-роутов: /sw.js и /manifest.json лежат в корне (scope '/').
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
