"""Web Push: свои VAPID-ключи, подписки, отправка (aes128gcm), 404/410 -> удаление.

Триггеры (см. README):
1. создана задача на другого           -> notify_assigned
2. создана/освобождена задача без исп. -> notify_unassigned (кнопка «Берусь»)
3. переназначение                      -> notify_assigned
4. напоминание (планировщик)           -> notify_reminder (только исполнителю)
5. задачу выполнил не создатель        -> notify_done (кнопка «Спасибо»)
6. кто-то нажал «Берусь»               -> notify_taken (пуш создателю, согласовано)
7. «Спасибо» из пуша о выполнении      -> notify_thanks (пуш выполнившему)
8. планирование недели (планировщик)   -> notify_planning (дела без даты)
9. дела на сегодня, 9:00 (планировщик) -> notify_daily (сводка, только исполнителю)

Пуши о задачах несут badge — число срочных открытых задач получателя
(счётчик на иконке приложения); назначение — кнопку «Выполнено» (action=done).
"""
import base64
import json
import logging
import os
from datetime import timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from app import acl, db

log = logging.getLogger("berus.push")

_vapid: Vapid | None = None
_private_pem_path = db.DATA_DIR / "vapid_private.pem"
_vapid_sub = "mailto:admin@" + (urlparse(db.BASE_URL).hostname or "localhost")

_MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн",
           "июл", "авг", "сен", "окт", "ноя", "дек"]


def init_vapid() -> None:
    """Ключи генерируются при первом запуске и сохраняются в DATA_DIR."""
    global _vapid
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    if _private_pem_path.exists():
        _vapid = Vapid.from_pem(_private_pem_path.read_bytes())
    else:
        _vapid = Vapid()
        _vapid.generate_keys()
        _private_pem_path.write_bytes(_vapid.private_pem())
        os.chmod(_private_pem_path, 0o600)
        log.info("Сгенерированы новые VAPID-ключи: %s", _private_pem_path)


def public_key_b64() -> str:
    """applicationServerKey для pushManager.subscribe (base64url, 65 байт)."""
    raw = _vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# ------------------------------------------------------------------- подписки
def save_subscription(user: dict, endpoint: str, p256dh: str, auth: str,
                      label: str | None) -> None:
    # endpoint уникален: на общем семейном устройстве подписка переезжает
    # к тому, кто залогинен сейчас
    with db.db() as con:
        con.execute(
            """INSERT INTO push_subs(user_id, endpoint, p256dh, auth, label, created_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(endpoint) DO UPDATE SET
                 user_id=excluded.user_id, p256dh=excluded.p256dh,
                 auth=excluded.auth, label=excluded.label""",
            (user["id"], endpoint, p256dh, auth, label or "Устройство", db.now_iso()),
        )


def user_subs(con, user_id: int) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT id, endpoint, label, created_at FROM push_subs WHERE user_id=? ORDER BY id",
        (user_id,))]


# ------------------------------------------------------------------- отправка
def _deliver(sub: dict, payload: dict) -> bool:
    """Одна отправка. Вынесена отдельно — удобно подменять в тестах."""
    try:
        webpush(
            subscription_info={
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            },
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=str(_private_pem_path),
            vapid_claims={"sub": _vapid_sub},
            content_encoding="aes128gcm",
            ttl=86400,
        )
        return True
    except WebPushException as exc:
        code = exc.response.status_code if exc.response is not None else None
        if code in (404, 410):
            with db.db() as con:
                con.execute("DELETE FROM push_subs WHERE id=?", (sub["id"],))
            log.info("Подписка %s удалена (ответ %s)", sub["id"], code)
        else:
            log.warning("Пуш не доставлен (подписка %s, ответ %s): %s",
                        sub["id"], code, exc)
        return False
    except Exception as exc:  # сетевые ошибки и пр. — подписку не трогаем
        log.warning("Ошибка отправки пуша (подписка %s): %s", sub["id"], exc)
        return False


