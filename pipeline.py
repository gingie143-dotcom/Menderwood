#!/usr/bin/env python3
"""
TubeFlow Studio — автопилот публикации на YouTube (Shorts 9:16 + Длинные видео 16:9).
===================================================================================

Возможности:
1. Планирует слоты отдельно для Shorts (ежедневно в заданные часы) и для длинных видео
   (в выбранные дни недели), учитывая часовой пояс, занятые слоты на канале и суточный лимит.
2. Генерирует оригинальные сценарии через DeepSeek API (OpenAI-compatible) на русском
   или английском языке под нишу канала, либо использует проверенный пул из config/content.json.
3. Рендерит ролики через MoneyPrinterTurbo v1.3.10:
   - Shorts: 1080x1920 (9:16), динамичные субтитры, быстрая смена кадров;
   - Длинные видео: 1920x1080 (16:9), структура по главам с авто-таймкодами 00:00,
     опциональная фоновая музыка и автогенерация JPEG-обложки 1280x720 через ffmpeg.
4. Публикует видео напрямую через официальный YouTube Data API v3 (OAuth2 + resumable upload),
   поддерживает отложенную публикацию (privacyStatus='private' + publishAt), категории и плейлисты.
5. Отправляет итоговую сводку в Telegram при реальных запусках.

Безопасность:
* По умолчанию используется `--mode dry_run` (план без рендера и загрузки на YouTube).
* Ручной запуск `--mode production` требует явного подтверждения `--confirm PUBLISH`.
* Секреты читаются из окружения / .env и автоматически маскируются в логах.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Optional

import requests

# ── Constants ───────────────────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parent
UTC = timezone.utc

WEEKDAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_RU = {
    "mon": "Пн",
    "tue": "Вт",
    "wed": "Ср",
    "thu": "Чт",
    "fri": "Пт",
    "sat": "Сб",
    "sun": "Вс",
}

YOUTUBE_CATEGORIES: dict[str, str] = {
    "1": "Фильмы и анимация",
    "2": "Авто и транспорт",
    "10": "Музыка",
    "15": "Животные",
    "17": "Спорт",
    "19": "Путешествия",
    "20": "Игры",
    "22": "Люди и блоги",
    "23": "Юмор",
    "24": "Развлечения",
    "25": "Новости и политика",
    "26": "Хобби и стиль",
    "27": "Образование",
    "28": "Наука и техника",
}

PRIVACY_MODES = frozenset({"scheduled", "public", "unlisted", "private"})

DEFAULT_SHORTS_TIMES = ("11:00", "15:00", "19:00")
DEFAULT_LONG_TIMES = ("18:00",)
DEFAULT_LONG_DAYS = ("mon", "wed", "fri")

SLOT_TOLERANCE = timedelta(minutes=15)
MIN_LEAD = timedelta(minutes=20)

DEFAULT_SHORTS_MIN_SECONDS = 12
DEFAULT_SHORTS_MAX_SECONDS = 58
DEFAULT_LONG_MIN_SECONDS = 90
DEFAULT_LONG_MAX_SECONDS = 480
DEFAULT_LONG_TARGET_MINUTES = 3
DEFAULT_DAILY_UPLOAD_CAP = 6

DEFAULT_MODEL = "deepseek-chat"
DEFAULT_LLM_BASE = "https://api.deepseek.com/v1"

ENVIRONMENTS_FILE = ROOT / "config" / "environments.json"
THEMES_FILE = ROOT / "config" / "themes.json"
CONTENT_FILE = ROOT / "config" / "content.json"
PRESETS_FILE = ROOT / "config" / "presets.json"
CANON_FILE = ROOT / "config" / "canon.json"
PROJECT_CANON_MANIFEST = ROOT.parent / "00_КАНОН_4_ГЕРОЕВ_3D" / "3D_LOCK_PACKS" / "CHAR_LOCK_MANIFEST.json"
DEFAULT_FALLBACK_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

RUSSO_FONT_URL = "https://github.com/google/fonts/raw/main/ofl/russoone/RussoOne-Regular.ttf"
ANTON_FONT_URL = "https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf"

YOUTUBE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"
YOUTUBE_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB (кратно 256 KiB по требованиям YouTube API)
YOUTUBE_SCOPES = (
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
)


# ── Errors and config ───────────────────────────────────────────────────────


class TubeFlowError(RuntimeError):
    """Базовая ошибка пайплайна с безопасным сообщением без секретов."""


class ConfigError(TubeFlowError):
    pass


class YouTubeError(TubeFlowError):
    def __init__(self, message: str, code: Optional[int] = None, fatal: bool = False):
        super().__init__(message)
        self.code = code
        self.fatal = fatal


class MediaError(TubeFlowError):
    pass


class RenderError(TubeFlowError):
    pass


@dataclass(frozen=True)
class VideoTheme:
    """Параметры визуального оформления, субтитров, звука и темпа видео."""

    format: str = "short"
    description: str = ""
    subtitle_enabled: bool = True
    font_name: str = "RussoOne-Regular.ttf"
    font_size: int = 80
    text_fore_color: str = "#FFFFFF"
    stroke_color: str = "#000000"
    stroke_width: float = 3.0
    subtitle_position: str = "custom"
    custom_position: float = 62.0
    subtitle_display_mode: str = "word_by_word"
    subtitle_animation: str = "pop_spring"
    voice_name: str = "ru-RU-DmitryNeural"
    voice_rate: float = 1.18
    clip_duration: int = 2
    bgm_type: str = "none"
    bgm_volume: float = 0.15
    transition_mode: str = "none"


def default_short_theme() -> VideoTheme:
    """Возвращает базовый стиль для вертикальных YouTube Shorts (9:16)."""
    return VideoTheme()


def _normalize_subtitle_display_mode(value: Any, fallback: str = "sentence") -> str:
    """Normalizes subtitle display mode to MoneyPrinterTurbo v1.3.10 CLI values ('sentence' or 'word_by_word')."""
    raw = str(value or "").strip().lower()
    if not raw or raw == "normal":
        return "word_by_word" if fallback == "word_by_word" and not raw else "sentence"
    if raw == "word_by_word":
        return "word_by_word"
    if raw == "sentence":
        return "sentence"
    return "word_by_word" if fallback == "word_by_word" else "sentence"


def default_long_theme() -> VideoTheme:
    """Возвращает базовый стиль для горизонтальных длинных видео (16:9)."""
    return VideoTheme(
        format="long",
        subtitle_enabled=True,
        font_name="RussoOne-Regular.ttf",
        font_size=54,
        text_fore_color="#FFFFFF",
        stroke_color="#0F172A",
        stroke_width=2.5,
        subtitle_position="custom",
        custom_position=82.0,
        subtitle_display_mode="sentence",
        subtitle_animation="none",
        voice_name="ru-RU-DmitryNeural",
        voice_rate=1.05,
        clip_duration=5,
        bgm_type="random",
        bgm_volume=0.12,
        transition_mode="none",
    )


def _read_json_mapping(path: Path, label: str) -> dict[str, Any]:
    """Читает JSON-файл конфигурации и проверяет, что корневой элемент — словарь."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"could not load {label} file ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{label} file must contain a JSON object: {path}")
    return data


def load_environment_profile(env_name: str, path: Optional[Path] = None) -> dict[str, Any]:
    """Загружает профиль среды (dev/staging/prod) из JSON-конфига."""
    target = path if path is not None else ENVIRONMENTS_FILE
    profiles = _read_json_mapping(target, "environments")
    profile = profiles.get(env_name)
    if not isinstance(profile, dict):
        available = ", ".join(sorted(profiles.keys()))
        raise ConfigError(f"unknown environment profile {env_name!r}; expected one of: {available}")
    return profile


def load_video_theme(
    theme_name: str,
    path: Optional[Path] = None,
    expected_format: Optional[str] = None,
) -> VideoTheme:
    """Загружает стиль видео по имени и при необходимости проверяет формат (short/long)."""
    target = path if path is not None else THEMES_FILE
    themes = _read_json_mapping(target, "themes")
    raw = themes.get(theme_name)
    if not isinstance(raw, dict):
        available = ", ".join(sorted(themes.keys()))
        raise ConfigError(f"unknown video theme {theme_name!r}; expected one of: {available}")

    fmt = str(raw.get("format") or "short").strip().lower()
    if fmt not in {"short", "long"}:
        raise ConfigError(f"invalid theme format {fmt!r} in {theme_name!r}; expected 'short' or 'long'")
    if expected_format and fmt != expected_format:
        raise ConfigError(f"theme {theme_name!r} has format {fmt!r}, expected {expected_format!r}")

    base = default_short_theme() if fmt == "short" else default_long_theme()
    try:
        sub_enabled = raw.get("subtitle_enabled", base.subtitle_enabled)
        if isinstance(sub_enabled, str):
            sub_enabled = parse_bool(sub_enabled, base.subtitle_enabled)
        display_mode = _normalize_subtitle_display_mode(
            raw.get("subtitle_display_mode", base.subtitle_display_mode),
            base.subtitle_display_mode,
        )
        return VideoTheme(
            format=fmt,
            description=str(raw.get("description", base.description)),
            subtitle_enabled=bool(sub_enabled),
            font_name=str(raw.get("font_name", base.font_name)),
            font_size=int(raw.get("font_size", base.font_size)),
            text_fore_color=str(raw.get("text_fore_color", base.text_fore_color)),
            stroke_color=str(raw.get("stroke_color", base.stroke_color)),
            stroke_width=float(raw.get("stroke_width", base.stroke_width)),
            subtitle_position=str(raw.get("subtitle_position", base.subtitle_position)),
            custom_position=float(raw.get("custom_position", base.custom_position)),
            subtitle_display_mode=display_mode,
            subtitle_animation=str(raw.get("subtitle_animation", base.subtitle_animation)),
            voice_name=str(raw.get("voice_name", base.voice_name)),
            voice_rate=float(raw.get("voice_rate", base.voice_rate)),
            clip_duration=int(raw.get("clip_duration", base.clip_duration)),
            bgm_type=str(raw.get("bgm_type", base.bgm_type)),
            bgm_volume=float(raw.get("bgm_volume", base.bgm_volume)),
            transition_mode=str(raw.get("transition_mode", base.transition_mode)),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid video theme {theme_name!r}: {exc}") from exc


def parse_bool(value: Any, default: bool = False) -> bool:
    """Разбирает булевы флаги вида 1/0, true/false, yes/no."""
    if value is None or str(value).strip() == "":
        return default
    if isinstance(value, bool):
        return value
    cleaned = str(value).strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"invalid boolean value {value!r}; expected 1/0 or true/false")


def parse_time_list(raw: str, label: str = "post times") -> tuple[str, ...]:
    """Проверяет и нормализует список слотов времени ЧЧ:ММ через запятую."""
    parts = [part.strip() for part in str(raw or "").split(",") if part.strip()]
    if not parts:
        raise ConfigError(f"{label} must contain at least one HH:MM slot")
    seen: set[str] = set()
    normalized: list[str] = []
    for part in parts:
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", part)
        if not match:
            raise ConfigError(f"invalid time {part!r} in {label}; expected HH:MM")
        hour, minute = int(match.group(1)), int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ConfigError(f"time out of range {part!r} in {label}")
        hhmm = f"{hour:02d}:{minute:02d}"
        if hhmm not in seen:
            seen.add(hhmm)
            normalized.append(hhmm)
    return tuple(sorted(normalized))


def parse_weekday_list(raw: str) -> tuple[str, ...]:
    """Проверяет и нормализует дни недели (mon..sun) для длинных видео."""
    parts = [part.strip().lower() for part in str(raw or "").split(",") if part.strip()]
    if not parts:
        raise ConfigError("LONG_POST_DAYS must contain at least one weekday (mon..sun)")
    unknown = [part for part in parts if part not in WEEKDAY_CODES]
    if unknown:
        raise ConfigError(f"unknown weekday(s) {unknown}; expected subset of {', '.join(WEEKDAY_CODES)}")
    ordered = [day for day in WEEKDAY_CODES if day in set(parts)]
    return tuple(ordered)


@dataclass
class Config:
    mode: str = "dry_run"
    app_env: str = "prod"
    event: str = ""
    target_date: Optional[date] = None
    confirm: str = ""
    offline: bool = False
    no_llm: bool = False

    enable_shorts: bool = True
    enable_long_videos: bool = True
    format_filter: str = "all"

    shorts_max_per_run: int = 2
    long_max_per_run: int = 1
    shorts_post_times: tuple[str, ...] = DEFAULT_SHORTS_TIMES
    long_post_times: tuple[str, ...] = DEFAULT_LONG_TIMES
    long_post_days: tuple[str, ...] = DEFAULT_LONG_DAYS
    timezone_offset_hours: int = 3

    shorts_theme_name: str = "shorts_bold"
    shorts_theme: VideoTheme = field(default_factory=default_short_theme)
    long_theme_name: str = "long_cinema"
    long_theme: VideoTheme = field(default_factory=default_long_theme)

    shorts_min_seconds: int = DEFAULT_SHORTS_MIN_SECONDS
    shorts_max_seconds: int = DEFAULT_SHORTS_MAX_SECONDS
    long_min_seconds: int = DEFAULT_LONG_MIN_SECONDS
    long_max_seconds: int = DEFAULT_LONG_MAX_SECONDS
    long_target_minutes: int = DEFAULT_LONG_TARGET_MINUTES
    generate_thumbnails: bool = True

    youtube_privacy: str = "scheduled"
    youtube_category_id: str = "1"
    youtube_made_for_kids: bool = True
    youtube_notify_subscribers: bool = True
    youtube_add_shorts_tag: bool = True
    youtube_shorts_playlist_id: str = ""
    youtube_long_playlist_id: str = ""
    youtube_daily_upload_cap: int = DEFAULT_DAILY_UPLOAD_CAP

    youtube_client_id: str = ""
    youtube_client_secret: str = field(default="", repr=False)
    youtube_refresh_token: str = field(default="", repr=False)
    youtube_channel_id: str = ""

    pexels_key: str = field(default="", repr=False)
    pixabay_key: str = field(default="", repr=False)
    video_source: str = ""
    video_engine: str = "mpt"
    hf_token: str = field(default="", repr=False)
    pollinations_api_key: str = field(default="", repr=False)
    gemini_key: str = field(default="", repr=False)
    gemini_base: str = DEFAULT_LLM_BASE
    gemini_model: str = DEFAULT_MODEL
    telegram_token: str = field(default="", repr=False)
    telegram_chat: str = field(default="", repr=False)
    buffer_api_key: str = field(default="", repr=False)
    buffer_pinterest_channel_id: str = ""
    buffer_pinterest_board_id: str = ""

    output_dir: Path = field(default_factory=lambda: ROOT / "output")
    mpt_dir: Path = field(default_factory=lambda: Path(os.getenv("MPT_DIR", str(ROOT.parent / "mpt"))))
    fallback_font_path: str = DEFAULT_FALLBACK_FONT
    content_file: Path = CONTENT_FILE
    override_topic: str = ""


def load_dotenv_file(env_path: Optional[Path] = None) -> Optional[Path]:
    """Загружает переменные из .env без перезаписи уже установленных системных значений."""
    path = env_path if env_path is not None else (ROOT / ".env")
    if not path.is_file():
        return None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)
    return path


def _int_from_env(
    cli_value: Optional[int],
    env_name: str,
    default: int,
    low: int,
    high: int,
    *,
    label: str,
) -> int:
    if cli_value is not None:
        val = int(cli_value)
    else:
        raw = os.getenv(env_name, "").strip()
        try:
            val = int(raw) if raw else int(default)
        except ValueError as exc:
            raise ConfigError(f"{label} must be an integer ({low}..{high})") from exc
    if not low <= val <= high:
        raise ConfigError(f"{label} must be in range {low}..{high} (got {val})")
    return val


