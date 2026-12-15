#!/usr/bin/env python3
"""Локальная веб-админ-панель TubeFlow Studio (YouTube Shorts + Длинные видео)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Iterable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pipeline  # noqa: E402

UI_FILE = ROOT / "admin_ui.html"
DEFAULT_ENV_FILE = ROOT / ".env"

SECRET_KEYS = (
    "YOUTUBE_CLIENT_SECRET",
    "YOUTUBE_REFRESH_TOKEN",
    "PIXABAY_API_KEY",
    "PEXELS_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "HF_TOKEN",
)

ALLOWED_ACTIONS = frozenset(
    {"dry-run", "dry-run-shorts", "dry-run-long", "smoke", "test", "lint", "config"}
)
THEME_NAME_RE = re.compile(r"^[a-z0-9_-]{2,32}$")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

ENV_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Основные параметры запуска",
        (
            "APP_ENV",
            "MODE",
            "VIDEO_ENGINE",
            "OUTPUT_DIR",
            "MPT_DIR",
        ),
    ),
    (
        "YouTube Shorts (9:16, 1080x1920)",
        (
            "ENABLE_SHORTS",
            "SHORTS_MAX_PER_RUN",
            "SHORTS_POST_TIMES",
            "SHORTS_THEME",
            "SHORTS_MIN_SECONDS",
            "SHORTS_MAX_SECONDS",
            "YOUTUBE_ADD_SHORTS_TAG",
            "YOUTUBE_SHORTS_PLAYLIST_ID",
        ),
    ),
    (
        "Длинные видео YouTube (16:9, 1920x1080)",
        (
            "ENABLE_LONG_VIDEOS",
            "LONG_MAX_PER_RUN",
            "LONG_POST_DAYS",
            "LONG_POST_TIMES",
            "LONG_THEME",
            "LONG_TARGET_MINUTES",
            "LONG_MIN_SECONDS",
            "LONG_MAX_SECONDS",
            "GENERATE_THUMBNAILS",
            "YOUTUBE_LONG_PLAYLIST_ID",
        ),
    ),
    (
        "Публикация на YouTube",
        (
            "YOUTUBE_PRIVACY",
            "YOUTUBE_CATEGORY_ID",
            "YOUTUBE_MADE_FOR_KIDS",
            "YOUTUBE_NOTIFY_SUBSCRIBERS",
            "YOUTUBE_DAILY_UPLOAD_CAP",
            "TIMEZONE_OFFSET_HOURS",
        ),
    ),
    (
        "OAuth2 и внешние API",
        (
            "YOUTUBE_CLIENT_ID",
            "YOUTUBE_CLIENT_SECRET",
            "YOUTUBE_REFRESH_TOKEN",
            "YOUTUBE_CHANNEL_ID",
            "PIXABAY_API_KEY",
            "PEXELS_API_KEY",
            "VIDEO_SOURCE",
            "DEEPSEEK_API_KEY",
            "TELEGRAM_BOT_TOKEN",
            "ADMIN_CHAT_ID",
        ),
    ),
    (
        "Дополнительно (ИИ и шрифт)",
        (
            "FREE_LLM_BASE_URL",
            "FREE_LLM_MODEL",
            "FALLBACK_FONT_PATH",
        ),
    ),
)

DEFAULT_ENV_VALUES: dict[str, str] = {
    "APP_ENV": "dev",
    "MODE": "dry_run",
    "VIDEO_ENGINE": "storybook",
    "OUTPUT_DIR": "output",
    "MPT_DIR": "../mpt",
    "ENABLE_SHORTS": "1",
    "SHORTS_MAX_PER_RUN": "2",
    "SHORTS_POST_TIMES": ",".join(pipeline.DEFAULT_SHORTS_TIMES),
    "SHORTS_THEME": "shorts_bold",
    "SHORTS_MIN_SECONDS": str(pipeline.DEFAULT_SHORTS_MIN_SECONDS),
    "SHORTS_MAX_SECONDS": str(pipeline.DEFAULT_SHORTS_MAX_SECONDS),
    "YOUTUBE_ADD_SHORTS_TAG": "1",
    "YOUTUBE_SHORTS_PLAYLIST_ID": "",
    "ENABLE_LONG_VIDEOS": "1",
    "LONG_MAX_PER_RUN": "1",
    "LONG_POST_DAYS": ",".join(pipeline.DEFAULT_LONG_DAYS),
    "LONG_POST_TIMES": ",".join(pipeline.DEFAULT_LONG_TIMES),
    "LONG_THEME": "long_cinema",
    "LONG_TARGET_MINUTES": str(pipeline.DEFAULT_LONG_TARGET_MINUTES),
    "LONG_MIN_SECONDS": str(pipeline.DEFAULT_LONG_MIN_SECONDS),
    "LONG_MAX_SECONDS": str(pipeline.DEFAULT_LONG_MAX_SECONDS),
    "GENERATE_THUMBNAILS": "1",
    "YOUTUBE_LONG_PLAYLIST_ID": "",
    "YOUTUBE_PRIVACY": "scheduled",
    "YOUTUBE_CATEGORY_ID": "1",
    "YOUTUBE_MADE_FOR_KIDS": "0",
    "YOUTUBE_NOTIFY_SUBSCRIBERS": "1",
    "YOUTUBE_DAILY_UPLOAD_CAP": str(pipeline.DEFAULT_DAILY_UPLOAD_CAP),
    "TIMEZONE_OFFSET_HOURS": "3",
    "YOUTUBE_CLIENT_ID": "",
    "YOUTUBE_CHANNEL_ID": "",
    "VIDEO_SOURCE": "",
    "ADMIN_CHAT_ID": "",
    "FREE_LLM_BASE_URL": pipeline.DEFAULT_LLM_BASE,
    "FREE_LLM_MODEL": pipeline.DEFAULT_MODEL,
    "FALLBACK_FONT_PATH": "",
}


def read_env_map(path: Path) -> dict[str, str]:
    """Считывает пары KEY=VALUE из .env файла в словарь."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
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
        result[key] = value
    return result


