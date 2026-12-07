"""Фоновый цикл (раз в 30 сек): напоминания + авто-перенос событий + планирование
недели + сводка «дела на сегодня» (9:00).

Повторяющаяся ЗАДАЧА переезжает при выполнении (эндпоинт /done), невыполненная
остаётся в «Просрочено». Повторяющееся СОБЫТИЕ планировщик переносит сам после
наступления времени. Перенос сохраняет настенное время в TZ семьи (DST-safe).
"""
import calendar
import json
import logging
import threading
from datetime import datetime, timedelta

from app import db, push

log = logging.getLogger("berus.scheduler")

TICK_SECONDS = 30
DAILY_REMIND_HOUR = 9  # сводка «дела на сегодня» — в этот час TZ семьи
_stop = threading.Event()
_thread: threading.Thread | None = None

# SELECT items со всеми полями видимости: JOIN списка (для ACL покупок и
# независимости ACL задач) и имена/цвета создателя и исполнителя.
ITEM_SELECT = """
SELECT i.*,
       l.type       AS list_type,
       l.title      AS list_title,
       l.visibility AS list_visibility,
       l.shared_with AS list_shared_with,
       l.created_by AS list_created_by,
       cu.name  AS created_by_name,  cu.color AS created_by_color,
       au.name  AS assigned_to_name, au.color AS assigned_to_color
FROM items i
JOIN lists l ON l.id = i.list_id
LEFT JOIN users cu ON cu.id = i.created_by
LEFT JOIN users au ON au.id = i.assigned_to
"""


def remind_at_for(due_iso: str | None, offset_min: int | None) -> str | None:
    """remind_at = due_at - смещение (пресеты задаются на клиенте)."""
    if not due_iso or offset_min is None:
        return None
    return db.iso(db.parse_iso(due_iso) - timedelta(minutes=int(offset_min)))


def next_date(local: datetime, repeat: str, weekdays: list[int],
              anchor_day: int | None = None,
              interval_days: int | None = None) -> datetime:
    """Следующее вхождение строго после local (настенное время сохраняется)."""
    if repeat == "daily":
        return local + timedelta(days=1)
    if repeat == "weekly":
        wd = sorted({int(d) % 7 for d in weekdays}) if weekdays else [local.weekday()]
        for i in range(1, 8):
            cand = local + timedelta(days=i)
            if cand.weekday() in wd:
                return cand
        return local + timedelta(days=7)  # недостижимо, страховка
    if repeat == "monthly":
        year, month = local.year, local.month + 1
        if month > 12:
            month, year = 1, year + 1
        day = min(anchor_day or local.day, calendar.monthrange(year, month)[1])
        return local.replace(year=year, month=month, day=day)
    if repeat == "interval":
        # +N дней настенного времени в TZ семьи — тот же DST-safe приём, что daily
        return local + timedelta(days=max(1, int(interval_days or 1)))
    return local + timedelta(days=1)


def advance_due(due_iso: str, repeat: str, weekdays: list[int],
                anchor_day: int | None = None, after_iso: str | None = None,
                interval_days: int | None = None) -> str:
    """Следующая дата после due_at; если задан after_iso — перешагиваем и его
    (догоняем пропущенные вхождения после простоя сервера)."""
    tz = db.family_tz()
    local = db.parse_iso(due_iso).astimezone(tz)
    nxt = next_date(local, repeat, weekdays, anchor_day, interval_days)
    if after_iso:
        after_local = db.parse_iso(after_iso).astimezone(tz)
        guard = 0
        while nxt <= after_local and guard < 2000:
            nxt = next_date(nxt, repeat, weekdays, anchor_day, interval_days)
            guard += 1
    return db.iso(nxt)


def anchor_day_for(due_iso: str | None, repeat: str) -> int | None:
    if repeat == "monthly" and due_iso:
        return db.parse_iso(due_iso).astimezone(db.family_tz()).day
    return None


