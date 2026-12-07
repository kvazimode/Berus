"""Смоук-тест приёмки Берусь.

Запуск: python tests/smoke.py  (нужен httpx: pip install httpx)
Реальные пуш-сервисы не используются: push._deliver подменяется рекордером.
"""
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="berus-test-", dir="/tmp/opencode")
os.environ["BASE_URL"] = "http://testserver"
os.environ["TZ"] = "Europe/Moscow"
os.environ["ADMIN_LOGIN"] = "admin"
os.environ["ADMIN_PASSWORD"] = "admin123"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402  (зависимость pywebpush)
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402
from pywebpush import WebPushException  # noqa: E402

from app import auth, db, push, scheduler  # noqa: E402
from app.main import app  # noqa: E402

# --------------------------------------------------------------- рекордер пушей
SENT: list[tuple[int, dict]] = []  # (user_id, payload)


def fake_deliver(sub, payload):
    SENT.append((sub["user_id"], payload))
    return True


ORIGINAL_DELIVER = push._deliver  # настоящая реализация — для теста 404/410
push._deliver = fake_deliver
scheduler.start = lambda: None  # планировщиком управляем вручную через tick()

import logging  # noqa: E402
logging.getLogger("httpx").setLevel(logging.WARNING)

PASSED = 0


def ok(name, cond):
    global PASSED
    assert cond, f"ПРОВАЛ: {name}"
    PASSED += 1
    print(f"  ✔ {name}")


def recipients():
    return sorted({uid for uid, _ in SENT})


def clear():
    SENT.clear()


def iso_in(**kw):
    return db.iso(db.utcnow() + timedelta(**kw))


