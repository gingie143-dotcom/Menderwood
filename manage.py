#!/usr/bin/env python3
"""Единая кроссплатформенная точка входа для локального запуска и проверки TubeFlow Studio."""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PIPELINE_PATH = ROOT / "pipeline.py"


def _run(cmd: list[str]) -> int:
    """Запускает подпроцесс в корне проекта и возвращает его код завершения."""
    completed = subprocess.run(cmd, cwd=str(ROOT), check=False)
    return completed.returncode


def _pipeline_cli_args(args: argparse.Namespace) -> list[str]:
    """Формирует общие аргументы конфигурации для передачи в pipeline.py."""
    cli_args: list[str] = []
    if getattr(args, "env", None):
        cli_args.extend(["--env", args.env])
    if getattr(args, "shorts_theme", ""):
        cli_args.extend(["--shorts-theme", args.shorts_theme])
    if getattr(args, "long_theme", ""):
        cli_args.extend(["--long-theme", args.long_theme])
    if getattr(args, "env_file", ""):
        cli_args.extend(["--env-file", args.env_file])
    return cli_args


def _run_dry_run_with_format(args: argparse.Namespace, fmt: str) -> int:
    cmd = [
        sys.executable,
        str(PIPELINE_PATH),
        "--mode",
        "dry_run",
        "--format",
        fmt,
        "--offline",
        "--no-llm",
        *_pipeline_cli_args(args),
    ]
    if getattr(args, "max_shorts", None) is not None:
        cmd.extend(["--max-shorts", str(args.max_shorts)])
    if getattr(args, "max_longs", None) is not None:
        cmd.extend(["--max-longs", str(args.max_longs)])
    return _run(cmd)


def cmd_dry_run(args: argparse.Namespace) -> int:
    """Безопасный оффлайн dry-run для всех включённых форматов (Shorts + Длинные)."""
    return _run_dry_run_with_format(args, getattr(args, "format", "all"))


def cmd_dry_run_shorts(args: argparse.Namespace) -> int:
    """Безопасный оффлайн dry-run только для YouTube Shorts."""
    return _run_dry_run_with_format(args, "short")


def cmd_dry_run_long(args: argparse.Namespace) -> int:
    """Безопасный оффлайн dry-run только для длинных видео YouTube."""
    return _run_dry_run_with_format(args, "long")


def cmd_test(_args: argparse.Namespace) -> int:
    """Запускает набор оффлайн unit-тестов."""
    return _run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"])


def cmd_lint(_args: argparse.Namespace) -> int:
    """Проверяет синтаксис Python и запускает ruff (если установлен)."""
    compile_code = _run(
        [
            sys.executable,
            "-m",
            "py_compile",
            "pipeline.py",
            "storyboard.py",
            "manage.py",
            "admin_panel.py",
            "auth_youtube.py",
            "tests/test_pipeline.py",
        ]
    )
    if compile_code != 0:
        return compile_code
    if importlib.util.find_spec("ruff") is None:
        print("ruff не установлен; пропуск статического анализа (установите requirements-dev.txt).")
        return 0
    return _run([sys.executable, "-m", "ruff", "check", "."])