def tick() -> None:
    now = db.now_iso()
    with db.db() as con:
        # 1) напоминания: remind_at наступил и ещё не отправлялся.
        # ВАЖНО: до переноса событий — иначе у повторяющегося события с
        # напоминанием «в момент» (offset 0) перенос сбросил бы remind_at в
        # будущее и пуш за текущее вхождение не пришёл бы.
        rows = con.execute(
            ITEM_SELECT + " WHERE i.status='open' AND i.remind_at IS NOT NULL"
            " AND i.remind_at <= ? AND (i.last_reminded_at IS NULL"
            " OR i.last_reminded_at < i.remind_at)", (now,)).fetchall()
        for row in rows:
            item = dict(row)
            # получатель — только исполнитель; без исполнителя пуша нет,
            # но last_reminded_at проставляем всегда — иначе запись будет
            # дёргаться каждый тик
            push.notify_reminder(item)
            con.execute("UPDATE items SET last_reminded_at=? WHERE id=?", (now, item["id"]))

        # 2) повторяющиеся события: время наступило -> переносим сами
        rows = con.execute(
            ITEM_SELECT + " WHERE i.kind='event' AND i.repeat!='none'"
            " AND i.due_at IS NOT NULL AND i.due_at <= ?", (now,)).fetchall()
        for row in rows:
            item = dict(row)
            weekdays = json.loads(item["repeat_weekdays"] or "[]")
            new_due = advance_due(item["due_at"], item["repeat"], weekdays,
                                  item["repeat_anchor_day"], after_iso=now,
                                  interval_days=item["repeat_interval_days"])
            new_remind = remind_at_for(new_due, item["remind_offset_min"])
            con.execute(
                "UPDATE items SET due_at=?, remind_at=?, last_reminded_at=NULL WHERE id=?",
                (new_due, new_remind, item["id"]))
            log.info("Событие %s перенесено на %s", item["id"], new_due)

        # 3) планирование недели: в выбранные день/час (локальное время TZ семьи)
        # пуш о делах БЕЗ даты. Тихие часы 22–08 — только для этого пуша.
        local = db.utcnow().astimezone(db.family_tz())
        if not (local.hour >= 22 or local.hour < 8):
            for row in con.execute(
                    "SELECT * FROM users WHERE planning_enabled=1").fetchall():
                u = dict(row)
                # weekday(): 0=Пн..6=Вс — та же конвенция, что planning_dow
                if local.weekday() != u["planning_dow"] or local.hour != u["planning_hour"]:
                    continue
                if u["last_planning_at"]:
                    last = db.parse_iso(u["last_planning_at"]).astimezone(db.family_tz())
                    if (last.date(), last.hour) == (local.date(), local.hour):
                        continue  # в это часовое окно уже отправляли
                n = con.execute(
                    """SELECT COUNT(*) AS c FROM items i
                       JOIN lists l ON l.id = i.list_id
                       WHERE i.kind='task' AND i.status='open' AND i.due_at IS NULL
                         AND i.assigned_to=? AND l.type='tasks'""",
                    (u["id"],)).fetchone()["c"]
                if not n:
                    continue  # нечего раскладывать — пуша нет
                push.notify_planning(u["id"], n)
                con.execute("UPDATE users SET last_planning_at=? WHERE id=?",
                            (now, u["id"]))
                log.info("Планирование недели: пуш пользователю %s (%s дел без даты)",
                         u["id"], n)

        # 4) сводка «дела на сегодня»: один пуш в DAILY_REMIND_HOUR (local уже
        # вычислен шагом 3). Только открытые задачи со сроком СЕГОДНЯ —
        # просроченные не включаем. Сравнение дат — в Python по TZ семьи,
        # тем же приёмом, что urgent_open_count в push.py.
        if local.hour == DAILY_REMIND_HOUR:
            for row in con.execute(
                    "SELECT * FROM users WHERE daily_remind_enabled=1").fetchall():
                u = dict(row)
                if u["last_daily_remind_at"]:
                    last = db.parse_iso(u["last_daily_remind_at"]).astimezone(db.family_tz())
                    if last.date() == local.date():
                        continue  # сегодня уже отправляли
                rows = con.execute(
                    """SELECT i.title, i.due_at FROM items i
                       JOIN lists l ON l.id = i.list_id
                       WHERE i.kind='task' AND i.status='open' AND i.assigned_to=?
                         AND l.type='tasks' AND i.due_at IS NOT NULL
                       ORDER BY i.due_at, i.id""",
                    (u["id"],)).fetchall()
                titles = [r["title"] for r in rows
                          if db.parse_iso(r["due_at"]).astimezone(db.family_tz()).date()
                          == local.date()]
                if not titles:
                    # пусто — НЕ слать и НЕ метить: дело может появиться в этом часу
                    continue
                push.notify_daily(u["id"], titles)
                con.execute("UPDATE users SET last_daily_remind_at=? WHERE id=?",
                            (now, u["id"]))
                log.info("Дела на сегодня: пуш пользователю %s (%s дел)",
                         u["id"], len(titles))


def _loop() -> None:
    while not _stop.is_set():
        try:
            tick()
        except Exception:
            log.exception("Ошибка цикла планировщика")
        _stop.wait(TICK_SECONDS)


def start() -> None:
    global _thread
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="berus-scheduler", daemon=True)
    _thread.start()
    log.info("Планировщик запущен (цикл %s сек)", TICK_SECONDS)


def stop() -> None:
    _stop.set()