def login(client, login_, password):
    r = client.post("/api/login", json={"login": login_, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def migration_v04_check():
    """Миграция v0.4 на отдельной БД: старые задачи нормализуются, события целы."""
    print("== миграция v0.4 (отдельная БД) ==")
    orig_dir, orig_path = db.DATA_DIR, db.DB_PATH
    tmp = Path(tempfile.mkdtemp(prefix="berus-mig-", dir="/tmp/opencode"))
    db.DATA_DIR, db.DB_PATH = tmp, tmp / "berus.db"
    try:
        with db.db() as con:
            con.executescript(db.MIGRATIONS[0][1])
            con.executescript(db.MIGRATIONS[1][1])
            con.execute("PRAGMA user_version=2")
            con.execute("INSERT INTO users(name, login, pass_hash, color, is_admin, created_at)"
                        " VALUES('Старый', 'old', 'x', '#3b82f6', 0, ?)", (db.now_iso(),))
            con.execute("INSERT INTO lists(title, type, visibility, shared_with, created_by, created_at)"
                        " VALUES('Дела', 'tasks', 'everyone', '[]', 1, ?)", (db.now_iso(),))
            con.execute("""INSERT INTO items(list_id, kind, title, due_at, is_all_day,
                             remind_at, remind_offset_min, repeat, created_by, created_at)
                           VALUES(1, 'task', 'Старая задача', '2026-12-05T14:30:00Z', 0,
                             '2026-12-05T13:30:00Z', 60, 'none', 1, ?)""", (db.now_iso(),))
            con.execute("""INSERT INTO items(list_id, kind, title, due_at, is_all_day,
                             remind_at, remind_offset_min, repeat, created_by, created_at)
                           VALUES(1, 'event', 'Старое событие', '2026-12-05T14:30:00Z', 0,
                             '2026-12-05T13:30:00Z', 60, 'none', 1, ?)""", (db.now_iso(),))
        db.init_db()
        with db.db() as con:
            t = dict(con.execute("SELECT * FROM items WHERE kind='task'").fetchone())
            e = dict(con.execute("SELECT * FROM items WHERE kind='event'").fetchone())
            ver = con.execute("PRAGMA user_version").fetchone()[0]
        ok("миграция: задача -> полночь того же дня в TZ семьи (Москва UTC+3)",
           t["due_at"] == "2026-12-04T21:00:00Z" and t["is_all_day"] == 1)
        ok("миграция: напоминания задачи убраны",
           t["remind_at"] is None and t["remind_offset_min"] is None)
        ok("миграция: событие не тронуто",
           e["due_at"] == "2026-12-05T14:30:00Z" and e["remind_at"] == "2026-12-05T13:30:00Z"
           and e["remind_offset_min"] == 60 and e["is_all_day"] == 0)
        ok("миграция: repeat_interval_days добавлен, user_version=5",
           "repeat_interval_days" in t and t["repeat_interval_days"] is None and ver == 5)
        db.init_db()  # повторный прогон — идемпотентность
        with db.db() as con:
            t2 = dict(con.execute("SELECT * FROM items WHERE kind='task'").fetchone())
            n = con.execute("SELECT COUNT(*) AS c FROM items").fetchone()["c"]
        ok("миграция идемпотентна, строки не потеряны", t2 == t and n == 2)
    finally:
        db.DATA_DIR, db.DB_PATH = orig_dir, orig_path


def main():
    migration_v04_check()
    with TestClient(app) as admin:
        mama, papa = TestClient(app), TestClient(app)
        anon = TestClient(app)

        print("== статика и PWA ==")
        r = admin.get("/")
        ok("index отдаётся и содержит «Берусь»", r.status_code == 200 and "Берусь" in r.text)
        ok("sw.js отдаётся, кнопка «Берусь» на месте",
           admin.get("/sw.js").status_code == 200 and "Берусь" in admin.get("/sw.js").text)
        mf = admin.get("/manifest.json").json()
        ok("manifest name/short_name = Берусь!", mf["name"] == "Берусь!" and mf["short_name"] == "Берусь!")
        ok("manifest display standalone, scope /", mf["display"] == "standalone" and mf["scope"] == "/")
        ok("manifest: тёмный нативный сплэш",
           mf["background_color"] == "#12141c" and mf["theme_color"] == "#12141c")
        ok("manifest: splash any + maskable v3 раздельно",
           {(i["src"], i["sizes"], i["purpose"]) for i in mf["icons"]}
           == {("/icons/icon-splash-192-v3.png", "192x192", "any"),
               ("/icons/icon-splash-512-v3.png", "512x512", "any"),
               ("/icons/icon-maskable-192-v3.png", "192x192", "maskable"),
               ("/icons/icon-maskable-512-v3.png", "512x512", "maskable")})
        ok("boot-сплэш в index (инлайн-стиль + div)",
           'id="boot-splash"' in r.text and "#boot-splash" in r.text)
        ok("index: лого/boot-сплэш на full-bleed maskable-иконке",
           r.text.count("/icons/icon-maskable-192.png") == 4)
        swt = admin.get("/sw.js").text
        cache_ver = int(swt.split("berus-shell-v")[1].split("'")[0])
        ok("sw: кэш-shell bumped (>= v17)", cache_ver >= 17)
        ok("sw: v3-иконки в прекэше",
           "'/icons/icon-splash-512-v3.png'" in swt and "'/icons/icon-maskable-512-v3.png'" in swt)
        ok("sw: ядро stale-while-revalidate", "function swr(" in swt)
        ok("sw: sw.js/manifest.json no-cache", "const NO_CACHE = ['/sw.js', '/manifest.json']" in swt)
        ok("alpine вендорен", admin.get("/vendor/alpine.min.js").status_code == 200)
        for icon in ("icon-192.png", "icon-512.png", "icon-192-v2.png", "icon-512-v2.png",
                     "icon-splash-192-v3.png", "icon-splash-512-v3.png",
                     "icon-maskable-192-v3.png", "icon-maskable-512-v3.png",
                     "icon-maskable-192.png", "icon-maskable-512.png", "badge-96.png"):
            ok(f"иконка {icon}", admin.get(f"/icons/{icon}").status_code == 200)
        ok("health", admin.get("/api/health").json()["ok"] is True)

        print("== вход и люди ==")
        ok("неверный пароль -> 401",
           admin.post("/api/login", json={"login": "admin", "password": "no"}).status_code == 401)
        login(admin, "admin", "admin123")
        me = admin.get("/api/me").json()
        admin_id = me["id"]
        ok("админ создан при первом запуске", me["is_admin"] and me["login"] == "admin")
        u_mama = admin.post("/api/users", json={"name": "Мама", "login": "mama", "password": "mama123"}).json()
        u_papa = admin.post("/api/users", json={"name": "Папа", "login": "papa", "password": "papa123"}).json()
        ok("дубликат логина -> 409",
           admin.post("/api/users", json={"name": "X", "login": "mama", "password": "xxxx"}).status_code == 409)
        login(mama, "mama", "mama123")
        login(papa, "papa", "papa123")
        ok("не-админ не видит логины", "login" not in mama.get("/api/users").json()[0])
        ok("админ видит логины", "login" in admin.get("/api/users").json()[0])
        ok("не-админ не может добавлять людей",
           mama.post("/api/users", json={"name": "X", "login": "x", "password": "xxxx"}).status_code == 403)
        lists = admin.get("/api/lists").json()
        ok("списки по умолчанию созданы",
           any(l["title"] == "Общие дела" and l["type"] == "tasks" for l in lists)
           and any(l["type"] == "shopping" for l in lists))
        tasks_list = next(l for l in lists if l["type"] == "tasks")
        shop_list = next(l for l in lists if l["type"] == "shopping")

        # фейковые подписки всем — чтобы рекордер видел получателей пушей
        def register_sub(client, login_):
            r = client.post("/api/push/subscribe", json={
                "endpoint": f"https://push.example.com/sub-{login_}",
                "keys": {"p256dh": "BP" + "a" * 85, "auth": "x" * 22},
                "label": f"{login_} · Chrome"})
            assert r.status_code == 200, r.text
        register_sub(admin, "admin")
        register_sub(mama, "mama")
        register_sub(papa, "papa")
        clear()
        # планирование недели (Вс 18:00) и сводка на сегодня (9:00) по умолчанию
        # включены — глушим, чтобы scheduler.tick() ниже не слал фоновые пуши
        # в зависимости от дня/часа запуска; отдельные секции в конце проверяют
        # оба механизма с подменённым временем
        with db.db() as con:
            con.execute("UPDATE users SET planning_enabled=0, daily_remind_enabled=0")

        print("== cookie: HttpOnly, Secure по X-Forwarded-Proto, скольжение ==")
        c2 = TestClient(app)
        r = c2.post("/api/login", json={"login": "mama", "password": "mama123"},
                    headers={"X-Forwarded-Proto": "https"})
        cookie = r.headers.get("set-cookie", "")
        ok("HttpOnly", "HttpOnly" in cookie)
        ok("Secure за https-прокси", "Secure" in cookie)
        ok("SameSite=Lax", "SameSite=lax" in cookie.lower() or "samesite=lax" in cookie.lower())
        r2 = c2.post("/api/login", json={"login": "mama", "password": "mama123"})
        ok("без https Secure нет", "Secure" not in r2.headers.get("set-cookie", ""))
        # старая cookie (>1 дня, но <90 дней) -> должна продлиться
        old = int(time.time()) - 2 * 86400
        with mock.patch.object(TimestampSigner, "get_timestamp", return_value=old):
            token = auth._get_serializer().dumps({"uid": u_mama["id"]})
        c3 = TestClient(app)
        c3.cookies.set(auth.COOKIE_NAME, token)
        r = c3.get("/api/me")
        ok("скользящая сессия продлевается", r.status_code == 200 and "set-cookie" in r.headers)
        # просроченная (>90 дней) -> 401
        expired = int(time.time()) - 91 * 86400
        with mock.patch.object(TimestampSigner, "get_timestamp", return_value=expired):
            token = auth._get_serializer().dumps({"uid": u_mama["id"]})
        c4 = TestClient(app)
        c4.cookies.set(auth.COOKIE_NAME, token)
        ok("сессия >90 дней -> 401", c4.get("/api/me").status_code == 401)

        print("== триггер 1: задача на другого ==")
        clear()
        due = iso_in(days=1)
        it = mama.post("/api/items", json={"title": "Записать к врачу", "assigned_to": u_papa["id"],
                                           "due_at": due, "remind_offset_min": None}).json()
        ok("пуш только исполнителю", recipients() == [u_papa["id"]])
        ok("текст «{создатель}: {название}, {срок}»",
           SENT[0][1]["body"].startswith("Мама: Записать к врачу, ") and "завтра" in SENT[0][1]["body"])
        ok("deep-link ведёт на задачу", SENT[0][1]["url"] == f"http://testserver/?item={it['id']}")
        ok("кнопки «Берусь» нет", SENT[0][1]["take"] is False)

        print("== приёмка 1: задача на себя -> без пуша ==")
        clear()
        mama.post("/api/items", json={"title": "Моя личная", "assigned_to": u_mama["id"]})
        ok("пушей нет", not SENT)

        print("== триггер 2 + приёмка 3: без исполнителя -> «Возьмётесь?» + Берусь ==")
        clear()
        it_free = mama.post("/api/items", json={"title": "Помыть окна"}).json()
        ok("пуш всем видящим кроме автора", recipients() == sorted([admin_id, u_papa["id"]]))
        ok("текст и кнопка", "Возьмётесь?" in SENT[0][1]["body"] and SENT[0][1]["take"] is True)
        clear()
        r = papa.post(f"/api/items/{it_free['id']}/take")
        ok("take назначает на нажавшего", r.status_code == 200 and r.json()["assigned_to"] == u_papa["id"])
        ok("триггер 6: пуш создателю «взял(а)», себе не шлёт",
           recipients() == [u_mama["id"]] and SENT[0][1]["body"].startswith("Папа взял(а):"))
        ok("повторный take -> 409", papa.post(f"/api/items/{it_free['id']}/take").status_code == 409)
        ok("take без сессии -> 401", anon.post(f"/api/items/{it_free['id']}/take").status_code == 401)

        print("== приёмка 4: private ==")
        clear()
        it_priv = mama.post("/api/items", json={"title": "Сюрприз", "visibility": "private"}).json()
        ok("приватная без исполнителя: пушей нет (видит только автор)", not SENT)
        ok("папа не видит", all(i["id"] != it_priv["id"] for i in papa.get("/api/items").json()))
        ok("мама видит", any(i["id"] == it_priv["id"] for i in mama.get("/api/items").json()))
        clear()
        r = mama.patch(f"/api/items/{it_priv['id']}", json={"assigned_to": u_papa["id"]})
        ok("после назначения видит исполнитель",
           any(i["id"] == it_priv["id"] for i in papa.get("/api/items").json()))
        ok("триггер 3: пуш новому исполнителю", recipients() == [u_papa["id"]])
        ok("админ приватную не видит", all(i["id"] != it_priv["id"] for i in admin.get("/api/items").json()))

        print("== приёмка 5: selected ==")
        it_sel = mama.post("/api/items", json={"title": "Только своим", "visibility": "selected",
                                               "shared_with": [u_papa["id"]]}).json()
        ok("выбранный видит", any(i["id"] == it_sel["id"] for i in papa.get("/api/items").json()))
        ok("невыбранный не видит", all(i["id"] != it_sel["id"] for i in admin.get("/api/items").json()))

        print("== приёмка 13: видимость списка не ограничивает задачу ==")
        priv_list = mama.post("/api/lists", json={"title": "Мамин список", "type": "tasks",
                                                  "visibility": "private"}).json()
        it_in_priv = mama.post("/api/items", json={"title": "Видна всем", "list_id": priv_list["id"],
                                                   "visibility": "everyone"}).json()
        ok("папа не видит список", all(l["id"] != priv_list["id"] for l in papa.get("/api/lists").json()))
        ok("папа видит задачу из невидимого списка (лента)",
           any(i["id"] == it_in_priv["id"] for i in papa.get("/api/items").json()))
        ok("папа видит задачу в синке",
           any(i["id"] == it_in_priv["id"] for i in papa.get("/api/sync").json()["items"]))

        print("== напоминания (приёмка 6, 7) ==")
        clear()
        ev = mama.post("/api/items", json={"title": "Спектакль", "kind": "event",
                                           "due_at": iso_in(minutes=50), "remind_offset_min": 60}).json()
        ok("remind_at = due - 1ч (в прошлом для теста)", ev["remind_at"] < db.now_iso())
        ok("событие без чекбокса: done -> 400",
           papa.post(f"/api/items/{ev['id']}/done", json={"done": True}).status_code == 400)
        scheduler.tick()
        ok("событие без исполнителя: пуша нет никому", not SENT)
        with db.db() as con:
            lr = con.execute("SELECT last_reminded_at FROM items WHERE id=?",
                             (ev["id"],)).fetchone()["last_reminded_at"]
        ok("last_reminded_at проставлен даже без получателей", lr is not None)
        clear()
        scheduler.tick()
        ok("повторно не напоминает (last_reminded_at)", not SENT)
        clear()
        t_rem = mama.post("/api/items", json={"title": "Позвонить", "assigned_to": u_papa["id"],
                                              "due_at": iso_in(minutes=30), "remind_offset_min": 60}).json()
        ok("v0.4: задача без времени и напоминания (форс на create)",
           t_rem["is_all_day"] is True and t_rem["remind_at"] is None
           and t_rem["remind_offset_min"] is None)
        clear()  # отсекаем пуш назначения (триггер 1)
        scheduler.tick()
        ok("v0.4: напоминание по задаче не приходит", not SENT)
        ev_rem = mama.post("/api/items", json={"title": "Приём врача", "kind": "event",
                                               "assigned_to": u_papa["id"],
                                               "due_at": iso_in(minutes=30), "remind_offset_min": 60}).json()
        scheduler.tick()
        ok("напоминание события — только исполнителю", recipients() == [u_papa["id"]])
        ok("текст напоминания", SENT[0][1]["title"] == "Напоминание" and "Приём врача" in SENT[0][1]["body"])

        print("== приёмка 8: повторяющаяся задача ==")
        clear()
        t_daily = mama.post("/api/items", json={"title": "Таблетки", "assigned_to": u_papa["id"],
                                                "due_at": iso_in(days=-1), "repeat": "daily",
                                                "remind_offset_min": None}).json()
        clear()  # отсекаем пуш назначения (триггер 1)
        r = papa.post(f"/api/items/{t_daily['id']}/done", json={"done": True}).json()
        ok("статус снова open", r["status"] == "open")
        ok("переехала в будущее", r["due_at"] > db.now_iso())
        ok("done_by/done_at перезаписаны", r["done_by"] == u_papa["id"] and r["done_at"])
        ok("триггер 5: пуш создателю", recipients() == [u_mama["id"]]
           and SENT[0][1]["body"].startswith("Папа выполнил(а):"))
        # weekly: прошлый понедельник (10:00 в TZ семьи) -> следующий понедельник
        local_now = db.utcnow().astimezone(db.family_tz())
        last_mon = (local_now - timedelta(days=local_now.weekday() + 7)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        t_weekly = mama.post("/api/items", json={"title": "Мусор", "due_at": db.iso(last_mon),
                                                 "repeat": "weekly", "repeat_weekdays": [0],
                                                 "remind_offset_min": None}).json()
        r = mama.post(f"/api/items/{t_weekly['id']}/done", json={"done": True}).json()
        nxt = db.parse_iso(r["due_at"]).astimezone(db.family_tz())
        ok("weekly переехал на понедельник в будущем", nxt.weekday() == 0 and r["due_at"] > db.now_iso())
        # monthly: якорь 31 не сползает (31 дек -> 31 янв -> 28 фев -> 31 мар).
        # v0.4: задача нормализуется к полуночи TZ семьи (Москва UTC+3):
        # 31 дек 00:00 MSK = 30 дек 21:00Z и т.д.
        t_month = mama.post("/api/items", json={"title": "31-го", "due_at": "2026-12-31T09:00:00Z",
                                                "repeat": "monthly", "remind_offset_min": None}).json()
        r1 = mama.post(f"/api/items/{t_month['id']}/done", json={"done": True}).json()
        r2 = mama.post(f"/api/items/{t_month['id']}/done", json={"done": True}).json()
        r3 = mama.post(f"/api/items/{t_month['id']}/done", json={"done": True}).json()
        ok("monthly 31->31->28->31 (якорь сохранён)",
           r1["due_at"] == "2027-01-30T21:00:00Z" and r2["due_at"] == "2027-02-27T21:00:00Z"
           and r3["due_at"] == "2027-03-30T21:00:00Z")
        # правка названия не сбрасывает якорь
        mama.patch(f"/api/items/{t_month['id']}", json={"title": "31-го (правка)"})
        r4 = mama.post(f"/api/items/{t_month['id']}/done", json={"done": True}).json()
        ok("якорь жив после правки", r4["due_at"] == "2027-04-29T21:00:00Z")

        print("== приёмка 9: повторяющееся событие переносится само ==")
        clear()
        ev_daily = mama.post("/api/items", json={"title": "Зарядка", "kind": "event",
                                                 "due_at": iso_in(days=-1), "repeat": "daily",
                                                 "remind_offset_min": None}).json()
        scheduler.tick()
        synced = next(i for i in mama.get("/api/items").json() if i["id"] == ev_daily["id"])
        ok("событие само переехало в будущее", synced["due_at"] > db.now_iso())
        ok("remind_at пересчитан", synced["remind_at"] == scheduler.remind_at_for(synced["due_at"], None))
        ok("last_reminded_at сброшен", synced["last_reminded_at"] is None)
        ok("пушей при переносе нет (без напоминания)", not SENT)
        # регресс: повторяющееся событие с напоминанием «в момент» (offset 0)
        clear()
        ev0 = mama.post("/api/items", json={"title": "Зарядка в момент", "kind": "event",
                                            "assigned_to": u_papa["id"],
                                            "due_at": iso_in(minutes=-1), "repeat": "daily",
                                            "remind_offset_min": 0}).json()
        scheduler.tick()
        ok("offset 0: напоминание сработало до переноса",
           any(p["title"] == "Напоминание" and "Зарядка в момент" in p["body"] for _, p in SENT))
        ok("offset 0: получатель — только исполнитель", recipients() == [u_papa["id"]])
        synced0 = next(i for i in mama.get("/api/items").json() if i["id"] == ev0["id"])
        ok("offset 0: событие всё равно переехало", synced0["due_at"] > db.now_iso())

        print("== приёмка 10: покупки без пушей ==")
        clear()
        shop_it = mama.post("/api/items", json={"title": "Молоко", "list_id": shop_list["id"]}).json()
        ok("создание пункта покупок без пуша", not SENT)
        ok("пункт покупок не в ленте дел", all(i["id"] != shop_it["id"] for i in mama.get("/api/items").json()))
        ok("пункт покупок в синке отдельным блоком",
           any(i["id"] == shop_it["id"] for i in mama.get("/api/sync").json()["shopping"]))
        papa.post(f"/api/items/{shop_it['id']}/done", json={"done": True})
        ok("чекбокс покупок без пуша", not SENT)
        r = mama.delete(f"/api/lists/{shop_list['id']}/items/done")
        ok("«убрать купленное» удаляет", r.json()["deleted"] == 1)
        # видимость покупок наследуется от списка
        priv_shop = mama.post("/api/lists", json={"title": "Личные покупки", "type": "shopping",
                                                  "visibility": "private"}).json()
        ps_it = mama.post("/api/items", json={"title": "Секрет", "list_id": priv_shop["id"]}).json()
        ok("приватный список покупок: папа не видит пункты",
           all(i["id"] != ps_it["id"] for i in papa.get("/api/sync").json()["shopping"]))
        ok("мама видит", any(i["id"] == ps_it["id"] for i in mama.get("/api/sync").json()["shopping"]))

        print("== приёмка 11: записки ==")
        clear()
        note = mama.post("/api/notes", json={"title": "Wifi", "body": "пароль: ромашка"}).json()
        ok("создание записки без пуша", not SENT)
        ok("записка видна всем", any(n["id"] == note["id"] for n in papa.get("/api/notes").json()))
        r = papa.patch(f"/api/notes/{note['id']}", json={"body": "пароль: василёк"})
        ok("коллаборативная правка любым видящим", r.status_code == 200 and r.json()["updated_by"] == u_papa["id"])
        ok("создатель по-прежнему видит", any(n["id"] == note["id"] for n in mama.get("/api/notes").json()))
        priv_note = mama.post("/api/notes", json={"title": "Личное", "body": "тсc", "visibility": "private"}).json()
        ok("приватная записка не видна папе", all(n["id"] != priv_note["id"] for n in papa.get("/api/notes").json()))
        ok("правка записки без пуша", not SENT)

        print("== триггер 5: завершение создателем -> без пуша ==")
        clear()
        t_own = mama.post("/api/items", json={"title": "Своя задача", "assigned_to": u_mama["id"]}).json()
        mama.post(f"/api/items/{t_own['id']}/done", json={"done": True})
        ok("сам завершил — пуша нет", not SENT)
        r = mama.post(f"/api/items/{t_own['id']}/done", json={"done": False}).json()
        ok("снятие галочки возвращает в работу", r["status"] == "open" and r["done_by"] is None)

        print("== переназначение и освобождение ==")
        clear()
        t_re = mama.post("/api/items", json={"title": "Переназначить", "assigned_to": u_papa["id"]}).json()
        clear()
        mama.patch(f"/api/items/{t_re['id']}", json={"assigned_to": u_mama["id"]})
        ok("назначение на себя — без пуша", not SENT)
        clear()
        mama.patch(f"/api/items/{t_re['id']}", json={"assigned_to": None})
        ok("освобождение -> «Возьмётесь?» всем кроме автора",
           recipients() == sorted([admin_id, u_papa["id"]])
           and SENT[0][1]["take"] is True)
        clear()
        mama.patch(f"/api/items/{t_re['id']}", json={"title": "Просто правка"})
        ok("обычная правка без пуша", not SENT)

        print("== права v0.2: автор+исполнитель; прочие видящие — чтение ==")
        ok("видящий-не-автор не редактирует (403)",
           papa.patch(f"/api/items/{it_in_priv['id']}", json={"title": "x"}).status_code == 403)
        ok("видящий-не-автор не удаляет (403)",
           papa.delete(f"/api/items/{it_sel['id']}").status_code == 403)
        ok("видящий-не-автор не выполняет (403)",
           papa.post(f"/api/items/{it_sel['id']}/done", json={"done": True}).status_code == 403)
        ok("невидящий не редактирует (404)",
           admin.patch(f"/api/items/{it_priv['id']}", json={"title": "x"}).status_code == 404)
        t_assign = mama.post("/api/items", json={"title": "На папу", "assigned_to": u_papa["id"]}).json()
        ok("исполнитель редактирует",
           papa.patch(f"/api/items/{t_assign['id']}", json={"description": "опис"}).status_code == 200)
        ok("исполнитель выполняет",
           papa.post(f"/api/items/{t_assign['id']}/done", json={"done": True}).status_code == 200)
        ok("автор редактирует своё",
           mama.patch(f"/api/items/{it_in_priv['id']}", json={"title": "Мама поправила"}).status_code == 200)
        t_take = mama.post("/api/items", json={"title": "Свободная"}).json()
        ok("take доступен видящему-не-автору",
           papa.post(f"/api/items/{t_take['id']}/take").status_code == 200)
        shop_it2 = mama.post("/api/items", json={"title": "Сыр", "list_id": shop_list["id"]}).json()
        ok("покупки коллаборативны: видящий отмечает",
           papa.post(f"/api/items/{shop_it2['id']}/done", json={"done": True}).status_code == 200)

        print("== v0.2: assignable (скрытый технический админ) ==")
        ul = admin.get("/api/users").json()
        admin_u = next(u for u in ul if u["login"] == "admin")
        ok("бутстрап-админ assignable=false", admin_u["assignable"] is False)
        ok("обычные пользователи assignable=true",
           all(u["assignable"] for u in ul if u["login"] != "admin"))
        r = admin.patch(f"/api/users/{u_mama['id']}", json={"assignable": False})
        ok("переключатель assignable работает", r.json()["assignable"] is False)
        admin.patch(f"/api/users/{u_mama['id']}", json={"assignable": True})
        t_hidden = mama.post("/api/items", json={"title": "На админа", "assigned_to": admin_u["id"]}).json()
        ok("задача на скрытого исполнителя видна, имя сохранено",
           any(i["id"] == t_hidden["id"] and i["assigned_to_name"] == "Админ"
               for i in mama.get("/api/items").json()))
        ok("не-админ не меняет assignable (403)",
           papa.patch(f"/api/users/{u_mama['id']}", json={"assignable": False}).status_code == 403)

        print("== v0.2: описание при создании и правке ==")
        d_it = mama.post("/api/items", json={"title": "С описанием", "description": "строка1\nстрока2"}).json()
        ok("description сохраняется при создании", d_it["description"] == "строка1\nстрока2")
        mama.patch(f"/api/items/{d_it['id']}", json={"description": "новое\nописание"})
        got = next(i for i in mama.get("/api/items").json() if i["id"] == d_it["id"])
        ok("description переживает правку и переоткрытие", got["description"] == "новое\nописание")

        print("== v0.2: имя «Берусь!» в пушах, кнопка «Берусь» ==")
        clear()
        mama.post("/api/items", json={"title": "Имя в пуше"})
        ok("триггер 2 title=Берусь!", SENT[0][1]["title"] == "Берусь!")
        ok("кнопка take остаётся (в SW title=Берусь)", SENT[0][1]["take"] is True)

        print("== напоминание: пресеты ==")
        t0 = mama.post("/api/items", json={"title": "В момент", "kind": "event",
                                           "due_at": "2027-06-01T12:00:00Z",
                                           "remind_offset_min": 0}).json()
        ok("offset 0: remind == due", t0["remind_at"] == t0["due_at"])
        tn = mama.post("/api/items", json={"title": "Без напоминания", "due_at": "2027-06-01T12:00:00Z",
                                           "remind_offset_min": None}).json()
        ok("null: remind_at пуст", tn["remind_at"] is None)
        tad = mama.post("/api/items", json={"title": "Весь день", "kind": "event",
                                            "due_at": "2027-06-01T15:30:00Z", "is_all_day": True}).json()
        ok("весь день -> полночь в TZ семьи (Москва UTC+3)", tad["due_at"] == "2027-05-31T21:00:00Z")

        print("== приёмка 12: подписки и тестовый пуш ==")
        clear()
        subs = papa.get("/api/push/subs").json()
        ok("список устройств", len(subs) == 1 and subs[0]["label"] == "papa · Chrome")
        r = papa.post("/api/push/test")
        ok("тестовый пуш отправлен", r.status_code == 200 and r.json()["sent"] == 1)
        ok("текст тестового пуша", SENT[-1][1]["title"] == "Берусь!" and "Тестовое" in SENT[-1][1]["body"])
        admin.post("/api/users", json={"name": "Кид", "login": "kid", "password": "kid123"})
        kid = TestClient(app)
        login(kid, "kid", "kid123")
        ok("тестовый пуш без подписок -> 400", kid.post("/api/push/test").status_code == 400)
        ok("vapid key отдаётся", len(admin.get("/api/push/key").json()["public_key"]) > 80)
        # общее семейное устройство: endpoint папы переподписан мамой
        sub = {"endpoint": "https://push.example.com/sub-papa",
               "keys": {"p256dh": "BP" + "a" * 85, "auth": "x" * 22}, "label": "Общий · Chrome"}
        mama.post("/api/push/subscribe", json=sub)
        ok("endpoint переехал к маме", len(papa.get("/api/push/subs").json()) == 0
           and len(mama.get("/api/push/subs").json()) == 2)
        moved = next(s for s in mama.get("/api/push/subs").json() if s["endpoint"] == sub["endpoint"])
        ok("удаление подписки", mama.delete(f"/api/push/subs/{moved['id']}").status_code == 200)

        print("== 404/410 -> удаление подписки (юнит) ==")
        papa.post("/api/push/subscribe", json=sub)
        with db.db() as con:
            sub_row = dict(con.execute("SELECT * FROM push_subs WHERE endpoint=?",
                                       (sub["endpoint"],)).fetchone())

        def raise_410(*a, **kw):
            resp = requests.Response()
            resp.status_code = 410
            raise WebPushException("gone", response=resp)

        with mock.patch.object(push, "webpush", side_effect=raise_410):
            ORIGINAL_DELIVER(sub_row, {"title": "x"})
        with db.db() as con:
            gone = con.execute("SELECT 1 FROM push_subs WHERE id=?", (sub_row["id"],)).fetchone()
        ok("подписка удалена после 410", gone is None)

        print("== смена пароля ==")
        r = mama.post("/api/me/password", json={"old_password": "wrong", "new_password": "new123"})
        ok("неверный старый пароль -> 400", r.status_code == 400)
        ok("смена своего пароля", mama.post("/api/me/password",
                                           json={"old_password": "mama123", "new_password": "new123"}).status_code == 200)
        c5 = TestClient(app)
        ok("старый пароль больше не входит",
           c5.post("/api/login", json={"login": "mama", "password": "mama123"}).status_code == 401)
        login(c5, "mama", "new123")
        ok("админ сбросил пароль папы",
           admin.post(f"/api/users/{u_papa['id']}/password", json={"password": "reset123"}).status_code == 200)
        c6 = TestClient(app)
        login(c6, "papa", "reset123")

        print("== задача на себя: видимость как прислал клиент (дефолт «Только мне» — в UI) ==")
        clear()
        it_self = mama.post("/api/items", json={"title": "Себе с видимостью", "assigned_to": u_mama["id"],
                                                "visibility": "everyone",
                                                "shared_with": [u_papa["id"]]}).json()
        ok("create не форсит: явный everyone и shared_with сохраняются",
           it_self["visibility"] == "everyone" and it_self["shared_with"] == [u_papa["id"]])
        ok("папа видит задачу на себя с everyone",
           any(i["id"] == it_self["id"] for i in papa.get("/api/items").json()))
        ok("пушей нет (на себя)", not SENT)
        it_self_priv = mama.post("/api/items", json={"title": "Себе приватная",
                                                     "assigned_to": u_mama["id"],
                                                     "visibility": "private"}).json()
        ok("private на себя сохраняется", it_self_priv["visibility"] == "private")
        ok("папа не видит приватную задачу на себя",
           all(i["id"] != it_self_priv["id"] for i in papa.get("/api/items").json()))
        ok("мама видит свою (private -> замок в ленте)",
           any(i["id"] == it_self_priv["id"] and i["visibility"] == "private"
               for i in mama.get("/api/items").json()))
        clear()
        it_other = mama.post("/api/items", json={"title": "Сначала на папу",
                                                 "assigned_to": u_papa["id"]}).json()
        clear()
        r = mama.patch(f"/api/items/{it_other['id']}",
                       json={"assigned_to": u_mama["id"], "visibility": "everyone"})
        ok("patch не форсит: явный everyone уважается",
           r.json()["visibility"] == "everyone" and r.json()["assigned_to"] == u_mama["id"])
        ok("после patch задача видна папе",
           any(i["id"] == it_other["id"] for i in papa.get("/api/items").json()))
        ok("переназначение на себя без пуша", not SENT)

        print("== видимость: private на другого / свободная всем ==")
        clear()
        it_other_priv = mama.post("/api/items", json={"title": "На папу приватная",
                                                      "assigned_to": u_papa["id"],
                                                      "visibility": "private"}).json()
        ok("create: private на другого не форсится в everyone",
           it_other_priv["visibility"] == "private")
        ok("исполнитель видит приватную задачу",
           any(i["id"] == it_other_priv["id"] for i in papa.get("/api/items").json()))
        ok("прочие не видят приватную задачу",
           all(i["id"] != it_other_priv["id"] for i in admin.get("/api/items").json()))
        clear()
        register_sub(papa, "papa")  # подписка папы удалена в 404/410-тесте выше
        it_none_everyone = mama.post("/api/items", json={"title": "Свободная всем",
                                                         "assigned_to": None,
                                                         "visibility": "everyone"}).json()
        ok("create: без исполнителя + everyone -> «Возьмётесь?» другим",
           recipients() == sorted([admin_id, u_papa["id"]])
           and SENT[0][1]["take"] is True)

        print("== v0.4: build-версии шелла ==")
        expected = admin.get("/api/config").json()["build"]
        ok("config: build — реальный идентификатор, не литерал",
           bool(expected) and "BUILD_STRING" not in expected)
        r = admin.get("/")
        ok("index: ?v=<build> подставлен, литерала нет",
           f"?v={expected}" in r.text and "BUILD_STRING" not in r.text)
        ok("index: /index.html тоже с подстановкой",
           f"?v={expected}" in admin.get("/index.html").text)
        ok("index: Cache-Control no-cache", "no-cache" in r.headers.get("cache-control", ""))
        r = admin.get("/app.js")
        ok("app.js: const BUILD = build из config",
           f"const BUILD = '{expected}'" in r.text and "BUILD_STRING" not in r.text)
        ok("app.js: content-type javascript",
           r.headers["content-type"].startswith("application/javascript"))
        ok("DATA_DIR/BUILD дублирует текущий build",
           (Path(os.environ["DATA_DIR"]) / "BUILD").read_text(encoding="utf-8").strip() == expected)
        with mock.patch.dict(os.environ, {"BUILD": "test-build-123"}):
            ok("env BUILD перекрывает вычисление",
               admin.get("/api/config").json()["build"] == "test-build-123")
            ok("index: ?v= из env", "?v=test-build-123" in admin.get("/").text)
            ok("app.js: BUILD из env", "const BUILD = 'test-build-123'" in admin.get("/app.js").text)
        ok("после снятия env — снова вычисленный build",
           admin.get("/api/config").json()["build"] == expected)
        # fallback без env: идентификатор из mtime шелла, меняется при правке шелла
        from app import main as main_mod
        tmp_shell = Path(tempfile.mkdtemp(prefix="berus-build-", dir="/tmp/opencode")) / "app.js"
        tmp_shell.write_text("x", encoding="utf-8")
        os.utime(tmp_shell, (1_700_000_000, 1_700_000_000))
        with mock.patch.object(main_mod, "SHELL_FILES", (tmp_shell,)):
            b1 = main_mod.build_string()
            os.utime(tmp_shell, (1_700_000_060, 1_700_000_060))
            b2 = main_mod.build_string()
        ok("mtime шелла задаёт build id (UTC дата-время)",
           b1 == datetime.fromtimestamp(1_700_000_000, timezone.utc).strftime("%Y%m%d-%H%M%S")
           and b2 != b1)
        ok("пересчёт после mock — снова build шелла",
           admin.get("/api/config").json()["build"] == expected)

        print("== v0.4: семантика задачи — только дата ==")
        clear()
        t_sem = mama.post("/api/items", json={"title": "С временем", "due_at": "2027-06-01T15:45:00Z",
                                              "is_all_day": False, "remind_offset_min": 15}).json()
        clear()  # отсекаем пуш «без исполнителя» (триггер 2)
        ok("create форсит: весь день, без напоминания",
           t_sem["is_all_day"] is True and t_sem["remind_at"] is None
           and t_sem["remind_offset_min"] is None)
        ok("create: due -> полночь того же дня в TZ семьи", t_sem["due_at"] == "2027-05-31T21:00:00Z")
        r = mama.patch(f"/api/items/{t_sem['id']}",
                       json={"due_at": "2027-06-02T10:20:00Z", "remind_offset_min": 0}).json()
        ok("patch форсит: напоминание не возвращается, due — полночь",
           r["remind_at"] is None and r["remind_offset_min"] is None
           and r["due_at"] == "2027-06-01T21:00:00Z")
        r = mama.patch(f"/api/items/{t_sem['id']}",
                       json={"kind": "event", "is_all_day": False,
                             "due_at": "2027-06-01T15:45:00Z", "remind_offset_min": 60}).json()
        ok("смена task->event: время и напоминание разрешены",
           r["kind"] == "event" and r["is_all_day"] is False
           and r["due_at"] == "2027-06-01T15:45:00Z" and r["remind_at"] == "2027-06-01T14:45:00Z")
        r = mama.patch(f"/api/items/{t_sem['id']}", json={"kind": "task"}).json()
        ok("смена event->task сразу: полночь, без напоминания",
           r["is_all_day"] is True and r["remind_at"] is None
           and r["due_at"] == "2027-05-31T21:00:00Z")
        ok("пушей от правок нет", not SENT)

        print("== v0.4: интервал повторения ==")
        ok("interval без дней -> 400",
           mama.post("/api/items", json={"title": "Икс", "kind": "event",
                                         "repeat": "interval"}).status_code == 400)
        ok("interval 0 дней -> 400",
           mama.post("/api/items", json={"title": "Икс", "kind": "event", "repeat": "interval",
                                         "repeat_interval_days": 0}).status_code == 400)
        clear()
        ev14 = mama.post("/api/items", json={"title": "Каждые 2 недели", "kind": "event",
                                             "due_at": iso_in(minutes=-5), "repeat": "interval",
                                             "repeat_interval_days": 14, "remind_offset_min": None}).json()
        ok("interval сохранён", ev14["repeat_interval_days"] == 14)
        scheduler.tick()
        synced = next(i for i in mama.get("/api/items").json() if i["id"] == ev14["id"])
        old_l = db.parse_iso(ev14["due_at"]).astimezone(db.family_tz())
        new_l = db.parse_iso(synced["due_at"]).astimezone(db.family_tz())
        ok("событие «каждые 2 недели» переехало на +14 дней в будущее",
           synced["due_at"] > db.now_iso() and (new_l - old_l).days == 14)
        ok("настенное время сохранено", (new_l.hour, new_l.minute) == (old_l.hour, old_l.minute))
        # переход месяца и DST — юнитом advance_due
        ok("interval +3 дня через месяц (30 дек -> 2 янв)",
           scheduler.advance_due("2026-12-30T10:00:00Z", "interval", [], None, interval_days=3)
           == "2027-01-02T10:00:00Z")
        with mock.patch.object(db, "TZ", "Europe/Berlin"):
            ok("interval DST-safe: 11:00 CET -> 11:00 CEST",
               scheduler.advance_due("2027-03-27T10:00:00Z", "interval", [], None, interval_days=1)
               == "2027-03-28T09:00:00Z")
        r = mama.patch(f"/api/items/{ev14['id']}", json={"repeat": "daily"}).json()
        ok("смена interval->daily: repeat_interval_days=NULL", r["repeat_interval_days"] is None)
        ok("повторный patch daily без дней — ок",
           mama.patch(f"/api/items/{ev14['id']}", json={"title": "Ежедневно"}).status_code == 200)
        # задача с интервалом переезжает при выполнении
        t_iv = mama.post("/api/items", json={"title": "Полив", "repeat": "interval",
                                             "repeat_interval_days": 2, "due_at": iso_in(days=-1)}).json()
        clear()
        r = mama.post(f"/api/items/{t_iv['id']}/done", json={"done": True}).json()
        ok("задача с interval переехала при выполнении",
           r["status"] == "open" and r["due_at"] > db.now_iso())

        print("== дата обязательна у события; повтор только с датой ==")
        ok("событие без даты -> 400",
           mama.post("/api/items", json={"title": "Без даты", "kind": "event"}).status_code == 400)
        ok("patch: снятие даты у события -> 400",
           mama.patch(f"/api/items/{ev14['id']}", json={"due_at": None}).status_code == 400)
        t_nd = mama.post("/api/items", json={"title": "Повтор с датой", "due_at": iso_in(days=1),
                                             "repeat": "daily"}).json()
        clear()  # отсекаем пуш «без исполнителя» (триггер 2)
        r = mama.patch(f"/api/items/{t_nd['id']}", json={"due_at": None}).json()
        ok("повтор без даты сброшен (patch)",
           r["repeat"] == "none" and r["repeat_weekdays"] == [] and r["repeat_interval_days"] is None)
        ok("задачу без даты нельзя сделать событием",
           mama.patch(f"/api/items/{t_nd['id']}", json={"kind": "event"}).status_code == 400)
        r = mama.post("/api/items", json={"title": "Повтор без даты", "repeat": "daily"}).json()
        ok("повтор без даты сброшен (create)", r["repeat"] == "none")
        clear()

        print("== действия в пушах: «Выполнено» / «Спасибо» / badge ==")
        clear()
        t_act = mama.post("/api/items", json={"title": "С кнопкой", "assigned_to": u_papa["id"],
                                              "due_at": iso_in(days=1)}).json()
        ok("назначение: action=done", SENT[0][1]["action"] == "done")
        ok("badge — число (не картинка)", isinstance(SENT[0][1]["badge"], int))
        clear()
        papa.post(f"/api/items/{t_act['id']}/done", json={"done": True})
        ok("выполнение: action=thanks", SENT[0][1]["action"] == "thanks")
        clear()
        r = mama.post(f"/api/items/{t_act['id']}/thanks")
        ok("«Спасибо»: пуш выполнившему", r.status_code == 200 and recipients() == [u_papa["id"]])
        ok("текст «Спасибо!»", SENT[0][1]["title"] == "Спасибо!"
           and "Мама благодарит" in SENT[0][1]["body"])
        clear()
        ok("«Спасибо» себе — пуша нет",
           papa.post(f"/api/items/{t_act['id']}/thanks").status_code == 200 and not SENT)
        ok("«Спасибо» на невыполненную -> 400",
           mama.post(f"/api/items/{t_act['id']}/done", json={"done": False}).status_code == 200
           and mama.post(f"/api/items/{t_act['id']}/thanks").status_code == 400)
        ok("«Спасибо» на невидимую -> 404 (can_view)",
           papa.post(f"/api/items/{it_self_priv['id']}/thanks").status_code == 404)
        ok("«Спасибо» без сессии -> 401",
           anon.post(f"/api/items/{t_act['id']}/thanks").status_code == 401)
        # badge per-user: задача на сегодня увеличивает счётчик получателя на 1
        clear()
        with db.db() as con:
            b0 = push.urgent_open_count(con, u_papa["id"])
        mama.post("/api/items", json={"title": "Сегодняшняя", "assigned_to": u_papa["id"],
                                      "due_at": db.iso(db.utcnow())})
        ok("badge = срочные открытые получателя (просрочено+сегодня)",
           SENT[0][1]["badge"] == b0 + 1)
        clear()
        ev_btn = mama.post("/api/items", json={"title": "Событие без кнопки", "kind": "event",
                                               "assigned_to": u_papa["id"],
                                               "due_at": iso_in(minutes=30),
                                               "remind_offset_min": 60}).json()
        scheduler.tick()
        p_rem = next(p for _, p in SENT if p["title"] == "Напоминание")
        ok("напоминание: кнопки нет", "action" not in p_rem and p_rem["take"] is False)

        print("== планирование недели ==")
        r = papa.patch("/api/me/planning", json={"dow": 6, "hour": 18})
        ok("PATCH /api/me/planning меняет свои настройки",
           r.status_code == 200 and r.json()["planning_dow"] == 6 and r.json()["planning_hour"] == 18)
        ok("невалидный dow -> 400", papa.patch("/api/me/planning", json={"dow": 7}).status_code == 400)
        ok("невалидный hour -> 400", papa.patch("/api/me/planning", json={"hour": 24}).status_code == 400)
        ok("planning_* отдаётся в /api/me", all(k in papa.get("/api/me").json()
           for k in ("planning_enabled", "planning_dow", "planning_hour")))
        # закрываем прежние задачи папы без даты — останутся ровно две новые
        for old in (it_free, t_take, it_priv, it_other_priv):
            papa.post(f"/api/items/{old['id']}/done", json={"done": True})
        mama.post("/api/items", json={"title": "Без даты 1", "assigned_to": u_papa["id"]})
        mama.post("/api/items", json={"title": "Без даты 2", "assigned_to": u_papa["id"]})
        papa.patch("/api/me/planning", json={"enabled": True})
        clear()

        def planning_sent():
            return [(uid, p) for uid, p in SENT if p["title"] == "Планирование недели"]

        # воскресенье 18:00 MSK (UTC+3)
        sun = datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)
        with mock.patch.object(db, "utcnow", return_value=sun):
            scheduler.tick()
        plans = planning_sent()
        ok("Вс 18:00 — пуш только тому, у кого есть дела без даты",
           len(plans) == 1 and plans[0][0] == u_papa["id"])
        ok("текст: плюрализация, без статистики",
           plans[0][1]["body"] == "2 дела ждут даты. Разложим на неделю?")
        ok("тап ведёт на «Дела»", plans[0][1]["url"] == "http://testserver/?tab=tasks")
        ok("кнопки в планировании нет", plans[0][1]["take"] is False and "action" not in plans[0][1])
        ok("badge в планировании — число", isinstance(plans[0][1]["badge"], int))
        clear()
        with mock.patch.object(db, "utcnow", return_value=sun + timedelta(minutes=1)):
            scheduler.tick()
        ok("повторно в то же часовое окно не шлёт", not planning_sent())
        clear()
        # тихие часы: Вс 23:00 MSK — планирование молчит (даже если час выбран ночной)
        with db.db() as con:
            con.execute("UPDATE users SET last_planning_at=NULL, planning_hour=23 WHERE id=?",
                        (u_papa["id"],))
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)):
            scheduler.tick()
        ok("тихие часы 22–08: планирование молчит", not planning_sent())
        clear()
        # не в свой день недели (Пн 18:00 MSK при настройке Вс)
        with db.db() as con:
            con.execute("UPDATE users SET planning_hour=18 WHERE id=?", (u_papa["id"],))
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)):
            scheduler.tick()
        ok("не в свой день недели — молчит", not planning_sent())
        clear()
        # выключенный тумблер
        papa.patch("/api/me/planning", json={"enabled": False})
        with db.db() as con:
            con.execute("UPDATE users SET last_planning_at=NULL WHERE id=?", (u_papa["id"],))
        with mock.patch.object(db, "utcnow", return_value=sun + timedelta(hours=1)):
            scheduler.tick()
        ok("тумблер выключен — молчит", not planning_sent())
        ok("плюрализатор: 1 дело / 2 дела / 5 дел / 11 дел / 21 дело",
           push.plural_ru(1, "дело", "дела", "дел") == "дело"
           and push.plural_ru(2, "дело", "дела", "дел") == "дела"
           and push.plural_ru(5, "дело", "дела", "дел") == "дел"
           and push.plural_ru(11, "дело", "дела", "дел") == "дел"
           and push.plural_ru(21, "дело", "дела", "дел") == "дело")

        print("== сводка: дела на сегодня в 9:00 ==")

        def due_local(y, m, d, hh=0, mm=0):
            return db.iso(datetime(y, m, d, hh, mm, tzinfo=db.family_tz()))

        r = papa.patch("/api/me/reminders", json={"enabled": True})
        ok("PATCH /api/me/reminders включает тумблер",
           r.status_code == 200 and r.json()["daily_remind_enabled"] is True)
        ok("daily_remind_enabled отдаётся в /api/me",
           papa.get("/api/me").json()["daily_remind_enabled"] is True)
        admin.patch("/api/me/reminders", json={"enabled": True})
        for i in (1, 2, 3):
            mama.post("/api/items", json={"title": f"Сводка {i}", "assigned_to": u_papa["id"],
                                          "due_at": due_local(2026, 12, 14)})
        mama.post("/api/items", json={"title": "Просрочка в сводку", "assigned_to": u_papa["id"],
                                      "due_at": due_local(2026, 12, 13)})
        mama.post("/api/items", json={"title": "Сводка завтра", "assigned_to": u_papa["id"],
                                      "due_at": due_local(2026, 12, 15)})
        mama.post("/api/items", json={"title": "Без исполнителя сегодня",
                                      "due_at": due_local(2026, 12, 14)})
        mama.post("/api/items", json={"title": "Утреннее событие", "kind": "event",
                                      "assigned_to": u_papa["id"],
                                      "due_at": due_local(2026, 12, 14, 10, 0),
                                      "remind_offset_min": 60})
        clear()

        def daily_sent():
            return [(uid, p) for uid, p in SENT if p["title"] == "Дела на сегодня"]

        # понедельник 2026-12-14 09:00 MSK = 06:00Z
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)):
            scheduler.tick()
        ds = daily_sent()
        ok("9:00 — один сводный пуш исполнителю", len(ds) == 1 and ds[0][0] == u_papa["id"])
        ok("текст: 3 дела на сегодня, список без статистики",
           ds[0][1]["body"] == "3 дела на сегодня: Сводка 1, Сводка 2, Сводка 3")
        ok("кнопки нет", ds[0][1]["take"] is False and "action" not in ds[0][1])
        ok("тап открывает «Дела»", ds[0][1]["url"] == "http://testserver/?tab=tasks")
        ok("tag постоянный на пользователя", ds[0][1]["tag"] == f"today-{u_papa['id']}")
        ok("badge — число", isinstance(ds[0][1]["badge"], int))
        ok("просроченные в сводку не попадают", "Просрочка в сводку" not in ds[0][1]["body"])
        ok("задача без исполнителя никому не напоминает",
           all("Без исполнителя сегодня" not in p["body"] for _, p in ds))
        ok("напоминание события приходит отдельно, сводка не дублирует",
           any(p["title"] == "Напоминание" and "Утреннее событие" in p["body"] for _, p in SENT)
           and "Утреннее событие" not in ds[0][1]["body"])
        with db.db() as con:
            lr = con.execute("SELECT last_daily_remind_at FROM users WHERE id=?",
                             (u_papa["id"],)).fetchone()["last_daily_remind_at"]
        ok("last_daily_remind_at проставлен", lr is not None)
        clear()
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 14, 6, 30, tzinfo=timezone.utc)):
            scheduler.tick()
        ok("повторно за день не приходит", not daily_sent())
        # у админа дел на сегодня нет: пуша нет и отметки нет;
        # дело появляется в течение часа — пуш уходит
        with db.db() as con:
            lr = con.execute("SELECT last_daily_remind_at FROM users WHERE id=?",
                             (admin_id,)).fetchone()["last_daily_remind_at"]
        ok("дел нет — пуша нет и отметка не ставится", lr is None)
        mama.post("/api/items", json={"title": "Позднее дело", "assigned_to": admin_id,
                                      "due_at": due_local(2026, 12, 14)})
        clear()
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 14, 6, 40, tzinfo=timezone.utc)):
            scheduler.tick()
        ds = daily_sent()
        ok("дело появилось в течение часа — сводка ушла",
           len(ds) == 1 and ds[0][0] == admin_id and "Позднее дело" in ds[0][1]["body"])
        # на следующий день приходит снова (завтрашнее дело становится сегодняшним)
        clear()
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)):
            scheduler.tick()
        ds = daily_sent()
        ok("на следующий день приходит снова",
           len(ds) == 1 and ds[0][0] == u_papa["id"]
           and ds[0][1]["body"] == "1 дело на сегодня: Сводка завтра")
        # тумблер выключен — тишина; включён обратно — приходит; >3 — обрезка
        for i in (1, 2, 3, 4):
            mama.post("/api/items", json={"title": f"16-е-{i}", "assigned_to": u_papa["id"],
                                          "due_at": due_local(2026, 12, 16)})
        papa.patch("/api/me/reminders", json={"enabled": False})
        with db.db() as con:
            con.execute("UPDATE users SET last_daily_remind_at=NULL WHERE id=?", (u_papa["id"],))
        clear()
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)):
            scheduler.tick()
        ok("тумблер выключен — пуша нет", not daily_sent())
        r = papa.patch("/api/me/reminders", json={"enabled": True})
        ok("настройка переживает перезапуск (хранится в БД)",
           r.json()["daily_remind_enabled"] is True)
        clear()
        with mock.patch.object(db, "utcnow",
                               return_value=datetime(2026, 12, 16, 6, 5, tzinfo=timezone.utc)):
            scheduler.tick()
        ds = daily_sent()
        ok("включён обратно — приходит; >3: первые 3 + «и ещё N»",
           len(ds) == 1
           and ds[0][1]["body"] == "4 дела на сегодня: 16-е-1, 16-е-2, 16-е-3 и ещё 1")

        print("== синк и выход ==")
        s = papa.get("/api/sync").json()
        ok("синк содержит все блоки",
           all(k in s for k in ("me", "users", "lists", "notes", "items", "shopping", "push_subs", "now")))
        ok("выход очищает cookie", "set-cookie" in papa.post("/api/logout").headers)
        ok("после выхода 401", papa.get("/api/sync").status_code == 401)

    print(f"\nВСЕ ПРОВЕРКИ ПРОЙДЕНЫ: {PASSED}")


if __name__ == "__main__":
    main()