def _format_env_value(value: str) -> str:
    cleaned = str(value).replace("\r", "").replace("\n", "").strip()
    if any(ch.isspace() or ch in {"#", '"', "'"} for ch in cleaned):
        escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return cleaned


def _norm_bool_flag(merged: dict[str, str], key: str, default: str) -> str:
    raw = (merged.get(key) or default).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        merged[key] = "1"
        return "1"
    if raw in {"0", "false", "no", "off"}:
        merged[key] = "0"
        return "0"
    raise ValueError(f"{key} должен быть '1' или '0'")


def _norm_int_range(merged: dict[str, str], key: str, default: int, low: int, high: int) -> int:
    raw = (merged.get(key) or str(default)).strip()
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} должен быть целым числом ({low}..{high})") from exc
    if not low <= val <= high:
        raise ValueError(f"{key} должен быть в диапазоне {low}..{high}")
    merged[key] = str(val)
    return val


def save_env_map(
    path: Path,
    updates: dict[str, Any],
    clear_secrets: Iterable[str] = (),
    *,
    environments_file: Optional[Path] = None,
    themes_file: Optional[Path] = None,
) -> dict[str, str]:
    """Валидирует настройки Shorts, длинных видео и YouTube API, сохраняя .env."""
    if not isinstance(updates, dict):
        raise ValueError("Поле env должно быть JSON-объектом")

    existing = read_env_map(path)
    merged = dict(existing)
    clear_set = set(clear_secrets or ())

    for raw_key, raw_val in updates.items():
        key = str(raw_key).strip()
        if not re.match(r"^[A-Z0-9_]+$", key):
            raise ValueError(f"Недопустимое имя переменной окружения: {key!r}")
        val = "" if raw_val is None else str(raw_val).replace("\r", "").replace("\n", "").strip()
        if key in SECRET_KEYS:
            if key in clear_set:
                merged[key] = ""
            elif val:
                merged[key] = val
            else:
                merged.setdefault(key, existing.get(key, ""))
        else:
            merged[key] = val

    for key in clear_set:
        if key in SECRET_KEYS:
            merged[key] = ""

    app_env = (merged.get("APP_ENV") or "dev").strip().lower()
    merged["APP_ENV"] = app_env
    pipeline.load_environment_profile(app_env, environments_file)

    mode = (merged.get("MODE") or "dry_run").strip()
    if mode not in {"dry_run", "production"}:
        raise ValueError("MODE должен быть 'dry_run' или 'production'")
    merged["MODE"] = mode

    for flag_key, default_flag in (
        ("ENABLE_SHORTS", "1"),
        ("ENABLE_LONG_VIDEOS", "1"),
        ("YOUTUBE_ADD_SHORTS_TAG", "1"),
        ("GENERATE_THUMBNAILS", "1"),
        ("YOUTUBE_MADE_FOR_KIDS", "1"),
        ("YOUTUBE_NOTIFY_SUBSCRIBERS", "1"),
    ):
        _norm_bool_flag(merged, flag_key, default_flag)

    _norm_int_range(merged, "SHORTS_MAX_PER_RUN", 2, 1, 6)
    _norm_int_range(merged, "LONG_MAX_PER_RUN", 1, 1, 3)
    _norm_int_range(merged, "TIMEZONE_OFFSET_HOURS", 3, -12, 14)
    _norm_int_range(merged, "LONG_TARGET_MINUTES", 3, 2, 15)
    _norm_int_range(merged, "YOUTUBE_DAILY_UPLOAD_CAP", 6, 1, 50)

    s_min = _norm_int_range(merged, "SHORTS_MIN_SECONDS", 12, 8, 175)
    s_max = _norm_int_range(merged, "SHORTS_MAX_SECONDS", 58, 15, 180)
    if s_min >= s_max:
        raise ValueError("SHORTS_MIN_SECONDS должен быть меньше SHORTS_MAX_SECONDS")

    l_min = _norm_int_range(merged, "LONG_MIN_SECONDS", 90, 65, 1700)
    l_max = _norm_int_range(merged, "LONG_MAX_SECONDS", 480, 120, 3600)
    if l_min >= l_max:
        raise ValueError("LONG_MIN_SECONDS должен быть меньше LONG_MAX_SECONDS")

    s_times = pipeline.parse_time_list(
        merged.get("SHORTS_POST_TIMES") or ",".join(pipeline.DEFAULT_SHORTS_TIMES),
        label="SHORTS_POST_TIMES",
    )
    merged["SHORTS_POST_TIMES"] = ",".join(s_times)

    l_times = pipeline.parse_time_list(
        merged.get("LONG_POST_TIMES") or ",".join(pipeline.DEFAULT_LONG_TIMES),
        label="LONG_POST_TIMES",
    )
    merged["LONG_POST_TIMES"] = ",".join(l_times)

    l_days = pipeline.parse_weekday_list(
        merged.get("LONG_POST_DAYS") or ",".join(pipeline.DEFAULT_LONG_DAYS)
    )
    merged["LONG_POST_DAYS"] = ",".join(l_days)

    shorts_theme = (merged.get("SHORTS_THEME") or "shorts_bold").strip()
    merged["SHORTS_THEME"] = shorts_theme
    pipeline.load_video_theme(shorts_theme, themes_file, expected_format="short")

    long_theme = (merged.get("LONG_THEME") or "long_cinema").strip()
    merged["LONG_THEME"] = long_theme
    pipeline.load_video_theme(long_theme, themes_file, expected_format="long")

    privacy = (merged.get("YOUTUBE_PRIVACY") or "scheduled").strip().lower()
    if privacy not in pipeline.PRIVACY_MODES:
        raise ValueError("YOUTUBE_PRIVACY должен быть scheduled, public, unlisted или private")
    merged["YOUTUBE_PRIVACY"] = privacy

    cat_id = (merged.get("YOUTUBE_CATEGORY_ID") or "1").strip()
    if not cat_id.isdigit():
        raise ValueError("YOUTUBE_CATEGORY_ID должен быть числовым (например 1, 22, 27, 28)")
    merged["YOUTUBE_CATEGORY_ID"] = cat_id

    video_source = (merged.get("VIDEO_SOURCE") or "").strip().lower()
    if video_source and video_source not in {"pixabay", "pexels"}:
        raise ValueError("VIDEO_SOURCE должен быть пустым (auto), 'pixabay' или 'pexels'")
    merged["VIDEO_SOURCE"] = video_source

    lines = [
        "# Локальная конфигурация TubeFlow Studio (управляется через админ-панель).",
        "# Файл .env не отслеживается git.",
        "",
    ]
    written: set[str] = set()
    for title, keys in ENV_SECTIONS:
        lines.append(f"# --- {title} ---")
        for key in keys:
            default_val = "" if key in SECRET_KEYS else DEFAULT_ENV_VALUES.get(key, "")
            lines.append(f"{key}={_format_env_value(merged.get(key, default_val))}")
            written.add(key)
        lines.append("")

    extra_keys = sorted(k for k in merged if k not in written)
    if extra_keys:
        lines.append("# --- Прочие переменные ---")
        for key in extra_keys:
            lines.append(f"{key}={_format_env_value(merged[key])}")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    return merged