def urgent_open_count(con, user_id: int) -> int:
    """Срочные открытые задачи пользователя (просрочено + сегодня, TZ семьи) —
    число для счётчика на иконке приложения. Зеркалит клиентские myUrgent*:
    весь день просрочен, только когда день прошёл; логика дня как в ленте."""
    tz = db.family_tz()
    now = db.utcnow()
    today = now.astimezone(tz).date()
    rows = con.execute(
        """SELECT i.due_at, i.is_all_day FROM items i
           JOIN lists l ON l.id = i.list_id
           WHERE i.kind='task' AND i.status='open' AND i.assigned_to=?
             AND l.type='tasks' AND i.due_at IS NOT NULL""", (user_id,)).fetchall()
    n = 0
    for r in rows:
        due = db.parse_iso(r["due_at"]).astimezone(tz)
        overdue = due.date() < today if r["is_all_day"] else due < now
        if overdue or due.date() == today:
            n += 1
    return n


def send_to_users(user_ids, payload: dict, badge: bool = False) -> None:
    ids = sorted({int(i) for i in user_ids})
    if not ids:
        return
    with db.db() as con:
        subs = [dict(r) for r in con.execute(
            "SELECT * FROM push_subs WHERE user_id IN (%s)" % ",".join("?" * len(ids)),
            ids)]
        # badge: число срочных считается per-user и кладётся в КОПИЮ payload
        jobs = []
        for sub in subs:
            p = payload
            if badge:
                p = dict(payload)
                p["badge"] = urgent_open_count(con, sub["user_id"])
            jobs.append((sub, p))
    for sub, p in jobs:
        _deliver(sub, p)


def make_payload(title: str, body: str, item_id: int | None = None,
                 take: bool = False, tag: str | None = None,
                 action: str | None = None, url: str | None = None) -> dict:
    payload = {"title": title, "body": body, "take": bool(take)}
    if action:
        payload["action"] = action
    if item_id is not None:
        payload["item_id"] = item_id
        payload["url"] = url or f"{db.BASE_URL}/?item={item_id}"
        payload["tag"] = tag or f"item-{item_id}"
    else:
        payload["url"] = url or db.BASE_URL + "/"
        payload["tag"] = tag or "berus"
    return payload


def fmt_due(due_iso: str | None, is_all_day: bool = False) -> str:
    """Срок для текста пуша — в таймзоне семьи (TZ)."""
    if not due_iso:
        return ""
    tz = ZoneInfo(db.TZ)
    dt = db.parse_iso(due_iso).astimezone(tz)
    today = db.utcnow().astimezone(tz).date()
    if is_all_day:
        if dt.date() == today:
            return "сегодня"
        if dt.date() == today + timedelta(days=1):
            return "завтра"
        return f"{dt.day} {_MONTHS[dt.month - 1]}"
    time = dt.strftime("%H:%M")
    if dt.date() == today:
        return f"сегодня {time}"
    if dt.date() == today + timedelta(days=1):
        return f"завтра {time}"
    return f"{dt.day} {_MONTHS[dt.month - 1]}, {time}"


def _is_pushable_task(item: dict) -> bool:
    return item.get("kind") == "task" and item.get("list_type") != "shopping"


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    """Русская плюрализация: 1 дело / 2 дела / 5 дел (как pluralRu на клиенте)."""
    m10, m100 = n % 10, n % 100
    if m10 == 1 and m100 != 11:
        return one
    if 2 <= m10 <= 4 and not 12 <= m100 <= 14:
        return few
    return many


# ------------------------------------------------------------------- триггеры
def notify_assigned(item: dict, actor: dict) -> None:
    """Триггеры 1/3: задача назначена исполнителю (кроме самого себя)."""
    assignee = item.get("assigned_to")
    if not _is_pushable_task(item) or not assignee or assignee == actor["id"]:
        return
    body = f"{actor['name']}: {item['title']}"
    due = fmt_due(item.get("due_at"), item.get("is_all_day"))
    if due:
        body += f", {due}"
    send_to_users([assignee],
                  make_payload("Новая задача", body, item["id"], tag=f"item-{item['id']}",
                               action="done"), badge=True)


