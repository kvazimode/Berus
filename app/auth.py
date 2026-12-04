"""Пароли (argon2id) и сессии: подписанная HttpOnly-cookie на 90 дней, скользящая."""
import hashlib
import logging
import os
import secrets
from datetime import datetime, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError
from fastapi import Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import db

log = logging.getLogger("berus.auth")

COOKIE_NAME = "berus_session"
SESSION_MAX_AGE = 90 * 86400          # 90 дней
SESSION_REISSUE_AFTER = 86400         # продлеваем, если cookie старше суток

_ph = PasswordHasher()                # argon2id по умолчанию
_serializer: URLSafeTimedSerializer | None = None


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(pass_hash: str, password: str) -> bool:
    try:
        return _ph.verify(pass_hash, password)
    except (VerifyMismatchError, VerificationError):
        return False


def needs_rehash(pass_hash: str) -> bool:
    try:
        return _ph.check_needs_rehash(pass_hash)
    except Exception:
        return False


def _secret_key() -> str:
    """Секрет подписи cookie живёт в DATA_DIR — перезапуск не разлогинивает."""
    path = db.DATA_DIR / "secret.key"
    if path.exists():
        return path.read_text().strip()
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32)
    path.write_text(key)
    os.chmod(path, 0o600)
    return key


def _get_serializer() -> URLSafeTimedSerializer:
    global _serializer
    if _serializer is None:
        _serializer = URLSafeTimedSerializer(
            _secret_key(), salt="berus-session",
            signer_kwargs={"digest_method": hashlib.sha256},
        )
    return _serializer


def _is_https(request: Request) -> bool:
    # доверяем X-Forwarded-Proto от nginx (см. README)
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    return proto == "https" or request.url.scheme == "https"


def set_session(request: Request, response: Response, user_id: int) -> None:
    token = _get_serializer().dumps({"uid": user_id})
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path="/",
    )


def clear_session(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def current_user(request: Request, response: Response) -> dict:
    """FastAPI-зависимость: достаёт пользователя из cookie и продлевает сессию."""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(401, "Не выполнен вход")
    try:
        payload, issued = _get_serializer().loads(
            token, max_age=SESSION_MAX_AGE, return_timestamp=True,
        )
    except SignatureExpired:
        raise HTTPException(401, "Сессия истекла — войдите снова")
    except (BadSignature, Exception):
        raise HTTPException(401, "Некорректная сессия — войдите снова")
    with db.db() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (payload["uid"],)).fetchone()
    if row is None:
        raise HTTPException(401, "Пользователь не найден")
    age = (datetime.now(timezone.utc) - issued).total_seconds()
    if age > SESSION_REISSUE_AFTER:
        set_session(request, response, row["id"])  # скользящее продление
    return dict(row)


def admin_user(user: dict = Depends(current_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(403, "Только администратор")
    return user
