"""End-to-end Web Push: реальный pywebpush + VAPID против локального push-сервера.
Проверяет шифрование aes128gcm, подпись VAPID и удаление подписки по 404/410.
"""
import base64
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="berus-push-", dir="/tmp/opencode")
os.environ["BASE_URL"] = "http://localhost:8080"
os.environ["TZ"] = "Europe/Moscow"
os.environ["ADMIN_PASSWORD"] = "x"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app import db, push
from app.main import app  # noqa — инициализирует lifespan не нужен; вызовем init вручную

db.init_db()
db.seed()
push.init_vapid()

PASSED = 0
def ok(name, cond):
    global PASSED
    assert cond, f"ПРОВАЛ: {name}"
    PASSED += 1
    print(f"  ✔ {name}")

# 1) VAPID public key — валидная 65-байтовая точка (0x04 || X || Y)
pk = push.public_key_b64()
raw = base64.urlsafe_b64decode(pk + "=" * (-len(pk) % 4))
ok("applicationServerKey = 65 байт, префикс 0x04", len(raw) == 65 and raw[0] == 4)

# 2) настоящая клиентская пара ключей для подписки
client_priv = ec.generate_private_key(ec.SECP256R1())
p256dh = base64.urlsafe_b64encode(
    client_priv.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
).decode().rstrip("=")
auth_secret = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")

# 3) локальный push-сервер: первый запрос -> 410, считаем доставленные тела
received = []
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        received.append({"body": body, "headers": {k.lower(): v for k, v in self.headers.items()}})
        self.send_response(410)
        self.end_headers()
    def log_message(self, *a):
        pass

srv = HTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

# 4) регистрируем подписку пользователя на локальный endpoint
with db.db() as con:
    uid = con.execute("SELECT id FROM users LIMIT 1").fetchone()["id"]
endpoint = f"http://127.0.0.1:{port}/push"
push.save_subscription({"id": uid}, endpoint, p256dh, auth_secret, "Тест")
with db.db() as con:
    sub = dict(con.execute("SELECT * FROM push_subs WHERE endpoint=?", (endpoint,)).fetchone())

# 5) РЕАЛЬНАЯ отправка: pywebpush шифрует aes128gcm и подписывает VAPID
payload = push.make_payload("Берусь", "Тестовое уведомление", item_id=1, take=True)
result = push._deliver(sub, payload)  # настоящая функция, не мок
ok("реальный webpush выполнился (шифрование+подпись)", len(received) == 1)
ok("Content-Encoding aes128gcm", received[0]["headers"].get("content-encoding") == "aes128gcm")
ok("заголовок Authorization (VAPID) присутствует",
   "authorization" in received[0]["headers"] and "vapid" in received[0]["headers"]["authorization"].lower())
ok("тело зашифровано (не plaintext)", "Тестовое".encode() not in received[0]["body"] and len(received[0]["body"]) > 0)

# 6) ответ 410 -> подписка удалена из БД
with db.db() as con:
    gone = con.execute("SELECT 1 FROM push_subs WHERE id=?", (sub["id"],)).fetchone()
ok("410 -> подписка удалена", gone is None)
ok("_deliver вернул False при 410", result is False)

srv.shutdown()
print(f"\nWEB PUSH E2E: {PASSED} проверок пройдено")