def notify_unassigned(item: dict, actor: dict, users: list[dict]) -> None:
    """Триггер 2: задача без исполнителя -> всем, кто видит, кроме создателя."""
    if not _is_pushable_task(item) or item.get("assigned_to"):
        return
    recipients = [u["id"] for u in acl.viewers(item, users) if u["id"] != actor["id"]]
    send_to_users(recipients, make_payload(
        "Берусь!",
        f"Новая задача без исполнителя: „{item['title']}“. Возьмётесь?",
        item["id"], take=True, tag=f"take-{item['id']}",
    ), badge=True)


def notify_reminder(item: dict) -> None:
    """Триггер 4: remind_at наступил — пуш только исполнителю.
    Без исполнителя пуша нет никому; видимость на получателей не влияет."""
    if item.get("list_type") == "shopping" or not item.get("assigned_to"):
        return
    recipients = [item["assigned_to"]]
    word = "Событие" if item.get("kind") == "event" else "Задача"
    body = f"{word}: {item['title']}"
    due = fmt_due(item.get("due_at"), item.get("is_all_day"))
    if due:
        body += f", {due}"
    # без кнопки: после v0.4 remind_at только у событий, закрывать нечего
    send_to_users(recipients, make_payload(
        "Напоминание", body, item["id"], tag=f"remind-{item['id']}"), badge=True)


def notify_done(item: dict, actor: dict) -> None:
    """Триггер 5: выполнил не создатель -> пуш создателю."""
    if not _is_pushable_task(item) or item["created_by"] == actor["id"]:
        return
    send_to_users([item["created_by"]], make_payload(
        "Задача выполнена", f"{actor['name']} выполнил(а): {item['title']}",
        item["id"], tag=f"item-{item['id']}", action="thanks"), badge=True)


def notify_taken(item: dict, actor: dict) -> None:
    """Триггер 6 (согласован): нажали «Берусь» -> пуш создателю."""
    if not _is_pushable_task(item) or item["created_by"] == actor["id"]:
        return
    send_to_users([item["created_by"]], make_payload(
        "Берусь!", f"{actor['name']} взял(а): {item['title']}",
        item["id"], tag=f"item-{item['id']}"), badge=True)


def notify_thanks(item: dict, actor: dict) -> None:
    """«Спасибо» из пуша о выполнении -> ответный пуш тому, кто выполнил.
    Себе не шлём; без done_by пуша нет (эндпоинт отдаёт 400)."""
    if not _is_pushable_task(item):
        return
    recipient = item.get("done_by")
    if not recipient or recipient == actor["id"]:
        return
    send_to_users([recipient], make_payload(
        "Спасибо!", f"{actor['name']} благодарит за: {item['title']}",
        item["id"], tag=f"item-{item['id']}"), badge=True)


def notify_planning(user_id: int, count: int) -> None:
    """Триггер 8 (планировщик): дела без даты ждут распределения на неделю.
    Только текст-приглашение, без статистики; тап ведёт на вкладку «Дела»."""
    word = plural_ru(count, "дело", "дела", "дел")
    send_to_users([user_id], make_payload(
        "Планирование недели",
        f"{count} {word} ждут даты. Разложим на неделю?",
        url=db.BASE_URL + "/?tab=tasks", tag=f"planning-{user_id}"), badge=True)


def notify_daily(user_id: int, titles: list[str]) -> None:
    """Триггер 9 (планировщик): сводка открытых дел со сроком сегодня (9:00).
    Только список, без статистики и оценок; при n == 0 не вызывать.
    tag постоянный на пользователя — вчерашний пуш замещается сегодняшним."""
    n = len(titles)
    word = plural_ru(n, "дело", "дела", "дел")
    shown = ", ".join(titles[:3])
    body = f"{n} {word} на сегодня: {shown}"
    if n > 3:
        body += f" и ещё {n - 3}"
    send_to_users([user_id], make_payload(
        "Дела на сегодня", body,
        url=db.BASE_URL + "/?tab=tasks", tag=f"today-{user_id}"), badge=True)


def notify_test(user: dict) -> int:
    """Тестовый пуш на все устройства пользователя. Возвращает число подписок."""
    with db.db() as con:
        subs = [dict(r) for r in con.execute(
            "SELECT * FROM push_subs WHERE user_id=?", (user["id"],))]
    for sub in subs:
        _deliver(sub, make_payload("Берусь!", "Тестовое уведомление — всё работает!",
                                   tag="berus-test"))
    return len(subs)
