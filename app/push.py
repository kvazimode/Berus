"""Web Push: свои VAPID-ключи, подписки, отправка (aes128gcm), 404/410 -> удаление.

Триггеры (см. README):
1. создана задача на другого           -> notify_assigned
2. создана/освобождена задача без исп. -> notify_unassigned (кнопка «Берусь»)
3. переназначение                      -> notify_assigned
4. напоминание (планировщик)           -> notify_reminder
5. задачу выполнил не создатель        -> notify_done
6. кто-то нажал «Берусь»               -> notify_taken (пуш создателю, согласовано)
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


def send_to_users(user_ids, payload: dict) -> None:
    ids = sorted({int(i) for i in user_ids})
    if not ids:
        return
    with db.db() as con:
        subs = [dict(r) for r in con.execute(
            "SELECT * FROM push_subs WHERE user_id IN (%s)" % ",".join("?" * len(ids)),
            ids)]
    for sub in subs:
        _deliver(sub, payload)


def make_payload(title: str, body: str, item_id: int | None = None,
                 take: bool = False, tag: str | None = None) -> dict:
    payload = {"title": title, "body": body, "take": bool(take)}
    if item_id is not None:
        payload["item_id"] = item_id
        payload["url"] = f"{db.BASE_URL}/?item={item_id}"
        payload["tag"] = tag or f"item-{item_id}"
    else:
        payload["url"] = db.BASE_URL + "/"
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
                  make_payload("Новая задача", body, item["id"], tag=f"item-{item['id']}"))


def notify_unassigned(item: dict, actor: dict, users: list[dict]) -> None:
    """Триггер 2: задача без исполнителя -> всем, кто видит, кроме создателя."""
    if not _is_pushable_task(item) or item.get("assigned_to"):
        return
    recipients = [u["id"] for u in acl.viewers(item, users) if u["id"] != actor["id"]]
    send_to_users(recipients, make_payload(
        "Берусь!",
        f"Новая задача без исполнителя: „{item['title']}“. Возьмётесь?",
        item["id"], take=True, tag=f"take-{item['id']}",
    ))


def notify_reminder(item: dict, users: list[dict]) -> None:
    """Триггер 4: remind_at наступил. Исполнителю; без исполнителя — всем видящим."""
    if item.get("list_type") == "shopping":
        return
    if item.get("assigned_to"):
        recipients = [item["assigned_to"]]
    else:
        recipients = [u["id"] for u in acl.viewers(item, users)]
    word = "Событие" if item.get("kind") == "event" else "Задача"
    body = f"{word}: {item['title']}"
    due = fmt_due(item.get("due_at"), item.get("is_all_day"))
    if due:
        body += f", {due}"
    send_to_users(recipients, make_payload(
        "Напоминание", body, item["id"], tag=f"remind-{item['id']}"))


def notify_done(item: dict, actor: dict) -> None:
    """Триггер 5: выполнил не создатель -> пуш создателю."""
    if not _is_pushable_task(item) or item["created_by"] == actor["id"]:
        return
    send_to_users([item["created_by"]], make_payload(
        "Задача выполнена", f"{actor['name']} выполнил(а): {item['title']}",
        item["id"], tag=f"item-{item['id']}"))


def notify_taken(item: dict, actor: dict) -> None:
    """Триггер 6 (согласован): нажали «Берусь» -> пуш создателю."""
    if not _is_pushable_task(item) or item["created_by"] == actor["id"]:
        return
    send_to_users([item["created_by"]], make_payload(
        "Берусь!", f"{actor['name']} взял(а): {item['title']}",
        item["id"], tag=f"item-{item['id']}"))


def notify_test(user: dict) -> int:
    """Тестовый пуш на все устройства пользователя. Возвращает число подписок."""
    with db.db() as con:
        subs = [dict(r) for r in con.execute(
            "SELECT * FROM push_subs WHERE user_id=?", (user["id"],))]
    for sub in subs:
        _deliver(sub, make_payload("Берусь!", "Тестовое уведомление — всё работает!",
                                   tag="berus-test"))
    return len(subs)