def load_config(args: argparse.Namespace) -> Config:
    raw_env_file = (getattr(args, "env_file", "") or "").strip()
    if raw_env_file:
        env_path = Path(raw_env_file)
        if not env_path.is_file():
            raise ConfigError(f"env file not found: {env_path}")
        load_dotenv_file(env_path)
    else:
        load_dotenv_file()

    app_env = (getattr(args, "env", None) or os.getenv("APP_ENV") or "prod").strip().lower()
    env_profile = load_environment_profile(app_env)

    mode = getattr(args, "mode", None) or os.getenv("MODE") or str(env_profile.get("default_mode", "dry_run"))
    if mode not in {"dry_run", "production"}:
        raise ConfigError("mode must be dry_run or production")

    format_filter = (getattr(args, "format", None) or "all").strip().lower()
    if format_filter not in {"all", "short", "long"}:
        raise ConfigError("--format must be all, short, or long")

    target_date = None
    raw_date = (getattr(args, "date", "") or os.getenv("TARGET_DATE", "")).strip()
    if raw_date:
        try:
            target_date = date.fromisoformat(raw_date)
        except ValueError as exc:
            raise ConfigError("--date must be YYYY-MM-DD") from exc

    offline = bool(getattr(args, "offline", False))
    if not offline and mode == "dry_run":
        offline = bool(env_profile.get("default_offline", False))

    enable_shorts = parse_bool(os.getenv("ENABLE_SHORTS"), True)
    enable_long_videos = parse_bool(os.getenv("ENABLE_LONG_VIDEOS"), True)

    shorts_max = _int_from_env(
        getattr(args, "max_shorts", None),
        "SHORTS_MAX_PER_RUN",
        int(env_profile.get("default_max_shorts", 2)),
        1,
        6,
        label="SHORTS_MAX_PER_RUN",
    )
    long_max = _int_from_env(
        getattr(args, "max_longs", None),
        "LONG_MAX_PER_RUN",
        int(env_profile.get("default_max_longs", 1)),
        1,
        3,
        label="LONG_MAX_PER_RUN",
    )

    shorts_post_times = parse_time_list(
        os.getenv("SHORTS_POST_TIMES", ",".join(DEFAULT_SHORTS_TIMES)),
        label="SHORTS_POST_TIMES",
    )
    long_post_times = parse_time_list(
        os.getenv("LONG_POST_TIMES", ",".join(DEFAULT_LONG_TIMES)),
        label="LONG_POST_TIMES",
    )
    long_post_days = parse_weekday_list(os.getenv("LONG_POST_DAYS", ",".join(DEFAULT_LONG_DAYS)))
    timezone_offset = _int_from_env(None, "TIMEZONE_OFFSET_HOURS", 3, -12, 14, label="TIMEZONE_OFFSET_HOURS")

    raw_themes_file = (getattr(args, "themes_file", "") or "").strip()
    themes_path = Path(raw_themes_file) if raw_themes_file else None
    shorts_theme_name = (
        getattr(args, "shorts_theme", "")
        or os.getenv("SHORTS_THEME")
        or str(env_profile.get("default_shorts_theme", "shorts_bold"))
    ).strip()
    long_theme_name = (
        getattr(args, "long_theme", "")
        or os.getenv("LONG_THEME")
        or str(env_profile.get("default_long_theme", "long_cinema"))
    ).strip()

    shorts_theme = load_video_theme(shorts_theme_name, themes_path, expected_format="short")
    long_theme = load_video_theme(long_theme_name, themes_path, expected_format="long")

    shorts_min_s = _int_from_env(None, "SHORTS_MIN_SECONDS", DEFAULT_SHORTS_MIN_SECONDS, 8, 175, label="SHORTS_MIN_SECONDS")
    shorts_max_s = _int_from_env(None, "SHORTS_MAX_SECONDS", DEFAULT_SHORTS_MAX_SECONDS, 15, 180, label="SHORTS_MAX_SECONDS")
    if shorts_min_s >= shorts_max_s:
        raise ConfigError("SHORTS_MIN_SECONDS must be less than SHORTS_MAX_SECONDS")

    long_min_s = _int_from_env(None, "LONG_MIN_SECONDS", DEFAULT_LONG_MIN_SECONDS, 65, 1700, label="LONG_MIN_SECONDS")
    long_max_s = _int_from_env(None, "LONG_MAX_SECONDS", DEFAULT_LONG_MAX_SECONDS, 120, 3600, label="LONG_MAX_SECONDS")
    if long_min_s >= long_max_s:
        raise ConfigError("LONG_MIN_SECONDS must be less than LONG_MAX_SECONDS")

    long_target_min = _int_from_env(
        None, "LONG_TARGET_MINUTES", DEFAULT_LONG_TARGET_MINUTES, 2, 15, label="LONG_TARGET_MINUTES"
    )
    generate_thumbnails = parse_bool(os.getenv("GENERATE_THUMBNAILS"), True)

    youtube_privacy = (
        os.getenv("YOUTUBE_PRIVACY")
        or str(env_profile.get("default_privacy", "scheduled"))
    ).strip().lower()
    if youtube_privacy not in PRIVACY_MODES:
        raise ConfigError(f"YOUTUBE_PRIVACY must be one of: {', '.join(sorted(PRIVACY_MODES))}")

    category_id = (os.getenv("YOUTUBE_CATEGORY_ID") or "1").strip()
    if not category_id.isdigit():
        raise ConfigError("YOUTUBE_CATEGORY_ID must be numeric (e.g. 1, 22, 27, 28)")

    made_for_kids = parse_bool(os.getenv("YOUTUBE_MADE_FOR_KIDS"), True)
    notify_subs = parse_bool(os.getenv("YOUTUBE_NOTIFY_SUBSCRIBERS"), True)
    add_shorts_tag = parse_bool(os.getenv("YOUTUBE_ADD_SHORTS_TAG"), True)
    daily_cap = _int_from_env(
        None, "YOUTUBE_DAILY_UPLOAD_CAP", DEFAULT_DAILY_UPLOAD_CAP, 1, 50, label="YOUTUBE_DAILY_UPLOAD_CAP"
    )

    raw_content_file = (getattr(args, "content_file", "") or "").strip()
    content_path = Path(raw_content_file) if raw_content_file else CONTENT_FILE
    fallback_font_path = os.getenv("FALLBACK_FONT_PATH", "").strip() or DEFAULT_FALLBACK_FONT

    return Config(
        mode=mode,
        app_env=app_env,
        event=os.getenv("GITHUB_EVENT_NAME", ""),
        target_date=target_date,
        confirm=getattr(args, "confirm", "") or os.getenv("CONFIRM", ""),
        offline=offline,
        no_llm=bool(getattr(args, "no_llm", False)),
        enable_shorts=enable_shorts,
        enable_long_videos=enable_long_videos,
        format_filter=format_filter,
        shorts_max_per_run=shorts_max,
        long_max_per_run=long_max,
        shorts_post_times=shorts_post_times,
        long_post_times=long_post_times,
        long_post_days=long_post_days,
        timezone_offset_hours=timezone_offset,
        shorts_theme_name=shorts_theme_name,
        shorts_theme=shorts_theme,
        long_theme_name=long_theme_name,
        long_theme=long_theme,
        shorts_min_seconds=shorts_min_s,
        shorts_max_seconds=shorts_max_s,
        long_min_seconds=long_min_s,
        long_max_seconds=long_max_s,
        long_target_minutes=long_target_min,
        generate_thumbnails=generate_thumbnails,
        youtube_privacy=youtube_privacy,
        youtube_category_id=category_id,
        youtube_made_for_kids=made_for_kids,
        youtube_notify_subscribers=notify_subs,
        youtube_add_shorts_tag=add_shorts_tag,
        youtube_shorts_playlist_id=os.getenv("YOUTUBE_SHORTS_PLAYLIST_ID", "").strip(),
        youtube_long_playlist_id=os.getenv("YOUTUBE_LONG_PLAYLIST_ID", "").strip(),
        youtube_daily_upload_cap=daily_cap,
        youtube_client_id=os.getenv("YOUTUBE_CLIENT_ID", "").strip(),
        youtube_client_secret=os.getenv("YOUTUBE_CLIENT_SECRET", "").strip(),
        youtube_refresh_token=os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip(),
        youtube_channel_id=os.getenv("YOUTUBE_CHANNEL_ID", "").strip(),
        pexels_key=os.getenv("PEXELS_API_KEY", "").strip(),
        pixabay_key=os.getenv("PIXABAY_API_KEY", "").strip(),
        video_source=os.getenv("VIDEO_SOURCE", "").strip().lower(),
        video_engine=(os.getenv("VIDEO_ENGINE") or "storybook").strip().lower(),
        hf_token=os.getenv("HF_TOKEN", "").strip(),
        pollinations_api_key=os.getenv("POLLINATIONS_API_KEY", "").strip(),
        gemini_key=(os.getenv("DEEPSEEK_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip(),
        gemini_base=os.getenv("FREE_LLM_BASE_URL", DEFAULT_LLM_BASE).strip() or DEFAULT_LLM_BASE,
        gemini_model=os.getenv("FREE_LLM_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat=os.getenv("ADMIN_CHAT_ID", "").strip(),
        buffer_api_key=os.getenv("BUFFER_API_KEY", "").strip(),
        buffer_pinterest_channel_id=os.getenv("BUFFER_PINTEREST_CHANNEL_ID", "").strip(),
        buffer_pinterest_board_id=os.getenv("BUFFER_PINTEREST_BOARD_ID", "").strip(),
        output_dir=Path(os.getenv("OUTPUT_DIR", str(ROOT / "output"))),
        mpt_dir=Path(os.getenv("MPT_DIR", str(ROOT.parent / "mpt"))),
        fallback_font_path=fallback_font_path,
        content_file=content_path,
        override_topic=(getattr(args, "topic", "") or os.getenv("OVERRIDE_TOPIC", "")).strip(),
    )


def resolve_video_source(cfg: Config) -> tuple[str, str]:
    """Выбирает активный видеосток (Pixabay или Pexels) и возвращает (source, api_key)."""
    explicit = cfg.video_source.strip().lower()
    if explicit == "pixabay":
        return ("pixabay", cfg.pixabay_key)
    if explicit == "pexels":
        return ("pexels", cfg.pexels_key)
    if cfg.pixabay_key:
        return ("pixabay", cfg.pixabay_key)
    if cfg.pexels_key:
        return ("pexels", cfg.pexels_key)
    return ("pixabay", "")


def _redact(text: str, secrets: Iterable[str]) -> str:
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "[redacted]")
    return out


def redact_for_config(text: str, cfg: Config) -> str:
    return _redact(
        text,
        [
            cfg.youtube_client_secret,
            cfg.youtube_refresh_token,
            cfg.pexels_key,
            cfg.pixabay_key,
            cfg.hf_token,
            cfg.pollinations_api_key,
            cfg.gemini_key,
            cfg.telegram_token,
        ],
    )


def require_production_config(cfg: Config) -> None:
    if cfg.offline:
        raise ConfigError("--offline cannot be used with production")
    if not cfg.enable_shorts and not cfg.enable_long_videos:
        raise ConfigError("both ENABLE_SHORTS and ENABLE_LONG_VIDEOS are disabled")
    engine = (cfg.video_engine or "storybook").strip().lower()
    if engine not in {"storybook", "mpt"}:
        raise ConfigError(f"VIDEO_ENGINE must be 'storybook' or 'mpt' (got {cfg.video_engine!r})")

    required_pairs: list[tuple[str, str]] = [
        ("YOUTUBE_CLIENT_ID", cfg.youtube_client_id),
        ("YOUTUBE_CLIENT_SECRET", cfg.youtube_client_secret),
        ("YOUTUBE_REFRESH_TOKEN", cfg.youtube_refresh_token),
    ]
    if engine == "mpt":
        explicit = cfg.video_source.strip().lower()
        if explicit and explicit not in {"pixabay", "pexels"}:
            raise ConfigError(f"VIDEO_SOURCE must be 'pixabay' or 'pexels' (got {cfg.video_source!r})")
        source, stock_key = resolve_video_source(cfg)
        stock_label = "PEXELS_API_KEY" if source == "pexels" else "PIXABAY_API_KEY (or PEXELS_API_KEY)"
        required_pairs.insert(0, (stock_label, stock_key))

    missing = [name for name, value in required_pairs if not value]
    if missing:
        raise ConfigError("missing required configuration: " + ", ".join(missing))
    if engine == "mpt" and not (cfg.mpt_dir / "cli.py").exists():
        raise ConfigError(f"MoneyPrinterTurbo not found at MPT_DIR ({cfg.mpt_dir})")


# ── Time and dual-format slot planning ──────────────────────────────────────


def local_tz(offset_hours: int = 3) -> timezone:
    return timezone(timedelta(hours=offset_hours), f"UTC{offset_hours:+d}")


def local_now(offset_hours: int = 3) -> datetime:
    return datetime.now(UTC).astimezone(local_tz(offset_hours))


def parse_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        text = re.sub(r"(\.\d{6})\d+", r"\1", text)
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def slot_datetime(day: date, hhmm: str, offset_hours: int = 3) -> datetime:
    hour, minute = (int(part) for part in hhmm.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=local_tz(offset_hours))


def slot_label(slot: datetime, offset_hours: Optional[int] = None) -> str:
    if offset_hours is not None:
        local_dt = slot.astimezone(local_tz(offset_hours))
    else:
        local_dt = slot
    return local_dt.strftime("%Y-%m-%d %H:%M")


@dataclass(frozen=True)
class ExistingVideo:
    id: str
    title: str
    privacy_status: str
    publish_at: Optional[datetime]
    published_at: Optional[datetime]
    duration_seconds: int = 0
    is_short: bool = False

    @property
    def effective_time(self) -> Optional[datetime]:
        return self.publish_at or self.published_at

    def matches_slot(self, slot: datetime, tolerance: timedelta = SLOT_TOLERANCE) -> bool:
        target = self.effective_time
        if target is None:
            return False
        return abs((target.astimezone(UTC) - slot.astimezone(UTC)).total_seconds()) <= tolerance.total_seconds()


@dataclass(frozen=True)
class ScheduledSlot:
    kind: str  # "short" | "long"
    scheduled_at: datetime
    theme_name: str


@dataclass
class Plan:
    slots: list[ScheduledSlot] = field(default_factory=list)
    skipped_reasons: list[str] = field(default_factory=list)
    reason: str = ""
    existing_today_count: int = 0
    next_long_slot: Optional[datetime] = None


def plan_slots(
    now: datetime,
    existing: Iterable[ExistingVideo],
    *,
    enable_shorts: bool = True,
    enable_long_videos: bool = True,
    format_filter: str = "all",
    shorts_times: Iterable[str] = DEFAULT_SHORTS_TIMES,
    long_times: Iterable[str] = DEFAULT_LONG_TIMES,
    long_days: Iterable[str] = DEFAULT_LONG_DAYS,
    shorts_max_per_run: int = 2,
    long_max_per_run: int = 1,
    shorts_theme: str = "shorts_bold",
    long_theme: str = "long_cinema",
    daily_upload_cap: int = DEFAULT_DAILY_UPLOAD_CAP,
    timezone_offset_hours: int = 3,
    target_day: Optional[date] = None,
    min_lead: timedelta = MIN_LEAD,
) -> Plan:
    """Планирует будущие слоты для Shorts (ежедневно) и длинных видео (по дням недели)."""
    now_utc = now.astimezone(UTC)
    tz = local_tz(timezone_offset_hours)
    now_local = now_utc.astimezone(tz)
    posts = list(existing)

    want_shorts = enable_shorts and format_filter in {"all", "short"}
    want_long = enable_long_videos and format_filter in {"all", "long"}
    if not want_shorts and not want_long:
        return Plan(slots=[], reason="formats_disabled")

    day_uploads: dict[date, int] = {}
    for post in posts:
        eff = post.effective_time
        if eff is not None:
            local_d = eff.astimezone(tz).date()
            day_uploads[local_d] = day_uploads.get(local_d, 0) + 1
    existing_today_count = day_uploads.get(now_local.date(), 0)

    skipped_reasons: list[str] = []
    short_slots: list[ScheduledSlot] = []
    long_slots: list[ScheduledSlot] = []

    s_times = tuple(sorted(set(shorts_times)))
    if want_shorts and s_times:
        if target_day is not None:
            days = [target_day]
        else:
            days = [now_local.date()]
            last_today = slot_datetime(days[0], s_times[-1], timezone_offset_hours)
            if now_utc >= (last_today - min_lead).astimezone(UTC):
                days.append(days[0] + timedelta(days=1))
        for day in days:
            for hhmm in s_times:
                slot = slot_datetime(day, hhmm, timezone_offset_hours)
                if slot.astimezone(UTC) - now_utc < min_lead:
                    continue
                if any(post.matches_slot(slot) for post in posts):
                    skipped_reasons.append(f"short {slot_label(slot, timezone_offset_hours)}: occupied")
                    continue
                if len(short_slots) >= shorts_max_per_run:
                    break
                short_slots.append(ScheduledSlot("short", slot, shorts_theme))
            if target_day is not None or short_slots:
                break

    l_times = tuple(sorted(set(long_times)))
    allowed_days = {d.strip().lower() for d in long_days if d.strip()}
    next_long_slot: Optional[datetime] = None

    if enable_long_videos and l_times and allowed_days:
        for offset in range(0, 8):
            candidate_day = now_local.date() + timedelta(days=offset)
            if WEEKDAY_CODES[candidate_day.weekday()] not in allowed_days:
                continue
            for hhmm in l_times:
                cand = slot_datetime(candidate_day, hhmm, timezone_offset_hours)
                if cand.astimezone(UTC) - now_utc >= min_lead:
                    next_long_slot = cand
                    break
            if next_long_slot is not None:
                break

    if want_long and l_times and allowed_days:
        if target_day is not None:
            if WEEKDAY_CODES[target_day.weekday()] in allowed_days:
                for hhmm in l_times:
                    slot = slot_datetime(target_day, hhmm, timezone_offset_hours)
                    if slot.astimezone(UTC) - now_utc < min_lead:
                        continue
                    if any(post.matches_slot(slot) for post in posts):
                        skipped_reasons.append(f"long {slot_label(slot, timezone_offset_hours)}: occupied")
                        continue
                    if len(long_slots) >= long_max_per_run:
                        break
                    long_slots.append(ScheduledSlot("long", slot, long_theme))
            else:
                skipped_reasons.append(
                    f"long {target_day.isoformat()}: weekday {WEEKDAY_CODES[target_day.weekday()]} not in LONG_POST_DAYS"
                )
        else:
            # Берём ближайший день с будущим слотом по расписанию и не перескакиваем на следующую неделю,
            # если этот ближайший слот уже занят на YouTube.
            for offset in range(0, 8):
                candidate_day = now_local.date() + timedelta(days=offset)
                if WEEKDAY_CODES[candidate_day.weekday()] not in allowed_days:
                    continue
                future_day_slots = [
                    slot_datetime(candidate_day, hhmm, timezone_offset_hours)
                    for hhmm in l_times
                    if slot_datetime(candidate_day, hhmm, timezone_offset_hours).astimezone(UTC) - now_utc >= min_lead
                ]
                if not future_day_slots:
                    continue
                for slot in future_day_slots:
                    if any(post.matches_slot(slot) for post in posts):
                        skipped_reasons.append(f"long {slot_label(slot, timezone_offset_hours)}: occupied")
                        continue
                    if len(long_slots) >= long_max_per_run:
                        break
                    long_slots.append(ScheduledSlot("long", slot, long_theme))
                break

    combined = sorted([*short_slots, *long_slots], key=lambda item: item.scheduled_at.astimezone(UTC))
    accepted: list[ScheduledSlot] = []
    capped = False
    for item in combined:
        local_d = item.scheduled_at.astimezone(tz).date()
        if day_uploads.get(local_d, 0) >= daily_upload_cap:
            capped = True
            skipped_reasons.append(
                f"{item.kind} {slot_label(item.scheduled_at, timezone_offset_hours)}: daily cap ({daily_upload_cap}) reached"
            )
            continue
        accepted.append(item)
        day_uploads[local_d] = day_uploads.get(local_d, 0) + 1

    reason = ""
    if not accepted:
        reason = "daily_cap_reached" if capped else "no_future_slots"

    return Plan(
        slots=accepted,
        skipped_reasons=skipped_reasons,
        reason=reason,
        existing_today_count=existing_today_count,
        next_long_slot=next_long_slot,
    )


# ── Content configuration & Script validation ───────────────────────────────


MAX_SHORT_SENTENCE_MARKS = 22

UNSAFE_PATTERNS = re.compile(
    r"\b("
    r"coercion|harass\w*|stalk\w*|violence|self[- ]?harm|suicide|"
    r"scam\w*|fraud\w*|phishing|steal\w* money|illegal drug\w*|"
    r"насили[еяю]|суицид\w*|наркотик\w*|мошеннич\w*|обман\w* (?:людей|банк)"
    r")\b",
    re.IGNORECASE | re.UNICODE,
)

GUARANTEE_PATTERNS = re.compile(
    r"\b(guarantee|guaranteed|100% works|never fails|гарантиру[юем]|сто процентов сработает)\b",
    re.IGNORECASE | re.UNICODE,
)

BAD_STYLE_PATTERNS = re.compile(
    r"(?:https?://|www\.|#\w|```|\*\*|__|[\U0001F300-\U0001FAFF\u2600-\u27BF])",
    re.UNICODE,
)

CANON_FORBIDDEN_PATTERNS = re.compile(
    r"(?:"
    r"fix[- ]?it\s+friends|"
    r"\bbonnie\b[^.!?]{0,60}\b(?:aviator\s+)?goggles\b|"
    r"\bбонни\b[^.!?]{0,60}\bочк\w*|"
    r"\bpurple\b[^.!?]{0,40}\bollie\b|\bollie\b[^.!?]{0,40}\bpurple\b|"
    r"\bфиолетов\w*\b[^.!?]{0,40}\bоли\b|\bоли\b[^.!?]{0,40}\bфиолетов\w*|"
    r"\bbruno\b[^.!?]{0,60}\b(?:boots?|shoes?|sneakers?)\b|"
    r"\bбруно\b[^.!?]{0,60}\b(?:ботин\w*|обув\w*|кроссов\w*)|"
    r"\bspark\b[^.!?]{0,60}\b(?:yellow\s+)?hard\s*hat\b|"
    r"\bспарк\b[^.!?]{0,60}\bкаск\w*"
    r")",
    re.IGNORECASE | re.UNICODE,
)


def load_character_canon(path: Optional[Path] = None) -> dict[str, Any]:
    """Загружает зафиксированный канон четвёрки героев Menderwood / «Починим мир!»."""
    if path is not None:
        data = _read_json_mapping(path, "canon")
        data.setdefault("_source", path.name)
        return data

    canon: dict[str, Any] = {}
    if CANON_FILE.is_file():
        canon = _read_json_mapping(CANON_FILE, "canon")

    if PROJECT_CANON_MANIFEST.is_file():
        manifest = _read_json_mapping(PROJECT_CANON_MANIFEST, "character lock manifest")
        proj = dict(canon.get("project") or {})
        proj.update(manifest.get("project") or {})
        proj.setdefault("brand_en", "Menderwood")
        proj.setdefault("brand_ru", "Починим мир!")
        proj.setdefault("forbidden_brand_names", ["Fix-It Friends"])
        proj.setdefault(
            "visual_style",
            "Pixar/DreamWorks family-friendly 3D, warm 5200K sunlit woodland workshop village, calm low-stimulation pacing",
        )
        merged_heroes: dict[str, Any] = {}
        local_heroes = canon.get("heroes") or {}
        for hero_id, hero_data in (manifest.get("heroes") or {}).items():
            if not isinstance(hero_data, dict):
                continue
            merged = dict(local_heroes.get(hero_id) or {})
            merged.update(hero_data)
            merged_heroes[hero_id] = merged
        canon["project"] = proj
        if merged_heroes:
            canon["heroes"] = merged_heroes
        canon["_source"] = "CHAR_LOCK_MANIFEST.json + config/canon.json"
    elif canon:
        canon["_source"] = "config/canon.json"
    else:
        raise ConfigError(f"character canon not found at {CANON_FILE} or {PROJECT_CANON_MANIFEST}")
    return canon


def build_canon_prompt_block(canon: dict[str, Any], language: str = "ru") -> str:
    """Формирует жёсткий блок фиксации 4 героев и бренда для системного промпта LLM."""
    project = canon.get("project") or {}
    brand_en = str(project.get("brand_en") or "Menderwood")
    brand_ru = str(project.get("brand_ru") or "Починим мир!")
    handle = str(project.get("youtube_handle") or project.get("handle") or "@menderwood")
    forbidden_brands = ", ".join(str(b) for b in (project.get("forbidden_brand_names") or ["Fix-It Friends"]))
    visual_style = str(
        project.get("visual_style")
        or "Pixar/DreamWorks family-friendly 3D, warm 5200K sunlit woodland workshop village, calm low-stimulation pacing"
    )
    heroes = canon.get("heroes") or {}
    order = project.get("scale_order_tallest_to_shortest") or [
        "CHAR_BRUNO_V1",
        "CHAR_BONNIE_V1",
        "CHAR_SPARK_V1",
        "CHAR_OLLIE_V1",
    ]
    lang_key = "ru" if str(language).lower().startswith("ru") else "en"

    lines = [
        f"LOCKED SERIES CANON ({brand_ru} / {brand_en}, {handle}):",
        f"- Visual world: {visual_style}.",
        f"- Forbidden legacy brand names (NEVER mention): {forbidden_brands}.",
        "- Keep ONLY these 4 fixed heroes in strict height order (tallest to shortest: Bruno 100cm > Bonnie 95cm > Spark 85cm > Ollie 78cm). Do NOT invent, rename, or alter any hero:",
    ]
    for idx, hero_id in enumerate(order, start=1):
        hero = heroes.get(hero_id)
        if not isinstance(hero, dict):
            continue
        name = f"{hero.get('name_ru', '')} ({hero.get('name_en', hero_id)})" if lang_key == "ru" else str(hero.get("name_en", hero_id))
        species = str(hero.get("species") or "")
        height_cm = round(float(hero.get("height_m") or 0) * 100)
        must = "; ".join(str(m) for m in (hero.get("must_have") or [])[:4])
        never = "; ".join(str(n) for n in (hero.get("never_include") or [])[:3])
        gag = str(((hero.get("comedy_gags") or {}).get(lang_key)) or ((hero.get("comedy_gags") or {}).get("en")) or "")
        lines.append(
            f"  {idx}. {name} [{hero_id}, {species}, {height_cm} cm]: MUST HAVE {must}. NEVER: {never}."
            + (f" Comedy gag: {gag}" if gag else "")
        )
    return "\n".join(lines)


def load_content_config(path: Optional[Path] = None) -> dict[str, Any]:
    """Читает config/content.json с паспортом канала и блоками shorts / long_videos."""
    target = path if path is not None else CONTENT_FILE
    data = _read_json_mapping(target, "content")
    channel = data.get("channel")
    shorts = data.get("shorts")
    long_videos = data.get("long_videos")
    if not isinstance(channel, dict) or not isinstance(shorts, dict) or not isinstance(long_videos, dict):
        raise ConfigError(f"content file {target} must contain 'channel', 'shorts', and 'long_videos' objects")
    return data


def normalize_title_key(title: str) -> str:
    cleaned = re.sub(r"[^\w\s]+|_", " ", (title or "").lower(), flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()


def title_is_similar(title: str, avoid_titles: Iterable[str], threshold: float = 0.84) -> bool:
    key = normalize_title_key(title)
    if not key:
        return True
    for other in avoid_titles:
        other_key = normalize_title_key(other)
        if not other_key:
            continue
        if key == other_key:
            return True
        if SequenceMatcher(None, key, other_key).ratio() >= threshold:
            return True
    return False


def parse_script_json(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text[match.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError("response did not contain a JSON object")


def _clean_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _clean_terms(terms_value: Any) -> str:
    if isinstance(terms_value, (list, tuple)):
        terms = ", ".join(str(item).strip() for item in terms_value if str(item).strip())
    else:
        terms = str(terms_value or "")
    return re.sub(r"\s*,\s*", ", ", terms).strip().strip(",")


def normalize_short_script(script: dict[str, Any]) -> dict[str, str]:
    if not isinstance(script, dict):
        raise ValueError("script must be a JSON object")
    missing = [key for key in ("title", "hook", "body", "cta", "terms") if not str(script.get(key) or "").strip()]
    if missing:
        raise ValueError("missing fields: " + ", ".join(missing))
    return {
        "title": _clean_line(script["title"]),
        "hook": _clean_line(script["hook"]),
        "body": _clean_line(script["body"]),
        "cta": _clean_line(script["cta"]),
        "terms": _clean_terms(script["terms"]),
    }


def validate_short_script(script: dict[str, Any], avoid_titles: Iterable[str] = ()) -> tuple[bool, str]:
    try:
        s = normalize_short_script(script)
    except ValueError as exc:
        return False, str(exc)

    all_text = " ".join((s["title"], s["hook"], s["body"], s["cta"]))
    if "<" in all_text or ">" in all_text:
        return False, "script contains angle brackets (< or >), which YouTube rejects"
    if BAD_STYLE_PATTERNS.search(all_text):
        return False, "script contains markdown, a URL, a hashtag or an emoji"
    if UNSAFE_PATTERNS.search(all_text):
        return False, "script contains unsafe or harmful language"
    if GUARANTEE_PATTERNS.search(all_text):
        return False, "script makes an unrealistic guarantee"
    if CANON_FORBIDDEN_PATTERNS.search(all_text):
        return False, "script violates Menderwood character canon or uses forbidden legacy brand"

    if not 5 <= len(s["title"]) <= 100:
        return False, "title must be 5-100 characters"
    if title_is_similar(s["title"], avoid_titles):
        return False, "title is too similar to an existing video"

    hook_words = len(s["hook"].split())
    body_words = len(s["body"].split())
    cta_words = len(s["cta"].split())
    total_words = hook_words + body_words + cta_words

    if not 3 <= hook_words <= 16:
        return False, "hook must be 3-16 words"
    if not 18 <= body_words <= 90:
        return False, "body must be 18-90 words"
    if not 2 <= cta_words <= 18:
        return False, "cta must be 2-18 words"
    if not 30 <= total_words <= 130:
        return False, "short script must be 30-130 spoken words in total"

    spoken = " ".join((s["hook"], s["body"], s["cta"]))
    marks = len(re.findall(r"[.!?]", spoken))
    if marks > MAX_SHORT_SENTENCE_MARKS:
        return False, f"script has {marks} sentence breaks; keep it to {MAX_SHORT_SENTENCE_MARKS} or fewer"

    body_lower = s["body"].lower()
    has_concrete = bool(
        re.search(r"['\"\u201c\u201d\u00ab\u00bb][^'\"\u201c\u201d\u00ab\u00bb]{3,}['\"\u201c\u201d\u00ab\u00bb]", s["body"])
        or re.search(r"\d", s["body"])
        or any(word in body_lower for word in ("instead", "вместо", "наоборот"))
    )
    if not has_concrete:
        return False, "body needs one concrete element: a quoted phrase, a number, or instead/вместо"

    terms = [part.strip() for part in s["terms"].split(",") if part.strip()]
    if not 3 <= len(terms) <= 6:
        return False, "terms must contain 3-6 comma-separated phrases"
    for term in terms:
        if not 1 <= len(term.split()) <= 5:
            return False, "each Pexels term must be 1-5 words"
        if BAD_STYLE_PATTERNS.search(term):
            return False, "Pexels terms must not contain markdown, URLs, hashtags or emoji"
    return True, ""


def normalize_long_script(script: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(script, dict):
        raise ValueError("long script must be a JSON object")
    for field_name in ("title", "hook", "cta"):
        if not str(script.get(field_name) or "").strip():
            raise ValueError(f"missing field: {field_name}")
    raw_chapters = script.get("chapters")
    if not isinstance(raw_chapters, list) or not raw_chapters:
        raise ValueError("chapters must be a non-empty list")

    chapters: list[dict[str, str]] = []
    for idx, ch in enumerate(raw_chapters, start=1):
        if not isinstance(ch, dict):
            raise ValueError(f"chapter #{idx} must be an object")
        ch_title = _clean_line(ch.get("title"))
        ch_narr = _clean_line(ch.get("narration"))
        if not ch_title or not ch_narr:
            raise ValueError(f"chapter #{idx} must have title and narration")
        chapters.append(
            {
                "title": ch_title,
                "narration": ch_narr,
                "terms": _clean_terms(ch.get("terms", "")),
            }
        )

    return {
        "title": _clean_line(script["title"]),
        "hook": _clean_line(script["hook"]),
        "thumbnail_text": _clean_line(script.get("thumbnail_text", "")),
        "chapters": chapters,
        "cta": _clean_line(script["cta"]),
        "terms": _clean_terms(script.get("terms", "")),
    }


def collect_video_terms(kind: str, script: dict[str, Any]) -> str:
    """Собирает дедуплицированный список английских поисковых фраз для Pexels."""
    if kind == "short":
        return _clean_terms(script.get("terms", ""))
    seen: set[str] = set()
    phrases: list[str] = []
    sources: list[str] = [str(script.get("terms") or "")]
    for ch in script.get("chapters") or []:
        if isinstance(ch, dict):
            sources.append(str(ch.get("terms") or ""))
    for src in sources:
        for raw in src.split(","):
            phrase = raw.strip()
            key = phrase.lower()
            if phrase and key not in seen:
                seen.add(key)
                phrases.append(phrase)
    return ", ".join(phrases[:12])


def validate_long_script(script: dict[str, Any], avoid_titles: Iterable[str] = ()) -> tuple[bool, str]:
    try:
        s = normalize_long_script(script)
    except ValueError as exc:
        return False, str(exc)

    parts = [s["title"], s["hook"], s["thumbnail_text"], s["cta"]]
    for ch in s["chapters"]:
        parts.extend((ch["title"], ch["narration"]))
    joined = " ".join(part for part in parts if part)

    if "<" in joined or ">" in joined:
        return False, "long script contains angle brackets (< or >), which YouTube rejects"
    if BAD_STYLE_PATTERNS.search(joined):
        return False, "long script contains markdown, a URL, a hashtag or an emoji"
    if UNSAFE_PATTERNS.search(joined):
        return False, "long script contains unsafe or harmful language"
    if GUARANTEE_PATTERNS.search(joined):
        return False, "long script makes an unrealistic guarantee"
    if CANON_FORBIDDEN_PATTERNS.search(joined):
        return False, "long script violates Menderwood character canon or uses forbidden legacy brand"

    if not 8 <= len(s["title"]) <= 100:
        return False, "long title must be 8-100 characters"
    if len(s["thumbnail_text"]) > 45:
        return False, "thumbnail_text must be 45 characters or fewer"
    if title_is_similar(s["title"], avoid_titles):
        return False, "long title is too similar to an existing video"

    hook_words = len(s["hook"].split())
    cta_words = len(s["cta"].split())
    if not 8 <= hook_words <= 55:
        return False, "long hook must be 8-55 words"
    if not 4 <= cta_words <= 55:
        return False, "long cta must be 4-55 words"

    if not 3 <= len(s["chapters"]) <= 8:
        return False, "long script must have 3-8 chapters"

    chapter_words = 0
    for idx, ch in enumerate(s["chapters"], start=1):
        if not 3 <= len(ch["title"]) <= 70:
            return False, f"chapter #{idx} title must be 3-70 characters"
        w = len(ch["narration"].split())
        if not 35 <= w <= 260:
            return False, f"chapter #{idx} narration must be 35-260 words (got {w})"
        chapter_words += w

    total_words = hook_words + chapter_words + cta_words
    if not 160 <= total_words <= 1800:
        return False, f"long script total spoken words must be 160-1800 (got {total_words})"

    combined_raw = collect_video_terms("long", s)
    terms = [part.strip() for part in combined_raw.split(",") if part.strip()]
    if not 4 <= len(terms) <= 12:
        return False, f"combined Pexels terms must contain 4-12 phrases (got {len(terms)})"
    for term in terms:
        if not 1 <= len(term.split()) <= 5:
            return False, "each Pexels term must be 1-5 words"
        if BAD_STYLE_PATTERNS.search(term):
            return False, "Pexels terms must not contain markdown, URLs, hashtags or emoji"
    return True, ""


def full_short_text(script: dict[str, Any]) -> str:
    hook = str(script["hook"]).rstrip()
    if not hook.endswith((".", "!", "?", ":")):
        hook += "."
    return f"{hook} {script['body']} {script['cta']}".strip()


def full_long_text(script: dict[str, Any]) -> str:
    segments: list[str] = []
    hook = str(script["hook"]).rstrip()
    if not hook.endswith((".", "!", "?", ":")):
        hook += "."
    segments.append(hook)
    for ch in script["chapters"]:
        narr = str(ch["narration"]).strip()
        if not narr.endswith((".", "!", "?")):
            narr += "."
        segments.append(narr)
    segments.append(str(script["cta"]).strip())
    return " ".join(segments).strip()


def full_script_text(kind: str, script: dict[str, Any]) -> str:
    return full_short_text(script) if kind == "short" else full_long_text(script)


def estimate_spoken_seconds(kind: str, script: dict[str, Any], voice_rate: float = 1.05) -> int:
    """Оценивает длительность озвучки в секундах по числу слов и скорости речи."""
    words = len(full_script_text(kind, script).split())
    wps = 2.25 * max(0.6, float(voice_rate))
    return max(5, round(words / wps))


def _format_timestamp(total_seconds: int) -> str:
    total_seconds = max(0, int(total_seconds))
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def estimate_chapter_timestamps(
    script: dict[str, Any],
    voice_rate: float = 1.05,
    total_duration: Optional[float] = None,
) -> list[tuple[str, str]]:
    """Рассчитывает таймкоды глав (начиная с 00:00), масштабируя их под фактическую длину видео."""
    wps = 2.25 * max(0.6, float(voice_rate))
    chapters = script.get("chapters") or []
    raw_starts: list[tuple[float, str]] = []
    elapsed = 0.0
    hook_words = len(str(script.get("hook") or "").split())
    cta_words = len(str(script.get("cta") or "").split())

    for idx, ch in enumerate(chapters):
        raw_starts.append((elapsed, str(ch["title"])))
        ch_words = len(str(ch["narration"]).split())
        elapsed += (hook_words + ch_words) / wps if idx == 0 else ch_words / wps

    total_estimated = elapsed + cta_words / wps
    scale = 1.0
    max_ts: Optional[int] = None
    if total_duration is not None and total_duration > 10.0 and total_estimated > 0.0:
        scale = float(total_duration) / total_estimated
        max_ts = max(1, int(total_duration) - 5)

    result: list[tuple[str, str]] = []
    for idx, (start_sec, ch_title) in enumerate(raw_starts):
        sec = 0 if idx == 0 else int(round(start_sec * scale))
        if max_ts is not None and idx > 0:
            sec = min(max_ts, max(idx, sec))
        result.append((_format_timestamp(sec), ch_title))
    return result


def _choose_topic(topics: Iterable[str], avoid_titles: Iterable[str]) -> str:
    pool = [str(t).strip() for t in topics if str(t).strip()]
    if not pool:
        return "приключения четвёрки героев Починим мир в Лесной деревне"
    used = " ".join(avoid_titles).lower()
    fresh = [topic for topic in pool if not any(word in used for word in topic.lower().split()[:2])]
    return random.choice(fresh or pool)


def _call_gemini_json(cfg: Config, system_prompt: str, user_prompt: str, max_tokens: int) -> Optional[dict[str, Any]]:
    body = {
        "model": cfg.gemini_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.9,
        "top_p": 0.95,
        "max_tokens": max_tokens,
    }
    url = cfg.gemini_base.rstrip("/") + "/chat/completions"
    for attempt in range(2):
        try:
            response = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {cfg.gemini_key}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=60,
            )
        except requests.RequestException as exc:
            print(f"  free LLM request failed: {type(exc).__name__}")
            if attempt == 0:
                time.sleep(3)
                continue
            return None
        if response.status_code in {429, 500, 502, 503, 504} and attempt == 0:
            print(f"  free LLM temporary status {response.status_code}; retrying once")
            time.sleep(4)
            continue
        if response.status_code != 200:
            print(f"  free LLM unavailable (HTTP {response.status_code}); using fallback pool")
            return None
        try:
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
            return parse_script_json(str(content))
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            print(f"  free LLM returned invalid JSON ({type(exc).__name__}); using fallback pool")
            return None
    return None


def generate_short_script_llm(
    cfg: Config, content_data: dict[str, Any], avoid_titles: Iterable[str]
) -> Optional[dict[str, str]]:
    if cfg.offline or cfg.no_llm or not cfg.gemini_key:
        return None
    channel = content_data.get("channel") or {}
    shorts_cfg = content_data.get("shorts") or {}
    lang_code = str(channel.get("language") or "ru").lower()
    lang_label = "Russian" if lang_code == "ru" else "English"
    channel_name = str(channel.get("name") or ("Починим мир! • Menderwood" if lang_code == "ru" else "Menderwood"))
    niche = str(channel.get("niche") or "calm 3D STEM and SEL animated series for kids 3-7 and parents")
    audience = str(channel.get("audience") or "parents and kids ages 3-7")
    tone = str(channel.get("tone") or "warm, gentle, low-stimulation, family-friendly")
    canon_block = build_canon_prompt_block(load_character_canon(), lang_code)

    avoid = list(avoid_titles)[:30]
    avoid_text = "\n".join(f"- {t}" for t in avoid) or "- (none)"
    topic = cfg.override_topic.strip() or _choose_topic(shorts_cfg.get("topics") or [], avoid)

    system_prompt = (
        f"You are an in-universe storywriter for the animated series \"{channel_name}\" in {lang_label}.\n"
        f"Channel niche: {niche}. Audience: {audience}. Tone: {tone}.\n"
        "Never use markdown, hashtags, emojis, URLs, angle brackets (< or >), or unrealistic guarantees.\n"
        "IMPORTANT STORYTELLING RULE: NEVER open with parenting advice, 'tired of loud cartoons', "
        "screen-time tips, or talking about the show from the outside. Jump straight inside Menderwood "
        "Village with the heroes living a funny, lively, instructive mini-episode!\n\n"
        f"{canon_block}\n\n"
        "Write ONE funny and heartwarming YouTube Shorts mini-episode (spoken runtime 22-38 seconds) written as rapid-fire 4-hero dialogue starring ALL 4 fixed heroes (Spark, Bruno, Bonnie, Ollie):\n"
        "- Format ALL spoken lines as explicit character cues using exact names + colon + quotes, e.g. Spark: \"...\" Bruno: \"...\" Bonnie: \"...\" Ollie: \"...\" (zero third-person narrator monologue!).\n"
        "- title: catchy episode-style YouTube Shorts title in "
        f"{lang_label}, 15-85 characters.\n"
        "- hook: 4-15 words in "
        f"{lang_label}, starting right inside the action with 1-2 hero dialogue lines (e.g. Spark: \"...\" Bruno: \"...\").\n"
        "- body: 25-75 words in "
        f"{lang_label}, fast punchy back-and-forth exchanges among the heroes with comedy gags (Spark's 17-gear machines, Bruno's rush/autonomous tail/chewing, "
        "Bonnie's red button & panda roll, Ollie's foggy glasses & lectures), strictly on-model (do NOT invent heroes or swap items), "
        "ending in a quick funny twist + warm lesson.\n"
        "- cta: 4-16 words in "
        f"{lang_label}, spoken by one hero inviting kids and families to tap like and subscribe (e.g. Ollie: \"Who caused more chaos? Tap like and subscribe to @menderwood!\").\n"
        "- terms: 3-5 comma-separated ENGLISH stock scene phrases (2-4 words each).\n\n"
        "Return ONLY valid JSON with exact keys: title, hook, body, cta, terms."
    )
    user_prompt = (
        f"Topic: {topic}.\nDo not reuse these titles:\n{avoid_text}\n"
        "Keep sentence count <= 18 and give Spark, Bruno, Bonnie, and Ollie snappy rhythmic lines."
    )
    raw = _call_gemini_json(cfg, system_prompt, user_prompt, max_tokens=700)
    if not raw:
        return None
    try:
        return normalize_short_script(raw)
    except ValueError:
        return None


def generate_long_script_llm(
    cfg: Config, content_data: dict[str, Any], avoid_titles: Iterable[str]
) -> Optional[dict[str, Any]]:
    if cfg.offline or cfg.no_llm or not cfg.gemini_key:
        return None
    channel = content_data.get("channel") or {}
    long_cfg = content_data.get("long_videos") or {}
    lang_code = str(channel.get("language") or "ru").lower()
    lang_label = "Russian" if lang_code == "ru" else "English"
    channel_name = str(channel.get("name") or ("Починим мир! • Menderwood" if lang_code == "ru" else "Menderwood"))
    niche = str(channel.get("niche") or "calm 3D STEM and SEL animated series for kids 3-7 and parents")
    audience = str(channel.get("audience") or "parents and kids ages 3-7")
    tone = str(channel.get("tone") or "warm, gentle, low-stimulation, family-friendly")
    canon_block = build_canon_prompt_block(load_character_canon(), lang_code)

    target_words = max(360, min(1500, cfg.long_target_minutes * 180))
    chapter_count = max(3, min(6, cfg.long_target_minutes + 1))
    words_per_chapter = max(90, min(220, target_words // chapter_count))

    avoid = list(avoid_titles)[:30]
    avoid_text = "\n".join(f"- {t}" for t in avoid) or "- (none)"
    topic = _choose_topic(long_cfg.get("topics") or [], avoid)

    system_prompt = (
        f"You are an expert in-universe storywriter for the children's animated series \"{channel_name}\" in {lang_label}.\n"
        f"Channel niche: {niche}. Audience: {audience}. Tone: {tone}.\n"
        "Never use markdown, hashtags, emojis, URLs, angle brackets (< or >), or unrealistic guarantees.\n"
        "IMPORTANT STORYTELLING RULE: NEVER include parenting lectures, screen-time advice, or 'play this at home with blocks' "
        "instructions. Tell a pure, lively, funny and heartwarming cartoon episode inside Menderwood Village starring Spark, Bruno, Bonnie, and Ollie!\n\n"
        f"{canon_block}\n\n"
        f"Write ONE structured long-form cartoon episode targeting ~{cfg.long_target_minutes} minutes (~{target_words} words total) written ENTIRELY as rapid, expressive 4-hero dialogue starring ALL 4 fixed heroes (Spark, Bruno, Bonnie, Ollie) solving a woodland workshop mishap through their funny comedic flaws and teamwork:\n"
        "- Format ALL spoken lines in hook, chapters[].narration, and cta as explicit character cues using exact names + colon + quotes: Spark: \"...\" Bruno: \"...\" Bonnie: \"...\" Ollie: \"...\" (ZERO third-person narrator prose!).\n"
        "- Ensure ALL 4 heroes (Spark, Bruno, Bonnie, Ollie) speak across the episode, with 3-4 heroes exchanging 6-8 back-and-forth hero lines in every chapter.\n"
        f"- title: catchy story-episode YouTube title in {lang_label}, 20-95 characters.\n"
        f"- thumbnail_text: punchy 2-4 word headline in {lang_label} for the cover image (<= 40 characters).\n"
        f"- hook: 12-40 words in {lang_label} written as 1-2 urgent hero dialogue lines opening the comedic woodland problem right inside Menderwood Village.\n"
        f"- chapters: array of {chapter_count} objects progressing through setup -> funny hero chain-reaction -> comical mishap -> warm simple teamwork fix, each with:\n"
        f"  - title: chapter heading in {lang_label} (5-60 characters)\n"
        f"  - narration: {words_per_chapter - 15}-{words_per_chapter + 30} words in {lang_label}, written purely as 6-8 back-and-forth character cues (Spark: \"...\" Bruno: \"...\" Bonnie: \"...\" Ollie: \"...\") packed with funny comedy gags, reactions, sound-effect exclamations, and teamwork (zero third-person narrator!)\n"
        "  - terms: 2-3 comma-separated ENGLISH stock video search phrases (2-4 words each, forest/workshop/nature/animal scenes)\n"
        f"- cta: 8-30 words in {lang_label}, spoken by 1-2 heroes using character cues (e.g. Ollie: \"...\" Bonnie: \"...\"), inviting families to tap like for their favorite hero and subscribe to @menderwood (do NOT ask for comments).\n"
        "- terms: 3-4 general ENGLISH stock video search phrases.\n\n"
        "Return ONLY valid JSON with keys: title, thumbnail_text, hook, chapters, cta, terms."
    )
    user_prompt = (
        f"Topic: {topic}.\nDo not reuse these titles:\n{avoid_text}\n"
        "Format hook, every chapter narration, and cta strictly as 4-hero dialogue cues "
        "(Spark: \"...\" Bruno: \"...\" Bonnie: \"...\" Ollie: \"...\") with zero third-person narrator. "
        "Give each chapter 6-8 lively back-and-forth hero lines (~115-155 words per chapter, >= 380 words total) "
        "so spoken runtime reaches 2.5-3 minutes."
    )
    raw = _call_gemini_json(cfg, system_prompt, user_prompt, max_tokens=2600)
    if not raw:
        return None
    try:
        return normalize_long_script(raw)
    except ValueError:
        return None


def pick_script(
    cfg: Config,
    kind: str,
    avoid_titles: Iterable[str],
    content_data: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Выбирает сценарий через DeepSeek LLM (если доступен) или из проверенного пула."""
    data = content_data if content_data is not None else load_content_config(cfg.content_file)
    avoid = list(avoid_titles)

    validator = validate_short_script if kind == "short" else validate_long_script
    normalizer = normalize_short_script if kind == "short" else normalize_long_script
    generator = generate_short_script_llm if kind == "short" else generate_long_script_llm

    for _ in range(2):
        candidate = generator(cfg, data, avoid)
        if not candidate:
            break
        ok, reason = validator(candidate, avoid)
        if ok:
            norm = normalizer(candidate)
            if kind == "long":
                import storyboard as _storyboard

                segs = _storyboard.parse_dialogue_segments(full_long_text(norm))
                speakers = {
                    str(seg.get("speaker") or "")
                    for seg in segs
                    if seg.get("is_quote")
                }
                if len(speakers) < 3:
                    print(
                        f"  rejected LLM {kind} script: "
                        f"long LLM script needs at least 3 distinct hero voices (got {len(speakers)})"
                    )
                    avoid.append(str(norm.get("title") or ""))
                    continue
                spoken_words = sum(len(str(seg.get("text") or "").split()) for seg in segs)
                if spoken_words < 280:
                    print(
                        f"  rejected LLM {kind} script: "
                        f"long LLM script is too brief ({spoken_words} spoken words; need >= 280)"
                    )
                    avoid.append(str(norm.get("title") or ""))
                    continue
            return norm
        print(f"  rejected LLM {kind} script: {reason}")
        avoid.append(str(candidate.get("title") or ""))

    section_key = "shorts" if kind == "short" else "long_videos"
    raw_pool = (data.get(section_key) or {}).get("fallback_scripts") or []
    if not raw_pool:
        raise TubeFlowError(f"no fallback scripts configured in {section_key}.fallback_scripts")
    pool = [normalizer(item) for item in raw_pool]
    unused = [item for item in pool if not title_is_similar(item["title"], avoid)]
    reuse = not unused
    if reuse:
        print(f"  note: all fallback {kind} titles were used recently; allowing controlled reuse")
        unused = pool
    chosen = unused[0] if cfg.override_topic else random.choice(unused)
    ok, reason = validator(chosen, [] if reuse else avoid)
    if not ok:
        raise TubeFlowError(f"curated fallback {kind} script failed validation: {reason}")
    return chosen


# ── YouTube Metadata Builder ────────────────────────────────────────────────


def sanitize_youtube_text(text: str) -> str:
    """Удаляет запрещённые YouTube API угловые скобки (< >) и нормализует переводы строк."""
    cleaned = str(text or "").replace("<", "(").replace(">", ")").replace("\r\n", "\n")
    return cleaned.strip()


def _select_hashtags(pool: Iterable[str], seed_text: str, limit: int = 5, *, force_shorts: bool = False) -> list[str]:
    clean_pool: list[str] = []
    for raw in pool:
        tag = str(raw).strip()
        if not tag:
            continue
        if not tag.startswith("#"):
            tag = f"#{tag}"
        if tag not in clean_pool:
            clean_pool.append(tag)
    seed = int(hashlib.sha256(normalize_title_key(seed_text).encode("utf-8")).hexdigest()[:8], 16)
    chosen = list(random.Random(seed).sample(clean_pool, min(limit, len(clean_pool)))) if clean_pool else []
    if force_shorts:
        shorts_idx = next((idx for idx, t in enumerate(chosen) if t.lower() == "#shorts"), None)
        if shorts_idx is not None:
            chosen[shorts_idx] = "#Shorts"
        elif len(chosen) >= limit and chosen:
            chosen[-1] = "#Shorts"
        else:
            chosen.append("#Shorts")
    return chosen


def _pack_youtube_tags(raw_tags: Iterable[str], extra_tags: Iterable[str] = (), max_chars: int = 500) -> list[str]:
    """Собирает уникальные теги YouTube так, чтобы суммарная длина не превышала 500 символов."""
    seen: set[str] = set()
    packed: list[str] = []
    total_len = 0
    for raw in [*raw_tags, *extra_tags]:
        tag = sanitize_youtube_text(str(raw)).lstrip("#")
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        added_len = len(tag) + (1 if packed else 0)
        if total_len + added_len > max_chars:
            continue
        seen.add(key)
        packed.append(tag)
        total_len += added_len
    return packed


def build_youtube_metadata(
    cfg: Config,
    kind: str,
    script: dict[str, Any],
    slot: ScheduledSlot,
    content_data: Optional[dict[str, Any]] = None,
    voice_rate: float = 1.05,
    actual_duration: Optional[float] = None,
) -> dict[str, Any]:
    """Собирает и проверяет payload snippet+status для YouTube Data API v3 videos.insert."""
    data = content_data if content_data is not None else load_content_config(cfg.content_file)
    channel = data.get("channel") or {}
    lang_code = str(channel.get("language") or "ru").lower()
    if lang_code not in {"ru", "en"}:
        lang_code = "ru"
    footer = sanitize_youtube_text(str(channel.get("description_footer") or ""))

    section = data.get("shorts" if kind == "short" else "long_videos") or {}
    hashtags_pool = section.get("hashtags") or []
    base_tags = section.get("tags") or []

    title = sanitize_youtube_text(script["title"])[:100]
    if kind == "short":
        tags_line = " ".join(
            _select_hashtags(hashtags_pool, title, limit=5, force_shorts=cfg.youtube_add_shorts_tag)
        )
        desc_parts = [
            sanitize_youtube_text(script["hook"]),
            sanitize_youtube_text(script["body"]),
            sanitize_youtube_text(script["cta"]),
        ]
        if footer:
            desc_parts.append(footer)
        if tags_line:
            desc_parts.append(tags_line)
        description = "\n\n".join(part for part in desc_parts if part)
        yt_tags = _pack_youtube_tags(base_tags, ["Shorts"] if cfg.youtube_add_shorts_tag else [])
    else:
        timestamps = estimate_chapter_timestamps(
            script, voice_rate=voice_rate, total_duration=actual_duration
        )
        chapters_heading = "Таймкоды:" if lang_code == "ru" else "Chapters:"
        chapters_block = chapters_heading + "\n" + "\n".join(
            f"{ts} — {sanitize_youtube_text(ch_title)}" for ts, ch_title in timestamps
        )
        tags_line = " ".join(_select_hashtags(hashtags_pool, title, limit=5, force_shorts=False))
        desc_parts = [
            sanitize_youtube_text(script["hook"]),
            chapters_block,
            sanitize_youtube_text(script["cta"]),
        ]
        if footer:
            desc_parts.append(footer)
        if tags_line:
            desc_parts.append(tags_line)
        description = "\n\n".join(part for part in desc_parts if part)
        yt_tags = _pack_youtube_tags(base_tags, [ch["title"] for ch in script.get("chapters") or []])

    if len(description) > 5000:
        description = description[:4990].rstrip()

    status: dict[str, Any] = {
        "selfDeclaredMadeForKids": bool(cfg.youtube_made_for_kids),
    }
    if cfg.youtube_privacy == "scheduled":
        # Правило YouTube Data API v3: для отложенной публикации по publishAt
        # privacyStatus обязан быть 'private' при создании ролика.
        status["privacyStatus"] = "private"
        status["publishAt"] = slot.scheduled_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        status["privacyStatus"] = cfg.youtube_privacy

    metadata = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": yt_tags,
            "categoryId": cfg.youtube_category_id,
            "defaultLanguage": lang_code,
            "defaultAudioLanguage": lang_code,
        },
        "status": status,
    }
    validate_youtube_metadata(metadata, kind)
    return metadata


def validate_youtube_metadata(metadata: dict[str, Any], kind: str) -> None:
    """Проверяет метаданные видео на соответствие лимитам YouTube Data API v3."""
    snippet = metadata.get("snippet") or {}
    status = metadata.get("status") or {}

    title = str(snippet.get("title") or "")
    if not 1 <= len(title) <= 100 or "<" in title or ">" in title:
        raise TubeFlowError(f"YouTube {kind} title invalid (1-100 chars, no <>)")

    desc = str(snippet.get("description") or "")
    if not 1 <= len(desc) <= 5000 or "<" in desc or ">" in desc:
        raise TubeFlowError(f"YouTube {kind} description invalid (1-5000 chars, no <>)")

    tags = snippet.get("tags") or []
    if not isinstance(tags, list):
        raise TubeFlowError("YouTube tags must be a list")
    joined_len = sum(len(str(t)) for t in tags) + max(0, len(tags) - 1)
    if joined_len > 500:
        raise TubeFlowError(f"YouTube tags exceed 500-char limit ({joined_len})")

    privacy = str(status.get("privacyStatus") or "")
    if privacy not in {"private", "public", "unlisted"}:
        raise TubeFlowError(f"invalid YouTube privacyStatus {privacy!r}")
    if "publishAt" in status:
        if privacy != "private":
            raise TubeFlowError("YouTube API requires privacyStatus='private' when publishAt is set")
        if parse_datetime(status["publishAt"]) is None:
            raise TubeFlowError("invalid ISO-8601 publishAt timestamp")


# ── MoneyPrinterTurbo & Thumbnails ──────────────────────────────────────────


def _toml_string(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _ensure_font_file(mpt: Path, font_name: str, fallback_font_path: str) -> None:
    fonts = mpt / "resource" / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    font_urls = {
        "RussoOne-Regular.ttf": RUSSO_FONT_URL,
        "Anton-Regular.ttf": ANTON_FONT_URL,
    }
    names = list(dict.fromkeys(["RussoOne-Regular.ttf", "Anton-Regular.ttf", font_name]))
    for name in names:
        target = fonts / name
        if target.exists() and target.stat().st_size > 10_000:
            continue
        url = font_urls.get(name)
        if url:
            try:
                response = requests.get(url, timeout=45)
                response.raise_for_status()
                if len(response.content) >= 10_000:
                    target.write_bytes(response.content)
                    continue
            except Exception as exc:
                print(f"  warning: could not download {name} ({type(exc).__name__}); trying fallback")
        fallback = Path(fallback_font_path)
        if fallback.exists() and not target.exists():
            shutil.copy(fallback, target)


def ensure_mpt_config(
    cfg: Config,
    theme: VideoTheme,
    aspect: str,
    *,
    subtitle_provider: str = "edge",
) -> None:
    """Генерирует mpt/config.toml под заданный формат (9:16 или 16:9) и тему."""
    source, stock_key = resolve_video_source(cfg)
    if not stock_key:
        raise ConfigError("PIXABAY_API_KEY (or PEXELS_API_KEY) is required to render with MoneyPrinterTurbo")
    mpt = cfg.mpt_dir
    if not (mpt / "cli.py").exists():
        raise ConfigError(f"MoneyPrinterTurbo not found at MPT_DIR ({mpt})")

    display_mode = _normalize_subtitle_display_mode(
        theme.subtitle_display_mode,
        "word_by_word" if theme.format == "short" else "sentence",
    )
    bgm_type = theme.bgm_type if theme.bgm_type in {"none", "random"} else "none"
    pexels_list = f"[{_toml_string(cfg.pexels_key)}]" if cfg.pexels_key else "[]"
    pixabay_list = f"[{_toml_string(cfg.pixabay_key)}]" if cfg.pixabay_key else "[]"
    config = f"""log_level = "WARNING"
listen_host = "127.0.0.1"
listen_port = 8080

[app]
video_source = {_toml_string(source)}
pexels_api_keys = {pexels_list}
pixabay_api_keys = {pixabay_list}
subtitle_provider = {_toml_string(subtitle_provider)}
video_codec = "libx264"

[whisper]
model_size = "base"
device = "cpu"
compute_type = "int8"

[ui]
subtitle_enabled = {str(bool(theme.subtitle_enabled)).lower()}
subtitle_display_mode = {_toml_string(display_mode)}
subtitle_animation = {_toml_string(theme.subtitle_animation)}
subtitle_position = {_toml_string(theme.subtitle_position)}
custom_position = {theme.custom_position}
font_name = {_toml_string(theme.font_name)}
font_size = {theme.font_size}
text_fore_color = {_toml_string(theme.text_fore_color)}
stroke_color = {_toml_string(theme.stroke_color)}
stroke_width = {theme.stroke_width}
subtitle_background_enabled = false
video_fit_mode = "cover"
bgm_type = {_toml_string(bgm_type)}
bgm_volume = {theme.bgm_volume}
video_aspect_pexels = {_toml_string(aspect)}
video_clip_duration = {theme.clip_duration}
"""
    (mpt / "config.toml").write_text(config, encoding="utf-8")
    _ensure_font_file(mpt, theme.font_name, cfg.fallback_font_path)


def _ffprobe_info(path: Path) -> Optional[dict[str, Any]]:
    if not shutil.which("ffprobe"):
        return None
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise RenderError("ffprobe could not read the rendered video")
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or []
    video = next((item for item in streams if item.get("codec_type") == "video"), {})
    audio = next((item for item in streams if item.get("codec_type") == "audio"), {})
    return {
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "codec": video.get("codec_name") or "",
        "audio_codec": audio.get("codec_name") or "",
        "duration": float((data.get("format") or {}).get("duration") or 0),
    }


def verify_video(path: Path, kind: str, cfg: Config) -> Optional[dict[str, Any]]:
    """Проверяет разрешение (9:16 или 16:9), кодеки и допустимую длительность файла."""
    if not path.exists() or path.stat().st_size < 500_000:
        raise RenderError("rendered video is missing or suspiciously small")
    info = _ffprobe_info(path)
    if info is None:
        print("  warning: ffprobe is unavailable; skipping stream verification")
        return None

    expected_dim = (1080, 1920) if kind == "short" else (1920, 1080)
    if (info["width"], info["height"]) != expected_dim:
        raise RenderError(
            f"rendered {kind} video is {info['width']}x{info['height']}, expected {expected_dim[0]}x{expected_dim[1]}"
        )
    if info["codec"] not in {"h264", "avc1"}:
        raise RenderError(f"rendered video codec is {info['codec']!r}, expected h264")
    if info["audio_codec"] not in {"aac", "mp3"}:
        raise RenderError(f"rendered video audio codec is {info['audio_codec'] or 'missing'!r}, expected AAC")

    min_s = cfg.shorts_min_seconds if kind == "short" else cfg.long_min_seconds
    max_s = cfg.shorts_max_seconds if kind == "short" else cfg.long_max_seconds
    if not min_s <= info["duration"] <= max_s:
        raise RenderError(
            f"rendered {kind} duration is {info['duration']:.1f}s, outside allowed range {min_s}-{max_s}s"
        )
    return info


def measure_render_quality(path: Path, aspect: str = "9:16") -> dict[str, Any]:
    if not shutil.which("ffmpeg"):
        return {}
    width, height = (32, 57) if aspect == "9:16" else (57, 32)
    frame_bytes = width * height
    probe_seconds = 4.0
    probe = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-v", "error", "-t", str(probe_seconds),
            "-i", str(path),
            "-vf", f"scale={width}:{height},format=gray",
            "-f", "rawvideo", "-",
        ],
        capture_output=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    raw = probe.stdout or b""
    means = [
        sum(raw[i:i + frame_bytes]) / frame_bytes
        for i in range(0, max(0, len(raw) - frame_bytes + 1), frame_bytes)
    ]
    fps = max(1.0, len(means) / probe_seconds)
    dark_run = 0
    for value in means:
        if value >= 12:
            break
        dark_run += 1
    black_lead = round(dark_run / fps, 2)

    silence = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-v", "info", "-i", str(path),
            "-af", "silencedetect=noise=-45dB:d=0.35",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=240,
        stdin=subprocess.DEVNULL,
    )
    gaps = [float(m) for m in re.findall(r"silence_duration:\s*([0-9.]+)", silence.stderr or "")]
    return {
        "black_lead": black_lead,
        "silence_total": round(sum(gaps), 2),
        "silence_longest": round(max(gaps) if gaps else 0.0, 2),
    }


def qa_render(path: Path, duration: float, kind: str) -> None:
    aspect = "9:16" if kind == "short" else "16:9"
    quality = measure_render_quality(path, aspect=aspect)
    if not quality:
        print("  warning: ffmpeg is unavailable; skipping black-frame and silence checks")
        return
    print(
        f"  qa ({kind}): black_lead={quality['black_lead']}s "
        f"silence_total={quality['silence_total']}s longest={quality['silence_longest']}s"
    )
    max_black = 0.5 if kind == "short" else 3.0
    max_gap = 1.2 if kind == "short" else 2.5
    if quality["black_lead"] > max_black:
        raise RenderError(f"rendered {kind} opens with {quality['black_lead']}s of black frames (max {max_black}s)")
    if kind == "long" and 1.5 < quality["black_lead"] <= max_black:
        print(f"  warning: rendered {kind} opens with {quality['black_lead']}s dark/fade-in lead (within max {max_black}s)")
    if quality["silence_longest"] > max_gap:
        raise RenderError(f"rendered {kind} has a {quality['silence_longest']}s silence gap (max {max_gap}s)")
    if duration and quality["silence_total"] / duration > 0.30:
        print(f"  warning: {quality['silence_total']}s of {duration:.1f}s is silence")


def _fallback_tts_voice(voice_name: str, language: str) -> str:
    """Returns a fallback Edge-TTS voice for the given primary voice and language."""
    if voice_name == "ru-RU-SvetlanaNeural":
        return "ru-RU-DmitryNeural"
    if voice_name == "ru-RU-DmitryNeural":
        return "ru-RU-SvetlanaNeural"
    if language == "ru":
        return "ru-RU-DmitryNeural"
    if voice_name == "en-US-GuyNeural":
        return "en-US-AndrewNeural"
    if voice_name == "en-US-AndrewNeural":
        return "en-US-AriaNeural"
    return "en-US-AriaNeural"


def _is_tts_audio_error(err_msg: str) -> bool:
    lower = err_msg.lower()
    if "modulenotfounderror" in lower or "importerror" in lower:
        return False
    return any(
        marker in lower
        for marker in ("stage: audio", "failed_stage=audio", "failed at audio", "synthesize audio", "tts")
    )


def _synthesize_fallback_audio_gtts(text: str, language: str, out_path: Path) -> Optional[Path]:
    """Synthesizes voiceover MP3 via gTTS as a fallback when Microsoft Edge-TTS blocks requests."""
    try:
        from gtts import gTTS  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        print(f"  warning: gTTS fallback unavailable ({type(exc).__name__})")
        return None
    lang_code = "ru" if str(language).lower().startswith("ru") else "en"
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tts = gTTS(text=text, lang=lang_code, slow=False)
        tts.save(str(out_path))
        if not out_path.is_file() or out_path.stat().st_size <= 1000:
            print("  warning: gTTS fallback produced an empty or too-small audio file")
            out_path.unlink(missing_ok=True)
            return None
        return out_path
    except Exception as exc:  # noqa: BLE001
        print(f"  warning: gTTS fallback failed ({type(exc).__name__}: {exc})")
        out_path.unlink(missing_ok=True)
        return None


def _build_mpt_command(
    *,
    script_text: str,
    terms: str,
    video_lang: str,
    aspect: str,
    source: str,
    theme: VideoTheme,
    display_mode: str,
    task_id: str,
    voice_name: str,
    custom_audio_file: Optional[Path] = None,
) -> list[str]:
    command = [
        sys.executable,
        "cli.py",
        "--video-script",
        script_text,
        "--video-terms",
        terms,
        "--video-language",
        video_lang,
        "--video-aspect",
        aspect,
        "--video-source",
        source,
        "--video-fit-mode",
        "cover",
        "--image-motion",
        "zoom",
        "--video-clip-duration",
        str(theme.clip_duration),
        "--bgm-type",
        theme.bgm_type if theme.bgm_type in {"none", "random"} else "none",
        "--bgm-volume",
        str(theme.bgm_volume),
        "--n-threads",
        "4",
        "--task-id",
        task_id,
    ]
    if custom_audio_file is not None:
        command.extend(
            [
                "--voice-name",
                "no-voice",
                "--custom-audio-file",
                str(custom_audio_file.resolve()),
            ]
        )
    else:
        command.extend(["--voice-name", voice_name, "--voice-rate", str(theme.voice_rate)])
    if theme.transition_mode != "none":
        command.extend(["--video-transition-mode", theme.transition_mode])
    if theme.subtitle_enabled:
        command.extend(
            [
                "--subtitle-enabled",
                "--subtitle-display-mode",
                display_mode,
                "--subtitle-animation",
                theme.subtitle_animation,
                "--subtitle-position",
                theme.subtitle_position,
                "--custom-position",
                str(theme.custom_position),
                "--font-name",
                theme.font_name,
                "--font-size",
                str(theme.font_size),
                "--text-fore-color",
                theme.text_fore_color,
                "--stroke-color",
                theme.stroke_color,
                "--stroke-width",
                str(theme.stroke_width),
            ]
        )
    return command


def _run_mpt_cli(
    cfg: Config,
    command: list[str],
    timeout_sec: int,
) -> tuple[Optional[dict[str, Any]], str]:
    try:
        result = subprocess.run(
            command,
            cwd=str(cfg.mpt_dir),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"MoneyPrinterTurbo render timed out after {timeout_sec}s") from exc

    stdout_lines = [line for line in (result.stdout or "").splitlines() if line.strip().startswith("{")]
    payload: Optional[dict[str, Any]] = None
    for line in reversed(stdout_lines):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break

    if payload is None:
        combined = "\n".join(part for part in (result.stdout or "", result.stderr or "") if part.strip())
        tail = combined[-1200:].replace("\n", " ")
        return None, f"MoneyPrinterTurbo returned no JSON result: {tail}"

    raw_res = payload.get("result")
    if not isinstance(raw_res, dict):
        return None, "MoneyPrinterTurbo returned an unexpected result"
    if str(raw_res.get("state", "")).lower() == "failed" or raw_res.get("error"):
        stage = raw_res.get("failed_stage") or "unknown"
        error = str(raw_res.get("error") or "unknown error")[:300]
        return None, f"MoneyPrinterTurbo failed at {stage}: {error}"
    return raw_res, ""


def render_with_mpt(
    cfg: Config,
    kind: str,
    script: dict[str, Any],
    theme: VideoTheme,
    language: str = "ru",
) -> Path:
    aspect = "9:16" if kind == "short" else "16:9"
    ensure_mpt_config(cfg, theme, aspect, subtitle_provider="edge")
    source, _ = resolve_video_source(cfg)
    display_mode = _normalize_subtitle_display_mode(
        theme.subtitle_display_mode,
        "word_by_word" if kind == "short" else "sentence",
    )
    video_lang = "ru-RU" if language == "ru" else "en-US"
    script_text = full_script_text(kind, script)
    terms = collect_video_terms(kind, script)
    timeout_sec = 1200 if kind == "short" else 3600
    voice_plan = [theme.voice_name, _fallback_tts_voice(theme.voice_name, language)]

    started = time.time()
    task_result: Optional[dict[str, Any]] = None
    last_err = ""
    fallback_audio: Optional[Path] = None

    try:
        for attempt_idx, voice_name in enumerate(voice_plan, start=1):
            task_id = str(uuid.uuid4())
            command = _build_mpt_command(
                script_text=script_text,
                terms=terms,
                video_lang=video_lang,
                aspect=aspect,
                source=source,
                theme=theme,
                display_mode=display_mode,
                task_id=task_id,
                voice_name=voice_name,
            )
            print(
                f"  rendering {kind} ({aspect}) with MoneyPrinterTurbo "
                f"(task {task_id[:8]}..., attempt {attempt_idx}/{len(voice_plan)}, voice={voice_name})"
            )
            task_result, last_err = _run_mpt_cli(cfg, command, timeout_sec)
            if not last_err and task_result is not None:
                break
            if not _is_tts_audio_error(last_err):
                raise RenderError(last_err)
            if attempt_idx < len(voice_plan):
                snippet = last_err[-350:]
                print(
                    f"  warning: TTS audio synthesis failed "
                    f"(attempt {attempt_idx}/{len(voice_plan)}, voice={voice_name}): {snippet}; retrying..."
                )
                time.sleep(6 * attempt_idx)

        if task_result is None and _is_tts_audio_error(last_err):
            audio_target = cfg.output_dir / f"fallback_tts_{uuid.uuid4().hex[:8]}.mp3"
            fallback_audio = _synthesize_fallback_audio_gtts(script_text, language, audio_target)
            if fallback_audio is not None:
                kb = fallback_audio.stat().st_size / 1024.0
                print(
                    f"  fallback: synthesized voiceover via gTTS ({kb:.1f} KB); "
                    "rendering with --custom-audio-file + whisper subtitles"
                )
                ensure_mpt_config(cfg, theme, aspect, subtitle_provider="whisper")
                task_id = str(uuid.uuid4())
                fallback_cmd = _build_mpt_command(
                    script_text=script_text,
                    terms=terms,
                    video_lang=video_lang,
                    aspect=aspect,
                    source=source,
                    theme=theme,
                    display_mode=display_mode,
                    task_id=task_id,
                    voice_name="no-voice",
                    custom_audio_file=fallback_audio,
                )
                task_result, fallback_err = _run_mpt_cli(cfg, fallback_cmd, timeout_sec)
                if fallback_err:
                    last_err = fallback_err

        if task_result is None:
            raise RenderError(last_err or "MoneyPrinterTurbo failed without result")
    finally:
        if fallback_audio is not None:
            fallback_audio.unlink(missing_ok=True)

    videos = task_result.get("videos") or []
    if not videos:
        raise RenderError("MoneyPrinterTurbo finished without a video path")
    video_path = Path(str(videos[0]))
    if not video_path.is_absolute():
        candidate = cfg.mpt_dir / video_path
        if candidate.exists():
            video_path = candidate
    if not video_path.exists():
        raise RenderError("MoneyPrinterTurbo reported a video path that does not exist")

    info = verify_video(video_path, kind, cfg)
    qa_render(video_path, float(info.get("duration") or 0) if info else 0.0, kind)
    print(f"  render complete in {time.time() - started:.0f}s ({video_path.stat().st_size / 1_048_576:.1f} MB)")
    return video_path


def _wrap_thumb_text(text: str, max_line_chars: int = 18) -> str:
    words = text.upper().split()
    lines: list[str] = []
    current: list[str] = []
    for word in words:
        trial = " ".join([*current, word])
        if current and len(trial) > max_line_chars:
            lines.append(" ".join(current))
            current = [word]
        else:
            current.append(word)
    if current:
        lines.append(" ".join(current))
    return "\n".join(lines[:3])


def _escape_drawtext(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def generate_thumbnail(
    video_path: Path,
    text: str,
    out_path: Path,
    font_path: Optional[Path] = None,
    source_image: Optional[Path] = None,
) -> Optional[Path]:
    """Создаёт JPEG-обложку 1280x720 (< 2 МБ): арт героев (если есть) или кадр видео + яркий заголовок."""
    if not shutil.which("ffmpeg"):
        print("  warning: ffmpeg unavailable; skipping auto-thumbnail")
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    headline = _wrap_thumb_text(sanitize_youtube_text(text or "YOUTUBE VIDEO"))

    use_art = bool(source_image and Path(source_image).is_file())
    base_scale = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720"
    if use_art:
        base_scale += ",eq=saturation=1.25:contrast=1.08"
    font_arg = ""
    if font_path and font_path.is_file():
        escaped_font = str(font_path).replace("\\", "/").replace(":", "\\:")
        font_arg = f":fontfile='{escaped_font}'"

    if use_art:
        vf_with_text = (
            f"{base_scale},"
            "drawbox=x=0:y=440:w=1280:h=280:color=black@0.45:t=fill,"
            f"drawtext=text='{_escape_drawtext(headline)}'{font_arg}"
            ":fontcolor=0xFFD23F:fontsize=86:borderw=7:bordercolor=black"
            ":x=(w-text_w)/2:y=h-text_h-40"
        )
        input_args = ["-i", str(source_image)]
    else:
        vf_with_text = (
            f"{base_scale},"
            "drawbox=x=0:y=430:w=1280:h=290:color=black@0.58:t=fill,"
            f"drawtext=text='{_escape_drawtext(headline)}'{font_arg}"
            ":fontcolor=white:fontsize=64:borderw=4:bordercolor=black"
            ":x=(w-text_w)/2:y=h-text_h-48"
        )
        input_args = ["-ss", "2.5", "-i", str(video_path)]
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-v", "error",
        *input_args,
        "-frames:v", "1", "-vf", vf_with_text, "-q:v", "3", str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    if res.returncode != 0 or not out_path.is_file():
        fallback_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-v", "error",
            *input_args,
            "-frames:v", "1", "-vf", base_scale, "-q:v", "3", str(out_path),
        ]
        res2 = subprocess.run(fallback_cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if res2.returncode != 0 or not out_path.is_file():
            print("  warning: thumbnail extraction failed")
            return None

    if out_path.stat().st_size > 2_000_000:
        print("  warning: generated thumbnail exceeds 2MB YouTube limit; skipping")
        return None
    return out_path


# ── YouTube Data API v3 Client ──────────────────────────────────────────────


def parse_iso8601_duration(value: str) -> int:
    """Преобразует длительность YouTube вида PT1H2M30S или PT45S в секунды."""
    match = re.fullmatch(
        r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?",
        str(value or "").strip().upper(),
    )
    if not match:
        return 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def youtube_refresh_access_token(cfg: Config) -> str:
    """Обменивает OAuth2 refresh_token на свежий access_token Google API."""
    if not cfg.youtube_client_id or not cfg.youtube_client_secret or not cfg.youtube_refresh_token:
        raise YouTubeError("YouTube OAuth2 credentials are incomplete", fatal=True)
    try:
        resp = requests.post(
            YOUTUBE_TOKEN_URL,
            data={
                "client_id": cfg.youtube_client_id,
                "client_secret": cfg.youtube_client_secret,
                "refresh_token": cfg.youtube_refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube OAuth token request failed: {type(exc).__name__}", fatal=False) from exc

    if resp.status_code != 200:
        fatal = resp.status_code in {400, 401, 403}
        hint = (
            " (hint: token expired/revoked — set Google Cloud OAuth Audience to 'In production', "
            "run 'python manage.py auth-youtube', and update YOUTUBE_REFRESH_TOKEN)"
            if "invalid_grant" in resp.text
            else ""
        )
        raise YouTubeError(
            f"YouTube OAuth token refresh failed (HTTP {resp.status_code}): {resp.text[:250]}{hint}",
            code=resp.status_code,
            fatal=fatal,
        )
    data = resp.json()
    token = str(data.get("access_token") or "")
    if not token:
        raise YouTubeError("YouTube OAuth response did not include access_token", fatal=True)
    return token


def _yt_headers(access_token: str, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def youtube_list_recent_videos(
    cfg: Config,
    access_token: str,
    limit: int = 50,
) -> tuple[dict[str, str], list[ExistingVideo]]:
    """Возвращает информацию о канале и список последних / запланированных видео."""
    params: dict[str, str] = {"part": "snippet,contentDetails"}
    if cfg.youtube_channel_id:
        params["id"] = cfg.youtube_channel_id
    else:
        params["mine"] = "true"

    try:
        ch_resp = requests.get(
            f"{YOUTUBE_API_BASE}/channels",
            headers=_yt_headers(access_token),
            params=params,
            timeout=30,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube channels.list failed: {type(exc).__name__}") from exc

    if ch_resp.status_code != 200:
        raise YouTubeError(
            f"YouTube channels.list failed (HTTP {ch_resp.status_code}): {ch_resp.text[:250]}",
            code=ch_resp.status_code,
            fatal=ch_resp.status_code in {401, 403},
        )
    items = (ch_resp.json() or {}).get("items") or []
    if not items:
        raise YouTubeError("no YouTube channel found for the authenticated Google account", fatal=True)

    channel_obj = items[0]
    channel_id = str(channel_obj.get("id") or "")
    channel_title = str((channel_obj.get("snippet") or {}).get("title") or "")
    uploads_playlist = str(((channel_obj.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads") or "")
    channel_info = {"id": channel_id, "title": channel_title, "uploads_playlist": uploads_playlist}
    if not uploads_playlist:
        return channel_info, []

    try:
        pl_resp = requests.get(
            f"{YOUTUBE_API_BASE}/playlistItems",
            headers=_yt_headers(access_token),
            params={
                "part": "contentDetails",
                "playlistId": uploads_playlist,
                "maxResults": str(min(50, max(1, limit))),
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube playlistItems.list failed: {type(exc).__name__}") from exc

    if pl_resp.status_code != 200:
        raise YouTubeError(
            f"YouTube playlistItems.list failed (HTTP {pl_resp.status_code}): {pl_resp.text[:250]}",
            code=pl_resp.status_code,
        )

    video_ids = [
        str((item.get("contentDetails") or {}).get("videoId") or "")
        for item in ((pl_resp.json() or {}).get("items") or [])
        if (item.get("contentDetails") or {}).get("videoId")
    ]
    if not video_ids:
        return channel_info, []

    try:
        v_resp = requests.get(
            f"{YOUTUBE_API_BASE}/videos",
            headers=_yt_headers(access_token),
            params={
                "part": "snippet,status,contentDetails",
                "id": ",".join(video_ids[:50]),
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube videos.list failed: {type(exc).__name__}") from exc

    if v_resp.status_code != 200:
        raise YouTubeError(
            f"YouTube videos.list failed (HTTP {v_resp.status_code}): {v_resp.text[:250]}",
            code=v_resp.status_code,
        )

    videos: list[ExistingVideo] = []
    for raw in (v_resp.json() or {}).get("items") or []:
        snippet = raw.get("snippet") or {}
        status = raw.get("status") or {}
        details = raw.get("contentDetails") or {}
        duration_s = parse_iso8601_duration(str(details.get("duration") or ""))
        title = str(snippet.get("title") or "")
        desc = str(snippet.get("description") or "")
        is_short = (0 < duration_s <= 60) or ("#shorts" in title.lower()) or ("#shorts" in desc.lower())
        videos.append(
            ExistingVideo(
                id=str(raw.get("id") or ""),
                title=title,
                privacy_status=str(status.get("privacyStatus") or "private"),
                publish_at=parse_datetime(status.get("publishAt")),
                published_at=parse_datetime(snippet.get("publishedAt")),
                duration_seconds=duration_s,
                is_short=is_short,
            )
        )
    return channel_info, videos


def youtube_upload_video(
    cfg: Config,
    access_token: str,
    video_path: Path,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Загружает MP4 на YouTube через Resumable Upload Protocol (порциями по 8 МиБ)."""
    if not video_path.is_file():
        raise MediaError(f"video file not found: {video_path}")
    file_size = video_path.stat().st_size
    if file_size <= 0:
        raise MediaError(f"video file is empty: {video_path}")

    init_headers = _yt_headers(
        access_token,
        {
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(file_size),
            "X-Upload-Content-Type": "video/mp4",
        },
    )
    init_params = {
        "uploadType": "resumable",
        "part": "snippet,status",
        "notifySubscribers": "true" if cfg.youtube_notify_subscribers else "false",
    }
    try:
        init_resp = requests.post(
            f"{YOUTUBE_UPLOAD_BASE}/videos",
            headers=init_headers,
            params=init_params,
            json=metadata,
            timeout=60,
        )
    except requests.RequestException as exc:
        raise YouTubeError(f"YouTube upload session init failed: {type(exc).__name__}") from exc

    if init_resp.status_code not in {200, 201}:
        raise YouTubeError(
            f"YouTube upload init failed (HTTP {init_resp.status_code}): {init_resp.text[:300]}",
            code=init_resp.status_code,
            fatal=init_resp.status_code in {400, 401, 403},
        )
    upload_url = init_resp.headers.get("Location") or init_resp.headers.get("location")
    if not upload_url:
        raise YouTubeError("YouTube resumable upload init did not return Location header")

    offset = 0
    with open(video_path, "rb") as handle:
        while offset < file_size:
            handle.seek(offset)
            chunk = handle.read(YOUTUBE_CHUNK_SIZE)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            chunk_headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Length": str(len(chunk)),
                "Content-Type": "video/mp4",
                "Content-Range": f"bytes {offset}-{end}/{file_size}",
            }

            put_resp: Optional[requests.Response] = None
            for attempt in range(3):
                try:
                    put_resp = requests.put(
                        upload_url,
                        headers=chunk_headers,
                        data=chunk,
                        timeout=300,
                    )
                except requests.RequestException as exc:
                    if attempt < 2:
                        time.sleep(3 * (attempt + 1))
                        continue
                    raise YouTubeError(f"YouTube chunk upload network error: {type(exc).__name__}") from exc

                if put_resp.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                break

            assert put_resp is not None
            if put_resp.status_code in {200, 201}:
                data = put_resp.json()
                if not isinstance(data, dict) or not data.get("id"):
                    raise YouTubeError("YouTube upload finished without returning video id")
                return data
            if put_resp.status_code == 308:
                range_hdr = put_resp.headers.get("Range") or put_resp.headers.get("range") or ""
                range_match = re.search(r"bytes=0-(\d+)", range_hdr)
                offset = int(range_match.group(1)) + 1 if range_match else end + 1
                continue
            raise YouTubeError(
                f"YouTube upload failed at byte {offset} (HTTP {put_resp.status_code}): {put_resp.text[:300]}",
                code=put_resp.status_code,
                fatal=put_resp.status_code in {400, 401, 403, 404, 410},
            )

    raise YouTubeError("YouTube resumable upload ended without final confirmation")


def youtube_upload_captions(access_token: str, video_id: str, srt_path: Path, language: str = "en") -> bool:
    """Загружает SRT-субтитры к видео (captions.insert, scope youtube.force-ssl). Ошибка не прерывает пайплайн."""
    if not srt_path.is_file() or not video_id:
        return False
    lang = "ru" if str(language).lower().startswith("ru") else "en"
    meta = {
        "snippet": {
            "videoId": video_id,
            "language": lang,
            "name": "Русский" if lang == "ru" else "English",
            "isDraft": False,
        }
    }
    boundary = f"menderwood{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(meta)}\r\n"
        f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + srt_path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    try:
        resp = requests.post(
            f"{YOUTUBE_UPLOAD_BASE}/captions",
            headers=_yt_headers(access_token, {"Content-Type": f"multipart/related; boundary={boundary}"}),
            params={"part": "snippet", "uploadType": "multipart"},
            data=body,
            timeout=60,
        )
    except requests.RequestException as exc:
        print(f"  warning: captions upload error ({type(exc).__name__})")
        return False
    if resp.status_code in {200, 201}:
        print("  captions uploaded (SRT)")
        return True
    print(f"  warning: captions upload returned HTTP {resp.status_code}: {resp.text[:160]}")
    return False


COMMENT_PROMPTS = (
    "Who was your favorite today: Spark, Bruno, Bonnie, or Ollie? Tell us below!",
    "Which Menderwood friend would you call to fix this: Spark, Bruno, Bonnie, or Ollie?",
    "What should the Menderwood crew build next? Your idea could be the next episode!",
    "Spark's gadgets, Bruno's hammer, Bonnie's roll, or Ollie's map: which plan wins?",
)


def youtube_post_comment(access_token: str, video_id: str, text: str) -> bool:
    """Публикует вопрос-комментарий от канала (commentThreads.insert). Ошибка не прерывает пайплайн."""
    if not video_id or not text.strip():
        return False
    body = {"snippet": {"videoId": video_id, "topLevelComment": {"snippet": {"textOriginal": text.strip()}}}}
    try:
        resp = requests.post(
            f"{YOUTUBE_API_BASE}/commentThreads",
            headers=_yt_headers(access_token, {"Content-Type": "application/json"}),
            params={"part": "snippet"},
            json=body,
            timeout=30,
        )
    except requests.RequestException as exc:
        print(f"  warning: comment post error ({type(exc).__name__})")
        return False
    if resp.status_code in {200, 201}:
        print("  engagement comment posted")
        return True
    print(f"  warning: comment post returned HTTP {resp.status_code}: {resp.text[:160]}")
    return False


def youtube_set_thumbnail(access_token: str, video_id: str, thumb_path: Path) -> bool:
    """Устанавливает JPEG-обложку для загруженного видео. При 403 логирует предупреждение."""
    if not thumb_path.is_file():
        return False
    try:
        resp = requests.post(
            f"{YOUTUBE_UPLOAD_BASE}/thumbnails/set",
            headers=_yt_headers(access_token, {"Content-Type": "image/jpeg"}),
            params={"videoId": video_id, "uploadType": "media"},
            data=thumb_path.read_bytes(),
            timeout=60,
        )
    except requests.RequestException as exc:
        print(f"  warning: thumbnail upload error ({type(exc).__name__})")
        return False
    if resp.status_code in {200, 201}:
        return True
    print(f"  warning: thumbnail upload returned HTTP {resp.status_code} (channel verification may be required)")
    return False


def youtube_add_to_playlist(access_token: str, playlist_id: str, video_id: str) -> bool:
    """Добавляет видео в указанный плейлист YouTube (ошибка не прерывает пайплайн)."""
    clean_pid = str(playlist_id or "").strip()
    if not clean_pid:
        return False
    body = {
        "snippet": {
            "playlistId": clean_pid,
            "resourceId": {
                "kind": "youtube#video",
                "videoId": video_id,
            },
        }
    }
    try:
        resp = requests.post(
            f"{YOUTUBE_API_BASE}/playlistItems",
            headers=_yt_headers(access_token, {"Content-Type": "application/json"}),
            params={"part": "snippet"},
            json=body,
            timeout=30,
        )
    except requests.RequestException as exc:
        print(f"  warning: playlist insert error ({type(exc).__name__})")
        return False
    if resp.status_code in {200, 201}:
        return True
    print(f"  warning: could not add {video_id} to playlist {clean_pid} (HTTP {resp.status_code})")
    return False


MENDERWOOD_SITE_ASSETS_BASE = "https://gingie143-dotcom.github.io/Menderwood/assets"


def buffer_queue_pinterest_pin(
    cfg: Config,
    *,
    title: str,
    video_url: str,
    publish_at: Optional[datetime] = None,
    kind: str = "short",
) -> Optional[str]:
    """Планирует пин в Pinterest через Buffer GraphQL API (ошибка не прерывает пайплайн)."""
    if not (cfg.buffer_api_key and cfg.buffer_pinterest_channel_id and cfg.buffer_pinterest_board_id):
        return None

    low_title = (title or "").lower()
    hero_img = "group_canon.jpg"
    for hero in ("spark", "bruno", "ollie", "bonnie"):
        if hero in low_title:
            hero_img = f"{hero}.jpg"
            break
    image_url = f"{MENDERWOOD_SITE_ASSETS_BASE}/{hero_img}"

    now_utc = datetime.now(UTC)
    target_dt = publish_at.astimezone(UTC) if publish_at else now_utc + timedelta(minutes=10)
    if target_dt < now_utc + timedelta(minutes=2):
        target_dt = now_utc + timedelta(minutes=10)
    due_at = target_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    label = "New 3D Short" if kind == "short" else "New 3D Forest Episode"
    pin_text = (
        f"{title} — {label} in Menderwood Workshop! "
        "Watch free 100% Made-for-Kids 3D woodland stories with Spark, Bruno, Ollie & Bonnie. "
        "#Menderwood #KidsCartoons #PreschoolSTEM #CalmCorner #ParentingTips"
    )
    mutation = """
    mutation CreatePost($input: CreatePostInput!) {
      createPost(input: $input) {
        __typename
        ... on PostActionSuccess { post { id status } }
        ... on InvalidInputError { message }
        ... on UnauthorizedError { message }
        ... on LimitReachedError { message }
        ... on UnexpectedError { message }
        ... on RestProxyError { message }
        ... on NotFoundError { message }
      }
    }
    """
    variables = {
        "input": {
            "channelId": cfg.buffer_pinterest_channel_id,
            "schedulingType": "automatic",
            "mode": "customScheduled",
            "dueAt": due_at,
            "text": pin_text,
            "assets": [
                {
                    "image": {
                        "url": image_url,
                        "metadata": {"altText": title[:100]},
                    }
                }
            ],
            "metadata": {
                "pinterest": {
                    "boardServiceId": cfg.buffer_pinterest_board_id,
                    "title": title[:100],
                    "url": video_url,
                }
            },
            "needsApproval": False,
            "source": "menderwood-autopilot",
        }
    }
    try:
        resp = requests.post(
            "https://api.buffer.com/graphql",
            headers={
                "Authorization": f"Bearer {cfg.buffer_api_key}",
                "Content-Type": "application/json",
            },
            json={"query": mutation, "variables": variables},
            timeout=25,
        )
    except requests.RequestException as exc:
        print(f"  warning: Buffer Pinterest request failed ({type(exc).__name__})")
        return None
    if resp.status_code != 200:
        print(f"  warning: Buffer Pinterest returned HTTP {resp.status_code}")
        return None
    try:
        data = resp.json()
    except ValueError:
        print("  warning: Buffer Pinterest returned non-JSON response")
        return None
    payload = (data.get("data") or {}).get("createPost") or {}
    post = payload.get("post") or {}
    post_id = str(post.get("id") or "").strip()
    if post_id:
        return post_id
    err_msg = payload.get("message") or (data.get("errors") or [{}])[0].get("message") or "unknown error"
    print(f"  warning: Buffer Pinterest skipped ({err_msg})")
    return None


def youtube_set_video_privacy(
    access_token: str,
    video_id: str,
    privacy_status: str = "private",
) -> bool:
    """Обновляет privacyStatus существующего ролика YouTube (например, скрывает в private)."""
    clean_privacy = str(privacy_status or "private").strip().lower()
    if clean_privacy not in {"private", "public", "unlisted"}:
        raise ConfigError(f"privacyStatus must be private, public, or unlisted (got {privacy_status!r})")
    try:
        cur_resp = requests.get(
            f"{YOUTUBE_API_BASE}/videos",
            headers=_yt_headers(access_token),
            params={"part": "status", "id": video_id},
            timeout=30,
        )
    except requests.RequestException as exc:
        print(f"  warning: could not inspect status for {video_id} ({type(exc).__name__})")
        return False
    if cur_resp.status_code != 200:
        print(f"  warning: videos.list(status) failed for {video_id} (HTTP {cur_resp.status_code})")
        return False
    items = (cur_resp.json() or {}).get("items") or []
    if not items:
        return False
    cur_status = dict(items[0].get("status") or {})
    new_status: dict[str, Any] = {"privacyStatus": clean_privacy}
    if "selfDeclaredMadeForKids" in cur_status:
        new_status["selfDeclaredMadeForKids"] = bool(cur_status["selfDeclaredMadeForKids"])
    try:
        upd_resp = requests.put(
            f"{YOUTUBE_API_BASE}/videos",
            headers=_yt_headers(access_token, {"Content-Type": "application/json"}),
            params={"part": "status"},
            json={"id": video_id, "status": new_status},
            timeout=30,
        )
    except requests.RequestException as exc:
        print(f"  warning: could not update privacy for {video_id} ({type(exc).__name__})")
        return False
    if upd_resp.status_code == 200:
        return True
    print(f"  warning: videos.update failed for {video_id} (HTTP {upd_resp.status_code}): {upd_resp.text[:200]}")
    return False


# ── Telegram ────────────────────────────────────────────────────────────────


def notify_telegram(cfg: Config, text: str) -> None:
    if not cfg.telegram_token or not cfg.telegram_chat:
        print("  telegram: not configured; skipping notification")
        return
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage",
            json={
                "chat_id": cfg.telegram_chat,
                "text": text[:4000],
                "disable_web_page_preview": True,
            },
            timeout=30,
        )
        if response.status_code != 200:
            print(f"  telegram: send failed with HTTP {response.status_code}")
    except requests.RequestException as exc:
        print(f"  telegram: send failed ({type(exc).__name__})")


# ── Orchestration ───────────────────────────────────────────────────────────


def _youtube_configured(cfg: Config) -> bool:
    return bool(cfg.youtube_client_id and cfg.youtube_client_secret and cfg.youtube_refresh_token)


def cmd_dry_run(cfg: Config) -> int:
    now = local_now(cfg.timezone_offset_hours)
    print(f"DRY RUN at {now.strftime('%Y-%m-%d %H:%M:%S %Z')} (no render, no YouTube upload)")
    if cfg.target_date and cfg.target_date < now.date():
        raise ConfigError("target date is in the past")

    content_data = load_content_config(cfg.content_file)
    channel_cfg = content_data.get("channel") or {}
    language = str(channel_cfg.get("language") or "ru").lower()
    niche = str(channel_cfg.get("niche") or "")

    existing: list[ExistingVideo] = []
    if not cfg.offline and _youtube_configured(cfg):
        try:
            token = youtube_refresh_access_token(cfg)
            channel_info, existing = youtube_list_recent_videos(cfg, token)
            print(f"  YouTube channel: {channel_info.get('title')} ({len(existing)} recent videos)")
        except YouTubeError as exc:
            print(f"  warning: could not read YouTube channel ({exc}); planning without live occupancy")
    else:
        print("  YouTube OAuth not configured (or --offline): slot occupancy was not checked")

    plan = plan_slots(
        now,
        existing,
        enable_shorts=cfg.enable_shorts,
        enable_long_videos=cfg.enable_long_videos,
        format_filter=cfg.format_filter,
        shorts_times=cfg.shorts_post_times,
        long_times=cfg.long_post_times,
        long_days=cfg.long_post_days,
        shorts_max_per_run=cfg.shorts_max_per_run,
        long_max_per_run=cfg.long_max_per_run,
        shorts_theme=cfg.shorts_theme_name,
        long_theme=cfg.long_theme_name,
        daily_upload_cap=cfg.youtube_daily_upload_cap,
        timezone_offset_hours=cfg.timezone_offset_hours,
        target_day=cfg.target_date,
    )
    print(
        f"  planned_slots={len(plan.slots)} existing_today={plan.existing_today_count} "
        f"reason={plan.reason or 'ok'}"
    )

    used_titles = [v.title for v in existing if v.title]
    planned_output: list[dict[str, Any]] = []

    for slot in plan.slots:
        theme = cfg.shorts_theme if slot.kind == "short" else cfg.long_theme
        script = pick_script(cfg, slot.kind, used_titles, content_data=content_data)
        used_titles.append(script["title"])
        metadata = build_youtube_metadata(
            cfg,
            slot.kind,
            script,
            slot,
            content_data=content_data,
            voice_rate=theme.voice_rate,
        )
        est_seconds = estimate_spoken_seconds(slot.kind, script, voice_rate=theme.voice_rate)
        entry: dict[str, Any] = {
            "kind": slot.kind,
            "aspect": "9:16" if slot.kind == "short" else "16:9",
            "slot_local": slot.scheduled_at.isoformat(),
            "slot_utc": slot.scheduled_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "theme": slot.theme_name,
            "title": script["title"],
            "title_chars": len(metadata["snippet"]["title"]),
            "hook": script["hook"],
            "cta": script["cta"],
            "estimated_seconds": est_seconds,
            "terms": collect_video_terms(slot.kind, script),
            "metadata": metadata,
        }
        if slot.kind == "short":
            entry["body"] = script["body"]
        else:
            entry["thumbnail_text"] = script.get("thumbnail_text") or script["title"][:40]
            entry["chapters"] = [
                {
                    "timestamp": ts,
                    "title": ch_title,
                    "narration": ch["narration"],
                    "terms": ch.get("terms", ""),
                }
                for (ts, ch_title), ch in zip(
                    estimate_chapter_timestamps(script, voice_rate=theme.voice_rate),
                    script["chapters"],
                    strict=True,
                )
            ]
        planned_output.append(entry)
        print(f"  planned [{slot.kind.upper()}] {slot_label(slot.scheduled_at, cfg.timezone_offset_hours)}: {script['title']}")

    canon = load_character_canon()
    canon_project = canon.get("project") or {}

    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    plan_path = cfg.output_dir / "dry_run_plan.json"
    plan_doc = {
        "mode": "dry_run",
        "app_env": cfg.app_env,
        "language": language,
        "niche": niche,
        "formats_enabled": {
            "shorts": cfg.enable_shorts,
            "long_videos": cfg.enable_long_videos,
        },
        "shorts_theme": cfg.shorts_theme_name,
        "long_theme": cfg.long_theme_name,
        "privacy": cfg.youtube_privacy,
        "timezone_offset_hours": cfg.timezone_offset_hours,
        "generated_at": now.isoformat(),
        "next_long_slot": plan.next_long_slot.isoformat() if plan.next_long_slot else None,
        "skipped_reasons": plan.skipped_reasons,
        "reason": plan.reason,
        "canon": {
            "brand_en": canon_project.get("brand_en", "Menderwood"),
            "brand_ru": canon_project.get("brand_ru", "Починим мир!"),
            "handle": canon_project.get("youtube_handle") or canon_project.get("handle") or "@menderwood",
            "source": canon.get("_source", "config/canon.json"),
            "locked_heroes": list((canon.get("heroes") or {}).keys()),
        },
        "slots": planned_output,
    }
    plan_path.write_text(json.dumps(plan_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"  wrote {plan_path}")
    return 0


def cmd_production(cfg: Config) -> int:
    require_production_config(cfg)
    now = local_now(cfg.timezone_offset_hours)
    print(f"PRODUCTION at {now.strftime('%Y-%m-%d %H:%M:%S %Z')} event={cfg.event or 'local'}")
    if cfg.target_date and cfg.target_date < now.date():
        raise ConfigError("target date is in the past")

    content_data = load_content_config(cfg.content_file)
    language = str((content_data.get("channel") or {}).get("language") or "ru").lower()

    access_token = youtube_refresh_access_token(cfg)
    channel_info, existing = youtube_list_recent_videos(cfg, access_token)
    print(f"  channel: {channel_info.get('title')} ({channel_info.get('id')}), recent={len(existing)}")

    plan = plan_slots(
        now,
        existing,
        enable_shorts=cfg.enable_shorts,
        enable_long_videos=cfg.enable_long_videos,
        format_filter=cfg.format_filter,
        shorts_times=cfg.shorts_post_times,
        long_times=cfg.long_post_times,
        long_days=cfg.long_post_days,
        shorts_max_per_run=cfg.shorts_max_per_run,
        long_max_per_run=cfg.long_max_per_run,
        shorts_theme=cfg.shorts_theme_name,
        long_theme=cfg.long_theme_name,
        daily_upload_cap=cfg.youtube_daily_upload_cap,
        timezone_offset_hours=cfg.timezone_offset_hours,
        target_day=cfg.target_date,
    )
    print(f"  planned_slots={len(plan.slots)} reason={plan.reason or 'ok'}")

    if not plan.slots:
        print("  nothing to publish; exiting cleanly (no Telegram message sent)")
        return 0

    used_titles = [v.title for v in existing if v.title]
    successes: list[tuple[ScheduledSlot, str, str]] = []
    failures: list[str] = []
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    consecutive_yt_failures = 0

    for slot in plan.slots:
        label = f"{slot.kind.upper()} {slot_label(slot.scheduled_at, cfg.timezone_offset_hours)}"
        theme = cfg.shorts_theme if slot.kind == "short" else cfg.long_theme
        try:
            script = pick_script(cfg, slot.kind, used_titles, content_data=content_data)
            used_titles.append(script["title"])
            print(f"  slot {label}: {script['title']}")

            if (cfg.video_engine or "storybook").strip().lower() == "storybook":
                import storyboard

                rendered = storyboard.render_storybook_video(cfg, slot.kind, script, theme, language=language)
            else:
                rendered = render_with_mpt(cfg, slot.kind, script, theme, language=language)
            stamp = slot.scheduled_at.astimezone(local_tz(cfg.timezone_offset_hours)).strftime("%Y-%m-%d_%H%M")
            local_copy = cfg.output_dir / f"{slot.kind}_{stamp}.mp4"
            shutil.copy2(rendered, local_copy)

            actual_dur: Optional[float] = None
            if slot.kind == "long":
                try:
                    info = _ffprobe_info(local_copy)
                    if info and float(info.get("duration") or 0.0) > 10.0:
                        actual_dur = float(info["duration"])
                except RenderError:
                    actual_dur = None

            metadata = build_youtube_metadata(
                cfg,
                slot.kind,
                script,
                slot,
                content_data=content_data,
                voice_rate=theme.voice_rate,
                actual_duration=actual_dur,
            )
            uploaded = youtube_upload_video(cfg, access_token, local_copy, metadata)
            video_id = str(uploaded.get("id") or "")

            if slot.kind == "long" and cfg.generate_thumbnails:
                thumb_text = str(script.get("thumbnail_text") or script["title"][:40])
                font_file = cfg.mpt_dir / "resource" / "fonts" / theme.font_name
                if not font_file.is_file():
                    shared_font = cfg.output_dir / "fonts" / theme.font_name
                    font_file = shared_font if shared_font.is_file() else Path(cfg.fallback_font_path)
                cover_art = Path(rendered).parent / "thumb_source.jpg"
                thumb_path = generate_thumbnail(
                    local_copy,
                    thumb_text,
                    cfg.output_dir / f"thumb_{stamp}.jpg",
                    font_path=font_file if font_file.is_file() else Path(cfg.fallback_font_path),
                    source_image=cover_art if cover_art.is_file() else None,
                )
                if thumb_path:
                    youtube_set_thumbnail(access_token, video_id, thumb_path)

            srt_file = Path(rendered).parent / "captions.srt"
            if srt_file.is_file():
                youtube_upload_captions(access_token, video_id, srt_file, language=language)
            if (
                not cfg.youtube_made_for_kids
                and metadata["status"].get("privacyStatus") == "public"
                and parse_bool(os.getenv("YOUTUBE_POST_COMMENT"), True)
            ):
                seed = int(hashlib.sha256(script["title"].encode("utf-8")).hexdigest()[:6], 16)
                youtube_post_comment(access_token, video_id, COMMENT_PROMPTS[seed % len(COMMENT_PROMPTS)])

            playlist_id = (
                cfg.youtube_shorts_playlist_id if slot.kind == "short" else cfg.youtube_long_playlist_id
            )
            if playlist_id:
                youtube_add_to_playlist(access_token, playlist_id, video_id)

            pin_id = buffer_queue_pinterest_pin(
                cfg,
                title=script["title"],
                video_url=f"https://youtu.be/{video_id}",
                publish_at=slot.scheduled_at,
                kind=slot.kind,
            )
            if pin_id:
                print(f"  pinterest pin queued via Buffer (id={pin_id})")

            successes.append((slot, script["title"], video_id))
            consecutive_yt_failures = 0
            print(f"  uploaded {label} -> https://youtu.be/{video_id}")
        except YouTubeError as exc:
            msg = redact_for_config(str(exc), cfg)
            failures.append(f"{label}: {msg}")
            print(f"  FAILED {label}: {msg}")
            consecutive_yt_failures += 1
            if exc.fatal or consecutive_yt_failures >= 2:
                failures.append("aborting remaining slots after repeated or fatal YouTube errors")
                break
        except Exception as exc:  # noqa: BLE001
            msg = redact_for_config(str(exc), cfg)
            failures.append(f"{label}: {msg}")
            print(f"  FAILED {label}: {msg}")
            traceback.print_exc(limit=3)

    lines: list[str] = []
    if successes:
        lines.append(f"TubeFlow YouTube: {len(successes)}/{len(plan.slots)} uploaded")
        for slot, title, video_id in successes:
            lines.append(
                f"- [{slot.kind.upper()}] {slot_label(slot.scheduled_at, cfg.timezone_offset_hours)} "
                f"— {title} (https://youtu.be/{video_id})"
            )
    if failures:
        lines.append("Failed:")
        lines.extend(f"- {item}" for item in failures[:6])
    summary = "\n".join(lines).strip()
    if summary:
        print(summary)
        notify_telegram(cfg, summary)

    return 1 if failures else 0


# ── Entry point ─────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TubeFlow Studio — YouTube Shorts & Long-Form autopilot")
    parser.add_argument("--mode", choices=("dry_run", "production"), default=None)
    parser.add_argument("--format", choices=("all", "short", "long"), default="all")
    parser.add_argument("--date", default="", help="Local target date YYYY-MM-DD")
    parser.add_argument("--max-shorts", type=int, default=None, dest="max_shorts")
    parser.add_argument("--max-longs", type=int, default=None, dest="max_longs")
    parser.add_argument("--confirm", default="", help="must be PUBLISH for manual production run")
    parser.add_argument("--offline", action="store_true", help="skip network calls during dry_run")
    parser.add_argument("--no-llm", action="store_true", help="skip DeepSeek LLM and use fallback scripts")
    parser.add_argument("--env", choices=("dev", "staging", "prod"), default=None, help="environment profile")
    parser.add_argument("--shorts-theme", default="", dest="shorts_theme", help="Shorts visual theme name")
    parser.add_argument("--long-theme", default="", dest="long_theme", help="Long-form visual theme name")
    parser.add_argument("--themes-file", default="", dest="themes_file", help="custom themes JSON file")
    parser.add_argument("--content-file", default="", dest="content_file", help="custom content JSON file")
    parser.add_argument("--topic", default="", help="optional topic override for generated scripts")
    parser.add_argument("--env-file", default="", dest="env_file", help="path to .env file")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cfg: Optional[Config] = None
    try:
        cfg = load_config(args)
        if cfg.mode == "production" and cfg.event == "workflow_dispatch" and cfg.confirm != "PUBLISH":
            raise ConfigError("manual production requires --confirm PUBLISH")
        if cfg.mode == "production":
            return cmd_production(cfg)
        return cmd_dry_run(cfg)
    except ConfigError as exc:
        sys.stdout.flush()
        print(f"configuration error: {exc}", file=sys.stderr, flush=True)
        if cfg and cfg.mode == "production":
            notify_telegram(cfg, f"TubeFlow configuration error: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001
        sys.stdout.flush()
        safe = redact_for_config(str(exc), cfg) if cfg else str(exc)
        print(f"error: {safe}", file=sys.stderr, flush=True)
        if cfg and cfg.mode == "production":
            notify_telegram(cfg, f"TubeFlow pipeline failed: {safe[:500]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