def cmd_smoke(args: argparse.Namespace) -> int:
    """Полная локальная проверка: линтер, unit-тесты и оффлайн dry-run."""
    for step_name, fn in (("lint", cmd_lint), ("test", cmd_test), ("dry-run", cmd_dry_run)):
        print(f"==> Шаг smoke-проверки: {step_name}")
        rc = fn(args)
        if rc != 0:
            print(f"Smoke-проверка остановлена на шаге '{step_name}' (код {rc}).", file=sys.stderr)
            return rc

    plan_path = ROOT / "output" / "dry_run_plan.json"
    if not plan_path.is_file():
        print(f"Ошибка: не найден файл плана {plan_path}", file=sys.stderr)
        return 1
    try:
        plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"Ошибка: некорректный JSON в {plan_path}: {exc}", file=sys.stderr)
        return 1
    if plan_data.get("mode") != "dry_run" or not isinstance(plan_data.get("slots"), list):
        print(f"Ошибка: неожиданная структура {plan_path}", file=sys.stderr)
        return 1

    print(f"Smoke-проверка пройдена успешно: {plan_path} (слотов: {len(plan_data['slots'])}).")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    """Печатает итоговую несекретную конфигурацию Shorts и длинных видео в JSON."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import pipeline

    parsed = pipeline.build_parser().parse_args(_pipeline_cli_args(args))
    cfg = pipeline.load_config(parsed)
    summary = {
        "app_env": cfg.app_env,
        "mode": cfg.mode,
        "offline": cfg.offline,
        "enable_shorts": cfg.enable_shorts,
        "enable_long_videos": cfg.enable_long_videos,
        "shorts_max_per_run": cfg.shorts_max_per_run,
        "long_max_per_run": cfg.long_max_per_run,
        "shorts_post_times": list(cfg.shorts_post_times),
        "long_post_times": list(cfg.long_post_times),
        "long_post_days": list(cfg.long_post_days),
        "timezone_offset_hours": cfg.timezone_offset_hours,
        "shorts_theme_name": cfg.shorts_theme_name,
        "shorts_theme": asdict(cfg.shorts_theme) if is_dataclass(cfg.shorts_theme) else {},
        "long_theme_name": cfg.long_theme_name,
        "long_theme": asdict(cfg.long_theme) if is_dataclass(cfg.long_theme) else {},
        "shorts_duration_range": [cfg.shorts_min_seconds, cfg.shorts_max_seconds],
        "long_duration_range": [cfg.long_min_seconds, cfg.long_max_seconds],
        "long_target_minutes": cfg.long_target_minutes,
        "generate_thumbnails": cfg.generate_thumbnails,
        "youtube_privacy": cfg.youtube_privacy,
        "youtube_category_id": cfg.youtube_category_id,
        "youtube_daily_upload_cap": cfg.youtube_daily_upload_cap,
        "output_dir": str(cfg.output_dir),
        "mpt_dir": str(cfg.mpt_dir),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_admin(args: argparse.Namespace) -> int:
    """Запускает локальную веб-админ-панель настройки Shorts и длинных видео."""
    cmd = [sys.executable, str(ROOT / "admin_panel.py"), "--port", str(args.port)]
    if args.no_browser:
        cmd.append("--no-browser")
    return _run(cmd)


def cmd_auth_youtube(args: argparse.Namespace) -> int:
    """Запускает мастер получения YOUTUBE_REFRESH_TOKEN через OAuth2."""
    cmd = [sys.executable, str(ROOT / "auth_youtube.py"), "--port", str(args.port)]
    if args.manual:
        cmd.append("--manual")
    if args.env_file:
        cmd.extend(["--env-file", args.env_file])
    return _run(cmd)


def build_parser() -> argparse.ArgumentParser:
    """Создаёт парсер команд локального раннера manage.py."""
    parser = argparse.ArgumentParser(description="TubeFlow Studio local task runner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_config_flags(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--env", choices=("dev", "staging", "prod"), default=None, help="Профиль среды")
        sub.add_argument("--shorts-theme", default="", dest="shorts_theme", help="Стиль Shorts")
        sub.add_argument("--long-theme", default="", dest="long_theme", help="Стиль длинных видео")
        sub.add_argument("--env-file", default="", dest="env_file", help="Путь к .env файлу")

    def add_run_flags(sub: argparse.ArgumentParser) -> None:
        add_config_flags(sub)
        sub.add_argument("--max-shorts", type=int, default=None, dest="max_shorts")
        sub.add_argument("--max-longs", type=int, default=None, dest="max_longs")

    p_dry = subparsers.add_parser("dry-run", help="Пробный запуск для Shorts и длинных видео")
    add_run_flags(p_dry)
    p_dry.add_argument("--format", choices=("all", "short", "long"), default="all")
    p_dry.set_defaults(func=cmd_dry_run)

    p_dry_s = subparsers.add_parser("dry-run-shorts", help="Пробный запуск только для Shorts")
    add_run_flags(p_dry_s)
    p_dry_s.set_defaults(func=cmd_dry_run_shorts)

    p_dry_l = subparsers.add_parser("dry-run-long", help="Пробный запуск только для длинных видео")
    add_run_flags(p_dry_l)
    p_dry_l.set_defaults(func=cmd_dry_run_long)

    p_test = subparsers.add_parser("test", help="Запуск unit-тестов")
    p_test.set_defaults(func=cmd_test)

    p_lint = subparsers.add_parser("lint", help="Проверка синтаксиса и линтер ruff")
    p_lint.set_defaults(func=cmd_lint)

    p_smoke = subparsers.add_parser("smoke", help="Полная проверка: lint + test + offline dry-run")
    add_run_flags(p_smoke)
    p_smoke.set_defaults(func=cmd_smoke)

    p_cfg = subparsers.add_parser("config", help="Показать итоговую несекретную конфигурацию")
    add_config_flags(p_cfg)
    p_cfg.set_defaults(func=cmd_config)

    p_admin = subparsers.add_parser("admin", help="Запустить локальную веб-админ-панель")
    p_admin.add_argument("--port", type=int, default=8766, help="Порт веб-сервера (по умолчанию 8766)")
    p_admin.add_argument("--no-browser", action="store_true", dest="no_browser", help="Не открывать браузер")
    p_admin.set_defaults(func=cmd_admin)

    p_auth = subparsers.add_parser("auth-youtube", help="Авторизоваться в Google OAuth2 для YouTube")
    p_auth.add_argument("--port", type=int, default=8766, help="Локальный порт callback (по умолчанию 8766)")
    p_auth.add_argument("--manual", action="store_true", help="Вставить код авторизации вручную")
    p_auth.add_argument("--env-file", default="", dest="env_file", help="Путь к .env файлу")
    p_auth.set_defaults(func=cmd_auth_youtube)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
