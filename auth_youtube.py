#!/usr/bin/env python3
"""Помощник получения OAuth2 Refresh Token для YouTube Data API v3 и записи в .env."""

from __future__ import annotations

import argparse
import html
import os
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional

import requests

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import admin_panel  # noqa: E402
import pipeline  # noqa: E402

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


def build_auth_url(client_id: str, redirect_uri: str, state: str) -> str:
    """Формирует URL согласия Google OAuth2 для доступа к загрузке видео на YouTube."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(pipeline.YOUTUBE_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"


def exchange_code_for_tokens(
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
) -> dict[str, str]:
    """Обменивает authorization code на access_token и refresh_token."""
    resp = requests.post(
        pipeline.YOUTUBE_TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code.strip(),
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise pipeline.YouTubeError(
            f"Не удалось обменять код авторизации (HTTP {resp.status_code}): {resp.text[:300]}"
        )
    data = resp.json()
    refresh_token = str(data.get("refresh_token") or "").strip()
    access_token = str(data.get("access_token") or "").strip()
    if not refresh_token:
        raise pipeline.YouTubeError(
            "Google не вернул refresh_token. Удалите доступ приложения в настройках аккаунта Google "
            "(myaccount.google.com/permissions) и повторите авторизацию с prompt=consent."
        )
    return {"access_token": access_token, "refresh_token": refresh_token}


def _fetch_channel_info(access_token: str) -> tuple[str, str]:
    """Пробует получить ID и название подключённого канала YouTube."""
    if not access_token:
        return "", ""
    try:
        resp = requests.get(
            f"{pipeline.YOUTUBE_API_BASE}/channels",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            params={"part": "snippet", "mine": "true"},
            timeout=20,
        )
        if resp.status_code != 200:
            return "", ""
        items = (resp.json() or {}).get("items") or []
        if not items:
            return "", ""
        ch = items[0]
        return str(ch.get("id") or ""), str((ch.get("snippet") or {}).get("title") or "")
    except requests.RequestException:
        return "", ""


def _save_oauth_to_env(
    env_path: Path,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    channel_id: str = "",
) -> None:
    updates = {
        "YOUTUBE_CLIENT_ID": client_id,
        "YOUTUBE_CLIENT_SECRET": client_secret,
        "YOUTUBE_REFRESH_TOKEN": refresh_token,
    }
    existing = admin_panel.read_env_map(env_path)
    if channel_id and not existing.get("YOUTUBE_CHANNEL_ID"):
        updates["YOUTUBE_CHANNEL_ID"] = channel_id
    admin_panel.save_env_map(env_path, updates)


def _capture_code_via_local_server(port: int, expected_state: str, auth_url_builder) -> tuple[str, str]:
    """Поднимает временный HTTP-сервер на 127.0.0.1 и ждёт callback от Google."""
    result: dict[str, str] = {}
    done = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def _respond_html(self, status: int, body_html: str) -> None:
            payload = body_html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/oauth2callback":
                self._respond_html(HTTPStatus.NOT_FOUND, "<h3>Not found</h3>")
                return
            qs = urllib.parse.parse_qs(parsed.query)
            err = (qs.get("error") or [""])[0]
            if err:
                result["error"] = err
                self._respond_html(
                    HTTPStatus.BAD_REQUEST,
                    f"<h2>Авторизация отклонена: {html.escape(err)}</h2><p>Можете закрыть вкладку.</p>",
                )
                done.set()
                return
            got_state = (qs.get("state") or [""])[0]
            if got_state != expected_state:
                result["error"] = "state_mismatch"
                self._respond_html(HTTPStatus.BAD_REQUEST, "<h2>Ошибка проверки state</h2>")
                done.set()
                return
            code = (qs.get("code") or [""])[0]
            if not code:
                result["error"] = "missing_code"
                self._respond_html(HTTPStatus.BAD_REQUEST, "<h2>Код авторизации не получен</h2>")
                done.set()
                return
            result["code"] = code
            self._respond_html(
                HTTPStatus.OK,
                "<h2>YouTube авторизован!</h2><p>Refresh Token сохранён. Эту вкладку можно закрыть.</p>",
            )
            done.set()

        def log_message(self, format: str, *args) -> None:
            return

    try:
        server = HTTPServer(("127.0.0.1", port), CallbackHandler)
    except OSError:
        print(f"Порт {port} занят (вероятно, открыта админ-панель); использую свободный локальный порт...")
        server = HTTPServer(("127.0.0.1", 0), CallbackHandler)

    redirect_uri = f"http://127.0.0.1:{server.server_port}/oauth2callback"
    auth_url = auth_url_builder(redirect_uri)
    print(f"\nОткройте ссылку для входа в Google-аккаунт (если браузер не открылся сам):\n{auth_url}\n")
    webbrowser.open(auth_url)

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        if not done.wait(timeout=300):
            raise pipeline.YouTubeError("Истекло время ожидания ответа от Google (300 сек).")
    finally:
        server.shutdown()
        server.server_close()

    if "error" in result:
        raise pipeline.YouTubeError(f"Ошибка OAuth2: {result['error']}")
    return result["code"], redirect_uri


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Получение YOUTUBE_REFRESH_TOKEN через OAuth2")
    parser.add_argument("--port", type=int, default=8766, help="Локальный порт callback-сервера (по умолчанию 8766)")
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Ручной режим: вставить URL ответа или code из адресной строки браузера",
    )
    parser.add_argument("--env-file", default="", dest="env_file", help="Путь к файлу .env")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    env_path = Path(args.env_file) if args.env_file else (ROOT / ".env")
    pipeline.load_dotenv_file(env_path)

    env_map = admin_panel.read_env_map(env_path)
    client_id = (env_map.get("YOUTUBE_CLIENT_ID") or os.getenv("YOUTUBE_CLIENT_ID") or "").strip()
    client_secret = (env_map.get("YOUTUBE_CLIENT_SECRET") or os.getenv("YOUTUBE_CLIENT_SECRET") or "").strip()

    if not client_id:
        client_id = input("Введите YOUTUBE_CLIENT_ID: ").strip()
    if not client_secret:
        client_secret = input("Введите YOUTUBE_CLIENT_SECRET: ").strip()
    if not client_id or not client_secret:
        print("Ошибка: нужны YOUTUBE_CLIENT_ID и YOUTUBE_CLIENT_SECRET.", file=sys.stderr)
        return 1

    state = secrets.token_urlsafe(24)
    try:
        if args.manual:
            redirect_uri = f"http://127.0.0.1:{args.port}/oauth2callback"
            auth_url = build_auth_url(client_id, redirect_uri, state)
            print(f"\n1. Откройте эту ссылку в браузере:\n{auth_url}\n")
            print("2. После подтверждения браузер перейдёт на 127.0.0.1 — скопируйте ВЕСЬ URL или параметр code:")
            raw_input = input("Вставьте URL или code: ").strip()
            if raw_input.startswith("http"):
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_input).query)
                code = (qs.get("code") or [""])[0]
            else:
                code = raw_input
            if not code:
                print("Ошибка: не удалось извлечь code.", file=sys.stderr)
                return 1
        else:
            code, redirect_uri = _capture_code_via_local_server(
                args.port,
                state,
                lambda r_uri: build_auth_url(client_id, r_uri, state),
            )

        tokens = exchange_code_for_tokens(client_id, client_secret, code, redirect_uri)
        channel_id, channel_title = _fetch_channel_info(tokens["access_token"])
        _save_oauth_to_env(env_path, client_id, client_secret, tokens["refresh_token"], channel_id)
        print(f"Готово! YOUTUBE_REFRESH_TOKEN сохранён в {env_path}.")
        if channel_id:
            print(f"Подключённый канал: {channel_title or 'без названия'} ({channel_id})")
        print("Не забудьте также добавить YOUTUBE_REFRESH_TOKEN в Secrets вашего репозитория GitHub Actions.")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Ошибка авторизации YouTube: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
