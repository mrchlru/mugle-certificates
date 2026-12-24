"""Закрытый вход в админку: классический адрес плюс дата цифрами."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from http.cookies import SimpleCookie

from sqlalchemy.orm import Session
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from bonus.app_settings import get_app_settings
from bonus.config import get_settings
from bonus.db import open_session

logger = logging.getLogger("bonus.admin_gate")

# 24.12.2026 без точек — общая ссылка для входа, пока режим включён.
GATE_CODE = "24122026"
GATE_COOKIE = "mugle_admin_gate"
GATE_MAX_AGE = 60 * 60 * 24 * 14

_PUBLIC_PREFIXES = (
    "/c/",
    "/static/",
    "/media/",
    "/passkit/",
    "/api/iiko",
    "/api/spasibo",
    "/api/commercial",
)
_PUBLIC_EXACT = {
    "/health",
    "/live",
    "/favicon.ico",
}


def gate_entry_paths() -> tuple[str, str]:
    """Классический корень и страница входа с датой."""
    return (f"/{GATE_CODE}", f"/login/{GATE_CODE}")


def gate_url(base: str) -> str:
    """Полная ссылка, которую открывают трое пользователей."""
    return f"{base.rstrip('/')}/{GATE_CODE}"


def admin_gate_enabled(db: Session) -> bool:
    """Включён ли закрытый вход."""
    return bool(getattr(get_app_settings(db), "admin_gate_enabled", False))


def set_admin_gate_enabled(db: Session, enabled: bool) -> bool:
    """Включает или выключает закрытый вход. Возвращает новое значение."""
    row = get_app_settings(db)
    row.admin_gate_enabled = bool(enabled)
    db.commit()
    return bool(row.admin_gate_enabled)


def gate_cookie_value() -> str:
    """Подпись cookie: подделать без SECRET_KEY нельзя."""
    secret = get_settings().secret_key.encode("utf-8")
    return hmac.new(secret, GATE_CODE.encode("utf-8"), hashlib.sha256).hexdigest()


def gate_cookie_ok(raw: str | None) -> bool:
    """True, если браузер уже открывал ссылку с датой."""
    if not raw:
        return False
    return hmac.compare_digest(raw, gate_cookie_value())


def attach_gate_cookie(response: Response) -> None:
    """Запоминает, что этот браузер прошёл по ссылке с датой."""
    settings = get_settings()
    response.set_cookie(
        GATE_COOKIE,
        gate_cookie_value(),
        max_age=GATE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.https_only,
        path="/",
    )


def open_gate_redirect() -> RedirectResponse:
    """После верной ссылки ведёт на обычный вход и ставит cookie."""
    response = RedirectResponse("/login", status_code=303)
    attach_gate_cookie(response)
    return response


def path_is_public(path: str) -> bool:
    """Карточки, статика и служебные API остаются доступны без ссылки."""
    cleaned = _normalize_path(path)
    if cleaned in _PUBLIC_EXACT or cleaned in gate_entry_paths():
        return True
    return any(cleaned == prefix.rstrip("/") or cleaned.startswith(prefix) for prefix in _PUBLIC_PREFIXES)


def request_passes_gate(path: str, cookie_header: str | None, enabled: bool) -> bool:
    """Можно ли пропустить запрос при текущем режиме."""
    if not enabled:
        return True
    if path_is_public(path):
        return True
    return gate_cookie_ok(_cookie_from_header(cookie_header))


class AdminGateMiddleware:
    """Пока режим включён, чужой запрос к админке обрывает соединение."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "/")
        headers = Headers(scope=scope)
        gate_on, kassy_cut = _flags_now()
        if kassy_cut and path_is_kassy_api(path):
            await _drop_connection(receive)
            return
        if request_passes_gate(path, headers.get("cookie"), gate_on):
            await self.app(scope, receive, send)
            return
        await _drop_connection(receive)


def path_is_kassy_api(path: str) -> bool:
    """Запросы плагина кассы: бартер и коммерция."""
    cleaned = _normalize_path(path)
    return cleaned == "/api/iiko" or cleaned.startswith("/api/iiko/") or cleaned == "/api/commercial" or cleaned.startswith("/api/commercial/")


def kassy_cut_enabled(db: Session) -> bool:
    """Оборвана ли связь сервера с кассами."""
    return bool(getattr(get_app_settings(db), "kassy_cut_enabled", False))


def set_kassy_cut_enabled(db: Session, enabled: bool) -> bool:
    """Включает или снимает полный обрыв связи с кассами."""
    row = get_app_settings(db)
    row.kassy_cut_enabled = bool(enabled)
    db.commit()
    return bool(row.kassy_cut_enabled)


def _flags_now() -> tuple[bool, bool]:
    """Читает флаги закрытого входа и обрыва касс."""
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return _read_flags()
        except RuntimeError:
            return True, False
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.02)
    logger.warning("Не удалось прочитать флаги входа и касс: %s", last_error)
    return True, False


def _read_flags() -> tuple[bool, bool]:
    """Достаёт оба флага из единственной строки настроек."""
    db = open_session()
    try:
        row = get_app_settings(db)
        return (
            bool(getattr(row, "admin_gate_enabled", False)),
            bool(getattr(row, "kassy_cut_enabled", False)),
        )
    finally:
        db.close()


def _normalize_path(path: str) -> str:
    """Убирает хвостовой слэш, корень оставляет как есть."""
    if not path or path == "/":
        return "/"
    return path.rstrip("/") or "/"


def _cookie_from_header(header: str | None) -> str | None:
    """Достаёт cookie закрытого входа из заголовка Cookie."""
    if not header:
        return None
    jar = SimpleCookie()
    jar.load(header)
    morsel = jar.get(GATE_COOKIE)
    if morsel is None:
        return None
    return morsel.value


async def _drop_connection(receive: Receive) -> None:
    """Дочитывает запрос и закрывает соединение без HTML-страницы."""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        if message["type"] == "http.request" and not message.get("more_body", False):
            return


def request_has_gate(request: Request) -> bool:
    """Есть ли у текущего браузера cookie закрытого входа."""
    return gate_cookie_ok(request.cookies.get(GATE_COOKIE))
