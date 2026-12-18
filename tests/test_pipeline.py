"""Оффлайн unit-тесты для TubeFlow Studio (YouTube Shorts + Длинные видео).

Тесты не обращаются к реальному YouTube API, Gemini, Pexels или Telegram.
Запуск: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import admin_panel  # noqa: E402
import auth_youtube  # noqa: E402
import manage  # noqa: E402
import pipeline  # noqa: E402
import storyboard  # noqa: E402


def make_config(**overrides) -> pipeline.Config:
    defaults = dict(
        mode="production",
        app_env="prod",
        youtube_client_id="client-id",
        youtube_client_secret="secret-client-value",
        youtube_refresh_token="secret-refresh-token",
        pexels_key="secret-pexels-key",
        output_dir=Path(tempfile.mkdtemp(prefix="tubeflow-test-")),
    )
    defaults.update(overrides)
    return pipeline.Config(**defaults)


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None, content=b""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text or (json.dumps(json_data) if json_data is not None else "")
        self.headers = headers or {}
        self.content = content

    def json(self):
        return self._json_data


class DualFormatSlotPlanningTests(unittest.TestCase):
    def test_plans_both_shorts_and_nearest_long_slot(self):
        # 2026-12-07 — понедельник (mon), входит в ('mon', 'wed', 'fri')
        now = datetime(2026, 12, 7, 9, 0, tzinfo=pipeline.local_tz(3))
        plan = pipeline.plan_slots(
            now,
            [],
            shorts_times=("11:00", "15:00", "19:00"),
            long_times=("18:00",),
            long_days=("mon", "wed", "fri"),
            shorts_max_per_run=2,
            long_max_per_run=1,
            daily_upload_cap=6,
            timezone_offset_hours=3,
        )
        self.assertEqual(
            [(s.kind, s.scheduled_at.strftime("%Y-%m-%d %H:%M")) for s in plan.slots],
            [
                ("short", "2026-12-07 11:00"),
                ("short", "2026-12-07 15:00"),
                ("long", "2026-12-07 18:00"),
            ],
        )
        self.assertEqual(plan.reason, "")

    def test_long_does_not_skip_to_next_day_if_nearest_slot_occupied(self):
        # 2026-12-07 — понедельник, 18:00 уже занято на YouTube -> среда 18:00 НЕ планируем заранее.
        now = datetime(2026, 12, 7, 16, 0, tzinfo=pipeline.local_tz(3))
        mon_18 = pipeline.slot_datetime(date(2026, 12, 7), "18:00", 3)
        existing = [
            pipeline.ExistingVideo("v1", "Existing Long", "private", mon_18.astimezone(pipeline.UTC), None, 240, False)
        ]
        plan = pipeline.plan_slots(
            now,
            existing,
            enable_shorts=False,
            enable_long_videos=True,
            long_times=("18:00",),
            long_days=("mon", "wed", "fri"),
            timezone_offset_hours=3,
        )
        self.assertEqual(plan.slots, [])
        self.assertTrue(any("occupied" in r for r in plan.skipped_reasons))

    def test_long_advances_to_next_allowed_weekday_when_today_slot_passed(self):
        # 2026-12-07 — понедельник 20:00 (слот 18:00 уже прошёл) -> следующий слот в среду 2026-12-09 18:00.
        now = datetime(2026, 12, 7, 20, 0, tzinfo=pipeline.local_tz(3))
        plan = pipeline.plan_slots(
            now,
            [],
            enable_shorts=False,
            enable_long_videos=True,
            long_times=("18:00",),
            long_days=("mon", "wed", "fri"),
            timezone_offset_hours=3,
        )
        self.assertEqual(len(plan.slots), 1)
        self.assertEqual(plan.slots[0].kind, "long")
        self.assertEqual(plan.slots[0].scheduled_at.strftime("%Y-%m-%d %H:%M"), "2026-12-09 18:00")

    def test_shorts_roll_to_tomorrow_after_last_slot(self):
        now = datetime(2026, 12, 7, 18, 50, tzinfo=pipeline.local_tz(3))
        plan = pipeline.plan_slots(
            now,
            [],
            enable_shorts=True,
            enable_long_videos=False,
            shorts_times=("11:00", "15:00", "19:00"),
            shorts_max_per_run=2,
            timezone_offset_hours=3,
        )
        self.assertEqual(
            [s.scheduled_at.strftime("%Y-%m-%d %H:%M") for s in plan.slots],
            ["2026-12-08 11:00", "2026-12-08 15:00"],
        )

    def test_daily_upload_cap_is_enforced(self):
        now = datetime(2026, 12, 7, 9, 0, tzinfo=pipeline.local_tz(3))
        existing = [
            pipeline.ExistingVideo(
                f"v{i}",
                f"Old {i}",
                "public",
                None,
                datetime(2026, 12, 7, 8, i, tzinfo=pipeline.local_tz(3)).astimezone(pipeline.UTC),
                30,
                True,
            )
            for i in range(5)
        ]
        plan = pipeline.plan_slots(
            now,
            existing,
            shorts_max_per_run=3,
            long_max_per_run=1,
            daily_upload_cap=6,
            timezone_offset_hours=3,
        )
        self.assertEqual(len(plan.slots), 1)
        self.assertEqual(plan.existing_today_count, 5)

        full = existing + [
            pipeline.ExistingVideo(
                "v6", "Old 6", "public", None, datetime(2026, 12, 7, 8, 30, tzinfo=pipeline.local_tz(3)).astimezone(pipeline.UTC)
            )
        ]
        plan_full = pipeline.plan_slots(now, full, daily_upload_cap=6, timezone_offset_hours=3)
        self.assertEqual(plan_full.slots, [])
        self.assertEqual(plan_full.reason, "daily_cap_reached")

    def test_format_filter_and_disable_flags(self):
        now = datetime(2026, 12, 7, 9, 0, tzinfo=pipeline.local_tz(3))
        only_long = pipeline.plan_slots(now, [], format_filter="long")
        self.assertTrue(all(s.kind == "long" for s in only_long.slots))
        disabled = pipeline.plan_slots(now, [], enable_shorts=False, enable_long_videos=False)
        self.assertEqual(disabled.slots, [])
        self.assertEqual(disabled.reason, "formats_disabled")


class ScriptAndMetadataTests(unittest.TestCase):
    def test_all_preset_scripts_pass_validation(self):
        presets = pipeline._read_json_mapping(pipeline.PRESETS_FILE, "presets")
        for lang in ("ru", "en"):
            pack = presets[lang]
            for idx, item in enumerate(pack["shorts"]["fallback_scripts"]):
                ok, reason = pipeline.validate_short_script(item)
                self.assertTrue(ok, f"{lang} short #{idx}: {reason}")
            for idx, item in enumerate(pack["long_videos"]["fallback_scripts"]):
                ok, reason = pipeline.validate_long_script(item)
                self.assertTrue(ok, f"{lang} long #{idx}: {reason}")

        content = pipeline.load_content_config(pipeline.CONTENT_FILE)
        self.assertGreaterEqual(len(content["shorts"]["fallback_scripts"]), 1)
        self.assertGreaterEqual(len(content["long_videos"]["fallback_scripts"]), 1)

    def test_short_and_long_script_rejections(self):
        bad_short = {
            "title": "Bad <Title>",
            "hook": "Too short",
            "body": "Just some generic words without anything concrete or actionable at all in this text.",
            "cta": "Save.",
            "terms": "only one term",
        }
        ok, _ = pipeline.validate_short_script(bad_short)
        self.assertFalse(ok)

        presets = pipeline._read_json_mapping(pipeline.PRESETS_FILE, "presets")
        valid_long = dict(presets["ru"]["long_videos"]["fallback_scripts"][0])
        bad_long = dict(valid_long)
        bad_long["chapters"] = valid_long["chapters"][:2]
        ok_long, _ = pipeline.validate_long_script(bad_long)
        self.assertFalse(ok_long)

        self.assertTrue(pipeline.title_is_similar("Правило первых 20 минут без экрана!", ["правило первых 20 минут без экрана"]))

    def test_parse_script_json_handles_markdown_fences(self):
        parsed = pipeline.parse_script_json('Here is JSON:\n```json\n{"title": "Test", "hook": "H"}\n```')
        self.assertEqual(parsed["title"], "Test")

    def test_chapter_timestamps_and_youtube_metadata(self):
        content = pipeline.load_content_config(pipeline.CONTENT_FILE)
        long_script = content["long_videos"]["fallback_scripts"][0]
        timestamps = pipeline.estimate_chapter_timestamps(long_script, voice_rate=1.05)
        self.assertEqual(timestamps[0][0], "00:00")
        self.assertEqual(len(timestamps), len(long_script["chapters"]))
        scaled_ts = pipeline.estimate_chapter_timestamps(long_script, voice_rate=1.05, total_duration=179.0)
        self.assertEqual(scaled_ts[0][0], "00:00")
        self.assertEqual(len(scaled_ts), len(long_script["chapters"]))
        self.assertLess(scaled_ts[-1][0], "02:59")

        slot = pipeline.ScheduledSlot(
            "long",
            datetime(2026, 12, 9, 18, 0, tzinfo=pipeline.local_tz(3)),
            "long_cinema",
        )
        cfg = make_config(youtube_privacy="scheduled", youtube_category_id="27")
        meta = pipeline.build_youtube_metadata(cfg, "long", long_script, slot, content_data=content)
        self.assertEqual(meta["status"]["privacyStatus"], "private")
        self.assertEqual(meta["status"]["publishAt"], "2026-12-09T15:00:00Z")
        self.assertEqual(meta["snippet"]["categoryId"], "27")
        self.assertIn("00:00", meta["snippet"]["description"])

        short_script = content["shorts"]["fallback_scripts"][0]
        short_slot = pipeline.ScheduledSlot(
            "short",
            datetime(2026, 12, 9, 11, 0, tzinfo=pipeline.local_tz(3)),
            "shorts_bold",
        )
        cfg_public = make_config(youtube_privacy="public", youtube_add_shorts_tag=True)
        short_meta = pipeline.build_youtube_metadata(cfg_public, "short", short_script, short_slot, content_data=content)
        self.assertEqual(short_meta["status"]["privacyStatus"], "public")
        self.assertNotIn("publishAt", short_meta["status"])
        self.assertIn("#Shorts", short_meta["snippet"]["description"])

        with self.assertRaises(pipeline.TubeFlowError):
            pipeline.validate_youtube_metadata(
                {
                    "snippet": {"title": "Valid Title", "description": "Valid", "tags": []},
                    "status": {"privacyStatus": "public", "publishAt": "2026-12-09T15:00:00Z"},
                },
                "short",
            )

    def test_menderwood_canon_locked_and_enforced(self):
        self.assertEqual(pipeline.DEFAULT_MODEL, "deepseek-chat")
        self.assertEqual(pipeline.DEFAULT_LLM_BASE, "https://api.deepseek.com/v1")
        canon = pipeline.load_character_canon()
        self.assertEqual(
            set(canon["heroes"].keys()),
            {"CHAR_SPARK_V1", "CHAR_BRUNO_V1", "CHAR_BONNIE_V1", "CHAR_OLLIE_V1"},
        )
        self.assertEqual(
            canon["project"]["scale_order_tallest_to_shortest"],
            ["CHAR_BRUNO_V1", "CHAR_BONNIE_V1", "CHAR_SPARK_V1", "CHAR_OLLIE_V1"],
        )
        prompt_block = pipeline.build_canon_prompt_block(canon, "ru")
        for marker in ("Bruno", "Bonnie", "Spark", "Ollie", "Fix-It Friends", "100 cm", "78 cm"):
            self.assertIn(marker, prompt_block)

        content = pipeline.load_content_config(pipeline.CONTENT_FILE)
        self.assertEqual(content["channel"]["handle"], "@menderwood")
        for idx, item in enumerate(content["shorts"]["fallback_scripts"]):
            ok, reason = pipeline.validate_short_script(item)
            self.assertTrue(ok, f"content short #{idx}: {reason}")
        self.assertEqual(pipeline.DEFAULT_LONG_MIN_SECONDS, 90)
        for idx, item in enumerate(content["long_videos"]["fallback_scripts"]):
            ok, reason = pipeline.validate_long_script(item)
            self.assertTrue(ok, f"content long #{idx}: {reason}")
            long_segs = storyboard.parse_dialogue_segments(pipeline.full_long_text(item))
            long_speakers = {seg["speaker"] for seg in long_segs if seg.get("is_quote")}
            self.assertEqual(long_speakers, {"spark", "bruno", "bonnie", "ollie"}, f"content long #{idx} voices")
            spoken_words = sum(len(str(seg.get("text") or "").split()) for seg in long_segs)
            self.assertGreaterEqual(spoken_words, 320, f"content long #{idx} spoken words")

        # Запрещаем старый бренд и нарушение канона героев.
        bad_brand = dict(content["shorts"]["fallback_scripts"][0])
        bad_brand["body"] = "Fix-It Friends show 1 simple machine instead of complicated gears in the forest."
        ok_brand, _ = pipeline.validate_short_script(bad_brand)
        self.assertFalse(ok_brand)

        bad_bonnie = dict(content["shorts"]["fallback_scripts"][0])
        bad_bonnie["body"] = "Bonnie puts on aviator goggles for 2 minutes instead of packing her red bandana."
        ok_bonnie, _ = pipeline.validate_short_script(bad_bonnie)
        self.assertFalse(ok_bonnie)

        bad_spark = dict(content["shorts"]["fallback_scripts"][0])
        bad_spark["body"] = "Spark wears a yellow hard hat for 3 hours instead of her olive vest."
        ok_spark, _ = pipeline.validate_short_script(bad_spark)
        self.assertFalse(ok_spark)

    def test_llm_short_and_long_prompts_inject_locked_canon(self):
        cfg = make_config(offline=False, no_llm=False, gemini_key="fake-key")
        content = pipeline.load_content_config(pipeline.CONTENT_FILE)
        captured: list[str] = []

        def fake_call(_cfg, system_prompt, _user_prompt, max_tokens):
            captured.append(system_prompt)
            return None

        with patch.object(pipeline, "_call_gemini_json", side_effect=fake_call):
            pipeline.generate_short_script_llm(cfg, content, [])
            pipeline.generate_long_script_llm(cfg, content, [])

        self.assertEqual(len(captured), 2)
        for prompt in captured:
            self.assertIn("LOCKED SERIES CANON", prompt)
            self.assertIn("Bruno", prompt)
            self.assertIn("Bonnie", prompt)
            self.assertIn("Spark", prompt)
            self.assertIn("Ollie", prompt)
        for cue in ("Spark:", "Bruno:", "Bonnie:", "Ollie:"):
            self.assertIn(cue, captured[1])


class MptConfigTests(unittest.TestCase):
    def test_ensure_mpt_config_for_9_16_and_16_9(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-mpt-") as tmp:
            mpt = Path(tmp) / "mpt"
            mpt.mkdir()
            (mpt / "cli.py").write_text("# stub\n", encoding="utf-8")
            (mpt / "resource" / "fonts").mkdir(parents=True)
            (mpt / "resource" / "fonts" / "RussoOne-Regular.ttf").write_bytes(b"0" * 12000)
            (mpt / "resource" / "fonts" / "Anton-Regular.ttf").write_bytes(b"0" * 12000)

            cfg = make_config(mpt_dir=mpt)
            long_theme = pipeline.load_video_theme("long_cinema")
            pipeline.ensure_mpt_config(cfg, long_theme, "16:9")
            ui = tomllib.loads((mpt / "config.toml").read_text(encoding="utf-8"))["ui"]
            self.assertEqual(ui["video_aspect_pexels"], "16:9")
            self.assertEqual(ui["subtitle_display_mode"], "sentence")
            self.assertEqual(ui["bgm_type"], "random")
            self.assertTrue(ui["subtitle_enabled"])

            legacy_long = pipeline.VideoTheme(format="long", subtitle_display_mode="normal")
            pipeline.ensure_mpt_config(cfg, legacy_long, "16:9")
            ui_legacy = tomllib.loads((mpt / "config.toml").read_text(encoding="utf-8"))["ui"]
            self.assertEqual(ui_legacy["subtitle_display_mode"], "sentence")

            short_no_sub = pipeline.VideoTheme(format="short", subtitle_enabled=False)
            pipeline.ensure_mpt_config(cfg, short_no_sub, "9:16")
            ui2 = tomllib.loads((mpt / "config.toml").read_text(encoding="utf-8"))["ui"]
            self.assertEqual(ui2["video_aspect_pexels"], "9:16")
            self.assertFalse(ui2["subtitle_enabled"])

    def test_render_with_mpt_retries_audio_failure_and_normalizes_display_mode(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-mpt-retry-") as tmp:
            tmp_path = Path(tmp)
            mpt = tmp_path / "mpt"
            mpt.mkdir()
            (mpt / "cli.py").write_text("# stub\n", encoding="utf-8")
            (mpt / "resource" / "fonts").mkdir(parents=True)
            (mpt / "resource" / "fonts" / "RussoOne-Regular.ttf").write_bytes(b"0" * 12000)
            (mpt / "resource" / "fonts" / "Anton-Regular.ttf").write_bytes(b"0" * 12000)
            out_vid = tmp_path / "rendered.mp4"
            out_vid.write_bytes(b"ftypmp42" + b"0" * 1024)

            cfg = make_config(mpt_dir=mpt, pixabay_key="secret-pixabay-key")
            theme = pipeline.VideoTheme(format="long", subtitle_display_mode="normal", voice_name="ru-RU-SvetlanaNeural")
            script = {
                "title": "Спокойная серия Починим мир в Лесной деревне",
                "hook": "Доброе утро в Лесной деревне.",
                "chapters": [{"title": "Глава", "narration": "Спарк и Бруно чинят скамейку.", "terms": "forest workshop"}],
                "cta": "Подпишитесь на канал.",
                "terms": "forest workshop, wooden bridge",
            }
            seen_commands: list[list[str]] = []

            class FakeProc:
                def __init__(self, stdout="", stderr="", returncode=0):
                    self.stdout = stdout
                    self.stderr = stderr
                    self.returncode = returncode

            def fake_run(cmd, **_kwargs):
                seen_commands.append(cmd)
                if len(seen_commands) == 1:
                    return FakeProc(
                        stdout="",
                        stderr="stage: audio, error: failed to synthesize audio; verify the selected voice",
                        returncode=1,
                    )
                return FakeProc(stdout=json.dumps({"result": {"state": "finished", "videos": [str(out_vid)]}}))

            with (
                patch.object(pipeline.subprocess, "run", side_effect=fake_run),
                patch.object(pipeline.time, "sleep") as mock_sleep,
                patch.object(pipeline, "verify_video", return_value={"duration": 125.0}),
                patch.object(pipeline, "qa_render"),
            ):
                rendered = pipeline.render_with_mpt(cfg, "long", script, theme, language="ru")

            self.assertEqual(rendered, out_vid)
            self.assertEqual(len(seen_commands), 2)
            self.assertEqual(mock_sleep.call_count, 1)
            for cmd in seen_commands:
                idx = cmd.index("--subtitle-display-mode")
                self.assertEqual(cmd[idx + 1], "sentence")
            v1 = seen_commands[0][seen_commands[0].index("--voice-name") + 1]
            v2 = seen_commands[1][seen_commands[1].index("--voice-name") + 1]
            self.assertEqual(v1, "ru-RU-SvetlanaNeural")
            self.assertEqual(v2, "ru-RU-DmitryNeural")

    def test_render_with_mpt_falls_back_to_gtts_custom_audio_file(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-mpt-gtts-") as tmp:
            tmp_path = Path(tmp)
            mpt = tmp_path / "mpt"
            mpt.mkdir()
            (mpt / "cli.py").write_text("# stub\n", encoding="utf-8")
            (mpt / "resource" / "fonts").mkdir(parents=True)
            (mpt / "resource" / "fonts" / "RussoOne-Regular.ttf").write_bytes(b"0" * 12000)
            (mpt / "resource" / "fonts" / "Anton-Regular.ttf").write_bytes(b"0" * 12000)
            out_vid = tmp_path / "rendered_gtts.mp4"
            out_vid.write_bytes(b"ftypmp42" + b"0" * 1024)

            cfg = make_config(mpt_dir=mpt, output_dir=tmp_path / "out", pixabay_key="secret-pixabay-key")
            theme = pipeline.VideoTheme(format="long", subtitle_display_mode="sentence", voice_name="ru-RU-SvetlanaNeural")
            script = {
                "title": "Спокойная серия Починим мир в Лесной деревне",
                "hook": "Доброе утро в Лесной деревне.",
                "chapters": [{"title": "Глава", "narration": "Спарк и Бруно чинят скамейку.", "terms": "forest workshop"}],
                "cta": "Подпишитесь на канал.",
                "terms": "forest workshop, wooden bridge",
            }
            seen_commands: list[list[str]] = []
            seen_providers: list[str] = []

            class FakeProc:
                def __init__(self, stdout="", stderr="", returncode=0):
                    self.stdout = stdout
                    self.stderr = stderr
                    self.returncode = returncode

            def fake_run(cmd, **_kwargs):
                seen_commands.append(cmd)
                app_cfg = tomllib.loads((mpt / "config.toml").read_text(encoding="utf-8"))["app"]
                seen_providers.append(app_cfg.get("subtitle_provider", ""))
                if "--custom-audio-file" in cmd:
                    return FakeProc(stdout=json.dumps({"result": {"state": "finished", "videos": [str(out_vid)]}}))
                return FakeProc(
                    stdout="",
                    stderr="stage: audio, error: failed to synthesize audio; No audio was received.",
                    returncode=1,
                )

            def fake_gtts(_text, _language, out_path):
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"ID3" + b"0" * 2048)
                return out_path

            with (
                patch.object(pipeline.subprocess, "run", side_effect=fake_run),
                patch.object(pipeline, "_synthesize_fallback_audio_gtts", side_effect=fake_gtts) as mock_gtts,
                patch.object(pipeline.time, "sleep"),
                patch.object(pipeline, "verify_video", return_value={"duration": 125.0}),
                patch.object(pipeline, "qa_render"),
            ):
                rendered = pipeline.render_with_mpt(cfg, "long", script, theme, language="ru")

            self.assertEqual(rendered, out_vid)
            self.assertEqual(mock_gtts.call_count, 1)
            self.assertEqual(len(seen_commands), 3)
            self.assertEqual(seen_providers, ["edge", "edge", "whisper"])
            custom_cmd = seen_commands[2]
            self.assertIn("--custom-audio-file", custom_cmd)
            self.assertEqual(custom_cmd[custom_cmd.index("--voice-name") + 1], "no-voice")
            audio_arg = Path(custom_cmd[custom_cmd.index("--custom-audio-file") + 1])
            self.assertFalse(audio_arg.exists())

    def test_ensure_mpt_config_prefers_pixabay_when_configured(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-mpt-px-") as tmp:
            mpt = Path(tmp) / "mpt"
            mpt.mkdir()
            (mpt / "cli.py").write_text("# stub\n", encoding="utf-8")
            (mpt / "resource" / "fonts").mkdir(parents=True)
            (mpt / "resource" / "fonts" / "Anton-Regular.ttf").write_bytes(b"0" * 12000)

            cfg = make_config(mpt_dir=mpt, pexels_key="", pixabay_key="secret-pixabay-key")
            short_theme = pipeline.load_video_theme("shorts_bold")
            pipeline.ensure_mpt_config(cfg, short_theme, "9:16")
            app = tomllib.loads((mpt / "config.toml").read_text(encoding="utf-8"))["app"]
            self.assertEqual(app["video_source"], "pixabay")
            self.assertEqual(app["pixabay_api_keys"], ["secret-pixabay-key"])
            self.assertEqual(app["pexels_api_keys"], [])
            redacted = pipeline.redact_for_config(f"err {cfg.pixabay_key}", cfg)
            self.assertNotIn("secret-pixabay-key", redacted)

    def test_qa_render_allows_long_fade_in_and_rejects_broken_black_video(self):
        sample = Path("dummy.mp4")
        with patch.object(
            pipeline,
            "measure_render_quality",
            return_value={"black_lead": 2.0, "silence_total": 10.0, "silence_longest": 1.0},
        ):
            pipeline.qa_render(sample, 180.0, "long")

        with patch.object(
            pipeline,
            "measure_render_quality",
            return_value={"black_lead": 3.5, "silence_total": 10.0, "silence_longest": 1.0},
        ):
            with self.assertRaises(pipeline.RenderError):
                pipeline.qa_render(sample, 180.0, "long")

        with patch.object(
            pipeline,
            "measure_render_quality",
            return_value={"black_lead": 0.8, "silence_total": 1.0, "silence_longest": 0.4},
        ):
            with self.assertRaises(pipeline.RenderError):
                pipeline.qa_render(sample, 40.0, "short")

    def test_storyboard_builds_cartoon_scenes_and_ass_subtitles(self):
        script = pipeline.load_content_config()["shorts"]["fallback_scripts"][0]
        scenes = storyboard.build_storyboard_scenes("short", script)
        self.assertGreaterEqual(len(scenes), 5)
        self.assertEqual(scenes[0]["kind"], "clip")
        self.assertTrue(Path(scenes[0]["clip_path"]).is_file())
        self.assertIn("ai_scene", [sc["kind"] for sc in scenes])
        self.assertEqual(scenes[-1]["kind"], "hero_card")
        self.assertTrue(Path(scenes[-1]["fallback_asset"]).is_file())

        bonnie_prompt = storyboard.build_scene_prompt("Bonnie pokes the button carefully", title="Bonnie Test")
        self.assertIn("red neck bandana", bonnie_prompt)
        self.assertNotIn("goggles", bonnie_prompt.lower())

        with tempfile.TemporaryDirectory(prefix="tubeflow-ass-") as tmp:
            cues = storyboard.build_proportional_cues("Four woodland builders built one birdhouse", 8.0, words_per_cue=3)
            self.assertGreaterEqual(len(cues), 2)
            ass_file = storyboard.write_ass_subtitles(
                cues,
                Path(tmp) / "captions.ass",
                "short",
                pipeline.default_short_theme(),
                font_family="Anton",
            )
            text = ass_file.read_text(encoding="utf-8")
            self.assertIn("PlayResX: 1080", text)
            self.assertIn("Dialogue:", text)

        with tempfile.TemporaryDirectory(prefix="tubeflow-sb-render-") as tmp:
            tmp_dir = Path(tmp)
            cfg = make_config(output_dir=tmp_dir, video_engine="storybook")

            def fake_synth(text_arg, _voice, _rate, _lang, out_mp3, words_per_cue=3, segments_out=None):
                self.assertIn("menderwood", text_arg.lower())
                out_mp3.write_bytes(b"ID3" + b"\x00" * 2048)
                segs = storyboard.parse_dialogue_segments(text_arg)
                self.assertEqual({s["speaker"] for s in segs}, {"spark", "bruno", "bonnie", "ollie"})
                dur_each = 18.0 / max(1, len(segs))
                cues = []
                cursor = 0.0
                for seg in segs:
                    if segments_out is not None:
                        segments_out.append(
                            {
                                "speaker": seg["speaker"],
                                "text": seg["text"],
                                "is_quote": bool(seg.get("is_quote")),
                                "start": cursor,
                                "end": cursor + dur_each,
                                "duration": dur_each,
                            }
                        )
                    cues.extend(
                        storyboard.build_proportional_cues(
                            seg["text"],
                            dur_each,
                            words_per_cue,
                            start_offset=cursor,
                            speaker=seg["speaker"],
                            is_quote=bool(seg.get("is_quote")),
                        )
                    )
                    cursor += dur_each
                return 18.0, cues, "mock-tts"

            def fake_clip(_src, out_seg, _dur, _w, _h):
                out_seg.write_bytes(b"seg")

            def fake_img(_img, out_seg, _dur, _w, _h, motion_idx=0):
                out_seg.write_bytes(b"imgseg")

            seen_ffmpeg_cmds: list[list[str]] = []

            def fake_run(cmd, cwd=None, **_kwargs):
                seen_ffmpeg_cmds.append(list(cmd))
                self.assertTrue(Path(cwd, "soundtrack.wav").is_file())
                Path(cwd, "final_short.mp4").write_bytes(b"0" * 600_000)
                return subprocess.CompletedProcess([], 0, "", "")

            with (
                patch.object(storyboard, "synthesize_narration_and_captions", side_effect=fake_synth),
                patch.object(storyboard, "_ensure_storybook_font", return_value="DejaVu Sans"),
                patch.object(storyboard, "generate_scene_image", return_value=False),
                patch.object(storyboard, "_render_clip_segment", side_effect=fake_clip),
                patch.object(storyboard, "_render_image_segment", side_effect=fake_img),
                patch.object(storyboard.subprocess, "run", side_effect=fake_run),
                patch.object(pipeline, "verify_video", return_value={"duration": 18.2}),
                patch.object(pipeline, "qa_render"),
            ):
                rendered = storyboard.render_storybook_video(cfg, "short", script, cfg.shorts_theme, language="en")
            self.assertTrue(rendered.is_file())
            self.assertEqual(len(seen_ffmpeg_cmds), 1)
            joined_cmd = " ".join(seen_ffmpeg_cmds[0])
            self.assertIn("soundtrack.wav", seen_ffmpeg_cmds[0])
            self.assertIn("amix=inputs=2:duration=first:dropout_transition=0:normalize=0", joined_cmd)

    def test_parse_dialogue_segments_and_speaker_colors(self):
        self.assertEqual(set(storyboard.HERO_VOICES.keys()), {"spark", "bruno", "bonnie", "ollie"})
        sample = (
            'In Menderwood, Spark grinned, "Let us build a bridge!" '
            '"Hold the oak beam steady!" Bruno yelled while tapping his hat. '
            'Bonnie giggled, "I brought snacks!" before "Careful now," whispered Ollie.'
        )
        segments = storyboard.parse_dialogue_segments(sample)
        speakers = {seg["speaker"] for seg in segments}
        self.assertTrue(speakers.issubset({"spark", "bruno", "bonnie", "ollie"}))
        self.assertIn("spark", speakers)
        self.assertIn("bruno", speakers)
        self.assertIn("bonnie", speakers)
        self.assertIn("ollie", speakers)
        self.assertTrue(any(seg["is_quote"] is False and seg["speaker"] == "ollie" for seg in segments))

        explicit_script = (
            'Spark: "I wired 17 gears!" Bruno: "Wait, did the roof launch?!" '
            'Bonnie: "I pressed the red button!" Ollie: "Goodness gracious!"'
        )
        cu_segments = storyboard.parse_dialogue_segments(explicit_script)
        self.assertEqual([s["speaker"] for s in cu_segments], ["spark", "bruno", "bonnie", "ollie"])
        self.assertEqual(cu_segments[0]["text"], "I wired 17 gears!")
        self.assertEqual(cu_segments[1]["text"], "Wait, did the roof launch?!")

        with tempfile.TemporaryDirectory(prefix="tubeflow-ass-col-") as tmp:
            cues = [
                {"start": 0.0, "end": 1.5, "text": "In Menderwood", "speaker": "ollie", "is_quote": False},
                {"start": 1.6, "end": 3.0, "text": "Hold steady!", "speaker": "bruno", "is_quote": True},
                {"start": 3.1, "end": 4.5, "text": "Careful now", "speaker": "ollie", "is_quote": True},
            ]
            ass_file = storyboard.write_ass_subtitles(
                cues,
                Path(tmp) / "speaker.ass",
                "short",
                pipeline.default_short_theme(),
                font_family="Anton",
            )
            text = ass_file.read_text(encoding="utf-8")
            self.assertIn("Style: SpeakerTag", text)
            self.assertIn("IN MENDERWOOD\n", text)
            self.assertIn("{\\c&H00FFD27A", text)
            self.assertIn("{\\c&H0078F088", text)
            self.assertIn("}HOLD STEADY!", text)
            self.assertIn("}BRUNO", text)
            self.assertIn("}OLLIE", text)

    def test_generate_scene_image_pollinations_and_hf_circuit_breaker(self):
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.frombytes("RGB", (200, 200), os.urandom(200 * 200 * 3)).save(buf, format="JPEG", quality=92)
        jpeg_bytes = buf.getvalue()
        self.assertGreaterEqual(len(jpeg_bytes), 10_000)

        class _ImgResp:
            headers = {"content-type": "image/jpeg"}
            content = jpeg_bytes

            def raise_for_status(self):
                return None

        called_urls: list[str] = []

        def fake_get(url, **_kwargs):
            called_urls.append(url)
            return _ImgResp()

        with tempfile.TemporaryDirectory(prefix="tubeflow-scene-ai-") as tmp:
            out_img = Path(tmp) / "scene.jpg"
            with (
                patch.object(storyboard.requests, "get", side_effect=fake_get),
                patch.object(storyboard, "_generate_via_hf_flux") as mock_hf,
            ):
                ok = storyboard.generate_scene_image(
                    "Menderwood workshop scene",
                    out_img,
                    1280,
                    720,
                    hf_token="",
                    pollinations_key="",
                )
            self.assertTrue(ok)
            self.assertTrue(out_img.is_file())
            self.assertGreater(out_img.stat().st_size, 10_000)
            mock_hf.assert_not_called()
            self.assertTrue(called_urls[0].startswith("https://image.pollinations.ai/prompt/"))

            class AppError(Exception):
                pass

            state: dict[str, bool] = {}
            with (
                patch.object(storyboard, "_generate_via_hf_flux", side_effect=AppError("ZeroGPU quota exceeded")) as mock_hf_err,
                patch.object(storyboard, "_generate_via_pollinations", return_value=False) as mock_poll,
            ):
                first = storyboard.generate_scene_image(
                    "Scene 1", Path(tmp) / "s1.jpg", 1280, 720, hf_token="hf_tok", backend_state=state
                )
                second = storyboard.generate_scene_image(
                    "Scene 2", Path(tmp) / "s2.jpg", 1280, 720, hf_token="hf_tok", backend_state=state
                )
            self.assertFalse(first)
            self.assertFalse(second)
            self.assertTrue(state.get("hf_disabled"))
            self.assertEqual(mock_hf_err.call_count, 1)
            self.assertEqual(mock_poll.call_count, 2)

            import requests as _requests

            poll_402_state: dict[str, bool] = {}
            err_402 = _requests.HTTPError("402 Client Error: Payment Required")
            with (
                patch.object(storyboard.requests, "get", side_effect=err_402) as mock_req_402,
                patch.object(storyboard, "_generate_via_hf_flux", return_value=False),
            ):
                p1 = storyboard.generate_scene_image(
                    "Scene P1", Path(tmp) / "p1.jpg", 1280, 720, hf_token="", backend_state=poll_402_state
                )
                p2 = storyboard.generate_scene_image(
                    "Scene P2", Path(tmp) / "p2.jpg", 1280, 720, hf_token="", backend_state=poll_402_state
                )
            self.assertFalse(p1)
            self.assertFalse(p2)
            self.assertTrue(poll_402_state.get("pollinations_disabled"))
            self.assertEqual(mock_req_402.call_count, 1)

    def test_synthesize_storybook_soundtrack_and_ffmpeg_mix(self):
        import array
        import wave

        with tempfile.TemporaryDirectory(prefix="tubeflow-bgm-") as tmp:
            wav_path = Path(tmp) / "soundtrack.wav"
            shots = [
                {"role": "hook", "speaker": "spark", "duration": 2.0},
                {"role": "story", "speaker": "bruno", "duration": 2.0},
                {"role": "cta", "speaker": "ollie", "duration": 2.0},
            ]
            turns = [
                {"start": 0.1, "end": 1.8, "speaker": "spark"},
                {"start": 2.0, "end": 3.8, "speaker": "bruno"},
                {"start": 4.0, "end": 5.6, "speaker": "ollie"},
            ]
            res = storyboard.synthesize_storybook_soundtrack(
                wav_path,
                6.0,
                kind="short",
                shots=shots,
                turns=turns,
                seed_text="Menderwood Test Episode",
                bgm_volume=0.16,
            )
            self.assertEqual(res, wav_path)
            self.assertTrue(wav_path.is_file())
            with wave.open(str(wav_path), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 24000)
                dur_sec = wf.getnframes() / float(wf.getframerate())
                self.assertGreaterEqual(dur_sec, 5.9)
                self.assertLessEqual(dur_sec, 6.1)
                pcm = array.array("h")
                pcm.frombytes(wf.readframes(wf.getnframes()))
                if sys.byteorder != "little":
                    pcm.byteswap()
                peak = max(abs(x) for x in pcm)
                self.assertGreater(peak, 200)
                self.assertLessEqual(peak, 32767)

    def test_srt_captions_and_caption_upload_request(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-srt-") as tmp:
            srt = storyboard.write_srt_captions(
                [
                    {"speaker": "spark", "text": "I wired 17 gears!", "is_quote": True, "start": 0.0, "end": 1.5},
                    {"speaker": "ollie", "text": "In Menderwood", "is_quote": False, "start": 1.6, "end": 62.25},
                    {"speaker": "bruno", "text": "", "is_quote": True, "start": 3.0, "end": 4.0},
                ],
                Path(tmp) / "captions.srt",
            )
            text = srt.read_text(encoding="utf-8")
            self.assertIn("1\n00:00:00,000 --> 00:00:01,500\nSpark: I wired 17 gears!", text)
            self.assertIn("2\n00:00:01,600 --> 00:01:02,250\nIn Menderwood", text)
            self.assertNotIn("3\n", text)

            seen: dict[str, object] = {}

            def fake_post(url, **kwargs):
                seen["url"] = url
                seen["params"] = kwargs.get("params")
                seen["body"] = kwargs.get("data")
                return FakeResponse(200, {"id": "cap1"})

            with patch.object(pipeline.requests, "post", side_effect=fake_post):
                self.assertTrue(pipeline.youtube_upload_captions("tok", "vid9", srt, language="en"))
            self.assertTrue(str(seen["url"]).endswith("/captions"))
            self.assertEqual(seen["params"]["uploadType"], "multipart")
            self.assertIn(b'"videoId": "vid9"', seen["body"])
            self.assertIn(b"Spark: I wired 17 gears!", seen["body"])

            with patch.object(pipeline.requests, "post", return_value=FakeResponse(403, text="forbidden")):
                self.assertFalse(pipeline.youtube_post_comment("tok", "vid9", "Who was your favorite?"))
        self.assertIn("https://www.googleapis.com/auth/youtube.force-ssl", pipeline.YOUTUBE_SCOPES)

    def test_scene_library_store_pick_and_thumbnail_from_art(self):
        from PIL import Image

        with tempfile.TemporaryDirectory(prefix="tubeflow-scenelib-") as tmp:
            tmp_dir = Path(tmp)
            lib_dir = tmp_dir / "lib"
            src = tmp_dir / "scene.jpg"
            Image.frombytes("RGB", (300, 200), os.urandom(300 * 200 * 3)).save(src, format="JPEG", quality=90)

            with patch.dict(os.environ, {"SCENE_LIBRARY_DIR": ""}):
                self.assertIsNone(storyboard.store_scene_in_library(src, "bruno", 1920, 1080))
                self.assertIsNone(storyboard.pick_library_scene("bruno", 1920, 1080, set()))

            with patch.dict(os.environ, {"SCENE_LIBRARY_DIR": str(lib_dir)}):
                stored = storyboard.store_scene_in_library(src, "bruno", 1920, 1080)
                self.assertIsNotNone(stored)
                self.assertTrue(stored.is_file())
                self.assertEqual(stored.parent.parent.name, "landscape")
                self.assertIsNone(storyboard.pick_library_scene("bruno", 1080, 1920, set()))
                used: set[str] = set()
                picked = storyboard.pick_library_scene("spark", 1920, 1080, used)
                self.assertEqual(picked, stored)
                self.assertIsNone(storyboard.pick_library_scene("spark", 1920, 1080, used))

            if shutil.which("ffmpeg"):
                video = tmp_dir / "v.mp4"
                subprocess.run(
                    ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                     "testsrc=duration=3:size=640x360:rate=25", "-pix_fmt", "yuv420p", str(video)],
                    check=True,
                )
                thumb = pipeline.generate_thumbnail(video, "BRUNO FORGOT THE DOOR", tmp_dir / "t.jpg", source_image=src)
                self.assertIsNotNone(thumb)
                with Image.open(thumb) as im:
                    self.assertEqual(im.size, (1280, 720))

    def test_pick_script_rejects_monologue_long_llm(self):
        cfg = make_config(offline=False, no_llm=False, gemini_key="fake-key")
        content = pipeline.load_content_config(pipeline.CONTENT_FILE)
        monologue_long = {
            "title": "Silent Monologue Episode That Lacks Four Voices",
            "hook": "Once upon a time in the forest all the animals gathered near the creek for a quiet walk.",
            "thumbnail_text": "SILENT EPISODE TEST",
            "chapters": [
                {
                    "title": f"Chapter {i}",
                    "narration": " ".join(["Morning wind blew softly through the tall green pines beside the workshop."] * 7),
                    "terms": "forest workshop, green pines",
                }
                for i in range(1, 5)
            ],
            "cta": "Thanks for watching our quiet woodland walk and subscribe to Menderwood today.",
            "terms": "forest workshop, green pines, woodland stream, sunny clearing",
        }
        fallback_titles = {s["title"] for s in content["long_videos"]["fallback_scripts"]}
        with patch.object(pipeline, "generate_long_script_llm", return_value=monologue_long) as mock_gen:
            chosen = pipeline.pick_script(cfg, "long", [], content)
        self.assertEqual(mock_gen.call_count, 2)
        self.assertIn(chosen["title"], fallback_titles)


class YouTubeApiMockTests(unittest.TestCase):
    def test_parse_iso8601_duration(self):
        self.assertEqual(pipeline.parse_iso8601_duration("PT45S"), 45)
        self.assertEqual(pipeline.parse_iso8601_duration("PT3M12S"), 192)
        self.assertEqual(pipeline.parse_iso8601_duration("PT1H2M3S"), 3723)
        self.assertEqual(pipeline.parse_iso8601_duration("invalid"), 0)

    def test_refresh_list_upload_thumb_playlist(self):
        cfg = make_config()

        with patch.object(pipeline.requests, "post", return_value=FakeResponse(200, {"access_token": "tok-123"})):
            token = pipeline.youtube_refresh_access_token(cfg)
        self.assertEqual(token, "tok-123")

        with patch.object(pipeline.requests, "post", return_value=FakeResponse(401, text="invalid_grant")):
            with self.assertRaises(pipeline.YouTubeError) as ctx:
                pipeline.youtube_refresh_access_token(cfg)
            self.assertTrue(ctx.exception.fatal)

        def fake_get(url, **_kwargs):
            if url.endswith("/channels"):
                return FakeResponse(
                    200,
                    {
                        "items": [
                            {
                                "id": "UC123",
                                "snippet": {"title": "My Channel"},
                                "contentDetails": {"relatedPlaylists": {"uploads": "UU123"}},
                            }
                        ]
                    },
                )
            if url.endswith("/playlistItems"):
                return FakeResponse(200, {"items": [{"contentDetails": {"videoId": "vid1"}}]})
            if url.endswith("/videos"):
                return FakeResponse(
                    200,
                    {
                        "items": [
                            {
                                "id": "vid1",
                                "snippet": {"title": "First Short", "description": "#Shorts", "publishedAt": "2026-12-01T10:00:00Z"},
                                "status": {"privacyStatus": "private", "publishAt": "2026-12-08T08:00:00Z"},
                                "contentDetails": {"duration": "PT42S"},
                            }
                        ]
                    },
                )
            raise AssertionError(f"Unexpected GET {url}")

        with patch.object(pipeline.requests, "get", side_effect=fake_get):
            ch_info, videos = pipeline.youtube_list_recent_videos(cfg, "tok-123")
        self.assertEqual(ch_info["id"], "UC123")
        self.assertEqual(len(videos), 1)
        self.assertTrue(videos[0].is_short)
        self.assertEqual(videos[0].duration_seconds, 42)

        with tempfile.TemporaryDirectory(prefix="tubeflow-up-") as tmp:
            vid_file = Path(tmp) / "video.mp4"
            vid_file.write_bytes(b"ftypmp42" + b"0" * 1024)
            thumb_file = Path(tmp) / "thumb.jpg"
            thumb_file.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 128)

            def fake_post(url, **_kwargs):
                if "upload/youtube/v3/videos" in url:
                    return FakeResponse(200, headers={"Location": "https://upload.example/session-1"})
                if "thumbnails/set" in url:
                    return FakeResponse(403, text="forbidden unverified")
                if "playlistItems" in url:
                    return FakeResponse(200, {"id": "pli1"})
                raise AssertionError(f"Unexpected POST {url}")

            with (
                patch.object(pipeline.requests, "post", side_effect=fake_post),
                patch.object(pipeline.requests, "put", return_value=FakeResponse(200, {"id": "yt999", "status": {}})),
            ):
                uploaded = pipeline.youtube_upload_video(cfg, "tok-123", vid_file, {"snippet": {}, "status": {}})
                self.assertEqual(uploaded["id"], "yt999")
                self.assertFalse(pipeline.youtube_set_thumbnail("tok-123", "yt999", thumb_file))
                self.assertTrue(pipeline.youtube_add_to_playlist("tok-123", "PL123", "yt999"))

        redacted = pipeline.redact_for_config(
            f"err {cfg.youtube_client_secret} {cfg.youtube_refresh_token} {cfg.pexels_key}",
            cfg,
        )
        self.assertNotIn("secret-client-value", redacted)
        self.assertNotIn("secret-refresh-token", redacted)
        self.assertNotIn("secret-pexels-key", redacted)

    def test_set_video_privacy_clears_schedule_and_sets_private(self):
        seen_put: list[dict[str, object]] = []

        def fake_get(_url, **_kwargs):
            return FakeResponse(
                200,
                {
                    "items": [
                        {
                            "id": "vid1",
                            "status": {
                                "privacyStatus": "private",
                                "publishAt": "2026-12-09T12:00:00Z",
                                "selfDeclaredMadeForKids": False,
                            },
                        }
                    ]
                },
            )

        def fake_put(_url, **kwargs):
            seen_put.append(kwargs.get("json") or {})
            return FakeResponse(200, {"id": "vid1", "status": {"privacyStatus": "private"}})

        with (
            patch.object(pipeline.requests, "get", side_effect=fake_get),
            patch.object(pipeline.requests, "put", side_effect=fake_put),
        ):
            ok = pipeline.youtube_set_video_privacy("tok-123", "vid1", "private")

        self.assertTrue(ok)
        self.assertEqual(len(seen_put), 1)
        self.assertEqual(seen_put[0]["status"], {"privacyStatus": "private", "selfDeclaredMadeForKids": False})

    def test_buffer_queue_pinterest_pin_posts_graphql_and_handles_unconfigured(self):
        empty_cfg = pipeline.Config()
        self.assertIsNone(
            pipeline.buffer_queue_pinterest_pin(empty_cfg, title="Spark's Test", video_url="https://youtu.be/abc")
        )

        cfg = pipeline.Config(
            buffer_api_key="buf_tok",
            buffer_pinterest_channel_id="ch_pin_1",
            buffer_pinterest_board_id="board_123",
        )
        fake_resp = FakeResponse(
            200,
            {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "post_99", "status": "scheduled"}}}},
        )
        future_dt = pipeline.datetime(2027, 1, 10, 15, 0, tzinfo=pipeline.UTC)
        with patch.object(pipeline.requests, "post", return_value=fake_resp) as post_mock:
            pin_id = pipeline.buffer_queue_pinterest_pin(
                cfg,
                title="Spark's Pine Machine!",
                video_url="https://youtu.be/vid99",
                publish_at=future_dt,
                kind="short",
            )
        self.assertEqual(pin_id, "post_99")
        sent_vars = post_mock.call_args.kwargs["json"]["variables"]["input"]
        self.assertEqual(sent_vars["channelId"], "ch_pin_1")
        self.assertEqual(sent_vars["metadata"]["pinterest"]["boardServiceId"], "board_123")
        self.assertEqual(sent_vars["metadata"]["pinterest"]["url"], "https://youtu.be/vid99")
        self.assertTrue(sent_vars["assets"][0]["image"]["url"].endswith("/spark.jpg"))

        with patch.object(pipeline.requests, "post", return_value=FakeResponse(500, {"error": "down"})):
            self.assertIsNone(
                pipeline.buffer_queue_pinterest_pin(cfg, title="Bruno Test", video_url="https://youtu.be/err")
            )


class EndToEndMockTests(unittest.TestCase):
    def test_cmd_dry_run_writes_both_formats(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-e2e-dry-") as tmp:
            cfg = make_config(
                mode="dry_run",
                offline=True,
                no_llm=True,
                output_dir=Path(tmp),
                long_post_days=pipeline.WEEKDAY_CODES,
            )
            rc = pipeline.cmd_dry_run(cfg)
            self.assertEqual(rc, 0)
            plan = json.loads((Path(tmp) / "dry_run_plan.json").read_text(encoding="utf-8"))
            kinds = {slot["kind"] for slot in plan["slots"]}
            self.assertEqual(kinds, {"short", "long"})

    def test_cmd_production_uploads_short_and_long(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-e2e-prod-") as tmp:
            tmp_path = Path(tmp)
            mpt = tmp_path / "mpt"
            mpt.mkdir()
            (mpt / "cli.py").write_text("# stub\n", encoding="utf-8")
            fake_short = tmp_path / "rendered_short.mp4"
            fake_long = tmp_path / "rendered_long.mp4"
            fake_thumb = tmp_path / "fake_thumb.jpg"
            fake_short.write_bytes(b"ftypmp42" + b"0" * 1024)
            fake_long.write_bytes(b"ftypmp42" + b"0" * 2048)
            fake_thumb.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 128)

            cfg = make_config(
                mode="production",
                offline=False,
                no_llm=True,
                mpt_dir=mpt,
                output_dir=tmp_path / "out",
                shorts_max_per_run=1,
                long_max_per_run=1,
                long_post_days=pipeline.WEEKDAY_CODES,
                youtube_shorts_playlist_id="PL_SHORT",
                youtube_long_playlist_id="PL_LONG",
                telegram_token="tg-token-secret",
                telegram_chat="123456",
            )

            fixed_now = datetime(2026, 12, 7, 9, 0, tzinfo=pipeline.local_tz(3))
            render_calls: list[str] = []
            uploaded_kinds: list[str] = []
            made_for_kids_flags: list[bool] = []

            def fake_render(_cfg, kind, _script, _theme, **_kwargs):
                render_calls.append(kind)
                return fake_short if kind == "short" else fake_long

            def fake_upload(_cfg, _tok, _path, metadata):
                desc = metadata["snippet"]["description"]
                uploaded_kinds.append("short" if "#Shorts" in desc else "long")
                made_for_kids_flags.append(bool(metadata["status"]["selfDeclaredMadeForKids"]))
                return {"id": f"vid_{len(uploaded_kinds)}"}

            with (
                patch.object(pipeline, "local_now", return_value=fixed_now),
                patch.object(pipeline, "youtube_refresh_access_token", return_value="tok"),
                patch.object(pipeline, "youtube_list_recent_videos", return_value=({"id": "UC1", "title": "Ch"}, [])),
                patch.object(pipeline, "render_with_mpt", side_effect=fake_render),
                patch.object(pipeline, "generate_thumbnail", return_value=fake_thumb) as thumb_mock,
                patch.object(pipeline, "youtube_upload_video", side_effect=fake_upload),
                patch.object(pipeline, "youtube_set_thumbnail", return_value=True) as set_thumb_mock,
                patch.object(pipeline, "youtube_add_to_playlist", return_value=True) as pl_mock,
                patch.object(pipeline, "youtube_post_comment", return_value=True) as comment_mock,
                patch.object(pipeline, "notify_telegram") as tg_mock,
            ):
                rc = pipeline.cmd_production(cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(made_for_kids_flags, [True, True])
            self.assertEqual(comment_mock.call_count, 0)
            self.assertEqual(set(render_calls), {"short", "long"})
            self.assertEqual(set(uploaded_kinds), {"short", "long"})
            thumb_mock.assert_called_once()
            set_thumb_mock.assert_called_once()
            self.assertEqual(pl_mock.call_count, 2)
            tg_mock.assert_called_once()
            self.assertIn("2/2 uploaded", tg_mock.call_args[0][1])


class DotenvThemeAndManageTests(unittest.TestCase):
    def test_load_dotenv_and_profiles(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-dotenv-") as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("PLAIN=abc\nEXISTING=from-file\n", encoding="utf-8")
            with patch.dict(os.environ, {"EXISTING": "from-shell"}, clear=True):
                pipeline.load_dotenv_file(env_file)
                self.assertEqual(os.environ.get("PLAIN"), "abc")
                self.assertEqual(os.environ.get("EXISTING"), "from-shell")

        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(pipeline, "load_dotenv_file", return_value=None),
        ):
            dev_cfg = pipeline.load_config(pipeline.build_parser().parse_args(["--env", "dev"]))
            prod_cfg = pipeline.load_config(pipeline.build_parser().parse_args(["--env", "prod"]))
        self.assertTrue(dev_cfg.offline)
        self.assertEqual(dev_cfg.youtube_privacy, "private")
        self.assertFalse(prod_cfg.offline)
        self.assertEqual(prod_cfg.youtube_privacy, "scheduled")

    def test_all_builtin_themes_load(self):
        for name, fmt in (
            ("shorts_bold", "short"),
            ("shorts_gold", "short"),
            ("shorts_en_classic", "short"),
            ("long_cinema", "long"),
            ("long_documentary", "long"),
            ("long_en_studio", "long"),
        ):
            theme = pipeline.load_video_theme(name, expected_format=fmt)
            self.assertEqual(theme.format, fmt)

    def test_manage_config_and_smoke(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "manage.py"), "config", "--env", "dev"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["app_env"], "dev")
        self.assertIn("shorts_theme", data)
        self.assertIn("long_theme", data)

        smoke_args = manage.build_parser().parse_args(["smoke", "--env", "dev"])
        with (
            patch.object(manage, "cmd_lint", return_value=0),
            patch.object(manage, "cmd_test", return_value=0),
        ):
            rc = manage.cmd_smoke(smoke_args)
        self.assertEqual(rc, 0)
        self.assertTrue((ROOT / "output" / "dry_run_plan.json").is_file())


class AuthYouTubeTests(unittest.TestCase):
    def test_build_auth_url_and_token_exchange(self):
        url = auth_youtube.build_auth_url("cid-1", "http://127.0.0.1:8766/oauth2callback", "st-1")
        self.assertIn("access_type=offline", url)
        self.assertIn("prompt=consent", url)
        self.assertIn("youtube.upload", url)

        with patch.object(
            auth_youtube.requests,
            "post",
            return_value=FakeResponse(200, {"access_token": "acc-1", "refresh_token": "ref-1"}),
        ):
            tokens = auth_youtube.exchange_code_for_tokens("cid-1", "sec-1", "code-1", "http://127.0.0.1:8766/oauth2callback")
        self.assertEqual(tokens["refresh_token"], "ref-1")


class AdminPanelTests(unittest.TestCase):
    def test_save_env_map_validates_shorts_and_long_and_secrets(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-admin-env-") as tmp:
            env_path = Path(tmp) / ".env"
            admin_panel.save_env_map(
                env_path,
                {
                    "APP_ENV": "dev",
                    "ENABLE_SHORTS": "1",
                    "ENABLE_LONG_VIDEOS": "1",
                    "SHORTS_POST_TIMES": "19:00,11:00",
                    "LONG_POST_DAYS": "fri,mon",
                    "LONG_POST_TIMES": "18:00",
                    "SHORTS_THEME": "shorts_bold",
                    "LONG_THEME": "long_cinema",
                    "YOUTUBE_CLIENT_SECRET": "sec-value-1",
                },
            )
            saved = admin_panel.read_env_map(env_path)
            self.assertEqual(saved["SHORTS_POST_TIMES"], "11:00,19:00")
            self.assertEqual(saved["LONG_POST_DAYS"], "mon,fri")
            self.assertEqual(saved["YOUTUBE_CLIENT_SECRET"], "sec-value-1")

            # Пустое поле секрета не затирает ранее сохранённый ключ.
            admin_panel.save_env_map(env_path, {"YOUTUBE_CLIENT_SECRET": ""})
            self.assertEqual(admin_panel.read_env_map(env_path)["YOUTUBE_CLIENT_SECRET"], "sec-value-1")

            # Явный clear_secrets очищает секрет.
            admin_panel.save_env_map(env_path, {}, clear_secrets=["YOUTUBE_CLIENT_SECRET"])
            self.assertEqual(admin_panel.read_env_map(env_path)["YOUTUBE_CLIENT_SECRET"], "")

            with self.assertRaises((ValueError, pipeline.ConfigError)):
                admin_panel.save_env_map(env_path, {"SHORTS_POST_TIMES": "25:99"})
            with self.assertRaises((ValueError, pipeline.ConfigError)):
                admin_panel.save_env_map(env_path, {"LONG_POST_DAYS": "funday"})
            with self.assertRaises((ValueError, pipeline.ConfigError)):
                admin_panel.save_env_map(env_path, {"SHORTS_THEME": "long_cinema"})
            with self.assertRaises((ValueError, pipeline.ConfigError)):
                admin_panel.save_env_map(env_path, {"SHORTS_MIN_SECONDS": "60", "SHORTS_MAX_SECONDS": "30"})

    def test_http_server_endpoints(self):
        with tempfile.TemporaryDirectory(prefix="tubeflow-admin-http-") as tmp:
            tmp_dir = Path(tmp)
            env_path = tmp_dir / ".env"
            env_path.write_text("APP_ENV=dev\nPEXELS_API_KEY=secret-pexels\n", encoding="utf-8")
            themes_path = tmp_dir / "themes.json"
            shutil.copy2(pipeline.THEMES_FILE, themes_path)
            content_path = tmp_dir / "content.json"
            shutil.copy2(pipeline.CONTENT_FILE, content_path)

            server = admin_panel.create_server(
                host="127.0.0.1",
                port=0,
                env_path=env_path,
                themes_path=themes_path,
                content_path=content_path,
                quiet=True,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("TubeFlow Studio", html)

                with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    state = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(state["env"]["PEXELS_API_KEY"], "")
                    self.assertTrue(state["secrets_set"]["PEXELS_API_KEY"])
                    self.assertIn("shorts_bold", state["themes"])
                    self.assertIn("long_cinema", state["themes"])
                    self.assertIn("categories", state)
                    self.assertIn("weekdays", state)

                # Создание длинной темы
                t_req = urllib.request.Request(
                    f"{base_url}/api/themes",
                    data=json.dumps(
                        {
                            "name": "custom_long_test",
                            "theme": {
                                "format": "long",
                                "description": "Тестовый длинный стиль",
                                "text_fore_color": "#FFFFFF",
                                "stroke_color": "#000000",
                                "font_size": 52,
                                "bgm_type": "none",
                                "bgm_volume": 0.1,
                            },
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(t_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("custom_long_test", json.loads(resp.read().decode("utf-8"))["themes"])

                # Сохранение env с новой длинной темой и настройками форматов
                env_req = urllib.request.Request(
                    f"{base_url}/api/env",
                    data=json.dumps(
                        {
                            "env": {
                                "ENABLE_SHORTS": "1",
                                "ENABLE_LONG_VIDEOS": "1",
                                "LONG_THEME": "custom_long_test",
                                "LONG_POST_DAYS": "tue,thu",
                                "GENERATE_THUMBNAILS": "1",
                            }
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(env_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    env_res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(env_res["env"]["LONG_POST_DAYS"], "tue,thu")
                    self.assertEqual(env_res["env"]["LONG_THEME"], "custom_long_test")

                # Переключение пресета на EN и обратно на RU
                p_req = urllib.request.Request(
                    f"{base_url}/api/preset",
                    data=json.dumps({"preset": "en", "switch_themes": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(p_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    en_state = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(en_state["content"]["channel"]["language"], "en")
                    self.assertEqual(en_state["env"]["SHORTS_THEME"], "shorts_en_classic")
                    self.assertEqual(en_state["env"]["LONG_THEME"], "long_en_studio")

                # Плохой контент должен вернуть 400
                bad_req = urllib.request.Request(
                    f"{base_url}/api/content",
                    data=json.dumps({"channel": {"name": ""}, "shorts": {}, "long_videos": {}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()
            finally:
                server.shutdown()
                server.server_close()


class WorkflowAndDocsTests(unittest.TestCase):
    def test_workflows_are_valid_yaml_and_safe(self):
        for rel in (
            ".github/workflows/youtube-autopilot.yml",
            ".github/workflows/tests.yml",
            ".github/workflows/keepalive.yml",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            parsed = yaml.safe_load(text)
            self.assertIsInstance(parsed, dict, rel)

        tests_yml = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        self.assertNotIn("YOUTUBE_REFRESH_TOKEN", tests_yml)
        self.assertIn("contents: read", tests_yml)

    def test_docs_cover_shorts_long_oauth_and_limits(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        setup = (ROOT / "SETUP.md").read_text(encoding="utf-8")
        self.assertIn("Shorts", readme)
        self.assertIn("16:9", readme)
        self.assertIn("private", readme)
        self.assertIn("auth-youtube", setup)
        self.assertIn("60 days", setup)


if __name__ == "__main__":
    unittest.main()
