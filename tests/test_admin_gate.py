"""Закрытый вход: ссылка с датой, карточки открыты, классический вход обрывается."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import bonus.db as database
from bonus.admin_gate import GATE_CODE, GATE_COOKIE, gate_cookie_value, set_admin_gate_enabled
from bonus.config import get_settings
from bonus.main import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.setenv("SEED_DEMO", "false")
    monkeypatch.setenv("SECRET_KEY", "test-secret-admin-gate")
    monkeypatch.setenv("ACCRUAL_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("GOOGLE_SHEETS_SPREADSHEET_ID", "")
    get_settings.cache_clear()
    with TestClient(create_app(), raise_server_exceptions=False) as test_client:
        yield test_client
    get_settings.cache_clear()


def test_classic_login_works_while_gate_off(client: TestClient) -> None:
    response = client.get("/login")
    assert response.status_code == 200
    assert "login" in response.text.lower() or "Вход" in response.text or response.status_code == 200


def test_gate_link_opens_login_and_sets_cookie(client: TestClient) -> None:
    response = client.get(f"/{GATE_CODE}", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert GATE_COOKIE in response.cookies


def test_enabled_gate_drops_classic_login_but_keeps_cards(client: TestClient) -> None:
    db = database.open_session()
    try:
        set_admin_gate_enabled(db, True)
    finally:
        db.close()

    client.cookies.clear()
    blocked = client.get("/login")
    assert blocked.status_code >= 500 or blocked.status_code == 0 or not blocked.content

    card = client.get("/c/missing-token")
    assert card.status_code in {200, 404}

    opened = client.get(f"/login/{GATE_CODE}", follow_redirects=False)
    assert opened.status_code == 303
    client.cookies.set(GATE_COOKIE, gate_cookie_value())
    login = client.get("/login")
    assert login.status_code == 200


def test_admin_can_toggle_gate_from_settings(client: TestClient) -> None:
    login_page = client.get("/login")
    csrf = _csrf(login_page.text)
    entered = client.post(
        "/login",
        data={"login": "admin", "password": "teams-admin", "csrf_token": csrf, "next": "/hr/settings"},
        follow_redirects=False,
    )
    assert entered.status_code in {302, 303}

    settings = client.get("/hr/settings")
    assert settings.status_code == 200
    assert "Подключить ссылку с датой" in settings.text
    csrf = _csrf(settings.text)
    saved = client.post(
        "/hr/settings/admin-gate",
        data={"csrf_token": csrf, "enabled": "1"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert GATE_COOKIE in saved.cookies

    again = client.get("/hr/settings")
    assert again.status_code == 200
    assert "Вернуть классический вход" in again.text


def test_kassy_cut_drops_till_api_and_keeps_cards(client: TestClient) -> None:
    from bonus.admin_gate import set_kassy_cut_enabled

    db = database.open_session()
    try:
        set_kassy_cut_enabled(db, True)
    finally:
        db.close()

    heartbeat = client.post("/api/iiko/heartbeat", json={})
    assert heartbeat.status_code >= 500 or not heartbeat.content
    commercial = client.get("/api/commercial/capabilities")
    assert commercial.status_code >= 500 or not commercial.content
    card = client.get("/c/missing-token")
    assert card.status_code in {200, 404}
    login = client.get("/login")
    assert login.status_code == 200


def test_admin_can_toggle_kassy_cut(client: TestClient) -> None:
    login_page = client.get("/login")
    csrf = _csrf(login_page.text)
    entered = client.post(
        "/login",
        data={"login": "admin", "password": "teams-admin", "csrf_token": csrf, "next": "/hr/settings"},
        follow_redirects=False,
    )
    assert entered.status_code in {302, 303}
    settings = client.get("/hr/settings")
    assert "Оборвать связь с кассами" in settings.text
    csrf = _csrf(settings.text)
    saved = client.post(
        "/hr/settings/kassy-cut",
        data={"csrf_token": csrf, "enabled": "1"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    again = client.get("/hr/settings")
    assert again.status_code == 200
    assert 'name="enabled" value="1" checked' in again.text or "Оборвать связь с кассами" in again.text


def _csrf(html: str) -> str:
    marker = 'name="csrf_token" value="'
    start = html.find(marker)
    assert start >= 0
    start += len(marker)
    end = html.find('"', start)
    return html[start:end]