def save_theme(name: str, payload: dict[str, Any], path: Optional[Path] = None) -> dict[str, Any]:
    """Валидирует и сохраняет стиль оформления для Shorts или длинного видео в config/themes.json."""
    clean_name = str(name or "").strip()
    if not THEME_NAME_RE.match(clean_name):
        raise ValueError("Имя стиля должно содержать 2–32 символа: латиница (a-z), цифры, _ или -")
    if not isinstance(payload, dict):
        raise ValueError("Параметры стиля должны быть JSON-объектом")

    fmt = str(payload.get("format") or "short").strip().lower()
    if fmt not in {"short", "long"}:
        raise ValueError("Формат стиля должен быть 'short' или 'long'")

    text_color = str(payload.get("text_fore_color") or "").strip().upper()
    stroke_color = str(payload.get("stroke_color") or "").strip().upper()
    if not HEX_COLOR_RE.match(text_color) or not HEX_COLOR_RE.match(stroke_color):
        raise ValueError("Цвета текста и обводки должны быть в hex-формате #RRGGBB")

    try:
        font_size = int(payload.get("font_size", 80 if fmt == "short" else 54))
        stroke_width = float(payload.get("stroke_width", 3.0))
        custom_position = float(payload.get("custom_position", 62.0 if fmt == "short" else 82.0))
        voice_rate = float(payload.get("voice_rate", 1.15 if fmt == "short" else 1.05))
        clip_duration = int(payload.get("clip_duration", 2 if fmt == "short" else 5))
        bgm_volume = float(payload.get("bgm_volume", 0.12))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Некорректное числовое значение в стиле: {exc}") from exc

    if not 24 <= font_size <= 160:
        raise ValueError("font_size должен быть в диапазоне 24..160")
    if not 0.0 <= stroke_width <= 12.0:
        raise ValueError("stroke_width должен быть в диапазоне 0..12")
    if not 5.0 <= custom_position <= 95.0:
        raise ValueError("custom_position должен быть в диапазоне 5..95")
    if not 0.5 <= voice_rate <= 2.5:
        raise ValueError("voice_rate должен быть в диапазоне 0.5..2.5")
    if not 1 <= clip_duration <= 15:
        raise ValueError("clip_duration должен быть в диапазоне 1..15")
    if not 0.0 <= bgm_volume <= 1.0:
        raise ValueError("bgm_volume должен быть в диапазоне 0.0..1.0")

    bgm_type = str(payload.get("bgm_type") or "none").strip().lower()
    if bgm_type not in {"none", "random"}:
        raise ValueError("bgm_type должен быть 'none' или 'random'")

    font_name = str(payload.get("font_name") or "RussoOne-Regular.ttf").strip()
    voice_name = str(payload.get("voice_name") or "ru-RU-DmitryNeural").strip()
    if not font_name or not voice_name:
        raise ValueError("font_name и voice_name не могут быть пустыми")

    sub_raw = payload.get("subtitle_enabled", True)
    subtitle_enabled = bool(sub_raw) if isinstance(sub_raw, bool) else pipeline.parse_bool(sub_raw, True)

    target = path if path is not None else pipeline.THEMES_FILE
    themes = pipeline._read_json_mapping(target, "themes") if target.is_file() else {}
    themes[clean_name] = {
        "format": fmt,
        "description": str(payload.get("description") or "").strip(),
        "subtitle_enabled": subtitle_enabled,
        "font_name": font_name,
        "font_size": font_size,
        "text_fore_color": text_color,
        "stroke_color": stroke_color,
        "stroke_width": stroke_width,
        "subtitle_position": str(payload.get("subtitle_position") or "custom").strip() or "custom",
        "custom_position": custom_position,
        "subtitle_display_mode": pipeline._normalize_subtitle_display_mode(
            payload.get("subtitle_display_mode"),
            "word_by_word" if fmt == "short" else "sentence",
        ),
        "subtitle_animation": str(
            payload.get("subtitle_animation") or ("pop_spring" if fmt == "short" else "none")
        ).strip(),
        "voice_name": voice_name,
        "voice_rate": voice_rate,
        "clip_duration": clip_duration,
        "bgm_type": bgm_type,
        "bgm_volume": bgm_volume,
        "transition_mode": str(payload.get("transition_mode") or "none").strip() or "none",
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(themes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return themes


def _clean_hashtags(raw_hashtags: Any, section_label: str) -> list[str]:
    if not isinstance(raw_hashtags, list):
        raise ValueError(f"{section_label}: поле hashtags должно быть списком")
    hashtags: list[str] = []
    for raw_tag in raw_hashtags:
        clean = str(raw_tag).strip()
        if not clean:
            continue
        if not clean.startswith("#"):
            clean = f"#{clean}"
        if any(ch.isspace() for ch in clean) or len(clean) < 2:
            raise ValueError(f"{section_label}: некорректный хэштег {clean!r}")
        if clean not in hashtags:
            hashtags.append(clean)
    if not hashtags:
        raise ValueError(f"{section_label}: укажите хотя бы один хэштег")
    return hashtags


def _clean_tags(raw_tags: Any, section_label: str) -> list[str]:
    if not isinstance(raw_tags, list):
        raise ValueError(f"{section_label}: поле tags должно быть списком")
    tags: list[str] = []
    for item in raw_tags:
        clean = str(item).strip().lstrip("#")
        if clean and clean not in tags:
            tags.append(clean)
    if not tags:
        raise ValueError(f"{section_label}: укажите хотя бы один тег для поиска YouTube")
    return tags


def save_content_config(payload: dict[str, Any], path: Path = pipeline.CONTENT_FILE) -> dict[str, Any]:
    """Валидирует паспорт канала и блоки Shorts / Длинных видео, сохраняя config/content.json."""
    if not isinstance(payload, dict):
        raise ValueError("Данные контента должны быть JSON-объектом")

    raw_ch = payload.get("channel")
    if not isinstance(raw_ch, dict):
        raise ValueError("Поле channel должно быть JSON-объектом")
    lang = str(raw_ch.get("language") or "ru").strip().lower()
    if lang not in {"ru", "en"}:
        raise ValueError("Язык канала должен быть 'ru' или 'en'")
    channel = {
        "name": str(raw_ch.get("name") or "").strip(),
        "handle": str(raw_ch.get("handle") or "").strip(),
        "language": lang,
        "niche": str(raw_ch.get("niche") or "").strip(),
        "audience": str(raw_ch.get("audience") or "").strip(),
        "tone": str(raw_ch.get("tone") or "").strip(),
        "description_footer": str(raw_ch.get("description_footer") or "").strip(),
    }
    if not channel["name"] or not channel["niche"]:
        raise ValueError("Название канала и ниша не могут быть пустыми")

    raw_shorts = payload.get("shorts")
    if not isinstance(raw_shorts, dict):
        raise ValueError("Поле shorts должно быть JSON-объектом")
    shorts_topics = [str(x).strip() for x in (raw_shorts.get("topics") or []) if str(x).strip()]
    if not shorts_topics:
        raise ValueError("Shorts: укажите хотя бы одну тему для генерации")
    shorts_hashtags = _clean_hashtags(raw_shorts.get("hashtags"), "Shorts")
    shorts_tags = _clean_tags(raw_shorts.get("tags"), "Shorts")

    raw_short_scripts = raw_shorts.get("fallback_scripts")
    if not isinstance(raw_short_scripts, list) or not raw_short_scripts:
        raise ValueError("Shorts: нужен хотя бы один запасной сценарий")
    short_scripts: list[dict[str, str]] = []
    for idx, item in enumerate(raw_short_scripts, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Shorts сценарий #{idx}: ожидался объект")
        ok, reason = pipeline.validate_short_script(item)
        if not ok:
            raise ValueError(f"Shorts сценарий #{idx}: {reason}")
        short_scripts.append(pipeline.normalize_short_script(item))

    raw_long = payload.get("long_videos")
    if not isinstance(raw_long, dict):
        raise ValueError("Поле long_videos должно быть JSON-объектом")
    long_topics = [str(x).strip() for x in (raw_long.get("topics") or []) if str(x).strip()]
    if not long_topics:
        raise ValueError("Длинные видео: укажите хотя бы одну тему для генерации")
    long_hashtags = _clean_hashtags(raw_long.get("hashtags"), "Длинные видео")
    long_tags = _clean_tags(raw_long.get("tags"), "Длинные видео")

    raw_long_scripts = raw_long.get("fallback_scripts")
    if not isinstance(raw_long_scripts, list) or not raw_long_scripts:
        raise ValueError("Длинные видео: нужен хотя бы один запасной сценарий")
    long_scripts: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_long_scripts, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Длинное видео #{idx}: ожидался объект")
        ok, reason = pipeline.validate_long_script(item)
        if not ok:
            raise ValueError(f"Длинное видео #{idx}: {reason}")
        long_scripts.append(pipeline.normalize_long_script(item))

    saved = {
        "channel": channel,
        "shorts": {
            "topics": shorts_topics,
            "hashtags": shorts_hashtags,
            "tags": shorts_tags,
            "fallback_scripts": short_scripts,
        },
        "long_videos": {
            "topics": long_topics,
            "hashtags": long_hashtags,
            "tags": long_tags,
            "fallback_scripts": long_scripts,
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return saved


def apply_content_preset(
    preset_key: str,
    *,
    content_path: Path = pipeline.CONTENT_FILE,
    env_path: Optional[Path] = DEFAULT_ENV_FILE,
    presets_path: Path = pipeline.PRESETS_FILE,
    themes_path: Optional[Path] = None,
    switch_themes: bool = True,
) -> dict[str, Any]:
    """Применяет готовый стартовый пакет (RU или EN) к content.json и при желании к стилям."""
    clean_key = str(preset_key or "").strip().lower()
    presets = pipeline._read_json_mapping(presets_path, "presets")
    preset = presets.get(clean_key)
    if not isinstance(preset, dict):
        raise ValueError(f"Неизвестный шаблон контента {clean_key!r}; доступно: {', '.join(sorted(presets.keys()))}")

    saved = save_content_config(preset, content_path)

    if switch_themes and env_path is not None:
        theme_map = {
            "ru": ("shorts_bold", "long_cinema"),
            "en": ("shorts_en_classic", "long_en_studio"),
        }
        desired_short, desired_long = theme_map.get(clean_key, ("shorts_bold", "long_cinema"))
        target_themes = themes_path if themes_path is not None else pipeline.THEMES_FILE
        themes_data = pipeline._read_json_mapping(target_themes, "themes") if target_themes.is_file() else {}
        env_updates: dict[str, str] = {}
        if desired_short in themes_data:
            env_updates["SHORTS_THEME"] = desired_short
        if desired_long in themes_data:
            env_updates["LONG_THEME"] = desired_long
        if env_updates:
            save_env_map(env_path, env_updates, themes_file=target_themes)

    return saved


def read_last_plan(env_map: Optional[dict[str, str]] = None) -> Optional[dict[str, Any]]:
    out_raw = (env_map or {}).get("OUTPUT_DIR") or "output"
    out_dir = Path(out_raw)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    plan_path = out_dir / "dry_run_plan.json"
    if not plan_path.is_file():
        return None
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _collect_secrets(env_path: Path) -> list[str]:
    env_vals = read_env_map(env_path)
    secrets: list[str] = []
    for key in SECRET_KEYS:
        if env_vals.get(key):
            secrets.append(env_vals[key])
        if os.getenv(key):
            secrets.append(os.environ[key])
    return secrets


def run_manage_action(action: str, env_path: Path = DEFAULT_ENV_FILE) -> dict[str, Any]:
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"Недопустимое действие: {action!r}")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "manage.py"), action],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    secrets = _collect_secrets(env_path)
    env_map = read_env_map(env_path)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": pipeline._redact(proc.stdout or "", secrets),
        "stderr": pipeline._redact(proc.stderr or "", secrets),
        "last_plan": read_last_plan(env_map),
    }


def build_readiness(env_path: Path, raw_env: dict[str, str]) -> dict[str, bool]:
    has_youtube_oauth = bool(
        raw_env.get("YOUTUBE_CLIENT_ID")
        and raw_env.get("YOUTUBE_CLIENT_SECRET")
        and raw_env.get("YOUTUBE_REFRESH_TOKEN")
    )
    has_pixabay = bool(raw_env.get("PIXABAY_API_KEY"))
    has_pexels = bool(raw_env.get("PEXELS_API_KEY"))
    has_stock = has_pixabay or has_pexels
    has_deepseek = bool(raw_env.get("DEEPSEEK_API_KEY") or raw_env.get("GEMINI_API_KEY"))
    has_telegram = bool(raw_env.get("TELEGRAM_BOT_TOKEN") and raw_env.get("ADMIN_CHAT_ID"))
    shorts_enabled = (raw_env.get("ENABLE_SHORTS") or "1").strip() != "0"
    long_enabled = (raw_env.get("ENABLE_LONG_VIDEOS") or "1").strip() != "0"
    return {
        "env_exists": env_path.is_file(),
        "has_youtube_oauth": has_youtube_oauth,
        "has_pixabay": has_pixabay,
        "has_pexels": has_pexels,
        "has_stock": has_stock,
        "has_deepseek": has_deepseek,
        "has_gemini": has_deepseek,
        "has_telegram": has_telegram,
        "shorts_enabled": shorts_enabled,
        "long_enabled": long_enabled,
        "ready_for_local_dry_run": True,
        "ready_for_production": has_youtube_oauth and has_stock and (shorts_enabled or long_enabled),
    }


def build_state_payload(
    env_path: Path = DEFAULT_ENV_FILE,
    environments_path: Path = pipeline.ENVIRONMENTS_FILE,
    themes_path: Path = pipeline.THEMES_FILE,
    content_path: Path = pipeline.CONTENT_FILE,
) -> dict[str, Any]:
    raw_env = read_env_map(env_path)
    masked_env = dict(raw_env)
    secrets_set: dict[str, bool] = {}
    for key in SECRET_KEYS:
        secrets_set[key] = bool(raw_env.get(key))
        masked_env[key] = ""

    for key, default_val in DEFAULT_ENV_VALUES.items():
        masked_env.setdefault(key, default_val)

    environments = pipeline._read_json_mapping(environments_path, "environments")
    themes = pipeline._read_json_mapping(themes_path, "themes")
    content = pipeline.load_content_config(content_path)

    return {
        "env": masked_env,
        "secrets_set": secrets_set,
        "environments": environments,
        "themes": themes,
        "content": content,
        "categories": pipeline.YOUTUBE_CATEGORIES,
        "weekdays": [
            {"code": code, "label": pipeline.WEEKDAY_RU[code]} for code in pipeline.WEEKDAY_CODES
        ],
        "readiness": build_readiness(env_path, raw_env),
        "last_plan": read_last_plan(raw_env),
    }


class _AdminServer(ThreadingHTTPServer):
    allow_reuse_address = True


def make_handler(
    *,
    env_path: Path = DEFAULT_ENV_FILE,
    environments_path: Path = pipeline.ENVIRONMENTS_FILE,
    themes_path: Path = pipeline.THEMES_FILE,
    content_path: Path = pipeline.CONTENT_FILE,
    presets_path: Path = pipeline.PRESETS_FILE,
    ui_path: Path = UI_FILE,
    quiet: bool = False,
) -> type[BaseHTTPRequestHandler]:
    class AdminHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("Некорректный заголовок Content-Length") from exc
            if length <= 0 or length > 2_000_000:
                raise ValueError("Некорректный размер тела запроса")
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("Ожидался JSON-объект")
            return data

        def do_GET(self) -> None:  # noqa: N802
            if self.path in {"/", "/index.html"}:
                if not ui_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "admin_ui.html не найден"})
                    return
                html = ui_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.path == "/api/state":
                try:
                    state = build_state_payload(env_path, environments_path, themes_path, content_path)
                    self._send_json(HTTPStatus.OK, state)
                except Exception as exc:  # noqa: BLE001
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Маршрут не найден"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if self.path == "/api/env":
                try:
                    save_env_map(
                        env_path,
                        body.get("env") or {},
                        body.get("clear_secrets") or (),
                        environments_file=environments_path,
                        themes_file=themes_path,
                    )
                    state = build_state_payload(env_path, environments_path, themes_path, content_path)
                    self._send_json(HTTPStatus.OK, state)
                except (ValueError, pipeline.ConfigError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if self.path == "/api/themes":
                try:
                    themes = save_theme(body.get("name", ""), body.get("theme") or {}, themes_path)
                    self._send_json(HTTPStatus.OK, {"themes": themes})
                except (ValueError, pipeline.ConfigError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if self.path == "/api/content":
                try:
                    save_content_config(body, content_path)
                    state = build_state_payload(env_path, environments_path, themes_path, content_path)
                    self._send_json(HTTPStatus.OK, state)
                except (ValueError, pipeline.ConfigError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if self.path == "/api/preset":
                try:
                    apply_content_preset(
                        str(body.get("preset") or ""),
                        content_path=content_path,
                        env_path=env_path,
                        presets_path=presets_path,
                        themes_path=themes_path,
                        switch_themes=bool(body.get("switch_themes", True)),
                    )
                    state = build_state_payload(env_path, environments_path, themes_path, content_path)
                    self._send_json(HTTPStatus.OK, state)
                except (ValueError, pipeline.ConfigError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if self.path == "/api/run":
                try:
                    res = run_manage_action(str(body.get("action") or ""), env_path)
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Маршрут не найден"})

        def log_message(self, format: str, *args: Any) -> None:
            if not quiet:
                super().log_message(format, *args)

    return AdminHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8766,
    **handler_kwargs: Any,
) -> ThreadingHTTPServer:
    handler = make_handler(**handler_kwargs)
    return _AdminServer((host, port), handler)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TubeFlow Studio local web admin panel")
    parser.add_argument("--host", default="127.0.0.1", help="Адрес прослушивания (по умолчанию 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8766, help="Порт веб-панели (по умолчанию 8766)")
    parser.add_argument("--no-browser", action="store_true", help="Не открывать браузер автоматически")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    server = create_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{server.server_port}/"
    print(f"Админ-панель TubeFlow Studio запущена: {url}")
    print("Для остановки нажмите Ctrl+C.")

    if not args.no_browser:
        timer = threading.Timer(0.6, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановка админ-панели...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
